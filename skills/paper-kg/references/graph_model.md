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

`schema/pkg_extra_shapes.ttl` holds the invariant shapes I1–I14 (evidence, verification,
rationale for inferred and computed records, rubric basis, negative facts listing searched
sections, labels at most 60 characters, ontology terms as IRIs, and more).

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

## Evidence

Each `EvidencedNode` has `extraction_method` (`text_stated`, `table_cell`, `caption_stated`,
`figure_read`, `equation`, `computed`, `inferred`, `external_metadata`), `confidence`, and
`evidence` items (quote, source version, page, section path, block id, character offsets,
figure, table, cell, bounding box) with a `verification` status set by `verify_quotes.py`
(`verified_exact`, `verified_normalized`, `visual_region`, `judge_confirmed`). Text
normalization `pkg-norm-v1` is the only transformation allowed between a quote and its source.

## Outputs per paper

`graph/<paper_id>.ttl`, `.jsonld`, `.paperkg.json` (the merged, validated JSON),
`.idmap.json` (local id → IRI), `.build.json`, `.validation.json`, `.cqs.json`.
