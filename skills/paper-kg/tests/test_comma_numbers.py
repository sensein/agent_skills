"""Comma numbers ("1,234", "0,750", "1,02-1,53") in the automatic text checks: a correct statement printed with a
thousands separator or a decimal comma is not checked (a miss), and is never a failed check.

Run: python -m unittest tests.test_comma_numbers -v   (from the skill directory)
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import run_checks  # noqa: E402

CORRECT_WITH_COMMAS = [  # each statement is correct as printed
    "1,234 of 2000 (61.7%) responded.",
    "1,234/2000 (61.7%) responded.",
    "In 2,150 of 4300 (50.0%) cases the lesion was visible.",
    "A dose of 12,5 of 50 (25%) was given.",
    "Mean income was 1,234 (95% CI 1,100–1,400).",
    "HR 1,25 (95% CI 1,02-1,53).",
    "OR 0,750 (95% CI 0,500–1,125).",
    "The mean was 12,5 (95% CI: 10,1 to 14,9).",
    "d = 0,45, 95% CI [0,12, 0,78].",
    "β = 0,31 (95% CI 0,10, 0,52).",
    "OR 2.5 (95% CI 1,1–5,9).",
    "The test gave t(28) = 2.20, p = 0,036, and t(28) = 0.20, p = 0,836.",
    "With commas throughout: t(28) = 2,20, p = 0,036; F(2, 57) = 3,40, p = 0,040.",
]
STILL_CHECKED = [  # statement, check, passed
    ("7/23 (30.4%) improved.", "percent_from_counts", True),
    ("30.4% (7/23) improved.", "percent_from_counts", True),
    ("7 of 23 (50%) improved.", "percent_from_counts", False),
    ("OR 1.25 (95% CI 1.02–1.53).", "ci_contains_estimate", True),
    ("OR 1.25 (95% CI 1.30–1.53).", "ci_contains_estimate", False),
    ("d = 0.45, 95% CI [0.12,0.78].", "ci_contains_estimate", True),
    ("d = 0.45, 95% CI [0.12, 0.78], p = .01.", "ci_contains_estimate", True),
    ("b = −0.40 (95% CI −0.61 to −0.19).", "ci_contains_estimate", True),
    ("r = .30, 95% CI [.10, .48].", "ci_contains_estimate", True),
]


def findings(text: str) -> list[tuple[str, bool]]:
    em = run_checks.Emitter(emit_passes=True)
    block = {"block_id": "jats:b0", "text": text, "section_path": "Results", "section_role": "results"}
    run_checks.auto_text_checks([block], {}, em)
    return [(f["check_id"], f["finding_type"] == "check_passed") for f in em.findings]


class CommaNumbersTest(unittest.TestCase):
    def test_a_correct_statement_with_comma_numbers_is_never_failed(self):
        for text in CORRECT_WITH_COMMAS:
            self.assertEqual([f for f in findings(text) if not f[1]], [], text)

    def test_statements_with_decimal_points_are_still_checked(self):
        for text, check, passed in STILL_CHECKED:
            self.assertIn((check, passed), findings(text), text)


if __name__ == "__main__":
    unittest.main()
