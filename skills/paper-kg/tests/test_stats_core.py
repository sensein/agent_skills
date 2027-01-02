"""Unit tests for scripts/checks/stats_core.py (hand-verifiable cases).

Run: python -m unittest tests.test_stats_core -v   (from the skill directory)
"""
from __future__ import annotations

import json
import math
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

from checks import stats_core as sc  # noqa: E402


def _json_ok(tc: unittest.TestCase, res: sc.CheckResult) -> None:
    d = res.to_dict()
    json.loads(json.dumps(d, allow_nan=False))
    tc.assertEqual(set(d), {"passed", "expected", "observed", "formula", "tolerance", "inputs", "note"})


class TestHelpers(unittest.TestCase):
    def test_decimals_of(self):
        self.assertEqual(sc.decimals_of("12.30"), 2)
        self.assertEqual(sc.decimals_of(".036"), 3)
        self.assertEqual(sc.decimals_of("72.4%"), 1)
        self.assertEqual(sc.decimals_of("1,234"), 0)
        self.assertEqual(sc.decimals_of("p < .001"), 3)
        self.assertEqual(sc.decimals_of("1.2e-3"), 4)
        self.assertEqual(sc.decimals_of("−0.50"), 2)

    def test_rounding_interval(self):
        lo, hi = sc.rounding_interval("12.3")
        self.assertAlmostEqual(lo, 12.25)
        self.assertAlmostEqual(hi, 12.35)
        lo, hi = sc.rounding_interval("-0.50")
        self.assertAlmostEqual(lo, -0.505)
        self.assertAlmostEqual(hi, -0.495)
        lo, hi = sc.rounding_interval("1,200")
        self.assertAlmostEqual(lo, 1199.5)
        self.assertAlmostEqual(hi, 1200.5)

    def test_truncation_interval(self):
        lo, hi = sc.truncation_interval("48.9")
        self.assertAlmostEqual(lo, 48.9)
        self.assertAlmostEqual(hi, 49.0)

    def test_parse_p(self):
        cmp_, v, lo, hi = sc.parse_p("p < .001")
        self.assertEqual(cmp_, "lt")
        self.assertAlmostEqual(v, 0.001)
        cmp_, v, lo, hi = sc.parse_p(".036")
        self.assertEqual(cmp_, "eq")
        self.assertAlmostEqual(lo, 0.0355)
        self.assertAlmostEqual(hi, 0.0365)

    def test_no_number(self):
        with self.assertRaises(ValueError):
            sc.decimals_of("n.s.")

    def test_to_dict_json_with_inf(self):
        res = sc.CheckResult(True, "a", "b", "f", "t", {"x": math.inf, "y": (1, 2)})
        d = res.to_dict()
        self.assertEqual(d["inputs"]["x"], "inf")
        self.assertEqual(d["inputs"]["y"], [1, 2])
        json.dumps(d, allow_nan=False)

    def test_scipy_missing_message(self):
        with mock.patch.dict(sys.modules, {"scipy": None, "scipy.stats": None}):
            with self.assertRaises(ImportError) as ctx:
                sc._scipy_stats()
        self.assertIn("pip install scipy", str(ctx.exception))


class TestPercents(unittest.TestCase):
    def test_percent_rounding_ok(self):
        r = sc.percent_from_counts(1, 3, "33.3%")
        self.assertTrue(r.passed)
        self.assertEqual(r.note, "")
        self.assertTrue(sc.percent_from_counts(2, 3, "66.7%").passed)
        _json_ok(self, r)

    def test_percent_truncation(self):
        # 194/396 = 48.9899%; rounds to 49.0, truncates to 48.9
        r = sc.percent_from_counts(194, 396, "48.9%")
        self.assertTrue(r.passed)
        self.assertEqual(r.note, "consistent with truncation, not rounding")
        r2 = sc.percent_from_counts(2, 3, "66.6%")
        self.assertEqual(r2.note, "consistent with truncation, not rounding")

    def test_percent_wrong(self):
        r = sc.percent_from_counts(1, 3, "35.0%")
        self.assertFalse(r.passed)
        self.assertIn("33.3", r.note)

    def test_percent_bad_denominator(self):
        self.assertIsNone(sc.percent_from_counts(1, 0, "10%").passed)

    def test_parts_sum(self):
        self.assertTrue(sc.parts_sum_to_whole([10, 20, 30], 60).passed)
        r = sc.parts_sum_to_whole([10, 20, 30], 61)
        self.assertFalse(r.passed)
        self.assertIn("-1", r.note)

    def test_percents_sum_within_tolerance(self):
        # 82.8 + 15.5 + 1.8 = 100.1; tolerance 3 * 0.05 = 0.15
        r = sc.percents_sum(["82.8", "15.5", "1.8"])
        self.assertTrue(r.passed)
        self.assertIn("0.15", r.tolerance)
        _json_ok(self, r)

    def test_percents_sum_outside_tolerance(self):
        r = sc.percents_sum(["50.0", "40.0", "5.0"])  # 95.0, tol 0.15
        self.assertFalse(r.passed)

    def test_percents_sum_integer_percents(self):
        # 33 + 33 + 33 = 99; tolerance 1.5
        self.assertTrue(sc.percents_sum(["33%", "33%", "33%"]).passed)


class TestGrimAndSD(unittest.TestCase):
    def test_grim_fails(self):
        # 145/28 = 5.1786, 146/28 = 5.2143: no k/28 rounds to 5.19
        r = sc.grim("5.19", 28)
        self.assertFalse(r.passed)
        self.assertIn("5.1786", r.observed)
        _json_ok(self, r)

    def test_grim_passes(self):
        r = sc.grim("5.18", 28)  # 145/28 = 5.1786 -> 5.18
        self.assertTrue(r.passed)

    def test_grim_items(self):
        self.assertTrue(sc.grim("3.25", 10, items=2).passed)  # 65/20
        self.assertFalse(sc.grim("3.27", 10, items=2).passed)  # 65/20=3.25, 66/20=3.30

    def test_grim_uninformative(self):
        r = sc.grim("5.19", 100)
        self.assertIsNone(r.passed)
        self.assertIn("uninformative", r.note)
        self.assertIsNone(sc.grim("5", 3).passed)

    def test_sd_negative(self):
        r = sc.mean_sd_plausibility(3.0, -1.0, 10)
        self.assertFalse(r.passed)
        self.assertIn("negative", r.note)

    def test_sd_zero(self):
        r = sc.mean_sd_plausibility(3.0, 0.0, 10)
        self.assertFalse(r.passed)
        self.assertIn("zero SD: all values identical, or n=1 mislabeled", r.note)

    def test_sd_exceeds_bounded_max(self):
        # 1-5 scale, mean 3, n=10: max SD = sqrt(10/9) * sqrt(2*2) = 2.108
        r = sc.mean_sd_plausibility(3.0, 2.5, 10, lo=1, hi=5)
        self.assertFalse(r.passed)
        self.assertIn("2.108", r.note)
        self.assertTrue(sc.mean_sd_plausibility(3.0, 1.0, 10, lo=1, hi=5).passed)
        _json_ok(self, r)

    def test_sd_text_rounding_leniency(self):
        # max 2.108; "2.11" could be 2.105 -> consistent; "2.12" cannot
        self.assertTrue(sc.mean_sd_plausibility(3.0, 2.11, 10, lo=1, hi=5, sd_text="2.11").passed)
        self.assertFalse(sc.mean_sd_plausibility(3.0, 2.12, 10, lo=1, hi=5, sd_text="2.12").passed)

    def test_mean_out_of_bounds(self):
        r = sc.mean_sd_plausibility(6.0, 1.0, 10, lo=1, hi=5)
        self.assertFalse(r.passed)
        self.assertIn("outside", r.note)


class TestStatcheck(unittest.TestCase):
    def test_t_correct(self):
        # t(28) = 2.20 -> two-sided p = 0.0362
        r = sc.statcheck("t", 2.20, 28, None, ".036")
        self.assertTrue(r.passed)
        self.assertIn("0.0362", r.expected)
        self.assertEqual(r.note, "")
        _json_ok(self, r)

    def test_t_decision_error(self):
        # t(28) = 1.20 -> p = 0.240, reported p < .05
        r = sc.statcheck("t", 1.20, 28, None, "p < .05", stat_text="1.20")
        self.assertFalse(r.passed)
        self.assertIn("decision error", r.note)

    def test_t_inconsistent_no_decision_error(self):
        # t(28) = 2.20, p = .036 true; reported p < .001 is wrong but both significant
        r = sc.statcheck("t", 2.20, 28, None, "<.001")
        self.assertFalse(r.passed)
        self.assertNotIn("decision error", r.note)

    def test_one_sided_hint(self):
        # one-sided p for t(28) = 2.20 is 0.0181
        r = sc.statcheck("t", 2.20, 28, None, ".018", stat_text="2.20")
        self.assertFalse(r.passed)
        self.assertIn("one-sided", r.note)
        self.assertTrue(sc.statcheck("t", 2.20, 28, None, ".018", two_sided=False,
                                     stat_text="2.20").passed)

    def test_z(self):
        self.assertTrue(sc.statcheck("z", 1.96, None, None, ".05").passed)

    def test_chi2(self):
        # chi2(1) = 3.84 -> p = 0.0500
        self.assertTrue(sc.statcheck("chi2", 3.84, 1, None, ".05").passed)
        self.assertFalse(sc.statcheck("chi2", 3.84, 1, None, ".01").passed)

    def test_f(self):
        # F(1, 28) = t^2 = 4.84 -> same p as t(28) = 2.20
        r = sc.statcheck("F", 4.84, 1, 28, ".036", stat_text="4.84")
        self.assertTrue(r.passed)
        self.assertIsNone(sc.statcheck("F", 4.84, 1, None, ".036").passed)

    def test_r(self):
        # r(28) = .36 -> t = .36*sqrt(28/(1-.1296)) = 2.042 -> p = 0.0507
        r = sc.statcheck("r", 0.36, 28, None, ".051", stat_text=".36")
        self.assertTrue(r.passed)
        self.assertFalse(sc.statcheck("r", 0.36, 28, None, ".001", stat_text=".36").passed)

    def test_comparator_gt(self):
        self.assertTrue(sc.statcheck("t", 1.20, 28, None, ".05", comparator="gt").passed)
        r = sc.statcheck("t", 3.50, 28, None, "p > .05")
        self.assertFalse(r.passed)
        self.assertIn("decision error", r.note)

    def test_unsupported(self):
        self.assertIsNone(sc.statcheck("q", 1.0, 1, None, ".05").passed)


class TestEffectSize(unittest.TestCase):
    def test_p_from_z(self):
        self.assertAlmostEqual(sc.p_from_z(1.959964), 0.05, places=5)
        self.assertAlmostEqual(sc.p_from_z(0.0), 1.0)
        self.assertAlmostEqual(sc.p_from_z(-1.959964), 0.05, places=5)

    def test_unknown_definition(self):
        # rank-biserial: z = .28*27*358/2 / sqrt(27*358*386/12) = 2.43 -> p = .015 (not < .01)
        # r*sqrt(N): z = .28*sqrt(385) = 5.49 -> p ~ 4e-8 (< .01)
        r = sc.effect_size_p_coherence(".28", 27, 358, "p<.01", "lt", "unknown")
        self.assertIsNone(r.passed)
        self.assertIn("rank_biserial", r.observed)
        self.assertIn("r_z_over_sqrtN", r.observed)
        self.assertIn("0.0152", r.observed)
        self.assertIn("effect-size definition unstated; result depends on definition", r.note)
        _json_ok(self, r)

    def test_unknown_definition_agree(self):
        # both definitions give p < .05 for r = .50 at n = 30 + 30
        r = sc.effect_size_p_coherence(".50", 30, 30, "p<.05", "lt", "unknown")
        self.assertTrue(r.passed)

    def test_rank_biserial(self):
        r = sc.effect_size_p_coherence(".28", 27, 358, ".015", "eq", "rank_biserial")
        self.assertTrue(r.passed)
        self.assertIn("tie", r.note)
        self.assertFalse(sc.effect_size_p_coherence(".28", 27, 358, "p<.01", "lt",
                                                    "rank_biserial").passed)

    def test_r_z_over_sqrtN(self):
        # z = .10*sqrt(400) = 2.0 -> p = .0455
        self.assertTrue(sc.effect_size_p_coherence(".10", 200, 200, ".046", "eq",
                                                   "r_z_over_sqrtN").passed)

    def test_cohens_d(self):
        # t = .50*sqrt(32*32/64) = 2.0, df = 62 -> p = .0499
        self.assertTrue(sc.effect_size_p_coherence("0.50", 32, 32, ".05", "eq", "cohens_d").passed)
        self.assertFalse(sc.effect_size_p_coherence("0.50", 32, 32, "<.001", "lt",
                                                    "cohens_d").passed)


class TestCI(unittest.TestCase):
    def test_contains(self):
        self.assertTrue(sc.ci_contains_estimate(1.5, 1.0, 2.0).passed)
        self.assertFalse(sc.ci_contains_estimate(2.5, 1.0, 2.0).passed)
        r = sc.ci_contains_estimate(1.5, 2.0, 1.0)
        self.assertFalse(r.passed)
        self.assertIn("reversed", r.note)

    def test_linear(self):
        # SE = (3.96 - 0.04)/(2*1.96) = 1.0, z = 2.0 -> p = .0455
        r = sc.ci_p_coherence("2.00", "0.04", "3.96", ".046", "eq", "linear")
        self.assertTrue(r.passed)
        self.assertFalse(sc.ci_p_coherence("2.00", "0.04", "3.96", ".001", "eq", "linear").passed)
        _json_ok(self, r)

    def test_log(self):
        # OR 2.00 (1.00-4.00): SE = ln4/3.92, z = ln2/SE = 1.96 -> p = .05
        r = sc.ci_p_coherence("2.00", "1.00", "4.00", ".05", "eq", "log")
        self.assertTrue(r.passed)
        self.assertFalse(sc.ci_p_coherence("2.00", "1.00", "4.00", "<.001", "lt", "log").passed)

    def test_invalid(self):
        self.assertIsNone(sc.ci_p_coherence(2.0, 0.0, 4.0, ".05", "eq", "log").passed)


class TestConfusionMatrix(unittest.TestCase):
    def test_feasible(self):
        # TP=45, FN=5, FP=15, TN=35: acc 80%, precision 75%, recall 90%
        r = sc.confusion_matrix_feasibility(50, 50, "80%", "75%", "90%")
        self.assertTrue(r.passed)
        self.assertIn("TP=45", r.observed)
        _json_ok(self, r)

    def test_feasible_proportions_and_extra_metrics(self):
        # same matrix: specificity 35/50 = 0.70, F1 = 90/110 = 0.818
        r = sc.confusion_matrix_feasibility(50, 50, "0.80", "0.75", "0.90", "0.70", "0.818")
        self.assertTrue(r.passed)
        self.assertFalse(sc.confusion_matrix_feasibility(50, 50, "0.80", "0.75", "0.90",
                                                         "0.90").passed)

    def test_infeasible_with_balance_hint(self):
        # Verified by brute force over all 32*359 matrices: none matches.
        # recall 93.5% forces TP=29 (29/31=93.55%); precision then needs FP=11.06 (no integer),
        # and at these class sizes precision+recall imply accuracy ~96.6%, not 78.3%.
        # Exactly balanced classes give accuracy ~78.9% (no k <= 358 fits), but the triplet
        # implies prevalence 51.2-51.8%, e.g. n_pos=199, n_neg=188 fits (TP=186, FP=71).
        r = sc.confusion_matrix_feasibility(31, 358, "78.3%", "72.4%", "93.5%")
        self.assertFalse(r.passed)
        self.assertIn("no integer matrix", r.observed)
        self.assertIn("roughly balanced classes", r.note)
        self.assertIn("no exactly balanced design", r.note)
        self.assertIn("no class split of the same total 389", r.note)
        lo, hi = r.inputs["implied_accuracy_range"]
        self.assertTrue(0.96 < lo <= hi < 0.97)
        plo, phi = r.inputs["implied_prevalence_range"]
        self.assertTrue(0.51 < plo <= phi < 0.52)
        pn, nn = r.inputs["nearest_feasible_design"]
        self.assertEqual((pn, nn), (199, 188))
        # cross-check the suggested design is really feasible
        self.assertTrue(sc.confusion_matrix_feasibility(pn, nn, "78.3%", "72.4%", "93.5%").passed)
        _json_ok(self, r)

    def test_classes_exchanged(self):
        # 50 positives, 950 negatives; TP=45, FN=5, FP=19, TN=931: accuracy 97.6%, recall 90.0%, specificity 98.0%,
        # precision 70.3%, NPV 99.5%. With the negative class taken as "positive" (a default of some software),
        # the paper prints recall 98.0%, specificity 90.0% and "precision" 99.5%
        right = sc.confusion_matrix_feasibility(50, 950, "97.6%", "70.3%", "90.0%", "98.0%")
        self.assertTrue(right.passed)
        self.assertNotIn("classes_exchanged", right.inputs)
        wrong = sc.confusion_matrix_feasibility(50, 950, "97.6%", "99.5%", "98.0%", "90.0%")
        self.assertFalse(wrong.passed)
        self.assertTrue(wrong.inputs["classes_exchanged"])
        self.assertTrue(wrong.note.startswith("the metrics fit the stated class sizes with the two classes exchanged "
                                              "(n_pos=950, n_neg=50)"))
        # the same metrics at the exchanged class sizes are feasible
        self.assertTrue(sc.confusion_matrix_feasibility(950, 50, "97.6%", "99.5%", "98.0%", "90.0%").passed)
        _json_ok(self, wrong)

    def test_an_infeasible_matrix_is_not_called_exchanged_without_evidence(self):
        # Table 4 of the worked example: infeasible, and the implied prevalence (about 51%) is not the exchanged one
        r = sc.confusion_matrix_feasibility(31, 358, "78.3%", "72.4%", "93.5%")
        self.assertFalse(r.passed)
        self.assertNotIn("classes_exchanged", r.inputs)
        # balanced classes: exchanging them changes nothing
        r = sc.confusion_matrix_feasibility(50, 50, "0.80", "0.75", "0.90", "0.70", "0.95")
        self.assertNotIn("classes_exchanged", r.inputs)

    def test_exactly_balanced_hint(self):
        # 80% / 75% / 90% at 20 pos + 380 neg is infeasible; balanced k=50 fits (and others)
        r = sc.confusion_matrix_feasibility(20, 380, "80%", "75%", "90%")
        self.assertFalse(r.passed)
        self.assertIn("metrics consistent with balanced classes of size k", r.note)
        self.assertIn(50, r.inputs["balanced_feasible_k"])

    def test_not_checkable(self):
        self.assertIsNone(sc.confusion_matrix_feasibility(10, 10, None, None, None).passed)


class TestAUC(unittest.TestCase):
    # A = .80, 50/50: Q1 = .6667, Q2 = .7111, SE = .0445, expected half-width = .0872
    def test_plausible(self):
        r = sc.auc_ci_plausibility(0.80, 0.71, 0.89, 50, 50)
        self.assertTrue(r.passed)
        self.assertAlmostEqual(r.inputs["se_hanley_mcneil"], 0.0445, places=3)
        _json_ok(self, r)

    def test_too_narrow(self):
        r = sc.auc_ci_plausibility(0.80, 0.78, 0.82, 50, 50)
        self.assertFalse(r.passed)
        self.assertIn("narrower", r.note)

    def test_too_wide_note_only(self):
        r = sc.auc_ci_plausibility(0.80, 0.55, 1.00, 50, 50)
        self.assertTrue(r.passed)
        self.assertIn("wider than 2x", r.note)

    def test_outside(self):
        self.assertFalse(sc.auc_ci_plausibility(0.95, 0.71, 0.89, 50, 50).passed)
        self.assertFalse(sc.auc_ci_plausibility(0.80, 0.71, 1.05, 50, 50).passed)


class TestSignals(unittest.TestCase):
    def test_nyquist_lowpass_flag(self):
        r = sc.sampling_nyquist(30, 15, "lowpass")
        self.assertFalse(r.passed)
        self.assertIn("removes nothing representable", r.note)
        _json_ok(self, r)

    def test_nyquist_ok(self):
        self.assertTrue(sc.sampling_nyquist(30, 10, "lowpass").passed)
        self.assertTrue(sc.sampling_nyquist(100, (1, 40), "bandpass").passed)
        self.assertFalse(sc.sampling_nyquist(100, (1, 60), "bandpass").passed)
        self.assertFalse(sc.sampling_nyquist(30, 20, "highpass").passed)
        self.assertIsNone(sc.sampling_nyquist(0, 10, "lowpass").passed)

    def test_duration(self):
        self.assertTrue(sc.duration_frames_rate(10, 300, 30).passed)
        self.assertTrue(sc.duration_frames_rate(10, 305, 30).passed)  # 1.7% < 2%
        r = sc.duration_frames_rate(10, 330, 30)
        self.assertFalse(r.passed)
        self.assertIn("10.000%", r.note)
        r2 = sc.duration_frames_rate(duration_s=10, rate_hz=30)
        self.assertIsNone(r2.passed)
        self.assertIn("300", r2.expected)
        self.assertIsNone(sc.duration_frames_rate(frames=300).passed)


class TestGroups(unittest.TestCase):
    def test_differential_exclusion_flag(self):
        # 10% vs 30% excluded, Fisher p ~ 7e-4, ratio 3
        r = sc.differential_exclusion({"A": 100, "B": 100}, {"A": 90, "B": 70})
        self.assertFalse(r.passed)
        self.assertIn("10.0%", r.observed)
        self.assertIn("30.0%", r.observed)
        self.assertLess(r.inputs["p"], 0.01)
        _json_ok(self, r)

    def test_differential_exclusion_ok(self):
        self.assertTrue(sc.differential_exclusion({"A": 100, "B": 100}, {"A": 90, "B": 89}).passed)
        r = sc.differential_exclusion({"A": 100, "B": 100, "C": 100}, {"A": 90, "B": 88, "C": 91})
        self.assertTrue(r.passed)
        self.assertIn("chi-square", r.note)

    def test_differential_exclusion_zero_rate_json(self):
        r = sc.differential_exclusion({"A": 100, "B": 100}, {"A": 100, "B": 60})
        self.assertFalse(r.passed)
        self.assertEqual(r.to_dict()["inputs"]["rate_ratio"], "inf")
        _json_ok(self, r)

    def test_differential_exclusion_impossible(self):
        self.assertFalse(sc.differential_exclusion({"A": 10, "B": 10}, {"A": 11, "B": 9}).passed)

    def test_balance_categorical(self):
        r = sc.group_balance_categorical({"A": {"M": 50, "F": 50}, "B": {"M": 20, "F": 80}})
        self.assertFalse(r.passed)
        self.assertIn("confounder", r.note)
        self.assertTrue(sc.group_balance_categorical(
            {"A": {"M": 50, "F": 50}, "B": {"M": 48, "F": 52}}).passed)
        r3 = sc.group_balance_categorical({"A": {"x": 10, "y": 10, "z": 10},
                                           "B": {"x": 11, "y": 9, "z": 10}})
        self.assertTrue(r3.passed)
        self.assertIn("chi-square", r3.note)
        _json_ok(self, r)

    def test_balance_continuous(self):
        self.assertTrue(sc.group_balance_continuous(10, 2, 50, 10.2, 2, 50).passed)
        r = sc.group_balance_continuous(10, 2, 50, 12, 2, 50)  # t = -5, df = 98
        self.assertFalse(r.passed)
        self.assertAlmostEqual(r.inputs["t"], -5.0)
        self.assertAlmostEqual(r.inputs["df"], 98.0)


class TestMisc(unittest.TestCase):
    def test_multiplicity(self):
        r = sc.multiplicity_count(100)
        self.assertIsNone(r.passed)
        self.assertIn("0.0005", r.expected)
        self.assertIn("5 false positives", r.expected)
        r2 = sc.multiplicity_count(100, n_significant_reported=3)
        self.assertFalse(r2.passed)
        self.assertIn("does not exceed", r2.note)
        self.assertIsNone(sc.multiplicity_count(100, n_significant_reported=20).passed)
        _json_ok(self, r2)

    def test_decimal_precision(self):
        r = sc.decimal_precision(["1.23", "4.56", "7.8"])
        self.assertFalse(r.passed)
        self.assertIn("'7.8'", r.note)
        self.assertTrue(sc.decimal_precision(["1.23", "4.56", "7.80"]).passed)
        self.assertIsNone(sc.decimal_precision(["1.2"]).passed)

    def test_log_ratio(self):
        r = sc.log_ratio_worked_example(1, 2, "0.693")  # -ln(1/2) = 0.6931
        self.assertTrue(r.passed)
        self.assertIn("-log", r.note)
        self.assertTrue(sc.log_ratio_worked_example(1, 2, "0.301", base="10").passed)
        self.assertTrue(sc.log_ratio_worked_example(2, 1, "0.693").passed)  # sign-agnostic
        bad = sc.log_ratio_worked_example(1, 2, "0.301")  # base e expected 0.693
        self.assertFalse(bad.passed)
        self.assertIn("base 10", bad.note)
        self.assertIsNone(sc.log_ratio_worked_example(0, 2, "1.0").passed)
        _json_ok(self, r)


if __name__ == "__main__":
    unittest.main()
