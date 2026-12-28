# Graph model, identifiers and provenance

## Source of truth

`schema/paper_kg.yaml` (LinkML) defines every class, slot and enum. `scripts/gen_artifacts.py`
generates, into `schema/generated/`:

- `paper_kg.schema.json`: JSON Schema used to validate fragments (`merge.py`)
- `paper_kg_shapes.ttl`: closed SHACL node shapes (unknown properties are violations)
- `paper_kg.owl.ttl` and `class_hierarchy.ttl`: OWL and the `rdfs:subClassOf` graph, used as
  the SHACL ontology graph with RDFS inference
- `paper_kg_skos.ttl`: one `skos:ConceptScheme` per enum; each value is a concept
  `pkgv:<Enum>_<value>` with a definition and, where one exists, `skos:exactMatch` to an
  external term (e.g. CiTO citation intents, Micropublication `mp:supports`)
- `rdf_map.json`: slot → predicate and range map used by `build_graph.py`

`schema/shapes/` holds the invariant shapes (I1–I25) as modules, listed in load order in
`schema/shapes/manifest.json`:

| module IRI (`https://brainkb.org/paper-kg/shapes/…`) | file | reusable | rules |
|---|---|---|---|
| `core/evidence` | `core/evidence.ttl` | yes | I14 evidence locates something and has a verification status; I2 text/table/caption-stated records have verified evidence; I3 figure reads point at a figure |
| `core/provenance` | `core/provenance.ttl` | yes | I1 generating run and evidence; I4 rationale for inferred and computed records; I12 ontology terms are IRIs |
| `paper_kg/flow` | `paper_kg/flow.ttl` | no | I4 implied hypotheses; I5 figure-read bands; I6 intervals contain their value; I7 results linked to an analysis or a derivation step; I20 acyclic apparatus; I21–I23 claim links and origin; I25 derivation steps name their equations |
| `paper_kg/audit` | `paper_kg/audit.ttl` | no | I8 findings; I9 rubric; I10 searched negatives; I13 deferred items; I24 claim evidence inputs are pointers or declared gaps |
| `paper_kg/naming` | `paper_kg/naming.ttl` | no | I11 labels at most 60 characters, one per node (kept out of core: it would reject imported or multilingual labels) |
| `paper_kg/bindings` | `paper_kg/bindings.ttl` | no | binds the core shapes to `pkg:EvidencedNode` and `pkg:Evidence` |
| `paper_kg/schema` | `../generated/paper_kg_shapes.ttl` | no | closed shapes generated from the LinkML schema |

Each module is an `owl:Ontology` with `owl:versionIRI` `<module IRI>/<version>` and
`owl:imports` for the modules it builds on. Every built graph has one node describing itself
(`prov:Entity`, `dcmitype:Dataset`) with `dcterms:subject` the publication and
`dcterms:conformsTo` each module's version IRI. `build_graph.py` also writes
`graph/<id>.shapes.ttl` (all modules plus the class hierarchy) and `graph/<id>.trig` (the data
and each module as named graphs), so anyone can re-validate without this skill:

    pyshacl -s graph/<id>.shapes.ttl -e graph/<id>.shapes.ttl -i rdfs -a graph/<id>.ttl

Pass the shapes file as the ontology graph too (`-e`) with RDFS inference (`-i rdfs`): the
class-bound shapes target `pkg:EvidencedNode` and similar superclasses, which match nothing
without the class hierarchy, and the graph would then "conform" vacuously. Validate the `.ttl`,
not the `.trig`: pyshacl treats every named graph of a TriG file, the shape graphs included, as
data. `owl:imports` is documentation; pyshacl does not follow it by default and the IRIs do not
resolve yet.

The generated module (`paper_kg/schema`) has closed shapes on some widely used classes
(`prov:Agent`, `prov:Activity`, `schema:Dataset`, `schema:SoftwareSourceCode`, `mp:Claim`,
`fabio:ResearchPaper`, `doco:*`, `biro:*`). Use it to validate a paper-kg graph on its own. Do not
apply it to a store that merges other skills' graphs: their triples on those classes would be
rejected as unknown properties.

### Reusing the core shapes in another skill

The `core/` modules target nodes by property, not by class (paper-kg's evidence vocabulary under `pkg:`, used here as the lab's shared terms): any subject of
`pkg:extractionMethod` or `pkg:hasEvidence`, and any object of `pkg:hasEvidence`. A skill that
records evidence with those properties (and `oa:exact`, `pkg:inFigure`, `pkg:inTable`,
`pkg:verification`, `prov:wasGeneratedBy`) can load `core/*.ttl` as they are. To cover its own
classes as well, it writes a small bindings file that adds targets to the same shape IRIs, as
`paper_kg/bindings.ttl` does:

    pkgs:EvidencedProvenance sh:targetClass ex:MyAssertion .

Adding targets keeps each rule and its message in one place. Wrapping a shape in `sh:node`
would report only a generic "does not conform" result. `tests/test_schema_shapes.py`
validates a small graph that uses none of paper-kg's classes with the core modules alone.
The module IRIs are not yet dereferenceable; load the files.

## Namespaces

| prefix | IRI | use |
|---|---|---|
| `pkg:` | `https://brainkb.org/paper-kg/` | classes and properties minted by this skill |
| `pkgv:` | `https://brainkb.org/paper-kg/vocab/` | SKOS concepts for enum values |
| `kb:` | `https://brainkb.org/kb/` | instance IRIs |

Classes reuse established vocabularies where they fit: `fabio:ResearchPaper`,
`doco:Section/Figure/Table/Formula`, `biro:BibliographicReference`, `mp:Claim`,
`schema:Dataset`, `schema:SoftwareSourceCode`, `prov:Activity`, `prov:Agent`. Evidence uses
Web Annotation terms (`oa:exact`, `oa:start`, `oa:end`).

## Instance IRIs

Fragments use short local ids (`H1`, `an:groupdiff`, `table2/cell/3,1`). `build_graph.py` mints

    kb:<uuid5(uuid5(NAMESPACE_URL, "https://brainkb.org/kb/"), "<Class>|<DOI or paper id>|paper-kg|<local id>")>

so the same paper always yields the same IRIs and a re-run updates nodes instead of
duplicating them. No blank nodes are emitted (inlined evidence and values get minted IRIs).

## Provenance

Every fragment declares one `ExtractionRun` (`prov:Activity`) associated with an `Agent`
(`prov:Agent`: the scripts, the host model, the reviewer). Records point to it with
`prov:wasGeneratedBy`; runs `prov:used` the document versions they read. Document versions
(JATS, user PDF, supplements) are linked to the publication with `pkg:versionOf`. Review
operations are a separate run whose overlay records keep the earlier value in `skos:note`.

## Publication entities

The front matter is read by code, not by a model (`extraction_method: document_metadata`, each
record quoting its own front-matter block):

| class | from JATS | identifiers |
|---|---|---|
| `pkg:Person` (schema:Person) | `<contrib>`: authors and editors, author position, CRediT roles, corresponding, equal contribution | ORCID (`https://orcid.org/...`); e-mail addresses are never kept |
| `pkg:Organization` (schema:Organization) | `<aff>` (role `affiliation`), `<funding-source>` (role `funder`); pass A adds ethics bodies, repositories and sites named only in statements | Funder Registry `https://doi.org/10.13039/N`, ROR |
| `pkg:Grant` | `<award-group>`: award id, funders, recipients | award id |
| `pkg:Keyword` | `<kwd-group>`; MeSH and publisher subjects | source (`author_keyword`, `mesh`, `publisher_subject`) |

The publication also gets dates (received, accepted, published), article type, subjects,
copyright, related articles, `author_records` and `editors`. Funders spelled two ways in one
paper are one organization (same funder id, or the same name tokens ignoring accents and
function words). An organization or grant pass A writes that matches a front-matter record is
merged into it. Statement ids are `stmt:<type>:<sha1(text)[:8]>`, so they stay stable when blocks
are added before them.

## Images and supplements

`acquire_source.py` takes the PMC open-access package (`pmc-oa-opendata`, md5-checked) when the
paper has one: every supplement and the publisher's figure, table and equation graphics
(`source/graphics/`). A figure's or table's `image_path` is then the image as published; the
PDF crop is the fallback. Supplement routes are recorded per file (`retrieval_route`:
`pmc_cloud`, `publisher_file`, `pmc_bin`, `doi_target`, `institutional_proxy`). Image
supplements (TIFF, GIF and the like) are converted to PNG pages (`derived_path`) so that a
vision model can read them; `local_path` stays the file as published.

## Evidence

Each `EvidencedNode` has `extraction_method` (`text_stated`, `table_cell`, `caption_stated`,
`figure_read`, `equation`, `computed`, `inferred`, `external_metadata`), `confidence`, and
`evidence` items (quote, source version, page, section path, block id, character offsets,
figure, table, cell, bounding box) with a `verification` status set by `verify_quotes.py`
(`verified_exact`, `verified_normalized`, `verified_ocr`, `visual_region`, `judge_confirmed`). Text
normalization `pkg-norm-v1` is the only transformation allowed between a quote and its source.

### Numbers in quotes

`verify_quotes.py` keeps a record only when each number in its numeric slots is a whole token of
its verified quote, and `run_checks.py` executes a check request only when its numbers are located
the same way, and the statistics checks compute with the same reading. How printed numbers are read (one
reader, `scripts/numread.py`, used by verification and by `checks/stats_core.py`):

| printed | read as | note |
|---|---|---|
| `1,234`, `1 234` (thin or no-break space) | 1234 | separator followed by exactly three digits |
| `F(2,57)`, `F(1,234)`, `[80.1,90.3]`, `groups 1,2,3` | 2 and 57; 1 and 234; 80.1 and 90.3; 1, 2 and 3 | never 257, 1234 or 123: after `(` or `[` a comma never groups thousands |
| `1,5` (decimal comma) | 1 and 5 | never 1.5: it cannot be told from a df pair or a list, and a false match is worse than a miss (a requote fixes a miss) |
| `0,036`, `0,250` (decimal comma after a zero) | 0 and 36; 0 and 250 | never 36 or 250: a group of zeros does not start a thousands number. The statistics checks reject a decimal-comma value and do not compute with a part of it |
| `2·5` (middle dot) | 2.5 | decimal point in Lancet style |
| `1.2e-5`, `1.2 e-5`, `1.2 × 10−5`, `1.2 × 10 − 5`, `1.2x10^-5`, `1.2 × 10⁻⁵`, `10⁻⁵` | 1.2e-5 (1e-5) | `× 10 − 5` with a true minus sign (U+2212) is a superscript a PDF text layer flattened; with an ASCII `-` (`5 x 10 - 3`) or with no `×` it is arithmetic; a spaced `e` counts only after a decimal mantissa (`3.88 e-3`, not `Fig 3 e-4`); `*` and `⋅` work like `×` |
| `n = − 1`, `r = − .32`, `(− 0.4, 0.2)` | −1, −0.32, −0.4 and 0.2 | a sign set apart after `=`, `(`, `[`, `<`, `>`, `:` or a comma is the number's sign |
| `45%`, `45 percent` | 45, and 0.45 for a proportion | a proportion matches only a printed percentage |
| `seventeen`, `twenty-five`, `two hundred and five` | 17, 25, 205 | number words, whole phrases only: not `two thousand`, `twenty-five hundred`, `one-sided`, `two-way`, or the pronoun `one` (`one of`, `no one`) |

Equality is exact, for verification and for check inputs alike (12.4 never matches "12", 1.32
never matches "1"): a number more or less precise than the printed one was not read from the paper.

## Apparatus arrangement

A device or fixture is a `Material`. `part_of` names the material it is mounted on or housed in
(`pkg:partOf`, acyclic by shape I20); the arrangement as stated (opposite walls, a height, a
distance) goes in `description` with the stating sentence as evidence, and any number in it is a
`Parameter` of the step that uses the apparatus.

## Theoretical and numerical work

A derivation, proof or analytic solution (`DesignType` `theoretical_derivation`) and a deterministic
numerical check of it (`numerical_verification`) use the same flow records, plus:

| need | record | how |
|---|---|---|
| assumptions, ansatz, boundary and initial conditions, approximations, parameter regimes | `pkg:Assumption` (container key `assumptions`, ids `asm:`) | `statement_text`, `assumption_kind`, `scope`, `author_stated`; records that rest on one name it in `pkg:assumes` (ProcessStep, Analysis, Result, Claim) |
| derivation steps and links between equations | `ProcessStep` with `step_type` `derivation` | `hasInput` the equations it starts from, `hasOutput` the equation it reaches, `implementsEquation` the equations it applies; I25 rejects a derivation step that names no equation (unless it carries a rationale) |
| analytic result | `Result` with `pkg:derivedBy` (range ProcessStep) | added beside `producedBy` (range Analysis, unchanged), so a derivation is never recorded as an invented analysis; I7 accepts either, or a rationale |
| numerical verification | `Analysis` with `analysis_type` `numerical_verification` | its results carry `producedBy` the analysis and, when they check a derived result, `derivedBy` the same step |
| error norms, convergence order, asymptotic values | `StatisticKind` `error_norm`, `convergence_order`, `asymptotic_value` | the norm, the refined quantity or the limit taken goes in `measured_quantity` |

All of this is additive: existing graphs, slots and their meanings are unchanged. A study whose
design types are **all** analytic (`pkglib.ANALYTIC_DESIGN_TYPES`; one decision, `pkglib.analytic_study`,
from the confirmed profile, overruled by empirical records in the graph) is treated as such by the audit:
`select_checklists.py` sets the core items about sampled units, allocation and statistical
inference not applicable by rule (`checks/checklist_design_na.json`) and selects the `THEORY-NUM`
checklist (any study with one of its design types gets it); the rubric's D6 rule scores derivation
detail instead of preregistration, D7 counts a result derived by a step that names its equations as
supported, and D8 takes the validity range stated by assumptions (`references/rubric.md`);
`claim_evidence.py` does not list sample, control, allocation or uncertainty inputs as missing. A
mixed study (an analytic model fitted to sampled data) is audited as an empirical one. A classification
the graph contradicts (populations, sample sets, groups, ethics or consent statements, analyses other than a
test-free numerical verification, or statistic values other than a numerical check's error norm, convergence order
or asymptotic value, in an "analytic" paper; `pkglib.empirical_evidence`) is a major `internal_inconsistency` finding
(`design_classification_consistent`), the not-applicable items go back on the worklist, and the empirical
rules apply.

## Claim origin

Every `Claim` has a required `claim_origin`: `this_study` (a finding of the paper's own data or
analysis), `prior_literature` (a finding attributed to earlier work), `mixed` (one sentence
comparing or combining the two) or `speculative` (a conjecture, implication or proposal no data
tests). It is read from the sentence (its verbs and citation markers); the section is a hint only.
The two main kinds are judged differently, so the report lists them in separate tables:

- `this_study` and `mixed` claims need an `EvidenceLink` to a `Result` or `Analysis` (shape I21);
  `s1check` asks whether the linked results support them.
- `prior_literature` and `mixed` claims list the cited `Reference` records in `cites_references`
  (`pkg:citesReference`), or carry a `rationale` saying why there is none (I22). The links are
  set by `verify_quotes.py` after the quotes are located (`scripts/claim_refs.py`), from the
  sentence around each *verified* quote in the block the verifier found it in, and only in the
  citation syntax the paper uses: JATS `<xref ref-type="bibr">` elements when present
  (authoritative); otherwise bracket markers (`[3]`, `[4-6]`) when the paper prints them as its
  style, and author-year markers (`(Lee and Park, 2020)`, `Lee et al. (2020)`) matched by the whole
  first-author surname and year. Parenthesized numbers, statistics (`F(1, 32)`), ranges with a unit
  (`[18-65] years`) and markers with a number that is not a reference are never read, and a range
  is never cut to its endpoints. A reference the extractor listed that no marker confirms is
  removed (counted in `verification_report.json` under `citation_links`), so a wrong link cannot
  satisfy I22: when unsure, the link is left out and the claim needs a rationale.
- `unknown` marks a claim from a fragment written before `claim_origin` existed: `merge.py` sets it
  so old work still merges, shape I23 reports each such claim, and `local_llm.py origin WORK`
  classifies only those claims (a small model pass over each claim's text and quotes; nothing is
  re-extracted). Extractors never choose `unknown`.

`compare_runs.py` reports agreement per origin.

## Evidence inputs per claim

A level-of-evidence judgment about a claim needs inputs the graph already holds in pieces. The
audit's `claim_evidence` stage (`scripts/claim_evidence.py`, after the review overlay) gathers
them into one `ClaimEvidence` record per claim (`pkg:ClaimEvidence`, id `ce:<claim id>`, in
`checks/claim_evidence.json`). It is computed, like `ReproducibilityAssessment`: it quotes
nothing, calls no model, applies no threshold and carries no grade. Every record it used is in
`based_on` (`pkg:basedOn`): the evidence links, results, analyses, sample sets, groups, designs
and findings, each with its own verified evidence. No grading scheme (GRADE, OCEBM, ...) is
chosen here.

| slot | derived from |
|---|---|
| `for_claim` | the claim |
| `n_supporting_results`, `contradicting_results` | `EvidenceLink` result → claim: `supports`/`partially_supports` support, `contradicts` contradicts |
| `sample_sizes`, `units_of_analysis` | the supporting results' `sample_set` and their analyses' `applied_to`: `total_n` (else the sum of `group_counts`) and `SampleSet.unit_of_analysis` |
| `n_independent_sample_sets` | those sample sets, counting sets that share a group as one (they overlap in units); conservatively, a set without group counts is counted together with the others (it cannot be shown disjoint; said in `notes`). Different groups over the same units cannot be detected |
| `control_groups` | groups with role `control` or `comparator` in those sample sets, the supporting results' `groups` or their values' `groups` |
| `uncertainty_kinds` | `UncertaintyKind` values among the supporting results' `values`: `sd`, `se`, `iqr`, `range` (kind range, or a min and a max), `ci` (a value with `ci_low` and `ci_high`), `p_value`; a point estimate, count, percent or test statistic alone is not uncertainty |
| `design_types`, `randomized`, `blinded`, `preregistration` | only for a claim with a supporting result or analysis (a claim about earlier work, a conjecture, or a claim only contradicted here is not judged by this paper's design, even when it addresses a hypothesis; nor do design findings reach it): the study designs that test a hypothesis the claim `addresses`; else every design of the paper (said in `notes`). `design_types` is the union; the three TriState slots are multivalued here and list every distinct value the designs state, so two values mean the designs disagree |
| `findings_for`, `findings_against` | findings whose `concerns` name the claim, a supporting result or its values; or (except a deterministic check naming a result, which is about that result only) an analysis behind the supporting results or a design tied to the claim (chosen through a hypothesis, or the paper's only design; under the all-designs fallback with several designs, design findings are not attributed and `notes` says so); or (when the finding names no result) a traced sample set or group. `check_passed` → for; any other type that is `confirmed` or `candidate` with severity other than `info` → against; `refuted`, `not_checkable` and `info` findings are left out |
| `findings_on_contradicting` | findings matched the same way on the contradicting results, their values and analyses (passed checks and concerns alike). Matching the contradicting side alone never puts a finding in for/against; a finding bearing on both sides (a shared analysis, results on both sides) is listed in both |
| `missing_inputs` | what could not be traced, from a fixed list: `no result linked`, `no supporting result`, `no study design`, `randomized/blinded/preregistration not stated`, `no sample set traced`, `no sample size`, `no unit of analysis`, `no control group`, `no statistic values`, `no uncertainty reported` |

A claim about earlier work usually has no result in the paper: its profile says `no result linked`
and nothing else, and the report shows "no result in this paper". Shape I24 requires each profile
to name one claim and either list what it is based on or name what is missing. The report's
section 3 shows the profiles as a table, claims about this study first.

## Outputs per paper

`graph/<paper_id>.ttl`, `.jsonld`, `.paperkg.json` (the merged, validated JSON),
`.idmap.json` (local id → IRI), `.build.json`, `.validation.json`, `.cqs.json`.
