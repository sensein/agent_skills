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


if __name__ == "__main__":
    unittest.main()
