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
from claim_refs import OFFSET_BASIS, norm_offset  # noqa: E402

XLINK = "{http://www.w3.org/1999/xlink}href"
MML = "{http://www.w3.org/1998/Math/MathML}"


class _Stop(Exception):
    pass


def itertext(el, skip=("xref-skip",), stop_at=None) -> str:
    """Text of an element; <xref> kept as printed; MathML flattened; footnote markers kept. With `stop_at`, the raw
    text before that descendant (not collapsed), for claim_refs.norm_offset."""
    parts = []

    def walk(e):
        if stop_at is not None and e is stop_at:
            raise _Stop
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

    try:
        walk(el)
    except _Stop:
        return "".join(parts)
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
    ("peer_review", r"^peer review$"),
    ("introduction", r"introduc|background"), ("methods", r"method|material|data collection|procedure|participant|experiment|stimul|design|analysis approach"),
    ("results", r"result|finding"), ("discussion", r"discussion"), ("conclusion", r"conclu"),
    ("limitations", r"limitation"), ("acknowledgements", r"acknowledg"),
]


def role_for(path: list[str], sec_type: str | None) -> str:
    if path and path[0] == "Peer review":
        return "peer_review"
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


CREDIT = re.compile(r"credit\.niso\.org/contributor-roles/([a-z-]+)", re.I)
DATA_META = re.compile(r"data.?availability", re.I)


def _date(d) -> str | None:
    """ISO date (or year-month, year) from a JATS <date>/<pub-date>."""
    if d is None:
        return None
    y, m, dd = (d.findtext("year") or "").strip(), (d.findtext("month") or "").strip(), (d.findtext("day") or "").strip()
    if not y.isdigit():
        return None
    if m.isdigit() and dd.isdigit():
        return f"{int(y):04d}-{int(m):02d}-{int(dd):02d}"
    if m.isdigit():
        return f"{int(y):04d}-{int(m):02d}"
    return f"{int(y):04d}"


def _text_no_ids(el) -> str:
    """Text of an element without identifiers, labels, e-mail addresses or a nested member list
    (<institution-id>, <contrib-id>, <label>, <email>, <contrib-group>): names and addresses only."""
    if el is None:
        return ""
    parts = []

    def walk(e):
        tag = e.tag if isinstance(e.tag, str) else ""
        if tag in ("institution-id", "contrib-id", "label", "email", "contrib-group"):
            if e.tail:
                parts.append(e.tail)
            return
        if e.text:
            parts.append(e.text)
        for c in e:
            walk(c)
        if e is not el and e.tail:
            parts.append(e.tail)

    walk(el)
    return re.sub(r"\s+", " ", "".join(parts)).strip()


def parse_front(art, meta, add_block) -> dict:
    """Publication entities from JATS front matter: people (authors, editors) with ORCID, CRediT
    roles, affiliations, corresponding and equal-contribution flags; affiliations; awards with
    their funders (Funder Registry ids as printed); history and publication dates; permissions;
    article type, subjects, related articles; custom-meta data availability. Each name, affiliation,
    funder and award also becomes a front_matter block so its quote can be verified.
    E-mail addresses are not kept."""
    out = {"people": [], "affiliations": [], "awards": [], "funding_statement": None, "dates": {},
           "permissions": {}, "article_type": art.get("article-type"), "subjects": [], "related_articles": [],
           "custom_meta": []}
    if meta is None:
        return out
    corresp_ids = {c.get("id") for c in meta.iter("corresp") if c.get("id")}
    for aff in meta.iter("aff"):
        t = _text_no_ids(aff)
        rid = aff.get("id")
        ids = {(i.get("institution-id-type") or "id"): (i.text or "").strip() for i in aff.iter("institution-id")}
        country = (aff.findtext(".//country") or "").strip() or None
        add_block(t, "front_matter", ["Front matter", "Affiliations"], "front_matter", {"aff_id": rid})
        out["affiliations"].append({"id": rid, "text": t, "ids": ids, "country": country})
    pos = 0
    for cg in meta.iter("contrib-group"):
        # direct children only: a consortium's own member list is a nested contrib-group, visited once by itself
        for c in cg.findall("contrib"):
            ctype = (c.get("contrib-type") or "author").lower()
            nm = c.find("name")
            given = (nm.findtext("given-names") or "").strip() if nm is not None else ""
            family = (nm.findtext("surname") or "").strip() if nm is not None else ""
            full = " ".join(x for x in (given, family) if x) or _text_no_ids(c.find("string-name")) or _text_no_ids(c.find("collab"))
            if not full:
                continue
            orcid = next(((i.text or "").strip() for i in c.iter("contrib-id")
                          if (i.get("contrib-id-type") or "").lower() == "orcid"), None)
            if orcid:
                m = re.search(r"(\d{4}-\d{4}-\d{4}-\d{3}[0-9X])", orcid)
                orcid = f"https://orcid.org/{m.group(1)}" if m else None
            roles = []
            for r in c.iter("role"):
                m = CREDIT.search(r.get("content-type") or "") or CREDIT.search(r.get("vocab-term-identifier") or "")
                if m:
                    roles.append(m.group(1).replace("-", "_").lower())
            xr = [(x.get("ref-type"), x.get("rid")) for x in c.iter("xref")]
            corresponding = c.get("corresp") == "yes" or any(t == "corresp" or (rid or "") in corresp_ids for t, rid in xr)
            equal = c.get("equal-contrib") == "yes"
            if ctype == "author":
                pos += 1
            add_block(full, "front_matter", ["Front matter", "Authors" if ctype == "author" else "Contributors"], "front_matter",
                      {"contrib_type": ctype})
            out["people"].append({"name": full, "given": given or None, "family": family or None, "type": ctype,
                                  "position": pos if ctype == "author" else None, "orcid": orcid, "credit": roles,
                                  "aff_ids": [rid for t, rid in xr if t == "aff" and rid], "corresponding": corresponding,
                                  "equal_contribution": equal})
    for fg in meta.iter("funding-group"):
        for ag in fg.iter("award-group"):
            funders = []
            for fs in ag.iter("funding-source"):
                name = _text_no_ids(fs)
                fid = next(((i.text or "").strip() for i in fs.iter("institution-id")
                            if (i.get("institution-id-type") or "").lower() in ("funder-id", "fundref", "doi")), None)
                if fid:
                    m = re.search(r"10\.13039/(\d+)", fid)
                    fid = f"https://doi.org/10.13039/{m.group(1)}" if m else None
                if name:
                    add_block(name, "front_matter", ["Front matter", "Funding"], "front_matter", {"award_group": ag.get("id")})
                    funders.append({"name": name, "funder_id": fid})
            awards = [(a.text or "").strip() for a in ag.iter("award-id") if (a.text or "").strip()]
            for aw in awards:
                add_block(aw, "front_matter", ["Front matter", "Funding"], "front_matter", {"award_group": ag.get("id")})
            recips = [_text_no_ids(r) for r in ag.iter("principal-award-recipient")]
            out["awards"].append({"id": ag.get("id"), "funders": funders, "award_ids": awards, "recipients": [r for r in recips if r]})
        fsn = fg.find("funding-statement")
        if fsn is not None:
            out["funding_statement"] = itertext(fsn)
    hist = meta.find("history")
    for d in (hist.iter("date") if hist is not None else []):
        if d.get("date-type") in ("received", "accepted", "rev-recd", "rev-request"):
            out["dates"][d.get("date-type")] = _date(d)
    for d in meta.iter("pub-date"):
        typ = d.get("pub-type") or d.get("date-type") or ""
        if typ in ("epub", "ppub", "pub", "epub-ppub") and _date(d) and "published" not in out["dates"]:
            out["dates"]["published"] = _date(d)
    perm = meta.find("permissions")
    if perm is not None:
        cs = (perm.findtext("copyright-statement") or "").strip()
        out["permissions"] = {"statement": cs or None, "holder": (perm.findtext("copyright-holder") or "").strip() or None,
                              "year": (perm.findtext("copyright-year") or "").strip() or None}
        if cs:
            add_block(cs, "front_matter", ["Front matter", "Permissions"], "front_matter")
    for sg in meta.iter("subj-group"):
        if (sg.get("subj-group-type") or "").lower() == "heading":
            continue
        for sj in sg.findall("subject"):
            t = (sj.text or "").strip()
            if t and t not in out["subjects"]:
                out["subjects"].append(t)
    for ra in art.iter("related-article"):
        href = ra.get(XLINK) or ""
        out["related_articles"].append(f"{ra.get('related-article-type') or 'related'}|{href}".rstrip("|"))
    for cm in meta.iter("custom-meta"):
        name = (cm.findtext("meta-name") or "").strip()
        val = itertext(cm.find("meta-value")) if cm.find("meta-value") is not None else ""
        if DATA_META.search(name) and val:
            add_block(val, "declaration", ["Data Availability"], "declarations", {"declaration": "data_availability"})
            out["custom_meta"].append({"name": name, "value": val})
    return out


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
            fsn = fg.find("funding-statement")
            add_block(itertext(fsn) if fsn is not None else _text_no_ids(fg), "declaration", ["Funding"], "declarations",
                      {"declaration": "funding"})
        for an in meta.iter("author-notes"):
            for fn in an.iter("fn"):
                t = itertext(fn)
                kind = "competing_interests" if re.search(r"conflict|competing|disclos", t, re.I) else "other"
                add_block(t, "declaration", ["Author notes"], "declarations", {"declaration": kind})

    front = parse_front(art, meta, add_block)

    def walk_sec(sec, path_):
        p2 = path_ + [sec_title(sec)]
        role = role_for(p2, sec.get("sec-type"))
        for child in sec:
            tag = child.tag if isinstance(child.tag, str) else ""
            if tag == "p":
                add_block(itertext(child), "paragraph", p2, role)
                take_floats_in(child, p2, role)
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
            elif tag in ("boxed-text",):
                walk_sec(child, p2)
            elif tag == "def-list":
                for di in child.iter("def-item"):
                    add_block(itertext(di), "list_item", p2, role)
            elif tag == "fig-group":
                for f in child.iter("fig"):
                    take_fig(f, p2)
            elif tag == "table-wrap-group":
                for tw in child.iter("table-wrap"):
                    take_table(tw, p2)
            elif tag in ("title", "label", "sec-meta"):
                pass
            elif tag:
                add_block(itertext(child), "paragraph", p2, role, {"jats_element": tag})

    def take_floats_in(p, path_, role):
        """The floats a paragraph holds. Some publishers (Springer Nature, BMC) put each figure and table inside the
        <p> that first cites it; itertext leaves their text out of the paragraph, so they are taken here."""
        for e in p.iter("disp-formula", "fig", "table-wrap"):
            if e.tag == "disp-formula":
                take_formula(e, path_, role)
            elif e.tag == "fig":
                take_fig(e, path_)
            else:
                take_table(e, path_)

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
                take_floats_in(child, ["Body"], "other")
            elif tag == "fig":
                take_fig(child, ["Body"])
            elif tag == "table-wrap":
                take_table(child, ["Body"])
            elif tag == "fig-group":
                for f in child.iter("fig"):
                    take_fig(f, ["Body"])
            elif tag == "table-wrap-group":
                for tw in child.iter("table-wrap"):
                    take_table(tw, ["Body"])
            elif tag == "disp-formula":
                take_formula(child, ["Body"], "other")
            elif tag == "list":
                for li in child.iter("list-item"):
                    add_block(itertext(li), "list_item", ["Body"], "other")
            elif tag == "boxed-text":
                walk_sec(child, ["Body"])
            elif tag:
                add_block(itertext(child), "paragraph", ["Body"], "other", {"jats_element": tag})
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
            fa = next((n.findtext("surname") for n in (cit.iter("name") if cit is not None else []) if n.findtext("surname")), None)
            refs.append({"id": ref.get("id"), "label": (ref.findtext("label") or "").strip(), "raw": raw,
                         "first_author": (fa or "").strip() or None,
                         "doi": ids.get("doi"), "pmid": ids.get("pmid"), "pmcid": ids.get("pmcid"),
                         "title": itertext(cit.find("article-title")) if cit is not None and cit.find("article-title") is not None else None,
                         "year": (cit.findtext("year") if cit is not None else None)})
            add_block(raw, "reference", ["References"], "references", {"ref_label": (ref.findtext("label") or "").strip(), "ref_id": ref.get("id")})
    for sub in art.findall("sub-article"):
        st = sub.get("article-type") or "sub-article"
        sb = sub.find("body")
        for child in (sb if sb is not None else []):
            tag = child.tag if isinstance(child.tag, str) else ""
            if tag == "sec":
                walk_sec(child, ["Peer review", st])
            elif tag:
                add_block(itertext(child), "paragraph", ["Peer review", st], "peer_review")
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
            # where the xref is printed in its paragraph (on the normalized text claim_refs compares in), so a
            # citation is matched by position, not by its number
            off = norm_offset(itertext(p, stop_at=xr)) if p is not None else None
            cites.append({"rid": xr.get("rid"), "printed": (xr.text or "").strip(), "context": ctx, "offset": off})
    return {"version": version_id, "source": str(path), "title": title, "blocks": blocks, "figures": figures,
            "tables": tables, "equations": equations, "references": refs, "supplements": supps,
            "citations": cites, "offset_basis": OFFSET_BASIS, "footnotes": footnotes, "keywords": kwds, "front": front, "parsed_at": now_iso()}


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
