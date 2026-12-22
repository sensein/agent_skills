#!/usr/bin/env python3
"""Run the whole paper-kg pipeline on one paper with a model backend, end to end and restart-safe.

    python scripts/paperkg.py run INPUT --privacy private|public --models CHAT [--backend orcd|remote] [--out ROOT] [options]
    python scripts/paperkg.py plan WORK                 # which steps are done, which run next (no model calls)

INPUT is a PMID (12345678 or PMID12345678), a PMCID, a DOI (10.xxxx/yyy or a doi.org URL), a PDF path, or an
existing work directory (resume). The steps, each skipped when already done:

    ingest     run.py ingest (acquire, parse, components, detect)            new input only
    classify   local_llm.py classify -> extractions/profile.json (confirmed)
    flow       local_llm.py flow (id plan + passes A-E, F for figures + links); done only when every pass is recorded done
               with its fragment written; a flow that wrote no pass fails (exit 1) and reruns on the next call
    verify     run.py verify (merge, verify quotes, sentence coverage)
    gap        local_llm.py gap on uncited Methods sentences, then run.py verify   (skipped when none)
    requote    local_llm.py requote, then run.py verify
    s1check    local_llm.py s1check (orcd backend with a decider model only)
    assess     local_llm.py assess
    audit      run.py audit (exit 3 = graph does not conform, 4 = another advisory stage failed: the run goes on)
    entities   entity layer, when scripts/entities.py exists: `entities.py run WORK --chat CHAT [--decider D]`
               with the backend flags (a script without the `run` subcommand gets `entities.py WORK`)
    review     local_llm.py review (the review model; the chat model as a declared self-review if none)
    final      run.py audit, then a summary

Progress is kept in WORK/runner.json. A failed step stops the run; the same command resumes at that step and
reruns every later step (their inputs changed). A flow with failed passes lets the run finish (the report shows
the gap) but stays open: the next call reruns only the failed passes, then everything after them.

Models are never defaulted: --models names them (CHAT, or chat=...,review=...,decider=...), else the environment
(PAPERKG_CHAT_MODEL, PAPERKG_REVIEW_MODEL, PAPERKG_DECIDER_MODEL). Without a chat model the run stops.

Backends
  orcd     the orcd-llm client on MIT ORCD/Engaging (--orcd-llm or $ORCD_LLM): data stays on the cluster.
  remote   a hosted API: --remote-api anthropic (default; the official `anthropic` SDK, credentials from the
           SDK's own resolution) or --remote-api openai (an OpenAI-compatible endpoint: --base-url or
           $PAPER_KG_LLM_BASE_URL). The full text of the paper is sent to that provider.

Privacy (--privacy private|public, required for a new paper, recorded in WORK/privacy.json; --confidential is the
older spelling of private): a private document's consoles print counts and ids only, and the remote backend is
refused, because it would send an unpublished or restricted manuscript to a third party whose retention and use
terms the data owner may not have accepted. --allow-remote-confidential overrides the refusal for a provider the
data owner has approved for this manuscript; the override is recorded in runner.json. A private document makes no
network lookup with its content (artifact URLs, entity names, identifiers found in a supplied PDF); the identifier
you give is still used to fetch it.
    python scripts/paperkg.py privacy WORK [private|public]   # show the declaration, or change it on purpose
Making a private document public takes --data-owner-approved (recorded in privacy.json's history).

--repeat N ingests and classifies once, then runs the remaining steps in N sibling work directories
(WORK.r1 ... WORK.rN) and compares them with compare_runs.py (agreement is consistency, not correctness).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
sys.path.insert(0, str(HERE))
from pkglib import (CONFIDENTIAL_ENV, PRIVACY_FILE, PRIVACY_VALUES, confidential, load_state, now_iso,  # noqa: E402
                    read_json, read_privacy, write_json, write_privacy)

ALLOW_REMOTE_ENV = "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL"
MODEL_ENV = {"chat": "PAPERKG_CHAT_MODEL", "review": "PAPERKG_REVIEW_MODEL", "decider": "PAPERKG_DECIDER_MODEL"}
STEPS = ["ingest", "glyphs", "classify", "flow", "verify", "gap", "requote", "s1check", "assess", "audit", "entities",
         "introspect", "review", "final"]
SHARED = ["ingest", "glyphs", "classify"]  # done once when --repeat N > 1
NONCONFORMING = 3  # run.py audit: report written, the graph does not conform
ADVISORY_FAILED = 4  # run.py audit: report written, another advisory stage (coverage, cqs, entities...) failed
STATE_FILE = "runner.json"


class StepFailed(RuntimeError):
    def __init__(self, step: str, rc: int, msg: str = ""):
        super().__init__(f"{step}: exit {rc}{': ' + msg if msg else ''}")
        self.step, self.rc = step, rc


# ---------------------------------------------------------------- inputs, models, backend


def classify_input(s: str) -> tuple[str, str]:
    """('work', dir) | ('pdf', path) | ('pmid'|'pmcid'|'doi'|'arxiv', id)."""
    p = Path(s).expanduser()
    if p.is_dir():
        return "work", str(p.resolve())
    if p.suffix.lower() == ".pdf":
        if not p.is_file():
            raise SystemExit(f"run: {s} is not a file")
        return "pdf", str(p.resolve())
    t = s.strip()
    if re.fullmatch(r"(?i)(pmid:?\s*)?\d{1,9}", t):
        return "pmid", re.sub(r"\D", "", t)
    if re.fullmatch(r"(?i)pmc\d+", t):
        return "pmcid", t.upper()
    m = re.search(r"(10\.\d{4,9}/\S+)", t)
    if m:
        return "doi", m.group(1)
    if re.fullmatch(r"(?i)(arxiv:)?\d{4}\.\d{4,5}(v\d+)?", t):
        return "arxiv", re.sub(r"(?i)^arxiv:", "", t)
    raise SystemExit(f"run: cannot tell what {s!r} is (PMID, PMCID, DOI, arXiv id, PDF path or work directory)")


def parse_models(spec: str | None) -> dict[str, str]:
    models: dict[str, str] = {}
    for part in [x.strip() for x in (spec or "").split(",") if x.strip()]:
        k, sep, v = part.partition("=")
        if not sep:
            k, v = "chat", part
        k = k.strip().lower()
        if k not in MODEL_ENV:
            raise SystemExit(f"--models: unknown role {k!r} (use chat=, review=, decider=)")
        models[k] = v.strip()
    for k, env in MODEL_ENV.items():
        if not models.get(k) and os.environ.get(env):
            models[k] = os.environ[env].strip()
    if not models.get("chat"):
        raise SystemExit("run: no chat model named. Give --models CHAT (or chat=...,review=...) or set "
                         "PAPERKG_CHAT_MODEL. This runner has no default model.")
    return models


def backend_args(a) -> list[str]:
    if a.backend == "orcd":
        return ["--backend", "orcd"] + (["--orcd-llm", a.orcd_llm] if a.orcd_llm else [])
    if a.remote_api == "anthropic":
        return ["--backend", "anthropic"]
    url = a.base_url or os.environ.get("PAPER_KG_LLM_BASE_URL")
    if not url:
        raise SystemExit("run: --remote-api openai needs --base-url or PAPER_KG_LLM_BASE_URL")
    return ["--backend", "openai", "--base-url", url]


def requested_privacy(a) -> str | None:
    """--privacy, with --confidential as the older spelling of --privacy private."""
    if a.confidential and a.privacy == "public":
        raise SystemExit("run: --confidential and --privacy public contradict each other")
    return "private" if a.confidential else a.privacy


def conflict_message(w: Path, known: str, asked: str) -> str:
    if known == "private":  # loosening: no ready-to-run command, so an agent does not unlock it on its own
        return (f"run: {w.name} is declared private; refusing to run it as public. Only the data owner can make a "
                "private document public (paperkg.py privacy, with --data-owner-approved).")
    return (f"run: {w.name} is declared public, not private. To make it private: "
            f"`python scripts/paperkg.py privacy {w} private`.")


def declare_first(w: Path, value: str, source: str) -> str:
    """Write the first declaration unless another process wrote one meanwhile; return the declaration in force."""
    if not (w / PRIVACY_FILE).exists():
        try:
            write_privacy(w, value, source, first=True)
        except FileExistsError:
            pass
    return read_privacy(w) or value


def apply_privacy(a, w: Path) -> str:
    """Settle the document's declaration (recorded, or from --privacy for one that has none) and apply it."""
    known, asked = read_privacy(w), requested_privacy(a)
    if known and asked and known != asked:
        raise SystemExit(conflict_message(w, known, asked))
    value = known or asked
    if not value:
        raise SystemExit(f"run: {w.name} does not say whether it is private or public: pass --privacy private|public "
                         "(private: local models only, nothing from the paper on the console)")
    got = declare_first(w, value, "paperkg.py run --privacy" if not known else "inferred: run in confidential mode")
    if got != value:
        raise SystemExit(conflict_message(w, got, value))
    if value == "private":
        os.environ[CONFIDENTIAL_ENV] = "1"
    check_confidential(a)
    return value


def check_confidential(a) -> None:
    if requested_privacy(a) == "private":
        os.environ[CONFIDENTIAL_ENV] = "1"
    if a.backend != "remote" or not confidential():
        return
    if not a.allow_remote_confidential:
        raise SystemExit("run: the remote backend is refused in confidential mode. It sends the paper's full text to "
                         "an external provider. Use --backend orcd, or pass --allow-remote-confidential if the data "
                         "owner has approved this provider for this manuscript.")
    os.environ[ALLOW_REMOTE_ENV] = "1"


# ---------------------------------------------------------------- runner state


def load_runner(w: Path) -> dict:
    return read_json(w / STATE_FILE, {}) or {"steps": {}}


def save_runner(w: Path, st: dict) -> None:
    write_json(w / STATE_FILE, st)


def first_open(st: dict, steps: list[str]) -> int:
    for i, s in enumerate(steps):
        if (st.get("steps", {}).get(s) or {}).get("status") not in ("done", "skipped"):
            return i
    return len(steps)


def incomplete_passes(w: Path) -> list[str]:
    fl = load_state(w).get("stages", {}).get("flow", {}) or {}
    return list(fl.get("incomplete_passes") or [])


def pass_fragment(p: str) -> str:
    from local_llm import PASSES  # the pass -> fragment table has one home
    return f"{PASSES[p][0]}.json"


def flow_outcome(w: Path, passes: list[str]) -> tuple[list[str], list[str]]:
    """(passes recorded done whose fragment exists, passes not done): a pass counts only when state.json's
    flow.passes says done AND its fragment is on disk. A flow that stopped before any pass (no model server, a
    failed id plan, a crash) has every requested pass in the second list."""
    rec = (load_state(w).get("stages", {}).get("flow", {}) or {}).get("passes", {}) or {}
    done = [p for p in passes if (rec.get(p) or {}).get("status") == "done"
            and (w / "extractions" / pass_fragment(p)).is_file()]
    return done, [p for p in passes if p not in done]


def uncited_methods(w: Path) -> int:
    cov = load_state(w).get("stages", {}).get("coverage", {}) or {}
    return int(cov.get("uncited_methods") or 0)


# ---------------------------------------------------------------- steps


class Pipeline:
    def __init__(self, a, models: dict[str, str], execute=None):
        self.a, self.models = a, models
        self.execute = execute or self._execute
        self.llm = backend_args(a)

    @staticmethod
    def _execute(argv: list[str]) -> int:
        print("  $ " + " ".join(Path(x).name if i < 2 else x for i, x in enumerate(argv)), flush=True)
        return subprocess.call(argv)

    def script(self, name: str, *args: str) -> list[str]:
        return [PY, str(HERE / name), *args]

    def local(self, cmd: str, w: Path, *extra: str, chat: str | None = None) -> list[str]:
        argv = self.script("local_llm.py", *self.llm, cmd, str(w))
        if chat:
            argv += ["--chat", chat]
        return argv + list(extra)

    def call(self, step: str, argv: list[str], ok=(0,)) -> int:
        rc = self.execute(argv)
        if rc not in ok:
            raise StepFailed(step, rc)
        return rc

    def entities_argv(self, w: Path) -> list[str] | None:
        """Adapter for the entity layer (scripts/entities.py, a separate change): its CLI is
        `entities.py run WORK --chat M [--decider D]` plus the same backend flags as local_llm.py. An older
        script without the `run` subcommand gets the bare `entities.py WORK`. None when not installed."""
        hook = HERE / "entities.py"
        if not hook.is_file():
            return None
        text = hook.read_text(errors="replace")
        if re.search(r"""add_parser\(\s*["']run["']|^SUBCOMMANDS\s*=.*["']run["']""", text, re.M):
            argv = self.script("entities.py", "run", str(w), "--chat", self.models["chat"])
            if self.models.get("decider") and "--decider" in text:
                argv += ["--decider", self.models["decider"]]
            if "--backend" in text:
                argv += self.llm
            return argv
        return self.script("entities.py", str(w))

    def ingest(self, kind: str, ident: str) -> Path:
        if not self.a.out:
            raise SystemExit("run: give --out ROOT for a new paper (the work directory is created under it)")
        privacy = requested_privacy(self.a)
        if not privacy:
            raise SystemExit("run: a new paper needs --privacy private|public (private: local models only, nothing "
                             "from the paper on the console; public: any backend)")
        argv = self.script("run.py", "ingest", f"--{kind}", ident, "--out", str(self.a.out), "--privacy", privacy)
        if self.a.proxy:
            argv.append("--proxy")
        if getattr(self.a, "title", None):
            argv += ["--title", self.a.title]
        res = subprocess.run(argv, capture_output=True, text=True)
        sys.stderr.write(res.stderr)
        work = next((ln.split(":", 1)[1].strip() for ln in res.stdout.splitlines() if ln.startswith("work dir:")), None)
        if res.returncode or not work:
            print(res.stdout[-2000:] if not confidential() else "(ingest output withheld: confidential mode)")
            raise StepFailed("ingest", res.returncode or 1, "no work directory reported")
        return Path(work)

    def run_step(self, step: str, w: Path, st: dict) -> str:
        """Run one step; return 'done', 'skipped' or 'partial'."""
        a, m = self.a, self.models
        if step == "glyphs":
            # symbol-font glyphs the text layer could not decode: read each from the page image, then parse again
            if not (read_json(w / "parsed" / "pdf_blocks.json", {}) or {}).get("cid_undecoded"):
                return "skipped"
            second = ["--second", m["review"]] if m.get("review") and m["review"] != m["chat"] else []
            rc = self.call(step, self.local("glyphs", w, *second, chat=m["chat"]), ok=(0, 1))
            if rc:  # a glyph whose reading failed stays undecoded; never partial, which would reopen every later step
                print("  glyphs: some readings failed; those glyphs stay undecoded "
                      f"(retry: python scripts/local_llm.py glyphs {w}, then python scripts/run.py reparse {w})")
            if not (read_json(w / "parsed" / "glyph_map.json", {}) or {}).get("glyphs"):
                return "skipped"
            self.call(step, self.script("run.py", "reparse", str(w)))
            return "done"
        if step == "classify":
            prof = read_json(w / "extractions" / "profile.json", {}) or {}
            if prof.get("status") == "confirmed":
                return "skipped"
            self.call(step, self.local("classify", w, chat=m["chat"]))
            return "done"
        if step == "flow":
            wanted = [x.strip().upper() for x in a.passes.split(",") if x.strip()]
            if "D" in wanted and "F" not in wanted:  # the figure pass goes with the results pass
                wanted.append("F")
            # passes already done (with their fragment) from an earlier call are kept; the rest run
            passes = flow_outcome(w, wanted)[1] or wanted
            rc = self.execute(self.local("flow", w, "--passes", ",".join(passes), chat=m["chat"]))
            done, missing = flow_outcome(w, passes)
            if not done:  # nothing written: the model server is down, the id plan failed, or the script crashed
                raise StepFailed(step, rc or 1, f"no pass recorded done with its fragment ({','.join(missing)})")
            if missing:
                return "partial"
            if rc:
                print(f"  flow: exit {rc} with every requested pass written (merge reports validation problems)")
            return "done"
        if step == "verify":
            self.call(step, self.script("run.py", "verify", str(w)))
            return "done"
        if step == "gap":
            if a.no_gap or not uncited_methods(w):
                return "skipped"
            self.call(step, self.local("gap", w, chat=m["chat"]))
            self.call(step, self.script("run.py", "verify", str(w)))
            return "done"
        if step == "requote":
            self.call(step, self.local("requote", w, chat=m["chat"]))
            self.call(step, self.script("run.py", "verify", str(w)))
            return "done"
        if step == "s1check":
            if a.backend != "orcd" or not m.get("decider"):
                why = "needs the orcd backend" if a.backend != "orcd" else "no decider model named"
                print(f"  s1check skipped: {why} (SystemOne decision models)")
                return "skipped"
            self.call(step, self.local("s1check", w, "--decider", m["decider"]))
            return "done"
        if step == "assess":
            self.call(step, self.local("assess", w, chat=m["chat"]))
            return "done"
        if step in ("audit", "final"):
            rc = self.call(step, self.script("run.py", "audit", str(w)), ok=(0, NONCONFORMING, ADVISORY_FAILED))
            if rc == NONCONFORMING:
                print(f"  {step}: report written; the graph does not conform (see report section 9)")
            elif rc == ADVISORY_FAILED:
                print(f"  {step}: report written; an advisory stage failed or crashed (status.py names it)")
            return "done"
        if step == "entities":
            argv = self.entities_argv(w)
            if argv is None:
                print("  entities skipped: no entity layer installed (scripts/entities.py)")
                return "skipped"
            self.call(step, argv)
            return "done"
        if step == "introspect":
            # every unit no record cites gets a label (coverage ledger); SystemOne decider on orcd, else the chat model
            extra = ["--decider", m["decider"]] if a.backend == "orcd" and m.get("decider") else []
            rc = self.call(step, self.local("introspect", w, *extra, chat=m["chat"]), ok=(0, 2))
            return "partial" if rc == 2 else "done"
        if step == "review":
            judge = m.get("review")
            extra = []
            if not judge or judge == m["chat"]:
                judge = m["chat"]
                extra = ["--same-model"]
                print("  review: no separate review model named; the chat model reviews its own extraction "
                      "(declared as self-review)")
            self.call(step, self.local("review", w, *extra, chat=judge))
            return "done"
        raise ValueError(step)

    def run(self, w: Path, steps: list[str]) -> dict:
        st = load_runner(w)
        st.setdefault("steps", {})
        st.update(backend=self.a.backend, remote_api=self.a.remote_api if self.a.backend == "remote" else None,
                  models=self.models, confidential=confidential(), privacy=read_privacy(w),
                  remote_override=bool(self.a.backend == "remote" and confidential()))
        start = first_open(st, steps)
        for s in steps[start:]:  # everything after a reopened step reruns: its inputs changed
            st["steps"].pop(s, None)
        partial = False
        for s in steps[start:]:
            print(f"[{s}]", flush=True)
            try:
                status = self.run_step(s, w, st)
            except StepFailed as e:
                st["steps"][s] = {"status": "failed", "exit_code": e.rc, "at": now_iso()}
                save_runner(w, st)
                raise
            st["steps"][s] = {"status": status, "at": now_iso()}
            if status == "partial":
                st["steps"][s]["incomplete_passes"] = incomplete_passes(w)
                partial = True
            save_runner(w, st)
        st["partial"] = partial
        save_runner(w, st)
        return st


# ---------------------------------------------------------------- summary


def summary(w: Path) -> dict:
    state = load_state(w).get("stages", {})
    kg = read_json(w / "extractions" / "verified.json", {}) or {}
    counts = {k: len(v) for k, v in kg.items() if isinstance(v, list) and v and k not in ("extraction_runs", "agents")}
    claims = kg.get("claims") or []
    origins: dict[str, int] = {}
    for c in claims:
        if isinstance(c, dict):
            origins[str(c.get("claim_origin"))] = origins.get(str(c.get("claim_origin")), 0) + 1
    val = state.get("validate", {}) or {}
    cov = state.get("coverage", {}) or {}
    fcsv = w / "report" / "findings.csv"
    findings = None
    if fcsv.is_file():
        import csv
        with fcsv.open(newline="", encoding="utf-8") as fh:
            findings = max(0, sum(1 for _ in csv.reader(fh)) - 1)  # quoted fields may span lines
    led = state.get("ledger", {}) or {}
    ledger = {k: led.get(k) for k in ("units", "extracted", "nothing_to_extract", "deferred", "uncovered", "missed",
                                       "unexamined")} if led else None
    return {"work": str(w), "ledger": ledger, "records": sum(counts.values()), "by_type": counts, "claims_by_origin": origins,
            "methods_cited": cov.get("methods_cited"), "conforms": val.get("conforms"),
            "violations": val.get("violations"), "incomplete_passes": incomplete_passes(w), "findings": findings,
            "report": str(w / "report" / "report.md") if (w / "report" / "report.md").exists() else None}


def print_summary(s: dict) -> None:
    print("\n== paper-kg run summary ==")
    print(f"work dir: {s['work']}")
    print(f"records: {s['records']} ({', '.join(f'{k} {n}' for k, n in sorted(s['by_type'].items()))})")
    if s["claims_by_origin"]:
        print("claims by origin: " + ", ".join(f"{k} {n}" for k, n in sorted(s["claims_by_origin"].items())))
    print(f"Methods sentences cited: {s['methods_cited'] or '-'}")
    if s.get("ledger"):
        g = s["ledger"]
        print(f"coverage ledger: {g['units']} units; extracted {g['extracted']}, nothing to extract "
              f"{g['nothing_to_extract']}, deferred {g['deferred']}, missed {g['missed']}, not examined {g['unexamined']}")
    print(f"graph conforms: {s['conforms']} (SHACL violations: {s['violations']}); findings: {s['findings']}")
    if s["incomplete_passes"]:
        print(f"incomplete passes: {','.join(s['incomplete_passes'])} (run the same command again to retry them)")
    if s["report"]:
        print(f"report: {s['report']}")


# ---------------------------------------------------------------- repeat


KEEP_FOR_REPEAT = ["source", "parsed", "inbox", PRIVACY_FILE]
INGEST_STAGES = {"acquire", "inbox", "parse_pdf", "structure", "references", "parse_jats", "segment", "components", "supplements", "detect", "classify"}
KEEP_EXTRACTIONS = ["00_metadata.json", "01_sources.json", "02_components.json", "profile.json"]
KEEP_CHECKS = ["_checklist_todo.json", "checklist_design_na.json"]  # classify's checklist selection (select_checklists.py select), shared like profile.json


def clone_for_repeat(base: Path, r: int) -> Path:
    dst = base.parent / f"{base.name}.r{r}"
    if dst.exists():  # resume; a clone made before declarations existed gets the document's
        if (base / PRIVACY_FILE).is_file() and not (dst / PRIVACY_FILE).is_file():
            shutil.copy2(base / PRIVACY_FILE, dst / PRIVACY_FILE)
        return dst
    dst.mkdir()
    for name in KEEP_FOR_REPEAT:
        p = base / name
        if p.is_dir():
            shutil.copytree(p, dst / name)
        elif p.is_file():
            shutil.copy2(p, dst / name)
    # a clean start: only the ingest-time stages of state.json; flow, merge, verify, coverage, validate and report
    # belong to the base's own extraction and must not make a clone skip (or partly rerun) its passes
    state = load_state(base)
    write_json(dst / "state.json", {**{k: v for k, v in state.items() if k != "stages"},
                                    "stages": {k: v for k, v in (state.get("stages") or {}).items()
                                               if k in INGEST_STAGES}})
    (dst / "extractions").mkdir()
    for name in KEEP_EXTRACTIONS:
        if (base / "extractions" / name).is_file():
            shutil.copy2(base / "extractions" / name, dst / "extractions" / name)
    (dst / "checks").mkdir()
    for name in KEEP_CHECKS:
        if (base / "checks" / name).is_file():
            shutil.copy2(base / "checks" / name, dst / "checks" / name)
    st = load_runner(base)
    save_runner(dst, {"steps": {k: v for k, v in st.get("steps", {}).items() if k in SHARED}, "repeat_of": str(base)})
    return dst


# ---------------------------------------------------------------- CLI


def cmd_run(a, execute=None) -> int:
    check_confidential(a)
    models = parse_models(a.models)
    pipe = Pipeline(a, models, execute)
    kind, ident = classify_input(a.input)
    if kind == "work":
        w = Path(ident)
    else:
        w = None
        root = Path(a.out) if a.out else None
        # resume: a work dir already made for this input under --out
        if root and root.is_dir():
            for d in root.iterdir():
                meta = read_json(d / "source" / "metadata.json", {}) if d.is_dir() else {}
                ids = {str(meta.get(k)) for k in ("pmid", "pmcid", "arxiv", "pdf_path")}
                if meta and (str(ident) in ids or (kind == "doi" and str(ident).lower() == str(meta.get("doi")).lower())):
                    w = d
                    break
        if w is None:
            print("[ingest]", flush=True)
            w = pipe.ingest(kind, ident)
        st = load_runner(w)
        st.setdefault("steps", {})["ingest"] = {"status": "done", "at": now_iso()}
        save_runner(w, st)
    apply_privacy(a, w)
    if getattr(a, "title", None):
        set_title(w, a.title)
    steps = [s for s in STEPS if s != "ingest"]
    try:
        if a.repeat <= 1:
            pipe.run(w, steps)
            s = summary(w)
            print_summary(s)
            return 0
        pipe.run(w, [s for s in steps if s in SHARED])
        runs = []
        for r in range(1, a.repeat + 1):
            d = clone_for_repeat(w, r)
            print(f"\n== repeat {r}/{a.repeat}: {d.name} ==")
            pipe.run(d, [s for s in steps if s not in SHARED])
            print_summary(summary(d))
            runs.append(d)
        cmp_json = w / "compare_runs.json"
        pipe.execute([PY, str(HERE / "compare_runs.py"), *map(str, runs), "--label-by", "name",
                      "--json", str(cmp_json)])
        print(f"\ncomparison: {cmp_json} (agreement between runs is consistency, not correctness)")
        return 0
    except StepFailed as e:
        print(f"\nstopped at {e.step} (exit {e.rc}). Fix the cause, then run the same command again: it resumes "
              f"at {e.step}. State: {w / STATE_FILE}", file=sys.stderr)
        return 1


def cmd_plan(a) -> int:
    w = Path(a.work)
    st = load_runner(w)
    for s in STEPS:
        rec = st.get("steps", {}).get(s) or {}
        print(f"{s:9s} {rec.get('status', 'pending')}")
    i = first_open(st, STEPS)
    print(f"next: {STEPS[i] if i < len(STEPS) else 'nothing (all steps done)'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run (or resume) the pipeline on one paper")
    r.add_argument("input", help="PMID, PMCID, DOI, arXiv id, PDF path, or a work directory to resume")
    r.add_argument("--out", type=Path, help="root for new work directories (needed for a new paper)")
    r.add_argument("--backend", choices=["orcd", "remote"], default="orcd")
    r.add_argument("--remote-api", choices=["anthropic", "openai"], default="anthropic")
    r.add_argument("--base-url", help="OpenAI-compatible endpoint for --remote-api openai")
    r.add_argument("--orcd-llm", help="path to orcd_llm.py (default $ORCD_LLM)")
    r.add_argument("--models", help="CHAT, or chat=...,review=...,decider=... (else $PAPERKG_*_MODEL)")
    r.add_argument("--passes", default="A,B,C,D,E", help="flow passes on the first run")
    r.add_argument("--repeat", type=int, default=1, help="independent extraction runs to compare")
    r.add_argument("--no-gap", action="store_true", help="skip the gap pass over uncited Methods sentences")
    r.add_argument("--proxy", action="store_true", help="ingest through the institutional proxy (run.py ingest)")
    r.add_argument("--privacy", choices=PRIVACY_VALUES, help="whether the document is private (local models only, "
                   "nothing from the paper on the console) or public; required for a new paper, recorded in "
                   f"WORK/{PRIVACY_FILE}")
    r.add_argument("--confidential", action="store_true", help="the older spelling of --privacy private")
    r.add_argument("--title", help="the paper's title, when no lookup gives it (a manuscript, an offline run); also "
                   "sets it on an existing work directory")
    r.add_argument("--allow-remote-confidential", action="store_true",
                   help="send a confidential manuscript to the remote backend anyway (data owner approved)")
    p = sub.add_parser("plan", help="show which steps are done and which runs next")
    p.add_argument("work", type=Path)
    v = sub.add_parser("privacy", help="show a document's privacy declaration, or change it on purpose")
    v.add_argument("work", type=Path)
    v.add_argument("value", nargs="?", choices=PRIVACY_VALUES)
    v.add_argument("--data-owner-approved", action="store_true",
                   help="needed to make a private document public: records that the data owner decided it")
    return ap


ALLOWED = {"private": "local models only (--backend orcd, or a local server); no remote API without the data "
                      "owner's approval (--allow-remote-confidential, recorded); a host agent does not read its text",
           "public": "any backend: agentic, local (--backend orcd) or remote (--backend remote)"}


def cmd_privacy(a) -> int:
    w = Path(a.work)
    if not (w / "state.json").exists() and not (w / "source").is_dir():
        raise SystemExit(f"privacy: {w} is not a work directory")
    if a.value:
        if a.value == "public" and read_privacy(w) == "private" and not a.data_owner_approved:
            raise SystemExit(f"privacy: {w.name} is private. Making it public sends it to remote models and prints it "
                             "on the console: only the data owner can decide that (--data-owner-approved records "
                             "that they did).")
        src = "paperkg.py privacy" + (" --data-owner-approved" if a.data_owner_approved else "")
        targets = [w] + [r for r in sorted(w.parent.glob(f"{w.name}.r*")) if r.is_dir() and r.name[len(w.name) + 2:].isdigit()]
        for t in targets:  # repeats share the document's declaration
            if read_privacy(t) != a.value or not (t / PRIVACY_FILE).exists():
                write_privacy(t, a.value, src if t == w else f"{src} {w.name}")
            st = load_state(t)
            if a.value == "public" and st.get("offline_reason") == "private PDF":  # offline only for being private
                st.pop("offline", None)
                st.pop("offline_reason", None)
                write_json(t / "state.json", st)
    value = read_privacy(w)
    print(f"{w.name}: {value or 'undeclared'}" + (f"; {ALLOWED[value]}" if value else
                                                  "; declare it: paperkg.py privacy WORK private|public"))
    return 0



def set_title(w: Path, title: str) -> None:
    """Record a title the user gave on an existing work directory: the source metadata and the publication record
    the resolve stage wrote, and the merged and verified documents built from it (the report and the graph read
    them)."""
    title = title.strip()
    if not title:
        return
    mp = w / "source" / "metadata.json"
    meta = read_json(mp, {}) or {}
    if meta.get("title") != title or meta.get("title_source") != "user":
        meta["title"], meta["title_source"] = title, "user"
        write_json(mp, meta)
    for name in ("00_metadata.json", "merged.json", "verified.json"):
        fp = w / "extractions" / name
        frag = read_json(fp, None)
        pub = frag.get("publication") if isinstance(frag, dict) else None
        if isinstance(pub, dict) and pub.get("title") != title:
            pub["title"], pub["label"] = title, title[:60]
            write_json(fp, frag)

def main(argv: list[str] | None = None) -> int:
    a = build_parser().parse_args(argv)
    return {"run": cmd_run, "plan": cmd_plan, "privacy": cmd_privacy}[a.cmd](a)


if __name__ == "__main__":
    sys.exit(main())
