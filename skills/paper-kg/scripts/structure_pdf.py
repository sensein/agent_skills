#!/usr/bin/env python3
"""S2b (optional): the PDF's layout structure from Docling: tables with their cell grid, figures and their
regions, display-formula regions, section headers, each with its caption and page region.

Quotes never come from this layer. Docling's own cell text is discarded: each cell's text is rebuilt from the
PDF text layer's words inside the cell's box (the words parse_pdf.py reads, glyph ids decoded the same way),
so a value quoted from a cell is the PDF's own text. Docling only says where tables, figures and formulas are and how a table's cells are laid out.

Docling needs torch and a Python it supports; it runs in this interpreter when importable, else in the one
named by $PAPERKG_DOCLING_PYTHON (a separate environment: `uv venv --python 3.13 D && uv pip install
--python D/bin/python docling`). Without either, the stage is skipped and the PDF route keeps its text-layer
heuristics. Docling's OCR is off; its layout and table models download once into $HF_HOME.

    python scripts/structure_pdf.py WORK/PAPER [--pdf PATH]
Writes parsed/pdf_structure.json (page coordinates: points, top-left origin, as pdf_blocks.json).
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ENV_PY = "PAPERKG_DOCLING_PYTHON"


def _box(prov: dict, heights: dict) -> tuple[int, list[float]] | None:
    """(page, [x0, top, x1, bottom]) in top-left coordinates."""
    b = prov.get("bbox") or {}
    pg = prov.get("page_no")
    if not b or pg is None:
        return None
    if b.get("coord_origin") == "BOTTOMLEFT":
        h = heights.get(pg) or 0
        top, bottom = h - b["t"], h - b["b"]
    else:
        top, bottom = b["t"], b["b"]
    return pg, [round(b["l"], 1), round(min(top, bottom), 1), round(b["r"], 1), round(max(top, bottom), 1)]


def _text_of(ref: dict, texts: dict) -> str:
    return (texts.get(ref.get("$ref"), {}) or {}).get("text", "") if isinstance(ref, dict) else ""


def compact(doc: dict) -> dict:
    """The parts of a Docling document this skill uses, in its own small format."""
    heights = {int(k): v["size"]["height"] for k, v in (doc.get("pages") or {}).items()}
    texts = {t["self_ref"]: t for t in doc.get("texts", [])}
    out = {"tables": [], "figures": [], "formulas": [], "headers": []}
    for t in doc.get("tables", []):
        loc = _box((t.get("prov") or [{}])[0], heights)
        if not loc:
            continue
        data = t.get("data") or {}
        cells = [{"row": c["start_row_offset_idx"], "col": c["start_col_offset_idx"],
                  "row_span": c.get("row_span", 1), "col_span": c.get("col_span", 1), "text": c.get("text", ""),
                  "header": bool(c.get("column_header") or c.get("row_header")),
                  "bbox": _box({"page_no": loc[0], "bbox": c["bbox"]}, heights)[1] if c.get("bbox") else None}
                 for c in data.get("table_cells", [])]
        out["tables"].append({"page": loc[0], "bbox": loc[1], "n_rows": data.get("num_rows", 0),
                              "n_cols": data.get("num_cols", 0), "cells": cells,
                              "caption": " ".join(_text_of(r, texts) for r in t.get("captions", [])).strip()})
    for p in doc.get("pictures", []):
        loc = _box((p.get("prov") or [{}])[0], heights)
        if loc:
            out["figures"].append({"page": loc[0], "bbox": loc[1],
                                   "caption": " ".join(_text_of(r, texts) for r in p.get("captions", [])).strip()})
    for t in doc.get("texts", []):
        loc = _box((t.get("prov") or [{}])[0], heights)
        if not loc:
            continue
        if t.get("label") == "formula":
            out["formulas"].append({"page": loc[0], "bbox": loc[1]})
        elif t.get("label") == "section_header":
            out["headers"].append({"page": loc[0], "bbox": loc[1], "text": t.get("text", ""), "level": t.get("level")})
    return out


FLOAT_START = re.compile(r"^(fig\.?|figure|tab\.?|table)\s*([A-Z]?\d+|[IVX]+)\b", re.I)


def attach_labels(res: dict, blocks: list[dict]) -> None:
    """Name each table and figure region by its caption in pdf_blocks.json ("TABLE I." -> tableI, "FIG. 2." ->
    fig2): the caption block on the same page nearest the region, of the matching kind, overlapping it
    horizontally. A region with no such caption keeps no label and is not turned into a record."""
    from pkglib import float_key

    for kind, items in (("table", res["tables"]), ("fig", res["figures"])):
        caps = [b for b in blocks if b["kind"] == "caption" and (m := FLOAT_START.match(b["text"]))
                and (m.group(1).lower().startswith("tab") == (kind == "table"))]
        used: set[str] = set()
        for it in sorted(items, key=lambda x: (x["page"], x["bbox"][1])):
            x0, top, x1, bottom = it["bbox"]
            best = None
            for b in caps:
                if b["page"] != it["page"]:
                    continue
                bx0, btop, bx1, bbot = b["bbox"]
                if min(bx1, x1) - max(bx0, x0) <= 0:
                    continue
                gap = btop - bottom if btop >= bottom - 2 else (top - bbot if bbot <= top + 2 else 0.0)
                key = float_key(FLOAT_START.match(b["text"]).group(0), kind)
                if key in used:
                    continue
                if best is None or abs(gap) < best[0]:
                    best = (abs(gap), key, b)
            if best is not None:
                it["label_key"], it["caption_block"] = best[1], best[2]["block_id"]
                used.add(best[1])


def cells_from_text_layer(res: dict, pdf: Path, work: Path | None = None) -> int:
    """Replace each table cell's text with the PDF's words whose centre lies inside the cell box, in reading
    order (lines by top, then x). Returns the number of cells with no words (kept, empty)."""
    import pdfplumber
    from glyph_ocr import GlyphMap
    from parse_pdf import decode_char, standard_encoded_fonts

    glyphs = GlyphMap.load(work, pdf)

    empty = 0
    by_page: dict[int, list[dict]] = {}
    for t in res.get("tables", []):
        by_page.setdefault(t["page"], []).append(t)
    if not by_page:
        return 0
    with pdfplumber.open(str(pdf)) as doc:
        std = standard_encoded_fonts(doc)
        for pno, tabs in by_page.items():
            if not 1 <= pno <= len(doc.pages):
                continue
            words = doc.pages[pno - 1].extract_words(x_tolerance=1.5, y_tolerance=2, return_chars=True)
            for w in words:
                chars = w.pop("chars", [])
                if "(cid:" in w["text"] and chars:
                    w["text"] = "".join(decode_char(c, std, glyphs) for c in chars)
            for t in tabs:
                for c in t["cells"]:
                    b = c.get("bbox")
                    if not b:
                        c["text"], c["text_source"] = "", "none"
                        empty += 1
                        continue
                    inside = [w for w in words if b[0] <= (w["x0"] + w["x1"]) / 2 <= b[2]
                              and b[1] <= (w["top"] + w["bottom"]) / 2 <= b[3]]
                    lines: list[list[dict]] = []
                    for w in sorted(inside, key=lambda w: (w["top"], w["x0"])):
                        if lines and abs(lines[-1][0]["top"] - w["top"]) <= 2.5:
                            lines[-1].append(w)
                        else:
                            lines.append([w])
                    c["text"] = " ".join(" ".join(x["text"] for x in sorted(ln, key=lambda x: x["x0"])) for ln in lines)
                    if glyphs is not None:  # glyphs read from the page image: the cell's quotes are verified_ocr
                        c["text"], read, offs = glyphs.resolve(c["text"])
                        if read:
                            c["ocr_glyphs"], c["ocr_offsets"] = read, offs
                    c["text_source"] = "pdf_text_layer"
                    empty += not c["text"]
    return empty


def union_panels(res: dict, blocks: list[dict]) -> None:
    """A labelled figure region grows to take in the unlabelled picture regions of the same figure: those on its
    page that overlap its caption horizontally and lie on the same side of the caption, with no other caption
    block between them and it (Docling can return the panels of one figure as separate pictures)."""
    caps = {b["block_id"]: b for b in blocks if b["kind"] == "caption"}
    figs = res.get("figures", [])
    for f in figs:
        cap = caps.get(f.get("caption_block"))
        if not cap:
            continue
        cx0, ctop, cx1, cbot = cap["bbox"]
        above = f["bbox"][3] <= ctop + 2
        others = [b for b in caps.values() if b["page"] == f["page"] and b["block_id"] != cap["block_id"]]
        for g in figs:
            if g is f or g.get("label_key") or g["page"] != f["page"] or g.get("_merged"):
                continue
            gx0, gtop, gx1, gbot = g["bbox"]
            if min(gx1, cx1) - max(gx0, cx0) <= 0 or (above and gbot > ctop + 2) or (not above and gtop < cbot - 2):
                continue
            lo, hi = (gbot, ctop) if above else (cbot, gtop)
            if any(lo - 2 <= o["bbox"][1] and o["bbox"][3] <= hi + 2 for o in others):
                continue
            x0, top, x1, bot = f["bbox"]
            f["bbox"] = [min(x0, gx0), min(top, gtop), max(x1, gx1), max(bot, gbot)]
            f["panels"] = f.get("panels", 1) + 1
            g["_merged"] = True
    res["figures"] = [f for f in figs if not f.pop("_merged", False)]


def convert(pdf: Path) -> dict:
    """In-process Docling conversion (OCR off, table structure on)."""
    import importlib.metadata as md

    from docling.datamodel.base_models import InputFormat
    from docling.datamodel.pipeline_options import PdfPipelineOptions
    from docling.document_converter import DocumentConverter, PdfFormatOption

    opts = PdfPipelineOptions(do_ocr=False, do_table_structure=True)
    conv = DocumentConverter(format_options={InputFormat.PDF: PdfFormatOption(pipeline_options=opts)})
    doc = conv.convert(str(pdf)).document.export_to_dict()
    res = compact(doc)
    res["tool"] = {"name": "docling", "version": md.version("docling"), "ocr": False, "table_structure": True}
    return res


def docling_python() -> str | None:
    try:
        import docling  # noqa: F401
        return sys.executable
    except ImportError:
        py = os.environ.get(ENV_PY)
        return py if py and Path(py).exists() else None


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path, nargs="?")
    ap.add_argument("--pdf", type=Path)
    ap.add_argument("--worker", nargs=2, metavar=("PDF", "OUT"), help=argparse.SUPPRESS)
    a = ap.parse_args()
    if a.worker:  # run inside the Docling environment
        Path(a.worker[1]).write_text(json.dumps(convert(Path(a.worker[0]))))
        return 0
    sys.path.insert(0, str(HERE))
    from pkglib import confidential, mark_stage, now_iso, read_json, write_json

    w = a.work
    pdfp = read_json(w / "parsed" / "pdf_blocks.json", {}) or {}
    pdf = a.pdf or (Path(pdfp["source"]) if pdfp.get("source") else None)
    if pdf is not None and not pdf.is_absolute():
        pdf = w / pdf
    if pdf is None or not pdf.exists():
        print("structure: no parsed PDF (JATS-only is fine)")
        return 0
    out_path = w / "parsed" / "pdf_structure.json"
    out_path.unlink(missing_ok=True)  # never leave a file from an earlier PDF behind
    py = docling_python()
    if py is None:
        mark_stage(w, "structure", "skipped", reason="docling not available")
        print(f"structure: skipped (Docling is not importable and ${ENV_PY} is not set); tables, equations and "
              "figure regions of a PDF-only paper come from text-layer heuristics only")
        return 0
    with tempfile.TemporaryDirectory(prefix="pkg-docling-") as td:
        out = Path(td) / "s.json"
        env = {**os.environ, "PYTHONNOUSERSITE": "1"}
        timeout = float(os.environ.get("PAPERKG_DOCLING_TIMEOUT", "1800"))
        try:
            r = subprocess.run([py, "-I", str(Path(__file__).resolve()), "--worker", str(pdf.resolve()), str(out)],
                               capture_output=True, text=True, env=env, timeout=timeout)
            tail = "\n".join(r.stderr.strip().splitlines()[-3:]) if r.returncode != 0 or not out.exists() else None
        except subprocess.TimeoutExpired:
            tail = f"timed out after {timeout:.0f} s (PAPERKG_DOCLING_TIMEOUT)"
        if tail is not None:
            # an error message can quote the document: a private paper's run keeps only the fact of the failure
            shown = "details withheld (confidential mode)" if confidential() else tail[-600:]
            mark_stage(w, "structure", "failed", reason=shown[-300:])
            print(f"structure: Docling failed; continuing with text-layer heuristics\n{shown}", file=sys.stderr)
            return 0
        res = json.loads(out.read_text())
    attach_labels(res, pdfp.get("blocks", []))
    union_panels(res, pdfp.get("blocks", []))
    empty = cells_from_text_layer(res, pdf, w)
    res.update(source=pdfp.get("source"), version=pdfp.get("version"), made_at=now_iso())
    write_json(out_path, res)
    mark_stage(w, "structure", "done", empty_cells=empty, tables=len(res["tables"]), figures=len(res["figures"]),
               formulas=len(res["formulas"]))
    print(f"structure: {len(res['tables'])} table(s), {len(res['figures'])} figure region(s), "
          f"{len(res['formulas'])} formula region(s), {len(res['headers'])} header(s) "
          f"(docling {res['tool']['version']}, OCR off)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
