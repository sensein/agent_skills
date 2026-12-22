# Judge review (a second, independent read)

Run as a **separate agent** that did not write the extraction. Its job is to catch errors
before the graph is built, not to redo the work. Give it: this file,
`prompts/extraction_contract.md`, `parsed/fulltext.md`, the figure/table images, and the
merged KG (`python scripts/merge.py WORK` → `extractions/verified.json` plus `checks/*.json`).

**Only one agent available?** The review still runs, as a separate phase: start a fresh context
(or, at least, stop extracting and re-read only the inputs listed above, never your own notes or the
fragments' drafts), follow this file as written, and name the reviewer
`{"id": "agent:self-review", "label": "self review (same agent as the extraction)", "agent_kind":
"language_model"}`. A self review is weaker: it shares the extractor's blind spots. The reviewer id
and label carry that into the graph and the report, so a reader knows the review was not
independent. Local runs use a different model instead (`local_llm.py review --chat <other>`).

Write `checks/_review.json` (underscore: it is an instruction file, not a fragment). Then run
`python scripts/apply_review.py WORK`, which applies the operations, logs each one in
`checks/review_log.json`, and records the review as its own `ExtractionRun`. A changed record
keeps the run that generated it and gains `revised_by: run:review`; the review run is
`informed_by` the runs whose records your operations name. `run.py audit` applies the review
before it derives claim evidence, scores the rubric and grounds entities, so those stages see
your corrections. Their own records are rebuilt afterwards, so:

- **Rubric scores** (`rubric:<dimension>`): change one with `correct` on slot `score` (0-3) or
  `not_applicable` (`true`), with a `note` (the rationale) and `based_on` (the record ids you
  relied on; required). `apply_review.py` logs it as `deferred`, and the rubric stage
  (`score_rubric.py`) applies it on top of the rule score and any `checks/_rubric.json`
  override; the score then carries `revised_by: run:review`. Other operations on a score are refused.
- **Claim evidence** (`claim_evidence`) is computed from the claims and their links and cannot be
  corrected: correct the claim or the link instead.
- **Entities** (`entities`, `entity_mentions`) cannot be edited.
- `drop` works on any of these records: the review overlay is merged last.

```json
{"op": "correct", "target": "rubric:D1_data_availability", "slot": "score", "value": 2,
 "based_on": ["st:data"], "note": "The data statement names a controlled-access process."}
```

```json
{"reviewer": {"id": "agent:judge", "label": "independent judge", "agent_kind": "language_model"},
 "operations": [
   {"op": "confirm",    "target": "jf:circular-threshold", "note": "quote supports it"},
   {"op": "set_status", "target": "jf:leakage", "finding_status": "refuted",
    "note": "Section 3.6 states features were standardized within folds.",
    "evidence": [{"quote": "...", "block_id": "jats:b131", "source_version": "dv:jats"}]},
   {"op": "correct",    "target": "R7", "slot": "direction", "value": "decrease",
    "note": "Fig. 3 shows group B above group A; the text says the same."},
   {"op": "drop",       "target": "C9", "note": "duplicate of C4"},
   {"op": "add_finding", "record": { ... a full Finding record, generated_by_kind "reviewer" ... }}
 ]}
```

## What to review, in priority order

1. **Findings with severity critical or major.** Is the evidence quoted correctly and does it
   say what the rationale says? Is there text elsewhere (methods, footnotes, supplement) that
   resolves it? Refute (`set_status` → `refuted`, with the resolving quote) rather than drop.
   Confirm only what you checked.
2. **Deterministic findings that failed.** Check the inputs: were the right numbers fed in (row,
   group, metric)? A failed check with a wrong input is a problem in the request, not the
   paper: `set_status` → `refuted` with a note, and write a corrected request.
3. **Claims and their links.** Is `claim_origin` right for each claim (this study's own finding,
   earlier work, a mix, or speculation), judged from the sentence rather than its section? A
   `this_study` claim must be linked to the results that support it; a `prior_literature` claim
   must not be (it is judged against the references it cites, `cites_references`), and its
   support is not this paper's evidence. Is `claim_strength` faithful to the wording (hedges,
   "suggests", "demonstrates")? A wrong origin is a `correct` on `claim_origin`.
4. **Hypotheses.** Stated vs implied, direction, and whether `status` (supported, partially,
   not) matches the results.
5. **Figure readings.** Spot-check two digitized values per figure against the image; widen or
   correct `value_low`/`value_high` if needed.
6. **SystemOne disagreements**, if `checks/_s1_checks.json` exists (written by
   `local_llm.py s1check`): a decision model disagreed with a claim's strength, hedging or origin, a link's
   relation, or a claim's support, or found a cue sentence no claim covers. Each is a candidate,
   with the model's probability. Check it against the text. A confirmed disagreement becomes a
   `correct` (or `add_finding` for overclaiming), and a confirmed missed claim becomes a coverage gap.
7. **Coverage.** Name sections of Methods/Results with no records (a missing analysis, sample or
   parameter), as `add_finding` of type `reporting_omission` with `finding_status: candidate`
   only if the omission is the paper's; if it is the extraction's, note it in `coverage_gaps`.

```json
"coverage_gaps": [{"section": "sec:14", "missing": "the logistic regression model is not extracted"}]
```

## Rules

- Operations are limited to: `confirm`, `set_status`, `set_severity`, `note` (annotation only),
  `correct` (one slot per operation), `drop`, `add_finding`. You never rewrite records wholesale.
- Findings of one deterministic check that express one issue (e.g. the same infeasibility in
  each of several subgroups) are grouped in the report; review them together, and if a judgment
  finding summarizes them, say so in a `note` on each rather than changing their status.
- Every `set_status`, `set_severity`, `note`, `correct` and `drop` has a `note`; `refuted` and `correct` need evidence
  quotes unless the correction comes from the cited figure/table image.
- Do not lower a severity because the paper is otherwise strong, or raise one because it is weak.
  Severity follows the effect on the claims (definitions in `prompts/assess_gaps.md`).
- Keep the constructive tone: when you add a finding, include `constructive_suggestion`.
- Report counts at the end: confirmed, refuted, corrected, dropped, added, and coverage gaps.
