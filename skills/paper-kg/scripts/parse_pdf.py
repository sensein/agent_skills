#!/usr/bin/env python3
"""S2a: parse a PDF into located text blocks (page, bbox, font size, kind).

pdfplumber words -> lines -> column-aware blocks. Running heads, footers and
watermark lines that repeat on most pages are removed (and counted). Captions,
headings, footnotes and reference-list entries are tagged. Every block keeps its
raw text and its pkg-norm-v1 normalized text, so quotes can be verified against
it and located by page and bounding box.

    python scripts/parse_pdf.py WORK/PAPER [--pdf source/user_supplied.pdf] [--version-id dv:user_pdf]
Writes parsed/pdf_blocks.json (merged into parsed/document.json by segment.py).
"""
from __future__ import annotations

import argparse
import re
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import NORMALIZATION, mark_stage, normalize_text, now_iso, read_json, say, write_json  # noqa: E402

FLOAT_LABEL = (r"^(?i:(?:fig\.?|figs\.?|figure|tab\.?|table|supplementary (?:fig\.?|figure|table))"
               r"\s*(?:[A-Z]?\d+(?:\.\d+)*[a-z]?|[IVX]+))\b")
# How a line is typed `caption` (layout and label evidence, no tuned cut-offs):
# - a caption starts with its label and a delimiter ("FIG. 2.", "Figure 1:", "Table 1 |", "TABLE II.", "Figure 2A.",
#   "Table S2A.", "Table iv."), at any font size: a body sentence that starts with a figure reference ("Figure 4
#   shows ...") has no delimiter;
# - a caption set without a delimiter ("Figure 1 Response rates ...") is recognized only when its line is set smaller
#   than body text AND the label is followed by a title word: a capital (ASCII or not), a Greek or other non-ASCII
#   letter ("α-Synuclein"), a word with an internal capital ("mRNA", "fMRI"), or a parenthesized lower-case panel
#   label ("(a) Rates ..."). A smaller-set body sentence ("Table 1 lists ...", "Figure 4 (left) shows ...") continues
#   in lower case and stays text.
# - a label alone on its line ("TABLE 1", "Fig. 3.") is a caption whose title follows on the next line(s), which may
#   be set in another size or be wider than the label (a centered label over its title);
# - chapter-style numbers ("Figure 2.1", "Table 3.2") are part of the label.
# The label and its number are matched case-insensitively ("FIG. 3B", "Table iv"); the delimiter and the word after
# the label are matched case-sensitively.
CAPTION_RE = re.compile(FLOAT_LABEL + r"\s*[.:|\u2014\u2013]")
# [^\W\d_a-z]: a letter that is not an ASCII lower-case letter (A-Z, accented capitals, Greek, ...)
CAPTION_LOOSE_RE = re.compile(FLOAT_LABEL + r"\s+(?:\(?(?:[^\W\d_a-z]|[a-z]+[A-Z])|\([a-z]\))")
CAPTION_LABEL_ONLY = re.compile(FLOAT_LABEL + r"\s*[.:|\u2014\u2013]?\s*$")
HEADING_RE = re.compile(r"^((\d+(\.\d+)*\.?)|([IVX]+\.)|([A-H]\.))\s+[A-Z][A-Za-z]")
REFERENCE_RE = re.compile(r"^\[\d+\]\.?\s+")  # "[12] ..." and "[12]. ..." (NIH manuscripts)
# inside a reference list (after its heading), "12. Author ..." also starts an entry
REF_ENTRY_RE = re.compile(r"^(\[\d+\]\.?|\d{1,3}\.)\s+\S")
REF_HEADING_RE = re.compile(r"^((\d+|[IVX]+)\.?\s*)?(references|bibliography|literature cited|references and notes)\b", re.I)
# a line that is only the reference-list heading starts the list at any size or weight (Elsevier and Nature set
# "References" at body size, not bold)
REF_HEADING_LINE = re.compile(r"^((\d+|[IVX]+)\.?\s*)?(?:References|REFERENCES|Bibliography|BIBLIOGRAPHY|Literature [Cc]ited|"
                              r"LITERATURE CITED|References and [Nn]otes|REFERENCES AND NOTES)\s*$")  # capitalized, alone
# "1 Chen J, ..." (BMJ): a bare number and a capital, inside a reference list after a line that ended an entry
REF_BARE_NUMBER = re.compile(r"^\d{1,3}\s+[^\W\d_]")
# the line before ends an entry: a period, a closing parenthesis, a digit (page or year), or a DOI/URL
REF_ENTRY_END = re.compile(r"(?:[.)\]]|\d|https?://\S+|doi:\s*\S+)\s*$", re.I)
DOTTED_NUMBER = re.compile(r"^((\d+\.)+\d*|[IVX]+\.|[A-H]\.)\s")
# "2 Methods": a numbered line that is only a section name is a heading at body size, bold or not
NAMED_SECTION = re.compile(r"^(\d+\.?|[IVX]+\.?)\s+(abstract|introduction|background|methods?|materials and methods|"
                           r"results|results and discussion|discussion|conclusions?|references|acknowledg(e)?ments?|appendix)\s*$", re.I)
NUMBERED_HEADINGS = re.compile(r"^(abstract|index terms|keywords|references|acknowledg(e)?ments?|appendix|conclusions?|introduction|methods?|results|discussion)\b", re.I)


def _line_key(text: str) -> str:
    return re.sub(r"\d+", "#", re.sub(r"\s+", " ", text.strip().lower()))


def find_gutter(raw_lines: list[list[dict]], width: float) -> float | None:
    """x of the inter-column gutter: in the middle 38-62% of the page, the x crossed by
    the fewest text lines. Full-width lines (titles, abstracts, wide captions) cross it;
    column text does not. Returns None for single-column pages."""
    lo, hi = int(width * 0.38), int(width * 0.62)
    lines = [ln for ln in raw_lines if len(ln) >= 2]
    if not lines:
        return None
    best, best_frac = None, 1.0
    for x in range(lo, hi):
        crossing = sum(1 for ln in lines if any(w["x0"] < x < w["x1"] for w in ln))
        frac = crossing / len(lines)
        if frac < best_frac - 1e-9:
            best, best_frac = x, frac
    if best is None or best_frac > 0.45:
        return None
    both = sum(1 for ln in lines if any(w["x1"] < best for w in ln) and any(w["x0"] > best for w in ln))
    left_only = sum(1 for ln in lines if all(w["x1"] < best for w in ln))
    right_only = sum(1 for ln in lines if all(w["x0"] > best for w in ln))
    if both + min(left_only, right_only) < 0.2 * len(lines):
        return None
    # widen to the run of equally-uncrossed x and take its centre
    a = b = best
    def frac_at(x):
        return sum(1 for ln in lines if any(w["x0"] < x < w["x1"] for w in ln)) / len(lines)
    while a > lo and frac_at(a - 1) <= best_frac:
        a -= 1
    while b < hi and frac_at(b + 1) <= best_frac:
        b += 1
    return (a + b) / 2


ROTATED_SHARE = 0.2  # rotated words above this share of a page's words are its content (a landscape table), kept


def drop_rotated(words: list[dict]) -> tuple[list[dict], list[dict]]:
    """Drop rotated words that are a vertical watermark ("Author Manuscript" on NIH manuscripts) or a margin stamp,
    whose letters otherwise merge into the text lines they cross: rotated words that all sit in a margin, left or
    right of every upright word, at any share (a figure page has few words, so its watermark can be a large share);
    else rotated words that are a small share of the page. A page that is mostly rotated text inside the text area
    (a landscape table) is kept whole. Returns (words kept, words dropped)."""
    rotated = [w for w in words if not w.get("upright", True)]
    if not rotated:
        return words, []
    upright = [w for w in words if w.get("upright", True)]
    in_margin = False
    if upright and all("x0" in w and "x1" in w for w in words):
        # one vertical line of text: the rotated words' x-span is no wider than two of their own line heights (a
        # rotated word's x-extent is its line height); a landscape table has many rotated lines across the page
        span = max(w["x1"] for w in rotated) - min(w["x0"] for w in rotated)
        one_line = span <= 2 * max(w["x1"] - w["x0"] for w in rotated)
        in_margin = one_line and (max(w["x1"] for w in rotated) <= min(w["x0"] for w in upright)
                                  or min(w["x0"] for w in rotated) >= max(w["x1"] for w in upright))
    if not in_margin and len(rotated) > ROTATED_SHARE * len(words):
        return words, []
    return [w for w in words if w.get("upright", True)], rotated


CID_RE = re.compile(r"\(cid:(\d+)\)")


def standard_encoded_fonts(pdf) -> set[str]:
    """Names of Type1 fonts whose glyph codes pdfminer cannot map ("(cid:48)") although they are recoverable: no
    ToUnicode map and no /Encoding in the font dictionary, and an embedded font program that declares
    StandardEncoding, which pdfminer ignores. A font with its own glyph names (dup ... put: symbol fonts such as
    MathematicalPi with private names) is not in the set, and its codes stay undecoded."""
    from pdfminer.pdftypes import resolve1

    names: set[str] = set()
    seen: set[str] = set()
    for page in pdf.pages:
        try:
            fonts = resolve1(resolve1(page.page_obj.resources or {}).get("Font") or {})
        except Exception:  # noqa: BLE001  a damaged resource dictionary: nothing decoded on that page
            continue
        for ref in fonts.values():
            try:
                spec = resolve1(ref)
                base = str(spec.get("BaseFont") or "").strip("/'")
                if not base or base in seen:
                    continue
                seen.add(base)
                if str(spec.get("Subtype") or "").strip("/'") != "Type1" or "ToUnicode" in spec or "Encoding" in spec:
                    continue
                ff = resolve1(resolve1(spec.get("FontDescriptor") or {}).get("FontFile") or {})
                head = ff.get_data()[:6000].decode("latin-1") if hasattr(ff, "get_data") else ""
                if re.search(r"/Encoding\s+StandardEncoding\s+def", head):
                    names.add(base)
            except Exception:  # noqa: BLE001  one unreadable font is skipped, never guessed
                continue
    return names


def decode_char(c: dict, std_fonts: set[str], glyphs=None) -> str:
    """A character's text, with glyph codes decoded through the font's StandardEncoding, or, for a glyph read from
    the page image (glyph_ocr.GlyphMap), a sentinel that GlyphMap.resolve turns into the read character."""
    t = c["text"]
    m = CID_RE.fullmatch(t)
    if m and c.get("fontname") in std_fonts:
        from pdfminer.encodingdb import EncodingDB
        return EncodingDB.std2unicode.get(int(m.group(1)), t)
    if m and glyphs is not None:
        return glyphs.sentinel(c.get("fontname") or "", int(m.group(1))) or t
    return t


def _script_of(w: dict, ln: list[dict]) -> bool:
    """A sub- or superscript of the line: set smaller than the line's first word, and most of its height inside
    the line's vertical band."""
    base = ln[0]
    if w["size"] >= 0.9 * base["size"]:
        return False
    overlap = min(w["bottom"], base["bottom"]) - max(w["top"], base["top"])
    return overlap >= 0.5 * (w["bottom"] - w["top"]) and abs(w["x0"] - max(x["x1"] for x in ln)) < 3 * base["size"]


ACCENTS = set("\u02d9\u00a8\u02c6\u02dc\u00b4`\u00af\u02d8\u02c7\u02da\u2032\u0307\u0308\u0302\u0303\u0301\u0300\u0304")


def _stray_marks(ln: list[dict]) -> bool:
    """A line of at most a few marks and no letter or digit (a raised dot, a lone operator set a little off its line)."""
    text = "".join(w["text"] for w in ln)
    return len(text) <= 3 and not any(ch.isalnum() for ch in text) and "(cid:" not in text


def _fold_accents(raw: list[list[dict]]) -> list[list[dict]]:
    """A line made only of accents (the dot of a time derivative set above its letter) or of a few stray marks belongs
    to the line just below it; on its own it would cut the paragraph or caption it sits in."""
    out: list[list[dict]] = []
    pending: list[list[dict]] = []
    for ln in raw:
        if all(set(w["text"]) <= ACCENTS for w in ln) or _stray_marks(ln):
            pending.append(ln)
            continue
        for acc in pending:
            if 0 <= ln[0]["top"] - acc[0]["top"] <= 1.2 * max(ln[0]["size"], acc[0]["size"]):
                ln = sorted(ln + acc, key=lambda x: x["x0"])
            else:
                out.append(acc)
        pending = []
        out.append(ln)
    return out + pending


def _fold_scripts(raw: list[list[dict]]) -> list[list[dict]]:
    """A line of only small words (superscripts or subscripts that formed a line of their own because they start
    above, or end below, the line they belong to) joins the neighbouring full-size line it overlaps vertically and
    horizontally."""
    def size(ln):
        return max(w["size"] for w in ln)

    def overlaps(a, b):
        v = min(max(w["bottom"] for w in a), max(w["bottom"] for w in b)) - max(min(w["top"] for w in a), min(w["top"] for w in b))
        h = min(max(w["x1"] for w in a), max(w["x1"] for w in b)) - max(min(w["x0"] for w in a), min(w["x0"] for w in b))
        return v > 0.25 * (max(w["bottom"] for w in a) - min(w["top"] for w in a)) and h > 0

    out = list(raw)
    i = 0
    while i < len(out):
        ln = out[i]
        host = None
        # the other column's lines sit between a script line and its host in reading order: look a few lines away
        for j in sorted(range(i - 4, i + 5), key=lambda j: (abs(j - i), -j)):
            if j != i and 0 <= j < len(out) and size(ln) < 0.85 * size(out[j]) and overlaps(ln, out[j]):
                host = j
                break
        if host is None:
            i += 1
            continue
        out[host] = sorted(out[host] + ln, key=lambda x: x["x0"])
        del out[i]
        i = max(0, min(i, host) - 1) if host < i else i
    return out


def _spans_gutter(ln: list[dict], gutter: float) -> bool:
    """A line whose words meet at the gutter with only a word space between them is one line across the page (a
    single-column page whose figure panels side by side made a gutter appear), not two column lines."""
    left = [w for w in ln if w["x1"] <= gutter + 1]
    right = [w for w in ln if w["x0"] >= gutter - 1]
    if not left or not right:
        return False
    gap = min(w["x0"] for w in right) - max(w["x1"] for w in left)
    return gap < 0.6 * statistics.median(w["size"] for w in ln)


def page_lines(page, dropped: list[dict] | None = None, std_fonts: set[str] | None = None,
               stats: dict | None = None, glyphs=None) -> list[dict]:
    # words split by size only: TeX sets the "." of "8.2" in a math font, so splitting by font name broke numbers
    words = page.extract_words(extra_attrs=["size"], keep_blank_chars=False, x_tolerance=1.5, y_tolerance=2,
                               return_chars=True)
    for w in words:
        chars = w.pop("chars", [])
        w["fontname"] = Counter(c.get("fontname") or "" for c in chars).most_common(1)[0][0] if chars else ""
        if "(cid:" in w["text"] and chars:
            text = "".join(decode_char(c, std_fonts or set(), glyphs) for c in chars)
            if stats is not None:
                read = sum(1 for ch in text if ord(ch) >= 0xF0000)  # read from the page image, counted as cid_ocr
                stats["cid_decoded"] = (stats.get("cid_decoded", 0) + len(CID_RE.findall(w["text"]))
                                        - len(CID_RE.findall(text)) - read)
            w["text"] = text
    words, gone = drop_rotated(words)
    if dropped is not None and gone:  # kept, with page and box, for diagnostics and quote lookup
        # words of vertical text come out with their letters scrambled: rebuild the text from the page's rotated
        # characters, bottom to top (text rotated counter-clockwise, the usual watermark)
        chars = sorted((c for c in page.chars if not c.get("upright", True)), key=lambda c: -(c["top"] + c["bottom"]))
        dropped.append({"page": page.page_number, "text": "".join(c["text"] for c in chars),
                        "bbox": [round(min(w["x0"] for w in gone), 1), round(min(w["top"] for w in gone), 1),
                                 round(max(w["x1"] for w in gone), 1), round(max(w["bottom"] for w in gone), 1)],
                        "words": len(gone)})
    words.sort(key=lambda w: (w["top"], w["x0"]))
    raw: list[list[dict]] = []
    for w in words:
        for ln in reversed(raw[-6:]):
            if abs(ln[0]["top"] - w["top"]) <= 2.5 or abs(ln[0]["bottom"] - w["bottom"]) <= 1.5 or _script_of(w, ln):
                ln.append(w)
                break
        else:
            raw.append([w])
    for ln in raw:
        ln.sort(key=lambda x: x["x0"])
    raw = _fold_scripts(_fold_accents(raw))
    gutter = find_gutter(raw, page.width)
    out = []
    all_segs: list[tuple[str, list[dict]]] = []
    for ln in raw:
        if gutter is None:
            segs = [("full", ln)]
        elif any(w["x0"] < gutter - 1 and w["x1"] > gutter + 1 for w in ln) or _spans_gutter(ln, gutter):
            segs = [("full", ln)]
        else:
            left = [w for w in ln if w["x1"] <= gutter + 1]
            right = [w for w in ln if w["x0"] >= gutter - 1]
            segs = [(c, s) for c, s in (("left", left), ("right", right)) if s]
        all_segs.extend(segs)
    # script lines split off at the gutter join a full-size line of their own column
    by_col: dict[str, list[list[dict]]] = {}
    for col, seg in all_segs:
        by_col.setdefault(col, []).append(seg)
    all_segs = [(col, seg) for col, segs_ in by_col.items()
                for seg in _fold_scripts(_fold_accents(sorted(segs_, key=lambda sg: min(w["top"] for w in sg))))]
    all_segs.sort(key=lambda cs: min(w["top"] for w in cs[1]))
    for col, seg in all_segs:
        out.append({"text": " ".join(w["text"] for w in seg), "x0": min(w["x0"] for w in seg),
                    "x1": max(w["x1"] for w in seg), "top": min(w["top"] for w in seg),
                    "bottom": max(w["bottom"] for w in seg),
                    "size": statistics.median(w["size"] for w in seg if w["size"] >= 0.9 * max(x["size"] for x in seg)),
                    "bold": sum(is_bold_font(w.get("fontname")) for w in seg) > len(seg) / 2,
                    "col": col, "line_top": min(w["top"] for w in seg if w["size"] >= 0.9 * max(x["size"] for x in seg)),
                    # gaps wider than two word spaces: the columns of a table row, not running text
                    "wide_gaps": sum(1 for a, b in zip(seg, seg[1:]) if b["x0"] - a["x1"] > 1.5 * max(a["size"], b["size"]))})
    return out


def _next_line(prev: dict, ln: dict) -> bool:
    """ln is the line after prev's last line: a small gap below prev, or (when sub- and superscripts make the line
    boxes overlap) one line pitch below the top of prev's last full-size line."""
    if 0 <= ln["top"] - prev["bottom"] <= max(4.0, 0.9 * ln["size"]):
        return True
    pitch = ln.get("line_top", ln["top"]) - prev.get("last_top", prev["bbox"][1])
    return 0.6 * ln["size"] <= pitch <= 1.8 * ln["size"]


def caption_continues(cap: dict, ln: dict) -> bool:
    """The next line of a caption: same size, directly below, and inside the caption's horizontal extent. A
    caption whose first line spans the gutter is "full" while its shorter lines fall in one column, so the column
    tag alone would cut it at the first line break."""
    return (abs(cap["size"] - ln["size"]) < 0.8 and not ln.get("wide_gaps")
            and _next_line(cap, ln)
            and ln["x0"] >= cap["bbox"][0] - 3 and ln["x1"] <= cap["bbox"][2] + 3)


def smaller_than_body(size: float, body_size: float) -> bool:
    """Set in a smaller font than body text: body_font_size is measured to 0.1 pt, so a size within half of that
    (0.05 pt) is body size."""
    return size < body_size - 0.05


# a footnote starts with a footnote mark, with a number glued to its text ("1The data"), or with a single number
# whose text goes on in lower case ("1 The slight dependence ...", "1. The data are ..."); a multi-level number
# ("2.1 Stimuli") or a number followed by a name ("2. Methods") is a heading
# a footnote mark, or a number glued to its text ("1The data", "12Present address")
FOOTNOTE_MARK = re.compile(r"^(?:[*\u2020\u2021\u00a7\u00b6\u2016#\u00b9\u00b2\u00b3\u2070-\u2079]|\d+[A-Za-z])")
NUMBERED_TEXT = re.compile(r"^\d+\.?\s+(?P<rest>\S.*)$")
# words that make a line read as a sentence, not a section title: finite verbs, personal pronouns, "see"
SENTENCE_WORD = re.compile(r"\b(?:is|are|was|were|be|been|has|have|had|we|our|us|they|their|it|see|cf)\b", re.I)


def looks_like_footnote(t: str) -> bool:
    """A footnote mark or a number glued to text; or a numbered line whose text reads as a sentence (it ends in
    sentence punctuation or contains a finite verb or pronoun). A sentence-case section title such as
    "3. Experimental design" or "2 Data analysis" does not, so it stays a heading."""
    if FOOTNOTE_MARK.match(t):
        return True
    m = NUMBERED_TEXT.match(t)
    if not m:
        return False
    rest = m.group("rest").strip()
    return bool(re.search(r"[.;,!]$", rest) or SENTENCE_WORD.search(rest))


# a bold weight in the font name: Bold, SemiBold/DemiBold, Medium, Heavy, Black, and TeX's bold extended (CMBX10,
# CMSSBX10)
BOLD_FONT = re.compile(r"bold|demi|medium|heavy|black|^(?:[a-z]{6}\+)?cm\w*bx", re.I)


def is_bold_font(fontname: str | None) -> bool:
    return bool(BOLD_FONT.search(fontname or ""))


def _opens_entry(blocks: list[dict], ln: dict) -> bool:
    """In a reference list, a line opening with a bare number ("1 Chen J, ...") opens a new entry when nothing of the
    list is above it on the page (the heading, or a page or column top), or when the line above ended an entry; a
    wrapped line that happens to start with a number ("12 patients ...") follows a line that did not end an entry.
    Unnumbered (author-year) lists are split by the GROBID reference layer (refs_pdf.py), not here."""
    prev = blocks[-1] if blocks else None
    if prev is None or prev["kind"] == "heading" or prev["col"] != ln["col"] or not _next_line(prev, ln):
        return True
    return bool(REF_ENTRY_END.search(prev["lines"][-1]))


def blocks_from_lines(lines: list[dict], page_no: int, body_size: float, state: dict | None = None) -> list[dict]:
    state = state if state is not None else {}
    order = {"full": 0, "left": 1, "right": 2}
    # bands: full-width lines split the page into vertical bands; within a band read left then right
    lines = sorted(lines, key=lambda l: l["top"])
    bands, cur = [], []
    for ln in lines:
        if ln["col"] == "full":
            if cur:
                bands.append(cur)
                cur = []
            bands.append([ln])
        else:
            cur.append(ln)
    if cur:
        bands.append(cur)
    ordered = []
    for band in bands:
        ordered.extend(sorted(band, key=lambda l: (order[l["col"]], l["top"])))
    blocks: list[dict] = []
    for ln in ordered:
        t = ln["text"].strip()
        if not t:
            continue
        kind = "paragraph"
        prev0 = blocks[-1] if blocks else None
        # a label alone on its line is a caption unless it is the wrapped end of a sentence above ("... are
        # summarized in" / "Table 2.")
        mid_sentence = (prev0 is not None and prev0["kind"] == "paragraph" and prev0["col"] == ln["col"]
                        and _next_line(prev0, ln) and not re.search(r"[.!?:]\W*$", prev0["text"]))
        if CAPTION_RE.match(t) and not (CAPTION_LABEL_ONLY.match(t) and mid_sentence) or (
                CAPTION_LABEL_ONLY.match(t) and not mid_sentence) or (
                CAPTION_LOOSE_RE.match(t) and smaller_than_body(ln["size"], body_size)):
            kind = "caption"
        elif REFERENCE_RE.match(t) or (state.get("in_refs") and REF_ENTRY_RE.match(t)):
            kind = "reference"
        elif state.get("in_refs") and REF_BARE_NUMBER.match(t) and _opens_entry(blocks, ln):
            kind = "reference"
        elif REF_HEADING_LINE.match(t):
            kind = "heading"
            state["in_refs"] = True
        elif (HEADING_RE.match(t) or NUMBERED_HEADINGS.match(t)) and len(t) < 90 and ln["size"] >= body_size - 0.6 and (
                ln["bold"] or ln["size"] > body_size + 0.5 or t.isupper()
                or ((DOTTED_NUMBER.match(t) or NAMED_SECTION.match(t))
                    and not (smaller_than_body(ln["size"], body_size) and looks_like_footnote(t)))):
            # a numbered footnote ("1 The slight dependence ...", "1. The data are ...") is set smaller than body text,
            # is neither bold nor upper case, and reads like a footnote (looks_like_footnote); a heading set just below
            # body size ("2.1 Stimuli" at 9.5 pt in a 10 pt body) stays a heading
            kind = "heading"
            state["in_refs"] = bool(REF_HEADING_RE.match(t))
        elif ln["size"] < body_size - 1.2:
            kind = "small"
        prev = blocks[-1] if blocks else None
        same_flow = (prev is not None and prev["col"] == ln["col"] and prev["kind"] in ("paragraph", "caption", "small", "reference")
                     and kind in ("paragraph", "small") and abs(prev["size"] - ln["size"]) < 0.8
                     and _next_line(prev, ln) and not (prev["kind"] == "caption" and ln.get("wide_gaps")))
        title_of_label = False
        if not same_flow and prev is not None and prev["kind"] == "caption" and kind in ("paragraph", "small"):
            # the title under a label set alone on its line: directly below, any size or width
            title_of_label = (len(prev["lines"]) == 1 and bool(CAPTION_LABEL_ONLY.match(prev["text"]))
                              and not ln.get("wide_gaps") and _next_line(prev, ln))
            same_flow = title_of_label or caption_continues(prev, ln)
        if same_flow and not (prev["kind"] == "reference" and REFERENCE_RE.match(t)):
            sep = "" if prev["text"].endswith("-") else " "
            prev["text"] = (prev["text"][:-1] if prev["text"].endswith("-") and re.match(r"[a-z]", t) else prev["text"]) + \
                (sep if not prev["text"].endswith("-") else "") + t
            prev["lines"].append(t)
            prev["bbox"] = [min(prev["bbox"][0], ln["x0"]), prev["bbox"][1], max(prev["bbox"][2], ln["x1"]), ln["bottom"]]
            prev["bottom"] = ln["bottom"]
            prev["last_top"] = ln.get("line_top", ln["top"])
            if title_of_label:  # the caption continues in its title's size
                prev["size"] = round(ln["size"], 2)
        else:
            blocks.append({"page": page_no, "col": ln["col"], "kind": kind, "size": round(ln["size"], 2),
                           "text": t, "lines": [t], "bbox": [ln["x0"], ln["top"], ln["x1"], ln["bottom"]], "bottom": ln["bottom"],
                           "last_top": ln.get("line_top", ln["top"])})
    return blocks


def heading_depth(t: str) -> int:
    """1 for "2 Methods", "II. METHODS", "Results"; 2 for "2.1 Stimuli" or "A. Stimuli"; 3 for "2.1.3"."""
    m = re.match(r"^(\d+(?:\.\d+)*)\.?\s", t)
    if m:
        return min(3, m.group(1).count(".") + 1)
    return 2 if re.match(r"^[A-H]\.\s", t) else 1


def assign_sections(blocks: list[dict]) -> None:
    """Give every block the path of the headings above it in reading order ("2 Methods > 2.1 Stimuli") and the
    section's role, as JATS blocks carry them, so section-aware steps (Methods coverage, searched sections, the
    gap pass) work on a paper with only a PDF. Blocks before the first heading get no section."""
    from parse_jats import ROLE_PATTERNS

    path: list[tuple[int, str]] = []
    role = None
    for b in blocks:
        if b["kind"] == "heading":
            t = b["text"].strip()
            d = heading_depth(t)
            path = [p for p in path if p[0] < d] + [(d, t)]
            names = [p[1] for p in path]
            role = "references" if REF_HEADING_RE.match(names[0]) else next(
                (r for n in names for r, pat in ROLE_PATTERNS if re.search(pat, n, re.I)), "other")
        if path:
            b["section_path"] = " > ".join(p[1] for p in path)
            b["section_role"] = role


def parse(pdf: Path, version_id: str, glyphs=None) -> dict:
    import logging

    import pdfplumber

    logging.getLogger("pdfminer").setLevel(logging.ERROR)

    with pdfplumber.open(str(pdf)) as doc:
        rotated: list[dict] = []
        std_fonts = standard_encoded_fonts(doc)
        stats: dict = {}
        pages = [page_lines(p, rotated, std_fonts, stats, glyphs) for p in doc.pages]
        dims = [(p.width, p.height) for p in doc.pages]
    n = len(pages)
    keys = Counter()
    for pl in pages:
        for k in {_line_key(l["text"]) for l in pl}:
            keys[k] += 1
    threshold = max(2, int(0.5 * n))
    repeated = {k for k, c in keys.items() if c >= threshold and len(k) > 3}
    removed = Counter()
    sizes = []
    for pl in pages:
        for l in pl:
            sizes.append(round(l["size"], 1))
    body = Counter(sizes).most_common(1)[0][0] if sizes else 10.0
    blocks = []
    flow: dict = {}  # carried across pages: inside the reference list or not
    for i, pl in enumerate(pages, 1):
        kept = []
        for l in pl:
            k = _line_key(l["text"])
            if k in repeated:
                removed[(glyphs.resolve(l["text"])[0] if glyphs is not None else l["text"])[:80]] += 1
                continue
            kept.append(l)
        for j, b in enumerate(blocks_from_lines(kept, i, body, flow)):
            b["block_id"] = f"pdf:p{i}b{j + 1}"
            if glyphs is not None:  # glyphs read from the page image: OCR text, so quotes on them are verified_ocr
                b["text"], read, offs = glyphs.resolve(b["text"])
                b["lines"] = [glyphs.resolve(t)[0] for t in b.get("lines", [])]
                if read:
                    b["ocr_glyphs"], b["ocr_offsets"] = read, offs
                    stats["cid_ocr"] = stats.get("cid_ocr", 0) + len(offs)
            b["version"] = version_id
            b["text_norm"] = normalize_text(b["text"])
            b.pop("bottom", None)
            b.pop("last_top", None)
            b["bbox"] = [round(x, 1) for x in b["bbox"]]
            blocks.append(b)
    assign_sections(blocks)
    return {"version": version_id, "source": str(pdf), "n_pages": n, "page_sizes": dims, "body_font_size": body,
            "normalization": NORMALIZATION, "removed_repeated_lines": dict(removed),
            "removed_rotated_words": sum(r["words"] for r in rotated), "removed_rotated": rotated,
            # glyph ids decoded through a font's built-in StandardEncoding, and those left undecoded (symbol fonts
            # with private glyph names: their numbers and signs need OCR or a page render)
            "cid_decoded": stats.get("cid_decoded", 0), "cid_undecoded": sum(len(CID_RE.findall(b["text"])) for b in blocks),
            # glyph codes read from the page image (parsed/glyph_map.json; glyph_ocr.py): blocks list them in ocr_glyphs
            "cid_ocr": stats.get("cid_ocr", 0),
            "blocks": blocks,
            "parsed_at": now_iso()}


def source_pdf(work: Path, pdf: Path | None = None, version_id: str = "dv:user_pdf") -> tuple[Path, str] | None:
    """The PDF this work directory parses, and its version id: the one given, the user's, one dropped in inbox/, or
    the open-access copy acquire fetched; None when there is no PDF."""
    given = pdf
    pdf = pdf or (work / "source" / "user_supplied.pdf")
    if not pdf.is_absolute():
        pdf = work / pdf
    if not given and not pdf.exists():  # a PDF the user dropped in inbox/ (moved to source/ by reprocess_inbox.py)
        frag = read_json(work / "extractions" / "01_sources.json", {}) or {}
        inbox = [v for v in frag.get("document_versions", []) if v.get("id") == "dv:inbox_pdf" and v.get("local_path")]
        if inbox and (work / inbox[-1]["local_path"]).exists():
            pdf, version_id = work / inbox[-1]["local_path"], "dv:inbox_pdf"
    if not pdf.exists():
        man = read_json(work / "source" / "manifest.json", {})
        cand = [v for v in man.get("versions", []) if v["kind"] == "pdf"]
        if not cand:
            return None
        pdf, version_id = work / cand[0]["path"], "dv:oa_pdf"
    return pdf, version_id


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--pdf", type=Path)
    ap.add_argument("--version-id", default="dv:user_pdf")
    a = ap.parse_args()
    src = source_pdf(a.work, a.pdf, a.version_id)
    if src is None:
        print("no PDF to parse (JATS-only is fine)")
        return 0
    pdf, a.version_id = src
    from glyph_ocr import GlyphMap

    out = parse(pdf, a.version_id, GlyphMap.load(a.work, pdf))
    write_json(a.work / "parsed" / "pdf_blocks.json", out)
    kinds = Counter(b["kind"] for b in out["blocks"])
    mark_stage(a.work, "parse_pdf", "done", blocks=len(out["blocks"]))
    print(f"{out['n_pages']} pages, {len(out['blocks'])} blocks {dict(kinds)}; removed {sum(out['removed_repeated_lines'].values())} repeated lines, "
          f"{out['removed_rotated_words']} rotated words (watermarks; kept in removed_rotated):")
    for t, c in list(out["removed_repeated_lines"].items())[:6]:
        say(f"   {c}x {t}")  # running heads: usually the paper's short title
    say(quiet="   (text withheld: confidential mode; see parsed/pdf_blocks.json)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
