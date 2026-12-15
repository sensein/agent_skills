# Running the model steps on local open models

`scripts/local_llm.py` runs paper-kg's model steps (classify, flow passes A–E, link
resolution, re-quoting, the audit inputs, the independent review) on a local open-model
server instead of the host agent. It sends the same prompts, writes the same files, and leaves
every check to the same scripts. A local model is not trusted more or less than the host
agent: quotes are still located by `verify_quotes.py` and `verify_check_quotes.py`, arithmetic is
still done by `run_checks.py`, and the graph still has to pass SHACL.

Use it when:

- the paper must not leave the institution (a manuscript under review, an embargoed report);
- many papers need the same treatment and a GPU server is cheaper than an agent session;
- an extraction should be reproducible in kind: each fragment names the model repository and
  pinned revision that wrote it.

## Backends

| backend | what it reaches | steps |
|---|---|---|
| `orcd` (default when `ORCD_LLM` or `--orcd-llm` is set) | MIT ORCD/Engaging through the [orcd-llm](https://github.com/sensein/orcd-llm) client: chat models (`qwen4`, `gemma4`, `qwen3.8`) and SystemOne models (`clef-flash`, `clef` for decisions) | all |
| `openai` (`--base-url` or `PAPER_KG_LLM_BASE_URL`; key in `PAPER_KG_LLM_API_KEY`) | any OpenAI-compatible server with `response_format: json_schema` (vLLM, SGLang) | chat steps only (no `s1check`) |

The orcd backend needs an orcd-llm checkout that has `ask --json-schema`. Check with
`python scripts/local_llm.py check`. Bring servers up with orcd-llm (`orcd_llm.py up qwen4`,
`up clef-flash`, `up gemma4`) and take them down when finished.

## The run

```bash
export ORCD_LLM=/path/to/orcd-llm/orcd_llm.py
python scripts/run.py ingest --pmcid PMC... --out ROOT          # scripts, as before
python scripts/local_llm.py classify WORK                       # profile.json + checklist selection
python scripts/local_llm.py flow WORK                           # id plan, passes A-E, cross-check, links
python scripts/run.py verify WORK
python scripts/local_llm.py requote WORK && python scripts/run.py verify WORK
python scripts/local_llm.py s1check WORK                        # SystemOne cross-checks (clef-flash)
python scripts/local_llm.py assess WORK                         # check requests, checklists, judgment
python scripts/run.py audit WORK
python scripts/local_llm.py review WORK --chat gemma4           # a different model than the extractor
python scripts/run.py audit WORK
```

`status.py WORK` works as usual between steps. The driver prints counts and file paths, never the
text a model wrote, so with a confidential paper the host agent can run the whole sequence without
reading the paper or the outputs (see the data rule in the orcd-llm skill).

## What makes a local model usable here

Each item was a failure seen on a real paper before it was a rule.

- **Thinking on by default.** With a grammar-constrained reply and thinking off, the model takes
  the shortest valid path: `{}` or `[]` for open lists, and every optional slot left out (analyses
  without test names, statements without a type). With thinking on (the reasoning runs before the
  grammar applies), the same passes returned about twice the records, with the slots filled.
  `--no-think` turns it off.
- **Required keys and pinned counts.** Each pass's keys are required, the record types every
  empirical paper has (designs, sample sets, variables, steps, analyses, results, claims) and any
  type the id plan reserved need at least one record, and lists with a known length (one
  assessment per checklist item, one answer per pending link or re-quote) are pinned to it.
- **Choices, not free text, where ids are involved.** Link resolution asks for result ids from an
  enum of the ids that exist, and the script writes the links; their quotes are the results' own
  verified quotes. Checklist chunks enumerate their item ids. Evidence `source_version`, `table`
  and `figure` are limited to the paper's own ids (otherwise the prompts' examples, such as
  `dv:user_pdf`, are copied).
- **Repair with the validator's own words.** A fragment with schema errors or dangling references
  goes back once or twice with `merge.py --validate-only`'s messages. A repair that drops more than
  10 % of the records is refused (the guard in allenai/asta-theorizer's JSON repair). After all
  passes, a whole-paper reference check sends each dangling reference to the fragment that made
  it. Rejected check requests go back with `run_checks.py`'s reasons and the checks' Python
  signatures.
- **Bookkeeping by the driver.** The driver, not the model, writes `extraction_runs` and `agents`,
  removes model-chosen evidence ids (merge derives them), caps labels at 60 characters, and gives a
  statistic value without evidence its parent's quote that contains its number (the verifier still
  checks that the number is in it).
- **Retries.** A failed or unparseable reply is retried with a little more temperature each time
  (0, 0.1, 0.3, as in allenai/olmocr's pipeline).

## Provenance

Each fragment's `agents` record names the model: `name` is the repository (for example
`Qwen/Qwen4-35B-A3B-FP8`), `version` its pinned revision, `notes` the image and engine, from the
`ask --provenance` file orcd-llm writes beside each reply. Raw replies stay in `WORK/llm/` (0700).
Nothing is guessed: with the openai backend only the served model name is recorded.

## SystemOne cross-checks (`s1check`)

A decision model scores, with probabilities, what the chat model labelled:

| record | question | label set from |
|---|---|---|
| each claim | `strength` (ClaimStrength, with the schema's definitions), `hedged` (yes/no) | paper-kg schema |
| each claim with linked results | `support`: supported / weak / unsupported ("must not say more than the results do, in scope, in numbers or in certainty") | allenai asta `check-claims` rule |
| each result→claim link | `relation`: supports / partially_supports / contradicts / does_not_address (extrapolation) | SciFact SUPPORT/CONTRADICT/NEI and asta-bench's "extrapolatory" |
| cue sentences in abstract/results/discussion/conclusion that no claim quotes | `is_claim` (yes/no) | deterministic cue sweep |

Disagreements and likely missed claims go to `checks/_s1_checks.json` (an underscore file: never
merged). They change nothing in the graph. `assess` and `review` read them as candidates, and the
reviewer decides. `--decider clef-flash,clef --threshold T` cascades to the larger model. Fit T on
hand-labelled items, do not guess it.

## Known limits (measured on one open-access paper, 2026-12-15)

- **Judgment varies between runs.** Three runs of the judgment step on the same inputs gave 1, 24
  and 17 records. Treat a single run as a sample; rerun or review before relying on absences.
- **clef-flash on claim strength is weak.** It disagreed with every extracted strength, mostly at
  probabilities of 0.35–0.5. Use the strength flags as prompts for the reviewer, or cascade to
  `clef`.
- **Figures are only read when images exist.** Without poppler-utils no crops are made, and pass D
  then reads tables and text only.
- **One paper is not a benchmark.** Compare against a host-agent run or hand-checked records before
  using local extraction for anything that matters.

## Sources reused (Apache-2.0 code and prompts, allenai)

- `ai2-scholarqa-lib` per-paper quote prompt: copy exact text, or say it is not there (our `null`).
- `olmocr` pipeline: temperature schedule on retries; resume by output files.
- `asta-theorizer` JSON repair: refuse a repair that loses content.
- asta `check-claims` skill: "the span must not claim more than the quote does".
- SciRIFF `scifact_entailment` and asta-bench citation labels: the link relation question.
