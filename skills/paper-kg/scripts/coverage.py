#!/usr/bin/env python3
"""Sentence coverage: which sentences of the paper no extracted record cites.

A sentence counts as covered when the evidence of records in extractions/verified.json covers at least half of its
characters (character spans in the same block, or, for a quote matched after normalization, the normalized quote's
overlap with the normalized sentence), or a whole quote of at least 8 words (the extraction contract's shortest
quote) lies inside it. A short fragment ("n = 12") does not cite a long sentence. The share of characters under any
evidence span is reported too (chars_pct). Every sentence is counted; short ones are also counted separately.
Deterministic; no model.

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
# The extraction contract's shortest quote (prompts/extraction_contract.md: 8-40 words). A sentence counts as cited
# when evidence covers at least half of its characters, or a whole quote of at least this many words lies inside it:
# a short fragment ("n = 12") inside a long sentence does not cite the sentence.
QUOTE_MIN_WORDS = 8
ABBREV = re.compile(r"(?:\b(?:e\.g|i\.e|cf|vs|al|approx|ca|resp|Fig|Figs|Eq|Eqs|Ref|Refs|No|Nos|Vol|Suppl|Inc|Ltd|"
                    r"Co|Dr|Prof|St|Jr|Sr|Ph|min|max|sec|ed|eds)\.|\b[A-Z]\.)$")


def sentences(text: str):
    """(start, end) of each sentence: split after . ! ? followed by space and an upper-case letter or a bracket,
    but not inside parentheses or brackets, and not after an abbreviation (e.g., i.e., Fig., et al.) or an initial.
    A semicolon never ends a sentence."""
    i, depth = 0, 0
    n = len(text)
    k = 0
    while k < n:
        c = text[k]
        if c in "([":
            depth += 1
        elif c in ")]" and depth:
            depth -= 1
        elif c in ".!?" and depth == 0:
            m = re.match(r"\s+(?=[A-Z(\[])", text[k + 1:])
            if m and not (c == "." and ABBREV.search(text[max(0, k - 8):k + 1])):
                yield i, k + 1
                i = k + 1 + m.end()
                k = i
                continue
        k += 1
    if i < n:
        yield i, n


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


def _overlap_norm(q: str, s: str) -> int:
    """Characters a normalized quote shares with a normalized sentence (longest common run)."""
    if not q or not s:
        return 0
    if q in s:
        return len(q)
    if s in q:
        return len(s)
    from difflib import SequenceMatcher
    return SequenceMatcher(None, q, s, autojunk=False).find_longest_match(0, len(q), 0, len(s)).size


def _cites(overlap: int, sentence_len: int, whole_quote_words: int) -> bool:
    return overlap * 2 >= sentence_len or whole_quote_words >= QUOTE_MIN_WORDS


def coverage(doc: dict, kg: dict) -> tuple[dict, list[dict]]:
    spans: dict[str, list[tuple[int, int]]] = defaultdict(list)
    quotes: dict[str, list[str]] = defaultdict(list)
    for e in evidence_items(kg, []):
        bid = e["block_id"]
        if (e.get("char_start") is not None and e.get("char_end") is not None and e.get("verification") != "verified_normalized"
                and not e.get("normalization")):  # offsets of a normalized match count in normalized text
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
            if not text[s:e].strip():
                continue
            sn = normalize_text(text[s:e])
            slen = e - s
            ov, whole = 0, 0
            clipped = sorted((max(s, a), min(e, z)) for a, z in spans.get(b["block_id"], []) if min(e, z) > max(s, a))
            end_ = s
            for a, z in clipped:  # union of the spans, so overlapping evidence is not counted twice
                if z > end_:
                    ov += z - max(a, end_)
                    end_ = z
            for a, z in spans.get(b["block_id"], []):
                if a >= s and z <= e:
                    whole = max(whole, len(text[a:z].split()))
            for q in quotes.get(b["block_id"], []):
                o = _overlap_norm(q, sn)
                ov += o
                if o and q in sn:
                    whole = max(whole, len(q.split()))
            cov = _cites(min(ov, slen), slen, whole)
            st["sentences"] += 1
            st["cited"] += int(cov)
            st["chars"] = st.get("chars", 0) + slen
            st["chars_cited"] = st.get("chars_cited", 0) + min(ov, slen)
            if len(text[s:e].split()) < QUOTE_MIN_WORDS:
                st["short"] = st.get("short", 0) + 1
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
    for d, group in ((tot, sections.values()), (mt, meth)):
        chars = sum(v.get("chars", 0) for v in group)
        d["chars_pct"] = round(100 * sum(v.get("chars_cited", 0) for v in group) / chars, 1) if chars else None
        d["short_sentences"] = sum(v.get("short", 0) for v in group)
    return {"at": now_iso(), "rule": f"a sentence is cited when evidence spans (or normalized quotes) cover at least "
                                     f"half of its characters, or a whole quote of at least {QUOTE_MIN_WORDS} words "
                                     "(the contract's shortest quote) lies inside it; every sentence is counted, and "
                                     f"those under {QUOTE_MIN_WORDS} words are also counted as short_sentences; "
                                     "chars_pct is the share of characters under any evidence span",
            "total": tot, "methods": mt, "sections": sections}, uncited


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    kg, source = read_json(w / "extractions" / "verified.json"), "verified.json"
    if kg is None and read_json(w / "extractions" / "merged.json") is not None:
        kg, source = read_json(w / "extractions" / "merged.json"), "merged.json"
        print("coverage: extractions/verified.json is missing; measuring extractions/merged.json instead (evidence "
              "not yet verified: run verify_quotes.py for the real figure)", file=sys.stderr)
    doc = read_json(w / "parsed" / "document.json")
    if kg is None or doc is None:
        print("coverage: needs parsed/document.json and extractions/verified.json (run.py verify first)", file=sys.stderr)
        return 2
    rep, uncited = coverage(doc, kg)
    rep["source"] = f"extractions/{source}"
    write_json(w / "checks" / "coverage_report.json", rep)
    write_json(w / "checks" / "_uncited_methods.json", {"at": rep["at"], "sentences": uncited})
    m, t = rep["methods"], rep["total"]
    mark_stage(w, "coverage", "done", source=source, methods_cited=f"{m['cited']}/{m['sentences']}", methods_pct=m["pct"],
               all_cited=f"{t['cited']}/{t['sentences']}", uncited_methods=m["uncited"])
    print(f"coverage: methods {m['cited']}/{m['sentences']} sentences cited ({m['pct']}%); all sections "
          f"{t['cited']}/{t['sentences']} ({t['pct']}%); {m['uncited']} uncited Methods sentence(s) listed in "
          "checks/_uncited_methods.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
