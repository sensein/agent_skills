---
name: github2kg
description: Scan GitHub for research code (neuroscience by default), read each repository with an LLM (Ollama, any OpenAI-compatible server, Claude, or the calling agent itself), classify its research domain and the entities it names, link the datasets its code uses and the packages it depends on, and keep a provenance-rich BrainKB Resource Ontology (BKR) knowledge graph in Turtle. Re-checks tracked repositories on a schedule (maintained or not, what changed) and records a dated time series for temporal analysis. Use when asked to find, catalogue, classify or monitor GitHub repositories, build a KG of research software, check whether research code is still maintained, or find which datasets and tools repositories use.
---

# github2kg

Drives [sensein/github2kg](https://github.com/sensein/github2kg): GitHub repositories become a
BrainKB Resource Ontology (BKR) knowledge graph (`kg.ttl`, `kg.trig`). It uses structsense's resource schema,
so repository records and paper records (from the `structsense` and `paper-kg` skills)
join on the same resource, dataset and agent nodes, and the graph can be loaded into
BrainKB with the `brainkb` skill.

This skill does not vendor the package. It installs it from GitHub.

The repository was renamed from `git2kg` to `github2kg`, but the Python package, the
command and the config file it provides are still called `git2kg`. Use them as written below.

## Setup (once per environment)

First check whether it is already installed: `git2kg --help`. If it is not:

```bash
python -m venv .venv
.venv/bin/pip install 'git2kg[all] @ git+https://github.com/sensein/github2kg'
# [all] adds anthropic, pyshacl, jsonschema; drop it for rdflib only.
```

Python 3.11 or newer. Then make sure a GitHub token is in the environment. Without one,
GitHub allows 60 requests an hour, which is not enough for a scan. github2kg reads
`GITHUB_TOKEN` or `GH_TOKEN`. If neither is set, `gh auth token` gives one when the user
is logged in to the GitHub CLI: `export GITHUB_TOKEN=$(gh auth token)`. Never print the
token or write it to a file.

Work in a directory the user chooses. The store (`kg_store/` by default, or `--store DIR`)
is plain files that can be committed. An optional `git2kg.toml` holds settings: copy
[`git2kg.example.toml`](https://github.com/sensein/github2kg/blob/main/git2kg.example.toml)
and change what is needed. Every key has a default.

## Pick the reader

Choose with `--provider` (or `[llm] provider` in `git2kg.toml`):

| provider | what reads | needs |
|---|---|---|
| `host` | **you, the calling agent** (see Host mode) | nothing |
| `ollama` (package default) | a local model, e.g. `--model qwen3:14b` | `ollama serve`; set `llm.num_ctx` >= 16384 |
| `openai` | any OpenAI-compatible server (OpenAI, vLLM, LM Studio, llama.cpp, OpenRouter, Groq) | `--base-url`, key in `OPENAI_API_KEY` (or `llm.api_key_env`) |
| `anthropic` | Claude (`claude-opus-5-5` by default) | `ANTHROPIC_API_KEY` |
| `none` | no LLM: GitHub metadata and keyword heuristics | nothing |

If the user names no provider and no local server is running, use `host` for a handful
of repositories, and ask before a large scan: host mode means you read every repository
yourself. For private or sensitive repositories that must not reach an outside API,
`ollama` or an OpenAI-compatible server on the user's own machine or cluster (for MIT,
the `orcd-llm` skill) keeps the text local.

## Commands

```bash
git2kg scan [--query "topic:nwb"] [--owner AllenInstitute] [--limit 20]   # discover and add neuroscience repos
git2kg add owner/repo [owner/repo ...]      # add specific repos by name or any GitHub link (no prefilter, kept whatever the domain)
git2kg refresh                              # re-read repos whose default branch moved, activity-check all,
                                            # append dated observations, rebuild kg.ttl / kg.trig
git2kg watch --interval 24h                 # refresh forever (or cron: 0 3 * * * cd DIR && .venv/bin/git2kg refresh)
git2kg activity                             # activity checks only
git2kg status                               # tracked repos by domain and activity status
git2kg query QUERY.rq [--history]           # SPARQL over kg.ttl (kg.trig with --history)
git2kg validate                             # SHACL gate with the BrainKB Resource Ontology shapes; must exit 0
git2kg reread owner/repo --provider ...     # re-read the stored snapshot, no harvest
git2kg rebuild                              # rebuild kg.ttl / kg.trig from the store
git2kg prepare | check-reading | ingest | pending   # host mode, below
```

Run `git2kg <command> --help` for every flag. Every command accepts `--store DIR`.

Example queries live in the repository's
[`queries/`](https://github.com/sensein/github2kg/tree/main/queries) folder: repos by
sub-domain, datasets used in code, repos sharing a dataset, current activity status,
status transitions, star history, weekly commits, release timeline, snapshot history
(`--history`), entities by label. Fetch the one you need, or write your own against the
classes below.

## Host mode: you are the LLM

When the provider is `host`, or the user wants you to do the reading:

1. `git2kg prepare owner/repo` harvests the repository and writes a bundle to
   `<store>/host/<owner>__<repo>/`: `system_prompt.md`, `user_prompt.md` (the snapshot
   text) and `reading.schema.json`.
2. Read both prompts and write `reading.json` in that directory, valid against the
   schema. Follow the system prompt strictly: every `quote` and `domain_evidence` item is
   copied verbatim from the source text (3 to 25 words), entities use the surface form as
   written, nothing comes from memory. The pipeline drops quotes it cannot find, together
   with what they support. Before ingesting, run
   `git2kg check-reading owner/repo` (read-only: schema and grounding) and fix what it
   reports.
3. `git2kg ingest owner/repo --reading <store>/host/<owner>__<repo>/reading.json --reader-model <your model id>`.
   The graph records the model id you give as the reading agent, so give your real one.

For many repositories, prepare them all, then `git2kg pending` lists the bundles still
waiting for a reading. Write and ingest them one at a time. A `scan` in host mode with
`--prefilter 0` sends every candidate to you instead of filtering by keywords first.

## Large scans

A full scan runs every configured query up to GitHub's 1000 results each:

```bash
git2kg scan --store output --max 1000 --provider ollama --model qwen3:14b > output/scan.log 2>&1
```

Run it in the background and tell the user where the log is. It waits out rate limits
and resumes when re-run (repositories already processed are skipped). Run
`git2kg validate --store output` and `git2kg status --store output` when it ends. To add
LLM readings later without harvesting again, use `git2kg reread owner/repo --store output
--provider ...` or host mode.

## What the graph holds per repository

- **Resource** (BrainKB Resource Ontology class from `extracted_type`, e.g. `schema:SoftwareApplication`), keyed
  on `github.com/owner/repo`: name, description, URL, license (SPDX IRI), owner,
  CITATION.cff authors, releases (`bkr:ResourceVersion` chain with dates), install
  commands, DOIs and RRIDs in the text, declared scope (species, brain regions, cell
  types, assays, modalities, conditions, tasks; OLS-mapped when an exact match exists),
  inputs, outputs and limitations.
- **Domain**: `g2k:DomainClassification` (primary and secondary domain, neuroscience
  sub-domains, confidence, rationale, verbatim evidence, method, model agent, time).
- **Entities** the README names, classified into Named Entity Ontology classes
  (`ner:EntityMention` to `ner:EntityClassification`), with role and quote.
- **Datasets used in code**: `bkr:ResourceRelation` with `relation-type/Requires` (loaded
  in code) or `References` (named in docs), each anchored by the code line and its
  permalink at the commit. Shortcut: `g2k:usesDataset`.
- **Dependencies** from manifests: `bkr:hasRequirement` and `bkr:hasDependency`.
- **Activity** (append-only): `bkr:ActivityCheck` and `bkr:ActivityAssessment` (active,
  stale, inactive, archived, deprecated, unavailable) from GitHub and the package
  registries.
- **Time series** (append-only, every refresh): `bkr:ResourceObservation` (SOSA) for
  stars, forks, issues, watchers, size, last push, head commit and date, release count,
  and weekly commit totals (OWL-Time intervals). `kg.trig` keeps every superseded snapshot
  as a named graph with its commit and time.
- **Provenance** of every statement: the harvest activity, each GitHub API response used
  (URL, time, status), the snapshot text (sha256, stored under `snapshots/`), the commit,
  the extraction run (pipeline and model agent, digest, prompt sha256, tokens), and
  grounding removals.

## Rules when you act on results

- Never add identifiers, licenses, datasets or species the repository does not state.
- A source-silence finding from `validate` (no license, no stated scope) is a fact about
  the repository, not a graph defect: report it, do not fill it in.
- When rate limited (no token), nothing partial is recorded: say which repositories to
  check again.
- Report what was added, skipped and dropped by grounding, using the run report in
  `<store>/runs/`, not only the repositories that succeeded.
