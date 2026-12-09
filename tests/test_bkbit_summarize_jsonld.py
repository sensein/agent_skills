"""Unit tests for the bkbit-data-translators skill's summarize_jsonld.py.

bkbit translators often print an error and exit 0, so this script is what
tells an agent a run actually produced a graph. These tests write small
JSON-LD files and check each verdict. Standard library only, like the rest
of the suite.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT = REPO_ROOT / "skills" / "bkbit-data-translators" / "scripts" / "summarize_jsonld.py"

# Loaded under its own name: other tests put a different skill's "scripts"
# package on sys.path.
_spec = importlib.util.spec_from_file_location("bkbit_summarize_jsonld", SCRIPT)
sj = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(sj)

CONTEXT = "https://raw.githubusercontent.com/brain-bican/models/main/jsonld-context-autogen/genome_annotation.context.jsonld"


class SummarizeJsonldTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def write(self, name: str, content) -> Path:
        path = self.dir / name
        text = content if isinstance(content, str) else json.dumps(content)
        path.write_text(text, encoding="utf-8")
        return path

    def run_main(self, *args: str) -> tuple[int, str]:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = sj.main(list(args))
        return code, out.getvalue()

    def test_valid_file_counts_objects_by_type(self):
        path = self.write("ok.jsonld", {
            "@context": CONTEXT,
            "@graph": [
                {"id": "urn:bkbit:1", "category": ["bican:GeneAnnotation"]},
                {"id": "urn:bkbit:2", "category": ["bican:GeneAnnotation"]},
                {"id": "urn:bkbit:3", "type": "https://w3id.org/biolink/vocab/OrganismTaxon"},
            ],
        })
        report = sj.summarize(path)
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["objects"], 3)
        self.assertEqual(report["types"], {"GeneAnnotation": 2, "OrganismTaxon": 1})
        self.assertEqual(report["context"], CONTEXT)
        self.assertEqual(report["objects_without_id"], 0)

    def test_inline_context_is_reported_as_inline(self):
        path = self.write("inline.jsonld", {"@context": {"bican": "https://identifiers.org/brain-bican/vocab/"},
                                            "@graph": [{"id": "a", "type": "X"}]})
        report = sj.summarize(path)
        self.assertEqual(report["problems"], [])
        self.assertEqual(report["context"], "<inline>")

    def test_empty_graph_fails(self):
        path = self.write("empty.jsonld", {"@context": CONTEXT, "@graph": []})
        report = sj.summarize(path)
        self.assertTrue(any("@graph is empty" in p for p in report["problems"]))

    def test_missing_context_fails_and_prints_no_context_line(self):
        path = self.write("noctx.jsonld", {"@graph": [{"id": "a", "type": "X"}]})
        report = sj.summarize(path)
        self.assertIn("missing @context", report["problems"])
        self.assertNotIn("context", report)
        code, out = self.run_main(str(path))
        self.assertEqual(code, 1)
        self.assertNotIn("@context:", out)

    def test_missing_graph_fails(self):
        path = self.write("nograph.jsonld", {"@context": CONTEXT})
        self.assertIn("missing @graph list", sj.summarize(path)["problems"])

    def test_conversion_error_text_is_flagged(self):
        path = self.write("failed.ttl", "Error during conversion: could not fetch context\n")
        problems = sj.summarize(path)["problems"]
        self.assertTrue(any("Error during conversion:" in p for p in problems))
        self.assertTrue(any("not valid JSON" in p for p in problems))

    def test_traceback_inside_valid_json_is_flagged(self):
        path = self.write("tb.jsonld", {"@context": CONTEXT, "@graph": [
            {"id": "a", "type": "X", "description": "Traceback (most recent call last): ..."}]})
        problems = sj.summarize(path)["problems"]
        self.assertTrue(any("Traceback" in p for p in problems))

    def test_duplicate_ids_fail_and_missing_ids_are_counted(self):
        path = self.write("dup.jsonld", {"@context": CONTEXT, "@graph": [
            {"id": "urn:bkbit:1", "type": "X"},
            {"@id": "urn:bkbit:1", "type": "X"},
            {"type": "Y"},
        ]})
        report = sj.summarize(path)
        self.assertIn("1 duplicate object id(s)", report["problems"])
        self.assertEqual(report["objects_without_id"], 1)

    def test_top_level_not_an_object_fails(self):
        path = self.write("list.jsonld", [{"id": "a"}])
        self.assertIn("top level is not a JSON object", sj.summarize(path)["problems"])

    def test_unreadable_file_fails(self):
        problems = sj.summarize(self.dir / "missing.jsonld")["problems"]
        self.assertTrue(problems and problems[0].startswith("cannot read file"))

    def test_exit_code_is_1_when_any_file_fails(self):
        good = self.write("good.jsonld", {"@context": CONTEXT, "@graph": [{"id": "a", "type": "X"}]})
        bad = self.write("bad.jsonld", {"@context": CONTEXT, "@graph": []})
        self.assertEqual(self.run_main(str(good))[0], 0)
        code, out = self.run_main(str(good), str(bad))
        self.assertEqual(code, 1)
        self.assertIn("[ok]", out)
        self.assertIn("[FAIL]", out)

    def test_json_flag_emits_parseable_reports(self):
        good = self.write("good.jsonld", {"@context": CONTEXT, "@graph": [{"id": "a", "type": "X"}]})
        bad = self.write("bad.jsonld", {"@graph": []})
        code, out = self.run_main(str(good), str(bad), "--json")
        self.assertEqual(code, 1)
        reports = json.loads(out)
        self.assertEqual([r["file"] for r in reports], [str(good), str(bad)])
        self.assertEqual(reports[0]["problems"], [])
        self.assertTrue(reports[1]["problems"])


if __name__ == "__main__":
    unittest.main()
