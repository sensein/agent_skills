# Extraction contract (read before writing any fragment)

You write **fragments**: JSON files in `WORK/<paper>/extractions/` (or `checks/` for audit
records) that are partial `PaperKG` documents. Scripts merge, verify, mint IRIs, build RDF and
validate. **You never write Turtle, IRIs or UUIDs.**

## Shape

```json
{
  "extraction_runs": [{"id": "run:flow-methods", "label": "extract methods", "stage": "extract",
                       "started_at": "<ISO time>", "associated_agent": ["agent:host-model"],
                       "used": ["dv:jats", "dv:user_pdf"]}],
  "agents": [{"id": "agent:host-model", "label": "host language model", "agent_kind": "language_model",
              "name": "<your model id if known>"}],
  "hypotheses": [ ... ], "variables": [ ... ], "process_steps": [ ... ]
}
```

- One run per fragment. Records without `generated_by` inherit it.
- `started_at` is the actual current time read from a clock (UTC, ISO 8601), or leave it out.
  Never estimate it: merge removes, and reports, a `started_at` later than the run's own
  `ended_at`, and notes one later than the time the fragment file was written.
- Parallel passes: omit `agents` (merge supplies `agent:host-model`) or copy the block above
  byte for byte; two different definitions of one agent id are reported as a conflict.
- Top-level keys are the `PaperKG` attributes in `schema/paper_kg.yaml` (e.g. `hypotheses`,
  `study_designs`, `populations`, `eligibility_criteria`, `groups`, `sample_sets`, `materials`,
  `variables`, `process_steps`, `parameters`, `analyses`, `software`, `datasets`, `results`,
  `claims`, `limitations`, `evidence_links`, `statements`, `research_questions`,
  `negative_facts`, `findings`, `checklist_assessments`).
- Unknown keys or slots are rejected (closed shapes). Enum values must be exact
  (`schema/generated/paper_kg_skos.ttl` lists every concept with a definition).
- Validate a fragment before moving on:
  `python scripts/merge.py --validate-only WORK/extractions/<file>.json` (0 schema errors and 0
  unresolved references required; references to ids reserved in `_idplan.json` for passes still
  running are listed as pending).

## Identifiers

- `id` is a short **local** id, unique across the whole paper: `H1`, `grp:case`, `ss:movie3`,
  `step:align`, `par:window`, `an:mwu-region`, `R7`, `C3`, `L12`. Reuse the paper's own labels
  where they exist (`H2`, `RQ1`). Figures and tables already exist as `fig1`…, `table1`…,
  references as `ref1`…, equations as `eq1`…, document versions as `dv:jats`, `dv:user_pdf`.
- Reference other records by their local id (any fragment). Never invent an id you do not
  define somewhere.
- `label` is a name of at most 60 characters, never a sentence. Sentences go in
  `statement_text`, `description`, `rationale`, `text`.

## Evidence (every record you read from the paper)

```json
"extraction_method": "text_stated",
"confidence": 0.9,
"evidence": [{"quote": "<verbatim words copied from the source>", "page": 4,
              "section_path": "3 Methods > 3.3 ...", "source_version": "dv:jats"}]
```

- **Quotes are copied, never paraphrased.** Copy from `parsed/fulltext.md` (block text) or the
  table grid; 8–40 words is ideal; include the number you are extracting. `verify_quotes.py`
  drops any record whose quote is not in the source or whose number is not in its quote. Cite
  `block_id` when you have it. Copy punctuation as it stands: a quote that ends mid-sentence ends
  without a full stop; adding one makes the quote fail and drops the record.
- Table values: `"extraction_method": "table_cell"`, evidence
  `{"table": "table1", "cell": "3,2", "quote": "194 (48.9%)"}` (row,col from the JATS grid in
  fulltext.md, 0-based, header rows included).
- Figure values: `"extraction_method": "figure_read"`, evidence
  `{"figure": "fig4", "page": 7, "quote": "<text printed in the image, if any>"}`. Digitized
  values (read off an axis) **must** carry `value_low`/`value_high`; see `prompts/read_figure.md`.
- `inferred` records (your reading, not a statement) need a `rationale` **and** at least one
  quote that supports the inference. Use them sparingly: implied hypotheses, links between
  results and claims, unstated roles.
- A method stated once for many analyses (e.g. "all group comparisons used test X") applies
  to an analysis whose Results paragraph does not name it: use `text_stated` with the Methods
  quote as evidence when the statement clearly covers it; use `inferred` (with rationale) only
  when coverage is a judgment; omit `test_name` when nothing states it, and say so.
- `computed` is for scripts; you do not write computed records except negative facts you
  established by searching (then list `searched_sections`).
- `confidence` is your calibrated probability that the record is correct as written.

## Never

- Never invent a CURIE, DOI, PMID, URL, version or number. Unknown stays absent.
- Never "fix" the paper's numbers or wording. If two places disagree, extract both, each with
  its own evidence, and let the checks find the disagreement.
- Never merge distinct things to make the graph tidier (two samples, two definitions of an
  effect size, two scale ranges stay two records).
- Never fill a slot with a placeholder ("NA", "unknown"); omit it, and if its absence matters,
  write a `negative_facts` record with the sections you searched.
