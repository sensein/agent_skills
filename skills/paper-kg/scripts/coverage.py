#!/usr/bin/env python3
"""Sentence coverage: which sentences of the paper no extracted record cites.

A sentence counts as covered when the evidence of any record in extractions/verified.json overlaps it: the
evidence's character span in the same block, or (for a quote matched after normalization, which has no raw-text
offsets) the normalized quote and the normalized sentence overlapping. Deterministic; no model.

Counts per top-level section go to checks/coverage_report.json and state.json; Methods sentences are emphasized
because uncited methods are what a reproduction misses (apparatus arrangement, monitoring, training durations,
the sentence naming the dependent measures). The uncited Methods sentences are listed in
checks/_uncited_methods.json (block id, character span, section; the text too, since the file stays in the work
directory). The console shows counts only, in every mode.

    python scripts/coverage.py WORK            # after verify; run.py verify and run.py audit call it
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import mark_stage, normalize_text, now_iso, read_json, write_json  # noqa: E402

SKIP_KINDS = {"table_cell", "reference", "front_matter", "title", "heading"}
SKIP_SECTIONS = {"References", "Title", "Front matter"}
METHODS_NAME = re.compile(r"method|material|procedure|experimental|participants|subjects|animals", re.I)
MIN_CHARS = 20


def sentences(text: str):
    """(start, end) of each sentence: split after . ; ! ? when an upper-case letter or bracket follows."""
    i = 0
    for m in re.finditer(r"(?<=[.;!?])\s+(?=[A-Z(\[])", text):
        yield i, m.start()
        i = m.end()
    yield i, len(text)


def evidence_items(o, acc: list) -> list:
    if isinstance(o, dict):
        if o.get("block_id") and (o.get("quote") or o.get("char_start") is not None):
            acc.append(o)
        for v in o.values():
            evidence_items(v, acc)
    elif isinstance(o, list):
        for v in o:
            evidence_items(v, acc)
    return acc


def body_blocks(doc: dict) -> list[dict]:
    blocks = doc.get("blocks", [])
    jats = [b for b in blocks if str(b.get("version")) == "dv:jats"]
    use = jats or [b for b in blocks if str(b.get("block_id", "")).startswith("pdf:")] or blocks
    out = []
    for b in use:
        sec = (b.get("section_path") or "?").split(" > ")[0]
        if b.get("kind") in SKIP_KINDS or sec in SKIP_SECTIONS or b.get("section_role") in ("references", "front_matter"):
            continue
        out.append(b)
    return out


def is_methods(b: dict) -> bool:
    return b.get("section_role") == "methods" or bool(METHODS_NAME.search((b.get("section_path") or "").split(" > ")[0]))


def _overlap_norm(q: str, s: str) -> bool:
    if not q or not s:
        return False
    return q in s or s in q or (len(s) >= 40 and (s[:40] in q or s[-40:] in q))


def coverage(doc: dict, kg: dict) -> tuple[dict, list[dict]]:
    spans: dict[str, list[tuple[int, int]]] = defaultdict(list)
    quotes: dict[str, list[str]] = defaultdict(list)
    for e in evidence_items(kg, []):
        bid = e["block_id"]
        if e.get("char_start") is not None and e.get("char_end") is not None and e.get("verification") != "verified_normalized":
            spans[bid].append((int(e["char_start"]), int(e["char_end"])))
        elif e.get("quote"):
            quotes[bid].append(normalize_text(e["quote"]))
    sections: dict[str, dict] = {}
    uncited: list[dict] = []
    for b in body_blocks(doc):
        sec = (b.get("section_path") or "?").split(" > ")[0]
        meth = is_methods(b)
        st = sections.setdefault(sec, {"sentences": 0, "cited": 0, "methods": False})
        st["methods"] = st["methods"] or meth
        text = b.get("text", "")
        for s, e in sentences(text):
            if len(text[s:e].strip()) < MIN_CHARS:
                continue
            sn = normalize_text(text[s:e])
            cov = any(a < e and s < z for a, z in spans.get(b["block_id"], [])) or \
                any(_overlap_norm(q, sn) for q in quotes.get(b["block_id"], []))
            st["sentences"] += 1
            st["cited"] += int(cov)
            if meth and not cov:
                uncited.append({"block_id": b["block_id"], "char_start": s, "char_end": e,
                                "section_path": b.get("section_path"), "text": text[s:e]})
    for st in sections.values():
        st["pct"] = round(100 * st["cited"] / st["sentences"], 1) if st["sentences"] else None
    meth = [v for v in sections.values() if v["methods"]]
    tot = {"sentences": sum(v["sentences"] for v in sections.values()), "cited": sum(v["cited"] for v in sections.values())}
    mt = {"sentences": sum(v["sentences"] for v in meth), "cited": sum(v["cited"] for v in meth)}
    for d in (tot, mt):
        d["pct"] = round(100 * d["cited"] / d["sentences"], 1) if d["sentences"] else None
    mt["uncited"] = len(uncited)
    return {"at": now_iso(), "rule": "a sentence is cited when a verified.json evidence span (or normalized quote) "
                                     "overlaps it; sentences under 20 characters are not counted",
            "total": tot, "methods": mt, "sections": sections}, uncited


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    kg = read_json(w / "extractions" / "verified.json") or read_json(w / "extractions" / "merged.json")
    doc = read_json(w / "parsed" / "document.json")
    if kg is None or doc is None:
        print("coverage: needs parsed/document.json and extractions/verified.json (run.py verify first)", file=sys.stderr)
        return 2
    rep, uncited = coverage(doc, kg)
    write_json(w / "checks" / "coverage_report.json", rep)
    write_json(w / "checks" / "_uncited_methods.json", {"at": rep["at"], "sentences": uncited})
    m, t = rep["methods"], rep["total"]
    mark_stage(w, "coverage", "done", methods_cited=f"{m['cited']}/{m['sentences']}", methods_pct=m["pct"],
               all_cited=f"{t['cited']}/{t['sentences']}", uncited_methods=m["uncited"])
    print(f"coverage: methods {m['cited']}/{m['sentences']} sentences cited ({m['pct']}%); all sections "
          f"{t['cited']}/{t['sentences']} ({t['pct']}%); {m['uncited']} uncited Methods sentence(s) listed in "
          "checks/_uncited_methods.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
