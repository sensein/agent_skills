#!/usr/bin/env python3
"""S2b: parse JATS XML into located blocks, figures, tables, equations, references,
supplementary materials and declarations.

Blocks carry a section path (e.g. "3 Methods > 3.2 Preprocessing") and, after
segment.py, a page hint aligned against the PDF. Tables keep their cell grid
(row/col spans expanded) so values can be read without a text layer.

    python scripts/parse_jats.py WORK/PAPER
Writes parsed/jats.json.
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import mark_stage, normalize_text, now_iso, read_json, write_json  # noqa: E402

XLINK = "{http://www.w3.org/1999/xlink}href"
MML = "{http://www.w3.org/1998/Math/MathML}"


def itertext(el, skip=("xref-skip",)) -> str:
    """Text of an element; <xref> kept as printed; MathML flattened; footnote markers kept."""
    parts = []

    def walk(e):
        tag = e.tag if isinstance(e.tag, str) else ""
        if tag in ("table-wrap", "fig", "disp-formula", "supplementary-material") and e is not el:
            parts.append(" ")
            if e.tail:
                parts.append(e.tail)
            return
        if tag.startswith(MML) and tag == MML + "math":
            parts.append(mathml_text(e))
            if e.tail:
                parts.append(e.tail)
            return
        if e.text:
            parts.append(e.text)
        for c in e:
            walk(c)
        if e.tail and e is not el:
            parts.append(e.tail)

    walk(el)
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def mathml_text(m) -> str:
    alt = m.get("alttext")
    if alt:
        return alt
    return re.sub(r"\s+", " ", "".join(m.itertext())).strip()


def sec_title(sec) -> str:
    lab = (sec.findtext("label") or "").strip()
    t = sec.find("title")
    title = itertext(t) if t is not None else ""
    return (lab + " " + title).strip() or "untitled"


ROLE_PATTERNS = [
    ("introduction", r"introduc|background"), ("methods", r"method|material|data collection|procedure|participant|experiment|stimul|design|analysis approach"),
    ("results", r"result|finding"), ("discussion", r"discussion"), ("conclusion", r"conclu"),
    ("limitations", r"limitation"), ("acknowledgements", r"acknowledg"),
]


def role_for(path: list[str], sec_type: str | None) -> str:
    st = (sec_type or "").lower()
    for role in ("methods", "results", "discussion", "conclusion", "introduction"):
        if role[:5] in st:
            return role
    for p in path:
        for role, pat in ROLE_PATTERNS:
            if re.search(pat, p, re.I):
                return role
    return "other"


def table_grid(tw) -> dict:
    rows = []
    for part in ("thead", "tbody", "tfoot"):
        for sect in tw.iter(part):
            for tr in sect.iter("tr"):
                rows.append((part, tr))
    if not rows:
        rows = [("tbody", tr) for tr in tw.iter("tr")]
    grid: dict[tuple[int, int], dict] = {}
    for r, (part, tr) in enumerate(rows):
        c = 0
        for cell in tr:
            if not isinstance(cell.tag, str) or cell.tag not in ("td", "th"):
                continue
            while (r, c) in grid:
                c += 1
            rs, cs = int(cell.get("rowspan", 1) or 1), int(cell.get("colspan", 1) or 1)
            text = itertext(cell)
            for dr in range(rs):
                for dc in range(cs):
                    grid[(r + dr, c + dc)] = {"text": text, "is_header": part == "thead" or cell.tag == "th",
                                              "span_origin": [r, c]}
            c += cs
    n_rows = max((k[0] for k in grid), default=-1) + 1
    n_cols = max((k[1] for k in grid), default=-1) + 1
    cells = [{"row": r, "col": c, **grid[(r, c)]} for r in range(n_rows) for c in range(n_cols) if (r, c) in grid]
    return {"n_rows": n_rows, "n_cols": n_cols, "cells": cells}


def parse(path: Path, version_id: str = "dv:jats") -> dict:
    from lxml import etree

    tree = etree.parse(str(path))
    root = tree.getroot()
    art = root if root.tag == "article" else root.find(".//article")
    blocks, figures, tables, equations, refs, supps, decls, footnotes = [], [], [], [], [], [], [], []
    bid = [0]

    def add_block(text, kind, path_, role, extra=None):
        if not text:
            return
        bid[0] += 1
        b = {"block_id": f"jats:b{bid[0]}", "version": version_id, "kind": kind, "section_path": " > ".join(path_),
             "section_role": role, "text": text, "text_norm": normalize_text(text)}
        if extra:
            b.update(extra)
        blocks.append(b)

    meta = art.find("front/article-meta")
    title = itertext(meta.find("title-group/article-title")) if meta is not None and meta.find("title-group/article-title") is not None else ""
    add_block(title, "title", ["Title"], "title")
    for ab in (meta.iter("abstract") if meta is not None else []):
        for p in ab.iter("p"):
            add_block(itertext(p), "paragraph", ["Abstract"], "abstract")
    kwds = [itertext(k) for k in (meta.iter("kwd") if meta is not None else [])]
    if kwds:
        add_block("Keywords: " + "; ".join(kwds), "paragraph", ["Keywords"], "abstract")
    # funding / author notes in front matter
    if meta is not None:
        for fg in meta.iter("funding-group"):
            add_block(itertext(fg), "declaration", ["Funding"], "declarations", {"declaration": "funding"})
        for an in meta.iter("author-notes"):
            for fn in an.iter("fn"):
                t = itertext(fn)
                kind = "competing_interests" if re.search(r"conflict|competing|disclos", t, re.I) else "other"
                add_block(t, "declaration", ["Author notes"], "declarations", {"declaration": kind})

    def walk_sec(sec, path_):
        p2 = path_ + [sec_title(sec)]
        role = role_for(p2, sec.get("sec-type"))
        for child in sec:
            tag = child.tag if isinstance(child.tag, str) else ""
            if tag == "p":
                add_block(itertext(child), "paragraph", p2, role)
                for df in child.iter("disp-formula"):
                    take_formula(df, p2, role)
            elif tag == "sec":
                walk_sec(child, p2)
            elif tag in ("list",):
                for li in child.iter("list-item"):
                    add_block(itertext(li), "list_item", p2, role)
            elif tag == "disp-formula":
                take_formula(child, p2, role)
            elif tag == "fig":
                take_fig(child, p2)
            elif tag == "table-wrap":
                take_table(child, p2)
            elif tag == "disp-quote":
                add_block(itertext(child), "paragraph", p2, role)

    def take_formula(df, path_, role):
        lab = (df.findtext("label") or "").strip()
        tex = df.findtext(".//tex-math")
        m = df.find(f".//{MML}math")
        txt = tex or (mathml_text(m) if m is not None else itertext(df))
        equations.append({"id": df.get("id") or f"eq{len(equations) + 1}", "label": lab, "text": txt,
                          "has_tex": bool(tex), "has_mathml": m is not None, "section_path": " > ".join(path_)})
        add_block(txt, "equation", path_, role, {"equation_label": lab})

    def take_fig(fig, path_):
        lab = (fig.findtext("label") or "").strip()
        cap = fig.find("caption")
        ctext = itertext(cap) if cap is not None else ""
        g = fig.find(".//graphic")
        figures.append({"id": fig.get("id"), "label": lab, "caption": ctext, "graphic": g.get(XLINK) if g is not None else None,
                        "section_path": " > ".join(path_)})
        add_block((lab + " " + ctext).strip(), "caption", path_, "caption", {"figure_label": lab})

    def take_table(tw, path_):
        lab = (tw.findtext("label") or "").strip()
        cap = tw.find("caption")
        ctext = itertext(cap) if cap is not None else ""
        foot = " ".join(itertext(f) for f in tw.iter("table-wrap-foot"))
        g = tw.find(".//graphic")
        grid = table_grid(tw)
        tables.append({"id": tw.get("id"), "label": lab, "caption": ctext, "foot": foot,
                       "graphic": g.get(XLINK) if g is not None else None, "section_path": " > ".join(path_), **grid})
        add_block((lab + " " + ctext).strip(), "caption", path_, "caption", {"table_label": lab})
        if foot:
            add_block(foot, "table_note", path_, "caption", {"table_label": lab})
        for cell in grid["cells"]:
            if cell["span_origin"] == [cell["row"], cell["col"]] and cell["text"]:
                add_block(cell["text"], "table_cell", path_, "caption",
                          {"table_label": lab, "cell": f"{cell['row']},{cell['col']}"})

    body = art.find("body")
    if body is not None:
        for child in body:
            tag = child.tag if isinstance(child.tag, str) else ""
            if tag == "sec":
                walk_sec(child, [])
            elif tag == "p":
                add_block(itertext(child), "paragraph", ["Body"], "other")
            elif tag == "fig":
                take_fig(child, ["Body"])
            elif tag == "table-wrap":
                take_table(child, ["Body"])
    # floats-group (PMC puts figures/tables here for manuscripts)
    for fg in art.iter("floats-group"):
        for child in fg:
            if child.tag == "fig":
                take_fig(child, ["Floats"])
            elif child.tag == "table-wrap":
                take_table(child, ["Floats"])
    back = art.find("back")
    if back is not None:
        for child in back:
            tag = child.tag if isinstance(child.tag, str) else ""
            if tag == "ack":
                add_block(itertext(child), "declaration", ["Acknowledgments"], "acknowledgements", {"declaration": "acknowledgements"})
            elif tag == "sec":
                t = sec_title(child)
                d = ("data_availability" if re.search(r"data avail", t, re.I) else
                     "code_availability" if re.search(r"code avail|software avail", t, re.I) else
                     "competing_interests" if re.search(r"conflict|competing", t, re.I) else
                     "funding" if re.search(r"fund", t, re.I) else
                     "ethics_approval" if re.search(r"ethic", t, re.I) else None)
                if d:
                    add_block(itertext(child), "declaration", [t], "declarations", {"declaration": d})
                else:
                    walk_sec(child, ["Back"])
            elif tag == "app-group":
                for app in child.iter("app"):
                    walk_sec(app, ["Appendix"])
            elif tag == "fn-group":
                for fn in child.iter("fn"):
                    footnotes.append(itertext(fn))
                    add_block(itertext(fn), "footnote", ["Footnotes"], "other")
            elif tag == "notes":
                add_block(itertext(child), "declaration", ["Notes"], "declarations", {"declaration": "other"})
        for ref in back.iter("ref"):
            cit = ref.find("element-citation")
            if cit is None:
                cit = ref.find("mixed-citation")
            if cit is None:
                cit = ref.find("citation")
            raw = itertext(cit) if cit is not None else itertext(ref)
            ids = {pid.get("pub-id-type"): (pid.text or "").strip() for pid in ref.iter("pub-id")}
            refs.append({"id": ref.get("id"), "label": (ref.findtext("label") or "").strip(), "raw": raw,
                         "doi": ids.get("doi"), "pmid": ids.get("pmid"), "pmcid": ids.get("pmcid"),
                         "title": itertext(cit.find("article-title")) if cit is not None and cit.find("article-title") is not None else None,
                         "year": (cit.findtext("year") if cit is not None else None)})
            add_block(raw, "reference", ["References"], "references", {"ref_label": (ref.findtext("label") or "").strip(), "ref_id": ref.get("id")})
    for sm in art.iter("supplementary-material"):
        hrefs = [m.get(XLINK) for m in sm.iter("media") if m.get(XLINK)]
        supps.append({"id": sm.get("id"), "label": (sm.findtext("label") or "").strip(),
                      "caption": itertext(sm.find("caption")) if sm.find("caption") is not None else "", "hrefs": hrefs})
    # in-text citation contexts: xref ref-type="bibr"
    cites = []
    for xr in art.iter("xref"):
        if xr.get("ref-type") == "bibr":
            p = xr.getparent()
            while p is not None and p.tag not in ("p", "td", "caption", "li"):
                p = p.getparent()
            ctx = itertext(p) if p is not None else ""
            cites.append({"rid": xr.get("rid"), "printed": (xr.text or "").strip(), "context": ctx[:600]})
    return {"version": version_id, "source": str(path), "title": title, "blocks": blocks, "figures": figures,
            "tables": tables, "equations": equations, "references": refs, "supplements": supps,
            "citations": cites, "footnotes": footnotes, "keywords": kwds, "parsed_at": now_iso()}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    man = read_json(a.work / "source" / "manifest.json", {})
    j = [v for v in man.get("versions", []) if v["kind"] == "jats"]
    if not j:
        print("no JATS source; skipping")
        return 0
    out = parse(a.work / j[0]["path"])
    write_json(a.work / "parsed" / "jats.json", out)
    mark_stage(a.work, "parse_jats", "done", blocks=len(out["blocks"]))
    print(f"JATS: {len(out['blocks'])} blocks, {len(out['figures'])} figures, {len(out['tables'])} tables, "
          f"{len(out['equations'])} equations, {len(out['references'])} references "
          f"({sum(1 for r in out['references'] if r['doi'])} with DOI), {len(out['supplements'])} supplements, "
          f"{len(out['citations'])} in-text citations")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
