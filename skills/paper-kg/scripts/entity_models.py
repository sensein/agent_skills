"""The model calls of the entity step, behind two small interfaces.

    ChatModel.ask_json(prompt, schema, name) -> (reply dict, agent record)
        constrained-JSON chat: type inventory, mention extraction, escalated decisions
    Decider.decide(items) -> {item id: Decision}
        one choice question per item, answered with probabilities (SystemOne-style decision
        models), or by the host agent through entities/decisions.json

Implementations here wrap scripts/local_llm.py's backends (orcd, openai-compatible, anthropic), with
local_llm's own rules: a remote backend is refused for a confidential paper unless the data owner's
override is set. A decision model runs through orcd-llm's batch decide (with probabilities) when the
backend offers it, else as an enum-constrained chat call to the named decision model on the same
backend. Model decisions are kept in entities/model_decisions.json, so a later `ground` without models
(the audit stage) replays them, each still checked against the current candidate terms. No model
identifier is written in this file: models come from flags or the environment
(PAPERKG_ENTITY_CHAT, PAPERKG_ENTITY_DECIDER).

An item is {"id", "state": context text, "question": instructions, "options": {key: description}}, plus
"candidates": {key: term IRI} (match items) or "term": IRI (relation items), so a stored answer is
applied only to the term it was given for. A decider may expose `agents() -> [agent record]` and
`params() -> [str]` for provenance.
A Decision is {"answer": key or None, "p": probability or None, "status": "ok" | "unsure" | "error",
"method": "decider" | "chat_escalation" | "agent_decision"}.
"""
from __future__ import annotations

import concurrent.futures as cf
import hashlib
import json
import os
from pathlib import Path
from typing import Protocol

ENV_CHAT = "PAPERKG_ENTITY_CHAT"
ENV_DECIDER = "PAPERKG_ENTITY_DECIDER"
# chat-model decisions in flight when no decision model batches them (remote backends); the server runs <= 4 at once
DECIDE_CONCURRENCY = int(os.environ.get("PAPERKG_DECIDE_CONCURRENCY") or 4)


class ChatModel(Protocol):
    def ask_json(self, prompt: str, schema: dict, name: str) -> tuple[dict, dict]: ...


class Decider(Protocol):
    def decide(self, items: list[dict]) -> dict[str, dict]: ...


def _top(probs) -> tuple[str | None, float | None]:
    if isinstance(probs, dict) and probs:
        k = max(probs, key=lambda x: probs[x])
        return k, float(probs[k])
    return None, None


class RunnerChat:
    """A chat model through local_llm.Runner (retries with rising temperature, provenance)."""

    def __init__(self, runner, model: str, work: Path):
        self.runner, self.model, self.work = runner, model, work

    def ask_json(self, prompt, schema, name):
        from local_llm import agent_record
        data, prov = self.runner.ask(self.model, prompt, [], schema, name, self.work / "llm" / f"entities_{name}.raw.json")
        return data, agent_record(self.runner.backend, self.model, prov)


class OrcdDecider:
    """SystemOne decision models through `orcd_llm.py batch --verb decide` (one model, or a cascade with a
    threshold fitted elsewhere). An item the client marks needs_review, or that errors, is `unsure`."""

    def __init__(self, backend, models: str, work: Path, threshold: str | None = None):
        self.backend, self.models, self.work, self.threshold = backend, models, work, threshold
        self.errors: list[str] = []

    def agents(self) -> list[dict]:
        return [{"id": "agent:decider-" + "".join(c if c.isalnum() or c in ".-" else "-" for c in m.strip()),
                 "label": f"{m.strip()} (decision model, {getattr(self.backend, 'name', 'backend')})"[:60],
                 "agent_kind": "language_model", "name": m.strip()} for m in self.models.split(",") if m.strip()]

    def params(self) -> list[str]:
        return [f"decider_models={self.models}"] + ([f"decider_threshold={self.threshold}"] if self.threshold else [])

    def decide(self, items):
        if not items:
            return {}
        d = self.work / "llm"
        d.mkdir(exist_ok=True)
        inp, out, q = d / "entities_decide_in.jsonl", d / "entities_decide_out.jsonl", d / "entities_decide_q.json"
        recs = [{"id": it["id"], "state": it["state"], "questions": {"decision": {
            "type": "choice", "instructions": it["question"], "criteria": it["options"]}}} for it in items]
        inp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
        os.chmod(inp, 0o600)
        # orcd_llm batch requires a -Q question file; each record carries its own "questions", which take
        # precedence, so this file only satisfies the flag
        q.write_text(json.dumps({"x": {"type": "noul"}}))
        try:
            self.backend.batch("decide", self.models, "-Q", q, inp, out, self.threshold)
        except Exception as e:  # noqa: BLE001  servers down, client missing: the items stay undecided, never guessed
            self.errors.append(type(e).__name__)
            return {it["id"]: {"answer": None, "p": None, "status": "error", "method": "decider",
                               "error": type(e).__name__} for it in items}
        got = {}
        for ln in (out.read_text() if out.exists() else "").splitlines():
            try:
                r = json.loads(ln)
            except json.JSONDecodeError:
                continue
            ans = ((r.get("answers") or {}).get("decision") or {})
            k, p = _top(ans.get("probabilities") if isinstance(ans, dict) else None)
            status = "error" if r.get("status") == "error" or k is None else (
                "unsure" if r.get("status") == "needs_review" else "ok")
            got[str(r.get("id"))] = {"answer": k, "p": p, "status": status, "method": "decider"}
        return {it["id"]: got.get(it["id"], {"answer": None, "p": None, "status": "error", "method": "decider"})
                for it in items}


class ChatDecider:
    """A chat model answering choice questions (enum-constrained); used to escalate unsure decisions or as the
    only decider when no decision model is available. No probabilities."""

    def __init__(self, chat: ChatModel, method: str = "chat_escalation", concurrency: int | None = None):
        self.chat, self.method = chat, method
        # requests in flight; a vLLM server batches concurrent requests, so this only changes wall time
        self.concurrency = max(1, concurrency if concurrency else DECIDE_CONCURRENCY)
        self._agents: dict[str, dict] = {}

    def agents(self) -> list[dict]:
        return list(self._agents.values())

    def params(self) -> list[str]:
        return []

    def _one(self, it):
        schema = {"type": "object", "additionalProperties": False, "required": ["answer", "reason"],
                  "properties": {"answer": {"type": "string", "enum": list(it["options"])},
                                 "reason": {"type": "string"}}}
        prompt = (f"{it['question']}\n\nContext:\n{it['state']}\n\nOptions:\n"
                  + "\n".join(f"- {k}: {v}" for k, v in it["options"].items())
                  + "\n\nAnswer with one option key and a one-sentence reason. Choose 'none' when no option fits.")
        try:
            data, agent = self.chat.ask_json(prompt, schema, raw_name(it["id"]))
            return it["id"], agent, {"answer": data.get("answer"), "p": None, "status": "ok", "method": self.method}
        except Exception as e:  # noqa: BLE001  a failed call leaves the item undecided, never guessed
            return it["id"], None, {"answer": None, "p": None, "status": "error", "method": self.method,
                                    "error": type(e).__name__}

    def decide(self, items):
        out = {}
        if self.concurrency == 1 or len(items) < 2:
            results = map(self._one, items)
        else:
            ex = cf.ThreadPoolExecutor(max_workers=min(self.concurrency, len(items)))
            try:
                results = list(ex.map(self._one, items))
            except BaseException:  # an interrupt: drop the queued calls instead of waiting for them all
                ex.shutdown(wait=False, cancel_futures=True)
                raise
            ex.shutdown()
        for iid, agent, res in results:
            if isinstance(agent, dict) and agent.get("id"):
                self._agents[agent["id"]] = agent
            out[iid] = res
        return out


def raw_name(item_id: str) -> str:
    """A stable file-name stem per decision item, so a second round of questions keeps the first round's raw
    replies (a counter restarted at 0 on every call and overwrote them)."""
    safe = "".join(c if c.isalnum() or c in "-." else "_" for c in item_id)[:60]
    return f"decide_{safe}_{hashlib.sha1(item_id.encode()).hexdigest()[:8]}"


class FileDecider:
    """Answers the host agent wrote into entities/decisions.json:
    {item id: {"answer": key, "term": the candidate's IRI as the request listed it, "reason": ...}}.

    Candidate keys (c1, c2, ...) are positions in this run's candidate list, which can change between runs
    (registry search order, re-indexing), so an answer that picks a candidate is applied only when it names
    the term, and that term is still a candidate (its key in this run is used). A relation answer is applied
    only to the term it was given for. A "none" that lists the candidates it rejected (`rejected`: [IRI, ...],
    always written for recorded model decisions) is applied only while every current candidate is among them:
    a new candidate is asked about. A "none" without `rejected` covers the candidates of the request it
    answered (`asked`: item id -> the candidate IRIs of the last request file); once applied, that scope is
    kept in `scopes` (entities/decision_scopes.json), so a later, larger request does not widen it. With
    no request on record, an unscoped "none" is not applied. Anything else stays open and is asked again."""

    def __init__(self, path: Path, keep_method: bool = False, asked: dict | None = None, scopes: dict | None = None):
        self.asked = asked or {}
        self.scopes = scopes if scopes is not None else {}
        data = json.loads(path.read_text()) if path.exists() else {}
        self.keep_method = keep_method  # a replay of recorded model decisions keeps their method and p
        self._agents = data.pop("_agents", []) if keep_method and isinstance(data, dict) else []
        self.answers = data if isinstance(data, dict) else {}

    def agents(self) -> list[dict]:
        return list(self._agents)

    def params(self) -> list[str]:
        return []

    def decide(self, items):
        out = {}
        for it in items:
            a = self.answers.get(it["id"])
            if not isinstance(a, dict):
                continue
            ans = a.get("answer")
            cands = it.get("candidates")
            if cands is not None and ans == "none":
                scope = a.get("rejected") if isinstance(a.get("rejected"), list) else (
                    self.scopes.get(it["id"]) or self.asked.get(it["id"]))
                if scope is None or not set(cands.values()) <= set(scope):
                    continue  # a candidate the rejection never saw (or no scope at all): ask again
                if not isinstance(a.get("rejected"), list):
                    self.scopes[it["id"]] = sorted(scope)
            if cands is not None and ans != "none":
                by_term = {v: k for k, v in cands.items()}
                if a.get("term") not in by_term:
                    continue  # no term, or the term is no longer a candidate: ask again
                ans = by_term[a["term"]]
            if it.get("term") and a.get("term") != it["term"]:
                continue  # a relation answer for another term
            if ans in it["options"]:
                out[it["id"]] = ({"answer": ans, "p": a.get("p"), "status": "ok", "method": a.get("method") or "decider"}
                                 if self.keep_method else
                                 {"answer": ans, "p": None, "status": "ok", "method": "agent_decision"})
        return out


class Recording:
    """Wraps a model decider and keeps its answers with the term each was given for (a rejection with the
    candidates it covered), so they can be replayed (FileDecider(..., keep_method=True)) when grounding runs
    again without the model. Only the latest run's answer for an item is replayed: an item asked again and
    left undecided loses its earlier record."""

    def __init__(self, inner: Decider):
        self.inner = inner
        self.recorded: dict[str, dict] = {}
        self.asked: set[str] = set()

    def agents(self) -> list[dict]:
        return getattr(self.inner, "agents", list)()

    def params(self) -> list[str]:
        return getattr(self.inner, "params", list)()

    def decide(self, items):
        res = self.inner.decide(items)
        for it in items:
            self.asked.add(it["id"])
            d = res.get(it["id"]) or {}
            if d.get("status") != "ok" or not d.get("answer"):
                self.recorded.pop(it["id"], None)
                continue
            rec = {"answer": d["answer"], "method": d.get("method"), "p": d.get("p")}
            if it.get("candidates") is not None and d["answer"] != "none":
                rec["term"] = it["candidates"].get(d["answer"])
            elif it.get("candidates") is not None:
                rec["rejected"] = sorted(it["candidates"].values())
            elif it.get("term"):
                rec["term"] = it["term"]
            self.recorded[it["id"]] = rec
        return res

    def save(self, path: Path) -> None:
        old = json.loads(path.read_text()) if path.exists() else {}
        agents = {a["id"]: a for a in (old.pop("_agents", []) + self.agents()) if isinstance(a, dict) and a.get("id")}
        for k in self.asked:  # asked in this run: this run's answer (or none at all) replaces the earlier one
            old.pop(k, None)
        old.update(self.recorded)
        old["_agents"] = list(agents.values())
        path.write_text(json.dumps(old, indent=1, ensure_ascii=False))


class Escalating:
    """decider first; items it is unsure about (or fails on) go to `fallback` (a ChatDecider)."""

    def __init__(self, first: Decider, fallback: Decider | None):
        self.first, self.fallback = first, fallback

    def agents(self) -> list[dict]:
        return [x for d in (self.first, self.fallback) if d is not None for x in getattr(d, "agents", list)()]

    def params(self) -> list[str]:
        return [x for d in (self.first, self.fallback) if d is not None for x in getattr(d, "params", list)()]

    def decide(self, items):
        res = self.first.decide(items)
        unsure = [it for it in items if (res.get(it["id"]) or {}).get("status") != "ok"]
        if unsure and self.fallback is not None:
            for k, v in self.fallback.decide(unsure).items():
                if v.get("status") == "ok":
                    res[k] = v
        return res


def make(a, work: Path) -> tuple[ChatModel | None, Decider | None]:
    """Chat model and decider from CLI flags (or the environment), using local_llm's backends. Either may be
    None: the step then writes requests for the host agent instead of calling a model."""
    chat_name = getattr(a, "chat", None) or os.environ.get(ENV_CHAT)
    dec_name = getattr(a, "decider", None) or os.environ.get(ENV_DECIDER)
    if not chat_name and not dec_name:
        return None, None
    import local_llm
    backend = local_llm.make_backend(a)  # raises SystemExit when no backend is configured; callers decide
    a.work = work
    for k, v in (("attempts", 3), ("max_tokens", 16384), ("think", True), ("repair", 0)):
        if not hasattr(a, k) or getattr(a, k) is None:
            setattr(a, k, v)
    runner = local_llm.Runner(a, backend)
    conc = getattr(a, "concurrency", None)
    chat = RunnerChat(runner, chat_name, work) if chat_name else None
    decider = None
    if dec_name:
        if callable(getattr(backend, "batch", None)):  # orcd-llm: SystemOne decision models with probabilities
            decider = OrcdDecider(backend, dec_name, work, getattr(a, "threshold", None))
        else:  # openai / anthropic: the named decision model answers the same choice questions, enum-constrained
            decider = ChatDecider(RunnerChat(runner, dec_name, work), method="decider", concurrency=conc)
    if chat is not None:
        decider = (Escalating(decider, ChatDecider(chat, concurrency=conc)) if decider
                   else ChatDecider(chat, "chat_escalation", conc))
    return chat, decider
