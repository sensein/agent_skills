#!/usr/bin/env python3
"""Show what has been done for a paper and the next step (scripted or model).

    python scripts/status.py WORK
    python scripts/status.py WORK --pass D blocked --reason "content filter stopped the reply"
        record a flow pass outcome (done, failed, blocked) when the host agent runs the passes; local_llm.py flow
        records its own. A failed or blocked pass is shown here, named as the next step, and listed in the report
        as a coverage gap until it is rerun.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import FLOW_PASS_STEMS, load_state, mark_pass, read_json, read_privacy  # noqa: E402

FLOW = list(FLOW_PASS_STEMS.values())


def pass_recovery(w: Path, p: str) -> str:
    return (f"python scripts/local_llm.py flow {w} --passes {p}  (local models; or redo pass {p} of "
            f"prompts/extract_flow.md), then python scripts/run.py verify {w}")


def next_step(w: Path, st: dict) -> str:
    stages = st.get("stages", {})
    done = {k for k, v in stages.items() if v.get("status") == "done"}
    prof = read_json(w / "extractions" / "profile.json", {}) or {}
    ex = {p.stem for p in (w / "extractions").glob("*.json")}
    if "components" not in done:
        return "python scripts/run.py ingest ... (ingest has not finished)"
    if prof.get("status") != "confirmed":
        return "confirm extractions/profile.json — prompts/classify_study.md"
    passes = (stages.get("flow") or {}).get("passes") or {}
    bad = sorted(p for p, v in passes.items() if v.get("status") in ("failed", "blocked"))
    if bad:
        return f"pass(es) {','.join(bad)} {'/'.join(sorted({passes[p]['status'] for p in bad}))}: " + \
            pass_recovery(w, ",".join(bad))
    missing = [f for f in FLOW if f not in ex]
    if missing:
        return f"write flow fragments {missing} — prompts/extract_flow.md (passes A–E)"
    if not (w / "extractions" / "verified.json").exists() or \
            (w / "extractions" / "verified.json").stat().st_mtime < max(p.stat().st_mtime for p in (w / "extractions").glob("[0-9]*.json")):
        return f"python scripts/run.py verify {w}"
    if not (w / "checks" / "checklists.json").exists():
        return "figures, tables and gap assessment — prompts/read_figure.md, transcribe_table.md, assess_gaps.md"
    if "report" not in done or (w / "report" / "report.md").exists() and \
            (w / "report" / "report.md").stat().st_mtime < (w / "extractions" / "verified.json").stat().st_mtime:
        return f"python scripts/run.py audit {w}  (then prompts/judge_review.md and audit again)"
    val = stages.get("validate") or {}
    if val.get("status") == "failed" and val.get("crashed"):
        return (f"SHACL validation crashed in the last audit (exit {val.get('exit_code')}); conformance is unknown: "
                f"python scripts/run.py stage validate {w} to see the error, then python scripts/run.py audit {w}")
    if val.get("status") == "failed":
        rules = ", ".join(f"{k} x{n}" for k, n in list((val.get("by_rule") or {}).items())[:5])
        return (f"report written, but the graph does not conform ({val.get('violations')} SHACL violation(s){': ' + rules if rules else ''}): "
                f"fix the records named in graph/*.validation.json (fix the data, never the shapes), then "
                f"python scripts/run.py audit {w}")
    if not (w / "checks" / "_review.json").exists():
        return "independent review — prompts/judge_review.md, then python scripts/run.py audit WORK"
    return "done; see report/report.md"


def hints(w: Path, st: dict) -> list[str]:
    out = []
    cov = (st.get("stages", {}).get("coverage") or {})
    if cov.get("uncited_methods"):
        gap = (w / "extractions" / "25_gap.json").exists()
        out.append(f"coverage: methods {cov.get('methods_cited')} cited; {cov['uncited_methods']} uncited Methods "
                   f"sentence(s) in checks/_uncited_methods.json" +
                   ("" if gap else f"; optional gap pass: python scripts/local_llm.py gap {w} "
                                   "(or prompts/extract_gaps.md), then run.py verify"))
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--pass", dest="pass_", nargs=2, metavar=("PASS", "STATUS"),
                    help="record a flow pass outcome: PASS in A-F (F: figures, scripted runs), STATUS in done, failed, blocked")
    ap.add_argument("--reason", default="", help="why a pass failed or was blocked (no paper text)")
    a = ap.parse_args()
    w = a.work
    if a.pass_:
        p, status = a.pass_[0].upper(), a.pass_[1].lower()
        if p not in (*FLOW_PASS_STEMS, "F") or status not in ("done", "failed", "blocked"):
            ap.error("--pass takes a pass A-F and a status done|failed|blocked")
        info = {"reason": a.reason} if a.reason else {}
        if status != "done":
            info["recover"] = pass_recovery(w, p)
        mark_pass(w, p, status, **info)
    st = load_state(w)
    print("privacy:", read_privacy(w) or "undeclared (python scripts/paperkg.py privacy WORK private|public)")
    for k, v in st.get("stages", {}).items():
        info = {kk: vv for kk, vv in v.items() if kk not in ("status", "at", "passes")}
        print(f"  {k:14s} {v.get('status'):6s} {v.get('at', '')[:19]}  {info if info else ''}")
        for p, pv in sorted((v.get("passes") or {}).items()):
            pinfo = {kk: vv for kk, vv in pv.items() if kk not in ("status", "at", "recover")}
            print(f"    pass {p:8s} {pv.get('status'):6s} {pinfo if pinfo else ''}")
    for h in hints(w, st):
        print("hint:", h)
    print("next:", next_step(w, st))
    return 0


if __name__ == "__main__":
    sys.exit(main())
