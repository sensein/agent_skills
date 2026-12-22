# Assess methodological gaps, reporting omissions and inconsistencies

Run this after the flow passes (A–E) are merged and verified (`extractions/verified.json`),
the profile is confirmed, and `select_checklists.py select` has written
`checks/_checklist_todo.json`. Read `prompts/extraction_contract.md` first: every rule on
quotes, ids and "never" applies here.

**Tone: an internal audit with constructive review.** You are a colleague helping the authors
and future readers, not a referee deciding acceptance. Every problem you raise states what was
observed, why it matters for interpreting or reproducing the work, and what would resolve it.
Do not speculate about motives, and do not grade the science's importance.

You write three files, in this order:

| file | contents |
|---|---|
| `checks/check_requests.json` | numeric checks for `scripts/run_checks.py` to execute |
| `checks/checklists.json` | one `checklist_assessments` record per worklist item |
| `checks/judgment.json` | `findings` that need reading, not arithmetic, plus `negative_facts` |

Then run `python scripts/run_checks.py WORK` and `python scripts/compare_tables.py WORK`, read
`checks/checks_report.json`, and fix rejected requests (the reason says what was not located).

---

## Conventions (ids, runs, citing checks)

- **Runs.** `checks/check_requests.json` is an instruction file for `run_checks.py`, not a
  fragment: it holds `requests` only (the findings it yields carry `run:checks`). Each other
  file you write declares its own `extraction_runs` entry with `stage: "assess"`
  (e.g. `run:assess-checklists`, `run:assess-judgment`), `associated_agent: ["agent:host-model"]`,
  and `used` naming the document versions you read.
- **Checklist ids.** `checklist` is the worklist item's `checklist` value (`profile:<name>` for
  profile items); `item_id` is the last `:`-separated segment of the worklist `id`; the record id
  is `ca:<checklist>:<item_id>`.
- **Citing a deterministic check.** Finding ids written by `run_checks.py` are stable
  (`chk:<check>:<hash of check, concerns and inputs>`), so a judgment finding or checklist
  answer may cite one in `concerns` or `rationale`; rerun `run_checks.py` first so the id exists.
- **Derived arguments are scalars.** `derived` in a check request computes one number from
  located numbers; arguments that are lists or dicts (e.g. category counts) take located
  numbers directly. If a needed count is not printed, do not write the request; say so in a
  negative fact.
- **Quotes are verified.** `run.py audit` runs `verify_check_quotes.py`, which locates every
  quote in your files and fails the audit on any it cannot find. Copy quotes verbatim.

## 1. Check requests (arithmetic is done by code, never by you)

Read the `deterministic_checks` listed in `_checklist_todo.json` and look for every place in
the verified records where one applies. Write requests; **do not compute results yourself**,
and do not write a finding for anything a script can check.

```json
{"requests": [
  {"id": "cr:nyquist-1", "check": "sampling_nyquist",
   "args": {"sampling_rate_hz": 30, "cutoff_hz": 15, "filter_type": "lowpass"},
   "concerns": ["par:fps", "par:cutoff"],
   "title": "filter cutoff vs Nyquist",
   "finding_type": "methodological_gap", "severity_if_failed": "major",
   "rationale": "The cutoff and the frame rate are both stated in Methods.",
   "constructive_suggestion": "State the filter type and order, and confirm the cutoff is below fs/2 after any resampling."}
]}
```

Rules that `run_checks.py` enforces (a violating request is rejected, not run):

- `check` is a function in `scripts/checks/stats_core.py` (signature = allowed `args`). Profile
  families map as: `n_flow` → `parts_sum_to_whole` or `differential_exclusion`;
  `group_balance` → `group_balance_categorical` / `group_balance_continuous`;
  `percent_sum_100` → `percents_sum`. `cross_mention_equality` and `dangling_crossrefs` run
  automatically; for the first, link the two `StatisticValue` records with `same_quantity_as`.
- `concerns` are ids that exist: your records (`par:fps`, `R7`), table cells
  (`table4/cell/3,1`), tables, figures. Every finding names at least one; a finding about the
  paper as a whole names `pub`.
- **Every number in `args` must be locatable** in the verified quotes, numeric slots or cell
  text of the records in `concerns`. Pass printed values as text where precision matters
  (`"accuracy_text": "78.3%"`, `"reported_p_text": "p < .001"`).
- A value that is derived (e.g. the size of the other class) goes in `derived` as arithmetic
  over located numbers: `"derived": {"n_neg": "389 - 31"}`. Allowed: numbers, `+ - * /`,
  parentheses, `round()`. Say in `rationale` where each operand comes from.
- One request per independent comparison (e.g. one per table row of classifier metrics).
- **Every required argument is given.** A request missing one is rejected with the signature in
  the reason. Give `null` for a value the test does not have (`"df2": null` for a t test).
- **Sidedness.** `statcheck` and the automatic statcheck assume a two-sided p unless told
  otherwise. When the paper declares a one-tailed (one-sided) test for the statistic, pass
  `"two_sided": false` and cite the declaring sentence's record in `concerns`. The automatic check
  reads the declaration itself: a one-tailed statement in the statistic's own paragraph or (when
  the paper declares only one-tailed tests) anywhere in the text switches it to one-sided; a paper
  that declares both kinds leaves a mismatch only a one-sided p explains as not checkable.

High-yield requests to look for (any domain):

- classifier metrics with class sizes → `confusion_matrix_feasibility` (and `auc_ci_plausibility`)
- a sampling rate with any filter cutoff or analyzed frequency → `sampling_nyquist`
- duration, frame count and rate stated together → `duration_frames_rate`
- enrolled vs analyzed counts per group → `differential_exclusion`
- subgroup counts and the total → `parts_sum_to_whole`; percentages of one variable → `percents_sum`
- means of integer-valued scales with n → `grim`; bounded scales → `mean_sd_plausibility` with `lo`/`hi`
- an effect size printed with n per group and a p → `effect_size_p_coherence`
- a t statistic printed with each group's mean ± SEM (or SD) and n → `t_from_summary`
  (`spread_kind: "sem"` or `"sd"`, `df_text` when the df is printed); the most useful check for
  small two-group studies: it recomputes Welch and pooled t at the printed precision
- an estimate with CI and p → `ci_p_coherence`
- the number of tests performed vs the correction reported → `multiplicity_count` (a count written
  in words, "seven of the forty comparisons", is located like a numeral: pass 7 and 40)
- a worked example in the text (e.g. a ratio explained with numbers) → `log_ratio_worked_example`

Already automatic (no request needed): statcheck on printed test statistics, k/n (%) in text
and in tables with an N header or total row, CIs containing estimates, zero SDs, mixed decimal
precision per column, cross-references to missing floats, uncited floats, float numbering,
table route discrepancies, and statements printed in two places that must agree: the same test
statistic with different p-values, a caption's significance legend against the significance level the
Methods declare (and its own ordering, and one mark across captions), and a caption's error bars against
the spread the Methods say all data use. These are findings about the paper, linked to the figure and to
the results and claims whose evidence cites the blocks; do not request them again.

## 2. Checklist assessments

For **every** item in `_checklist_todo.json` → `items`, write one record. Search the sections
the item's `look_in` names, then the rest of the paper, then retrieved supplements.
Items listed under `design_not_applicable` are not in `items`: `select_checklists.py` already set
them not applicable by rule (every confirmed design type is analytic) in
`checks/checklist_design_na.json`; do not assess them again.

```json
{"id": "ca:STROBE-2007:12a", "label": "STROBE 12a statistical methods",
 "checklist": "STROBE-2007", "item_id": "12a", "item_text": "<copied from the worklist>",
 "verdict": "partially_reported",
 "searched_sections": ["sec:13", "sec:16"],
 "concerns": ["an:mwu-region"],
 "extraction_method": "text_stated", "confidence": 0.8,
 "evidence": [{"quote": "...", "block_id": "jats:b88", "source_version": "dv:jats"}],
 "rationale": "Tests are named; confounder handling is not described."}
```

- `verdict`: `reported`, `partially_reported`, `not_reported`, `not_applicable`, `unclear`.
- `reported` / `partially_reported` need a verified quote. `not_reported` needs
  `searched_sections` (section ids from `extractions/02_components.json`, plus `supp:*` ids you
  could read) and `extraction_method: "computed"` with a rationale naming what you looked for.
- `not_applicable` needs a rationale tied to the design (e.g. no randomization in an
  observational study): either quote the design statement (`text_stated`) or, when the item
  concerns something absent, use `extraction_method: "computed"` like `not_reported`. An
  `inferred` answer without a quote fails validation (I1).
- If the item could be in an unretrieved supplement, say so in `rationale` and use `unclear`,
  not `not_reported`. Deferred is a legitimate outcome.
- Do not raise a finding for every `not_reported` item; the report summarizes them. Raise a
  finding only when the omission blocks interpretation or reproduction (section 3).

## 3. Judgment findings

Findings that need reading and reasoning. Each is one problem, scoped to the records it
concerns.

```json
{"id": "jf:circular-threshold", "label": "threshold chosen on the evaluation data",
 "title": "Decision threshold appears tuned on the same data used to report accuracy",
 "finding_type": "methodological_gap", "check_id": "judgment.leakage",
 "severity": "major", "finding_status": "candidate",
 "concerns": ["an:dt-cv", "R12"], "guideline_items": ["TRIPOD-AI-2024:12c", "REFORMS-2024:5.3"],
 "generated_by_kind": "judgment", "extraction_method": "inferred", "confidence": 0.6,
 "evidence": [{"quote": "...", "block_id": "jats:b120", "source_version": "dv:jats"}],
 "rationale": "What was observed and why it matters, in two to four sentences.",
 "suggested_verification": "What a reader could check to confirm or refute this.",
 "constructive_suggestion": "What the authors could report, add or rerun."}
```

- `finding_status`: `candidate` for anything that depends on your reading. `confirmed` only when
  the quotes alone establish it (e.g. the paper says two different numbers for one quantity).
- Severity: `critical` (invalidates a main claim as stated), `major` (materially limits a main
  claim or blocks reproduction), `minor` (limits interpretation of a secondary result or
  reporting quality), `info` (worth knowing, no effect on claims).
- Evidence quotes are mandatory, even for absences: quote the closest thing the paper does say.
- `guideline_items` cite worklist items as `<checklist>:<item_id>`.

What to look for (use the profile's `robustness_flags` and `why` fields as prompts):

- **Design vs claim:** causal or general language from an associational, single-site or
  convenience sample; claims about a population the sample does not represent.
- **Comparison validity:** group imbalance on variables that could explain the effect
  (age, sex, data quality, missingness); exclusions that differ by group.
- **Analysis:** multiple comparisons without correction or a stated family; tests that do not
  match the data (paired vs unpaired, distributional assumptions); effect sizes defined or
  computed inconsistently; one-sided tests not justified.
- **Prediction/ML:** information leakage (feature selection, tuning or normalization outside
  the cross-validation loop; subject overlap across folds); class imbalance without matching
  metrics; no external or held-out validation; no calibration; no baseline.
- **Measurement:** unvalidated instruments or derived measures; parameters (windows,
  thresholds, scales) chosen without justification or sensitivity analysis; preprocessing that
  could create the effect (e.g. interpolation of missing data that differs by group).
- **Internal consistency:** numbers, definitions, units or ranges that differ between abstract,
  text, tables, figures and captions; a figure trend that contradicts the text; a hypothesis
  that changes direction between Introduction and Results.
- **Overclaiming:** `claims` whose `claim_strength` exceeds the supporting `results`
  (see `evidence_links` and `prompts/extract_flow.md` pass E).
- **Reproducibility:** materials, data, code, parameters or software versions needed to rerun
  the analysis that are not reported or not accessible (complements `checks/artifacts.json`).

## 4. Negative facts

When an absence matters to the rubric or a finding (no data availability statement, no code
link, no preregistration, no software versions), record it. The artifact probe (`run.py audit`) writes its own
negative facts (each only when it applies) and reserves their ids: `nf:no-data-statement`, `nf:no-code-statement`, `nf:no-repository-link`,
`nf:no-software-versions`, `nf:no-registration`. Do not reuse them; record a different absence, or none when the
probe covers it:

```json
{"id": "nf:no-sample-size-justification", "label": "no sample-size justification",
 "statement_text": "The paper does not say how the sample size was chosen (no power analysis or rationale).",
 "searched_sections": ["sec:5", "sec:12", "sec:20"], "searched_sources": ["dv:jats", "dv:user_pdf"],
 "extraction_method": "computed", "rationale": "Searched for power, sample size, effect size, justified, determined."}
```

## Before you finish

- `python scripts/merge.py --validate-only checks/checklists.json` and the same for
  `checks/judgment.json`: 0 errors.
- Every worklist item has exactly one assessment; report the counts by verdict.
- Every finding has `concerns`, evidence, a rationale and, unless `info`, a
  `constructive_suggestion`.
