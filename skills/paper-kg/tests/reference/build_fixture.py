"""Compare the checks with the R results on every generated case, then freeze a sample (step 3 of 3; see README.md).

Prints the agreement table for all cases, and stops if a case disagrees outside the documented differences. The
sample keeps the same number of cases for each grid, kind of reported p, test and R verdict, so the rare
combinations are kept.

Run: python build_fixture.py OUT_DIR      (writes reference_agreement.json next to this file)
"""
from __future__ import annotations

import csv
import json
import random
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parents[1] / "scripts"))

import run_checks  # noqa: E402
from checks import stats_core as sc  # noqa: E402

SEED = 20261224
PER_CELL = {"main": 4, "stress": 2}   # statements kept per (kind, test, R verdict)
GRIM_PER_CELL = 60                    # means kept per (R default, R truncation, informative)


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


def grim_expected(row: dict) -> bool | None:
    """The documented rule: no verdict when every mean is attainable, and a truncated mean is accepted."""
    decimals = len(row["mean"].split(".")[1])
    if int(row["n"]) * int(row["items"]) >= 10 ** decimals:
        return None
    return row["consistent"] == "TRUE" or row["consistent_truncated"] == "TRUE"


def main(out_dir: Path) -> None:
    rng = random.Random(SEED)
    cases = {r["id"]: r for r in csv.DictReader(open(out_dir / "statcheck_cases.csv", encoding="utf-8"))}
    ref = {r["id"]: r for r in csv.DictReader(open(out_dir / "statcheck_r.csv"))}
    table, cells, p_zero, bad = Counter(), defaultdict(list), [], []
    for i, c in cases.items():
        r = ref[i]
        verdict, decision = read_statement(c["text"])
        r_fail, r_fail_default = r["error_p_zero_allowed"] == "TRUE", r["error"] == "TRUE"
        ok = (r["extracted"] == "TRUE" and verdict == ("fail" if r_fail else "pass")
              and decision == (r["decision_error_p_zero_allowed"] == "TRUE"))
        table[(c["grid"], c["kind"], "agree" if ok else "DISAGREE")] += 1
        row = [c["text"], r_fail, r["decision_error_p_zero_allowed"] == "TRUE",
               float(f"{float(r['computed_p']):.6g}")]
        if not ok:
            bad.append((c["text"], verdict, decision, r))
        elif r_fail != r_fail_default:
            p_zero.append(row)
        else:
            cells[(c["grid"], c["kind"], c["test"], r_fail)].append(row)
    print(f"{'grid':7}{'reported p':22}{'agree':>7}{'disagree':>10}")
    for grid, kind in sorted({k[:2] for k in table}):
        print(f"{grid:7}{kind:22}{table[(grid, kind, 'agree')]:>7}{table[(grid, kind, 'DISAGREE')]:>10}")
    print(f"total {len(cases)}; \"p = .000\" passed here and an error by the R default: {len(p_zero)}")
    statements = [row for key in sorted(cells) for row in rng.sample(cells[key], min(PER_CELL[key[0]], len(cells[key])))]
    p_zero_kept = rng.sample(p_zero, min(20, len(p_zero)))

    g_cells, g_table = defaultdict(list), Counter()
    for r in csv.DictReader(open(out_dir / "grim_r.csv")):
        exp = grim_expected(r)
        res = sc.grim(r["mean"], int(r["n"]), int(r["items"]))
        truncated = "truncation" in (res.note or "")
        ok = res.passed == exp and truncated == (exp is True and r["consistent"] == "FALSE")
        g_table["agree" if ok else "DISAGREE"] += 1
        if not ok:
            bad.append((r["mean"], r["n"], r["items"], res.passed, r))
        key = (r["consistent"], r["consistent_truncated"], exp is None)
        g_cells[key].append([r["mean"], int(r["n"]), int(r["items"]), r["consistent"] == "TRUE",
                             r["consistent_truncated"] == "TRUE"])
    print("GRIM", dict(g_table), {k: len(v) for k, v in sorted(g_cells.items())})
    means = [row for key in sorted(g_cells) for row in rng.sample(g_cells[key], min(GRIM_PER_CELL, len(g_cells[key])))]
    means += [m for m in (["5.19", 28, 1, False, False], ["5.19", 32, 1, True, True]) if m not in means]
    if bad:
        for b in bad[:20]:
            print("DISAGREE", b)
        raise SystemExit(f"{len(bad)} cases disagree: triage them before a fixture is written")

    versions = (out_dir / "versions.txt").read_text().strip() if (out_dir / "versions.txt").exists() else ""
    fixture = {
        "about": "Verdicts of R statcheck and R scrutiny on generated cases. Made by tests/reference; see its README.",
        "reference": versions,
        "compared": {"statements": len(cases), "means": sum(g_table.values())},
        "statement_columns": ["text", "error (pZeroError = FALSE)", "decision_error", "computed_p"],
        "statements": statements,
        "p_zero_statements": p_zero_kept,
        "mean_columns": ["mean", "n", "items", "consistent (default rounding)", "consistent (rounding = trunc)"],
        "means": means,
    }
    path = HERE / "reference_agreement.json"
    def dump(value) -> str:  # one case per line, so a change to the file is a readable diff
        if isinstance(value, list) and value and isinstance(value[0], list):
            return "[\n  " + ",\n  ".join(json.dumps(row, ensure_ascii=False) for row in value) + "\n ]"
        return json.dumps(value, ensure_ascii=False)

    body = ",\n".join(f" {json.dumps(k)}: {dump(v)}" for k, v in fixture.items())
    path.write_text("{\n" + body + "\n}\n", encoding="utf-8")
    print(f"wrote {path.name}: {len(statements)} statements, {len(p_zero_kept)} with p = .000, {len(means)} means, "
          f"{path.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main(Path(sys.argv[1]))
