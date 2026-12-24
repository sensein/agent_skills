"""Tests for the Extraction Core LinkML schema (schemas/extraction_core).

The schema tests need ``linkml`` and are skipped without it; CI installs it in
the dedicated "Extraction Core schema" job. They check that the schema loads,
that every ExtractionRecord carries the universal and provenance slots, that the
valid example passes and that each invalid example is rejected for the reason it
documents.
"""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import re
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
SCHEMA_DIR = REPO_ROOT / "schemas" / "extraction_core"
SCHEMA = SCHEMA_DIR / "extraction_core.yaml"
EXAMPLES = SCHEMA_DIR / "examples"

HAVE_LINKML = importlib.util.find_spec("linkml") is not None

UNIVERSAL_SLOTS = {"paper_id", "source_location", "source_excerpt", "assertion",
                   "generated_by", "extracted_by", "extracted_at"}


def load_checker():
    spec = importlib.util.spec_from_file_location("check_dataset", SCHEMA_DIR / "check_dataset.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class SchemaFilesTest(unittest.TestCase):
    def test_schema_and_examples_exist(self):
        self.assertTrue(SCHEMA.is_file())
        self.assertTrue((EXAMPLES / "ExtractionDataset-hu2026.yaml").is_file())
        self.assertTrue(list((EXAMPLES / "invalid").glob("*.yaml")))


@unittest.skipUnless(HAVE_LINKML, "linkml not installed")
class ExtractionCoreSchemaTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from linkml_runtime.utils.schemaview import SchemaView

        cls.sv = SchemaView(str(SCHEMA))
        cls.checker = load_checker()

    def test_every_record_type_has_universal_slots(self):
        records = self.sv.class_descendants("ExtractionRecord", reflexive=False)
        self.assertGreaterEqual(len(records), 6)
        for cname in records:
            slots = {s.name for s in self.sv.class_induced_slots(cname)}
            self.assertLessEqual(UNIVERSAL_SLOTS, slots, cname)
            for required in ("paper_id", "generated_by"):
                self.assertTrue(self.sv.induced_slot(required, cname).required, f"{cname}.{required}")

    def test_run_pins_skill_and_model_versions(self):
        self.assertTrue(self.sv.induced_slot("skill", "ExtractionRun").required)
        self.assertTrue(self.sv.induced_slot("models", "ExtractionRun").required)
        self.assertTrue(self.sv.induced_slot("skill_version", "SkillVersion").required)
        self.assertTrue(self.sv.induced_slot("model_identifier", "ModelVersion").required)
        self.assertTrue(self.sv.induced_slot("prompt_sha256", "PromptVersion").required)

    def test_spreadsheet_provenance_vocabularies_match_ait_code(self):
        # field_provenance labels, evidence outcomes and extraction flags must stay
        # in step with the structsense AIT pipeline that writes them.
        sys.path.insert(0, str(REPO_ROOT / "skills" / "structsense"))
        from scripts import ait_tables

        labels = self.sv.get_enum("FieldProvenanceLabelEnum").permissible_values
        self.assertEqual({pv.title for pv in labels.values()}, set(ait_tables.PROVENANCE_LABELS))
        outcomes = set(self.sv.get_enum("EvidenceVerificationEnum").permissible_values)
        vocabularies = ait_tables.load_schema()["vocabularies"]
        self.assertLessEqual(set(vocabularies["evidence_verified"]), outcomes)
        flags = set(self.sv.get_enum("ExtractionFlagEnum").permissible_values)
        self.assertEqual(flags, set(vocabularies["extraction_flag"]))

    def test_every_enum_value_builds_its_enum_in_generated_python(self):
        # linkml-convert builds Python classes from the schema, and LinkML keeps the
        # matched permissible value on each enum object as `.code`. A value that
        # shadows an EnumDefinitionImpl attribute (as a value named `code` did)
        # corrupts every member: MapperTypeEnum("llm").code was the `code` value.
        from linkml.generators.pythongen import PythonGenerator

        module = PythonGenerator(str(SCHEMA)).compile_module()
        for enum_name, enum in self.sv.all_enums().items():
            cls = getattr(module, enum_name)
            for value in enum.permissible_values:
                with self.subTest(enum=enum_name, value=value):
                    member = cls(value)
                    self.assertIsInstance(member, cls)
                    self.assertEqual(member.code.text, value)

    def test_hashes_accept_structsense_format(self):
        import hashlib

        digest = hashlib.sha256(b"prompt text").hexdigest()
        for cname, slot in (("PromptVersion", "prompt_sha256"), ("RunConfiguration", "config_sha256"),
                            ("SourceDocument", "content_checksum")):
            pattern = re.compile(self.sv.induced_slot(slot, cname).pattern)
            with self.subTest(slot=slot):
                self.assertRegex("sha256:" + digest, pattern)  # what structsense writes
                self.assertRegex(digest, pattern)
                for bad in ("md5:" + digest, "sha256:" + digest[:40], digest.upper()):
                    self.assertNotRegex(bad, pattern)

    def test_jsonld_context_is_current_and_declares_1_1(self):
        spec = importlib.util.spec_from_file_location("gen_jsonld_context", SCHEMA_DIR / "gen_jsonld_context.py")
        gen = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(gen)
        committed = (SCHEMA_DIR / "extraction_core.context.jsonld").read_text(encoding="utf-8")
        self.assertEqual(committed, gen.build_context(), "run gen_jsonld_context.py to regenerate")
        context = json.loads(committed)["@context"]
        self.assertEqual(context["@version"], 1.1)
        self.assertEqual(context["CL"], {"@id": "http://purl.obolibrary.org/obo/CL_", "@prefix": True})

    def test_jsonld_links_entities_to_external_ontology_terms(self):
        # The point of the SKOS slots and the OntologyClass ranges: in RDF the
        # entity links to the CL term itself, and ontology-valued fields are IRIs.
        import rdflib
        import yaml
        from rdflib import Namespace, URIRef

        data = yaml.safe_load((EXAMPLES / "ExtractionDataset-hu2026.yaml").read_text(encoding="utf-8"))
        context = json.loads((SCHEMA_DIR / "extraction_core.context.jsonld").read_text(encoding="utf-8"))
        doc = {**context, **json.loads(json.dumps(data, default=str))}
        graph = rdflib.Graph().parse(data=json.dumps(doc), format="json-ld")

        obo = "http://purl.obolibrary.org/obo/"
        skos = Namespace("http://www.w3.org/2004/02/skos/core#")
        exc = Namespace("https://brainkb.org/extraction-core/")
        entity = URIRef("https://example.org/extraction/entity/pvalb-interneuron")
        self.assertEqual(set(graph.objects(entity, skos.exactMatch)), {URIRef(obo + "CL_4023018")})
        self.assertIn(URIRef(obo + "NCBITaxon_10090"), set(graph.objects(None, exc.taxon)))
        self.assertIn(URIRef(obo + "ECO_0000006"), set(graph.objects(None, exc.evidence_code)))
        self.assertIn(URIRef(obo + "RO_0002215"), set(graph.objects(None, exc.predicate)))
        for prop in (exc.taxon, exc.mapped_curie, exc.entity_class, exc.predicate, exc.evidence_code):
            for value in graph.objects(None, prop):
                self.assertIsInstance(value, URIRef, f"{prop} -> {value!r} is not a node")

    def example(self) -> dict:
        return self.checker.load_instance(EXAMPLES / "ExtractionDataset-hu2026.yaml")

    def problems(self, data: dict) -> list[str]:
        return self.checker.schema_problems(data) + self.checker.integrity_problems(data)

    def test_prefixes_cover_what_structsense_writes(self):
        # A CURIE whose prefix the schema does not declare cannot be converted to RDF.
        config = json.loads((REPO_ROOT / "skills" / "structsense" / "default_ontology" / "ttl_config.json")
                            .read_text(encoding="utf-8"))
        expected = {p: f"http://purl.obolibrary.org/obo/{p}_" for p in config["obo_prefixes"]}
        expected.update({p: iri.removesuffix("{id}") for p, iri in config["curie_expansions"].items()
                         if not p.startswith("_")})
        declared = {p: str(self.sv.schema.prefixes[p].prefix_reference)
                    for p in expected if p in self.sv.schema.prefixes}
        self.assertEqual(declared, expected)

    def test_ids_that_cannot_become_iris_are_rejected(self):
        for bad in ("NOSUCH:0000181", "urn:uuid:1", "no-prefix", "CL:0000 540"):
            with self.subTest(slot="entity_class", value=bad):
                data = self.example()
                data["entities"][1]["entity_class"] = bad
                self.assertIn(f"entity_class {bad!r}", "\n".join(self.problems(data)))
            with self.subTest(slot="id", value=bad):
                data = self.example()
                data["claim_clusters"][0]["id"] = bad
                self.assertIn(f"id {bad!r}", "\n".join(self.problems(data)))
        for good in ("ZFA:0000181", "HGNC:9704", "http://example.org/term/1"):
            with self.subTest(value=good):
                data = self.example()
                data["entities"][1]["entity_class"] = good
                self.assertEqual(self.problems(data), [])

    def test_required_lists_may_not_be_empty(self):
        # LinkML's generated Python refuses an empty required list, so RDF conversion fails.
        data = self.example()
        data["extraction_runs"][0]["models"] = []
        self.assertTrue(any("/extraction_runs/0/models" in p for p in self.checker.schema_problems(data)))
        data = self.example()
        data["entity_mentions"][0]["field_provenance"][0]["provenance_labels"] = []
        self.assertTrue(any("provenance_labels" in p for p in self.checker.schema_problems(data)))
        for cname in self.sv.all_classes():
            for slot in self.sv.class_induced_slots(cname):
                if slot.required and slot.multivalued:
                    self.assertEqual(slot.minimum_cardinality, 1, f"{cname}.{slot.name}")

    def test_added_prefixes_convert_to_rdf(self):
        # What linkml-convert does: build the Python objects, then dump Turtle.
        from linkml.generators.pythongen import PythonGenerator
        from linkml_runtime.dumpers import rdflib_dumper
        from linkml_runtime.loaders import yaml_loader
        from rdflib import URIRef

        data = self.example()
        data["entities"][1]["entity_class"] = "ZFA:0000181"
        module = PythonGenerator(str(SCHEMA)).compile_module()
        dataset = yaml_loader.load(json.loads(json.dumps(data, default=str)), target_class=module.ExtractionDataset)
        graph = rdflib_dumper.as_rdf_graph(dataset, self.sv)
        self.assertIn(URIRef("http://purl.obolibrary.org/obo/ZFA_0000181"), set(graph.objects()))

    def test_id_characters_that_break_rdf_are_rejected(self):
        # Wiley's older DOIs contain < and >, which linkml-convert refuses.
        wiley = "DOI:10.1002/(SICI)1096-9861(19990503)407:3<345::AID-CNE4>3.0.CO;2-P"
        for bad in (wiley, 'ex:a"b', "ex:a|b", "ex:a%b", "http://example.org/a<b>"):
            with self.subTest(value=bad):
                data = self.example()
                data["assertions"][1]["cited_source"] = [bad]
                self.assertIn(f"cited_source {bad!r}", "\n".join(self.problems(data)))
        for good in ("DOI:10.1016/S0896-6273(00)80701-1", wiley.replace("<", "%3C").replace(">", "%3E")
                     .replace("DOI:", "https://doi.org/")):
            with self.subTest(value=good):
                data = self.example()
                data["assertions"][1]["cited_source"] = [good]
                self.assertEqual(self.problems(data), [])

    def test_provenance_rules(self):
        def location(**changes):
            def change(data):
                data["entity_mentions"][0]["source_location"][0].update(changes)
            return change

        def mention(**changes):
            return lambda data: data["entity_mentions"][0].update(changes)

        cases = [
            (location(char_start=50, char_end=10), "char_end 10 is before char_start 50"),
            (location(offset_convention=None), "offsets have no offset_convention"),
            (mention(extracted_by=None), "has no extracted_by"),
            (mention(evidence_verification="not_found", record_status="verified"),
             "grounding not_found but record_status is verified"),
        ]
        for change, message in cases:
            with self.subTest(message=message):
                data = self.example()
                change(data)
                self.assertIn(message, "\n".join(self.problems(data)))
        # A run with one model implies the extractor, and start 0 is still an offset.
        data = self.example()
        data["entity_mentions"][0].update(generated_by="ex:run/hu2026-ner-1-judge", extracted_by=None)
        self.assertEqual(self.problems(data), [])
        data = self.example()
        data["entity_mentions"][0]["source_location"][0] = {"char_start": 0}
        self.assertIn("offsets have no offset_convention", "\n".join(self.problems(data)))

    def test_mapping_details_must_agree(self):
        data = self.example()
        mapping = data["entities"][0]["concept_mappings"][0]
        mapping["mapped_iri"] = "http://purl.obolibrary.org/obo/CL_4023018"
        self.assertEqual(self.problems(data), [])
        mapping["mapped_iri"] = "http://purl.obolibrary.org/obo/CL_0000540"
        self.assertIn("mapped_iri http://purl.obolibrary.org/obo/CL_0000540 is not mapped_curie CL:4023018",
                      "\n".join(self.problems(data)))
        data = self.example()
        data["entities"][1]["concept_mappings"][0]["skos_relation"] = "exact_match"
        self.assertIn("no_match mapping has skos_relation exact_match", "\n".join(self.problems(data)))

    def test_curie_and_full_iri_are_the_same_term(self):
        iri = "http://purl.obolibrary.org/obo/CL_4023018"
        data = self.example()
        data["entities"][0]["exact_match"] = [iri]
        self.assertEqual(self.problems(data), [])
        data = self.example()
        data["entities"][0]["concept_mappings"][0]["mapped_curie"] = iri
        self.assertEqual(self.problems(data), [])

    def test_wrongly_shaped_data_is_reported_not_raised(self):
        def on(collection, **changes):
            return lambda data: data[collection][0].update(changes)

        cases = {
            "skill as object": on("extraction_runs", skill={"id": "ex:skill/x"}),
            "review as string": on("entity_mentions", reviews=["x"]),
            "mapping as string": on("entities", concept_mappings=["CL:1"]),
            "match as object": on("entities", exact_match=[{"id": "CL:4023018"}]),
            "match as string": on("entities", exact_match="CL:4023018"),
            "id as list": on("entities", id=["ex:a"]),
            "runs as mapping": lambda data: data.update(
                extraction_runs={r["id"]: r for r in data["extraction_runs"]}),
        }
        for name, change in cases.items():
            with self.subTest(name), tempfile.TemporaryDirectory() as tmp:
                data = self.example()
                change(data)
                path = Path(tmp) / "data.json"
                path.write_text(json.dumps(data, default=str), encoding="utf-8")
                problems = self.checker.check(path)
                self.assertTrue(any(p.startswith("schema:") for p in problems), problems)
                self.assertIn(self.checker.CHECKS_SKIPPED, problems)

    def test_unreadable_files_do_not_stop_the_others(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_yaml, bad_json, bad_text = (Path(tmp) / n for n in ("bad.yaml", "bad.json", "bad-text.yaml"))
            bad_yaml.write_text("id: [unclosed", encoding="utf-8")
            bad_json.write_text('{"id": NOPE', encoding="utf-8")
            bad_text.write_bytes(b"id: \xff\xfe")
            bad = [bad_yaml, bad_json, bad_text, Path(tmp) / "missing.yaml"]
            good = EXAMPLES / "ExtractionDataset-hu2026.yaml"
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = self.checker.main(["--json", *map(str, bad), str(good)])
        report = json.loads(out.getvalue())
        self.assertEqual(code, 1)
        self.assertEqual(report[str(good)], [])
        for path in bad:
            self.assertTrue(report[str(path)][0].startswith("cannot read file: "), report[str(path)])

    def test_alignment_method_table_covers_structsense(self):
        structsense = REPO_ROOT / "skills" / "structsense"
        written = set()
        for path in (structsense / "scripts").glob("*.py"):
            written |= set(re.findall(r"""alignment_method["']?\]?\s*[:=]\s*["']([a-z_]+)["']""",
                                      path.read_text(encoding="utf-8")))
        item = json.loads((structsense / "schemas" / "aligned-item.schema.json").read_text(encoding="utf-8"))
        written |= set(item["properties"]["alignment_method"]["enum"]) - {None}
        self.assertIn("trusted_ontology", written)

        readme = (SCHEMA_DIR / "README.md").read_text(encoding="utf-8")
        table = readme.split("| structsense `alignment_method` |")[1].split("\n\n")[0]
        rows = [line.strip("|").split("|") for line in table.splitlines()[2:]]
        self.assertLessEqual(written, {v for row in rows for v in re.findall(r"`([a-z_]+)`", row[0])})
        methods = {v for row in rows for v in re.findall(r"`([a-z_]+)`", row[1])}
        self.assertTrue(methods)
        self.assertLessEqual(methods, set(self.sv.get_enum("AlignmentMethodEnum").permissible_values))

    def test_example_offsets_match_its_text(self):
        data = self.example()
        claim, mention = data["assertions"][0], data["entity_mentions"][0]
        at, start = mention["source_location"][0], claim["source_location"][0]["char_start"]
        self.assertEqual(claim["source_excerpt"][at["char_start"] - start:at["char_end"] - start],
                         mention["surface_form"])

    def test_valid_example_passes(self):
        problems = self.checker.check(EXAMPLES / "ExtractionDataset-hu2026.yaml")
        self.assertEqual(problems, [])

    def test_missing_provenance_is_rejected(self):
        problems = self.checker.check(EXAMPLES / "invalid" / "ExtractionDataset-missing-provenance.yaml")
        text = "\n".join(problems)
        for slot in ("skill", "models", "paper_id", "generated_by"):
            self.assertIn(f"'{slot}' is a required property", text)

    def test_broken_references_are_rejected(self):
        problems = self.checker.check(EXAMPLES / "invalid" / "ExtractionDataset-broken-references.yaml")
        text = "\n".join(problems)
        self.assertIn("ex:paper/missing is not defined", text)
        self.assertIn("extracted_by ex:model/model-b is not among the models", text)
        self.assertIn("grounding not_found but record_status is accepted", text)
        self.assertIn("never tool-verified", text)
        self.assertIn("match_confidence exact does not follow from broad_match", text)
        self.assertIn("no_match mapping has no no_match_reason", text)
        self.assertIn("accepted exact_match mapping to UBERON:0003881 is missing from exact_match", text)
        self.assertIn("close_match asserts UBERON:0003881 without an accepted mapping", text)
        self.assertFalse(any(p.startswith("schema:") for p in problems), problems)


if __name__ == "__main__":
    unittest.main()
