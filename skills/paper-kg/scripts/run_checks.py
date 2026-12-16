#!/usr/bin/env python3
"""S8: deterministic consistency checks -> Finding fragment (checks/deterministic.json).

Two sources of checks, both executed by code in scripts/checks/stats_core.py:

1. Automatic checks that need no model input:
   - test statistics printed in the text ("t(24) = 2.1, p = .04", F, chi2, r, z) -> statcheck
   - "k/n (p%)" and "p% (k/n)" in the text, and n (%) table cells under an "N = x" header
     -> percent_from_counts
   - "estimate (95% CI lo-hi)" in the text, and StatisticValue records with a CI
     -> ci_contains_estimate
   - mean +/- sd table cells with a printed SD of zero -> mean_sd_plausibility
   - mixed printed precision within a numeric table column -> decimal_precision
   - cross-references (Fig./Table/Eq./Appendix/Supplementary) that point at nothing,
     floats that are never referenced, and gaps in float numbering
   - StatisticValue records linked by same_quantity_as whose printed values disagree

2. Check requests written by the model in checks/check_requests.json:

   {"requests": [{"id": "cr1", "check": "confusion_matrix_feasibility",
                  "args": {"n_pos": 31, "n_neg": 358, "accuracy_text": "78.3"},
                  "derived": {"n_neg": "389 - 31"},
                  "concerns": ["res:acc_table4", "table4/cell/3,1"],
                  "title": "Table 4 metrics vs class sizes",
                  "finding_type": "internal_inconsistency", "severity_if_failed": "major",
                  "rationale": "why this check applies",
                  "constructive_suggestion": "what the authors could report or fix"}]}

   A request is executed only if the function is on the allow-list, every concern id exists
   in the knowledge graph, and every number in `args` is located in the concerned records
   (their verified quotes, numeric slots or cells), or is produced by an arithmetic
   expression in `derived` whose own numbers are located. Rejected requests are listed in
   checks/checks_report.json with the reason; they never become findings.

Nothing here is specific to a paper or a domain.
"""
from __future__ import annotations

import argparse
import ast
import inspect
import hashlib
import json
import math
import operator
import re
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from checks import stats_core as sc  # noqa: E402
from merge import container_classes  # noqa: E402
from pkglib import mark_stage, now_iso, numbers_in, read_json, say, write_json  # noqa: E402

RUN = "run:checks"
SCRIPT = "scripts/checks/stats_core.py"

# check name -> (default finding type when failed, default severity when failed)
ALLOWED: dict[str, tuple[str, str]] = {
    "percent_from_counts": ("arithmetic_error", "minor"),
    "parts_sum_to_whole": ("arithmetic_error", "major"),
    "percents_sum": ("arithmetic_error", "minor"),
    "grim": ("arithmetic_error", "major"),
    "mean_sd_plausibility": ("statistical_concern", "minor"),
    "statcheck": ("statistical_concern", "major"),
    "effect_size_p_coherence": ("statistical_concern", "major"),
    "ci_contains_estimate": ("internal_inconsistency", "major"),
    "ci_p_coherence": ("statistical_concern", "major"),
    "confusion_matrix_feasibility": ("internal_inconsistency", "major"),
    "auc_ci_plausibility": ("statistical_concern", "minor"),
    "sampling_nyquist": ("methodological_gap", "major"),
    "duration_frames_rate": ("internal_inconsistency", "minor"),
    "differential_exclusion": ("methodological_gap", "major"),
    "group_balance_categorical": ("methodological_gap", "minor"),
    "group_balance_continuous": ("methodological_gap", "minor"),
    "multiplicity_count": ("statistical_concern", "minor"),
    "decimal_precision": ("reporting_omission", "info"),
    "log_ratio_worked_example": ("arithmetic_error", "minor"),
    "same_quantity_equal": ("internal_inconsistency", "major"),
    "crossref_target_exists": ("internal_inconsistency", "minor"),
    "float_referenced": ("reporting_omission", "info"),
    "float_numbering": ("internal_inconsistency", "minor"),
}

DEFAULT_SUGGESTION = {
    "percent_from_counts": "Recompute the percentage from the count and denominator and correct the printed value, "
                           "or state the denominator if it differs (e.g. after exclusions).",
    "statcheck": "Report the exact test statistic, degrees of freedom and p-value from the analysis output.",
    "ci_contains_estimate": "Check the estimate and interval bounds against the analysis output.",
    "crossref_target_exists": "Correct the cross-reference or add the referenced item.",
    "float_numbering": "Renumber the floats so that they are contiguous and cited in order.",
    "same_quantity_equal": "Use one value for this quantity throughout, or explain why the values differ.",
    "parts_sum_to_whole": "Reconcile subgroup counts with the total, or report the missing category.",
    "percents_sum": "Check that the categories are exhaustive and the percentages share one denominator.",
}

# names used in references/profiles/*.yaml -> what implements them
PROFILE_CHECKS = {
    "percent_sum_100": ["percents_sum"],
    "cross_mention_equality": ["same_quantity_equal (automatic, from same_quantity_as links)"],
    "dangling_crossrefs": ["crossref_target_exists (automatic)"],
    "group_balance": ["group_balance_categorical", "group_balance_continuous"],
    "n_flow": ["parts_sum_to_whole", "differential_exclusion"],
}
ALIASES = {"percent_sum_100": "percents_sum"}

BODY_ROLES = {"abstract", "introduction", "background", "methods", "results", "discussion",
              "conclusion", "limitations", "caption", "appendix", "other"}

NUM = r"[-−–]?\d+(?:\.\d+)?|[-−–]?\.\d+"
P = r"p\s*(?P<cmp><=|>=|≤|≥|<|>|=)\s*(?P<p>0?\.\d+|1(?:\.0+)?|\d(?:\.\d+)?\s*[x×]\s*10\s*[-−–]\s*\d+|\d(?:\.\d+)?e-\d+)"
SEP = r"\s*[,;]\s*"
STAT_PATTERNS = [
    ("t", re.compile(rf"\bt\s*\(\s*(?P<df1>\d+(?:\.\d+)?)\s*\)\s*=\s*(?P<stat>{NUM}){SEP}{P}", re.I)),
    ("F", re.compile(rf"\bF\s*\(\s*(?P<df1>\d+(?:\.\d+)?)\s*,\s*(?P<df2>\d+(?:\.\d+)?)\s*\)\s*=\s*(?P<stat>{NUM}){SEP}{P}")),
    ("chi2", re.compile(rf"(?:χ\s*2|χ²|chi-?square[d]?|chi2|X2)\s*\(\s*(?P<df1>\d+)(?:\s*,\s*[nN]\s*=\s*\d+)?\s*\)\s*=\s*(?P<stat>{NUM}){SEP}{P}", re.I)),
    ("r", re.compile(rf"\br\s*\(\s*(?P<df1>\d+)\s*\)\s*=\s*(?P<stat>{NUM}){SEP}{P}")),
    ("z", re.compile(rf"\b[zZ]\s*=\s*(?P<stat>{NUM}){SEP}{P}")),
]
PCT_A = re.compile(r"(?<![\d.])(?P<k>\d+)\s*(?:/|of|out of)\s*(?P<n>\d+)\s*\(\s*(?P<pct>\d+(?:\.\d+)?)\s*%\s*\)")
PCT_B = re.compile(r"(?<![\d.])(?P<pct>\d+(?:\.\d+)?)\s*%\s*\(\s*(?P<k>\d+)\s*(?:/|of|out of)\s*(?P<n>\d+)\s*\)")
CI_RE = re.compile(rf"(?P<est>{NUM})\s*[\(\[,;]\s*(?P<lvl>\d{{2}}(?:\.\d+)?)\s*%\s*(?:CI|confidence interval)\s*[:,=]?\s*"
                   rf"[\[(]?\s*(?P<lo>{NUM})\s*(?:–|—|-|to|,)\s*(?P<hi>{NUM})", re.I)
HEADER_N = re.compile(r"\b[nN]\s*=\s*(\d+)")
XREF = {
    "figure": re.compile(r"\b(?:Fig(?:ure)?s?\.?)\s*(?P<n>\d+)(?:\s*(?:–|-|and|&)\s*(?P<m>\d+))?", re.I),
    "table": re.compile(r"\bTables?\s+(?P<n>\d+|[IVX]+)\b(?:\s*(?:–|-|and|&)\s*(?P<m>\d+|[IVX]+)\b)?"),
    "equation": re.compile(r"\b(?:Eqs?\.?|Equations?)\s*\(?(?P<n>\d+)\)?"),
    "appendix": re.compile(r"\bAppendix\s+(?P<n>[A-Z])\b"),
    "supplement": re.compile(r"\bSupplementa(?:ry|l)\s+(?:Fig(?:ure)?s?\.?|Tables?|Material|Methods|Note|Video|Movie|File|Data)s?\s*S?(?P<n>\d+)?", re.I),
}
ROMAN = {"I": 1, "II": 2, "III": 3, "IV": 4, "V": 5, "VI": 6, "VII": 7, "VIII": 8, "IX": 9, "X": 10,
         "XI": 11, "XII": 12, "XIII": 13, "XIV": 14, "XV": 15}


def clean(s: str) -> str:
    return (s or "").replace("−", "-").replace("–", "-").replace("¼", "=").replace(" ", " ")


def label_num(label: str) -> int | None:
    m = re.search(r"(\d+|[IVX]+)\s*$", (label or "").strip().strip("().:[] "))
    if not m:
        return None
    tok = m.group(1)
    return int(tok) if tok.isdigit() else ROMAN.get(tok)


def fnum(s: str) -> float:
    return float(clean(str(s)).replace(" ", ""))


# --------------------------------------------------------------------------- arithmetic in `derived`
_OPS = {ast.Add: operator.add, ast.Sub: operator.sub, ast.Mult: operator.mul, ast.Div: operator.truediv}


def eval_expr(expr: str) -> tuple[float, list[float]]:
    """Evaluate + - * / over numeric literals; return value and the literals used."""
    lits: list[float] = []

    def ev(n):
        if isinstance(n, ast.Expression):
            return ev(n.body)
        if isinstance(n, ast.Constant) and isinstance(n.value, (int, float)):
            lits.append(float(n.value))
            return n.value
        if isinstance(n, ast.BinOp) and type(n.op) in _OPS:
            return _OPS[type(n.op)](ev(n.left), ev(n.right))
        if isinstance(n, ast.UnaryOp) and isinstance(n.op, ast.USub):
            return -ev(n.operand)
        if isinstance(n, ast.Call) and getattr(n.func, "id", "") == "round" and len(n.args) <= 2:
            vals = [ev(a) for a in n.args]
            return round(*vals)
        raise ValueError(f"disallowed expression element: {ast.dump(n)[:60]}")

    return ev(ast.parse(expr, mode="eval")), lits


# --------------------------------------------------------------------------- KG indexing
class KGIndex:
    def __init__(self, kg: dict, components: dict):
        self.records: dict[str, tuple[str, dict]] = {}
        cc = container_classes()
        for src in (components, kg):
            for slot, cls in cc.items():
                for rec in src.get(slot, []) or []:
                    if isinstance(rec, dict) and rec.get("id"):
                        self.records[rec["id"]] = (cls, rec)
                        self._inlined(rec)

    def _inlined(self, rec: dict) -> None:
        for v in rec.values():
            if isinstance(v, list):
                for x in v:
                    if isinstance(x, dict) and x.get("id"):
                        self.records[x["id"]] = ("inlined", x)
                        self._inlined(x)
            elif isinstance(v, dict) and v.get("id"):
                self.records[v["id"]] = ("inlined", v)

    def texts_for(self, rid: str) -> list[str]:
        """All strings from which numbers of record `rid` may be located."""
        if rid not in self.records:
            return []
        cls, rec = self.records[rid]
        out: list[str] = []

        def take(r: dict, depth: int = 0):
            for k, v in r.items():
                if k in ("id", "generated_by", "label") or k.endswith("_path"):
                    continue
                if k == "evidence":
                    for e in v or []:
                        # text printed inside a figure (visual_region / visual_transcription) is a
                        # transcription of the paper too: locatable for figure_read records
                        if e.get("verification") in ("verified_exact", "verified_normalized", "judge_confirmed") or e.get("cell") \
                                or (e.get("figure") and e.get("verification") in ("visual_region", "visual_transcription")):
                            out.append(str(e.get("quote", "")))
                    continue
                if isinstance(v, (int, float)) and not isinstance(v, bool):
                    out.append(repr(v))
                elif isinstance(v, str) and k in ("raw_text", "statement_text", "value_text", "table_notes", "caption", "quote"):
                    out.append(v)
                elif isinstance(v, list) and depth < 2:
                    for x in v:
                        if isinstance(x, dict):
                            take(x, depth + 1)
                        elif isinstance(x, str) and k in ("parsed_values",):
                            out.append(x)
                elif isinstance(v, dict) and depth < 2:
                    take(v, depth + 1)

        take(rec)
        return [clean(t) for t in out if t]


def located(value: float, texts: list[str]) -> bool:
    for t in texts:
        for s in numbers_in(t):
            try:
                x = float(s)
            except ValueError:
                continue
            dec = len(s.split(".")[1]) if "." in s else 0
            tol = 0.5 * 10 ** (-dec) + 1e-12
            for target in (value, value * 100, value / 100):
                if abs(target - x) <= tol or math.isclose(target, x, rel_tol=1e-9):
                    return True
    return False


def arg_numbers(v) -> list[float]:
    if isinstance(v, bool) or v is None:
        return []
    if isinstance(v, (int, float)):
        return [float(v)]
    if isinstance(v, str):
        out = []
        for s in numbers_in(clean(v)):
            try:
                out.append(float(s))
            except ValueError:
                pass
        return out
    if isinstance(v, (list, tuple)):
        return [x for e in v for x in arg_numbers(e)]
    if isinstance(v, dict):
        return [x for e in v.values() for x in arg_numbers(e)]
    return []


# --------------------------------------------------------------------------- finding construction
class Emitter:
    def __init__(self, emit_passes: bool):
        self.findings: list[dict] = []
        self.emit_passes = emit_passes
        self.counts: dict[str, dict[str, int]] = defaultdict(lambda: defaultdict(int))
        self.n = 0
        self.ids: set[str] = set()

    def add(self, check: str, res: dict, concerns: list[str], title: str, evidence: list[dict] | None = None,
            finding_type: str | None = None, severity: str | None = None, rationale: str = "",
            suggestion: str | None = None, source: str = "auto") -> None:
        passed = res["passed"]
        outcome = "pass" if passed is True else ("fail" if passed is False else "not_checkable")
        self.counts[check][outcome] += 1
        if passed is True and not self.emit_passes:
            return
        dft, dsev = ALLOWED.get(check, ("internal_inconsistency", "minor"))
        self.n += 1
        if passed is True:
            ftype, sev, status = "check_passed", "info", "confirmed"
        elif passed is False:
            ftype, sev, status = finding_type or dft, severity or dsev, "confirmed"
        else:
            ftype, sev, status = finding_type or dft, "info", "not_checkable"
        # stable id: the same check on the same records and inputs keeps its id across runs,
        # so review decisions, judgment findings and checklist answers can cite it
        key = json.dumps([check, sorted(set(c for c in concerns if c)), res.get("inputs", {})],
                         sort_keys=True, ensure_ascii=False, default=str)
        fid = f"chk:{check}:{hashlib.sha1(key.encode()).hexdigest()[:8]}"
        k = 2
        while fid in self.ids:
            fid = f"chk:{check}:{hashlib.sha1(key.encode()).hexdigest()[:8]}-{k}"; k += 1
        self.ids.add(fid)
        rec = {
            "id": fid,
            "label": f"{check}: {title}"[:60],
            "title": title,
            "finding_type": ftype,
            "check_id": check,
            "severity": sev,
            "finding_status": status,
            "concerns": list(dict.fromkeys(c for c in concerns if c)),
            "generated_by_kind": "deterministic_check",
            "extraction_method": "computed",
            "generated_by": RUN,
            "rationale": (rationale or res.get("note") or f"{check} recomputed from the reported values")[:1000],
            "computation": {
                "formula": res["formula"],
                "inputs_json": json.dumps(res.get("inputs", {}), ensure_ascii=False, default=str),
                "expected": str(res["expected"]),
                "observed": str(res["observed"]),
                "tolerance": str(res["tolerance"]),
                "script": f"{SCRIPT}::{check}" if hasattr(sc, check) else "scripts/run_checks.py::" + check,
            },
            "notes": f"source={source}" + (f"; {res['note']}" if res.get("note") else ""),
        }
        if evidence:
            rec["evidence"] = evidence
        suggestion = suggestion or DEFAULT_SUGGESTION.get(check)
        if suggestion and passed is False:
            rec["constructive_suggestion"] = suggestion
        if passed is False:
            rec["suggested_verification"] = f"Recompute {check} from the source values: {res['formula']}"
        self.findings.append(rec)


def text_ev(block: dict, start: int, end: int, pad: int = 0) -> dict:
    t = block["text"]
    s, e = max(0, start - pad), min(len(t), end + pad)
    ev = {"quote": t[s:e].strip(), "source_version": block.get("version"), "block_id": block["block_id"],
          "verification": "verified_exact"}
    if block.get("section_path"):
        ev["section_path"] = block["section_path"]
    if block.get("page"):
        ev["page"] = block["page"]
    return {k: v for k, v in ev.items() if v is not None}


def cell_ev(table_id: str, cell: dict, version: str | None) -> dict:
    ev = {"quote": cell["raw_text"], "table": table_id, "cell": cell["id"], "verification": "verified_exact"}
    if version:
        ev["source_version"] = version
    return ev


# --------------------------------------------------------------------------- automatic checks
def text_blocks(doc: dict) -> list[dict]:
    bl = doc.get("blocks", [])
    jats = [b for b in bl if str(b.get("block_id", "")).startswith("jats:")]
    use = jats or [b for b in bl if str(b.get("block_id", "")).startswith("pdf:")]
    return [b for b in use if (b.get("section_role") or "other") in BODY_ROLES and b.get("kind") != "reference"]


def auto_text_checks(blocks: list[dict], sec_ids: dict, em: Emitter) -> None:
    for b in blocks:
        t = clean(b["text"])
        sec = sec_ids.get(b.get("section_path") or "")
        concerns = [sec] if sec else []
        for test, rx in STAT_PATTERNS:
            for m in rx.finditer(t):
                g = m.groupdict()
                try:
                    stat = fnum(g["stat"])
                    df1 = fnum(g["df1"]) if g.get("df1") else None
                    df2 = fnum(g["df2"]) if g.get("df2") else None
                except ValueError:
                    continue
                ptxt = g["cmp"] + g["p"]
                res = sc.statcheck(test, stat, df1, df2, ptxt, stat_text=g["stat"]).to_dict()
                em.add("statcheck", res, concerns, f"{test} statistic vs reported p", [text_ev(b, m.start(), m.end())])
        for rx in (PCT_A, PCT_B):
            for m in rx.finditer(t):
                k, n = int(m["k"]), int(m["n"])
                if n == 0 or k > n * 10:
                    continue
                res = sc.percent_from_counts(k, n, m["pct"]).to_dict()
                em.add("percent_from_counts", res, concerns, f"{k}/{n} printed as {m['pct']}%", [text_ev(b, m.start(), m.end())])
        for m in CI_RE.finditer(t):
            try:
                est, lo, hi = fnum(m["est"]), fnum(m["lo"]), fnum(m["hi"])
            except ValueError:
                continue
            res = sc.ci_contains_estimate(est, lo, hi).to_dict()
            em.add("ci_contains_estimate", res, concerns, "estimate inside its printed CI", [text_ev(b, m.start(), m.end())])


def header_texts(cells: list[dict], cell: dict) -> list[str]:
    hdr = list(cell.get("header_path") or [])
    for c in cells:
        if c.get("is_header") and c.get("col") == cell.get("col"):
            hdr.append(c.get("raw_text", ""))
    return hdr


TOTAL_ROW = re.compile(r"^\s*(?:n|total|number of (?:participants|subjects|patients|samples|animals|cases)|sample size|participants)\b", re.I)


def column_denominator(cells: list[dict], cell: dict) -> int | None:
    """N for an n (%) cell: an unambiguous "N = x" in its headers, else a total row in its column."""
    n_hdr = {int(x) for h in header_texts(cells, cell) for x in HEADER_N.findall(h)}
    if len(n_hdr) == 1:
        return n_hdr.pop()
    if n_hdr:
        return None
    first = {c["row"]: c.get("raw_text", "") for c in cells if c.get("col") == 0}
    rows = {c["row"] for c in cells if TOTAL_ROW.match(c.get("raw_text", "") or "") and c.get("col", 0) <= 1}
    rows |= {r for r, t in first.items() if TOTAL_ROW.match(t or "")}
    cands = {int(c["raw_text"].strip()) for c in cells
             if c.get("row") in rows and c.get("col") == cell.get("col") and re.fullmatch(r"\s*\d+\s*", c.get("raw_text", "") or "")
             and c.get("row") < cell.get("row")}
    return cands.pop() if len(cands) == 1 else None


def route_corrections(w: Path) -> dict[str, tuple[str, str]]:
    """cell id -> (token as transcribed, token as printed) from compare_tables.py, for cells where
    the version of record (vision or PDF text) prints a different number than the JATS grid. A
    lost decimal point in one transcription is a transcription finding, not an arithmetic one."""
    out: dict[str, tuple[str, str]] = {}
    doc = read_json(w / "checks" / "table_routes.json", {}) or {}
    for f in doc.get("findings", []):
        if f.get("finding_type") != "transcription_discrepancy":
            continue
        comp = f.get("computation") or {}
        try:
            inp = json.loads(comp.get("inputs_json") or "{}")
        except ValueError:
            continue
        if inp.get("op") != "replace" or inp.get("pdf_has_jats") is True:
            continue
        for c in f.get("concerns", []):
            if "/cell/" in c:
                out[c] = (str(comp.get("observed")), str(comp.get("expected")))
    return out


def auto_table_checks(tables: list[dict], em: Emitter, fixes: dict[str, tuple[str, str]] | None = None) -> None:
    fixes = fixes or {}

    def as_printed(c: dict, pv: dict) -> tuple[dict, bool]:
        fx = fixes.get(c["id"])
        if not fx:
            return pv, False
        return {k: (fx[1] if v == fx[0] else v) for k, v in pv.items()}, True

    for t in tables:
        tid = t["id"]
        tlabel = t.get("label", tid)
        cells = t.get("cells") or []
        version = next((e.get("source_version") for e in t.get("evidence", []) if e.get("quote")), None)
        by_col: dict[int, list[dict]] = defaultdict(list)
        zero_sd: list[tuple[dict, dict]] = []
        for c in cells:
            if c.get("is_header"):
                continue
            pv = dict(x.split("=", 1) for x in c.get("parsed_values", []) if "=" in x)
            raw = clean(c.get("raw_text", ""))
            if "count" in pv and "percent" in pv:
                n = column_denominator(cells, c)
                if n:
                    res = sc.percent_from_counts(int(float(pv["count"])), n, pv["percent"]).to_dict()
                    pv2, fixed = as_printed(c, pv)
                    if res["passed"] is False and fixed:
                        res2 = sc.percent_from_counts(int(float(pv2["count"])), n, pv2["percent"]).to_dict()
                        if res2["passed"] is not False:
                            # the version of record prints a consistent value; the difference is the
                            # transcription finding compare_tables.py already reports
                            em.counts["percent_from_counts"]["pass_as_printed_in_version_of_record"] += 1
                            continue
                    em.add("percent_from_counts", res, [tid, c["id"]], f"{tlabel} cell {c['row']},{c['col']}",
                           [cell_ev(tid, c, version)])
                else:
                    em.counts["percent_from_counts"]["no_denominator"] += 1
            if "mean" in pv and "sd" in pv:
                try:
                    if float(pv["sd"]) == 0.0:
                        zero_sd.append((c, pv))
                except ValueError:
                    pass
            if re.fullmatch(r"[-+]?\d*\.\d+|[-+]?\d+", raw.strip()):
                by_col[c["col"]].append(c)
        if zero_sd:
            printed_int = [c for c, pv in zero_sd if "." not in pv["sd"]]
            texts = [c["raw_text"] for c, _ in zero_sd]
            res = {"passed": False, "expected": "SD > 0 printed at a precision that shows variation",
                   "observed": "; ".join(texts[:12]), "formula": "sd == 0 at printed precision", "tolerance": "printed precision",
                   "inputs": {"cells": [c["id"] for c, _ in zero_sd], "values": texts},
                   "note": f"{len(zero_sd)} cell(s) print an SD of zero"}
            if printed_int:
                em.add("mean_sd_plausibility", res, [tid] + [c["id"] for c, _ in zero_sd], f"{tlabel}: SD printed as 0",
                       [cell_ev(tid, c, version) for c, _ in zero_sd[:6]], finding_type="statistical_concern", severity="minor",
                       rationale="An SD printed as exactly 0 implies a constant variable in that group.",
                       suggestion="Confirm whether the variable is constant in this group; if not, report the SD.")
            else:
                em.add("mean_sd_plausibility", res, [tid] + [c["id"] for c, _ in zero_sd],
                       f"{tlabel}: SD below printed precision", [cell_ev(tid, c, version) for c, _ in zero_sd[:6]],
                       finding_type="reporting_omission", severity="info",
                       rationale="An SD printed as 0.0 means it is smaller than the printed precision, so the spread "
                                 "cannot be read from the table.",
                       suggestion="Report these SDs (and means) with more decimals or in different units.")
        for col, cs in by_col.items():
            if len(cs) < 3:
                continue
            res = sc.decimal_precision([c["raw_text"] for c in cs]).to_dict()
            if res["passed"] is False and any(c["id"] in fixes for c in cs):
                vals = [c["raw_text"].replace(*fixes[c["id"]]) if c["id"] in fixes else c["raw_text"] for c in cs]
                if sc.decimal_precision(vals).to_dict()["passed"] is not False:
                    em.counts["decimal_precision"]["pass_as_printed_in_version_of_record"] += 1
                    continue
            if res["passed"] is False:
                em.add("decimal_precision", res, [tid] + [c["id"] for c in cs], f"{tlabel} column {col}",
                       [cell_ev(tid, c, version) for c in cs[:6]], severity="info",
                       rationale="Values in one column printed with different precision; a lost decimal point or a "
                                 "transcription error is one possible cause.",
                       suggestion="Check the column against the version of record and print it at one precision.")
            else:
                em.counts["decimal_precision"]["pass" if res["passed"] else "not_checkable"] += 1


def auto_crossref_checks(blocks: list[dict], kg: KGIndex, sec_ids: dict, em: Emitter) -> None:
    floats = {"figure": {}, "table": {}, "equation": {}}
    for rid, (cls, rec) in kg.records.items():
        kind = {"Figure": "figure", "Table": "table", "Equation": "equation"}.get(cls)
        if not kind or rec.get("in_supplement"):
            continue
        lab = rec.get("equation_label") if kind == "equation" else (rec.get("figure_label") or rec.get("table_label") or rec.get("label"))
        n = label_num(str(lab or ""))
        if n is not None:
            floats[kind][n] = rid
    mentioned: dict[str, set[int]] = defaultdict(set)
    first_hit: dict[tuple[str, int], tuple[dict, int, int]] = {}
    for b in blocks:
        if (b.get("section_role") == "caption") or b.get("kind") == "caption":
            continue
        t = clean(b["text"])
        for kind, rx in XREF.items():
            for m in rx.finditer(t):
                toks = [m.group("n"), m.groupdict().get("m")]
                nums = []
                for tok in toks:
                    if not tok:
                        continue
                    nums.append(int(tok) if tok.isdigit() else (ROMAN.get(tok) if kind != "appendix" else ord(tok) - 64))
                if len(nums) == 2 and nums[0] is not None and nums[1] is not None and kind in ("figure", "table") and nums[1] - nums[0] < 10:
                    nums = list(range(nums[0], nums[1] + 1))
                for n in nums:
                    if n is None:
                        continue
                    mentioned[kind].add(n)
                    first_hit.setdefault((kind, n), (b, m.start(), m.end()))
    for kind in ("figure", "table", "equation"):
        have = floats[kind]
        for n in sorted(mentioned[kind]):
            b, s, e = first_hit[(kind, n)]
            sec = sec_ids.get(b.get("section_path") or "")
            ok = n in have
            res = {"passed": ok, "expected": f"{kind} {n} exists", "observed": "present" if ok else "absent",
                   "formula": f"referenced {kind} number in set of {kind} labels", "tolerance": "exact",
                   "inputs": {"kind": kind, "number": n, "labels": sorted(have)},
                   "note": "" if ok else f"text refers to {kind} {n}, which is not in the document"}
            em.add("crossref_target_exists", res, [have.get(n) or sec], f"{kind} {n} referenced", [text_ev(b, s, e, 20)])
        if kind in ("figure", "table"):
            for n, rid in sorted(have.items()):
                ok = n in mentioned[kind]
                res = {"passed": ok, "expected": f"{kind} {n} cited in text", "observed": "cited" if ok else "never cited",
                       "formula": "label number in set of in-text references", "tolerance": "exact",
                       "inputs": {"kind": kind, "number": n, "mentions": sorted(mentioned[kind])}, "note": ""}
                em.add("float_referenced", res, [rid], f"{kind} {n} cited in text")
            if have:
                exp = set(range(1, max(have) + 1))
                missing = sorted(exp - set(have))
                res = {"passed": not missing, "expected": f"{kind}s 1..{max(have)}", "observed": f"missing {missing}" if missing else "contiguous",
                       "formula": "labels form 1..max", "tolerance": "exact", "inputs": {"labels": sorted(have)}, "note": ""}
                em.add("float_numbering", res, list(have.values()), f"{kind} numbering")
    for kind in ("appendix", "supplement"):
        for n in sorted(x for x in mentioned[kind] if x is not None):
            em.counts[f"mention_{kind}"]["seen"] += 1


def auto_record_checks(kg: KGIndex, em: Emitter) -> None:
    seen_pairs = set()
    for rid, (cls, rec) in list(kg.records.items()):
        if "statistic_kind" not in rec:
            continue
        v, lo, hi = rec.get("value"), rec.get("ci_low"), rec.get("ci_high")
        if v is not None and lo is not None and hi is not None:
            res = sc.ci_contains_estimate(float(v), float(lo), float(hi)).to_dict()
            em.add("ci_contains_estimate", res, [rid], f"{rec.get('label', rid)} inside its CI", rec.get("evidence"))
        for other in rec.get("same_quantity_as") or []:
            key = tuple(sorted((rid, other)))
            if key in seen_pairs or other not in kg.records:
                continue
            seen_pairs.add(key)
            orec = kg.records[other][1]
            a, b = rec.get("raw_text") or rec.get("value"), orec.get("raw_text") or orec.get("value")
            if a is None or b is None:
                continue
            try:
                ia = sc.rounding_interval(clean(str(a)))
                ib = sc.rounding_interval(clean(str(b)))
            except Exception:  # noqa: BLE001
                continue
            ok = ia[0] <= ib[1] and ib[0] <= ia[1]
            res = {"passed": ok, "expected": f"overlapping rounding intervals {ia}", "observed": f"{ib}",
                   "formula": "rounding_interval(a) intersects rounding_interval(b)", "tolerance": "printed precision",
                   "inputs": {"a": str(a), "b": str(b), "a_id": rid, "b_id": other},
                   "note": "" if ok else "the same quantity is reported with different values in two places"}
            em.add("same_quantity_equal", res, [rid, other], f"{rec.get('label', rid)} vs {orec.get('label', other)}",
                   (rec.get("evidence") or []) + (orec.get("evidence") or []))


# --------------------------------------------------------------------------- model-written requests
def run_requests(reqs: list[dict], kg: KGIndex, em: Emitter) -> list[dict]:
    rejected = []
    for r in reqs:
        rid = r.get("id", "?")
        name = ALIASES.get(r.get("check"), r.get("check"))
        if name in PROFILE_CHECKS:
            rejected.append({"id": rid, "reason": f"'{name}' is a profile check family; request one of {PROFILE_CHECKS[name]}"})
            continue
        fn = getattr(sc, name, None) if name in ALLOWED and name in sc.__all__ else None
        if fn is None:
            rejected.append({"id": rid, "reason": f"check '{name}' is not on the allow-list"})
            continue
        concerns = r.get("concerns") or []
        missing = [c for c in concerns if c not in kg.records]
        if not concerns or missing:
            rejected.append({"id": rid, "reason": f"concerns missing or unknown ids: {missing or 'none given'}"})
            continue
        texts = [t for c in concerns for t in kg.texts_for(c)]
        args = dict(r.get("args") or {})
        derived = r.get("derived") or {}
        problems = []
        for k, expr in derived.items():
            try:
                val, lits = eval_expr(clean(str(expr)))
            except Exception as ex:  # noqa: BLE001
                problems.append(f"derived {k}: {ex}")
                continue
            bad = [x for x in lits if not located(x, texts)]
            if bad:
                problems.append(f"derived {k}: literals not located in concerned records: {bad}")
            if k in args and not math.isclose(float(arg_numbers(args[k])[0]) if arg_numbers(args[k]) else float("nan"), val, rel_tol=1e-9, abs_tol=1e-9):
                problems.append(f"derived {k}: expression gives {val}, args give {args[k]}")
            args.setdefault(k, int(val) if float(val).is_integer() else val)
        for k, v in args.items():
            if k in derived:
                continue
            bad = [x for x in arg_numbers(v) if not located(x, texts)]
            if bad:
                problems.append(f"arg {k}={v!r}: numbers not located in concerned records: {bad}")
        sig = inspect.signature(fn)
        unknown = [k for k in args if k not in sig.parameters]
        if unknown:
            problems.append(f"unknown argument(s) for {name}: {unknown}")
        if problems:
            rejected.append({"id": rid, "reason": "; ".join(problems)})
            continue
        try:
            res = fn(**args).to_dict()
        except Exception as ex:  # noqa: BLE001
            rejected.append({"id": rid, "reason": f"check raised {type(ex).__name__}: {ex}"})
            continue
        if derived:
            res["inputs"] = {**res.get("inputs", {}), "derived": derived}
        ev = []
        for c in concerns:
            ev += [e for e in (kg.records[c][1].get("evidence") or []) if e.get("quote")][:2]
        em.add(name, res, concerns, r.get("title") or name, ev[:6], finding_type=r.get("finding_type"),
               severity=r.get("severity_if_failed"), rationale=r.get("rationale", ""),
               suggestion=r.get("constructive_suggestion"), source=f"request:{rid}")
    return rejected


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("--no-passes", action="store_true", help="do not emit check_passed findings (counts are still reported)")
    ap.add_argument("--auto-only", action="store_true")
    a = ap.parse_args()
    w = a.work
    base = w / "extractions" / ("verified.json" if (w / "extractions" / "verified.json").exists() else "merged.json")
    kg_doc = read_json(base, {})
    comps = read_json(w / "extractions" / "02_components.json", {})
    doc = read_json(w / "parsed" / "document.json", {})
    sec_ids = read_json(w / "parsed" / "section_ids.json", {})
    kg = KGIndex(kg_doc, comps)
    em = Emitter(emit_passes=not a.no_passes)

    blocks = text_blocks(doc)
    auto_text_checks(blocks, sec_ids, em)
    auto_table_checks([r for _, (c, r) in kg.records.items() if c == "Table"], em, route_corrections(w))
    auto_crossref_checks(blocks, kg, sec_ids, em)
    auto_record_checks(kg, em)
    rejected: list[dict] = []
    req_doc = read_json(w / "checks" / "check_requests.json", {}) or {}
    if not a.auto_only:
        rejected = run_requests(req_doc.get("requests", []), kg, em)

    # drop concerns that do not resolve (e.g. a block without a section) and findings left without any
    out = []
    for f in em.findings:
        f["concerns"] = [c for c in f["concerns"] if c in kg.records]
        if f["concerns"]:
            out.append(f)
    frag = {"paper_id": kg_doc.get("paper_id"),
            "extraction_runs": [{"id": RUN, "label": "deterministic checks", "stage": "checks", "started_at": now_iso(),
                                 "associated_agent": ["agent:paper-kg"]}],
            "findings": out}
    write_json(w / "checks" / "deterministic.json", frag)
    summary = {k: dict(v) for k, v in sorted(em.counts.items())}
    report = {"generated_at": now_iso(), "counts": summary, "findings_emitted": len(out),
              "failed": sum(1 for f in out if f["finding_status"] == "confirmed" and f["finding_type"] != "check_passed"),
              "not_checkable": sum(1 for f in out if f["finding_status"] == "not_checkable"),
              "requests": len(req_doc.get("requests", [])), "requests_rejected": rejected,
              "dropped_without_concerns": len(em.findings) - len(out)}
    write_json(w / "checks" / "checks_report.json", report)
    mark_stage(w, "checks", "done", findings=len(out), failed=report["failed"], rejected=len(rejected))
    print(json.dumps({k: report[k] for k in ("findings_emitted", "failed", "not_checkable", "requests", "dropped_without_concerns")}))
    print("by check:", json.dumps(summary))
    for r in rejected:
        say("rejected request", r["id"], "-", r["reason"], quiet=f"rejected request {r['id']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
