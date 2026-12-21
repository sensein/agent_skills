#!/usr/bin/env python3
"""S14: render the audit report (report/report.md) and findings table (report/findings.csv).

Tone: an internal audit with constructive review. Every count in the report is computed
from the knowledge graph and the check reports; nothing is typed by hand. Sections:

  1 summary           2 coverage and sources        3 experimental flow (Mermaid + table)
  4 findings          5 deterministic checks        6 reporting checklists
  7 reproducibility   8 deferred and not checked    9 graph and validation
  10 entities
"""
from __future__ import annotations

import argparse
import csv
import json
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from merge import LAST_PRECEDENCE, load_kg_inputs  # noqa: E402
from pkglib import SKILL_VERSION, load_state, mark_stage, now_iso, read_json, shacl_rule_of  # noqa: E402
from pkglib import derivation_steps as derivation_split  # noqa: E402

SEV_ORDER = {"critical": 0, "major": 1, "minor": 2, "info": 3}
STATUS_ORDER = {"confirmed": 0, "candidate": 1, "not_checkable": 2, "refuted": 3}



ORIGIN_NAMES = {"this_study": "this study", "prior_literature": "earlier work", "mixed": "mixed",
                "speculative": "speculative"}


def plural(n: int, noun: str) -> str:
    """'1 arithmetic error', '2 reporting omissions', '3 internal inconsistencies'."""
    if n == 1:
        return f"{n} {noun}"
    if re.search(r"[^aeiou]y$", noun):
        return f"{n} {noun[:-1]}ies"
    return f"{n} {noun}{'es' if re.search(r'(s|x|ch|sh)$', noun) else 's'}"


def failed_by_type(ccounts: dict) -> str:
    """The failed checks grouped by the finding type a failure of that check is ("arithmetic_error" for a GRIM test,
    "reporting_omission" for an uncited figure, ...), so a citation or cross-reference check is not reported as
    arithmetic. Checks outside run_checks.ALLOWED, or all checks when run_checks cannot be imported, are counted as
    "other"."""
    try:
        from run_checks import ALLOWED
    except Exception:  # noqa: BLE001 - the report is still written; failures then fall under "other"
        ALLOWED = {}
    by = Counter()
    for name, v in ccounts.items():
        if v.get("fail"):
            by[ALLOWED.get(name, ("other",))[0]] += v["fail"]
    parts = [f"{n} other" if kind == "other" else plural(n, kind.replace("_", " ")) for kind, n in sorted(by.items())]
    return f" ({', '.join(parts)})" if parts else ""


def limitation_counts(lims: list[dict]) -> str:
    """'N limitations (M stated by the authors)': a limitation the extraction inferred (author_stated false) is not
    the authors' own."""
    lims = [x for x in lims if isinstance(x, dict)]
    n = len(lims)
    own = sum(1 for x in lims if x.get("author_stated") is not False)
    word = "limitation" if n == 1 else "limitations"
    return f"{n} {word}" + (f" ({own} stated by the authors)" if own != n else (" (all stated by the authors)" if n else ""))


def refuted_text(findings: list[dict]) -> str:
    """Refuted findings, with those the review refuted counted apart (apply_review.py notes 'review (...): status ...
    -> refuted', or 'finding_status corrected from ... to "refuted"'); a finding the extractor or a check set to
    refuted was not refuted on review."""
    ref = [f for f in findings if f.get("finding_status") == "refuted"]
    by_review = sum(1 for f in ref if re.search(r'review \([^)]*\): status \S+ -> refuted|finding_status corrected '
                                                r'from \S+ to "refuted"', f.get("notes") or ""))
    if not ref:
        return "0 refuted"
    return f"{len(ref)} refuted ({by_review} on review)" if by_review != len(ref) else f"{len(ref)} refuted on review"


def mermaid_ends(edge: str) -> tuple[str, ...]:
    """The two node names of a mermaid edge line ('  a -->|rel| b')."""
    toks = edge.split()
    return (toks[0], toks[-1]) if len(toks) >= 3 else ()


def hypothesis_rollup(hid: str, links: list[dict], claim_ids: set | None = None) -> tuple[list[str], list[dict], str]:
    """(claims that address the hypothesis, result links that bear on it, status). Results bear on a hypothesis
    directly (result -> hypothesis, including a result that 'addresses' it) or through a claim that addresses it
    (result -> claim -> hypothesis); each result is counted once, its direct link first."""
    rel_ok = ("supports", "partially_supports", "contradicts", "does_not_address")
    addr = [l for l in links if l.get("link_object") == hid and l.get("link_relation") == "addresses"]
    is_claim = (lambda i: i in claim_ids) if claim_ids is not None else (lambda i: True)
    claims_ = list(dict.fromkeys(l["link_subject"] for l in addr if is_claim(l.get("link_subject"))))
    direct = [l for l in links if l.get("link_object") == hid and l.get("link_relation") in rel_ok] + \
             [l for l in addr if not is_claim(l.get("link_subject"))]
    via = [l for l in links if l.get("link_object") in claims_ and l.get("link_relation") in rel_ok]
    res, seen = [], set()
    for l in direct + via:
        if l.get("link_subject") not in seen:
            seen.add(l.get("link_subject"))
            res.append(l)
    if res:
        verdict = Counter(r["link_relation"] for r in res).most_common(1)[0][0]
    else:
        verdict = "addressed by claims; no result linked" if claims_ else "not linked"
    return claims_, res, verdict


def guideline_counts(todo: dict) -> str:
    """Each guideline with its own item count, and the profile items apart ('core (43), ARRIVE-2.0 (38), and 14
    profile items; 95 in all')."""
    items = [i for i in todo.get("items") or [] if isinstance(i, dict)]
    if not items:
        return f"{', '.join(todo.get('guidelines', []))} ({todo.get('n_items', 0)} items)"
    c = Counter(i.get("checklist") for i in items)
    parts = [f"{g} ({c.get(g, 0)})" for g in todo.get("guidelines", [])]
    prof = {k: v for k, v in c.items() if str(k).startswith("profile:")}
    if prof:
        parts.append(" and ".join(f"{v} items of the {k.split(':', 1)[1]} profile" for k, v in sorted(prof.items())))
    return ", ".join(parts) + f"; {len(items)} items in all"

def derivation_steps(kg: dict) -> list[dict]:
    return derivation_split(kg)[0]


def design_rationale_lines(profile: dict, dts: list[str]) -> list[str]:
    """The classify step's quoted rationale for the design types (extractions/profile.json `rationale`, entries whose
    `for` names one of them; every entry when none does), as a list for the reader to check the classification."""
    rat = [r for r in profile.get("rationale") or [] if isinstance(r, dict)]
    mine = [r for r in rat if any(d in str(r.get("for") or "") for d in dts)] or rat
    if not mine:
        return ["The classification has no recorded rationale (`extractions/profile.json`).", ""]
    return (["Classification rationale (`extractions/profile.json`):", ""]
            + [f"- {esc(r.get('for'))}: \"{esc(r.get('quote'))}\"" for r in mine] + [""])


def theory_counts(kg: dict) -> str:
    """', 3 assumptions, 2 derivation steps' when the paper has either (empty otherwise, so other reports keep
    their summary line)."""
    n_a, n_d = len(kg.get("assumptions") or []), len(derivation_steps(kg))
    if not (n_a or n_d):
        return ""
    return (f", {n_a} assumption{'s' if n_a != 1 else ''}, {n_d} derivation step{'s' if n_d != 1 else ''}")


def refs(v) -> list[str]:
    return [v] if isinstance(v, str) else [x for x in (v or []) if isinstance(x, str)]


def origin_counts(claims: list) -> str:
    c = Counter(x.get("claim_origin") for x in claims if isinstance(x, dict))
    parts = [f"{c[k]} {v}" for k, v in ORIGIN_NAMES.items() if c[k]]
    missing = sum(n for k, n in c.items() if k not in ORIGIN_NAMES)
    if missing:
        parts.append(f"{missing} without origin")
    return f" ({', '.join(parts)})" if parts else ""

def esc(s, n: int | None = None) -> str:
    s = re.sub(r"\s+", " ", str(s or "")).strip()
    if n and len(s) > n:
        s = s[: n - 1] + "…"
    return s.replace("|", "\\|")


def mm(s: str) -> str:
    return re.sub(r'["\[\](){}<>|]', " ", esc(s, 48))



def page_one_title(pdf: dict) -> str | None:
    """The page-1 text set in the largest font, a stand-in title for a paper no lookup named."""
    blocks = [b for b in pdf.get("blocks") or [] if b.get("page") == 1 and (b.get("text") or "").strip()
              and b.get("size")]
    if not blocks:
        return None
    top = max(b["size"] for b in blocks)
    text = " ".join(b["text"].strip() for b in blocks if b["size"] >= top - 0.01)
    return text if len(text) > 3 else None

ORIGIN_ORDER = {"this_study": 0, "mixed": 1, "speculative": 2, "prior_literature": 3}


def evidence_inputs_lines(kg: dict, lab) -> list[str]:
    """Per-claim table of the ClaimEvidence inputs (checks/claim_evidence.json): inputs, not a grade."""
    prof = {p.get("for_claim"): p for p in kg.get("claim_evidence") or [] if isinstance(p, dict)}
    claims = [c for c in kg.get("claims") or [] if isinstance(c, dict) and c.get("id") in prof]
    if not claims:
        return []
    claims.sort(key=lambda c: ORIGIN_ORDER.get(c.get("claim_origin"), 4))
    L = ["**Evidence inputs per claim**", "",
         "These are the inputs a level-of-evidence judgment needs, traced from the records behind each claim "
         "(`checks/claim_evidence.json`, each profile lists the records it is based on). They are inputs, not a "
         "grade: no grading scheme is applied.", "",
         "| claim | origin | design | n / unit | controls | randomized / blinded / prereg. | uncertainty | "
         "supporting / independent sets | findings for / against | not traced |",
         "|---|---|---|---|---|---|---|---|---|---|"]
    j = lambda xs: "/".join(str(x) for x in xs or []) or "—"  # noqa: E731
    for c in claims:
        p = prof[c["id"]]
        head = f"{esc(c.get('statement_text') or c.get('label'), 100)} ({c['id']})"
        origin = ORIGIN_NAMES.get(c.get("claim_origin"), c.get("claim_origin") or "—")
        if "no result linked" in (p.get("missing_inputs") or []):
            L.append(f"| {head} | {origin} | no result in this paper | | | | | | | |")
            continue
        n_unit = f"{j(p.get('sample_sizes'))} / {esc(j(p.get('units_of_analysis')), 80)}"
        tri = " · ".join(esc(j(p.get(k))) for k in ("randomized", "blinded", "preregistration"))
        f_for, f_ag = len(p.get("findings_for") or []), len(p.get("findings_against") or [])
        contra = len(p.get("contradicting_results") or [])
        f_con = len(p.get("findings_on_contradicting") or [])
        extra = ([f"{contra} contradicting"] if contra else []) + (
            [f"{f_con} finding(s) on contradicting results"] if f_con else [])
        sup = f"{p.get('n_supporting_results', 0)} / {p.get('n_independent_sample_sets', 0)}" + (
            f" ({', '.join(extra)})" if extra else "")
        L.append(f"| {head} | {origin} | {esc(', '.join(p.get('design_types') or []) or '—')} | {n_unit} | "
                 f"{esc(', '.join(lab(g) for g in p.get('control_groups') or []) or '—')} | {tri} | "
                 f"{', '.join(p.get('uncertainty_kinds') or []) or '—'} | {sup} | {f_for} / {f_ag} | "
                 f"{esc('; '.join(p.get('missing_inputs') or []) or '—', 120)} |")
    return L + [""]


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("--include-passes", action="store_true", help="list passed checks individually")
    a = ap.parse_args()
    w = a.work
    kg = load_kg_inputs(w)
    precedence = dict(LAST_PRECEDENCE)  # what the design rule did to the model's checklist answers
    meta = read_json(w / "source" / "metadata.json", {}) or {}
    pid = kg.get("paper_id") or w.name
    by_id = {r["id"]: r for k, v in kg.items() if isinstance(v, list) for r in v if isinstance(r, dict) and r.get("id")}
    pub = kg.get("publication") if isinstance(kg.get("publication"), dict) else (kg.get("publication") or [{}])[0]
    chk = read_json(w / "checks" / "checks_report.json", {}) or {}
    troutes = read_json(w / "checks" / "table_routes_report.json", {}) or {}
    vrep = read_json(w / "extractions" / "verification_report.json", {}) or {}
    todo = read_json(w / "checks" / "_checklist_todo.json", {}) or {}
    rub = read_json(w / "checks" / "rubric_report.json", {}) or {}
    rlog = read_json(w / "checks" / "review_log.json", {}) or {}
    arts = read_json(w / "checks" / "artifacts_report.json", {}) or {}
    val = read_json(w / "graph" / f"{pid}.validation.json", {}) or {}
    build = read_json(w / "graph" / f"{pid}.build.json", {}) or {}
    profile = read_json(w / "extractions" / "profile.json", {}) or {}
    cov = read_json(w / "checks" / "coverage_report.json", {}) or {}
    stages = load_state(w).get("stages", {})
    flow_passes = (stages.get("flow") or {}).get("passes") or {}
    gaps_passes = {p: v for p, v in flow_passes.items() if isinstance(v, dict) and v.get("status") in ("failed", "blocked")}
    val_stage = stages.get("validate") or {}
    val_crashed = val_stage.get("status") == "failed" and val_stage.get("crashed")
    if val_crashed:
        val = {}  # an earlier run's validation is not this graph's
    nonconform = bool(val) and val.get("conforms") is False
    crashed = sorted(k for k, v in stages.items() if isinstance(v, dict) and v.get("crashed"))

    def lab(i):
        r = by_id.get(i)
        return esc(r.get("label") or i, 60) if r else esc(i)

    findings = [f for f in kg.get("findings", []) if f.get("finding_type") != "check_passed"]
    passes = [f for f in kg.get("findings", []) if f.get("finding_type") == "check_passed"]
    active = [f for f in findings if f.get("finding_status") in ("confirmed", "candidate")]
    findings.sort(key=lambda f: (STATUS_ORDER.get(f.get("finding_status"), 9) > 1, SEV_ORDER.get(f.get("severity"), 9),
                                 STATUS_ORDER.get(f.get("finding_status"), 9), f["id"]))
    L: list[str] = []
    title = (meta.get("title") if meta.get("title_source") == "user" else None) or pub.get("title") or meta.get("title")
    guessed = None if title else page_one_title(read_json(w / "parsed" / "pdf_blocks.json", {}) or {})
    L += [f"# Audit report: {esc(title or guessed or pid)}", ""]
    if guessed:
        L += ["*Title taken from the largest text on page 1 (no lookup gave one; `paperkg.py run WORK --title "
              "\"...\"` records the real one).*", ""]
    ids = [f"DOI [{pub.get('doi')}](https://doi.org/{pub.get('doi')})" if pub.get("doi") else None,
           f"PMID {meta.get('pmid')}" if meta.get("pmid") else None, f"PMCID {meta.get('pmcid')}" if meta.get("pmcid") else None]
    L += [" · ".join(x for x in ids if x), "",
          f"Generated {now_iso()[:10]} by paper-kg {SKILL_VERSION}. Profiles: {', '.join(profile.get('profiles', [])) or 'n/a'}; "
          f"design types: {', '.join(profile.get('design_types', [])) or 'n/a'}.", "",
          "> This is an internal audit written as a constructive review. Each item states what was observed, why it "
          "matters for interpreting or reproducing the work, and what would resolve it. *Candidate* items depend on "
          "a reading of the paper and should be checked by a person; *confirmed* items are established by the quoted "
          "text or by a recomputation shown in full. Artifact availability was observed on the check date and is not "
          "a statement by the paper.", ""]

    # 1 summary
    sev = Counter(f.get("severity") for f in active)
    rs = kg.get("reproducibility")
    rs = rs if isinstance(rs, dict) else (rs or [{}])[0]
    # check outcomes come from the check run itself; review status is reported separately
    ccounts = chk.get("counts") or {}
    n_run = sum(sum(v.values()) for v in ccounts.values())
    n_fail = sum(v.get("fail", 0) for v in ccounts.values())
    det = [f for f in findings if f.get("generated_by_kind") == "deterministic_check"
           and f.get("finding_type") != "check_passed" and f.get("finding_status") != "not_checkable"]
    n_fail_rev = sum(1 for f in det if f.get("finding_status") in ("candidate", "refuted"))
    L += ["## 1. Summary", "",
          f"- Experimental flow: {len(kg.get('research_questions', []))} research questions, {len(kg.get('hypotheses', []))} hypotheses, "
          f"{len(kg.get('analyses', []))} analyses, {len(kg.get('results', []))} results, {len(kg.get('claims', []))} claims"
          f"{origin_counts(kg.get('claims', []))}, "
          f"{limitation_counts(kg.get('limitations', []))}{theory_counts(kg)}.",
          f"- Open findings: {len(active)} ({', '.join(f'{sev[k]} {k}' for k in SEV_ORDER if sev[k]) or 'none'}); "
          f"{refuted_text(findings)}; "
          f"{sum(1 for f in findings if f.get('finding_status') == 'not_checkable')} not checkable.",
          f"- Deterministic checks: {n_run} run, {n_fail} failed{failed_by_type(ccounts)}"
          # det also holds the table-route and cross-reference checks, and findings that were candidates from the
          # start, so it is not a subset of the failed count above
          f"{f'; {n_fail_rev} deterministic-check finding(s) are candidate or refuted, not confirmed' if n_fail_rev else ''}.",
          f"- Reproducibility rubric: {rs.get('weighted_total', 'n/a')} / {rs.get('max_total', 'n/a')} (weighted; details in section 7)."]
    if cov.get("methods", {}).get("sentences"):
        m = cov["methods"]
        L.append(f"- Methods coverage: {m['cited']} of {m['sentences']} Methods sentences ({m['pct']}%) are cited by a "
                 f"record; {m['uncited']} are not (section 2).")
    if gaps_passes:
        L.append(f"- **Extraction incomplete**: pass(es) {', '.join(sorted(gaps_passes))} "
                 f"{'/'.join(sorted({v['status'] for v in gaps_passes.values()}))}; their records are missing (section 8).")
    if crashed:
        L.append(f"- **Did not run**: {', '.join(crashed)} crashed in this run (no result; see state.json). "
                 + ("SHACL validation did not run, so conformance is unknown." if val_crashed else ""))
    if nonconform:
        L.append(f"- **Graph does not conform**: {val.get('violations', '?')} SHACL violation(s), "
                 f"{len(val.get('graph_errors') or [])} graph error(s) (section 9). The report is generated anyway; "
                 "records named there need fixing before the graph is used.")
    L.append("")
    top = [f for f in findings if f.get("finding_status") in ("confirmed", "candidate") and f.get("severity") in ("critical", "major")]
    # one line per issue: findings of the same deterministic check are one item with a count
    groups: dict[str, list[dict]] = {}
    for f in top:
        key = f"check:{f['check_id']}" if f.get("generated_by_kind") == "deterministic_check" and f.get("check_id") else f["id"]
        groups.setdefault(key, []).append(f)
    rank = lambda fs: (SEV_ORDER.get(fs[0].get("severity"), 9),
                       0 if any(f.get("finding_status") == "confirmed" for f in fs) else 1)
    if groups:
        L += ["Most consequential items:", ""]
        if len(groups) > 12:
            L += [f"(the {12} most consequential of {len(groups)} items; every finding is listed under Findings below)", ""]
        for fs in sorted(groups.values(), key=rank)[:12]:
            f = fs[0]
            title = f.get("check_id") if len(fs) > 1 else (f.get("title") or f.get("label"))
            more = f" ×{len(fs)} instances" if len(fs) > 1 else ""
            sts = "/".join(sorted({x.get("finding_status") for x in fs}))
            L.append(f"- **{esc(title)}**{more} ({f.get('severity')}, {sts}) — see [{f['id']}](#{f['id'].replace(':', '').replace('/', '')})")
        L.append("")

    # 2 coverage
    L += ["## 2. Coverage and sources", ""]
    L += ["| version | type | route |", "|---|---|---|"]
    for dv in kg.get("document_versions", []):
        L.append(f"| {dv['id']} | {dv.get('version_type', '')} | {dv.get('retrieval_route', '')} |")
    L += ["", "| component | count |", "|---|---|"]
    for k in ("sections", "figures", "tables", "equations", "references", "supplements", "statements"):
        L.append(f"| {k} | {len(kg.get(k, []))} |")
    if vrep:
        L += ["", f"Quote verification: {json.dumps(vrep.get('evidence', vrep.get('stats', {})))}; "
                  f"records dropped for unverifiable quotes or numbers: {vrep.get('dropped_total', len(vrep.get('dropped', [])) if isinstance(vrep.get('dropped'), list) else vrep.get('dropped', 0))}."]
    if cov.get("sections"):
        m = cov.get("methods", {})
        L += ["", f"Sentence coverage (a sentence is cited when a record's evidence overlaps it): Methods "
                  f"{m.get('cited')}/{m.get('sentences')} ({m.get('pct')}%), all sections {cov['total']['cited']}/"
                  f"{cov['total']['sentences']} ({cov['total']['pct']}%).", "",
              "| section | sentences | cited | % |", "|---|---:|---:|---:|"]
        for name, st in sorted(cov["sections"].items(), key=lambda kv: -kv[1]["sentences"]):
            L.append(f"| {esc(name, 60)}{' (methods)' if st.get('methods') else ''} | {st['sentences']} | {st['cited']} | "
                     f"{st['pct'] if st['pct'] is not None else '-'} |")
        if m.get("uncited"):
            L += ["", f"{m['uncited']} Methods sentence(s) are cited by no record (block id and character span in "
                      "`checks/_uncited_methods.json`); a gap extraction pass can target them (SKILL.md, coverage)."]
    led = (read_json(w / "checks" / "coverage_ledger.json", {}) or {}).get("summary") or {}
    if led.get("total"):
        t = led["total"]
        L += ["", f"Coverage ledger: each unit of the paper (sentence, heading, table and cell, figure and panel, "
                  f"reference, supplement, page furniture) and whether it gave rise to something in the graph. "
                  f"{t['units']} units: {t['extracted']} extracted ({t['extracted_component_only']} as document "
                  f"structure only), {t['nothing_to_extract']} examined with nothing to extract, {t['deferred']} "
                  f"deferred, {t['uncovered']} uncovered ({t['missed']} judged to hold information the extraction "
                  f"missed; {t['unexamined']} not examined). Exhaustive means 0 not examined, not that every unit "
                  "yields records.", "",
              "| unit | units | extracted | structure only | nothing to extract | deferred | missed | not examined |",
              "|---|---:|---:|---:|---:|---:|---:|---:|"]
        for name, r in sorted(led.get("by_kind", {}).items(), key=lambda kv: -kv[1]["units"]):
            L.append(f"| {name} | {r['units']} | {r['extracted']} | {r['extracted_component_only']} | "
                     f"{r['nothing_to_extract']} | {r['deferred']} | {r['missed']} | {r['unexamined']} |")
        L += ["", "| section (sentences, headings) | units | extracted | nothing to extract | missed | not examined |",
              "|---|---:|---:|---:|---:|---:|"]
        for name, r in sorted(led.get("by_section", {}).items(), key=lambda kv: -kv[1]["units"]):
            L.append(f"| {esc(name, 60)} | {r['units']} | {r['extracted']} | {r['nothing_to_extract']} | {r['missed']} | "
                     f"{r['unexamined']} |")
        L += ["", "Every unit, with its id, location, disposition and reason, is in `checks/coverage_ledger.json`."]
    sup = kg.get("supplements", [])
    if sup:
        got = [s for s in sup if s.get("retrieved") or s.get("local_path")]
        L += ["", f"Supplements: {len(got)}/{len(sup)} retrieved. Unretrieved supplements are listed in section 8; "
                  "statements about what they contain are not made."]
    L.append("")

    # 3 flow
    L += ["## 3. Experimental flow", ""]
    links = kg.get("evidence_links", [])
    out_links = defaultdict(list)
    for l in links:
        out_links[l.get("link_subject")].append(l)
    nodes, edges, drawn = [], [], set()

    def node(i, shape="[]"):
        nm = re.sub(r"[^A-Za-z0-9_]", "_", i)
        nodes.append(f'  {nm}{shape[0]}"{mm(by_id.get(i, {}).get("label") or i)}"{shape[1]}')
        drawn.add(nm)
        return nm

    for h in kg.get("hypotheses", [])[:12]:
        node(h["id"], "()")
    for sd in kg.get("study_designs", [])[:2]:
        n = node(sd["id"], "[]")
        for h in sd.get("tests_hypotheses", []) or []:
            edges.append(f"  {re.sub(r'[^A-Za-z0-9_]', '_', h)} --> {n}")
    for an in kg.get("analyses", [])[:20]:
        node(an["id"], "[]")
    for r in kg.get("results", [])[:30]:
        n = node(r["id"], "[]")
        pb = r.get("produced_by") or []
        for aid in ([pb] if isinstance(pb, str) else pb):
            edges.append(f"  {re.sub(r'[^A-Za-z0-9_]', '_', aid)} --> {n}")
    for st in derivation_steps(kg)[:20]:
        node(st["id"], "[]")
    for r in kg.get("results", [])[:30]:
        for sid in refs(r.get("derived_by")):
            edges.append(f"  {re.sub(r'[^A-Za-z0-9_]', '_', sid)} --> {re.sub(r'[^A-Za-z0-9_]', '_', r['id'])}")
    for c in kg.get("claims", [])[:20]:
        node(c["id"], "{}")
    for l in links:
        s, o, rel = l.get("link_subject"), l.get("link_object"), l.get("link_relation")
        if s in by_id and o in by_id and rel in ("supports", "partially_supports", "contradicts", "tests", "addresses"):
            arrow = "-.->" if rel in ("partially_supports",) else ("--x" if rel == "contradicts" else "-->")
            edges.append(f"  {re.sub(r'[^A-Za-z0-9_]', '_', s)} {arrow}|{rel}| {re.sub(r'[^A-Za-z0-9_]', '_', o)}")
    if nodes:
        shown = {k: len(kg.get(k, [])) for k in ("hypotheses", "study_designs", "analyses", "results", "claims")}
        cap = {"hypotheses": 12, "study_designs": 2, "analyses": 20, "results": 30, "claims": 20}
        over = [f"{min(n, cap[k])} of {n} {k.replace('_', ' ')}" for k, n in shown.items() if n > cap[k]]
        if over:
            L += [f"The diagram is kept readable: it shows {', '.join(over)}. Every node is in the graph and the "
                  "viewer (report/viewer.html).", ""]
        # an edge to a node the size limit left out would make mermaid draw it as a bare id: kept only between shown nodes
        kept = [e for e in dict.fromkeys(edges) if all(x in drawn for x in mermaid_ends(e))]
        L += ["```mermaid", "flowchart LR"] + list(dict.fromkeys(nodes)) + kept + ["```", ""]
    if kg.get("assumptions") or derivation_steps(kg):
        # analytic work: what the derivations take as given, and which equations each step works with
        L += ["**Assumptions and derivations**", ""]
        if kg.get("assumptions"):
            L += ["| assumption | kind | scope | relied on by |", "|---|---|---|---|"]
            users = defaultdict(list)
            for key in ("process_steps", "analyses", "results", "claims"):
                for r in kg.get(key) or []:
                    if isinstance(r, dict):
                        for aid in refs(r.get("assumes")):
                            users[aid].append(r.get("id"))
            for a_ in kg["assumptions"]:
                L.append(f"| {esc(a_.get('statement_text') or a_.get('label'), 140)} | {a_.get('assumption_kind', '')} | "
                         f"{esc(a_.get('scope') or '', 80)} | {', '.join(lab(u) for u in users.get(a_.get('id'), [])) or '—'} |")
            L.append("")
        steps = derivation_steps(kg)
        if steps:
            L += ["| derivation step | from | applies | to | assumes | results |", "|---|---|---|---|---|---|"]
            for st in steps:
                res_ = [r.get("id") for r in kg.get("results", []) if st.get("id") in refs(r.get("derived_by"))]
                L.append(f"| {esc(st.get('label'), 60)} | {', '.join(lab(x) for x in refs(st.get('inputs'))) or '—'} | "
                         f"{', '.join(lab(x) for x in refs(st.get('implements_equations'))) or '—'} | "
                         f"{', '.join(lab(x) for x in refs(st.get('outputs'))) or '—'} | "
                         f"{', '.join(lab(x) for x in refs(st.get('assumes'))) or '—'} | {', '.join(lab(x) for x in res_) or '—'} |")
            L.append("")
            named = {x.get("id") for x in derivation_split(kg)[1]}
            no_eq = [st for st in steps if st.get("id") not in named]
            if no_eq:  # what SHACL rule I25 flags (a step with a rationale passes I25 and is listed with it)
                L += [f"Derivation steps that name no equation (rule I25; {len(no_eq)}): "
                      + "; ".join(f"`{st.get('id')}` {esc(st.get('label'), 60)}"
                                  + (" (has a rationale, so I25 passes)" if st.get("rationale") else "") for st in no_eq)
                      + ".", ""]
    if kg.get("hypotheses"):
        L += ["| hypothesis | kind | tested by | addressed by claims | results | status in paper's results |",
              "|---|---|---|---|---|---|"]
        for h in kg["hypotheses"]:
            tests = [l["link_subject"] for l in links if l.get("link_object") == h["id"] and l.get("link_relation") == "tests"]
            claims_, res, verdict = hypothesis_rollup(h["id"], links, {c.get("id") for c in kg.get("claims", [])
                                                                       if isinstance(c, dict)})
            res_txt = ", ".join(f"{lab(r['link_subject'])} ({r['link_relation']}"
                                + (f" {lab(r['link_object'])}" if r.get("link_object") != h["id"] else "") + ")"
                                for r in res) or "—"
            L.append(f"| {esc(h.get('statement_text') or h.get('label'), 140)} ({h.get('hypothesis_status', '')}) | "
                     f"{h.get('hypothesis_kind', '')} | {', '.join(lab(t) for t in tests) or '—'} | "
                     f"{', '.join(lab(c) for c in claims_) or '—'} | {res_txt} | {verdict} |")
        L.append("")
    if kg.get("claims"):
        # claims by origin: this study's own findings are judged against its results; claims about earlier work
        # against the references they cite (the section a claim sits in is a hint, not the rule)
        groups = [("this_study", "Claims about this study's findings", "supported by"),
                  ("mixed", "Claims combining this study with cited work", "supported by / cites"),
                  ("prior_literature", "Claims attributed to earlier work", "cites"),
                  ("speculative", "Conjectures, implications and proposals", "supported by / cites"),
                  (None, "Claims without an origin", "supported by / cites")]
        known = {g for g, *_ in groups if g}
        for origin, title, col in groups:
            rows = [c for c in kg["claims"] if (c.get("claim_origin") if c.get("claim_origin") in known else None) == origin]
            if not rows:
                continue
            L += [f"**{title}** ({len(rows)})", "", f"| claim | location | strength | {col} |", "|---|---|---|---|"]
            for c in rows:
                sup_ = [l for l in links if l.get("link_object") == c["id"] and l.get("link_relation") in ("supports", "partially_supports", "contradicts")]
                support = ", ".join(lab(l["link_subject"]) + " (" + l["link_relation"] + ")" for l in sup_)
                cites = ", ".join(lab(r) for r in c.get("cites_references") or [])
                if origin == "this_study":
                    cell = support or "**none linked**"
                elif origin == "prior_literature":
                    cell = cites or ("no citation marker (rationale given)" if c.get("rationale") else "**no reference**")
                else:
                    cell = "; ".join(x for x in (support, ("cites " + cites) if cites else "") if x) or "—"
                L.append(f"| {esc(c.get('statement_text'), 160)} | {c.get('claim_location', '')} | {c.get('claim_strength', '')}{' (hedged)' if c.get('hedged') else ''} | {cell} |")
            L.append("")

    L += evidence_inputs_lines(kg, lab)

    # numbered citation markers can be ambiguous ("sessions [2, 3]"): list each link with the marker that made it
    clinks = vrep.get("citation_links") or {}
    if clinks.get("marker_links"):
        L += ["<details><summary>References linked by numbered citation markers "
              f"({len(clinks['marker_links'])}; check that each marker is a citation)</summary>", "",
              "| claim | reference | marker |", "|---|---|---|"]
        L += [f"| {lab(x['claim'])} | {lab(x['reference'])} | `{esc(x.get('marker'), 40)}` |" for x in clinks["marker_links"]]
        L += ["", "</details>", ""]
    if clinks.get("jats_offsets"):
        L += [f"Citation linking: {clinks['jats_offsets']}.", ""]

    # 4 findings
    L += ["## 4. Findings", "", "Ordered by status (open items first) and severity. Each item lists the records it concerns, "
          "the evidence, any recomputation, and a suggestion.", ""]
    for f in findings:
        anchor = f["id"].replace(":", "").replace("/", "")
        L += [f'<a id="{anchor}"></a>', f"### [{f.get('severity', '?')}] {esc(f.get('title') or f.get('label'))}", "",
              f"`{f['id']}` · {f.get('finding_type')} · **{f.get('finding_status')}** · source: {f.get('generated_by_kind')}"
              + (f" · guideline items: {', '.join(f['guideline_items'])}" if f.get("guideline_items") else ""), "",
              f"- Concerns: {', '.join(lab(c) for c in f.get('concerns', []))}"]
        if f.get("rationale"):
            L.append(f"- Observation: {esc(f['rationale'])}")
        for e in (f.get("evidence") or []):
            if e.get("quote"):
                loc = ", ".join(x for x in (f"p. {e['page']}" if e.get("page") else "", e.get("section_path", ""), e.get("table", ""), e.get("figure", "")) if x)
                L.append(f"- Evidence: “{esc(e['quote'], 300)}”" + (f" ({loc})" if loc else ""))
        c = f.get("computation")
        if c:
            L.append(f"- Recomputation: `{esc(c.get('formula'))}`; expected {esc(c.get('expected'), 200)}; observed {esc(c.get('observed'), 200)}; tolerance {esc(c.get('tolerance'))}.")
        if f.get("suggested_verification"):
            L.append(f"- How to verify: {esc(f['suggested_verification'])}")
        if f.get("constructive_suggestion"):
            L.append(f"- Suggestion: {esc(f['constructive_suggestion'])}")
        if f.get("notes") and "review" in f["notes"]:
            L.append(f"- Review: {esc(f['notes'], 300)}")
        L.append("")
    if not findings:
        L += ["No findings were recorded.", ""]

    # 5 deterministic checks
    L += ["## 5. Deterministic checks", "", "| check | passed | failed | not checkable / other |", "|---|---|---|---|"]
    for k, v in sorted((chk.get("counts") or {}).items()):
        other = {kk: vv for kk, vv in v.items() if kk not in ("pass", "fail")}
        L.append(f"| {k} | {v.get('pass', 0)} | {v.get('fail', 0)} | {', '.join(f'{kk} {vv}' for kk, vv in other.items()) or '0'} |")
    for tid, t in (troutes.get("tables") or {}).items():
        L.append(f"| table routes {tid} ({'+'.join(t.get('routes', []))}) | {'yes' if not t.get('differences') else ''} | {len(t.get('differences', []))} | {t.get('note', '')} |")
    if chk.get("requests_rejected"):
        L += ["", "Check requests not executed (inputs could not be located in the paper):", ""]
        for r in chk["requests_rejected"]:
            L.append(f"- `{r['id']}`: {esc(r['reason'], 300)}")
    if a.include_passes and passes:
        L += ["", "Passed checks:", ""] + [f"- {esc(p.get('title'))}: {esc(p['computation']['observed'], 80)}" for p in passes]
    L.append("")

    # 6 checklists
    cas = kg.get("checklist_assessments", [])
    L += ["## 6. Reporting checklists", ""]
    if todo:
        L.append(f"Guidelines applied: {guideline_counts(todo)}. "
                 + "; ".join(f"{g}: {r}" for g, r in (todo.get("selection_reasons") or {}).items() if r.startswith("excluded")))
        for n in todo.get("notes") or []:  # e.g. a guideline added at re-selection on new evidence
            L.append(f"\nNote: {esc(n)}")
        if todo.get("design_not_applicable"):
            na = todo["design_not_applicable"]
            L.append(f"{len(na)} item(s) were set not applicable by rule: every confirmed design "
                     f"type ({', '.join(todo.get('design_types') or [])}) is analytic, and these items concern sampled "
                     "units, allocation or statistical inference (`checks/checklist_design_na.json`): "
                     + ", ".join(f"`{x.get('checklist')}:{str(x.get('id')).split(':')[-1]}`" for x in na) + ".")
            L += [""] + design_rationale_lines(profile, todo.get("design_types") or [])
        held = todo.get("design_na_withheld")
        if held:
            L.append(f"The not-applicable rule was withheld for {len(held.get('items') or [])} item(s), which stayed on the "
                     f"worklist: every confirmed design type ({', '.join(todo.get('design_types') or [])}) is analytic, "
                     f"but the graph holds {len(held.get('contradicting') or [])} empirical record(s) (finding "
                     "design_classification_consistent): "
                     + "; ".join(f"`{c.get('id')}` ({c.get('why')})" for c in held.get("contradicting") or []) + ". Items: "
                     + ", ".join(f"`{x.get('checklist')}:{str(x.get('id')).split(':')[-1]}`" for x in held.get("items") or [])
                     + ".")
            L += [""] + design_rationale_lines(profile, todo.get("design_types") or [])
    if precedence.get("dropped"):
        L.append(f"The design rule superseded {len(precedence['dropped'])} earlier model assessment(s) of the same items: "
                 + ", ".join(f"`{x}`" for x in precedence["dropped"]) + ".")
    if precedence.get("withheld"):
        L.append("The design rule file (`checks/checklist_design_na.json`) was not applied: the graph holds "
                 f"{len(precedence['withheld'])} empirical record(s) ("
                 + ", ".join(f"`{x}`" for x in precedence["withheld"]) + "); re-run `select_checklists.py select`.")
    if cas:
        tab = defaultdict(Counter)
        for c in cas:
            tab[c.get("checklist")][c.get("verdict")] += 1
        verdicts = ["reported", "partially_reported", "not_reported", "unclear", "not_applicable"]
        L += ["", "| checklist | " + " | ".join(verdicts) + " |", "|---|" + "---|" * len(verdicts)]
        for g, cnt in sorted(tab.items()):
            L.append(f"| {g} | " + " | ".join(str(cnt[v]) for v in verdicts) + " |")
        assessed = {(c.get("checklist"), str(c.get("item_id"))) for c in cas}
        missing = [it for it in todo.get("items", []) if (it["checklist"], str(it["id"]).split(":")[-1]) not in assessed and (it["checklist"], str(it["id"])) not in assessed]
        if missing:
            L.append(f"\n{len(missing)} worklist item(s) were not assessed.")
        nr = [c for c in cas if c.get("verdict") == "not_reported"]
        if nr:
            L += ["", "<details><summary>Items not reported</summary>", ""]
            for c in nr:
                L.append(f"- {c.get('checklist')} {c.get('item_id')}: {esc(c.get('item_text'), 160)}")
            L += ["", "</details>"]
    else:
        L.append("\nNo checklist assessments were recorded.")
    L.append("")

    # 7 reproducibility
    rule = {t.get("dimension"): t for t in rub.get("table") or [] if isinstance(t, dict)}
    L += ["## 7. Reproducibility", "", "| dimension | score | rule score | basis |", "|---|---|---|---|"]
    for r in kg.get("rubric_scores", []):
        sc_ = "n/a" if r.get("not_applicable") else f"{r.get('score')}/3"
        t = rule.get(r["dimension"]) or {}
        rs_ = "—" if t.get("rule_score") is None else f"{t['rule_score']}/3"
        L.append(f"| {r['dimension']} | {sc_} | {rs_} | {esc(r.get('rationale'), 220)} (based on: {', '.join(lab(b) for b in (r.get('based_on') or [])[:6])}) |")
    L += ["", "The rule score is the one `score_rubric.py` suggests from fixed rules on the graph; the score is the final "
          "one, after the model's or reviewer's reading where it differs.",
          "", f"Weighted total: {rs.get('weighted_total', 'n/a')} / {rs.get('max_total', 'n/a')}; weights {rs.get('weights_json', '')}.", ""]
    if rs.get("robustness_flags"):
        L += ["Robustness flags: " + ", ".join(rs["robustness_flags"]), ""]
    if rs.get("minimum_information_needed"):
        L += ["Minimum additional information needed to reproduce:", ""] + [f"- {esc(x)}" for x in rs["minimum_information_needed"]] + [""]
    probes = kg.get("artifact_probes", [])
    if probes:
        L += [f"Artifacts (probed {probes[0].get('checked_at', '')[:10]}):", "", "| artifact | kind | access | note |", "|---|---|---|---|"]
        for p in probes:
            L.append(f"| {esc(p.get('label'))} | {p.get('artifact_kind')} | {p.get('access_class')} | {esc(p.get('failure_reason') or p.get('license') or '', 140)} |")
        L.append("")
    if kg.get("negative_facts"):
        L += ["Established absences (searched all sections):", ""] + [f"- {esc(n.get('statement_text'))}" for n in kg["negative_facts"]] + [""]
    if arts.get("unextracted_statements"):
        L += [f"{len(arts['unextracted_statements'])} availability-like phrase(s) were found but not extracted as statements; see checks/artifacts_report.json.", ""]

    # 8 deferred
    L += ["## 8. Deferred and not checked", ""]
    dfi = kg.get("deferred_items", [])
    if dfi:
        L += ["| item | category | reason | to reprocess |", "|---|---|---|---|"]
        for d in dfi:
            L.append(f"| {lab(d.get('about') or d['id'])} | {d.get('deferral_category')} | {esc(d.get('reason'), 160)} | `{d.get('reprocess_path', '')}` |")
        L.append("")
    nc = [f for f in findings if f.get("finding_status") == "not_checkable"]
    if nc:
        L += [f"{len(nc)} check(s) could not be evaluated (missing inputs); listed in section 4 as not checkable.", ""]
    if gaps_passes:
        L += ["Extraction passes that did not finish (their record types are missing or incomplete):", "",
              "| pass | status | reason | to recover |", "|---|---|---|---|"]
        for p_, v in sorted(gaps_passes.items()):
            L.append(f"| {p_} | {v.get('status')} | {esc(v.get('reason') or v.get('error_class') or '', 120)} | "
                     f"`{v.get('recover') or 'rerun the pass'}` |")
        L.append("")
    if rlog.get("coverage_gaps"):
        L += ["Extraction coverage gaps noted by the reviewer:", ""] + [f"- {g.get('section')}: {esc(g.get('missing'))}" for g in rlog["coverage_gaps"]] + [""]
    L += ["Not attempted by design: re-running the authors' analysis, contacting authors, and judging scientific novelty.", ""]

    # 9 graph
    L += ["## 9. Knowledge graph and validation", ""]
    if build:
        L.append(f"- Graph: {build.get('triples', '?')} triples, {build.get('nodes', '?')} nodes (`graph/{pid}.ttl`, `.jsonld`).")
        if build.get("warnings"):
            L.append(f"- Build warnings: {len(build['warnings'])} (bare accessions expanded to their canonical address, or "
                     f"address values that are not addresses left out; listed in `graph/{pid}.build.json`).")
    if val_crashed:
        L.append("- SHACL: **validation did not run** in this run (the stage crashed); conformance is unknown. "
                 "Rerun `python scripts/run.py audit WORK` once the cause is fixed.")
    if val:
        L.append(f"- SHACL: conforms={val.get('conforms')} ({val.get('violations', len(val.get('results', [])) if isinstance(val.get('results'), list) else '?')} violations); "
                 f"graph errors={len(val.get('graph_errors', [])) if isinstance(val.get('graph_errors'), list) else val.get('graph_errors', '?')}.")
    if rlog:
        L.append(f"- Review: {json.dumps(rlog.get('counts', {}))}.")
    L.append("")
    if nonconform:
        L += ["### Graph does not conform", "",
              "SHACL validation found the violations below. Per the invariants, the fix is in the data (a record that "
              "is wrong or unsupported), never in the shapes. Every result is in "
              f"`graph/{pid}.validation.json`.", "", "| rule | violations | example message |", "|---|---:|---|"]
        by_rule = val.get("violations_by_rule") or {}
        examples = {}
        for r in val.get("results") or []:
            if r.get("severity") == "Violation":
                examples.setdefault(shacl_rule_of(r), r.get("message") or r.get("component"))
        if not by_rule:  # a validation file from before violations_by_rule existed
            by_rule = {k: v for k, v in (val.get("violation_summary") or {}).items()}
        for rule, n in by_rule.items():
            L.append(f"| {esc(rule, 80)} | {n} | {esc(examples.get(rule, ''), 160)} |")
        for e in val.get("graph_errors") or []:
            L.append(f"| graph check | 1 | {esc(e, 160)} |")
        L.append("")

    from entities import report_lines  # 10 entities (entity layer; section says when the step did not run)
    L += report_lines(w, kg)

    out = w / "report"
    out.mkdir(parents=True, exist_ok=True)
    (out / "report.md").write_text("\n".join(L))
    with (out / "findings.csv").open("w", newline="") as fh:
        wr = csv.writer(fh)
        wr.writerow(["id", "severity", "status", "type", "source", "title", "concerns", "evidence", "expected", "observed", "suggestion"])
        for f in findings + passes:
            ev = next((e.get("quote") for e in f.get("evidence") or [] if e.get("quote")), "")
            c = f.get("computation") or {}
            wr.writerow([f["id"], f.get("severity"), f.get("finding_status"), f.get("finding_type"), f.get("generated_by_kind"),
                         f.get("title") or f.get("label"), ";".join(f.get("concerns", [])), ev, c.get("expected", ""),
                         c.get("observed", ""), f.get("constructive_suggestion", "")])
    mark_stage(w, "report", "done", findings=len(findings), open=len(active), graph_conforms=None if val_crashed else not nonconform)
    print(f"wrote {out / 'report.md'} ({len(L)} lines) and findings.csv ({len(findings) + len(passes)} rows)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
