#!/usr/bin/env python3
"""S12b: evidence inputs per claim -> checks/claim_evidence.json (ClaimEvidence records).

For each claim, collect the inputs a level-of-evidence judgment needs, as pointers to records that
already carry verbatim evidence. Nothing is quoted, scored, graded or thresholded here, and no model
is called: the profile is a deterministic traversal of the graph, and every record it used is listed
in `based_on`. Choosing a grading scheme (GRADE, OCEBM, ...) is left to whoever reads these inputs.

Traversal (all through records already in the graph):
  results      EvidenceLink result -> claim: supports / partially_supports = supporting,
               contradicts = contradicting. An analysis linked the same way counts as a supporting (or
               contradicting) analysis (its sample sets are traced; it is not counted as a result).
  sample sets  each supporting result's `sample_set`, plus `applied_to` of the analyses that
               produced it (`produced_by`) -> total_n (else the sum of group_counts), unit_of_analysis
  controls     groups with role control or comparator in those sample sets' group_counts, named by
               the supporting results (`groups`) or by their statistic values (`groups`)
  independent  traced sample sets, counting sets that share a group as one (a subset and its parent
               set share units). Conservative: a set without group counts cannot be shown disjoint from
               the others, so it is counted together with them (said in notes); sets with different
               groups over the same units cannot be detected (the schema records no other overlap).
  uncertainty  kinds among the supporting results' values: sd, se, iqr, range (kind range, or a min
               and a max in one result), ci (a value with ci_low and ci_high), p_value
  designs      only for a claim with a supporting result or analysis (a claim about earlier work, a
               conjecture, or a claim only contradicted here is not judged by this paper's design, even
               when it addresses a hypothesis): study designs whose tests_hypotheses meet the hypotheses
               the claim addresses (claim -> hypothesis `addresses` links); else every design of the
               paper (said in notes). design_types is the union; randomized, blinded and preregistration
               list every distinct value the selected designs state (two values = the designs disagree).
  findings     a finding bears on the claim when its `concerns` name the claim, a supporting result or
               one of its values; or, unless it is a deterministic check naming a result (it recomputes
               that result only), an analysis behind the supporting results or a design tied to the claim
               (chosen through a hypothesis, or the paper's only design: under the all-designs fallback
               with several designs, design findings are not attributed and notes says so); or, when it
               names no result, a traced sample set or group. Everything here is on the supporting side:
               a claim with no supporting result or analysis gets no design and no design findings. Then:
               finding_type check_passed -> findings_for; any other type with status confirmed or
               candidate and severity other than info -> findings_against; refuted, not_checkable and
               info findings are left out. Findings matched the same way on the contradicting side
               (contradicting results, their values and analyses) are listed in findings_on_contradicting:
               a concern about a contradicting result does not weaken the claim, nor does a passed check on
               it support it, so matching the contradicting side alone never puts a finding in for/against.
               A finding that bears on both sides (an analysis behind a supporting and a contradicting
               result, or one naming results on both sides) is listed in both.
  analytic     when the study is analytic (pkglib.analytic_study, the one decision score_rubric and
               select_checklists use too: every design type of the confirmed profile, or without one of the
               graph's study_designs, is theoretical_derivation or numerical_verification, and no empirical
               record contradicts it), the sample, control, allocation (randomized, blinded, preregistration) and
               uncertainty inputs do not apply and are not listed as missing (said in notes); "no statistic values"
               is not listed when every supporting result is derived_by a derivation step that names its equations
               (pkglib.derivation_supported, the rule of rubric D7).
               The derivation steps (`derived_by`) and the assumptions (`assumes`) of the supporting results are
               listed in based_on.

    python scripts/claim_evidence.py WORK
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from merge import load_kg_inputs  # noqa: E402
from pkglib import analytic_study, derivation_supported, mark_stage, now_iso, write_json  # noqa: E402

RUN = "run:claim-evidence"
OUT = "claim_evidence.json"
SUPPORT = ("supports", "partially_supports")
CONTRA = ("contradicts",)
CONTROL_ROLES = ("control", "comparator")
UNCERTAINTY_KINDS = ("sd", "se", "iqr", "range", "p_value")  # StatisticKind values that are uncertainty as is
TRISTATE_SLOTS = ("randomized", "blinded", "preregistration")
AGENT = {"id": "agent:paper-kg", "label": "paper-kg scripts", "agent_kind": "software", "name": "paper-kg"}


def as_list(v) -> list:
    if v is None:
        return []
    return v if isinstance(v, list) else [v]


def ids(v) -> list[str]:
    """Reference values as hashable ids: a string, a list of strings, or inlined dicts with an id (malformed
    input such as a list where one id is expected, or a nested record, never raises)."""
    out = []
    for x in as_list(v):
        if isinstance(x, dict):
            x = x.get("id")
        if isinstance(x, str) and x:
            out.append(x)
    return out


def uniq(xs) -> list:
    return list(dict.fromkeys(x for x in xs if isinstance(x, (str, int)) and x != ""))


def sample_size(ss: dict) -> int | None:
    if isinstance(ss.get("total_n"), int):
        return ss["total_n"]
    ns = [gc.get("n") for gc in as_list(ss.get("group_counts")) if isinstance(gc, dict)]
    if ns and all(isinstance(n, int) for n in ns):
        return sum(ns)
    return None


def set_groups(ss: dict) -> list[str]:
    return [g for gc in as_list(ss.get("group_counts")) if isinstance(gc, dict) for g in ids(gc.get("group"))]


def independent_sets(ss_ids: list[str], by_id: dict) -> tuple[int, int]:
    """Sample sets that share a group overlap in units: union them, count the components. A set without
    group counts cannot be shown disjoint from the others: it joins every other set of the claim.
    Returns (count, sets without group counts)."""
    parent = {s: s for s in ss_ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner: dict[str, str] = {}
    ungrouped = []
    for s in ss_ids:
        gs = set_groups(by_id.get(s, {}))
        if not gs:
            ungrouped.append(s)
        for g in gs:
            if g in owner:
                parent[find(s)] = find(owner[g])
            else:
                owner[g] = s
    for s in ungrouped:
        for o in ss_ids:
            parent[find(s)] = find(o)
    return len({find(s) for s in ss_ids}), len(ungrouped)


def uncertainty_of(results: list[dict]) -> list[str]:
    kinds = set()
    for r in results:
        vals = [v for v in as_list(r.get("values")) if isinstance(v, dict)]
        seen = {v.get("statistic_kind") for v in vals if isinstance(v.get("statistic_kind"), str)}
        kinds |= {k for k in seen if k in UNCERTAINTY_KINDS}
        if "min" in seen and "max" in seen:
            kinds.add("range")
        if any(v.get("ci_low") is not None and v.get("ci_high") is not None for v in vals):
            kinds.add("ci")
    order = ["sd", "se", "iqr", "range", "ci", "p_value"]
    return [k for k in order if k in kinds]


def value_ids(recs: list[dict]) -> set[str]:
    return {i for r in recs for v in as_list(r.get("values")) if isinstance(v, dict) for i in ids(v)}


def matches(f: dict, own: set, method: set, context: set, result_scope: set) -> bool:
    """Does the finding bear on these records? own: the claim, its results and their values; method: analyses
    and designs; context: sample sets and groups (reached only by a finding that names no result)."""
    conc = set(ids(f.get("concerns")))
    if conc & own:
        return True
    names_result = bool(conc & result_scope)
    if names_result and f.get("generated_by_kind") == "deterministic_check":
        return False  # a recomputation of another result; the analysis and sample set it names are context
    return bool(conc & method or (not names_result and conc & context))


def active(f: dict) -> bool:
    return f.get("finding_status") not in ("refuted", "not_checkable")


def against(f: dict) -> bool:
    return (f.get("finding_type") != "check_passed" and f.get("finding_status") in ("confirmed", "candidate")
            and f.get("severity") != "info")


def profile(claim: dict, kg: dict, by_id: dict, links: list[dict], analytic: bool = False) -> dict:
    cid = claim["id"]
    kinds = {k: {i for r in as_list(kg.get(k)) if isinstance(r, dict) for i in ids(r)} for k in ("results", "analyses")}
    result_scope = kinds["results"] | value_ids([r for r in as_list(kg.get("results")) if isinstance(r, dict)])

    def subjects(rels, kind):
        return uniq(s for l in links if cid in ids(l.get("link_object")) and l.get("link_relation") in rels
                    for s in ids(l.get("link_subject")) if s in kinds[kind])

    sup_links = [l for l in links if cid in ids(l.get("link_object")) and l.get("link_relation") in SUPPORT]
    con_links = [l for l in links if cid in ids(l.get("link_object")) and l.get("link_relation") in CONTRA]
    supporting, sup_analyses = subjects(SUPPORT, "results"), subjects(SUPPORT, "analyses")
    contradicting, con_linked_analyses = subjects(CONTRA, "results"), subjects(CONTRA, "analyses")
    sup_recs = [by_id[r] for r in supporting]
    con_recs = [by_id[r] for r in contradicting]

    analyses = uniq(sup_analyses + [a for r in sup_recs for a in ids(r.get("produced_by")) if a in by_id])
    con_analyses = uniq(con_linked_analyses + [a for r in con_recs for a in ids(r.get("produced_by")) if a in by_id])
    ss_ids = uniq([s for r in sup_recs for s in ids(r.get("sample_set"))]
                  + [s for a in analyses for s in ids(by_id[a].get("applied_to"))])
    ss_ids = [s for s in ss_ids if isinstance(by_id.get(s), dict)]
    ss_recs = [by_id[s] for s in ss_ids]
    sizes = sorted(set(n for n in (sample_size(s) for s in ss_recs) if n is not None))
    units = uniq(s.get("unit_of_analysis") for s in ss_recs if isinstance(s.get("unit_of_analysis"), str))
    group_ids = uniq([g for s in ss_recs for g in set_groups(s)]
                     + [g for r in sup_recs for g in ids(r.get("groups"))]
                     + [g for r in sup_recs for v in as_list(r.get("values")) if isinstance(v, dict)
                        for g in ids(v.get("groups"))])
    controls = [g for g in group_ids if isinstance(by_id.get(g), dict) and by_id[g].get("group_role") in CONTROL_ROLES]

    # designs: only for a claim with a supporting result or analysis; through the hypotheses it addresses, else all
    linked = bool(supporting or contradicting or sup_analyses or con_linked_analyses)
    supported = bool(supporting or sup_analyses)
    hyps = {h for l in links if cid in ids(l.get("link_subject")) and l.get("link_relation") == "addresses"
            for h in ids(l.get("link_object"))}
    designs_all = [d for d in as_list(kg.get("study_designs")) if isinstance(d, dict) and ids(d)]
    via_h = [d for d in designs_all if hyps & set(ids(d.get("tests_hypotheses")))]
    notes = []
    designs = []
    if supported and via_h:
        designs = via_h
        notes.append("designs: those testing a hypothesis the claim addresses")
    elif supported and designs_all:
        designs = designs_all
        notes.append("designs: every study design of the paper (none tests a hypothesis this claim addresses)")
    design_ids = [ids(d)[0] for d in designs]
    # findings on a design reach the claim only when the design is tied to it: chosen through a hypothesis, or
    # the paper's only design (under the fallback with several designs, which one the claim rests on is unknown)
    tied_designs = design_ids if (via_h and supported) or len(design_ids) == 1 else []
    if design_ids and not tied_designs:
        notes.append(f"findings on {len(design_ids)} designs not attributed: no design is tied to this claim's "
                     "hypotheses")

    # findings, matched at the level they concern (see the module docstring)
    own = {cid, *supporting} | value_ids(sup_recs)
    con_own = set(contradicting) | value_ids(con_recs)
    f_for, f_against, f_con = [], [], []
    for f in as_list(kg.get("findings")):
        if not isinstance(f, dict) or not ids(f) or not active(f):
            continue
        fid = ids(f)[0]
        if matches(f, own, {*analyses, *tied_designs}, {*ss_ids, *group_ids}, result_scope):
            if f.get("finding_type") == "check_passed":
                f_for.append(fid)
            elif against(f):
                f_against.append(fid)
        if matches(f, con_own, set(con_analyses), set(), result_scope) and (
                f.get("finding_type") == "check_passed" or against(f)):
            f_con.append(fid)

    rec: dict = {"id": f"ce:{cid}", "label": f"evidence inputs for {cid}"[:60], "for_claim": cid, "generated_by": RUN}
    dtypes = uniq(t for d in designs for t in ids(d.get("design_types")))
    if dtypes:
        rec["design_types"] = dtypes
    for slot in TRISTATE_SLOTS:
        vals = sorted(set(v for d in designs for v in ids(d.get(slot))))
        if vals:
            rec[slot] = vals
    if sizes:
        rec["sample_sizes"] = sizes
    if units:
        rec["units_of_analysis"] = units
    if controls:
        rec["control_groups"] = controls
    unc = uncertainty_of(sup_recs)
    if unc:
        rec["uncertainty_kinds"] = unc
    rec["n_supporting_results"] = len(supporting)
    n_ind, n_ungrouped = independent_sets(ss_ids, by_id) if ss_ids else (0, 0)
    rec["n_independent_sample_sets"] = n_ind
    if n_ungrouped and len(ss_ids) > 1:
        notes.append(f"independence: {n_ungrouped} sample set(s) without group counts counted together with the "
                     "others (cannot be shown disjoint)")
    if contradicting:
        rec["contradicting_results"] = contradicting
    if f_for:
        rec["findings_for"] = f_for
    if f_against:
        rec["findings_against"] = f_against
    if f_con:
        rec["findings_on_contradicting"] = f_con

    missing = []
    if not linked:
        missing.append("no result linked")
    elif not supporting and not sup_analyses:
        missing.append("no supporting result")
    if supported:
        if not designs:
            missing.append("no study design")
        else:
            missing += [f"{slot} not stated" for slot in TRISTATE_SLOTS if slot not in rec]
    if supporting or sup_analyses:
        if not ss_ids:
            missing.append("no sample set traced")
        else:
            if not sizes:
                missing.append("no sample size")
            if not units:
                missing.append("no unit of analysis")
        if not controls:
            missing.append("no control group")
        if supporting and not any(as_list(r.get("values")) for r in sup_recs):
            missing.append("no statistic values")
        elif supporting and not unc:
            missing.append("no uncertainty reported")
    if missing and analytic:
        skip = {"no sample set traced", "no sample size", "no unit of analysis", "no control group",
                "no uncertainty reported", *(f"{slot} not stated" for slot in TRISTATE_SLOTS)}
        if sup_recs and len(derivation_supported(sup_recs, kg, analytic)) == len(sup_recs):
            skip.add("no statistic values")
        kept = [m for m in missing if m not in skip]
        if len(kept) < len(missing):
            notes.append("analytic design: sample, control, allocation and uncertainty inputs do not apply")
        missing = kept
    if missing:
        rec["missing_inputs"] = missing
    if notes:
        rec["notes"] = "; ".join(notes)
    derivations = uniq(d for r in sup_recs for d in ids(r.get("derived_by")))
    assumptions = uniq(x for r in sup_recs + [by_id[d] for d in derivations if isinstance(by_id.get(d), dict)]
                       for x in ids(r.get("assumes")))
    based = ([i for l in sup_links + con_links for i in ids(l)] + supporting + contradicting + analyses + con_analyses
             + derivations + assumptions + ss_ids + group_ids + design_ids + f_for + f_against + f_con)
    rec["based_on"] = [b for b in uniq(based) if b in by_id]
    if not rec["based_on"]:
        del rec["based_on"]
    return rec


def compute(kg: dict, analytic: bool | None = None) -> list[dict]:
    """Evidence inputs per claim. `analytic` is pkglib.analytic_study's decision (main passes it with the work
    directory, so the confirmed profile decides); None decides from this graph alone."""
    if analytic is None:
        analytic = analytic_study(None, kg)
    by_id = {i: r for k, v in kg.items() if isinstance(v, list) for r in v if isinstance(r, dict) for i in ids(r)[:1]}
    for r in as_list(kg.get("results")):  # inlined statistic values have path ids after merge
        for v in as_list(r.get("values") if isinstance(r, dict) else None):
            for i in ids(v)[:1]:
                by_id.setdefault(i, v)
    links = [l for l in as_list(kg.get("evidence_links")) if isinstance(l, dict)]
    return [profile(c, kg, by_id, links, analytic) for c in as_list(kg.get("claims")) if isinstance(c, dict) and isinstance(c.get("id"), str)]


def fragment(kg: dict, recs: list[dict]) -> dict:
    frag: dict = {"extraction_runs": [{"id": RUN, "label": "evidence inputs per claim", "stage": "claim_evidence",
                                       "started_at": now_iso(), "associated_agent": [AGENT["id"]]}],
                  "claim_evidence": recs}
    if not any(isinstance(a, dict) and a.get("id") == AGENT["id"] for a in as_list(kg.get("agents"))):
        frag["agents"] = [AGENT]  # never redefine an agent an earlier fragment declared
    return frag


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    out = w / "checks" / OUT
    if out.exists():
        out.unlink()  # never read an earlier run's profiles back in
    kg = load_kg_inputs(w)
    recs = compute(kg, analytic_study(w, kg))
    write_json(out, fragment(kg, recs))
    # linked = a result or analysis is linked (supporting or contradicting), the complement of "no result linked"
    with_result = sum(1 for r in recs if "no result linked" not in (r.get("missing_inputs") or []))
    n_missing = sum(1 for r in recs if r.get("missing_inputs"))
    distinct = lambda slot: len({f for r in recs for f in r.get(slot, [])})  # noqa: E731
    n_for, n_against, n_con = distinct("findings_for"), distinct("findings_against"), distinct("findings_on_contradicting")
    mark_stage(w, "claim_evidence", "done", claims=len(recs), with_result=with_result, with_missing=n_missing)
    # ids and counts only: never paper text (confidential papers included)
    print(f"checks/{OUT}: {len(recs)} claim(s); {with_result} with a linked result or analysis; {n_missing} with missing "
          f"inputs; distinct findings: {n_for} for, {n_against} against, {n_con} on contradicting results")
    return 0


if __name__ == "__main__":
    sys.exit(main())
