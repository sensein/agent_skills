#!/usr/bin/env python3
"""Link a claim attributed to earlier work to the references its own evidence span cites.

Deterministic; no model. For each Claim whose claim_origin is prior_literature or mixed and whose
cites_references is empty, the sentence of each evidence quote is taken from its block (so a marker
printed just after the quoted words counts), and its citation markers are read:

  numbered   [12]  [3, 7]  [4-6]  (12)  (3,7)      -> the Reference with that ref_number
  author-year (Smith et al., 2019; Lee and Park 2020) -> the Reference whose raw text has that
                                                         surname and year, when exactly one does

A marker that matches no reference, or more than one, links nothing: nothing is guessed from topic.
merge.py calls link_claim_references() on every merge; the count goes to merge_report.json.

    python scripts/claim_refs.py WORK     # count what a merge would link (writes nothing)
"""
from __future__ import annotations

import re
from pathlib import Path

LITERATURE = {"prior_literature", "mixed"}
_NUM = r"\d{1,4}(?:\s*[-–—,]\s*\d{1,4})*"
NUMBERED = re.compile(r"\[(" + _NUM + r")\]|\((" + _NUM + r")\)")
AUTHOR_YEAR = re.compile(r"([A-Z][A-Za-zÀ-ɏ'\-]+)(?:\s+et\s+al\.?|\s+(?:and|&)\s+[A-Z][A-Za-zÀ-ɏ'\-]+)?,?\s+((?:19|20)\d{2})[a-z]?")
MAX_RANGE = 40


def numbers_in_marker(s: str) -> set[int]:
    out: set[int] = set()
    for part in s.split(","):
        bits = [b for b in re.split(r"\s*[-–—]\s*", part.strip()) if b]
        if len(bits) == 2 and bits[0].isdigit() and bits[1].isdigit():
            lo, hi = int(bits[0]), int(bits[1])
            if 0 < hi - lo <= MAX_RANGE:
                out.update(range(lo, hi + 1))
                continue
        out.update(int(b) for b in bits if b.isdigit())
    return out


def sentence_around(text: str, quote: str) -> str:
    """The sentence(s) of text that contain quote, or the quote itself when it is not found verbatim."""
    if not text or not quote:
        return quote or ""
    i = text.find(quote)
    if i < 0:
        return quote
    j = i + len(quote)
    start = max(text.rfind(". ", 0, i), text.rfind("? ", 0, i), text.rfind("! ", 0, i))
    start = 0 if start < 0 else start + 2
    m = re.search(r"[.?!](?:\s|$)", text[j:])
    end = len(text) if not m else j + m.end()
    return text[start:end]


def markers(span: str) -> tuple[set[int], list[tuple[str, str]]]:
    nums: set[int] = set()
    for m in NUMBERED.finditer(span):
        body = m.group(1) or m.group(2)
        # a parenthesized lone number is often a statistic or a count ("(12)" after n); keep only lists or a
        # bracketed number
        if m.group(1) or re.search(r"[,–—-]", body):
            nums |= numbers_in_marker(body)
    ay = []
    for paren in re.findall(r"\(([^()]*\b(?:19|20)\d{2}[a-z]?[^()]*)\)", span):
        ay += AUTHOR_YEAR.findall(paren)
    return nums, ay


def reference_index(refs: list[dict]) -> dict[int, str]:
    idx: dict[int, str] = {}
    for r in refs:
        n = str(r.get("ref_number") or "").strip()
        if n.isdigit() and r.get("id"):
            idx.setdefault(int(n), r["id"])
    return idx


def match_author_year(refs: list[dict], surname: str, year: str) -> str | None:
    hits = [r["id"] for r in refs if r.get("id") and surname in (r.get("raw_text") or "")
            and (str(r.get("year") or "") == year or year in (r.get("raw_text") or ""))]
    return hits[0] if len(hits) == 1 else None


def link_claim_references(kg: dict, doc: dict | None) -> int:
    refs = [r for r in kg.get("references", []) or [] if isinstance(r, dict)]
    if not refs:
        return 0
    by_num = reference_index(refs)
    blocks = {b.get("block_id"): b.get("text") or "" for b in (doc or {}).get("blocks", []) if b.get("block_id")}
    n = 0
    for c in kg.get("claims", []) or []:
        if not isinstance(c, dict) or c.get("claim_origin") not in LITERATURE or c.get("cites_references"):
            continue
        found: list[str] = []
        for e in c.get("evidence", []) or []:
            if not isinstance(e, dict):
                continue
            span = sentence_around(blocks.get(e.get("block_id"), ""), e.get("quote") or "")
            nums, ay = markers(span)
            found += [by_num[k] for k in sorted(nums) if k in by_num]
            found += [rid for rid in (match_author_year(refs, s, y) for s, y in ay) if rid]
        if found:
            c["cites_references"] = list(dict.fromkeys(found))
            n += 1
    return n


def main() -> int:
    import argparse
    import json
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from pkglib import read_json
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    kg = read_json(a.work / "extractions" / "merged.json", {}) or {}
    n = link_claim_references(kg, read_json(a.work / "parsed" / "document.json", {}))
    print(json.dumps({"claims_linked_to_references": n}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
