#!/usr/bin/env python3
"""Run paper-kg's model steps on a local open-model server instead of the host agent.

The host agent normally reads the paper and writes the fragments (SKILL.md steps 2, 3, 5, 7).
This driver gives the same prompts to a local chat model with schema-constrained output, writes
the same fragment files, and then lets the same scripts verify them. Nothing is trusted because a
model wrote it: quotes are still located by `verify_quotes.py`, arithmetic is still done by
`run_checks.py`, the graph still has to pass SHACL.

Backends
  orcd    MIT ORCD/Engaging via the orcd-llm client (`orcd_llm.py ask --json-schema`, `batch`):
          chat models (muse-glimmer-bf16, gemma4, qwen4, qwen3.8) and SystemOne models (clef, clef-flash for
          decisions; clairic, clairic-flash for typed extraction). Path: --orcd-llm or $ORCD_LLM.
  openai  any OpenAI-compatible server with structured outputs (vLLM, SGLang): --base-url or
          $PAPER_KG_LLM_BASE_URL, key in $PAPER_KG_LLM_API_KEY. Chat steps only.
  anthropic  the Anthropic Messages API (remote) through the official SDK, structured JSON output.
          The model must be named (--chat or $PAPERKG_CHAT_MODEL); refused in confidential mode
          unless $PAPERKG_ALLOW_REMOTE_CONFIDENTIAL=1. Chat steps only.

Steps (each writes the files the matching prompt describes; run `status.py WORK` between them)
    python scripts/local_llm.py check                         # backend reachable, servers running
    python scripts/local_llm.py classify WORK                 # prompts/classify_study.md -> profile.json
    python scripts/local_llm.py flow WORK [--passes A,B,C,D,E] # step 0 id plan + passes A-E (+ links)
    python scripts/local_llm.py flow WORK --passes D          # rerun one failed pass (status.py names it)
    python scripts/local_llm.py links WORK                    # re-resolve extractions/_pending_links.json
    python scripts/run.py verify WORK                         # merge, verify quotes, sentence coverage
    python scripts/local_llm.py gap WORK                      # prompts/extract_gaps.md on uncited Methods sentences
    python scripts/run.py verify WORK
    python scripts/local_llm.py requote WORK                  # re-extract quotes of dropped records
    python scripts/local_llm.py s1check WORK                  # SystemOne cross-checks -> checks/_s1_checks.json
    python scripts/local_llm.py assess WORK                   # prompts/assess_gaps.md -> checks/*.json
    python scripts/run.py audit WORK
    python scripts/local_llm.py review WORK --chat gemma4     # prompts/judge_review.md, a different model
    python scripts/run.py audit WORK

Outputs that a model wrote are files; this driver prints counts and paths, never their text, so a
confidential manuscript can be processed without its content entering the host agent's context.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import copy
import hashlib
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
from pkglib import CAPTURED_CHILD_ENV, CONFIDENTIAL_ENV, GEN_DIR, analytic_study, confidential, load_state, mark_pass, mark_stage, now_iso, org_tokens, read_json, redact, write_json  # noqa: E402

PY = sys.executable
PROMPTS = ROOT / "prompts"
SCHEMA = read_json(GEN_DIR / "paper_kg.schema.json")
DEFS = SCHEMA["$defs"]
# "unknown" marks an unclassified claim from an old fragment (merge.py); a model never chooses it
if "unknown" in (DEFS.get("ClaimOrigin") or {}).get("enum", []):
    DEFS["ClaimOrigin"]["enum"].remove("unknown")

# pass -> (fragment stem, top-level keys it writes, extra prompt files)
PASSES = {
    "A": ("10_design", ["study_designs", "populations", "eligibility_criteria", "groups", "sample_sets", "statements",
                                 "organizations", "grants"], []),
    "B": ("20_methods", ["materials", "variables", "process_steps", "parameters", "software", "datasets", "assumptions"],
          []),
    "C": ("30_analyses", ["analyses"], []),
    "D": ("40_results", ["results"], ["read_figure.md"]),
    "E": ("50_argument", ["research_questions", "hypotheses", "claims", "limitations", "evidence_links"], []),
    # F reads one figure per request (figure_pass), not through run_pass
    "F": ("45_figures", ["figures", "results"], ["read_figure.md"]),
}
# record types every empirical paper has at least one of (an empty pass is a failed read, not a finding)
NONEMPTY = {"A": ["study_designs", "sample_sets"], "B": ["variables", "process_steps"], "C": ["analyses"],
            "D": ["results"], "E": ["claims"]}
OWNERS = {"A": ["grp:", "ss:", "pop:", "crit:", "sd:", "org:a", "grant:a"], "B": ["mat:", "var:", "step:", "par:", "sw:", "ds:", "asm:"],
          "C": ["an:"], "D": ["R", "sv:"], "E": ["RQ", "H", "C", "L", "link:"]}
# an analytic study (pkglib.analytic_study: every design type of the confirmed profile theoretical_derivation or
# numerical_verification) has no sampled units and may have no statistical analysis: those record types are not
# required of it. The decision is made from the design types alone (the graph is what the passes are writing); a pass
# that then returns none of them prints a warning (relaxed_empty), and the audit's checks compare the classification
# with the finished graph (run_checks design_classification_consistent).
ANALYTIC_OPTIONAL = {"sample_sets", "analyses"}


def nonempty_keys(p: str, w: Path) -> list[str]:
    keys = NONEMPTY.get(p, [])
    if analytic_study(w):
        keys = [k for k in keys if k not in ANALYTIC_OPTIONAL]
    return keys


def relaxed_empty(p: str, required: list[str], dest: Path) -> list[str]:
    """Record types NONEMPTY requires of pass p that the analytic rule relaxed (absent from `required`) and that the
    written fragment holds none of; each is printed as a warning (key names only)."""
    frag = read_json(dest, {}) or {}
    empty = [k for k in NONEMPTY.get(p, []) if k not in required and not frag.get(k)]
    for k in empty:
        print(f"warning: pass {p} returned no {k}; accepted because every confirmed design type is analytic "
              "(the audit's design_classification_consistent check compares that classification with the graph)")
    return empty


PLAN_KEYS = ["groups", "sample_sets", "variables", "process_steps", "analyses", "hypotheses", "research_questions"]
# Retry schedule after a failed or unparseable reply: a little more temperature each time breaks repetition
# loops (the pattern of allenai/olmocr's pipeline); the first attempt is deterministic.
TEMPERATURES = [0.0, 0.1, 0.3, 0.5]

# Rules added to every extraction prompt. The exact-copy / null wording follows allenai/ai2-scholarqa-lib's
# per-paper quote prompt: a sanctioned way to say "not in the paper" keeps the model from inventing a quote.
# Unlike that prompt, gaps ("...") are not allowed: paper-kg's verifiers match one contiguous passage.
LOCAL_RULES = """\
## Rules for this run (you are a local model; scripts check everything you write)

- Reply with ONE JSON object that matches the given schema. No prose outside it.
- Quotes: copy EXACT text from the attached full text (fulltext.md), character for character, 8-40
  words, including the number you extract. One contiguous passage: never join pieces with "..." and
  never repair hyphenation or line breaks (the verifier looks for the exact run of words).
  If the paper does not state something, OMIT the record or slot; never write NA, unknown or a guess.
- Put the block id (e.g. jats:b31) and page from the block header in each evidence item.
- Never write extraction_runs, agents, Turtle, IRIs or UUIDs; the driver adds provenance.
- Ids: use the id plan and the existing ids listed below; define only ids with your own prefixes.
"""


# ---------------------------------------------------------------- schema helpers


def _refs(node, out: set[str]) -> None:
    if isinstance(node, dict):
        r = node.get("$ref")
        if isinstance(r, str) and r.startswith("#/$defs/"):
            name = r.split("/")[-1]
            if name not in out:
                out.add(name)
                _refs(DEFS[name], out)
        for v in node.values():
            _refs(v, out)
    elif isinstance(node, list):
        for v in node:
            _refs(v, out)


def _strip(node):
    """Drop keywords grammar backends may not compile (format); keep enums, types, required, refs. A `label`
    is a name of at most 60 characters (shape I11), so the grammar caps it."""
    if isinstance(node, dict):
        out = {k: _strip(v) for k, v in node.items() if k not in ("format", "description", "title", "$id", "$schema",
                                                                 "metamodel_version")}
        lab = out.get("properties", {}).get("label") if isinstance(out.get("properties"), dict) else None
        if isinstance(lab, dict) and "string" in (lab.get("type") if isinstance(lab.get("type"), list) else [lab.get("type")]):
            lab["maxLength"] = 60
        return out
    if isinstance(node, list):
        return [_strip(v) for v in node]
    return node


def _no_evidence_id(defs: dict) -> dict:
    ev = defs.get("Evidence")
    if ev and "id" in ev.get("properties", {}):
        ev = copy.deepcopy(ev)
        ev["properties"].pop("id")
        ev["required"] = [r for r in ev.get("required", []) if r != "id"]
        defs["Evidence"] = ev
    return defs


def quoted(schema: dict) -> dict:
    """Evidence the model writes carries a quote (a table or figure pointer alone gets no verification status).
    Figure readings in pass D are the exception: a digitized value may have no printed text."""
    ev = (schema.get("$defs") or {}).get("Evidence")
    if ev:
        ev["required"] = sorted(set(ev.get("required", [])) | {"quote"})
        ev["properties"]["quote"] = {"type": "string", "minLength": 3}
    return schema


def sub_schema(keys: list[str], extra: dict | None = None, nonempty: list[str] | None = None) -> dict:
    """The PaperKG JSON Schema restricted to some top-level keys (plus extra properties), with only the
    $defs those keys reach. Every key is required and arrays are not nullable: with optional keys a
    grammar-constrained model can (and does) stop at `{}`. Keys in `nonempty` need at least one record."""
    props = {}
    for k in keys:
        p = copy.deepcopy(SCHEMA["properties"][k])
        if isinstance(p.get("type"), list) and "array" in p["type"]:
            p["type"] = "array"
            if k in (nonempty or []):
                p["minItems"] = 1
        props[k] = p
    props.update(extra or {})
    used: set[str] = set()
    _refs(props, used)
    defs = {k: copy.deepcopy(DEFS[k]) for k in sorted(used)}
    # Records read from the paper carry a quote (contract rule 1): the grammar must not let the model skip it.
    for k in keys:
        if k in NO_QUOTE_KEYS:
            continue
        item = (SCHEMA["properties"][k].get("items") or {}).get("$ref", "").split("/")[-1]
        d = defs.get(item)
        if d and "evidence" in d.get("properties", {}):
            ev = d["properties"]["evidence"]
            ev["type"] = "array"
            ev["minItems"] = 1
            d["required"] = sorted(set(d.get("required", [])) | {"evidence", "extraction_method", "label"})
    return _strip({"type": "object", "additionalProperties": False, "properties": props, "required": list(props),
                   "$defs": _no_evidence_id(defs)})


# records that may state an absence (computed, with searched sections) rather than quote the paper
NO_QUOTE_KEYS = {"negative_facts", "checklist_assessments", "findings"}


def compact(kg: dict) -> dict:
    """Records for a prompt: bookkeeping slots removed (the model cites ids and quotes, not provenance)."""
    drop = {"generated_by", "verification", "match_offset", "text_norm", "verified_quote", "source_version"}

    def walk(x):
        if isinstance(x, dict):
            return {k: walk(v) for k, v in x.items() if k not in drop and v not in (None, [], {})}
        if isinstance(x, list):
            return [walk(v) for v in x]
        return x
    return walk({k: v for k, v in kg.items() if k not in ("extraction_runs", "agents", "references", "sections",
                                                          "document_versions")})


def enum_values(name: str) -> list[str]:
    d = DEFS.get(name, {})
    return list(d.get("enum") or [])


# ---------------------------------------------------------------- backends


class LLMError(RuntimeError):
    """A model call that gave no usable reply. `kind` is a short fixed category written by this code (never text
    from the paper or the model), so confidential mode can still say why a step failed."""

    def __init__(self, msg: str = "", kind: str = ""):
        super().__init__(msg)
        self.kind = kind


# fixed phrases of the orcd_llm client's own fatal errors -> category (the client never quotes model output).
# Only the last stderr line is matched: that is the client's fatal message; earlier lines are progress logs.
CLIENT_ERRORS = [("whole input in one request", "input-over-budget"), ("reply that is not JSON", "not-json-or-cut-off"),
                 ("returned invalid JSON", "not-json"), ("is not up", "server-unreachable"),
                 ("not healthy", "server-unreachable"), ("never answered", "server-unreachable"),
                 ("no socket in time", "server-unreachable"), ("stopped before the server came up", "server-unreachable")]
FINISH_REASONS = {"length", "content_filter", "tool_calls", "abort"}


def client_error_kind(stderr: str, code: int) -> str:
    lines = [ln for ln in stderr.strip().splitlines() if ln.strip()]
    last = lines[-1] if lines else ""
    return next((k for phrase, k in CLIENT_ERRORS if phrase in last), f"client-exit-{code}")


class Backend:
    name = "?"

    def chat_json(self, model: str, prompt: str, files: list[Path], schema: dict, schema_name: str, out: Path,
                  max_tokens: int, temperature: float, think: bool) -> dict:
        raise NotImplementedError

    def provenance(self, model: str, out: Path) -> dict:
        return {}


class OrcdBackend(Backend):
    """Shells out to orcd_llm.py; prompts and schemas go in private files, never on argv."""
    name = "orcd"

    def __init__(self, path: str | None):
        p = path or os.environ.get("ORCD_LLM")
        if not p:
            raise SystemExit("orcd backend: give --orcd-llm PATH/orcd_llm.py or set ORCD_LLM")
        self.path = Path(p).expanduser().resolve()
        if not self.path.is_file():
            raise SystemExit(f"orcd backend: {self.path} not found")

    def argv(self, *args: str) -> list[str]:
        head = [str(self.path)] if os.access(self.path, os.X_OK) else ["uv", "run", "--quiet", "--script", str(self.path)]
        return head + list(args)

    def run(self, *args: str, check: bool = True) -> subprocess.CompletedProcess:
        res = subprocess.run(self.argv(*args), capture_output=True, text=True)
        if check and res.returncode:
            # the client's own messages name debug files; they never quote model output
            raise LLMError(f"orcd_llm {args[0]} exited {res.returncode}: {res.stderr.strip()[-600:]}",
                           kind=client_error_kind(res.stderr, res.returncode))
        return res

    def chat_json(self, model, prompt, files, schema, schema_name, out, max_tokens, temperature, think):
        with tempfile.TemporaryDirectory(prefix="pkg-llm-", dir=out.parent) as tmp:
            os.chmod(tmp, 0o700)
            pf, sf = Path(tmp) / "prompt.txt", Path(tmp) / "schema.json"
            pf.write_text(prompt)
            sf.write_text(json.dumps(schema))
            args = ["ask", "-m", model, f"@{pf}", "--json-schema", str(sf), "--schema-name", schema_name,
                    "--provenance", "-o", str(out), "-q", "--pdf", "text", "--max-tokens", str(max_tokens),
                    "--temperature", str(temperature), "--share", "private"]
            for f in files:
                args += ["-f", str(f)]
            if think:
                args.append("--think")
            self.run(*args)
        return json.loads(out.read_text())

    def provenance(self, model, out):
        return read_json(out.with_name(out.name + ".provenance.json"), {}) or {}

    def batch(self, verb: str, models: str, spec_flag: str, spec: Path, inp: Path, out: Path,
              threshold: str | None) -> None:
        args = ["batch", "--verb", verb, "-i", str(inp), "-o", str(out), spec_flag, str(spec), "--pdf", "text",
                "--share", "private"]
        args += (["--cascade", models] if "," in models or threshold else ["-m", models])
        if threshold:
            args += ["--threshold", threshold]
        self.run(*args)


class OpenAIBackend(Backend):
    """Any OpenAI-compatible server with response_format json_schema. Text files and images (as image_url data
    URIs) come first and the instructions last, the order orcd_llm.py sends them in, so the same model served
    either way reads the same request."""
    name = "openai"

    def __init__(self, base_url: str | None):
        self.base = (base_url or os.environ.get("PAPER_KG_LLM_BASE_URL") or "").rstrip("/")
        if not self.base:
            raise SystemExit("openai backend: give --base-url or set PAPER_KG_LLM_BASE_URL")
        self.key = os.environ.get("PAPER_KG_LLM_API_KEY", "")

    def content(self, prompt: str, files: list[Path]) -> list[dict]:
        import base64
        parts = []
        for f in files:
            suf = f.suffix.lower()
            if suf in IMAGE_TYPES:
                data = base64.standard_b64encode(f.read_bytes()).decode()
                parts.append({"type": "image_url", "image_url": {"url": f"data:{IMAGE_TYPES[suf]};base64,{data}"}})
            elif suf in TEXT_TYPES:
                parts.append({"type": "text", "text": f"===== {f.name} =====\n{f.read_text(errors='replace')}"})
            else:  # the file name is ours (fulltext.md, figure crops), never paper text
                print(f"  openai: input {f.name} not sent (type {suf or 'none'} is not image or text)", file=sys.stderr)
        parts.append({"type": "text", "text": prompt})
        return parts

    def post(self, body: dict) -> dict:
        req = urllib.request.Request(f"{self.base}/chat/completions", data=json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {self.key}"} if self.key else {})})
        try:
            with urllib.request.urlopen(req, timeout=3600) as r:
                return json.loads(r.read())
        except OSError as e:
            raise LLMError(f"{self.base}: {e.__class__.__name__} {getattr(e, 'code', '')}",
                           kind=f"http-{getattr(e, 'code', '') or e.__class__.__name__}")

    def chat_json(self, model, prompt, files, schema, schema_name, out, max_tokens, temperature, think):
        try:
            content = self.content(prompt, files)
        except OSError as e:
            raise LLMError(f"input file unreadable: {e.__class__.__name__}", kind="input-unreadable")
        body = {"model": model, "messages": [{"role": "user", "content": content}], "max_tokens": max_tokens,
                "temperature": temperature,
                "response_format": {"type": "json_schema", "json_schema": {"name": schema_name, "schema": schema,
                                                                           "strict": True}},
                "chat_template_kwargs": {"enable_thinking": bool(think)}}
        try:
            reply = self.post(body)
        except LLMError as e:
            images = sum(1 for p in content if p.get("type") == "image_url")
            if not (images and e.kind == "http-400"):
                raise
            # a text-only model, or one with a lower image limit, refuses images: ask once more without them, so
            # the text is still read (the figures of this request are then unread: --figures 0 skips them up front)
            print(f"  openai: the server refused a request with {images} image(s) (HTTP 400); asking again without "
                  "images. A text-only model reads no figures: pass --figures 0 to skip them", file=sys.stderr)
            body["messages"][0]["content"] = [p for p in content if p.get("type") != "image_url"]
            reply = self.post(body)
        choice = reply["choices"][0]
        if choice.get("finish_reason") not in (None, "stop"):
            raise LLMError(f"reply ended with finish_reason={choice.get('finish_reason')} (raise --max-tokens?)",
                           kind="finish-" + (fr if (fr := choice.get("finish_reason")) in FINISH_REASONS else "other"))
        content = choice["message"].get("content") or ""
        try:
            data = json.loads(content)
        except json.JSONDecodeError:
            raise LLMError("reply is not JSON", kind="not-json")
        out.write_text(json.dumps(data, indent=1, ensure_ascii=False))
        os.chmod(out, 0o600)
        self._prov = {"backend": "openai", "base_url": self.base, "model": model,
                      "server_model": reply.get("model"), "date": now_iso()}
        return data

    def provenance(self, model, out):
        return getattr(self, "_prov", {})


# JSON Schema keywords structured outputs do not accept; the driver's own validator (merge.py) still checks them
_UNSUPPORTED = {"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength", "maxLength",
                "pattern", "minItems", "maxItems", "uniqueItems", "format", "title", "default", "examples"}
IMAGE_TYPES = {".png": "image/png", ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".gif": "image/gif",
               ".webp": "image/webp"}
TEXT_TYPES = (".md", ".txt", ".json", ".jsonl", ".csv", ".tsv")


def strict_schema(schema):
    """The schema as structured outputs take it: unsupported keywords dropped, every object closed. None when an
    object must stay open (additionalProperties true): such a reply is asked for as plain JSON and validated."""
    if isinstance(schema, list):
        out = [strict_schema(x) for x in schema]
        return None if any(x is None for x, y in zip(out, schema) if isinstance(y, (dict, list))) else out
    if not isinstance(schema, dict):
        return schema
    out = {}
    for k, v in schema.items():
        if k in _UNSUPPORTED:
            continue
        if k in ("properties", "$defs", "definitions"):
            sub = {kk: strict_schema(vv) for kk, vv in v.items()}
            if any(x is None for x in sub.values()):
                return None
            out[k] = sub
        elif isinstance(v, (dict, list)) and k != "enum" and k != "required" and k != "const":
            sub = strict_schema(v)
            if sub is None:
                return None
            out[k] = sub
        else:
            out[k] = v
    if out.get("type") == "object" or "properties" in out:
        if out.get("additionalProperties") not in (None, False):
            return None
        out["additionalProperties"] = False
    return out


class AnthropicBackend(Backend):
    """The Anthropic Messages API (official `anthropic` SDK) with structured JSON output.

    Credentials come from the SDK's own resolution (ANTHROPIC_API_KEY, or a signed-in profile); ANTHROPIC_BASE_URL
    is honored by the SDK. The model is whatever --chat / $PAPERKG_CHAT_MODEL names: this driver has no default.
    Text inputs (fulltext.md, JSON) go in as text, figure images as image blocks, PDFs as document blocks; the
    files come first and are marked for prompt caching, so the passes over one paper reuse them. Sampling
    temperature is not sent (current models reject it): a retry re-asks with the same settings."""
    name = "anthropic"

    def __init__(self):
        try:
            import anthropic
        except ImportError:
            raise SystemExit("anthropic backend: the `anthropic` package is not installed (pip install anthropic)")
        self.sdk = anthropic
        self.client = anthropic.Anthropic()
        self._prov = {}

    def content(self, prompt: str, files: list[Path]) -> list[dict]:
        import base64
        blocks = []
        for f in files:
            suf = f.suffix.lower()
            if suf in IMAGE_TYPES:
                blocks.append({"type": "image", "source": {"type": "base64", "media_type": IMAGE_TYPES[suf],
                                                           "data": base64.standard_b64encode(f.read_bytes()).decode()}})
            elif suf == ".pdf":
                blocks.append({"type": "document", "source": {"type": "base64", "media_type": "application/pdf",
                                                              "data": base64.standard_b64encode(f.read_bytes()).decode()}})
            elif suf in TEXT_TYPES:
                blocks.append({"type": "text", "text": f"===== {f.name} =====\n{f.read_text(errors='replace')}"})
            else:  # the file name is ours (fulltext.md, figure crops), never paper text
                print(f"  anthropic: input {f.name} not sent (type {suf or 'none'} is not image, PDF or text)",
                      file=sys.stderr)
        if blocks:
            blocks[-1]["cache_control"] = {"type": "ephemeral"}
        blocks.append({"type": "text", "text": prompt})
        return blocks

    def chat_json(self, model, prompt, files, schema, schema_name, out, max_tokens, temperature, think):
        sdk = self.sdk
        strict = strict_schema(schema)
        text = prompt if strict is not None else (prompt + "\n\nReply with one JSON object only, matching this "
                                                  "JSON Schema:\n```json\n" + json.dumps(schema) + "\n```")
        kw = {"model": model, "max_tokens": max_tokens,
              "messages": [{"role": "user", "content": self.content(text, files)}]}
        if strict is not None:
            kw["output_config"] = {"format": {"type": "json_schema", "schema": strict}}
        if think:
            kw["thinking"] = {"type": "adaptive"}
        try:
            with self.client.messages.stream(**kw) as stream:
                msg = stream.get_final_message()
        except sdk.BadRequestError as e:
            body = e.body if isinstance(getattr(e, "body", None), dict) else {}
            err = body.get("error") if isinstance(body.get("error"), dict) else {}
            raise LLMError(f"anthropic: request rejected ({e.status_code}, {err.get('type') or 'no error type'}); e.g. "
                           "an unknown model, a prompt too long for it, or a schema structured outputs do not accept",
                           kind=f"rejected-{e.status_code}")
        except sdk.APIStatusError as e:
            raise LLMError(f"anthropic: API error {e.status_code}", kind=f"api-{e.status_code}")
        except sdk.APIConnectionError as e:
            raise LLMError(f"anthropic: connection failed ({e.__class__.__name__})", kind="connection")
        if msg.stop_reason == "refusal":
            raise LLMError("anthropic: the model declined the request (stop_reason refusal)", kind="refusal")
        if msg.stop_reason == "max_tokens":
            raise LLMError("reply ended at max_tokens (raise --max-tokens?)", kind="finish-length")
        reply = next((b.text for b in msg.content if getattr(b, "type", "") == "text"), "")
        reply = re.sub(r"^```(?:json)?\s*|\s*```$", "", reply.strip())
        try:
            data = json.loads(reply)
        except json.JSONDecodeError:
            raise LLMError("reply is not JSON", kind="not-json")
        out.write_text(json.dumps(data, indent=1, ensure_ascii=False))
        os.chmod(out, 0o600)
        usage = getattr(msg, "usage", None)
        self._prov = {"backend": "anthropic", "model": model, "server_model": getattr(msg, "model", None),
                      "date": now_iso(), "structured_output": strict is not None,
                      "usage": {k: getattr(usage, k, None) for k in ("input_tokens", "output_tokens",
                                                                     "cache_read_input_tokens")} if usage else None}
        return data

    def provenance(self, model, out):
        return self._prov


REMOTE_BACKENDS = {"anthropic"}
ALLOW_REMOTE_ENV = "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL"
LOCAL_HOSTS_ENV = "PAPERKG_LOCAL_LLM_HOSTS"  # extra hosts (or ".domain" suffixes) that count as on-cluster


def endpoint_is_local(url: str | None) -> bool:
    """Whether an OpenAI-compatible endpoint keeps the manuscript on this machine or cluster: a loopback or
    private-network address, a bare cluster node name (node1234), or a host listed in $PAPERKG_LOCAL_LLM_HOSTS
    (comma-separated names, or suffixes starting with "."). Anything else is a remote provider."""
    import ipaddress
    from urllib.parse import urlparse
    host = (urlparse(url or "").hostname or "").lower()
    if not host:
        return False
    if host == "localhost":
        return True
    try:
        ip = ipaddress.ip_address(host)
        return ip.is_loopback or ip.is_private
    except ValueError:
        pass
    if re.fullmatch(r"node\d+", host):
        return True
    for h in (x.strip().lower() for x in os.environ.get(LOCAL_HOSTS_ENV, "").split(",") if x.strip()):
        if host == h.lstrip(".") or (h.startswith(".") and host.endswith(h)):
            return True
    return False


def is_remote(a) -> bool:
    kind = backend_kind(a)
    if kind == "openai":
        return not endpoint_is_local(a.base_url or os.environ.get("PAPER_KG_LLM_BASE_URL"))
    return kind in REMOTE_BACKENDS


def remote_allowed() -> bool:
    """A remote API sends the manuscript off the machine. In confidential mode that needs an explicit override."""
    return not confidential() or os.environ.get(ALLOW_REMOTE_ENV, "").strip().lower() in ("1", "true", "yes")


def ground(schema: dict, w: Path) -> dict:
    """Evidence pointers may only name this paper's document versions, tables and figures: the prompts' examples
    (dv:user_pdf, table1) are otherwise copied verbatim."""
    ev = (schema.get("$defs") or {}).get("Evidence")
    if not ev:
        return schema
    schema = copy.deepcopy(schema)
    props = schema["$defs"]["Evidence"]["properties"]
    comp = read_json(w / "extractions" / "02_components.json", {}) or {}
    for slot, ids in (("source_version", doc_versions(w)),
                      ("table", [t["id"] for t in comp.get("tables", []) if t.get("id")]),
                      ("figure", [f["id"] for f in comp.get("figures", []) if f.get("id")])):
        if slot in props:
            props[slot] = {"anyOf": [{"type": "null"}, {"type": "string", "enum": ids}]} if ids else {"type": "null"}
    return schema


def backend_kind(a) -> str:
    return a.backend or ("openai" if (a.base_url or os.environ.get("PAPER_KG_LLM_BASE_URL")) and not
                         (a.orcd_llm or os.environ.get("ORCD_LLM")) else "orcd")


def resolve_model(a) -> None:
    """--chat, else $PAPERKG_REVIEW_MODEL (review) / $PAPERKG_CHAT_MODEL, else the orcd-llm alias default for the
    local backends. A remote backend has no default: the model is always named by the caller."""
    if not hasattr(a, "chat") or a.chat:
        return
    env = {"review": "PAPERKG_REVIEW_MODEL", "entities": "PAPERKG_ENTITY_CHAT"}.get(a.cmd, "PAPERKG_CHAT_MODEL")
    a.chat = os.environ.get(env) or None
    if a.chat is None and backend_kind(a) not in REMOTE_BACKENDS:
        a.chat = a.local_default
    if not a.chat:
        raise SystemExit(f"{a.cmd}: no model named: give --chat MODEL or set ${env}")


def make_backend(a) -> Backend:
    kind = backend_kind(a)
    if is_remote(a) and not remote_allowed():
        raise SystemExit(f"{kind} backend refused in confidential mode: it sends the manuscript to an external API "
                         f"(an openai endpoint counts as local only on loopback, a private address, a cluster node or "
                         f"a host in ${LOCAL_HOSTS_ENV}). "
                         f"Use the orcd backend, or set {ALLOW_REMOTE_ENV}=1 if the data owner has agreed to that "
                         "provider's terms for this manuscript.")
    if kind == "anthropic":
        return AnthropicBackend()
    return OrcdBackend(a.orcd_llm) if kind == "orcd" else OpenAIBackend(a.base_url)


# ---------------------------------------------------------------- provenance -> agent + run


def agent_record(backend: Backend, model: str, prov: dict) -> dict:
    """An Agent naming the model that wrote a fragment: repository and pinned revision when the backend reports
    them (orcd-llm's provenance file), else the served model name. Nothing is guessed."""
    m = (prov.get("models") or {}).get(model) or {}
    rec = {"id": f"agent:llm-{re.sub(r'[^A-Za-z0-9.-]', '-', model)}", "label": f"{model} ({backend.name})"[:60],
           "agent_kind": "language_model"}
    name = m.get("hf_repo") or prov.get("server_model") or prov.get("model")
    if name:
        rec["name"] = name
    if m.get("sha"):
        rec["version"] = m["sha"]
    notes = {k: m[k] for k in ("image", "engine") if m.get(k)}
    if notes:
        rec["notes"] = json.dumps(notes, sort_keys=True)
    return rec


def drop_evidence_ids(x) -> None:
    """Evidence items get deterministic ids from their parent at merge; model-chosen ones collide across records."""
    if isinstance(x, dict):
        for e in x.get("evidence") or []:
            if isinstance(e, dict):
                e.pop("id", None)
        for v in x.values():
            drop_evidence_ids(v)
    elif isinstance(x, list):
        for v in x:
            drop_evidence_ids(v)


def short_labels(x) -> None:
    """Safety net for backends without maxLength: a label is a name; cut at a word boundary to <= 60 chars."""
    if isinstance(x, dict):
        lab = x.get("label")
        if isinstance(lab, str) and len(lab) > 60:
            x["label"] = lab[:60].rsplit(" ", 1)[0].rstrip(" ,;:-") or lab[:60]
        for v in x.values():
            short_labels(v)
    elif isinstance(x, list):
        for v in x:
            short_labels(v)


def _num_strings(v) -> list[str]:
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return []
    out = {repr(v), str(v)}
    if float(v).is_integer():
        out.add(str(int(v)))
    return [x for x in out if x]


def inherit_value_evidence(frag: dict) -> int:
    """A StatisticValue inside a record without its own evidence takes the parent's quote that contains its
    raw text (or its number). verify_quotes.py still requires the number to occur in that quote."""
    n = 0
    for recs in frag.values():
        for r in recs if isinstance(recs, list) else []:
            if not isinstance(r, dict) or not r.get("evidence"):
                continue
            for v in r.get("values") or []:
                if not isinstance(v, dict) or v.get("evidence"):
                    continue
                raw = (v.get("raw_text") or "").strip()
                pick = [e for e in r["evidence"] if raw and raw in (e.get("quote") or "")]
                if not pick:
                    pick = [e for e in r["evidence"] if any(x in (e.get("quote") or "") for x in _num_strings(v.get("value")))]
                if pick:
                    v["evidence"] = [dict(e) for e in pick[:1]]
                    n += 1
    return n


def stamp(frag: dict, run_id: str, label: str, stage: str, agent: dict, used: list[str], started: str) -> dict:
    frag = {k: v for k, v in frag.items() if v not in (None, [], {})}
    drop_evidence_ids(frag)
    short_labels(frag)
    inherit_value_evidence(frag)
    frag["extraction_runs"] = [{"id": run_id, "label": label[:60], "stage": stage, "started_at": started,
                                "ended_at": now_iso(), "associated_agent": [agent["id"]], "used": used}]
    frag["agents"] = [agent]
    return frag


# ---------------------------------------------------------------- work-dir context


def doc_versions(w: Path) -> list[str]:
    """The document versions evidence may name: those that hold blocks in the parsed corpus (what verify_quotes
    matches against), else those the source fragments record (00_metadata for a user PDF, 01_sources for fetched
    versions), else dv:jats. Reading 01_sources alone left a PDF-only paper with dv:jats as its only allowed
    version, so every quote named a version the paper does not have."""
    doc = read_json(w / "parsed" / "document.json", {}) or {}
    doc = doc if isinstance(doc, dict) else {}
    seen: list[str] = []
    # segment.py writes the corpus's versions; scan the blocks only when that list is absent. Supplement blocks
    # carry their SupplementItem id (supp:N), which is not a DocumentVersion, so only dv: ids are offered.
    for v in doc.get("versions") or [b.get("version") for b in doc.get("blocks", [])]:
        if isinstance(v, str) and v.startswith("dv:") and v not in seen:
            seen.append(v)
    if seen:
        return seen
    for f in ("00_metadata.json", "01_sources.json"):
        for v in (read_json(w / "extractions" / f, {}) or {}).get("document_versions", []):
            if v.get("id") and v["id"] not in seen:
                seen.append(v["id"])
    return seen or ["dv:jats"]


def existing_ids(w: Path) -> str:
    """Ids the ingest already minted (figures, tables, equations, references, versions, statements)."""
    lines = []
    for f in sorted((w / "extractions").glob("0*.json")):
        d = read_json(f, {}) or {}
        for k, v in d.items():
            if isinstance(v, list) and v and isinstance(v[0], dict) and k not in ("extraction_runs", "agents"):
                ids = [r.get("id") for r in v if r.get("id")]
                if k in ("figures", "tables", "equations", "statements", "document_versions"):
                    lines.append(f"- {k}: " + "; ".join(f"{r.get('id')} = {(r.get('label') or '')[:50]}" for r in v))
                elif ids:
                    lines.append(f"- {k}: {ids[0]} ... {ids[-1]} ({len(ids)})")
    return "\n".join(lines)


def prompt_text(*names: str) -> str:
    return "\n\n".join((PROMPTS / n).read_text() for n in names)


READABLE = (".png", ".jpg", ".jpeg", ".webp")


def readable_image(w: Path, p: Path) -> Path:
    """A PNG copy of a TIFF/GIF/BMP graphic (cached in parsed/figures/), so the model gets a format it reads."""
    if p.suffix.lower() in READABLE:
        return p
    out = w / "parsed" / "figures" / f"{p.name}.png"
    if not out.exists():
        from PIL import Image

        out.parent.mkdir(parents=True, exist_ok=True)
        with Image.open(p) as im:
            im.convert("RGB").save(out)
    return out


def figure_files(w: Path, limit: int) -> list[Path]:
    """Every image of the paper: each figure's image (the publisher's graphic when acquired, else the PDF crop),
    then every page of every image supplement (parsed/supplements.json)."""
    comp = read_json(w / "extractions" / "02_components.json", {}) or {}
    figs = [w / f["image_path"] for f in comp.get("figures", []) if f.get("image_path") and (w / f["image_path"]).exists()]
    if not figs:
        figs = sorted(p for p in (w / "parsed" / "figures").glob("*") if p.suffix.lower() in READABLE)
    sup = read_json(w / "parsed" / "supplements.json", {}) or {}
    figs += [w / pg["path"] for s in sup.get("supplements", []) if s.get("status") == "image"
             for pg in s.get("pages", []) if (w / pg["path"]).exists()]
    figs = [readable_image(w, p) for p in dict.fromkeys(figs)]
    if 0 <= limit < len(figs):
        print(f"  pass D: attaching {limit} of {len(figs)} figure images (--figures); the rest are not read in this pass",
              file=sys.stderr)
        return figs[:limit]
    return figs


def uncovered_images(w: Path, limit: int) -> list[Path]:
    """The images pass F does not read (supplement pages, and the parsed/figures fallback when no figure record has
    an image): pass D keeps attaching these when F runs, so no image goes unread."""
    covered = {readable_image(w, t["image"]) for t in figure_targets(w)}
    rest = [p for p in figure_files(w, -1) if p not in covered]
    return rest[:limit] if 0 <= limit < len(rest) else rest


def d_images(a, w: Path) -> list[Path]:
    """Pass D's images: every image without pass F, only the ones F does not cover with it."""
    if not a.figures:
        return []
    return uncovered_images(w, a.figures) if getattr(a, "figure_pass", False) else figure_files(w, a.figures)


def validate(frag_path: Path, w: Path) -> list[str]:
    # the validator's full messages go back to the local model for repair and are never echoed: captured here with
    # the confidential console switch off for this one child (counts-only output would leave nothing to repair)
    res = subprocess.run([PY, str(HERE / "merge.py"), "--validate-only", str(frag_path), str(w)], capture_output=True,
                         text=True, env={**os.environ, CONFIDENTIAL_ENV: "0", CAPTURED_CHILD_ENV: "1"})
    return [ln for ln in res.stdout.splitlines() if ln.startswith(("schema:", "dangling:", "label:"))]


def contract_problems(frag: dict) -> list[str]:
    """Contract rules the JSON Schema cannot express (from the shapes): a result names the analysis that produced
    it or says why none is described (I7)."""
    out = []
    for r in frag.get("results") or []:
        for v in (r.get("values") or []) if isinstance(r, dict) else []:
            if isinstance(v, dict) and not v.get("evidence"):
                out.append(f"contract: results:{r.get('id')}/values/{v.get('id')}: a value needs its own evidence "
                           "(a table value: its cell and the cell's exact text)")
        if isinstance(r, dict) and not r.get("produced_by") and not r.get("rationale"):
            out.append(f"contract: results:{r.get('id')}: set produced_by (the analysis id from the id plan) or, if "
                       "the paper describes no analysis for it, a rationale saying so")
    return out


def record_ids(frag: dict) -> set[str]:
    return {r["id"] for v in frag.values() if isinstance(v, list) for r in v if isinstance(r, dict) and r.get("id")}


def retains(before: dict, after: dict, minimum: float = 0.9) -> bool:
    """A repair must not silently drop content (cf. allenai/asta-theorizer's jsonRepairLooksSane): it keeps at
    least `minimum` of the record ids, unless the error list itself named the missing ones."""
    b = record_ids(before)
    return not b or len(b & record_ids(after)) / len(b) >= minimum


# ---------------------------------------------------------------- the core call: ask, check, repair


class Runner:
    def __init__(self, a, backend: Backend):
        self.a, self.backend = a, backend

    def ask(self, model: str, prompt: str, files: list[Path], schema: dict, name: str, out: Path,
            max_tokens: int | None = None) -> tuple[dict, dict]:
        out.parent.mkdir(parents=True, exist_ok=True)
        if getattr(self.a, "work", None) is not None:
            schema = ground(schema, self.a.work)
        last = None
        tried = 0
        for attempt, temp in enumerate(TEMPERATURES[: max(1, self.a.attempts)]):
            tried = attempt + 1
            try:
                data = self.backend.chat_json(model, prompt, files, schema, name, out, max_tokens or self.a.max_tokens,
                                              temp, self.a.think)
                return data, self.backend.provenance(model, out)
            except (LLMError, json.JSONDecodeError) as e:
                last = e
                print(f"  {name}: attempt {attempt + 1} failed (...{redact(e)[-300:]})", file=sys.stderr)
                if getattr(e, "kind", "") == "input-over-budget":
                    break  # the same input is over budget at any temperature; the caller may split it
        raise LLMError(f"{name}: no valid reply after {tried} attempt(s): {last}",
                       kind=getattr(last, "kind", "") or type(last).__name__)

    def fragment(self, w: Path, model: str, base_prompt: str, files: list[Path], schema: dict, name: str,
                 dest: Path, run_id: str, label: str, stage: str, split=None) -> dict:
        """Ask for a fragment, stamp provenance, write it, validate, and repair with the validator's errors."""
        raw_dir = w / "llm"
        started = now_iso()
        data, prov = self.ask(model, base_prompt, files, schema, name, raw_dir / f"{dest.stem}.raw.json")
        agent = agent_record(self.backend, model, prov)
        side = split(data) if split else None
        frag = stamp(data, run_id, label, stage, agent, doc_versions(w), started)
        write_json(dest, frag)
        errs = validate(dest, w) + contract_problems(frag)
        for r in range(self.a.repair):
            if not errs:
                break
            print(f"  {dest.name}: {len(errs)} validation problem(s); repair round {r + 1}", file=sys.stderr)
            body = {k: v for k, v in frag.items() if k not in ("extraction_runs", "agents")}
            fix_prompt = (base_prompt + "\n\n## Repair\n\nYour previous reply is below. The validator reported the "
                          "problems listed after it. Return the COMPLETE corrected object: fix only what the "
                          "problems name, keep every other record unchanged, never invent ids or quotes. A "
                          "'dangling' reference names an id no fragment defines: if the id has one of YOUR "
                          "prefixes, add the record it names (with a verbatim quote from the paper); otherwise "
                          "change the reference to an id from the id plan or existing ids, or remove it.\n\n"
                          "### Previous reply\n```json\n" + json.dumps(body, ensure_ascii=False) + "\n```\n\n"
                          "### Problems\n" + "\n".join(f"- {e}" for e in errs[:80]))
            fixed, prov = self.ask(model, fix_prompt, files, schema, name, raw_dir / f"{dest.stem}.repair{r + 1}.json")
            if split:
                side = split(fixed)
            if not retains(body, fixed):
                print(f"  {dest.name}: repair dropped >10% of records; kept the previous version", file=sys.stderr)
                break
            frag = stamp(fixed, run_id, label, stage, agent, doc_versions(w), started)
            write_json(dest, frag)
            errs = validate(dest, w) + contract_problems(frag)
        n = sum(len(v) for k, v in frag.items() if isinstance(v, list) and k not in ("extraction_runs", "agents"))
        print(f"{dest.relative_to(w)}: {n} record(s); {len(errs)} validation problem(s) left")
        return {"fragment": str(dest), "records": n, "problems": len(errs), "side": side}


# ---------------------------------------------------------------- steps


def cmd_check(a) -> int:
    b = make_backend(a)
    if isinstance(b, OrcdBackend):
        res = b.run("models", check=False)
        print(res.stdout.strip() or res.stderr.strip()[-800:])
        st = b.run("status", check=False)
        print(st.stdout.strip() or st.stderr.strip()[-800:])
        help_ = b.run("ask", "-h", check=False).stdout
        if "--json-schema" not in help_:
            print("this orcd_llm.py has no `ask --json-schema`; update the orcd-llm checkout")
            return 1
    elif isinstance(b, AnthropicBackend):
        model = os.environ.get("PAPERKG_CHAT_MODEL")
        if not model:
            print("anthropic: SDK importable; set PAPERKG_CHAT_MODEL (or pass --chat to each step) to check a model")
            return 0
        try:
            m = b.client.models.retrieve(model)
            print(f"anthropic: model {m.id} available")
        except (b.sdk.APIStatusError, b.sdk.APIConnectionError) as e:
            print(f"anthropic: cannot retrieve model {model}: {e.__class__.__name__}")
            return 1
    else:
        try:
            with urllib.request.urlopen(f"{b.base}/models", timeout=30) as r:
                print("models:", [m.get("id") for m in json.loads(r.read()).get("data", [])])
        except OSError as e:
            print(f"{b.base}: {e}")
            return 1
    return 0


def cmd_classify(a) -> int:
    w = a.work
    runner = Runner(a, make_backend(a))
    prof = read_json(w / "extractions" / "profile.json", {}) or {}
    profiles = sorted(p.stem for p in (ROOT / "references" / "profiles").glob("*.yaml"))
    schema = {"type": "object", "additionalProperties": False, "required": ["profiles", "design_types", "rationale"],
              "properties": {
                  "profiles": {"type": "array", "items": {"type": "string", "enum": profiles}, "minItems": 1},
                  "design_types": {"type": "array", "items": {"type": "string", "enum": enum_values("DesignType")},
                                   "minItems": 1},
                  "rationale": {"type": "array", "items": {
                      "type": "object", "additionalProperties": False, "required": ["for", "quote"],
                      "properties": {"for": {"type": "string"}, "quote": {"type": "string"},
                                     "block_id": {"type": "string"}}}}}}
    prompt = (prompt_text("classify_study.md") + "\n\n" + LOCAL_RULES +
              "\n## Draft profile (cue counts are hints, not decisions)\n```json\n" +
              json.dumps({k: prof.get(k) for k in ("candidates", "proposed_profiles") if k in prof})[:20000] +
              "\n```\nReply with profiles, design_types and one rationale entry (verbatim quote) per item. "
              "Do not run scripts; the driver does.")
    data, prov = runner.ask(a.chat, prompt, [w / "parsed" / "fulltext.md"], schema, "profile",
                            w / "llm" / "profile.raw.json", 4096)
    prof.update(status="confirmed", profiles=data["profiles"], design_types=data["design_types"],
                rationale=data["rationale"], confirmed_by=agent_record(runner.backend, a.chat, prov), confirmed_at=now_iso())
    write_json(w / "extractions" / "profile.json", prof)
    print(f"profile: {data['profiles']} designs {data['design_types']}")
    return subprocess.call([PY, str(HERE / "select_checklists.py"), "select", str(w)])


def cmd_glyphs(a) -> int:
    """Read each glyph the PDF text layer could not decode (glyph_ocr.py) from its page crops, one request per
    glyph, and write parsed/glyph_map.json; `run.py reparse WORK` then parses with it."""
    import glyph_ocr
    from parse_pdf import source_pdf

    w = a.work
    runner = Runner(a, make_backend(a))
    src = source_pdf(w)
    if src is None:
        print("glyphs: no PDF (JATS-only): nothing to read")
        return 0
    pend = glyph_ocr.find_glyphs(w, src[0], a.samples)
    if not pend["glyphs"]:
        print("glyphs: the text layer decoded every glyph")
        return 0
    if not sees_images(runner.backend):
        print(f"glyphs: this backend sends no images; {len(pend['glyphs'])} glyph(s) stay undecoded", file=sys.stderr)
        return 0
    schema = {"type": "object", "additionalProperties": False, "required": ["readable", "char"],
              "properties": {"readable": {"type": "boolean"},
                             "char": {"type": "string", "minLength": 1, "maxLength": 1}}}
    ask_glyph = ("Each attached image shows one printed symbol from a scientific paper, enlarged. Every image is the "
                 "same symbol. Which single character is it? Give exactly that character in `char`, as it would be "
                 "typed (a Unicode character, not a description). If you cannot tell, set readable false.")
    ask_line = ("Each attached image is a crop of one line of a scientific paper; in every crop one symbol is marked "
                "by a short red tick above it and another below it (the ticks are not part of it), and it is the "
                "same symbol in every crop. Which single character is the marked symbol? Give exactly that character in `char`, as "
                "it would be typed (a Unicode character, not a description). If you cannot tell, set readable false.")
    readers = [("glyph", a.chat, ask_glyph, "zooms"), ("line", a.chat, ask_line, "crops")]
    if getattr(a, "second", None) and a.second != a.chat:
        readers.append(("second", a.second, ask_glyph, "zooms"))
    out = read_json(w / "parsed" / "glyph_map.json", {}) or {}
    glyphs, unresolved = out.setdefault("glyphs", {}), out.setdefault("unresolved", {})
    cache_path = w / "parsed" / "glyph_readings.json"  # every reading, keyed by the crops and model it saw
    cache = read_json(cache_path, {}) or {}
    read = disagreed = failed = kept = 0
    if out.get("pdf_sha256") and out["pdf_sha256"] != pend["pdf_sha256"]:
        glyphs.clear()  # read from another PDF
        unresolved.clear()
    out["pdf_sha256"] = pend["pdf_sha256"]
    for n, g in enumerate(pend["glyphs"], 1):
        if not a.reread and (g["key"] in glyphs or g["key"] in unresolved):
            kept += 1  # read (or found ambiguous) on an earlier call; asking again until readings agree would bias it
            read += g["key"] in glyphs
            disagreed += g["key"] in unresolved
            continue
        readings, by, err = {}, [], False
        for view, model, prompt, kind in readers:
            safe = f"g{n}_" + re.sub(r"[^A-Za-z0-9_.-]", "_", g["key"])  # the index keeps names distinct
            files = [w / c for c in g[kind]]
            # thinking stays on (--no-think turns it off): without it, readings in the line named a neighbour
            seen = hashlib.sha256(b"".join(f.read_bytes() for f in files) + f"{model}|think={a.think}".encode()).hexdigest()
            hit = cache.get(g["key"], {}).get(view)
            if hit and hit.get("input") == seen and not a.reread:  # the same crops already read by this model
                readings[view], by = hit["char"], by + [hit["by"]]
                continue
            try:
                data, prov = runner.ask(model, prompt, files, schema, f"glyph_{g['code']}_{view}",
                                        w / "llm" / "glyphs" / f"{safe}.{view}.json", 16384)  # room to think on a look-alike
            except LLMError as e:
                err = True
                print(f"  glyph {n} ({view}): {redact(e)}", file=sys.stderr)  # an index: font names stay off the console
                continue
            readings[view] = data["char"] if data.get("readable") and glyph_ocr.plausible(data.get("char")) else None
            by.append(agent_record(runner.backend, model, prov)["id"])
            cache.setdefault(g["key"], {})[view] = {"input": seen, "char": readings[view], "by": by[-1]}
            write_json(cache_path, cache)  # each reading kept at once: a run cut short loses none
        chars = set(readings.values())
        if err:
            failed += 1
        elif len(chars) == 1 and None not in chars:
            read += 1
            glyphs[g["key"]] = {"char": chars.pop(), "by": sorted(set(by)), "readings": readings,
                                "samples": len(g["crops"]), "occurrences": g["occurrences"], "read_at": now_iso()}
            unresolved.pop(g["key"], None)
            continue
        else:
            disagreed += 1
            unresolved[g["key"]] = {"readings": readings, "occurrences": g["occurrences"], "read_at": now_iso()}
        glyphs.pop(g["key"], None)
    out["method"] = ("each glyph read from its page crops by a vision model (local_llm.py glyphs): the glyph alone and "
                     "in its line" + (", and by a second model" if len(readers) > 2 else "") +
                     "; used only when every reading agrees")
    write_json(w / "parsed" / "glyph_map.json", out)
    n_occ = sum(g["occurrences"] for g in pend["glyphs"] if g["key"] in glyphs)
    print(f"parsed/glyph_map.json: {read} of {len(pend['glyphs'])} glyph(s) read ({n_occ} occurrence(s)); "
          f"{disagreed} left undecoded (readings disagree or unreadable); {failed} failed"
          + (f"; {kept} kept from an earlier call (--reread asks again)" if kept else "") + ". "
          f"Next: python scripts/run.py reparse {w}")
    return 0 if not failed else 1


def idplan(a, runner: Runner, w: Path) -> dict:
    item = {"type": "array", "items": {"type": "object", "additionalProperties": False, "required": ["id", "description"],
                                       "properties": {"id": {"type": "string"}, "description": {"type": "string"}}}}
    schema = {"type": "object", "additionalProperties": False, "properties": {k: item for k in PLAN_KEYS}}
    prompt = (prompt_text("extraction_contract.md", "extract_flow.md") + "\n\n" + LOCAL_RULES +
              "\n## Your task: Step 0 only (the id plan)\n\nRead the abstract, methods and results of the attached "
              "full text and list the ids the five passes will share, with one short description each. Use the "
              "prefixes shown (grp:, ss:, var:, step:, an:, H, RQ). Reuse the paper's own labels (H1, RQ2) where it "
              "has them. Do not write the passes.\n\n## Existing ids\n" + existing_ids(w))
    data, _ = runner.ask(a.chat, prompt, [w / "parsed" / "fulltext.md"], schema, "idplan", w / "llm" / "idplan.raw.json",
                         8192)
    plan = {k: {i["id"]: i["description"] for i in data.get(k, []) if i.get("id")} for k in PLAN_KEYS}
    plan["owners"] = OWNERS
    write_json(w / "extractions" / "_idplan.json", plan)
    print(f"extractions/_idplan.json: {sum(len(v) for k, v in plan.items() if k != 'owners')} planned id(s)")
    return plan


PASS_INPUTS: dict[str, tuple[str, list[Path], dict]] = {}
RDFMAP = read_json(GEN_DIR / "rdf_map.json")


def range_problems(kg: dict) -> list[str]:
    """References that exist but point at the wrong kind of record (a sample set in `groups`, a variable where a
    group belongs). The JSON Schema only types ids as strings; SHACL rejects these later."""
    cc = {k: v["range"] for k, v in RDFMAP["slots"]["PaperKG"].items() if v["kind"] == "inlined"}
    anc = {c: set(m["ancestors"]) for c, m in RDFMAP["classes"].items()}
    cls_of: dict[str, str] = {}

    def index(rec, cls):
        if isinstance(rec, dict):
            if rec.get("id"):
                cls_of.setdefault(rec["id"], cls)
            for sname, meta in RDFMAP["slots"].get(cls, {}).items():
                if meta["kind"] == "inlined":
                    for v in (rec.get(sname) if isinstance(rec.get(sname), list) else [rec.get(sname)]):
                        index(v, meta["range"])
    for key, cls in cc.items():
        for r in kg.get(key) or []:
            index(r, cls)
    out = []

    def check(rec, cls, path):
        if not isinstance(rec, dict):
            return
        for sname, meta in RDFMAP["slots"].get(cls, {}).items():
            val = rec.get(sname)
            if val is None:
                continue
            vals = val if isinstance(val, list) else [val]
            if meta["kind"] == "ref" and meta["range"] in anc:
                for v in vals:
                    got = cls_of.get(v) if isinstance(v, str) else None
                    if got and meta["range"] not in anc.get(got, set()):
                        out.append(f"range: {path}{rec.get('id')}.{sname}: '{v}' is a {got}, but {sname} takes "
                                   f"{meta['range']} ids")
            elif meta["kind"] == "inlined":
                for v in vals:
                    check(v, meta["range"], f"{path}{rec.get('id')}/{sname}/")
    for key, cls in cc.items():
        for r in kg.get(key) or []:
            check(r, cls, f"{key}:")
    return out


def cross_check(a, runner: Runner, w: Path) -> dict:
    """After all passes: references across fragments must resolve (a planned id its owner never wrote is a
    dangling reference now). Each referring fragment gets one repair round with its own list."""
    subprocess.run([PY, str(HERE / "merge.py"), str(w)], capture_output=True, text=True)
    dangling = (read_json(w / "extractions" / "merge_report.json", {}) or {}).get("dangling_refs") or []
    wrong = range_problems(read_json(w / "extractions" / "merged.json", {}) or {})
    by_frag: dict[str, list[str]] = {}
    frags = {p: record_ids(read_json(w / "extractions" / f"{stem}.json", {}) or {}) for p, (stem, _, _) in PASSES.items()}
    for d in dangling + wrong:
        body = d.split(": ", 1)[1] if d.startswith("range: ") else d
        rid = body.split(":", 1)[1].split("/", 1)[0].split(".", 1)[0] if ":" in body else ""
        for p, ids in frags.items():
            if rid in ids:
                by_frag.setdefault(p, []).append(d if d.startswith("range: ") else f"dangling: {d} (no fragment defines it)")
    fixed = {}
    for p, errs in by_frag.items():
        if p not in PASS_INPUTS:
            fixed[p] = {"dangling": len(errs), "repaired": False}
            continue
        prompt, files, schema = PASS_INPUTS[p]
        stem = PASSES[p][0]
        dest = w / "extractions" / f"{stem}.json"
        frag = read_json(dest)
        body = {k: v for k, v in frag.items() if k not in ("extraction_runs", "agents")}
        fix = (prompt + "\n\n## Repair (whole-paper check)\n\nYour fragment is below, then problems found across all "
               "fragments. 'dangling': the id is defined nowhere; add the record if the id has one of YOUR prefixes and "
               "the paper states it (with a verbatim quote), otherwise remove the reference. 'range': the slot takes a "
               "different kind of record; use an id of the right kind (e.g. a grp: group, not an ss: sample set or a "
               "var: variable) or remove it. Return the COMPLETE corrected object.\n\n```json\n"
               + json.dumps(body, ensure_ascii=False) + "\n```\n\n" + "\n".join(f"- {e}" for e in errs))
        try:
            data, _ = runner.ask(a.chat, fix, files, schema, f"pass_{p}", w / "llm" / f"{stem}.cross.json")
        except LLMError as e:
            fixed[p] = {"dangling": len(errs), "error": redact(e)}
            continue
        if p == "E":
            data.pop("pending_links", None)
        if retains(body, data):
            data.update({k: frag[k] for k in ("extraction_runs", "agents")})
            write_json(dest, data)
        fixed[p] = {"dangling": len(errs), "repaired": retains(body, data)}
    if by_frag:
        subprocess.run([PY, str(HERE / "merge.py"), str(w)], capture_output=True, text=True)
        left = (read_json(w / "extractions" / "merge_report.json", {}) or {}).get("dangling_refs") or []
        left_range = range_problems(read_json(w / "extractions" / "merged.json", {}) or {})
        print(f"cross-check: {len(dangling)} dangling and {len(wrong)} wrong-kind reference(s) in passes "
              f"{sorted(by_frag)}; {len(left)} dangling and {len(left_range)} wrong-kind left")
    return fixed


def pending_split(data: dict):
    pend = data.pop("pending_links", None) or []
    return pend


def dedup_publication_entities(frag_path: Path, w: Path) -> None:
    """An organization or grant pass A wrote that the front matter already has (same funder id, award id or name
    tokens) is dropped and every reference is pointed at the front-matter record."""
    frag = read_json(frag_path, {}) or {}
    comp = read_json(w / "extractions" / "02_components.json", {}) or {}
    orgs = {}
    for o in comp.get("organizations", []):
        for nm in [o.get("name") or o.get("label") or ""] + (o.get("alternate_names") or []):
            if org_tokens(nm):  # an empty token set never matches
                orgs.setdefault(org_tokens(nm), o["id"])
    fids = {o["funder_id"]: o["id"] for o in comp.get("organizations", []) if o.get("funder_id")}
    awards = {g.get("award_id"): g["id"] for g in comp.get("grants", []) if g.get("award_id")}
    remap = {}
    keep = []
    for o in frag.get("organizations") or []:
        tgt = fids.get(o.get("funder_id")) or orgs.get(org_tokens(o.get("name") or o.get("label") or "") or None)
        (remap.__setitem__(o["id"], tgt) if tgt else keep.append(o))
    if "organizations" in frag:
        frag["organizations"] = keep
    keep = []
    for g in frag.get("grants") or []:
        tgt = awards.get(g.get("award_id"))
        (remap.__setitem__(g["id"], tgt) if tgt else keep.append(g))
    if "grants" in frag:
        frag["grants"] = keep
    if not remap:
        return

    def fix(x):
        if isinstance(x, dict):
            return {k: fix(v) for k, v in x.items()}
        if isinstance(x, list):
            out = [fix(v) for v in x]
            # two references that now name one record collapse; other lists keep their items as they are
            if any(isinstance(v, str) and v in remap for v in x):
                out = list(dict.fromkeys(out))
            return out
        return remap.get(x, x) if isinstance(x, str) else x

    write_json(frag_path, fix(frag))
    print(f"  pass A: {len(remap)} organization/grant record(s) matched the front matter and were merged: {remap}")


def run_pass(a, runner: Runner, w: Path, p: str, plan: dict, scope: str = "", part: int = 0,
             figures: list[Path] | None = None) -> dict:
    """One flow pass. With `part` (split retry), the reply covers only `scope` and goes to llm/<stem>.part<k>.json;
    split_pass combines the parts into the fragment."""
    stem, keys, extra = PASSES[p]
    files = [w / "parsed" / "fulltext.md"]
    if p == "D":
        files += d_images(a, w) if figures is None else figures
    f_owns = p == "D" and getattr(a, "figure_pass", False)
    if f_owns and len(files) == 1:
        extra = [x for x in extra if x != "read_figure.md"]  # no image to read in this pass
    others = {q: OWNERS[q] for q in OWNERS if q != p}
    extra_props = None
    if p == "E":
        extra_props = {"pending_links": {"type": "array", "items": {
            "type": "object", "additionalProperties": False, "required": ["claim", "result_description", "relation", "rationale"],
            "properties": {"claim": {"type": "string"}, "result_description": {"type": "string"},
                           "relation": {"type": "string", "enum": ["supports", "partially_supports", "contradicts",
                                                                   "does_not_address"]},
                           "rationale": {"type": "string"}}}}}
    # a record type the id plan reserved ids for is not optional for its owner pass
    nonempty = sorted(set(nonempty_keys(p, w)) | {k for k in keys if plan.get(k)})
    schema = sub_schema(keys, extra_props, nonempty)
    if p != "D":
        quoted(schema)
    else:
        # every number carries its own evidence: a table value cites its cell (row,col) with the cell's text
        sv = schema["$defs"].get("StatisticValue")
        if sv and "evidence" in sv.get("properties", {}):
            sv["properties"]["evidence"]["type"] = "array"
            sv["properties"]["evidence"]["minItems"] = 1
            sv["required"] = sorted(set(sv.get("required", [])) | {"evidence", "raw_text"})
    prompt = (prompt_text("extraction_contract.md", "extract_flow.md", *extra) + "\n\n" + LOCAL_RULES +
              f"\n## Your task: pass {p} only -> fragment extractions/{stem}.json\n\nWrite only these top-level keys: "
              f"{', '.join(keys)}{' and pending_links' if p == 'E' else ''}. Your id prefixes: {OWNERS[p]}. "
              f"Other passes own {others}: refer to their records only by planned ids.\n"
              + ("Every StatisticValue carries its own evidence. A value read from a table is ONE cell: "
                 "extraction_method table_cell, evidence {table, cell: \"row,col\" from the grid, quote: that "
                 "cell's exact text}; a mean and its CI in two cells are two values.\n" if p == "D" else "")
              + ("Pass F reads the numbered figures (their panels and figure_read values) from their images: write "
                 "no figure_read values for them here; results the text states about a figure stay yours"
                 + (", and read only the attached images (supplement pages and other images pass F does not cover)"
                    if len(files) > 1 else "") + ".\n" if f_owns else "")
              + ("Result ids do not exist yet: write every result->claim link as a pending_links entry; write "
                 "claim->hypothesis, analysis->hypothesis and limitation->claim links as evidence_links.\n" if p == "E" else "")
              + "\n## Id plan (extractions/_idplan.json)\n```json\n" + json.dumps(plan, ensure_ascii=False) + "\n```\n"
              "\n## Existing ids\n" + existing_ids(w) + (f"\n\n## Scope of this request\n\n{scope}\n" if scope else ""))
    if not part:
        PASS_INPUTS[p] = (prompt, files, schema)
    dest = w / "extractions" / f"{stem}.json" if not part else w / "llm" / f"{stem}.part{part}.json"
    res = runner.fragment(w, a.chat, prompt, files, schema, f"pass_{p}" + (f"_part{part}" if part else ""), dest,
                          f"run:local-flow-{p}", f"extract pass {p} ({a.chat})", "extract",
                          split=pending_split if p == "E" else None)
    if part:
        return res
    if dest.exists():
        relaxed_empty(p, nonempty, dest)
    if p == "B":
        fill_parameter_numbers(dest)
    if p == "A":
        dedup_publication_entities(w / "extractions" / f"{stem}.json", w)
    if p == "E":
        write_json(w / "extractions" / "_pending_links.json", res["side"] or [])
        print(f"extractions/_pending_links.json: {len(res['side'] or [])} pending link(s)")
    return res


def section_parts(w: Path, k: int) -> list[list[str]]:
    """The paper's top-level sections, in order, cut into k contiguous groups of similar text length."""
    from coverage import body_blocks
    doc = read_json(w / "parsed" / "document.json", {}) or {}
    sizes: dict[str, int] = {}
    for b in body_blocks(doc):
        sec = (b.get("section_path") or "?").split(" > ")[0]
        sizes[sec] = sizes.get(sec, 0) + len(b.get("text", ""))
    names = list(sizes)
    if len(names) < 2 or k < 2:
        return [names]
    total, parts, cur, acc = sum(sizes.values()), [], [], 0
    for n in names:
        cur.append(n)
        acc += sizes[n]
        if acc >= total * (len(parts) + 1) / k and len(parts) < k - 1:
            parts.append(cur)
            cur = []
    if cur:
        parts.append(cur)
    return [x for x in parts if x]


def rename_ids(frag: dict, mapping: dict[str, str]):
    """Rename record ids and every exact reference to them inside one part."""
    if not mapping:
        return frag

    def fix(x):
        if isinstance(x, dict):
            return {k: fix(v) for k, v in x.items()}
        if isinstance(x, list):
            return [fix(v) for v in x]
        return mapping.get(x, x) if isinstance(x, str) else x
    return fix(frag)


def combine_parts(parts: list[dict], planned: set[str], conflicts: list[str] | None = None) -> dict:
    """Concatenate part fragments. A planned id two parts both define is one record, combined by merge.py's
    additive rule (missing slots added, lists unioned, inlined objects appended); a scalar slot the parts disagree
    on keeps the first value and is reported in `conflicts`. Any other repeated id is renamed `<id>-p<k>` in the
    later part (with the references inside that part)."""
    from merge import additive_merge, container_classes
    classes = container_classes()
    out: dict = {}
    where: dict[str, tuple[str, int]] = {}
    for k, frag in enumerate(parts, 1):
        ids = record_ids(frag)
        clash = {i: f"{i}-p{k}" for i in ids if i in where and i not in planned}
        frag = rename_ids(frag, clash)
        for key, val in frag.items():
            if key in ("extraction_runs", "agents") or not isinstance(val, list):
                out.setdefault(key, val)
                continue
            for rec in val:
                rid = rec.get("id") if isinstance(rec, dict) else None
                if rid and rid in where:
                    pkey, idx = where[rid]
                    prev = out[pkey][idx]
                    # scalar slots the parts disagree on (label included): the first value is kept, and it is said
                    diff = sorted(kk for kk, vv in rec.items() if kk in prev and prev[kk] != vv and kk not in
                                  ("generated_by", "confidence", "notes") and not isinstance(vv, (list, dict)))
                    if diff and conflicts is not None:
                        conflicts.append(f"{rid}: part {k} disagrees on {', '.join(diff)} (kept the first part's value)")
                    merged = additive_merge(prev, {kk: vv for kk, vv in rec.items() if kk not in diff},
                                            classes.get(pkey, "")) or prev
                    out[pkey][idx] = merged
                    continue
                out.setdefault(key, []).append(rec)
                if rid:
                    where[rid] = (key, len(out[key]) - 1)
    return out


def split_pass(a, runner: Runner, w: Path, p: str, plan: dict, k: int) -> dict:
    """Retry a pass that failed whole as k smaller requests: each covers a contiguous group of sections (and, for
    pass D, a share of the figure images), so each reply is shorter. The parts are combined, written as the pass
    fragment and validated like any other."""
    groups = section_parts(w, k)
    if len(groups) < 2:
        raise LLMError(f"pass {p}: cannot split (fewer than two sections)", kind="cannot-split")
    figs = d_images(a, w) if p == "D" else []
    parts, sides = [], []
    for i, secs in enumerate(groups, 1):
        share = figs[(i - 1) * len(figs) // len(groups): i * len(figs) // len(groups)]
        scope = (f"Part {i} of {len(groups)}. Extract only records whose evidence is in these sections: "
                 f"{json.dumps(secs, ensure_ascii=False)}. Other requests cover the other sections; still use the "
                 "planned ids for records the id plan names.")
        res = run_pass(a, runner, w, p, plan, scope=scope, part=i, figures=share)
        parts.append(read_json(Path(res["fragment"]), {}) or {})
        sides += res.get("side") or []
    planned = {i for kk, v in plan.items() if kk != "owners" and isinstance(v, dict) for i in v}
    stem = PASSES[p][0]
    dest = w / "extractions" / f"{stem}.json"
    conflicts: list[str] = []
    frag = combine_parts(parts, planned, conflicts)
    write_json(dest, frag)
    if conflicts:
        write_json(w / "llm" / f"{stem}.part_conflicts.json", conflicts)
        print(f"  pass {p}: {len(conflicts)} record(s) the parts disagree on (ids in llm/{stem}.part_conflicts.json)",
              file=sys.stderr)
    relaxed_empty(p, sorted(set(nonempty_keys(p, w)) | {kk for kk in PASSES[p][1] if plan.get(kk)}), dest)
    if p == "B":
        fill_parameter_numbers(dest)
    if p == "A":
        dedup_publication_entities(dest, w)
    if p == "E":
        write_json(w / "extractions" / "_pending_links.json", sides)
    errs = validate(dest, w) + contract_problems(frag)
    n = sum(len(v) for kk, v in frag.items() if isinstance(v, list) and kk not in ("extraction_runs", "agents"))
    print(f"{dest.relative_to(w)}: {n} record(s) from {len(groups)} parts; {len(errs)} validation problem(s) left")
    return {"fragment": str(dest), "records": n, "problems": len(errs), "split": len(groups),
            "part_conflicts": len(conflicts)}


# ---------------------------------------------------------------- deterministic parameter values
# one number, an optional qualifier, and at most ONE unit token (no spaces inside: "Hz", "mg/kg", "°C", "%",
# "weeks", "µm"); anything after the unit ("Hz high-pass filter", "mg/kg i.p.", "weeks old mice") makes the
# value text not parseable, and it stays text only
_PARAM_RE = re.compile(r"^\s*(?P<q>(?:approximately|approx\.?|about|around|roughly|~|≈|ca\.)\s*)?"
                       r"(?P<num>[-−]?\d+(?:[.·]\d+)?|[-−]?\.\d+)\s*"
                       r"(?P<unit>%|°\s?[CF]|(?:[µμ°]|[^\W\d_])(?:[^\W\d_]|[µμ/·^²³⁻¹-]){0,11})?\s*\.?\s*$")


def parse_value_text(text: str) -> tuple[float, str | None] | None:
    """(number, unit) when the printed value is one number with an optional qualifier ("approximately") and an
    optional single unit token ("6 weeks", "60 dB", "0.5 s", "10%", "10 mg/kg"); None for anything else (ranges,
    lists, several numbers, words only, or prose after the unit). Nothing is guessed: the text must hold exactly
    one number."""
    if not isinstance(text, str):
        return None
    m = _PARAM_RE.match(text)
    if not m or len(re.findall(r"\d+(?:[.·]\d+)?", text)) != 1:
        return None
    unit = (m["unit"] or "").replace(" ", "") or None
    if unit and (unit.lower() in {"and", "or", "to", "per", "each", "every", "of", "times", "x"} or unit.endswith(("-", "/"))):
        return None
    return float(m["num"].replace("−", "-").replace("·", ".")), unit


def fill_parameter_numbers(frag_path: Path) -> int:
    """Parameters written by a local model often carry only value_text. Where value_text holds exactly one number
    (parse_value_text) and that number is also in the record's own evidence quote, set numeric_value (and unit
    when unset). value_text stays verbatim; a value not in the quote is left alone, since verify_quotes.py would
    drop the record for it."""
    from verify_quotes import num_matches
    frag = read_json(frag_path, {}) or {}
    n = 0
    for par in frag.get("parameters") or []:
        if not isinstance(par, dict) or par.get("numeric_value") is not None:
            continue
        got = parse_value_text(par.get("value_text"))
        if not got:
            continue
        val, unit = got
        quotes = [e.get("quote") or "" for e in par.get("evidence") or [] if isinstance(e, dict)]
        if not num_matches(val, quotes):
            continue
        par["numeric_value"] = int(val) if val.is_integer() else val
        if unit and not par.get("unit"):
            par["unit"] = unit
        n += 1
    if n:
        write_json(frag_path, frag)
        print(f"  {frag_path.name}: numeric_value parsed from value_text for {n} parameter(s)")
    return n


def resolve_links(a, runner: Runner, w: Path) -> dict | None:
    """Pending result->claim links -> EvidenceLinks. The model only chooses, per pending entry, which result ids
    (an enum of the ids that exist) capture it and with which relation; the script writes the links, and each
    link's evidence is the chosen result's own quote, so no id or quote is invented."""
    pend = read_json(w / "extractions" / "_pending_links.json", []) or []
    results = (read_json(w / "extractions" / "40_results.json", {}) or {}).get("results", [])
    if not pend or not results:
        print("links: nothing to resolve" if not pend else "links: no results fragment yet")
        return None
    rids = [r["id"] for r in results if r.get("id")]
    brief = [{"id": r.get("id"), "label": r.get("label"), "statement": r.get("statement_text") or r.get("description"),
              "values": [v.get("raw_text") for v in (r.get("values") or [])], "reported_in": r.get("reported_in")}
             for r in results]
    rel = ["supports", "partially_supports", "contradicts", "does_not_address"]
    schema = {"type": "object", "additionalProperties": False, "required": ["entries"], "properties": {"entries": {
        "type": "array", "minItems": len(pend), "maxItems": len(pend),
        "items": {"type": "object", "additionalProperties": False,
                                   "required": ["entry", "thinking", "matches"],
                                   "properties": {
                                       "entry": {"type": "integer", "minimum": 0, "maximum": len(pend) - 1},
                                       "thinking": {"type": "string"},
                                       "matches": {"type": "array", "items": {
                                           "type": "object", "additionalProperties": False,
                                           "required": ["result", "relation"],
                                           "properties": {"result": {"type": "string", "enum": rids},
                                                          "relation": {"type": "string", "enum": rel}}}}}}}}}
    prompt = (LOCAL_RULES + "\n## Your task: resolve pending result->claim links\n\nEach pending entry describes, "
              "in words, a result that bears on a claim. For each entry (by its index), first write one sentence in "
              "`thinking` naming the results that capture it, then list in `matches` EVERY result id that captures the "
              "entry or part of it (often several: one per symptom, group, model or table row), with a relation: the "
              "entry's relation, or partially_supports when a result covers only part of it. Leave `matches` empty "
              "only when no result captures any part of the entry.\n\n### Pending entries\n```json\n" +
              json.dumps(list(enumerate(pend)), ensure_ascii=False) + "\n```\n\n### Results\n```json\n" +
              json.dumps(brief, ensure_ascii=False) + "\n```")
    started = now_iso()
    data, prov = runner.ask(a.chat, prompt, [w / "parsed" / "fulltext.md"], schema, "links", w / "llm" / "links.raw.json",
                            16384)
    agent = agent_record(runner.backend, a.chat, prov)
    by_id = {r["id"]: r for r in results}
    arg = read_json(w / "extractions" / "50_argument.json", {}) or {}
    existing = {(l.get("link_subject"), l.get("link_object")) for l in arg.get("evidence_links", [])}
    n = len(arg.get("evidence_links", []))
    links, unresolved, done = [], [], set()
    for e in data.get("entries", []):
        i = e.get("entry")
        if not isinstance(i, int) or i >= len(pend) or i in done:
            continue
        done.add(i)
        entry = pend[i]
        ok = 0
        for m in e.get("matches", []):
            r = by_id.get(m.get("result"))
            if not r or (r["id"], entry["claim"]) in existing:
                continue
            ev = [dict(x) for x in (r.get("evidence") or [])[:1]]
            if not ev:
                continue
            existing.add((r["id"], entry["claim"]))
            n += 1
            ok += 1
            links.append({"id": f"link:{n}", "label": f"{r['id']} {m['relation']} {entry['claim']}"[:60],
                          "link_subject": r["id"], "link_object": entry["claim"], "link_relation": m["relation"],
                          "extraction_method": "inferred", "rationale": entry.get("rationale") or entry["result_description"],
                          "evidence": ev})
        if not ok:
            unresolved.append({**entry, "reason": e.get("thinking") or "no result chosen"})
    unresolved += [{**pend[i], "reason": "not answered"} for i in range(len(pend)) if i not in done]
    dest = w / "extractions" / "55_links.json"
    write_json(dest, stamp({"evidence_links": links}, "run:local-links", f"resolve links ({a.chat})", "extract",
                           agent, doc_versions(w), started))
    problems = validate(dest, w)
    write_json(w / "extractions" / "_unresolved_links.json", unresolved)
    if not problems and not unresolved:
        (w / "extractions" / "_pending_links.json").unlink(missing_ok=True)
    print(f"extractions/55_links.json: {len(links)} link(s); {len(problems)} validation problem(s); "
          f"{len(unresolved)} of {len(pend)} pending entries unresolved (extractions/_unresolved_links.json)")
    return {"fragment": str(dest), "records": len(links), "problems": len(problems), "side": unresolved}


def sees_images(backend) -> bool:
    """Whether this backend sends images to its model (a test or a custom backend may say so itself)."""
    if hasattr(backend, "sees_images"):
        return bool(backend.sees_images)
    return isinstance(backend, (OrcdBackend, AnthropicBackend, OpenAIBackend))


def figure_targets(w: Path) -> list[dict]:
    """The figures pass F reads: each figure record with an image on disk (the publisher's graphic or the PDF crop)."""
    comp = read_json(w / "extractions" / "02_components.json", {}) or {}
    out = []
    for f in comp.get("figures", []) or []:
        img = f.get("image_path")
        if f.get("id") and img and (w / img).exists():
            out.append({"id": f["id"], "caption": f.get("caption") or "", "page": f.get("page"), "record": f,
                        "label": f.get("figure_label") or f.get("label") or f["id"], "image": w / img})
    return out


# the reading tiers a StatisticValue may have; qualitative_trend and descriptive are panel tiers stated in a Result
VALUE_TIERS = ("printed_annotation", "digitized_value")
F_FIGURE_SLOTS = {"id", "extraction_method", "evidence", "panels", "confidence", "rationale", "notes"}


def figure_schema(fig_id: str) -> dict:
    """Pass F's reply: exactly one Figure record, this figure, with at least one panel; and the readings as Results.
    Evidence quotes are optional here: a digitized value has no printed text (read_figure.md)."""
    schema = sub_schema(["figures", "results"])
    figs = schema["properties"]["figures"]
    figs.update(minItems=1, maxItems=1)
    fd = schema["$defs"]["Figure"]
    # only what F adds: caption, page, image path and label come from 02_components and must not be restated
    fd["properties"] = {k: v for k, v in fd["properties"].items() if k in F_FIGURE_SLOTS}
    fd["required"] = [k for k in fd.get("required", []) if k in F_FIGURE_SLOTS]
    fd["properties"]["id"] = {"type": "string", "enum": [fig_id]}
    fd["properties"]["panels"]["type"] = "array"
    fd["properties"]["panels"]["minItems"] = 1
    fd["required"] = sorted(set(fd.get("required", [])) | {"panels"})
    sv = schema["$defs"].get("StatisticValue")
    if sv and "evidence" in sv.get("properties", {}):
        sv["properties"]["evidence"]["type"] = "array"
        sv["properties"]["evidence"]["minItems"] = 1
        sv["required"] = sorted(set(sv.get("required", [])) | {"evidence", "raw_text", "reading_tier"})
    if sv and "reading_tier" in sv.get("properties", {}):
        # a value is a printed annotation or a digitized reading; a trend or a description has no number and goes in a
        # Result's statement_text (read_figure.md), so SHACL I5 never sees a figure_read value with neither quote nor band
        sv["properties"]["reading_tier"] = {"type": "string", "enum": list(VALUE_TIERS)}
    return schema


def figure_pass(a, runner: Runner, w: Path, plan: dict) -> dict:
    """Pass F: read each figure image on its own (read_figure.md): its panels, printed annotations, visible trends
    and, for simple plots, digitized values. One request per figure, so every figure is read whole and a failure
    costs one figure. The replies combine into extractions/45_figures.json, the fragment the agentic route writes;
    merge adds the panels to the figure records."""
    targets = figure_targets(w)
    dest = w / "extractions" / "45_figures.json"
    if not targets or not sees_images(runner.backend):
        if targets:
            print(f"  pass F: this backend sends no images; {len(targets)} figure(s) stay unread (the coverage ledger "
                  "lists them as not examined)", file=sys.stderr)
        else:
            print("  pass F: no figure images (02_components.json lists none on disk)")
        write_json(dest, {})  # the pass ran: nothing to read, or nothing this backend can read
        return {"fragment": str(dest), "records": 0, "figures": len(targets), "unread": len(targets)}
    if 0 <= a.figures < len(targets):
        print(f"  pass F: reading {a.figures} of {len(targets)} figure(s) (--figures); the rest stay unread",
              file=sys.stderr)
        n_all, targets = len(targets), targets[:a.figures]
        if not targets:
            write_json(dest, {})
            return {"fragment": str(dest), "records": 0, "figures": n_all, "unread": n_all}
    base = (prompt_text("extraction_contract.md", "read_figure.md") + "\n\n" + LOCAL_RULES +
            "\n## Your task: pass F, ONE figure\n\nThe attached image is the figure named below; the full text is attached "
            "for context and ids. Write `figures` with exactly one record (this figure's id, extraction_method figure_read) "
            "and its `panels` (every panel you see, each with panel_label, plot_type, axes, series and reading_tiers; "
            "panel ids are '<figure id>:<label>', e.g. fig2:A). Write `results` for what the figure shows: printed "
            "annotations (exact text, reading_tier printed_annotation), visible trends (qualitative_trend, in the "
            "statement_text with figure evidence, never as a value) and, only for simple axis-aligned plots, "
            "digitized values with value_low/value_high. Every "
            "evidence item names the figure (`figure`: its id) and the page. Result ids are 'R<figure id>_<n>' and "
            "value ids 'sv:<figure id>_<n>'; refer to analyses, groups and variables only by the planned or existing ids. "
            "Every result names the analysis that produced it (produced_by, a planned or existing id) or says in "
            "`rationale` why the paper describes none. "
            "If the figure is a micrograph, photo or diagram with nothing to digitize, give its panels the panel "
            "reading tier `descriptive` (in the panel's reading_tiers), describe it in a Result's statement_text, and "
            "write no values.\n"
            "\n## Id plan (extractions/_idplan.json)\n```json\n" + json.dumps(plan, ensure_ascii=False) + "\n```\n"
            "\n## Existing ids\n" + existing_ids(w))
    (w / "llm").mkdir(parents=True, exist_ok=True)

    def one(k: int, t: dict) -> dict:
        prompt = base + (f"\n\n## This figure\n\nid: {t['id']}  label: {t['label']}  page: {t['page']}\n"
                         f"caption: {t['caption']}\n")
        files = [w / "parsed" / "fulltext.md", readable_image(w, t["image"])]
        dest = w / "llm" / f"45_figures.{re.sub(r'[^A-Za-z0-9_.-]', '_', t['id'])}.json"
        return runner.fragment(w, a.chat, prompt, files, figure_schema(t["id"]), f"pass_F_{t['id']}", dest,
                               "run:local-flow-F", f"read figures ({a.chat})", "extract")

    by_k, failed = {}, []
    with cf.ThreadPoolExecutor(max_workers=max(1, a.concurrency)) as ex:
        futs = {ex.submit(one, k, t): (k, t) for k, t in enumerate(targets, 1)}
        for f in cf.as_completed(futs):
            k, t = futs[f]
            try:
                part = read_json(Path(f.result()["fragment"]), {}) or {}
            except Exception as e:  # noqa: BLE001 - an image or validator error costs this figure, not the pass
                failed.append(t["id"])
                print(f"  pass F: {t['id']}: {redact(e)}", file=sys.stderr)
                continue
            off = [r.get("id") for r in part.get("results") or [] if isinstance(r, dict)
                   and not str(r.get("id", "")).startswith(f"R{t['id']}_")]
            if off:
                print(f"  pass F: {t['id']}: {len(off)} result id(s) without the prefix R{t['id']}_", file=sys.stderr)
            for fig in part.get("figures") or []:  # the record's own label, so the merge sees no new scalar
                if isinstance(fig, dict):
                    fig["label"] = t["record"].get("label") or t["label"]
            by_k[k] = part
    parts = [by_k[k] for k in sorted(by_k)]  # figure order, whatever order the replies came in
    failed.sort(key=[t["id"] for t in targets].index)
    conflicts: list[str] = []
    frag = combine_parts(parts, set(), conflicts) if parts else {}

    if parts:
        write_json(dest, frag)
    errs = (validate(dest, w) + contract_problems(frag)) if parts else []
    panels = sum(len(f.get("panels") or []) for f in frag.get("figures", []) or [])
    print(f"extractions/45_figures.json: {len(parts)} of {len(targets)} figure(s) read, {panels} panel(s), "
          f"{len(frag.get('results') or [])} result(s); {len(errs)} validation problem(s)"
          + (f"; failed: {failed}" if failed else ""))
    out = {"fragment": str(dest), "figures": len(targets), "read": len(parts), "panels": panels,
           "records": panels + len(frag.get("results") or []), "problems": len(errs)}
    if failed:
        out["error"] = f"{len(failed)} figure(s) not read: {', '.join(failed)}"
    return out


def figure_flags(a, w: Path, passes: list[str]) -> tuple[bool, bool]:
    """(F owns the figures, F runs now). F owns them whenever it is named or D runs with figures on, even when F is
    already done, so D never rereads them; it runs unless it is already done with figures read (an empty fragment
    from --figures 0 or an imageless backend is redone)."""
    rec = (load_state(w).get("stages", {}).get("flow", {}) or {}).get("passes", {}) or {}
    f_done = (rec.get("F") or {}).get("status") == "done" and bool(
        (read_json(w / "extractions" / "45_figures.json", {}) or {}).get("figures"))
    owns = "F" in passes or ("D" in passes and a.figures != 0)
    return owns, "F" in passes or (owns and not f_done)


def cmd_flow(a) -> int:
    w = a.work
    runner = Runner(a, make_backend(a))
    plan = read_json(w / "extractions" / "_idplan.json") if (w / "extractions" / "_idplan.json").exists() and not a.replan \
        else idplan(a, runner, w)
    passes = [p.strip().upper() for p in a.passes.split(",") if p.strip()]
    # pass F (figures) runs with pass D unless --figures 0 or it is already done, and whenever it is named
    a.figure_pass, fig_pass = figure_flags(a, w, passes)
    passes = [p for p in passes if p != "F"]
    report = {}
    with cf.ThreadPoolExecutor(max_workers=max(1, a.concurrency)) as ex:
        futs = {ex.submit(run_pass, a, runner, w, p, plan): p for p in passes}
        for f in cf.as_completed(futs):
            p = futs[f]
            try:
                report[p] = {k: v for k, v in f.result().items() if k != "side"}
            except LLMError as e:
                print(f"pass {p}: {redact(e)}", file=sys.stderr)
                report[p] = {"error": redact(e)}
                if getattr(a, "split_retry", 0) > 1:
                    print(f"pass {p}: retrying as {a.split_retry} smaller requests (by section)", file=sys.stderr)
                    try:
                        report[p] = split_pass(a, runner, w, p, plan, a.split_retry)
                    except LLMError as e2:
                        report[p] = {"error": redact(e2)}
                        print(f"pass {p} (split): {redact(e2)}", file=sys.stderr)
            if report[p].get("error"):
                mark_pass(w, p, "failed", error_class="LLMError", reason=report[p]["error"][-300:],
                          recover=f"python scripts/local_llm.py flow {w} --passes {p}")
            else:
                mark_pass(w, p, "done", records=report[p].get("records"), problems=report[p].get("problems"),
                          **({"split": report[p]["split"]} if report[p].get("split") else {}))
    if fig_pass:
        report["F"] = figure_pass(a, runner, w, plan)
        if report["F"].get("error"):
            mark_pass(w, "F", "failed", error_class="LLMError", reason=report["F"]["error"][-300:],
                      recover=f"python scripts/local_llm.py flow {w} --passes F")
        else:
            mark_pass(w, "F", "done", records=report["F"].get("records"), problems=report["F"].get("problems"))
        passes = passes + ["F"]
    report["cross_check"] = cross_check(a, runner, w)
    if "E" in passes or "D" in passes:
        try:
            r = resolve_links(a, runner, w)
            if r:
                report["links"] = {k: v for k, v in r.items() if k != "side"}
        except LLMError as e:
            report["links"] = {"error": redact(e)}
    write_json(w / "llm" / "flow_report.json", {"at": now_iso(), "model": a.chat, "passes": report})
    bad = [p for p, r in report.items() if r.get("error") or r.get("problems")]
    failed = [p for p in passes if report.get(p, {}).get("error")]
    print(f"flow: {len(report)} step(s); with errors or validation problems: {bad or 'none'}")
    if failed:
        print(f"FAILED pass(es) {','.join(failed)}: their records are missing (recorded in state.json; status.py and "
              f"the report show it). Rerun: python scripts/local_llm.py flow {w} --passes {','.join(failed)}")
    print(f"next: python scripts/run.py verify {w}  then  python scripts/local_llm.py requote {w}")
    return 1 if bad else 0


GAP_KEYS = ["materials", "variables", "process_steps", "parameters", "software", "datasets", "populations",
            "eligibility_criteria", "statements", "assumptions"]
GAP_PREFIXES = ["mat:g", "var:g", "step:g", "par:g", "sw:g", "ds:g", "pop:g", "crit:g", "stmt:g", "asm:g"]



GAP_TEXT_KEYS = {"id", "label", "quote", "notes", "rationale", "description", "statement_text", "text", "raw_text",
                 "value_text", "name", "value", "justification", "operationalization", "evidence"}


def _gap_key(r: dict) -> tuple[str, frozenset]:
    label = re.sub(r"\W+", " ", str(r.get("label") or "").lower()).strip()
    quotes = frozenset(re.sub(r"\s+", " ", e.get("quote") or "").strip().lower()
                       for e in r.get("evidence") or [] if isinstance(e, dict) and e.get("quote"))
    return label, quotes


def drop_gap_duplicates(frag: dict, kg: dict, replaced: set | None = None) -> tuple[dict, dict[str, str]]:
    """Gap records that restate one already extracted, or one an earlier chunk gave: dropped, and the references
    to them pointed at the record kept. The chunks are read separately, so the model cannot see what another
    chunk named, and a sentence near an extracted record's quote can name the same thing again.

    A restatement is the same class and a shared quote, with the same label or one label's words inside the
    other's. A label alone is not enough ("temperature" at 37 C and at 4 C are two parameters), nor a quote alone
    (one sentence often names two materials). Records an earlier gap pass wrote (run:local-gap, or an id in
    `replaced`, the 25_gap.json this pass overwrites) are not compared: this pass replaces them."""
    replaced = replaced or set()
    dups: dict[str, str] = {}
    for k, recs in frag.items():
        if not isinstance(recs, list) or k in ("extraction_runs", "agents"):
            continue
        known: list[tuple[str, str, frozenset]] = []
        for r in kg.get(k) or []:
            if isinstance(r, dict) and r.get("id") and r.get("generated_by") != "run:local-gap" \
                    and r["id"] not in replaced:
                known.append((r["id"], *_gap_key(r)))
        kept = []
        for r in recs:
            if not isinstance(r, dict) or not r.get("id"):
                kept.append(r)
                continue
            lab, qs = _gap_key(r)
            words = set(lab.split())
            same = None
            for kid, klab, kqs in known:
                kw = set(klab.split())
                if kid != r["id"] and qs & kqs and words and kw and (lab == klab or words <= kw or kw <= words):
                    same = kid
                    break
            if same:
                dups[r["id"]] = same
                continue
            kept.append(r)
            known.append((r["id"], lab, qs))
        frag[k] = kept
    if not dups:
        return frag, dups

    def remap(v, key=None):
        if key in GAP_TEXT_KEYS:
            return v
        if isinstance(v, str):
            return dups.get(v, v)
        if isinstance(v, list):
            out = [remap(x) for x in v]
            if any(isinstance(x, str) and x in dups for x in v):
                out = list(dict.fromkeys(out))  # two references that now name one record
            return out
        if isinstance(v, dict):
            return {kk: remap(vv, kk) for kk, vv in v.items()}
        return v
    frag = {k: (v if k in ("extraction_runs", "agents") else remap(v)) for k, v in frag.items()}
    for k, recs in frag.items():  # a link between two records that are now one would be a self-loop
        if isinstance(recs, list):
            frag[k] = [r for r in recs if not (isinstance(r, dict) and r.get("link_subject")
                                                and r.get("link_subject") == r.get("link_object"))]
    return frag, dups

def cmd_gap(a) -> int:
    """prompts/extract_gaps.md on a local model: only the Methods sentences no record cites
    (checks/_uncited_methods.json, from coverage.py) are sent, in chunks; the reply is extractions/25_gap.json."""
    w = a.work
    if not (w / "checks" / "_uncited_methods.json").exists():
        subprocess.run([PY, str(HERE / "coverage.py"), str(w)], capture_output=True, text=True)
    todo = (read_json(w / "checks" / "_uncited_methods.json", {}) or {}).get("sentences") or []
    if not todo:
        print("gap: no uncited Methods sentences (run.py verify writes checks/_uncited_methods.json)")
        return 0
    runner = Runner(a, make_backend(a))
    kg = read_json(w / "extractions" / "verified.json", {}) or {}
    have = "\n".join(f"- {k}: " + "; ".join(f"{r['id']} = {(r.get('label') or '')[:50]}" for r in kg.get(k) or []
                                         if isinstance(r, dict) and r.get("id"))
                     for k in GAP_KEYS + ["groups", "sample_sets", "analyses"] if kg.get(k))
    schema = sub_schema(GAP_KEYS)
    quoted(schema)
    parts, sides = [], []
    size = max(1, a.chunk)
    for i in range(0, len(todo), size):
        chunk = [{"block_id": t["block_id"], "section": t.get("section_path"), "sentence": t["text"]}
                 for t in todo[i:i + size]]
        prompt = (prompt_text("extraction_contract.md", "extract_gaps.md") + "\n\n" + LOCAL_RULES +
                  f"\n## Your task: gap extraction -> extractions/25_gap.json\n\nNew ids use these prefixes: "
                  f"{GAP_PREFIXES} (number them from {i + 1}). Quotes are copied from the sentences below, which are "
                  "the whole input; cite each sentence's block_id. Every key is required: give [] when the "
                  "sentences state no record of that kind.\n\n## Existing records (refer to them by id)\n" + have +
                  "\n\n## Uncited Methods sentences\n```json\n" + json.dumps(chunk, ensure_ascii=False) + "\n```\n")
        k = i // size + 1
        res = runner.fragment(w, a.chat, prompt, [], schema, f"gap_{k}", w / "llm" / f"25_gap.part{k}.json",
                              "run:local-gap", f"gap extraction ({a.chat})", "extract")
        parts.append(read_json(Path(res["fragment"]), {}) or {})
    dest = w / "extractions" / "25_gap.json"
    frag = combine_parts(parts, set())
    old = read_json(dest, {}) or {}
    frag, dups = drop_gap_duplicates(frag, kg, {r["id"] for v in old.values() if isinstance(v, list)
                                                for r in v if isinstance(r, dict) and r.get("id")})
    if dups:
        write_json(w / "llm" / "25_gap.duplicates.json", dups)
        print(f"gap: {len(dups)} record(s) restated an existing one and were folded into it "
              "(llm/25_gap.duplicates.json)")
    write_json(dest, frag)
    fill_parameter_numbers(dest)
    errs = validate(dest, w)
    n = sum(len(v) for kk, v in frag.items() if isinstance(v, list) and kk not in ("extraction_runs", "agents"))
    print(f"{dest.relative_to(w)}: {n} record(s) from {len(todo)} uncited Methods sentence(s); {len(errs)} validation "
          "problem(s)")
    print(f"next: python scripts/run.py verify {w}  (coverage is recomputed)")
    return 1 if errs else 0


def cmd_links(a) -> int:
    r = resolve_links(a, Runner(a, make_backend(a)), a.work)
    return 1 if r and r.get("problems") else 0


def requote_checks(a, runner: Runner, w: Path) -> None:
    """Audit files (checks/checklists.json, checks/judgment.json) whose quotes verify_check_quotes.py could not
    locate: one re-quote round. A quote the model reports as not stated is removed; a checklist answer that
    rested on it becomes `unclear` with a note, never a silently kept claim of `reported`."""
    subprocess.run([PY, str(HERE / "verify_check_quotes.py"), str(w)], capture_output=True, text=True)
    todo = []
    for name in ("checklists.json", "judgment.json"):
        d = read_json(w / "checks" / name, {}) or {}
        for k, v in d.items():
            if not isinstance(v, list):
                continue
            for r in v:
                for j, e in enumerate((r.get("evidence") or []) if isinstance(r, dict) else []):
                    if e.get("verification") == "unverified":
                        todo.append({"key": f"{name}|{r['id']}|{j}", "record": r.get("label") or r["id"],
                                     "context": r.get("rationale") or r.get("title") or r.get("statement_text"),
                                     "quote": e.get("quote")})
    if not todo:
        print("requote checks: every audit quote verified")
        return
    schema = {"type": "object", "additionalProperties": False, "required": ["quotes"], "properties": {"quotes": {
        "type": "array", "minItems": len(todo), "maxItems": len(todo), "items": {
            "type": "object", "additionalProperties": False, "required": ["key", "quote"],
            "properties": {"key": {"type": "string", "enum": [t["key"] for t in todo]},
                           "quote": {"type": ["string", "null"]}}}}}}
    prompt = (LOCAL_RULES + "\n## Your task: re-quote\n\nThese quotes are not found verbatim in the paper. For "
              "each key, copy ONE EXACT contiguous passage (no '...') from the attached full text that says what the "
              "quote meant, or null "
              "if the paper does not say it.\n\n```json\n" + json.dumps(todo, ensure_ascii=False) + "\n```")
    data, _ = runner.ask(a.chat, prompt, [w / "parsed" / "fulltext.md"], schema, "requote_checks",
                         w / "llm" / "requote_checks.raw.json", 8192)
    got = {q["key"]: q.get("quote") for q in data.get("quotes", [])}
    files: dict[str, dict] = {}
    fixed = removed = 0
    for key, quote in got.items():
        name, rid, j = key.split("|")
        d = files.setdefault(name, read_json(w / "checks" / name))
        for k, v in d.items():
            for r in (v if isinstance(v, list) else []):
                if isinstance(r, dict) and r.get("id") == rid and int(j) < len(r.get("evidence") or []):
                    ev = r["evidence"][int(j)]
                    if quote:
                        ev["quote"] = quote
                        ev.pop("verification", None)
                        fixed += 1
                    else:
                        ev["_remove"] = True
                        removed += 1
    prune_quotes(w, files)
    res = subprocess.run([PY, str(HERE / "verify_check_quotes.py"), str(w)], capture_output=True, text=True)
    late = 0
    if res.returncode:
        # one round only: a re-quote that still is not located is removed, not retried until it passes
        again = {n: read_json(w / "checks" / n) for n in ("checklists.json", "judgment.json") if (w / "checks" / n).exists()}
        for d in again.values():
            for v in d.values():
                for r in (v if isinstance(v, list) else []):
                    for e in (r.get("evidence") or []) if isinstance(r, dict) else []:
                        if e.get("verification") == "unverified":
                            e["_remove"] = True
                            late += 1
        prune_quotes(w, again)
        res = subprocess.run([PY, str(HERE / "verify_check_quotes.py"), str(w)], capture_output=True, text=True)
    print(f"requote checks: {len(todo)} unverified; {fixed} re-quoted; {removed + late} removed (not stated, or "
          f"re-quote not located); verify_check_quotes exit {res.returncode}")


def prune_quotes(w: Path, files: dict[str, dict]) -> None:
    """Remove evidence marked _remove. A checklist answer left without a quote cannot stay `reported`: it becomes
    `unclear`, computed, with a note saying why."""
    for name, d in files.items():
        for v in d.values():
            for r in (v if isinstance(v, list) else []):
                if not isinstance(r, dict) or not r.get("evidence"):
                    continue
                r["evidence"] = [e for e in r["evidence"] if not e.get("_remove")]
                if not r["evidence"]:
                    del r["evidence"]
                    if "verdict" in r and r["verdict"] in ("reported", "partially_reported", "not_applicable"):
                        r["verdict"] = "unclear"
                        r["extraction_method"] = "computed"
                        r["rationale"] = ((r.get("rationale") or "") + " [quote not located in the paper; verdict "
                                          "set to unclear by the driver]").strip()
        write_json(w / "checks" / name, d)


def cmd_requote(a) -> int:
    if a.checks:
        requote_checks(a, Runner(a, make_backend(a)), a.work)
        return 0
    """Records verify_quotes.py dropped get one more read of the source: the model copies the exact words or
    says the paper does not state it (null). The record is then re-verified like any other."""
    w = a.work
    runner = Runner(a, make_backend(a))
    rep = read_json(w / "extractions" / "verification_report.json", {}) or {}
    dropped = [d for d in rep.get("dropped", []) if d.get("id") and not d.get("inlined_in")
               and d.get("class") != "EvidenceLink"]
    frags = {f: read_json(f) for f in sorted((w / "extractions").glob("[1-5]*.json"))}
    where = {}
    for f, d in frags.items():
        for k, v in d.items():
            if isinstance(v, list):
                for i, r in enumerate(v):
                    if isinstance(r, dict) and r.get("id"):
                        where[r["id"]] = (f, k, i)
    todo = [d for d in dropped if d["id"] in where]
    if not todo:
        print("requote: no dropped records from model fragments")
        return 0
    all_items = []
    for d in todo:
        f, k, i = where[d["id"]]
        r = frags[f][k][i]
        all_items.append({"id": d["id"], "reason": d.get("reason"), "class": d.get("class"),
                      "record": {kk: r.get(kk) for kk in ("label", "statement_text", "description", "values", "value",
                                                         "evidence") if r.get(kk) is not None}})
    ev_schema = copy.deepcopy(DEFS["Evidence"])
    used: set[str] = set()
    _refs(ev_schema, used)
    step = max(1, a.limit)
    fixed = absent = 0
    touched = set()
    # every dropped record is re-read: --limit sets how many go in one request, not how many are tried
    for start in range(0, len(all_items), step):
        fx, ab = _requote_chunk(a, runner, w, all_items[start:start + step], used, frags, where, touched,
                                start // step)
        fixed, absent = fixed + fx, absent + ab
        for f in touched:  # after every request, so a later failure keeps the earlier re-quotes
            write_json(f, frags[f])
    print(f"requote: {len(all_items)} sent in {-(-len(all_items) // step)} request(s); {fixed} re-quoted; "
          f"{absent} reported as not stated (left dropped)")
    print(f"next: python scripts/run.py verify {w}")
    return 0


def _requote_chunk(a, runner, w, items, used, frags, where, touched, n) -> tuple[int, int]:
    schema = _strip({"type": "object", "additionalProperties": False, "required": ["records"], "properties": {
        "records": {"type": "array", "minItems": len(items), "maxItems": len(items),
                    "items": {"type": "object", "additionalProperties": False,
                                               "required": ["id", "evidence"],
                                               "properties": {"id": {"type": "string"},
                                                              "evidence": {"anyOf": [{"type": "null"},
                                                                                     {"type": "array",
                                                                                      "items": {"$ref": "#/$defs/Evidence"}}]}}}}},
        "$defs": _no_evidence_id({**{k: DEFS[k] for k in used}, "Evidence": DEFS["Evidence"]})})
    prompt = (prompt_text("extraction_contract.md") + "\n\n" + LOCAL_RULES +
              "\n## Your task: re-quote dropped records\n\nThe verifier could not find these records' quotes (or their "
              "numbers) in the source. For each, find the passage in the attached full text that states it and copy "
              "the EXACT words (with the number). If the paper does not state it, return evidence null. Never "
              "paraphrase, never adjust the record to fit a quote.\n\n```json\n" + json.dumps(items, ensure_ascii=False) + "\n```")
    data, _ = runner.ask(a.chat, prompt, [w / "parsed" / "fulltext.md"], schema, f"requote{n or ''}",
                         w / "llm" / f"requote{'' if not n else f'.{n}'}.raw.json")
    fixed = absent = 0
    for rec in data.get("records", []):
        if rec.get("id") not in where:
            continue
        f, k, i = where[rec["id"]]
        if rec.get("evidence"):
            drop_evidence_ids(rec)
            frags[f][k][i]["evidence"] = rec["evidence"]
            frags[f][k][i]["notes"] = ((frags[f][k][i].get("notes") or "") + " [evidence re-quoted]").strip()
            fixed += 1
            touched.add(f)
        else:
            absent += 1
    return fixed, absent


# ---------------------------------------------------------------- SystemOne cross-checks (Clef / Clairic)

CLAIM_CUES = re.compile(r"\b(we (show|found|find|demonstrate|conclude|observed|report)|our (results|findings|data) "
                        r"(show|suggest|indicate|demonstrate)|this (study|work) (shows|demonstrates|suggests|provides)|"
                        r"(results|findings|data) (show|suggest|indicate|demonstrate|support|confirm)|suggests? that|"
                        r"demonstrat\w+ that|indicat\w+ that|evidence (that|for)|for the first time|"
                        r"outperform\w*|significantly|could be used|can be used|is associated with|predict\w*)\b", re.I)
CLAIM_SECTIONS = ("abstract", "result", "discussion", "conclusion")
HEDGES = re.compile(r"\b(may|might|could|suggest\w*|possibl\w*|potential\w*|appear\w*|likely|preliminary|tentativ\w*|"
                    r"indicat\w*|seem\w*|perhaps)\b", re.I)


def _norm(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def sentences(text: str) -> list[str]:
    return [s.strip() for s in re.split(r"(?<=[.!?])\s+(?=[A-Z(])", text or "") if len(s.strip()) > 25]


def strength_criteria() -> dict:
    """ClaimStrength options with the schema's own definitions."""
    yaml_defs = {}
    try:
        import yaml
        y = yaml.safe_load((ROOT / "schema" / "paper_kg.yaml").read_text())
        yaml_defs = {k: (v or {}).get("description", k) for k, v in y["enums"]["ClaimStrength"]["permissible_values"].items()}
    except Exception:  # noqa: BLE001 - definitions are a help, the enum is what matters
        pass
    return {v: yaml_defs.get(v, v) for v in enum_values("ClaimStrength")}


def s1_records(w: Path) -> tuple[list[dict], dict]:
    kg = read_json(w / "extractions" / "verified.json", {}) or {}
    claims = {c["id"]: c for c in kg.get("claims", [])}
    results = {r["id"]: r for r in kg.get("results", [])}
    q = lambda r: " | ".join(e.get("quote", "") for e in (r.get("evidence") or []) if e.get("quote"))  # noqa: E731
    recs, meta = [], {}
    strength_q = {
        "strength": {"type": "choice", "instructions": "How strong is the claim as WORDED in the quoted sentence? "
                     "Judge the wording, not whether it is true.", "criteria": strength_criteria()},
        "hedged": {"type": "noul", "instructions": "Is the claim hedged in its wording (may, suggests, could, "
                   "preliminary, possibly)?"},
        "support": {"type": "choice", "instructions": "Using only the results listed, is the claim supported? "
                    "The claim must not say more than the results do, in scope, in numbers or in certainty.",
                    "criteria": {"supported": "the results back the claim as worded",
                                 "weak": "the results back a narrower or more hedged version of the claim",
                                 "unsupported": "no listed result backs the claim"}},
        "origin": {"type": "choice", "instructions": "Whose finding does the quoted sentence state? Judge the "
                   "sentence's own wording and citation markers, not the section it is in.",
                   "criteria": {"this_study": "a finding of this paper's own data or analysis (we found, our results)",
                                "prior_literature": "a finding attributed to earlier work, usually with a citation",
                                "mixed": "compares or combines this paper's finding with cited work",
                                "speculative": "a conjecture, implication or proposal that no data here tests"}},
    }
    links_by_claim: dict[str, list[str]] = {}
    for l in kg.get("evidence_links", []):
        if l.get("link_object") in claims and l.get("link_subject") in results and l.get("link_relation") in (
                "supports", "partially_supports"):
            links_by_claim.setdefault(l["link_object"], []).append(l["link_subject"])
    for cid, c in claims.items():
        rs = [results[r] for r in links_by_claim.get(cid, [])]
        state = (f"CLAIM ({c.get('claim_location')}): {c.get('statement_text')}\nQUOTE: {q(c)}\n\nRESULTS LINKED AS "
                 "SUPPORT:\n" + ("\n".join(f"- {r.get('label')}: {r.get('description') or ''} "
                                            f"{[v.get('raw_text') for v in (r.get('values') or [])]} QUOTE: {q(r)}"
                                            for r in rs) or "(none)"))
        # support against this paper's results is asked only of claims about this paper's findings
        own = c.get("claim_origin") in (None, "this_study", "mixed")
        qs = {k: v for k, v in strength_q.items() if k != "support" or (rs and own)}
        recs.append({"id": f"claim:{cid}", "state": state, "questions": qs})
        meta[f"claim:{cid}"] = {"claim": cid, "strength": c.get("claim_strength"), "hedged": c.get("hedged"),
                                "origin": c.get("claim_origin"), "n_results": len(rs)}
    # result -> claim links: SciFact-style relation, with the paper-kg label set
    rel = {"supports": "the result shows what the claim says", "partially_supports":
           "the result shows part of the claim, or a narrower version of it",
           "contradicts": "the result shows the opposite of the claim", "does_not_address": "the result is about "
           "something else, or cannot tell whether the claim is right (extrapolation)"}
    for l in kg.get("evidence_links", []):
        c, r = claims.get(l.get("link_object")), results.get(l.get("link_subject"))
        if not (c and r):
            continue
        state = (f"CLAIM: {c.get('statement_text')}\nCLAIM QUOTE: {q(c)}\n\nRESULT: {r.get('label')}: "
                 f"{r.get('description') or ''} {[v.get('raw_text') for v in (r.get('values') or [])]}\n"
                 f"RESULT QUOTE: {q(r)}")
        recs.append({"id": f"link:{l['id']}", "state": state, "questions": {"relation": {
            "type": "choice", "instructions": "What does the result say about the claim?", "criteria": rel}}})
        meta[f"link:{l['id']}"] = {"link": l["id"], "relation": l.get("link_relation")}
    # candidate claims the extraction may have missed: cue sentences in claim-bearing sections
    covered = [_norm(e.get("quote", "")) for c in claims.values() for e in (c.get("evidence") or [])]
    doc = read_json(w / "parsed" / "document.json", {}) or {}
    seen = set()
    for b in doc.get("blocks", []):
        sec = (b.get("section_path") or "").lower()
        if b.get("version") not in (None, "dv:jats") and any(x.get("version") == "dv:jats" for x in doc.get("blocks", [])[:5]):
            continue
        if not any(s in sec for s in CLAIM_SECTIONS) or b.get("kind") not in (None, "paragraph", "abstract"):
            continue
        for s in sentences(b.get("text", "")):
            n = _norm(s)
            if n in seen or not CLAIM_CUES.search(s) or any(n[:60] in cv or cv[:60] in n for cv in covered if cv):
                continue
            seen.add(n)
            rid = f"cand:{b.get('block_id')}:{len(seen)}"
            recs.append({"id": rid, "state": f"SECTION: {b.get('section_path')}\nSENTENCE: {s}", "questions": {
                "is_claim": {"type": "noul", "instructions": "Does this sentence state a finding or conclusion of "
                             "THIS paper (not background, not someone else's work, not a plan)?"}}})
            meta[rid] = {"block_id": b.get("block_id"), "page": b.get("page"), "section": b.get("section_path"),
                         "sentence": s, "hedge_words": sorted({m.lower() for m in HEDGES.findall(s)})}
    return recs, meta


def p_of(ans: dict, key: str):
    a = (ans or {}).get(key) or {}
    if isinstance(a, dict):
        if "probabilities" in a:
            return a["probabilities"]
        if "noul" in a:  # SystemOne yes/no: probability of true
            return a["noul"]
        if "p_true" in a:
            return a["p_true"]
        if "value" in a:
            return a["value"]
    return a


def top(probs) -> tuple[str | None, float | None]:
    if isinstance(probs, dict) and probs:
        k = max(probs, key=lambda x: probs[x])
        return k, probs[k]
    return None, None


ORIGIN_PROMPT = """## Your task: classify each claim's origin

Each item is a claim from a paper with the sentence(s) it was quoted from. Decide whose finding the claim states,
from the sentence itself (its verbs, "we found" versus "has been shown", its citation markers), not from where it
sits in the paper:

- this_study: a finding of this paper's own data or analysis ("we found", "our results show")
- prior_literature: a finding attributed to earlier work, usually with a citation ("has been shown [12]")
- mixed: one sentence comparing or combining this study's finding with cited work ("consistent with [12], we found")
- speculative: a conjecture, interpretation, implication or proposal that no data here or cited tests

Return every id once, with a one-sentence rationale naming the words that decided it.
"""


def cmd_origin(a) -> int:
    """Migration for work extracted before claim_origin existed: classify only the claims that lack it (or are
    "unknown"), from each claim's text and quotes, and write the value into the fragment that holds the claim.
    Nothing is re-extracted. Run run.py verify afterwards."""
    w = a.work
    where = {}
    frags = {}
    for f in sorted((w / "extractions").glob("[1-5]*.json")):
        d = read_json(f, {}) or {}
        for i, c in enumerate(d.get("claims") or []):
            if isinstance(c, dict) and c.get("id") and c.get("claim_origin") in (None, "", "unknown"):
                where[c["id"]] = (f, i)
                frags[f] = d
    if not where:
        print("origin: every claim has a claim_origin")
        return 0
    runner = Runner(a, make_backend(a))
    origins = enum_values("ClaimOrigin")
    ids = list(where)
    done = 0
    for k in range(0, len(ids), a.chunk):
        chunk = ids[k:k + a.chunk]
        items = []
        for cid in chunk:
            f, i = where[cid]
            c = frags[f]["claims"][i]
            items.append({"id": cid, "statement": c.get("statement_text") or c.get("label"),
                          "quotes": [e.get("quote") for e in c.get("evidence") or [] if isinstance(e, dict) and e.get("quote")]})
        schema = {"type": "object", "required": ["claims"], "properties": {"claims": {"type": "array", "items": {
            "type": "object", "required": ["id", "claim_origin", "rationale"], "properties": {
                "id": {"type": "string", "enum": chunk}, "claim_origin": {"type": "string", "enum": origins},
                "rationale": {"type": "string"}}}}}}
        prompt = ORIGIN_PROMPT + "\n## Claims\n\n```json\n" + json.dumps(items, ensure_ascii=False, indent=1) + "\n```\n"
        data, _ = runner.ask(a.chat, prompt, [], schema, "origin", w / "llm" / f"origin.{k // a.chunk + 1}.raw.json")
        for r in data.get("claims") or []:
            if isinstance(r, dict) and r.get("id") in where and r.get("claim_origin") in origins:
                f, i = where.pop(r["id"])
                frags[f]["claims"][i]["claim_origin"] = r["claim_origin"]
                done += 1
    for f, d in frags.items():
        write_json(f, d)
    print(f"origin: {done} claim(s) classified; {len(where)} left without one (merge sets them to unknown, I23)")
    print(f"next: python scripts/run.py verify {w}")
    return 0 if not where else 1


def cmd_s1check(a) -> int:
    """Cross-check the model's labels with SystemOne decision models (independent, probability-scored):
    claim strength and hedging against the wording, claim support against linked results (the
    asta check-claims rule: no more than the quote says), each result->claim link's relation, and
    cue sentences no claim covers. Disagreements are written for the review step; nothing is changed."""
    w = a.work
    b = make_backend(a)
    if not isinstance(b, OrcdBackend):
        raise SystemExit("s1check needs the orcd backend (SystemOne decision models)")
    recs, meta = s1_records(w)
    if not recs:
        print("s1check: no claims or links in extractions/verified.json (run.py verify first)")
        return 1
    d = w / "llm"
    d.mkdir(exist_ok=True)
    inp, out = d / "s1_input.jsonl", d / "s1_output.jsonl"
    inp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
    os.chmod(inp, 0o600)
    dummy = d / "s1_default_questions.json"
    dummy.write_text(json.dumps({"x": {"type": "noul"}}))
    b.batch("decide", a.decider, "-Q", dummy, inp, out, a.threshold)
    got = {}
    for ln in out.read_text().splitlines():
        try:
            r = json.loads(ln)
            got[str(r.get("id"))] = r
        except json.JSONDecodeError:
            continue
    flags = {"claim_strength": [], "hedged": [], "claim_origin": [], "claim_support": [], "link_relation": [],
             "missed_claims": [],
             "needs_review": [], "errors": []}
    for rid, m in meta.items():
        r = got.get(rid)
        if not r or r.get("status") == "error":
            flags["errors"].append({"id": rid, "error": (r or {}).get("error", {}).get("type", "missing")})
            continue
        ans = r.get("answers") or {}
        if r.get("status") == "needs_review":
            flags["needs_review"].append(rid)
        if rid.startswith("claim:"):
            k, p = top(p_of(ans, "strength"))
            if k and m["strength"] and k != m["strength"]:
                flags["claim_strength"].append({"claim": m["claim"], "extracted": m["strength"], "s1": k, "p": p})
            ph = p_of(ans, "hedged")
            ph = ph.get("true") if isinstance(ph, dict) else ph
            if isinstance(ph, (int, float)) and m["hedged"] is not None and (ph >= 0.5) != bool(m["hedged"]):
                flags["hedged"].append({"claim": m["claim"], "extracted": m["hedged"], "p_hedged": ph})
            k, p = top(p_of(ans, "origin"))
            if k and m["origin"] and k != m["origin"]:
                flags["claim_origin"].append({"claim": m["claim"], "extracted": m["origin"], "s1": k, "p": p})
            k, p = top(p_of(ans, "support"))
            if k in ("weak", "unsupported"):
                flags["claim_support"].append({"claim": m["claim"], "s1": k, "p": p, "n_results": m["n_results"]})
        elif rid.startswith("link:"):
            k, p = top(p_of(ans, "relation"))
            if k and k != m["relation"]:
                flags["link_relation"].append({"link": m["link"], "extracted": m["relation"], "s1": k, "p": p})
        else:
            pc = p_of(ans, "is_claim")
            pc = pc.get("true") if isinstance(pc, dict) else pc
            if isinstance(pc, (int, float)) and pc >= 0.5:
                flags["missed_claims"].append({**m, "p_claim": pc})
    report = {"at": now_iso(), "decider": a.decider, "threshold": a.threshold, "records": len(recs),
              "counts": {k: len(v) for k, v in flags.items()}, **flags,
              "note": "Candidates for the review step (prompts/judge_review.md): a SystemOne model disagreed with the "
                      "extraction. Probabilities are the decider's; a disagreement is not an error until checked."}
    write_json(w / "checks" / "_s1_checks.json", report)
    print(f"checks/_s1_checks.json: {len(recs)} record(s) scored; {report['counts']}")
    return 0


# ---------------------------------------------------------------- introspection (coverage ledger)

CONTENT_CRITERIA = {
    "has_information": "states a specific fact a structured record of the paper should hold (a method detail, "
                       "parameter, sample, material, measurement, statistic, result, claim, limitation, named entity, "
                       "or a funding, ethics, data or code statement) that the records listed do not already hold",
    "restates": "repeats information that the records listed, or another part of the paper, already hold",
    "rhetorical": "signposting, a transition or framing with no fact of its own",
    "general_background": "general background or motivation without a specific, citable fact",
    "boilerplate": "template or legal text (license, copyright, standard journal wording, a bare label)",
}
INTROSPECT_KINDS = ("sentence", "heading", "table_cell", "reference")
FIGURE_KINDS = ("figure", "panel")

INTROSPECT_PROMPT = """## Your task: examine parts of a paper that no extracted record cites

Each item is one unit of the paper (a sentence, a heading, a table cell or a reference) with its section and the records
already extracted from the same paragraph or table. Label every item with exactly one of:

{criteria}

Judge the unit itself. "has_information" means the knowledge graph is missing something this unit states; say what,
in a few words (the kind of fact, not a quote). For any other label, give the reason in a few words.
Return every id once.
"""

FIGURE_PROMPT = """## Your task: examine a figure the extraction did not read

The image is {label} of the paper. Its caption, and the records already extracted from the caption, are below.
For the figure as a whole and for each panel listed, decide whether the IMAGE shows information a structured record
should hold that the caption and the records do not (values, trends, group differences, axes and units, sample
sizes, a diagram of the apparatus or procedure): "has_information", with what in a few words; or
"nothing_to_extract", with why (the caption already states it, a decorative or example image, a logo).
Return every id once.

CAPTION: {caption}

RECORDS FROM THE CAPTION: {records}
"""


def _labels_by_id(w: Path) -> dict[str, str]:
    kg = read_json(w / "extractions" / "verified.json", {}) or {}
    ents = read_json(w / "checks" / "entities.json", {}) or {}
    out = {}
    for k, v in list(kg.items()) + [("entity_mentions", ents.get("entity_mentions") or [])]:
        if isinstance(v, list):
            for r in v:
                if isinstance(r, dict) and r.get("id"):
                    out[r["id"]] = f"{k[:-1] if k.endswith('s') else k}: {r.get('label') or r.get('name') or r['id']}"
    return out


def introspect_items(w: Path) -> tuple[list[dict], list[dict]]:
    """(text items, figure groups) for the units of the coverage ledger that nothing cites and nobody examined."""
    import ledger
    led = ledger.build_ledger(w)
    doc = read_json(w / "parsed" / "document.json", {}) or {}
    text = {b["block_id"]: b.get("text") or "" for b in ledger.choose_blocks(doc)}
    labels = _labels_by_id(w)
    by_block: dict[str, set] = {}
    row_cells: dict[tuple, list] = {}
    for u in led["units"]:
        if u.get("block_id"):
            by_block.setdefault(u["block_id"], set()).update(u.get("records") or [])
        if u["kind"] == "table_cell":
            row = str(u.get("cell") or "").split(",")[0]
            row_cells.setdefault((u.get("table"), row), []).append(text.get(u["block_id"], ""))
            by_block.setdefault(f"table:{u.get('table')}", set()).update(u.get("records") or [])
    open_ = [u for u in led["units"] if u["disposition"] == "uncovered" and not u.get("reason")]
    items = []
    for u in open_:
        if u["kind"] not in INTROSPECT_KINDS:
            continue
        if u["kind"] in ("table_cell", "reference"):
            body = text.get(u["block_id"], "")
            ctx = "" if u["kind"] == "reference" else f"TABLE {u.get('table')}, ROW: " + " | ".join(row_cells.get((u.get("table"), str(u.get("cell") or "").split(",")[0]), []))
            recs = by_block.get(f"table:{u.get('table')}", set())
        else:
            body = text.get(u["block_id"], "")[u["char_start"]:u["char_end"]]
            ctx = ""
            recs = by_block.get(u["block_id"], set())
        items.append({"id": u["id"], "kind": u["kind"], "section": u.get("section"), "text": body, "context": ctx,
                      "h": ledger.unit_hash(body),
                      "records": sorted(labels.get(r, r) for r in recs)[:25]})
    kg = read_json(w / "extractions" / "verified.json", {}) or {}
    figs = {f["id"]: f for f in kg.get("figures") or [] if isinstance(f, dict) and f.get("id")}
    groups = []
    for fid, f in figs.items():
        ids = [u["id"] for u in open_ if u["kind"] in FIGURE_KINDS and u.get("figure") == fid]
        img = f.get("image_path")
        if ids and img and (w / img).is_file():
            cap_recs = set()
            for u in led["units"]:
                if u.get("block_kind") == "caption" and u.get("block_id") and f.get("figure_label") and \
                        re.match(re.escape(str(f.get("figure_label"))) + r"(?!\d)", text.get(u["block_id"], "")):
                    cap_recs.update(u.get("records") or [])
            groups.append({"figure": fid, "label": f.get("figure_label") or fid, "ids": ids, "image": w / img,
                           "caption": f.get("caption") or "", "records": sorted(labels.get(r, r) for r in cap_recs)[:30]})
    return items, groups


def cmd_introspect(a) -> int:
    """Label every unit of the coverage ledger that no record cites: a decision model on the orcd backend (text
    units), the chat model otherwise and for figure images. Writes checks/introspect.json and re-runs the ledger.
    Nothing is extracted here; units judged to hold information are listed as missed for a targeted pass."""
    import ledger
    w = a.work
    out_path = w / "llm" / ledger.INTROSPECT_FILE  # owner-only: the models' reasons can paraphrase the paper
    old = w / "checks" / ledger.INTROSPECT_FILE  # written there by the first version: moved to the owner-only llm/
    if old.is_file() and not out_path.exists():
        old.replace(out_path)
        print("introspect: moved checks/introspect.json to llm/ (it holds model reasons)", file=sys.stderr)
    prev = (read_json(out_path, {}) or {}).get("units") or {}
    items, groups = introspect_items(w)
    hashes = {i["id"]: i["h"] for i in items}
    prev = {k: v for k, v in prev.items() if not (k in hashes and v.get("h") and v["h"] != hashes[k])}
    items = [i for i in items if i["id"] not in prev]
    groups = [g for g in groups if not all(i in prev for i in g["ids"])]
    got: dict[str, dict] = {}
    backend = make_backend(a)
    d = w / "llm"
    if items and isinstance(backend, OrcdBackend) and a.decider:
        recs = [{"id": i["id"], "state": f"SECTION: {i['section']}\nUNIT ({i['kind']}): {i['text']}\n{i['context']}\n\n"
                 "RECORDS ALREADY EXTRACTED FROM THIS PARAGRAPH OR TABLE:\n" +
                 ("\n".join(f"- {r}" for r in i["records"]) or "(none)"),
                 "questions": {"content": {"type": "choice", "instructions": "What does this unit of the paper hold?",
                                           "criteria": CONTENT_CRITERIA}}} for i in items]
        inp, out = d / "introspect_input.jsonl", d / "introspect_output.jsonl"
        inp.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in recs))
        os.chmod(inp, 0o600)
        dummy = d / "introspect_default_questions.json"
        dummy.write_text(json.dumps({"x": {"type": "noul"}}))
        out.unlink(missing_ok=True)  # never reuse an earlier run's answers (their units may have changed)
        try:
            backend.batch("decide", a.decider, "-Q", dummy, inp, out, a.threshold)
        except LLMError as e:  # the chat model takes the units over
            print(f"  introspect: the decider failed ({redact(e)[-200:]}); the chat model labels its units", file=sys.stderr)
        for ln in (out.read_text().splitlines() if out.exists() else []):
            try:
                r = json.loads(ln)
            except json.JSONDecodeError:
                continue
            if r.get("status") == "error":
                continue
            k, p = top(p_of(r.get("answers") or {}, "content"))
            if k in CONTENT_CRITERIA:
                got[str(r.get("id"))] = {"label": "has_information" if k == "has_information" else "nothing_to_extract",
                                         "category": k, "h": hashes.get(str(r.get("id"))), "reason": f"{k}: {CONTENT_CRITERIA[k]}", "p": p,
                                         "model": a.decider}
        items = [i for i in items if i["id"] not in got]  # what the decider could not score goes to the chat model
    runner = Runner(a, backend)
    crit = "\n".join(f"- {k}: {v}" for k, v in CONTENT_CRITERIA.items())
    for k in range(0, len(items), a.chunk):
        chunk = items[k:k + a.chunk]
        ids = [i["id"] for i in chunk]
        schema = {"type": "object", "required": ["units"], "properties": {"units": {"type": "array", "items": {
            "type": "object", "required": ["id", "label", "reason"], "properties": {
                "id": {"type": "string", "enum": ids}, "label": {"type": "string", "enum": list(CONTENT_CRITERIA)},
                "reason": {"type": "string"}}}}}}
        prompt = INTROSPECT_PROMPT.format(criteria=crit) + "\n## Units\n\n```json\n" + json.dumps(
            [{x: i[x] for x in ("id", "kind", "section", "text", "context", "records")} for i in chunk],
            ensure_ascii=False, indent=1) + "\n```\n"
        try:
            data, _ = runner.ask(a.chat, prompt, [], schema, "introspect", d / f"introspect.{k // a.chunk + 1}.raw.json")
        except LLMError as e:
            print(f"  introspect: chunk {k // a.chunk + 1} failed ({redact(e)[-200:]}); its units stay unexamined",
                  file=sys.stderr)
            continue
        for r in data.get("units") or []:
            if isinstance(r, dict) and r.get("id") in ids and r.get("label") in CONTENT_CRITERIA:
                got[r["id"]] = {"label": "has_information" if r["label"] == "has_information" else "nothing_to_extract",
                                "category": r["label"], "h": hashes.get(r["id"]), "reason": f"{r['label']}: {r.get('reason') or ''}".strip(),
                                "model": a.chat}
    sees_images = isinstance(backend, (OrcdBackend, AnthropicBackend, OpenAIBackend))
    if a.figures and groups and not sees_images:
        print(f"  introspect: this backend sends no images; {len(groups)} figure(s) stay unexamined", file=sys.stderr)
    if a.figures and sees_images:
        for g in groups:
            schema = {"type": "object", "required": ["units"], "properties": {"units": {"type": "array", "items": {
                "type": "object", "required": ["id", "label", "reason"], "properties": {
                    "id": {"type": "string", "enum": g["ids"]},
                    "label": {"type": "string", "enum": ["has_information", "nothing_to_extract"]},
                    "reason": {"type": "string"}}}}}}
            prompt = FIGURE_PROMPT.format(label=g["label"], caption=g["caption"], records="; ".join(g["records"]) or "(none)")
            prompt += "\nIDS: " + ", ".join(g["ids"]) + "\n"
            try:
                data, _ = runner.ask(a.chat, prompt, [readable_image(w, g["image"])], schema, "introspect_figure",
                                     d / f"introspect.{g['figure']}.raw.json")
            except (LLMError, OSError, ValueError, ImportError) as e:
                print(f"  introspect: figure {g['figure']} failed ({redact(e)[-200:]}); it stays unexamined", file=sys.stderr)
                continue
            for r in data.get("units") or []:
                if isinstance(r, dict) and r.get("id") in g["ids"] and r.get("label") in ("has_information", "nothing_to_extract"):
                    got[r["id"]] = {"label": r["label"], "category": "figure_image",
                                    "reason": f"{r['label']}: {r.get('reason') or ''}".strip(), "model": a.chat}
    write_json(out_path, {"at": now_iso(), "criteria": CONTENT_CRITERIA, "units": {**prev, **got},
                          "note": "Labels of units no record cites. A decision model's label is its top choice; "
                                  "has_information marks an extraction gap, the rest are reasons nothing was recorded."})
    os.chmod(out_path, 0o600)
    led = ledger.build_ledger(w)
    write_json(w / "checks" / ledger.LEDGER_FILE, led)
    t = led["summary"]["total"]
    ledger.record_stage(w, t)
    n_has = sum(1 for v in got.values() if v["label"] == "has_information")
    print(f"introspect: {len(got)} unit(s) labelled ({n_has} hold information the graph lacks, {len(got) - n_has} "
          f"nothing to extract); ledger: {t['unexamined']} of {t['units']} units not examined, {t['missed']} missed")
    left = sum(1 for u in led["units"] if u["disposition"] == "uncovered" and not u.get("reason")
               and u["kind"] in INTROSPECT_KINDS + (FIGURE_KINDS if a.figures and sees_images else ()))
    if left:
        print(f"introspect: {left} unit(s) it should have labelled are still unexamined (a failed request); "
              "run it again", file=sys.stderr)
        return 2
    return 0


# ---------------------------------------------------------------- assess + review


def loose(props: dict) -> dict:
    return {"type": "object", "additionalProperties": False, "properties": props}


def cmd_assess(a) -> int:
    w = a.work
    runner = Runner(a, make_backend(a))
    if (read_json(w / "extractions" / "profile.json", {}) or {}).get("status") == "confirmed":
        # select again now that the graph exists: its consistency guard puts items an analytic classification set
        # not applicable back on the worklist when the graph holds empirical records (select_checklists.py)
        subprocess.call([PY, str(HERE / "select_checklists.py"), "select", str(w)])
    todo = read_json(w / "checks" / "_checklist_todo.json")
    if todo is None:
        raise SystemExit("checks/_checklist_todo.json missing: confirm the profile (classify) and run "
                         "select_checklists.py select first")
    verified = json.dumps(compact(read_json(w / "extractions" / "verified.json", {}) or {}), ensure_ascii=False)
    base = (prompt_text("extraction_contract.md", "assess_gaps.md") + "\n\n" + LOCAL_RULES +
            "\n## Inputs\n\n### checks/_checklist_todo.json\n```json\n" + json.dumps(todo, ensure_ascii=False) +
            "\n```\n\n### extractions/verified.json (records you may cite by id)\n```json\n" + verified + "\n```\n")
    s1 = read_json(w / "checks" / "_s1_checks.json")
    if s1:
        base += "\n### checks/_s1_checks.json (SystemOne disagreements; candidates only)\n```json\n" + \
                json.dumps({k: s1.get(k, []) for k in ("claim_support", "claim_strength", "hedged", "claim_origin")}, ensure_ascii=False) + "\n```\n"
    files = [w / "parsed" / "fulltext.md"]
    req_item = {"type": "object", "additionalProperties": True,
                "required": ["id", "check", "args", "concerns", "title", "finding_type", "severity_if_failed", "rationale"],
                "properties": {"id": {"type": "string"}, "check": {"type": "string"}, "args": {"type": "object"},
                               "concerns": {"type": "array", "items": {"type": "string"}},
                               "title": {"type": "string"}, "finding_type": {"type": "string",
                                                                             "enum": enum_values("FindingType") or None},
                               "severity_if_failed": {"type": "string", "enum": enum_values("Severity") or None},
                               "rationale": {"type": "string"}, "constructive_suggestion": {"type": "string"}}}
    for k in ("finding_type", "severity_if_failed"):
        if req_item["properties"][k]["enum"] is None:
            del req_item["properties"][k]["enum"]
    jobs = [
        ("check_requests", {"type": "object", "additionalProperties": False, "required": ["requests"],
                            "properties": {"requests": {"type": "array", "items": req_item}}},
         "Write checks/check_requests.json only (section 1): check requests whose inputs are located numbers.",
         w / "checks" / "check_requests.json", False),
        ("judgment", require_concerns(quoted(sub_schema(["findings", "negative_facts"]))),
         "Write checks/judgment.json only: findings that need reading (not arithmetic) and negative facts.",
         w / "checks" / "judgment.json", True),
    ]
    rc = 0
    parts = set(a.parts.split(","))
    for name, schema, task, dest, fragment in jobs:
        if name not in parts:
            continue
        prompt = base + f"\n## Your task\n\n{task}\n"
        if name == "check_requests":
            prompt += ("\n### Executable checks (use these argument names exactly)\n" +
                       check_signatures(todo.get("deterministic_checks") or []) + "\n")
        try:
            if fragment:
                runner.fragment(w, a.chat, prompt, files, schema, name, dest, f"run:local-assess-{name}",
                                f"assess {name} ({a.chat})", "assess")
            else:
                data, _ = runner.ask(a.chat, prompt, files, schema, name, w / "llm" / f"{name}.raw.json")
                write_json(dest, data)
                print(f"{dest.relative_to(w)}: {len(data.get('requests', []))} request(s)")
        except LLMError as e:
            print(f"assess {name}: {redact(e)}", file=sys.stderr)
            rc = 1
    try:
        if "checklists" in parts and assess_checklists(a, runner, w, base, files, todo):
            rc = 1
    except LLMError as e:
        print(f"assess checklists: {redact(e)}", file=sys.stderr)
        rc = 1
    # ids the artifact probe owns (nf:no-*) stay the probe's; a model record with the same id is renamed
    # (artifacts/probe.py writes nf:no-* during the audit, which runs after this step)
    probe = record_ids(read_json(w / "checks" / "artifacts.json", {}) or {})
    jd = read_json(w / "checks" / "judgment.json")
    if jd:
        for r in jd.get("negative_facts", []) + jd.get("findings", []):
            rid = r.get("id") or ""
            if rid in probe or rid.startswith("nf:no-"):
                r["id"] = "nf:llm-" + rid.split(":", 1)[1] if rid.startswith("nf:") else f"{rid}-llm"
        write_json(w / "checks" / "judgment.json", jd)
    for script in ("run_checks.py", "compare_tables.py"):
        subprocess.call([PY, str(HERE / script), str(w)])
    try:
        requote_checks(a, runner, w)
    except LLMError as e:
        print(f"requote checks: {redact(e)}", file=sys.stderr)
    if "check_requests" in parts:
        try:
            req_schema = next(j[1] for j in jobs if j[0] == "check_requests")
            sig = check_signatures(todo.get("deterministic_checks") or [])
            repair_requests(a, runner, w, base + "\n### Executable checks\n" + sig + "\n", files, req_schema)
        except LLMError as e:
            print(f"check request repair: {redact(e)}", file=sys.stderr)
    print(f"next: python scripts/run.py audit {w}")
    return rc


def check_signatures(names: list[str]) -> str:
    """The executable checks' Python signatures and first doc lines, so requests name real arguments."""
    import inspect
    sys.path.insert(0, str(HERE))
    from checks import stats_core as sc
    out = []
    for n in names:
        fn = getattr(sc, n, None)
        if fn is None or n not in getattr(sc, "__all__", []):
            continue
        doc = (inspect.getdoc(fn) or "").split("\n")[0]
        out.append(f"- {n}{inspect.signature(fn)}" + (f": {doc}" if doc else ""))
    return "\n".join(out)


def repair_requests(a, runner: Runner, w: Path, base: str, files: list[Path], schema: dict) -> None:
    """One round: rejected requests go back with run_checks.py's reasons; the model fixes or drops them."""
    rep = read_json(w / "checks" / "checks_report.json", {}) or {}
    rej = rep.get("requests_rejected") or []
    if not rej:
        return
    doc = read_json(w / "checks" / "check_requests.json", {}) or {}
    reqs = doc.get("requests", [])
    bad = {r["id"]: r["reason"] for r in rej if r.get("id")}
    todo = [r for r in reqs if r.get("id") in bad]
    prompt = (base + "\n## Your task: fix rejected check requests\n\nrun_checks.py rejected the requests below "
              "(reason after each). Return corrected versions using the exact argument names in the signatures, "
              "with every number located in the records named in `concerns`. Omit a request that cannot be fixed "
              "from located numbers.\n\n" + "\n".join(f"- {json.dumps(r, ensure_ascii=False)}\n  REJECTED: {bad[r['id']]}"
                                                   for r in todo))
    data, _ = runner.ask(a.chat, prompt, files, schema, "check_requests", w / "llm" / "check_requests.repair.json")
    keep = [r for r in reqs if r.get("id") not in bad]
    doc["requests"] = keep + data.get("requests", [])
    write_json(w / "checks" / "check_requests.json", doc)
    subprocess.call([PY, str(HERE / "run_checks.py"), str(w)], stdout=subprocess.DEVNULL)
    left = len((read_json(w / "checks" / "checks_report.json", {}) or {}).get("requests_rejected") or [])
    print(f"check requests: {len(todo)} rejected sent back; {len(data.get('requests', []))} returned; {left} still rejected")


def assess_checklists(a, runner: Runner, w: Path, base: str, files: list[Path], todo: dict) -> list[str]:
    """One assessment per worklist item, in chunks; each chunk's schema pins its exact item ids, so no item is
    skipped or invented. The script writes the records the way assess_gaps.md specifies.

    A chunk with no valid reply after the runner's attempts is split in half and each half asked again, down to
    single items, so one hard item costs only itself. What was assessed is always written; the ids that still
    have no assessment are printed and returned (the caller exits non-zero for them)."""
    items = todo.get("items") or []
    sections = [x.get("id") for x in (read_json(w / "extractions" / "02_components.json", {}) or {}).get("sections", [])
                if x.get("id")]
    ev = _strip(_no_evidence_id({"Evidence": DEFS["Evidence"]})["Evidence"])
    verdicts = enum_values("ChecklistVerdict")
    records, started, agent = [], now_iso(), None
    size = max(1, a.chunk)
    queue = [(c, items[c:c + size]) for c in range(0, len(items), size)]
    failed: list[str] = []
    while queue:
        c, chunk = queue.pop(0)
        ids = [i["id"] for i in chunk]
        schema = {"type": "object", "additionalProperties": False, "required": ["assessments"], "properties": {
            "assessments": {"type": "array", "minItems": len(chunk), "maxItems": len(chunk), "items": {
                "type": "object", "additionalProperties": False,
                "required": ["item", "verdict", "rationale", "searched_sections", "evidence", "confidence"],
                "properties": {"item": {"type": "string", "enum": ids},
                               "verdict": {"type": "string", "enum": verdicts},
                               "rationale": {"type": "string"},
                               "searched_sections": {"type": "array", "items": {"type": "string", "enum": sections}
                                                     if sections else {"type": "string"}},
                               "concerns": {"type": "array", "items": {"type": "string"}},
                               "evidence": {"type": "array", "items": {"$ref": "#/$defs/Evidence"}},
                               "confidence": {"type": "number", "minimum": 0, "maximum": 1}}}}},
            "$defs": {"Evidence": ev, **{k: _strip(DEFS[k]) for k in _reach(ev)}}}
        quoted(schema)
        prompt = (base + "\n## Your task: checklist assessments, items " f"{c + 1}-{c + len(chunk)} of {len(items)}\n\n"
                  "One assessment per item below, in any order. reported / partially_reported need a verbatim quote "
                  "in evidence; not_reported needs searched_sections and empty evidence; use unclear when the item "
                  "could be in an unretrieved supplement.\n\n```json\n" + json.dumps(chunk, ensure_ascii=False) + "\n```")
        try:
            data, prov = runner.ask(a.chat, prompt, files, schema, "checklists",
                                    w / "llm" / f"checklists.{c + 1}-{c + len(chunk)}.raw.json")
        except LLMError as e:
            if len(chunk) > 1:
                half = (len(chunk) + 1) // 2
                print(f"  checklists {c + 1}-{c + len(chunk)}: no valid reply ({redact(e)[-200:]}); "
                      f"asking {c + 1}-{c + half} and {c + half + 1}-{c + len(chunk)} separately", file=sys.stderr)
                queue[:0] = [(c, chunk[:half]), (c + half, chunk[half:])]
            else:
                print(f"  checklists {c + 1}: no valid reply for {ids[0]} ({redact(e)[-200:]})", file=sys.stderr)
                failed.append(ids[0])
            continue
        agent = agent or agent_record(runner.backend, a.chat, prov)
        by = {i["id"]: i for i in chunk}
        seen = set()
        for r in data.get("assessments", []):
            it = by.get(r.get("item"))
            if not it or it["id"] in seen:
                continue
            seen.add(it["id"])
            has_quote = bool(r.get("evidence"))
            rec = {"id": f"ca:{it['checklist']}:{it['id'].split(':')[-1]}",
                   "label": f"{it['checklist']} {it['id'].split(':')[-1]}"[:60], "checklist": it["checklist"],
                   "item_id": it["id"].split(":")[-1], "item_text": it.get("text"), "verdict": r["verdict"],
                   "extraction_method": "text_stated" if has_quote else "computed", "rationale": r.get("rationale"),
                   "confidence": r.get("confidence")}
            if has_quote:
                rec["evidence"] = r["evidence"]
            if r.get("searched_sections"):
                rec["searched_sections"] = r["searched_sections"]
            if r.get("concerns"):
                rec["concerns"] = r["concerns"]
            records.append(rec)
        missing = [i for i in ids if i not in seen]
        print(f"  checklists {c + 1}-{c + len(chunk)}: {len(seen)} assessed" + (f", missing {missing}" if missing else ""))
        if missing:  # a reply that repeated an item instead of answering another: ask for the skipped ones again
            left = [i for i in chunk if i["id"] in missing]
            if len(left) < len(chunk):  # strictly smaller, so this ends
                queue[:0] = [(c + chunk.index(left[0]), left)]
            elif len(chunk) > 1:  # nothing usable came back: split as for a failed reply
                half = (len(chunk) + 1) // 2
                queue[:0] = [(c, chunk[:half]), (c + half, chunk[half:])]
            else:
                failed.extend(missing)
    dest = w / "checks" / "checklists.json"
    write_json(dest, stamp({"checklist_assessments": records}, "run:local-assess-checklists",
                           f"assess checklists ({a.chat})", "assess", agent or agent_record(runner.backend, a.chat, {}),
                           doc_versions(w), started))
    errs = validate(dest, w)
    from collections import Counter
    print(f"checks/checklists.json: {len(records)} of {len(items)} item(s); verdicts "
          f"{dict(Counter(r['verdict'] for r in records))}; {len(errs)} validation problem(s)")
    if failed:
        print(f"checklists: {len(failed)} item(s) without an assessment (no valid model reply): {failed}; "
              "rerun assess to try them again", file=sys.stderr)
    return failed


def _reach(node) -> set[str]:
    out: set[str] = set()
    _refs(node, out)
    return out


def review_checks(w: Path) -> dict:
    """What the judge reviews, in priority order (judge_review.md): every judgment finding, deterministic findings
    that did not pass, rubric scores, and the checklist answers that are not `reported`. Passing checks and
    reported checklist items are counted, not sent."""
    from collections import Counter
    det = (read_json(w / "checks" / "deterministic.json", {}) or {}).get("findings", [])
    judg = read_json(w / "checks" / "judgment.json", {}) or {}
    cl = (read_json(w / "checks" / "checklists.json", {}) or {}).get("checklist_assessments", [])
    keep = lambda r: {k: v for k, v in compact({"x": [r]})["x"][0].items() if k != "item_text"}  # noqa: E731
    return {
        "judgment_findings": [keep(r) for r in judg.get("findings", [])],
        "negative_facts": [keep(r) for r in judg.get("negative_facts", [])],
        "deterministic_not_passed": [keep(r) for r in det if r.get("finding_type") != "check_passed"],
        "deterministic_counts": dict(Counter(r.get("check_id", "?").split(":")[0] for r in det)),
        "rubric": (read_json(w / "checks" / "reproducibility.json", {}) or {}).get("rubric_scores", []),
        "checklist_counts": dict(Counter(r.get("verdict") for r in cl)),
        "checklist_not_reported": [keep(r) for r in cl if r.get("verdict") != "reported"],
    }


def cap_strings(node, limit: int = 4000):
    """Give every free-text string in a JSON Schema a maxLength (those with an enum, pattern, const or their own cap
    are left alone), in place, so a constrained model that loops inside any string must close it. The default is
    long enough for a verbatim paragraph quote."""
    if isinstance(node, dict):
        t = node.get("type")
        if (t == "string" or (isinstance(t, list) and "string" in t)) and not any(
                k in node for k in ("enum", "pattern", "const", "maxLength", "format")):
            node["maxLength"] = limit
        for v in node.values():
            cap_strings(v, limit)
    elif isinstance(node, list):
        for v in node:
            cap_strings(v, limit)
    return node


def require_concerns(schema: dict) -> dict:
    """A Finding must name the node(s) it concerns (SHACL I8): make `concerns` a required, non-empty array in the
    grammar, or a constrained model can leave it out (seen: every judgment finding of one run had none)."""
    d = schema.get("$defs", {}).get("Finding")
    if d and "concerns" in d.get("properties", {}):
        c = d["properties"]["concerns"]
        c["type"] = "array"
        c["minItems"] = 1
        d["required"] = sorted(set(d.get("required", [])) | {"concerns"})
    return schema


def review_schema() -> dict:
    """The judge review's reply: operations on the extraction and coverage gaps. Every free-text string is capped
    (cap_strings), including the Finding and Evidence records an add_finding or correct operation carries: gemma4 was
    seen looping inside an operation note and inside a finding's suggested_verification."""
    fs = require_concerns(quoted(sub_schema(["findings"])))
    op = {"type": "object", "additionalProperties": False, "required": ["op", "target", "note"],
          "properties": {"op": {"type": "string", "enum": ["confirm", "set_status", "set_severity", "note", "correct",
                                                          "drop", "add_finding"]},
                         # length caps: a constrained model that falls into a repetition loop inside a string
                         # must close it instead of running to --max-tokens (seen: one note repeated to 120 KB)
                         "target": {"type": "string", "maxLength": 200}, "note": {"type": "string", "maxLength": 1500},
                         "finding_status": {"type": "string", "enum": enum_values("FindingStatus")},
                         "severity": {"type": "string", "enum": enum_values("Severity")},
                         "slot": {"type": "string", "maxLength": 120},
                         "value": {"type": ["string", "number", "boolean"], "maxLength": 3000},
                         "evidence": {"type": "array", "items": {"$ref": "#/$defs/Evidence"}},
                         # the record ids a rubric score correction relies on (score_rubric.py requires them)
                         "based_on": {"type": "array", "items": {"type": "string", "maxLength": 200}},
                         "record": {"$ref": "#/$defs/Finding"}}}
    schema = {"type": "object", "additionalProperties": False, "required": ["operations"], "$defs": fs["$defs"],
              "properties": {
        "operations": {"type": "array", "items": op},
        "coverage_gaps": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                                                     "properties": {"section": {"type": "string", "maxLength": 200},
                                                                    "missing": {"type": "string", "maxLength": 1500}}}}}}
    cap_strings(schema)
    return schema


def kg_parts(kg: dict, n: int) -> list[dict]:
    """Split a compact KG into n parts with about equal numbers of records, in order. Record lists are divided;
    every other value (paper metadata) goes into every part. Empty parts are dropped."""
    items = [(k, r) for k, v in kg.items() if isinstance(v, list) for r in v]
    shared = {k: v for k, v in kg.items() if not isinstance(v, list)}
    size = max(1, -(-len(items) // max(1, n)))
    parts = []
    for i in range(0, len(items), size):
        part = dict(shared)
        for k, r in items[i:i + size]:
            part.setdefault(k, []).append(r)
        parts.append(part)
    return parts or [dict(shared)]


def kg_records(kg: dict) -> int:
    return sum(len(v) for v in kg.values() if isinstance(v, list))


def record_ids(kg: dict) -> set[str]:
    return {r["id"] for v in kg.values() if isinstance(v, list) for r in v if isinstance(r, dict) and r.get("id")}


def mentioned_ids(x) -> set[str]:
    """Every string value in a JSON value (ids are among them)."""
    if isinstance(x, dict):
        return set().union(*(mentioned_ids(v) for v in x.values())) if x else set()
    if isinstance(x, list):
        return set().union(*(mentioned_ids(v) for v in x)) if x else set()
    return {x} if isinstance(x, str) else set()


def route_s1(s1: dict | None, ids: set[str], first: bool, all_ids: set[str]) -> dict | None:
    """The SystemOne candidates for one review part: an item goes to the part holding a record it names; an item
    naming no record of the extraction goes to the first part. Non-list values (counts, note) are kept as they are."""
    if not s1:
        return None
    out, kept = {}, 0
    for k, v in s1.items():
        if not isinstance(v, list):
            out[k] = v
            continue
        mine = []
        for it in v:
            named = mentioned_ids(it) & all_ids
            if (named & ids) if named else first:
                mine.append(it)
        out[k], kept = mine, kept + len(mine)
    return out if kept else None


def op_key(o: dict) -> str:
    """Identity of a review operation, for merging parts: identical operations (notes aside) count once."""
    return json.dumps({k: v for k, v in o.items() if k != "note"}, sort_keys=True, ensure_ascii=False)


def cmd_review(a) -> int:
    w = a.work
    runner = Runner(a, make_backend(a))
    flow = read_json(w / "llm" / "flow_report.json", {}) or {}
    if flow.get("model") == a.chat and not a.same_model:
        raise SystemExit(f"review: {a.chat} wrote the extraction; the judge must be a different model "
                         "(--chat gemma4, or --same-model to accept a weaker review)")
    kg = compact(read_json(w / "extractions" / "verified.json", {}) or {})
    checks = review_checks(w)
    s1 = read_json(w / "checks" / "_s1_checks.json")
    schema = review_schema()
    head = prompt_text("judge_review.md", "extraction_contract.md") + "\n\n" + LOCAL_RULES

    all_ids = record_ids(kg)

    def prompt(part: dict, label: str, first: bool) -> str:
        s1p = route_s1(s1, record_ids(part), first, all_ids)
        scope = ("" if not label else
                 f"\nThis is {label} of the extraction, split because the whole did not fit in one request. Review "
                 "the records in this part; report a coverage gap only for content these records should have held.\n")
        return (head + scope + "\n## Inputs\n\n### extractions/verified.json\n```json\n" +
                json.dumps(part, ensure_ascii=False) + "\n```\n\n### checks\n```json\n" +
                json.dumps(checks, ensure_ascii=False) + "\n```\n"
                + ("\n### checks/_s1_checks.json: SystemOne disagreements and possibly missed claims. Examine each; "
                   "a disagreement you confirm becomes a `correct` or `add_finding`, a missed claim a coverage gap.\n"
                   "```json\n" + json.dumps(s1p, ensure_ascii=False) + "\n```\n" if s1p else "")
                + "\nReply with operations and coverage_gaps only; the driver adds the reviewer.")

    # The whole extraction in one request when it fits; otherwise halves, recursively, until each part fits.
    # Each SystemOne item goes to the part holding the record it names (route_s1). A part's reply already saved
    # after the extraction was last merged is reused, so a rerun does not redo the parts that finished.
    replies, provs = [], []
    kg_mtime = (w / "extractions" / "verified.json").stat().st_mtime if (w / "extractions" / "verified.json").exists() else 0

    def run(part: dict, path: str, first: bool) -> None:
        label = f"part {path}" if path else ""
        raw = w / "llm" / (f"review.raw.part{path}.json" if path else "review.raw.json")
        if path and raw.exists() and raw.stat().st_mtime >= kg_mtime and (old := read_json(raw)) is not None:
            replies.append(old)
            try:
                provs.append(runner.backend.provenance(a.chat, raw) or {})
            except AttributeError:  # an in-memory provenance from a call this process did not make
                provs.append({})
            print(f"review {label}: reusing the saved reply", file=sys.stderr)
            return
        try:
            data, prov = runner.ask(a.chat, prompt(part, label, first), [w / "parsed" / "fulltext.md"], schema,
                                    "review", raw)
        except LLMError as e:
            if getattr(e, "kind", "") != "input-over-budget" or kg_records(part) < 2:
                raise
            halves = kg_parts(part, 2)
            print(f"review{' ' + label if label else ''}: {kg_records(part)} records over the input budget; "
                  f"splitting into {len(halves)}", file=sys.stderr)
            for i, h in enumerate(halves, 1):
                run(h, f"{path}.{i}" if path else str(i), first and i == 1)
            return
        replies.append(data)
        provs.append(prov)

    run(kg, "", True)
    data, seen_ops, new_ids = {"operations": []}, set(), set(record_ids(kg))
    for i, r in enumerate(replies, 1):
        for o in r.get("operations", []):
            if op_key(o) in seen_ops:
                continue  # the same operation from two parts
            seen_ops.add(op_key(o))
            rec = o.get("record") if o.get("op") == "add_finding" else None
            if isinstance(rec, dict) and rec.get("id") in new_ids:  # two parts invented the same new id
                o = {**o, "record": {**rec, "id": f"{rec['id']}-p{i}"}}
            if isinstance(o.get("record"), dict) and o["record"].get("id"):
                new_ids.add(o["record"]["id"])
            data["operations"].append(o)
    gaps, seen = [], set()
    for r in replies:
        for g in r.get("coverage_gaps", []):
            key = (g.get("section"), g.get("missing"))
            if key not in seen:
                seen.add(key)
                gaps.append(g)
    if gaps or any("coverage_gaps" in r for r in replies):
        data["coverage_gaps"] = gaps
    agent = agent_record(runner.backend, a.chat, next((p for p in provs if p), {}))
    agent["id"] = "agent:judge"
    agent["label"] = f"independent judge ({a.chat})"[:60]
    data["reviewer"] = agent
    write_json(w / "checks" / "_review.json", data)
    ops = {}
    for o in data.get("operations", []):
        ops[o.get("op")] = ops.get(o.get("op"), 0) + 1
    parts = f" from {len(replies)} parts" if len(replies) > 1 else ""
    print(f"checks/_review.json: operations {ops}; coverage gaps {len(data.get('coverage_gaps', []))}{parts}")
    print(f"next: python scripts/run.py audit {w}")
    return 0


def cmd_entities(a) -> int:
    """Entity layer on this backend: type inventory, mentions, grounding (scripts/entities.py run)."""
    import entities
    from entity_models import make
    a.chat = a.chat or os.environ.get("PAPERKG_ENTITY_CHAT")
    if not a.chat:
        raise SystemExit("entities: give --chat MODEL or set PAPERKG_ENTITY_CHAT")
    a.cmd, a.replan, a.chunk_chars = "run", False, 12000
    chat, decider = make(a, a.work)
    return entities.run_all(a, chat, decider)


# ---------------------------------------------------------------- CLI


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--backend", choices=["orcd", "openai", "anthropic"],
                    help="default: orcd if ORCD_LLM/--orcd-llm is set, else openai if a base URL is set. anthropic: "
                         "the Anthropic Messages API (remote; refused in confidential mode without "
                         "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL=1; the model must be named)")
    ap.add_argument("--orcd-llm", help="path to orcd_llm.py (default $ORCD_LLM)")
    ap.add_argument("--base-url", help="OpenAI-compatible base URL ending in /v1 (default $PAPER_KG_LLM_BASE_URL)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check")

    def common(sp, chat_default="muse-glimmer-bf16", env="PAPERKG_CHAT_MODEL"):
        sp.add_argument("work", type=Path)
        sp.add_argument("--chat", default=None, help=f"chat model (default ${env}, else {chat_default} on the orcd "
                        "and openai backends; required for anthropic)")
        sp.set_defaults(local_default=chat_default)
        sp.add_argument("--max-tokens", type=int, default=32768, help="reply tokens per request")
        sp.add_argument("--attempts", type=int, default=3, help="tries per request (temperature rises on retries)")
        sp.add_argument("--repair", type=int, default=2, help="repair rounds fed with the validator's errors")
        sp.add_argument("--no-think", action="store_true",
                        help="turn the model's thinking off (on by default: without it a grammar-constrained model "
                             "skips optional slots and answers open lists with [])")
        return sp

    common(sub.add_parser("classify"))
    gl = common(sub.add_parser("glyphs"))
    gl.add_argument("--samples", type=int, default=3, help="crops per glyph shown to the model")
    gl.add_argument("--second", default=None, help="a second vision model whose reading must agree too")
    gl.add_argument("--reread", action="store_true", help="ask again about glyphs read or found ambiguous before")
    fl = common(sub.add_parser("flow"))
    fl.add_argument("--passes", default="A,B,C,D,E", help="A-E, and F (figures; runs with D unless --figures 0)")
    fl.add_argument("--replan", action="store_true", help="rewrite extractions/_idplan.json")
    fl.add_argument("--concurrency", type=int, default=3, help="passes in flight (the server runs <= 4 at once)")
    fl.add_argument("--figures", type=int, default=-1,
                    help="figure images: pass F reads each one on its own (-1: every figure; N: the first N, logged; "
                         "0: none, and pass D reads text and tables only; images that are no figure record's, such as "
                         "supplement pages, go to pass D under the same limit)")
    fl.add_argument("--split-retry", type=int, default=2,
                    help="a pass that fails after --attempts is retried as N smaller requests by section (0: off)")
    common(sub.add_parser("links"))
    gp = common(sub.add_parser("gap"))
    gp.add_argument("--chunk", type=int, default=25, help="uncited sentences per request")
    rq = common(sub.add_parser("requote"))
    rq.add_argument("--limit", type=int, default=80, help="dropped records per request; all are re-read")
    rq.add_argument("--checks", action="store_true", help="re-quote the audit files (checks/) instead")
    og = common(sub.add_parser("origin"))
    og.add_argument("--chunk", type=int, default=60, help="claims per request")
    s1 = sub.add_parser("s1check")
    s1.add_argument("work", type=Path)
    s1.add_argument("--decider", default="clef-flash", help="SystemOne decision model(s): one name, or a cascade "
                    "'clef-flash,clef' (with --threshold)")
    s1.add_argument("--threshold", help="cascade escalation threshold; fit it on hand-labelled items, do not guess")
    it = common(sub.add_parser("introspect"))
    it.add_argument("--decider", help="decision model(s) for the text units (orcd backend); else the chat model")
    it.add_argument("--threshold", help="decider cascade threshold; fit it on labelled items, do not guess")
    it.add_argument("--chunk", type=int, default=40, help="units per chat request")
    it.add_argument("--figures", type=int, default=1, help="1: examine unread figure images with the chat model; 0: no")
    asx = common(sub.add_parser("assess"))
    asx.add_argument("--chunk", type=int, default=40, help="checklist items per request")
    asx.add_argument("--parts", default="check_requests,checklists,judgment", help="which files to write")
    en = common(sub.add_parser("entities"), chat_default=None, env="PAPERKG_ENTITY_CHAT")  # entity layer: scripts/entities.py run
    en.add_argument("--decider", help="decision model(s) for grounding and type checks (orcd backend)")
    en.add_argument("--threshold", help="decider cascade threshold; fit it on labelled items, do not guess")
    en.add_argument("--offline", action="store_true", help="no registry lookups (implied for a confidential paper)")
    en.add_argument("--allow-network", action="store_true", help="registry lookups even for a confidential paper")
    en.add_argument("--structsense-dir", type=Path, help="default $PAPERKG_STRUCTSENSE_DIR or ../structsense")
    en.add_argument("--lexicon-dir", type=Path, help="structsense lexicon index (default $PAPERKG_LEXICON_DIR)")
    rv = common(sub.add_parser("review"), chat_default="gemma4", env="PAPERKG_REVIEW_MODEL")
    rv.add_argument("--same-model", action="store_true", help="allow the extraction model as its own judge")
    a = ap.parse_args()
    a.think = not getattr(a, "no_think", False)
    resolve_model(a)
    if getattr(a, "work", None) is not None:
        a.work = a.work.resolve()
        (a.work / "llm").mkdir(exist_ok=True)
        os.chmod(a.work / "llm", 0o700)
    fn = {"check": cmd_check, "classify": cmd_classify, "glyphs": cmd_glyphs, "flow": cmd_flow, "gap": cmd_gap, "links": cmd_links, "requote": cmd_requote,
          "s1check": cmd_s1check, "introspect": cmd_introspect, "origin": cmd_origin, "assess": cmd_assess, "review": cmd_review,
          "entities": cmd_entities}[a.cmd]
    t0 = time.time()
    try:
        rc = fn(a)
    except LLMError as e:
        print(f"error: {redact(e)}", file=sys.stderr)
        rc = 1
    print(f"({a.cmd}: {time.time() - t0:.0f} s)", file=sys.stderr)
    return rc


if __name__ == "__main__":
    sys.exit(main())
