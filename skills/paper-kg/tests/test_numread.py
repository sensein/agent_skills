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

    def test_units_follow_the_printed_precision(self):
        self.assertEqual(sc.decimals_of("3.88 e-3"), 5)
        self.assertEqual(sc.parse_p("p = 3 × 10 − 7")[1], 3e-07)
        lo, hi = sc.rounding_interval("n = − 1")
        self.assertEqual((lo, hi), (-1.5, -0.5))


if __name__ == "__main__":
    unittest.main()
