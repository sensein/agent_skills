# Extract the paper's entities

Run this after the profile is confirmed (`extractions/profile.json`). It can run in parallel with
the flow passes; grounding links entities to flow records, so run `entities.py ground` (or
`run.py audit`, which runs it) after `run.py verify`. Read `prompts/extraction_contract.md` first:
the rules on quotes and on never inventing identifiers apply here.

An **entity** is a named thing the paper refers to: whatever the paper's field names. A wet-lab
paper has genes, strains, reagents, regions and cell types; a clinical paper has conditions,
instruments and scales, interventions and outcomes; an ML paper has models, datasets and
benchmarks, metrics, tasks, algorithms, hyperparameters, theorems and lemmas, libraries and
compute. The type list is chosen for each paper, not fixed.

| step | you write | then |
|---|---|---|
| 1 types | `entities/types.json` | |
| 2 mentions | `entities/mentions.json` | `python scripts/entities.py ground WORK` |
| 3 decisions (only if requested) | `entities/decisions.json` | `python scripts/entities.py ground WORK` again |

With a local or remote model instead of you: `python scripts/entities.py run WORK --chat MODEL
[--decider DECISION_MODELS]` (or `local_llm.py entities WORK`) does steps 1–3 with the same rules.

## Step 1: the type inventory

`python scripts/entities.py plan WORK` writes `entities/types.seed.json`: the seed types of the
paper's profiles (from `references/entity_types.yaml`), each with a description and the grounders
that may resolve it. Read the paper and write `entities/types.json`:

```json
{"status": "confirmed", "confirmed_by": {"id": "agent:host-model", "label": "host language model",
                                         "agent_kind": "language_model"},
 "types": [
  {"name": "organism", "description": "...", "origin": "seed", "profiles": ["wet_lab_biology"],
   "grounders": ["structsense:Species"], "justification": "rats are the subjects"},
  {"name": "speech_sound_stimulus", "description": "A named speech sound used as a stimulus.",
   "origin": "proposed", "grounders": [],
   "justification": "the task is built from named speech sounds",
   "quote": "<verbatim text from the paper>", "block_id": "jats:b23"}]}
```

- Decide every seed type: list it only if the paper has entities of it (the scripted `entities.py plan` asks the model
  for a present/absent decision with a reason for each seed).
- Propose an open type (`origin: proposed`) when the paper's entities fit no seed type. It needs a
  snake_case `name`, a `description`, a `justification`, and a verbatim `quote` with its
  `block_id` showing such an entity; a proposed type whose quote does not verify is dropped.
- `grounders` come from the list in `types.seed.json` (or `structsense:<Label>`); leave the list
  empty when no registry or ontology can resolve the type. Never add a grounder to make a type
  look resolvable.

## Step 2: mentions

Read every text block (all sections, figure captions, table cells). For each occurrence of an
entity of an inventory type, write one mention:

```json
{"mentions": [
  {"text": "Cntnap2", "type": "gene", "block_id": "jats:b2", "name": "contactin associated protein 2"},
  {"text": "KO", "type": "strain_or_line", "block_id": "jats:b2", "name": "Cntnap2 knockout rat",
   "context": "Rats with Cntnap2 knockout (KO)"},
  {"text": "anti-GFAP", "type": "antibody", "block_id": "jats:b31", "name": "anti-GFAP antibody",
   "identifier": "<the RRID exactly as printed in jats:b31>"}]}
```

- `text` is copied exactly from the block named by `block_id`; the verifier finds it there (whole
  words only) and records its character offsets. A mention whose text is not in its block is
  dropped.
- `name` is the entity's full name, the same string for every mention of one entity: the
  paper's own expansion of an abbreviation, never a name the paper does not support. Mentions
  with the same type and name become one entity.
- `context` (optional) is a longer verbatim passage of the same block containing `text`, when the
  text is short and occurs more than once.
- `identifier` (optional) is an id printed in the same block for this entity (RRID, DOI, arXiv id,
  repository id such as `org/model-name`, catalog number), copied exactly. Never look one up or
  complete it from memory: tools resolve identifiers in step 3.
- Do not write records for authors, affiliations or funders (front matter covers them), or for
  generic words ("data", "model", "participants") that name no specific thing.

## Step 3: grounding and decisions

`entities.py ground` verifies the mentions, resolves entities, and runs each type's grounders:
structsense's cached ontologies (exact label or synonym lookups are accepted by structsense's own
rule, and only for the entity's own name as the paper prints it; index candidates, hits on other
strings, and types grounded through a broader scope are not), Hugging Face, DOI, arXiv, RRID and
Wikidata lookups (an identifier the mention carries, as its verified `identifier` or in the
parenthetical right after it, is accepted when it resolves; ids found only nearby and search hits are
candidates). Registry lookups send entity names to public services, so they do not run offline or
for a confidential paper. It writes `checks/entities.json`
and `entities/entities_report.json`, and lists the candidates it cannot accept on its own in
`entities/decision_requests.json`.

If there are requests, answer each one in `entities/decisions.json`:

```json
{"match:ent:organism:rat": {"answer": "c1", "term": "http://purl.obolibrary.org/obo/NCBITaxon_10116",
                            "reason": "NCBITaxon 'Rattus norvegicus' is the lab rat"},
 "match:ent:statistical_method:d-prime": {"answer": "none",
                            "rejected": ["<every IRI in the request's candidates>"], "reason": "..."},
 "rel:ent:organism:rat": {"answer": "exact", "term": "http://purl.obolibrary.org/obo/NCBITaxon_10116",
                          "reason": "..."}}
```

- For `answer: "none"`, list every candidate IRI of the request in `rejected`. A rejection covers only
  those candidates: when a new candidate appears, the request comes back.
- `answer` is one option key of the request. `term` is copied from the request: the chosen
  candidate's IRI from its `candidates` map (match requests), or its `term` (relation requests).
  Candidate keys can change between runs; an answer whose term is missing or no longer a candidate
  is not applied and the request comes back. Choose `none` when no candidate denotes the entity
  as the paper uses it: an unaccepted candidate is better than a wrong grounding.
- A `match:` answer naming an ontology term is followed by a `rel:` request (the SKOS relation:
  exact, close, broader, narrower, related, none) on the next run; answer it too.
- Judge meaning in context, not string similarity. Do not invent options or terms.

The report's Entities section lists types, grounded and ungrounded counts and why: a type whose
grounders could not run (no structsense index, offline) is reported as unavailable, not as absent.
