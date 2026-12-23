"""AIT node lookup and gene links (scripts/ait_nodes.py), on small synthetic files.

The real taxonomy and annotation files have no public copy, so nothing here needs them.
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "skills" / "structsense"))
sys.path.insert(0, str(REPO_ROOT / "tests"))

from scripts import ait_nodes, ait_taxonomy, ontology_cache  # noqa: E402
from scripts import ait_tables as tables  # noqa: E402

try:
    import rdflib  # noqa: F401
    HAVE_RDFLIB = True
except ImportError:
    HAVE_RDFLIB = False
try:
    import pyshacl  # noqa: F401
    HAVE_SHACL = HAVE_RDFLIB
except ImportError:
    HAVE_SHACL = False

GENE = {s: "urn:bkbit:" + c * 64 for s, c in (("DRD1", "a"), ("TAC1", "b"), ("DUP1", "c"), ("DUP2", "d"))}
PREFIXES = """
@prefix bican: <https://identifiers.org/brain-bican/vocab/> .
@prefix biolink: <https://w3id.org/biolink/vocab/> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix skos: <http://www.w3.org/2004/02/skos/core#> .
"""
TAXONOMY = PREFIXES + f"""
<urn:t> a bican:CellTypeTaxonomy ; bican:title "Human BG" ; bican:gene_annotation_version "ENSEMBL-9606-109" .
<urn:s1> a bican:CellTypeSet ; rdfs:label "Subclass" ; bican:order 2 .
<urn:s2> a bican:CellTypeSet ; rdfs:label "Group" ; bican:order 3 .
<urn:s3> a bican:CellTypeSet ; rdfs:label "cluster_id" ; bican:order 4 .
<urn:ab1> a bican:Abbreviation ; bican:term "PVALB" ; bican:meaning "parvalbumin" ; bican:entity_type "gene" .
<urn:ab2> a bican:Abbreviation ; bican:term "STR" ; bican:meaning "striatum" ; bican:entity_type "anatomical" .
<urn:n1> a bican:CellTypeTaxon ; rdfs:label "STR PVALB" ; bican:accession_id "CS1_SUBC_1" ;
  bican:part_of_set <urn:s1> ; bican:has_abbreviation <urn:ab1>, <urn:ab2> .
<urn:n2> a bican:CellTypeTaxon ; rdfs:label "STR D1 MSN" ; bican:accession_id "CS1_GROUP_1" ;
  bican:part_of_set <urn:s2> ; bican:has_parent <urn:n1> ; bican:curated_markers <{GENE['DRD1']}>, <urn:bkbit:gone> ;
  skos:broadMatch <http://purl.obolibrary.org/obo/CL_4023026> .
<urn:n3> a bican:CellTypeTaxon ; rdfs:label "Human-1" ; bican:part_of_set <urn:s3> ; bican:has_parent <urn:n2> .
"""
ANNOTATION = PREFIXES + f"""
<{GENE['DRD1']}> a bican:GeneAnnotation ; biolink:symbol "DRD1" ; biolink:synonym "DADR" .
<{GENE['TAC1']}> a bican:GeneAnnotation ; biolink:symbol "TAC1" .
<{GENE['DUP1']}> a bican:GeneAnnotation ; biolink:symbol "DUP" .
<{GENE['DUP2']}> a bican:GeneAnnotation ; biolink:symbol "DUP" .
"""
ANNOTATION_FILE = "annotation-ENSEMBL-9606-109.ttl"


def clear_caches():
    for f in (ait_nodes._parse, ait_nodes._gene_symbols, ait_nodes._build, ait_nodes.gene_lookup,
              ait_nodes._lookup_for_file):
        f.cache_clear()


class Files(unittest.TestCase):
    """An empty trusted directory and an empty ontology cache."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.trusted, self.cache, self.src = (Path(tmp.name) / d for d in ("trusted", "cache", "src"))
        for d in (self.trusted, self.cache, self.src):
            d.mkdir()
        for p in (mock.patch.object(ait_nodes, "trusted_dir", lambda: self.trusted),
                  mock.patch.dict(os.environ, {ontology_cache.ENV_CACHE: str(self.cache)})):
            p.start()
            self.addCleanup(p.stop)
        clear_caches()
        self.addCleanup(clear_caches)

    def install(self):
        (self.trusted / "Human_BG.ttl").write_text(TAXONOMY, encoding="utf-8")
        (self.trusted / ANNOTATION_FILE).write_text(ANNOTATION, encoding="utf-8")


class Catalog(Files):
    def test_every_file_it_names_is_in_the_cache_manifest(self):
        catalog, manifest = ait_taxonomy.load_catalog(), ontology_cache.load_manifest()
        names = [catalog["trusted_model"]] + [e["file"] for e in catalog["gene_annotations"].values()]
        for t in catalog["taxonomies"]:
            for species, name in (t.get("trusted_files") or {}).items():
                self.assertIn(species, t["species"])
                names.append(name)
        self.assertEqual([n for n in names if n not in manifest], [])

    def test_an_ait_number_implies_its_species(self):
        self.assertEqual(ait_nodes.resolve("AIT11.9")[1:], ("macaque", "Macaque_BG.ttl"))
        self.assertEqual(ait_nodes.resolve("AIT19.5", "macaque")[1:], ("human", "Human_BG.ttl"))
        for unusable in ("CCN20250428", "AIT15.3", "AIT999"):  # needs --species; no file; unknown
            with self.assertRaises(LookupError):
                ait_nodes.resolve(unusable)

    def test_a_missing_file_says_how_to_load_it(self):
        with self.assertRaisesRegex(LookupError, "import-local"):
            ait_nodes.load("AIT19.5")

    def test_a_file_loaded_into_the_cache_is_found_and_the_trusted_directory_wins(self):
        (self.src / ANNOTATION_FILE).write_text(ANNOTATION, encoding="utf-8")
        self.assertEqual(ontology_cache.import_local(self.src, [ANNOTATION_FILE])["imported"], [ANNOTATION_FILE])
        self.assertEqual(ait_nodes.find_file(ANNOTATION_FILE), self.cache / ANNOTATION_FILE)
        self.install()
        self.assertEqual(ait_nodes.find_file(ANNOTATION_FILE), self.trusted / ANNOTATION_FILE)


@unittest.skipUnless(HAVE_RDFLIB, "rdflib not installed")
class Nodes(Files):
    def setUp(self):
        super().setUp()
        self.install()

    def test_nodes_levels_and_markers(self):
        t = ait_nodes.load("AIT19.5")
        self.assertEqual([lv for lv, _, _ in t.levels], ["Subclass", "Group", "cluster_id"])
        n = t.node("CS1_GROUP_1")
        self.assertEqual((n.label, n.level, n.ancestors, n.n_children, n.cl_terms),
                         ("STR D1 MSN", "Group", ["CS1_SUBC_1"], 1, ["CL:4023026"]))
        self.assertEqual(t.markers("CS1_GROUP_1"), ["DRD1", "PVALB"])
        self.assertEqual(t.markers("CS1_GROUP_1", own_only=True), ["DRD1"])
        self.assertEqual(t.unresolved_markers(), ["urn:bkbit:gone"])
        self.assertIsNotNone(t.node("Human-1"))  # no accession id: keyed by label

    def test_search(self):
        top = ait_nodes.search(ait_nodes.load("AIT19.5"), "D1 MSN", ["Drd1"], ["striatum"])[0]
        self.assertEqual(top["node_id"], "CS1_GROUP_1")
        self.assertEqual(top["basis"], ["label_tokens:d1,msn", "marker_genes:drd1", "brain_region:striatum"])

    def test_markers_command_keeps_stdout_valid_json(self):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(ait_nodes.main(["markers", "AIT19.5", "CS1_GROUP_1"]), 0)
        self.assertEqual(json.loads(out.getvalue()), {"CS1_GROUP_1": ["DRD1", "PVALB"]})
        self.assertIn("urn:bkbit:gone", err.getvalue())

    def test_check_node(self):
        row = {"ait_id": "AIT19.5", "ait_node_id": "CS1_GROUP_1", "ait_cell_type_label": "STR D1 MSN",
               "ait_hierarchy_level": "group"}
        check = lambda **kw: [i.level for i in tables.check_node("mappings.csv", 1, {**row, **kw}, None, None)]
        self.assertEqual(check(), [])
        self.assertEqual(check(ait_node_id="NOPE"), ["error"])
        self.assertEqual(check(ait_cell_type_label="STR D2 MSN"), ["error"])
        self.assertEqual(check(ait_hierarchy_level="Class"), ["warning"])
        self.assertEqual(check(ait_id="AIT11.9"), ["warning"])  # file not loaded: not checked

    def test_validate_checks_the_node(self):
        from test_structsense_ait import fixture_tables, run_pipeline, write_fixture
        self.assertTrue(fixture_tables()["mappings.csv"])
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            write_fixture(out)
            rows = tables.load_dir(out)["mappings.csv"]
            rows[0].update(ait_id="AIT19.5", ait_node_id="NOPE")
            tables.write_table(out / "mappings.csv", "mappings.csv", rows)
            run_pipeline(out)
            errors = [i.message for i in tables.validate(out) if i.level == "error"]
            self.assertIn("'NOPE' is not a node of Human_BG.ttl", errors)


@unittest.skipUnless(HAVE_RDFLIB, "rdflib not installed")
class Genes(Files):
    ROW = {"entity_type": "gene", "label_normalized": "DRD1", "species": "human", "ncbi_taxon_id": ""}

    def match(self, default=("", ""), **kw):
        return ait_nodes.resolve_gene_row({**self.ROW, **kw}, default)

    def test_tiers_and_species(self):
        self.install()
        for kw, tier in (({}, "symbol"), ({"species": "Homo sapiens"}, "symbol"),
                         ({"species": "", "ncbi_taxon_id": "9606"}, "symbol"),
                         ({"label_normalized": "Drd1"}, "symbol_case"), ({"label_normalized": "DADR"}, "synonym")):
            m = self.match(**kw)
            self.assertEqual((m.iri, m.tier), (GENE["DRD1"], tier), kw)
        self.assertEqual(self.match(("human", "9606"), species="").iri, GENE["DRD1"])  # the paper's species
        fields = ait_nodes.gene_concept_fields(self.match(label_normalized="DADR"))
        self.assertEqual((fields["match_tier"], fields["ontology_label"]), ("closeMatch", "DRD1"))

    def test_unresolved_genes_say_why(self):
        self.install()
        self.assertIn("ambiguous", self.match(label_normalized="DUP").reason)
        self.assertIn("no gene with this symbol", self.match(label_normalized="NOPE1").reason)
        self.assertIn("no trusted gene annotation", self.match(species="rat").reason)
        self.assertIn("import-local", self.match(species="mouse").reason)  # listed, not loaded


class Mapper:
    """ConceptMapper interface; knows one gene."""
    sources = ["trusted"]

    def __init__(self):
        self.calls = []

    def map_items(self, items, key, only_unmapped=False):
        for it in items:
            self.calls.append(it[key])
            hit = it[key] in ("FAKE1", "DRD1")
            it.update({"ontology_id": "https://www.ncbi.nlm.nih.gov/gene/1", "ontology_label": it[key],
                       "ontology": "NCBIGene", "mapping_source": "trusted:stub", "match_tier": "exactMatch",
                       "concept_mapping_provenance": "tool"} if hit else
                      {"concept_mapping_provenance": "unmapped", "mapping_sources_tried": self.sources})


def gene_row(n, symbol):
    return {"paper_id": "P1", "mention_id": f"P1:M00{n}", "entity_type": "gene", "label_verbatim": symbol,
            "label_normalized": symbol, "species": "human", "extraction_flag": "ok"}


class ReviewLoop(Files):
    def map(self, *symbols):
        from scripts import review_loop as rl
        data = {"entities.csv": [gene_row(n, s) for n, s in enumerate(symbols, 1)], "mappings.csv": []}
        mapper = Mapper()
        rl.map_ait(data, rl.Tools(mapper=mapper))
        return rl, data, mapper, {r["query"]: r for r in data[rl.CONCEPT_TABLE]}

    @unittest.skipUnless(HAVE_RDFLIB, "rdflib not installed")
    def test_annotation_first_then_the_cascade(self):
        self.install()
        rl, data, mapper, rows = self.map("DRD1", "FAKE1", "NOPE1")
        self.assertEqual(rows["DRD1"]["ontology_id"], GENE["DRD1"])
        self.assertEqual(mapper.calls, ["FAKE1", "NOPE1"])  # a linked gene never reaches the cascade
        self.assertEqual(rows["FAKE1"]["ontology"], "NCBIGene")
        self.assertIn("does not join", rows["FAKE1"]["notes"])
        self.assertEqual(rows["NOPE1"]["concept_mapping_provenance"], "unmapped")

        log = rl.apply_ops("ait", data, [{"id": "P1:M001:C", "action": "remap", "value": "TAC1",
                                          "reason": "wrong gene"}], actor="human", tools=rl.Tools(mapper=mapper))
        self.assertTrue(log[0]["applied"], log)
        self.assertEqual(rows["DRD1"]["ontology_id"], GENE["TAC1"])

    def test_without_the_annotation_file_every_gene_uses_the_cascade(self):
        _, _, mapper, rows = self.map("DRD1")
        self.assertEqual(mapper.calls, ["DRD1"])
        self.assertEqual(rows["DRD1"]["ontology"], "NCBIGene")
        self.assertIn("no GeneAnnotation link", rows["DRD1"]["notes"])


@unittest.skipUnless(HAVE_SHACL, "rdflib and pyshacl are needed for the Turtle export")
class Export(Files):
    def test_a_gene_link_reaches_valid_turtle_uncut(self):
        sys.path.insert(0, str(REPO_ROOT / "skills" / "structsense" / "scripts"))
        import rdflib
        from scripts import ait_export
        from test_structsense_ait import JUNK_TEXT, junk_fixture, run_junk_pipeline
        from validate_ttl import validate_file
        self.install()
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp)
            junk_fixture(out)
            run_junk_pipeline(out)
            ent = next(e for e in tables.load_dir(out)["entities.csv"] if e["extraction_flag"] == "ok")
            f = ait_nodes.gene_concept_fields(ait_nodes.resolve_gene_row(Genes.ROW))
            concept = {ent["mention_id"]: {**f, "mention_id": ent["mention_id"]}}
            with mock.patch.object(ait_export, "load_concepts", lambda _: concept):
                ttl, _ = ait_export.export(out, JUNK_TEXT, text_path=out / "paper.txt")
            path = out / "P1.ttl"
            path.write_text(ttl, encoding="utf-8")
            gate = validate_file(path)
            self.assertTrue(gate["ok"], gate["violations"])
            g = rdflib.Graph().parse(path)
            self.assertTrue(list(g.subjects(rdflib.SKOS.exactMatch, rdflib.URIRef(GENE["DRD1"]))))
            labels = {str(o) for o in g.objects(None, rdflib.RDFS.label)}
            self.assertFalse([x for x in labels if x.startswith("BKBIT") and x.endswith("…")], labels)


@unittest.skipUnless(HAVE_RDFLIB, "rdflib not installed")
class IdentityKey(unittest.TestCase):
    def test_an_explicit_key_is_not_rejoined(self):
        sys.path.insert(0, str(REPO_ROOT / "skills" / "structsense" / "scripts"))
        import json_to_ttl as j2t
        grp = {"items": [{"entity": "STR D2MSN"}], "surf_key": "entity", "surface": "STR D2MSN"}
        self.assertEqual(j2t.rejoin_wrapped("str_d2_msn", grp), "str_d2msn")  # why the guard exists
        text = "STR D2MSN neurons were found."
        item = {"entity": "STR D2MSN", "label": "CellType", "sentence": text, "start": 0, "end": 9,
                "identity_key": "str_d2_msn"}
        ttl, _ = j2t.result_to_ttl({"entities": [item], "source_metadata": {"title": "t", "doi": "10.1/x"}},
                                   source_text=text)
        self.assertIn('"str_d2_msn"', ttl)


if __name__ == "__main__":
    unittest.main()
