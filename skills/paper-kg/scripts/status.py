#!/usr/bin/env python3
"""Show what has been done for a paper and the next step (scripted or model)."""
from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import load_state, read_json  # noqa: E402

FLOW = ["10_design", "20_methods", "30_analyses", "40_results", "50_argument"]


def next_step(w: Path, st: dict) -> str:
    done = {k for k, v in st.get("stages", {}).items() if v.get("status") == "done"}
    prof = read_json(w / "extractions" / "profile.json", {}) or {}
    ex = {p.stem for p in (w / "extractions").glob("*.json")}
    if "components" not in done:
        return "python scripts/run.py ingest ... (ingest has not finished)"
    if prof.get("status") != "confirmed":
        return "confirm extractions/profile.json — prompts/classify_study.md"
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
    if not (w / "checks" / "_review.json").exists():
        return "independent review — prompts/judge_review.md, then python scripts/run.py audit WORK"
    return "done; see report/report.md"


def main() -> int:
    w = Path(sys.argv[1]) if len(sys.argv) > 1 else sys.exit("usage: status.py WORK")
    st = load_state(w)
    for k, v in st.get("stages", {}).items():
        info = {kk: vv for kk, vv in v.items() if kk not in ("status", "at")}
        print(f"  {k:14s} {v.get('status'):6s} {v.get('at', '')[:19]}  {info if info else ''}")
    print("next:", next_step(w, st))
    return 0


if __name__ == "__main__":
    sys.exit(main())
