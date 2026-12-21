#!/usr/bin/env python3
"""S12b: evidence inputs per claim -> checks/claim_evidence.json (ClaimEvidence records).

For each claim, collect the inputs a level-of-evidence judgment needs, as pointers to records that
already carry verbatim evidence. Nothing is quoted, scored, graded or thresholded here, and no model
is called: the profile is a deterministic traversal of the graph, and every record it used is listed
in `based_on`. Choosing a grading scheme (GRADE, OCEBM, ...) is left to whoever reads these inputs.

Traversal (all through records already in the graph):
  results      EvidenceLink result -> claim: supports / partially_supports = supporting,
               contradicts = contradicting. An analysis linked the same way counts as a supporting
               analysis (its sample sets are traced; it is not counted as a result).
  sample sets  each supporting result's `sample_set`, plus `applied_to` of the analyses that
               produced it (`produced_by`) -> total_n (else the sum of group_counts), unit_of_analysis
  controls     groups with role control or comparator in those sample sets' group_counts or named by
               the supporting results (`groups`)
  independent  traced sample sets, counting sets that share a group as one (a subset and its parent
               set share units; the schema records no other overlap)
  uncertainty  kinds among the supporting results' values: sd, se, iqr, range (kind range, or a min
               and a max in one result), ci (a value with ci_low and ci_high), p_value
  designs      study designs whose tests_hypotheses meet the hypotheses the claim addresses
               (claim -> hypothesis `addresses` links); else every design of the paper (said in notes).
               Only for a claim with a linked result or analysis, or one that addresses a tested
               hypothesis: a claim about earlier work is not judged by this paper's design.
               design_types is the union; randomized, blinded and preregistration list every distinct
               value the selected designs state (two values = the designs disagree).
  findings     findings whose `concerns` meet the claim, its results or their values; also, unless the
               finding is a deterministic check naming a result (it recomputes that result only), findings
               naming an analysis behind the claim, and findings naming no result but one of its sample sets:
               finding_type check_passed -> findings_for; any other type with status confirmed or
               candidate -> findings_against; refuted and not_checkable findings are left out.

    python scripts/claim_evidence.py WORK
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from merge import load_kg_inputs  # noqa: E402
from pkglib import mark_stage, now_iso, write_json  # noqa: E402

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


def uniq(xs) -> list:
    return list(dict.fromkeys(x for x in xs if x is not None and x != ""))


def sample_size(ss: dict) -> int | None:
    if isinstance(ss.get("total_n"), int):
        return ss["total_n"]
    ns = [gc.get("n") for gc in as_list(ss.get("group_counts")) if isinstance(gc, dict)]
    if ns and all(isinstance(n, int) for n in ns):
        return sum(ns)
    return None


def independent_sets(ss_ids: list[str], by_id: dict) -> int:
    """Sample sets that share a group overlap in units: union them, count the components."""
    parent = {s: s for s in ss_ids}

    def find(x):
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    owner: dict[str, str] = {}
    for s in ss_ids:
        for gc in as_list(by_id.get(s, {}).get("group_counts")):
            g = gc.get("group") if isinstance(gc, dict) else None
            if not g:
                continue
            if g in owner:
                parent[find(s)] = find(owner[g])
            else:
                owner[g] = s
    return len({find(s) for s in ss_ids})


def uncertainty_of(results: list[dict]) -> list[str]:
    kinds = set()
    for r in results:
        vals = [v for v in as_list(r.get("values")) if isinstance(v, dict)]
        seen = {v.get("statistic_kind") for v in vals}
        kinds |= {k for k in seen if k in UNCERTAINTY_KINDS}
        if "min" in seen and "max" in seen:
            kinds.add("range")
        if any(v.get("ci_low") is not None and v.get("ci_high") is not None for v in vals):
            kinds.add("ci")
    order = ["sd", "se", "iqr", "range", "ci", "p_value"]
    return [k for k in order if k in kinds]


def profile(claim: dict, kg: dict, by_id: dict, links: list[dict]) -> dict:
    cid = claim["id"]
    kinds = {k: {r.get("id") for r in as_list(kg.get(k)) if isinstance(r, dict)} for k in ("results", "analyses")}
    result_scope = set(kinds["results"]) | {v.get("id") for r in as_list(kg.get("results")) if isinstance(r, dict)
                                            for v in as_list(r.get("values")) if isinstance(v, dict) and v.get("id")}
    sup_links = [l for l in links if l.get("link_object") == cid and l.get("link_relation") in SUPPORT]
    con_links = [l for l in links if l.get("link_object") == cid and l.get("link_relation") in CONTRA]
    supporting = uniq(l.get("link_subject") for l in sup_links if l.get("link_subject") in kinds["results"])
    sup_analyses = uniq(l.get("link_subject") for l in sup_links if l.get("link_subject") in kinds["analyses"])
    contradicting = uniq(l.get("link_subject") for l in con_links if l.get("link_subject") in kinds["results"])
    con_analyses = uniq(l.get("link_subject") for l in con_links if l.get("link_subject") in kinds["analyses"])
    sup_recs = [by_id[r] for r in supporting]

    analyses = uniq(sup_analyses + [a for r in sup_recs for a in as_list(r.get("produced_by")) if a in by_id])
    ss_ids = uniq([s for r in sup_recs for s in as_list(r.get("sample_set"))]
                  + [s for a in analyses for s in as_list(by_id[a].get("applied_to"))])
    ss_ids = [s for s in ss_ids if s in by_id]
    ss_recs = [by_id[s] for s in ss_ids]
    sizes = sorted(set(n for n in (sample_size(s) for s in ss_recs) if n is not None))
    units = uniq(s.get("unit_of_analysis") for s in ss_recs)
    group_ids = uniq([gc.get("group") for s in ss_recs for gc in as_list(s.get("group_counts")) if isinstance(gc, dict)]
                     + [g for r in sup_recs for g in as_list(r.get("groups"))])
    controls = [g for g in group_ids if by_id.get(g, {}).get("group_role") in CONTROL_ROLES]

    # designs: through the hypotheses the claim addresses, else every design of the paper
    hyps = {l.get("link_object") for l in links if l.get("link_subject") == cid and l.get("link_relation") == "addresses"}
    designs_all = [d for d in as_list(kg.get("study_designs")) if isinstance(d, dict) and d.get("id")]
    via_h = [d for d in designs_all if hyps & set(as_list(d.get("tests_hypotheses")))]
    linked = bool(supporting or contradicting or sup_analyses or con_analyses)
    notes = []
    if via_h:
        designs = via_h
        notes.append("designs: those testing a hypothesis the claim addresses")
    elif linked and designs_all:
        designs = designs_all
        notes.append("designs: every study design of the paper (none tests a hypothesis this claim addresses)")
    else:
        designs = []

    # findings concerning the claim or the records behind it, matched at the level the finding is about:
    #  - a deterministic check that names a result recomputes that result's numbers (the analysis and sample set
    #    it also names are context): it reaches only claims resting on that result or its values;
    #  - any other finding naming an analysis is about the method: it reaches every claim whose results it produced;
    #  - a sample set reaches the claim only through a finding that names no result (a check on one result is
    #    not attributed to every claim whose results share its sample set).
    own = {cid, *supporting, *contradicting}
    for r in supporting + contradicting:
        own |= {v.get("id") for v in as_list(by_id[r].get("values")) if isinstance(v, dict) and v.get("id")}
    an_scope = {*analyses, *con_analyses}
    f_for, f_against = [], []
    for f in as_list(kg.get("findings")):
        if not isinstance(f, dict) or not f.get("id"):
            continue
        conc = set(as_list(f.get("concerns")))
        names_result = bool(conc & result_scope)
        if conc & own:
            pass
        elif names_result and f.get("generated_by_kind") == "deterministic_check":
            continue
        elif not (conc & an_scope or (not names_result and conc & set(ss_ids))):
            continue
        st = f.get("finding_status")
        if st in ("refuted", "not_checkable"):
            continue
        if f.get("finding_type") == "check_passed":
            f_for.append(f["id"])
        elif st in ("confirmed", "candidate"):
            f_against.append(f["id"])

    rec: dict = {"id": f"ce:{cid}", "label": f"evidence inputs for {cid}"[:60], "for_claim": cid, "generated_by": RUN}
    dtypes = uniq(t for d in designs for t in as_list(d.get("design_types")))
    if dtypes:
        rec["design_types"] = dtypes
    for slot in TRISTATE_SLOTS:
        vals = sorted(set(d.get(slot) for d in designs if d.get(slot)))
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
    rec["n_independent_sample_sets"] = independent_sets(ss_ids, by_id) if ss_ids else 0
    if contradicting:
        rec["contradicting_results"] = contradicting
    if f_for:
        rec["findings_for"] = f_for
    if f_against:
        rec["findings_against"] = f_against

    missing = []
    if not linked:
        missing.append("no result linked")
    elif not supporting and not sup_analyses:
        missing.append("no supporting result")
    if linked or designs:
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
    if missing:
        rec["missing_inputs"] = missing
    if notes:
        rec["notes"] = "; ".join(notes)
    based = ([l.get("id") for l in sup_links + con_links] + supporting + contradicting + analyses + con_analyses
             + ss_ids + group_ids + [d["id"] for d in designs] + f_for + f_against)
    rec["based_on"] = [b for b in uniq(based) if b in by_id]
    if not rec["based_on"]:
        del rec["based_on"]
    return rec


def compute(kg: dict) -> list[dict]:
    by_id = {r["id"]: r for k, v in kg.items() if isinstance(v, list) for r in v if isinstance(r, dict) and r.get("id")}
    for r in as_list(kg.get("results")):  # inlined statistic values have path ids after merge
        for v in as_list(r.get("values") if isinstance(r, dict) else None):
            if isinstance(v, dict) and v.get("id"):
                by_id.setdefault(v["id"], v)
    links = [l for l in as_list(kg.get("evidence_links")) if isinstance(l, dict)]
    return [profile(c, kg, by_id, links) for c in as_list(kg.get("claims")) if isinstance(c, dict) and c.get("id")]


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
    recs = compute(kg)
    write_json(out, fragment(kg, recs))
    with_result = sum(1 for r in recs if r["n_supporting_results"] or r.get("contradicting_results"))
    n_missing = sum(1 for r in recs if r.get("missing_inputs"))
    n_for = sum(len(r.get("findings_for", [])) for r in recs)
    n_against = sum(len(r.get("findings_against", [])) for r in recs)
    mark_stage(w, "claim_evidence", "done", claims=len(recs), with_result=with_result, with_missing=n_missing)
    # ids and counts only: never paper text (confidential papers included)
    print(f"checks/{OUT}: {len(recs)} claim(s); {with_result} with a linked result; {n_missing} with missing inputs; "
          f"{n_for} finding link(s) for, {n_against} against")
    return 0


if __name__ == "__main__":
    sys.exit(main())
