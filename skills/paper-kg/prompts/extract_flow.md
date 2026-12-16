# Extract the experimental flow (S5)

Read `prompts/extraction_contract.md` first. Work from `parsed/fulltext.md` (block ids, pages,
section paths, JATS table grids) and the figure/table images in `parsed/figures/` and
`parsed/tables/`. Run the five passes below as **parallel subagents** when you can; each writes
its own fragment. Give each subagent this file, the contract, the paper's work directory and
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
 "owners": {"A": ["grp:", "ss:", "pop:", "crit:", "sd:"], "B": ["mat:", "var:", "step:", "par:", "sw:", "ds:"],
            "C": ["an:"], "D": ["R", "sv:"], "E": ["RQ", "H", "C", "L", "link:"]}}
```

Every pass uses the planned ids when it refers to another pass's records, defines only the
records whose prefix it owns, and may add new ids with its own prefixes (listing them in its
final message so the coordinator can reconcile). After all passes, `merge.py` must report
0 dangling references; fix any by editing the referring record, not by inventing a target.

| pass | fragment | records |
|---|---|---|
| A design & sample | `extractions/10_design.json` | `study_designs`, `populations`, `eligibility_criteria`, `groups`, `sample_sets` (one per analysis whose N differs), `statements` missing from 02_components (ethics/IRB, consent, data/code availability); `organizations` and `grants` that a statement or the methods name but `02_components` does not already hold from the front matter (funders named only in the funding or competing-interests text, ethics committees, recruitment sites, data owners), each quoted, with ids `org:a1`, `grant:a1`, …; a statement you write yourself links them with `mentions_organizations` / `mentions_grants` (do not re-declare a `02_components` statement) |
| B materials & methods | `extractions/20_methods.json` | `materials` (stimuli, instruments, devices, questionnaires, pretrained models, reagents), `variables`, `process_steps` (ordered with `order` and `precedes`), `parameters` (every number that configures a step: thresholds, windows, rates, cutoffs, hyperparameters, seeds; `parameter_status: stated_without_value` when a parameter is named but not given), `software` (name, version only if printed), `datasets` |
| C analyses | `extractions/30_analyses.json` | `analyses` (test/model, software function as printed, `applied_to` sample sets, variables, covariates, `multiplicity_correction` as stated or absent, `validation_scheme`, `has_parameters`) |
| D results | `extractions/40_results.json` | `results` with `values` (StatisticValue: kind, value, comparator, CI, df, unit, groups, raw_text) from text, tables (`table_cell`) and figures (`figure_read`, see `read_figure.md`); `produced_by` the analysis; `sample_set`; `reported_in` figure/table ids |
| E argument | `extractions/50_argument.json` | `research_questions`, `hypotheses` (stated vs implied; confirmatory vs exploratory; predicted direction), `claims` (abstract, results, discussion, conclusion separately; `claim_strength`; `hedged`), `limitations` (author-stated), `evidence_links` (result→claim supports/partially_supports/contradicts/does_not_address; claim→hypothesis addresses; analysis→hypothesis tests; limitation→claim qualifies), each link with a rationale |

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
the numeral in `value` and the words, verbatim, in `raw_text` and the evidence quote.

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
- Claims are split so that each has one strength. "X is independent of Y and improves Z" is
  two claims.

## Then

```
python scripts/merge.py WORK            # 0 schema errors, 0 dangling references
python scripts/verify_quotes.py WORK    # read the dropped list and the unverified notes
```
Re-extract dropped records **from the source** (copy the exact words) — never paraphrase a
quote into a shape that passes. Report the verified/dropped counts honestly.
