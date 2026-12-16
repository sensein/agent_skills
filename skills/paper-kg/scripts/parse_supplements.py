#!/usr/bin/env python3
"""Parse retrieved supplements into verifiable text blocks.

For every SupplementItem with a local_path (extractions/01_sources.json), text is extracted
by media type and appended to parsed/document.json as blocks whose `version` is the
supplement id (so evidence may cite `"source_version": "supp:1"` and verify_quotes.py checks
quotes against the supplement's own text):

  pdf          pdfplumber, one block per page paragraph       block ids supp:1:p3b2
  docx         paragraphs and table rows from word/document.xml  supp:1:b12 / supp:1:t2r4
  xlsx         shared strings + sheet rows                      supp:1:s1r7
  csv/tsv/txt  rows / paragraphs
  images       png/jpg kept as is; tif/tiff/gif/bmp/webp converted to PNG under
               parsed/supplements/ (the supplement's derived_path); recorded as
               status "image" so the figure-reading pass reads every image supplement
  media (mp4, mov, avi, wav) and archives: not parsed; recorded in
  parsed/supplements.json as not_machine_readable so the report can say so.

Idempotent: earlier supplement blocks are replaced. Also appends a "Supplement" section to
parsed/fulltext.md so the model can read and quote it.
"""
from __future__ import annotations

import argparse
import csv
import io
import re
import sys
import zipfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import mark_stage, normalize_text, now_iso, read_json, say, write_json  # noqa: E402

MEDIA = {"mp4", "mov", "avi", "mkv", "wav", "mp3", "zip", "gz", "tar"}
IMAGES = {"png", "jpg", "jpeg", "tif", "tiff", "gif", "bmp", "webp"}


def image_for_reading(w: Path, sid: str, path: Path) -> tuple[Path, list[dict]]:
    """A PNG/JPEG a vision model can read; multi-page TIFFs give one PNG per page."""
    from PIL import Image

    ext = path.suffix.lower().lstrip(".")
    if ext in ("png", "jpg", "jpeg"):
        with Image.open(path) as im:
            return path, [{"page": 1, "path": str(path.relative_to(w)), "size": list(im.size)}]
    out_dir = w / "parsed" / "supplements"
    out_dir.mkdir(parents=True, exist_ok=True)
    pages = []
    with Image.open(path) as im:
        for i in range(getattr(im, "n_frames", 1)):
            im.seek(i)
            fr = im.convert("RGB") if im.mode not in ("RGB", "L") else im.copy()
            dest = out_dir / f"{sid.replace(':', '_')}{'' if i == 0 else f'_p{i + 1}'}.png"
            fr.save(dest)
            pages.append({"page": i + 1, "path": str(dest.relative_to(w)), "size": list(fr.size)})
    return w / pages[0]["path"], pages
W_NS = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"


def blk(sid: str, bid: str, text: str, kind: str = "paragraph", page: int | None = None, section: str = "Supplement") -> dict:
    b = {"block_id": f"{sid}:{bid}", "version": sid, "kind": kind, "section_path": section, "section_role": "supplement",
         "text": text, "text_norm": normalize_text(text)}
    if page:
        b["page"] = page
    return b


def parse_docx(sid: str, path: Path) -> list[dict]:
    from lxml import etree

    out = []
    with zipfile.ZipFile(path) as z:
        root = etree.fromstring(z.read("word/document.xml"))
    body = root.find(f"{W_NS}body")
    n = t = 0
    heading = "Supplement"
    for el in body:
        if el.tag == f"{W_NS}p":
            txt = "".join(x.text or "" for x in el.iter(f"{W_NS}t")).strip()
            if not txt:
                continue
            style = el.find(f"{W_NS}pPr/{W_NS}pStyle")
            is_head = style is not None and "heading" in (style.get(f"{W_NS}val") or "").lower()
            if is_head:
                heading = f"Supplement > {txt[:80]}"
            n += 1
            out.append(blk(sid, f"b{n}", txt, "heading" if is_head else "paragraph", section=heading))
        elif el.tag == f"{W_NS}tbl":
            t += 1
            for r, row in enumerate(el.iter(f"{W_NS}tr")):
                cells = ["".join(x.text or "" for x in c.iter(f"{W_NS}t")).strip() for c in row.iter(f"{W_NS}tc")]
                if any(cells):
                    out.append(blk(sid, f"t{t}r{r}", " | ".join(cells), "table_row", section=heading))
    return out


def parse_xlsx(sid: str, path: Path) -> list[dict]:
    from lxml import etree

    ns = "{http://schemas.openxmlformats.org/spreadsheetml/2006/main}"
    out = []
    with zipfile.ZipFile(path) as z:
        shared = []
        if "xl/sharedStrings.xml" in z.namelist():
            sroot = etree.fromstring(z.read("xl/sharedStrings.xml"))
            shared = ["".join(t.text or "" for t in si.iter(f"{ns}t")) for si in sroot.iter(f"{ns}si")]
        sheets = sorted(n for n in z.namelist() if re.match(r"xl/worksheets/sheet\d+\.xml", n))
        for si, name in enumerate(sheets, 1):
            root = etree.fromstring(z.read(name))
            for r, row in enumerate(root.iter(f"{ns}row")):
                vals = []
                for c in row.iter(f"{ns}c"):
                    v = c.find(f"{ns}v")
                    txt = v.text if v is not None else "".join(t.text or "" for t in c.iter(f"{ns}t"))
                    if c.get("t") == "s" and txt is not None and txt.isdigit() and int(txt) < len(shared):
                        txt = shared[int(txt)]
                    vals.append(txt or "")
                if any(vals):
                    out.append(blk(sid, f"s{si}r{r}", " | ".join(vals), "table_row", section=f"Supplement > sheet {si}"))
    return out


def parse_pdf(sid: str, path: Path) -> list[dict]:
    import logging

    import pdfplumber

    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    out = []
    with pdfplumber.open(path) as pdf:
        for pno, page in enumerate(pdf.pages, 1):
            text = page.extract_text() or ""
            for k, para in enumerate(re.split(r"\n\s*\n|(?<=[.:])\n(?=[A-Z])", text)):
                para = re.sub(r"\s*\n\s*", " ", para).strip()
                if len(para) > 3:
                    out.append(blk(sid, f"p{pno}b{k}", para, page=pno))
    return out


def parse_text(sid: str, path: Path, ext: str) -> list[dict]:
    raw = path.read_text(errors="replace")
    if ext in ("csv", "tsv"):
        rows = csv.reader(io.StringIO(raw), delimiter="\t" if ext == "tsv" else ",")
        return [blk(sid, f"r{i}", " | ".join(r), "table_row") for i, r in enumerate(rows) if any(r)]
    return [blk(sid, f"b{i}", p.strip()) for i, p in enumerate(re.split(r"\n\s*\n", raw)) if p.strip()]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    src = read_json(w / "extractions" / "01_sources.json", {}) or {}
    doc = read_json(w / "parsed" / "document.json", {}) or {"blocks": []}
    doc["blocks"] = [b for b in doc.get("blocks", []) if not str(b.get("version", "")).startswith("supp:")]
    summary, added = [], []
    for s in src.get("supplements", []):
        lp = s.get("local_path")
        if not s.get("retrieved") or not lp or not (w / lp).exists():
            summary.append({"id": s["id"], "status": "not_retrieved"})
            continue
        path = w / lp
        ext = path.suffix.lower().lstrip(".")
        try:
            if ext in IMAGES:
                first, pages = image_for_reading(w, s["id"], path)
                if first != path:
                    s["derived_path"] = str(first.relative_to(w))
                summary.append({"id": s["id"], "status": "image", "media_type": ext, "pages": pages,
                                "note": "read by the figure pass; captions come from the paper's supplementary-material text"})
                continue
            if ext in MEDIA:
                summary.append({"id": s["id"], "status": "not_machine_readable", "media_type": ext,
                                "note": "media file; describe it only from captions or the paper's text"})
                continue
            blocks = (parse_docx(s["id"], path) if ext == "docx" else parse_xlsx(s["id"], path) if ext == "xlsx"
                      else parse_pdf(s["id"], path) if ext == "pdf" else parse_text(s["id"], path, ext)
                      if ext in ("csv", "tsv", "txt", "md") else None)
            if blocks is None:
                summary.append({"id": s["id"], "status": "not_machine_readable", "media_type": ext})
                continue
            added += blocks
            summary.append({"id": s["id"], "status": "parsed", "blocks": len(blocks), "media_type": ext})
        except Exception as ex:  # noqa: BLE001
            summary.append({"id": s["id"], "status": "parse_failed", "error": f"{type(ex).__name__}: {ex}"[:300]})
    doc["blocks"] += added
    if added:
        doc["versions"] = sorted(set(doc.get("versions", [])) | {b["version"] for b in added})
    write_json(w / "parsed" / "document.json", doc)
    write_json(w / "parsed" / "supplements.json", {"at": now_iso(), "supplements": summary})
    if any(s.get("derived_path") for s in src.get("supplements", [])):
        write_json(w / "extractions" / "01_sources.json", src)
    ft = w / "parsed" / "fulltext.md"
    if ft.exists():
        text = ft.read_text().split("\n## Supplements (parsed)\n")[0]
        if added:
            text += "\n## Supplements (parsed)\n\n" + "\n".join(f"[{b['block_id']} | {b['kind']}] {b['text']}" for b in added) + "\n"
        ft.write_text(text)
    mark_stage(w, "supplements", "done", parsed=sum(1 for x in summary if x["status"] == "parsed"),
               images=sum(1 for x in summary if x["status"] == "image"),
               not_machine_readable=sum(1 for x in summary if x["status"] == "not_machine_readable"))
    for x in summary:
        say(" ", x, quiet=f"  {x['id']}: {x['status']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
