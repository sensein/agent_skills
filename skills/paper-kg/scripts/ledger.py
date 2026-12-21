#!/usr/bin/env python3
"""Coverage ledger: every unit of the paper, and whether it gave rise to something in the knowledge graph.

Code enumerates the units (references/plan.md section 3.1): each sentence of every text block (body, abstract,
captions, declarations, front matter, headings), each table and table cell, each figure and each panel its caption
names, each reference, each supplement, and PDF page furniture. Each unit then gets one disposition:

- extracted: a record's evidence points into the unit. `via` says which kind of record: `record` (the
  experimental flow: design, methods, results, claims...), `entity` (an entity mention), `finding` (an audit
  finding) or `component` (document structure: sections, figures, tables, references, people, statements...).
  A unit that only a component cites is counted apart (extracted_component_only): it is in the graph as structure,
  but no flow record, entity or finding uses it.
- nothing_to_extract: examined and found to hold nothing to record, with the reason and who decided (a model's
  label from llm/introspect.json, or a named code rule such as page furniture).
- deferred: cannot be read here (a figure image that is not available, a supplement not retrieved), with the reason.
- uncovered: nothing cites it and nothing has examined it. When a model judged it to hold information, it stays
  uncovered with flag `missed` and the model's reason: an extraction gap, not a negative.

"Exhaustive" means 0 units left uncovered without a reason; it does not mean every unit yields records.

Writes checks/coverage_ledger.json (every unit, with ids and spans but no paper text: sections are named by their
role, and a model's free-text reason stays in the owner-only llm/introspect.json; the ledger keeps its category) and
the counts by unit kind and by section role to state.json. The console shows counts only, in every mode. Deterministic; no model.

    python scripts/ledger.py WORK      # after verify (and audit, entities, introspect when they ran)
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from coverage import sentences  # noqa: E402
from pkglib import mark_stage, normalize_text, now_iso, read_json, write_json  # noqa: E402

DISPOSITIONS = ("extracted", "nothing_to_extract", "deferred", "uncovered")
COMPONENT_LISTS = {"publication", "sections", "figures", "tables", "equations", "references", "statements", "people",
                   "organizations", "grants", "keywords", "document_versions", "extraction_runs", "agents"}
NON_RECORD_LISTS = {"extraction_runs", "agents", "document_versions"}
HEADING_KINDS = {"heading", "title"}
FURNITURE_KINDS = {"small"}
CONTAINER_KINDS = {"table", "supplement"}  # their disposition follows their cells or blocks
# panel letters in a caption: "(A)", "(A.)", "(A-C)", "(A, B)", and "A." / "A," / "A:" at a sentence start
PANEL_PAREN = re.compile(r"\(([A-Ha-h](?:\s*[\u2013\u2014,\-]\s*[A-Ha-h])*)\.?\)")
PANEL_BARE = re.compile(r"(?:^|(?<=[.;:]\s)|(?<=[.;:]))\s*([a-h])\)\s+(?=\S)")  # "a) ... b) ..." (lower case)
PANEL_LEAD = re.compile(r"(?:^|(?<=[.;:]\s)|(?<=[.;:]))\s*([A-H])[.,:]\s+(?=[A-Z(\[])")
SUPP_READ = {"parsed", "image"}  # parse_supplements.py statuses with content
LEDGER_FILE = "coverage_ledger.json"
INTROSPECT_FILE = "introspect.json"  # in WORK/llm/ (owner-only): it holds the models' free-text reasons
# fixed reasons: the ledger holds these, never a model's own words (they can quote or paraphrase the paper)
CATEGORY_REASON = {
    "has_information": "a model judged that it states something the graph lacks",
    "restates": "repeats information held elsewhere",
    "rhetorical": "signposting, transition or framing",
    "general_background": "general background without a specific fact",
    "boilerplate": "template or legal text",
    "figure_image": "a model examined the image",
}


def unit_hash(text: str) -> str:
    """A short digest of a unit's normalized text: a stored label is dropped when the unit's text changes."""
    import hashlib
    return hashlib.sha1(normalize_text(text).encode()).hexdigest()[:12]


def choose_blocks(doc: dict) -> list[dict]:
    """The body in one version (JATS, else PDF, else all), plus every supplement's blocks."""
    blocks = [b for b in doc.get("blocks") or [] if isinstance(b, dict) and b.get("block_id")]
    supp = [b for b in blocks if str(b.get("version", "")).startswith("supp:")]
    main = [b for b in blocks if b not in supp]
    jats = [b for b in main if str(b.get("version")) == "dv:jats"]
    body = jats or [b for b in main if str(b.get("block_id", "")).startswith("pdf:")] or main
    return body + supp


def section_of(b: dict) -> str:
    """The block's section role (methods, results...), never its heading text, which can be paper text."""
    if str(b.get("version", "")).startswith("supp:"):
        return "supplement"
    return b.get("section_role") or ("references" if b.get("kind") == "reference" else "unlabelled")


def panel_letters(caption: str) -> list[str]:
    out: list[str] = []

    def add(x):
        if x not in out:
            out.append(x)
    for m in PANEL_PAREN.finditer(caption or ""):
        parts = re.split(r"\s*([\u2013\u2014,\-])\s*", m.group(1).upper())
        prev = None
        for i, p in enumerate(parts):
            if i % 2:
                continue
            sep = parts[i - 1] if i else ","
            if prev and sep in "\u2013\u2014-":
                for c in range(ord(prev) + 1, ord(p) + 1):
                    add(chr(c))
            else:
                add(p)
            prev = p
    for m in PANEL_LEAD.finditer(caption or ""):
        add(m.group(1))
    for m in PANEL_BARE.finditer(caption or ""):
        add(m.group(1).upper())
    out.sort()
    return out if (len(out) >= 2 or out == ["A"]) else []


def read_panel_labels(f: dict) -> set[str]:
    return {str(p.get("panel_label") or "").strip("() .").upper() for p in f.get("panels") or []
            if isinstance(p, dict) and str(p.get("panel_label") or "").strip("() .")}


def enumerate_units(doc: dict, kg: dict, w: Path) -> list[dict]:
    units: list[dict] = []
    tables: dict[str, dict] = {}
    supp_blocks: dict[str, list] = defaultdict(list)
    for b in choose_blocks(doc):
        kind, bid, sec = b.get("kind"), b["block_id"], section_of(b)
        base = {"block_id": bid, "section": sec, "block_kind": kind, "page": b.get("page")}
        if str(b.get("version", "")).startswith("supp:"):  # the version is the supplement's id ("supp:1")
            supp_blocks[str(b["version"])].append(bid)
            base["supplement"] = str(b["version"])
        if kind == "reference":
            units.append({"id": bid, "kind": "reference", **base})
        elif kind == "table_cell":
            label = b.get("table_label") or "?"
            units.append({"id": bid, "kind": "table_cell", "table": label, "cell": b.get("cell"), **base})
            tables.setdefault(label, {"id": f"table:{label}", "kind": "table", "table": label, "section": sec,
                                      "page": b.get("page"), "children": []})["children"].append(bid)
        elif kind in FURNITURE_KINDS:
            units.append({"id": bid, "kind": "page_furniture", **base})
        else:
            text = b.get("text") or ""
            for s, e in sentences(text):
                if text[s:e].strip():
                    units.append({"id": f"{bid}#{s}-{e}", "kind": "heading" if kind in HEADING_KINDS else "sentence",
                                  "char_start": s, "char_end": e, **base})
    units.extend(tables.values())
    for f in kg.get("figures") or []:
        if not isinstance(f, dict) or not f.get("id"):
            continue
        img = f.get("image_path")
        units.append({"id": f"figure:{f['id']}", "kind": "figure", "figure": f["id"], "page": f.get("page"),
                      "image": bool(img and (w / img).is_file())})
        # the panels the caption names, and every panel the extraction read even when the caption does not name it
        for letter in sorted(set(panel_letters(f.get("caption") or "")) | read_panel_labels(f)):
            units.append({"id": f"panel:{f['id']}:{letter}", "kind": "panel", "figure": f["id"], "panel": letter,
                          "page": f.get("page")})
    sups = (read_json(w / "parsed" / "supplements.json", {}) or {}).get("supplements") or []
    known = {s.get("id"): s for s in sups if isinstance(s, dict)}
    for s in (read_json(w / "extractions" / "01_sources.json", {}) or {}).get("supplements") or []:
        if isinstance(s, dict) and s.get("id") and s["id"] not in known:
            known[s["id"]] = {"id": s["id"], "status": "retrieved" if (s.get("local_path") or s.get("retrieved"))
                              else "not_retrieved"}
    for sid in set(supp_blocks) - set(known):
        known[sid] = {"id": sid, "status": "parsed"}
    for sid, s in known.items():
        units.append({"id": f"supplement:{sid}", "kind": "supplement", "supplement": sid,
                      "status": s.get("status") or "unknown", "children": [
                          u["id"] for u in units if u.get("supplement") == sid and "block_id" in u]})
    return units


def owned_evidence(kg: dict, entities: dict, judgment: dict):
    """(via, record id, evidence item, extraction method in force) for every evidence item anywhere inside a record:
    a Result's values carry their own evidence (figure readings, table cells) and method."""
    def walk(o, method, acc):
        if isinstance(o, dict):
            method = o.get("extraction_method") or method
            if isinstance(o.get("quote"), str) or o.get("block_id") or o.get("figure") or o.get("table"):
                acc.append((o, method))
            for k, v in o.items():
                if k not in ("cells",):  # a Table's transcribed cells are structure, counted apart
                    walk(v, method, acc)
        elif isinstance(o, list):
            for v in o:
                walk(v, method, acc)
        return acc

    sources = [("component" if k in COMPONENT_LISTS else "record", v) for k, v in kg.items()
               if k not in NON_RECORD_LISTS]
    sources += [("entity", (entities or {}).get("entity_mentions") or []),
                ("finding", (judgment or {}).get("findings") or [])]
    for via, recs in sources:
        if isinstance(recs, dict):
            recs = [recs]
        if not isinstance(recs, list):
            continue
        for r in recs:
            if not isinstance(r, dict):
                continue
            rid = r.get("id") or r.get("check_id") or "?"
            for e, method in walk(r, None, []):
                yield via, rid, e, method


def build_ledger(w: Path) -> dict:
    doc = read_json(w / "parsed" / "document.json", {}) or {}
    kg = read_json(w / "extractions" / "verified.json") or read_json(w / "extractions" / "merged.json", {}) or {}
    entities = read_json(w / "checks" / "entities.json", {}) or {}
    judgment = read_json(w / "checks" / "judgment.json", {}) or {}
    units = enumerate_units(doc, kg, w)
    uid = {u["id"]: u for u in units}
    by_block: dict[str, list[dict]] = defaultdict(list)
    for u in units:
        if u.get("block_id"):
            by_block[u["block_id"]].append(u)
    text = {b["block_id"]: b.get("text") or "" for b in choose_blocks(doc)}
    norm_block = {bid: normalize_text(t) for bid, t in text.items()}
    # cells by (table label or table id, "row,col")
    table_ids = {t.get("id"): t.get("table_label") or t.get("label") for t in kg.get("tables") or [] if isinstance(t, dict)}
    cell_of: dict[tuple, dict] = {}
    for u in units:
        if u["kind"] == "table_cell":
            cell_of[(u.get("table"), str(u.get("cell")))] = u
    for tid, label in table_ids.items():
        for (lab, cell), u in list(cell_of.items()):
            if lab == label and tid:
                cell_of[(tid, cell)] = u
    hits: dict[str, dict] = defaultdict(lambda: {"via": Counter(), "records": []})
    spans: dict[str, list] = defaultdict(list)

    def hit(unit_id, via, rid):
        if unit_id not in uid:
            return
        h = hits[unit_id]
        h["via"][via] += 1
        if rid not in h["records"] and len(h["records"]) < 20:
            h["records"].append(rid)

    def sentence_units(bid):
        return [u for u in by_block.get(bid, []) if "char_start" in u]

    norm_pos: dict[str, list] = {}

    def sentence_positions(bid):
        """Each sentence's span in the block's normalized text, found in order."""
        if bid not in norm_pos:
            out, cur, nb = [], 0, norm_block.get(bid, "")
            for u in sentence_units(bid):
                sn = normalize_text(text[bid][u["char_start"]:u["char_end"]]).strip()
                i = nb.find(sn, cur) if sn else -1
                if i >= 0:
                    out.append((u, i, i + len(sn)))
                    cur = i + len(sn)
            norm_pos[bid] = out
        return norm_pos[bid]

    def quote_sentences(q: str, bid: str) -> list:
        """The sentences a normalized quote actually lies over (by position, not by shared wording)."""
        q = q.strip()
        i = norm_block.get(bid, "").find(q) if q else -1
        if i < 0:
            return []
        return [u for u, a, z in sentence_positions(bid) if min(z, i + len(q)) > max(a, i)]

    for via, rid, e, method in owned_evidence(kg, entities, judgment):
        if e.get("table") and e.get("cell") is not None and (e["table"], str(e["cell"])) in cell_of:
            hit(cell_of[(e["table"], str(e["cell"]))]["id"], via, rid)
        # the image counts as read only for a figure reading: a caption quote, or the region a Figure record was
        # located in, has not read it
        if e.get("figure") and via != "component" and (e.get("verification") == "visual_region" or method == "figure_read"):
            hit(f"figure:{e['figure']}", via, rid)
        bid = e.get("block_id")
        q = normalize_text(e.get("quote") or "")
        if bid in by_block:
            us = by_block[bid]
            if len(us) == 1 and "char_start" not in us[0]:  # a cell, a reference, page furniture: the whole block
                hit(us[0]["id"], via, rid)
                continue
            cs, ce = e.get("char_start"), e.get("char_end")
            if cs is not None and ce is not None and e.get("verification") != "verified_normalized" and not e.get("normalization"):
                for u in sentence_units(bid):
                    lo, hi = max(int(cs), u["char_start"]), min(int(ce), u["char_end"])
                    if hi > lo and text[bid][lo:hi].strip():
                        hit(u["id"], via, rid)
                        spans[u["id"]].append((lo, hi))
                continue
            for u in quote_sentences(q, bid):
                hit(u["id"], via, rid)
            continue
        if not q:
            continue
        # evidence pointing into another version (or none): find the quote in the chosen blocks; ambiguous quotes
        # (found in more than one block) credit nothing, and a whole-block unit needs its whole text quoted
        cands = [b for b, t in norm_block.items() if q in t]
        if len(cands) != 1:
            continue
        b = cands[0]
        for u in quote_sentences(q, b):
            hit(u["id"], via, rid)
        for u in by_block.get(b, []):
            if "char_start" not in u and norm_block[b].strip().lower() == q.strip().lower():
                hit(u["id"], via, rid)
    # references parsed into Reference records (their raw text is the block's text)
    ref_text = {normalize_text(r.get("raw_text") or "")[:60]: r.get("id") for r in kg.get("references") or []
                if isinstance(r, dict) and r.get("raw_text")}
    for u in units:
        if u["kind"] == "reference":
            rid = ref_text.get(norm_block.get(u["block_id"], "")[:60])
            if rid:
                hit(u["id"], "component", rid)
    # headings are document structure when a Section record carries them
    headings = {normalize_text(s.get("heading") or "").lower() for s in kg.get("sections") or [] if isinstance(s, dict)}
    for u in units:
        if u["kind"] == "heading":
            t = normalize_text(text.get(u["block_id"], "")[u["char_start"]:u["char_end"]]).lower()
            if t and t in headings:
                hit(u["id"], "component", "sections")
    # panels read count as extracted, and so does their figure
    for f in kg.get("figures") or []:
        if isinstance(f, dict) and f.get("id"):
            got = read_panel_labels(f)
            if got:
                hit(f"figure:{f['id']}", "component", f["id"])
            for letter in got:
                hit(f"panel:{f['id']}:{letter}", "component", f["id"])
    # cells transcribed into a Table record are in the graph as structure (TableCell nodes)
    for t in kg.get("tables") or []:
        if isinstance(t, dict):
            for c in t.get("cells") or []:
                if isinstance(c, dict) and c.get("row") is not None and c.get("col") is not None:
                    u = cell_of.get((t.get("id"), f"{c['row']},{c['col']}"))
                    if u:
                        hit(u["id"], "component", t.get("id") or "table")
    # model judgments (owner-only file; only the label, the category and who decided reach the ledger)
    intro = (read_json(w / "llm" / INTROSPECT_FILE) or read_json(w / "checks" / INTROSPECT_FILE, {}) or {}).get("units") or {}
    for u in units:
        if u["kind"] in CONTAINER_KINDS:
            continue
        h = hits.get(u["id"])
        if h and h["via"]:
            vias = h["via"]
            u.update(disposition="extracted", via=sorted(vias), records=h["records"],
                     component_only=set(vias) == {"component"})
            if spans.get(u["id"]):
                cov, end_ = 0, u["char_start"]
                for a, z in sorted(spans[u["id"]]):
                    if z > end_:
                        cov += z - max(a, end_)
                        end_ = z
                u["share"] = round(cov / max(1, u["char_end"] - u["char_start"]), 2)
            continue
        j = intro.get(u["id"])
        if j and j.get("h") and u.get("block_id") and j["h"] != unit_hash(
                text.get(u["block_id"], "")[u["char_start"]:u["char_end"]] if "char_start" in u else text.get(u["block_id"], "")):
            j = None  # the unit's text changed since it was judged (a re-parse): the label no longer applies
        if u["kind"] == "figure" and not u.get("image"):
            u.update(disposition="deferred", reason="figure image not available")
        elif u["kind"] == "page_furniture":
            u.update(disposition="nothing_to_extract", reason="page furniture (running head, page number, banner)",
                     judged_by="rule:page_furniture")
        elif j:
            cat = j.get("category") if j.get("category") in CATEGORY_REASON else (
                "has_information" if j.get("label") == "has_information" else None)
            fields = {"category": cat, "reason": CATEGORY_REASON.get(cat, "examined by a model"),
                      "judged_by": j.get("model"), "p": j.get("p")}
            if j.get("label") == "nothing_to_extract":
                u.update(disposition="nothing_to_extract", **fields)
            else:
                u.update(disposition="uncovered", flag="missed", **fields)
                if u["kind"] in ("figure", "panel"):
                    u["reason"] = "a model judged that the image shows something the graph lacks"
        else:
            u.update(disposition="uncovered")
        if u["kind"] == "figure" and u["disposition"] == "uncovered" and not u.get("reason"):
            u["note"] = "caption only: the image was not read"
    # containers follow their parts: extracted when any part is; examined when every part is
    for u in units:
        if u["kind"] not in CONTAINER_KINDS:
            continue
        kids = [uid[c] for c in u.pop("children", []) if c in uid]
        own = hits.get(u["id"])
        vias = Counter()
        for k in kids:
            if k.get("disposition") == "extracted":
                vias.update(k.get("via") or [])
        if own:
            vias.update(own["via"])
        if u["kind"] == "supplement" and not vias and (u.get("status") not in SUPP_READ or not kids):
            why = {"image": "an image file: the pipeline does not read it", "retrieved": "retrieved, not parsed"}.get(
                u.get("status"), (u.get("status") or "not read").replace("_", " "))
            u.update(disposition="deferred", reason=f"supplement {why}")
        elif vias:
            u.update(disposition="extracted", via=sorted(vias), component_only=set(vias) == {"component"})
        elif any(k.get("flag") == "missed" for k in kids):
            u.update(disposition="uncovered", flag="missed", reason="a part holds something the graph lacks",
                     judged_by="rule:parts")
        elif kids and all(k["disposition"] != "uncovered" or k.get("reason") for k in kids):
            u.update(disposition="nothing_to_extract", reason="every part examined, none extracted",
                     judged_by="rule:parts")
        else:
            u.update(disposition="uncovered", note=f"{len(kids)} part(s)")
    return {"at": now_iso(), "units": units, "summary": summarize(units)}


def summarize(units: list[dict]) -> dict:
    def row(us):
        c = Counter(u["disposition"] for u in us)
        r = {d: c.get(d, 0) for d in DISPOSITIONS}
        r["units"] = len(us)
        r["extracted_component_only"] = sum(1 for u in us if u.get("component_only"))
        r["missed"] = sum(1 for u in us if u.get("flag") == "missed")
        r["unexamined"] = sum(1 for u in us if u["disposition"] == "uncovered" and not u.get("reason"))
        r["examined_pct"] = round(100 * (len(us) - r["unexamined"]) / len(us), 1) if us else None
        r["extracted_pct"] = round(100 * r["extracted"] / len(us), 1) if us else None
        return r
    kinds = sorted({u["kind"] for u in units})
    secs = sorted({u.get("section") for u in units if u["kind"] in ("sentence", "heading") and u.get("section")})
    return {"total": row(units), "by_kind": {k: row([u for u in units if u["kind"] == k]) for k in kinds},
            "by_section": {s: row([u for u in units if u["kind"] in ("sentence", "heading") and u.get("section") == s])
                           for s in secs},
            "rule": "extracted: a record's evidence points into the unit (via record, entity, finding or component); "
                    "nothing_to_extract: examined, with a reason and who decided; deferred: cannot be read here; "
                    "uncovered: neither cited nor examined (flag missed: a model judged it to hold information). "
                    "unexamined counts uncovered units without a reason; the goal is 0."}


def record_stage(w: Path, t: dict) -> None:
    mark_stage(w, "ledger", "done", units=t["units"], extracted=t["extracted"],
               component_only=t["extracted_component_only"], nothing_to_extract=t["nothing_to_extract"],
               deferred=t["deferred"], uncovered=t["uncovered"], missed=t["missed"], unexamined=t["unexamined"])


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    if read_json(w / "parsed" / "document.json") is None:
        print("ledger: needs parsed/document.json (run.py ingest first)", file=sys.stderr)
        return 2
    led = build_ledger(w)
    write_json(w / "checks" / LEDGER_FILE, led)
    t = led["summary"]["total"]
    record_stage(w, t)
    print(f"ledger: {t['units']} units; extracted {t['extracted']} ({t['extracted_component_only']} by document "
          f"structure only), nothing to extract {t['nothing_to_extract']}, deferred {t['deferred']}, uncovered "
          f"{t['uncovered']} ({t['missed']} judged to hold information, {t['unexamined']} not examined)")
    for k, r in led["summary"]["by_kind"].items():
        print(f"  {k:15s} {r['units']:5d} units: extracted {r['extracted']}, nothing {r['nothing_to_extract']}, "
              f"deferred {r['deferred']}, uncovered {r['uncovered']} (missed {r['missed']}, unexamined {r['unexamined']})")
    print(f"checks/{LEDGER_FILE} lists every unit; next: introspect the unexamined units "
          "(python scripts/local_llm.py introspect WORK)" if t["unexamined"] else f"checks/{LEDGER_FILE}: every unit examined")
    return 0


if __name__ == "__main__":
    sys.exit(main())
