"""The optional GROBID reference layer (refs_pdf.py): TEI parsing, skipping without GROBID, never sending a private
paper to a remote service, and the check of GROBID's count against the numbering printed in the paper."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import refs_pdf  # noqa: E402
from test_pdf_layer import HELV, write_pdf  # noqa: E402

TEI = """<TEI xmlns="http://www.tei-c.org/ns/1.0"><text><back><div><listBibl>
<biblStruct xml:id="b0"><analytic><title level="a" type="main">A study of rats</title></analytic>
 <monogr><title level="j">J Neurosci</title><imprint><date type="published" when="2020-03-01"/></imprint></monogr>
 <idno type="DOI">10.1523/JN.2020.1</idno><note type="raw_reference">Smith J, Doe A. A study of rats. J Neurosci. 2020.</note></biblStruct>
<biblStruct xml:id="b1"><monogr><title level="m">The Machinery of Life</title><imprint><date when="2009"/></imprint></monogr>
 <note type="raw_reference">Goodsell DS. The Machinery of Life. Springer; 2009.</note></biblStruct>
</listBibl></div></back></text></TEI>"""


def ref_page(numbered: bool) -> str:
    rows = (["1. Smith J, Doe A. A study of rats. J Neurosci. 2020.", "2. Goodsell DS. The Machinery of Life. 2009."]
            if numbered else ["Goodsell DS, 2009. The Machinery of Life. Springer.", "Smith J, Doe A, 2020. A study of rats."])
    ops = "BT /F1 12 Tf 72 700 Td (References) Tj ET "
    for i, r in enumerate(rows):
        ops += f"BT /F1 9 Tf 72 {680 - 14 * i} Td ({r}) Tj ET "
    return ops + "\n"


class GrobidLayerTest(unittest.TestCase):
    def test_parse_tei(self):
        e = refs_pdf.parse_tei(TEI)
        self.assertEqual(len(e), 2)
        self.assertEqual((e[0]["title"], e[0]["year"], e[0]["doi"]), ("A study of rats", 2020, "10.1523/jn.2020.1"))
        self.assertTrue(e[1]["raw_text"].startswith("Goodsell DS"))
        self.assertNotIn("doi", e[1])

    def test_grobid_calls_bypass_proxies(self):
        """An http_proxy in the environment must not carry a local GROBID request, and the paper, elsewhere."""
        import importlib
        import urllib.request
        from unittest import mock
        with mock.patch.dict(os.environ, {"http_proxy": "http://proxy.example.org:3128",
                                          "HTTP_PROXY": "http://proxy.example.org:3128"}):
            mod = importlib.reload(refs_pdf)
            used = [h.proxies for h in mod.OPENER.handlers if isinstance(h, urllib.request.ProxyHandler)]
            self.assertFalse(any(used))  # no handler carries the environment's proxy
            default = [h.proxies for h in urllib.request.build_opener().handlers
                       if isinstance(h, urllib.request.ProxyHandler)]
            self.assertTrue(any(default))  # while a default opener would use it
        importlib.reload(refs_pdf)

    def work(self, d: str, numbered: bool, privacy: str = "public") -> Path:
        w = Path(d) / "W"
        (w / "source").mkdir(parents=True)
        write_pdf(w / "source" / "user_supplied.pdf", [ref_page(numbered)], {"F1": HELV})
        (w / "source" / "metadata.json").write_text("{}")
        (w / "privacy.json").write_text(json.dumps({"privacy": privacy}))
        return w

    def run_s(self, script: str, w: Path, **env) -> subprocess.CompletedProcess:
        e = {k: v for k, v in os.environ.items() if not k.startswith("PAPERKG_GROBID")}
        e.update(env)
        return subprocess.run([sys.executable, str(SCRIPTS / script), str(w)], capture_output=True, text=True, env=e)

    def test_skipped_without_grobid_and_private_paper_not_sent_remote(self):
        with tempfile.TemporaryDirectory() as d:
            w = self.work(d, True)
            self.assertEqual(self.run_s("parse_pdf.py", w).returncode, 0)
            r = self.run_s("refs_pdf.py", w)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("skipped", r.stdout)
            self.assertFalse((w / "parsed" / "pdf_references.json").exists())
            r = self.run_s("refs_pdf.py", w, PAPERKG_GROBID_URL="http://grobid.example.org:8070", PAPERKG_CONFIDENTIAL="1")
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("not a localhost service", r.stdout)
            self.assertFalse((w / "parsed" / "pdf_references.json").exists())

    def components(self, w: Path, entries: list[dict]) -> tuple[list[dict], dict]:
        pdfp = json.loads((w / "parsed" / "pdf_blocks.json").read_text())
        (w / "parsed" / "pdf_references.json").write_text(json.dumps(
            {"source": pdfp["source"], "version": pdfp["version"], "tool": {"name": "grobid"}, "entries": entries}))
        for s in ("segment.py", "extract_components.py"):
            r = self.run_s(s, w)
            self.assertEqual(r.returncode, 0, r.stderr)
        comp = json.loads((w / "extractions" / "02_components.json").read_text())
        return comp["references"], json.loads((w / "parsed" / "references_route.json").read_text())

    def test_grobid_entries_used_and_checked_against_the_printed_numbering(self):
        two = refs_pdf.parse_tei(TEI)
        with tempfile.TemporaryDirectory() as d:
            w = self.work(d, True)  # a complete printed list 1..2
            self.assertEqual(self.run_s("parse_pdf.py", w).returncode, 0)
            refs, route = self.components(w, two)
            self.assertEqual((route["route"], route["agree"], route["printed_numbering"]), ("grobid", True, 2))
            self.assertEqual(refs[0]["title"], "A study of rats")
            self.assertEqual(refs[0]["resolution_source"], "grobid_pdf")
            # GROBID splits one entry in two: the printed list 1..2 is kept and the disagreement recorded
            refs, route = self.components(w, two + [{"raw_text": "J Neurosci. 2020."}])
            self.assertEqual((route["route"], route["agree"], route["grobid_entries"]), ("text_layer", False, 3))
            self.assertEqual(len(refs), 2)
            # a printed "list" GROBID does not share (a numbered legend item after the references) is not the list
            other = [{"raw_text": "Brown K. Muscle sarcomeres. Cell. 2019."}, {"raw_text": "Lee M. Dense bodies. Dev Biol. 2021."},
                     {"raw_text": "Kim H. Formins. JCB. 2018."}]
            refs, route = self.components(w, other)
            self.assertEqual((route["route"], route["same_list"]), ("grobid", False))
            self.assertEqual(len(refs), 3)
            # a printed list cut short (1..2) while GROBID has the whole list: GROBID's entries are mostly not in
            # the printed list, so it is not the same list and GROBID's is used (review of #202)
            full = two + [{"raw_text": f"Author{k} X. Paper number {k}. Journal. 2010."} for k in range(3, 9)]
            refs, route = self.components(w, full)
            self.assertEqual((route["route"], route["same_list"]), ("grobid", False))
            self.assertEqual(len(refs), 8)
        with tempfile.TemporaryDirectory() as d:
            w = self.work(d, False)  # an author-year list: no printed numbering, the text layer finds no entries
            self.assertEqual(self.run_s("parse_pdf.py", w).returncode, 0)
            refs, route = self.components(w, two)
            self.assertEqual((route["route"], route["printed_numbering"], route["text_layer_entries"]), ("grobid", None, 0))
            self.assertEqual([r["id"] for r in refs], ["ref1", "ref2"])


if __name__ == "__main__":
    unittest.main()
