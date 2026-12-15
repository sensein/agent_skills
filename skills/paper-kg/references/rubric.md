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
docstring). The model reviews them in `checks/_rubric.json` and may override a dimension with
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
