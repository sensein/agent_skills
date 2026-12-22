#!/usr/bin/env python3
"""Count word sequences from the paper that appear in files meant to carry none (console logs, state files).

For a private document the console, runner state and anything else that leaves the work directory's data files
must carry no paper text. This builds every run of N consecutive words (default 8) from the paper's parsed blocks
and table cells, then reports, per file, how many of those runs occur in it and on which lines. It prints counts,
line numbers and block ids only, never the matched text, so it is safe to run on a private document.

A run of 8 words is long enough that a match is a quote, not a common phrase; lower --words to catch shorter
fragments (more chance matches). Numbers count as words. Metadata that is public by nature (the DOI, the work
directory name) is not paper text and is never matched.

    python scripts/leak_check.py WORK LOG [LOG ...] [--words 8] [--json OUT]

Exit 0: no matches. Exit 1: at least one file holds paper text. Exit 2: a file could not be read, or there
is no parsed text to compare against (nothing was checked, so no all-clear).
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import normalize_text, read_json  # noqa: E402

WORD = re.compile(r"[^\W_]+")  # letters and digits of any script


def words(text: str) -> list[str]:
    return WORD.findall(normalize_text(text).lower())


def paper_runs(work: Path, n: int) -> dict[tuple[str, ...], str]:
    """Every run of n words in the paper -> the id of a block (or table) it comes from."""
    runs: dict[tuple[str, ...], str] = {}
    doc = read_json(work / "parsed" / "document.json", {}) or {}
    sources = [(b.get("block_id") or "?", b.get("text") or "") for b in doc.get("blocks") or [] if isinstance(b, dict)]
    for t in sorted((work / "parsed" / "tables").glob("*.csv")):
        try:
            with open(t, newline="", encoding="utf-8", errors="replace") as fh:
                sources.append((t.stem, " ".join(" ".join(row) for row in csv.reader(fh))))
        except OSError:
            continue
    for bid, text in sources:
        w = words(text)
        for i in range(len(w) - n + 1):
            runs.setdefault(tuple(w[i:i + n]), bid)
    return runs


def scan(path: Path, runs: dict, n: int) -> dict:
    hits, lines, blocks = 0, set(), set()
    try:
        text = path.read_text(encoding="utf-8", errors="replace")
    except OSError as e:
        return {"file": str(path), "error": type(e).__name__}
    for lineno, line in enumerate(text.splitlines(), 1):
        w = words(line)
        for i in range(len(w) - n + 1):
            bid = runs.get(tuple(w[i:i + n]))
            if bid:
                hits += 1
                lines.add(lineno)
                blocks.add(bid)
    return {"file": str(path), "matches": hits, "lines": sorted(lines)[:50], "n_lines": len(lines),
            "blocks": sorted(blocks)[:50], "n_blocks": len(blocks)}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("files", nargs="+", type=Path)
    ap.add_argument("--words", type=int, default=8, help="length of the word runs matched (default 8)")
    ap.add_argument("--json", type=Path, help="write the per-file counts here")
    a = ap.parse_args()
    if a.words < 3:
        ap.error("--words must be at least 3")
    runs = paper_runs(a.work, a.words)
    if not runs:
        print(f"no parsed text under {a.work / 'parsed'}: nothing to compare against", file=sys.stderr)
        return 2
    results = [scan(f, runs, a.words) for f in a.files]
    for r in results:
        if "error" in r:
            print(f"{r['file']}: unreadable ({r['error']})")
        else:
            print(f"{r['file']}: {r['matches']} matching {a.words}-word runs on {r['n_lines']} line(s), "
                  f"from {r['n_blocks']} block(s)" + (f"; lines {r['lines'][:10]}" if r["matches"] else ""))
    total = sum(r.get("matches", 0) for r in results)
    print(f"paper: {len(runs)} distinct {a.words}-word runs; files with paper text: "
          f"{sum(1 for r in results if r.get('matches'))} of {len(results)}")
    if a.json:
        a.json.write_text(json.dumps({"words": a.words, "paper_runs": len(runs), "files": results}, indent=2) + "\n")
    if total:
        return 1
    return 2 if any("error" in r for r in results) else 0


if __name__ == "__main__":
    sys.exit(main())
