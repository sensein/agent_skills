#!/usr/bin/env python3
"""Link a claim attributed to earlier work to the references its own verified evidence span cites.

Deterministic; no model. Runs inside verify_quotes.py, after the quotes are located, on
extractions/verified.json. For each Claim whose claim_origin is prior_literature or mixed, the
sentence around each *verified* evidence quote is taken from the block the verifier located it in
(so a marker printed just after the quoted words counts), and its citation markers are read in the
citation syntax the document itself uses:

  JATS      the paper's <xref ref-type="bibr"> elements are authoritative: a reference is cited
            by the span when an xref of the quote's paragraph prints its marker inside the span
            (a bracket or parenthesis group of citation markers, or the author-year text). parse_jats
            records each xref's character offset in its paragraph, on the same normalized text the
            span is compared in (NFKC, whitespace collapsed); the xref itself must then lie inside the
            span: a bare "(12)" elsewhere in the span does not cite reference 12 because some xref of
            the paragraph prints "12". No heuristic overrides an xref.
            A range "[4-7]" is expanded only when both of its ends are xrefs of that group.
  numbered  without JATS, only bracket markers "[12]", "[3, 7]", "[4-6]" (and superscript
            digits), and only when the document prints at least MIN_STYLE_MARKERS such
            markers; parenthesized numbers "(12)", "(1, 2)" are never read: they look the same as
            statistics, counts and experiment numbers.
  author-year "(Smith et al., 2019; Lee and Park 2020)" or "Smith et al. (2019)": the reference
            whose *first author's* surname equals the marker's surname as a whole word and whose
            year (and letter suffix, when printed) matches, when exactly one does.

Without xrefs, a bracket marker is read as a citation unless something shows it is not:
  - one of its numbers is not a reference number, or it is a range longer than MAX_RANGE or past the
    last reference;
  - statistical or value syntax right before it: a statistic letter ("F[1, 32]", "t[20]", "χ2[2]"), a
    comparison or assignment ("= [2, 5]", "≤ [3]"), a copula ("scores were [2, 5]", "is [3]"), a
    range word ("aged [18-65]", "ranged [40, 50]", "between [2, 5]", "ranged from [2, 5]",
    "varied between [3, 6]"), a change to a value ("increased to [3, 4]", "set to [2, 4]"), a
    quantity of values ("scores of [2, 5]", "a range of [1, 3]"), or a variable or number before
    of/to/in ("k in [2, 4, 8]", "k to [2, 4]", "5 of [6, 7]");
  - a unit, "%" or "years" right after it ("[18-65] years");
  - it points at the paper's own parts ("Figure [2]", "Table [3]", "panels [2, 3]", "Eq. [4]").
A noun before a bracket is not evidence by itself: "depression scores [8, 9]", "cortisol levels [5]"
and "normative values [12]" are ordinary citations, and so are "data from [7]" and "taken from [3]".
Such markers can still be wrong ("sessions [2, 3]", "epochs [10, 20]"), so the report lists every
bracket-linked reference with the marker text that linked it. Unsorted lists ("[12, 4]") count when every number is
a reference. A rejected marker counts for nothing (no endpoint fallback); a marker that matches no
reference, or more than one, links nothing, and the claim then needs a rationale (I22).

The claim's cites_references becomes the references its verified spans cite. A reference the
extractor listed that no marker in those spans confirms is removed and listed in
verification_report.json (citation_links.unconfirmed_removed): a wrong link must never satisfy
I22. A claim left without a confirmed reference needs a rationale (I22 reports it).

    python scripts/claim_refs.py WORK     # what verify would link (reads verified.json, writes nothing)
"""
from __future__ import annotations

import re
import unicodedata
from pathlib import Path

LITERATURE = {"prior_literature", "mixed"}
SPAN_VERIFIED = {"verified_exact", "verified_normalized", "verified_ocr", "judge_confirmed"}
MAX_RANGE = 40  # a printed citation range "[4-44]" is already unusual; longer ones are not citations
MIN_STYLE_MARKERS = 3  # bracket markers a document must print before brackets are read as its citation style

_DASH = "-–—‐‑"
_NUMLIST = rf"\d{{1,4}}(?:\s*[{_DASH},]\s*\d{{1,4}})*"
BRACKET = re.compile(r"\[(" + _NUMLIST + r")\]")
PAREN_OR_BRACKET = re.compile(r"[\[(](" + _NUMLIST + r")[\])]")
SUPERSCRIPT = re.compile(r"[⁰¹²³⁴⁵⁶⁷⁸⁹]+(?:[,⁻–-][⁰¹²³⁴⁵⁶⁷⁸⁹]+)*")
_SUP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻", "0123456789-")
# a statistic or a variable right before the group: F(1, 32)  t(20)  χ2(2)  r(48)  df(3)  H[2]  OR (1.2)
# statistical or value syntax right before the group, or a pointer to the paper's own parts (a closed set)
STAT_BEFORE = re.compile(r"(?:(?<![A-Za-z])(?:F|t|r|z|U|H|W|Q|D|B|β|χ2|χ²|Χ2|X2|R2|R²|df|OR|CI|RR|HR|SD|SE|M|n|N)|"
                         r"\b(?i:ages?|aged|ranged?|range|interval|between|equals?|equaled|were|was|are|is|"
                         r"fig|figs|figures?|tables?|panels?|eq|eqs|equations?|supplementary|columns?|rows?|lanes?)"
                         r"\.?)\s*$|[=∈≈≤≥<>±]\s*$")
# value assignment before the group: "ranged from [2, 5]", "increased to [3, 4]", "scores of [2, 5]", "k in [2, 4]"
VALUE_BEFORE = re.compile(r"(?i:\b(?:ranged?|ranges|ranging|varied|varying|varies|vary)\s+(?:from|between)|"
                          r"\b(?:set|increased|decreased|rose|fell|changed|fixed|reduced|raised|grew|dropped|"
                          r"declined|climbed)\s+to|"
                          r"\b(?:scores?|values?|levels?|ratings?|rates?|ranges?|means?|medians?|totals?|sizes?|"
                          r"counts?|weights?|lengths?|durations?|thresholds?)\s+of)\s*$|"
                          r"(?:(?<![A-Za-z])[A-Za-z]|\d)\s+(?:of|to|in)\s*$")
# parenthesized groups (read only in legacy JATS mode, without xref offsets) are also the paper's own numbering
PAREN_WORDS = re.compile(r"\b(?i:experiments?|stud(?:y|ies)|groups?|conditions?|sessions?|from)\s*$")
UNIT_AFTER = re.compile(r"\s*(?:%|percent|years?\b|yrs?\b|y\b|months?\b|mo\b|weeks?\b|wk\b|days?\b|d\b|hours?\b|h\b|"
                        r"min\b|minutes?\b|s\b|sec\b|ms\b|Hz\b|kHz\b|dB\b|mm\b|cm\b|m\b|km\b|kg\b|g\b|mg\b|µg\b|"
                        r"ml\b|mL\b|l\b|L\b|°|participants?\b|subjects?\b|patients?\b|trials?\b|items?\b)")
_SURNAME = r"[A-Z][A-Za-zÀ-ɏ'’\-]+"
AUTHOR_YEAR = re.compile(rf"({_SURNAME})(?:\s+et\s+al\.?|\s+(?:and|&)\s+{_SURNAME})?,?\s+((?:19|20)\d{{2}})([a-z])?\b")
NARRATIVE = re.compile(rf"({_SURNAME})(?:\s+et\s+al\.?|\s+(?:and|&)\s+{_SURNAME})?\s*\(((?:19|20)\d{{2}})([a-z])?\)")
_PARTICLES = {"van", "von", "de", "der", "den", "da", "di", "du", "dos", "das", "del", "della", "la", "le", "ter", "ten"}


def fold(s: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", s or "") if not unicodedata.combining(c)).casefold()


def first_author_surname(raw: str) -> str:
    """The first author's surname from a reference string: "Smith J, ..." / "Smith, J." / "SmithJ, ..."
    (JATS run-together) / "van der Berg J" -> its last word, case- and accent-folded."""
    s = re.sub(r"^\s*(?:\[\d+\]|\d+[.)]?)\s*", "", raw or "")
    words = []
    for tok in re.split(r"[\s,]+", s):
        if not tok:
            continue
        if fold(tok) in _PARTICLES and not words:
            continue
        tok = re.sub(r"(?<=[a-zà-ÿ])[A-Z]{1,3}\.?$", "", tok)  # "ChamakB" -> "Chamak"
        tok = tok.strip(".;:()")
        if tok:
            words.append(tok)
        break
    return fold(words[0]) if words else ""


def ref_year(r: dict) -> str:
    if str(r.get("year") or "").isdigit():
        return str(r["year"])
    m = re.search(r"\b((?:19|20)\d{2})[a-z]?\b", r.get("raw_text") or "")
    return m.group(1) if m else ""


def expand(body: str, valid: set[int]) -> set[int] | None:
    """Numbers of one marker body, or None when any part is not a reference number (the marker is not a
    citation, and none of it counts)."""
    out: set[int] = set()
    for part in body.split(","):
        bits = [b for b in re.split(rf"\s*[{_DASH}]\s*", part.strip()) if b]
        if not bits or not all(b.isdigit() for b in bits) or len(bits) > 2:
            return None
        lo, hi = int(bits[0]), int(bits[-1])
        if len(bits) == 2:
            if not (0 < hi - lo <= MAX_RANGE):
                return None
            rng = set(range(lo, hi + 1))
        else:
            rng = {lo}
        if not rng <= valid:
            return None
        out |= rng
    return out


def marker_ok(text: str, m) -> bool:
    before = text[:m.start()]
    if m.group(0).startswith("(") and PAREN_WORDS.search(before):
        return False
    return (not STAT_BEFORE.search(before) and not VALUE_BEFORE.search(before)
            and not UNIT_AFTER.match(text[m.end():]))


def numbered_style(doc: dict, valid: set[int]) -> str:
    """"brackets" or "superscript" when the body prints at least MIN_STYLE_MARKERS valid markers of that kind,
    else "author_year"."""
    nb = ns = 0
    for b in (doc or {}).get("blocks", []):
        if b.get("kind") == "reference" or b.get("section_role") == "references":
            continue
        t = b.get("text") or ""
        nb += sum(1 for m in BRACKET.finditer(t) if marker_ok(t, m) and expand(m.group(1), valid))
        ns += sum(1 for m in SUPERSCRIPT.finditer(t) if expand(m.group(0).translate(_SUP), valid))
        if nb >= MIN_STYLE_MARKERS:
            return "brackets"
    return "superscript" if ns >= MIN_STYLE_MARKERS else "author_year"


class Linker:
    def __init__(self, kg: dict, doc: dict | None, jats: dict | None = None):
        self.refs = [r for r in kg.get("references", []) or [] if isinstance(r, dict) and r.get("id")]
        self.by_num: dict[int, str] = {}
        for r in self.refs:
            n = str(r.get("ref_number") or "").strip()
            if n.isdigit():
                self.by_num.setdefault(int(n), r["id"])
        self.valid = set(self.by_num)
        self.doc = doc or {}
        self.blocks = {b.get("block_id"): b.get("text") or "" for b in self.doc.get("blocks", []) if b.get("block_id")}
        self.first = {r["id"]: first_author_surname(r.get("raw_text") or "") for r in self.refs}
        self.year = {r["id"]: ref_year(r) for r in self.refs}
        self.jats_cites: list[dict] = []
        # offsets on the normalized paragraph (exact) only from a parser that says so; #145's parser took them on
        # whitespace-collapsed text without NFKC, which is matched with its old tolerance (re-parse to fix)
        self.legacy_offsets = bool(jats and jats.get("citations")) and jats.get("offset_basis") != OFFSET_BASIS and any(
            isinstance(c.get("offset"), int) for c in jats.get("citations") or [])
        if jats and jats.get("citations"):
            # JATS ref id -> Reference record, numbered the way extract_components.py numbers them
            rid2ref = {}
            for i, r in enumerate(jats.get("references", []), 1):
                num = int(re.sub(r"\D", "", r.get("label") or "") or i)
                if num in self.by_num and r.get("id"):
                    rid2ref[r["id"]] = self.by_num[num]
                    if r.get("first_author"):
                        self.first[self.by_num[num]] = fold(r["first_author"].split()[-1])
            for c in jats["citations"]:
                if c.get("rid") in rid2ref and (c.get("printed") or "").strip():
                    self.jats_cites.append({"ref": rid2ref[c["rid"]], "printed": c["printed"].strip(),
                                            "context": norm(c.get("context") or ""),
                                            "offset": c.get("offset") if isinstance(c.get("offset"), int) else None})
        self.mode = "jats" if self.jats_cites else numbered_style(self.doc, self.valid)
        self.markers: dict[str, str] = {}

    # ------------------------------------------------------------------ span
    def span(self, ev: dict) -> str:
        """The sentence(s) holding the verified quote, from the block the verifier located it in."""
        if ev.get("verification") not in SPAN_VERIFIED:
            return ""
        text, q = self.blocks.get(ev.get("block_id"), ""), ev.get("quote") or ""
        if not text or not q:
            return ""
        s = ev.get("char_start")
        if not (isinstance(s, int) and 0 <= s and text[s:s + len(q)] == q):
            s = text.find(q)
        if s < 0:  # a normalized match: work in normalized text, where markers survive
            text, qn = norm(text), norm(q)
            s = text.find(qn)
            if s < 0:
                return ""
            q = qn
        e = s + len(q)
        from coverage import sentences
        parts = [(a, b) for a, b in sentences(text) if b > s and a < e]
        return text[parts[0][0]:parts[-1][1]] if parts else text[s:e]

    # ------------------------------------------------------------------ markers
    def numbered(self, span: str) -> set[str]:
        """Refs cited by bracket (or superscript) markers; self.markers[ref] = the marker text that linked it."""
        nums: dict[int, str] = {}
        if self.mode == "brackets":
            for m in BRACKET.finditer(span):
                if marker_ok(span, m):
                    for k in expand(m.group(1), self.valid) or set():
                        nums.setdefault(k, m.group(0))
        if self.mode == "superscript":
            for m in SUPERSCRIPT.finditer(span):
                for k in expand(m.group(0).translate(_SUP), self.valid) or set():
                    nums.setdefault(k, m.group(0))
        for k, mk in nums.items():
            self.markers.setdefault(self.by_num[k], mk)
        return {self.by_num[k] for k in nums}

    def author_year(self, span: str) -> set[str]:
        found: set[str] = set()
        marks = [m.groups() for paren in re.findall(r"\(([^()]*\b(?:19|20)\d{2}[a-z]?[^()]*)\)", span)
                 for m in AUTHOR_YEAR.finditer(paren)]
        marks += [m.groups() for m in NARRATIVE.finditer(span)]
        for surname, year, suffix in marks:
            hits = [rid for rid in self.first if self.first[rid] == fold(surname) and self.year[rid] == year]
            if len(hits) > 1 and suffix:
                raw = {r["id"]: r.get("raw_text") or "" for r in self.refs}
                hits = [h for h in hits if re.search(rf"\b{year}{suffix}\b", raw[h])]
            if len(hits) == 1:
                found.add(hits[0])
        return found

    def from_jats(self, span: str) -> set[str]:
        sn = norm(span)
        cands = [c for c in self.jats_cites if sn and sn in c["context"]]
        found: set[str] = set()
        groups = [m for m in PAREN_OR_BRACKET.finditer(sn) if marker_ok(sn, m)]
        for c in cands:
            p = norm(c["printed"])
            if c.get("offset") is not None:  # by position: the xref itself is printed inside the span
                if xref_in_span(c, p, sn, tolerance=2 if self.legacy_offsets else 0):
                    found.add(c["ref"])
                continue
            if p.replace(" ", "").isdigit():
                if any(re.search(rf"(?<!\d){re.escape(p)}(?!\d)", g.group(1)) for g in groups):
                    found.add(c["ref"])
            elif re.search(rf"(?<!\w){re.escape(p)}(?!\w)", sn):
                found.add(c["ref"])
        # a printed range whose two ends are xrefs of the same group: "[4–7]" cites 4, 5, 6 and 7
        for g in groups:
            for lo, hi in re.findall(rf"(\d{{1,4}})\s*[{_DASH}]\s*(\d{{1,4}})", g.group(1)):
                a, b = int(lo), int(hi)
                if (self.by_num.get(a) in found and self.by_num.get(b) in found and 0 < b - a <= MAX_RANGE
                        and all(k in self.by_num for k in range(a, b + 1))):
                    found |= {self.by_num[k] for k in range(a, b + 1)}
        # the same printed text pointing at two references in a paragraph ("2019" twice): keep only those whose
        # first author is named in the span; drop the rest
        printed_refs: dict[str, set[str]] = {}
        for c in cands:
            printed_refs.setdefault(c["printed"], set()).add(c["ref"])
        for p, rs in printed_refs.items():
            if len(rs) > 1 and not p.replace(" ", "").isdigit():
                named = {r for r in rs if self.first.get(r) and re.search(rf"\b{re.escape(self.first[r])}\b", fold(span))}
                found -= rs - (named if len(named) == 1 else set())
        return found

    def cited_by(self, span: str) -> set[str]:
        if not span:
            return set()
        if self.mode == "jats":
            return self.from_jats(span)
        return self.numbered(span) | self.author_year(span)


def xref_in_span(c: dict, printed: str, sn: str, tolerance: int = 0) -> bool:
    """The xref's offset is on the normalized paragraph (norm_offset), the text it is compared in: exact. Offsets
    from the previous parser (no offset_basis in jats.json) get its old ±2 tolerance."""
    ctx, o = c["context"], c["offset"]
    at = next((o + d for d in sorted(range(-tolerance, tolerance + 1), key=abs)
               if 0 <= o + d and ctx[o + d:o + d + len(printed)] == printed), None)
    if at is None:
        return False
    return any(m.start() <= at and at + len(printed) <= m.start() + len(sn) for m in re.finditer(re.escape(sn), ctx))


OFFSET_BASIS = "nfkc-ws-v1"  # jats.json offset_basis: offsets are on norm() of the paragraph


def norm_offset(raw_prefix: str) -> int:
    """Offset, in norm(paragraph), of whatever follows `raw_prefix` (the paragraph's raw text before it). The
    sentinel keeps a trailing space, which norm() would strip at the end of the prefix but not mid-text."""
    return len(norm(raw_prefix + "\x00")) - 1


def norm(s: str) -> str:
    return re.sub(r"\s+", " ", unicodedata.normalize("NFKC", s or "")).strip()


def link_claim_references(kg: dict, doc: dict | None, jats: dict | None = None) -> dict:
    """Set cites_references of literature claims from their verified spans (see the module docstring).
    Returns {"mode", "claims_linked", "links", "unconfirmed_removed": [{"claim", "reference"}],
    "marker_links": [{"claim", "reference", "marker"}] (bracket or superscript links, for the report)}."""
    rep = {"mode": "none", "claims_linked": 0, "links": 0, "unconfirmed_removed": [], "marker_links": []}
    lk = Linker(kg, doc, jats)
    if not lk.refs:
        return rep
    rep["mode"] = lk.mode
    if lk.legacy_offsets:
        rep["jats_offsets"] = "legacy: parsed/jats.json predates offset_basis; re-parse (run.py stage parse_jats)"
        import sys
        print("[citations] parsed/jats.json was written by an older parser (xref offsets without offset_basis): "
              "matched with the old tolerance; re-parse with `run.py stage parse_jats WORK`", file=sys.stderr)
    for c in kg.get("claims", []) or []:
        if not isinstance(c, dict) or c.get("claim_origin") not in LITERATURE:
            continue
        found: list[str] = []
        lk.markers = {}
        for e in c.get("evidence", []) or []:
            if isinstance(e, dict):
                found += sorted(lk.cited_by(lk.span(e)))
        found = list(dict.fromkeys(found))
        rep["marker_links"] += [{"claim": c.get("id"), "reference": r, "marker": lk.markers[r]}
                                for r in found if r in lk.markers]
        for r in c.get("cites_references") or []:
            if r not in found:
                rep["unconfirmed_removed"].append({"claim": c.get("id"), "reference": r})
        if found:
            c["cites_references"] = found
            rep["claims_linked"] += 1
            rep["links"] += len(found)
        else:
            c.pop("cites_references", None)
    return rep


def main() -> int:
    import argparse
    import copy
    import json
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from pkglib import read_json
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    kg = read_json(a.work / "extractions" / "verified.json", None)
    if kg is None:
        sys.exit("run verify_quotes.py first (linking reads verified spans)")
    rep = link_claim_references(copy.deepcopy(kg), read_json(a.work / "parsed" / "document.json", {}),
                                read_json(a.work / "parsed" / "jats.json", None))
    print(json.dumps({k: (len(v) if isinstance(v, list) else v) for k, v in rep.items()}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
