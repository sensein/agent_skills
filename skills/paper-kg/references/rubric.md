# Reproducibility rubric

Eight dimensions, each scored 0–3. Every score needs `based_on` records (statements, artifact
probes, findings, negative facts, parameters); a dimension with nothing to assess is
`not_applicable` with a reason. SHACL shape I9 enforces this.

| dimension | 0 | 1 | 2 | 3 |
|---|---|---|---|---|
| D1 data availability | no statement | "on request", or restricted with no process | controlled access with a named repository or process | public, persistent identifier, license, reachable on the check date |
| D2 code availability | none | tools named only | repository exists, incomplete or unversioned | archived release (DOI or tag), license, runnable entry point |
| D3 computational environment | nothing | software named | versions given | lockfile, container or workflow |
| D4 method and parameter completeness | key steps missing | steps named, parameters missing | most parameters stated | all parameters, defaults and decision rules stated or in code |
| D5 materials, stimuli, instruments | unavailable | described only | on request or licensed | openly available, or standard with identifiers |
| D6 analysis transparency | no detail | tests named | tests, software functions, exclusions | preregistration or analysis plan; all analyses reported |
| D7 result verifiability | summary claims only | statistics partially reported | full statistics; deterministic checks pass | source data for figures and tables provided |
| D8 generalizability | not discussed | limitations noted | population, setting and device described and bounded | external validation or replication |

`scripts/score_rubric.py` suggests each score with fixed rules from the graph (listed in its
docstring). Rules that decide not-applicable and what counts against D4:

The guiding rule: **a not-applicable answer must never hide a reproducibility gap.** When n/a is
not allowed, the dimension is scored normally (0 when nothing is shared) and the rationale says
why n/a was refused.

- **"Nothing empirical / no code" n/a (D1, D2)** needs all three of:
  (a) the flow passes completed: `state.json` records every pass A–E `done` (stages.flow.passes,
  written by `local_llm.py flow` or `status.py --pass`) and its fragment exists; a pass with no
  recorded status counts as not completed, so a failed or unrecorded extraction is never read as
  "nothing there";
  (b) every declared design type (profile.json and StudyDesign records) is non-empirical:
  the analytic designs `theoretical_derivation` and `numerical_verification`, or
  `narrative_review` or `commentary` (`pkglib.NON_EMPIRICAL_DESIGN_TYPES`, the one place the set is
  defined, built from `pkglib.ANALYTIC_DESIGN_TYPES`). No declared design type is not enough;
  systematic reviews and meta-analyses extract data, and `other` / `method_development` are not
  known to be data-free, so they do not qualify;
  (c) no `nf:no-data-statement` (D1) / `nf:no-code-statement` (D2) negative fact, no empirical
  record (`pkglib.empirical_evidence`, the same test as the analytic consistency guard:
  populations, sample sets, groups, ethics or consent statements, analyses other than a
  numerical verification naming no test, and statistic values other than a numerical check's error norm, convergence order or asymptotic value (a review that reports pooled
  numbers is scored, never n/a), nor
  the dimension's own records (D1: dataset, data statement, dataset probe; D2: software, code
  repository probe, code statement, and any analysis, since an analysis runs code; so a numerical
  verification keeps D2 and D3 scored).
- **D4 not applicable** when D1 and D2 are both not applicable by the rule above, no parameter
  was extracted and no parameter/method finding exists: a derivation rests on its assumptions and
  equations, which D6 and D8 score.
- **Checklist-driven n/a (D1, D2, D3)**: the checklist answers every item of the dimension's
  topic (`data_availability`; `code_availability`, `code`; `software`) `not_applicable`, and
  nothing in the graph contradicts it. A dataset record (withheld ones included), a result or
  analysis, a software record, an availability negative fact (`nf:no-data-statement`,
  `nf:no-code-statement`, `nf:no-repository-link`, `nf:no-software-versions`), or the
  dimension's own statement or probe each block it; the score then follows the normal rules and
  the rationale names the contradicting records.
- **D3 not applicable** also when D2 is not applicable and no software is named. D3 rests on the
  software checklist assessments, else the analyses run without named software, else the
  availability negative facts; only when n/a was refused and no record at all exists is the
  publication record its basis (said in the rationale), since a scored dimension needs one (I9).
- **D2 repositories**: a code repository that is linked but could not be checked (offline,
  blocked, or the host API rate limited, HTTP 403/429, recorded as `api_status=rate_limited` in
  the probe's repo features) scores 1 with the probe as its basis and "rescore after an online
  probe"; a rate-limited API is not read as "no license" or "no release". A repository is dead
  only when its host API answers 404 and its page does not answer; an API 404 with a live page
  (a GitLab group, for instance) is recorded as a webpage, not a repository. A Dataset whose
  `source_url` is on a code host stays a dataset (D1), not code (D2).
- **D4 parameter/method findings**: a finding counts against D4 when it is not refuted (so
  `candidate` and `not_checkable` findings count, as well as `confirmed`), its severity is major
  or critical, and it is a `reporting_omission` or `reproducibility_barrier`, or any other
  non-passing type that `concerns` a parameter or process step. A score of 3 needs at least 90%
  of parameters stated with a value and no such finding. The rationale lists them by type and
  severity, also when only steps (no parameters) were extracted (score 1) or nothing was (0);
  they are part of the basis in every branch.

**Analytic studies.** When every design type of the paper is `theoretical_derivation` or
`numerical_verification` (deterministic work with no sampled units), the rules change for three
dimensions, by rule and stated in each rationale. One decision, `pkglib.analytic_study`, is used by
the rubric, `claim_evidence.py`, checklist selection and the extraction passes: the design types of
the confirmed `extractions/profile.json` (the graph's `study_designs` only when there is no
confirmed profile), overruled when the graph holds empirical records (populations, sample sets,
groups, ethics or consent statements, analyses other than a test-free numerical verification, statistic values other than a numerical check's error norm, convergence order or asymptotic value):
- D6: preregistration, randomization and blinding do not apply. 3 = derivation steps name their
  equations, assumptions are stated and every analysis is tied to software (or there is none);
  2 = derivation steps with equations plus assumptions or software-tied analyses; 1 = derivation
  steps, equations or tests named; 0 = nothing.
- D7: a result counts as supported when it carries statistics **or** is `derived_by` a derivation
  step that names its equations (`implements_equations`, or an Equation among its inputs or
  outputs). This applies to analytic studies only: in an empirical or mixed study a derivation step
  does not stand in for statistics. The levels are otherwise unchanged.
- D8: the validity range stated by assumptions (a `scope`, or kind `parameter_regime`) counts as the
  setting described; with no limitation stated it scores 1.
A study mixing analytic and empirical design types is scored by the general rules.

The rationale of each score says which rule applied. The model reviews them in `checks/_rubric.json` and may override a dimension with
a score, a rationale and known `based_on` ids; overrides without these are refused. The report
shows the rule score next to the final score.

The overall result is the per-dimension profile plus a weighted total. Weights come from the
confirmed profiles (`rubric_weights`, the maximum across profiles; default 1). Not-applicable
dimensions are excluded from both total and maximum.

Two further outputs:
- **Robustness flags** (e.g. single site, single device, convenience sample, class imbalance),
  proposed from the profiles' `robustness_flags` and confirmed by the model with evidence.
- **Minimum additional information needed to reproduce**, from negative facts and parameters
  without values.

Artifact availability is an observation on the check date (`checked_at`), not a claim of the
paper.
