# paper-kg: plan, review of 2026-12-15

This page records what the skill does today, what a re-review found, and the planned changes in
order. It reflects the asks of 2026-12-15:

- use local models the way an earlier internal literature review did (Clairic extracts per code-found unit, Clef checks);
- extract the publication's own entities from text and images;
- make review and coverage exhaustive, not limited to parts of the paper or of an image;
- build a faceted graph viewer that points to the text and images;
- put SHACL shapes in the graph and make them reusable;
- default to Python 3.15.

An independent agent reviewed the first draft. Its corrections are folded in below; where it
changed a number or a claim, the review is credited.

## 1. What exists (PR #134)

Ingest, classify, flow passes A–E, verify, assess, audit and review are described in
[`../SKILL.md`](../SKILL.md). Scripts check every quote and number, compute statistics, probe
artifacts, build PROV-O/SKOS RDF and validate it with SHACL. `scripts/local_llm.py` runs the model
steps on Muse Glimmer 1.5 (`muse-glimmer-bf16`; extraction and assessment; replaced qwen4 as the default on 2026-12-19), gemma4
(review) and clef-flash (`s1check`).

## 2. Findings

Evidence comes from the test run on PMID 42384624 (PLOS ONE, open access) and from the code.

| # | finding | evidence |
|---|---|---|
| F0 | **No model has seen a figure image.** `pdftoppm` was missing, so `parsed/figures/` and `parsed/pages/` are empty. Both figures exist only as "region located by embedded_image", and pass D attached 0 images. *Fixed in step 1:* renders and crops now use pypdfium2 (a pip package). | review; the test run's `parsed/` |
| F1 | **Publication entities are missing.** Authors are plain strings. The JATS has: <ul><li>8 author affiliations and 1 editor affiliation</li><li>1 ORCID</li><li>5 `<funding-source>` naming 3–4 distinct funders, 2 with Funder Registry ids</li><li>5 award ids</li><li>funders named only in the funding statement</li><li>`<history>` received and accepted dates</li><li>copyright, article type and an equal-contribution note</li></ul> None of these is a graph entity, and the funding statement has no identifiers. | `source/pmc_jats.xml`; corrected counts from the review |
| F2 | **Research entities named in the paper are only partly captured.** Organisms, anatomy, cell types, genes, chemicals, conditions, devices, sites and methods are recorded only when they fit `Material` or `Variable`, and only from text, not from figure labels. | schema; pass B prompt |
| F3 | **No coverage ledger.** Nothing measures whether every paragraph, table cell, figure panel, equation, footnote and supplement was looked at. Coverage is a sentence the reviewer may write. | `render_report.py` |
| F4 | **Silent caps, truncations and skips.** See the list after this table. | code |
| F5 | **Supplements deferred.** All 7 were deferred after HTTP 403 on the PMC, NCBI and Europe PMC `/bin` URLs. Never tried: the PMC OA web service package (which also holds every figure image) and the publisher's file URLs. 5 of the 7 are TIF images, which `parse_supplements.py` marks `not_machine_readable`. | `source/manifest.json`; the review |
| F6 | **The model types numbers.** qwen4 writes values and the verifier drops wrong ones afterwards (10 dropped). Picking numbers from a code-made list removes this error class. | test run; `clairic_extraction_plan.md` decision 2 |
| F7 | **The cross-check is unmeasured.** `s1check` asks clef-flash once per question, with no option rotation and no planted errors. | `local_llm.py` |
| F8 | **Judgment varies a lot between runs:** 0–28 records over 7 runs at temperature 0. | `references/local_models.md` |
| F9 | **The only picture of the graph is a Mermaid flowchart** in `report.md`. | `render_report.py` |
| F10 | **Shapes are used for validation only.** The graph did not state which shapes it conforms to; the 16 invariant shapes sat in one file bound to `pkg:` classes. *Fixed in step 1* (§3.4). | `validate_graph.py` |
| F11 | **Python 3.12 was pinned** in the paper-kg CI job and used for the test venv, by habit. All dependencies have 3.15 wheels, and the suite passes on 3.15.2. *Fixed in step 1.* | `ci.yml`; Slurm test job |

### Caps, truncations and skips (F4)

All found by the review; to be removed or logged.

- **`local_llm.py`:**
  - at most 16 figures per pass D;
  - `requote --limit 80`;
  - the whole paper goes in one request, and `--json-schema` refuses to chunk, so a long paper
    fails;
  - Clef and the link resolver see only `values[:6]` or `[:8]`;
  - missed-claim candidates come only from abstract, results, discussion and conclusion, and only
    on a cue regex.
- **`extract_components.py`:** declaration quotes are cut at 400 characters (the funding statement
  is 1,233 characters, its quote 392), and citing contexts are kept `[:5]`.
- **`parse_jats.py`:**
  - citation context is cut at 600 characters;
  - the PLOS data-availability statement in `<custom-meta>` is never parsed, so its statement
    has empty text;
  - body-level `list`, `disp-formula` and `boxed-text`, and section-level `def-list`,
    `fig-group` and `table-wrap-group`, are dropped;
  - `sub-article` (peer-review history) is ignored;
  - keywords come only from `<kwd>` (none here; MeSH from PubMed is not used).
- **Elsewhere:**
  - `select_checklists.py` keeps 3 profiles;
  - `render_report.py` caps the findings, hypotheses, designs, analyses, results and claims it
    lists;
  - `verify_quotes.py` cuts notes at 500 characters.

## 3. Design

### 3.1 Units: code enumerates, models label (F3, F4, F6)

Code splits the paper, its supplements and each figure into **units** before any model call. Each
unit has a stable id and a location: page, block, cell, bbox, or a figure, panel and tile.

| unit kind | found by |
|---|---|
| paragraph or block, list item, boxed text, display formula | JATS and PDF blocks, including the element types dropped today |
| statistic clause | a sentence split at statistic patterns (`t(df) =`, `F(a,b) =`, `p <`, `d =`, `r =`, `χ2`, AUC, accuracy, ...) |
| table, column, cell | JATS `<table-wrap>` and `table-wrap-group`, Docling and HTML tables; multi-level headers kept as paths |
| figure, panel, tile | JATS `<graphic>` or `fig-group` plus the image. Panels come from caption letters; a large panel is tiled so no region is read below a set resolution. |
| footnote, declaration, front-matter item, reference, custom-meta, sub-article | JATS tags and PDF block roles |
| entity mention candidate | code: lexicons, patterns (RRID, accession, catalog numbers), front-matter tags, and an OCR pass over figure images for text with boxes. Clairic cannot discover mentions (its lists stop at 32 items, and open lists returned almost nothing in the pilots), so it only labels candidates. |
| supplement file | parsed into units as a child document; TIF images are converted to PNG |

`checks/coverage.json` gives each unit one disposition:

- `extracted`: records cite it as evidence;
- `nothing_to_extract`: the model and its reason are kept;
- `deferred`: with a reason;
- `uncovered`.

Targeted passes run over uncovered units until none is left or a round adds nothing.

Status: the ledger (`scripts/ledger.py`, in `run.py audit` and the report) and the introspection step (`local_llm.py introspect`, runner step `introspect`) are in place. Still to do: targeted passes over *missed* units, statistic-clause and entity-candidate units, supplements as child documents, and SHACL checks that tie the graph's counts to the ledger.
"Exhaustive" means 0 units left `uncovered` without a logged reason. It does not mean every unit
yields records. Coverage by unit kind and section goes into the report, the viewer and the
graph; SHACL checks that the graph's counts match the ledger.

Nothing is truncated or capped silently:

- an over-long request is split by section or unit group, with the id plan shared;
- figures go in batches of at most 4 images per call;
- quotes are not cut;
- report lists that are shortened link to the full list;
- every skip is logged with a reason.

### 3.2 Which model does what (F6, F7, F8)

| work | model | how |
|---|---|---|
| front matter: people, ORCIDs, affiliations, funders, awards, dates, license, copyright, article type | **code** | JATS, Crossref, OpenAlex, PubMed (MeSH). ROR and ORCID identifiers only when a lookup resolves them. For a PDF-only paper, Clairic labels front-matter blocks with span-grounded text fields. |
| table structure (column roles, row families), statistic clauses, methods entities, entity-candidate types | **Clairic 27B** via `orcd-llm batch --verb extract` | one unit per call; every numeral listed as `v1..vN` and picked through an enum; code copies the printed string |
| figure kind, panel direction and significance marks | **Clairic** (image path) | ungrounded with images, so **direction only, never numbers**, as in the earlier internal review. A printed number on a figure is kept only if OCR found it with a box. |
| id plan; design, claims, hypotheses, limitations, links; synthesis across units | **muse-glimmer-bf16** (was qwen4), thinking on, `ask --json-schema` | chunked by section |
| per-field checks of Clairic labels, claim strength and hedging, link relations, `nothing_to_extract` | **Clef 27B** via `orcd-llm batch --verb decide --permute 3 --neutral-keys` | 3 option rotations × 2 key schemes |
| a check Clef contradicts or cannot settle | **chat model tier 2** (muse-glimmer-bf16) | a verdict counts only with a verbatim quote, else `unclear` |
| independent review | **gemma4** (a different model family from the extractor) | unchanged |
| host-agent path | **host model** | uses the same units, ledger and checks |

**Planted errors.** Each run plants errors in 25% of the checked fields, with a fixed seed, on
**copies** of the units; the real output is never changed. Clef's catch rate (with a Wilson CI)
and its false-alarm rate are reported per field and **per model**; clef-flash and Clef are
reported separately, never pooled. A field below its catch-rate floor goes to tier 2.

**Expected cost.** In the earlier internal review, Clef caught 0.20 of planted `analysis_status` errors and
0.61 of `direction` errors. Framing fields such as claim strength and hedging will mostly go to
tier 2, and tier 2 on every such field is new cost (the earlier internal review sent a capped sample).

**Judgment.** Findings become typed questions over code-made candidates (one per checklist item,
per analysis, per claim) instead of one open list, and the variation over repeated runs is
reported.

**Domain-neutral fields are untested.** The earlier internal review's useful fields were domain enums.
Clairic is tuned on business documents, so step 5 tests the domain-neutral wording against
profile vocabularies on synthetic papers before any real run.

### 3.3 Publication and research entities (F1, F2)

New schema classes, all domain-neutral:

- `Person`: name as printed, ORCID, affiliations, CRediT roles, corresponding author, equal
  contribution; editors included, with role `editor`.
- `Organization`: name, ROR or Funder Registry id, role (`affiliation`, `funder`, `ethics_body`,
  `repository`, `site`).
- `Grant`: award id, funder, principal award recipient.
- `Keyword`: author keywords and MeSH.
- Publication fields: history dates, copyright holder, article type, related articles
  (corrections, retractions, peer-review history).

`Statement` (funding, ethics, data availability, trial registration, ...) links to the `Grant`,
`Organization` and identifier records it names, including ethics approval numbers, registry ids
and data accessions. Funders named only in the statement text become `Organization` records with
the statement as evidence. Funders spelled two ways are merged by Funder Registry id, else by
normalized name, keeping both spellings.

`Entity` covers a research entity named in the paper. Its `entity_type` comes from a
domain-neutral enum:

- organism;
- anatomical structure;
- cell type;
- gene or protein;
- chemical;
- disease or condition;
- device or instrument;
- software;
- dataset;
- assay or method;
- site or location;
- other.

Each mention is evidence: a quote, or a figure or table region with an OCR box. An
`ontology_term` is written only when a tool resolved it (`structsense` on request). `Material`,
`Variable` and `Dataset` link to the `Entity` they instantiate.

### 3.4 Reusable SHACL shapes in the graph (F10). Done in step 1.

- **Modules** are listed in `schema/shapes/manifest.json`:
  - reusable core: `core/evidence`, `core/provenance`;
  - paper-kg: `paper_kg/flow`, `paper_kg/audit`, `paper_kg/naming`, `paper_kg/bindings`, and the
    generated closed shapes.
- **Versioning:** each module is an `owl:Ontology` with a version IRI.
- **Core targets.** The core modules target nodes by property (`pkg:hasEvidence`,
  `pkg:extractionMethod`, `pkg:ontologyTerm`), never by class. Another skill reuses them by adding
  its own `sh:targetClass` triples to the same shape IRIs; this keeps one rule with one message.
  The label rule (60 characters, one label) moved out of the core, because it would reject imported
  or multilingual labels.
- **What the graph carries:** a node describing itself with `dcterms:conformsTo` each module's
  version IRI. The build writes `<id>.shapes.ttl` (the modules plus the class hierarchy) and
  `<id>.trig` (data and modules as named graphs).
- **Tests:**
  - the core modules validate a non-paper-kg graph;
  - no reusable module targets a class;
  - modules are versioned;
  - the shipped shapes file fails a known-bad graph, so it is not vacuous.
- **Pitfalls,** documented in `graph_model.md`:
  - validate with the shapes file also given as the ontology graph and RDFS inference on, or the
    class-bound shapes match nothing;
  - validate the `.ttl`, not the `.trig`;
  - `owl:imports` is not followed;
  - the generated module's closed shapes on `prov:Agent`, `schema:Dataset` and other common
    classes must not be applied to a merged multi-skill store.

  Moving the generated classes to `pkg:` class IRIs, with mappings to the common ones, is a later
  schema change.

### 3.5 Faceted viewer (F9)

`scripts/render_viewer.py` writes `report/viewer.html`. It is self-contained: vanilla JavaScript
and SVG, no CDN, with the data embedded. Images are linked relative to `WORK/`; `--embed-images`
makes one shareable file.

- **Facets:** record type and flow layer, section, figure or table, extraction method,
  verification status, model or agent, claim strength, finding severity and status, coverage
  disposition, entity type.
- **Views:**
  - flow: layered columns from question to claim, with the links;
  - document: reading order, each unit colored by coverage, with its records beside it;
  - figures and tables: crops with OCR boxes and highlighted cells;
  - entities: people, organizations, grants and research entities;
  - findings and checks.
- **Detail pane:** fields; each evidence item with the quote highlighted in its paragraph, page,
  section path and crop; SHACL results; the producing model and run.
- Publishing the viewer as a private artifact happens only when asked. A confidential paper's
  viewer stays on disk.

### 3.6 Supplements and figure images (F0, F5)

Routes, in order; the route used is recorded and a paywall is never bypassed:

1. the PMC OA web service package, which has every figure image and supplement;
2. the publisher's file URLs (PLOS: `article/file?id=<doi>.s001&type=supplementary`);
3. the JATS `xlink:href` resolved against the publisher;
4. the repository API when the host is figshare or Zenodo;
5. for figures only, rendering the page from the PDF.

### 3.7 Validation on known truth

Hand-checked gold sets are not used, and agreement between models is not validation.

- **Synthetic papers with truth by construction**, rendered to JATS and PDF so they pass through
  paper-kg's own parsers. Each has front matter with known people, organizations and grants;
  tables (permuted columns, swapped groups, footnote markers, panel tables); result sentences with
  known statistics; methods with known splits and groups; figures drawn from known data with known
  text. The earlier internal review's `synth_truth.py` is domain-specific and writes its own format, so this
  is **new code**, not an adaptation.
- **Planted errors** (§3.2).
- **Metrics:** per field and per class, imbalance-aware (prevalence, per-class recall, balanced
  accuracy, macro-F1, MCC, floors and lift), plus unit-enumeration recall and precision.
  Thresholds are chosen by nested grouped CV with the objective declared first.
- **Not validated:** claims, hypotheses, limitations and judgment findings have no synthetic truth.
  They stay labeled as unvalidated, with their run-to-run variation reported.

### 3.8 orcd-llm `ask --json-schema`

It is needed for the chat model's nested-schema passes, since the servers sit behind a Unix-socket tunnel.
It is now merged on orcd-llm main; `python scripts/local_llm.py check` reports whether a checkout
has it. `batch --verb extract|decide` already constrain their own chat-model answers, so the
Clairic and Clef steps do not need it.

## 4. Order of work

Each step is a stacked PR on #134, merged after one independent agent review, green CI and a 0/0/0
leak scan.

| step | content | done when |
|---|---|---|
| 1 | Python 3.15; pypdfium2 renders; SHACL modules with `conformsTo` and shipped shapes | done: tests pass on 3.15; the test paper rebuilds and validates with 0 violations; figure crops exist |
| 2 | publication entities (§3.3 front matter); supplement and figure routes; the JATS elements dropped today; caps from F4 removed or logged | the test paper's 8 author affiliations and 1 editor, 1 ORCID, deduplicated funders with Funder Registry ids, statement-only funders, 5 awards and history dates are in the graph; supplements retrieved or deferred with every route tried |
| 2 (status) | | done on the test paper: 9 people (8 authors, 1 editor), 1 ORCID, 9 affiliations, 3 funders (ANR's two spellings merged, Funder Registry ids), 5 grants linked from the funding statement, dates, type, copyright; 7/7 supplements and 5 publisher graphics (2 figures, 2 tables, 1 equation) from the md5-checked PMC package, where 0/7 were retrieved before; TIFF supplements converted to PNG; graph conforms (0 violations). Caps removed or logged: pass D figures (now all), requote (chunked, all records), result values in prompts, checklist profiles, report evidence and diagram (stated), verify notes. Not done: MeSH keywords (no `<kwd>` in the test paper; PubMed MeSH route left for step 4); equation graphic not yet linked to its equation record |
| 3 | synthetic-truth generator (JATS and PDF) and metrics | a set of synthetic papers with frozen truth, before any wording iteration |
| 4 | unit enumeration, coverage ledger, targeted passes, coverage in the report | 0 units uncovered without a logged reason on the test paper; enumeration recall and precision on synthetic papers |
| 5 | local path on Clairic, Clef and the extraction chat model per §3.2, with planted errors | the chain runs end to end; per-field metrics on synthetic truth and per-model catch rates reported |
| 6 | entity candidates and labeling (§3.3 research entities) | entity metrics on synthetic papers |
| 7 | viewer | flow, document, figure and entity views and the facet filters work on the test paper in a headless browser |

**GPU.** Clairic and Clef 27B need H100 or H200; Clairic fails on A100. Exhaustive units are many:
the test paper has about 600 blocks and 100 cells, plus mentions, and each checked field costs 6
Clef variants. Expect 5–10× the earlier internal review's 3.6 min per paper. This is measured in step 5 and
reported. Jobs are preemptible, with a fallback partition.

**Image supplements are often text.** In the test paper, S1 Fig is a TIFF of transcript examples. The
unit pass (step 4) gives every image supplement and graphic an image unit that is transcribed
(with Clairic span grounding unavailable for images, transcriptions are `visual_transcription` and
checked by Clef), not only described.

## 5. Open questions

- Should research entities be mapped to ontologies by default through `structsense`, or only on
  request?
- What catch-rate floor per field before a Clef check is trusted without tier 2 (proposed: 0.85)?
