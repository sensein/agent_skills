"""Deterministic, rounding-aware consistency checks for numbers reported in papers.

Every check returns a :class:`CheckResult`. ``passed`` is ``True`` (consistent),
``False`` (inconsistent) or ``None`` (not checkable: insufficient inputs, out of
domain, or the test is uninformative). Reported numbers are taken as text where
their printed precision matters, so the tolerance can follow the last printed
digit: a value printed as ``12.3`` is consistent with any true value in
``[12.25, 12.35]`` (rounding) or ``[12.3, 12.4)`` (truncation).

Nothing here is specific to a paper or a domain. Standard library + numpy;
scipy is imported lazily by the checks that need it.
"""
from __future__ import annotations

import json
import math
import re
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Sequence

import numpy as np



def _load_numread():
    """The skill's number reader, loaded by path: putting scripts/ on sys.path would let its other modules
    (coverage, status, merge, ...) shadow a host program's."""
    import importlib.util

    mod = sys.modules.get("numread")
    if mod is not None and Path(getattr(mod, "__file__", "")).resolve() == Path(__file__).resolve().parents[1] / "numread.py":
        return mod
    spec = importlib.util.spec_from_file_location("paperkg_numread", Path(__file__).resolve().parents[1] / "numread.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


number_tokens = _load_numread().number_tokens  # one number reader for quotes and checks

__all__ = [
    "CheckResult",
    "parse_number",
    "decimals_of",
    "rounding_interval",
    "truncation_interval",
    "parse_p",
    "percent_from_counts",
    "parts_sum_to_whole",
    "percents_sum",
    "grim",
    "mean_sd_plausibility",
    "statcheck",
    "p_from_z",
    "effect_size_p_coherence",
    "ci_contains_estimate",
    "ci_p_coherence",
    "confusion_matrix_feasibility",
    "auc_ci_plausibility",
    "sampling_nyquist",
    "duration_frames_rate",
    "differential_exclusion",
    "group_balance_categorical",
    "group_balance_continuous",
    "t_from_summary",
    "multiplicity_count",
    "decimal_precision",
    "log_ratio_worked_example",
]

_EPS = 1e-9
_ITER_BUDGET = 2_000_000
_ALPHA = 0.05


# --------------------------------------------------------------------------- #
# Result type
# --------------------------------------------------------------------------- #
def _jsonable(obj: Any) -> Any:
    """Convert numpy scalars, tuples, and non-finite floats into JSON-safe values."""
    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, np.generic):
        obj = obj.item()
    if isinstance(obj, np.ndarray):
        return [_jsonable(v) for v in obj.tolist()]
    if isinstance(obj, float) and not math.isfinite(obj):
        return "nan" if math.isnan(obj) else ("inf" if obj > 0 else "-inf")
    return obj


@dataclass
class CheckResult:
    """Outcome of one consistency check (passed=None means not checkable)."""

    passed: bool | None
    expected: str
    observed: str
    formula: str
    tolerance: str
    inputs: dict = field(default_factory=dict)
    note: str = ""

    def to_dict(self) -> dict:
        """Return a JSON-serializable dict."""
        d = asdict(self)
        d["inputs"] = _jsonable(d["inputs"])
        return d


def _na(expected: str, observed: str, formula: str, inputs: dict, note: str) -> CheckResult:
    return CheckResult(None, expected, observed, formula, "n/a", inputs, note)


# --------------------------------------------------------------------------- #
# Number parsing and rounding helpers
# --------------------------------------------------------------------------- #
def _fmt(x: float, sig: int = 4) -> str:
    if x is None:
        return "None"
    if isinstance(x, float) and not math.isfinite(x):
        return str(x)
    return f"{x:.{sig}g}"


def _fmt_p(p: float) -> str:
    if p < 1e-4:
        return f"{p:.2e}"
    return f"{p:.4f}"


def parse_number(text: str | float | int) -> tuple[float, float, bool]:
    """Parse a printed number; return (value, unit of last digit, is_percent).

    Reads with the reader quote verification uses (numread.py), so a value a check computes with is the value
    that verified: "12.3", ".036", "72.4%", "1,234", "−0.5", "n = − 1", "p < .001", "1.2e-5", "3.88 e-3",
    "3.4 x 10^-3", "1.2 × 10 − 5", "1.2 × 10⁻⁵". The unit is 10**-decimals (scaled by the exponent).
    A decimal comma ("0,036") raises ValueError: its parts are not the printed value.
    """
    if isinstance(text, (int, float, np.integer, np.floating)) and not isinstance(text, bool):
        text = repr(float(text)) if isinstance(text, (float, np.floating)) else str(int(text))
    s = str(text).strip()
    toks = number_tokens(s, words=False)
    if not toks:
        raise ValueError(f"no number found in {text!r}")
    n = toks[0]
    if re.match(r",\d", s[n.end:]) and not re.search(r"[(\[]\s*$", s[:n.start]):
        # "0,036", "1,5": a decimal comma (after "(" or "[" the comma separates a pair, as in the reader). The reader
        # gives its parts (0 and 36), and neither is the printed value, so a check must not compute with one of them:
        # the request is rejected, never passed or failed.
        raise ValueError(f"decimal comma in {text!r}: give the value with a decimal point")
    return n.value, n.unit, "%" in s


def decimals_of(text: str) -> int:
    """Number of printed decimal places (exponent-adjusted: "1.2e-3" -> 4)."""
    _, unit, _ = parse_number(text)
    return int(round(-math.log10(unit)))


def rounding_interval(text: str) -> tuple[float, float]:
    """Interval of true values that round to the printed number: [x - u/2, x + u/2]."""
    v, unit, _ = parse_number(text)
    return v - unit / 2.0, v + unit / 2.0


def truncation_interval(text: str) -> tuple[float, float]:
    """Interval of true values that truncate (toward zero) to the printed number."""
    v, unit, _ = parse_number(text)
    return (v, v + unit) if v >= 0 else (v - unit, v)


def _in(x: float, lo: float, hi: float) -> bool:
    tol = _EPS * max(1.0, abs(lo), abs(hi))
    return lo - tol <= x <= hi + tol


def _as_proportion_interval(text: str) -> tuple[float, float, float]:
    """Interval of a metric printed as percent ("72.4%", "72.4") or proportion ("0.724")."""
    v, unit, is_pct = parse_number(text)
    if is_pct or v > 1.0:
        v, unit = v / 100.0, unit / 100.0
    return v, v - unit / 2.0, v + unit / 2.0


def _interval_any(x: float | str) -> tuple[float, float, float]:
    """(value, lo, hi) for text (rounding interval) or a float (printed repr precision)."""
    v, unit, _ = parse_number(x)
    return v, v - unit / 2.0, v + unit / 2.0


_CMP_MAP = {"<": "lt", "≤": "le", "<=": "le", ">": "gt", "≥": "ge", ">=": "ge", "=": "eq"}


def parse_p(text: str, comparator: str = "eq") -> tuple[str, float, float, float]:
    """Parse a reported p ("p < .001", ".036"); return (comparator, value, lo, hi).

    A comparator printed in the text overrides the argument. lo/hi is the
    rounding interval of the printed value (clipped at 0).
    """
    s = str(text).strip()
    m = re.search(r"(<=|>=|≤|≥|<|>|=)", s)
    if m:
        comparator = _CMP_MAP[m.group(1)]
    v, unit, _ = parse_number(s)
    return comparator, v, max(0.0, v - unit / 2.0), v + unit / 2.0


def _scipy_stats():
    try:
        from scipy import stats
    except ImportError as exc:  # pragma: no cover - depends on environment
        raise ImportError(
            "this check needs scipy; install it with `pip install scipy`"
        ) from exc
    return stats


def _compare_p(p_lo: float, p_hi: float, p_point: float, reported_text: str,
               comparator: str) -> tuple[bool | None, str, str, str]:
    """Compare a recomputed p interval with a reported p; return (passed, tol, cmp, decision_note)."""
    cmp_, rv, rlo, rhi = parse_p(reported_text, comparator)
    if cmp_ == "eq":
        passed = not (p_hi < rlo - _EPS or p_lo > rhi + _EPS)
        tol = f"reported p rounding interval [{_fmt_p(rlo)}, {_fmt_p(rhi)}]"
        reported_sig = rv <= _ALPHA
    elif cmp_ == "lt":
        passed = p_lo < rv + _EPS
        tol = f"some recomputed p in [{_fmt_p(p_lo)}, {_fmt_p(p_hi)}] must be < {rv:g}"
        reported_sig = rv <= _ALPHA
    elif cmp_ == "le":
        passed = p_lo <= rv + _EPS
        tol = f"some recomputed p in [{_fmt_p(p_lo)}, {_fmt_p(p_hi)}] must be <= {rv:g}"
        reported_sig = rv <= _ALPHA
    elif cmp_ in ("gt", "ge"):
        passed = p_hi > rv - _EPS if cmp_ == "gt" else p_hi >= rv - _EPS
        tol = f"some recomputed p in [{_fmt_p(p_lo)}, {_fmt_p(p_hi)}] must be > {rv:g}"
        # "p > .05" claims non-significance; "p > .01" says nothing about .05
        reported_sig = False if rv >= _ALPHA else None
    else:
        raise ValueError(f"unknown comparator {comparator!r}")
    note = ""
    computed_sig = p_point <= _ALPHA
    if not passed and reported_sig is not None and reported_sig != computed_sig:
        note = ("decision error: recomputed p and reported p fall on different sides "
                f"of {_ALPHA:g}")
    return passed, tol, cmp_, note


# --------------------------------------------------------------------------- #
# 1-3. Counts, percentages, sums
# --------------------------------------------------------------------------- #
def percent_from_counts(count: int, denominator: int, reported_percent_text: str) -> CheckResult:
    """Check a printed percentage against count/denominator; formula 100*count/denominator."""
    formula = "100 * count / denominator"
    inputs = {"count": count, "denominator": denominator, "reported": reported_percent_text}
    if denominator <= 0 or count < 0:
        return _na("n/a", reported_percent_text, formula, inputs, "denominator must be > 0 and count >= 0")
    pct = 100.0 * count / denominator
    v, unit, _ = parse_number(reported_percent_text)
    r_lo, r_hi = v - unit / 2, v + unit / 2
    t_lo, t_hi = truncation_interval(reported_percent_text)
    by_round = _in(pct, r_lo, r_hi)
    by_trunc = t_lo - _EPS * unit <= pct < t_hi - _EPS * unit
    note = ""
    if by_round:
        passed = True
    elif by_trunc:
        passed = True
        note = "consistent with truncation, not rounding"
    else:
        passed = False
        dec = decimals_of(reported_percent_text)
        note = f"expected {pct:.{max(dec, 0)}f}% when rounded to {dec} decimals"
    return CheckResult(passed, f"{pct:.6g}%", reported_percent_text, formula,
                       f"rounding [{r_lo:.6g}, {r_hi:.6g}]; truncation [{t_lo:.6g}, {t_hi:.6g})",
                       inputs, note)


def parts_sum_to_whole(parts: list[int], whole: int) -> CheckResult:
    """Check that integer parts add up to the stated whole; formula sum(parts) == whole."""
    s = int(sum(parts))
    passed = s == int(whole)
    note = "" if passed else f"difference {s - int(whole):+d}"
    return CheckResult(passed, str(whole), str(s), "sum(parts) == whole", "exact (integers)",
                       {"parts": list(parts), "whole": whole}, note)


def percents_sum(percent_texts: list[str], target: float = 100.0) -> CheckResult:
    """Check printed percentages sum to target; tolerance = sum of half-units of last digits."""
    vals, half = [], 0.0
    for t in percent_texts:
        v, unit, _ = parse_number(t)
        vals.append(v)
        half += unit / 2.0
    s = sum(vals)
    passed = abs(s - target) <= half + _EPS
    note = "" if passed else f"off by {s - target:+.6g}, beyond rounding tolerance {half:.6g}"
    return CheckResult(passed, f"{target:g}", f"{s:.6g}", "sum(percent_i) == target",
                       f"+/- {half:.6g} (sum of half-units of the last printed digit)",
                       {"percent_texts": list(percent_texts), "target": target}, note)


# --------------------------------------------------------------------------- #
# 4-5. GRIM, mean/SD plausibility
# --------------------------------------------------------------------------- #
def grim(mean_text: str, n: int, items: int = 1) -> CheckResult:
    """GRIM test (Brown & Heathers 2017): mean of integer data must equal k/(n*items) for integer k."""
    formula = "exists integer k: round(k / (n*items), d) == reported mean"
    inputs = {"mean_text": mean_text, "n": n, "items": items}
    d = decimals_of(mean_text)
    N = int(n) * int(items)
    if N <= 0:
        return _na("n/a", mean_text, formula, inputs, "n*items must be > 0")
    if d <= 0 or N >= 10 ** d:
        return _na("n/a", mean_text, formula, inputs,
                   f"uninformative: n*items={N} >= 10^{d}; every mean is attainable")
    v, unit, _ = parse_number(mean_text)
    lo, hi = v - unit / 2, v + unit / 2
    tlo, thi = truncation_interval(mean_text)
    center = v * N
    cands = range(math.floor(center) - 2, math.ceil(center) + 3)
    round_hits = [k for k in cands if _in(k / N, lo, hi)]
    trunc_hits = [k for k in cands if tlo - _EPS * unit <= k / N < thi - _EPS * unit]
    nearest = min(cands, key=lambda k: abs(k / N - v))
    note = ""
    if round_hits:
        passed = True
        obs = f"{round_hits[0]}/{N} = {round_hits[0] / N:.{d + 2}f}"
    elif trunc_hits:
        passed = True
        obs = f"{trunc_hits[0]}/{N} = {trunc_hits[0] / N:.{d + 2}f}"
        note = "consistent with truncation, not rounding"
    else:
        passed = False
        below = math.floor(center)
        obs = (f"nearest attainable means: {below}/{N} = {below / N:.{d + 2}f}, "
               f"{below + 1}/{N} = {(below + 1) / N:.{d + 2}f}")
        note = f"mean {mean_text} is not attainable with {N} integer responses"
    return CheckResult(passed, f"a multiple of 1/{N} within [{lo:.{d + 1}f}, {hi:.{d + 1}f}]",
                       obs, formula, f"rounding interval half-width {unit / 2:g}",
                       {**inputs, "nearest_k": nearest}, note)


def mean_sd_plausibility(mean: float, sd: float, n: int, lo: float | None = None,
                         hi: float | None = None, sd_text: str | None = None) -> CheckResult:
    """Check SD sign, zero SD, mean within bounds, and max SD for a bounded scale.

    Max SD: sd <= sqrt(n/(n-1)) * sqrt((mean - lo) * (hi - mean)).
    """
    formula = "sd >= 0; lo <= mean <= hi; sd <= sqrt(n/(n-1)) * sqrt((mean-lo)*(hi-mean))"
    inputs = {"mean": mean, "sd": sd, "n": n, "lo": lo, "hi": hi, "sd_text": sd_text}
    problems: list[str] = []
    sd_low = sd
    if sd_text is not None:
        sd_low = rounding_interval(sd_text)[0]
    expected = "sd >= 0"
    observed = f"sd={_fmt(sd)}"
    if sd < 0:
        problems.append("negative SD")
    elif sd == 0 and n > 1:
        problems.append("zero SD: all values identical, or n=1 mislabeled")
    if n is not None and n <= 1 and sd > 0:
        problems.append("SD reported with n<=1 (undefined sample SD)")
    tol = "exact"
    if lo is not None and hi is not None:
        if not (lo <= mean <= hi):
            problems.append(f"mean {mean:g} outside scale bounds [{lo:g}, {hi:g}]")
        elif n > 1:
            max_sd = math.sqrt(n / (n - 1)) * math.sqrt((mean - lo) * (hi - mean))
            expected = f"0 <= sd <= {max_sd:.4g} (max for bounded scale)"
            tol = ("sd compared at the low end of its rounding interval" if sd_text
                   else "exact")
            if sd_low > max_sd + _EPS:
                problems.append(f"SD {sd:g} exceeds the maximum possible {max_sd:.4g} for "
                                f"values in [{lo:g}, {hi:g}] with mean {mean:g}")
    elif lo is not None and mean < lo:
        problems.append(f"mean {mean:g} below lower bound {lo:g}")
    elif hi is not None and mean > hi:
        problems.append(f"mean {mean:g} above upper bound {hi:g}")
    passed = not problems
    return CheckResult(passed, expected, observed, formula, tol, inputs, "; ".join(problems))


# --------------------------------------------------------------------------- #
# 6-7. statcheck, effect size vs p
# --------------------------------------------------------------------------- #
def _p_of(test: str, stat: float, df1: float | None, df2: float | None, two_sided: bool) -> float:
    st = _scipy_stats()
    t = test.lower()
    if t == "t":
        p = st.t.sf(abs(stat), df1)
        return float(2 * p if two_sided else p)
    if t == "z":
        p = st.norm.sf(abs(stat))
        return float(2 * p if two_sided else p)
    if t == "r":
        if abs(stat) >= 1:
            return 0.0
        tv = stat * math.sqrt(df1 / (1 - stat * stat))
        p = st.t.sf(abs(tv), df1)
        return float(2 * p if two_sided else p)
    if t == "f":
        return float(st.f.sf(stat, df1, df2))
    if t in ("chi2", "chisq", "x2"):
        return float(st.chi2.sf(stat, df1))
    raise ValueError(f"unsupported test {test!r}")


def statcheck(test: str, stat: float, df1: float | None, df2: float | None,
              reported_p_text: str, comparator: str = "eq", two_sided: bool = True,
              stat_text: str | None = None) -> CheckResult:
    """Recompute p from a test statistic and compare with the reported p (statcheck-style).

    t: p = 2*sf(|t|, df1); z: 2*sf(|z|); F: sf(F, df1, df2); chi2: sf(x, df1);
    r: t = r*sqrt(df1/(1-r^2)) with df1 = n-2. The statistic's printed precision
    (stat_text, else repr(stat)) gives a p interval.
    """
    t = test.lower()
    formulas = {
        "t": "p = 2*P(T_df1 > |t|)" if two_sided else "p = P(T_df1 > |t|)",
        "z": "p = 2*P(Z > |z|)" if two_sided else "p = P(Z > |z|)",
        "r": "t = r*sqrt(df/(1-r^2)), p = 2*P(T_df > |t|)",
        "f": "p = P(F_{df1,df2} > F)",
        "chi2": "p = P(chi2_df1 > x)",
    }
    formula = formulas.get("chi2" if t in ("chisq", "x2") else t, "?")
    inputs = {"test": test, "stat": stat, "df1": df1, "df2": df2, "reported_p": reported_p_text,
              "comparator": comparator, "two_sided": two_sided, "stat_text": stat_text}
    if t not in ("t", "z", "r", "f", "chi2", "chisq", "x2"):
        return _na("n/a", reported_p_text, formula, inputs, f"unsupported test {test!r}")
    if t in ("t", "r", "chi2", "chisq", "x2", "f") and (df1 is None or df1 <= 0):
        return _na("n/a", reported_p_text, formula, inputs, "df1 required")
    if t == "f" and (df2 is None or df2 <= 0):
        return _na("n/a", reported_p_text, formula, inputs, "df2 required for F")
    _, s_lo, s_hi = _interval_any(stat_text if stat_text is not None else stat)
    p_point = _p_of(t, stat, df1, df2, two_sided)
    ps = [_p_of(t, x, df1, df2, two_sided) for x in (s_lo, s_hi)]
    if t in ("t", "z", "r") and s_lo < 0 < s_hi:
        ps.append(1.0)
    p_lo, p_hi = min(ps + [p_point]), max(ps + [p_point])
    passed, tol, cmp_, dnote = _compare_p(p_lo, p_hi, p_point, reported_p_text, comparator)
    tol += f"; statistic rounding [{s_lo:.6g}, {s_hi:.6g}]"
    note = dnote
    if passed and not two_sided and t in ("t", "z", "r"):
        note = "one-sided p assumed"
    elif not passed and two_sided and t in ("t", "z", "r"):
        alt_p = p_point / 2
        alt_pass, *_ = _compare_p(p_lo / 2, p_hi / 2, alt_p, reported_p_text, comparator)
        if alt_pass:
            note = (note + "; " if note else "") + "consistent with a one-sided p"
    return CheckResult(passed, f"p = {_fmt_p(p_point)} (range {_fmt_p(p_lo)}-{_fmt_p(p_hi)})",
                       f"p {cmp_} {reported_p_text}", formula, tol, inputs, note)


def p_from_z(z: float) -> float:
    """Two-sided normal p for a z statistic; formula p = erfc(|z|/sqrt(2))."""
    return math.erfc(abs(z) / math.sqrt(2.0))


def _p_rank_biserial(r: float, n1: int, n2: int) -> float:
    sigma = math.sqrt(n1 * n2 * (n1 + n2 + 1) / 12.0)
    return p_from_z(abs(r) * n1 * n2 / 2.0 / sigma)


def _p_r_sqrtn(r: float, n1: int, n2: int) -> float:
    return p_from_z(r * math.sqrt(n1 + n2))


def _p_cohens_d(d: float, n1: int, n2: int) -> float:
    st = _scipy_stats()
    tval = d * math.sqrt(n1 * n2 / (n1 + n2))
    return float(2 * st.t.sf(abs(tval), n1 + n2 - 2))


_EFFECT_DEFS = {
    "rank_biserial": (_p_rank_biserial,
                      "U = n1*n2*(1-r)/2; z = (U - n1*n2/2)/sqrt(n1*n2*(n1+n2+1)/12); p = 2*P(Z>|z|)"),
    "r_z_over_sqrtN": (_p_r_sqrtn, "z = r*sqrt(n1+n2); p = 2*P(Z>|z|)"),
    "cohens_d": (_p_cohens_d, "t = d*sqrt(n1*n2/(n1+n2)), df = n1+n2-2; p = 2*P(T>|t|)"),
}


def effect_size_p_coherence(effect_r_text: str, n1: int, n2: int, reported_p_text: str,
                            comparator: str = "eq", definition: str = "unknown") -> CheckResult:
    """Check that an effect size, group sizes and a reported p cohere under a stated definition.

    Definitions: rank_biserial (Mann-Whitney, normal approx, no tie correction),
    r_z_over_sqrtN (z = r*sqrt(N)), cohens_d (two-sample t), unknown (both r forms).
    """
    inputs = {"effect_text": effect_r_text, "n1": n1, "n2": n2, "reported_p": reported_p_text,
              "comparator": comparator, "definition": definition}
    if n1 <= 0 or n2 <= 0:
        return _na("n/a", reported_p_text, "", inputs, "group sizes must be > 0")
    v, e_lo, e_hi = _interval_any(effect_r_text)

    def one(defn: str) -> tuple[bool | None, float, float, float, str, str, str]:
        fn, form = _EFFECT_DEFS[defn]
        pts = [fn(x, n1, n2) for x in (e_lo, e_hi)]
        if e_lo < 0 < e_hi:
            pts.append(1.0)
        p_pt = fn(v, n1, n2)
        lo_, hi_ = min(pts + [p_pt]), max(pts + [p_pt])
        ok, tol, _, dn = _compare_p(lo_, hi_, p_pt, reported_p_text, comparator)
        return ok, p_pt, lo_, hi_, form, tol, dn

    if definition in _EFFECT_DEFS:
        ok, p_pt, lo_, hi_, form, tol, dn = one(definition)
        note = dn
        if definition == "rank_biserial":
            note = (note + "; " if note else "") + "normal approximation without tie correction"
        return CheckResult(ok, f"p = {_fmt_p(p_pt)} (range {_fmt_p(lo_)}-{_fmt_p(hi_)})",
                           f"p {reported_p_text}", form,
                           tol + f"; effect rounding [{e_lo:.6g}, {e_hi:.6g}]", inputs, note)
    if definition != "unknown":
        raise ValueError(f"unknown definition {definition!r}")
    a = one("rank_biserial")
    b = one("r_z_over_sqrtN")
    passed = a[0] if a[0] == b[0] else None
    observed = (f"rank_biserial: p = {_fmt_p(a[1])} (range {_fmt_p(a[2])}-{_fmt_p(a[3])}), "
                f"{'consistent' if a[0] else 'inconsistent'}; "
                f"r_z_over_sqrtN: p = {_fmt_p(b[1])} (range {_fmt_p(b[2])}-{_fmt_p(b[3])}), "
                f"{'consistent' if b[0] else 'inconsistent'}")
    note = "effect-size definition unstated; result depends on definition"
    if passed is not None:
        note = "effect-size definition unstated; both definitions agree"
    note += "; rank-biserial uses the normal approximation without tie correction"
    return CheckResult(passed, f"p {reported_p_text}", observed,
                       f"rank_biserial: {a[4]} | r_z_over_sqrtN: {b[4]}",
                       f"effect rounding [{e_lo:.6g}, {e_hi:.6g}]", inputs, note)


# --------------------------------------------------------------------------- #
# 8-9. Confidence intervals
# --------------------------------------------------------------------------- #
def ci_contains_estimate(estimate: float, lo: float, hi: float) -> CheckResult:
    """Check the point estimate lies within its CI; formula lo <= estimate <= hi."""
    inputs = {"estimate": estimate, "lo": lo, "hi": hi}
    if lo > hi:
        return CheckResult(False, "lo <= hi", f"[{lo:g}, {hi:g}]", "lo <= estimate <= hi", "exact",
                           inputs, "CI bounds reversed")
    passed = lo <= estimate <= hi
    return CheckResult(passed, f"[{lo:g}, {hi:g}]", f"{estimate:g}", "lo <= estimate <= hi", "exact",
                       inputs, "" if passed else "estimate outside its confidence interval")


def ci_p_coherence(estimate: float | str, lo: float | str, hi: float | str, reported_p_text: str,
                   comparator: str = "eq", scale: str = "linear", level: float = 0.95) -> CheckResult:
    """Recompute p from an estimate and its CI (Altman & Bland) and compare with reported p.

    linear: SE = (hi-lo)/(2*z_crit), z = est/SE; log (OR/HR/RR): same on ln scale.
    The p range spans the rounding intervals of estimate and both bounds.
    """
    formula = ("SE = (ln hi - ln lo)/(2*z_crit); z = ln(est)/SE; p = 2*P(Z>|z|)" if scale == "log"
               else "SE = (hi - lo)/(2*z_crit); z = est/SE; p = 2*P(Z>|z|)")
    inputs = {"estimate": estimate, "lo": lo, "hi": hi, "reported_p": reported_p_text,
              "comparator": comparator, "scale": scale, "level": level}
    ev, elo, ehi = _interval_any(estimate)
    lv, llo, lhi = _interval_any(lo)
    hv, hlo, hhi = _interval_any(hi)
    zc = _norm_ppf(0.5 + level / 2.0)

    def pval(e: float, l: float, h: float) -> float | None:
        if scale == "log":
            if min(e, l, h) <= 0:
                return None
            e, l, h = math.log(e), math.log(l), math.log(h)
        if h <= l:
            return None
        se = (h - l) / (2 * zc)
        return p_from_z(e / se)

    p_pt = pval(ev, lv, hv)
    if p_pt is None:
        return _na("n/a", reported_p_text, formula, inputs,
                   "need lo < hi (and positive values on log scale)")
    corners = [pval(e, l, h) for e in (elo, ehi) for l in (llo, lhi) for h in (hlo, hhi)]
    corners = [c for c in corners if c is not None] + [p_pt]
    # if the estimate interval straddles the null, p can reach 1
    null = 0.0
    if (scale == "log" and elo <= 1 <= ehi) or (scale != "log" and elo <= null <= ehi):
        corners.append(1.0)
    p_lo, p_hi = min(corners), max(corners)
    passed, tol, cmp_, dn = _compare_p(p_lo, p_hi, p_pt, reported_p_text, comparator)
    note = dn
    return CheckResult(passed, f"p = {_fmt_p(p_pt)} (range {_fmt_p(p_lo)}-{_fmt_p(p_hi)})",
                       f"p {reported_p_text}", formula,
                       tol + "; range spans rounding of estimate and CI bounds", inputs, note)


def _norm_ppf(q: float) -> float:
    """Normal quantile via bisection on erfc (no scipy needed)."""
    lo, hi = -40.0, 40.0
    for _ in range(200):
        mid = (lo + hi) / 2
        if 0.5 * math.erfc(-mid / math.sqrt(2)) < q:
            lo = mid
        else:
            hi = mid
    return (lo + hi) / 2


# --------------------------------------------------------------------------- #
# 10. Confusion matrix feasibility
# --------------------------------------------------------------------------- #
_METRIC_NAMES = ("accuracy", "precision", "recall", "specificity", "f1")


def _metric_values(tp, fn, fp, tn):
    """Vectorized metrics; undefined entries are NaN."""
    tp, fn, fp, tn = (np.asarray(a, dtype=float) for a in (tp, fn, fp, tn))
    with np.errstate(divide="ignore", invalid="ignore"):
        tot = tp + fn + fp + tn
        return {
            "accuracy": np.where(tot > 0, (tp + tn) / tot, np.nan),
            "precision": np.where(tp + fp > 0, tp / (tp + fp), np.nan),
            "recall": np.where(tp + fn > 0, tp / (tp + fn), np.nan),
            "specificity": np.where(tn + fp > 0, tn / (tn + fp), np.nan),
            "f1": np.where(2 * tp + fp + fn > 0, 2 * tp / (2 * tp + fp + fn), np.nan),
        }


def _feasible_cells(P: int, N: int, ivs: dict[str, tuple[float, float]]) -> list[tuple[int, int]]:
    """All (TP, FP) integer pairs at class sizes (P, N) matching every metric interval.

    For each TP the metric intervals map to an FP interval (closed form); integer
    FP in the intersection are verified directly. Cost O(P).
    """
    tp = np.arange(P + 1, dtype=float)
    fn = P - tp
    T = P + N
    ok = np.ones(P + 1, dtype=bool)
    fp_lo = np.zeros(P + 1)
    fp_hi = np.full(P + 1, float(N))
    tol = 1e-9
    if "recall" in ivs:
        lo, hi = ivs["recall"]
        if P == 0:
            return []
        r = tp / P
        ok &= (r >= lo - tol) & (r <= hi + tol)
    if "precision" in ivs:
        lo, hi = ivs["precision"]
        with np.errstate(divide="ignore", invalid="ignore"):
            if hi < 1:
                fp_lo = np.maximum(fp_lo, np.where(tp > 0, tp * (1 - hi) / hi, 0.0))
            if lo > 0:
                fp_hi = np.minimum(fp_hi, np.where(tp > 0, tp * (1 - lo) / lo, np.inf))
        zero = tp == 0
        if lo <= 0:
            fp_lo = np.where(zero, np.maximum(fp_lo, 1.0), fp_lo)
        else:
            ok &= ~zero
    if "specificity" in ivs:
        lo, hi = ivs["specificity"]
        if N == 0:
            return []
        fp_lo = np.maximum(fp_lo, N * (1 - hi))
        fp_hi = np.minimum(fp_hi, N * (1 - lo))
    if "accuracy" in ivs:
        lo, hi = ivs["accuracy"]
        if T == 0:
            return []
        fp_lo = np.maximum(fp_lo, tp + N - hi * T)
        fp_hi = np.minimum(fp_hi, tp + N - lo * T)
    if "f1" in ivs:
        lo, hi = ivs["f1"]
        with np.errstate(divide="ignore", invalid="ignore"):
            if hi < 1:
                fp_lo = np.maximum(fp_lo, np.where(tp > 0, 2 * tp * (1 - hi) / hi - fn, -np.inf))
            if lo > 0:
                fp_hi = np.minimum(fp_hi, np.where(tp > 0, 2 * tp * (1 - lo) / lo - fn, np.inf))
        if lo > 0:
            ok &= tp > 0
    ilo = np.ceil(fp_lo - 1e-7)
    ihi = np.floor(np.minimum(fp_hi, N) + 1e-7)
    ok &= ilo <= ihi
    out: list[tuple[int, int]] = []
    for i in np.nonzero(ok)[0]:
        for fp in range(int(max(ilo[i], 0)), int(ihi[i]) + 1):
            m = _metric_values(i, P - i, fp, N - fp)
            if all(np.isfinite(m[k]) and _in(float(m[k]), *ivs[k]) for k in ivs):
                out.append((int(i), fp))
    return out


def _closest_cell(P: int, N: int, mids: dict[str, float], ivs: dict[str, tuple[float, float]]):
    """(TP, FP, score) minimizing the max deviation in half-widths; grid bounded by the budget."""
    best = (0, 0, math.inf)
    stride = max(1, int(math.ceil((P + 1) * (N + 1) / _ITER_BUDGET)))
    fp = np.arange(N + 1, dtype=float)
    for tp in range(0, P + 1, stride):
        m = _metric_values(tp, P - tp, fp, N - fp)
        score = np.zeros(N + 1)
        for k, (lo, hi) in ivs.items():
            hw = max((hi - lo) / 2, 1e-12)
            dev = np.abs(m[k] - mids[k]) / hw
            score = np.maximum(score, np.where(np.isfinite(dev), dev, np.inf))
        j = int(np.argmin(score))
        if score[j] < best[2]:
            best = (tp, j, float(score[j]))
    return best


def _implied_prevalence(ivs: dict[str, tuple[float, float]]) -> tuple[float, float] | None:
    """Prevalence range implied by precision, recall and accuracy (continuous).

    acc = (1 - pi) + pi * r * (2 - 1/p)  =>  pi = (1 - acc) / (1 - r * (2 - 1/p)).
    """
    if not all(k in ivs for k in ("precision", "recall", "accuracy")):
        return None
    vals = []
    for a in ivs["accuracy"]:
        for r in ivs["recall"]:
            for p in ivs["precision"]:
                if p <= 0:
                    return None
                den = 1 - r * (2 - 1 / p)
                if den <= 0:
                    return None
                vals.append((1 - a) / den)
    lo, hi = min(vals), max(vals)
    if hi <= 0 or lo >= 1:
        return None
    return max(lo, 0.0), min(hi, 1.0)


def _designs_near_prevalence(pi_lo: float, pi_hi: float, T: int,
                             ivs: dict[str, tuple[float, float]]) -> list[tuple[int, int]]:
    """Integer (total, n_pos) designs, totals T//2..2T near the implied prevalence, that fit."""
    out: list[tuple[int, int]] = []
    cost = 0
    for Tn in range(max(2, T // 2), 2 * T + 1):
        for p in range(max(1, math.floor(pi_lo * Tn) - 1), min(Tn - 1, math.ceil(pi_hi * Tn) + 1) + 1):
            cost += p
            if cost > _ITER_BUDGET:
                return out
            if _feasible_cells(p, Tn - p, ivs):
                out.append((Tn, p))
    return out


def confusion_matrix_feasibility(n_pos: int, n_neg: int, accuracy_text: str | None = None,
                                 precision_text: str | None = None, recall_text: str | None = None,
                                 specificity_text: str | None = None,
                                 f1_text: str | None = None) -> CheckResult:
    """Check whether any integer confusion matrix reproduces all reported metrics.

    TP+FN=n_pos, FP+TN=n_neg; accuracy=(TP+TN)/N, precision=TP/(TP+FP),
    recall=TP/n_pos, specificity=TN/n_neg, F1=2TP/(2TP+FP+FN); each metric must
    fall in the rounding interval of its printed value ("72.4%" or "0.724").
    If infeasible, reports the closest matrix and the class sizes that would fit.
    """
    texts = {"accuracy": accuracy_text, "precision": precision_text, "recall": recall_text,
             "specificity": specificity_text, "f1": f1_text}
    texts = {k: v for k, v in texts.items() if v is not None}
    inputs = {"n_pos": n_pos, "n_neg": n_neg, **{f"{k}_text": v for k, v in texts.items()}}
    formula = ("TP+FN=n_pos, FP+TN=n_neg; acc=(TP+TN)/(n_pos+n_neg), prec=TP/(TP+FP), "
               "rec=TP/n_pos, spec=TN/n_neg, F1=2TP/(2TP+FP+FN)")
    if not texts or n_pos < 0 or n_neg < 0 or n_pos + n_neg == 0:
        return _na("n/a", "n/a", formula, inputs, "need class sizes and at least one metric")
    mids, ivs = {}, {}
    for k, t in texts.items():
        v, lo, hi = _as_proportion_interval(t)
        mids[k], ivs[k] = v, (lo, hi)
    tol = "; ".join(f"{k} in [{lo:.5f}, {hi:.5f}]" for k, (lo, hi) in ivs.items())
    P, N = int(n_pos), int(n_neg)
    T = P + N

    # implied accuracy range from precision + recall at the stated class sizes
    acc_note = ""
    if "precision" in ivs and "recall" in ivs and P > 0:
        (plo, phi), (rlo, rhi) = ivs["precision"], ivs["recall"]
        accs = []
        for r in (rlo, rhi):
            for p in (plo, phi):
                if p > 0:
                    tpv = r * P
                    accs.append((tpv + N - tpv * (1 - p) / p) / T)
        if accs:
            acc_note = (f"precision+recall imply accuracy {min(accs) * 100:.1f}-{max(accs) * 100:.1f}% "
                        f"at n_pos={P}, n_neg={N} (continuous)")
            pr_cells = _feasible_cells(P, N, {"precision": ivs["precision"], "recall": ivs["recall"]})
            if pr_cells:
                ia = [(tp + N - fp) / T for tp, fp in pr_cells]
                acc_note += f"; integer matrices give {min(ia) * 100:.2f}-{max(ia) * 100:.2f}%"
            else:
                acc_note += "; no integer matrix matches precision+recall alone"
        inputs["implied_accuracy_range"] = [round(min(accs), 6), round(max(accs), 6)] if accs else None

    cells = _feasible_cells(P, N, ivs)
    if cells:
        tp, fp = cells[0]
        obs = f"TP={tp}, FN={P - tp}, FP={fp}, TN={N - fp} ({len(cells)} matching matri{'x' if len(cells) == 1 else 'ces'})"
        inputs["n_solutions"] = len(cells)
        return CheckResult(True, "some integer matrix reproduces all metrics", obs, formula, tol,
                           inputs, acc_note)

    tp, fp, score = _closest_cell(P, N, mids, ivs)
    m = _metric_values(tp, P - tp, fp, N - fp)
    mstr = ", ".join(f"{k}={float(m[k]) * 100:.2f}%" for k in ivs)
    obs = (f"no integer matrix matches; closest TP={tp}, FN={P - tp}, FP={fp}, TN={N - fp} "
           f"({mstr})")
    notes = [acc_note] if acc_note else []

    # alternative class sizes: same total, then balanced designs
    if len(ivs) >= 2:
        same_total: list[int] = []
        cost_per = max(T, 1)
        stride = max(1, int(math.ceil(T * cost_per / 2 / _ITER_BUDGET)))
        for p in range(1, T, stride):
            if _feasible_cells(p, T - p, ivs):
                same_total.append(p)
        if same_total:
            lo_p, hi_p = min(same_total), max(same_total)
            notes.append(f"with the same total {T}, metrics are consistent with n_pos' in "
                         f"{lo_p}..{hi_p} (prevalence {lo_p / T * 100:.1f}-{hi_p / T * 100:.1f}%; "
                         f"{len(same_total)} values{'' if stride == 1 else f', step {stride}'})")
            inputs["same_total_feasible_n_pos"] = [lo_p, hi_p]
        else:
            notes.append(f"no class split of the same total {T} reproduces the metrics")
        kmax = max(P, N, 2)
        balanced: list[int] = []
        kstride = max(1, int(math.ceil(kmax * kmax / 2 / _ITER_BUDGET)))
        for k in range(2, kmax + 1, kstride):
            if _feasible_cells(k, k, ivs):
                balanced.append(k)
        if balanced:
            shown = ", ".join(str(k) for k in balanced[:8]) + (" ..." if len(balanced) > 8 else "")
            notes.append(f"metrics consistent with balanced classes of size k (k = {shown}; "
                         f"smallest {balanced[0]})")
            inputs["balanced_feasible_k"] = balanced[:50]
        else:
            notes.append(f"no exactly balanced design with k <= {kmax} reproduces the metrics")
        prev = _implied_prevalence(ivs)
        if prev is not None:
            pi_lo, pi_hi = prev
            inputs["implied_prevalence_range"] = [round(pi_lo, 6), round(pi_hi, 6)]
            label = ("roughly balanced classes" if 0.4 <= pi_lo and pi_hi <= 0.6
                     else "a different class balance")
            msg = (f"precision+recall+accuracy imply prevalence n_pos/(n_pos+n_neg) = "
                   f"{pi_lo * 100:.1f}-{pi_hi * 100:.1f}% (stated: {P / T * 100:.1f}%): "
                   f"metrics consistent with {label}")
            designs = _designs_near_prevalence(pi_lo, pi_hi, T, ivs)
            if designs:
                Tn, pn = min(designs, key=lambda d: (abs(d[0] - T), d[0]))
                msg += (f", e.g. n_pos'={pn}, n_neg'={Tn - pn} (total {Tn}; "
                        f"{len(designs)} integer designs with totals {max(2, T // 2)}-{2 * T})")
                inputs["nearest_feasible_design"] = [pn, Tn - pn]
            notes.append(msg)
    return CheckResult(False, "some integer matrix reproduces all metrics", obs, formula, tol,
                       inputs, "; ".join(notes))


# --------------------------------------------------------------------------- #
# 11. AUC CI plausibility
# --------------------------------------------------------------------------- #
def auc_ci_plausibility(auc: float, lo: float, hi: float, n_pos: int, n_neg: int,
                        level: float = 0.95) -> CheckResult:
    """Compare a reported AUC CI half-width with the Hanley-McNeil expectation.

    SE^2 = [A(1-A) + (n_pos-1)(Q1-A^2) + (n_neg-1)(Q2-A^2)]/(n_pos*n_neg),
    Q1 = A/(2-A), Q2 = 2A^2/(1+A); expected half-width = z_crit*SE.
    """
    formula = ("SE = sqrt((A(1-A) + (n1-1)(Q1-A^2) + (n2-1)(Q2-A^2))/(n1*n2)), "
               "Q1=A/(2-A), Q2=2A^2/(1+A); half-width = z*SE")
    inputs = {"auc": auc, "lo": lo, "hi": hi, "n_pos": n_pos, "n_neg": n_neg, "level": level}
    problems = []
    if not (0 <= lo <= 1 and 0 <= hi <= 1 and 0 <= auc <= 1):
        problems.append("AUC or CI bound outside [0, 1]")
    if not (lo <= auc <= hi):
        problems.append("AUC outside its CI")
    if n_pos <= 0 or n_neg <= 0:
        return CheckResult(False if problems else None, "n/a", f"[{lo:g}, {hi:g}]", formula, "n/a",
                           inputs, "; ".join(problems + ["class sizes required for SE"]))
    A = min(max(auc, 0.0), 1.0)
    q1, q2 = A / (2 - A), 2 * A * A / (1 + A)
    var = (A * (1 - A) + (n_pos - 1) * (q1 - A * A) + (n_neg - 1) * (q2 - A * A)) / (n_pos * n_neg)
    se = math.sqrt(max(var, 0.0))
    exp_hw = _norm_ppf(0.5 + level / 2) * se
    rep_hw = (hi - lo) / 2
    ratio = rep_hw / exp_hw if exp_hw > 0 else math.inf
    inputs.update({"se_hanley_mcneil": se, "expected_half_width": exp_hw, "ratio": ratio})
    passed = not problems
    if exp_hw > 0 and ratio < 0.5:
        passed = False
        problems.append(f"reported CI is {ratio:.2f}x the expected width (narrower than 0.5x)")
    elif ratio > 2:
        problems.append(f"reported CI is {ratio:.2f}x the expected width (wider than 2x; "
                        "may reflect clustering, bootstrap or a different method)")
    return CheckResult(passed, f"half-width ~ {exp_hw:.4f} (SE {se:.4f})",
                       f"half-width {rep_hw:.4f} (ratio {ratio:.2f})", formula,
                       "flag if ratio < 0.5 (fail) or > 2 (note)", inputs, "; ".join(problems))


# --------------------------------------------------------------------------- #
# 12-13. Signals and timing
# --------------------------------------------------------------------------- #
def sampling_nyquist(sampling_rate_hz: float, cutoff_hz: float | Sequence[float],
                     filter_type: str = "unknown") -> CheckResult:
    """Check a filter cutoff against the Nyquist frequency; formula cutoff < fs/2."""
    nyq = sampling_rate_hz / 2.0
    inputs = {"sampling_rate_hz": sampling_rate_hz, "cutoff_hz": cutoff_hz, "filter_type": filter_type}
    formula = "cutoff < fs/2"
    if sampling_rate_hz <= 0:
        return _na("n/a", str(cutoff_hz), formula, inputs, "sampling rate must be > 0")
    cut = list(cutoff_hz) if isinstance(cutoff_hz, (list, tuple)) else [cutoff_hz]
    if any(c <= 0 for c in cut):
        return _na(f"< {nyq:g} Hz", str(cutoff_hz), formula, inputs, "cutoff must be > 0")
    top = max(cut)
    ft = filter_type.lower()
    passed = top < nyq
    note = ""
    if not passed:
        if ft == "lowpass":
            note = "a low-pass cutoff at or above Nyquist removes nothing representable"
        elif ft == "highpass":
            note = "a high-pass cutoff at or above Nyquist removes everything representable"
        elif ft == "bandpass":
            note = "band-pass upper edge at or above Nyquist; the band is not representable as stated"
        else:
            note = "cutoff at or above Nyquist; the filter cannot act as described"
    return CheckResult(passed, f"cutoff < {nyq:g} Hz (Nyquist)", f"{top:g} Hz", formula, "exact",
                       inputs, note)


def duration_frames_rate(duration_s: float | None = None, frames: float | None = None,
                         rate_hz: float | None = None, tolerance_frac: float = 0.02) -> CheckResult:
    """Check duration, frame count and rate agree; formula frames = duration * rate."""
    formula = "frames = duration_s * rate_hz"
    inputs = {"duration_s": duration_s, "frames": frames, "rate_hz": rate_hz,
              "tolerance_frac": tolerance_frac}
    given = sum(x is not None for x in (duration_s, frames, rate_hz))
    tol = f"relative {tolerance_frac:g}"
    if given < 2:
        return _na("n/a", "n/a", formula, inputs, "need at least two of duration, frames, rate")
    if given == 2:
        if frames is None:
            return _na(f"frames = {duration_s * rate_hz:g}", "n/a", formula, inputs,
                       "two values given; third derived, nothing to cross-check")
        if duration_s is None:
            return _na(f"duration = {frames / rate_hz:g} s" if rate_hz else "n/a", "n/a", formula,
                       inputs, "two values given; third derived, nothing to cross-check")
        return _na(f"rate = {frames / duration_s:g} Hz" if duration_s else "n/a", "n/a", formula,
                   inputs, "two values given; third derived, nothing to cross-check")
    expected = duration_s * rate_hz
    rel = abs(frames - expected) / max(abs(expected), 1e-12)
    passed = rel <= tolerance_frac + _EPS
    return CheckResult(passed, f"frames = {expected:g}", f"frames = {frames:g}", formula, tol, inputs,
                       "" if passed else f"relative discrepancy {rel:.3%}")


# --------------------------------------------------------------------------- #
# 14-15. Exclusion and balance
# --------------------------------------------------------------------------- #
def _table_test(table: np.ndarray) -> tuple[float, str]:
    st = _scipy_stats()
    table = table[:, table.sum(axis=0) > 0]
    table = table[table.sum(axis=1) > 0, :]
    if table.shape[0] < 2 or table.shape[1] < 2:
        return 1.0, "degenerate table (no variation)"
    if table.shape == (2, 2):
        return float(st.fisher_exact(table)[1]), "Fisher exact test (2x2)"
    chi2, p, dof, _ = st.chi2_contingency(table)
    return float(p), f"chi-square test of independence (chi2={chi2:.3f}, df={dof})"


def differential_exclusion(enrolled: dict[str, int], analyzed: dict[str, int]) -> CheckResult:
    """Test whether exclusion rates differ across groups (Fisher for 2 groups, else chi-square).

    rate_g = (enrolled_g - analyzed_g)/enrolled_g; fail when p < .05 and max/min rate >= 1.5.
    """
    inputs = {"enrolled": dict(enrolled), "analyzed": dict(analyzed)}
    groups = [g for g in enrolled if g in analyzed]
    formula = "rate_g = (enrolled_g - analyzed_g)/enrolled_g; test excluded vs analyzed by group"
    if len(groups) < 2:
        return _na("n/a", "n/a", formula, inputs, "need at least two groups present in both dicts")
    bad = [g for g in groups if analyzed[g] > enrolled[g] or enrolled[g] <= 0]
    if bad:
        return CheckResult(False, "0 <= analyzed <= enrolled", str({g: (enrolled[g], analyzed[g]) for g in bad}),
                           formula, "exact", inputs, f"analyzed exceeds enrolled (or enrolled <= 0) in {bad}")
    excl = {g: enrolled[g] - analyzed[g] for g in groups}
    rates = {g: excl[g] / enrolled[g] for g in groups}
    table = np.array([[excl[g], analyzed[g]] for g in groups], dtype=float)
    p, test_name = _table_test(table)
    rmax, rmin = max(rates.values()), min(rates.values())
    ratio = math.inf if rmin == 0 and rmax > 0 else (1.0 if rmax == 0 else rmax / rmin)
    passed = not (p < _ALPHA and ratio >= 1.5)
    obs = ", ".join(f"{g}: {excl[g]}/{enrolled[g]} = {rates[g] * 100:.1f}%" for g in groups)
    inputs.update({"p": p, "rate_ratio": ratio})
    note = f"{test_name}, p = {_fmt_p(p)}; max/min rate ratio = {_fmt(ratio, 3)}"
    if not passed:
        note = "differential exclusion: " + note
    return CheckResult(passed, "similar exclusion rates across groups", obs, formula,
                       "fail when p < 0.05 and rate ratio >= 1.5", inputs, note)


def group_balance_categorical(counts: dict[str, dict[str, int]]) -> CheckResult:
    """Test group x category balance (Fisher for 2x2, else chi-square); imbalance is a confounding flag."""
    groups = list(counts)
    cats = sorted({c for g in groups for c in counts[g]}, key=str)
    inputs = {"counts": {g: dict(v) for g, v in counts.items()}}
    formula = "chi-square / Fisher test of independence on the group x category table"
    if len(groups) < 2 or len(cats) < 2:
        return _na("n/a", "n/a", formula, inputs, "need >= 2 groups and >= 2 categories")
    table = np.array([[counts[g].get(c, 0) for c in cats] for g in groups], dtype=float)
    p, test_name = _table_test(table)
    passed = p >= _ALPHA
    props = "; ".join(
        f"{g}: " + ", ".join(f"{c}={counts[g].get(c, 0) / max(table[i].sum(), 1) * 100:.1f}%" for c in cats)
        for i, g in enumerate(groups))
    inputs["p"] = p
    return CheckResult(passed, "p >= 0.05 (balanced)", f"p = {_fmt_p(p)}; {props}", formula,
                       "alpha 0.05", inputs,
                       test_name + ("" if passed else "; groups imbalanced: potential confounder"))


def group_balance_continuous(mean1: float, sd1: float, n1: int, mean2: float, sd2: float,
                             n2: int) -> CheckResult:
    """Welch t-test from summary statistics; imbalance (p < .05) is a confounding flag.

    t = (m1-m2)/sqrt(s1^2/n1 + s2^2/n2); df = Welch-Satterthwaite.
    """
    formula = "t = (m1-m2)/sqrt(s1^2/n1+s2^2/n2); df = (a+b)^2/(a^2/(n1-1)+b^2/(n2-1))"
    inputs = {"mean1": mean1, "sd1": sd1, "n1": n1, "mean2": mean2, "sd2": sd2, "n2": n2}
    if n1 < 2 or n2 < 2 or sd1 < 0 or sd2 < 0:
        return _na("n/a", "n/a", formula, inputs, "need n >= 2 and sd >= 0 in both groups")
    a, b = sd1 * sd1 / n1, sd2 * sd2 / n2
    if a + b == 0:
        return _na("n/a", "n/a", formula, inputs, "both SDs are zero")
    t = (mean1 - mean2) / math.sqrt(a + b)
    df = (a + b) ** 2 / ((a * a / (n1 - 1) if a else 0) + (b * b / (n2 - 1) if b else 0))
    p = float(2 * _scipy_stats().t.sf(abs(t), df))
    passed = p >= _ALPHA
    inputs.update({"t": t, "df": df, "p": p})
    return CheckResult(passed, "p >= 0.05 (balanced)", f"t({df:.1f}) = {t:.3f}, p = {_fmt_p(p)}",
                       formula, "alpha 0.05", inputs,
                       "" if passed else "groups imbalanced: potential confounder")



def t_from_summary(mean1: float | str, spread1: float | str, n1: int, mean2: float | str, spread2: float | str,
                   n2: int, reported_t_text: str, spread_kind: str = "sem",
                   df_text: str | None = None) -> CheckResult:
    """Recompute an independent-samples t from two groups' mean +/- SEM (or SD) and n; compare with the reported t.

    sd = sem*sqrt(n) when spread_kind is 'sem'. Welch: t = (m1-m2)/sqrt(s1^2/n1+s2^2/n2); pooled (Student):
    t = (m1-m2)/(sp*sqrt(1/n1+1/n2)), sp^2 = ((n1-1)s1^2+(n2-1)s2^2)/(n1+n2-2). Every printed number is taken at
    its rounding interval, so the recomputed t is a range; the check passes when |reported t| (at its own rounding)
    meets the Welch or the pooled range. A printed df (df_text) narrows the variant: n1+n2-2 is pooled.
    """
    formula = ("Welch t = (m1-m2)/sqrt(s1^2/n1+s2^2/n2); pooled t = (m1-m2)/(sp*sqrt(1/n1+1/n2)); "
               "sd = sem*sqrt(n) for SEM")
    inputs = {"mean1": mean1, "spread1": spread1, "n1": n1, "mean2": mean2, "spread2": spread2, "n2": n2,
              "reported_t": reported_t_text, "spread_kind": spread_kind, "df": df_text}
    kind = str(spread_kind).lower()
    if kind not in ("sem", "se", "sd"):
        return _na("n/a", str(reported_t_text), formula, inputs, "spread_kind must be 'sem' or 'sd'")
    try:
        n1, n2 = int(n1), int(n2)
        ivs = [_interval_any(x)[1:] for x in (mean1, spread1, mean2, spread2)]
        _, tlo, thi = _interval_any(reported_t_text)
    except (ValueError, TypeError):
        return _na("n/a", str(reported_t_text), formula, inputs, "inputs are not numbers")
    if n1 < 2 or n2 < 2:
        return _na("n/a", str(reported_t_text), formula, inputs, "need n >= 2 in both groups")
    (m1l, m1h), (s1l, s1h), (m2l, m2h), (s2l, s2h) = ivs
    s1l, s2l = max(s1l, 0.0), max(s2l, 0.0)

    def sds(a, b):
        return (a * math.sqrt(n1), b * math.sqrt(n2)) if kind in ("sem", "se") else (a, b)

    welch, pooled, wdf = [], [], []
    for m1 in (m1l, m1h):
        for m2 in (m2l, m2h):
            for a in (s1l, s1h):
                for b in (s2l, s2h):
                    sd1, sd2 = sds(a, b)
                    va, vb = sd1 * sd1 / n1, sd2 * sd2 / n2
                    if va + vb <= 0:
                        continue
                    welch.append(abs(m1 - m2) / math.sqrt(va + vb))
                    sp2 = ((n1 - 1) * sd1 * sd1 + (n2 - 1) * sd2 * sd2) / (n1 + n2 - 2)
                    pooled.append(abs(m1 - m2) / math.sqrt(sp2 * (1 / n1 + 1 / n2)))
                    wdf.append((va + vb) ** 2 / ((va * va / (n1 - 1) if va else 0) + (vb * vb / (n2 - 1) if vb else 0)))
    if not welch:
        return _na("n/a", str(reported_t_text), formula, inputs, "both spreads are zero")
    # the mean difference can cross zero inside the rounding box: |t| can then be 0
    lo_w, hi_w = (0.0 if (m1l - m2h) * (m1h - m2l) <= 0 else min(welch)), max(welch)
    lo_p, hi_p = (0.0 if (m1l - m2h) * (m1h - m2l) <= 0 else min(pooled)), max(pooled)
    rlo, rhi = sorted((abs(tlo), abs(thi))) if tlo * thi > 0 else (0.0, max(abs(tlo), abs(thi)))
    variants = {"welch": (lo_w, hi_w), "pooled": (lo_p, hi_p)}
    note = ""
    if df_text is not None:
        try:
            df = parse_number(df_text)[0]
        except ValueError:
            df = None
        if df is not None and abs(df - (n1 + n2 - 2)) < 0.5:
            variants = {"pooled": (lo_p, hi_p)}
            note = f"df {df:g} = n1+n2-2: pooled t"
        elif df is not None and min(wdf) - 0.5 <= df <= max(wdf) + 0.5:
            variants = {"welch": (lo_w, hi_w)}
            note = f"df {df:g} within the Welch df range [{min(wdf):.1f}, {max(wdf):.1f}]"
        elif df is not None:
            note = (f"printed df {df:g} matches neither n1+n2-2 = {n1 + n2 - 2} nor the Welch df "
                    f"[{min(wdf):.1f}, {max(wdf):.1f}]: different n or a paired/repeated-measures test?")
    hits = [k for k, (lo, hi) in variants.items() if lo - _EPS <= rhi and rlo <= hi + _EPS]
    exp = "; ".join(f"{k} |t| in [{lo:.3f}, {hi:.3f}]" for k, (lo, hi) in variants.items())
    inputs.update({"welch_range": [lo_w, hi_w], "pooled_range": [lo_p, hi_p], "welch_df_range": [min(wdf), max(wdf)]})
    if hits:
        note = (note + "; " if note else "") + f"consistent with the {' and '.join(hits)} t"
    return CheckResult(bool(hits), exp, f"|t| = {reported_t_text}", formula,
                       "rounding intervals of every printed mean, spread and t", inputs, note)

# --------------------------------------------------------------------------- #
# 16-18. Multiplicity, precision, worked examples
# --------------------------------------------------------------------------- #
def multiplicity_count(n_tests: int, alpha: float = 0.05,
                       n_significant_reported: int | None = None) -> CheckResult:
    """Expected false positives (n_tests*alpha) and the Bonferroni threshold (alpha/n_tests)."""
    formula = "E[false positives] = n_tests * alpha; Bonferroni threshold = alpha / n_tests"
    inputs = {"n_tests": n_tests, "alpha": alpha, "n_significant_reported": n_significant_reported}
    if n_tests <= 0:
        return _na("n/a", "n/a", formula, inputs, "n_tests must be > 0")
    efp = n_tests * alpha
    bonf = alpha / n_tests
    exp = f"{efp:.3g} false positives expected under the global null; Bonferroni p < {bonf:.3g}"
    if n_significant_reported is not None and n_significant_reported <= efp:
        return CheckResult(False, exp, f"{n_significant_reported} significant reported", formula,
                           "n/a", inputs,
                           f"{n_significant_reported} significant results out of {n_tests} tests does not "
                           f"exceed the {efp:.3g} expected by chance at alpha={alpha:g} without correction")
    obs = "n/a" if n_significant_reported is None else f"{n_significant_reported} significant reported"
    return CheckResult(None, exp, obs, formula, "n/a", inputs,
                       f"{n_tests} tests at alpha={alpha:g}; check that multiplicity was addressed")


def decimal_precision(values_texts: list[str]) -> CheckResult:
    """Flag values printed with a different number of decimals than the rest of the column/row."""
    decs: list[tuple[str, int]] = []
    for t in values_texts:
        try:
            decs.append((t, decimals_of(t)))
        except ValueError:
            continue
    inputs = {"values_texts": list(values_texts)}
    formula = "decimals(value_i) == modal decimals"
    if len(decs) < 2:
        return _na("n/a", "n/a", formula, inputs, "need at least two numeric values")
    counts: dict[int, int] = {}
    for _, d in decs:
        counts[d] = counts.get(d, 0) + 1
    mode = max(counts, key=lambda d: (counts[d], d))
    odd = [t for t, d in decs if d != mode]
    passed = not odd
    return CheckResult(passed, f"{mode} decimals", ", ".join(f"{t}:{d}" for t, d in decs), formula,
                       "exact", inputs,
                       "" if passed else f"inconsistent precision: {odd} (dropped trailing zeros or a "
                                         "different source?)")


def log_ratio_worked_example(numerator: float, denominator: float, reported_text: str,
                             base: str | float = "e") -> CheckResult:
    """Recompute a worked example of the form +/-log_base(numerator/denominator)."""
    formula = f"value = -log_{base}(numerator/denominator) (sign-agnostic)"
    inputs = {"numerator": numerator, "denominator": denominator, "reported": reported_text, "base": base}
    if numerator <= 0 or denominator <= 0:
        return _na("n/a", reported_text, formula, inputs, "numerator and denominator must be > 0")
    b = {"e": math.e, "ln": math.e, "2": 2.0, "10": 10.0}.get(str(base), None)
    b = float(base) if b is None else b
    val = math.log(numerator / denominator) / math.log(b)
    _, lo, hi = _interval_any(reported_text)
    neg_ok, pos_ok = _in(-val, lo, hi), _in(val, lo, hi)
    note = ""
    if neg_ok and not pos_ok:
        note = "matches -log(num/den)"
    elif pos_ok and not neg_ok:
        note = "matches +log(num/den) (no leading minus)"
    elif not (neg_ok or pos_ok):
        alt = []
        for name, bb in (("e", math.e), ("2", 2.0), ("10", 10.0)):
            if bb != b:
                v2 = math.log(numerator / denominator) / math.log(bb)
                if _in(-v2, lo, hi) or _in(v2, lo, hi):
                    alt.append(name)
        note = "does not match" + (f"; matches with log base {', '.join(alt)}" if alt else "")
    return CheckResult(neg_ok or pos_ok, f"-log_{base}(ratio) = {-val:.6g}", reported_text, formula,
                       f"rounding [{lo:.6g}, {hi:.6g}]", inputs, note)


# --------------------------------------------------------------------------- statements that must agree
# These compare what a paper prints in two places. A failure is a finding about the paper (an inconsistency
# a reader would meet), reported with both quotes; it is never a correction.

def p_interval(text: str) -> tuple[float, float]:
    """The p-values a printed p allows: "= .03" -> its rounding interval, "< .05" -> [0, .05], "> .1" -> [.1, 1]."""
    cmp_, v, lo, hi = parse_p(text)
    if cmp_ in ("lt", "le"):
        return 0.0, v
    if cmp_ in ("gt", "ge"):
        return v, 1.0
    return lo, hi


def same_test_same_p(p_texts: Sequence[str]) -> CheckResult:
    """One test statistic (same test, df and printed value) printed more than once: the p-values printed with
    it must allow a common value."""
    ivs = [p_interval(t) for t in p_texts]
    lo, hi = max(i[0] for i in ivs), min(i[1] for i in ivs)
    ok = lo <= hi + _EPS
    return CheckResult(ok, "the printed p-values share a value", "; ".join(p_texts),
                       "intersection of the p intervals is not empty", "rounding interval of each printed p",
                       {"p_texts": list(p_texts), "intervals": ivs},
                       "" if ok else "the same statistic is printed with p-values that cannot both hold")


def significance_legend_order(legend: dict[str, str]) -> CheckResult:
    """A significance legend ({"*": "< .05", "**": "< .01"}): more of the same mark means a smaller threshold."""
    by_sym: dict[str, list[tuple[int, float]]] = {}
    for mark, thr in legend.items():
        by_sym.setdefault(mark[0], []).append((len(mark), parse_p(thr)[1]))
    bad = []
    for sym, xs in by_sym.items():
        xs.sort()
        bad += [f"{sym * a} {ta} vs {sym * b} {tb}" for (a, ta), (b, tb) in zip(xs, xs[1:]) if not tb < ta]
    return CheckResult(not bad, "thresholds fall as marks are added", "; ".join(bad) or "ordered",
                       "threshold(k+1 marks) < threshold(k marks)", "exact", {"legend": legend},
                       "" if not bad else "a legend gives a looser threshold to more marks")


def legend_vs_alpha(legend: dict[str, str], alpha_text: str) -> CheckResult:
    """The loosest threshold a legend calls significant is no looser than the significance level the Methods
    declare (a legend "* p < .05" in a paper that sets alpha at .01 calls results significant that the paper's
    own rule does not)."""
    alpha = parse_number(alpha_text)[0]
    loosest_mark, loosest = max(((m, parse_p(t)[1]) for m, t in legend.items()), key=lambda x: x[1])
    ok = loosest <= alpha + _EPS
    return CheckResult(ok, f"legend thresholds <= declared alpha {alpha_text}", f"{loosest_mark} p < {loosest:g}",
                       "max(legend thresholds) <= alpha", "exact", {"legend": legend, "alpha": alpha_text},
                       "" if ok else "the legend marks as significant p-values above the declared significance level")


def significance_marker_consistent(definitions: dict[str, Sequence[str]]) -> CheckResult:
    """One mark defined in several captions ({"*": ["< .05", "< .01"]}) means the same threshold everywhere."""
    bad = {m: sorted(set(ts)) for m, ts in definitions.items()
           if len({parse_p(t)[1] for t in ts}) > 1}
    return CheckResult(not bad, "each mark has one threshold", json.dumps(bad) if bad else "consistent",
                       "set of thresholds per mark has one element", "exact", {"definitions": dict(definitions)},
                       "" if not bad else "the same mark stands for different thresholds in different captions")


def dispersion_convention(declared: str, stated: str) -> CheckResult:
    """The Methods' stated convention for spread ("data are mean ± SD") against what a caption says its error
    bars show (SD, SEM, CI)."""
    ok = declared == stated
    return CheckResult(ok, f"{declared} (as the Methods declare)", stated, "caption spread type == declared type",
                       "exact", {"declared": declared, "stated": stated},
                       "" if ok else "a caption's error bars differ from the spread the Methods say all data use")
