"""PDF sources: the rotated watermark filter, and a PDF dropped in inbox/ becoming the parsed PDF."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
import parse_pdf  # noqa: E402


def pdf_with(path: Path, pages: list[str]) -> Path:
    """A valid uncompressed PDF whose pages carry the given content streams (Helvetica as /F1)."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for ops in pages:
        objs.append(f"<< /Length {len(ops.encode())} >>\nstream\n{ops}endstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << /F1 3 0 R >> >> "
                    f"/Contents {len(objs)} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode()
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offs).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(out)
    return path


def body(n: int = 30) -> str:
    return "".join(f"BT /F1 11 Tf 72 {740 - 16 * i} Td (Line {i} of the body text here.) Tj ET\n" for i in range(n))


WATERMARK = "BT /F1 30 Tf 0 1 -1 0 300 200 Tm (Author Manuscript) Tj ET\n"  # vertical, across the body lines


class RotatedTextTest(unittest.TestCase):
    def test_vertical_watermark_is_dropped(self):
        with tempfile.TemporaryDirectory() as d:
            out = parse_pdf.parse(pdf_with(Path(d) / "a.pdf", [body() + WATERMARK]), "dv:test")
        text = " ".join(b["text"] for b in out["blocks"])
        self.assertGreater(out["removed_rotated_words"], 0)
        self.assertIn("Manuscript", out["removed_rotated"][0]["text"].replace(" ", ""))  # kept aside, with its page and box
        self.assertEqual(out["removed_rotated"][0]["page"], 1)
        self.assertNotIn("Manuscript", text)
        self.assertIn("Line 3 of the body text here.", text)

    def test_a_mostly_rotated_page_is_kept(self):
        rotated = "".join(f"BT /F1 11 Tf 0 1 -1 0 {100 + 16 * i} 100 Tm (Rotated table row {i}) Tj ET\n" for i in range(10))
        with tempfile.TemporaryDirectory() as d:
            out = parse_pdf.parse(pdf_with(Path(d) / "a.pdf", [rotated]), "dv:test")
        self.assertEqual(out["removed_rotated_words"], 0)
        # kept, not dropped (the line builder reads rotated text letter by letter: a known limit of this parser)
        self.assertGreater(len(" ".join(b["text"] for b in out["blocks"]).replace(" ", "")), 100)

    def test_drop_rotated_share(self):
        up, side = {"upright": True}, {"upright": False}
        self.assertEqual(parse_pdf.drop_rotated([up] * 9 + [side]), ([up] * 9, [side]))
        self.assertEqual(parse_pdf.drop_rotated([up] * 2 + [side] * 8)[1], [])

    def test_margin_watermark_dropped_at_any_share(self):
        """A figure page of an NIH manuscript: few upright words, the rotated "Author Manuscript" letters in the left
        margin are a large share, and still a watermark. Rotated words inside the text area (a landscape table) stay."""
        up = [{"upright": True, "x0": 100 + 40 * i, "x1": 130 + 40 * i} for i in range(4)]
        mark = [{"upright": False, "x0": 19, "x1": 27} for _ in range(6)]
        kept, gone = parse_pdf.drop_rotated(up + mark)
        self.assertEqual((kept, gone), (up, mark))
        table = [{"upright": False, "x0": 120 + 30 * i, "x1": 140 + 30 * i} for i in range(6)]
        self.assertEqual(parse_pdf.drop_rotated(up + table)[1], [])
        # a landscape table whose only upright word is a folio at the right edge: its rotated lines spread across
        # the page, so they are content, not a watermark (review of #202)
        land = [{"upright": False, "x0": 60 + 20 * i, "x1": 70 + 20 * i} for i in range(25)]
        folio = [{"upright": True, "x0": 560, "x1": 575}]
        self.assertEqual(parse_pdf.drop_rotated(land + folio)[1], [])


class InboxPdfTest(unittest.TestCase):
    def test_a_pdf_dropped_in_inbox_resolves_the_deferral_and_is_parsed(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "P1"
            for sub in ("extractions", "source", "inbox", "parsed"):
                (w / sub).mkdir(parents=True)
            (w / "extractions" / "01_sources.json").write_text(json.dumps({
                "document_versions": [{"id": "dv:jats"}], "supplements": [],
                "deferred_items": [{"id": "deferred:pdf", "label": "PDF not retrieved", "about": "pub",
                                    "deferral_category": "no_oa_location", "reprocess_path": "inbox/"}]}))
            pdf_with(w / "inbox" / "paper.pdf", [body(5)])
            pdf_with(w / "inbox" / "second.PDF", [body(3)])
            r = subprocess.run([sys.executable, str(SCRIPTS / "reprocess_inbox.py"), str(w), "--no-rerun"],
                               capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assertIn("2 PDFs in inbox/", r.stderr)
            self.assertTrue((w / "inbox" / "second.PDF").exists())  # left for the user, not silently consumed
            frag = json.loads((w / "extractions" / "01_sources.json").read_text())
            self.assertEqual([x["id"] for x in frag["deferred_items"]], [])
            # a PDF the user supplied is labeled as such, not assumed to be the version of record (#191)
            self.assertEqual([x["version_type"] for x in frag["document_versions"] if x["id"] == "dv:inbox_pdf"],
                             ["user_supplied"])
            r = subprocess.run([sys.executable, str(SCRIPTS / "parse_pdf.py"), str(w)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            blocks = json.loads((w / "parsed" / "pdf_blocks.json").read_text())
            self.assertEqual(blocks["version"], "dv:inbox_pdf")


if __name__ == "__main__":
    unittest.main()
