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
  label from checks/introspect.json, or a named code rule such as page furniture).
- deferred: cannot be read here (a figure image that is not available, a supplement not retrieved), with the reason.
- uncovered: nothing cites it and nothing has examined it. When a model judged it to hold information, it stays
  uncovered with flag `missed` and the model's reason: an extraction gap, not a negative.

"Exhaustive" means 0 units left uncovered without a reason; it does not mean every unit yields records.

Writes checks/coverage_ledger.json (every unit, with ids and spans but no paper text) and the counts by unit kind
and by section to state.json. The console shows counts only, in every mode. Deterministic; no model.

    python scripts/ledger.py WORK      # after verify (and audit, entities, introspect when they ran)
"""
from __future__ import annotations

import argparse
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from coverage import _overlap_norm, sentences  # noqa: E402
from pkglib import mark_stage, normalize_text, now_iso, read_json, write_json  # noqa: E402

DISPOSITIONS = ("extracted", "nothing_to_extract", "deferred", "uncovered")
COMPONENT_LISTS = {"publication", "sections", "figures", "tables", "equations", "references", "statements", "people",
                   "organizations", "grants", "keywords", "document_versions", "extraction_runs", "agents"}
NON_RECORD_LISTS = {"extraction_runs", "agents", "document_versions"}
HEADING_KINDS = {"heading", "title"}
FURNITURE_KINDS = {"small"}
# a panel letter in a caption: "A." / "(B)" / "C)" at a word start, followed by text
PANEL = re.compile(r"(?:^|(?<=[\s.;(]))\(?([A-Ha-h])[.)](?=\s|[A-Z(])")
QUOTE_MIN_CHARS = 20  # a normalized quote must share this many characters with a sentence to cite it
LEDGER_FILE = "coverage_ledger.json"
INTROSPECT_FILE = "introspect.json"


def choose_blocks(doc: dict) -> list[dict]:
    blocks = [b for b in doc.get("blocks") or [] if isinstance(b, dict) and b.get("block_id")]
    jats = [b for b in blocks if str(b.get("version")) == "dv:jats"]
    return jats or [b for b in blocks if str(b.get("block_id", "")).startswith("pdf:")] or blocks


def top_section(b: dict) -> str:
    return (b.get("section_path") or "?").split(" > ")[0]


def enumerate_units(doc: dict, kg: dict, w: Path) -> list[dict]:
    units: list[dict] = []
    tables: dict[str, dict] = {}
    for b in choose_blocks(doc):
        kind, bid, sec = b.get("kind"), b["block_id"], top_section(b)
        base = {"block_id": bid, "section": sec, "block_kind": kind, "page": b.get("page")}
        if kind == "reference":
            units.append({"id": bid, "kind": "reference", **base})
        elif kind == "table_cell":
            label = b.get("table_label") or "?"
            units.append({"id": bid, "kind": "table_cell", "table": label, "cell": b.get("cell"), **base})
            tables.setdefault(label, {"id": f"table:{label}", "kind": "table", "table": label, "section": sec,
                                      "page": b.get("page"), "cells": []})["cells"].append(bid)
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
        seen = []
        for m in PANEL.finditer(f.get("caption") or ""):
            letter = m.group(1).upper()
            if letter not in seen:
                seen.append(letter)
        if len(seen) >= 2 or (seen and seen[0] == "A"):
            for letter in seen:
                units.append({"id": f"panel:{f['id']}:{letter}", "kind": "panel", "figure": f["id"], "panel": letter,
                              "page": f.get("page")})
    sups = (read_json(w / "parsed" / "supplements.json", {}) or {}).get("supplements") or kg.get("supplements") or []
    for i, s in enumerate(sups, 1):
        sid = (s.get("id") if isinstance(s, dict) else None) or f"supp{i}"
        units.append({"id": f"supplement:{sid}", "kind": "supplement", "supplement": sid,
                      "retrieved": bool(isinstance(s, dict) and (s.get("retrieved") or s.get("local_path")
                                                                 or s.get("path")))})
    return units


def owned_evidence(kg: dict, entities: dict, judgment: dict):
    """(via, list name, record id, evidence item) for every evidence item under every record."""
    def walk(o, acc):
        if isinstance(o, dict):
            if isinstance(o.get("quote"), str) or o.get("block_id") or o.get("figure") or o.get("table"):
                acc.append(o)
            for v in o.values():
                walk(v, acc)
        elif isinstance(o, list):
            for v in o:
                walk(v, acc)
        return acc

    sources = [("component" if k in COMPONENT_LISTS else "record", k, v) for k, v in kg.items()
               if k not in NON_RECORD_LISTS]
    sources += [("entity", "entity_mentions", (entities or {}).get("entity_mentions") or []),
                ("finding", "findings", (judgment or {}).get("findings") or [])]
    for via, name, recs in sources:
        if isinstance(recs, dict):
            recs = [recs]
        if not isinstance(recs, list):
            continue
        for r in recs:
            if not isinstance(r, dict):
                continue
            rid = r.get("id") or r.get("check_id") or name
            for e in walk(r.get("evidence") or [], []) + walk(r.get("citing_evidence") or [], []):
                yield via, name, rid, e


def build_ledger(w: Path) -> dict:
    doc = read_json(w / "parsed" / "document.json", {}) or {}
    kg = read_json(w / "extractions" / "verified.json") or read_json(w / "extractions" / "merged.json", {}) or {}
    entities = read_json(w / "checks" / "entities.json", {}) or {}
    judgment = read_json(w / "checks" / "judgment.json", {}) or {}
    units = enumerate_units(doc, kg, w)
    by_block: dict[str, list[dict]] = defaultdict(list)
    for u in units:
        if u.get("block_id"):
            by_block[u["block_id"]].append(u)
    text = {b["block_id"]: b.get("text") or "" for b in choose_blocks(doc)}
    norm_block = {bid: normalize_text(t) for bid, t in text.items()}
    cell_of = {(u.get("table"), str(u.get("cell"))): u for u in units if u["kind"] == "table_cell"}
    hits: dict[str, dict] = defaultdict(lambda: {"via": Counter(), "records": []})
    spans: dict[str, list] = defaultdict(list)

    def hit(u, via, rid):
        h = hits[u["id"]]
        h["via"][via] += 1
        if rid not in h["records"] and len(h["records"]) < 20:
            h["records"].append(rid)

    def sentence_units(bid):
        return [u for u in by_block.get(bid, []) if "char_start" in u]

    for via, _name, rid, e in owned_evidence(kg, entities, judgment):
        if e.get("table") and e.get("cell") is not None and (e["table"], str(e["cell"])) in cell_of:
            hit(cell_of[(e["table"], str(e["cell"]))], via, rid)
        # a Figure record citing its caption, or the PDF region it was located in, has not read the image
        if e.get("figure") and via != "component":
            hit({"id": f"figure:{e['figure']}"}, via, rid)
        bid = e.get("block_id")
        q = normalize_text(e.get("quote") or "")
        if bid in by_block:
            us = by_block[bid]
            if len(us) == 1 and "char_start" not in us[0]:  # a cell, a reference, page furniture: the whole block
                hit(us[0], via, rid)
                continue
            cs, ce = e.get("char_start"), e.get("char_end")
            if cs is not None and ce is not None and e.get("verification") != "verified_normalized":
                for u in sentence_units(bid):
                    lo, hi = max(int(cs), u["char_start"]), min(int(ce), u["char_end"])
                    if hi - lo >= 3:
                        hit(u, via, rid)
                        spans[u["id"]].append((lo, hi))
                continue
        if not q:
            continue
        cands = [bid] if bid in by_block else [b for b, t in norm_block.items() if q[:200] in t]
        for b in cands:
            for u in sentence_units(b):
                sn = normalize_text(text[b][u["char_start"]:u["char_end"]])
                if _overlap_norm(q, sn) >= min(QUOTE_MIN_CHARS, len(sn)):
                    hit(u, via, rid)
            for u in by_block.get(b, []):
                if u["kind"] in ("table_cell", "reference", "page_furniture"):
                    hit(u, via, rid)
    # references parsed into Reference records (their raw text is the block's text)
    ref_text = {normalize_text(r.get("raw_text") or "")[:60]: r.get("id") for r in kg.get("references") or []
                if isinstance(r, dict) and r.get("raw_text")}
    for u in units:
        if u["kind"] == "reference":
            rid = ref_text.get(norm_block.get(u["block_id"], "")[:60])
            if rid:
                hit(u, "component", rid)
    # headings are document structure when a Section record carries them
    headings = {normalize_text(s.get("heading") or "").lower() for s in kg.get("sections") or [] if isinstance(s, dict)}
    for u in units:
        if u["kind"] == "heading":
            t = normalize_text(text.get(u["block_id"], "")[u["char_start"]:u["char_end"]]).lower()
            if t and t in headings:
                hit(u, "component", "sections")
    # figures read beyond their caption (panels, plot readings) count as extracted; the caption alone does not
    for f in kg.get("figures") or []:
        if isinstance(f, dict) and f.get("id"):
            got = {str(p.get("panel_label") or "").strip("() .").upper() for p in f.get("panels") or [] if isinstance(p, dict)}
            if got:
                hit({"id": f"figure:{f['id']}"}, "component", f["id"])
            for u in units:
                if u["kind"] == "panel" and u["figure"] == f["id"] and u["panel"] in got:
                    hit(u, "component", f["id"])
    # cells transcribed into a Table record are in the graph as structure (TableCell nodes)
    for t in kg.get("tables") or []:
        if isinstance(t, dict):
            for c in t.get("cells") or []:
                if isinstance(c, dict) and c.get("row") is not None and c.get("col") is not None:
                    u = cell_of.get((t.get("table_label") or t.get("label"), f"{c['row']},{c['col']}"))
                    if u:
                        hit(u, "component", t.get("id") or "table")
    # a table is extracted when any of its cells is; a table transcribed as a component is that too
    for u in units:
        if u["kind"] == "table":
            for c in u.pop("cells"):
                for via, n in hits.get(c, {"via": {}})["via"].items():
                    hits[u["id"]]["via"][via] += n
    # model judgments for units nothing cites
    intro = (read_json(w / "checks" / INTROSPECT_FILE, {}) or {}).get("units") or {}
    deferred_ids = {d.get("about") for d in (read_json(w / "extractions" / "01_sources.json", {}) or {}).get(
        "deferred_items") or [] if isinstance(d, dict)}
    for u in units:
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
        if u["kind"] == "figure" and not u.get("image"):
            u.update(disposition="deferred", reason="figure image not available")
        elif u["kind"] == "supplement" and (not u.get("retrieved") or u["supplement"] in deferred_ids):
            u.update(disposition="deferred", reason="supplement not retrieved")
        elif u["kind"] == "page_furniture":
            u.update(disposition="nothing_to_extract", reason="page furniture (running head, page number, banner)",
                     judged_by="rule:page_furniture")
        elif u["id"] in intro:
            j = intro[u["id"]]
            if j.get("label") == "nothing_to_extract":
                u.update(disposition="nothing_to_extract", reason=j.get("reason"), judged_by=j.get("model"),
                         p=j.get("p"))
            else:
                u.update(disposition="uncovered", flag="missed", reason=j.get("reason"), judged_by=j.get("model"),
                         p=j.get("p"))
        else:
            u.update(disposition="uncovered")
        if u["kind"] == "figure" and u["disposition"] == "uncovered" and not u.get("reason"):
            u["note"] = "caption only: the image was not read"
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
    mark_stage(w, "ledger", "done", units=t["units"], extracted=t["extracted"],
               component_only=t["extracted_component_only"], nothing_to_extract=t["nothing_to_extract"],
               deferred=t["deferred"], uncovered=t["uncovered"], missed=t["missed"], unexamined=t["unexamined"])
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
