# Classify the study (S4)

Input: `extractions/profile.json` (draft from `select_checklists.py detect`), `parsed/fulltext.md`.

1. Read the abstract, the methods overview and the analysis section.
2. Choose **design types** (DesignType enum; several may apply). Typical combinations:
   - a case–control comparison that also evaluates a classifier → `case_control`,
     `diagnostic_accuracy` (index test vs reference standard) and/or `prediction_model`;
   - a trial with an ML secondary analysis → `randomized_controlled_trial`, `prediction_model`;
   - a benchmark of algorithms on public datasets → `computational_benchmark`, `method_development`.
   Pick `diagnostic_accuracy` only when a test's agreement with a reference standard is
   evaluated; `prediction_model` when a model predicts an outcome or class for individuals.
   `theoretical_derivation`, `numerical_verification`, `narrative_review` and `commentary` are for
   work with no data of its own; only these let the rubric call data and code availability not
   applicable (and only when the flow passes completed and nothing empirical was extracted), so do
   not use them for a paper that analyses any data.
   - an analytic solution, bound or proof → `theoretical_derivation`; a deterministic numerical
     computation that checks it (error norms, convergence under refinement) → add
     `numerical_verification`. Use `simulation` instead for stochastic or exploratory simulation
     studies (Monte Carlo, agent-based, parameter sweeps that are the result themselves). A study
     whose design types are all analytic gets core checklist items about sampled units, allocation and
     statistical inference set not applicable by rule, and the THEORY-NUM checklist.
3. Confirm **profiles** (mixable). Keep a candidate only if the paper's own methods need its
   checklist (cue counts are a hint, not a decision). Fall back to `generic` if nothing fits.
4. Write, for each design type and profile, one rationale entry with a verbatim quote:

```json
{"status": "confirmed", "profiles": ["computational_ml", "signal_timeseries"],
 "design_types": ["cross_sectional", "prediction_model"],
 "rationale": [{"for": "prediction_model", "quote": "<verbatim>", "block_id": "jats:b31"}],
 "candidates": [...keep as detected...]}
```

   Profiles you considered and rejected may be recorded, with a reason (and a quote if one helps), in
   `rejected_profiles`: `[{"profile": "signal_timeseries", "reason": "no time series is acquired",
   "quote": "<verbatim, optional>"}]`. It is kept in `profile.json` for the reader; scripts ignore it,
   and only `profiles` selects checklists. Do not put rejected profiles in `rationale`, which is
   one entry per *chosen* design type and profile.

5. Run `python scripts/select_checklists.py select WORK` and also write a `study_designs`
   record (fragment `extractions/10_design.json`) with the same design types, setting,
   `n_sites`, `randomized`/`blinded`/`preregistration`/`prospective` (TriState; use
   `not_reported` when the paper is silent; `not_applicable` for a deterministic analytic design,
   which has no units to randomize, blind or preregister) and quoted evidence.
