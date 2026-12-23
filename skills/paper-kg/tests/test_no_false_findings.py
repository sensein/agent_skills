"""Two properties of the automatic text checks and of the statistics checks behind them, over generated statements.

Safety: a correct statement is never a failed check, however it is printed.
Sensitivity: the same statement with a planted error is a failed check, in every format the checks read.

A fixed seed generates the statements (test statistics with their exact p, counts with their percentage, estimates
with their interval), and each is printed in the formats papers use and set in a sentence with other numbers. Formats
are of two kinds, and each kind has its own contract:

  READ       decimal points, with the variations of sign, spacing and letter case below. A correct statement
             passes, and a planted error fails: no statement goes unread.
  NOT_READ   comma numbers (a decimal comma, a thousands separator). The checks do not read them, so there is no
             finding at all: not a failure, and not a pass computed from part of a number.

The planted errors are far outside rounding: a p on the other side of .05 (a true p < .009 printed as .250, a true
p > .31 printed as .010), a percentage 7.3 points off, an estimate outside its interval by most of its width.

Run: python -m unittest tests.test_no_false_findings -v   (from the skill directory)
"""
from __future__ import annotations

import math
import random
import sys
import unittest
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))

try:
    from scipy import stats as st
    HAVE_SCIPY = True
except ImportError:  # the statistics checks need scipy for an exact p
    HAVE_SCIPY = False

import run_checks  # noqa: E402
from checks import stats_core as sc  # noqa: E402

SEED = 20261223
N_CASES = 60
NBSP, THIN, MINUS = "\u00a0", "\u2009", "\u2212"

SENTENCES = [  # the statement alone, and set among other numbers
    "{x}.",
    "In Experiment 2 (N = 45, mean age 23.4 years), group A differed from group B, {x}, d = 0.72.",
    "Across the 3 sessions and 12 sites, the effect of condition was tested, {x}; see Table 2 and Figure 3B.",
    "After excluding 7 of the 120 participants, scores at 6 months were compared ({x}).",
]


# --------------------------------------------------------------------------- test statistics
def exact_p(test: str, stat: float, df1: int, df2: int | None) -> float:
    if test == "t":
        return float(2 * st.t.sf(abs(stat), df1))
    if test == "F":
        return float(st.f.sf(stat, df1, df2))
    if test == "chi2":
        return float(st.chi2.sf(stat, df1))
    if test == "z":
        return float(2 * st.norm.sf(abs(stat)))
    t = stat * math.sqrt(df1 / (1 - stat * stat))  # r, with df = n - 2
    return float(2 * st.t.sf(abs(t), df1))


def stat_cases(rng: random.Random, n: int) -> list[dict]:
    """Statistics printed to two decimals, with the p of the printed value. `regime` holds over the whole rounding
    interval of the printed statistic, so a planted p is wrong for every value the print can stand for."""
    out: list[dict] = []
    while len(out) < n:
        test = rng.choice(["t", "F", "chi2", "z", "r"])
        regime = rng.choice(["strong", "null", "mid"])
        target = {"strong": rng.uniform(1e-5, 0.008), "null": rng.uniform(0.32, 0.95),
                  "mid": rng.uniform(0.012, 0.28)}[regime]
        df1 = rng.randint(1, 4) if test in ("F", "chi2") else rng.randint(8, 120)
        df2 = rng.randint(12, 200) if test == "F" else None
        sign = rng.choice([1, 1, -1])
        if test == "t":
            stat = float(st.t.isf(target / 2, df1)) * sign
        elif test == "F":
            stat = float(st.f.isf(target, df1, df2))
        elif test == "chi2":
            stat = float(st.chi2.isf(target, df1))
        elif test == "z":
            stat = float(st.norm.isf(target / 2)) * sign
        else:
            t = float(st.t.isf(target / 2, df1))
            stat = t / math.sqrt(df1 + t * t) * sign
        printed = f"{stat:.2f}"
        v = abs(float(printed))
        if v < 0.01 or (test == "r" and v >= 0.99):
            continue
        p_small, p_large = exact_p(test, v + 0.005, df1, df2), exact_p(test, v - 0.005, df1, df2)
        if regime == "strong" and p_large >= 0.009:
            continue
        if regime == "null" and p_small <= 0.31:
            continue
        if regime == "mid" and not (0.011 < p_small and p_large < 0.29 and (p_large < 0.049 or p_small > 0.051)):
            continue
        out.append({"test": test, "df1": df1, "df2": df2, "stat": printed, "p": exact_p(test, float(printed), df1, df2),
                    "regime": regime})
    return out


def wrong_p(c: dict) -> float | None:
    return {"strong": 0.250, "null": 0.010}.get(c["regime"])  # "mid" cases have no planted error


def p_text(p: float, lead_zero: bool) -> str:
    if p < 0.001:
        return "< 0.001" if lead_zero else "< .001"
    s = f"{p:.3f}"
    if s == "1.000":
        s = "0.999"
    return "= " + (s if lead_zero else s[1:])


def stat_head(c: dict) -> str:
    return {"t": f"t({c['df1']})", "F": f"F({c['df1']}, {c['df2']})", "chi2": f"χ2({c['df1']})",
            "r": f"r({c['df1']})", "z": "z"}[c["test"]]


def print_stat(c: dict, fmt: str, p: float) -> str:
    h, s = stat_head(c), c["stat"]
    mag, neg = s.lstrip("-"), s.startswith("-")
    if fmt == "plain":
        return f"{h} = {s}, p {p_text(p, True)}"
    if fmt == "no_leading_zero":
        return f"{h} = {s}, p {p_text(p, False)}"
    if fmt == "unicode_minus":
        return f"{h} = {MINUS if neg else ''}{mag}, p {p_text(p, False)}"
    if fmt == "sign_set_apart":
        return f"{h} = {MINUS + ' ' if neg else ''}{mag}, p {p_text(p, False)}"
    if fmt == "no_break_space":
        return f"{h}{NBSP}={NBSP}{s},{NBSP}p{NBSP}{p_text(p, True).replace(' ', NBSP)}"
    if fmt == "thin_space":
        return f"{h}{THIN}={THIN}{s}, p{THIN}{p_text(p, True).replace(' ', THIN)}"
    if fmt == "no_space":
        return f"{h}={s},p{p_text(p, False).replace(' ', '')}"
    if fmt == "semicolon":
        return f"{h} = {s}; p {p_text(p, False)}"
    if fmt == "capital_P":
        return f"{h} = {s}, P {p_text(p, True)}"
    if fmt == "comma_in_p":
        return f"{h} = {s}, p {p_text(p, True).replace('.', ',')}"
    if fmt == "comma_throughout":
        return f"{h} = {s.replace('.', ',')}, p {p_text(p, True).replace('.', ',')}"
    raise KeyError(fmt)


STAT_READ = ["plain", "no_leading_zero", "unicode_minus", "sign_set_apart", "no_break_space", "thin_space", "no_space",
             "semicolon", "capital_P"]
STAT_NOT_READ = ["comma_in_p", "comma_throughout"]


# --------------------------------------------------------------------------- counts and percentages
def pct_cases(rng: random.Random, n: int) -> list[dict]:
    out = []
    for _ in range(n):
        total = rng.randint(12, 900)
        k = rng.randint(1, total - 1)
        out.append({"k": k, "n": total, "pct": 100 * k / total})
    return out


def wrong_pct(c: dict) -> float:
    return c["pct"] + 7.3 if c["pct"] + 7.3 < 99 else c["pct"] - 7.3


def print_pct(c: dict, fmt: str, pct: float) -> str:
    k, n, p1 = c["k"], c["n"], f"{pct:.1f}"
    if fmt == "slash":
        return f"{k}/{n} ({p1}%)"
    if fmt == "of":
        return f"{k} of {n} ({p1}%)"
    if fmt == "out_of":
        return f"{k} out of {n} ({p1}%)"
    if fmt == "percent_first":
        return f"{p1}% ({k}/{n})"
    if fmt == "space_before_percent":
        return f"{k}/{n} ({p1} %)"
    if fmt == "no_break_space":
        return f"{k}{NBSP}of{NBSP}{n} ({p1}{NBSP}%)"
    if fmt == "decimal_comma":
        return f"{k}/{n} ({p1.replace('.', ',')}%)"
    if fmt == "thousands_separator":  # the same proportion at a size that prints a separator in the count
        return f"{k * 1000:,} of {n * 1000} ({p1}%)"
    raise KeyError(fmt)


PCT_READ = ["slash", "of", "out_of", "percent_first", "space_before_percent", "no_break_space"]
PCT_NOT_READ = ["decimal_comma", "thousands_separator"]


# --------------------------------------------------------------------------- estimates and intervals
def ci_cases(rng: random.Random, n: int) -> list[dict]:
    out = []
    for i in range(n):
        kind = ("ratio", "difference", "large")[i % 3]
        if kind == "ratio":
            est = rng.uniform(0.3, 3.0)
            lo, hi, d = est * (1 - rng.uniform(0.05, 0.6)), est * (1 + rng.uniform(0.05, 0.6)), 2
        elif kind == "difference":
            est = rng.uniform(-5, 5)
            lo, hi, d = est - rng.uniform(0.2, 3), est + rng.uniform(0.2, 3), 2
        else:
            est = rng.uniform(1100, 9000)
            lo, hi, d = est - rng.uniform(60, 500), est + rng.uniform(60, 500), 0
        out.append({"est": est, "lo": lo, "hi": hi, "d": d, "kind": kind})
    return out


def wrong_est(c: dict) -> float:
    return c["hi"] + 0.75 * (c["hi"] - c["lo"]) + 10 ** -c["d"]


def print_ci(c: dict, fmt: str, est: float) -> str:
    d = c["d"]
    e, lo, hi = f"{est:.{d}f}", f"{c['lo']:.{d}f}", f"{c['hi']:.{d}f}"
    if fmt == "parentheses":
        return f"estimate {e} (95% CI {lo} to {hi})"
    if fmt == "en_dash":
        return f"estimate {e} (95% CI {lo}–{hi})"
    if fmt == "brackets":
        return f"estimate {e}, 95% CI [{lo}, {hi}]"
    if fmt == "brackets_no_space":
        return f"estimate {e}, 95% CI [{lo},{hi}]"
    if fmt == "colon":
        return f"estimate {e} (95% CI: {lo} to {hi})"
    if fmt == "unicode_minus":
        return f"estimate {e} (95% CI {lo} to {hi})".replace("-", MINUS)
    if fmt == "equals":
        return f"estimate = {e} (95% CI = {lo} to {hi})"
    if fmt == "confidence_interval_spelled":
        return f"estimate {e} (95% confidence interval {lo} to {hi})"
    if fmt == "semicolon":
        return f"estimate {e}; 95% CI {lo} to {hi}"
    if fmt == "decimal_comma":
        return f"estimate {e} (95% CI {lo} to {hi})".replace(".", ",")
    if fmt == "thousands_separator":
        return f"estimate {est:,.{d}f} (95% CI {c['lo']:,.{d}f} to {c['hi']:,.{d}f})"
    raise KeyError(fmt)


# an en dash between two negative bounds cannot be told from a sign: negative intervals print with "to"
CI_READ = ["parentheses", "brackets", "brackets_no_space", "colon", "unicode_minus", "equals",
           "confidence_interval_spelled", "semicolon"]
CI_READ_POSITIVE_ONLY = ["en_dash"]
CI_NOT_READ = ["decimal_comma", "thousands_separator"]

FAMILIES = {
    # check id, cases, printer, planted error, formats read, formats read for some cases, formats not read
    "statcheck": ("statcheck", stat_cases, print_stat, wrong_p, lambda c: c["p"], STAT_READ, [], STAT_NOT_READ),
    "percent": ("percent_from_counts", pct_cases, print_pct, wrong_pct, lambda c: c["pct"], PCT_READ, [], PCT_NOT_READ),
    "interval": ("ci_contains_estimate", ci_cases, print_ci, wrong_est, lambda c: c["est"], CI_READ,
                 CI_READ_POSITIVE_ONLY, CI_NOT_READ),
}


def outcome(text: str, check: str) -> tuple[str, list[str]]:
    """What the automatic text checks make of one sentence: this check's result (pass, fail, not_checkable, or
    unread when it gives no finding), and any other check that failed on the sentence."""
    em = run_checks.Emitter(emit_passes=True)
    block = {"block_id": "jats:b0", "text": text, "section_path": "Results", "section_role": "results"}
    run_checks.auto_text_checks([block], {}, em)

    def kind(f: dict) -> str:
        if f["finding_status"] == "not_checkable":
            return "not_checkable"
        return "pass" if f["finding_type"] == "check_passed" else "fail"

    mine = [kind(f) for f in em.findings if f["check_id"] == check]
    others = [f["check_id"] for f in em.findings if f["check_id"] != check and kind(f) == "fail"]
    return (("fail" if "fail" in mine else mine[0]) if mine else "unread"), others


def tally(family: str, fmt: str, planted: bool, keep=lambda c: True) -> tuple[Counter, list[str]]:
    """Outcomes of one family's cases printed in one format; with `planted`, each carries its planted error."""
    check, make, show, wrong, true_value, *_ = FAMILIES[family]
    counts: Counter = Counter()
    strays: list[str] = []
    for i, c in enumerate(make(random.Random(SEED), N_CASES)):
        value = wrong(c) if planted else true_value(c)
        if value is None or not keep(c):
            continue
        text = SENTENCES[i % len(SENTENCES)].format(x=show(c, fmt, value))
        result, others = outcome(text, check)
        counts[result] += 1
        strays += [f"{o}: {text}" for o in others]
    return counts, strays


def has_comma_number(family: str, fmt: str):
    """Cases whose print in a comma format differs from their print with decimal points (an integer has no decimal
    comma, and a value below 1,000 has no thousands separator)."""
    _, _, show, _, true_value, read, *_ = FAMILIES[family]
    return lambda c: show(c, fmt, true_value(c)) != show(c, read[0], true_value(c))


@unittest.skipUnless(HAVE_SCIPY, "scipy not installed")
class NoFalseFindingsTest(unittest.TestCase):
    def test_formats_read_pass_correct_statements_and_fail_planted_errors(self):
        for family, spec in FAMILIES.items():
            read, read_positive = spec[5], spec[6]
            for fmt in read + read_positive:
                keep = (lambda c: c["lo"] > 0) if fmt in read_positive else (lambda c: True)
                with self.subTest(family=family, format=fmt):
                    true, strays = tally(family, fmt, planted=False, keep=keep)
                    self.assertGreater(true["pass"], 0)
                    self.assertEqual(dict(true), {"pass": true["pass"]}, "a correct statement must pass")
                    self.assertEqual(strays, [], "no other check may fail on a correct statement")
                    wrong, _ = tally(family, fmt, planted=True, keep=keep)
                    self.assertGreater(wrong["fail"], 0)
                    self.assertEqual(dict(wrong), {"fail": wrong["fail"]}, "a planted error must fail")

    def test_comma_numbers_give_no_finding(self):
        for family, spec in FAMILIES.items():
            for fmt in spec[7]:
                keep = has_comma_number(family, fmt)
                for planted in (False, True):
                    with self.subTest(family=family, format=fmt, planted=planted):
                        counts, strays = tally(family, fmt, planted=planted, keep=keep)
                        self.assertGreater(counts["unread"], 0)
                        self.assertEqual(dict(counts), {"unread": counts["unread"]},
                                         "a comma number is not read: no failure, and no pass from part of a number")
                        self.assertEqual(strays, [])

    def test_requested_checks_reject_a_decimal_comma_and_read_the_rest(self):
        # the same p texts given to the check a request runs: the formats read compute, a decimal comma is refused
        cases = [c for c in stat_cases(random.Random(SEED), N_CASES) if wrong_p(c) is not None]
        for c in cases:
            args = (c["test"], float(c["stat"]), c["df1"], c["df2"])
            for lead_zero in (True, False):
                self.assertTrue(sc.statcheck(*args, "p " + p_text(c["p"], lead_zero)).passed, c)
                self.assertFalse(sc.statcheck(*args, "p " + p_text(wrong_p(c), lead_zero)).passed, c)
            for value in (c["p"], wrong_p(c)):
                text = "p " + p_text(value, True)
                if "," not in text.replace(".", ","):
                    continue
                with self.assertRaises(ValueError, msg=text):
                    sc.statcheck(*args, text.replace(".", ","))


def table() -> str:
    """The outcome counts per family and format, for a reader: python tests/test_no_false_findings.py --table"""
    rows = [f"{'family':10} {'format':28} | correct: pass fail n/c unread | planted: fail pass n/c unread"]
    for family, spec in FAMILIES.items():
        for fmt in spec[5] + spec[6] + spec[7]:
            keep = (lambda c: c["lo"] > 0) if fmt in spec[6] else has_comma_number(family, fmt) if fmt in spec[7] \
                else (lambda c: True)
            a, _ = tally(family, fmt, False, keep)
            b, _ = tally(family, fmt, True, keep)
            rows.append(f"{family:10} {fmt:28} | {a['pass']:13} {a['fail']:4} {a['not_checkable']:3} {a['unread']:6} | "
                        f"{b['fail']:13} {b['pass']:4} {b['not_checkable']:3} {b['unread']:6}")
    return "\n".join(rows)


if __name__ == "__main__":
    if "--table" in sys.argv:
        print(table())
    else:
        unittest.main()
