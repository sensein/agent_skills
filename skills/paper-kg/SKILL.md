---
name: paper-kg
metadata:
  version: "0.1.0"
description: Turn one scientific paper (PDF, DOI, PMID or PMCID) into an audited knowledge graph. Extracts every component (text, figures with plot reading, tables, equations, references, supplements) and the experimental flow (questions, hypotheses, design, samples, methods, parameters, analyses, results, claims, limitations) with verbatim, machine-verified evidence. Audits the paper as an internal constructive review - methodological gaps, reporting omissions against selected guidelines (STROBE, TRIPOD+AI, REFORMS, CONSORT, ARRIVE, PRISMA, more), internal inconsistencies found by deterministic recomputation (statistics, percentages, confusion matrices, Nyquist, cross-references, table transcription), overclaims - and scores reproducibility (data, code, environment, parameters, materials, generalizability, probed artifact availability). Outputs LinkML-validated JSON, PROV-O/SKOS Turtle and JSON-LD that pass SHACL, plus a Markdown report. Works across domains via profiles; open access first, institutional proxy optional.
license: Apache-2.0
---

# paper-kg — audited knowledge graph from a paper

Use this skill when someone wants a paper's content structured (flow, numbers, figures,
tables), checked (gaps, inconsistencies, reproducibility), or turned into RDF. It is
standalone: Python scripts do retrieval, parsing, verification, checks, graph building and
validation; you (the model) do the reading, following the prompts in `prompts/`.

Setup once (Python 3.15 recommended; 3.11 or newer is required): `uv venv --python 3.15 && uv pip install -r requirements.txt`,
then `.venv/bin/python scripts/check_deps.py`. Run every command from this skill's directory with the venv's Python
(`source .venv/bin/activate` first, or write `.venv/bin/python` where the commands below say `python`).
An existing interpreter works too, if `scripts/check_deps.py` passes with it (a read-only checkout, a shared lab venv):
use it from this directory and give work dirs as absolute paths.

## Privacy, and three ways to run

Every document says whether it is **private** or **public**, at ingest (`--privacy private|public`,
required; recorded in `WORK/privacy.json`). If the user has not said, ask before ingesting. There is
no default: a run without a declaration stops.

| mode | the model is | `public` | `private` |
|---|---|---|---|
| agentic | you, the host agent, following the steps below | yes | no, unless the host agent itself runs locally under the data owner's terms |
| local weights | an open model on ORCD (`--backend orcd`) or on a local server (`local_llm.py --backend openai` on a loopback, private or cluster address) | yes | yes |
| remote API | a hosted provider (`paperkg.py run --backend remote`, Anthropic or an OpenAI-compatible endpoint) | yes | refused, unless the data owner approved that provider for that document (`--allow-remote-confidential`, recorded in `runner.json`) |

A private document also means:
- every script given its work directory, or a path inside it, prints ids, counts and classes only (no quotes, titles, labels or values);
- nothing from its content goes to a network service: no entity registries, no artifact probing of its URLs, no lookup of identifiers found in a supplied PDF. The identifier the user gives is still used to fetch the paper;
- you do not Read its `source/`, `parsed/`, `extractions/`, `checks/`, `llm/` or `report/` files: run the local workflow (`paperkg.py run --backend orcd`) and report counts.

Work directories processed in confidential mode before declarations existed count as private. An unreadable `privacy.json` counts as private.

`python scripts/paperkg.py privacy WORK` shows the declaration. `paperkg.py privacy WORK private` makes a document private. Making a private document public is the data owner's decision alone: do not do it to get past a refusal. It takes `--data-owner-approved`, which is recorded in the declaration's history.

`python scripts/leak_check.py WORK LOG...` counts word sequences from the paper that appear in console logs or other files meant to carry none. It reports counts and positions only. Exit codes: 1 means paper text was found; 2 means a file could not be checked.

### Agentic mode: what you run

In agentic mode you are the model: you write each model step's JSON fragment yourself, following its prompt, and
run only the scripts. The model-runner commands (`paperkg.py run`, `local_llm.py`) are for the local and remote
modes, not this one.

1. `run.py ingest ... --privacy public`, then Read `parsed/fulltext.md`, the figure crops and the table grids.
2. Write `extractions/profile.json` (classify), the id plan and the `extractions/10…50_*.json` fragments (flow),
   then `run.py verify WORK`. Then write `25_gap.json` if Methods sentences are uncited, and verify again.
3. Optionally, `entities.py plan WORK` (it writes `entities/types.seed.json`), then write `entities/types.json` and
   `entities/mentions.json`.
4. Write `checks/check_requests.json`, `checklists.json` and `judgment.json` (assess), then `run.py audit WORK`.
5. Write `checks/_review.json` (review), then `run.py audit WORK` again (its review stage applies it).

Small generator scripts that help you write long fragments (for example, a 120-item checklist file) are fine. Keep
them in a scratch directory outside the skill and the work dir. With one agent, the review is a self-review: record
it as `agent:self-review` and follow `prompts/judge_review.md` (re-read only its listed inputs, and say the review is
weaker than an independent one). A separate agent gives an independent review.

## Workflow

`WORK` is the paper's work directory that `run.py ingest` creates. `python scripts/status.py WORK` always says what is
done and what comes next.

| step | who | do | output |
|---|---|---|---|
| 1 ingest | script | `python scripts/run.py ingest --pdf PAPER.pdf --out ROOT --privacy private\|public` (or `--doi/--pmid/--pmcid/--arxiv`; `--title "..."` when no lookup gives the title, as for a manuscript; add `--proxy` for the institutional route, see [`references/access.md`](references/access.md)) | `WORK/`: metadata, JATS/PDF, parsed blocks, figure and table crops, references, links, `extractions/0*.json`, draft profile |
| 2 classify | model | [`prompts/classify_study.md`](prompts/classify_study.md): confirm profiles and design types in `extractions/profile.json` | confirmed profile |
| 3 flow | model (5 parallel subagents, or one agent in sequence) | Read [`prompts/extraction_contract.md`](prompts/extraction_contract.md), then [`prompts/extract_flow.md`](prompts/extract_flow.md) (step 0: id plan, then passes A–E), with [`prompts/read_figure.md`](prompts/read_figure.md) and [`prompts/transcribe_table.md`](prompts/transcribe_table.md) | `extractions/10…50_*.json`, `checks/table_transcriptions.json` |
| 4 verify | script | `python scripts/run.py verify WORK`: merges fragments, drops any record whose quote or number is not in the source, and measures sentence coverage | `extractions/verified.json` + report, `checks/coverage_report.json`, `checks/_uncited_methods.json` |
| 4b gap | model | [`prompts/extract_gaps.md`](prompts/extract_gaps.md): extract what the uncited Methods sentences state (apparatus arrangement, durations, monitoring, dependent measures), then `run.py verify WORK` again | `extractions/25_gap.json` |
| 4c entities (optional) | model + script | [`prompts/extract_entities.md`](prompts/extract_entities.md): `scripts/entities.py plan WORK` seeds a type inventory from the confirmed profile, the model confirms it and adds justified types, writes mentions; `audit` then verifies, resolves, grounds and links them (see "Entity layer") | `entities/types.json`, `entities/mentions.json`, `checks/entities.json` |
| 5 audit inputs | model | [`prompts/assess_gaps.md`](prompts/assess_gaps.md): check requests, checklist assessments, judgment findings, negative facts | `checks/check_requests.json`, `checklists.json`, `judgment.json` |
| 6 audit | script | `python scripts/run.py audit WORK`: selects checklists, runs deterministic checks and the table comparison, probes artifacts, applies the review (before the stages that read it), derives the evidence inputs per claim (design, sample size and unit, controls, randomization/blinding/preregistration, uncertainty, supporting results, findings for and against: inputs for a level-of-evidence judgment, not a grade; see `references/graph_model.md`), scores the rubric, verifies the quotes in audit files, builds and validates the graph, runs CQs, writes the report. The report is always written; if the graph does not conform it says so (violations by rule) and `audit` exits 3; another advisory failure or a crashed advisory stage exits 4 (the report says what did not run) | `checks/*.json` (incl. `checks/claim_evidence.json`), `graph/`, `report/` |
| 6b introspect | model | Every unit no record cites (sentence, heading, table cell, reference, figure image and panel) gets a label: `has_information` (an extraction gap, listed as *missed*) or a reason there is nothing to extract (restates, rhetorical, general background, boilerplate). On ORCD: `python scripts/local_llm.py introspect WORK --decider clef-flash` (a SystemOne decider for text, the chat model for figure images); agentic: label the unexamined units of `checks/coverage_ledger.json` yourself into `llm/introspect.json` (`{"units": {ID: {"label", "category", "reason", "model"}}}`; category one of has_information, restates, rhetorical, general_background, boilerplate, figure_image). Then `python scripts/ledger.py WORK` | `llm/introspect.json` (owner-only), `checks/coverage_ledger.json` |
| 7 review | model (a separate agent when there is one; otherwise a declared self-review) | [`prompts/judge_review.md`](prompts/judge_review.md), then `run.py audit WORK` again | `checks/_review.json` → overlay `checks/zz_review.json`. The review stage is blocking: if `apply_review.py` fails (a schema error in the overlay), `audit` stops there, before claim evidence, the rubric, the graph and the report; fix `checks/_review.json` and run `audit` again |

A flow pass that fails or is blocked (a content filter, a lost context) is recorded with
`python scripts/status.py WORK --pass D blocked --reason "..."`; the other passes go on, `status.py`
names the pass as the next step, and the report lists it as a coverage gap. Pass D owns table
transcriptions and the results read from text; figure panels come from pass F, which the host agent
does inside pass D (one figure at a time, with its image) and a scripted run does as its own pass:
one request per figure, each with that figure's image and caption, writing `extractions/45_figures.json`
(`--figures N` limits it, `--figures 0` skips it; a backend that cannot see images skips it and says so). Images that are not a figure record's (supplement pages) stay with pass D.

**Local models instead of the host agent.** Steps 2, 3, 5 and 7 can run on a local open-model
server (MIT ORCD through orcd-llm, or any OpenAI-compatible vLLM/SGLang endpoint) with
`scripts/local_llm.py`: same prompts, same files, same checks. Use it when the paper must not
leave the institution or for batches. SystemOne decision models (Clef) cross-check claims and
links (`s1check`). Read [`references/local_models.md`](references/local_models.md) first.

**Entity layer (optional).** Step 4c builds a per-paper entity inventory that follows the
paper's content (lab, clinical, ML, field, survey...): seed types per profile come from
[`references/entity_types.yaml`](references/entity_types.yaml); new types need a justification
quote that verifies. Every mention must occur in the block it cites (block id and character
offsets). Grounding is pluggable per type: structsense ontology lookups (needs the structsense skill
and a built lexicon, `PAPERKG_LEXICON_DIR`, over the ontology cache `STRUCTSENSE_ONTOLOGY_CACHE`)
and registries (Hugging Face ids pinned to a revision, DOI, arXiv, RRID, Wikidata; `--offline`
skips them, and a confidential paper skips them unless `audit --allow-network` or
`PAPERKG_ENTITY_ALLOW_NETWORK=1`). A grounding is accepted only by a tool rule, a decision model, a chat escalation or
the agent (`entities/decision_requests.json` -> `entities/decisions.json`), records which, and
carries the SKOS relation and the ontology version. A CURIE is never guessed: entities without an
accepted match are reported as undecided, rejected, no candidates, grounder unavailable or no
grounder. Without `entities/types.json` and `entities/mentions.json` the audit stage says the step
was skipped and goes on. Standalone, with no agent: `python scripts/entities.py run WORK --chat M
[--decider D]` or `python scripts/local_llm.py entities WORK`, with model names from flags or
`PAPERKG_ENTITY_CHAT` / `PAPERKG_ENTITY_DECIDER`, on any `local_llm.py` backend (`--backend orcd|openai|anthropic`;
a remote backend is refused for a confidential paper without the data owner's override). `paperkg.py run` calls it
as its `entities` step. Model decisions are kept in `entities/model_decisions.json` and replayed (by term) when the
audit grounds again without models.

**Private document.** Declared at ingest (see "Privacy, and three ways to run"). Every script given its
work directory prints only ids, counts and classes: no quotes, titles, running heads, labels or
values, which stay in the report files under `WORK/`. `PAPERKG_CONFIDENTIAL=1` or `--quiet-text` turns
the same console mode on for any run. Run the commands and report counts; do not Read the paper or its
outputs yourself.

When the user later supplies files you could not retrieve (supplements, a version-of-record
PDF), put them in `WORK/inbox/` and run `python scripts/reprocess_inbox.py WORK`. A PDF (one per run) is then parsed,
page-aligned and used for figure crops; the next ingest also picks up a PDF, or a supplement matching a deferral, left in `inbox/`. When JATS came
without a PDF, acquire records a `deferred:pdf` item: the run has no page numbers, and figures without a
publisher graphic have no image (the components stage warns with their ids).

**A paper with only a PDF.** The text layer gives located blocks (words grouped by size, so a number set in two
math fonts stays whole; sub- and superscripts kept on their line; glyph ids decoded where the font's own program
says StandardEncoding; glyphs of symbol fonts with private names, which stay "(cid:N)", are read from the page
image, see below), captions (label plus delimiter, continued past the first line; a label without a delimiter
only in a font smaller than body text and followed by a title word (a capital, Greek or other non-ASCII letter,
"mRNA", or a panel label "(a)"), so "Figure 4 shows ..." stays text; the rule is documented in
`scripts/parse_pdf.py`), headings (a numbered line set smaller than body text, neither bold nor upper case, is a
footnote when it reads like one: a footnote mark, or a single number whose text goes on in lower case), section paths from the headings, the reference list, and a render of every page. **Undecoded glyphs** (`cid_undecoded` in
`parsed/pdf_blocks.json`): `python scripts/glyph_ocr.py WORK` crops each distinct glyph (font and code) from a few of
its occurrences, alone and in its line; a reader writes `parsed/glyph_map.json` (`local_llm.py glyphs WORK` with a
local vision model, the glyph alone and in its line, plus `--second MODEL`; agentic: look at `parsed/glyphs/*.png`
yourself and write the map, format in the script's docstring); a glyph is used only when every reading agrees;
then `python scripts/run.py reparse WORK`. A quote that holds a read glyph is `verified_ocr`, never
`verified_exact`; blocks keep the read characters and offsets (`ocr_glyphs`, `ocr_offsets`). Tables, figure regions and display formulas come from
the optional layout layer: `structure_pdf.py` runs Docling (OCR off) when it is importable or
`PAPERKG_DOCLING_PYTHON` names a Python that has it (a separate environment: `uv venv --python 3.13 D && uv pip
install --python D/bin/python docling`; `PAPERKG_DOCLING_TIMEOUT` seconds, default 1800). Quotes still come only from the
PDF's own positioned text: Docling's cell text is discarded and each cell is rebuilt from the PDF's words inside
its box; those cells join the corpus as `table_cell` blocks. A structure file from an earlier PDF is never used. Without Docling the stage is skipped and
a PDF-only paper has no tables or equations. A PDF-only paper's reference list comes from the optional reference
layer: `refs_pdf.py` sends the PDF to GROBID, a running local service (`PAPERKG_GROBID_URL`; a private paper only to
localhost) or an Apptainer image it starts on a free port (`PAPERKG_GROBID_IMAGE`; the lab's image is in group
containers, see the orcd-remote skill; `PAPERKG_GROBID_TIMEOUT` seconds, default 600), always without GROBID's
Crossref consolidation, and writes `parsed/pdf_references.json` (raw text, title, year, DOI per entry). The count is
checked against the numbering printed in the paper: when the text layer holds a complete numbered list 1..N and GROBID
finds a different number of entries, the printed list is kept and the disagreement is reported. Without GROBID,
references come from the text layer's numbered list only (an author-year list then yields none). Symbol fonts with private glyph names (some ±, ×, − in older
journals) stay undecoded: read those values from the page render. `python scripts/pdf_eval.py --dir DIR`
measures what the PDF route recovers (counts only), against the JATS route when a paper has both.

## Running the whole pipeline in one command

When the user asks for a full run (a PMID, DOI or PDF, on ORCD or through a hosted API), call the
runner instead of stepping through the stages yourself:

`python scripts/paperkg.py run INPUT --privacy private|public --models CHAT [--backend orcd|remote] [--out ROOT] [--repeat N] [--title "..."]`

INPUT is a PMID, PMCID, DOI, arXiv id, PDF path or an existing work directory (`--title` records a title no lookup gave, also on an existing one). It runs ingest,
glyphs (only when the PDF text layer left glyphs undecoded: read them, then reparse; the review model is the second
reader when it differs from the chat model), classify, the flow passes, verify, the gap pass on uncited Methods sentences, requote, s1check
(orcd with a decider model), assess, audit, the entity-layer hook (skipped until that layer is
installed), the independent review and a final audit, then prints a summary of counts. Each step is
recorded in `WORK/runner.json`; the same command resumes at the first unfinished step after a
failure, and a flow pass that failed is retried alone on the next call. `python scripts/paperkg.py
plan WORK` shows the state without running anything.

- **Models are always named**, never defaulted: `--models CHAT` or
  `--models chat=...,review=...,decider=...`, else `PAPERKG_CHAT_MODEL`, `PAPERKG_REVIEW_MODEL`,
  `PAPERKG_DECIDER_MODEL`. Without a chat model the runner stops. Without a review model the chat
  model reviews its own extraction, declared as a self-review.
- **Backends**: `orcd` (default; the orcd-llm client, data stays on the cluster) and `remote`
  (`--remote-api anthropic`, the Anthropic Messages API through the official SDK with structured
  JSON output; or `--remote-api openai` with `--base-url` for an OpenAI-compatible endpoint). The
  same pass code runs over either: only `local_llm.py`'s backend class differs. Called directly,
  `local_llm.py --backend openai` counts as remote unless its endpoint is loopback, a private
  address, a cluster node or a host in `PAPERKG_LOCAL_LLM_HOSTS`.
- **Work from before claim origin**: merging it sets each claim's origin to `unknown` (shape I23
  reports them); `python scripts/local_llm.py origin WORK --chat MODEL` classifies only those
  claims, then rerun `run.py verify`.
- **Private documents** (`--privacy private`; `--confidential` is the older spelling): the console
  carries counts and ids only, and the remote backend is refused: it would send an unpublished or
  restricted manuscript to a third party whose retention and use terms the data owner may not have
  accepted. `--allow-remote-confidential` overrides this only when the data owner has approved that
  provider for that manuscript; the override is recorded in `runner.json`. A work directory keeps
  its declaration: resuming it applies it, and a conflicting `--privacy` is refused.
- `--repeat N` ingests and classifies once, runs the rest in `WORK.r1` ... `WORK.rN` (each starts
  from the ingest-time state only), and compares them (next section).

Report the summary's counts and the report path to the user; do not open the work files.

## Running a paper several times

Extraction is stochastic: two runs of the same paper differ. To see how much, run the paper into
separate roots (e.g. `ROOT/run1`, `ROOT/run2`, `ROOT/run3`, with the same or different models) and
compare them:

`python scripts/compare_runs.py ROOT/run1/PAPER ROOT/run2/PAPER ROOT/run3/PAPER [--json OUT]`

It prints counts per record type, rubric totals, SHACL conformance, sentence coverage per run and
how many Methods sentences every run left uncited, and run-to-run agreement (records match when
their evidence spans overlap; F1 per type, within and across run groups; claims also per
`claim_origin`, with the share of matched claims given the same origin). It prints aggregates
only, so it is safe on a confidential paper. **Agreement is consistency, not correctness**: runs
can agree on the same mistake, and a record only one run found can be the right one. Use it to find
unstable record types and systematic gaps, and check correctness against the paper.

## Invariants (do not trade these for coverage)

1. **No assertion without a locatable quote.** Every record read from the paper carries a
   verbatim quote; `verify_quotes.py` drops it if the quote or its numbers are not in the
   source. Re-extract from the source; never paraphrase a quote into a shape that passes.
2. **Never invent** a CURIE, DOI, URL, version or number. Unknown stays absent; an absence
   that matters becomes a negative fact listing the sections searched.
3. **Arithmetic is done by code.** You write check requests whose inputs must be located in
   the paper; `run_checks.py` executes them. Never compute a check result yourself.
4. **Never "fix" the paper.** If two places disagree, extract both; the checks report it.
5. **Deferred is a legitimate outcome.** Unretrieved supplements, paywalls and blocked hosts
   are recorded with a reason and a reprocess path. Never bypass a paywall.
6. **Fix the data, never loosen the shapes.** The graph must pass SHACL; a violation means a
   record is wrong or unsupported.
7. **Report real counts.** The report is generated from the graph and check reports.
8. **Domain-neutral core.** Domain knowledge lives in `references/profiles/*.yaml` and
   `references/guidelines/*.yaml`; nothing paper- or field-specific goes into `scripts/`,
   `schema/` or `prompts/`.

Report tone: an internal audit written as a constructive review. Each item states what was
observed, why it matters, and what would resolve it; candidate items are marked as needing a
person's check.

## Where things are

| need | file |
|---|---|
| data model (single source of truth) | `schema/paper_kg.yaml` → `schema/generated/` via `scripts/gen_artifacts.py` (never edit generated files) |
| invariant shapes (reusable SHACL modules) | `schema/shapes/` (`manifest.json` lists them; each graph states `dcterms:conformsTo` and ships `<id>.shapes.ttl`) |
| graph model, IRIs, namespaces, provenance | [`references/graph_model.md`](references/graph_model.md) |
| reproducibility rubric | [`references/rubric.md`](references/rubric.md) |
| retrieval policy and proxy setup | [`references/access.md`](references/access.md) |
| profiles and reporting guidelines | `references/profiles/`, `references/guidelines/` (see its README) |
| local models (orcd-llm, vLLM) | [`references/local_models.md`](references/local_models.md), `scripts/local_llm.py` |
| deterministic checks | `scripts/checks/stats_core.py` (each returns formula, expected, observed, tolerance) |
| theoretical and numerical papers (assumptions, derivation steps, analytic results) | [`references/graph_model.md`](references/graph_model.md) ("Theoretical and numerical work"), `references/guidelines/theory_numerical.yaml` |
| how printed numbers are matched | [`references/graph_model.md`](references/graph_model.md) ("Numbers in quotes") |
| sentence coverage, coverage ledger, run comparison | `scripts/coverage.py`, `scripts/ledger.py`, `scripts/compare_runs.py` |
| one-command run, resume, backends | `scripts/paperkg.py` (state in `WORK/runner.json`) |
| claim origin and cited references | [`references/graph_model.md`](references/graph_model.md) ("Claim origin"), `scripts/claim_refs.py` |
| competency questions | `cqs/*.rq`, run by `scripts/run_cqs.py` |

## Optional hand-offs

- **BrainKB (opt-in).** Only when the user asks: ingest `WORK/graph/<paper_id>.ttl` with the
  `brainkb` skill. Instance IRIs are deterministic, so a re-run updates the same nodes.
- Nanopublication export is not implemented in this version.

## Tests

`python -m unittest tests.test_schema_shapes tests.test_stats_core tests.test_pipeline_scripts tests.test_local_llm tests.test_publication_entities tests.test_review_fixes tests.test_refinements tests.test_runner tests.test_entities tests.test_pdf_sources tests.test_pdf_layer tests.test_privacy tests.test_ledger tests.test_agreement_checks tests.test_numread tests.test_glyph_ocr tests.test_theory_papers`
(includes a lint that fails if paper-specific words enter the core).
