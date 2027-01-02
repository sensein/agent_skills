"""Tests for the audit stages on small synthetic work directories (no network, no PDFs).

Run: python -m unittest tests.test_pipeline_scripts   (from the skill directory)
"""
from __future__ import annotations

import json
import re
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))


def run(script: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, str(SCRIPTS / script), *args], capture_output=True, text=True, cwd=SKILL)


def write(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1, ensure_ascii=False) if not isinstance(data, str) else data)


def cell(t, r, c, text, header=False, pv=None, hp=None):
    d = {"id": f"{t}/cell/{r},{c}", "row": r, "col": c, "raw_text": text, "is_header": header, "header_path": hp or []}
    if pv:
        d["parsed_values"] = pv
    return d


def make_work(root: Path) -> Path:
    """A tiny paper: one results section, one table, one figure mentioned that does not exist."""
    w = root / "PAPER1"
    run_c = {"id": "run:components", "label": "components", "stage": "components", "associated_agent": ["agent:paper-kg"]}
    agent = {"id": "agent:paper-kg", "label": "paper-kg scripts", "agent_kind": "software"}
    table = {"id": "table1", "label": "TABLE 1", "table_label": "TABLE 1", "caption": "Sample", "extraction_method": "caption_stated",
             "generated_by": "run:components", "evidence": [{"quote": "Sample", "source_version": "dv:jats", "verification": "verified_exact"}],
             "cells": [cell("table1", 0, 1, "Group A (N = 40)", True), cell("table1", 0, 2, "Group B (N = 50)", True),
                       cell("table1", 1, 0, "Female"), cell("table1", 1, 1, "12 (30.0%)", pv=["count=12", "percent=30.0"]),
                       cell("table1", 1, 2, "20 (41.0%)", pv=["count=20", "percent=41.0"]),
                       cell("table1", 2, 0, "Score"), cell("table1", 2, 1, "3.0±0.0", pv=["mean=3.0", "sd=0.0"]),
                       cell("table1", 2, 2, "4.1±1.2", pv=["mean=4.1", "sd=1.2"]),
                       cell("table1", 3, 1, "1.49"), cell("table1", 4, 1, "154"), cell("table1", 5, 1, "1.52")]}
    comps = {"extraction_runs": [run_c], "agents": [agent],
             "sections": [{"id": "sec:1", "label": "Results", "heading": "Results", "section_role": "results", "generated_by": "run:components"}],
             "tables": [table],
             "figures": [{"id": "fig1", "label": "Fig. 1", "figure_label": "Fig. 1", "extraction_method": "caption_stated",
                          "generated_by": "run:components", "evidence": [{"quote": "Design", "source_version": "dv:jats", "verification": "verified_exact"}]}]}
    write(w / "extractions" / "02_components.json", comps)
    write(w / "extractions" / "verified.json", {"paper_id": "PAPER1", **comps,
                                                "parameters": [{"id": "par:rate", "label": "sampling rate", "name": "sampling rate",
                                                                "value_text": "100 Hz", "numeric_value": 100, "unit": "Hz",
                                                                "parameter_status": "stated", "extraction_method": "text_stated",
                                                                "generated_by": "run:components",
                                                                "evidence": [{"quote": "signals were sampled at 100 Hz and low-pass filtered at 60 Hz",
                                                                              "block_id": "jats:b1", "source_version": "dv:jats",
                                                                              "verification": "verified_exact"}]}]})
    text = ("Group A differed from group B, t(24) = 2.10, p = .046, and 12/40 (31%) responded. "
            "The effect was 0.42 (95% CI 0.10–0.80). See Fig. 1 and Fig. 3 for details; Table 1 lists the sample. "
            "Signals were sampled at 100 Hz and low-pass filtered at 60 Hz.")
    blk = {"block_id": "jats:b1", "version": "dv:jats", "kind": "paragraph", "section_path": "Results", "section_role": "results",
           "text": text, "text_norm": text.lower()}
    write(w / "parsed" / "document.json", {"blocks": [blk], "versions": ["dv:jats"]})
    write(w / "parsed" / "section_ids.json", {"Results": "sec:1"})
    write(w / "source" / "metadata.json", {"paper_id": "PAPER1"})
    write(w / "parsed" / "tables" / "table1.csv",
          ",Group A (N = 40),Group B (N = 50)\nFemale,12 (30.0%),20 (41.0%)\nScore,3.0±0.0,4.1±1.2\n,1.49,\n,154,\n,1.52,\n")
    return w


class RunChecksTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.w = make_work(Path(cls.tmp.name))
        write(cls.w / "checks" / "check_requests.json", {"requests": [
            {"id": "cr1", "check": "sampling_nyquist", "args": {"sampling_rate_hz": 100, "cutoff_hz": 60},
             "concerns": ["par:rate"], "title": "cutoff vs Nyquist", "rationale": "both stated"},
            {"id": "cr2", "check": "sampling_nyquist", "args": {"sampling_rate_hz": 250, "cutoff_hz": 60},
             "concerns": ["par:rate"], "title": "invented number"},
            {"id": "cr3", "check": "os.system", "args": {}, "concerns": ["par:rate"]},
            {"id": "cr4", "check": "parts_sum_to_whole", "args": {"parts": [12, 20]}, "derived": {"whole": "12 + 20"},
             "concerns": ["table1"], "title": "derived whole"},
            # 28 is printed nowhere in table1: exact location rejects it (it was accepted only by
            # the old rounding tolerance; a false accept is worse than a false reject)
            {"id": "cr6", "check": "parts_sum_to_whole", "args": {"parts": [12, 28]}, "derived": {"whole": "12 + 28"},
             "concerns": ["table1"], "title": "unprinted literal"},
            {"id": "cr5", "check": "n_flow", "args": {}, "concerns": ["table1"]}]})
        cls.res = run("run_checks.py", str(cls.w))
        cls.frag = json.loads((cls.w / "checks" / "deterministic.json").read_text())
        cls.rep = json.loads((cls.w / "checks" / "checks_report.json").read_text())
        cls.by_check = {}
        for f in cls.frag["findings"]:
            cls.by_check.setdefault(f["check_id"], []).append(f)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_runs(self):
        self.assertEqual(self.res.returncode, 0, self.res.stderr)

    def test_statcheck_from_text(self):
        f = self.by_check["statcheck"][0]
        self.assertEqual(f["finding_type"], "check_passed")
        self.assertIn("t(24) = 2.10", f["evidence"][0]["quote"])

    def test_percent_in_text_flags_rounding(self):
        texts = [f for f in self.by_check["percent_from_counts"] if f["computation"]["observed"] == "31"]
        self.assertEqual(texts[0]["finding_status"], "confirmed")
        self.assertNotEqual(texts[0]["finding_type"], "check_passed")
        self.assertIn("constructive_suggestion", texts[0])

    def test_percent_in_table_uses_header_n(self):
        cells = {tuple(f["concerns"]): f for f in self.by_check["percent_from_counts"] if "table1/cell/1,2" in f["concerns"]}
        f = next(iter(cells.values()))
        self.assertNotEqual(f["finding_type"], "check_passed")  # 20/50 = 40.0, printed 41.0

    def test_zero_sd_grouped(self):
        f = self.by_check["mean_sd_plausibility"][0]
        self.assertEqual(f["finding_type"], "reporting_omission")
        self.assertIn("table1/cell/2,1", f["concerns"])

    def test_decimal_precision_column(self):
        self.assertTrue(any("154" in f["computation"]["observed"] for f in self.by_check["decimal_precision"]))

    def test_ci_and_crossref(self):
        self.assertEqual(self.by_check["ci_contains_estimate"][0]["finding_type"], "check_passed")
        missing = [f for f in self.by_check["crossref_target_exists"] if f["computation"]["observed"] == "absent"]
        self.assertEqual(len(missing), 1)
        self.assertIn("3", missing[0]["computation"]["expected"])

    def test_requests_validated(self):
        rej = {r["id"]: r["reason"] for r in self.rep["requests_rejected"]}
        self.assertIn("cr2", rej)
        self.assertIn("not located", rej["cr2"])
        self.assertIn("cr3", rej)
        self.assertIn("cr5", rej)  # profile family, not a function
        self.assertNotIn("cr1", rej)
        self.assertNotIn("cr4", rej)
        self.assertIn("not located", rej["cr6"])
        nyq = self.by_check["sampling_nyquist"][0]
        self.assertEqual(nyq["finding_status"], "confirmed")
        self.assertNotEqual(nyq["finding_type"], "check_passed")  # 60 Hz >= 50 Hz

    def test_fragment_is_schema_valid(self):
        from merge import merge_fragments, schema_errors
        kg, problems = merge_fragments([("deterministic.json", json.loads(json.dumps(self.frag)))], "PAPER1")
        self.assertEqual(schema_errors(kg), [])


class CrossrefWithoutFloatsTest(unittest.TestCase):
    """A reference to a table or an equation is a finding only when the document's tables or equations were found."""

    @staticmethod
    def run_check(records: dict):
        import run_checks as rc

        class KG:
            pass
        kg = KG()
        kg.records = records
        em = rc.Emitter(emit_passes=True)
        blocks = [{"block_id": "pdf:p1b1", "kind": "paragraph", "section_path": "Results", "section_role": "results",
                   "text": "The means are in Table 1 and Table 3, and the model is Eq (1); see Fig. 1 and Fig. 2."}]
        rc.auto_crossref_checks(blocks, kg, {"Results": "sec:results"}, em)
        out = {}
        for f in em.findings:
            if f["check_id"] == "crossref_target_exists":
                inputs = json.loads(f["computation"]["inputs_json"])
                out[(inputs["kind"], inputs["number"])] = f
        return out

    def test_no_table_or_equation_extracted_is_not_a_broken_reference(self):
        # a PDF parsed without a layout model: the figure was found, no table and no equation were
        got = self.run_check({"fig1": ("Figure", {"label": "Fig. 1"})})
        for key in (("table", 1), ("table", 3), ("equation", 1)):
            self.assertEqual(got[key]["finding_status"], "not_checkable", key)
            self.assertIn("cannot be checked", got[key]["notes"])
        self.assertEqual(got[("figure", 1)]["finding_type"], "check_passed")
        # figures were extracted, so a missing figure is still a finding
        self.assertEqual(got[("figure", 2)]["finding_status"], "confirmed")
        self.assertEqual(got[("figure", 2)]["computation"]["observed"], "absent")

    def test_a_missing_table_among_extracted_tables_is_a_finding(self):
        got = self.run_check({"fig1": ("Figure", {"label": "Fig. 1"}), "fig2": ("Figure", {"label": "Fig. 2"}),
                              "table1": ("Table", {"label": "Table 1"})})
        self.assertEqual(got[("table", 1)]["finding_type"], "check_passed")
        self.assertEqual(got[("table", 3)]["computation"]["observed"], "absent")
        self.assertEqual(got[("table", 3)]["finding_status"], "confirmed")


class CompareTablesTest(unittest.TestCase):
    def test_vision_discrepancy_and_plus_minus(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "table_transcriptions.json", {"table1": {"rows": [
                ["", "Group A (N = 40)", "Group B (N = 50)"], ["Female", "12 (30.0%)", "20 (41.0%)"],
                ["Score", "3.0±0.0", "4.1±1.2"], ["", "1.49", ""], ["", "1.54", ""], ["", "1.52", ""]], "notes": "Values are ρ."}})
            r = run("compare_tables.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            frag = json.loads((w / "checks" / "table_routes.json").read_text())
            disc = [f for f in frag["findings"] if f["check_id"] == "table_route_comparison"]
            self.assertEqual(len(disc), 1)
            self.assertEqual(disc[0]["computation"]["observed"], "154")
            self.assertEqual(disc[0]["computation"]["expected"], "1.54")
            self.assertIn("table1/cell/4,1", disc[0]["concerns"])
            sym = [f for f in frag["findings"] if f["check_id"] == "table_symbol_comparison"]
            self.assertEqual(len(sym), 1)  # rho only in the vision notes

    def test_pdf_only_grid_cites_its_own_version(self):
        """A PDF-only paper: the grid is rebuilt from PDF words, so it is not compared with that
        PDF's own text layer, and evidence never cites dv:jats (a dangling version there)."""
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            comps = json.loads((w / "extractions" / "02_components.json").read_text())
            t = comps["tables"][0]
            t["evidence"] = [{"quote": "Sample", "source_version": "dv:user_pdf"}]
            t["extraction_routes"] = ["pdf_layout", "pdf_text"]
            t["cells"].append(cell("table1", 3, 2, "5+1"))
            t["cells"].append(cell("table1", 4, 2, "4±1"))
            write(w / "extractions" / "02_components.json", comps)
            write(w / "parsed" / "document.json", {"versions": ["dv:user_pdf"], "blocks": []})
            write(w / "parsed" / "tables" / "table1.pdf_text.json", {"text": ["Female 12 99 Score 3.0"]})
            r = run("compare_tables.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            frag = json.loads((w / "checks" / "table_routes.json").read_text())
            self.assertEqual([f for f in frag["findings"] if f["check_id"] == "table_route_comparison"], [])
            versions = {e.get("source_version") for f in frag["findings"] for e in f.get("evidence", [])}
            self.assertNotIn("dv:jats", versions)
            self.assertTrue(any(f["check_id"] == "table_symbol_consistency" for f in frag["findings"]))
            rep = json.loads((w / "checks" / "table_routes_report.json").read_text())
            self.assertEqual(rep["tables"]["table1"]["grid_version"], "dv:user_pdf")

    def test_jats_grid_keeps_jats_route_when_pdf_is_parsed(self):
        """A paper with JATS and a PDF: the grid stays JATS and is still checked against the PDF text."""
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            comps = json.loads((w / "extractions" / "02_components.json").read_text())
            comps["tables"][0]["extraction_routes"] = ["jats", "pdf_text"]
            write(w / "extractions" / "02_components.json", comps)
            write(w / "parsed" / "document.json", {"versions": ["dv:jats", "dv:vor_pdf"], "blocks": []})
            write(w / "parsed" / "pdf_blocks.json", {"version": "dv:vor_pdf", "blocks": []})
            write(w / "parsed" / "tables" / "table1.pdf_text.json", {"text": ["Female 12 99 Score 3.0 1.49 1.54 1.52"]})
            r = run("compare_tables.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            rep = json.loads((w / "checks" / "table_routes_report.json").read_text())
            self.assertEqual(rep["tables"]["table1"]["grid_version"], "dv:jats")
            self.assertIn("jats", rep["tables"]["table1"]["routes"])
            frag = json.loads((w / "checks" / "table_routes.json").read_text())
            disc = [f for f in frag["findings"] if f["check_id"] == "table_route_comparison"]
            self.assertTrue(disc)
            versions = {e["source_version"] for f in disc for e in f["evidence"]}
            self.assertEqual(versions, {"dv:jats", "dv:vor_pdf"})


class VersionOfRecordTest(unittest.TestCase):
    def test_transcription_defect_is_not_an_arithmetic_finding(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            comp = {"formula": "difflib", "inputs_json": json.dumps({"op": "replace", "pdf_has_jats": False}),
                    "expected": "40.0", "observed": "41.0", "tolerance": "exact token"}
            write(w / "checks" / "table_routes.json", {"findings": [
                {"id": "tbl:table1:1", "finding_type": "transcription_discrepancy",
                 "concerns": ["table1", "table1/cell/1,2"], "computation": comp}]})
            r = run("run_checks.py", str(w)); self.assertEqual(r.returncode, 0, r.stderr)
            frag = json.loads((w / "checks" / "deterministic.json").read_text())
            bad = [f for f in frag["findings"] if f.get("check_id") == "percent_from_counts"
                   and "table1/cell/1,2" in f["concerns"] and f["finding_type"] != "check_passed"]
            self.assertEqual(bad, [])
            rep = json.loads((w / "checks" / "checks_report.json").read_text())
            self.assertEqual(rep["counts"]["percent_from_counts"].get("pass_as_printed_in_version_of_record"), 1)


class ReviewTest(unittest.TestCase):
    def test_overlay_drop_and_refusals(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            run("run_checks.py", str(w))
            frag = json.loads((w / "checks" / "deterministic.json").read_text())
            failed = next(f for f in frag["findings"] if f["finding_type"] != "check_passed")
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "set_status", "target": failed["id"], "finding_status": "refuted", "note": "input was the wrong row"},
                {"op": "correct", "target": "par:rate", "slot": "unit", "value": "hertz", "note": "unit spelled out in text"},
                {"op": "drop", "target": "fig1", "note": "duplicate"},
                {"op": "correct", "target": "nope", "slot": "unit", "value": "x", "note": "unknown target"},
                {"op": "drop", "target": "table1"},
                {"op": "set_severity", "target": failed["id"], "severity": "info", "note": "formatting only"},
                {"op": "note", "target": "par:rate", "note": "also stated in the caption"},
                {"op": "set_severity", "target": "par:rate", "severity": "info", "note": "not a finding"}]})
            r = run("apply_review.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            log = json.loads((w / "checks" / "review_log.json").read_text())
            self.assertEqual(log["counts"].get("correct:refused"), 1)
            self.assertEqual(log["counts"].get("drop:refused"), 1)  # no note
            from merge import load_kg_inputs
            kg = load_kg_inputs(w)
            ids = {r["id"] for k, v in kg.items() if isinstance(v, list) for r in v if isinstance(r, dict) and "id" in r}
            self.assertNotIn("fig1", ids)
            f = next(x for x in kg["findings"] if x["id"] == failed["id"])
            self.assertEqual(f["finding_status"], "refuted")
            self.assertIn("review", f["notes"])
            p = next(x for x in kg["parameters"] if x["id"] == "par:rate")
            self.assertEqual(p["unit"], "hertz")
            self.assertIn("also stated in the caption", p["notes"])
            self.assertEqual(f["severity"], "info")
            self.assertEqual(log["counts"].get("set_severity:refused"), 1)  # not a finding


class RubricTest(unittest.TestCase):
    def test_rule_scores_and_refused_override(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "_rubric.json", {"scores": {
                "D2_code_availability": {"score": 3, "rationale": "trust me"},
                "D4_method_parameter_completeness": {"score": 2, "based_on": ["par:rate"], "rationale": "one parameter stated"}}})
            r = run("score_rubric.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            rep = json.loads((w / "checks" / "rubric_report.json").read_text())
            rows = {t["dimension"]: t for t in rep["table"]}
            self.assertEqual(rows["D2_code_availability"]["source"], "rule")
            self.assertTrue(any("D2_code_availability" in p for p in rep["problems"]))
            self.assertEqual(rows["D4_method_parameter_completeness"]["source"], "review")
            self.assertEqual(rows["D4_method_parameter_completeness"]["final"], 2)
            self.assertTrue(rows["D5_materials_availability"]["not_applicable"])


class SupplementTest(unittest.TestCase):
    def test_docx_blocks_are_verifiable(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            docx = w / "source" / "supplements" / "s1.docx"
            docx.parent.mkdir(parents=True, exist_ok=True)
            ns = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
            xml = (f'<w:document xmlns:w="{ns}"><w:body>'
                   '<w:p><w:r><w:t>Supplementary Table S1 lists 18 excluded recordings.</w:t></w:r></w:p>'
                   '<w:tbl><w:tr><w:tc><w:p><w:r><w:t>Site</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>n</w:t></w:r></w:p></w:tc></w:tr>'
                   '<w:tr><w:tc><w:p><w:r><w:t>North</w:t></w:r></w:p></w:tc><w:tc><w:p><w:r><w:t>18</w:t></w:r></w:p></w:tc></w:tr></w:tbl>'
                   '</w:body></w:document>')
            with zipfile.ZipFile(docx, "w") as z:
                z.writestr("word/document.xml", xml)
            write(w / "extractions" / "01_sources.json", {"supplements": [
                {"id": "supp:1", "label": "S1", "retrieved": True, "local_path": "source/supplements/s1.docx", "generated_by": "run:acquire"},
                {"id": "supp:2", "label": "video", "retrieved": False, "generated_by": "run:acquire"}]})
            r = run("parse_supplements.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            doc = json.loads((w / "parsed" / "document.json").read_text())
            sb = [b for b in doc["blocks"] if b["version"] == "supp:1"]
            self.assertEqual(len(sb), 3)
            self.assertIn("North | 18", [b["text"] for b in sb])
            from verify_quotes import Corpus
            st, blk, *_ = Corpus(doc).find("lists 18 excluded recordings")
            self.assertEqual((st, blk["version"]), ("verified_exact", "supp:1"))


class FigureRegionTest(unittest.TestCase):
    def test_stacked_figures_keep_their_own_images(self):
        from extract_components import figure_region
        cap_a = {"page": 1, "kind": "caption", "text": "Fig. 1. first", "bbox": [50, 300, 550, 320]}
        cap_b = {"page": 1, "kind": "caption", "text": "Fig. 2. second", "bbox": [50, 650, 550, 670]}
        images = [[60, 60, 540, 290], [60, 340, 540, 640]]
        region, how = figure_region(cap_b, [cap_a, cap_b], images, 800, 600)
        self.assertEqual(how, "embedded_image")
        self.assertGreaterEqual(region[1], 330)  # starts below the first caption
        region_a, _ = figure_region(cap_a, [cap_a, cap_b], images, 800, 600)
        self.assertLessEqual(region_a[3], 300)


class VerifyInferredTest(unittest.TestCase):
    def test_inferred_needs_rationale_and_located_evidence(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            ev = {"quote": "Group A differed from group B"}
            hyp = lambda i, **k: {"id": i, "label": i, "statement_text": "A differs from B", "extraction_method": "inferred", **k}
            write(w / "extractions" / "50_argument.json", {"hypotheses": [
                hyp("H1", rationale="implied by the comparison", evidence=[ev]),
                hyp("H2", evidence=[ev]),
                hyp("H3", rationale="no support given")]})
            # the fixture has no document_versions record, so merge reports dv:jats as dangling;
            # only schema validity matters here
            r = run("merge.py", str(w)); self.assertIn('"schema_errors": 0', r.stdout, r.stdout + r.stderr)
            r = run("verify_quotes.py", str(w)); self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            kept = {h["id"] for h in json.loads((w / "extractions" / "verified.json").read_text()).get("hypotheses", [])}
            self.assertEqual(kept, {"H1"})


class BuildIdsTest(unittest.TestCase):
    def test_copied_evidence_ids_are_reminted(self):
        from build_graph import Builder
        b = Builder("PAPER1")
        ev = {"id": "R1/evidence/0", "quote": "q"}
        b._mint({"id": "R1", "statement_text": "x", "evidence": [dict(ev)]}, "Result", None, None, 0)
        b._mint({"id": "link:1", "evidence": [dict(ev)]}, "EvidenceLink", None, None, 0)
        self.assertEqual(b.problems, [])
        self.assertIn("link:1/evidence/0", b.ids)

    def test_nested_record_reusing_a_top_level_id_is_reminted(self):
        # a model gave each group count its group's id; the count listed before the group
        from build_graph import Builder
        b = Builder("PAPER1")
        kg = {"sample_sets": [{"id": "ss1", "group_counts": [{"id": "grp:a", "group": "grp:a", "n": 3}]},
                              {"id": "ss2", "group_counts": [{"id": "grp:a", "group": "grp:a", "n": 4}]}],
              "groups": [{"id": "grp:a", "label": "A"}]}
        b.build(kg)
        self.assertFalse([p for p in b.problems if "duplicate" in p], b.problems)
        self.assertIn("ss1/group_counts/0", b.ids)
        self.assertIn("ss2/group_counts/0", b.ids)
        from pkglib import mint_iri
        self.assertEqual(b.ids["grp:a"], mint_iri("group", "PAPER1", "grp:a"))
        self.assertEqual(kg["sample_sets"][0]["group_counts"][0]["group"], "grp:a")


class DomainLeakTest(unittest.TestCase):
    """The core (scripts, schema, prompts, SKILL.md) must stay domain-neutral; profiles are data."""
    WORDS = re.compile(r"\b(autism|autistic|ASD|toddlers?|facial|landmarks?|ADOS|M-CHAT)\b", re.I)

    def test_no_paper_specific_words(self):
        hits = []
        files = [*SCRIPTS.rglob("*.py"), *(SKILL / "prompts").glob("*.md"), SKILL / "schema" / "paper_kg.yaml",
                 *(SKILL / "schema" / "shapes").rglob("*.ttl"), SKILL / "SKILL.md"]
        for f in files:
            if not f.exists() or "__pycache__" in f.parts:
                continue
            for i, line in enumerate(f.read_text(errors="replace").splitlines(), 1):
                if self.WORDS.search(line):
                    hits.append(f"{f.relative_to(SKILL)}:{i}: {line.strip()[:100]}")
        self.assertEqual(hits, [], "\n".join(hits))




class ScrubTest(unittest.TestCase):
    """A review drop removes the record and the references to it; an inlined link to it goes too."""

    def test_inline_link_to_dropped_record_is_removed(self):
        from merge import scrub
        kg = {"claims": [{"id": "C1"}, {"id": "C2"}],
              "entities": [{"id": "ent:a", "record_links": [{"id": "rl:1", "linked_record": "C2", "link_basis": "evidence_overlap"},
                                                            {"id": "rl:2", "linked_record": "C1", "link_basis": "names"}],
                            "evidence": [{"quote": "q", "block_id": "b1"}]},
                           {"id": "ent:b", "record_links": [{"linked_record": "C2", "link_basis": "names"}]}],
              "sample_sets": [{"id": "ss1", "group_counts": [{"group": "g2", "n": 3}, {"group": "g1", "n": 4}]}],
              "groups": [{"id": "g1"}, {"id": "g2"}],
              "evidence_links": [{"id": "lk1", "link_subject": "r1", "link_object": "C2"}]}
        scrub(kg, {"C2", "g2"})
        self.assertEqual([c["id"] for c in kg["claims"]], ["C1"])
        self.assertEqual(kg["entities"][0]["record_links"], [{"id": "rl:2", "linked_record": "C1", "link_basis": "names"}])
        self.assertEqual(kg["entities"][0]["evidence"], [{"quote": "q", "block_id": "b1"}])
        self.assertNotIn("record_links", kg["entities"][1])
        self.assertEqual(kg["sample_sets"][0]["group_counts"], [{"group": "g1", "n": 4}])
        self.assertNotIn("evidence_links", kg)

    def test_evidence_and_multivalued_refs_survive(self):
        from merge import scrub
        kg = {"figures": [{"id": "fig3"}],
              "extraction_runs": [{"id": "run:x"}],
              "results": [{"id": "r1", "values": [
                  {"id": "r1/values/0", "statistic_kind": "mean", "value": 1.2,
                   "evidence": [{"id": "r1/values/0/evidence/0", "figure": "fig3", "page": 6}]},
                  {"id": "r1/values/1", "statistic_kind": "sd", "value": 0.3, "reported_in": "fig3"},
                  {"id": "r1/values/2", "statistic_kind": "n", "value": 9, "generated_by": "run:x"}]}],
              "findings": [{"id": "f1", "concerns": ["ss1/group_counts/0", "r1"]}],
              "sample_sets": [{"id": "ss1", "group_counts": [{"id": "ss1/group_counts/0", "group": "g2", "n": 3}]}],
              "publication": {"id": "pub", "funded_by": ["gr1", "gr2"]},
              "grants": [{"id": "gr1"}, {"id": "gr2"}]}
        scrub(kg, {"fig3", "run:x", "g2", "gr2"})
        vals = kg["results"][0]["values"]
        self.assertEqual([v["id"] for v in vals], ["r1/values/0", "r1/values/1", "r1/values/2"])
        self.assertEqual(vals[0]["evidence"], [{"id": "r1/values/0/evidence/0", "page": 6}])
        self.assertNotIn("group_counts", kg["sample_sets"][0])
        self.assertEqual(kg["findings"][0]["concerns"], ["r1"])  # the removed group count's id is scrubbed too
        self.assertEqual(kg["publication"]["funded_by"], ["gr1"])


if __name__ == "__main__":
    unittest.main()
