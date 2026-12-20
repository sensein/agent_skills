#!/usr/bin/env python3
"""S2b (optional): the PDF's layout structure from Docling: tables with their cell grid, figures and their
regions, display-formula regions, section headers, each with its caption and page region.

Quotes never come from this layer. A table cell's text is the PDF's own text inside the cell (OCR off), and
extract_components.py ties every region to the positioned words of parsed/pdf_blocks.json, so verification
is unchanged. Docling only says where tables, figures and formulas are and how a table's cells are laid out.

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
    from pkglib import mark_stage, now_iso, read_json, write_json

    w = a.work
    pdfp = read_json(w / "parsed" / "pdf_blocks.json", {}) or {}
    pdf = a.pdf or (Path(pdfp["source"]) if pdfp.get("source") else None)
    if pdf is not None and not pdf.is_absolute():
        pdf = w / pdf
    if pdf is None or not pdf.exists():
        print("structure: no parsed PDF (JATS-only is fine)")
        return 0
    py = docling_python()
    if py is None:
        mark_stage(w, "structure_pdf", "skipped", reason="docling not available")
        print(f"structure: skipped (Docling is not importable and ${ENV_PY} is not set); tables, equations and "
              "figure regions of a PDF-only paper come from text-layer heuristics only")
        return 0
    with tempfile.TemporaryDirectory(prefix="pkg-docling-") as td:
        out = Path(td) / "s.json"
        env = {**os.environ, "PYTHONNOUSERSITE": "1"}
        r = subprocess.run([py, "-I", str(Path(__file__).resolve()), "--worker", str(pdf), str(out)],
                           capture_output=True, text=True, env=env)
        if r.returncode != 0 or not out.exists():
            # Docling's own messages name files and models, never paper text; the last lines say what failed
            tail = "\n".join(r.stderr.strip().splitlines()[-3:])
            mark_stage(w, "structure_pdf", "failed", reason=tail[-300:])
            print(f"structure: Docling failed; continuing with text-layer heuristics\n{tail[-600:]}", file=sys.stderr)
            return 0
        res = json.loads(out.read_text())
    attach_labels(res, pdfp.get("blocks", []))
    res.update(source=str(pdf), version=pdfp.get("version"), made_at=now_iso())
    write_json(w / "parsed" / "pdf_structure.json", res)
    mark_stage(w, "structure_pdf", "done", tables=len(res["tables"]), figures=len(res["figures"]),
               formulas=len(res["formulas"]))
    print(f"structure: {len(res['tables'])} table(s), {len(res['figures'])} figure region(s), "
          f"{len(res['formulas'])} formula region(s), {len(res['headers'])} header(s) "
          f"(docling {res['tool']['version']}, OCR off)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
