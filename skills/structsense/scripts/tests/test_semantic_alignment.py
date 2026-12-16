"""Semantic candidates (exact + BM25 + embeddings, fused) and the SKOS relation judge.

A five-class ontology, a hashing embedder and fake judges: no network, no GPU.
"""
import copy
import hashlib
import json

import numpy as np
import pytest

import concept_mapping as cm
import relation_judge as rj
import semantic_index as si

OBO = "http://purl.obolibrary.org/obo/"
OWL = f"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#"
         xmlns:owl="http://www.w3.org/2002/07/owl#"
         xmlns:obo="{OBO}"
         xmlns:oboInOwl="http://www.geneontology.org/formats/oboInOwl#">
 <owl:Ontology rdf:about="{OBO}xo.owl"/>
 <owl:Class rdf:about="{OBO}XO_0000001"><rdfs:label>neuron</rdfs:label>
  <obo:IAO_0000115>An electrically excitable cell that transmits signals.</obo:IAO_0000115></owl:Class>
 <owl:Class rdf:about="{OBO}XO_0000002"><rdfs:label>interneuron</rdfs:label>
  <oboInOwl:hasExactSynonym>inhibitory local circuit neuron</oboInOwl:hasExactSynonym>
  <obo:IAO_0000115>A neuron whose axon stays within a local circuit.</obo:IAO_0000115>
  <rdfs:subClassOf rdf:resource="{OBO}XO_0000001"/></owl:Class>
 <owl:Class rdf:about="{OBO}XO_0000003"><rdfs:label>pyramidal cell</rdfs:label>
  <rdfs:subClassOf rdf:resource="{OBO}XO_0000001"/></owl:Class>
 <owl:Class rdf:about="{OBO}XO_0000004"><rdfs:label>basket cell</rdfs:label>
  <rdfs:subClassOf rdf:resource="{OBO}XO_0000002"/></owl:Class>
 <owl:Class rdf:about="{OBO}XO_0000005"><rdfs:label>chandelier cell</rdfs:label>
  <rdfs:subClassOf rdf:resource="{OBO}XO_0000002"/></owl:Class>
</rdf:RDF>"""


class HashEmbedder(si.Embedder):
    """Character-trigram hashing: deterministic, and close strings get close vectors."""
    name = "hash-test"

    def embed(self, texts, kind="doc"):
        m = np.zeros((len(texts), 256), dtype="float32")
        for i, t in enumerate(texts):
            t = f"  {t.lower()}  "
            for j in range(len(t) - 2):
                m[i, int(hashlib.md5(t[j:j + 3].encode()).hexdigest(), 16) % 256] += 1
        return si._normalize(m)


@pytest.fixture
def cfg(tmp_path):
    (tmp_path / "xo.owl").write_text(OWL)
    (tmp_path / "priority.md").write_text(
        "| Priority | Name | File | CURIE prefix | Namespace | Labels | Notes |\n|---|---|---|---|---|---|---|\n"
        "| 1 | xo | xo.owl | - | - | * | test |\n")
    c = copy.deepcopy(cm.load_config())
    t = c["trusted_ontologies"]
    t.update({"directory": str(tmp_path), "priority_file": str(tmp_path / "priority.md"),
              "lexicon_dir": str(tmp_path / "lex")})
    c["label_routing"] = {"CellType": ["XO"], "Person": []}
    c["curated_mappings"] = {}
    return c


def test_lexicon_keeps_definitions_parents_and_text(cfg):
    tm = cm.TrustedMapper(cfg)
    assert tm.available()
    db = tm.lexicon.db()
    label, definition, parents = db.execute(
        "SELECT label, definition, parents FROM classes WHERE iri = ?", (f"{OBO}XO_0000002",)).fetchone()
    assert label == "interneuron" and "local circuit" in definition
    assert json.loads(parents) == [f"{OBO}XO_0000001"]
    # definitions are not match keys
    assert not tm.candidates("A neuron whose axon stays within a local circuit.", "CellType")


def test_bm25_and_dense_find_what_exact_misses(cfg):
    idx = si.SemanticIndex(cfg, embedder=HashEmbedder())
    assert idx.stale() == ["xo"]
    assert idx.build(progress=lambda m: None) == {"xo": 5}
    assert idx.stale() == []
    # no exact key, but the synonym's words and the label's letters are close
    hits = idx.search("local circuit inhibitory neurons", "CellType")
    assert hits[0]["ontology_id"] == f"{OBO}XO_0000002"
    assert {"bm25", "dense"} <= set(hits[0]["signals"])
    assert hits[0]["parent_labels"] == ["neuron"] and hits[0]["definition"]
    near = idx.search("interneurone", "CellType")
    assert near[0]["ontology_id"] == f"{OBO}XO_0000002" and "dense" in near[0]["signals"]


def test_routes_filter_before_ranking(cfg):
    idx = si.SemanticIndex(cfg, embedder=HashEmbedder())
    idx.build(progress=lambda m: None)
    assert idx.search("interneuron", "Person") == []


def test_without_embedder_exact_and_bm25_still_run(cfg):
    idx = si.SemanticIndex(cfg, embedder=None)
    hits = idx.search("basket cell", "CellType")
    assert hits[0]["ontology_id"] == f"{OBO}XO_0000004"
    assert "dense" not in hits[0]["signals"] and hits[0]["signals"]["exact"] == 1


def _answer(rel, flipped=False):
    probs = {k: (0.9 if k == rel else 0.1 / 5) for k in rj.RELATIONS}
    return {"status": "ok", "answers": {"relation": {"probabilities": probs, "flipped": flipped, "orders": 3,
                                                     "spread": 0.05}}}


def test_judge_maps_the_strongest_relation_and_skips_flips(cfg):
    idx = si.SemanticIndex(cfg, embedder=HashEmbedder())
    idx.build(progress=lambda m: None)
    it = {"entity": "local circuit inhibitory neurons", "label": "CellType",
          "semantic_candidates": idx.search("local circuit inhibitory neurons", "CellType")}
    rels = {f"{OBO}XO_0000002": "exact", f"{OBO}XO_0000001": "broader"}

    def backend(records):
        out = {}
        for r in records:
            i, j = r["id"][1:].split("c")
            iri = it["semantic_candidates"][int(j)]["ontology_id"]
            out[r["id"]] = _answer(rels.get(iri, "none"))
        return out
    counts = rj.judge_items([it], backend, top=5, surface_key="entity")
    assert counts["exactMatch"] == 1
    assert it["ontology_id"] == f"{OBO}XO_0000002" and it["match_tier"] == "exactMatch"
    assert it["alignment_method"] == "semantic_judged" and it["concept_mapping_provenance"] == "tool"

    it2 = {"entity": "x", "semantic_candidates": [dict(it["semantic_candidates"][0])]}
    rj.judge_items([it2], lambda recs: {r["id"]: _answer("exact", flipped=True) for r in recs}, surface_key="entity")
    assert it2.get("concept_mapping_provenance") != "tool"


def test_calibration_scores_an_oracle_and_a_yes_sayer(cfg):
    tm = cm.TrustedMapper(cfg)
    tm.available()
    cases = rj.calibration_cases(tm.lexicon, ["xo"], n=10, seed=1)
    truths = {c["truth"] for c in cases}
    assert truths == {"exact", "broader", "narrower", "sibling"}  # interneuron: parent, children, sibling
    want = {"exact": "exact", "broader": "broader", "narrower": "narrower", "sibling": "none"}
    oracle = lambda recs: {r["id"]: _answer(want[cases[int(r["id"][1:])]["truth"]]) for r in recs}  # noqa: E731
    rep = rj.calibrate(cases, oracle)
    assert rep["balanced_accuracy"] == 1.0 and rep["catch_rate"] == 1.0 and rep["false_rejection_rate"] == 0.0
    yes = rj.calibrate(cases, lambda recs: {r["id"]: _answer("exact") for r in recs})
    assert yes["catch_rate"] == 0.0 and yes["balanced_accuracy"] == 0.25


def test_cascade_attaches_candidates_and_keeps_them_from_remote_apis(cfg, monkeypatch):
    cfg["sources_priority"] = ["trusted", "semantic", "ols"]
    cfg["semantic"]["park_for_judge"] = True
    monkeypatch.setattr(si, "make_embedder", lambda c: HashEmbedder())
    si.SemanticIndex(cfg).build(progress=lambda m: None)  # bm25 + dense agree -> parked
    mapper = cm.ConceptMapper(cfg)
    called = []
    monkeypatch.setattr(mapper, "_remote_client", lambda name: called.append(name) or None)
    items = [{"entity": "interneuron", "label": "CellType"},
             {"entity": "local circuit inhibitory neuron cells", "label": "CellType"}]
    mapper.map_items(items, "entity")
    assert items[0]["ontology_id"] == f"{OBO}XO_0000002"  # exact key: mapped by the trusted step
    assert items[1]["semantic_candidates"][0]["ontology_id"] == f"{OBO}XO_0000002"
    assert items[1]["concept_mapping_provenance"] == "unmapped"
    assert called == []  # the item with local candidates never reached a remote API


def test_default_does_not_park_and_usable_sources_accepts_semantic(cfg, monkeypatch):
    cfg["sources_priority"] = ["trusted", "semantic", "ols"]
    mapper = cm.ConceptMapper(cfg)
    monkeypatch.setattr(mapper, "_remote_client", lambda name: None)
    assert mapper.usable_sources() == ["trusted", "semantic"]  # no crash on the new source
    called = []
    monkeypatch.setattr(mapper, "_remote_client", lambda name: called.append(name) or None)
    items = [{"entity": "local circuit inhibitory neuron cells", "label": "CellType"}]
    mapper.map_items(items, "entity")
    assert items[0]["semantic_candidates"] and called == ["ols"]  # candidates kept, cascade continued
    assert items[0]["alignment_method"] == "no_match"


def test_one_shared_word_does_not_park(cfg, monkeypatch):
    cfg["sources_priority"] = ["trusted", "semantic", "ols"]
    cfg["semantic"]["park_for_judge"] = True
    mapper = cm.ConceptMapper(cfg)
    called = []
    monkeypatch.setattr(mapper, "_remote_client", lambda name: called.append(name) or None)
    items = [{"entity": "zebra cell pattern", "label": "CellType"}]  # bm25 only ("cell")
    mapper.map_items(items, "entity")
    assert called == ["ols"] and items[0]["alignment_method"] != "awaiting_relation_judge"


def test_guard_exclusions_and_routes_apply_to_every_signal(cfg):
    idx = si.SemanticIndex(cfg, embedder=HashEmbedder())
    idx.build(progress=lambda m: None)
    assert idx.search("PV", None) == []  # bare short token without a label route
    cfg2 = copy.deepcopy(cfg)
    cfg2["trusted_ontologies"]["exclude_iri_patterns"] = ["XO_0000002$"]
    idx2 = si.SemanticIndex(cfg2, embedder=HashEmbedder())
    assert all(c["ontology_id"] != f"{OBO}XO_0000002" for c in idx2.search("interneuron cells", "CellType"))
    cfg3 = copy.deepcopy(cfg)
    cfg3["label_routing"]["Gene"] = ["HGNC"]
    idx3 = si.SemanticIndex(cfg3, embedder=HashEmbedder())
    assert idx3.bm25("interneuron", "Gene", 5) == []


def test_calibration_cases_do_not_answer_themselves(cfg):
    tm = cm.TrustedMapper(cfg)
    tm.available()
    for c in rj.calibration_cases(tm.lexicon, ["xo"], n=10, seed=1):
        shown = rj.state(c["term"], None, c["candidate"]).split("\n", 1)[1]
        assert c["term"] not in shown.lower(), c["truth"]
