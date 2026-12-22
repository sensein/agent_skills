"""Pipeline order and graph connectivity (issue 190): audit stage order, review provenance, references in the
publication's reference list, hand-written run start times, and checks/ work files.

Run: python -m unittest tests.test_pipeline_graph   (from the skill directory)
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
sys.path.insert(0, str(SKILL / "tests"))

from test_pipeline_scripts import make_work, run, write  # noqa: E402
from test_schema_shapes import EXAMPLE, build_and_validate  # noqa: E402


def components_warning(rep: dict) -> list[str]:
    return [x for x in rep["graph_warnings"] if "connected components" in x]


def graph_of_work(w: Path) -> dict:
    """Build and validate the work dir's graph the way build_graph.py does (merge of verified + checks)."""
    import build_graph
    import validate_graph
    from merge import load_kg_inputs

    kg = load_kg_inputs(w)
    # make_work has no source records: add the publication and the JATS version its evidence names
    kg["publication"] = {"id": "pub", "label": "paper", "title": "A paper", "generated_by": "run:components"}
    kg["document_versions"] = [{"id": "dv:jats", "label": "JATS", "version_of": "pub", "version_type": "version_of_record",
                                "media_type": "application/xml", "generated_by": "run:components"}]
    for r in kg["extraction_runs"]:
        if r["id"] == "run:components":
            r["used"] = ["dv:jats"]
    stem = w / "graph" / "X"
    build_graph.build(kg, stem)
    return validate_graph.validate(stem.with_name("X.ttl"))


class AuditOrderTest(unittest.TestCase):
    def test_review_before_the_stages_that_read_it(self):
        import run as runmod
        a = runmod.AUDIT
        for later in ("rubric", "claim_evidence", "entities", "build", "report"):
            self.assertLess(a.index("review"), a.index(later), later)
        for earlier in ("checks", "tables", "artifacts"):  # their findings are what the review reviews
            self.assertLess(a.index(earlier), a.index("review"), earlier)

    def test_rubric_sees_the_review_overlay_of_the_same_pass(self):
        # rubric (score_rubric.py) reads the merged inputs, zz_review.json included: a review drop of the only
        # parameter it would cite must be gone from D4's basis when the rubric runs after the review
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            self.assertEqual(run("score_rubric.py", str(w)).returncode, 0)
            self.assertIn("par:rate", d4_basis(w))  # without the review, D4 is based on the parameter
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "drop", "target": "par:rate", "note": "not stated in this paper"}]})
            self.assertEqual(run("apply_review.py", str(w)).returncode, 0)
            r = run("score_rubric.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertNotIn("par:rate", d4_basis(w))

    def test_audit_runs_the_review_before_the_rubric(self):
        # run.py audit itself, with its own stage order: review and rubric run for real, the other stages are
        # skipped. A rubric scored before the review would still cite the dropped parameter and miss the correction.
        import run as runmod
        real, calls = runmod.run_stage, []

        def stage(name, w, extra=None):
            calls.append(name)
            return real(name, w, extra) if name in ("review", "rubric") else 0
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "drop", "target": "par:rate", "note": "not stated in this paper"},
                {"op": "correct", "target": "rubric:D1_data_availability", "slot": "score", "value": 2,
                 "based_on": ["table1"], "note": "a controlled-access process is named"}]})
            with mock.patch.object(runmod, "run_stage", side_effect=stage), \
                    mock.patch.object(sys, "argv", ["run.py", "audit", str(w)]), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runmod.main(), 0)
            self.assertLess(calls.index("review"), calls.index("rubric"))
            self.assertNotIn("par:rate", d4_basis(w))
            d1 = rubric_score(w, "D1_data_availability")
            self.assertEqual((d1["score"], d1.get("revised_by")), (2, ["run:review"]))

    def test_review_failure_stops_the_audit_before_the_rubric(self):
        import run as runmod
        calls = []

        def stage(name, w, extra=None):
            calls.append(name)
            return 1 if name == "review" else 0
        with tempfile.TemporaryDirectory() as d:
            with mock.patch.object(runmod, "run_stage", side_effect=stage), \
                    mock.patch.object(sys, "argv", ["run.py", "audit", d]), contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(runmod.main(), 1)
            self.assertEqual(calls[-1], "review")
            self.assertNotIn("rubric", calls)


def d4_basis(w: Path) -> list[str]:
    return rubric_score(w, "D4_method_parameter_completeness").get("based_on", [])  # an empty basis is left out


def rubric_score(w: Path, dim: str) -> dict:
    frag = json.loads((w / "checks" / "reproducibility.json").read_text())
    return next(r for r in frag["rubric_scores"] if r["dimension"] == dim)


class RubricReviewTest(unittest.TestCase):
    def test_review_correction_reaches_the_rubric_score(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "_rubric.json", {"scores": {"D1_data_availability": {
                "score": 1, "based_on": ["par:rate"], "rationale": "host reading"}}})
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "correct", "target": "rubric:D1_data_availability", "slot": "score", "value": 3,
                 "based_on": ["table1"], "note": "the data are public"},
                {"op": "correct", "target": "rubric:D2_code_availability", "slot": "score", "value": 3,
                 "note": "no basis given"},
                {"op": "set_status", "target": "rubric:D3_computational_environment", "finding_status": "refuted",
                 "note": "scores have no status"}]})
            r = run("apply_review.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertIn("deferred op 0", r.stdout)
            self.assertNotIn("refused", r.stdout)
            log = json.loads((w / "checks" / "review_log.json").read_text())
            self.assertEqual([e["status"] for e in log["operations"]], ["deferred"] * 3)
            self.assertNotIn("rubric_scores", json.loads((w / "checks" / "zz_review.json").read_text()))
            r = run("score_rubric.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            d1 = rubric_score(w, "D1_data_availability")
            self.assertEqual(d1["score"], 3)
            self.assertEqual(d1["based_on"], ["table1"])
            self.assertEqual(d1["generated_by"], "run:rubric")
            self.assertEqual(d1["revised_by"], ["run:review"])
            self.assertNotIn("revised_by", rubric_score(w, "D2_code_availability"))  # refused: no based_on
            self.assertNotIn("revised_by", rubric_score(w, "D3_computational_environment"))
            rep = json.loads((w / "checks" / "rubric_report.json").read_text())
            self.assertEqual(next(t for t in rep["table"] if t["dimension"] == "D1_data_availability")["source"],
                             "judge")
            self.assertEqual(len(rep["problems"]), 2, rep["problems"])
            # the fixture has no statements or probes, so its rule scores fail I9 whatever the review does; the
            # review's revision must still keep the graph one component
            g = graph_of_work(w)
            self.assertEqual([k for k in g["violation_summary"] if not k.startswith("I9")], [])
            self.assertEqual(components_warning(g), [])

    def test_correction_without_the_review_overlay_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "correct", "target": "rubric:D1_data_availability", "slot": "score", "value": 3,
                 "based_on": ["table1"], "note": "the data are public"}]})
            self.assertEqual(run("score_rubric.py", str(w)).returncode, 0)  # apply_review.py has not run
            self.assertNotIn("revised_by", rubric_score(w, "D1_data_availability"))


class ReviewProvenanceTest(unittest.TestCase):
    def test_review_without_findings_is_connected(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "correct", "target": "par:rate", "slot": "unit", "value": "hertz", "note": "spelled out"},
                {"op": "drop", "target": "fig1", "note": "duplicate"},
                {"op": "set_severity", "target": "par:rate", "severity": "info", "note": "refused: not a finding"}]})
            r = run("apply_review.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            frag = json.loads((w / "checks" / "zz_review.json").read_text())
            rr = frag["extraction_runs"][0]
            self.assertEqual(rr["informed_by"], ["run:components"])  # the runs of par:rate and fig1
            p = next(x for x in frag["parameters"] if x["id"] == "par:rate")
            self.assertEqual(p["generated_by"], "run:components")  # who generated it is not rewritten
            self.assertEqual(p["revised_by"], ["run:review"])
            rep = graph_of_work(w)
            self.assertTrue(rep["conforms"], json.dumps(rep["violation_summary"], indent=1))
            self.assertEqual(components_warning(rep), [])

    def test_refused_only_review_is_informed_by_the_graph_it_read(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "correct", "target": "nope", "slot": "unit", "value": "x", "note": "unknown target"}]})
            self.assertEqual(run("apply_review.py", str(w)).returncode, 0)
            frag = json.loads((w / "checks" / "zz_review.json").read_text())
            self.assertEqual(frag["extraction_runs"][0]["informed_by"], ["run:components"])
            self.assertNotIn("parameters", frag)  # nothing changed, nothing overlaid
            self.assertEqual(components_warning(graph_of_work(w)), [])

    def test_records_rebuilt_after_the_review(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "reproducibility.json", {
                "extraction_runs": [{"id": "run:rubric", "label": "rubric", "stage": "rubric"}],
                "rubric_scores": [{"id": "rubric:D1", "label": "D1", "dimension": "D1_data_availability", "score": 1,
                                   "rationale": "r", "extraction_method": "computed", "based_on": ["par:rate"]},
                                  {"id": "rubric:D2", "label": "D2", "dimension": "D2_code_availability", "score": 1,
                                   "rationale": "r", "extraction_method": "computed", "based_on": ["par:rate"]}]})
            write(w / "checks" / "claim_evidence.json", {
                "extraction_runs": [{"id": "run:claim-evidence", "label": "claim evidence", "stage": "claim_evidence"}],
                "claim_evidence": [{"id": "ce:1", "label": "evidence inputs"}]})
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "note", "target": "rubric:D1", "note": "an overlay edit of a rebuilt record"},
                {"op": "correct", "target": "ce:1", "slot": "label", "value": "x", "note": "computed"},
                {"op": "drop", "target": "rubric:D2", "note": "a drop applies after the rebuild"},
                {"op": "correct", "target": "par:rate", "slot": "unit", "value": "hertz", "note": "spelled out"}]})
            self.assertEqual(run("apply_review.py", str(w)).returncode, 0)
            log = json.loads((w / "checks" / "review_log.json").read_text())
            self.assertEqual([e["status"] for e in log["operations"]], ["refused", "refused", "applied", "applied"])
            self.assertIn("correct a rubric score", log["operations"][0]["reason"])
            self.assertIn("claim evidence is computed", log["operations"][1]["reason"])
            frag = json.loads((w / "checks" / "zz_review.json").read_text())
            self.assertEqual(frag["_drop"], ["rubric:D2"])
            # never informed by the runs of the stages after the review (a cycle in the run order)
            self.assertEqual(frag["extraction_runs"][0]["informed_by"], ["run:components"])
            from merge import load_kg_inputs
            kg = load_kg_inputs(w)  # zz_review.json merges last: its drop removes the rebuilt record
            self.assertEqual([r["id"] for r in kg["rubric_scores"]], ["rubric:D1"])

    def test_review_naming_only_later_stage_records_is_informed_by_the_earlier_runs(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "reproducibility.json", {
                "extraction_runs": [{"id": "run:rubric", "label": "rubric", "stage": "rubric"}],
                "rubric_scores": [{"id": "rubric:D1", "label": "D1", "dimension": "D1_data_availability", "score": 1,
                                   "rationale": "r", "extraction_method": "computed", "based_on": ["par:rate"]}]})
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "drop", "target": "rubric:D1", "note": "only a later-stage record is named"}]})
            self.assertEqual(run("apply_review.py", str(w)).returncode, 0)
            frag = json.loads((w / "checks" / "zz_review.json").read_text())
            self.assertEqual(frag["extraction_runs"][0]["informed_by"], ["run:components"])


class ReferenceListTest(unittest.TestCase):
    def test_uncited_reference_is_in_the_publication_reference_list(self):
        kg = copy.deepcopy(EXAMPLE)
        # a reference no sentence cites, written without a generating run: before, a component of its own
        kg["references"] = [{"id": "ref:9", "label": "Ref 9", "ref_number": 9, "raw_text": "C. Author. 2001."}]
        problems, rep = build_and_validate(kg)
        self.assertEqual(problems, [])
        self.assertTrue(rep["conforms"], json.dumps(rep["violation_summary"], indent=1))
        self.assertEqual(components_warning(rep), [])

    def test_reference_list_is_derived(self):
        import build_graph
        kg = {"publication": {"id": "pub", "reference_list": ["stale"]},
              "references": [{"id": "ref:1"}, {"id": "ref:2"}]}
        build_graph.link_reference_list(kg)
        self.assertEqual(kg["publication"]["reference_list"], ["ref:1", "ref:2"])
        kg["references"] = []
        build_graph.link_reference_list(kg)
        self.assertNotIn("reference_list", kg["publication"])


class LateStartTest(unittest.TestCase):
    def test_start_after_its_own_end_is_removed(self):
        from merge import drop_late_starts
        frag = {"extraction_runs": [
            {"id": "run:a", "started_at": "2001-01-01T00:00:00Z", "ended_at": "2001-01-01T01:00:00Z"},
            {"id": "run:b", "started_at": "2001-01-01T12:00:00+00:00", "ended_at": "2001-01-01T06:00:00Z"},
            {"id": "run:c", "started_at": "2001-01-01T06:00:00", "ended_at": "2001-01-01T06:00:00"},
            {"id": "run:d", "started_at": "2001-01-01T12:00:00", "ended_at": "2001-01-01T06:00:00Z"},  # zone unknown
            {"id": "run:e", "started_at": "2001-01-01T12:00:00Z"}]}  # nothing to compare with
        problems = drop_late_starts(frag, "checks/judgment.json")
        runs = {r["id"]: r for r in frag["extraction_runs"]}
        self.assertNotIn("started_at", runs["run:b"])
        self.assertEqual(runs["run:b"]["ended_at"], "2001-01-01T06:00:00Z")
        for k in ("run:a", "run:c", "run:d", "run:e"):
            self.assertIn("started_at", runs[k], k)
        self.assertEqual(len(problems), 1)
        self.assertIn("run:b", problems[0])

    def test_file_time_is_a_note_only(self):
        # the issue 190 case: a hand-written start later than the stages that read the fragment, with no ended_at.
        # The content does not show it; the file time is only noted, nothing is removed.
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            future = time.strftime("%Y-%m-%dT%H:%M:%S+00:00", time.gmtime(time.time() + 3 * 3600))
            write(w / "checks" / "judgment.json", {
                "extraction_runs": [{"id": "run:assess-judgment", "label": "judgment", "stage": "assess",
                                     "started_at": future, "associated_agent": ["agent:host-model"]}],
                "negative_facts": []})
            from merge import load_kg_inputs
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                kg = load_kg_inputs(w)
            self.assertEqual(err.getvalue(), "")  # stages that load the inputs do not repeat the note
            self.assertEqual(next(r for r in kg["extraction_runs"] if r["id"] == "run:assess-judgment")["started_at"],
                             future)
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                kg = load_kg_inputs(w, time_notes=True)  # build_graph.py: once per audit
            self.assertIn("note: checks/judgment.json: run 'run:assess-judgment'", err.getvalue())
            self.assertEqual(next(r for r in kg["extraction_runs"] if r["id"] == "run:assess-judgment")["started_at"],
                             future)

    def test_merge_removes_a_start_after_the_end_and_reports_it(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "extractions" / "10_design.json", {
                "extraction_runs": [{"id": "run:flow-a", "label": "flow A", "stage": "flow",
                                     "started_at": "2001-01-01T12:00:00Z", "ended_at": "2001-01-01T06:00:00Z"}],
                "hypotheses": []})
            r = run("merge.py", str(w))
            rep = json.loads((w / "extractions" / "merge_report.json").read_text())
            self.assertTrue(any("run:flow-a" in p and "ended_at" in p for p in rep["merge_problems"]), r.stdout)
            merged = json.loads((w / "extractions" / "merged.json").read_text())
            self.assertNotIn("started_at", next(x for x in merged["extraction_runs"] if x["id"] == "run:flow-a"))


class CheckWorkFilesTest(unittest.TestCase):
    def test_check_requests_with_a_run_block_is_not_a_fragment(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "check_requests.json", {
                "extraction_runs": [{"id": "run:assess-requests", "label": "requests", "stage": "assess"}],
                "requests": [{"id": "cr1", "check": "sampling_nyquist", "concerns": ["par:rate"],
                              "args": {"sampling_rate_hz": 100, "cutoff_hz": 60}}]})
            from merge import load_kg_inputs
            err = io.StringIO()
            with contextlib.redirect_stderr(err):
                kg = load_kg_inputs(w)
            self.assertEqual(err.getvalue(), "")
            self.assertNotIn("run:assess-requests", {r["id"] for r in kg["extraction_runs"]})


if __name__ == "__main__":
    unittest.main()
