"""Theoretical and numerical papers: assumptions, derivation steps, analytic results and their numerical verification.

A synthetic analytic paper (a separable-solution derivation from stated assumptions, verified numerically with an
error norm and a convergence order) is run through select_checklists, merge, verify_quotes, claim_evidence,
score_rubric, build_graph, validate_graph and render_report. No network, no PDFs, no models.

Run: python -m unittest tests.test_theory_papers   (from the skill directory)
"""
from __future__ import annotations

import copy
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))

try:
    import pyshacl  # noqa: F401
    import rdflib  # noqa: F401
    HAVE = True
except ImportError:  # pragma: no cover
    HAVE = False

METHODS = ("We assume the fluid is incompressible and the flow is steady. We seek a solution of the separable form "
           "u(x,t) = X(x)T(t). Substituting the ansatz into Eq. (1) and applying the boundary conditions "
           "u(0,t) = u(L,t) = 0 yields Eq. (2). The numerical solution used a second-order finite-difference scheme "
           "implemented in an open-source solver, version 2.1.")
RESULTS = ("The analytic solution decays exponentially in time. The numerical solution agrees with Eq. (2): the "
           "L2 error norm was 0.0032 at the finest grid, and the observed order of convergence was 2.01. "
           "As time grows, the amplitude tends to 0.5.")
DV = "dv:jats"


def run(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPTS / script), *args], capture_output=True, text=True, cwd=SKILL)


def write(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False))


def ev(quote: str, block: str = "jats:b1") -> list[dict]:
    return [{"quote": quote, "block_id": block, "source_version": DV}]


def rec(rid: str, label: str, quote: str, block: str = "jats:b1", run_id: str = "run:extract", **kw) -> dict:
    return {"id": rid, "label": label, "extraction_method": "text_stated", "generated_by": run_id,
            "evidence": ev(quote, block), **kw}


RUN = {"id": "run:extract", "label": "extract", "stage": "extract", "associated_agent": ["agent:host"]}
AGENTS = [{"id": "agent:host", "label": "host model", "agent_kind": "language_model"},
          {"id": "agent:paper-kg", "label": "paper-kg scripts", "agent_kind": "software"}]


def make_theory_work(root: Path, design_types=("theoretical_derivation", "numerical_verification")) -> Path:
    w = root / "THEORY1"
    blocks = [{"block_id": "jats:b1", "version": DV, "kind": "paragraph", "section_path": "Methods",
               "section_role": "methods", "text": METHODS, "text_norm": METHODS.lower()},
              {"block_id": "jats:b2", "version": DV, "kind": "paragraph", "section_path": "Results",
               "section_role": "results", "text": RESULTS, "text_norm": RESULTS.lower()}]
    write(w / "parsed" / "document.json", {"blocks": blocks, "versions": [DV]})
    (w / "parsed" / "fulltext.md").write_text(METHODS + "\n\n" + RESULTS + "\n")
    write(w / "source" / "metadata.json", {"paper_id": "THEORY1"})
    run_c = {"id": "run:components", "label": "components", "stage": "components", "associated_agent": ["agent:paper-kg"]}
    write(w / "extractions" / "02_components.json", {
        "extraction_runs": [run_c], "agents": AGENTS[1:],
        "publication": {"id": "pub", "label": "synthetic analytic paper", "title": "A synthetic analytic solution",
                        "year": 2026},
        "document_versions": [{"id": DV, "label": "JATS", "version_of": "pub", "version_type": "user_supplied",
                               "media_type": "application/xml", "retrieval_route": "user_supplied",
                               "generated_by": "run:components"}],
        "sections": [{"id": "sec:1", "label": "Methods", "heading": "Methods", "section_role": "methods",
                      "generated_by": "run:components"},
                     {"id": "sec:2", "label": "Results", "heading": "Results", "section_role": "results",
                      "generated_by": "run:components"}],
        "equations": [rec("eq1", "Eq. (1)", "Substituting the ansatz into Eq. (1)", run_id="run:components",
                          equation_label="(1)"),
                      rec("eq2", "Eq. (2)", "u(0,t) = u(L,t) = 0 yields Eq. (2)", run_id="run:components",
                          equation_label="(2)")]})
    write(w / "extractions" / "profile.json", {"status": "confirmed", "profiles": ["theory_numerical"],
                                               "design_types": list(design_types),
                                               "rationale": [{"for": "theoretical_derivation",
                                                              "quote": "Substituting the ansatz into Eq. (1)"}]})
    write(w / "extractions" / "10_design.json", {
        "extraction_runs": [RUN], "agents": AGENTS,
        "study_designs": [rec("sd:1", "derivation with numerical check", "Substituting the ansatz into Eq. (1)",
                              design_types=list(design_types), randomized="not_applicable",
                              blinded="not_applicable", preregistration="not_applicable")]})
    write(w / "extractions" / "20_methods.json", {
        "extraction_runs": [RUN], "agents": AGENTS,
        "assumptions": [
            rec("asm:incomp", "incompressible steady flow", "We assume the fluid is incompressible and the flow is steady",
                statement_text="The fluid is incompressible and the flow is steady.", assumption_kind="modeling",
                author_stated=True),
            rec("asm:sep", "separable ansatz", "We seek a solution of the separable form u(x,t) = X(x)T(t)",
                statement_text="The solution is separable in space and time.", assumption_kind="ansatz",
                author_stated=True),
            rec("asm:bc", "homogeneous Dirichlet boundaries", "boundary conditions u(0,t) = u(L,t) = 0",
                statement_text="The solution vanishes at both ends.", assumption_kind="boundary_condition",
                scope="both ends of the domain", author_stated=True)],
        "process_steps": [rec("step:derive", "separation of variables",
                              "Substituting the ansatz into Eq. (1) and applying the boundary conditions",
                              step_type="derivation", order=1, inputs=["eq1"], outputs=["eq2"],
                              implements_equations=["eq1"], assumes=["asm:incomp", "asm:sep", "asm:bc"])],
        "software": [rec("sw:solver", "finite-difference solver", "implemented in an open-source solver, version 2.1",
                         name="open-source solver", version="2.1")]})
    write(w / "extractions" / "30_analyses.json", {
        "extraction_runs": [RUN], "agents": AGENTS,
        "analyses": [rec("an:verify", "numerical verification",
                         "The numerical solution used a second-order finite-difference scheme",
                         analysis_type="numerical_verification", uses_software=["sw:solver"])]})
    write(w / "extractions" / "40_results.json", {
        "extraction_runs": [RUN], "agents": AGENTS,
        "results": [
            rec("R1", "exponential decay", "The analytic solution decays exponentially in time", block="jats:b2",
                statement_text="The analytic solution decays exponentially in time.", derived_by=["step:derive"],
                assumes=["asm:sep"]),
            rec("R2", "numerical agreement", "The numerical solution agrees with Eq. (2)", block="jats:b2",
                statement_text="The numerical solution agrees with the analytic solution.",
                produced_by=["an:verify"], derived_by=["step:derive"],
                values=[{"statistic_kind": "error_norm", "value": 0.0032, "comparator": "eq",
                         "raw_text": "L2 error norm was 0.0032", "extraction_method": "text_stated",
                         "measured_quantity": "L2 norm of the numerical minus the analytic solution, finest grid",
                         "evidence": ev("the L2 error norm was 0.0032 at the finest grid", "jats:b2")},
                        {"statistic_kind": "convergence_order", "value": 2.01, "comparator": "eq",
                         "raw_text": "order of convergence was 2.01", "extraction_method": "text_stated",
                         "measured_quantity": "observed order under grid refinement",
                         "evidence": ev("the observed order of convergence was 2.01", "jats:b2")}]),
            rec("R3", "asymptotic amplitude", "As time grows, the amplitude tends to 0.5", block="jats:b2",
                statement_text="The amplitude tends to 0.5 at large times.", derived_by=["step:derive"],
                values=[{"statistic_kind": "asymptotic_value", "value": 0.5, "comparator": "eq",
                         "raw_text": "tends to 0.5", "extraction_method": "text_stated",
                         "measured_quantity": "amplitude as time grows without bound",
                         "evidence": ev("the amplitude tends to 0.5", "jats:b2")}])]})
    write(w / "extractions" / "50_argument.json", {
        "extraction_runs": [RUN], "agents": AGENTS,
        "claims": [rec("C1", "numerical agreement", "The numerical solution agrees with Eq. (2)", block="jats:b2",
                       statement_text="The numerical solution agrees with the analytic solution.",
                       claim_origin="this_study", claim_strength="descriptive", assumes=["asm:incomp"])],
        "evidence_links": [
            {"id": "link:1", "label": "R2 supports C1", "link_subject": "R2", "link_relation": "supports",
             "link_object": "C1", "extraction_method": "inferred", "rationale": "the error norm quantifies agreement",
             "generated_by": "run:extract", "evidence": ev("The numerical solution agrees with Eq. (2)", "jats:b2")},
            {"id": "link:2", "label": "R1 supports C1", "link_subject": "R1", "link_relation": "supports",
             "link_object": "C1", "extraction_method": "inferred", "rationale": "the derived solution is compared",
             "generated_by": "run:extract", "evidence": ev("The numerical solution agrees with Eq. (2)", "jats:b2")}]})
    return w


@unittest.skipUnless(HAVE, "rdflib/pyshacl not installed")
class TheoryPaperEndToEnd(unittest.TestCase):
    def test_pipeline(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            # checklist selection: the theory checklist by design type, sampled-unit items set n/a by rule
            r = run("select_checklists.py", "select", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            todo = json.loads((w / "checks" / "_checklist_todo.json").read_text())
            self.assertIn("THEORY-NUM", todo["guidelines"])
            self.assertNotIn("ML-REPRO", todo["guidelines"])
            item_ids = {i["id"] for i in todo["items"]}
            self.assertIn("THEORY-NUM:convergence", item_ids)
            self.assertNotIn("core:preregistration", item_ids)
            self.assertNotIn("core:randomization", item_ids)
            self.assertIn("core:code-availability", item_ids)
            na = json.loads((w / "checks" / "checklist_design_na.json").read_text())
            na_ids = {c["id"] for c in na["checklist_assessments"]}
            self.assertIn("ca:core:preregistration", na_ids)
            self.assertEqual({c["verdict"] for c in na["checklist_assessments"]}, {"not_applicable"})
            self.assertEqual(len(na_ids), len(todo["design_not_applicable"]))

            r = run("merge.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("verify_quotes.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            rep = json.loads((w / "extractions" / "verification_report.json").read_text())
            verified = json.loads((w / "extractions" / "verified.json").read_text())
            self.assertEqual(len(verified["assumptions"]), 3, rep)
            self.assertEqual([r_["id"] for r_ in verified["results"]], ["R1", "R2", "R3"], rep)
            kinds = {v["statistic_kind"] for r_ in verified["results"] for v in r_.get("values", [])}
            self.assertEqual(kinds, {"error_norm", "convergence_order", "asymptotic_value"})

            r = run("claim_evidence.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            ce = json.loads((w / "checks" / "claim_evidence.json").read_text())["claim_evidence"][0]
            self.assertIn("step:derive", ce["based_on"])
            self.assertIn("asm:sep", ce["based_on"])
            for gone in ("no sample set traced", "no control group", "randomized not stated", "no statistic values"):
                self.assertNotIn(gone, ce.get("missing_inputs", []))
            self.assertIn("analytic design", ce["notes"])

            r = run("score_rubric.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            rows = {t["dimension"]: t for t in json.loads((w / "checks" / "rubric_report.json").read_text())["table"]}
            self.assertEqual(rows["D6_analysis_transparency"]["final"], 3)
            self.assertEqual(rows["D7_result_verifiability"]["final"], 2)
            self.assertEqual(rows["D8_generalizability"]["final"], 1)  # validity range through a scoped assumption
            scores = {s["dimension"]: s for s in json.loads((w / "checks" / "reproducibility.json").read_text())["rubric_scores"]}
            self.assertIn("Preregistration, randomization and blinding do not apply",
                          scores["D6_analysis_transparency"]["rationale"])
            self.assertIn("R1", scores["D7_result_verifiability"]["based_on"])  # derived, no statistic

            r = run("build_graph.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("validate_graph.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            val = json.loads((w / "graph" / "THEORY1.validation.json").read_text())
            self.assertTrue(val["conforms"], val)
            ttl = (w / "graph" / "THEORY1.ttl").read_text()
            for term in ("pkg:Assumption", "pkg:derivedBy", "pkg:assumes", "StepType_derivation",
                         "StatisticKind_convergence_order", "DesignType_theoretical_derivation"):
                self.assertIn(term, ttl)

            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            md = (w / "report" / "report.md").read_text()
            self.assertIn("3 assumptions, 1 derivation step", md)
            self.assertIn("**Assumptions and derivations**", md)
            self.assertIn("separation of variables", md)
            self.assertIn("set not applicable by rule", md)
            # the not-applicable items by id, with the classification's quoted rationale
            for i in todo["design_not_applicable"]:
                self.assertIn(f"`core:{i['id'].split(':')[-1]}`", md)
            self.assertIn('theoretical_derivation: "Substituting the ansatz into Eq. (1)"', md)
            self.assertNotIn("name no equation", md)  # every derivation step names its equations


class TheorySelectionAndRules(unittest.TestCase):
    def test_mixed_design_keeps_core_items(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d), design_types=("cohort", "theoretical_derivation"))
            r = run("select_checklists.py", "select", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            todo = json.loads((w / "checks" / "_checklist_todo.json").read_text())
            self.assertIn("core:preregistration", {i["id"] for i in todo["items"]})
            self.assertNotIn("design_not_applicable", todo)
            self.assertFalse((w / "checks" / "checklist_design_na.json").exists())
            self.assertIn("THEORY-NUM", todo["guidelines"])

    def test_empirical_selection_unchanged(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d), design_types=("cohort",))
            write(w / "extractions" / "profile.json", {"status": "confirmed", "profiles": ["generic"],
                                                       "design_types": ["cohort"]})
            r = run("select_checklists.py", "select", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            todo = json.loads((w / "checks" / "_checklist_todo.json").read_text())
            self.assertNotIn("THEORY-NUM", todo["guidelines"])
            self.assertEqual(sum(1 for i in todo["items"] if i["checklist"] == "core"), 43)

    def test_analytic_helper(self):
        from pkglib import analytic_designs
        self.assertTrue(analytic_designs(["theoretical_derivation"]))
        self.assertTrue(analytic_designs(["theoretical_derivation", "numerical_verification"]))
        self.assertFalse(analytic_designs(["theoretical_derivation", "simulation"]))
        self.assertFalse(analytic_designs([]))

    def test_empirical_rubric_unchanged(self):
        import score_rubric
        kg = {"study_designs": [{"id": "sd:1", "design_types": ["cohort"]}],
              "analyses": [{"id": "an:1", "test_name": "t test", "software_function": "ttest_ind"}],
              "results": [{"id": "R1", "values": [{"statistic_kind": "p_value", "value": 0.01}]},
                          {"id": "R2", "derived_by": ["step:x"]}],
              "process_steps": [{"id": "step:x", "step_type": "derivation"}]}  # names no equation: not counted
        s = score_rubric.suggest(kg)
        self.assertEqual(s["D6_analysis_transparency"]["score"], 2)
        self.assertEqual(s["D6_analysis_transparency"]["rationale"],
                         "Tests and software functions are named; no preregistration.")
        self.assertEqual(s["D7_result_verifiability"]["score"], 1)
        self.assertEqual(s["D7_result_verifiability"]["based_on"], ["R1"])


def add_empirical(w: Path) -> None:
    """Records an analytic study does not have: a statistical test, a p-value and an ethics statement."""
    an = json.loads((w / "extractions" / "30_analyses.json").read_text())
    an["analyses"].append(rec("an:ttest", "group comparison", "The numerical solution used a second-order",
                              test_name="two-sample t test"))
    write(w / "extractions" / "30_analyses.json", an)
    res = json.loads((w / "extractions" / "40_results.json").read_text())
    r3 = next(r for r in res["results"] if r["id"] == "R3")
    r3["values"].append({"id": "sv:p", "statistic_kind": "p_value", "value": 0.04, "comparator": "eq",
                         "raw_text": "tends to 0.5", "extraction_method": "text_stated",
                         "evidence": ev("the amplitude tends to 0.5", "jats:b2")})
    write(w / "extractions" / "40_results.json", res)
    de = json.loads((w / "extractions" / "10_design.json").read_text())
    de["statements"] = [rec("st:ethics", "ethics approval", "We assume the fluid is incompressible",
                            statement_type="ethics_approval", text="We assume the fluid is incompressible.")]
    write(w / "extractions" / "10_design.json", de)


class DesignConsistencyGuard(unittest.TestCase):
    """One wrong analytic classification must not silently remove the sampled-unit items."""

    def test_guard_restores_items_and_raises_finding(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            add_empirical(w)
            # at classify time there is no graph yet: the rule applies
            r = run("select_checklists.py", "select", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertTrue((w / "checks" / "checklist_design_na.json").exists())
            r = run("merge.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            # select again once the graph exists: the items return to the worklist, the rule file goes
            r = run("select_checklists.py", "select", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("kept on the worklist", r.stdout)
            self.assertFalse((w / "checks" / "checklist_design_na.json").exists())
            todo = json.loads((w / "checks" / "_checklist_todo.json").read_text())
            items = {i["id"] for i in todo["items"]}
            self.assertIn("core:preregistration", items)
            self.assertIn("core:randomization", items)
            self.assertNotIn("design_not_applicable", todo)
            held = todo["design_na_withheld"]
            self.assertIn("core:preregistration", {i["id"] for i in held["items"]})
            self.assertEqual({c["id"] for c in held["contradicting"]}, {"an:ttest", "sv:p", "st:ethics"})
            # the deterministic check names every contradicting record
            r = run("run_checks.py", str(w), "--auto-only")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            fs = [f for f in json.loads((w / "checks" / "deterministic.json").read_text())["findings"]
                  if f["check_id"] == "design_classification_consistent"]
            self.assertEqual(len(fs), 1)
            f = fs[0]
            self.assertEqual((f["finding_type"], f["severity"], f["finding_status"]),
                             ("internal_inconsistency", "major", "confirmed"))
            self.assertTrue({"an:ttest", "sv:p", "st:ethics", "sd:1"} <= set(f["concerns"]), f["concerns"])
            # the report lists the withheld items and the contradicting records
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            md = (w / "report" / "report.md").read_text()
            self.assertIn("rule was withheld", md)
            self.assertIn("`an:ttest`", md)
            self.assertIn("`core:preregistration`", md)
            # the rubric and claim evidence follow the same decision: not analytic
            import score_rubric
            import claim_evidence
            from pkglib import analytic_study, extracted_kg
            kg = extracted_kg(w)
            self.assertFalse(analytic_study(w, kg))
            s = score_rubric.suggest(kg, analytic=analytic_study(w, kg))
            self.assertNotIn("do not apply to an analytic study", s["D6_analysis_transparency"]["rationale"])
            ce = claim_evidence.compute(kg, analytic_study(w, kg))[0]
            self.assertIn("no sample set traced", ce["missing_inputs"])

    def test_clean_analytic_paper_passes(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            self.assertEqual(run("merge.py", str(w)).returncode, 0)
            r = run("run_checks.py", str(w), "--auto-only")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            fs = [f for f in json.loads((w / "checks" / "deterministic.json").read_text())["findings"]
                  if f["check_id"] == "design_classification_consistent"]
            self.assertEqual([f["finding_type"] for f in fs], ["check_passed"])
            r = run("select_checklists.py", "select", str(w))
            self.assertTrue((w / "checks" / "checklist_design_na.json").exists())
            self.assertNotIn("design_na_withheld", json.loads((w / "checks" / "_checklist_todo.json").read_text()))

    def test_check_not_run_for_empirical_design(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d), design_types=("cohort",))
            add_empirical(w)
            self.assertEqual(run("merge.py", str(w)).returncode, 0)
            r = run("run_checks.py", str(w), "--auto-only")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            rep = json.loads((w / "checks" / "checks_report.json").read_text())
            self.assertNotIn("design_classification_consistent", rep["counts"])


class RulePrecedence(unittest.TestCase):
    def _stale(self, w: Path) -> None:
        write(w / "checks" / "checklists.json", {
            "extraction_runs": [{"id": "run:assess", "label": "assess", "stage": "assess",
                                 "associated_agent": ["agent:host"]}], "agents": AGENTS[:1],
            "checklist_assessments": [
                {"id": "ca:core:preregistration", "label": "core preregistration", "checklist": "core",
                 "item_id": "preregistration", "verdict": "not_reported", "extraction_method": "inferred",
                 "generated_by": "run:assess", "rationale": "an assessment from before the rule applied"},
                {"id": "ca:core:code-availability", "label": "core code-availability", "checklist": "core",
                 "item_id": "code-availability", "verdict": "reported", "extraction_method": "inferred",
                 "generated_by": "run:assess", "rationale": "kept"}]})

    def test_rule_overrides_stale_model_assessment(self):
        import contextlib
        import io
        import merge
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            self.assertEqual(run("select_checklists.py", "select", str(w)).returncode, 0)
            self.assertEqual(run("merge.py", str(w)).returncode, 0)
            self._stale(w)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                kg = merge.load_kg_inputs(w)
            ca = {c["id"]: c for c in kg["checklist_assessments"]}
            self.assertEqual(ca["ca:core:preregistration"]["verdict"], "not_applicable")
            self.assertEqual(ca["ca:core:preregistration"]["extraction_method"], "computed")
            self.assertEqual(ca["ca:core:code-availability"]["verdict"], "reported")
            self.assertIn("superseded by the design rule", err.getvalue())
            self.assertIn("ca:core:preregistration", err.getvalue())
            self.assertNotIn("duplicate id", err.getvalue())

    def test_stale_rule_file_is_withheld(self):
        import contextlib
        import io
        import merge
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            add_empirical(w)
            self.assertEqual(run("select_checklists.py", "select", str(w)).returncode, 0)  # before the flow: rule written
            self.assertTrue((w / "checks" / "checklist_design_na.json").exists())
            self.assertEqual(run("merge.py", str(w)).returncode, 0)
            self._stale(w)  # select not re-run: the rule file is stale against the graph
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                kg = merge.load_kg_inputs(w)
            ca = {c["id"]: c for c in kg["checklist_assessments"]}
            self.assertEqual(ca["ca:core:preregistration"]["verdict"], "not_reported")  # the model's answer stays
            self.assertNotIn("ca:core:randomization", ca)  # no rule record enters the graph
            self.assertIn("design rule (checklist_design_na.json) is withheld", err.getvalue())
            self.assertIn("an:ttest", err.getvalue())
            self.assertEqual(set(merge.LAST_PRECEDENCE["withheld"]), {"an:ttest", "sv:p", "st:ethics"})
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("was not applied", (w / "report" / "report.md").read_text())

    def test_drops_are_in_the_report(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            self.assertEqual(run("select_checklists.py", "select", str(w)).returncode, 0)
            self.assertEqual(run("merge.py", str(w)).returncode, 0)
            self._stale(w)
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("superseded 1 earlier model assessment(s) of the same items: `ca:core:preregistration`",
                          (w / "report" / "report.md").read_text())

    def test_model_assessment_kept_when_rule_does_not_apply(self):
        import merge
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d), design_types=("cohort", "theoretical_derivation"))
            self.assertEqual(run("select_checklists.py", "select", str(w)).returncode, 0)
            self.assertEqual(run("merge.py", str(w)).returncode, 0)
            self._stale(w)
            kg = merge.load_kg_inputs(w)
            ca = {c["id"]: c for c in kg["checklist_assessments"]}
            self.assertEqual(ca["ca:core:preregistration"]["verdict"], "not_reported")


class OneAnalyticDecision(unittest.TestCase):
    def test_profile_decides_study_designs_fall_back(self):
        from pkglib import analytic_study, study_design_types
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            kg = {"study_designs": [{"id": "sd:1", "design_types": ["cohort"]}]}
            self.assertEqual(study_design_types(w, kg)[1], "profile")
            self.assertTrue(analytic_study(w, kg))  # the confirmed profile decides, not study_designs
            (w / "extractions" / "profile.json").unlink()
            self.assertEqual(study_design_types(w, kg), (["cohort"], "study_designs"))
            self.assertFalse(analytic_study(w, kg))
            self.assertEqual(study_design_types(None, None), ([], "none"))

    def test_mixed_design_rubric_and_claim_evidence(self):
        import claim_evidence
        import score_rubric
        kg = {"study_designs": [{"id": "sd:1", "design_types": ["cohort", "theoretical_derivation"]}],
              "equations": [{"id": "eq1"}],
              "assumptions": [{"id": "asm:1", "scope": "small amplitudes"}],
              "process_steps": [{"id": "step:d", "step_type": "derivation", "implements_equations": ["eq1"]}],
              "results": [{"id": "R1", "derived_by": ["step:d"]}],
              "claims": [{"id": "C1", "claim_origin": "this_study"}],
              "evidence_links": [{"id": "l1", "link_subject": "R1", "link_relation": "supports", "link_object": "C1"}]}
        s = score_rubric.suggest(kg)
        self.assertNotIn("analytic study", s["D6_analysis_transparency"]["rationale"])
        self.assertEqual(s["D7_result_verifiability"]["score"], 0)  # a derivation is not a statistic here
        self.assertEqual(s["D8_generalizability"]["score"], 0)  # an assumption's scope is not a setting here
        ce = claim_evidence.compute(kg)[0]
        for kept in ("no sample set traced", "no control group", "no statistic values", "randomized not stated"):
            self.assertIn(kept, ce["missing_inputs"])
        self.assertNotIn("analytic design", ce.get("notes", ""))

    def test_empirical_paper_derivation_with_equations_not_counted(self):
        import claim_evidence
        import score_rubric
        kg = {"study_designs": [{"id": "sd:1", "design_types": ["cohort"]}],
              "equations": [{"id": "eq1"}],
              "process_steps": [{"id": "step:d", "step_type": "derivation", "implements_equations": ["eq1"],
                                 "outputs": ["eq1"]}],
              "results": [{"id": "R1", "values": [{"statistic_kind": "mean", "value": 2.0}]},
                          {"id": "R2", "derived_by": ["step:d"]}],
              "claims": [{"id": "C1", "claim_origin": "this_study"}],
              "evidence_links": [{"id": "l1", "link_subject": "R2", "link_relation": "supports", "link_object": "C1"}]}
        s = score_rubric.suggest(kg)
        self.assertEqual(s["D7_result_verifiability"]["score"], 1)
        self.assertEqual(s["D7_result_verifiability"]["based_on"], ["R1"])
        self.assertNotIn("derivation", s["D7_result_verifiability"]["rationale"])
        ce = claim_evidence.compute(kg)[0]
        self.assertIn("no statistic values", ce["missing_inputs"])

    def test_analytic_derivation_without_equations_needs_statistics(self):
        import claim_evidence
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            import merge
            kg, _ = merge.merge_fragments(merge.load_fragments(w), "THEORY1")
        kg["evidence_links"] = [l for l in kg["evidence_links"] if l["link_subject"] == "R1"]  # R1 alone, no values
        ce = claim_evidence.compute(copy.deepcopy(kg), True)[0]
        self.assertNotIn("no statistic values", ce.get("missing_inputs", []))  # derived through a step with equations
        for st in kg["process_steps"]:
            for k in ("inputs", "outputs", "implements_equations"):
                st.pop(k, None)
        ce = claim_evidence.compute(kg, True)[0]
        self.assertIn("no statistic values", ce.get("missing_inputs", []))  # the step names no equation
        import score_rubric
        s = score_rubric.suggest(kg, analytic=True)
        self.assertNotIn("R1", s["D7_result_verifiability"]["based_on"])

    def test_relaxed_pass_warns_when_empty(self):
        import contextlib
        import io
        import local_llm
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            self.assertEqual(local_llm.nonempty_keys("A", w), ["study_designs"])
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                empty = local_llm.relaxed_empty("A", local_llm.nonempty_keys("A", w), w / "extractions" / "10_design.json")
            self.assertEqual(empty, ["sample_sets"])
            self.assertIn("pass A returned no sample_sets", out.getvalue())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(local_llm.relaxed_empty("A", ["study_designs", "sample_sets"],
                                                         w / "extractions" / "10_design.json"), [])
            self.assertEqual(out.getvalue(), "")


class TheoryAvailabilityNotApplicable(unittest.TestCase):
    """D1-D4 for theory papers: not applicable only where no data, no code and no parameters apply."""

    def _kg(self, design_types=("theoretical_derivation", "numerical_verification")) -> dict:
        import merge
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d), design_types=design_types)
            kg, _ = merge.merge_fragments(merge.load_fragments(w), "THEORY1")
        return kg

    def _ctx(self, kg: dict) -> dict:
        return {"flow_complete": True, "flow_detail": "flow passes A-E done",
                "design_types": sorted({t for sd in kg["study_designs"] for t in sd["design_types"]})}

    def test_derivation_with_numerical_check(self):
        import score_rubric
        kg = self._kg()
        s = score_rubric.suggest(kg, topics={}, ctx=self._ctx(kg))
        self.assertTrue(s["D1_data_availability"].get("not_applicable"), s["D1_data_availability"])
        # the numerical verification runs code: D2-D4 are scored, not hidden
        self.assertEqual(s["D2_code_availability"].get("score"), 1)
        self.assertEqual(s["D3_computational_environment"].get("score"), 2)  # solver version given
        self.assertEqual(s["D4_method_parameter_completeness"].get("score"), 1)

    def test_pure_derivation_d1_to_d4_not_applicable(self):
        import score_rubric
        kg = self._kg(design_types=("theoretical_derivation",))
        for key in ("analyses", "software"):
            kg.pop(key, None)
        for r in kg["results"]:
            r.pop("produced_by", None)  # the numerical-check values (error norm, order, limit) stay
        self.assertTrue(any(r.get("values") for r in kg["results"]))
        s = score_rubric.suggest(kg, topics={}, ctx=self._ctx(kg))
        for d in ("D1_data_availability", "D2_code_availability", "D3_computational_environment",
                  "D4_method_parameter_completeness"):
            self.assertTrue(s[d].get("not_applicable"), (d, s[d]))
        self.assertIn("step:derive", s["D4_method_parameter_completeness"]["based_on"])
        # a parameter, a parameter finding, or a sample set each keep the dimensions scored
        s = score_rubric.suggest({**kg, "parameters": [{"id": "par:1", "parameter_status": "stated", "value_text": "1"}]},
                                 topics={}, ctx=self._ctx(kg))
        self.assertIn("score", s["D4_method_parameter_completeness"])
        s = score_rubric.suggest({**kg, "findings": [{"id": "f:1", "finding_type": "reporting_omission",
                                                      "severity": "major", "finding_status": "candidate"}]},
                                 topics={}, ctx=self._ctx(kg))
        self.assertIn("score", s["D4_method_parameter_completeness"])
        s = score_rubric.suggest({**kg, "sample_sets": [{"id": "ss:1"}]}, topics={}, ctx=self._ctx(kg))
        for d in ("D1_data_availability", "D2_code_availability", "D4_method_parameter_completeness"):
            self.assertIn("score", s[d], d)
        self.assertIn("ss:1", s["D1_data_availability"]["rationale"])

    def test_reported_values_block_na_for_a_commentary(self):
        import score_rubric
        ctx = {"flow_complete": True, "flow_detail": "flow passes A-E done", "design_types": ["commentary"]}
        s = score_rubric.suggest({}, topics={}, ctx=ctx)
        self.assertTrue(s["D1_data_availability"].get("not_applicable"))
        for kinds in (["auc", "accuracy"], ["mean", "sd"], ["correlation"], ["regression_coefficient"], ["rmse"],
                      ["test_statistic"], ["other"]):
            kg = {"results": [{"id": "R1", "values": [{"statistic_kind": k, "value": 0.8} for k in kinds]}]}
            s = score_rubric.suggest(kg, topics={}, ctx=ctx)
            for d in ("D1_data_availability", "D2_code_availability", "D4_method_parameter_completeness"):
                self.assertIn("score", s[d], (kinds, d))
            self.assertIn("R1", s["D1_data_availability"]["rationale"], kinds)
        # numerical-check values alone do not block it
        kg = {"results": [{"id": "R1", "values": [{"statistic_kind": k, "value": 0.1} for k in
                                                  ("error_norm", "convergence_order", "asymptotic_value")]}]}
        s = score_rubric.suggest(kg, topics={}, ctx=ctx)
        self.assertTrue(s["D1_data_availability"].get("not_applicable"))
        # ... unless one carries a confidence interval
        kg["results"][0]["values"][0]["ci_low"] = 0.0
        s = score_rubric.suggest(kg, topics={}, ctx=ctx)
        self.assertIn("score", s["D1_data_availability"])

    def test_ml_metrics_fire_the_guard_in_an_analytic_paper(self):
        from pkglib import analytic_study, empirical_evidence, extracted_kg
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d))
            res = json.loads((w / "extractions" / "40_results.json").read_text())
            r2 = next(r for r in res["results"] if r["id"] == "R2")  # produced by the numerical_verification analysis
            r2["values"] += [{"id": "sv:auc", "statistic_kind": "auc", "value": 0.91, "comparator": "eq",
                              "raw_text": "L2 error norm was 0.0032", "extraction_method": "text_stated",
                              "evidence": ev("the L2 error norm was 0.0032 at the finest grid", "jats:b2")},
                             {"id": "sv:acc", "statistic_kind": "accuracy", "value": 0.88, "comparator": "eq",
                              "raw_text": "L2 error norm was 0.0032", "extraction_method": "text_stated",
                              "evidence": ev("the L2 error norm was 0.0032 at the finest grid", "jats:b2")}]
            write(w / "extractions" / "40_results.json", res)
            self.assertEqual(run("merge.py", str(w)).returncode, 0)
            kg = extracted_kg(w)
            self.assertEqual({e["id"] for e in empirical_evidence(kg)}, {"sv:auc", "sv:acc"})
            self.assertFalse(analytic_study(w, kg))
            r = run("run_checks.py", str(w), "--auto-only")
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            f = next(f for f in json.loads((w / "checks" / "deterministic.json").read_text())["findings"]
                     if f["check_id"] == "design_classification_consistent")
            self.assertEqual((f["finding_type"], f["severity"]), ("internal_inconsistency", "major"))
            self.assertTrue({"sv:auc", "sv:acc"} <= set(f["concerns"]))

    def test_legacy_theoretical_value_loads_and_validates(self):
        import contextlib
        import io
        import merge
        from pkglib import analytic_study, load_profile, study_design_types
        with tempfile.TemporaryDirectory() as d:
            w = make_theory_work(Path(d), design_types=("theoretical",))
            self.assertEqual(run("merge.py", str(w)).returncode, 0)
            m = json.loads((w / "extractions" / "merged.json").read_text())
            m["study_designs"][0]["design_types"] = ["theoretical"]  # a graph written before the rename
            write(w / "extractions" / "merged.json", m)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                kg = merge.load_kg_inputs(w)
                self.assertEqual(load_profile(w)["design_types"], ["theoretical_derivation"])
                self.assertEqual(study_design_types(w)[0], ["theoretical_derivation"])
                self.assertTrue(analytic_study(w))
            self.assertEqual(kg["study_designs"][0]["design_types"], ["theoretical_derivation"])
            self.assertEqual(merge.schema_errors(kg), [])
            self.assertIn("theoretical -> theoretical_derivation", err.getvalue())

    def test_one_design_set(self):
        import score_rubric
        from pkglib import ANALYTIC_DESIGN_TYPES, NON_EMPIRICAL_DESIGN_TYPES, empirical_evidence
        self.assertIs(score_rubric.NON_EMPIRICAL_DESIGNS, NON_EMPIRICAL_DESIGN_TYPES)
        self.assertTrue(ANALYTIC_DESIGN_TYPES <= NON_EMPIRICAL_DESIGN_TYPES)
        self.assertEqual(NON_EMPIRICAL_DESIGN_TYPES - ANALYTIC_DESIGN_TYPES, {"narrative_review", "commentary"})
        import yaml
        dt = yaml.safe_load((SKILL / "schema" / "paper_kg.yaml").read_text())["enums"]["DesignType"]["permissible_values"]
        self.assertNotIn("theoretical", dt)  # one name for theory: theoretical_derivation
        self.assertTrue(NON_EMPIRICAL_DESIGN_TYPES <= set(dt))
        # a numerical-verification analysis is not empirical; any other analysis is
        self.assertEqual(empirical_evidence({"analyses": [{"id": "an:v", "analysis_type": "numerical_verification"}]}), [])
        self.assertEqual([e["id"] for e in empirical_evidence({"analyses": [{"id": "an:1"}]})], ["an:1"])


@unittest.skipUnless(HAVE, "rdflib/pyshacl not installed")
class TheoryShapes(unittest.TestCase):
    def _kg(self, w: Path) -> dict:
        import merge
        frags = merge.load_fragments(w)
        kg, _ = merge.merge_fragments(frags, "THEORY1")
        return kg

    def _validate(self, kg: dict) -> dict:
        import build_graph
        import validate_graph
        for r in [x for k in kg.values() if isinstance(k, list) for x in k]:
            for e in r.get("evidence", []) if isinstance(r, dict) else []:
                e.setdefault("verification", "verified_exact")
            for v in r.get("values", []) if isinstance(r, dict) else []:
                for e in v.get("evidence", []):
                    e.setdefault("verification", "verified_exact")
        with tempfile.TemporaryDirectory() as d:
            stem = Path(d) / "x"
            build_graph.build(kg, stem)
            return validate_graph.validate(stem.with_suffix(".ttl"))

    def test_derived_result_passes_I7_and_bare_derivation_fails_I25(self):
        with tempfile.TemporaryDirectory() as d:
            kg = self._kg(make_theory_work(Path(d)))
        res = self._validate(copy.deepcopy(kg))
        self.assertTrue(res["conforms"], res)
        bad = copy.deepcopy(kg)
        step = next(s for s in bad["process_steps"] if s["id"] == "step:derive")
        for k in ("inputs", "outputs", "implements_equations"):
            step.pop(k)
        res = self._validate(bad)
        self.assertFalse(res["conforms"])
        self.assertIn("I25", res["violations_by_rule"], res["violations_by_rule"])
        bad = copy.deepcopy(kg)
        r1 = next(r for r in bad["results"] if r["id"] == "R1")
        r1.pop("derived_by")
        res = self._validate(bad)
        self.assertIn("I7", res["violations_by_rule"], res["violations_by_rule"])


if __name__ == "__main__":
    unittest.main()
