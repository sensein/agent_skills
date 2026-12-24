"""The statistics checks give the verdicts of the R reference tools on a frozen sample of generated cases.

tests/reference/reference_agreement.json holds verdicts of R statcheck (test statistic and reported p) and of
R scrutiny (GRIM) for cases sampled from 14,970 statements and 3,002 means; on that full set the checks and the
R tools agreed on every case under the three rules below. R is not needed to run this test: tests/reference has
the scripts that made the file and the README that says how to make it again.

The three rules where the checks differ from the R defaults by design:

  p = .000     statcheck counts it as an error always. Here it is a rounded p, as with pZeroError = FALSE: it
               passes when the recomputed p can round to .000.
  truncation   scrutiny accepts a mean that is a rounded fraction. Here a truncated fraction passes too, with a
               note (rounding = "trunc" in scrutiny).
  granularity  when n * items >= 10^decimals every mean is attainable: scrutiny says consistent, the check gives
               no verdict.

Run: python -m unittest tests.test_reference_agreement -v   (from the skill directory)
"""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

try:
    import scipy  # noqa: F401
    HAVE_SCIPY = True
except ImportError:  # the statistics checks need scipy for an exact p
    HAVE_SCIPY = False

import run_checks  # noqa: E402
from checks import stats_core as sc  # noqa: E402

FIXTURE = json.loads((Path(__file__).parent / "reference" / "reference_agreement.json").read_text(encoding="utf-8"))


def read_statement(text: str) -> tuple[str, bool]:
    """(pass | fail | not_checkable | unread, decision error noted) from the automatic text checks."""
    em = run_checks.Emitter(emit_passes=True)
    block = {"block_id": "jats:b0", "text": text + ".", "section_path": "Results", "section_role": "results"}
    run_checks.auto_text_checks([block], {}, em)
    found = [f for f in em.findings if f["check_id"] == "statcheck"]
    if not found:
        return "unread", False
    f = found[0]
    if f["finding_status"] == "not_checkable":
        return "not_checkable", False
    return ("pass" if f["finding_type"] == "check_passed" else "fail"), "decision error" in json.dumps(f)


@unittest.skipUnless(HAVE_SCIPY, "scipy is needed to recompute p")
class StatcheckAgreesWithR(unittest.TestCase):
    def test_verdict_and_decision_error(self):
        self.assertGreater(len(FIXTURE["statements"]), 600)
        for text, r_error, r_decision_error, r_p in FIXTURE["statements"]:
            with self.subTest(text=text, r_computed_p=r_p):
                self.assertEqual(read_statement(text), ("fail" if r_error else "pass", r_decision_error))

    def test_p_zero_is_a_rounded_p(self):
        # R statcheck, default options: an error. With pZeroError = FALSE, and here: a pass (each recomputed p < .0005)
        self.assertGreaterEqual(len(FIXTURE["p_zero_statements"]), 20)
        for text, r_error, r_decision_error, r_p in FIXTURE["p_zero_statements"]:
            with self.subTest(text=text, r_computed_p=r_p):
                self.assertLess(r_p, 0.0005)
                self.assertFalse(r_error)
                self.assertEqual(read_statement(text), ("pass", False))


class GrimAgreesWithR(unittest.TestCase):
    def test_grim(self):
        seen = set()
        for mean, n, items, r_consistent, r_truncated in FIXTURE["means"]:
            with self.subTest(mean=mean, n=n, items=items):
                res = sc.grim(mean, n, items)
                informative = n * items < 10 ** len(mean.split(".")[1])
                expected = (r_consistent or r_truncated) if informative else None
                self.assertEqual(res.passed, expected)
                by_truncation_only = bool(informative and r_truncated and not r_consistent)
                self.assertEqual("truncation" in (res.note or ""), by_truncation_only)
                seen.add((r_consistent, r_truncated, informative))
        self.assertEqual(len(seen), 5)  # each combination the full comparison met is in the sample

    def test_the_published_example(self):
        # Brown & Heathers (2017): a mean of 5.19 is not attainable with 28 integer responses
        self.assertIs(sc.grim("5.19", 28).passed, False)
        self.assertIs(sc.grim("5.19", 32).passed, True)


if __name__ == "__main__":
    unittest.main()
