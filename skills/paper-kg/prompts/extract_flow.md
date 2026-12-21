# Extract the experimental flow (S5)

Read `prompts/extraction_contract.md` first. Work from `parsed/fulltext.md` (block ids, pages,
section paths, JATS table grids) and the figure/table images in `parsed/figures/` and
`parsed/tables/`. Run the five passes below as **parallel subagents** when you can; each writes
its own fragment (a single agent runs them in sequence: see "One agent, in sequence" below). Give each subagent this file, the contract, the paper's work directory and
the list of local ids already used (figures, tables, references, equations, document versions)
plus the id prefixes assigned to the other passes, so ids never collide.

## Step 0: id plan (coordinator, before the passes)

Passes reference each other's records (a result is `produced_by` an analysis, which is
`applied_to` a sample set from pass A and uses variables from pass B). Before starting them,
the coordinator reads the abstract, methods and results once and writes
`extractions/_idplan.json` (underscore: not a fragment, never merged):

```json
{"groups": {"grp:case": "participants with the condition", "grp:control": "comparison participants"},
 "sample_sets": {"ss:all": "everyone enrolled", "ss:task3": "participants with usable data for task 3"},
 "variables": {"var:outcome": "...", "var:feature-a": "..."},
 "process_steps": {"step:acquire": "...", "step:filter": "..."},
 "analyses": {"an:groupdiff": "...", "an:classifier": "..."},
 "hypotheses": {"H1": "...", "H2": "..."},
 "research_questions": {"RQ1": "..."},
 "owners": {"A": ["grp:", "ss:", "pop:", "crit:", "sd:", "stmt:a", "org:a", "grant:a"],
            "B": ["mat:", "var:", "step:", "par:", "sw:", "ds:", "asm:"],
            "C": ["an:"], "D": ["R", "sv:"], "E": ["RQ", "H", "C", "L", "link:"]}}
```

Ids that pass A mints for records the front matter lacks are numbered in its own space: statements
`stmt:a1`, `stmt:a2`, …, organizations `org:a1`, …, grants `grant:a1`, … (front-matter records from
`02_components.json` keep their ids: `stmt:…`, `org:1`, `grant:…`; the `a` keeps the two apart).
They need no entry in the id plan unless another pass refers to them.

Every pass uses the planned ids when it refers to another pass's records, defines only the
records whose prefix it owns, and may add new ids with its own prefixes (listing them in its
final message so the coordinator can reconcile). After all passes, `merge.py` must report
0 dangling references; fix any by editing the referring record, not by inventing a target.

| pass | fragment | records |
|---|---|---|
| A design & sample | `extractions/10_design.json` | `study_designs`, `populations`, `eligibility_criteria`, `groups`, `sample_sets` (one per analysis whose N differs; `unit_of_analysis` names what one counted unit is, in the paper's words: participant, animal, session, trial, cell, image, site), `statements` missing from 02_components (ethics/IRB, consent, data/code availability); `organizations` and `grants` that a statement or the methods name but `02_components` does not already hold from the front matter (funders named only in the funding or competing-interests text, ethics committees, recruitment sites, data owners), each quoted, with ids `org:a1`, `grant:a1`, …; a statement you write yourself links them with `mentions_organizations` / `mentions_grants` (do not re-declare a `02_components` statement) |
| B materials & methods | `extractions/20_methods.json` | `materials` (stimuli, instruments, devices, questionnaires, pretrained models, reagents; apparatus arrangement: a device housed in or mounted on another names it in `part_of`, and the arrangement itself, such as opposite walls or a height, goes in `description` with its sentence as evidence), `variables`, `process_steps` (ordered with `order` and `precedes`), `parameters` (every number that configures a step: thresholds, windows, rates, cutoffs, hyperparameters, seeds; `parameter_status: stated_without_value` when a parameter is named but not given), `software` (name, version only if printed), `datasets`, `assumptions` (ids `asm:`; see "Theoretical and numerical papers"), derivation steps (`process_steps` with `step_type: derivation`) |
| C analyses | `extractions/30_analyses.json` | `analyses` (test/model, software function as printed, `applied_to` sample sets, variables, covariates, `multiplicity_correction` as stated or absent, `validation_scheme`, `has_parameters`) |
| D results | `extractions/40_results.json` | `results` with `values` (StatisticValue: kind, value, comparator, CI, df, unit, groups, raw_text) from text, tables (`table_cell`) and figures (`figure_read`, see `read_figure.md`); `produced_by` the analysis (or `derived_by` the derivation step, for an analytic result); `sample_set`; `reported_in` figure/table ids |
| E argument | `extractions/50_argument.json` | `research_questions`, `hypotheses` (stated vs implied; confirmatory vs exploratory; predicted direction), `claims` (abstract, results, discussion, conclusion separately; `claim_origin`; `claim_strength`; `hedged`; `cites_references`), `limitations` (author-stated), `evidence_links` (result→claim supports/partially_supports/contradicts/does_not_address; claim→hypothesis addresses; analysis→hypothesis tests; limitation→claim qualifies), each link with a rationale |

### One agent, in sequence

Without subagents, run the passes in the order A, B, C, D, E in one context, after step 0:
each pass reads the fragments already written, so references resolve as you go. Pass E then sees
pass D's result ids and writes result→claim links **directly** in `50_argument.json` as
`evidence_links`; `_pending_links.json` and `55_links.json` are only for passes run in parallel.
Validate each fragment (`merge.py --validate-only`) before starting the next.

### A pass that fails or is blocked

If a pass cannot finish (a tool or content filter stops the reply, the context runs out), record it
and go on with the others: `python scripts/status.py WORK --pass D blocked --reason "content
filter"` (or `failed`; give a reason without paper text). `status.py` names it as the next step
and the report lists it as a coverage gap until the pass is redone and recorded with
`--pass D done`. Local runs (`local_llm.py flow`) record this themselves and retry a failed pass
as smaller requests by section.

### Linking across passes run in parallel

Pass E usually runs alongside pass D, so result ids may not exist yet when E writes its links.
E then writes the result→claim links it cannot resolve to `extractions/_pending_links.json`
(underscore: never merged), one entry per link:

```json
[{"claim": "C3", "result_description": "classifier accuracy on the held-out set (Table 2, row 1)",
  "relation": "partially_supports", "rationale": "why"}]
```

After pass D, the coordinator (or a short follow-up pass) resolves each entry to concrete result
ids in `extractions/55_links.json` (link ids with the pass-E `link:` prefix, numbered after E's own), gives every result its `produced_by`, and deletes the pending
file. An entry whose evidence no result captures is reported, not invented. Limitation→claim
qualification is an EvidenceLink (`qualifies`, with a rationale); leave `Limitation.qualifies`
unset so it is stated once.

Negative facts (something the paper does not report) belong to the gap step
(`assess_gaps.md`), not to the extraction passes; `artifacts/probe.py` already emits the
standard ones (data, code, repository, software versions, registration).

Numbers written as words ("twenty-five participants") are StatisticValues like any other: put
the numeral in `value` and the words, verbatim, in `raw_text` and the evidence quote. The
verifier reads number words ("seventeen", "twenty-five", "two hundred"), so `value: 25` matches
the quote "twenty-five participants". The other printed forms it accepts are listed in
`references/graph_model.md` ("Numbers in quotes").

## Theoretical and numerical papers

A derivation, proof or analytic solution (design type `theoretical_derivation`), and a deterministic
numerical check of it (`numerical_verification`), are extracted with the same records, plus these:

- **Assumptions** (pass B, ids `asm:`): every assumption, ansatz, boundary or initial condition,
  approximation or parameter regime the paper states, as an `Assumption` with `statement_text`,
  `assumption_kind` (modeling, ansatz, boundary_condition, initial_condition, approximation,
  parameter_regime, other), `scope` when stated, and `author_stated`. Do not record them as
  limitations or hypotheses: a Limitation is a stated weakness, a Hypothesis a prediction put to a
  test. Records that rest on an assumption name it in `assumes` (a derivation step, an analysis, a
  result or a claim).
- **Derivation steps** (pass B): a `ProcessStep` with `step_type: derivation` per step the paper
  takes, `inputs` the equations it starts from, `outputs` the equation it arrives at,
  `implements_equations` the equations or identities it applies, `assumes` the assumptions it
  invokes, ordered with `order` and `precedes`. Equation ids come from `02_components.json`. This is
  how links between equations are stated; SHACL rule I25 rejects a derivation step that names no
  equation (or a rationale saying why).
- **Analytic results** (pass D): a `Result` derived analytically names its step in `derived_by`
  (SHACL I7 accepts `produced_by`, `derived_by` or a rationale); do not invent an Analysis for a
  derivation. A numerical verification is an `Analysis` (`analysis_type: numerical_verification`,
  software and resolution parameters as stated), and its results carry `produced_by` that analysis
  and, when they check a derived result, the same `derived_by`.
- **Numbers** of a verification are StatisticValues: `error_norm` (name the norm and whether it is
  absolute or relative in `measured_quantity`), `convergence_order` (the observed or proven order,
  with the refined quantity, grid spacing or time step, in `measured_quantity`), `asymptotic_value`
  (a limit or leading-order coefficient, with the limit taken in `measured_quantity`).
- **Design** (pass A): no populations or sample sets when there are no sampled units (a run at one
  resolution is not a sample); `randomized`, `blinded` and `preregistration` are `not_applicable`.

## What "complete" means

- **Every number that the paper uses to make a point is a StatisticValue** with its own evidence:
  Ns per group and per analysis, percentages, means/SDs, test statistics, p-values (with the
  comparator as printed: `p < .01` is `comparator: lt, value: 0.01`), effect sizes (record the
  **definition** in `measured_quantity` if stated, else write "definition not stated"),
  CIs, AUCs, accuracies, ORs, correlations.
- **Every N the paper reports anywhere** (abstract, methods, tables, figure titles/legends,
  captions) is captured, because N flow is checked across them.
- **Every parameter** is a Parameter record linked from its step (`has_parameters`), including
  ones whose value is missing. Missing values matter for reproducibility.
- **Each place a quantity is defined differently** (e.g., a scale range written two ways, an
  equation whose sign contradicts its name) is extracted as written, twice if need be.
- Hypotheses link to the variables and groups they concern; results link to the analysis that
  produced them (or carry a `rationale` saying no analysis is described: that is a finding).
  SHACL rule I7 rejects a Result with neither `produced_by` nor `rationale`.
- **Every Methods sentence that states something is cited by a record**: apparatus and its
  arrangement, schedules and durations (a stated duration such as "approximately 6 weeks" is a Parameter),
  monitoring, safety or welfare checks and stopping criteria (a ProcessStep), and the sentence naming the dependent measures
  (one Variable each). `run.py verify` measures this (`checks/coverage_report.json`) and lists the
  uncited ones for a gap pass (`prompts/extract_gaps.md`).
- Claims are split so that each has one strength. "X is independent of Y and improves Z" is
  two claims.
- Every claim has a `claim_origin`, read from the sentence itself, not from its section:
  `this_study` ("we found", "our results show", a number from this paper's results),
  `prior_literature` ("has been shown", "previous studies reported", a citation marker carrying the
  finding), `mixed` (one sentence comparing or combining the two: "consistent with [12], we
  found"; split it into two claims when the parts can stand alone), `speculative` (a conjecture,
  implication or proposal that no data here or cited tests). Introduction claims are mostly
  `prior_literature` and Results claims mostly `this_study`, but a Discussion sentence can be any of
  them. A `this_study` or `mixed` claim gets a result→claim (or analysis→claim) link (SHACL I21). A
  `prior_literature` or `mixed` claim lists the references whose markers are in its quoted sentence
  in `cites_references` (reference ids from `02_components.json`); leave it empty when you are not
  sure: the verifier reads the markers in the verified sentence, and drops a listed reference no
  marker there confirms. A literature claim with no marker needs a `rationale` (I22): this includes a sentence whose
  citation marker sits in a neighbouring sentence, since the verifier reads only the markers in the sentence(s) that
  contain the quoted words (a marker just after the quote counts).
  A `this_study` claim about scope or open questions ("we cannot say whether...") that no result supports still
  needs its I21 link: link the analysis or result it is about with `does_not_address` and say why in the rationale.

## Then

```
python scripts/merge.py WORK            # 0 schema errors, 0 dangling references
python scripts/verify_quotes.py WORK    # read the dropped list and the unverified notes
python scripts/coverage.py WORK         # Methods sentence coverage; then prompts/extract_gaps.md
```
(`python scripts/run.py verify WORK` runs all three.)
Re-extract dropped records **from the source** (copy the exact words) — never paraphrase a
quote into a shape that passes. Report the verified/dropped counts honestly.
