#!/usr/bin/env python3
"""Verify the quotes in model-written audit fragments (checks/*.json).

Extraction fragments are verified by verify_quotes.py before anything is built; the gap
assessment (judgment findings, checklist answers, negative facts) and the review overlay
are written later, into checks/. This stage applies the same locator to their evidence:
each evidence item gets its verification status, block id and offsets in place, and every
quote that cannot be located is listed in checks/quote_report.json.

A judgment finding or checklist answer with an unlocatable quote is not dropped (its
`concerns` point at verified records), but the stage exits 1 so the quote is fixed: the
invariant "no assertion without a locatable quote" holds for the audit too.

Usage: python scripts/verify_check_quotes.py WORK
"""
from __future__ import annotations

import argparse
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from merge import strip_supplied_verification  # noqa: E402
from pkglib import mark_stage, now_iso, read_json, say, write_json  # noqa: E402
from verify_quotes import Corpus, verify_evidence  # noqa: E402

# files written by scripts from verified inputs (nothing to verify) or not fragments at all
SCRIPT_OUTPUTS = {"deterministic.json", "checks_report.json", "table_routes.json", "table_routes_report.json",
                  "artifacts.json", "artifacts_report.json", "reproducibility.json", "rubric_report.json",
                  "review_log.json", "check_requests.json", "table_transcriptions.json", "quote_report.json",
                  "entities.json", "claim_evidence.json"}  # entities.json: mentions are verified block-aware by entities.py


def walk_evidence(obj, fn) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("evidence", "citing_evidence") and isinstance(v, list):
                for ev in v:
                    if isinstance(ev, dict):
                        fn(ev)
            else:
                walk_evidence(v, fn)
    elif isinstance(obj, list):
        for x in obj:
            walk_evidence(x, fn)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    corpus = Corpus(read_json(w / "parsed" / "document.json", {"blocks": []}))
    per_file: dict[str, dict] = {}
    unverified: list[dict] = []
    for p in sorted((w / "checks").glob("*.json")):
        if p.name.startswith("_") or p.name in SCRIPT_OUTPUTS or p.name.endswith("_report.json"):
            continue
        frag = read_json(p)
        if not isinstance(frag, dict):
            continue
        stats, notes = Counter(), []
        strip_supplied_verification(frag)  # a status is set here, never taken from the fragment

        def fn(ev: dict) -> None:
            if not ev.get("quote") and not ev.get("cell"):
                if ev.get("figure") or ev.get("table"):
                    ev["verification"] = "visual_region"  # pointer-only evidence (a region) needs no text match
                return
            verify_evidence(ev, corpus, stats, notes)
            if ev.get("verification") == "unverified":
                unverified.append({"file": p.name, "quote": (ev.get("quote") or "")[:200]})

        walk_evidence(frag, fn)
        write_json(p, frag)
        per_file[p.name] = dict(stats)
    rep = {"at": now_iso(), "files": per_file, "unverified": unverified}
    write_json(w / "checks" / "quote_report.json", rep)
    mark_stage(w, "quotes", "done" if not unverified else "failed", unverified=len(unverified))
    for f, s in per_file.items():
        print(f"{f}: {s}")
    for u in unverified[:25]:
        say(f"  unverified in {u['file']}: {u['quote'][:120]!r}")
    if unverified:
        say(quiet="  unverified quotes by file: "
            + ", ".join(f"{f} {n}" for f, n in sorted(Counter(u["file"] for u in unverified).items()))
            + " (text withheld: confidential mode; see checks/quote_report.json)")
    return 1 if unverified else 0


if __name__ == "__main__":
    sys.exit(main())
