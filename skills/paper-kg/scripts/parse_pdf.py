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

CAPTION_RE = re.compile(r"^(fig\.?|figure|table|supplementary (fig\.?|figure|table))\s*[A-Z]?\d+[a-z]?\b", re.I)
HEADING_RE = re.compile(r"^((\d+(\.\d+)*\.?)|([IVX]+\.)|([A-H]\.))\s+[A-Z][A-Za-z]")
REFERENCE_RE = re.compile(r"^\[\d+\]\s+")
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
    """Drop rotated words when they are a small share of the page: a vertical watermark ("Author Manuscript" on NIH
    manuscripts) or a margin stamp, whose letters otherwise merge into the text lines they cross. A page that is
    mostly rotated (a landscape table) is kept whole. Returns (words kept, words dropped)."""
    rotated = [w for w in words if not w.get("upright", True)]
    if not rotated or len(rotated) > ROTATED_SHARE * len(words):
        return words, []
    return [w for w in words if w.get("upright", True)], rotated


def page_lines(page, dropped: list[dict] | None = None) -> list[dict]:
    words = page.extract_words(extra_attrs=["size", "fontname"], keep_blank_chars=False, x_tolerance=1.5, y_tolerance=2)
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
            if abs(ln[0]["top"] - w["top"]) <= 2.5 or abs(ln[0]["bottom"] - w["bottom"]) <= 1.5:
                ln.append(w)
                break
        else:
            raw.append([w])
    for ln in raw:
        ln.sort(key=lambda x: x["x0"])
    gutter = find_gutter(raw, page.width)
    out = []
    for ln in raw:
        if gutter is None:
            segs = [("full", ln)]
        elif any(w["x0"] < gutter - 1 and w["x1"] > gutter + 1 for w in ln):
            segs = [("full", ln)]
        else:
            left = [w for w in ln if w["x1"] <= gutter + 1]
            right = [w for w in ln if w["x0"] >= gutter - 1]
            segs = [(c, s) for c, s in (("left", left), ("right", right)) if s]
        for col, seg in segs:
            out.append({"text": " ".join(w["text"] for w in seg), "x0": min(w["x0"] for w in seg),
                        "x1": max(w["x1"] for w in seg), "top": min(w["top"] for w in seg),
                        "bottom": max(w["bottom"] for w in seg),
                        "size": statistics.median(w["size"] for w in seg),
                        "bold": sum("bold" in (w.get("fontname") or "").lower() for w in seg) > len(seg) / 2,
                        "col": col})
    return out


def blocks_from_lines(lines: list[dict], page_no: int, body_size: float) -> list[dict]:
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
        if CAPTION_RE.match(t):
            kind = "caption"
        elif REFERENCE_RE.match(t):
            kind = "reference"
        elif (HEADING_RE.match(t) or NUMBERED_HEADINGS.match(t)) and len(t) < 90 and (ln["bold"] or ln["size"] > body_size + 0.5 or t.isupper() or HEADING_RE.match(t)):
            kind = "heading"
        elif ln["size"] < body_size - 1.2:
            kind = "small"
        prev = blocks[-1] if blocks else None
        same_flow = (prev is not None and prev["col"] == ln["col"] and prev["kind"] in ("paragraph", "caption", "small", "reference")
                     and kind in ("paragraph", "small") and abs(prev["size"] - ln["size"]) < 0.8
                     and 0 <= ln["top"] - prev["bottom"] <= max(4.0, 0.9 * ln["size"]))
        if same_flow and not (prev["kind"] == "reference" and REFERENCE_RE.match(t)):
            sep = "" if prev["text"].endswith("-") else " "
            prev["text"] = (prev["text"][:-1] if prev["text"].endswith("-") and re.match(r"[a-z]", t) else prev["text"]) + \
                (sep if not prev["text"].endswith("-") else "") + t
            prev["lines"].append(t)
            prev["bbox"] = [min(prev["bbox"][0], ln["x0"]), prev["bbox"][1], max(prev["bbox"][2], ln["x1"]), ln["bottom"]]
            prev["bottom"] = ln["bottom"]
        else:
            blocks.append({"page": page_no, "col": ln["col"], "kind": kind, "size": round(ln["size"], 2),
                           "text": t, "lines": [t], "bbox": [ln["x0"], ln["top"], ln["x1"], ln["bottom"]], "bottom": ln["bottom"]})
    return blocks


def parse(pdf: Path, version_id: str) -> dict:
    import logging

    import pdfplumber

    logging.getLogger("pdfminer").setLevel(logging.ERROR)

    with pdfplumber.open(str(pdf)) as doc:
        rotated: list[dict] = []
        pages = [page_lines(p, rotated) for p in doc.pages]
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
    for i, pl in enumerate(pages, 1):
        kept = []
        for l in pl:
            k = _line_key(l["text"])
            if k in repeated:
                removed[l["text"][:80]] += 1
                continue
            kept.append(l)
        for j, b in enumerate(blocks_from_lines(kept, i, body)):
            b["block_id"] = f"pdf:p{i}b{j + 1}"
            b["version"] = version_id
            b["text_norm"] = normalize_text(b["text"])
            b.pop("bottom", None)
            b["bbox"] = [round(x, 1) for x in b["bbox"]]
            blocks.append(b)
    return {"version": version_id, "source": str(pdf), "n_pages": n, "page_sizes": dims, "body_font_size": body,
            "normalization": NORMALIZATION, "removed_repeated_lines": dict(removed),
            "removed_rotated_words": sum(r["words"] for r in rotated), "removed_rotated": rotated, "blocks": blocks,
            "parsed_at": now_iso()}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--pdf", type=Path)
    ap.add_argument("--version-id", default="dv:user_pdf")
    a = ap.parse_args()
    pdf = a.pdf or (a.work / "source" / "user_supplied.pdf")
    if not pdf.is_absolute():
        pdf = a.work / pdf
    if not a.pdf and not pdf.exists():  # a PDF the user dropped in inbox/ (moved to source/ by reprocess_inbox.py)
        frag = read_json(a.work / "extractions" / "01_sources.json", {}) or {}
        inbox = [v for v in frag.get("document_versions", []) if v.get("id") == "dv:inbox_pdf" and v.get("local_path")]
        if inbox and (a.work / inbox[-1]["local_path"]).exists():
            pdf, a.version_id = a.work / inbox[-1]["local_path"], "dv:inbox_pdf"
    if not pdf.exists():
        man = read_json(a.work / "source" / "manifest.json", {})
        cand = [v for v in man.get("versions", []) if v["kind"] == "pdf"]
        if not cand:
            print("no PDF to parse (JATS-only is fine)")
            return 0
        pdf, a.version_id = a.work / cand[0]["path"], "dv:oa_pdf"
    out = parse(pdf, a.version_id)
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
