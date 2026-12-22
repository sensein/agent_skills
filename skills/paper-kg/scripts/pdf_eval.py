#!/usr/bin/env python3
"""Measure what the PDF route recovers, paper by paper: figures, captions, tables, references, headings,
equations, and damaged text (cid glyph ids, numbers split by font changes).

Runs only the deterministic ingest stages (parse_pdf, structure when Docling is available, segment, components) in a temporary work dir, so it
needs no network and no model. Where the publisher's JATS is given, the JATS route is the reference: the
share of its sentences, captions and table cells that the PDF route reproduces is reported. Without JATS,
an expected-counts file can name what the paper holds (figures, tables, references, equations).

    python scripts/pdf_eval.py PAPER.pdf [--jats PAPER.xml] [--expect expected.json] [--keep DIR] [--json OUT]
    python scripts/pdf_eval.py --dir EVAL_DIR      # every EVAL_DIR/<name>/ holding *.pdf (+ optional *.xml, expected.json)

The report is counts only; no paper text is printed. Agreement with JATS measures the PDF route against
another rendering of the same paper, not against truth.
"""
from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from pkglib import normalize_loose, read_json  # noqa: E402

CID = re.compile(r"\(cid:\d+\)")
SPLIT_NUM = re.compile(r"(?<![\w.])\d+ [.,] \d+")  # "8 . 2", "0 . 30": a decimal split by a font change
SENT = re.compile(r"(?<=[.!?])\s+(?=[A-Z(])")


def run_stage(script: str, w: Path) -> None:
    r = subprocess.run([sys.executable, str(HERE / script), str(w)], capture_output=True, text=True)
    if r.returncode != 0:
        raise SystemExit(f"{script} failed on {w}: {r.stderr[-800:]}")


def ingest(pdf: Path, w: Path) -> None:
    (w / "source").mkdir(parents=True)
    shutil.copy(pdf, w / "source" / "user_supplied.pdf")
    (w / "source" / "metadata.json").write_text("{}")
    (w / "privacy.json").write_text(json.dumps({"privacy": "public", "source": "pdf_eval"}))
    for s in ("parse_pdf.py", "structure_pdf.py", "refs_pdf.py", "segment.py", "extract_components.py"):
        run_stage(s, w)


def sentences(text: str) -> list[str]:
    return [s for s in SENT.split(text) if len(s.split()) >= 6]


def measure(w: Path, jats_path: Path | None, expect: dict) -> dict:
    pdfp = read_json(w / "parsed" / "pdf_blocks.json", {})
    comp = read_json(w / "extractions" / "02_components.json", {})
    blocks = pdfp.get("blocks", [])
    kinds: dict[str, int] = {}
    for b in blocks:
        kinds[b["kind"]] = kinds.get(b["kind"], 0) + 1
    text = " ".join(b["text"] for b in blocks)
    figs, tabs = comp.get("figures", []), comp.get("tables", [])
    pages = sorted((w / "parsed" / "pages").glob("*.png")) if (w / "parsed" / "pages").exists() else []
    m = {
        "pages": pdfp.get("n_pages"), "rendered_pages": len(pages), "blocks": kinds,
        "figures": len(figs), "figure_ids": sorted(f["id"] for f in figs),
        "figures_with_image": sum(1 for f in figs if f.get("image_path") and (w / f["image_path"]).exists()),
        "tables": len(tabs), "tables_with_cells": sum(1 for t in tabs if t.get("cells")),
        "table_cells": sum(len(t.get("cells") or []) for t in tabs),
        "references": len(comp.get("references", [])), "sections": len(comp.get("sections", [])),
        "equations": len(comp.get("equations", [])),
        "cid_tokens": len(CID.findall(text)), "split_numbers": len(SPLIT_NUM.findall(text)),
    }
    if expect:
        m["expected"] = expect
        m["recovered_vs_expected"] = {k: f"{m.get(k, 0)}/{v}" for k, v in expect.items() if isinstance(v, int)}
    if jats_path:
        import parse_jats
        j = parse_jats.parse(jats_path)
        loose_pdf = normalize_loose(text)
        body = [b for b in j.get("blocks", []) if b.get("kind") in ("paragraph", "p", None) and b.get("text")]
        sents = [s for b in body for s in sentences(b["text"])]
        found = sum(1 for s in sents if normalize_loose(s) in loose_pdf)
        caps = [f.get("caption") for f in j.get("figures", []) + j.get("tables", []) if f.get("caption")]
        cap_blocks = [normalize_loose(b["text"]) for b in blocks if b["kind"] == "caption"]
        whole = sum(1 for c in caps if any(normalize_loose(c) in cb for cb in cap_blocks))
        cells = [c["text"] for t in j.get("tables", []) for c in t.get("cells", []) if c.get("text", "").strip()]
        pdf_cells = {normalize_loose(c.get("raw_text", "")) for t in tabs for c in t.get("cells") or []}
        m["vs_jats"] = {
            "jats_figures": len(j.get("figures", [])), "jats_tables": len(j.get("tables", [])),
            "jats_references": len(j.get("references", [])),
            "sentences_in_pdf_text": f"{found}/{len(sents)}",
            "captions_whole_in_a_pdf_caption_block": f"{whole}/{len(caps)}",
            "table_cells_in_pdf_tables": f"{sum(1 for c in cells if normalize_loose(c) in pdf_cells)}/{len(cells)}",
        }
    return m


def evaluate(pdf: Path, jats: Path | None, expect: dict, keep: Path | None) -> dict:
    tmp = Path(tempfile.mkdtemp(prefix="pdf-eval-"))
    try:
        w = tmp / "W"
        ingest(pdf, w)
        res = measure(w, jats, expect)
        if keep:
            dest = keep / pdf.parent.name
            shutil.rmtree(dest, ignore_errors=True)
            shutil.copytree(w, dest)
        return res
    finally:
        shutil.rmtree(tmp, ignore_errors=True)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("pdf", type=Path, nargs="?")
    ap.add_argument("--jats", type=Path)
    ap.add_argument("--expect", type=Path)
    ap.add_argument("--dir", type=Path)
    ap.add_argument("--keep", type=Path, help="copy each work dir here for inspection")
    ap.add_argument("--json", type=Path)
    a = ap.parse_args()
    jobs = []
    if a.dir:
        for d in sorted(p for p in a.dir.iterdir() if p.is_dir()):
            pdfs = sorted(d.glob("*.pdf"))
            if pdfs:
                xml = sorted(d.glob("*.xml"))
                jobs.append((d.name, pdfs[0], xml[0] if xml else None, read_json(d / "expected.json", {}) or {}))
    elif a.pdf:
        jobs.append((a.pdf.stem, a.pdf, a.jats, read_json(a.expect, {}) if a.expect else {}))
    else:
        ap.error("give a PDF or --dir")
    out = {name: evaluate(pdf, jats, exp, a.keep) for name, pdf, jats, exp in jobs}
    txt = json.dumps(out, indent=1)
    if a.json:
        a.json.write_text(txt)
    print(txt)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
