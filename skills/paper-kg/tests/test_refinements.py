"""Tests for the refinements found by repeated runs of one paper: advisory audit stages, failed-pass state and
recovery, sentence coverage and the gap pass, apparatus part_of, deterministic parameter values, number matching,
sided statcheck, t from summary statistics, clean request rejection, additive fragment merge, label checks,
statement de-duplication, and the run comparison.

Synthetic inputs only: no network, no model server, no real paper.
Run: python -m unittest tests.test_refinements   (from the skill directory)
"""
from __future__ import annotations

import argparse
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_pipeline_scripts import make_work, write  # noqa: E402

MARKER = "Zyqvorth"

try:
    import scipy  # noqa: F401
    HAVE_SCIPY = True
except ImportError:  # pragma: no cover
    HAVE_SCIPY = False


def run(script: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    e = {k: v for k, v in os.environ.items() if k != "PAPERKG_CONFIDENTIAL"}
    e.update(env or {})
    return subprocess.run([sys.executable, str(SCRIPTS / script), *args], capture_output=True, text=True, cwd=SKILL,
                          env=e)


# --------------------------------------------------------------------------- numbers
class NumberRulesTest(unittest.TestCase):
    def test_proportion_matches_printed_percentage_regression(self):
        from verify_quotes import num_matches
        self.assertTrue(num_matches(0.45, ["45% responded"]))
        self.assertTrue(num_matches(45, ["45% responded"]))
        self.assertFalse(num_matches(0.45, ["45 responded"]))
        self.assertFalse(num_matches(4, ["a value of 0.04 was seen"]))

    def test_comma_is_thousands_only_before_three_digits(self):
        from pkglib import numbers_in
        from verify_quotes import num_matches
        self.assertTrue(num_matches(57, ["F(2,57) = 4.1"]))
        self.assertTrue(num_matches(2, ["F(2,57) = 4.1"]))
        self.assertFalse(num_matches(257, ["F(2,57) = 4.1"]))
        self.assertTrue(num_matches(90.3, ["CI [80.1,90.3]"]))
        self.assertFalse(num_matches(123, ["groups 1,2,3 were pooled"]))
        self.assertTrue(num_matches(1234, ["n = 1,234 people"]))
        self.assertEqual(numbers_in("groups 1,2,3"), ["1", "2", "3"])
        self.assertEqual(numbers_in("F(2,57)"), ["2", "57"])

    def test_no_decimal_comma_reading_review_blocker(self):
        """Review blocker: df pairs, intervals and lists must never verify a decimal value."""
        from pkglib import numbers_in
        from run_checks import located
        from verify_quotes import num_matches
        for v, t in ((2.57, "F(2,57) = 4.1"), (1.32, "F(1,32) = 4.5, p = .04"),
                     (80.9, "accuracy ranged [80,90] percent"), (1.5, "conditions 1,5 were excluded"),
                     (1.5, "a ratio of 1,5"), (1.2, "groups 1,2,3")):
            self.assertFalse(num_matches(v, [t]), t)
            self.assertFalse(located(v, [t]), t)
        self.assertEqual(numbers_in("a ratio of 1,5"), ["1", "5"])

    def test_df_pair_after_bracket_is_not_thousands(self):
        from pkglib import numbers_in
        from verify_quotes import num_matches
        self.assertEqual(numbers_in("F(1,234) = 5.2"), ["1", "234", "5.2"])
        self.assertFalse(num_matches(1234, ["F(1,234) = 5.2"]))
        self.assertTrue(num_matches(234, ["F(1,234) = 5.2"]))
        self.assertTrue(num_matches(1234, ["n = 1,234 people"]))

    def test_number_words_only_as_whole_phrases(self):
        from verify_quotes import num_matches
        self.assertFalse(num_matches(1, ["a one-sided test was used"]))
        self.assertFalse(num_matches(2, ["two thousand participants"]))
        self.assertFalse(num_matches(25, ["twenty-five hundred trials"]))
        self.assertFalse(num_matches(1, ["one of the mice was excluded"]))
        self.assertFalse(num_matches(2, ["a two-way ANOVA"]))
        self.assertTrue(num_matches(1, ["one mouse was excluded"]))

    def test_scientific_middle_dot_thin_space_words(self):
        from verify_quotes import num_matches
        self.assertTrue(num_matches(1.2e-5, ["p = 1.2 × 10−5"]))
        self.assertTrue(num_matches(1.2e-5, ["p = 1.2x10^-5"]))
        self.assertTrue(num_matches(1.2e-5, ["p = 1.2 × 10⁻⁵"]))
        self.assertTrue(num_matches(1e-5, ["p < 10⁻⁵"]))
        self.assertTrue(num_matches(2.5, ["a mean of 2·5 days"]))
        self.assertTrue(num_matches(1234, ["1 234 trials"]))
        self.assertTrue(num_matches(17, ["seventeen rats were trained"]))
        self.assertTrue(num_matches(25, ["twenty-five participants"]))
        self.assertTrue(num_matches(205, ["two hundred and five cells"]))
        self.assertFalse(num_matches(1.2, ["p = 1.2 × 10−5"]))

    def test_number_words_verify_a_record(self):
        """host1 #1: a numeral in `value` with the number in words in the quote is kept."""
        from verify_quotes import num_matches
        self.assertTrue(num_matches(7, ["Seven animals were excluded"]))

    def test_located_uses_printed_precision_and_words(self):
        from run_checks import located
        self.assertTrue(located(1.2e-5, ["p = 1.2 × 10−5"]))
        self.assertFalse(located(4e-5, ["p = 1.2 × 10−5"]))  # the old split('.') rule accepted this
        self.assertFalse(located(1.32, ["F(1,32) = 4.5"]))  # exact at the printed precision, no rounding window
        self.assertTrue(located(0.45, ["45% responded"]))
        self.assertTrue(located(7, ["seven of the 40 tests were significant"]))


# --------------------------------------------------------------------------- statistics
class TFromSummaryTest(unittest.TestCase):
    def test_welch_and_pooled(self):
        from checks import stats_core as sc
        ok = sc.t_from_summary("10.0", "1.0", 8, "7.0", "1.0", 8, "2.12").to_dict()
        self.assertTrue(ok["passed"])
        bad = sc.t_from_summary("10.0", "1.0", 8, "7.0", "1.0", 8, "3.50").to_dict()
        self.assertFalse(bad["passed"])
        self.assertIn("welch", bad["expected"])

    def test_df_selects_variant_and_sd_kind(self):
        from checks import stats_core as sc
        r = sc.t_from_summary("10.0", "1.0", 8, "7.0", "1.0", 8, "2.12", df_text="14").to_dict()
        self.assertIn("pooled", r["note"])
        r = sc.t_from_summary("10.0", "2.83", 8, "7.0", "2.83", 8, "2.12", spread_kind="sd").to_dict()
        self.assertTrue(r["passed"])
        self.assertIsNone(sc.t_from_summary(1, 1, 1, 2, 1, 5, "1.0").passed)
        self.assertIsNone(sc.t_from_summary(1, 1, 5, 2, 1, 5, "1.0", spread_kind="iqr").passed)


@unittest.skipUnless(HAVE_SCIPY, "scipy not installed")
class SidednessTest(unittest.TestCase):
    def blocks(self, *texts, section="Results"):
        return [{"block_id": f"jats:b{i}", "text": t, "section_path": sec, "section_role": sec.lower()}
                for i, (sec, t) in enumerate((x if isinstance(x, tuple) else (section, x)) for x in texts)]

    def run_auto(self, blocks):
        import run_checks
        em = run_checks.Emitter(emit_passes=True)
        run_checks.auto_text_checks(blocks, {}, em)
        return [f for f in em.findings if f["check_id"] == "statcheck"]

    def test_a_capital_P_is_read_for_every_test(self):
        # r(48) = 0.02 has p = .89, so a printed .001 is wrong whichever letter case the journal prints
        for stat in ("t(28) = 0.20", "F(2, 57) = 0.10", "χ2(3) = 0.50", "r(48) = 0.02", "z = 0.20"):
            for p in ("p", "P"):
                f = self.run_auto(self.blocks(f"The groups were compared, {stat}, {p} = .001."))
                self.assertEqual(len(f), 1, f"{stat}, {p}")
                self.assertNotEqual(f[0]["finding_type"], "check_passed", f"{stat}, {p}")
        f = self.run_auto(self.blocks("The groups differed, F(2, 57) = 9.40, P < .001."))
        self.assertEqual(f[0]["finding_type"], "check_passed")

    # t(20) = 1.80: two-sided p = .087, one-sided p = .043
    def test_one_tailed_in_the_tests_own_sentence(self):
        f = self.run_auto(self.blocks("A one-tailed test showed group A was higher, t(20) = 1.80, p = .043."))
        self.assertEqual(f[0]["finding_type"], "check_passed")
        self.assertIn("one-sided p, as stated in the test's sentence", f[0]["notes"])

    def test_methods_declaration_makes_it_not_checkable_not_passed(self):
        f = self.run_auto(self.blocks(("Methods", "All tests were one-tailed."),
                                      ("Results", "Group A was higher, t(20) = 1.80, p = .043.")))
        self.assertEqual(f[0]["finding_status"], "not_checkable")

    def test_unrelated_one_tailed_sentence_does_not_mask_an_error(self):
        """Regression: one 'one-tailed' sentence elsewhere (introduction, another test) changed every test."""
        f = self.run_auto(self.blocks(("Introduction", "Earlier studies used one-tailed tests (Smith, 2019)."),
                                      ("Results", "Groups differed. A one-tailed contrast was not run. "
                                                  "Group A was higher, t(20) = 1.80, p = .043.")))
        self.assertEqual(f[0]["finding_status"], "confirmed")
        self.assertNotEqual(f[0]["finding_type"], "check_passed")

    def test_undeclared_stays_two_sided(self):
        f = self.run_auto(self.blocks("Group A was higher, t(20) = 1.80, p = .043."))
        self.assertEqual(f[0]["finding_status"], "confirmed")
        self.assertNotEqual(f[0]["finding_type"], "check_passed")

    def test_mixed_declarations_make_it_not_checkable(self):
        f = self.run_auto(self.blocks(("Methods", "Planned contrasts were one-tailed; all other tests were two-tailed."),
                                      ("Results", "Group A was higher, t(20) = 1.80, p = .043.")))
        self.assertEqual(f[0]["finding_status"], "not_checkable")


@unittest.skipUnless(HAVE_SCIPY, "scipy not installed")
class RequestValidationTest(unittest.TestCase):
    def test_missing_argument_rejected_cleanly(self):
        """A statcheck request without df2 is rejected with the signature, never a raw TypeError."""
        import run_checks
        kg = run_checks.KGIndex({"results": [{"id": "R1", "statement_text": "t(14) = 2.1, p = .05",
                                              "evidence": [{"quote": "t(14) = 2.1, p = .05",
                                                            "verification": "verified_exact"}]}]}, {})
        em = run_checks.Emitter(True)
        rej = run_checks.run_requests([{"id": "cr1", "check": "statcheck", "concerns": ["R1"],
                                        "args": {"test": "t", "stat": 2.1, "df1": 14, "reported_p_text": "p = .05"}}],
                                      kg, em)
        self.assertEqual(len(rej), 1)
        self.assertIn("missing required argument", rej[0]["reason"])
        self.assertIn("df2", rej[0]["reason"])
        self.assertNotIn("TypeError", rej[0]["reason"])
        rej = run_checks.run_requests([{"id": "cr2", "check": "statcheck", "concerns": ["R1"],
                                        "args": {"test": "t", "stat": 2.1, "df1": 14, "df2": None,
                                                 "reported_p_text": "p = .05"}}], kg, em)
        self.assertEqual(rej, [])

    def test_bad_argument_type_rejected(self):
        import run_checks
        kg = run_checks.KGIndex({"results": [{"id": "R1", "statement_text": "40 tests",
                                              "evidence": [{"quote": "40 tests", "verification": "verified_exact"}]}]}, {})
        rej = run_checks.run_requests([{"id": "cr1", "check": "multiplicity_count", "concerns": ["R1"],
                                        "args": {"n_tests": "forty"}}], kg, run_checks.Emitter(True))
        self.assertIn("arguments do not fit", rej[0]["reason"])


class SameQuantityTest(unittest.TestCase):
    def kg(self, a: dict, b: dict):
        import run_checks
        a = {"id": "sv:a", "statistic_kind": "mean", "same_quantity_as": ["sv:b"], **a}
        b = {"id": "sv:b", "statistic_kind": "mean", **b}
        return run_checks.KGIndex({"results": [{"id": "R1", "values": [a, b]}]}, {})

    def check(self, a, b):
        import run_checks
        em = run_checks.Emitter(True)
        run_checks.auto_record_checks(self.kg(a, b), em)
        return [f for f in em.findings if f["check_id"] == "same_quantity_equal"], em

    def test_digitized_band_overlaps_printed_value(self):
        f, _ = self.check({"reading_tier": "digitized_value", "value": 0.6, "value_low": 0.55, "value_high": 0.68,
                           "raw_text": "0.5"}, {"raw_text": "0.62", "value": 0.62})
        self.assertEqual(f[0]["finding_type"], "check_passed")

    def test_digitized_without_band_not_compared_and_tick_label_ignored(self):
        f, em = self.check({"reading_tier": "digitized_value", "value": 0.6, "raw_text": "0.5"},
                           {"raw_text": "0.62", "value": 0.62})
        self.assertEqual(f, [])
        self.assertEqual(em.counts["same_quantity_equal"]["no_comparable_value"], 1)

    def test_digitized_quote_does_not_locate_numbers(self):
        import run_checks
        kg = run_checks.KGIndex({"results": [{"id": "R1", "values": [
            {"id": "sv:d", "statistic_kind": "mean", "reading_tier": "digitized_value", "value": 0.6,
             "raw_text": "0.5", "evidence": [{"quote": "0.5", "figure": "fig1", "verification": "visual_region"}]}]}]}, {})
        self.assertFalse(run_checks.located(0.5, kg.texts_for("sv:d")))


# --------------------------------------------------------------------------- coverage
def coverage_work(root: Path) -> Path:
    w = root / "COV1"
    m1 = "Rats were trained in an operant booth. The speaker was mounted to the back wall of the booth."
    m2 = "Training lasted approximately 4 months. Animals were monitored daily for weight loss."
    r1 = "Group A responded faster than group B in every session."
    blocks = [
        {"block_id": "jats:b1", "version": "dv:jats", "kind": "paragraph", "section_path": "Methods",
         "section_role": "methods", "text": m1},
        {"block_id": "jats:b2", "version": "dv:jats", "kind": "paragraph", "section_path": "Methods > Training",
         "section_role": "methods", "text": m2},
        {"block_id": "jats:b3", "version": "dv:jats", "kind": "paragraph", "section_path": "Results",
         "section_role": "results", "text": r1},
        {"block_id": "jats:b4", "version": "dv:jats", "kind": "reference", "section_path": "References",
         "section_role": "references", "text": "A reference that is never counted at all."},
    ]
    for b in blocks:
        b["text_norm"] = b["text"].lower()
    write(w / "parsed" / "document.json", {"blocks": blocks})
    kg = {"paper_id": "COV1",
          "materials": [{"id": "mat:booth", "label": "booth", "extraction_method": "text_stated",
                         "evidence": [{"quote": "Rats were trained in an operant booth.", "block_id": "jats:b1",
                                       "char_start": 0, "char_end": 38, "verification": "verified_exact"}]}],
          "results": [{"id": "R1", "label": "faster", "extraction_method": "text_stated",
                       "evidence": [{"quote": "group a responded faster than group b", "block_id": "jats:b3",
                                     "verification": "verified_normalized"}]}]}
    write(w / "extractions" / "verified.json", kg)
    write(w / "state.json", {"stages": {}})
    return w


class CoverageTest(unittest.TestCase):
    def test_counts_and_uncited_methods(self):
        with tempfile.TemporaryDirectory() as d:
            w = coverage_work(Path(d))
            r = run("coverage.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            rep = json.loads((w / "checks" / "coverage_report.json").read_text())
            self.assertEqual(rep["methods"]["sentences"], 4)
            self.assertEqual(rep["methods"]["cited"], 1)
            self.assertEqual(rep["sections"]["Results"]["cited"], 1)  # normalized quote, no offsets
            self.assertNotIn("References", rep["sections"])
            unc = json.loads((w / "checks" / "_uncited_methods.json").read_text())["sentences"]
            self.assertEqual(len(unc), 3)
            self.assertEqual({u["block_id"] for u in unc}, {"jats:b1", "jats:b2"})
            u = unc[0]
            self.assertEqual(u["text"], json.loads((w / "parsed" / "document.json").read_text())["blocks"][0]["text"]
                             [u["char_start"]:u["char_end"]])
            st = json.loads((w / "state.json").read_text())["stages"]["coverage"]
            self.assertEqual(st["methods_cited"], "1/4")
            self.assertNotIn("speaker", r.stdout)  # counts only on the console

    def test_status_hints_gap_pass(self):
        import status
        with tempfile.TemporaryDirectory() as d:
            w = coverage_work(Path(d))
            run("coverage.py", str(w))
            from pkglib import load_state
            self.assertTrue(any("gap" in h for h in status.hints(w, load_state(w))))


class CoverageRulesTest(unittest.TestCase):
    def test_splitter_keeps_parentheses_semicolons_and_abbreviations(self):
        import coverage
        t = "Mice (n = 12; Jackson Lab., Bar Harbor, ME) were used. Signals, e.g. Fig. 2A, were kept; Data were filtered."
        self.assertEqual(len(list(coverage.sentences(t))), 2)

    def test_short_quote_does_not_cite_a_long_sentence(self):
        import coverage
        text = "Mice were housed in groups of four with food and water available at all times, n = 12."
        doc = {"blocks": [{"block_id": "jats:b1", "version": "dv:jats", "kind": "paragraph", "section_path": "Methods",
                           "section_role": "methods", "text": text}]}
        i = text.index("n = 12")
        short = {"materials": [{"evidence": [{"block_id": "jats:b1", "char_start": i, "char_end": i + 6}]}]}
        rep, unc = coverage.coverage(doc, short)
        self.assertEqual(rep["methods"]["cited"], 0)
        self.assertEqual(len(unc), 1)
        norm = {"materials": [{"evidence": [{"block_id": "jats:b1", "quote": "n = 12",
                                              "verification": "verified_normalized"}]}]}
        self.assertEqual(coverage.coverage(doc, norm)[0]["methods"]["cited"], 0)
        whole = {"materials": [{"evidence": [{"block_id": "jats:b1", "char_start": 0, "char_end": 52}]}]}
        rep, _ = coverage.coverage(doc, whole)  # an 8-word quote inside the sentence cites it
        self.assertEqual(rep["methods"]["cited"], 1)
        self.assertIn("chars_pct", rep["methods"])
        self.assertIn("8 words", rep["rule"])

    def test_merged_fallback_is_announced(self):
        with tempfile.TemporaryDirectory() as d:
            w = coverage_work(Path(d))
            (w / "extractions" / "verified.json").rename(w / "extractions" / "merged.json")
            r = run("coverage.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("merged.json instead", r.stderr)
            self.assertEqual(json.loads((w / "checks" / "coverage_report.json").read_text())["source"],
                             "extractions/merged.json")


# --------------------------------------------------------------------------- audit: advisory stages
class AdvisoryAuditTest(unittest.TestCase):
    def test_validation_failure_does_not_suppress_report(self):
        import run as runmod
        calls = []

        def fake(name, w, extra=None):
            calls.append(name)
            if name == "validate":
                from pkglib import mark_stage
                mark_stage(w, "validate", "failed", conforms=False, violations=2)
                return 1
            return 0
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            (w / "extractions").mkdir(parents=True)
            write(w / "state.json", {"stages": {}})
            with mock.patch.object(runmod, "run_stage", side_effect=fake), \
                    mock.patch.object(sys, "argv", ["run.py", "audit", str(w)]), redirect_stdout(io.StringIO()):
                rc = runmod.main()
            self.assertEqual(rc, runmod.NONCONFORMING)
            self.assertEqual(calls[-2:], ["cqs", "report"])
            st = json.loads((w / "state.json").read_text())["stages"]["validate"]
            self.assertEqual(st["status"], "failed")

    def test_crashed_validate_clears_stale_state_review_medium(self):
        """Review medium: a crash must not leave the previous run's 'done, conforms' in state or on disk."""
        import run as runmod

        def fake(name, w, extra=None):
            return 1 if name == "validate" else 0  # crashes without recording anything
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "state.json", {"stages": {"validate": {"status": "done", "conforms": True,
                                                             "at": "2000-01-01T00:00:00Z"}}})
            write(w / "graph" / "PAPER1.validation.json", {"conforms": True, "violations": 0})
            with mock.patch.object(runmod, "run_stage", side_effect=fake), \
                    mock.patch.object(sys, "argv", ["run.py", "audit", str(w)]), redirect_stdout(io.StringIO()):
                rc = runmod.main()
            self.assertEqual(rc, runmod.ADVISORY_FAILED)  # not 3: conformance is unknown, not false
            st = json.loads((w / "state.json").read_text())["stages"]["validate"]
            self.assertEqual(st["status"], "failed")
            self.assertTrue(st["crashed"])
            self.assertFalse(list((w / "graph").glob("*.validation.json")))
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            md = (w / "report" / "report.md").read_text()
            self.assertIn("validation did not run", md)
            self.assertNotIn("conforms=True", md)

    def test_other_advisory_failure_exits_4(self):
        import run as runmod

        def fake(name, w, extra=None):
            return 1 if name == "cqs" else 0
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            (w / "extractions").mkdir(parents=True)
            write(w / "state.json", {"stages": {}})
            with mock.patch.object(runmod, "run_stage", side_effect=fake), \
                    mock.patch.object(sys, "argv", ["run.py", "audit", str(w)]), redirect_stdout(io.StringIO()):
                self.assertEqual(runmod.main(), runmod.ADVISORY_FAILED)

    def test_blocking_stage_still_stops(self):
        import run as runmod
        calls = []

        def fake(name, w, extra=None):
            calls.append(name)
            return 1 if name == "build" else 0
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            w.mkdir()
            with mock.patch.object(runmod, "run_stage", side_effect=fake), \
                    mock.patch.object(sys, "argv", ["run.py", "audit", str(w)]), redirect_stdout(io.StringIO()):
                rc = runmod.main()
            self.assertEqual(rc, 1)
            self.assertNotIn("report", calls)

    def test_report_shows_nonconformance_coverage_and_failed_pass(self):
        from pkglib import mark_pass
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "graph" / "PAPER1.validation.json", {
                "conforms": False, "violations": 4, "graph_errors": [],
                "violations_by_rule": {"I3": 4},
                "results": [{"severity": "Violation", "message": "I3: a figure_read record needs evidence that "
                                                                  "points at a figure (pkg:inFigure)."}]})
            write(w / "checks" / "coverage_report.json", {
                "total": {"sentences": 10, "cited": 6, "pct": 60.0},
                "methods": {"sentences": 4, "cited": 3, "pct": 75.0, "uncited": 1},
                "sections": {"Methods": {"sentences": 4, "cited": 3, "pct": 75.0, "methods": True}}})
            mark_pass(w, "D", "failed", reason="LLMError", recover="python scripts/local_llm.py flow W --passes D")
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            md = (w / "report" / "report.md").read_text()
            self.assertIn("**Graph does not conform**", md)
            self.assertIn("### Graph does not conform", md)
            self.assertIn("| I3 | 4 |", md)
            self.assertIn("Methods coverage: 3 of 4", md)
            self.assertIn("**Extraction incomplete**: pass(es) D failed", md)
            self.assertIn("--passes D", md)
            self.assertFalse(json.loads((w / "state.json").read_text())["stages"]["report"]["graph_conforms"])

    def test_rule_key_never_holds_values(self):
        from pkglib import shacl_rule_of
        self.assertEqual(shacl_rule_of({"message": "I11: rdfs:label is a short name"}), "I11")
        self.assertEqual(shacl_rule_of({"message": f"Value {MARKER} not allowed", "component": "ClosedConstraintComponent",
                                        "path": "https://brainkb.org/paper-kg/label"}),
                         "ClosedConstraintComponent on label")


class StatusTest(unittest.TestCase):
    def work(self, d):
        w = make_work(Path(d))
        write(w / "state.json", {"stages": {"components": {"status": "done"}}})
        write(w / "extractions" / "profile.json", {"status": "confirmed"})
        return w

    def test_blocked_pass_named_as_next_step(self):
        import status
        from pkglib import load_state
        with tempfile.TemporaryDirectory() as d:
            w = self.work(d)
            r = run("status.py", str(w), "--pass", "B", "blocked", "--reason", "content filter")
            self.assertEqual(r.returncode, 0, r.stderr)
            nxt = status.next_step(w, load_state(w))
            self.assertIn("pass(es) B blocked", nxt)
            self.assertIn("--passes B", nxt)
            run("status.py", str(w), "--pass", "B", "done")
            self.assertNotIn("blocked", status.next_step(w, load_state(w)))
            self.assertEqual(load_state(w)["stages"]["flow"]["status"], "done")

    def test_nonconforming_graph_named(self):
        import status
        with tempfile.TemporaryDirectory() as d:
            w = self.work(d)
            for stem in status.FLOW:
                write(w / "extractions" / f"{stem}.json", {})
            write(w / "extractions" / "verified.json", {})
            write(w / "checks" / "checklists.json", {})
            write(w / "report" / "report.md", "x")
            st = {"stages": {"components": {"status": "done"}, "report": {"status": "done"},
                             "validate": {"status": "failed", "violations": 4, "by_rule": {"I3": 4}}}}
            self.assertIn("does not conform (4 SHACL violation(s): I3 x4)", status.next_step(w, st))


# --------------------------------------------------------------------------- local driver
import local_llm as L  # noqa: E402
from test_local_llm import FakeBackend, workdir  # noqa: E402

EV = [{"quote": "all 40 pots were analyzed", "page": 2}]


def largs(**kw):
    base = dict(max_tokens=1000, attempts=1, repair=0, think=False, figures=0, chat="m", concurrency=1,
                passes="C", replan=False, split_retry=2, backend=None, orcd_llm=None, base_url=None)
    base.update(kw)
    return argparse.Namespace(**base)


def two_section_doc(w: Path):
    blocks = [{"block_id": "jats:b1", "version": "dv:jats", "kind": "paragraph", "section_path": "Methods",
               "section_role": "methods", "text": "all 40 pots were analyzed " * 20},
              {"block_id": "jats:b2", "version": "dv:jats", "kind": "paragraph", "section_path": "Results",
               "section_role": "results", "text": "the 40 pots grew " * 20}]
    write(w / "parsed" / "document.json", {"blocks": blocks})
    write(w / "extractions" / "_idplan.json", {"analyses": {"an:a": "x"}, "owners": L.OWNERS})


AN = {"id": "an:a", "label": "a", "extraction_method": "text_stated", "evidence": EV}


class FailedPassTest(unittest.TestCase):
    def test_failed_pass_recorded_with_recovery(self):
        w = workdir()
        two_section_doc(w)
        be = FakeBackend([L.LLMError("cut off")] * 4)  # whole pass, then both split parts... all fail
        with mock.patch.object(L, "make_backend", return_value=be), mock.patch.object(L, "cross_check", return_value={}):
            rc = L.cmd_flow(largs(work=w))
        self.assertEqual(rc, 1)
        st = json.loads((w / "state.json").read_text())["stages"]["flow"]
        self.assertEqual(st["passes"]["C"]["status"], "failed")
        self.assertIn("--passes C", st["passes"]["C"]["recover"])
        self.assertEqual(st["incomplete_passes"], ["C"])

    def test_combine_parts_keeps_later_slots_review_medium(self):
        """Review medium: a planned id re-declared in part 2 keeps part 2's extra slots; disagreements are reported."""
        p1 = {"process_steps": [{"id": "step:1", "label": "train", "evidence": [{"quote": "a"}]}],
              "variables": [{"id": "var:1", "label": "speed", "evidence": [{"quote": "b"}]}]}
        p2 = {"process_steps": [{"id": "step:1", "label": "train", "has_parameter": ["par:1"],
                                 "description": "daily sessions", "evidence": [{"quote": "c"}]}],
              "variables": [{"id": "var:1", "label": "latency", "evidence": [{"quote": "d"}]}]}
        conflicts = []
        out = L.combine_parts([p1, p2], {"step:1", "var:1"}, conflicts)
        step = out["process_steps"][0]
        self.assertEqual(step["has_parameter"], ["par:1"])
        self.assertEqual(step["description"], "daily sessions")
        self.assertEqual(len(step["evidence"]), 2)
        self.assertEqual(out["variables"][0]["label"], "speed")
        self.assertEqual(len(out["variables"][0]["evidence"]), 2)
        self.assertEqual(len(conflicts), 1)
        self.assertIn("var:1", conflicts[0])
        self.assertIn("label", conflicts[0])

    def test_split_retry_combines_parts(self):
        w = workdir()
        two_section_doc(w)
        part1 = {"analyses": [AN, {"id": "an:x1", "label": "x", "extraction_method": "text_stated", "evidence": EV}]}
        part2 = {"analyses": [dict(AN, evidence=[{"quote": "the 40 pots grew", "page": 3}]),
                              {"id": "an:x1", "label": "y", "extraction_method": "text_stated", "evidence": EV}]}
        be = FakeBackend([L.LLMError("cut off"), part1, part2])
        with mock.patch.object(L, "make_backend", return_value=be), mock.patch.object(L, "cross_check", return_value={}):
            L.cmd_flow(largs(work=w))
        frag = json.loads((w / "extractions" / "30_analyses.json").read_text())
        ids = [r["id"] for r in frag["analyses"]]
        self.assertEqual(sorted(ids), ["an:a", "an:x1", "an:x1-p2"])  # planned id merged, a clash renamed
        a = next(r for r in frag["analyses"] if r["id"] == "an:a")
        self.assertEqual(len(a["evidence"]), 2)
        self.assertIn("Part 1 of 2", be.calls[1]["prompt"])
        st = json.loads((w / "state.json").read_text())["stages"]["flow"]["passes"]["C"]
        self.assertEqual((st["status"], st["split"]), ("done", 2))


class ParameterValueTest(unittest.TestCase):
    def test_parse_only_single_numbers(self):
        self.assertEqual(L.parse_value_text("approximately 4 months"), (4.0, "months"))
        self.assertEqual(L.parse_value_text("60 dB"), (60.0, "dB"))
        self.assertEqual(L.parse_value_text("0.5 s"), (0.5, "s"))
        self.assertEqual(L.parse_value_text("10%"), (10.0, "%"))
        self.assertEqual(L.parse_value_text("12"), (12.0, None))
        for t in ("10-20 ms", "3 or 4 days", "between 2 and 5 s", "two weeks", "5 trials per session", None, ""):
            self.assertIsNone(L.parse_value_text(t), t)
        self.assertEqual(L.parse_value_text("10 mg/kg"), (10.0, "mg/kg"))
        self.assertEqual(L.parse_value_text("37 °C"), (37.0, "°C"))
        # review low: prose after the unit is not a unit
        for t in ("0.1 Hz high-pass filter", "2 weeks old mice", "10 mg/kg i.p."):
            self.assertIsNone(L.parse_value_text(t), t)

    def test_fill_keeps_value_text_and_needs_the_number_in_the_quote(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "20_methods.json"
            write(p, {"parameters": [
                {"id": "par:a", "value_text": "approximately 4 months",
                 "evidence": [{"quote": "training lasted approximately 4 months"}]},
                {"id": "par:b", "value_text": "60 dB", "evidence": [{"quote": "a loud tone"}]},
                {"id": "par:c", "value_text": "5 s", "unit": "seconds", "evidence": [{"quote": "a 5 s window"}]}]})
            with redirect_stdout(io.StringIO()):
                self.assertEqual(L.fill_parameter_numbers(p), 2)
            ps = {x["id"]: x for x in json.loads(p.read_text())["parameters"]}
            self.assertEqual((ps["par:a"]["numeric_value"], ps["par:a"]["unit"]), (4, "months"))
            self.assertEqual(ps["par:a"]["value_text"], "approximately 4 months")
            self.assertNotIn("numeric_value", ps["par:b"])
            self.assertEqual(ps["par:c"]["unit"], "seconds")


class GapPassTest(unittest.TestCase):
    def test_only_uncited_sentences_are_sent(self):
        with tempfile.TemporaryDirectory() as d:
            w = coverage_work(Path(d))
            (w / "llm").mkdir()
            write(w / "extractions" / "01_sources.json", {"document_versions": [{"id": "dv:jats"}]})
            run("coverage.py", str(w))
            reply = {"materials": [{"id": "mat:g1", "label": "speaker", "material_type": "instrument_device",
                                    "part_of": ["mat:booth"], "extraction_method": "text_stated",
                                    "description": "mounted to the back wall of the booth",
                                    "evidence": [{"quote": "The speaker was mounted to the back wall of the booth.",
                                                  "block_id": "jats:b1"}]}]}
            be = FakeBackend([reply])
            with mock.patch.object(L, "make_backend", return_value=be), redirect_stdout(io.StringIO()):
                L.cmd_gap(largs(work=w, chunk=25))
            prompt = be.calls[0]["prompt"]
            self.assertIn("The speaker was mounted", prompt)
            self.assertNotIn("Rats were trained in an operant booth.\"", prompt.split("Uncited Methods sentences")[1])
            frag = json.loads((w / "extractions" / "25_gap.json").read_text())
            self.assertEqual(frag["materials"][0]["part_of"], ["mat:booth"])


# --------------------------------------------------------------------------- merge, review, labels
class AdditiveMergeTest(unittest.TestCase):
    fig = {"id": "fig1", "label": "Fig. 1", "figure_label": "Fig. 1", "extraction_method": "caption_stated",
           "evidence": [{"quote": "Design"}]}

    def test_panels_added_without_conflict(self):
        import merge
        upd = {"id": "fig1", "label": "Fig. 1", "panels": [{"label": "A", "plot_type": "bar"}]}
        kg, problems = merge.merge_fragments([("a.json", {"figures": [copy.deepcopy(self.fig)]}),
                                              ("45_figures.json", {"figures": [upd]})], "P")
        self.assertEqual(problems, [])
        f = kg["figures"][0]
        self.assertEqual(f["panels"][0]["label"], "A")
        self.assertEqual(f["evidence"][0]["quote"], "Design")

    def test_changed_value_is_still_a_conflict(self):
        import merge
        upd = dict(self.fig, figure_label="Fig. 2")
        kg, problems = merge.merge_fragments([("a.json", {"figures": [copy.deepcopy(self.fig)]}),
                                              ("b.json", {"figures": [upd]})], "P")
        self.assertTrue(any("duplicate id 'fig1'" in p for p in problems))

    def test_step_gains_parameter_and_evidence(self):
        import merge
        step = {"id": "step:t", "label": "training", "extraction_method": "text_stated",
                "evidence": [{"quote": "Rats were trained."}], "has_parameters": ["par:a"]}
        upd = {"id": "step:t", "label": "training", "extraction_method": "text_stated",
               "evidence": [{"quote": "Training lasted approximately 4 months."}], "has_parameters": ["par:g1"]}
        kg, problems = merge.merge_fragments([("20.json", {"process_steps": [step]}),
                                              ("25_gap.json", {"process_steps": [upd]})], "P")
        self.assertEqual(problems, [])
        s = kg["process_steps"][0]
        self.assertEqual(s["has_parameters"], ["par:a", "par:g1"])
        self.assertEqual([e["id"] for e in s["evidence"]], ["step:t/evidence/0", "step:t/evidence/1"])


class LabelTest(unittest.TestCase):
    def test_validate_only_rejects_long_label(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            frag = w / "extractions" / "10_design.json"
            write(frag, {"groups": [{"id": "grp:a", "label": "x" * 61, "extraction_method": "text_stated",
                                     "evidence": [{"quote": "q"}]}]})
            r = run("merge.py", "--validate-only", str(frag), str(w))
            self.assertEqual(r.returncode, 1)
            self.assertIn("label: grp:a: label is 61 characters", r.stdout)

    def test_review_refuses_long_label(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "_review.json", {"reviewer": {"id": "agent:judge", "label": "j",
                                                              "agent_kind": "language_model"},
                                                 "operations": [{"op": "correct", "target": "par:rate", "slot": "label",
                                                                 "value": "y" * 70, "note": "longer"}]})
            r = run("apply_review.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            log = json.loads((w / "checks" / "review_log.json").read_text())
            ops = log.get("operations") or log.get("log") or []
            entry = next(o for o in ops if o.get("target") == "par:rate")
            self.assertEqual(entry["status"], "refused")
            self.assertIn("I11", entry["reason"])

    def test_review_add_finding_concerns_its_target_or_is_refused(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            fin = lambda i: {"id": i, "label": "unit mismatch", "finding_type": "internal_inconsistency",  # noqa: E731
                             "severity": "minor", "finding_status": "candidate", "check_id": "review",
                             "extraction_method": "computed"}
            write(w / "checks" / "_review.json", {"operations": [
                {"op": "add_finding", "target": "par:rate", "note": "n", "record": fin("finding:r1")},
                {"op": "add_finding", "target": "", "note": "n", "record": fin("finding:r2")},
                {"op": "add_finding", "target": "", "note": "n", "record": {**fin("finding:r3"), "concerns": ["fig1"]}}]})
            r = run("apply_review.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            log = json.loads((w / "checks" / "review_log.json").read_text())
            ops = log.get("operations") or log.get("log") or []
            status = {o["i"]: o["status"] for o in ops}
            self.assertEqual(status, {0: "applied", 1: "refused", 2: "applied"})
            self.assertIn("I8", next(o for o in ops if o["i"] == 1)["reason"])
            from merge import load_kg_inputs
            got = {f["id"]: f.get("concerns") for f in load_kg_inputs(w)["findings"] if f["id"].startswith("finding:r")}
            self.assertEqual(got, {"finding:r1": ["par:rate"], "finding:r3": ["fig1"]})


class FindingConcernsGrammarTest(unittest.TestCase):
    def test_judgment_and_review_grammars_require_concerns(self):
        import local_llm as L
        for schema in (L.require_concerns(L.quoted(L.sub_schema(["findings", "negative_facts"]))), L.review_schema()):
            d = schema["$defs"]["Finding"]
            self.assertIn("concerns", d["required"])
            self.assertEqual(d["properties"]["concerns"]["type"], "array")
            self.assertEqual(d["properties"]["concerns"]["minItems"], 1)


# --------------------------------------------------------------------------- schema: part_of
try:
    import pyshacl  # noqa: F401
    HAVE_SHACL = True
except ImportError:  # pragma: no cover
    HAVE_SHACL = False


@unittest.skipUnless(HAVE_SHACL, "pyshacl not installed")
class PartOfTest(unittest.TestCase):
    def kg(self, booth_part_of=None):
        from test_schema_shapes import EXAMPLE
        kg = copy.deepcopy(EXAMPLE)
        ev = lambda q: [{"quote": q, "page": 2, "verification": "verified_exact", "source_version": "dv:pdf"}]  # noqa: E731
        booth = {"id": "mat:booth", "label": "booth", "material_type": "instrument_device",
                 "extraction_method": "text_stated", "generated_by": "run:extract", "evidence": ev("a booth")}
        if booth_part_of:
            booth["part_of"] = booth_part_of
        kg["materials"] = [booth, {"id": "mat:spk", "label": "speaker", "material_type": "instrument_device",
                                   "part_of": ["mat:booth"], "description": "mounted to the back wall",
                                   "extraction_method": "text_stated", "generated_by": "run:extract",
                                   "evidence": ev("a speaker")}]
        return kg

    def test_part_of_conforms_and_cycles_violate(self):
        from test_schema_shapes import build_and_validate
        probs, rep = build_and_validate(self.kg())
        self.assertEqual(probs, [])
        self.assertTrue(rep["conforms"], json.dumps(rep["violation_summary"], indent=1))
        _, rep = build_and_validate(self.kg(booth_part_of=["mat:spk"]))
        self.assertFalse(rep["conforms"])
        self.assertIn("I20", json.dumps(rep["violations_by_rule"]))

    def test_schema_has_part_of(self):
        from pkglib import GEN_DIR
        js = json.loads((GEN_DIR / "paper_kg.schema.json").read_text())
        self.assertIn("part_of", js["$defs"]["Material"]["properties"])

    def test_minimal_example_sample_set_is_a_list(self):
        from test_schema_shapes import EXAMPLE
        self.assertIsInstance(EXAMPLE["results"][0]["sample_set"], list)


# --------------------------------------------------------------------------- statements, comparison
class StatementDedupTest(unittest.TestCase):
    def test_pdf_copy_of_a_jats_statement_is_not_unextracted(self):
        txt = "All data are available from the OSF repository at the address given in the paper."
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            doc = json.loads((w / "parsed" / "document.json").read_text())
            doc["blocks"] += [
                {"block_id": "jats:b9", "version": "dv:jats", "kind": "declaration", "section_path": "Data Availability",
                 "text": txt, "text_norm": txt.lower()},
                {"block_id": "pdf:p9b1", "version": "dv:pdf", "kind": "paragraph", "section_path": "",
                 "text": "Data Availability: " + txt, "text_norm": ("data availability: " + txt).lower()}]
            write(w / "parsed" / "document.json", doc)
            comps = json.loads((w / "extractions" / "02_components.json").read_text())
            comps["statements"] = [{"id": "stmt:data", "label": "data availability", "statement_type": "data_availability",
                                    "statement_text": txt, "extraction_method": "text_stated",
                                    "evidence": [{"quote": txt, "block_id": "jats:b9"}]}]
            write(w / "extractions" / "02_components.json", comps)
            r = run("artifacts/probe.py", str(w), "--offline")
            self.assertEqual(r.returncode, 0, r.stderr)
            rep = json.loads((w / "checks" / "artifacts_report.json").read_text())
            self.assertEqual(rep["unextracted_statements"], [])
            self.assertGreaterEqual(rep["already_extracted_statements"], 1)


class CompareRunsTest(unittest.TestCase):
    def test_aggregates_only_with_coverage(self):
        with tempfile.TemporaryDirectory() as d:
            a = coverage_work(Path(d) / "run1")
            b = coverage_work(Path(d) / "run2")
            r = run("compare_runs.py", str(a), str(b), "--json", str(Path(d) / "c.json"))
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("Methods sentences cited | 1/4 (25.0%) | 1/4 (25.0%)", r.stdout)
            self.assertIn("left uncited by every run: 3", r.stdout)
            self.assertIn("consistency between runs, not correctness", r.stdout)
            for word in ("speaker", "booth", "Training"):
                self.assertNotIn(word, r.stdout)
            out = json.loads((Path(d) / "c.json").read_text())
            self.assertEqual(out["uncited_methods_in_all_runs"], 3)


if __name__ == "__main__":
    unittest.main()
