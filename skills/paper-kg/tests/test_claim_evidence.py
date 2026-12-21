"""Evidence inputs per claim (scripts/claim_evidence.py) on synthetic graphs: traversal, design selection,
findings for and against, missing inputs, the stage fragment, the report table, and schema/SHACL validity.

Run: python -m unittest tests.test_claim_evidence   (from the skill directory; no network)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SKILL / "tests"))

import claim_evidence as ce  # noqa: E402

try:
    import pyshacl  # noqa: F401
    import rdflib  # noqa: F401
    HAVE = True
except ImportError:  # pragma: no cover
    HAVE = False

EXAMPLE = json.loads((SKILL / "schema" / "examples" / "minimal.paperkg.json").read_text())
MARKER = "ZQXJ-paper-text-marker"  # stands for paper text: it must never reach the console
EV = [{"quote": f"{MARKER} quoted", "page": 1, "verification": "verified_exact"}]


def rec(rid: str, **kw) -> dict:
    return {"id": rid, "label": rid, "extraction_method": "text_stated", "generated_by": "run:extract", "evidence": EV, **kw}


def link(lid: str, s: str, rel: str, o: str) -> dict:
    return {"id": lid, "label": lid, "link_subject": s, "link_relation": rel, "link_object": o,
            "extraction_method": "inferred", "rationale": "r", "generated_by": "run:extract", "evidence": EV}


def finding(fid: str, concerns: list[str], ftype="statistical_concern", status="confirmed", kind="judgment",
            severity="minor") -> dict:
    return {"id": fid, "label": fid, "finding_type": ftype, "check_id": "x", "severity": severity,
            "finding_status": status, "concerns": concerns, "generated_by_kind": kind,
            "extraction_method": "computed", "rationale": "r", "generated_by": "run:checks"}


def synthetic() -> dict:
    """Two hypotheses, two designs (one testing H1), three sample sets (ss:sub is part of ss:all through grp:a),
    results with different statistic kinds, a claim about this study, one about earlier work."""
    return {
        "paper_id": "P1",
        "hypotheses": [rec("H1"), rec("H2")],
        "study_designs": [rec("sd:rct", design_types=["randomized_controlled_trial"], randomized="yes", blinded="no",
                              tests_hypotheses=["H1"]),
                          rec("sd:obs", design_types=["cohort"], randomized="no", preregistration="not_reported",
                              tests_hypotheses=["H2"])],
        "groups": [rec("grp:a", group_role="intervention"), rec("grp:b", group_role="control"),
                   rec("grp:c", group_role="comparator"), rec("grp:d", group_role="case")],
        "sample_sets": [rec("ss:all", total_n=40, unit_of_analysis="participant",
                            group_counts=[{"group": "grp:a", "n": 20}, {"group": "grp:b", "n": 20}]),
                        rec("ss:sub", group_counts=[{"group": "grp:a", "n": 12}], unit_of_analysis="participant"),
                        rec("ss:other", total_n=30, unit_of_analysis="session",
                            group_counts=[{"group": "grp:c", "n": 30}])],
        "analyses": [rec("an:t", applied_to=["ss:sub"]), rec("an:u", applied_to=["ss:other"])],
        "results": [
            rec("R1", produced_by=["an:t"], sample_set=["ss:all"],
                values=[rec("R1/values/0", statistic_kind="mean", value=1.0),
                        rec("R1/values/1", statistic_kind="sd", value=0.5),
                        rec("R1/values/2", statistic_kind="effect_size", value=0.4, ci_low=0.1, ci_high=0.7)]),
            rec("R2", produced_by=["an:u"],
                values=[rec("R2/values/0", statistic_kind="min", value=1.0), rec("R2/values/1", statistic_kind="max", value=9.0),
                        rec("R2/values/2", statistic_kind="p_value", value=0.01)]),
            rec("R3", produced_by=["an:t"], values=[rec("R3/values/0", statistic_kind="mean", value=2.0)]),
            rec("R4", sample_set=["ss:all"]),
        ],
        "claims": [rec("C1", claim_origin="this_study", statement_text=f"{MARKER} claim"),
                   rec("C2", claim_origin="prior_literature"),
                   rec("C3", claim_origin="this_study"), rec("C4", claim_origin="this_study")],
        "evidence_links": [link("l1", "R1", "supports", "C1"), link("l2", "R2", "partially_supports", "C1"),
                           link("l3", "R3", "contradicts", "C1"), link("l4", "C1", "addresses", "H1"),
                           link("l5", "R4", "supports", "C3"), link("l6", "an:u", "supports", "C4"),
                           link("l7", "C2", "addresses", "H1")],  # a claim about earlier work addressing H1
        "findings": [
            finding("F:on-claim", ["C1"]),
            finding("F:pass-R1", ["R1/values/1"], ftype="check_passed", kind="deterministic_check"),
            finding("F:det-R4", ["R4", "an:t", "ss:all"], ftype="arithmetic_error", kind="deterministic_check"),
            finding("F:method", ["an:t", "R4"]),
            finding("F:ss-only", ["ss:other"], status="candidate"),
            finding("F:refuted", ["R1"], status="refuted"),
            finding("F:nc", ["R1"], status="not_checkable"),
            finding("F:unrelated", ["H2"]),
            finding("F:design", ["sd:rct"]),
            finding("F:group", ["grp:b"], status="candidate"),
            finding("F:info", ["C1"], severity="info"),
            finding("F:on-R3", ["R3"]),
            finding("F:pass-R3", ["R3/values/0"], ftype="check_passed", kind="deterministic_check"),
        ],
    }


def by(recs: list[dict]) -> dict:
    return {r["for_claim"]: r for r in recs}


class TraversalTest(unittest.TestCase):
    def setUp(self):
        self.p = by(ce.compute(synthetic()))

    def test_results_and_sample_sets(self):
        c1 = self.p["C1"]
        self.assertEqual(c1["n_supporting_results"], 2)
        self.assertEqual(c1["contradicting_results"], ["R3"])
        # ss:all and ss:sub share grp:a (one independent set); ss:other is separate; ss:sub has no size
        self.assertEqual(c1["sample_sizes"], [12, 30, 40])
        self.assertEqual(c1["n_independent_sample_sets"], 2)
        self.assertEqual(c1["units_of_analysis"], ["participant", "session"])
        self.assertEqual(c1["control_groups"], ["grp:b", "grp:c"])
        self.assertEqual(c1["uncertainty_kinds"], ["sd", "range", "ci", "p_value"])
        for rid in ("l1", "l2", "l3", "R1", "R2", "R3", "an:t", "an:u", "ss:all", "ss:sub", "ss:other", "sd:rct"):
            self.assertIn(rid, c1["based_on"])
        self.assertTrue(c1["id"].startswith("ce:") and len(c1["label"]) <= 60)

    def test_design_through_hypothesis(self):
        c1 = self.p["C1"]
        self.assertEqual(c1["design_types"], ["randomized_controlled_trial"])
        self.assertEqual(c1["randomized"], ["yes"])
        self.assertEqual(c1["blinded"], ["no"])
        self.assertNotIn("sd:obs", c1["based_on"])
        self.assertIn("preregistration not stated", c1["missing_inputs"])
        self.assertIn("hypothesis", c1["notes"])

    def test_design_fallback_lists_disagreement(self):
        c3 = self.p["C3"]  # addresses no hypothesis: every design of the paper, values that disagree are all kept
        self.assertEqual(c3["design_types"], ["randomized_controlled_trial", "cohort"])
        self.assertEqual(c3["randomized"], ["no", "yes"])
        self.assertEqual(c3["preregistration"], ["not_reported"])
        self.assertIn("every study design", c3["notes"])

    def test_findings_for_and_against(self):
        c1, c3 = self.p["C1"], self.p["C3"]
        self.assertEqual(c1["findings_for"], ["F:pass-R1"])
        # F:det-R4 names R4: it is about R4 only, not C1 (which shares an:t and ss:all); F:design reaches C1
        # through the design tied to its hypothesis, F:group through a traced group; info findings are not against
        self.assertEqual(sorted(c1["findings_against"]), ["F:design", "F:group", "F:method", "F:on-claim", "F:ss-only"])
        # C3 falls back to both designs: which one it rests on is unknown, so design findings are not attributed
        self.assertEqual(sorted(c3["findings_against"]), ["F:det-R4", "F:group", "F:method"])
        self.assertIn("findings on 2 designs not attributed", c3["notes"])
        self.assertNotIn("not attributed", c1["notes"])
        self.assertNotIn("F:design", self.p["C2"].get("findings_against", []))
        for p in self.p.values():
            for f in ("F:refuted", "F:nc", "F:unrelated", "F:info"):
                self.assertNotIn(f, p.get("findings_against", []) + p.get("findings_for", []))

    def test_single_design_fallback_attributes_design_findings(self):
        kg = synthetic()
        kg["study_designs"] = [d for d in kg["study_designs"] if d["id"] == "sd:rct"]
        kg["study_designs"][0]["tests_hypotheses"] = ["H2"]  # not a hypothesis C3 addresses: still the only design
        c3 = by(ce.compute(kg))["C3"]
        self.assertIn("every study design", c3["notes"])
        self.assertIn("F:design", c3["findings_against"])
        self.assertNotIn("not attributed", c3["notes"])

    def test_contradicted_only_claim_gets_no_design(self):
        kg = synthetic()
        kg["claims"].append(rec("C5", claim_origin="this_study"))
        kg["evidence_links"] += [link("l9", "R2", "contradicts", "C5"), link("l10", "C5", "addresses", "H1")]
        kg["findings"].append(finding("F:design-pass", ["sd:rct"], ftype="check_passed"))
        c5 = by(ce.compute(kg))["C5"]
        self.assertEqual(c5["contradicting_results"], ["R2"])
        self.assertEqual(c5["missing_inputs"], ["no supporting result"])
        for k in ("design_types", "randomized", "blinded", "findings_for", "findings_against", "sample_sizes"):
            self.assertNotIn(k, c5)
        self.assertNotIn("sd:rct", c5["based_on"])
        # design findings are left out entirely (not moved to the contradicting side either)
        self.assertNotIn("F:design", c5.get("findings_on_contradicting", []))
        self.assertNotIn("F:design-pass", c5.get("findings_on_contradicting", []))

    def test_findings_on_contradicting_kept_apart(self):
        c1 = self.p["C1"]
        # a concern on R3 (which contradicts C1) does not weaken C1, nor does a passed check on R3 support it
        self.assertNotIn("F:on-R3", c1["findings_against"])
        self.assertNotIn("F:pass-R3", c1["findings_for"])
        # F:method names an:t, behind both R1 (supporting) and R3 (contradicting): it bears on both, so both list it
        self.assertEqual(sorted(c1["findings_on_contradicting"]), ["F:method", "F:on-R3", "F:pass-R3"])
        self.assertIn("F:method", c1["findings_against"])
        self.assertIn("F:on-R3", c1["based_on"])
        for cid in ("C2", "C3", "C4"):
            self.assertNotIn("findings_on_contradicting", self.p[cid])

    def test_independence_is_conservative(self):
        kg = synthetic()
        kg["sample_sets"][2].pop("group_counts")  # ss:other: no group counts, cannot be shown disjoint
        c1 = by(ce.compute(kg))["C1"]
        self.assertEqual(c1["n_independent_sample_sets"], 1)
        self.assertIn("without group counts", c1["notes"])
        c4 = by(ce.compute(kg))["C4"]  # a single set: nothing to be independent of
        self.assertEqual(c4["n_independent_sample_sets"], 1)
        self.assertNotIn("independence", c4.get("notes", ""))

    def test_statistic_value_groups_and_contradicting_analyses(self):
        kg = synthetic()
        kg["results"][0]["values"][0]["groups"] = ["grp:d", "grp:x-missing"]
        kg["groups"][3]["group_role"] = "control"
        kg["results"].append(rec("R5", produced_by=["an:v"]))
        kg["analyses"].append(rec("an:v"))
        kg["evidence_links"].append(link("l8", "R5", "contradicts", "C1"))
        kg["findings"].append(finding("F:an-v", ["an:v"]))
        c1 = by(ce.compute(kg))["C1"]
        self.assertIn("grp:d", c1["control_groups"])
        self.assertIn("an:v", c1["based_on"])
        self.assertIn("F:an-v", c1["findings_on_contradicting"])
        self.assertNotIn("F:an-v", c1["findings_against"])

    def test_malformed_input_does_not_raise(self):
        kg = synthetic()
        kg["evidence_links"][0]["link_subject"] = ["R1"]
        kg["sample_sets"][0]["group_counts"][1]["group"] = {"id": "grp:b", "label": "nested"}
        kg["study_designs"][0]["randomized"] = ["yes"]
        kg["findings"][0]["concerns"] = [["C1"], "C1"]
        kg["results"][0]["values"].append("not a record")
        c1 = by(ce.compute(kg))["C1"]
        self.assertEqual(c1["n_supporting_results"], 2)
        self.assertIn("grp:b", c1["control_groups"])
        self.assertEqual(c1["randomized"], ["yes"])
        self.assertIn("F:on-claim", c1["findings_against"])

    def test_literature_claim_without_result(self):
        c2 = self.p["C2"]
        self.assertEqual(c2["missing_inputs"], ["no result linked"])
        self.assertEqual(c2["n_supporting_results"], 0)
        # it addresses H1, which sd:rct tests, but has no result here: no design is attached
        for k in ("design_types", "randomized", "sample_sizes", "based_on", "notes"):
            self.assertNotIn(k, c2)
        kg = synthetic()
        kg["claims"][1]["claim_origin"] = "speculative"
        self.assertNotIn("design_types", by(ce.compute(kg))["C2"])

    def test_missing_inputs(self):
        c3, c4 = self.p["C3"], self.p["C4"]
        self.assertIn("no statistic values", c3["missing_inputs"])
        self.assertNotIn("no sample size", c3["missing_inputs"])
        # supported by an analysis only: its sample set is traced, but no result is counted
        self.assertEqual(c4["n_supporting_results"], 0)
        self.assertEqual(c4["sample_sizes"], [30])
        self.assertEqual(c4["control_groups"], ["grp:c"])
        self.assertNotIn("missing_inputs", c4)  # size, unit and comparator all traced through the analysis
        kg = synthetic()
        for s in kg["sample_sets"]:
            s.pop("unit_of_analysis", None)
        kg["groups"][1]["group_role"] = "case"
        kg["groups"][2]["group_role"] = "case"
        c1 = by(ce.compute(kg))["C1"]
        self.assertIn("no unit of analysis", c1["missing_inputs"])
        self.assertIn("no control group", c1["missing_inputs"])
        kg = synthetic()
        kg["study_designs"] = []
        self.assertIn("no study design", by(ce.compute(kg))["C1"]["missing_inputs"])
        kg = synthetic()
        kg["evidence_links"] = [link("l3", "R3", "contradicts", "C1")]
        self.assertIn("no supporting result", by(ce.compute(kg))["C1"]["missing_inputs"])


def write(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1))


class StageTest(unittest.TestCase):
    def test_fragment_report_and_rerun(self):
        kg = synthetic()
        kg["extraction_runs"] = [{"id": "run:extract", "label": "extract", "stage": "extract", "associated_agent": ["agent:host-model"]},
                                 {"id": "run:checks", "label": "checks", "stage": "checks", "associated_agent": ["agent:host-model"]}]
        kg["agents"] = [{"id": "agent:host-model", "label": "host model", "agent_kind": "language_model"}]
        findings = kg.pop("findings")
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "P1"
            write(w / "extractions" / "verified.json", kg)
            write(w / "checks" / "judgment.json", {"findings": findings})
            write(w / "checks" / "claim_evidence.json", {"claim_evidence": [{"id": "ce:stale", "for_claim": "C9"}]})
            env = {**os.environ, "PAPERKG_CONFIDENTIAL": "1"}
            r = subprocess.run([sys.executable, str(SCRIPTS / "claim_evidence.py"), str(w)], capture_output=True, text=True,
                               cwd=SKILL, env=env)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn(MARKER, r.stdout + r.stderr)  # confidential: ids and counts only
            # 3 claims linked (C4 through an analysis only), consistent with missing_inputs; distinct findings
            self.assertIn("3 with a linked result or analysis", r.stdout)
            self.assertIn("distinct findings: 1 for, 6 against, 3 on contradicting", r.stdout)  # per claim: 9 against
            frag = json.loads((w / "checks" / "claim_evidence.json").read_text())
            self.assertEqual(frag["extraction_runs"][0]["id"], ce.RUN)
            self.assertEqual(frag["agents"][0]["id"], "agent:paper-kg")
            self.assertEqual(sorted(p["for_claim"] for p in frag["claim_evidence"]), ["C1", "C2", "C3", "C4"])
            self.assertEqual(by(frag["claim_evidence"])["C1"]["findings_for"], ["F:pass-R1"])
            import merge
            merged = merge.load_kg_inputs(w)
            self.assertEqual(merge.schema_errors(merged), [])
            self.assertEqual(merge.dangling_refs(merged), [])
            r = subprocess.run([sys.executable, str(SCRIPTS / "render_report.py"), str(w)], capture_output=True, text=True,
                               cwd=SKILL)
            self.assertEqual(r.returncode, 0, r.stderr)
            md = (w / "report" / "report.md").read_text()
            self.assertIn("Evidence inputs per claim", md)
            self.assertIn("not a grade", md)
            self.assertIn("no result in this paper", md)
            lines = md.splitlines()
            start = lines.index("**Evidence inputs per claim**")
            rows = []
            for x in lines[start + 6:]:  # title, blank, sentence, blank, header, separator
                if not x.startswith("| "):
                    break
                rows.append(x)
            origins = [x.split(" | ")[1] for x in rows]
            self.assertEqual(origins, ["this study"] * 3 + ["earlier work"])
            self.assertIn("no result in this paper", rows[-1])

    def test_runner_order(self):
        import run as runmod
        self.assertEqual(runmod.AUDIT[runmod.AUDIT.index("review") + 1], "claim_evidence")
        self.assertIn("claim_evidence", runmod.ADVISORY)
        import verify_check_quotes
        self.assertIn("claim_evidence.json", verify_check_quotes.SCRIPT_OUTPUTS)  # script output, no quotes to verify


def _with_profiles(kg: dict) -> dict:
    from test_schema_shapes import _prep
    kg = _prep(kg)  # inlined ids, as merge.py gives them
    kg["extraction_runs"] = kg["extraction_runs"] + [{"id": ce.RUN, "label": "claim evidence", "stage": "claim_evidence",
                                                      "associated_agent": ["agent:paper-kg"]}]
    kg["claim_evidence"] = ce.compute(kg)
    return kg


@unittest.skipUnless(HAVE, "rdflib/pyshacl not installed")
class ShapesTest(unittest.TestCase):
    def test_example_profiles_conform(self):
        from test_schema_shapes import build_and_validate
        import merge
        kg = _with_profiles(EXAMPLE)
        p = kg["claim_evidence"][0]
        self.assertEqual(p["for_claim"], "C1")
        self.assertEqual(p["n_supporting_results"], 1)
        self.assertEqual(p["sample_sizes"], [40])
        self.assertEqual(p["control_groups"], ["g:control"])
        self.assertEqual(p["uncertainty_kinds"], ["p_value"])
        self.assertEqual(p["findings_for"], ["F1"])
        self.assertIn("no study design", p["missing_inputs"])
        self.assertEqual(merge.schema_errors(kg), [])
        problems, rep = build_and_validate(kg)
        self.assertEqual(problems, [])
        self.assertTrue(rep["conforms"], json.dumps(rep["violation_summary"], indent=1))

    def test_I24_profile_without_basis(self):
        from test_schema_shapes import build_and_validate
        kg = _with_profiles(EXAMPLE)
        p = kg["claim_evidence"][0]
        p.pop("based_on")
        p.pop("missing_inputs")
        problems, rep = build_and_validate(kg)
        self.assertEqual(problems, [])
        self.assertFalse(rep["conforms"])
        self.assertTrue(any("I24" in m for m in rep["violation_summary"]), rep["violation_summary"])

    def test_fully_populated_profile_conforms(self):
        from test_schema_shapes import build_and_validate
        import merge
        kg = _with_profiles(EXAMPLE)
        p = kg["claim_evidence"][0]
        p.update({"design_types": ["randomized_controlled_trial", "laboratory_experiment"], "randomized": ["no", "yes"],
                  "blinded": ["not_reported"], "preregistration": ["no"], "units_of_analysis": ["pot"],
                  "contradicting_results": ["R1"], "findings_against": ["F1"], "findings_on_contradicting": ["F1"],
                  "notes": "designs: every study design of the paper", "description": "synthetic",
                  "revised_by": [ce.RUN]})  # a Node slot (set by apply_review.py); any run id resolves
        slots = set(json.loads((SKILL / "schema" / "generated" / "rdf_map.json").read_text())["slots"]["ClaimEvidence"])
        self.assertEqual(slots - set(p), set())  # every slot of the class is exercised
        self.assertEqual(merge.schema_errors(kg), [])
        problems, rep_ = build_and_validate(kg)
        self.assertEqual(problems, [])
        self.assertTrue(rep_["conforms"], json.dumps(rep_["violation_summary"], indent=1))

    def test_multivalued_tristate_only_on_profiles(self):
        import merge
        kg = _with_profiles(EXAMPLE)
        kg["claim_evidence"][0]["randomized"] = ["yes", "no"]
        self.assertEqual(merge.schema_errors(kg), [])
        kg["study_designs"] = [rec("sd:x", randomized=["yes", "no"])]
        self.assertTrue(merge.schema_errors(kg))


if __name__ == "__main__":
    unittest.main()
