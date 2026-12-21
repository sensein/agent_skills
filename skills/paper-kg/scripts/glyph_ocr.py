#!/usr/bin/env python3
"""Glyphs the PDF text layer cannot decode: find them, show them, and parse again with what was read.

Some symbol fonts (MathematicalPi in older APS papers, for example) name their glyphs privately and carry no
ToUnicode map, so their ±, × and − come out of the text layer as "(cid:N)". Each distinct glyph (font and code)
is read once from the page image, and every occurrence takes that reading. The text is then OCR text: a quote
that contains a glyph read this way is verified as `verified_ocr`, never `verified_exact`.

    python scripts/glyph_ocr.py WORK     # parsed/glyphs/<n>.png crops + parsed/glyphs_pending.json
    python scripts/local_llm.py glyphs WORK   # a local vision model reads each glyph -> parsed/glyph_map.json
      (or the host agent looks at the crops and writes parsed/glyph_map.json itself, same format)
    python scripts/run.py reparse WORK   # the ingest stages from parse_pdf on, with the map

parsed/glyph_map.json: {"glyphs": {"<font>|<code>": {"char": "±", "by": [...], "readings": {...}}},
                        "unresolved": {"<font>|<code>": {"readings": {...}}}}
Each glyph is read more than once (the glyph alone, enlarged; the glyph in its line; optionally a second model),
with no list of candidates to choose from; a reading is used only when all readings agree, otherwise the glyph
stays undecoded and is listed under "unresolved".
"""
from __future__ import annotations

import argparse
import hashlib
import logging
import sys
import unicodedata
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from pkglib import mark_stage, now_iso, read_json, say, write_json  # noqa: E402

SAMPLES = 3  # crops per glyph shown to the reader; every occurrence takes the reading (logged per glyph)
SENTINEL_BASE = 0xF0000  # Supplementary Private Use Area-A: never in a paper's decoded text


def glyph_key(font: str, code: int | str) -> str:
    return f"{font}|{code}"


class GlyphMap:
    """A read glyph map. While parsing, a read glyph becomes a sentinel character, so it survives line and block
    assembly unchanged; `resolve` turns sentinels into the read characters and says which ones a text contains."""

    def __init__(self, glyphs: dict[str, str]):
        self.glyphs = glyphs
        chars = sorted(set(glyphs.values()))
        self.to_sentinel = {c: chr(SENTINEL_BASE + i) for i, c in enumerate(chars)}
        self.from_sentinel = {s: c for c, s in self.to_sentinel.items()}

    @classmethod
    def load(cls, work: Path | None, pdf: Path | None = None) -> "GlyphMap | None":
        """The map in WORK/parsed/glyph_map.json; None when there is none, or when it was read from another PDF
        (font subset names repeat across files, so a map applies only to the PDF it was read from)."""
        if work is None:
            return None
        data = read_json(Path(work) / "parsed" / "glyph_map.json", {}) or {}
        if pdf is not None and data.get("pdf_sha256") and Path(pdf).is_file() and data["pdf_sha256"] != sha256(pdf):
            print("glyph map: read from another PDF; not applied (run local_llm.py glyphs again)", file=sys.stderr)
            return None
        glyphs = {k: v["char"] for k, v in (data.get("glyphs") or {}).items()
                  if isinstance(v, dict) and plausible(v.get("char"))}
        return cls(glyphs) if glyphs else None

    def sentinel(self, font: str, code: int) -> str | None:
        c = self.glyphs.get(glyph_key(font, code))
        return self.to_sentinel[c] if c else None

    def resolve(self, text: str) -> tuple[str, list[str], list[int]]:
        """(text with read characters, the distinct characters read, their offsets in the text)."""
        offsets = [i for i, ch in enumerate(text) if ch in self.from_sentinel]
        if not offsets:
            return text, [], []
        found = sorted({self.from_sentinel[text[i]] for i in offsets})
        return "".join(self.from_sentinel.get(ch, ch) for ch in text), found, offsets


def sha256(path: Path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def plausible(ch) -> bool:
    """One visible character: no space, control, format, private-use, surrogate or combining mark (agreeing readers
    do not make an invisible answer a glyph, and a read space would change the words)."""
    return (isinstance(ch, str) and len(ch) == 1 and not ch.isspace()
            and unicodedata.category(ch) not in {"Cc", "Cf", "Co", "Cs", "Cn", "Mn", "Mc", "Me", "Zs", "Zl", "Zp"})


def undecoded(doc) -> dict[str, list[tuple[int, dict]]]:
    """Every glyph code the text layer leaves as "(cid:N)" (after StandardEncoding decoding), by font|code, with
    each occurrence's page number and character box."""
    from parse_pdf import CID_RE, standard_encoded_fonts

    std = standard_encoded_fonts(doc)
    out: dict[str, list[tuple[int, dict]]] = {}
    for p in doc.pages:
        for ch in p.chars:
            m = CID_RE.fullmatch(ch.get("text") or "")
            if m and ch.get("fontname") not in std:
                out.setdefault(glyph_key(ch.get("fontname") or "", int(m.group(1))), []).append((p.page_number, ch))
    return out


def spread(items: list, k: int) -> list:
    """k items spread over the list (first, last and between), in order."""
    if len(items) <= k:
        return list(items)
    return [items[round(i * (len(items) - 1) / (k - 1))] for i in range(k)] if k > 1 else items[:1]


def zoom(page, ch: dict, out: Path, resolution: int = 1200) -> Path:
    """The glyph alone, enlarged: its box and a small margin."""
    pad = 0.3 * max(ch["bottom"] - ch["top"], 4.0)
    box = (max(0, ch["x0"] - pad), max(0, ch["top"] - pad), min(page.width, ch["x1"] + pad),
           min(page.height, ch["bottom"] + pad))
    out.parent.mkdir(parents=True, exist_ok=True)
    page.crop(box).to_image(resolution=resolution).save(str(out), format="PNG")
    return out


def crop(page, ch: dict, out: Path, resolution: int = 400) -> Path:
    """The glyph in its line: a few character heights of context on each side, the glyph marked by a short red
    tick above and below it. A box drawn around it would add horizontal strokes: an "=" in a box was read as
    "≅" and "≃"."""
    h = max(ch["bottom"] - ch["top"], 4.0)
    box = (max(0, ch["x0"] - 4 * h), max(0, ch["top"] - 0.8 * h),
           min(page.width, ch["x1"] + 4 * h), min(page.height, ch["bottom"] + 0.8 * h))
    im = page.crop(box).to_image(resolution=resolution)
    x = (ch["x0"] + ch["x1"]) / 2
    for y0, y1 in ((ch["top"] - 0.75 * h, ch["top"] - 0.25 * h), (ch["bottom"] + 0.25 * h, ch["bottom"] + 0.75 * h)):
        im.draw_line([(x, y0), (x, y1)], stroke=(220, 0, 0), stroke_width=3)
    out.parent.mkdir(parents=True, exist_ok=True)
    im.save(str(out), format="PNG")
    return out


def find_glyphs(w: Path, pdf: Path, samples: int = SAMPLES) -> dict:
    import pdfplumber

    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    gdir = w / "parsed" / "glyphs"
    for old in gdir.glob("*.png"):
        old.unlink()
    pending = []
    with pdfplumber.open(str(pdf)) as doc:
        found = undecoded(doc)
        for n, (key, occ) in enumerate(sorted(found.items(), key=lambda kv: -len(kv[1])), 1):
            crops, zooms = [], []
            for j, (pno, ch) in enumerate(spread(occ, samples), 1):
                crops.append(str(crop(doc.pages[pno - 1], ch, gdir / f"g{n}_{j}.png").relative_to(w)))
                zooms.append(str(zoom(doc.pages[pno - 1], ch, gdir / f"g{n}_{j}z.png").relative_to(w)))
            font, code = key.rsplit("|", 1)
            pending.append({"key": key, "font": font, "code": int(code), "occurrences": len(occ),
                            "pages": sorted({p for p, _ in occ}), "crops": crops, "zooms": zooms})
    out = {"pdf": str(pdf.relative_to(w)) if pdf.is_relative_to(w) else str(pdf), "pdf_sha256": sha256(pdf),
           "glyphs": pending, "found_at": now_iso()}
    write_json(w / "parsed" / "glyphs_pending.json", out)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--samples", type=int, default=SAMPLES, help="crops per glyph shown to the reader")
    a = ap.parse_args()
    from parse_pdf import source_pdf

    src = source_pdf(a.work)
    if src is None:
        print("no PDF (JATS-only): no glyphs to read")
        return 0
    out = find_glyphs(a.work, src[0], a.samples)
    n_occ = sum(g["occurrences"] for g in out["glyphs"])
    mark_stage(a.work, "glyphs_found", "done", glyphs=len(out["glyphs"]), occurrences=n_occ)
    print(f"{len(out['glyphs'])} undecoded glyph(s), {n_occ} occurrence(s); crops in parsed/glyphs/, "
          "list in parsed/glyphs_pending.json")
    for g in out["glyphs"]:
        say(f"   {g['key']}: {g['occurrences']} occurrence(s), {len(g['crops'])} sample(s)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
