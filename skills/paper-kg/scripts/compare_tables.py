#!/usr/bin/env python3
"""Compare the extraction routes of each table and report cells whose numbers differ.

Routes (any subset may exist):
  grid    parsed/tables/<t>.csv               (JATS: accepted manuscript or publisher XML; or, for a
                                               PDF-only paper, the layout grid rebuilt from PDF words)
  vision  checks/table_transcriptions.json    (model transcription of parsed/tables/<t>.png)
  pdf     parsed/tables/<t>.pdf_text.json     (text layer of the version-of-record PDF region)

Numbers are compared as row-major token sequences (difflib alignment), which is robust to
header spans and blank spacer rows. The vision transcription is the primary comparison;
the PDF text layer, where present, is used to corroborate which route matches the printed
page. Without a vision transcription, JATS is compared to the PDF text alone and any
difference is reported as a candidate. A grid rebuilt from the PDF is never compared with
that same PDF's text layer (one source, not two routes), and its evidence cites the PDF version
its table record cites, not dv:jats. Greek letters and statistic symbols that differ
between routes (e.g. rho printed, r in the XML) are reported too.

A discrepancy is information about the sources; never edit a route to make them agree.
Writes checks/table_routes.json (Finding fragment) and checks/table_routes_report.json.
"""
from __future__ import annotations

import argparse
import csv
import difflib
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import mark_stage, normalize_text, now_iso, numbers_in, read_json, say, write_json  # noqa: E402

RUN = "run:table_compare"
GREEK = re.compile(r"[Ͱ-Ͽ±×≤≥]")


def clean(s: str) -> str:
    s = (s or "").replace("−", "-").replace("–", "-").replace("¼", "=").replace("", "±")
    return re.sub(r"(?<=\d)\s+(?=%)", "", s)


def grid_tokens(rows: list[list[str]], origins: set | None = None) -> list[tuple[str, int, int]]:
    """Row-major numeric tokens. With `origins` (cell positions that start a cell), positions
    outside it are expanded-span copies and are skipped."""
    out = []
    for r, row in enumerate(rows):
        for c, cell in enumerate(row):
            if origins is not None and (r, c) not in origins:
                continue
            for tok in numbers_in(clean(cell or "")):
                out.append((tok, r, c))
    return out


def text_tokens(texts: list[str]) -> list[str]:
    return [t for s in texts for t in numbers_in(clean(s))]


def digits(tok: str) -> str:
    return tok.replace(".", "").replace("-", "").lstrip("0") or "0"


def classify(a: str, b: str) -> str:
    if digits(a) == digits(b) and a != b:
        return "decimal_point_or_leading_zero"
    try:
        fa, fb = float(a), float(b)
    except ValueError:
        return "different_value"
    if fa == fb:
        return "same_value_different_format"
    if sorted(a) == sorted(b):
        return "transposed_digits"
    return "different_value"


def compare(primary: list[tuple[str, int, int]], other: list[str]) -> list[dict]:
    """Align primary tokens (with positions) to another token list; return differences."""
    a = [t for t, _, _ in primary]
    sm = difflib.SequenceMatcher(None, a, other, autojunk=False)
    diffs = []
    for op, i1, i2, j1, j2 in sm.get_opcodes():
        if op == "equal":
            continue
        if op == "replace" and (i2 - i1) == (j2 - j1):
            for k in range(i2 - i1):
                t, r, c = primary[i1 + k]
                kind = classify(t, other[j1 + k])
                if kind == "same_value_different_format":
                    continue
                diffs.append({"op": "replace", "a": t, "b": other[j1 + k], "row": r, "col": c, "kind": kind})
        else:
            diffs.append({"op": op, "a": " ".join(a[i1:i2]), "b": " ".join(other[j1:j2]),
                          "row": primary[i1][1] if i1 < len(primary) else None,
                          "col": primary[i1][2] if i1 < len(primary) else None, "kind": "unaligned_block"})
    return diffs


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    comps = read_json(w / "extractions" / "02_components.json", {})
    vision_all = read_json(w / "checks" / "table_transcriptions.json", {}) or {}
    findings, report = [], {"generated_at": now_iso(), "tables": {}}
    n = 0
    doc = read_json(w / "parsed" / "document.json", {}) or {}
    pdf_versions = [v for v in (doc.get("versions") or []) if isinstance(v, str) and v.startswith("dv:") and v != "dv:jats"]
    pdf_version = ((read_json(w / "parsed" / "pdf_blocks.json", {}) or {}).get("version")
                   or (pdf_versions[0] if pdf_versions else "dv:user_pdf"))
    for t in comps.get("tables", []):
        tid = t["id"]
        cell_ids = {(c["row"], c["col"]): c["id"] for c in t.get("cells", [])}
        cell_text = {(c["row"], c["col"]): c.get("raw_text", "") for c in t.get("cells", [])}
        csv_p = w / "parsed" / "tables" / f"{tid}.csv"
        jrows = list(csv.reader(csv_p.open())) if csv_p.exists() else []
        pdf = read_json(w / "parsed" / "tables" / f"{tid}.pdf_text.json")
        vis = vision_all.get(tid) or vision_all.get(t.get("label", ""))
        # the grid (parsed/tables/<id>.csv) comes from the table record's first route: a JATS
        # table, or a grid rebuilt from the PDF's own words ("pdf_layout", PDF-only papers)
        routes0 = (t.get("extraction_routes") or [None])[0]
        if routes0 is None:  # older records: the first cited version tells the source
            routes0 = "jats" if next((e["source_version"] for e in t.get("evidence", [])
                                      if isinstance(e, dict) and e.get("source_version")), "dv:jats") == "dv:jats" else "pdf_layout"
        from_jats = routes0 != "pdf_layout"
        grid_version = "dv:jats" if from_jats else pdf_version
        grid_name = "JATS" if from_jats else "PDF layout grid"
        routes = [r for r, ok in (("jats" if from_jats else "pdf_layout", bool(jrows)), ("vision", bool(vis)),
                                  ("pdf", bool(pdf))) if ok]
        rep = {"routes": routes, "grid_version": grid_version, "differences": []}
        report["tables"][tid] = rep
        if not jrows or len(routes) < 2:
            rep["note"] = "fewer than two routes with a grid; nothing to compare"
            continue
        jt = grid_tokens(jrows, set(cell_ids) or None)
        pdf_toks = text_tokens(pdf["text"] if isinstance(pdf.get("text"), list) else [pdf.get("text", "")]) if pdf else []
        if vis:
            vt = [tok for tok, _, _ in grid_tokens(vis.get("rows", []))]
            diffs = compare(jt, vt)
            primary = "vision"
        elif not from_jats:
            # grid and text layer both come from the same PDF words: not two independent routes
            rep["note"] = "grid rebuilt from the PDF text layer; no independent route to compare it with"
            diffs, primary = [], "pdf"
        else:
            # the PDF text layer carries extra tokens (headers, notes, glyph debris): only JATS
            # tokens that are missing or different in the PDF are informative
            diffs = [d for d in compare(jt, pdf_toks) if d["op"] != "insert"]
            primary = "pdf"
        pdf_set = set(pdf_toks)
        for d in diffs:
            d["pdf_has_jats"] = d["a"] in pdf_set if pdf_toks else None
            d["pdf_has_other"] = d["b"] in pdf_set if pdf_toks else None
            rep["differences"].append(d)
            n += 1
            key = (d["row"], d["col"])
            cid = cell_ids.get(key)
            concerns = [tid] + ([cid] if cid else [])
            corroborated = primary == "vision" and d["pdf_has_other"] and not d["pdf_has_jats"]
            status = "confirmed" if primary == "vision" else "candidate"
            sev = "minor" if d["kind"] in ("decimal_point_or_leading_zero", "transposed_digits", "different_value") else "info"
            ev = []
            if cid:
                ev.append({"quote": cell_text[key], "table": tid, "cell": cid, "source_version": grid_version,
                           "verification": "verified_exact"})
            ev.append({"table": tid, "source_version": pdf_version, "verification": "visual_region",
                       **({"page": t["page"]} if t.get("page") else {})})
            title = f"{t.get('label', tid)}: {grid_name} '{d['a']}' vs {primary} '{d['b']}'"
            findings.append({
                "id": f"tbl:{tid}:{n}", "label": title[:60], "title": title,
                "finding_type": "transcription_discrepancy", "check_id": "table_route_comparison",
                "severity": sev, "finding_status": status, "concerns": concerns,
                "generated_by_kind": "deterministic_check", "extraction_method": "computed", "generated_by": RUN,
                "rationale": f"Row-major number sequences of the {grid_name} grid and the {primary} route differ "
                             f"({d['kind']})." + (" The PDF text layer matches the printed value." if corroborated else ""),
                "computation": {"formula": "difflib alignment of row-major numeric tokens", "script": "scripts/compare_tables.py",
                                "inputs_json": json.dumps({k: d[k] for k in ("row", "col", "op", "kind", "pdf_has_jats", "pdf_has_other")}),
                                "expected": d["b"], "observed": d["a"], "tolerance": "exact token"},
                "evidence": ev,
                "constructive_suggestion": "Use the version-of-record value when citing this cell, and note the "
                                           "discrepancy in the XML/accepted manuscript to the publisher or repository.",
            })
        # "a+b" cells in a table whose other cells print "a±b": a dropped plus-minus sign
        pm = [c for c in t.get("cells", []) if "±" in (c.get("raw_text") or "")]
        plus = [c for c in t.get("cells", []) if re.fullmatch(r"\s*\d+(?:\.\d+)?\s*\+\s*\d+(?:\.\d+)?\s*", c.get("raw_text") or "")]
        if pm and plus:
            n += 1
            rep["plus_for_plusminus"] = [c["id"] for c in plus]
            title = f"{t.get('label', tid)}: {len(plus)} cell(s) print '+' where others print '±'"
            findings.append({
                "id": f"tbl:{tid}:{n}", "label": title[:60], "title": title,
                "finding_type": "transcription_discrepancy", "check_id": "table_symbol_consistency",
                "severity": "minor", "finding_status": "candidate", "concerns": [tid] + [c["id"] for c in plus],
                "generated_by_kind": "deterministic_check", "extraction_method": "computed", "generated_by": RUN,
                "rationale": "Mean and SD cells usually share one format; 'a+b' among 'a±b' cells suggests a "
                             "dropped plus-minus sign in this route.",
                "computation": {"formula": "count of cells matching 'a+b' in a table that has 'a±b' cells",
                                "script": "scripts/compare_tables.py",
                                "inputs_json": json.dumps({"plus_cells": [c["raw_text"] for c in plus], "plusminus_cells": len(pm)}, ensure_ascii=False),
                                "expected": "a±b", "observed": ", ".join(c["raw_text"] for c in plus[:8]), "tolerance": "exact"},
                "evidence": [{"quote": c["raw_text"], "table": tid, "cell": c["id"], "source_version": grid_version,
                              "verification": "verified_exact"} for c in plus[:6]],
                "constructive_suggestion": "Read these cells from the version of record before using them.",
            })
        # symbols (Greek letters, +-, inequality signs) present in one route only
        if vis:
            jsym = set(GREEK.findall(normalize_text(" ".join(" ".join(r) for r in jrows) + " " + (t.get("table_notes") or ""))))
            vsym = set(GREEK.findall(normalize_text(" ".join(" ".join(r) for r in vis.get("rows", [])) + " " + (vis.get("notes") or ""))))
            only_v, only_j = sorted(vsym - jsym), sorted(jsym - vsym)
            if only_v or only_j:
                n += 1
                rep["symbols"] = {"vision_only": only_v, "jats_only": only_j}
                title = f"{t.get('label', tid)}: symbols differ between routes"
                findings.append({
                    "id": f"tbl:{tid}:{n}", "label": title[:60], "title": title,
                    "finding_type": "transcription_discrepancy", "check_id": "table_symbol_comparison",
                    "severity": "minor", "finding_status": "confirmed", "concerns": [tid],
                    "generated_by_kind": "deterministic_check", "extraction_method": "computed", "generated_by": RUN,
                    "rationale": "Symbols such as Greek letters change the meaning of a statistic (e.g. Spearman rho vs r).",
                    "computation": {"formula": "set difference of symbol characters", "script": "scripts/compare_tables.py",
                                    "inputs_json": json.dumps(rep["symbols"], ensure_ascii=False),
                                    "expected": "".join(only_v) or "-", "observed": "".join(only_j) or "-", "tolerance": "exact"},
                    "evidence": [{"table": tid, "source_version": "dv:user_pdf", "verification": "visual_region"}],
                })
    frag = {"extraction_runs": [{"id": RUN, "label": "table route comparison", "stage": "checks", "started_at": now_iso(),
                                 "associated_agent": ["agent:paper-kg"]}], "findings": findings}
    write_json(w / "checks" / "table_routes.json", frag)
    write_json(w / "checks" / "table_routes_report.json", report)
    mark_stage(w, "table_compare", "done", differences=n)
    for tid, rep in report["tables"].items():
        say(tid, "routes=" + ",".join(rep["routes"]), "differences=", len(rep["differences"]),
            [f"{d['a']}->{d['b']}" for d in rep["differences"]][:8], rep.get("symbols", ""),
            quiet=f"{tid} routes={','.join(rep['routes'])} differences= {len(rep['differences'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
