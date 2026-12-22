# Reporting-guideline checklists

Each `*.yaml` file in this directory is one itemized, paraphrased reporting guideline. The audit stage uses these files to anchor findings: a `Finding.guideline_item` holds an item id such as `STARD-2015:13a`. These files are data. Nothing in them is specific to any one paper.

## File format

```yaml
id: STARD-2015                      # stable guideline id; item ids are <id>:<item>
title: ...
url: ...                            # official source (null only for the internal core list)
citation: "..."                     # included only where the reference is certain
applies_to_design_types: [diagnostic_accuracy]   # DesignType enum values (schema/paper_kg.yaml)
requires_ml: true                   # optional; selected only when machine learning is involved
license_note: ...
items:
  - id: STARD-2015:13a              # official numbering where known
    numbering: approximate          # optional; present when the id is topic-based or the number is uncertain
    topic: blinding                 # free-text grouping key
    text: "..."                     # one-sentence paraphrase, never verbatim
    look_in: [methods]              # SectionRole enum values to search
    default_severity_if_missing: major   # Severity enum: critical | major | minor | info
    not_applicable_to_design_types: [theoretical_derivation, numerical_verification]   # optional, see below
```

Optional fields: `select_by_design_type: true` at the top selects the guideline whenever the
design types meet `applies_to_design_types`, whichever profiles were confirmed (used by
`THEORY-NUM`). An item's `not_applicable_to_design_types` sets it not applicable by rule when
**every** confirmed design type is listed: it leaves the worklist and is written, with the rule as
its rationale, to `checks/checklist_design_na.json` (core uses it for items about sampled units,
allocation and statistical inference in analytic studies). The rule is withheld, and the items stay
on the worklist, when the extracted graph holds empirical records that contradict an all-analytic
classification (`pkglib.empirical_evidence`; listed under `design_na_withheld` in
`checks/_checklist_todo.json`, and raised by run_checks as `design_classification_consistent`).
While the rule applies, it decides its items: a model assessment of the same item id in another
checks file (a stale `checks/checklists.json`) is dropped at merge, with a note on stderr and in the report. The rule file is applied only while the inputs hold no empirical record; when they do (select ran before the flow extracted them), it is withheld at merge, the model records stay, and a note asks for select to be re-run.

`default_severity_if_missing` is a starting point. The judge may raise or lower it with a stated reason, for example when the missing item bears directly on a headline claim.

## How selection works

1. `core` always applies. Its `applies_to_design_types` lists every DesignType value.
2. The study-type classifier (S4) emits one or more design types, with the cues that fired.
3. The domain classifier picks one or more profiles from `../profiles/*.yaml`, or falls back to `generic` when no profile reaches its `min_cue_hits` threshold.
4. The candidate guidelines are the union of the selected profiles' `guidelines` lists. A guideline is then applied only if its `applies_to_design_types` intersects the detected design types. A guideline can also be selected directly by that intersection when no profile lists it (the generic profile, or `select_by_design_type`).
5. A guideline with `requires_ml: true` (ML-REPRO) is selected only when machine learning is involved: the `computational_ml` profile is confirmed, a design type is `prediction_model`, an extracted Analysis is of type classification, clustering or dimensionality reduction or has a validation scheme, or an entity mention is of type `model_or_architecture`. A regression counts when a result it produced carries a prediction or validation metric (AUC, accuracy, precision, recall, sensitivity, specificity, F1, error rate, RMSE). A simulation or benchmark without a learned model is covered by `core`. The decision is made at the first `select` and stored with its reasons (`ml_decision` in `checks/_checklist_todo.json`); a later `select` keeps it, and when new evidence contradicts a "no machine learning" decision it adds ML-REPRO with a flag in `selection_reasons`, a note, and its items marked `added_on_reselect` on the worklist.
6. The selection and its reasons (design types, profiles, cues) are recorded in the output, so the choice can be audited.

Several guidelines often apply at once. For example, an observational study of a diagnostic classifier can select STROBE, STARD, and TRIPOD+AI.

## Paraphrase and licensing

Every item is a short paraphrase written for audit use, not the official wording. Copyright in the official checklists belongs to their authors and publishers. Use the official documents, linked below, for authoritative wording, explanations, and extensions. Items with `numbering: approximate` either belong to a guideline without numbered items (MDAR, COBIDAS) or have a number that could not be confirmed with certainty.

## Guidelines

| id | title | url | items |
|---|---|---|---|
| `core` | Core domain-generic methodological checklist (internal) | none | 43 |
| `STROBE-2007` | STrengthening the Reporting of OBservational studies in Epidemiology | https://www.strobe-statement.org/ | 34 |
| `STARD-2015` | Standards for Reporting of Diagnostic Accuracy Studies | https://www.equator-network.org/reporting-guidelines/stard/ | 34 |
| `TRIPOD-AI-2024` | TRIPOD+AI (prediction models using regression or machine learning) | https://www.tripod-statement.org/ | 52 |
| `CONSORT-2010` | CONsolidated Standards Of Reporting Trials (2010; see note on CONSORT 2025) | https://www.equator-network.org/reporting-guidelines/consort/ | 37 |
| `ARRIVE-2.0` | Animal Research: Reporting of In Vivo Experiments 2.0 (Essential 10 and Recommended Set) | https://arriveguidelines.org/ | 38 |
| `MDAR-2021` | Materials Design Analysis Reporting framework | https://doi.org/10.1073/pnas.2103238118 | 25 |
| `PRISMA-2020` | Preferred Reporting Items for Systematic reviews and Meta-Analyses | https://www.prisma-statement.org/ | 42 |
| `CLAIM-2020` | Checklist for Artificial Intelligence in Medical Imaging (2020 numbering) | https://doi.org/10.1148/ryai.2020200029 | 42 |
| `COBIDAS-MRI-2017` | OHBM COBIDAS best practices for MRI (audit subset) | https://doi.org/10.1038/nn.4500 | 22 |
| `REFORMS-2024` | Reporting standards for Machine Learning based Science | https://reforms.cs.princeton.edu/ | 32 |
| `ML-REPRO` | NeurIPS paper checklist and ML Reproducibility Checklist | https://neurips.cc/public/guides/PaperChecklist | 28 |
| `SRQR-2014` | Standards for Reporting Qualitative Research | https://www.equator-network.org/reporting-guidelines/srqr/ | 21 |
| `THEORY-NUM` | Theoretical derivations and their numerical verification (internal) | none | 10 |

Not yet included: CHEERS (economic evaluations), SPIRIT (trial protocols), and the CONSORT 2025 and CLAIM 2024 updates. Add a guideline by dropping a new YAML file here in the format above and listing its id in the relevant profiles.
