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
| `orcd` (default when `ORCD_LLM` or `--orcd-llm` is set) | MIT ORCD/Engaging through the [orcd-llm](https://github.com/sensein/orcd-llm) client: chat models (`muse-glimmer-bf16`, the default extractor; `gemma4`; `qwen4`; `qwen3.8`) and SystemOne models (`clef-flash`, `clef` for decisions) | all |
| `openai` (`--base-url` or `PAPER_KG_LLM_BASE_URL`; key in `PAPER_KG_LLM_API_KEY`) | any OpenAI-compatible server with `response_format: json_schema` (vLLM, SGLang) | chat steps only (no `s1check`); local only on loopback, a private address, a bare cluster node name or a host in `PAPERKG_LOCAL_LLM_HOSTS`, otherwise remote and refused in confidential mode like `anthropic` |
| `anthropic` (remote) | the Anthropic Messages API through the official `anthropic` SDK, with structured JSON output (`output_config.format`); credentials from the SDK's own resolution | chat steps only (no `s1check`); refused in confidential mode unless `PAPERKG_ALLOW_REMOTE_CONFIDENTIAL=1` |

The model is `--chat`, else `PAPERKG_CHAT_MODEL` (`PAPERKG_REVIEW_MODEL` for `review`). The remote
backend has no default model and stops when none is named. It sends text inputs as text, figure
images as image blocks and PDFs as document blocks, marks the shared inputs for prompt caching,
drops schema keywords structured outputs do not accept (the validator still checks them), and asks
for plain JSON when a schema has an open object. `scripts/paperkg.py` drives every step over
either backend (SKILL.md, "Running the whole pipeline in one command").

The orcd backend needs an orcd-llm checkout that has `ask --json-schema`. Check with
`python scripts/local_llm.py check`. Bring servers up with orcd-llm (`orcd_llm.py up muse-glimmer-bf16`,
`up clef-flash`, `up gemma4`) and take them down when finished.

Muse Glimmer cannot switch reasoning off. On the orcd backend `--no-think` sets low reasoning effort, not
none. On the openai backend the reasoning level is set by the server or chat template; `--think` does not
change it.

## The run

```bash
export ORCD_LLM=/path/to/orcd-llm/orcd_llm.py
python scripts/run.py ingest --pmcid PMC... --out ROOT --privacy private  # private: console prints ids and counts only
python scripts/local_llm.py classify WORK                       # profile.json + checklist selection
python scripts/local_llm.py flow WORK                           # id plan, passes A-E, cross-check, links
python scripts/run.py verify WORK                               # merge, verify, sentence coverage
python scripts/local_llm.py gap WORK && python scripts/run.py verify WORK   # uncited Methods sentences only
python scripts/local_llm.py requote WORK && python scripts/run.py verify WORK
python scripts/local_llm.py s1check WORK                        # SystemOne cross-checks (clef-flash)
python scripts/local_llm.py assess WORK                         # check requests, checklists, judgment
python scripts/run.py audit WORK
python scripts/local_llm.py review WORK --chat gemma4           # a different model than the extractor
python scripts/run.py audit WORK
```

`status.py WORK` works as usual between steps. The driver prints counts and file paths, never the
text a model wrote. The scripted stages (`run.py`, `verify_quotes.py`, `verify_check_quotes.py`,
`merge.py`, `parse_pdf.py` and the rest) can echo paper text (unverified quotes, running heads, schema
errors that embed a value), so **for a confidential paper set `PAPERKG_CONFIDENTIAL=1`** in the
environment (or pass `--quiet-text` to `run.py` or to any script) before the first command. Every
script then prints only ids, counts and classes, and the text stays in the report files under
`WORK/`. With that set, the host agent can run the whole sequence without reading the paper or the
outputs (see the data rule in the orcd-llm skill).

## When a pass fails

A pass that has no valid reply after `--attempts` is retried as `--split-retry` (default 2) smaller
requests, each covering a contiguous group of sections; the parts are combined into the pass's
fragment. Figures are read by pass F, one request per figure with its own image (no split needed);
each reply is kept in `llm/45_figures.<figure id>.json`, a figure whose request fails is named in the report, and `flow --passes F` reruns the pass. Pass D still gets the images F does not cover (supplement pages), and a later `flow --passes D` does not reread figures already done. A pass that still fails is recorded in
`state.json` (`stages.flow.passes.<P>`), so `status.py` names it as the next step, `run.py audit`
lists it in the report as a coverage gap, and `flow --passes D` reruns only that pass (the other
fragments stay). Parameters whose `value_text` holds exactly one number that is also in their quote
get `numeric_value` and `unit` filled deterministically (`value_text` stays verbatim).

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
  passes, a whole-paper check sends each dangling reference, and each reference to the wrong kind
  of record (a sample set or variable in a slot that takes groups), to the fragment that made it.
  The JSON Schema types ids only as strings; without this check SHACL rejects them at the end. Rejected check requests go back with `run_checks.py`'s reasons and the checks' Python
  signatures.
- **Bookkeeping by the driver.** The driver, not the model, writes `extraction_runs` and `agents`,
  removes model-chosen evidence ids (merge derives them), caps labels at 60 characters, and gives a
  statistic value without evidence its parent's quote that contains its number (the verifier still
  checks that the number is in it).
- **Retries.** A failed or unparseable reply is retried with a little more temperature each time
  (0, 0.1, 0.3, as in allenai/olmocr's pipeline).

## Provenance

Each fragment's `agents` record names the model: `name` is the repository the orcd-llm registry
resolves the alias to, `version` its pinned revision, `notes` the image and engine, from the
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

## Measured on one open-access paper (2026-12-15)

PLOS ONE 2026, a speech-based classifier study (JATS + PDF, 2 tables, 52 references); the qwen4
alias (as resolved by the orcd-llm registry at the time; one H100) for extraction and assessment, gemma4 (one A100) for review,
clef-flash for s1check. The final full run:

| step | result | time |
|---|---|---|
| classify | 2 profiles, 2 design types, 264 checklist items selected | 6 s |
| flow (id plan, A–E, cross-check, links) | 9 analyses, 21 results, 17 claims, 67 evidence links; 0 validation problems; 1 of 10 pending links unresolved | 2–3 min |
| verify | 527 of 529 evidence items located (427 exact text, 100 table cells, 2 region-only); 10 statistic values dropped | 1 s |
| s1check | 64 records scored; 4 possible missed claims, 17 link relations and 8 claim strengths disputed | 10–30 s |
| assess | 264/264 checklist answers, 50 check requests (rejected ones repaired), judgment varies (below) | 4–8 min |
| review (gemma4) | 2 confirms, 1 correction | 2–8 min |
| audit | 23,093 triples, SHACL conforms (0 violations), report written | 2 min |

## Known limits

- **Judgment varies between runs.** Seven runs of the judgment step on similar inputs gave 0, 1,
  17, 23, 24, 26 and 28 records. Treat a single run as a sample; rerun or review before relying on
  absences, and do not read "no findings" as "no problems".
- **The review is thin.** gemma4 returned 3 to 13 operations per run. A host-agent or human review
  remains the stronger check.
- **clef-flash on claim strength is weak.** It disagreed with every extracted strength, mostly at
  probabilities of 0.35–0.5. Use the strength flags as prompts for the reviewer, or cascade to
  `clef`.
- **No figure was read in the 2026-12-15 runs.** pdftoppm was missing, so no crop or page render
  existed and pass D read text and tables only. Crops and page renders now use pypdfium2 (a pip
  package), so images exist without system tools; figure reading on local models is still
  untested.
- **Server time limits.** A job that ends mid-step fails that step; give servers enough `--time`
  for the whole run (about 30 minutes per paper here, plus model loading).
- **One paper is not a benchmark.** Score it on synthetic papers with known truth (see
  `references/plan.md` §3.7) before using local extraction for anything that matters; agreement
  with a host-agent run is consistency, not validation.

## Sources reused (Apache-2.0 code and prompts, allenai)

- `ai2-scholarqa-lib` per-paper quote prompt: copy exact text, or say it is not there (our `null`).
- `olmocr` pipeline: temperature schedule on retries; resume by output files.
- `asta-theorizer` JSON repair: refuse a repair that loses content.
- asta `check-claims` skill: "the span must not claim more than the quote does".
- SciRIFF `scifact_entailment` and asta-bench citation labels: the link relation question.
