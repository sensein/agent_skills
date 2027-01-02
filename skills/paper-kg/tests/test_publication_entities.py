"""Publication entities (front matter), open-access routes and supplement images.

Synthetic inputs only: no network, no server.
Run: python -m unittest tests.test_publication_entities   (from the skill directory)
"""
from __future__ import annotations

import hashlib
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import acquire_source as A  # noqa: E402
import extract_components as C  # noqa: E402
import local_llm as L  # noqa: E402
import parse_jats as J  # noqa: E402
from pkglib import org_tokens, read_json, write_json  # noqa: E402

JATS = """<?xml version="1.0"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink" article-type="research-article">
<front><article-meta>
 <article-categories><subj-group subj-group-type="heading"><subject>Research Article</subject></subj-group>
  <subj-group><subject>Phonetics</subject></subj-group></article-categories>
 <title-group><article-title>A synthetic study</article-title></title-group>
 <contrib-group>
  <contrib contrib-type="author" corresp="yes" equal-contrib="yes">
   <contrib-id contrib-id-type="orcid">http://orcid.org/0000-0002-1825-0097</contrib-id>
   <name><surname>Rivera</surname><given-names>Ana</given-names></name>
   <role vocab-term-identifier="https://credit.niso.org/contributor-roles/formal-analysis/">Formal analysis</role>
   <xref ref-type="aff" rid="aff1"/><email>ana@example.org</email></contrib>
  <contrib contrib-type="author"><name><surname>Okafor</surname><given-names>Ben</given-names></name>
   <xref ref-type="aff" rid="aff2"/></contrib>
 </contrib-group>
 <contrib-group><contrib contrib-type="editor"><name><surname>Lind</surname><given-names>Cai</given-names></name></contrib></contrib-group>
 <aff id="aff1"><label>1</label>Example Institute of Sound, Springfield, <country>Freedonia</country></aff>
 <aff id="aff2"><label>2</label>Second Lab, Shelbyville, <country>Freedonia</country></aff>
 <history><date date-type="received"><day>7</day><month>5</month><year>2025</year></date>
  <date date-type="accepted"><day>10</day><month>5</month><year>2026</year></date></history>
 <permissions><copyright-statement>© 2026 Rivera et al</copyright-statement><copyright-holder>Rivera et al</copyright-holder></permissions>
 <funding-group>
  <award-group id="award001"><funding-source>
   <institution-wrap><institution-id institution-id-type="funder-id">http://dx.doi.org/10.13039/100000001</institution-id>
   <institution>Example Science Foundation</institution></institution-wrap></funding-source>
   <award-id>ESF-123</award-id><principal-award-recipient><name><surname>Rivera</surname><given-names>Ana</given-names></name></principal-award-recipient></award-group>
  <funding-statement>This work was funded by the Example Science Foundation (ESF-123).</funding-statement>
 </funding-group>
</article-meta></front>
<body><sec><title>Methods</title><p>We recorded 40 speakers.</p>
 <supplementary-material id="s1"><label>S1 Fig</label><media xlink:href="journal.pxyz.0001.s001.tif"/></supplementary-material>
</sec></body>
</article>"""


class FrontMatterTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        p = Path(cls.tmp.name) / "a.xml"
        p.write_text(JATS)
        cls.out = J.parse(p)
        cls.front = cls.out["front"]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_people_roles_orcid_and_no_email(self):
        ppl = self.front["people"]
        self.assertEqual([p["name"] for p in ppl], ["Ana Rivera", "Ben Okafor", "Cai Lind"])
        ana = ppl[0]
        self.assertEqual(ana["orcid"], "https://orcid.org/0000-0002-1825-0097")
        self.assertEqual(ana["credit"], ["formal_analysis"])
        self.assertTrue(ana["corresponding"] and ana["equal_contribution"])
        self.assertEqual(ppl[2]["type"], "editor")
        self.assertNotIn("example.org", repr(self.front))

    def test_affiliations_awards_dates(self):
        self.assertEqual([a["country"] for a in self.front["affiliations"]], ["Freedonia", "Freedonia"])
        self.assertNotIn("1Example", self.front["affiliations"][0]["text"])
        aw = self.front["awards"][0]
        self.assertEqual(aw["award_ids"], ["ESF-123"])
        self.assertEqual(aw["funders"][0]["funder_id"], "https://doi.org/10.13039/100000001")
        self.assertEqual(self.front["dates"]["received"], "2025-05-07")
        self.assertIn("Example Science Foundation (ESF-123)", self.front["funding_statement"])

    def test_front_matter_blocks_are_quotable(self):
        fm = [b for b in self.out["blocks"] if b.get("section_role") == "front_matter"]
        self.assertTrue(any("Example Institute of Sound" in b["text"] for b in fm))

    def test_entities_from_front_matter(self):
        frag = {"people": [], "organizations": [], "grants": [], "keywords": []}
        ev = lambda quote, **kw: {"quote": quote, **{k: v for k, v in kw.items() if v}}  # noqa: E731
        ids = C.publication_entities(frag, self.front, [], ev, "dv:jats")
        self.assertEqual(len(frag["people"]), 3)
        funders = [o for o in frag["organizations"] if "funder" in o["organization_roles"]]
        self.assertEqual(funders[0]["funder_id"], "https://doi.org/10.13039/100000001")
        self.assertEqual(frag["grants"][0]["award_id"], "ESF-123")
        for rec in frag["people"] + frag["organizations"] + frag["grants"]:
            self.assertEqual(rec["extraction_method"], "document_metadata")
            self.assertTrue(rec["evidence"] and rec["evidence"][0].get("quote"))
        self.assertTrue(ids)

    def test_org_tokens_ignore_accents_and_function_words(self):
        self.assertEqual(org_tokens("Agence Nationale de la Recherche"), org_tokens("Agence nationale pour la Recherche") - set() | org_tokens("Agence Nationale Recherche"))
        self.assertEqual(org_tokens("École Normale"), org_tokens("ecole normale"))


COLLAB = """<?xml version="1.0"?>
<article><front><article-meta>
 <contrib-group>
  <contrib contrib-type="author"><name><surname>Ng</surname><given-names>Ida</given-names></name></contrib>
  <contrib contrib-type="author"><collab>Big Consortium
   <contrib-group><contrib contrib-type="author"><name><surname>Yu</surname><given-names>Bo</given-names></name></contrib></contrib-group>
  </collab></contrib>
 </contrib-group>
 <aff id="a1">Example Lab, Springfield. <email>lab@example.org</email></aff>
 <pub-date pub-type="epub"><month>3</month><year>2024</year></pub-date>
</article-meta></front><body><p>x</p></body></article>"""


class ReviewRegressionTests(unittest.TestCase):
    def test_consortium_members_once_and_emails_dropped(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "c.xml"
            p.write_text(COLLAB)
            out = J.parse(p)
        names = [x["name"] for x in out["front"]["people"]]
        self.assertEqual(sorted(names), ["Big Consortium", "Bo Yu", "Ida Ng"])
        self.assertNotIn("example.org", repr(out))

    def test_partial_dates(self):
        from lxml import etree

        self.assertEqual(J._date(etree.fromstring("<d><month>3</month><year>2024</year></d>")), "2024-03")
        self.assertEqual(J._date(etree.fromstring("<d><year>2024</year></d>")), "2024")

    def test_non_latin_names_have_tokens_and_do_not_merge(self):
        a, b = org_tokens("国家自然科学基金委员会"), org_tokens("中国科学院")
        self.assertTrue(a and b)
        self.assertNotEqual(a, b)
        frag = {"people": [], "organizations": [], "grants": [], "keywords": []}
        front = {"people": [], "affiliations": [], "awards": [
            {"id": "g1", "award_ids": ["1"], "funders": [{"name": "国家自然科学基金委员会"}], "recipients": []},
            {"id": "g2", "award_ids": ["2"], "funders": [{"name": "中国科学院"}], "recipients": []}]}
        ev = lambda quote, **kw: {"quote": quote}  # noqa: E731
        C.publication_entities(frag, front, [], ev, "dv:jats")
        self.assertEqual(len([o for o in frag["organizations"] if "funder" in o["organization_roles"]]), 2)

    def test_graphics_follow_jats_hrefs(self):
        self.assertTrue(A.is_graphic("gr1.jpg", {"gr1"}))
        self.assertTrue(A.is_graphic("fphys-12-1-g001.jpg", {"fphys-12-1-g001.jpg"}))
        self.assertFalse(A.is_graphic("mmc1.pdf", {"gr1"}))
        self.assertTrue(A.is_graphic("pone.1.g001.jpg", set()))


class RouteTests(unittest.TestCase):
    def test_plos_file_url(self):
        u = A.plos_file_url("10.1371/journal.pone.0350118", "pone.0350118.s002.docx")
        self.assertEqual(u, "https://journals.plos.org/plosone/article/file?id=10.1371/journal.pone.0350118.s002"
                            "&type=supplementary")
        self.assertIsNone(A.plos_file_url("10.1000/xyz", "a.s001.pdf"))
        self.assertIsNone(A.plos_file_url("10.1371/journal.pone.1", "figure.png"))

    def test_routes_are_named(self):
        self.assertEqual(A.route_of(f"{A.PMC_CLOUD}/PMC1.1/x.tif"), "pmc_cloud")
        self.assertEqual(A.route_of("https://pmc.ncbi.nlm.nih.gov/articles/instance/1/bin/x.tif"), "pmc_bin")
        self.assertEqual(A.route_of("https://journals.plos.org/plosone/article/file?id=x"), "publisher_file")

    def test_graphic_pattern(self):
        self.assertTrue(A.GRAPHIC.search("pone.0350118.g001.jpg"))
        self.assertTrue(A.GRAPHIC.search("pone.0350118.t002.jpg"))
        self.assertFalse(A.GRAPHIC.search("pone.0350118.s001.tif"))

    def test_package_listing_and_md5(self):
        class R:
            def __init__(self, text=None, js=None):
                self.text, self._js = text, js

            def json(self):
                return self._js

        idx = {"license_code": "CC BY", "pdf_url": "s3://pmc-oa-opendata/PMC9.2/PMC9.2.pdf?md5=aa",
               "media_urls": ["s3://pmc-oa-opendata/PMC9.2/x.g001.jpg?md5=bb"]}

        class S:
            def get(self, url, timeout=30):
                if "list-type" in url:
                    return R(text="<Prefix>PMC9.1/</Prefix><Prefix>PMC9.2/</Prefix>")
                assert url.endswith("PMC9.2/PMC9.2.json"), url
                return R(js=idx)

        class F:
            s = S()

        pkg = A.pmc_cloud_package(F(), "pmc9")
        self.assertEqual(pkg["x.g001.jpg"], {"url": f"{A.PMC_CLOUD}/PMC9.2/x.g001.jpg", "md5": "bb",
                                             "package": "PMC9.2", "license": "CC BY"})
        self.assertIn("PMC9.2.pdf", pkg)

        class Res:
            ok, path, failure, detail = True, None, None, None

        class G:
            def get(self, url, dest=None, expected=None):
                dest.write_bytes(b"data")
                r = Res()
                r.path = str(dest)
                return r

        with tempfile.TemporaryDirectory() as t:
            good = A.get_checked(G(), "u", Path(t) / "a", None, hashlib.md5(b"data").hexdigest())
            self.assertTrue(good.ok)
            bad = A.get_checked(G(), "u", Path(t) / "b", None, "0" * 32)
            self.assertFalse(bad.ok)
            self.assertIn("md5 mismatch", bad.detail)
            self.assertFalse((Path(t) / "b").exists())

    def test_package_graphic_matches_href_without_extension(self):
        gs = [{"file": "x.g001.jpg", "ok": True, "path": "source/graphics/x.g001.jpg"}]
        self.assertEqual(C.package_graphic(gs, "x.g001")["path"], "source/graphics/x.g001.jpg")
        self.assertIsNone(C.package_graphic(gs, "x.g002"))
        self.assertIsNone(C.package_graphic(gs, None))


class DedupAndImageTests(unittest.TestCase):
    def test_pass_a_organizations_merge_into_front_matter(self):
        with tempfile.TemporaryDirectory() as t:
            w = Path(t)
            write_json(w / "extractions" / "02_components.json", {
                "organizations": [{"id": "org:1", "name": "Agence Nationale de la Recherche",
                                   "funder_id": "https://doi.org/10.13039/501100001665"}],
                "grants": [{"id": "grant:a/1", "award_id": "ANR-1"}]})
            frag = w / "extractions" / "10_design.json"
            write_json(frag, {"organizations": [{"id": "org:a1", "name": "Agence nationale pour la recherche"},
                                                {"id": "org:a2", "name": "A local ethics board"}],
                              "grants": [{"id": "grant:a1", "award_id": "ANR-1"}],
                              "statements": [{"id": "stmt:x", "mentions_organizations": ["org:a1", "org:a2"],
                                              "mentions_grants": ["grant:a1"]}]})
            L.dedup_publication_entities(frag, w)
            d = read_json(frag)
            self.assertEqual([o["id"] for o in d["organizations"]], ["org:a2"])
            self.assertEqual(d["grants"], [])
            self.assertEqual(d["statements"][0]["mentions_organizations"], ["org:1", "org:a2"])
            self.assertEqual(d["statements"][0]["mentions_grants"], ["grant:a/1"])

    def test_tiff_supplement_becomes_png_pages(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("Pillow not installed")
        import parse_supplements as P

        with tempfile.TemporaryDirectory() as t:
            w = Path(t)
            src = w / "source" / "supplements" / "s1.tif"
            src.parent.mkdir(parents=True)
            frames = [Image.new("RGB", (20, 10), c) for c in ("red", "blue")]
            frames[0].save(src, save_all=True, append_images=frames[1:])
            first, pages = P.image_for_reading(w, "supp:1", src)
            self.assertEqual(first.suffix, ".png")
            self.assertEqual([p["page"] for p in pages], [1, 2])
            self.assertTrue(all((w / p["path"]).exists() for p in pages))


FLOATS_IN_P = """<?xml version="1.0"?>
<article xmlns:xlink="http://www.w3.org/1999/xlink" article-type="research-article">
<front><article-meta><title-group><article-title>Floats inside paragraphs</article-title></title-group></article-meta></front>
<body>
 <sec><title>Results</title>
  <p>Accuracy is in Table 1 and the design in Fig. 1.<table-wrap id="Tab1"><label>Table 1</label>
   <caption><p>Performance</p></caption>
   <table><thead><tr><th>Metric</th><th>Model</th></tr></thead>
    <tbody><tr><td>Sensitivity</td><td>0.86</td></tr></tbody></table></table-wrap>
   <fig id="Fig1"><label>Fig. 1</label><caption><p>Study design</p></caption><graphic xlink:href="fig1.jpg"/></fig></p>
  <sec><title>Subsets</title>
   <p>See Table 2.<table-wrap id="Tab2"><label>Table 2</label><caption><p>Subsets</p></caption>
    <table><tbody><tr><td>Upper</td><td>27</td></tr></tbody></table></table-wrap></p></sec>
 </sec>
 <p>A paragraph of the body itself.<table-wrap id="Tab3"><label>Table 3</label><caption><p>Body</p></caption>
  <table><tbody><tr><td>n</td><td>331</td></tr></tbody></table></table-wrap></p>
</body></article>"""


class FloatsInsideParagraphTests(unittest.TestCase):
    """Springer Nature and BMC articles at PMC put each table and figure inside the <p> that first cites it."""

    def test_tables_and_figures_inside_a_paragraph_are_kept(self):
        with tempfile.TemporaryDirectory() as t:
            p = Path(t) / "a.xml"
            p.write_text(FLOATS_IN_P, encoding="utf-8")
            out = J.parse(p)
        self.assertEqual([x["label"] for x in out["tables"]], ["Table 1", "Table 2", "Table 3"])
        self.assertEqual([x["label"] for x in out["figures"]], ["Fig. 1"])
        self.assertEqual(out["tables"][1]["section_path"], "Results > Subsets")
        cells = [b["text"] for b in out["blocks"] if b["kind"] == "table_cell"]
        self.assertIn("0.86", cells)
        self.assertIn("331", cells)
        # the paragraph keeps its own text only, once
        paragraphs = [b["text"] for b in out["blocks"] if b["kind"] == "paragraph"]
        self.assertEqual(sum("Accuracy is in Table 1" in x for x in paragraphs), 1)
        self.assertFalse(any("Sensitivity" in x for x in paragraphs))


if __name__ == "__main__":
    unittest.main()
