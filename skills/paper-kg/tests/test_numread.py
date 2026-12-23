"""The one number reader (scripts/numread.py) shared by quote verification and the statistics checks.

Run: python -m unittest tests.test_numread -v   (from the skill directory)
"""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

import numread  # noqa: E402
import pkglib  # noqa: E402
from checks import stats_core as sc  # noqa: E402

CASES = [  # printed, numbers read (plain strings, as numbers_in gives them)
    ("3.88 e-3", ["0.00388"]),             # #148: space before the exponent
    ("3.88E-3", ["0.00388"]),
    ("3.88 × 10−3", ["0.00388"]),
    ("p = 3 × 10 − 7", ["3e-07"]),         # #148: superscript flattened by the PDF text layer
    ("1.2 × 10⁻⁵", ["1.2e-05"]),
    ("1.2x10^-5", ["1.2e-05"]),
    ("n = − 1", ["-1"]),                   # #148: sign set apart
    ("r = − .32", ["-0.32"]),
    ("(− 0.4, 0.2)", ["-0.4", "0.2"]),
    ("r = −0.32", ["-0.32"]),              # Unicode minus
    ("10 − 7 items", ["10", "7"]),         # a subtraction, not a power: no "×"
    ("x = 5 - 3", ["5", "3"]),
    ("a - 2", ["2"]),
    ("1\u2009234 cells", ["1234"]),       # thin space groups thousands
    ("1 234 cells", ["1", "234"]),         # an ordinary space does not
    ("F(2,57)", ["2", "57"]),
    ("2·5", ["2.5"]),
    ("see 3 each", ["3"]),
    # review of #184
    ("3*10^-3", ["0.003"]),
    ("3.4\u22c510^-3", ["0.0034"]),
    ("5 x 10 - 3 = 47", ["5", "10", "3", "47"]),   # arithmetic with an ASCII minus is not a power
    ("p = 3 \u00d7 10 \u2212 7", ["3e-07"]),       # a true minus sign is a flattened superscript
    ("Fig 3 e-4", ["3", "4"]),                     # spaced e only after a decimal mantissa
    ("3 E-2 grade", ["3", "2"]),
    ("- 12 mice", ["12"]),                         # a list bullet, not a sign
    # a group of zeros never starts a thousands number: these are decimal commas, never 36, 250 or 1
    ("N = 1,234", ["1234"]),
    ("10,000 and 100,000", ["10000", "100000"]),
    ("−1,234.5", ["-1234.5"]),
]
DECIMAL_COMMAS = [  # printed, numbers read: the parts, never the thousands reading
    ("p = 0,036", ["0", "36"]),
    ("p = 0,836", ["0", "836"]),
    ("r = 0,250", ["0", "250"]),
    ("p = 0,001", ["0", "1"]),
    ("0\u2009250", ["0", "250"]),          # the same with a thin space
    ("00,123", ["0", "123"]),
    ("OR 0,750 (0,500–1,125)", ["0", "750", "0", "500", "1125"]),
]


class NumReadTest(unittest.TestCase):
    def test_forms(self):
        for printed, want in CASES:
            self.assertEqual(numread.numbers_in(printed), want, printed)

    def test_one_reader(self):
        self.assertIs(pkglib.number_tokens, numread.number_tokens)
        # the checks compute with the value verification reads
        for printed, want in CASES:
            v, _, _ = sc.parse_number(printed)
            self.assertAlmostEqual(v, float(want[0]), msg=printed)

    def test_a_zero_group_is_not_thousands(self):
        for printed, want in DECIMAL_COMMAS:
            self.assertEqual(numread.numbers_in(printed), want, printed)
            self.assertNotIn(float(want[1]), [n.value for n in numread.number_tokens(printed)][:1], printed)

    def test_checks_do_not_compute_with_part_of_a_decimal_comma(self):
        for text in ("p = 0,036", "p = 0,836", "r = 0,250", "0,750", "mean 1,5", "33,3%"):
            with self.assertRaises(ValueError, msg=text):
                sc.parse_number(text)
        # after "(" or "[" the comma separates a pair, and thousands groups still read whole
        self.assertEqual(sc.parse_number("F(2,57)")[0], 2.0)
        self.assertEqual(sc.parse_number("[0,100]")[0], 0.0)
        self.assertEqual(sc.parse_number("N = 1,234")[0], 1234.0)
        # a correct p printed with a decimal comma is neither a pass nor a decision error, on either side of .05
        self.assertTrue(sc.statcheck("t", 2.20, 28, None, "p = .036").passed)
        self.assertTrue(sc.statcheck("t", 0.20, 28, None, "p = .836").passed)
        for stat, p_text in ((2.20, "p = 0,036"), (0.20, "p = 0,836")):
            with self.assertRaises(ValueError, msg=p_text):
                sc.statcheck("t", stat, 28, None, p_text)
        with self.assertRaises(ValueError):
            sc.ci_p_coherence("0,750", "0,500", "1,125", "p = 0,160")
        with self.assertRaises(ValueError):
            sc.grim("0,55", 10)

    def test_units_follow_the_printed_precision(self):
        self.assertEqual(sc.decimals_of("3.88 e-3"), 5)
        self.assertEqual(sc.parse_p("p = 3 × 10 − 7")[1], 3e-07)
        lo, hi = sc.rounding_interval("n = − 1")
        self.assertEqual((lo, hi), (-1.5, -0.5))


if __name__ == "__main__":
    unittest.main()
