"""Generate the statements for the comparison with R statcheck and R scrutiny (step 1 of 3; see README.md).

Two seeded grids of test statistics (t, F, chi-square, r, z) printed with a reported p, and one grid of means for
GRIM. Each statistic gets a correct p (2 to 4 decimals), a p one last digit off, a p far off, a p on the other side
of .05, thresholds ("p < .01", "p > .05"), "p = .000", half the p (one-tailed), and a truncated p.

Run: python gen_cases.py OUT_DIR      (needs scipy)
"""
from __future__ import annotations

import csv
import math
import random
import sys
from pathlib import Path

from scipy import stats as st

HEAD = {"t": "t({a})", "F": "F({a}, {b})", "chi2": "\u03c72({a})", "r": "r({a})", "z": "z"}


def exact_p(test: str, stat: float, df1: float, df2: float | None) -> float:
    if test == "t":
        return float(2 * st.t.sf(abs(stat), df1))
    if test == "F":
        return float(st.f.sf(stat, df1, df2))
    if test == "chi2":
        return float(st.chi2.sf(stat, df1))
    if test == "z":
        return float(2 * st.norm.sf(abs(stat)))
    t = stat * math.sqrt(df1 / (1 - stat * stat))
    return float(2 * st.t.sf(abs(t), df1))


def stat_for(test: str, p: float, df1: float, df2: float | None, sign: int) -> float:
    if test == "t":
        return float(st.t.isf(p / 2, df1)) * sign
    if test == "F":
        return float(st.f.isf(p, df1, df2))
    if test == "chi2":
        return float(st.chi2.isf(p, df1))
    if test == "z":
        return float(st.norm.isf(p / 2)) * sign
    t = float(st.t.isf(p / 2, df1))
    return t / math.sqrt(df1 + t * t) * sign


def fp(p: float, decimals: int, lead: bool) -> str:
    s = f"{p:.{decimals}f}"
    return s if lead else (s[1:] if s.startswith("0.") else s)


class Rows:
    def __init__(self, grid: str):
        self.grid, self.rows = grid, []

    def add(self, kind: str, test: str, df1, df2, stat_text: str, p_text: str) -> None:
        text = f"{HEAD[test].format(a=df1, b=df2)} = {stat_text}, p {p_text}"
        self.rows.append({"grid": self.grid, "kind": kind, "test": test, "text": text})


def main_grid(n: int = 400, seed: int = 20261224) -> list[dict]:
    """Common values: true p from 0.00003 to 0.95 (one in four near .05), 1 to 3 printed decimals."""
    rng, out = random.Random(seed), Rows("main")
    for _ in range(n):
        test = rng.choice(["t", "F", "chi2", "r", "z"])
        target = 10 ** rng.uniform(-4.5, -0.02)
        if rng.random() < 0.25:
            target = rng.uniform(0.03, 0.07)
        df1 = rng.randint(1, 5) if test in ("F", "chi2") else rng.randint(4, 150)
        df2 = rng.randint(8, 300) if test == "F" else None
        stat = stat_for(test, target, df1, df2, rng.choice([1, 1, -1]))
        stat_text = f"{stat:.{rng.choice([1, 2, 2, 2, 3])}f}"
        if test == "r":
            if abs(float(stat_text)) >= 1 or float(stat_text) == 0:
                continue
            if rng.random() < 0.5:
                stat_text = stat_text.replace("0.", ".")
        if float(stat_text) == 0:
            continue
        p = exact_p(test, float(stat_text), df1, df2)
        lead = rng.random() < 0.3
        a = (test, df1, df2, stat_text)
        for d in (2, 3):
            if float(f"{p:.{d}f}") > 0:
                out.add(f"exact_{d}dp", *a, "= " + fp(p, d, lead))
        out.add("plus_1_last_digit", *a, "= " + fp(min(0.999, p + 0.001), 3, lead))
        out.add("minus_1_last_digit", *a, "= " + fp(max(0.001, p - 0.001), 3, lead))
        far = p * 0.4 if p > 0.12 else (p * 2.5 if p < 0.018 else (0.049 if p < 0.05 else 0.9))
        out.add("far_off_same_side", *a, "= " + fp(far, 3, lead))
        out.add("other_side_of_05", *a, "= " + fp(0.250 if p < 0.05 else 0.010, 3, lead))
        for thr in (0.05, 0.01, 0.001):
            out.add(f"less_than_{thr}", *a, "< " + fp(thr, 3 if thr == 0.001 else 2, lead))
        out.add("greater_than_0.05", *a, "> " + fp(0.05, 2, lead))
        out.add("p_equals_zero", *a, "= " + fp(0, 3, lead))
        if test in ("t", "z", "r") and float(f"{p / 2:.3f}") > 0:
            out.add("half_p_one_tailed", *a, "= " + fp(p / 2, 3, lead))
        trunc = f"{math.floor(p * 1000) / 1000:.3f}"
        out.add("truncated_3dp", *a, "= " + (trunc if lead else trunc[1:]))
    return out.rows


def stress_grid(n: int = 900, seed: int = 20261225) -> list[dict]:
    """Edge values: df of 1 to 3 and of thousands, decimal df, 0 to 4 printed decimals, p from 1e-14 to 0.9999."""
    rng, out = random.Random(seed), Rows("stress")
    for _ in range(n):
        test = rng.choice(["t", "F", "chi2", "r", "z"])
        target = rng.choice([10 ** rng.uniform(-14, -3), rng.uniform(0.001, 0.12), rng.uniform(0.04, 0.06),
                             rng.uniform(0.9, 0.9999), rng.uniform(0.009, 0.011), rng.uniform(0.0008, 0.0012)])
        if test in ("F", "chi2"):
            df1 = rng.choice([1, 2, rng.randint(3, 40)])
        elif test == "r":
            df1 = rng.choice([1, 2, 3, rng.randint(4, 60), rng.randint(300, 3000)])
        else:
            df1 = rng.choice([1, 2, 3, rng.randint(4, 30), rng.randint(500, 5000)])
        df2 = rng.choice([1, 2, 3, rng.randint(4, 60), rng.randint(500, 9000)]) if test == "F" else None
        if test in ("t", "F") and rng.random() < 0.2:  # Welch and corrected df
            df1 = round(df1 + rng.random(), rng.choice([1, 2]))
            if test == "F":
                df2 = round(df2 + rng.random(), rng.choice([1, 2]))
        stat = stat_for(test, target, df1, df2, rng.choice([1, -1]))
        if not math.isfinite(stat):
            continue
        d = rng.choice([0, 1, 2, 3, 4])
        stat_text = f"{stat:.{d}f}"
        if test == "r":
            if d == 0 or abs(float(stat_text)) >= 1 or float(stat_text) == 0:
                continue
            if rng.random() < 0.5:
                stat_text = stat_text.replace("0.", ".")
        if float(stat_text) == 0 or abs(float(stat_text)) > 99999:
            continue
        p = exact_p(test, float(stat_text), df1, df2)
        lead = rng.random() < 0.3
        a = (test, df1, df2, stat_text)
        for dd in (2, 3, 4):
            if float(f"{p:.{dd}f}") > 0:
                out.add(f"exact_{dd}dp", *a, "= " + fp(p, dd, lead))
        if float(f"{p:.4f}") > 0.0002:
            out.add("off_by_2_at_4dp", *a, "= " + fp(p + rng.choice([-1, 1]) * 0.0002, 4, lead))
        for thr, dd in ((0.10, 2), (0.05, 2), (0.01, 2), (0.005, 3), (0.001, 3), (0.0001, 4)):
            out.add(f"less_than_{thr}", *a, "< " + fp(thr, dd, lead))
        for thr in (0.05, 0.10, 0.50):
            out.add(f"greater_than_{thr}", *a, "> " + fp(thr, 2, lead))
        out.add("other_side_of_05", *a, "= " + fp(0.250 if p < 0.05 else 0.010, 3, lead))
    return out.rows


def grim_grid(n: int = 3000, seed: int = 20261224) -> list[dict]:
    """Means of n integer responses averaged over 1 to 5 items: half attainable, half drawn at random."""
    rng, rows = random.Random(seed), []
    for _ in range(n):
        size, items, d = rng.randint(2, 120), rng.choice([1, 1, 1, 2, 3, 5]), rng.choice([1, 2, 2, 2, 3])
        if rng.random() < 0.5:
            mean = f"{rng.randint(size * items, 7 * size * items) / (size * items):.{d}f}"
        else:
            mean = f"{rng.uniform(1, 7):.{d}f}"
        rows.append({"mean": mean, "n": size, "items": items})
    # the worked example of Brown & Heathers (2017): a mean of 5.19 is not attainable with N = 28
    rows += [{"mean": "5.19", "n": 28, "items": 1}, {"mean": "5.19", "n": 32, "items": 1}]
    return rows


def write(path: Path, rows: list[dict]) -> None:
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.DictWriter(f, fieldnames=["id", *rows[0]])
        w.writeheader()
        w.writerows({"id": i, **r} for i, r in enumerate(rows))
    print(path.name, len(rows))


if __name__ == "__main__":
    out_dir = Path(sys.argv[1])
    out_dir.mkdir(parents=True, exist_ok=True)
    write(out_dir / "statcheck_cases.csv", main_grid() + stress_grid())
    write(out_dir / "grim_cases.csv", grim_grid())
