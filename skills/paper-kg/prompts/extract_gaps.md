# Gap extraction: Methods sentences no record cites

Run after `python scripts/run.py verify WORK`, which runs `scripts/coverage.py` and writes
`checks/_uncited_methods.json`: every Methods sentence that no verified record's evidence overlaps,
with its `block_id`, `char_start`/`char_end` and section. Repeated runs showed the same kinds of
sentences left out by every extractor: how apparatus is arranged (what is mounted where, what sits
inside what), monitoring, safety or welfare checks and stopping criteria, training or acclimation durations, and the sentence
that names the dependent measures. This step reads **only those sentences** and extracts what they
state. Read `prompts/extraction_contract.md` first; every rule there applies.

Confidential paper: do not read the file yourself; use `python scripts/local_llm.py gap WORK`.

## What to write

One fragment, `extractions/25_gap.json`, with any of: `materials`, `variables`, `process_steps`,
`parameters`, `software`, `datasets`, `populations`, `eligibility_criteria`, `statements`, `assumptions`.

- **New ids carry a `g`**: `mat:g1`, `step:g2`, `par:g3`, `var:g1`, `sw:g1`, `ds:g1`, `pop:g1`,
  `crit:g1`, `stmt:g1`, `asm:g1`. Refer to records that already exist by their ids (`verified.json`).
- **Quotes come from the listed sentence**, verbatim, and cite its `block_id`.
- **Apparatus arrangement.** Each device or fixture is a `Material` (`material_type:
  instrument_device`). Containment or mounting ("a sensor mounted on the back of the
  housing", "the housing sat inside a shielded enclosure") is `part_of` on the contained
  material, naming the container's id. The arrangement itself ("on opposite walls", "20 cm
  above the floor") goes in the material's `description`, with the sentence as evidence. A number
  in it (a distance, a height) is a `Parameter` of the step that uses the apparatus.
- **Durations and schedules** ("training lasted approximately 6 weeks", "sessions of 50 trials")
  are `Parameter`s: `value_text` exactly as printed, `numeric_value` and `unit` only when the text
  holds one number (never for ranges or several numbers), linked from the step they configure.
- **Monitoring, safety or welfare checks, stopping criteria** are `ProcessStep`s (`step_type: other` or
  `quality_control`) with their criteria as `Parameter`s when numeric.
- **The sentence naming the dependent measures** gives one `Variable` per measure
  (`variable_role: outcome`), with the sentence as evidence. If a variable already exists, do not
  redefine it; extract only what is new.
- **Attaching to an existing step.** To give an existing step a new parameter, re-declare the step
  with its id, `label`, `extraction_method`, the new sentence as `evidence`, and
  `has_parameters: ["par:g1"]`. Merge adds the parameter and the evidence to the step (a later
  declaration may add slots and list items; it may not change a value the step already has).
- **Assumptions** ("we assume the flow is incompressible", "neglecting higher-order terms") are
  `Assumption`s (see `prompts/extract_flow.md`, "Theoretical and numerical papers").
- A sentence that states nothing extractable (a transition, a restatement) is skipped; do not
  force a record.

Then `python scripts/run.py verify WORK` (it re-runs coverage) and report the new coverage.
