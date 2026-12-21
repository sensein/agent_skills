"""Checks that compare what a paper prints in two places (run_checks.auto_agreement_checks and the
stats_core functions behind it). Failures are findings about the paper, linked to the figure and to the
results and claims whose evidence cites the blocks involved.

Run: python -m unittest tests.test_agreement_checks -v   (from the skill directory)
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import run_checks as rc  # noqa: E402
from checks import stats_core as sc  # noqa: E402


def blk(bid, text, role="results", kind="paragraph", **kw):
    return {"block_id": bid, "text": text, "section_role": role, "kind": kind, "version": "dv:jats",
            "section_path": {"results": "Results", "methods": "Methods", "caption": "Figure 2"}.get(role, role), **kw}


def kg_with(*records):
    """A KGIndex holding Figure/Result/Claim records."""
    doc = {"figures": [], "results": [], "claims": []}
    for cls, rec in records:
        doc[{"Figure": "figures", "Result": "results", "Claim": "claims"}[cls]].append(rec)
    return rc.KGIndex(doc, {})


def run(blocks, kg):
    em = rc.Emitter(emit_passes=False)
    rc.auto_agreement_checks(blocks, kg, {}, em)
    return em


class StatsCoreTest(unittest.TestCase):
    def test_same_test_same_p(self):
        self.assertTrue(sc.same_test_same_p(["= .03", "< .05"]).passed)
        self.assertTrue(sc.same_test_same_p(["= .030", "= .03"]).passed)
        self.assertFalse(sc.same_test_same_p(["= .03", "= .30"]).passed)
        self.assertFalse(sc.same_test_same_p(["< .01", "= .04"]).passed)

    def test_legend_order_and_alpha(self):
        good = {"*": "< .05", "**": "< .01", "***": "< .001"}
        self.assertTrue(sc.significance_legend_order(good).passed)
        self.assertFalse(sc.significance_legend_order({"*": "< .01", "**": "< .05"}).passed)
        self.assertTrue(sc.legend_vs_alpha({"*": "< .01"}, ".01").passed)
        self.assertFalse(sc.legend_vs_alpha(good, ".01").passed)

    def test_marker_and_spread(self):
        self.assertFalse(sc.significance_marker_consistent({"*": ["< .05", "< .01"]}).passed)
        self.assertTrue(sc.significance_marker_consistent({"*": ["< .05", "<0.05"]}).passed)
        self.assertFalse(sc.dispersion_convention("SD", "SEM").passed)


class AgreementChecksTest(unittest.TestCase):
    def test_caption_legend_vs_methods_alpha_links_figure_and_claim(self):
        cap = blk("jats:b9", "Figure 2. Responses by group. Error bars show SEM. *p < 0.05, **p < 0.01.",
                  role="caption", kind="caption", figure_label="Figure 2")
        met = blk("jats:b2", "Statistical significance was set at p < 0.01 for all tests.", role="methods")
        kg = kg_with(("Figure", {"id": "fig2", "figure_label": "Figure 2"}),
                     ("Claim", {"id": "clm1", "evidence": [{"block_id": "jats:b9", "quote": "Figure 2"}]}))
        em = run([met, cap], kg)
        f = next(x for x in em.findings if x["check_id"] == "legend_vs_alpha")
        self.assertEqual(f["finding_status"], "confirmed")
        self.assertIn("fig2", f["concerns"])
        self.assertIn("clm1", f["concerns"])
        self.assertEqual({e["block_id"] for e in f["evidence"]}, {"jats:b9", "jats:b2"})

    def test_same_statistic_two_p_values(self):
        a = blk("jats:b4", "The groups differed, t(18) = 2.50, p = .02.")
        b = blk("jats:b9", "Figure 2. Group difference, t(18) = 2.50, p = .20.", role="caption", kind="caption",
                figure_label="Figure 2")
        kg = kg_with(("Figure", {"id": "fig2", "figure_label": "Figure 2"}),
                     ("Result", {"id": "res1", "evidence": [{"block_id": "jats:b4", "quote": "t(18) = 2.50"}]}))
        em = run([a, b], kg)
        f = next(x for x in em.findings if x["check_id"] == "same_test_same_p")
        self.assertEqual(set(f["concerns"]) >= {"fig2", "res1"}, True)
        self.assertEqual(len(f["evidence"]), 2)

    def test_error_bars_vs_methods_convention(self):
        met = blk("jats:b2", "All data are presented as mean ± SD unless stated otherwise.", role="methods")
        cap = blk("jats:b9", "Figure 2. Error bars represent the SEM.", role="caption", kind="caption",
                  figure_label="Figure 2")
        em = run([met, cap], kg_with(("Figure", {"id": "fig2", "figure_label": "Figure 2"})))
        f = next(x for x in em.findings if x["check_id"] == "dispersion_convention")
        self.assertIn("SEM", f["computation"]["observed"])

    def test_no_finding_when_consistent_or_undeclared(self):
        met = blk("jats:b2", "Internal consistency was good (Cronbach's alpha of .45). Data are shown as mean ± SEM.",
                  role="methods")
        cap = blk("jats:b9", "Figure 2. Mean ± SEM. *p < 0.05, **p < 0.01.", role="caption", kind="caption",
                  figure_label="Figure 2")
        em = run([met, cap], kg_with(("Figure", {"id": "fig2", "figure_label": "Figure 2"})))
        self.assertEqual([f for f in em.findings if f["finding_status"] == "confirmed"], [])
        self.assertNotIn("legend_vs_alpha", em.counts)  # no significance level declared: nothing to compare

    def test_one_mark_two_thresholds_across_captions(self):
        c1 = blk("jats:b8", "Figure 1. *p < 0.05.", role="caption", kind="caption", figure_label="Figure 1")
        c2 = blk("jats:b9", "Figure 2. *p < 0.01.", role="caption", kind="caption", figure_label="Figure 2")
        kg = kg_with(("Figure", {"id": "fig1", "figure_label": "Figure 1"}), ("Figure", {"id": "fig2", "figure_label": "Figure 2"}))
        f = next(x for x in run([c1, c2], kg).findings if x["check_id"] == "significance_marker_consistent")
        self.assertEqual(set(f["concerns"]), {"fig1", "fig2"})


if __name__ == "__main__":
    unittest.main()
