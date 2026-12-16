#!/usr/bin/env python3
"""S3: extract document components deterministically.

- Figures: caption + label from JATS (else PDF captions); the figure region on the
  PDF page (embedded image bboxes above the caption, else the vertical gap above
  the caption for vector figures) rendered to parsed/figures/<label>.png for
  vision reading, plus a full-page render.
- Tables: JATS cell grid -> CSV + TableCell records with parsed values; the PDF
  text-layer rendering of the same table is kept as a second route; the table
  region is rendered to parsed/tables/<label>.png for a third (vision) route.
- Equations, references (JATS + Crossref reference list, merged by number),
  declarations (funding, competing interests, acknowledgements, availability),
  and links/identifiers found anywhere in the text (URLs, DOIs, repositories,
  accessions, RRIDs, ethics/trial ids, grants, software with versions).

Writes the fragment extractions/02_components.json and parsed/links.json.

    python scripts/extract_components.py WORK/PAPER [--dpi 200]
"""
from __future__ import annotations

import argparse
import csv
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import mark_stage, normalize_loose, now_iso, read_json, write_json  # noqa: E402

FIG_CAP = re.compile(r"^(fig\.?|figure)\s*([A-Z]?\d+)[.:]", re.I)
TAB_CAP = re.compile(r"^(table)\s*([A-Z]?\d+|[IVX]+)\b", re.I)
URL_RE = re.compile(r"https?://[^\s<>\")\]]+", re.I)
DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"<>,;]+")
PATTERNS = {
    "github": re.compile(r"github\.com/[\w.-]+/[\w.-]+", re.I),
    "gitlab": re.compile(r"gitlab\.com/[\w.-]+/[\w.-]+", re.I),
    "zenodo": re.compile(r"(zenodo\.org/(records?|doi)/[\w./-]+|10\.5281/zenodo\.\d+)", re.I),
    "osf": re.compile(r"osf\.io/[\w]{4,}", re.I),
    "figshare": re.compile(r"figshare\.com/[\w./-]+|10\.6084/m9\.figshare\.\d+", re.I),
    "dryad": re.compile(r"10\.5061/dryad\.[\w]+", re.I),
    "huggingface": re.compile(r"huggingface\.co/[\w.-]+/[\w.-]+", re.I),
    "openneuro": re.compile(r"\bds\d{6}\b|openneuro\.org/datasets/ds\d+", re.I),
    "dandi": re.compile(r"dandiarchive\.org/dandiset/\d+|\bDANDI:\d{6}\b", re.I),
    "geo": re.compile(r"\bGSE\d{3,}\b"),
    "sra": re.compile(r"\b(SRP|SRR|PRJNA)\d{3,}\b"),
    "pdb": re.compile(r"\bPDB(?: ID)?:?\s*[0-9][A-Za-z0-9]{3}\b"),
    "nda": re.compile(r"\bNDA(R)?\b.{0,40}?(collection|study)?\s*#?\s*\d{3,}|nda\.nih\.gov[\w/.-]*", re.I),
    "dbgap": re.compile(r"\bphs\d{6}(\.v\d+)?", re.I),
    "rrid": re.compile(r"\bRRID:\s?[A-Za-z]+_[A-Za-z0-9_:-]+"),
    "clinicaltrials": re.compile(r"\bNCT\d{8}\b"),
    "prospero": re.compile(r"\bCRD\d{8,}\b"),
    "protocols_io": re.compile(r"protocols\.io/[\w./-]+|10\.17504/protocols\.io\.[\w]+", re.I),
    "irb": re.compile(r"\b(IRB|Pro|Protocol)[ #:-]*\d{5,}\b|\bPro\d{6,}\b"),
    "grant": re.compile(r"\b(R01|R21|R03|P50|U01|U19|K\d\d|T32|F31|P30|R61|R33)[A-Z]{0,2}\d{6}\b|\b1P50HD\d+|\bNSF[- ]\d{6,}|\bN000\d{2}-\d{2}-\d-\d{4}\b"),
    "software_version": re.compile(r"\b([A-Z][\w+.-]{1,30})\s+(?:version|v\.?)\s?(\d+(?:\.\d+){0,3})\b"),
    "python_package": re.compile(r"\b(scikit-learn|sklearn|pingouin|numpy|scipy|pandas|statsmodels|pytorch|torch|tensorflow|keras|opencv|dlib|R version|MATLAB|SPSS|SAS|Stata|lme4|FSL|SPM\d*|FreeSurfer|AFNI|ANTs|MNE|EEGLAB|ImageJ|Fiji|GraphPad|Prism)\b", re.I),
    "data_statement": re.compile(r"(data (are|is) available|available (up)?on (reasonable )?request|data availability|not publicly available|code (is )?available|deposited in)", re.I),
}
VALUE_PATTERNS = [
    ("n_percent", re.compile(r"^\s*(\d+)\s*\(\s*(\d+(?:\.\d+)?)\s*%?\s*\)\s*$")),
    ("mean_sd", re.compile(r"^\s*(-?\d*\.?\d+)\s*(?:±|\+/-|\+-)\s*(\d*\.?\d+)\s*$")),
    ("estimate_ci", re.compile(r"^\s*(-?\d*\.?\d+)\s*[\[(]\s*(-?\d*\.?\d+)\s*[,–-]\s*(-?\d*\.?\d+)\s*[\])]\s*$")),
    ("percent", re.compile(r"^\s*(-?\d*\.?\d+)\s*%\s*$")),
    ("p_value", re.compile(r"^\s*p?\s*([<>≤≥=])\s*(\d*\.\d+)\s*$", re.I)),
    ("number", re.compile(r"^\s*(-?\d*\.?\d+)\s*$")),
]


def parse_cell(text: str) -> list[str]:
    for kind, rx in VALUE_PATTERNS:
        m = rx.match(text or "")
        if not m:
            continue
        g = m.groups()
        if kind == "n_percent":
            return [f"count={g[0]}", f"percent={g[1]}"]
        if kind == "mean_sd":
            return [f"mean={g[0]}", f"sd={g[1]}"]
        if kind == "estimate_ci":
            return [f"estimate={g[0]}", f"ci_low={g[1]}", f"ci_high={g[2]}"]
        if kind == "percent":
            return [f"percent={g[0]}"]
        if kind == "p_value":
            return [f"p_comparator={g[0]}", f"p={g[1]}"]
        if kind == "number":
            return [f"value={g[0]}"]
    return []


def _render(pdf: Path, page: int, dpi: int, bbox: list[float] | None, out: Path) -> bool:
    """Render a page (or a PDF-point bbox of it) to PNG with pypdfium2, which pdfplumber already
    depends on: no system tools needed. Returns False, with one warning, if rendering fails."""
    try:
        import pypdfium2 as pdfium
    except ImportError:  # pragma: no cover - pdfplumber>=0.11 installs it
        _warn_render("pypdfium2 is not installed (pip install pypdfium2)")
        return False
    out.parent.mkdir(parents=True, exist_ok=True)
    try:
        doc = pdfium.PdfDocument(str(pdf))
        try:
            pg = doc[page - 1]
            img = pg.render(scale=dpi / 72.0).to_pil()
        finally:
            doc.close()
        if bbox is not None:
            s = dpi / 72.0
            W, H = img.size  # clip to the page so an over-running bbox is not padded with black
            x0, y0, x1, y1 = (min(max(int(v * s), 0), lim) for v, lim in zip(bbox, (W, H, W, H)))
            img = img.crop((x0, y0, max(x0 + 1, x1), max(y0 + 1, y1)))
        img.save(out, format="PNG")
        return out.exists()
    except Exception as e:  # a damaged page must not stop the run; the crop is recorded as missing
        _warn_render(f"page {page}: {e}")
        return False


def render_region(pdf: Path, page: int, bbox: list[float], out: Path, dpi: int) -> bool:
    return _render(pdf, page, dpi, bbox, out)


_WARNED: list[bool] = []


def _warn_render(msg: str) -> None:
    """A render failure is reported once and the crop is recorded as missing, not fatal."""
    if not _WARNED:
        _WARNED.append(True)
        print(f"warning: rendering failed ({msg}); affected figure/table crops and page renders are missing", file=sys.stderr)


def render_page(pdf: Path, page: int, out: Path, dpi: int = 110) -> None:
    if out.exists():
        return
    _render(pdf, page, dpi, None, out)


def page_images(pdf: Path) -> dict[int, list[list[float]]]:
    import logging

    import pdfplumber

    logging.getLogger("pdfminer").setLevel(logging.ERROR)
    out: dict[int, list[list[float]]] = {}
    with pdfplumber.open(str(pdf)) as doc:
        for i, p in enumerate(doc.pages, 1):
            out[i] = [[im["x0"], im["top"], im["x1"], im["bottom"]] for im in p.images]
    return out


def figure_region(cap: dict, blocks: list[dict], images: list[list[float]], page_h: float, page_w: float) -> tuple[list[float], str]:
    cx0, ctop, cx1, _ = cap["bbox"]
    # an image belongs to this caption only if it sits below any earlier caption that
    # shares its horizontal extent (two figures stacked on one page each keep their own images)
    prev_caps = [b["bbox"][3] for b in blocks if b["page"] == cap["page"] and b is not cap
                 and b["kind"] == "caption" and b["bbox"][3] <= ctop - 2
                 and min(b["bbox"][2], cx1) - max(b["bbox"][0], cx0) > 20]
    floor = max(prev_caps) if prev_caps else -1.0
    above = [im for im in images if im[3] <= ctop + 6 and im[1] >= floor - 2
             and min(im[2], cx1) - max(im[0], cx0) > 0.3 * (im[2] - im[0])]
    if above:
        # nearest images above the caption (allow a grid of panels)
        nearest_bottom = max(im[3] for im in above)
        group = [im for im in above if nearest_bottom - im[3] < 0.6 * page_h]
        x0 = min(im[0] for im in group); y0 = min(im[1] for im in group)
        x1 = max(im[2] for im in group); y1 = max(im[3] for im in group)
        return [max(0, x0 - 4), max(0, y0 - 4), min(page_w, x1 + 4), min(page_h, y1 + 4)], "embedded_image"
    # vector figure: from the last text block above the caption (overlapping horizontally) to the caption
    tops = [b["bbox"][3] for b in blocks if b["page"] == cap["page"] and b["bbox"][3] <= ctop - 2
            and b["kind"] in ("paragraph", "heading", "caption") and len(b["text"]) > 40
            and min(b["bbox"][2], cx1) - max(b["bbox"][0], cx0) > 20]
    y0 = max(tops) + 2 if tops else 30
    y0 = max(y0, floor + 2)
    return [max(0, cx0 - 4), y0, min(page_w, cx1 + 4), ctop - 1], "page_region"


def table_region(cap: dict, blocks: list[dict], page_h: float, page_w: float, body: float) -> list[float]:
    """From the caption down to the next heading, caption or body-size paragraph (table
    text and notes are set smaller than body text in almost every layout). In a two-column
    page a caption set in one column bounds the table to that column's width; a table with
    no text layer (drawn as graphics) still gets the full column width."""
    cx0, ctop, cx1, cbot = cap["bbox"]
    col = cap.get("col", "full")
    page_blocks = [b for b in blocks if b["page"] == cap["page"]]

    def same_col(b: dict) -> bool:
        return col == "full" or b.get("col") == col

    col_blocks = [b for b in page_blocks if b.get("col") == col] if col in ("left", "right") else page_blocks
    if col_blocks and col in ("left", "right"):
        ext0 = min(b["bbox"][0] for b in col_blocks)
        ext1 = max(b["bbox"][2] for b in col_blocks)
    else:
        ext0, ext1 = cx0, cx1
    below = [b for b in page_blocks if b["bbox"][1] > cbot + 12 and b is not cap and same_col(b)
             and (b["kind"] in ("heading",) or (b["kind"] == "caption" and len(b["text"]) > 20)
                  or (b["kind"] in ("paragraph", "reference") and b["size"] >= body - 0.2 and len(b["text"]) > 60)
                  or (b["size"] >= body + 0.6 and len(b["text"]) > 8))
             and min(b["bbox"][2], cx1 + 150) - max(b["bbox"][0], cx0 - 150) > 0]
    y1 = min([b["bbox"][1] for b in below], default=page_h - 30)
    inside = [b for b in page_blocks if cbot < b["bbox"][1] < y1 and same_col(b)]
    x0 = min([cx0, ext0] + [b["bbox"][0] for b in inside])
    x1 = max([cx1, ext1] + [b["bbox"][2] for b in inside])
    return [max(0, x0 - 4), ctop - 2, min(page_w, x1 + 4), y1 - 1]


def label_key(label: str) -> str:
    m = re.search(r"([A-Z]?\d+|[IVX]+)", label or "")
    kind = "table" if re.match(r"tab", label or "", re.I) else "fig"
    return f"{kind}{m.group(1) if m else label}"


def quote_of(text: str, n: int = 240) -> str:
    """A verbatim prefix of the text, cut at a word boundary."""
    if len(text) <= n:
        return text
    cut = text[:n]
    return cut[: cut.rfind(" ")] if " " in cut else cut


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--dpi", type=int, default=200)
    a = ap.parse_args()
    w = a.work
    meta = read_json(w / "source" / "metadata.json", {})
    jats = read_json(w / "parsed" / "jats.json", {})
    pdfp = read_json(w / "parsed" / "pdf_blocks.json", {})
    doc = read_json(w / "parsed" / "document.json", {})
    pdf_path = w / pdfp["source"] if pdfp and not Path(pdfp["source"]).is_absolute() else (Path(pdfp["source"]) if pdfp else None)
    pdf_version = pdfp.get("version") if pdfp else None
    blocks = pdfp.get("blocks", [])
    sizes = pdfp.get("page_sizes", [])
    imgs = page_images(pdf_path) if pdf_path and pdf_path.exists() else {}
    run = "run:components"
    frag: dict = {"extraction_runs": [{"id": run, "label": "component extraction", "stage": "components", "started_at": now_iso(),
                                       "associated_agent": ["agent:paper-kg"], "used": [v for v in ("dv:jats", pdf_version) if v and v in doc.get("versions", [])]}],
                  "sections": [], "figures": [], "tables": [], "equations": [], "references": [], "statements": []}
    jver = "dv:jats" if jats else None

    def ev(quote, page=None, section=None, version=None, figure=None, table=None, bbox=None, cell=None):
        e = {"quote": quote}
        for k, v in (("page", page), ("section_path", section), ("source_version", version), ("figure", figure),
                     ("table", table), ("bbox", ",".join(f"{x:.1f}" for x in bbox) if bbox else None), ("cell", cell)):
            if v:
                e[k] = v
        return e

    # ---------- figures
    pdf_caps = {}
    for b in blocks:
        m = FIG_CAP.match(b["text"]) if b["kind"] == "caption" else None
        mt = TAB_CAP.match(b["text"]) if b["kind"] == "caption" else None
        if m:
            pdf_caps.setdefault(f"fig{m.group(2)}", b)
        elif mt and re.match(r"^TABLE", b["text"]):
            pdf_caps.setdefault(f"table{mt.group(2)}", b)
    fig_src = jats.get("figures") or [{"label": FIG_CAP.match(b["text"]).group(0).rstrip(".:"), "caption": b["text"]}
                                      for k, b in pdf_caps.items() if k.startswith("fig")]
    for f in fig_src:
        key = label_key(f["label"])
        cap = pdf_caps.get(key)
        rec = {"id": key, "label": f["label"][:60] or key, "figure_label": f["label"], "caption": f["caption"],
               "extraction_method": "caption_stated", "evidence": []}
        if f.get("caption"):
            rec["evidence"].append(ev(quote_of(f["caption"]), version=jver or pdf_version))
        if cap and pdf_path:
            rec["page"] = cap["page"]
            pw, ph = sizes[cap["page"] - 1]
            region, how = figure_region(cap, blocks, imgs.get(cap["page"], []), ph, pw)
            out = w / "parsed" / "figures" / f"{key}.png"
            if render_region(pdf_path, cap["page"], region, out, a.dpi):
                rec["image_path"] = str(out.relative_to(w))
            rec["evidence"].append(ev(None, page=cap["page"], version=pdf_version, figure=key, bbox=region))
            rec["evidence"][-1].pop("quote", None)
            rec["notes"] = f"region located by {how}"
            render_page(pdf_path, cap["page"], w / "parsed" / "pages" / f"page-{cap['page']:02d}.png")
        frag["figures"].append(rec)

    # ---------- tables
    tab_src = jats.get("tables", [])
    for t in tab_src:
        key = label_key(t["label"])
        rec = {"id": key, "label": t["label"][:60] or key, "table_label": t["label"], "caption": t["caption"],
               "n_rows": t["n_rows"], "n_cols": t["n_cols"], "extraction_method": "caption_stated",
               "extraction_routes": ["jats"], "evidence": [ev(quote_of(t["caption"]), version=jver)] if t["caption"] else []}
        if t.get("foot"):
            rec["table_notes"] = t["foot"]
        csv_path = w / "parsed" / "tables" / f"{key}.csv"
        csv_path.parent.mkdir(parents=True, exist_ok=True)
        grid: dict[int, dict[int, str]] = {}
        for c in t["cells"]:
            grid.setdefault(c["row"], {})[c["col"]] = c["text"]
        with open(csv_path, "w", newline="") as fh:
            wr = csv.writer(fh)
            for r in range(t["n_rows"]):
                wr.writerow([grid.get(r, {}).get(c, "") for c in range(t["n_cols"])])
        rec["csv_path"] = str(csv_path.relative_to(w))
        header_rows = {c["row"] for c in t["cells"] if c["is_header"]}
        cells = []
        for c in t["cells"]:
            if c["span_origin"] != [c["row"], c["col"]] or not c["text"]:
                continue
            hp = [grid[r].get(c["col"], "") for r in sorted(header_rows) if r < c["row"] and grid.get(r, {}).get(c["col"])]
            row_head = grid.get(c["row"], {}).get(0, "")
            cell = {"id": f"{key}/cell/{c['row']},{c['col']}", "row": c["row"], "col": c["col"], "raw_text": c["text"],
                    "is_header": bool(c["is_header"]), "header_path": [h for h in dict.fromkeys(hp + ([row_head] if c["col"] else [])) if h]}
            pv = parse_cell(c["text"])
            if pv:
                cell["parsed_values"] = pv
            cells.append(cell)
        rec["cells"] = cells
        cap = pdf_caps.get(key)
        if cap and pdf_path:
            rec["page"] = cap["page"]
            pw, ph = sizes[cap["page"] - 1]
            region = table_region(cap, blocks, ph, pw, pdfp.get("body_font_size", 10.0))
            out = w / "parsed" / "tables" / f"{key}.png"
            if render_region(pdf_path, cap["page"], region, out, a.dpi):
                rec["extraction_routes"].append("pdf_image")
            rec["evidence"].append({"page": cap["page"], "source_version": pdf_version, "table": key,
                                    "bbox": ",".join(f"{x:.1f}" for x in region)})
            # second route: PDF text layer inside the region
            txt = [b["text"] for b in blocks if b["page"] == cap["page"] and b is not cap
                   and region[1] <= b["bbox"][1] <= region[3] and b["bbox"][0] >= region[0] - 2 and b["bbox"][2] <= region[2] + 2]
            if txt:
                rec["extraction_routes"].append("pdf_text")
                write_json(w / "parsed" / "tables" / f"{key}.pdf_text.json", {"page": cap["page"], "region": region, "text": txt})
        frag["tables"].append(rec)

    # ---------- sections (one per distinct JATS section path; parents are created implicitly)
    sec_ids: dict[str, str] = {}
    page_of = {b["block_id"]: b.get("page") for b in doc.get("blocks", []) if b.get("block_id")}
    for b in jats.get("blocks", []):
        path = b.get("section_path")
        if not path or path in ("Floats",):
            continue
        parts = [x.strip() for x in path.split(">")]
        for depth in range(1, len(parts) + 1):
            sub = " > ".join(parts[:depth])
            if sub in sec_ids:
                continue
            sid = f"sec:{len(sec_ids) + 1}"
            sec_ids[sub] = sid
            rec = {"id": sid, "label": parts[depth - 1][:60], "heading": parts[depth - 1],
                   "section_role": b.get("section_role") or "other", "order": len(sec_ids),
                   "source_version": jver, "generated_by": run}
            if depth > 1:
                rec["parent_section"] = sec_ids[" > ".join(parts[:depth - 1])]
            pg = page_of.get(b["block_id"])
            if pg:
                rec["page_start"] = pg
            frag["sections"].append({k: v for k, v in rec.items() if v is not None})
    write_json(w / "parsed" / "section_ids.json", sec_ids)

    # ---------- equations
    for i, e in enumerate(jats.get("equations", []), 1):
        lab = e["label"] or f"unnumbered {i}"
        frag["equations"].append({"id": f"eq{i}", "label": f"Eq. {lab}"[:60], "equation_label": e["label"] or None,
                                  "latex": e["text"] if e.get("has_tex") else None,
                                  "description": None if e.get("has_tex") else f"MathML text: {e['text']}",
                                  "extraction_method": "equation",
                                  "evidence": [ev(e["text"], section=e.get("section_path"), version=jver)]})
        frag["equations"][-1] = {k: v for k, v in frag["equations"][-1].items() if v is not None}

    # ---------- references: JATS list, enriched with Crossref's DOI-resolved reference list
    cr_refs = meta.get("crossref_references", [])
    cr_by_num = {}
    for r in cr_refs:
        k = r.get("key", "")
        m = re.search(r"(\d+)$", k)
        if m:
            cr_by_num[int(m.group(1))] = r
    contexts = {}
    for c in jats.get("citations", []):
        contexts.setdefault(c["rid"], []).append(c["context"])
    for i, r in enumerate(jats.get("references", []), 1):
        num = int(re.sub(r"\D", "", r["label"]) or i)
        cr = cr_by_num.get(num, {})
        doi = r.get("doi") or cr.get("DOI")
        rec = {"id": f"ref{num}", "label": f"[{num}]", "ref_number": str(num), "raw_text": r["raw"], "generated_by": run}
        if doi:
            rec["doi"] = doi.lower()
        if r.get("pmid"):
            rec["pmid"] = r["pmid"]
        if r.get("title"):
            rec["title"] = r["title"]
        if r.get("year") and str(r["year"]).isdigit():
            rec["year"] = int(r["year"])
        rec["resolution_status"] = "resolved" if doi else "unresolved"
        rec["resolution_source"] = ("jats" if r.get("doi") else "crossref_reference_list") if doi else "none"
        ctx = contexts.get(r.get("id"), [])
        if ctx:
            rec["citing_evidence"] = [ev(quote_of(c, 300), version=jver) for c in ctx[:5]]
        frag["references"].append(rec)

    # ---------- declarations
    for b in jats.get("blocks", []):
        if b["kind"] == "declaration":
            st = b.get("declaration", "other")
            frag["statements"].append({"id": f"stmt:{b['block_id']}", "label": st.replace("_", " ")[:60], "statement_type": st,
                                       "text": b["text"], "extraction_method": "text_stated",
                                       "evidence": [ev(quote_of(b["text"], 400), section=b["section_path"], version=jver)]})

    # ---------- links and identifiers
    links = []
    seen = set()
    for b in doc.get("blocks", []):
        if b["kind"] == "reference":
            continue
        text = b["text"]
        for m in URL_RE.finditer(text):
            k = ("url", m.group(0).rstrip(".,"))
            if len(k[1]) < 14 or "." not in k[1][8:]:
                continue
            if k not in seen:
                seen.add(k)
                links.append({"kind": "url", "value": k[1], "block_id": b["block_id"], "page": b.get("page"), "context": text[max(0, m.start() - 120): m.end() + 120]})
        for m in DOI_RE.finditer(text):
            d = m.group(0).rstrip(".,)")
            if meta.get("doi") and d.lower() == meta["doi"].lower():
                continue
            k = ("doi", d.lower())
            if k not in seen:
                seen.add(k)
                links.append({"kind": "doi", "value": d, "block_id": b["block_id"], "page": b.get("page"), "context": text[max(0, m.start() - 120): m.end() + 120]})
        for kind, rx in PATTERNS.items():
            for m in rx.finditer(text):
                val = m.group(0).strip()
                k = (kind, val.lower())
                if k in seen:
                    continue
                seen.add(k)
                links.append({"kind": kind, "value": val, "block_id": b["block_id"], "page": b.get("page"),
                              "context": text[max(0, m.start() - 160): m.end() + 160]})
    write_json(w / "parsed" / "links.json", {"links": links, "at": now_iso()})
    write_json(w / "extractions" / "02_components.json", frag)
    mark_stage(w, "components", "done", figures=len(frag["figures"]), tables=len(frag["tables"]), references=len(frag["references"]))
    res = sum(1 for r in frag["references"] if r["resolution_status"] == "resolved")
    print(f"figures={len(frag['figures'])} (images: {sum(1 for f in frag['figures'] if f.get('image_path'))}), tables={len(frag['tables'])}, "
          f"equations={len(frag['equations'])}, references={len(frag['references'])} (resolved to DOI: {res}), statements={len(frag['statements'])}")
    from collections import Counter
    print("links:", dict(Counter(l["kind"] for l in links)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
