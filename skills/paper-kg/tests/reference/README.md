# Reference agreement: paper-kg checks and the R tools

`reference_agreement.json` holds the verdicts of two R packages on generated cases.
`tests/test_reference_agreement.py` compares the checks with these verdicts. The test does not need R.

| Check | Reference | Cases compared | Cases in the file |
|---|---|---|---|
| `statcheck` (test statistic and reported p) | R `statcheck` 1.6.1 | 14,970 statements | 674 |
| `grim` (mean of integer data) | R `scrutiny` 1.0.0 | 3,002 means | 302 |

Result on the full set (R 4.3.3, 2026-12-24): the same verdict and the same decision error on every case, under
the three rules below. The recomputed p differs from the R value by less than 1 part in 10^12.

## Differences by design

| Case | R default | paper-kg | R option that gives the paper-kg result |
|---|---|---|---|
| `p = .000` | always an error | a rounded p: passes when the recomputed p can round to .000 | `pZeroError = FALSE` |
| Mean that is a truncated fraction (2.65 for 85/32 = 2.6562) | inconsistent | passes, with the note "consistent with truncation, not rounding" | `rounding = "trunc"` |
| `n * items >= 10^decimals` (every mean is attainable) | consistent | no verdict (`n/a`) | none |
| Half of the two-tailed p, sentence says "one-tailed" | an error | passes, with a note | `OneTailedTxt = TRUE` |

Truncation is the one rule that lowers sensitivity: 90 of the 514 means that `scrutiny` calls inconsistent pass
here by truncation.

## Differences in what is read (hand-made statements, not in the file)

| Statement | R `statcheck` | paper-kg |
|---|---|---|
| `t(28) = 2.20, ns` | read as p > .05 | not read |
| `Q(5) = 11.20, p = .048` (also Qb, Qw) | read | not read |
| `χ2 (3, N = 1,204) = 7.90, p = .048` | read | not read (thousands separator in N) |
| `t(28) = 2.20 (p = .036)`, `p-value = .036` | not read | not read |
| `t(28) = 2.20, P = .036`, `t(28) = 2.20; p = .036` | not read | read |
| `χ²(3) = 7.90, p = .048`, `p ≤ .05`, `t(28) = - 2.20` | not read | read |
| `t(28) = 2.20, p = 3.6e-2` | read as an error | read, passes |
| `r(48) = 1.30, p = .034` | not read | fails |
| `t(0) = 2.20, p = .036` | stops with an R error | not checkable |

## Make the file again

Needs R with the CRAN packages `statcheck` and `scrutiny`, and Python with `scipy`.

```bash
cd skills/paper-kg/tests/reference
python gen_cases.py /tmp/ref                       # 1. seeded cases -> statcheck_cases.csv, grim_cases.csv
LC_ALL=C.UTF-8 Rscript run_reference.R /tmp/ref    # 2. R verdicts   -> statcheck_r.csv, grim_r.csv
echo "statcheck 1.6.1, scrutiny 1.0.0, R 4.3.3 (2026-12-24)" > /tmp/ref/versions.txt
python build_fixture.py /tmp/ref                   # 3. compare all cases, then write reference_agreement.json
```

Step 3 prints the agreement table and stops without a file if a case disagrees outside the rules above.
