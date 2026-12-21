"""Negative fixtures: every invariant must reject a minimal violation of it.

Each case mutates the valid synthetic example (schema/examples/minimal.paperkg.json)
and asserts that the builder or the validator rejects it with the expected
message. A green suite means the shapes are doing their job; never loosen a
shape to make a case pass.
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))

try:
    import pyshacl  # noqa: F401
    import rdflib  # noqa: F401
    HAVE = True
except ImportError:  # pragma: no cover
    HAVE = False

EXAMPLE = json.loads((SKILL / "schema" / "examples" / "minimal.paperkg.json").read_text())


def _prep(kg: dict) -> dict:
    import merge

    kg = copy.deepcopy(kg)
    cc = merge.container_classes()
    for key, val in kg.items():
        if key in cc:
            for r in (val if isinstance(val, list) else [val]):
                merge.fill_inlined(r, cc[key], r.get("generated_by"))
    return kg


def build_and_validate(kg: dict) -> tuple[list[str], dict | None]:
    import build_graph
    import validate_graph

    kg = _prep(kg)
    with tempfile.TemporaryDirectory() as d:
        stem = Path(d) / "x"
        try:
            build_graph.build(kg, stem)
        except build_graph.BuildError as e:
            return str(e).splitlines(), None
        return [], validate_graph.validate(stem.with_suffix(".ttl"))


def find(kg: dict, key: str, rid: str) -> dict:
    return next(r for r in kg[key] if r.get("id") == rid)


@unittest.skipUnless(HAVE, "rdflib/pyshacl not installed")
class TestValidExample(unittest.TestCase):
    def test_example_conforms(self):
        problems, rep = build_and_validate(EXAMPLE)
        self.assertEqual(problems, [])
        self.assertTrue(rep["conforms"], json.dumps(rep["violation_summary"], indent=1))

    def test_qualitative_trend_as_result_with_figure_region_conforms(self):
        # read_figure.md: a trend is a Result statement whose evidence is the figure region alone (refs #192)
        kg = copy.deepcopy(EXAMPLE)
        kg["results"].append({"id": "Rfig1_1", "label": "treated above control at all doses",
                              "statement_text": "The treated curve lies above the control curve at every dose.",
                              "produced_by": ["an:ttest"], "reported_in": ["fig1"], "extraction_method": "figure_read",
                              "generated_by": kg["results"][0]["generated_by"],
                              "evidence": [{"figure": "fig1", "page": 3, "bbox": "72,400,300,600",
                                            "verification": "visual_region"}]})
        problems, rep = build_and_validate(kg)
        self.assertEqual(problems, [])
        self.assertTrue(rep["conforms"], json.dumps(rep["violation_summary"], indent=1))

    def test_example_validates_against_the_json_schema(self):
        # multivalued slots (sample_set, addresses_question, ...) are arrays in the example (refs #192)
        import merge

        self.assertEqual(merge.schema_errors(_prep(EXAMPLE)), [])
        bad = copy.deepcopy(EXAMPLE)
        find(bad, "results", "R1")["sample_set"] = "ss:main"
        self.assertTrue(any("sample_set" in e for e in merge.schema_errors(_prep(bad))))
        bad = copy.deepcopy(EXAMPLE)
        find(bad, "hypotheses", "H1")["addresses_question"] = "RQ1"
        self.assertTrue(any("addresses_question" in e for e in merge.schema_errors(_prep(bad))))

    def test_iris_are_deterministic(self):
        import build_graph

        a = build_graph.Builder("10.0000/example.1")
        b = build_graph.Builder("10.0000/example.1")
        a.build(_prep(EXAMPLE))
        b.build(_prep(EXAMPLE))
        self.assertEqual(a.ids, b.ids)
        from rdflib.compare import isomorphic

        self.assertTrue(isomorphic(a.g, b.g))


@unittest.skipUnless(HAVE, "rdflib/pyshacl not installed")
class TestNegativeShapes(unittest.TestCase):
    def assertViolation(self, kg: dict, needle: str):
        problems, rep = build_and_validate(kg)
        if problems:
            self.assertTrue(any(needle in p for p in problems), problems)
            return
        self.assertFalse(rep["conforms"], f"expected a violation containing {needle!r}")
        msgs = list(rep["violation_summary"]) + rep["graph_errors"]
        self.assertTrue(any(needle in m for m in msgs), msgs)

    def mutate(self):
        return copy.deepcopy(EXAMPLE)

    def test_I1_missing_run(self):
        kg = self.mutate()
        del find(kg, "hypotheses", "H1")["generated_by"]
        self.assertViolation(kg, "I1: every evidenced record names")

    def test_I1_missing_evidence(self):
        kg = self.mutate()
        del find(kg, "hypotheses", "H1")["evidence"]
        self.assertViolation(kg, "I1: a record read from the paper")

    def test_I2_unverified(self):
        kg = self.mutate()
        find(kg, "claims", "C1")["evidence"][0]["verification"] = "unverified"
        self.assertViolation(kg, "I2:")

    def test_I3_figure_read_without_figure(self):
        kg = self.mutate()
        v = find(kg, "results", "R1")["values"][2]
        del v["evidence"][0]["figure"]
        v["evidence"][0]["quote"] = "12.4"
        self.assertViolation(kg, "I3:")

    def test_I4_inferred_without_rationale(self):
        kg = self.mutate()
        del find(kg, "evidence_links", "link:1")["rationale"]
        self.assertViolation(kg, "I4: inferred or computed")

    def test_I4_implied_hypothesis(self):
        kg = self.mutate()
        find(kg, "hypotheses", "H1")["hypothesis_status"] = "implied"
        self.assertViolation(kg, "I4: an implied hypothesis")

    def test_I5_digitized_without_band(self):
        kg = self.mutate()
        v = find(kg, "results", "R1")["values"][2]
        del v["value_low"], v["value_high"]
        self.assertViolation(kg, "I5:")

    def test_I5_qualitative_trend_value_without_band_or_quote(self):
        # a trend recorded as a figure_read StatisticValue has no number at all: with neither band nor quote, I5
        # rejects it even though value_low/value_high were never there to drop (refs #192)
        kg = self.mutate()
        v = find(kg, "results", "R1")["values"][2]
        for k in ("value", "value_low", "value_high"):
            v.pop(k, None)
        v["reading_tier"] = "qualitative_trend"
        self.assertTrue(all("quote" not in e for e in v.get("evidence", [])))
        self.assertViolation(kg, "I5:")
        # the same trend with a printed quote is no I5 violation: the rule is quote-or-band, not the tier
        v["evidence"][0]["quote"] = "increases with dose"
        problems, rep = build_and_validate(kg)
        self.assertEqual(problems, [])
        msgs = list(rep["violation_summary"]) + rep["graph_errors"]
        self.assertFalse(any("I5:" in m for m in msgs), msgs)

    def test_I6_value_outside_interval(self):
        kg = self.mutate()
        v = find(kg, "results", "R1")["values"][2]
        v["value_high"] = 12.1
        self.assertViolation(kg, "I6:")

    def test_I7_unlinked_result(self):
        kg = self.mutate()
        del find(kg, "results", "R1")["produced_by"]
        self.assertViolation(kg, "I7:")

    def test_I8_deterministic_without_computation(self):
        kg = self.mutate()
        del find(kg, "findings", "F1")["computation"]
        self.assertViolation(kg, "I8: a finding from a deterministic check")

    def test_I8_finding_without_concerns(self):
        kg = self.mutate()
        del find(kg, "findings", "F1")["concerns"]
        self.assertViolation(kg, "I8: a finding must name")

    def test_I9_rubric_without_basis(self):
        kg = self.mutate()
        del find(kg, "rubric_scores", "RS1")["based_on"]
        self.assertViolation(kg, "I9:")

    def test_I10_negative_fact_without_search(self):
        kg = self.mutate()
        del find(kg, "negative_facts", "NF1")["searched_sections"]
        self.assertViolation(kg, "I10:")

    def test_I11_long_label(self):
        kg = self.mutate()
        find(kg, "claims", "C1")["label"] = "x" * 61
        self.assertViolation(kg, "I11:")

    def test_I12_bad_ontology_term(self):
        kg = self.mutate()
        find(kg, "analyses", "an:ttest")["ontology_term"] = "welch t test"
        self.assertViolation(kg, "I12:")

    def test_I12_bare_accession_in_a_url_slot_is_expanded_not_failed(self):
        import build_graph

        self.assertEqual(build_graph.bare_address("NCT01234567"), "https://clinicaltrials.gov/study/NCT01234567")
        self.assertEqual(build_graph.bare_address("10.1000/xyz.1"), "https://doi.org/10.1000/xyz.1")
        self.assertEqual(build_graph.bare_address("www.example.org/data"), "https://www.example.org/data")
        self.assertIsNone(build_graph.bare_address("available on request"))
        self.assertIsNone(build_graph.bare_address("NCT0123"))  # not the registry's form: no guess
        self.assertIsNone(build_graph.bare_address("10.1000/a<b>"))  # would not be a valid IRI
        for acc, host in [("GSE12345", "geo/query/acc.cgi?acc=GSE12345"), ("phs000123.v1.p1", "study_id=phs000123.v1.p1"),
                          ("PRJNA12345", "bioproject/PRJNA12345"), ("SRP012345", "sra?term=SRP012345"),
                          ("ds000001", "openneuro.org/datasets/ds000001")]:
            self.assertTrue(build_graph.bare_address(acc).endswith(host), acc)
        kg = _prep(self.mutate())
        kg["document_versions"][0]["source_url"] = "NCT01234567"
        with tempfile.TemporaryDirectory() as d:
            rep = build_graph.build(kg, Path(d) / "x")
        self.assertTrue(any("expanded to https://clinicaltrials.gov/study/NCT01234567" in w for w in rep["warnings"]))
        # an address slot holding no address (a local path, a phrase) is left out, recorded; the build goes on
        for junk in ("available on request", "file://local/fulltext.md"):
            bad = _prep(self.mutate())
            bad["document_versions"][0]["source_url"] = junk
            with tempfile.TemporaryDirectory() as d:
                rep = build_graph.build(bad, Path(d) / "x")
            self.assertTrue(any("not an address, left out" in w for w in rep["warnings"]), junk)
        # an ontology term is never expanded: it must be a known CURIE
        term = self.mutate()
        find(term, "analyses", "an:ttest")["ontology_term"] = "10.1000/x"
        problems, _ = build_and_validate(term)
        self.assertTrue(any("an:ttest.ontology_term: I12:" in p for p in problems))

    def test_I14_evidence_locates_nothing(self):
        kg = self.mutate()
        find(kg, "groups", "g:treated")["evidence"] = [{"page": 2, "verification": "verified_exact"}]
        self.assertViolation(kg, "I14:")

    def test_unknown_enum_value(self):
        kg = self.mutate()
        find(kg, "claims", "C1")["claim_strength"] = "very strong"
        self.assertViolation(kg, "not in enum ClaimStrength")

    def test_unknown_slot_rejected(self):
        kg = self.mutate()
        find(kg, "claims", "C1")["importance"] = "high"
        self.assertViolation(kg, "not a slot of Claim")

    def test_dangling_reference(self):
        kg = self.mutate()
        find(kg, "results", "R1")["produced_by"] = ["an:missing"]
        self.assertViolation(kg, "dangling reference")

    def test_integer_type(self):
        kg = self.mutate()
        find(kg, "groups", "g:treated")["n"] = "twenty"
        self.assertViolation(kg, "expected integer")


REUSE_TTL = """
@prefix ex:   <https://example.org/other-skill/> .
@prefix pkg:  <https://brainkb.org/paper-kg/> .
@prefix pkgv: <https://brainkb.org/paper-kg/vocab/> .
@prefix prov: <http://www.w3.org/ns/prov#> .
@prefix oa:   <http://www.w3.org/ns/oa#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
ex:good a ex:Assertion ; rdfs:label "good" ; prov:wasGeneratedBy ex:run ;
    pkg:extractionMethod pkgv:ExtractionMethod_text_stated ; pkg:hasEvidence ex:e1 .
ex:e1 a ex:Quote ; oa:exact "the quote" ; pkg:verification pkgv:VerificationStatus_verified_exact .
ex:bad a ex:Assertion ; pkg:extractionMethod pkgv:ExtractionMethod_text_stated ; pkg:hasEvidence ex:e2 .
ex:e2 a ex:Quote ; pkg:page 3 .
"""


@unittest.skipUnless(HAVE, "rdflib/pyshacl not installed")
class TestShapeModules(unittest.TestCase):
    """The core modules are reusable: they validate a graph that uses none of paper-kg's classes."""

    def core_results(self, ttl: str) -> dict[str, set[str]]:
        from pkglib import shape_modules
        from rdflib import Graph

        shapes = Graph()
        for m in shape_modules(reusable_only=True):
            shapes.parse(m["path"], format="turtle")
        conforms, rg, _ = pyshacl.validate(Graph().parse(data=ttl, format="turtle"), shacl_graph=shapes,
                                           advanced=True)
        SH = rdflib.Namespace("http://www.w3.org/ns/shacl#")
        out: dict[str, set[str]] = {}
        for r in rg.subjects(rdflib.RDF.type, SH.ValidationResult):
            out.setdefault(str(rg.value(r, SH.focusNode)).rsplit("/", 1)[-1], set()).add(str(rg.value(r, SH.resultMessage)))
        return out

    def test_core_modules_validate_another_skills_graph(self):
        got = self.core_results(REUSE_TTL)
        self.assertNotIn("good", got)
        self.assertNotIn("e1", got)
        self.assertTrue(any(m.startswith("I1: every evidenced record names") for m in got["bad"]), got)
        self.assertTrue(any(m.startswith("I2:") for m in got["bad"]), got)
        self.assertTrue(any(m.startswith("I14") for m in got["e2"]), got)

    def test_reusable_modules_need_no_paper_kg_classes(self):
        from pkglib import shape_modules
        from rdflib import Graph

        SH = rdflib.Namespace("http://www.w3.org/ns/shacl#")
        for m in shape_modules(reusable_only=True):
            g = Graph().parse(m["path"], format="turtle")
            self.assertEqual(list(g.objects(None, SH.targetClass)), [], m["file"])

    def test_modules_are_versioned_ontologies(self):
        from pkglib import shape_modules
        from rdflib import OWL, Graph, URIRef

        for m in shape_modules():  # the generated module too: gen_artifacts.py appends its header
            g = Graph().parse(m["path"], format="turtle")
            self.assertIn((URIRef(m["iri"]), rdflib.RDF.type, OWL.Ontology), g, m["file"])
            self.assertEqual(str(g.value(URIRef(m["iri"]), OWL.versionIRI)), m["version_iri"], m["file"])

    def test_graph_states_conformance_and_ships_shapes(self):
        import build_graph
        import validate_graph
        from pkglib import shape_modules
        from rdflib import Dataset, Graph, Namespace, URIRef

        DCT = Namespace("http://purl.org/dc/terms/")
        with tempfile.TemporaryDirectory() as d:
            stem = Path(d) / "x"
            rep = build_graph.build(_prep(EXAMPLE), stem)
            g = Graph().parse(stem.with_suffix(".ttl"))
            node = URIRef(rep["graph_iri"])
            self.assertEqual({str(o) for o in g.objects(node, DCT.conformsTo)},
                             {m["version_iri"] for m in shape_modules()})
            self.assertIsNotNone(g.value(node, DCT.subject))
            shipped = stem.with_name("x.shapes.ttl")
            self.assertTrue(shipped.exists())
            self.assertTrue(validate_graph.validate(stem.with_suffix(".ttl"), shapes=shipped)["conforms"])
            # the shipped shapes are not vacuous: a known-bad graph fails with them alone
            bad = _prep(EXAMPLE)
            del find(bad, "hypotheses", "H1")["generated_by"]
            bstem = Path(d) / "bad"
            build_graph.build(bad, bstem)
            brep = validate_graph.validate(bstem.with_suffix(".ttl"), shapes=bstem.with_name("bad.shapes.ttl"))
            self.assertFalse(brep["conforms"])
            self.assertTrue(any("I1: every evidenced record names" in m for m in brep["violation_summary"]))
            ds = Dataset().parse(stem.with_suffix(".trig"), format="trig")
            names = {str(c.identifier) for c in ds.graphs()}
            self.assertIn(rep["graph_iri"], names)
            self.assertTrue({m["version_iri"] for m in shape_modules()} <= names)


if __name__ == "__main__":
    unittest.main()
