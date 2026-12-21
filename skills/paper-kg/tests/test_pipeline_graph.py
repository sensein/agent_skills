"""Pipeline order and graph connectivity (issue 190): audit stage order, review provenance, references in the
publication's reference list, hand-written run start times, and checks/ work files.

Run: python -m unittest tests.test_pipeline_graph   (from the skill directory)
"""
from __future__ import annotations

import contextlib
import copy
import io
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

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
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "drop", "target": "par:rate", "note": "not stated in this paper"}]})
            self.assertEqual(run("apply_review.py", str(w)).returncode, 0)
            r = run("score_rubric.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            rep = json.loads((w / "checks" / "rubric_report.json").read_text())
            basis = [b for row in rep["table"] for b in (row.get("based_on") or [])]
            self.assertNotIn("par:rate", basis)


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

    def test_records_rebuilt_after_the_review_are_refused(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "reproducibility.json", {
                "extraction_runs": [{"id": "run:rubric", "label": "rubric", "stage": "rubric"}],
                "rubric_scores": [{"id": "rubric:D1", "label": "D1", "dimension": "D1_data_availability", "score": 1,
                                   "rationale": "r", "extraction_method": "computed"}]})
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "correct", "target": "rubric:D1", "slot": "score", "value": 3, "note": "data are public"}]})
            self.assertEqual(run("apply_review.py", str(w)).returncode, 0)
            log = json.loads((w / "checks" / "review_log.json").read_text())
            self.assertEqual(log["operations"][0]["status"], "refused")
            self.assertIn("_rubric.json", log["operations"][0]["reason"])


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
    def test_start_after_the_file_was_written_is_removed(self):
        from merge import drop_late_starts
        with tempfile.TemporaryDirectory() as d:
            f = Path(d) / "judgment.json"
            frag = {"extraction_runs": [{"id": "run:a", "started_at": "2001-01-01T00:00:00Z"},
                                        {"id": "run:b", "started_at": "2001-01-01T12:00:00+00:00"},
                                        {"id": "run:c", "started_at": "2001-01-01T06:00:00"}]}
            write(f, frag)
            noon = 978350400  # 2001-01-01T12:00:00Z; the file was written at 06:00
            os.utime(f, (noon - 6 * 3600, noon - 6 * 3600))
            problems = drop_late_starts(frag, f, "checks/judgment.json")
            runs = {r["id"]: r for r in frag["extraction_runs"]}
            self.assertEqual(runs["run:a"]["started_at"], "2001-01-01T00:00:00Z")
            self.assertNotIn("started_at", runs["run:b"])
            self.assertEqual(runs["run:c"]["started_at"], "2001-01-01T06:00:00")  # equal to the write time: kept
            self.assertEqual(len(problems), 1)
            self.assertIn("run:b", problems[0])

    def test_future_start_is_removed_and_reported_on_merge(self):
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
            run_ = next(r for r in kg["extraction_runs"] if r["id"] == "run:assess-judgment")
            self.assertNotIn("started_at", run_)
            self.assertIn("run:assess-judgment", err.getvalue())
            self.assertIn("started_at", err.getvalue())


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
