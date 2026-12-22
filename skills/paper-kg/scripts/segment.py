#!/usr/bin/env python3
"""S2c: merge parsed sources into parsed/document.json and parsed/fulltext.md.

- document.json: every block from every source version (JATS, PDF, supplements),
  each with block_id, version, page (JATS blocks get a page hint aligned to the
  PDF), section path, kind, text and normalized text. This is the corpus quote
  verification searches.
- fulltext.md: a reading copy for the extraction prompts. The structured source
  (JATS when present) is the body; each block is prefixed with its id and page,
  so every extracted record can cite where it came from. PDF-only material
  (front-matter footnotes, statements missing from JATS) is appended.

    python scripts/segment.py WORK/PAPER
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import NORMALIZATION, load_structure, mark_stage, normalize_loose, normalize_text, now_iso, read_json, write_json  # noqa: E402


def align_pages(jats_blocks: list[dict], pdf_blocks: list[dict]) -> int:
    """Give each JATS block the PDF page whose loose text contains its opening."""
    pages: dict[int, str] = {}
    for b in pdf_blocks:
        pages[b["page"]] = pages.get(b["page"], "") + normalize_loose(b["text"])
    hit = 0
    for jb in jats_blocks:
        key = normalize_loose(jb["text"])
        if len(key) < 12:
            continue
        for probe in (key[:60], key[len(key) // 2: len(key) // 2 + 40], key[-40:]):
            if len(probe) < 12:
                continue
            found = [p for p, txt in pages.items() if probe in txt]
            if len(found) == 1:
                jb["page"] = found[0]
                hit += 1
                break
    return hit


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    jats = read_json(w / "parsed" / "jats.json", {})
    pdf = read_json(w / "parsed" / "pdf_blocks.json", {})
    jb, pb = jats.get("blocks", []), pdf.get("blocks", [])
    aligned = align_pages(jb, pb) if (jb and pb) else 0
    # supplements parsed later are added as extra versions by reprocess_inbox.py
    extra = []
    for f in sorted((w / "parsed").glob("supp_*_blocks.json")):
        extra.extend(read_json(f, {}).get("blocks", []))
    # no JATS tables: the cells of the tables found in the PDF layout (structure_pdf.py) join the corpus as table_cell
    # blocks, as JATS cells do, so a value quoted from a cell is verified against that cell
    struct = load_structure(w, pdf)
    pdf_tables = [t for t in struct.get("tables", []) if t.get("label_key")] if not jats.get("tables") else []
    seen_cells: set[str] = set()
    for t in pdf_tables:
        for c in t["cells"]:
            bid = f"pdf:{t['label_key']}c{c['row']},{c['col']}"
            # only text rebuilt from the PDF's own words (structure_pdf.py) is quotable; one block per grid position
            if c.get("text", "").strip() and c.get("text_source") == "pdf_text_layer" and bid not in seen_cells:
                seen_cells.add(bid)
                extra.append({"block_id": f"pdf:{t['label_key']}c{c['row']},{c['col']}", "version": pdf.get("version"),
                              "kind": "table_cell", "page": t["page"], "bbox": c.get("bbox"), "table_label": t["label_key"],
                              "cell": f"{c['row']},{c['col']}", "text": c["text"], "text_norm": normalize_text(c["text"]),
                              **({"ocr_glyphs": c["ocr_glyphs"], "ocr_offsets": c.get("ocr_offsets", [])}
                                 if c.get("ocr_glyphs") else {})})
    doc = {"normalization": NORMALIZATION, "versions": sorted({b["version"] for b in jb + pb + extra}),
           "n_pages": pdf.get("n_pages"), "blocks": jb + pb + extra, "jats_blocks_with_page": aligned,
           "built_at": now_iso()}
    write_json(w / "parsed" / "document.json", doc)
    meta = read_json(w / "source" / "metadata.json", {})
    lines = [f"# {meta.get('title') or jats.get('title') or w.name}", "",
             f"DOI: {meta.get('doi')}  |  paper_id: {meta.get('paper_id')}  |  sources: {', '.join(doc['versions'])}", "",
             "Each block starts with [block_id | page | section]. Cite block ids and pages in evidence.", ""]
    body = jb if jb else pb
    last_sec = None
    for b in body:
        if b["kind"] in ("table_cell",):
            continue
        sec = b.get("section_path") or ""
        if sec != last_sec and sec:
            lines += ["", f"## {sec}", ""]
            last_sec = sec
        page = b.get("page")
        lines.append(f"[{b['block_id']} | p.{page if page else '?'} | {b['kind']}] {b['text']}")
        lines.append("")
    if jats.get("tables"):
        lines += ["", "## Tables (cell grids from JATS)", ""]
        for t in jats["tables"]:
            lines.append(f"### {t['label']} {t['caption']}")
            grid: dict[int, dict[int, str]] = {}
            for c in t["cells"]:
                grid.setdefault(c["row"], {})[c["col"]] = c["text"]
            for r in range(t["n_rows"]):
                lines.append("| " + " | ".join(grid.get(r, {}).get(c, "") for c in range(t["n_cols"])) + " |")
            if t.get("foot"):
                lines.append(f"Note: {t['foot']}")
            lines.append("")
    if pdf_tables:
        lines += ["", "## Tables (cell grids from the PDF layout; cell text is the PDF's own)", ""]
        for t in pdf_tables:
            lines.append(f"### {t['label_key']} (p.{t['page']}) {t.get('caption') or ''}".rstrip())
            grid = {}
            for c in t["cells"]:
                grid.setdefault(c["row"], {})[c["col"]] = c["text"]
            for r in range(t["n_rows"]):
                lines.append("| " + " | ".join(grid.get(r, {}).get(c, "") for c in range(t["n_cols"])) + " |")
            lines.append("")
    if jb and pb:
        # PDF material with no JATS counterpart (e.g., front-matter footnotes, publisher statements)
        jkey = "".join(normalize_loose(b["text"]) for b in jb)
        missing = [b for b in pb if b["kind"] in ("small", "paragraph") and len(b["text"]) > 60
                   and normalize_loose(b["text"])[:50] not in jkey]
        if missing:
            lines += ["", "## PDF-only text (not in the structured source; text layer may be imperfect)", ""]
            for b in missing:
                lines.append(f"[{b['block_id']} | p.{b['page']} | {b['kind']}] {b['text']}")
                lines.append("")
    (w / "parsed" / "fulltext.md").write_text("\n".join(lines))
    mark_stage(w, "segment", "done", blocks=len(doc["blocks"]), jats_pages_aligned=aligned)
    print(f"document.json: {len(doc['blocks'])} blocks from {doc['versions']}; JATS blocks page-aligned: {aligned}/{len(jb)}")
    print(f"fulltext.md: {len(lines)} lines")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
