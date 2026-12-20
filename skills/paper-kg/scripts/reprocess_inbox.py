#!/usr/bin/env python3
"""Fold files the user obtained lawfully (e.g. through their library) into a paper's work dir.

Drop files under WORK/inbox/:
  inbox/supplements/<name>   matched to a deferred supplement by its reprocess_path file name,
                             else by extension when exactly one deferred supplement has it
  inbox/<name>.pdf           a version-of-record PDF when none was available

Then this script moves each file into source/, marks the supplement retrieved (keeping the
original deferral in the run notes), removes its DeferredItem, parses supplements, and
re-runs merge and verify so new quotes can be checked. Unmatched files are listed, not guessed.
"""
from __future__ import annotations

import argparse
import hashlib
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import mark_stage, now_iso, read_json, say, write_json  # noqa: E402

HERE = Path(__file__).resolve().parent


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("--no-rerun", action="store_true")
    a = ap.parse_args()
    w = a.work
    srcp = w / "extractions" / "01_sources.json"
    frag = read_json(srcp, {}) or {}
    deferred = {d["about"]: d for d in frag.get("deferred_items", []) if d.get("about")}
    sups = {s["id"]: s for s in frag.get("supplements", [])}
    moved, unmatched = [], []
    for f in sorted((w / "inbox" / "supplements").glob("*")) if (w / "inbox" / "supplements").exists() else []:
        if not f.is_file():
            continue
        target = next((sid for sid, d in deferred.items() if Path(d.get("reprocess_path", "")).name == f.name), None)
        if not target:
            same_ext = [sid for sid in deferred if sid in sups and (sups[sid].get("media_type") or "") == f.suffix.lstrip(".").lower()]
            target = same_ext[0] if len(same_ext) == 1 else None
        if not target:
            unmatched.append(str(f.relative_to(w)))
            continue
        dest = w / "source" / "supplements" / f.name
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(f), dest)
        s = sups[target]
        s.update({"retrieved": True, "local_path": str(dest.relative_to(w)), "access_class": s.get("access_class") or "unknown"})
        d = deferred.pop(target)
        moved.append({"supplement": target, "file": f.name, "sha256": sha(dest), "was_deferred_as": d.get("deferral_category")})
    inbox_pdfs = sorted(p for p in (w / "inbox").glob("*") if p.is_file() and p.suffix.lower() == ".pdf")
    if len(inbox_pdfs) > 1:  # one PDF version per paper: take the first, leave the others for the user to sort out
        print(f"WARNING: {len(inbox_pdfs)} PDFs in inbox/; using the first by name, the others stay in inbox/",
              file=sys.stderr)
    for f in inbox_pdfs[:1]:
        dest = w / "source" / f"vor_{f.name}"
        shutil.move(str(f), dest)
        dv = {"id": "dv:inbox_pdf", "label": f"user-supplied PDF {f.name}"[:60], "version_type": "version_of_record",
              "media_type": "application/pdf", "retrieval_route": "user_supplied", "sha256": sha(dest),
              "local_path": str(dest.relative_to(w)), "retrieved_at": now_iso(), "version_of": "pub", "generated_by": "run:acquire"}
        frag.setdefault("document_versions", [])
        frag["document_versions"] = [x for x in frag["document_versions"] if x["id"] != dv["id"]] + [dv]
        moved.append({"document_version": dv["id"], "file": f.name, "path": str(dest.relative_to(w))})
        deferred.pop("pub", None)  # the full text or PDF deferral is resolved
    frag["deferred_items"] = [d for d in frag.get("deferred_items", []) if d.get("about") in deferred or not d.get("about")]
    if moved:
        for r in frag.get("extraction_runs", []):
            if r.get("id") == "run:acquire":
                r["notes"] = (r.get("notes", "") + f" | inbox reprocessed {now_iso()}: {len(moved)} file(s)").strip(" |")
        write_json(srcp, frag)
    mark_stage(w, "inbox", "done", moved=len(moved), unmatched=len(unmatched))
    for m in moved:  # file names can carry a title
        say("  moved", m)
    for u in unmatched:
        say("  unmatched (rename it to the reprocess_path file name):", u)
    say(quiet=f"  moved {len(moved)}; unmatched {len(unmatched)} (file names withheld: confidential mode)")
    if moved and not a.no_rerun:
        pdfs = [m for m in moved if "document_version" in m]
        steps = ([["parse_pdf.py", str(w), "--pdf", pdfs[-1]["path"], "--version-id", "dv:inbox_pdf"],
                  ["segment.py", str(w)], ["extract_components.py", str(w)]] if pdfs else [])
        steps += [[s, str(w)] for s in ("parse_supplements.py", "merge.py", "verify_quotes.py")]
        for step in steps:
            rc = subprocess.call([sys.executable, str(HERE / step[0]), *step[1:]])
            if rc:
                return rc
    return 0


if __name__ == "__main__":
    sys.exit(main())
