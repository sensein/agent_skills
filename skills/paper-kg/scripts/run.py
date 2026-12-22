#!/usr/bin/env python3
"""Stage runner. Scripted stages run here; model stages are named with the prompt to follow.

    python scripts/run.py ingest --pdf paper.pdf --out WORK_ROOT --privacy private|public  # S0-S3 + detect
    python scripts/run.py ingest --doi 10.xxxx/yyy --out WORK_ROOT --privacy private|public [--proxy]
    python scripts/run.py verify WORK          # merge + verify quotes after the model's flow passes
    python scripts/run.py audit WORK           # select, checks, artifacts, review, claim evidence, rubric, graph, CQs, report
    python scripts/run.py stage NAME WORK      # one stage (see STAGES)
    python scripts/run.py reparse WORK         # the ingest stages from parse_pdf on (after glyphs were read: glyph_ocr.py)
    python scripts/status.py WORK              # what is done and what to do next

A failing blocking stage stops the run with its exit code; earlier outputs stay in place. The review is
blocking: a failed apply_review.py (a schema error in its overlay) stops `audit` before claim evidence, the
rubric, the graph and the report, since those would otherwise be built without the corrections it holds. Advisory stages
(coverage, quotes, validate, cqs, entities, claim_evidence) never stop it: the report is always rendered, with a "graph does not conform"
section when SHACL validation fails, and `audit` then exits 3 so a caller still sees the non-conformance
(status.py shows it too). Any other advisory failure, or a crash of an advisory stage (validate included), exits 4;
a crash is recorded as failed for this run (an earlier run's result, and a stale graph/*.validation.json, are
cleared) and the report says the stage did not run.

Offline: `ingest --offline` is remembered in WORK/state.json and carried into later stages; `audit --offline`
sets it for one run. The optional entity step (advisory) makes no registry lookups when offline or for a
confidential paper, unless the user opts in with `audit --allow-network` or PAPERKG_ENTITY_ALLOW_NETWORK=1.

Confidential paper: add --quiet-text (or set PAPERKG_CONFIDENTIAL=1). Every stage then prints ids, counts and
classes only, never quotes, titles, running heads, labels or values; the text stays in the work directory's reports.
"""
from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PY = sys.executable
sys.path.insert(0, str(HERE))
import pkglib  # noqa: E402,F401  (reads --quiet-text / PAPERKG_CONFIDENTIAL; the stages inherit the switch)

STAGES = {
    "acquire": ["acquire_source.py", "{w}"],
    "parse_pdf": ["parse_pdf.py", "{w}"],
    "structure": ["structure_pdf.py", "{w}"],
    "references": ["refs_pdf.py", "{w}"],
    "parse_jats": ["parse_jats.py", "{w}"],
    "segment": ["segment.py", "{w}"],
    "components": ["extract_components.py", "{w}"],
    "supplements": ["parse_supplements.py", "{w}"],
    "inbox": ["reprocess_inbox.py", "{w}"],
    "merge": ["merge.py", "{w}"],
    "verify": ["verify_quotes.py", "{w}"],
    "detect": ["select_checklists.py", "detect", "{w}"],
    "select": ["select_checklists.py", "select", "{w}"],
    "checks": ["run_checks.py", "{w}"],
    "tables": ["compare_tables.py", "{w}"],
    "artifacts": ["artifacts/probe.py", "{w}"],
    "rubric": ["score_rubric.py", "{w}"],
    "review": ["apply_review.py", "{w}"],
    "claim_evidence": ["claim_evidence.py", "{w}"],
    "entities": ["entities.py", "ground", "{w}"],
    "quotes": ["verify_check_quotes.py", "{w}"],
    "build": ["build_graph.py", "{w}"],
    "validate": ["validate_graph.py", "{w}"],
    "cqs": ["run_cqs.py", "{w}"],
    "coverage": ["coverage.py", "{w}"],
    "ledger": ["ledger.py", "{w}"],
    "report": ["render_report.py", "{w}"],
}
INGEST = ["acquire", "inbox", "parse_pdf", "structure", "references", "parse_jats", "segment", "components", "supplements", "merge", "verify", "detect"]
VERIFY = ["merge", "verify", "coverage"]
# review before the stages that read its overlay (claim_evidence, rubric) so its corrections reach them in the same
# pass; it runs after the checks and artifact probes whose findings it reviews
AUDIT = ["select", "tables", "checks", "artifacts", "review", "claim_evidence", "rubric", "entities", "quotes", "coverage", "ledger",
         "build", "validate", "cqs", "report"]
# stages whose failure is information for the report, not a reason to withhold it
# entities: the optional entity step; claim_evidence: derived inputs per claim that nothing downstream depends on
ADVISORY = {"coverage", "ledger", "quotes", "validate", "cqs", "entities", "claim_evidence"}
NONCONFORMING = 3  # audit exit code: report written, but the graph does not conform (SHACL)
ADVISORY_FAILED = 4  # audit exit code: report written, the graph conforms, another advisory stage failed or crashed
OFFLINE_STAGES = {"entities", "artifacts"}  # stages that take --offline (offline work, or a private document)
ALLOW_NETWORK_STAGES = {"entities"}  # stages that also take --allow-network
NETWORK_OVERRIDE_ENV = "PAPERKG_ENTITY_ALLOW_NETWORK"  # explicit opt-in to registry lookups for a confidential paper


def offline_work(w: Path) -> bool:
    return bool(pkglib.load_state(w).get("offline"))


def run_stage(name: str, w: Path, extra: list[str] | None = None) -> int:
    if name in ("parse_pdf", "structure", "references") and not any((w / "source").glob("*.pdf")):
        print(f"[{name}] skipped: no PDF in source/")
        return 0
    if name == "inbox" and not any(p.is_file() for p in (w / "inbox").glob("**/*")):
        return 0  # nothing dropped in inbox/ (quiet: this runs at every ingest)
    if name == "parse_jats" and not any((w / "source").glob("*jats*.xml")):
        print(f"[{name}] skipped: no JATS in source/")
        return 0
    if name == "review" and not (w / "checks" / "_review.json").exists():
        print("[review] skipped: no checks/_review.json (follow prompts/judge_review.md)")
        return 0
    if name == "select" and (json.loads((w / "extractions" / "profile.json").read_text()).get("status")
                             if (w / "extractions" / "profile.json").exists() else None) != "confirmed":
        print("[select] stopped: extractions/profile.json is not confirmed (follow prompts/classify_study.md)")
        return 2
    extra = list(extra or [])
    # the opt-in covers entity registry lookups only: a private paper's own URLs are never probed
    override = name in ALLOW_NETWORK_STAGES and ("--allow-network" in extra or os.environ.get(
        NETWORK_OVERRIDE_ENV, "").strip().lower() in ("1", "true", "yes"))
    if name in OFFLINE_STAGES and "--offline" not in extra and (offline_work(w) or (pkglib.confidential() and not override)):
        extra.append("--offline")  # private papers: entity names and the paper's URLs never go to public services
    if name not in ALLOW_NETWORK_STAGES:
        extra = [x for x in extra if x != "--allow-network"]
    cmd = [PY, str(HERE / STAGES[name][0])] + [a.format(w=w) for a in STAGES[name][1:]] + extra
    print(f"[{name}] {' '.join(Path(c).name if i < 2 else c for i, c in enumerate(cmd))}", flush=True)
    return subprocess.call(cmd)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    ing = sub.add_parser("ingest")
    for k in ("--pdf", "--doi", "--pmid", "--pmcid", "--arxiv"):
        ing.add_argument(k)
    ing.add_argument("--out", required=True, type=Path)
    ing.add_argument("--title", help="the paper's title, when no lookup gives it")
    ing.add_argument("--privacy", choices=pkglib.PRIVACY_VALUES, required=True,
                     help="private: local models only, nothing from the paper on the console, no host-agent reading "
                          "(SKILL.md, Privacy); public: any backend")
    ing.add_argument("--proxy", action="store_true")
    ing.add_argument("--offline", action="store_true")
    ing.add_argument("--allow-network", action="store_true",
                     help="a private PDF: look up the identifiers found in it (default: not looked up)")
    rp = sub.add_parser("reparse", help="rerun the ingest stages from parse_pdf on (no new download)")
    rp.add_argument("work", type=Path)
    for name in ("verify", "audit"):
        sp = sub.add_parser(name)
        sp.add_argument("work", type=Path)
        sp.add_argument("--offline", action="store_true", help="no network lookups in this run")
        sp.add_argument("--allow-network", action="store_true", help="entity registry lookups even for a confidential "
                        f"paper (sends entity names to public APIs; or {NETWORK_OVERRIDE_ENV}=1)")
    st = sub.add_parser("stage")
    st.add_argument("name", choices=sorted(STAGES))
    st.add_argument("work", type=Path)
    st.add_argument("extra", nargs=argparse.REMAINDER)
    a = ap.parse_args()

    if a.cmd == "ingest":
        if a.privacy == "private":
            os.environ[pkglib.CONFIDENTIAL_ENV] = "1"  # from the first stage on, including the id lookup's output
        cmd = [PY, str(HERE / "resolve_ids.py"), "--out", str(a.out)]
        for k in ("pdf", "doi", "pmid", "pmcid", "arxiv", "title"):
            if getattr(a, k):
                cmd += [f"--{k}", str(getattr(a, k))]
        # a private manuscript's own content (a DOI read from the supplied PDF) is not looked up; an identifier the
        # user gave is, since fetching the paper needs it
        given_id = any(getattr(a, k) for k in ("doi", "pmid", "pmcid", "arxiv"))
        offline_reason = "--offline" if a.offline else None
        if a.privacy == "private" and not given_id and not a.allow_network and not a.offline:
            a.offline, offline_reason = True, "private PDF"
        if a.offline:
            cmd.append("--offline")
        res = subprocess.run(cmd, capture_output=True, text=True)
        sys.stdout.write(res.stdout)
        sys.stderr.write(res.stderr)
        if res.returncode:
            return res.returncode
        work = next((ln.split("=", 1)[1].strip() for ln in res.stdout.splitlines() if ln.startswith("work=")), None)
        if not work:
            print("resolve_ids.py did not report work=<dir>", file=sys.stderr)
            return 1
        w = Path(work)
        known = pkglib.read_privacy(w)
        if not known:
            try:
                pkglib.write_privacy(w, a.privacy, "run.py ingest --privacy", first=True)
            except FileExistsError:
                pass
            known = pkglib.read_privacy(w)
        if known != a.privacy:
            hint = ("only the data owner can make it public" if known == "private"
                    else f"to make it private: `python scripts/paperkg.py privacy {w} private`")
            print(f"{w.name} is declared {known}; refusing to ingest it as {a.privacy} ({hint}).", file=sys.stderr)
            return 2
        if a.offline:
            st = pkglib.load_state(w)
            st["offline"] = True
            st["offline_reason"] = offline_reason
            pkglib.write_json(w / "state.json", st)
        for s in INGEST:
            extra = ["--proxy"] if (s == "acquire" and a.proxy) else []
            if s == "inbox":
                extra = ["--no-rerun"]  # the ingest stages after it parse and merge what it moved
            if s == "acquire" and a.offline:
                print("[acquire] skipped: offline")
                continue
            rc = run_stage(s, w, extra)
            if rc:
                return rc
        print(f"\nwork dir: {w}\nnext: confirm extractions/profile.json (prompts/classify_study.md), then the flow passes "
              f"(prompts/extract_flow.md), then `python scripts/run.py verify {w}`")
        return 0
    w = a.work
    if pkglib.read_privacy(a.work) is None:
        print(f"note: {a.work.name} has no privacy declaration; it runs as public. Declare it: "
              "python scripts/paperkg.py privacy WORK private|public", file=sys.stderr)
    if a.cmd == "stage":
        return run_stage(a.name, w, a.extra)
    if a.cmd == "reparse":
        for s in INGEST[INGEST.index("parse_pdf"):]:
            rc = run_stage(s, w, [])
            if rc:
                return rc
        print("reparse: block text changed; if the flow passes or the audit already ran, run "
              f"`python scripts/run.py verify {w}` and `python scripts/run.py audit {w}` again")
        return 0
    from pkglib import load_state, mark_stage, now_iso  # noqa: E402
    advisory_failed = []
    for s in (VERIFY if a.cmd == "verify" else AUDIT):
        started = now_iso()
        flags = (["--offline"] if a.offline else []) + (["--allow-network"] if a.allow_network else [])
        rc = run_stage(s, w, flags if s in OFFLINE_STAGES else None)
        if rc and s in ADVISORY:
            advisory_failed.append(s)
            st = load_state(w).get("stages", {}).get(s, {})
            if st.get("status") != "failed" or str(st.get("at", "")) < started:
                # crashed before recording this run's result: whatever is recorded (or on disk) is stale
                mark_stage(w, s, "failed", exit_code=rc, crashed=True,
                           reason="stage exited without recording a result for this run")
                if s == "validate":
                    for f in (w / "graph").glob("*.validation.json"):
                        f.unlink()
                if s == "claim_evidence":  # an earlier run's profiles would describe another graph
                    (w / "checks" / "claim_evidence.json").unlink(missing_ok=True)
            print(f"[{s}] exit {rc}: advisory, the run goes on (see status.py)")
            continue
        if rc:
            return rc
    from status import next_step  # noqa: E402  (state-aware: skips steps already done)
    print(f"next: {next_step(w, load_state(w))}")
    if advisory_failed:
        print(f"advisory stage(s) not clean: {', '.join(advisory_failed)}")
        if a.cmd != "audit":
            return 0
        val = load_state(w).get("stages", {}).get("validate", {})
        return NONCONFORMING if "validate" in advisory_failed and val.get("conforms") is False else ADVISORY_FAILED
    return 0


if __name__ == "__main__":
    sys.exit(main())
