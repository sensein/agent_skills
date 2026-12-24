#!/usr/bin/env python3
"""Check an Extraction Core dataset beyond what JSON Schema can express.

LinkML validation (``linkml-validate``) checks types, enums, patterns and
required slots. This script runs that validation and then the cross-record
rules that make a dataset reproducible:

  - every reference (paper_id, generated_by, extracted_by, target_assertion, ...)
    resolves to an object defined in the same dataset
  - a record's ``extracted_by`` model is one of its run's ``models``, and is
    given when the run used more than one
  - a review's ``review_run`` lists the reviewing model among its ``models``
  - a record whose grounding was ``not_found`` is not ``accepted`` or ``verified``
  - character offsets have an ``offset_convention`` and do not end before they start
  - an ``accepted`` concept mapping was not ``model_proposed_unverified``
  - a concept mapping names a target unless it is ``no_match`` (which needs a
    ``no_match_reason``), and its ``match_confidence`` follows from its SKOS
    relation (exactMatch -> exact, other matches -> partial, no_match -> none)
  - a concept mapping's ``mapped_iri`` is its ``mapped_curie`` written in full
  - an entity's SKOS slots (exact_match, close_match, ...) hold exactly its
    accepted concept mappings: every accepted mapping is asserted in the slot
    for its skos_relation, and nothing is asserted without an accepted mapping
  - every id and ontology term can become an IRI: it is a valid full IRI, or a
    CURIE whose prefix the schema declares (otherwise RDF conversion fails)

The cross-record rules are skipped for a file whose values have the wrong shape
(an object where an id belongs, say), because records cannot be linked up then.

Usage:
  python schemas/extraction_core/check_dataset.py DATA.yaml [DATA2.json ...]
  python schemas/extraction_core/check_dataset.py --json DATA.yaml

Exit code is non-zero if any file has a problem or cannot be read. Requires
``linkml`` (1.10 or later).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

SCHEMA_PATH = Path(__file__).resolve().parent / "extraction_core.yaml"
ROOT_CLASS = "ExtractionDataset"
# Ranges that name terms in external ontologies; they are never defined in a dataset.
EXTERNAL_TERMS = {"OntologyClass", "OntologyProperty"}
# OntologyMappable slot for each skos_relation value.
SKOS_SLOTS = {"exact_match": "exact_match", "close_match": "close_match", "broad_match": "broad_match",
              "narrow_match": "narrow_match", "related_match": "related_match",
              "mapping_relation": "mapping_relation"}
CHECKS_SKIPPED = "cross-record checks skipped: fix the schema problems first"


def load_instance(path: Path) -> dict:
    text = path.read_text(encoding="utf-8")
    if path.suffix == ".json":
        return json.loads(text)
    import yaml  # PyYAML ships with linkml; only needed for YAML input

    try:
        return yaml.safe_load(text)
    except yaml.YAMLError as exc:
        raise ValueError(f"not valid YAML: {exc}") from exc


def schema_problems(instance: dict) -> list[str]:
    """Run LinkML (JSON Schema) validation against the Extraction Core schema."""
    from linkml.validator import validate

    report = validate(instance, str(SCHEMA_PATH), ROOT_CLASS)
    return [f"schema: {r.message}" for r in report.results]


def _reference_slots(sv):
    """Map class name -> {slot name: (range class, multivalued)} for id references."""
    refs: dict[str, dict[str, tuple[str, bool]]] = {}
    for cname in sv.all_classes():
        for slot in sv.class_induced_slots(cname):
            rng = slot.range
            if rng not in sv.all_classes() or rng in EXTERNAL_TERMS or slot.inlined or slot.inlined_as_list:
                continue
            if not sv.get_identifier_slot(rng):
                continue
            refs.setdefault(cname, {})[slot.name] = (rng, bool(slot.multivalued))
    descendants = {c: set(sv.class_descendants(c)) for c in sv.all_classes()}
    return refs, descendants


def _iri_slots(sv) -> dict[str, set[str]]:
    """Map class name -> slots whose values are ids, references or ontology terms."""
    return {cname: {slot.name for slot in sv.class_induced_slots(cname)
                    if slot.range == "uriorcurie"
                    or (slot.range in sv.all_classes() and sv.get_identifier_slot(slot.range))}
            for cname in sv.all_classes()}


def iri_problem(value: str, prefixes) -> str | None:
    """Why ``value`` cannot be expanded to an IRI, or None if it can."""
    from linkml_runtime.utils.metamodelcore import URIorCURIE

    if any(ch.isspace() for ch in value):
        return "contains whitespace"
    if not URIorCURIE.is_valid(value):  # the check linkml-convert applies
        return "has characters that are not allowed in an IRI or CURIE; percent-encode them in a full IRI"
    if "://" in value:
        return None
    prefix, colon, _local = value.partition(":")
    if not colon:
        return "is neither a CURIE nor a full IRI"
    if prefix not in prefixes:
        return f"uses prefix {prefix}, which the schema does not declare; use the full IRI or add the prefix"
    return None


def expand(value: str | None, prefixes) -> str | None:
    """``value`` as a full IRI, so a CURIE and the IRI it stands for compare equal."""
    if not isinstance(value, str) or "://" in value:
        return value
    prefix, _colon, local = value.partition(":")
    return f"{prefixes[prefix].prefix_reference}{local}" if prefix in prefixes else value


def _nested_ranges(sv) -> dict[tuple[str, str], str]:
    """Map (class, slot) -> range for inlined slots, to reach SourceLocation, ReviewDecision, ..."""
    return {(cname, slot.name): slot.range
            for cname in sv.all_classes() for slot in sv.class_induced_slots(cname)
            if slot.range in sv.all_classes() and (slot.inlined or slot.inlined_as_list
                                                   or not sv.get_identifier_slot(slot.range))}


def well_shaped(instance: dict) -> bool:
    """Whether lists, objects and plain values are where the schema puts them.

    The cross-record rules rely on this. Other schema problems (a bad enum value,
    a missing slot) do not stop them.
    """
    from linkml_runtime.utils.schemaview import SchemaView

    sv = SchemaView(str(SCHEMA_PATH))
    nested = _nested_ranges(sv)
    multivalued = {(cname, slot.name): bool(slot.multivalued)
                   for cname in sv.all_classes() for slot in sv.class_induced_slots(cname)}

    def ok(obj, cname: str) -> bool:
        if not isinstance(obj, dict):
            return False
        for key, value in obj.items():
            if value is None or (cname, key) not in multivalued:
                continue
            if isinstance(value, list) != multivalued[cname, key]:
                return False
            rng = nested.get((cname, key))
            for item in value if isinstance(value, list) else [value]:
                if not (ok(item, rng) if rng else not isinstance(item, (dict, list))):
                    return False
        return True

    return ok(instance, ROOT_CLASS)


def _walk(obj, cname, nested, out):
    """Yield (class, object) for every nested object we know the class of."""
    if not isinstance(obj, dict):
        return
    out.append((cname, obj))
    for key, value in obj.items():
        rng = nested.get((cname, key))
        if rng is None:
            continue
        for item in value if isinstance(value, list) else [value]:
            _walk(item, rng, nested, out)


def integrity_problems(instance: dict) -> list[str]:
    from linkml_runtime.utils.schemaview import SchemaView

    sv = SchemaView(str(SCHEMA_PATH))
    refs, descendants = _reference_slots(sv)

    prefixes = sv.schema.prefixes

    objects: list[tuple[str, dict]] = []
    _walk(instance, ROOT_CLASS, _nested_ranges(sv), objects)

    index: dict[str, str] = {}  # id -> class
    problems: list[str] = []
    for cname, obj in objects:
        oid = obj.get("id")
        if oid is None or cname == ROOT_CLASS:
            continue
        if oid in index:
            problems.append(f"duplicate id {oid}")
        index[oid] = cname

    iri_slots = _iri_slots(sv)
    for cname, obj in objects:
        where = obj.get("id") or cname
        for slot in sorted(iri_slots[cname]):
            value = obj.get(slot)
            for item in value if isinstance(value, list) else [value]:
                why = iri_problem(item, prefixes) if isinstance(item, str) else None
                if why:
                    problems.append(f"{where}: {slot} {item!r} {why}")

    for cname, obj in objects:
        where = obj.get("id") or cname
        for slot, (rng, _multi) in refs.get(cname, {}).items():
            value = obj.get(slot)
            if value is None:
                continue
            for target in value if isinstance(value, list) else [value]:
                if target not in index:
                    problems.append(f"{where}: {slot} -> {target} is not defined in this dataset")
                elif index[target] not in descendants[rng]:
                    problems.append(f"{where}: {slot} -> {target} is a {index[target]}, expected {rng}")

    runs = {r["id"]: r for r in instance.get("extraction_runs") or [] if "id" in r}
    record_classes = descendants["ExtractionRecord"]
    for cname, obj in objects:
        where = obj.get("id") or cname
        run = runs.get(obj.get("generated_by"))
        model = obj.get("extracted_by")
        if run and model and model not in (run.get("models") or []):
            problems.append(f"{where}: extracted_by {model} is not among the models of run {run['id']}")
        if cname in record_classes and run and not model and len(run.get("models") or []) > 1:
            problems.append(f"{where}: has no extracted_by, but run {run['id']} used several models")
        status = obj.get("record_status")
        if obj.get("evidence_verification") == "not_found" and status in ("accepted", "verified"):
            problems.append(f"{where}: grounding not_found but record_status is {status}")
        for location in obj.get("source_location") or []:
            problems += location_problems(where, location)
        for review in obj.get("reviews") or []:
            rrun = runs.get(review.get("review_run"))
            reviewer = review.get("reviewer")
            if rrun and reviewer and index.get(reviewer) == "ModelVersion" \
                    and reviewer not in (rrun.get("models") or []):
                problems.append(f"{where}: reviewer {reviewer} is not among the models of run {rrun['id']}")
        for mapping in obj.get("concept_mappings") or []:
            problems += mapping_problems(where, mapping, prefixes)
        if cname == "Entity":
            problems += skos_problems(where, obj, prefixes)
    return problems


def location_problems(where: str, location: dict) -> list[str]:
    start, end = location.get("char_start"), location.get("char_end")
    problems = []
    if (start is not None or end is not None) and not location.get("offset_convention"):
        problems.append(f"{where}: character offsets have no offset_convention")
    if isinstance(start, int) and isinstance(end, int) and end < start:
        problems.append(f"{where}: char_end {end} is before char_start {start}")
    return problems


def skos_problems(where: str, entity: dict, prefixes) -> list[str]:
    """The SKOS slots are the accepted concept mappings, no more and no less."""
    # Keyed by full IRI; the value keeps the term as written, for the message.
    accepted_terms = {(m.get("skos_relation"), expand(m.get("mapped_curie"), prefixes)): m.get("mapped_curie")
                      for m in entity.get("concept_mappings") or [] if m.get("mapping_status") == "accepted"}
    asserted_terms = {(rel, expand(term, prefixes)): term
                      for rel, slot in SKOS_SLOTS.items() for term in entity.get(slot) or []}
    accepted = {(key[0], term) for key, term in accepted_terms.items() if key not in asserted_terms}
    asserted = {(key[0], term) for key, term in asserted_terms.items() if key not in accepted_terms}
    problems = [f"{where}: accepted {rel} mapping to {term} is missing from {SKOS_SLOTS.get(rel, rel)}"
                for rel, term in sorted(accepted, key=str) if rel in SKOS_SLOTS]
    problems += [f"{where}: {SKOS_SLOTS[rel]} asserts {term} without an accepted mapping"
                 for rel, term in sorted(asserted, key=str)]
    return problems


# skos relation -> match_confidence, as in structsense ait_tables.SKOS_TO_CONFIDENCE
RELATION_TO_CONFIDENCE = {"exact_match": "exact", "close_match": "partial", "broad_match": "partial",
                          "narrow_match": "partial", "related_match": "partial",
                          "mapping_relation": "partial"}


def mapping_problems(where: str, mapping: dict, prefixes) -> list[str]:
    problems = []
    curie, status = mapping.get("mapped_curie"), mapping.get("mapping_status")
    if status == "no_match":
        if curie:
            problems.append(f"{where}: no_match mapping still names a target {curie}")
        if not mapping.get("no_match_reason"):
            problems.append(f"{where}: no_match mapping has no no_match_reason")
        if mapping.get("skos_relation"):
            problems.append(f"{where}: no_match mapping has skos_relation {mapping['skos_relation']}")
        expected = "none"
    else:
        if not curie:
            problems.append(f"{where}: mapping has no mapped_curie and is not marked no_match")
        expected = RELATION_TO_CONFIDENCE.get(mapping.get("skos_relation"))
    iri = mapping.get("mapped_iri")
    if iri and curie and expand(iri, prefixes) != expand(curie, prefixes):
        problems.append(f"{where}: mapped_iri {iri} is not mapped_curie {curie}")
    if status == "accepted" and mapping.get("alignment_method") == "model_proposed_unverified":
        problems.append(f"{where}: accepted mapping to {curie} was never tool-verified")
    if status == "accepted" and not mapping.get("skos_relation"):
        problems.append(f"{where}: accepted mapping to {curie} has no skos_relation")
    given = mapping.get("match_confidence")
    if given and expected and given != expected:
        problems.append(f"{where}: match_confidence {given} does not follow from "
                        f"{mapping.get('skos_relation') or status} (expected {expected})")
    return problems


def check(path: Path) -> list[str]:
    try:
        instance = load_instance(path)
    except (OSError, ValueError) as exc:  # ValueError covers bad JSON, YAML and UTF-8
        return [f"cannot read file: {exc}"]
    if not isinstance(instance, dict):
        return ["top level must be a mapping (an ExtractionDataset)"]
    problems = schema_problems(instance)
    if not well_shaped(instance):
        return problems + [CHECKS_SKIPPED]
    return problems + integrity_problems(instance)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("files", nargs="+", type=Path)
    parser.add_argument("--json", action="store_true", help="print a JSON report")
    args = parser.parse_args(argv)

    report = {str(p): check(p) for p in args.files}
    if args.json:
        print(json.dumps(report, indent=2))
    else:
        for name, problems in report.items():
            status = "ok" if not problems else f"{len(problems)} problem(s)"
            print(f"{name}: {status}")
            for problem in problems:
                print(f"  - {problem}")
    return 1 if any(report.values()) else 0


if __name__ == "__main__":
    sys.exit(main())
