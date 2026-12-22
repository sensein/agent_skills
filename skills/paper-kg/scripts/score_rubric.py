#!/usr/bin/env python3
"""S11: reproducibility rubric (D1-D8, each 0-3) -> checks/reproducibility.json.

Scores are first *suggested* from the knowledge graph by fixed rules (below), each with the
record ids it is based on. The model then reviews them in checks/_rubric.json and may
override any dimension, with a rationale and the ids it relied on; an override without
`based_on` (or `not_applicable` with a reason) is refused. The report shows both the rule
suggestion and the final score, so overrides are visible.

The independent review (checks/_review.json, prompts/judge_review.md) may also correct a score. The
review runs before this stage and apply_review.py leaves operations on `rubric:*` ids to it: a
`correct` with slot `score` (0-3) or `not_applicable` (true), a `note` (the rationale) and `based_on`
(known record ids, the same requirement as above) replaces the rule or checks/_rubric.json score;
the record then gains `revised_by: [run:review]`, so the judge's change is told apart from the host
model's overrides (source `judge` in rubric_report.json). Any other operation on a rubric score
(`set_status`: scores have no status) is refused and listed with the other refused overrides.

checks/_rubric.json (all keys optional):
  {"scores": {"D4_method_parameter_completeness": {"score": 2, "based_on": ["par:m", "jf:x"],
                                                    "rationale": "..."},
              "D5_materials_availability": {"not_applicable": true, "rationale": "..."}},
   "robustness_flags": ["single_site", "single_device"],
   "minimum_information_needed": ["filter type and order for the signal smoothing step", "..."]}

Rules (the level descriptions are in references/rubric.md):
  D1 data       3 open dataset probe | 2 controlled-access probe or statement naming a process
                1 "on request" statement | 0 no statement (negative fact)
                n/a: see "Not applicable" below
  D2 code       3 open repo with release/tag and license | 2 open repo | 1 software named, or a repository
                linked whose access could not be checked | 0 none
                n/a: see "Not applicable" below
  D3 env        3 dependency lockfile/container/workflow in repo | 2 versions given | 1 software named | 0
                (0 rests on the software checklist assessments, else the analyses run without named software)
                n/a: D2 is n/a and no software is named, or the checklist answers every software item not_applicable
                     and nothing in the graph contradicts it (see below)
  D4 params     3 >=90% of parameters stated with value and no parameter/method finding | 2 >=60% | 1 steps/params
                named | 0. A parameter/method finding: not refuted, severity major or critical, and of type
                reporting_omission or reproducibility_barrier, or of any other non-passing type when it concerns
                a parameter or a process step; candidate and not_checkable findings count. The rationale counts them by
                type and severity, also when only steps (no parameters) were extracted.
  D5 materials  3 all materials open with identifiers | 2 on request/licensed | 1 described only | 0 unavailable | n/a none
  D6 analysis   3 preregistration + analyses with software functions | 2 tests and functions named | 1 tests named | 0
                analytic study (every design type theoretical_derivation or numerical_verification; preregistration,
                randomization and blinding do not apply): 3 derivation steps with their equations + assumptions stated
                + every analysis tied to software | 2 derivation steps with equations + assumptions or software-tied
                analyses | 1 derivation steps, equations or tests named | 0
  D7 results    3 source data provided | 2 statistics reported and no failed major/critical checks | 1 partial | 0
                a result counts as supported when it carries statistics OR, in an analytic study only, is derived_by
                a derivation step that names its equations (an analytic result's support is its derivation, not a
                statistic; in an empirical study a derivation step does not stand in for statistics;
                pkglib.derivation_supported)
  D8 general.   3 external validation | 2 limitations + population/setting described | 1 limitations | 0
                analytic study: the validity range stated by assumptions (a scope, or kind parameter_regime) counts as
                the setting described; alone it scores 1
  "Analytic study" is one decision, pkglib.analytic_study: every design type of the confirmed
  extractions/profile.json (or, without a confirmed profile, of the graph's study_designs) is analytic, and the
  graph holds no empirical records (pkglib.empirical_evidence: populations, sample sets, groups, ethics/consent
  statements, analyses other than a test-free numerical verification, statistic values other than a numerical
  check's) that contradict it.

Not applicable (D1-D3): an n/a must never hide a reproducibility gap; when it is not allowed the dimension scores
normally (0 when nothing is shared) and the rationale says why n/a was refused.
  - "nothing empirical / no code" n/a needs all of: (a) the flow passes completed (state.json stages.flow.passes
    records every pass A-E done; a missing record is not completed), (b) every declared design type is in
    pkglib.NON_EMPIRICAL_DESIGN_TYPES (profile.json design_types and StudyDesign records; none declared is not
    enough), (c) no nf:no-data-statement / nf:no-code-statement and no pkglib.empirical_evidence record (populations,
    sample sets, groups, ethics/consent statements, analyses other than a test-free numerical verification, any
    statistic value except error_norm / convergence_order / asymptotic_value without a CI) - plus none of the dimension's own records (D1: dataset, data statement,
    dataset probe; D2: software, repository probe, code statement, any analysis).
  D4 n/a: D1 and D2 are both n/a by these rules, no parameter is extracted and no parameter/method finding exists
    (a derivation rests on assumptions and equations, which D6 and D8 score).
  - a checklist n/a answer is refused when the graph contradicts it: a dataset record (withheld ones too), a result
    or analysis, a software record, an availability negative fact, or the dimension's own statement or probe.
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from merge import load_kg_inputs  # noqa: E402
from pkglib import (NON_EMPIRICAL_DESIGN_TYPES, analytic_study, derivation_steps, derivation_supported,  # noqa: E402
                    empirical_evidence, load_profile, mark_stage, now_iso, read_json, write_json)

RUN = "run:rubric"
REVIEW_RUN = "run:review"
DIMS = ["D1_data_availability", "D2_code_availability", "D3_computational_environment",
        "D4_method_parameter_completeness", "D5_materials_availability", "D6_analysis_transparency",
        "D7_result_verifiability", "D8_generalizability"]


def ids(recs) -> list[str]:
    return [r["id"] for r in recs if r.get("id")]


def listing(xs: list[str], shown: int = 12) -> str:
    """Ids for a rationale: the first `shown`, then how many more (never cut silently)."""
    return ", ".join(xs[:shown]) + (f" and {len(xs) - shown} more" if len(xs) > shown else "")


# checklist topics (references/guidelines/*.yaml, profile items) whose answers bear on D1-D3
TOPICS = {"D1": {"data_availability"}, "D2": {"code_availability", "code"}, "D3": {"software"}}
# D4: finding types that are about parameters/methods by type alone; other types count when they concern one
D4_TYPES = {"reporting_omission", "reproducibility_barrier"}
# Design types (DesignType enum) of work with no data of its own: defined once, in pkglib (the analytic designs plus
# narrative_review and commentary); references/rubric.md documents it.
NON_EMPIRICAL_DESIGNS = NON_EMPIRICAL_DESIGN_TYPES
# negative facts that are themselves an availability gap: never hidden behind an n/a
AVAILABILITY_NEGS = {"nf:no-data-statement", "nf:no-code-statement", "nf:no-repository-link", "nf:no-software-versions"}


def item_topics() -> dict[str, str]:
    """Full checklist item id (e.g. core:data-availability) -> topic, from the guideline and profile files."""
    import yaml
    from pkglib import SKILL_DIR
    out = {}
    for d in ("guidelines", "profiles"):
        for f in sorted((SKILL_DIR / "references" / d).glob("*.yaml")):
            y = yaml.safe_load(f.read_text()) or {}
            for it in (y.get("items") or []) + (y.get("checklist_items") or []):
                if it.get("id") and it.get("topic"):
                    out[it["id"]] = it["topic"]
    return out


def assessments_for(kg: dict, dim: str, topics: dict[str, str]) -> list[dict]:
    out = []
    for a in kg.get("checklist_assessments", []) or []:
        ck = (a.get("checklist") or "").removeprefix("profile:")
        if topics.get(f"{ck}:{a.get('item_id')}") in TOPICS[dim]:
            out.append(a)
    return out


def all_not_applicable(assess: list[dict]) -> bool:
    return bool(assess) and all(a.get("verdict") == "not_applicable" for a in assess)


def flow_status(w: Path) -> tuple[bool, str]:
    """(completed, detail): the flow passes A-E are each recorded done in state.json (stages.flow.passes) and their
    fragment is on disk. A pass with no recorded status is not completed."""
    from pkglib import FLOW_PASS_STEMS, load_state
    rec = (load_state(w).get("stages", {}).get("flow", {}) or {}).get("passes", {}) or {}
    bad = []
    for p, stem in FLOW_PASS_STEMS.items():
        st = (rec.get(p) or {}).get("status")
        if st != "done":
            bad.append(f"{p} {st or 'not recorded'}")
        elif not (w / "extractions" / f"{stem}.json").is_file():
            bad.append(f"{p} fragment missing")
    return (not bad), ("flow passes A-E done" if not bad else "flow passes not completed: " + ", ".join(bad))


def design_types(kg: dict, ctx: dict) -> list[str]:
    return sorted({t for t in ctx.get("design_types") or []} |
                  {t for d in kg.get("study_designs", []) or [] for t in d.get("design_types") or []})


def suggest(kg: dict, topics: dict[str, str] | None = None, ctx: dict | None = None,
            analytic: bool | None = None) -> dict[str, dict]:
    """ctx: {"flow_complete": bool, "flow_detail": str, "design_types": [...]} from the work directory (main()).
    Without it the flow counts as not completed, so no "nothing empirical / no code" n/a is given.
    `analytic` is pkglib.analytic_study's decision (main passes it with the work directory, so the confirmed profile
    decides); None decides from this graph alone (its study_designs and empirical records)."""
    if analytic is None:
        analytic = analytic_study(None, kg)
    topics = item_topics() if topics is None else topics
    ctx = ctx or {}
    st = kg.get("statements", [])
    probes = kg.get("artifact_probes", [])
    negs = {n["id"]: n for n in kg.get("negative_facts", [])}
    sw = kg.get("software", [])
    params = kg.get("parameters", [])
    steps = kg.get("process_steps", [])
    mats = kg.get("materials", [])
    analyses = kg.get("analyses", [])
    results = kg.get("results", [])
    findings = kg.get("findings", [])
    lims = kg.get("limitations", [])
    pops = kg.get("populations", [])
    designs = kg.get("study_designs", [])
    datasets = kg.get("datasets", [])
    out: dict[str, dict] = {}

    def put(dim, score, based, why):
        out[dim] = {"score": score, "based_on": list(dict.fromkeys(b for b in based if b)), "rationale": why}

    def na(dim, based, why):
        out[dim] = {"not_applicable": True, "based_on": list(dict.fromkeys(b for b in based if b)), "rationale": why}

    ca = {d: assessments_for(kg, d, topics) for d in TOPICS}
    with_stats = [r for r in results if r.get("values")]
    empirical = [e["id"] for e in empirical_evidence(kg)]  # the one "something empirical" test (pkglib)
    avail_negs = sorted(k for k in negs if k in AVAILABILITY_NEGS)
    dts = design_types(kg, ctx)
    data_st = [s for s in st if s.get("statement_type") == "data_availability"]
    code_st = [s for s in st if s.get("statement_type") == "code_availability"]
    ds_probes = [p for p in probes if p.get("artifact_kind") == "dataset"]
    code_probes = [p for p in probes if p.get("artifact_kind") == "code_repository"]
    # records that contradict a checklist n/a answer (any dimension): data, results, analyses, software, gaps
    contra = ids(datasets) + ids(results) + ids(analyses) + ids(sw) + avail_negs
    own = {"D1": ids(data_st) + ids(ds_probes), "D2": ids(code_st) + ids(code_probes), "D3": []}

    def checklist_na(dim: str) -> tuple[bool, str]:
        """(allowed, note): every topic item answered not_applicable and nothing in the graph contradicts it."""
        if not all_not_applicable(ca[dim]):
            return False, ""
        against = own[dim] + contra
        if against:
            return False, (f" The checklist answers this not applicable, but the graph contradicts it "
                           f"({listing(against)}), so it is scored.")
        return True, ""

    def nothing_na(dim_records: list[str], neg_id: str) -> tuple[bool, str]:
        """(allowed, why not): the "nothing empirical / no code" n/a, by conditions (a), (b), (c). The empirical
        records are pkglib.empirical_evidence's; the dimension's own records (D2: software and every analysis, since
        any analysis runs code) are passed in."""
        why = []
        if not ctx.get("flow_complete"):
            why.append(ctx.get("flow_detail") or "flow pass status not recorded")
        bad_dt = [t for t in dts if t not in NON_EMPIRICAL_DESIGNS]
        if not dts:
            why.append("no design type is declared")
        elif bad_dt:
            why.append(f"design type(s) {', '.join(bad_dt)} are empirical")
        if neg_id in negs:
            why.append(f"{neg_id} records a missing availability statement")
        ev = list(dict.fromkeys(dim_records + empirical))
        if ev:
            why.append(f"records exist ({listing(ev)})")
        return (not why), ("" if not why else " Not applicable was not allowed: " + "; ".join(why) + ".")

    # D1
    open_ds = [p for p in probes if p.get("artifact_kind") == "dataset" and p.get("access_class") == "open"]
    ctrl = [p for p in probes if p.get("access_class") == "controlled_access"] + \
           [d for d in datasets if d.get("access_class") == "controlled_access"]
    ck_ok, ck_note = checklist_na("D1")
    nn_ok, nn_note = nothing_na(ids(datasets) + ids(data_st) + ids(ds_probes), "nf:no-data-statement")
    d1_note = ck_note  # the refused "nothing empirical" n/a is explained where it mattered: the 0 branch
    if ck_ok:
        na("D1_data_availability", ids(ca["D1"]), "The checklist answers data availability as not applicable and "
                                                  "nothing in the graph contradicts it.")
    elif nn_ok:
        na("D1_data_availability", [], f"No data are used: {ctx.get('flow_detail')}, design type(s) {', '.join(dts)} "
                                       "are non-empirical, and no dataset, data statement, sample, result or analysis "
                                       "was extracted.")
    elif open_ds:
        put("D1_data_availability", 3, ids(open_ds), "An open dataset was reachable on the check date." + d1_note)
    elif ctrl:
        put("D1_data_availability", 2, ids(ctrl), "Data are in a controlled-access resource with a named process." + d1_note)
    elif data_st:
        txt = " ".join(s.get("text", "") for s in data_st).lower()
        put("D1_data_availability", 1 if "request" in txt else 2 if any(k in txt for k in ("controlled", "nda", "dbgap", "application")) else 1,
            ids(data_st), "A data availability statement exists without an open, persistent location." + d1_note)
    else:
        put("D1_data_availability", 0, [k for k in negs if "data" in k] + ids(ca["D1"]) + ids(datasets) or ["pub"],
            "No data availability statement." + d1_note + nn_note)
    # D2
    # a repository whose page answered but whose host API was rate limited: license and release are unchecked
    limited = [p for p in code_probes if "api_status=rate_limited" in (p.get("repo_features") or [])]
    repos = [p for p in code_probes if p.get("access_class") == "open" and p not in limited]
    linked = [p for p in code_probes if p.get("access_class") != "open" or p in limited]
    ck_ok, ck_note = checklist_na("D2")
    nn_ok, nn_note = nothing_na(ids(sw) + ids(code_st) + ids(code_probes) + ids(analyses), "nf:no-code-statement")
    d2_note = ck_note
    if ck_ok:
        na("D2_code_availability", ids(ca["D2"]), "The checklist answers code availability as not applicable and "
                                                  "nothing in the graph contradicts it.")
    elif nn_ok:
        na("D2_code_availability", [], f"No code is used: {ctx.get('flow_detail')}, design type(s) {', '.join(dts)} "
                                       "are non-empirical, and no software, code repository, code statement, sample, "
                                       "result or analysis was extracted.")
    elif repos:
        feats = {f.split("=", 1)[0]: f.split("=", 1)[1] for p in repos for f in p.get("repo_features", [])}
        rel = feats.get("has_release") == "True" or feats.get("has_tag") == "True"
        lic = any(p.get("license") and p["license"] != "NOASSERTION" for p in repos)
        put("D2_code_availability", 3 if rel and lic else 2, ids(repos),
            "Open repository" + (" with a release/tag and a license." if rel and lic else "; no release/tag or no license.")
            + d2_note)
    elif linked:
        dead = [p for p in linked if p.get("access_class") == "dead"]
        why = sorted({"host API rate limited, so license and release could not be checked" if p in limited else
                      p.get("failure_reason") or p.get("access_class") for p in linked})
        put("D2_code_availability", 1, ids(linked) + ids(sw),
            ("A code repository is linked but no longer resolves." if len(dead) == len(linked) else
             "A code repository is linked but its access could not be checked (" + "; ".join(why) +
             "); rescore after an online probe.") + d2_note)
    elif sw:
        put("D2_code_availability", 1, ids(sw) + [k for k in negs if "code" in k],
            "Software is named; no code is shared." + d2_note)
    else:
        put("D2_code_availability", 0, [k for k in negs if "code" in k] + ids(code_st) + ids(ca["D2"]) or ids(analyses[:20]),
            "No code is shared and no software is named." + d2_note + nn_note)
    # D3
    env = [p for p in repos if any(f.startswith(("has_dependency_file", "has_container", "has_workflow")) and not f.endswith("=[]")
                                   for f in p.get("repo_features", []))]
    versioned = [s for s in sw if s.get("version")]
    d3_ok, d3_note = checklist_na("D3")
    if out["D2_code_availability"].get("not_applicable") and not sw:
        na("D3_computational_environment", ids(ca["D3"]), "No software is used (D2 is not applicable), so there is "
                                                          "no computational environment to describe.")
    elif d3_ok and not env:
        na("D3_computational_environment", ids(ca["D3"]), "The checklist answers the software items as not applicable "
                                                          "and nothing in the graph contradicts it.")
    elif env:
        put("D3_computational_environment", 3, ids(env), "The repository declares dependencies, a container or a workflow."
            + d3_note)
    elif versioned:
        put("D3_computational_environment", 2, ids(versioned), "Software versions are given." + d3_note)
    elif sw:
        put("D3_computational_environment", 1, ids(sw) + [k for k in negs if "version" in k],
            "Software is named without versions." + d3_note)
    else:  # the checklist's software answers, else the analyses run without software, else the availability gaps
        basis = ids(ca["D3"]) or ids(analyses[:20]) or ids(repos + linked) or ids(code_st) or avail_negs
        if not d3_note:  # why not n/a: D3 follows D2, which is scored
            d3_note = " Not applicable was not allowed: D2 is scored, not n/a."
        # the publication record only when n/a was refused and no other record exists: an unbacked 0 fails SHACL I9
        if not basis:
            basis, d3_note = ["pub"], d3_note + " No record bears on the environment, so the basis is the publication."
        put("D3_computational_environment", 0, basis,
            "No software or environment information" + (" (checklist: " + ", ".join(sorted({a.get("verdict") or "?"
                                                                                           for a in ca["D3"]})) + ")."
                                                        if ca["D3"] else ".") + d3_note)
    # D4
    method_ids = set(ids(params)) | set(ids(steps))
    omissions = [f for f in findings if f.get("finding_status") != "refuted" and f.get("severity") in ("major", "critical")
                 and f.get("finding_type") != "check_passed"
                 and (f.get("finding_type") in D4_TYPES or method_ids & set(f.get("concerns") or []))]
    by = {}
    for f in omissions:
        k = f"{f.get('finding_type')}/{f.get('severity')}"
        by[k] = by.get(k, 0) + 1
    fnote = (f"{len(omissions)} major/critical parameter or method finding(s)" +
             (" (" + ", ".join(f"{k} {v}" for k, v in sorted(by.items())) + ")" if by else "") + ".")
    if params:
        full = [p for p in params if p.get("parameter_status") in ("stated", "in_code") and (p.get("value_text") or p.get("numeric_value") is not None)]
        frac = len(full) / len(params)
        score = 3 if frac >= 0.9 and not omissions else 2 if frac >= 0.6 else 1
        put("D4_method_parameter_completeness", score, ids(params[:20]) + ids(omissions),
            f"{len(full)}/{len(params)} parameters stated with a value; " + fnote)
    elif (out["D1_data_availability"].get("not_applicable") and out["D2_code_availability"].get("not_applicable")
          and not omissions):
        # no data and no code (both n/a by the rules above), no parameter and no parameter/method finding: what a
        # derivation rests on is its assumptions and equations, scored by D6 and D8
        na("D4_method_parameter_completeness", ids(steps[:20]),
           "No parameters apply: no data are used and no code is run (D1 and D2 are not applicable), no parameter "
           "was extracted and no parameter or method finding was raised"
           + (f"; the {len(steps)} method step(s) are derivations or arguments, scored by D6." if steps else "."))
    elif steps:
        put("D4_method_parameter_completeness", 1, ids(steps[:20]) + ids(omissions),
            "Steps are named; no parameters were extracted; " + fnote)
    else:
        put("D4_method_parameter_completeness", 0, ids(omissions) or ["pub"],
            "No method steps or parameters were extracted; " + fnote)
    # D5
    if not mats:
        out["D5_materials_availability"] = {"not_applicable": True, "based_on": [],
                                            "rationale": "No materials, stimuli or instruments were extracted."}
    else:
        acc = [m.get("access_class") for m in mats]
        if all(a == "open" for a in acc) and all(m.get("identifiers") or m.get("source_url") for m in mats):
            put("D5_materials_availability", 3, ids(mats), "All materials are open with identifiers.")
        elif any(a in ("on_request", "commercial_license", "registration_required", "controlled_access") for a in acc):
            put("D5_materials_availability", 2, ids(mats), "Materials are available on request or under a license.")
        elif any(a == "dead" for a in acc):
            put("D5_materials_availability", 0, ids(mats), "A material's location no longer resolves.")
        else:
            put("D5_materials_availability", 1, ids(mats), "Materials are described but no access route is given.")
    # D6
    derivs, derivs_eq = derivation_steps(kg)
    prereg = [d for d in designs if d.get("preregistration") == "yes"] + [s for s in st if s.get("statement_type") == "preregistration"]
    named = [a for a in analyses if a.get("test_name")]
    funcs = [a for a in analyses if a.get("software_function") or a.get("uses_software")]
    if analytic:
        asm = kg.get("assumptions", [])
        all_tied = len(funcs) == len(analyses)
        na_rule = " Preregistration, randomization and blinding do not apply to an analytic study (rule)."
        if derivs_eq and asm and all_tied:
            put("D6_analysis_transparency", 3, ids(derivs_eq[:20]) + ids(asm[:20]) + ids(funcs),
                "Derivation steps name their equations, assumptions are stated"
                + (" and every analysis is tied to software." if analyses else " and no numerical analysis is described.") + na_rule)
        elif derivs_eq and (asm or funcs):
            put("D6_analysis_transparency", 2, ids(derivs_eq[:20]) + ids(asm[:20]) + ids(funcs),
                "Derivation steps name their equations; " + ("assumptions are stated" if asm else "no assumption is stated")
                + ("" if all_tied else f"; {len(analyses) - len(funcs)} analysis/analyses not tied to software") + "." + na_rule)
        elif derivs or kg.get("equations") or named:
            put("D6_analysis_transparency", 1, ids(derivs[:20]) + ids(kg.get("equations", [])[:20]) + ids(named),
                "Derivation steps, equations or tests are named, without derivation steps tied to equations." + na_rule)
        else:
            put("D6_analysis_transparency", 0, ["pub"], "No derivation or analysis detail was extracted." + na_rule)
    elif prereg and funcs:
        put("D6_analysis_transparency", 3, ids(prereg) + ids(funcs), "Preregistered, with analyses tied to software functions.")
    elif funcs:
        put("D6_analysis_transparency", 2, ids(funcs) + [k for k in negs if "registration" in k], "Tests and software functions are named; no preregistration.")
    elif named:
        put("D6_analysis_transparency", 1, ids(named), "Tests are named without implementation details.")
    else:
        put("D6_analysis_transparency", 0, ["pub"], "No analysis detail was extracted.")
    # D7
    source = [d for d in datasets if (d.get("dataset_role") or "").lower() in ("source_data", "source data", "figure_source_data")]
    failed = [f for f in findings if f.get("generated_by_kind") == "deterministic_check" and f.get("finding_status") == "confirmed"
              and f.get("finding_type") != "check_passed" and f.get("severity") in ("major", "critical")]
    derived = [r for r in derivation_supported(results, kg, analytic) if not r.get("values")]
    with_stats = [r for r in results if r.get("values")] + derived
    if source:
        put("D7_result_verifiability", 3, ids(source), "Source data for results are provided.")
    elif with_stats and not failed and len(with_stats) >= 0.6 * max(1, len(results)):
        put("D7_result_verifiability", 2, ids(with_stats[:20]) + ids(derivs_eq[:20] if derived else []),
            ("Results carry statistics or a derivation with its equations" if derived else "Results carry statistics")
            + " and the deterministic checks raise no major failure.")
    elif with_stats:
        put("D7_result_verifiability", 1, ids(with_stats[:10]) + ids(failed),
            f"{len(with_stats)}/{len(results)} results carry statistics"
            + (f" ({len(derived)} derived by a derivation step with its equations)" if derived else "")
            + f"; {len(failed)} major/critical check failure(s).")
    else:
        put("D7_result_verifiability", 0, ids(results[:10]) or ["pub"],
            "Results are stated without statistics" + (" or derivations." if analytic else "."))
    # D8
    ext = [a for a in analyses if "external" in (a.get("validation_scheme") or "").lower()]
    described = [p for p in pops if p.get("population_description") or p.get("recruitment")] + [d for d in designs if d.get("setting")]
    if analytic:
        described += [x for x in kg.get("assumptions", []) if x.get("scope") or x.get("assumption_kind") == "parameter_regime"]
    if ext:
        put("D8_generalizability", 3, ids(ext), "An external validation is reported.")
    elif lims and described:
        put("D8_generalizability", 2, ids(lims) + ids(described), "Limitations are stated and the population and setting are described.")
    elif lims:
        put("D8_generalizability", 1, ids(lims), "Limitations are stated.")
    elif analytic and described:
        put("D8_generalizability", 1, ids(described), "The validity range is stated through the assumptions; no limitation is stated.")
    else:
        put("D8_generalizability", 0, ["pub"], "Generalizability is not discussed.")
    return out


def review_overrides(w: Path, known: set[str]) -> tuple[dict[str, dict], list[str]]:
    """Operations of checks/_review.json that target rubric:<dimension>: {dimension: override}, refused ones.
    Applied only when the review overlay exists (apply_review.py ran), so revised_by names a run of the graph."""
    rev = read_json(w / "checks" / "_review.json", {}) or {}
    out: dict[str, dict] = {}
    problems: list[str] = []
    for i, op in enumerate(rev.get("operations") or []):
        tid = op.get("target") if isinstance(op, dict) else None
        if not (isinstance(tid, str) and tid.startswith("rubric:")):
            continue
        d, kind = tid.split(":", 1)[1], op.get("op")
        where = f"review op {i} {kind} {tid}"
        based = op.get("based_on") or []
        based = [based] if isinstance(based, str) else list(based)
        unknown = [b for b in based if b not in known]
        if d not in DIMS:
            problems.append(f"{where}: refused (unknown dimension)")
        elif kind == "drop":
            continue  # applied as a drop by the review overlay (zz_review.json)
        elif kind != "correct":
            problems.append(f"{where}: refused (a rubric score is changed with `correct` on slot score or "
                            "not_applicable)")
        elif REVIEW_RUN not in known:
            problems.append(f"{where}: refused (apply_review.py has not run: no {REVIEW_RUN} in the graph)")
        elif not op.get("note") or not based or unknown:
            problems.append(f"{where}: refused (needs a note and known based_on ids; unknown={unknown})")
        elif op.get("slot") == "not_applicable" and op.get("value") is True:
            out[d] = {"not_applicable": True, "based_on": based, "rationale": op["note"]}
        elif op.get("slot") == "score" and isinstance(op.get("value"), (int, float, str)) \
                and str(op["value"]).strip() in ("0", "1", "2", "3"):
            out[d] = {"score": int(str(op["value"]).strip()), "based_on": based, "rationale": op["note"]}
        else:
            problems.append(f"{where}: refused (slot must be score with a value 0-3, or not_applicable with true)")
    return out, problems


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    kg = load_kg_inputs(w)
    todo = read_json(w / "checks" / "_checklist_todo.json", {}) or {}
    weights = {d: float((todo.get("rubric_weights") or {}).get(d, 1)) for d in DIMS}
    review = read_json(w / "checks" / "_rubric.json", {}) or {}
    done, detail = flow_status(w)
    prof = load_profile(w)
    # one decision for every analytic rule (pkglib.analytic_study): the confirmed profile's design types, else the
    # graph's study_designs; empirical records in the graph overrule an analytic classification
    sugg = suggest(kg, analytic=analytic_study(w, kg), ctx={"flow_complete": done, "flow_detail": detail,
                            "design_types": prof.get("design_types") or [] if prof.get("status") == "confirmed" else []})
    # singular slots count too: `publication` ("pub") is the basis of a dimension whose rule found nothing
    known = {r["id"] for slot, recs in kg.items() for r in (recs if isinstance(recs, list) else [recs])
             if isinstance(r, dict) and r.get("id")}
    judged, problems = review_overrides(w, known)
    scores, table = [], []
    for d in DIMS:
        s = dict(sugg[d])
        ov = (review.get("scores") or {}).get(d)
        source = "rule"
        if ov:
            based = ov.get("based_on") or []
            unknown = [b for b in based if b not in known]
            if ov.get("not_applicable") and ov.get("rationale"):
                s, source = {"not_applicable": True, "based_on": [b for b in based if b in known], "rationale": ov["rationale"]}, "review"
            elif not based or unknown or "score" not in ov or not ov.get("rationale"):
                problems.append(f"{d}: override refused (needs score, rationale and known based_on ids; unknown={unknown})")
            else:
                s, source = {"score": int(ov["score"]), "based_on": based, "rationale": ov["rationale"]}, "review"
        if d in judged:  # the independent review reads the rule and host scores and has the last word
            s, source = judged[d], "judge"
        rec = {"id": f"rubric:{d}", "label": d.replace("_", " ")[:60], "dimension": d, "extraction_method": "computed",
               "generated_by": RUN, "rationale": f"[{source}] {s['rationale']}"}
        if s.get("not_applicable"):
            rec["not_applicable"] = True
        else:
            rec["score"] = s["score"]
        based = [b for b in s.get("based_on", []) if b in known]
        # a scored dimension needs a basis (SHACL I9); the publication record is the last resort, except for D3
        # whose basis is software or environment records. A not-applicable dimension keeps only its real basis.
        if not based and not s.get("not_applicable") and d != "D3_computational_environment" and "pub" in known:
            based = ["pub"]
        if based:
            rec["based_on"] = based
        if source == "judge":
            rec["revised_by"] = [REVIEW_RUN]  # generated_by stays run:rubric (prov:wasInfluencedBy run:review)
        scores.append(rec)
        table.append({"dimension": d, "rule_score": sugg[d].get("score"), "final": rec.get("score"),
                      "not_applicable": rec.get("not_applicable", False), "source": source, "weight": weights[d]})
    applicable = [r for r in scores if not r.get("not_applicable")]
    total = sum(weights[r["dimension"]] * r["score"] for r in applicable)
    max_total = sum(weights[r["dimension"]] * 3 for r in applicable)
    flags = review.get("robustness_flags") or []
    mini = list(review.get("minimum_information_needed") or [])
    if not mini:
        mini = [f"{n.get('statement_text')}" for n in kg.get("negative_facts", [])]
        mini += [f"value for parameter {p.get('name') or p.get('label')}" for p in kg.get("parameters", [])
                 if p.get("parameter_status") in ("stated_without_value", "default_implied")]
    assess = {"id": "repro", "label": "reproducibility assessment", "weighted_total": round(total, 3),
              "max_total": round(max_total, 3), "weights_json": json.dumps(weights), "checked_at": now_iso(),
              "generated_by": RUN}
    if flags:
        assess["robustness_flags"] = flags
    if mini:
        assess["minimum_information_needed"] = mini[:40]
    frag = {"extraction_runs": [{"id": RUN, "label": "reproducibility rubric", "stage": "rubric", "started_at": now_iso(),
                                 "associated_agent": ["agent:paper-kg"]}],
            "rubric_scores": scores, "reproducibility": [assess]}
    write_json(w / "checks" / "reproducibility.json", frag)
    write_json(w / "checks" / "rubric_report.json", {"table": table, "problems": problems, "weighted_total": total,
                                                      "max_total": max_total, "candidate_flags": todo.get("robustness_flags", [])})
    mark_stage(w, "rubric", "done", weighted_total=total, max_total=max_total, overrides_refused=len(problems))
    for t in table:
        print(f"  {t['dimension']:36s} rule={t['rule_score']!s:4s} final={t['final']!s:4s} {t['source']}{' n/a' if t['not_applicable'] else ''}")
    print(f"weighted total {total:g} / {max_total:g}")
    for p in problems:
        print("refused:", p)
    return 0


if __name__ == "__main__":
    sys.exit(main())
