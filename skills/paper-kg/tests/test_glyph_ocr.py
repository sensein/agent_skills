"""Glyphs the PDF text layer cannot decode (symbol fonts with private glyph names): found with their crops, read once
per glyph by a vision model, applied on the next parse, and verified as OCR text (verified_ocr, never exact)."""
from __future__ import annotations

import json
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path
from unittest import mock

TESTS = Path(__file__).resolve().parent
SCRIPTS = TESTS.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(TESTS))
import glyph_ocr  # noqa: E402
import local_llm as L  # noqa: E402
import parse_pdf  # noqa: E402
import verify_quotes  # noqa: E402
from pkglib import normalize_text  # noqa: E402
from test_local_llm import FakeBackend, args  # noqa: E402
from test_pdf_layer import HELV, write_pdf  # noqa: E402

# a CID font without ToUnicode: its glyph codes come out of the text layer as "(cid:N)"
PI = ("<< /Type /Font /Subtype /Type0 /BaseFont /MathPi /Encoding /Identity-H /DescendantFonts [<< /Type /Font "
      "/Subtype /CIDFontType2 /BaseFont /MathPi /CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) "
      "/Supplement 0 >> /DW 500 >>] >>")
OPS = ("BT /F1 11 Tf 72 700 Td (mean 4.2 ) Tj ET BT /F2 11 Tf 118 700 Td <0073> Tj ET "
       "BT /F1 11 Tf 125 700 Td ( 0.3 s in all mice) Tj ET\n")


def paper(d: Path) -> Path:
    return write_pdf(d / "a.pdf", [OPS], {"F1": HELV, "F2": PI})


def work_with_pdf() -> Path:
    w = Path(tempfile.mkdtemp()) / "P1"
    (w / "source").mkdir(parents=True)
    (w / "parsed").mkdir()
    (w / "llm").mkdir()
    paper(w / "source").rename(w / "source" / "user_supplied.pdf")
    return w


def font_key(pdf: Path) -> str:
    import pdfplumber
    with pdfplumber.open(str(pdf)) as doc:
        return next(iter(glyph_ocr.undecoded(doc)))


class GlyphMapTest(unittest.TestCase):
    def test_sentinels_round_trip_and_name_the_read_glyphs(self):
        g = glyph_ocr.GlyphMap({"Pi|115": "±", "Pi|121": "×"})
        s = "4.2 " + g.sentinel("Pi", 115) + " 0.3, 2 " + g.sentinel("Pi", 121) + " 3"
        self.assertEqual(g.resolve(s), ("4.2 ± 0.3, 2 × 3", ["±", "×"], [4, 13]))
        self.assertIsNone(g.sentinel("Pi", 7))
        self.assertEqual(g.resolve("plain"), ("plain", [], []))

    def test_map_from_another_pdf_is_not_applied_and_invisible_reads_are_dropped(self):
        w = Path(tempfile.mkdtemp())
        (w / "parsed").mkdir()
        pdf = w / "a.pdf"
        pdf.write_bytes(b"%PDF one")
        (w / "parsed" / "glyph_map.json").write_text(json.dumps({"pdf_sha256": glyph_ocr.sha256(pdf), "glyphs": {
            "Pi|1": {"char": "±"}, "Pi|2": {"char": " "}, "Pi|3": {"char": "\u0301"}}}))
        self.assertEqual(glyph_ocr.GlyphMap.load(w, pdf).glyphs, {"Pi|1": "±"})
        pdf.write_bytes(b"%PDF two")
        self.assertIsNone(glyph_ocr.GlyphMap.load(w, pdf))

    def test_load_ignores_malformed_entries(self):
        w = Path(tempfile.mkdtemp())
        (w / "parsed").mkdir()
        self.assertIsNone(glyph_ocr.GlyphMap.load(w))
        (w / "parsed" / "glyph_map.json").write_text(json.dumps({"glyphs": {
            "Pi|1": {"char": "±"}, "Pi|2": {"char": "ab"}, "Pi|3": "x"}}))
        self.assertEqual(glyph_ocr.GlyphMap.load(w).glyphs, {"Pi|1": "±"})

    def test_decode_char_prefers_standard_encoding_then_the_map(self):
        g = glyph_ocr.GlyphMap({"Pi|115": "±"})
        self.assertEqual(parse_pdf.decode_char({"text": "(cid:48)", "fontname": "X"}, {"X"}, g), "0")
        self.assertEqual(g.resolve(parse_pdf.decode_char({"text": "(cid:115)", "fontname": "Pi"}, set(), g))[0], "±")
        self.assertEqual(parse_pdf.decode_char({"text": "(cid:9)", "fontname": "Pi"}, set(), g), "(cid:9)")


class ParseTest(unittest.TestCase):
    def test_parse_fills_read_glyphs_and_marks_the_block(self):
        with tempfile.TemporaryDirectory() as d:
            pdf = paper(Path(d))
            key = font_key(pdf)
            before = parse_pdf.parse(pdf, "dv:test")
            after = parse_pdf.parse(pdf, "dv:test", glyph_ocr.GlyphMap({key: "±"}))
        self.assertEqual((before["cid_undecoded"], before["cid_ocr"]), (1, 0))
        self.assertEqual((after["cid_undecoded"], after["cid_ocr"], after["cid_decoded"]), (0, 1, 0))
        b = next(b for b in after["blocks"] if "mean" in b["text"])
        self.assertIn("4.2 ± 0.3", b["text"])
        self.assertFalse(any(ord(ch) >= 0xF0000 for ch in json.dumps(after, ensure_ascii=False)))  # no sentinel left
        self.assertEqual(b["ocr_glyphs"], ["±"])
        self.assertEqual(b["text"][b["ocr_offsets"][0]], "±")
        self.assertEqual(b["text_norm"], normalize_text(b["text"]))

    def test_find_glyphs_writes_crops_and_the_pending_list(self):
        w = work_with_pdf()
        out = glyph_ocr.find_glyphs(w, w / "source" / "user_supplied.pdf")
        self.assertEqual([(g["code"], g["occurrences"], len(g["crops"]), len(g["zooms"])) for g in out["glyphs"]],
                         [(115, 1, 1, 1)])
        self.assertTrue((w / out["glyphs"][0]["crops"][0]).is_file())
        self.assertTrue((w / out["glyphs"][0]["zooms"][0]).is_file())
        self.assertEqual(json.loads((w / "parsed" / "glyphs_pending.json").read_text())["glyphs"][0]["code"], 115)

    def test_spread_keeps_the_ends(self):
        self.assertEqual(glyph_ocr.spread(list(range(10)), 3), [0, 4, 9])
        self.assertEqual(glyph_ocr.spread([1, 2], 3), [1, 2])


class VerifyTest(unittest.TestCase):
    def corpus(self, **extra):
        b = {"block_id": "pdf:p1b1", "version": "dv:test", "kind": "paragraph", "page": 1,
             "text": "mean 4.2 ± 0.3 s in all mice", **extra}
        b["text_norm"] = normalize_text(b["text"])
        return verify_quotes.Corpus({"blocks": [b]})

    def check(self, quote, corpus):
        ev, stats = {"quote": quote}, Counter()
        verify_quotes.verify_evidence(ev, corpus, stats, [])
        return ev["verification"]

    def test_quote_on_a_read_glyph_is_ocr_and_others_stay_exact(self):
        c = self.corpus(ocr_glyphs=["±"], ocr_offsets=[9])
        self.assertEqual(self.check("4.2 ± 0.3", c), "verified_ocr")
        self.assertEqual(self.check("in all mice", c), "verified_exact")
        self.assertEqual(self.check("4.2 ± 0.3", self.corpus()), "verified_exact")

    def test_offsets_decide_when_the_read_character_also_occurs_natively(self):
        b = {"block_id": "b", "version": "v", "kind": "paragraph", "page": 1, "text": "f(x) and (y)",
             "ocr_glyphs": ["("], "ocr_offsets": [9]}  # only the second "(" was read from the image
        b["text_norm"] = normalize_text(b["text"])
        c = verify_quotes.Corpus({"blocks": [b]})
        self.assertEqual(self.check("f(x)", c), "verified_exact")
        self.assertEqual(self.check("(y)", c), "verified_ocr")

    def test_normalized_match_on_a_read_glyph_is_ocr(self):
        c = verify_quotes.Corpus({"blocks": [{"block_id": "b", "version": "v", "kind": "paragraph", "page": 1,
                                              "text": "a − b", "text_norm": normalize_text("a − b"),
                                              "ocr_glyphs": ["−"]}]})
        if normalize_text("a - b") == normalize_text("a − b"):
            self.assertEqual(self.check("a - b", c), "verified_ocr")

    def test_cross_block_match_checks_every_covered_block(self):
        a = {"block_id": "b1", "version": "v", "kind": "paragraph", "page": 1, "text": "mean 4.2"}
        b = {"block_id": "b2", "version": "v", "kind": "paragraph", "page": 1, "text": "± 0.3 s",
             "ocr_glyphs": ["±"], "ocr_offsets": [0]}
        for x in (a, b):
            x["text_norm"] = normalize_text(x["text"])
        self.assertEqual(self.check("mean 4.2 ± 0.3", verify_quotes.Corpus({"blocks": [a, b]})), "verified_ocr")

    def test_ocr_counts_as_verified(self):
        self.assertIn("verified_ocr", verify_quotes.VERIFIED)
        self.assertIn("verified_ocr", L.enum_values("VerificationStatus"))


class ReadGlyphsTest(unittest.TestCase):
    def run_glyphs(self, replies, sees=True):
        w = work_with_pdf()

        class Seeing(FakeBackend):
            sees_images = sees

        be = Seeing(replies)
        a = args(work=w, chat="m", samples=3, reread=False)
        with mock.patch.object(L, "make_backend", lambda _a: be):
            rc = L.cmd_glyphs(a)
        return w, be, rc

    def test_glyph_used_when_both_readings_agree(self):
        w, be, rc = self.run_glyphs([{"readable": True, "char": "±"}] * 2)
        self.assertEqual(rc, 0)
        self.assertEqual(len(be.calls), 2)  # the glyph alone, then in its line
        self.assertNotIn("enum", be.calls[0]["schema"]["properties"]["char"])  # no candidate list to lean on
        m = json.loads((w / "parsed" / "glyph_map.json").read_text())
        (entry,) = m["glyphs"].values()
        self.assertEqual((entry["char"], entry["occurrences"], entry["readings"]),
                         ("±", 1, {"glyph": "±", "line": "±"}))
        self.assertEqual(m["unresolved"], {})

    def test_disagreeing_or_unreadable_readings_leave_the_glyph_undecoded(self):
        for replies in ([{"readable": True, "char": "="}, {"readable": True, "char": "≃"}],
                        [{"readable": True, "char": "="}, {"readable": False, "char": "x"}]):
            w, _, rc = self.run_glyphs(replies)
            m = json.loads((w / "parsed" / "glyph_map.json").read_text())
            self.assertEqual(m["glyphs"], {})
            self.assertEqual(len(m["unresolved"]), 1)

    def test_glyphs_read_before_are_kept_unless_reread(self):
        w, be, _ = self.run_glyphs([{"readable": True, "char": "±"}] * 2)

        class Seeing(FakeBackend):
            sees_images = True

        be2 = Seeing([{"readable": True, "char": "×"}] * 2)
        with mock.patch.object(L, "make_backend", lambda _a: be2):
            L.cmd_glyphs(args(work=w, chat="m", samples=3, reread=False))
            self.assertEqual(be2.calls, [])
            L.cmd_glyphs(args(work=w, chat="m", samples=3, reread=True))
        (entry,) = json.loads((w / "parsed" / "glyph_map.json").read_text())["glyphs"].values()
        self.assertEqual(entry["char"], "×")

    def test_a_run_cut_short_keeps_its_readings(self):
        w, be, _ = self.run_glyphs([{"readable": True, "char": "±"}] * 2)
        (w / "parsed" / "glyph_map.json").unlink()  # as if the run had stopped before writing the map

        class Seeing(FakeBackend):
            sees_images = True

        be2 = Seeing([])
        with mock.patch.object(L, "make_backend", lambda _a: be2):
            L.cmd_glyphs(args(work=w, chat="m", samples=3, reread=False))
        self.assertEqual(be2.calls, [])  # both readings came from parsed/glyph_readings.json
        (entry,) = json.loads((w / "parsed" / "glyph_map.json").read_text())["glyphs"].values()
        self.assertEqual(entry["char"], "±")

    def test_a_second_model_must_agree_too(self):
        w = work_with_pdf()

        class Seeing(FakeBackend):
            sees_images = True

        be = Seeing([{"readable": True, "char": "="}] * 2 + [{"readable": True, "char": "−"}])
        with mock.patch.object(L, "make_backend", lambda _a: be):
            L.cmd_glyphs(args(work=w, chat="m", second="m2", samples=3, reread=False))
        self.assertEqual(json.loads((w / "parsed" / "glyph_map.json").read_text())["glyphs"], {})

    def test_backend_without_images_reads_nothing(self):
        w, be, rc = self.run_glyphs([], sees=False)
        self.assertEqual((rc, be.calls), (0, []))
        self.assertFalse((w / "parsed" / "glyph_map.json").exists())


if __name__ == "__main__":
    unittest.main()
