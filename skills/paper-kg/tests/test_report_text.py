"""Report text fixes (#181): limitation and refuted counts, the hypothesis roll-up through claims, the rule score
and per-guideline counts, a title for a paper no lookup names, the triple count, mermaid edges to nodes left out,
grounding source labels, and gap records that restate one already extracted.

Synthetic inputs only: no network, no real paper.
Run: python -m unittest tests.test_report_text   (from the skill directory)
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_pipeline_scripts import write  # noqa: E402

import render_report  # noqa: E402

try:
    import rdflib  # noqa: F401
    HAVE_RDF = True
except ImportError:
    HAVE_RDF = False


def run(script: str, *args: str) -> subprocess.CompletedProcess:
    e = {k: v for k, v in os.environ.items() if k != "PAPERKG_CONFIDENTIAL"}
    return subprocess.run([sys.executable, str(SCRIPTS / script), *args], capture_output=True, text=True, env=e)


class CountsTest(unittest.TestCase):
    def test_limitations_inferred_are_not_the_authors(self):
        lims = [{"author_stated": True}, {"author_stated": False}, {}]
        self.assertEqual(render_report.limitation_counts(lims), "3 limitations (2 stated by the authors)")
        self.assertEqual(render_report.limitation_counts([{"author_stated": True}]),
                         "1 limitation (all stated by the authors)")
        self.assertEqual(render_report.limitation_counts([]), "0 limitations")

    def test_refuted_only_counts_review_when_review_refuted(self):
        f = [{"finding_status": "refuted", "notes": "review (run:review-1): status candidate -> refuted"},
             {"finding_status": "refuted", "notes": "the extractor marked it"},
             {"finding_status": "confirmed"}]
        self.assertEqual(render_report.refuted_text(f), "2 refuted (1 on review)")
        self.assertEqual(render_report.refuted_text(f[:1]), "1 refuted on review")
        self.assertEqual(render_report.refuted_text(f[2:]), "0 refuted")
        corrected = {"finding_status": "refuted", "notes": 'review (run:review): finding_status corrected from '
                                                           '"candidate" to "refuted". wrong table'}
        self.assertEqual(render_report.refuted_text([corrected]), "1 refuted on review")

    def test_guideline_counts_split_profile_items(self):
        todo = {"guidelines": ["core", "ARRIVE-2.0"], "n_items": 6,
                "items": [{"checklist": "core"}] * 3 + [{"checklist": "ARRIVE-2.0"}] * 2
                + [{"checklist": "profile:neuro"}]}
        self.assertEqual(render_report.guideline_counts(todo),
                         "core (3), ARRIVE-2.0 (2), 1 items of the neuro profile; 6 items in all")
        self.assertEqual(render_report.guideline_counts({"guidelines": ["core"], "n_items": 4}), "core (4 items)")


    def test_failed_checks_are_grouped_by_finding_type_not_called_arithmetic(self):
        # an uncited float is a reporting omission and a GRIM failure an arithmetic error (refs #192)
        text = render_report.failed_by_type({"float_referenced": {"fail": 2, "pass": 4}, "grim": {"fail": 1},
                                             "crossref_target_exists": {"pass": 6}})
        self.assertEqual(text, " (1 arithmetic error, 2 reporting omissions)")
        self.assertEqual(render_report.failed_by_type({"grim": {"pass": 3}}), "")
        self.assertEqual(render_report.plural(3, "internal inconsistency"), "3 internal inconsistencies")
        self.assertEqual(render_report.plural(1, "statistical concern"), "1 statistical concern")
        self.assertEqual(render_report.plural(2, "methodological gap"), "2 methodological gaps")
        # a check run_checks does not list, or no run_checks at all, is counted as "other"; the report is still written
        self.assertEqual(render_report.failed_by_type({"not_a_check": {"fail": 2}}), " (2 other)")
        with mock.patch.dict(sys.modules, {"run_checks": None}):
            self.assertEqual(render_report.failed_by_type({"grim": {"fail": 1}}), " (1 other)")
        src = (Path(render_report.__file__)).read_text()
        self.assertNotIn("failed arithmetically", src)


class HypothesisRollupTest(unittest.TestCase):
    def test_results_reach_a_hypothesis_through_claims(self):
        links = [{"link_subject": "cl:1", "link_relation": "addresses", "link_object": "hyp:1"},
                 {"link_subject": "res:1", "link_relation": "supports", "link_object": "cl:1"},
                 {"link_subject": "res:2", "link_relation": "contradicts", "link_object": "hyp:2"}]
        claims, res, verdict = render_report.hypothesis_rollup("hyp:1", links)
        self.assertEqual(claims, ["cl:1"])
        self.assertEqual([r["link_subject"] for r in res], ["res:1"])
        self.assertEqual(verdict, "supports")
        self.assertEqual(render_report.hypothesis_rollup("hyp:2", links)[2], "contradicts")

    def test_result_addressing_hypothesis_is_a_result_and_counted_once(self):
        links = [{"link_subject": "res:1", "link_relation": "addresses", "link_object": "hyp:1"},
                 {"link_subject": "cl:1", "link_relation": "addresses", "link_object": "hyp:1"},
                 {"link_subject": "cl:1", "link_relation": "addresses", "link_object": "hyp:1"},
                 {"link_subject": "res:2", "link_relation": "supports", "link_object": "hyp:1"},
                 {"link_subject": "res:2", "link_relation": "supports", "link_object": "cl:1"}]
        claims, res, _ = render_report.hypothesis_rollup("hyp:1", links, {"cl:1"})
        self.assertEqual(claims, ["cl:1"])
        self.assertEqual(sorted(r["link_subject"] for r in res), ["res:1", "res:2"])

    def test_claims_without_results_say_so(self):
        links = [{"link_subject": "cl:1", "link_relation": "addresses", "link_object": "hyp:1"}]
        self.assertEqual(render_report.hypothesis_rollup("hyp:1", links)[2], "addressed by claims; no result linked")
        self.assertEqual(render_report.hypothesis_rollup("hyp:9", links)[2], "not linked")


class TitleTest(unittest.TestCase):
    def test_page_one_largest_text(self):
        pdf = {"blocks": [{"page": 1, "size": 8, "text": "RESEARCH ARTICLE"},
                          {"page": 1, "size": 18, "text": "A study of"}, {"page": 1, "size": 18, "text": "things"},
                          {"page": 2, "size": 30, "text": "not page one"}]}
        self.assertEqual(render_report.page_one_title(pdf), "A study of things")
        self.assertIsNone(render_report.page_one_title({}))

    def test_resolve_ids_takes_a_title(self):
        with tempfile.TemporaryDirectory() as d:
            r = run("resolve_ids.py", "--doi", "10.1234/x.y", "--out", d, "--offline", "--title", " My Title ")
            self.assertEqual(r.returncode, 0, r.stderr)
            w = Path(next(ln.split("=", 1)[1] for ln in r.stdout.splitlines() if ln.startswith("work=")))
            meta = json.loads((w / "source" / "metadata.json").read_text())
            self.assertEqual((meta["title"], meta["title_source"]), ("My Title", "user"))
            frag = json.loads((w / "extractions" / "00_metadata.json").read_text())
            self.assertEqual(frag["publication"]["title"], "My Title")
            r = run("resolve_ids.py", "--doi", "10.1234/x.y", "--out", d, "--offline")  # a rerun keeps it
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertEqual(json.loads((w / "source" / "metadata.json").read_text())["title"], "My Title")

    def test_set_title_on_existing_work_dir(self):
        import paperkg
        with tempfile.TemporaryDirectory() as d:
            w = Path(d)
            write(w / "source" / "metadata.json", {"paper_id": "pdf-abc"})
            write(w / "extractions" / "00_metadata.json", {"publication": {"id": "pub", "label": "publication"}})
            write(w / "extractions" / "verified.json", {"publication": {"id": "pub", "label": "publication"}})
            paperkg.set_title(w, "A Real Title")
            self.assertEqual(json.loads((w / "extractions" / "verified.json").read_text())["publication"]["title"],
                             "A Real Title")
            paperkg.set_title(w, "   ")  # blank: nothing changes
            self.assertEqual(json.loads((w / "source" / "metadata.json").read_text())["title"], "A Real Title")
            pub = json.loads((w / "extractions" / "00_metadata.json").read_text())["publication"]
            self.assertEqual((pub["title"], pub["label"]), ("A Real Title", "A Real Title"))

    def test_report_labels_a_guessed_title(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            write(w / "source" / "metadata.json", {"paper_id": "pdf-abc"})
            write(w / "parsed" / "pdf_blocks.json", {"blocks": [{"page": 1, "size": 20, "text": "Guessed Title"}]})
            write(w / "extractions" / "verified.json", {"paper_id": "pdf-abc", "publication": {
                "id": "pub", "label": "publication", "generated_by": "run:resolve"}})
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            md = (w / "report" / "report.md").read_text()
            self.assertIn("# Audit report: Guessed Title", md)
            self.assertIn("largest text on page 1", md)


class MermaidTest(unittest.TestCase):
    def test_edges_only_between_drawn_nodes(self):
        claims = [{"id": f"cl:{i}", "label": f"claim {i}", "statement_text": "x", "generated_by": "run:x"}
                  for i in range(25)]
        results = [{"id": f"res:{i}", "label": f"result {i}", "generated_by": "run:x"} for i in range(25)]
        links = [{"id": f"lk:{i}", "link_subject": f"res:{i}", "link_relation": "supports", "link_object": f"cl:{i}",
                  "generated_by": "run:x"} for i in range(25)]
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            write(w / "source" / "metadata.json", {"paper_id": "P", "title": "t"})
            write(w / "extractions" / "verified.json", {"paper_id": "P", "publication": {
                "id": "pub", "label": "t", "title": "t", "generated_by": "run:resolve"},
                "claims": claims, "results": results, "evidence_links": links})
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            md = (w / "report" / "report.md").read_text()
            block = md.split("```mermaid", 1)[1].split("```", 1)[0]
            self.assertIn("res_19 -->|supports| cl_19", block)
            self.assertNotIn("cl_20", block)  # claims past the 20 drawn: neither node nor edge
            drawn = set(re.findall(r"^  (\w+)[\[({]", block, re.M))
            for e in re.findall(r"^  (\w+) \S+ (\w+)$", block, re.M):
                self.assertTrue(set(e) <= drawn, e)


class RuleScoreTest(unittest.TestCase):
    def test_rule_score_column(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            write(w / "source" / "metadata.json", {"paper_id": "P", "title": "t"})
            write(w / "extractions" / "verified.json", {"paper_id": "P", "publication": {
                "id": "pub", "label": "t", "title": "t", "generated_by": "run:resolve"}})
            write(w / "checks" / "reproducibility.json", {"rubric_scores": [
                {"id": "rs:D1", "label": "D1", "dimension": "D1", "score": 2, "rationale": "r", "based_on": ["pub"],
                 "generated_by": "run:rubric"}]})
            write(w / "checks" / "rubric_report.json", {"table": [{"dimension": "D1", "rule_score": 1, "final": 2}]})
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            md = (w / "report" / "report.md").read_text()
            self.assertIn("| dimension | score | rule score | basis |", md)
            self.assertIn("| D1 | 2/3 | 1/3 |", md)


class GroundingSourceTest(unittest.TestCase):
    def test_imported_term_names_its_own_ontology(self):
        from entities import source_label
        c = {"source": "structsense:trusted:uberon", "curie": "CHEBI:15377", "source_prefix": "UBERON"}
        self.assertEqual(source_label(c), "structsense:trusted:uberon (a CHEBI term found in that lexicon)")
        self.assertEqual(source_label({"source": "structsense:trusted:chebi", "curie": "CHEBI:1"}),
                         "structsense:trusted:chebi")
        # a lexicon whose own terms use another prefix than its name
        self.assertEqual(source_label({"source": "structsense:trusted:cell_taxonomy", "curie": "BKE:1",
                                       "source_prefix": "BKE"}), "structsense:trusted:cell_taxonomy")
        self.assertEqual(source_label({"source": "structsense:curated", "curie": "CL:1"}), "structsense:curated")
        self.assertEqual(source_label({"source": "wikidata", "curie": "wikidata:Q1"}), "wikidata")


class GapDuplicateTest(unittest.TestCase):
    def test_restated_records_fold_into_existing(self):
        from local_llm import drop_gap_duplicates
        q = "Rats were tested in a sound booth."
        kg = {"materials": [{"id": "mat:booth", "label": "Sound booth", "evidence": [{"quote": q}]}]}
        frag = {"materials": [
            {"id": "mat:g1", "label": "sound booth", "evidence": [{"quote": "another sentence"}]},
            {"id": "mat:g2", "label": "booth", "evidence": [{"quote": "Rats were tested in a  sound booth."}]},
            {"id": "mat:g3", "label": "speaker", "evidence": [{"quote": q}]},
            {"id": "mat:g4", "label": "Speaker", "evidence": [{"quote": q}]}],
            "process_steps": [{"id": "step:g1", "label": "testing", "uses_materials": ["mat:g2", "mat:booth", "mat:g4"],
                               "notes": "mat:g2", "order_hint": ["a", "a"]}]}
        out, dups = drop_gap_duplicates(frag, kg)
        # g1: same label, other quote (a second booth sentence is not proof of one record); g3: shared quote only
        self.assertEqual(dups, {"mat:g2": "mat:booth", "mat:g4": "mat:g3"})
        self.assertEqual([r["id"] for r in out["materials"]], ["mat:g1", "mat:g3"])
        st = out["process_steps"][0]
        self.assertEqual(st["uses_materials"], ["mat:booth", "mat:g3"])
        self.assertEqual(st["notes"], "mat:g2")  # free text is never rewritten
        self.assertEqual(st["order_hint"], ["a", "a"])  # a list with nothing remapped keeps its repeats

    def test_same_label_other_value_is_kept(self):
        from local_llm import drop_gap_duplicates
        kg = {"parameters": [{"id": "par:1", "label": "Temperature", "numeric_value": 37,
                              "evidence": [{"quote": "incubated at 37 C"}]}]}
        frag = {"parameters": [{"id": "par:g1", "label": "temperature", "numeric_value": 4,
                                "evidence": [{"quote": "stored at 4 C"}]},
                               {"id": "par:g2", "label": "temperature", "numeric_value": 22,
                                "evidence": [{"quote": "kept at 22 C"}]}]}
        out, dups = drop_gap_duplicates(frag, kg)
        self.assertEqual(dups, {})
        self.assertEqual(len(out["parameters"]), 2)

    def test_earlier_gap_records_are_not_targets(self):
        from local_llm import drop_gap_duplicates
        q = "Rats were tested in a sound booth."
        kg = {"materials": [{"id": "mat:g9", "label": "booth", "evidence": [{"quote": q}], "generated_by": "run:local-gap"},
                            {"id": "mat:g8", "label": "booth", "evidence": [{"quote": q}]}]}
        frag = {"materials": [{"id": "mat:g1", "label": "booth", "evidence": [{"quote": q}]}]}
        out, dups = drop_gap_duplicates(frag, kg, {"mat:g8"})
        self.assertEqual(dups, {})

    def test_no_self_loop_after_folding(self):
        from local_llm import drop_gap_duplicates
        q = "q"
        kg = {"materials": [{"id": "mat:1", "label": "booth", "evidence": [{"quote": q}]}]}
        frag = {"materials": [{"id": "mat:g1", "label": "booth", "evidence": [{"quote": q}]}],
                "evidence_links": [{"id": "lk:g1", "link_subject": "mat:g1", "link_relation": "part_of",
                                    "link_object": "mat:1"}]}
        out, _ = drop_gap_duplicates(frag, kg)
        self.assertEqual(out["evidence_links"], [])


@unittest.skipUnless(HAVE_RDF, "rdflib not installed")
class TripleCountTest(unittest.TestCase):
    def test_build_count_matches_the_written_graph(self):
        import rdflib
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            write(w / "source" / "metadata.json", {"paper_id": "MIN"})
            write(w / "extractions" / "verified.json", {"paper_id": "MIN", "publication": {
                "id": "pub", "label": "a minimal paper", "title": "a minimal paper", "generated_by": "run:resolve"},
                "extraction_runs": [{"id": "run:resolve", "label": "resolve", "stage": "resolve",
                                     "associated_agent": ["agent:paper-kg"]}],
                "agents": [{"id": "agent:paper-kg", "label": "paper-kg scripts", "agent_kind": "software"}]})
            r = run("build_graph.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            rep = json.loads((w / "graph" / "MIN.build.json").read_text())
            g = rdflib.Graph().parse(w / "graph" / "MIN.ttl")
            self.assertEqual(rep["triples"], len(g))


if __name__ == "__main__":
    unittest.main()
