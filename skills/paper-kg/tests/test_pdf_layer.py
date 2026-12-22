"""The PDF text layer and the optional layout layer: figure/table keys, caption typing and continuation, sub- and
superscripts, numbers split by font changes, glyph ids decoded through StandardEncoding, section paths, reference
lists, and tables from a layout model (structure_pdf.py output) turned into Table records and table_cell blocks."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import parse_pdf  # noqa: E402
import structure_pdf  # noqa: E402
from pkglib import float_key, load_structure  # noqa: E402


def write_pdf(path: Path, pages: list[str], fonts: dict[str, str], extra: list[str] | None = None) -> Path:
    """An uncompressed PDF. fonts maps resource names to font dictionaries; extra objects are appended after the
    catalog, pages node and fonts, so a font dictionary can point at them by number (4 + index)."""
    names = list(fonts)
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, None] + (extra or [])
    font_ids = {}
    for n in names:
        objs.append(fonts[n])
        font_ids[n] = len(objs)
    res = " ".join(f"/{n} {font_ids[n]} 0 R" for n in names)
    objs[2] = "<< >>"
    kids = []
    for ops in pages:
        objs.append(f"<< /Length {len(ops.encode('latin-1'))} >>\nstream\n{ops}endstream")
        objs.append(f"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] /Resources << /Font << {res} >> >> "
                    f"/Contents {len(objs)} 0 R >>")
        kids.append(f"{len(objs)} 0 R")
    objs[1] = f"<< /Type /Pages /Kids [{' '.join(kids)}] /Count {len(kids)} >>"
    out, offs = b"%PDF-1.4\n", []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += f"{i} 0 obj\n{o}\nendobj\n".encode("latin-1")
    xref = len(out)
    out += f"xref\n0 {len(objs) + 1}\n0000000000 65535 f \n".encode()
    out += "".join(f"{o:010d} 00000 n \n" for o in offs).encode()
    out += f"trailer\n<< /Size {len(objs) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    path.write_bytes(out)
    return path


HELV = "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"
TIMES = "<< /Type /Font /Subtype /Type1 /BaseFont /Times-Roman >>"


def line(d: dict) -> dict:
    base = {"x0": 72, "x1": 400, "top": 100, "bottom": 110, "size": 10, "bold": False, "col": "full", "wide_gaps": 0}
    base.update(d)
    base.setdefault("line_top", base["top"])
    return base


class FloatKeyTest(unittest.TestCase):
    def test_labels(self):
        cases = {"FIG. 2": "fig2", "Fig 3": "fig3", "Figure S1": "figS1", "Fig. 10": "fig10", "TABLE II": "tableII",
                 "Table 1": "table1", "Supplementary Table S2": "tableS2", "Figure 4A": "fig4",
                 "Figure 2.1": "fig2.1", "Fig. 2.": "fig2", "Table 3.2": "table3.2"}
        self.assertEqual({k: float_key(k) for k in cases}, cases)
        self.assertEqual(float_key("3", "table"), "table3")


class CaptionTest(unittest.TestCase):
    def kinds(self, lines, body=10.0):
        return [(b["kind"], b["text"][:12]) for b in parse_pdf.blocks_from_lines(lines, 1, body)]

    def test_label_with_delimiter_is_a_caption_and_a_body_reference_is_not(self):
        ks = self.kinds([line({"text": "Figure 3 shows the effect of the drug on all groups.", "top": 100, "bottom": 110}),
                         line({"text": "FIG. 2. The ratio of events.", "top": 140, "bottom": 149, "size": 9}),
                         line({"text": "TABLE II. Summary of fits.", "top": 180, "bottom": 189, "size": 9}),
                         line({"text": "Figure 1 Response rates by group", "top": 220, "bottom": 229, "size": 9}),
                         line({"text": "Table 1 lists the parameters used.", "top": 260, "bottom": 270})])
        self.assertEqual([k for k, _ in ks], ["paragraph", "caption", "caption", "caption", "paragraph"])

    def test_caption_continues_across_the_column_split_and_stops_at_a_table_row(self):
        blocks = parse_pdf.blocks_from_lines([
            line({"text": "FIG. 1. A caption whose first line spans the gutter", "x0": 50, "x1": 560, "size": 9,
                  "top": 100, "bottom": 109}),
            line({"text": "and whose second line is shorter.", "x0": 50, "x1": 280, "size": 9, "col": "left",
                  "top": 110, "bottom": 119}),
            line({"text": "Sample   12   0.4   0.9", "x0": 50, "x1": 280, "size": 9, "col": "left", "top": 120,
                  "bottom": 129, "wide_gaps": 3})], 1, 10.0)
        self.assertEqual(blocks[0]["kind"], "caption")
        self.assertTrue(blocks[0]["text"].endswith("shorter."))
        self.assertEqual(len(blocks), 2)

    def test_a_smaller_set_body_sentence_starting_with_a_label_is_not_a_caption(self):
        # body 10 pt; a box or abstract set at 9 pt: the label is followed by lower-case text, not a caption title
        ks = self.kinds([line({"text": "Table 1 lists the parameters used.", "size": 9}),
                         line({"text": "Figure 4 (left) shows the rates.", "top": 140, "bottom": 149, "size": 9}),
                         line({"text": "Figure 2 (A) Response rates by group", "top": 180, "bottom": 189, "size": 9}),
                         line({"text": "FIG. 3 Rates by group", "top": 220, "bottom": 229, "size": 9})])
        self.assertEqual([k for k, _ in ks], ["paragraph", "paragraph", "caption", "caption"])

    def test_a_dotted_footnote_slightly_smaller_than_body_is_not_a_heading(self):
        ks = self.kinds([line({"text": "1. The data are available on request.", "size": 9.5}),
                         line({"text": "2.1 Stimuli", "top": 140, "bottom": 150}),
                         line({"text": "3. RESULTS", "top": 180, "bottom": 189, "size": 9.5})])
        self.assertEqual([k for k, _ in ks], ["paragraph", "heading", "heading"])

    def test_a_label_with_a_panel_letter_or_lower_case_numeral_and_a_delimiter_is_a_caption(self):
        # the number is part of the case-insensitive label: "2A", "3B", "S2A", "iv" (refs #194 review)
        texts = ["Figure 2A. Rates by group.", "Fig. 3B: Rates by group.", "Table S2A. Parameters.", "Table iv. Doses.",
                 "FIGURE 5b | Maps.", "Supplementary Table S1: Cohorts."]
        for t in texts:
            self.assertEqual(self.kinds([line({"text": t})])[0][0], "caption", t)
            self.assertEqual(self.kinds([line({"text": t, "size": 9})])[0][0], "caption", t)

    def test_a_smaller_set_caption_without_delimiter_takes_any_title_word(self):
        # a lower-case panel label, a word with an internal capital, a non-ASCII capital or a Greek letter
        texts = ["Figure 2 (a) Rates by group", "Figure 3 mRNA levels by group", "Table 2 fMRI contrasts",
                 "Figure 4 \u00c9volution des taux", "Figure 5 \u03b1-Synuclein levels", "FIG. 6B \u0394F/F traces",
                 "Fig. 7 (B) Rates"]
        for t in texts:
            self.assertEqual(self.kinds([line({"text": t, "size": 9})])[0][0], "caption", t)
        # body sentences that start with a label stay text, smaller-set or not
        for t in ["Figure 2 shows the rates.", "Figure 4 (left) shows the rates.", "Table 1 lists the doses.",
                  "Figure 2 a shows the rates.", "Table iv lists the doses.", "Figure 3 and Table 2 agree."]:
            self.assertEqual(self.kinds([line({"text": t, "size": 9})])[0][0], "paragraph", t)
            self.assertEqual(self.kinds([line({"text": t})])[0][0], "paragraph", t)

    def test_a_label_alone_on_its_line_takes_the_title_below(self):
        """IEEE and NIH-manuscript layouts: "TABLE 1" or "Fig. 3." alone, its title on the next line, wider than the
        label and possibly in another size; the caption then continues in the title's size."""
        blocks = parse_pdf.blocks_from_lines([
            line({"text": "TABLE 1", "x0": 280, "x1": 320, "size": 9, "top": 100, "bottom": 109}),
            line({"text": "Demographics of the Study Participants", "x0": 200, "x1": 400, "size": 9, "top": 111,
                  "bottom": 120}),
            line({"text": "Fig. 3.", "x0": 72, "x1": 95, "size": 9, "top": 300, "bottom": 309}),
            line({"text": "Schematic of measuring multiscale entropy with", "x0": 72, "x1": 500, "size": 10,
                  "top": 311, "bottom": 321}),
            line({"text": "missing values.", "x0": 72, "x1": 150, "size": 10, "top": 323, "bottom": 333})], 1, 10.0)
        self.assertEqual([(b["kind"], b["text"]) for b in blocks],
                         [("caption", "TABLE 1 Demographics of the Study Participants"),
                          ("caption", "Fig. 3. Schematic of measuring multiscale entropy with missing values.")])

    def test_a_label_ending_a_wrapped_sentence_is_text(self):
        """"... are summarized in" / "Table 2." / next paragraph: the label ends the sentence, it is not a caption,
        and the next paragraph is not swallowed (review of #202)."""
        blocks = parse_pdf.blocks_from_lines([
            line({"text": "The characteristics of the cohort are summarized in", "top": 100, "bottom": 110}),
            line({"text": "Table 2.", "x1": 120, "top": 112, "bottom": 122}),
            line({"text": "Participants were recruited from two clinics and", "top": 130, "bottom": 140}),
            line({"text": "followed for two years.", "top": 142, "bottom": 152})], 1, 10.0)
        self.assertNotIn("caption", [b["kind"] for b in blocks])
        self.assertIn("summarized in Table 2.", blocks[0]["text"])

    def test_a_caption_set_just_under_body_size_without_delimiter(self):
        # IEEE: "TABLE 1 Demographics ..." at 9 pt in a 9.5 pt body
        self.assertEqual(self.kinds([line({"text": "TABLE 1 Demographics of the Study Participants", "size": 9})],
                                    body=9.5)[0][0], "caption")

    def test_chapter_style_labels(self):
        for t in ["Figure 2.1: Learnable activation functions.", "Table 3.2. Results."]:
            self.assertEqual(self.kinds([line({"text": t})])[0][0], "caption", t)

    def test_a_heading_just_below_body_size_stays_a_heading(self):
        # body 10 pt: a regular-weight heading at 9.5 pt is a heading unless it reads like a footnote
        ks = self.kinds([line({"text": "2.1 Stimuli", "size": 9.5}),
                         line({"text": "2. Methods", "top": 140, "bottom": 150, "size": 9.5}),
                         line({"text": "A. Participants", "top": 180, "bottom": 190, "size": 9.5}),
                         line({"text": "1. The data are available on request.", "top": 220, "bottom": 230, "size": 9.5}),
                         line({"text": "3 Our sample was drawn from two sites.", "top": 260, "bottom": 270, "size": 9.5}),
                         line({"text": "3. Experimental design", "top": 300, "bottom": 310, "size": 9.5}),
                         line({"text": "4. Data analysis", "top": 340, "bottom": 350, "size": 9.5})])
        self.assertEqual([k for k, _ in ks], ["heading", "heading", "heading", "paragraph", "paragraph", "heading",
                                              "heading"])

    def test_body_size_within_measurement_precision_is_not_smaller(self):
        self.assertFalse(parse_pdf.smaller_than_body(9.97, 10.0))
        self.assertTrue(parse_pdf.smaller_than_body(9.9, 10.0))
        self.assertFalse(parse_pdf.smaller_than_body(10.0, 10.0))

    def test_semibold_medium_and_tex_bold_extended_fonts_are_bold(self):
        for name in ["Helvetica-Bold", "ABCDEF+MinionPro-Semibold", "Roboto-Medium", "XYZABC+CMBX10", "CMSSBX10",
                     "SourceSansPro-DemiBold", "Arial-BoldMT"]:
            self.assertTrue(parse_pdf.is_bold_font(name), name)
        for name in ["Times-Roman", "ABCDEF+CMR10", "CMMI10", "MinionPro-Regular", "", None]:
            self.assertFalse(parse_pdf.is_bold_font(name), name)

    def test_a_footnote_is_not_a_heading(self):
        ks = self.kinds([line({"text": "1 The slight dependence is due to geomagnetic effects.", "size": 7.5}),
                         line({"text": "2. Methods", "top": 140, "bottom": 151, "bold": True})])
        self.assertEqual([k for k, _ in ks], ["small", "heading"])


class TextLayerTest(unittest.TestCase):
    def test_superscript_joins_its_line_and_a_number_survives_a_font_change(self):
        ops = ("BT /F1 11 Tf 72 700 Td (Rate 8) Tj ET BT /F2 11 Tf 104.5 700 Td (.2) Tj ET "
               "BT /F1 11 Tf 123 700 Td (x 10) Tj ET BT /F1 7 Tf 142 705 Td (33) Tj ET "
               "BT /F1 11 Tf 72 686 Td (next line of text) Tj ET\n")
        with tempfile.TemporaryDirectory() as d:
            out = parse_pdf.parse(write_pdf(Path(d) / "a.pdf", [ops], {"F1": HELV, "F2": TIMES}), "dv:test")
        texts = [b["text"] for b in out["blocks"]]
        self.assertTrue(any("8.2" in t and "33" in t for t in texts), texts)
        self.assertFalse(any(t.strip() == "33" for t in texts), texts)

    def test_cid_decoding_only_for_standard_encoded_fonts(self):
        self.assertEqual(parse_pdf.decode_char({"text": "(cid:48)", "fontname": "X"}, {"X"}), "0")
        self.assertEqual(parse_pdf.decode_char({"text": "(cid:46)", "fontname": "X"}, {"X"}), ".")
        self.assertEqual(parse_pdf.decode_char({"text": "(cid:48)", "fontname": "Pi"}, {"X"}), "(cid:48)")

    def test_standard_encoded_fonts_found_from_the_embedded_program(self):
        std = "%!PS-AdobeFont-1.0: Times-Roman-A\n/Encoding StandardEncoding def\ncurrentfile eexec\n"
        pi = "%!PS-AdobeFont-1.0: MathPi\n/Encoding 256 array\ndup 6 /H11006 put\nreadonly def\n"
        extra = [f"<< /Length {len(std)} >>\nstream\n{std}endstream",
                 f"<< /Length {len(pi)} >>\nstream\n{pi}endstream",
                 "<< /Type /FontDescriptor /FontName /Times-Roman-A /FontFile 4 0 R /Flags 32 >>",
                 "<< /Type /FontDescriptor /FontName /MathPi /FontFile 5 0 R /Flags 4 >>"]
        fonts = {"F1": "<< /Type /Font /Subtype /Type1 /BaseFont /Times-Roman-A /FontDescriptor 6 0 R >>",
                 "F2": "<< /Type /Font /Subtype /Type1 /BaseFont /MathPi /FontDescriptor 7 0 R >>"}
        import pdfplumber
        with tempfile.TemporaryDirectory() as d:
            p = write_pdf(Path(d) / "a.pdf", ["BT /F1 10 Tf 72 700 Td (a) Tj ET BT /F2 10 Tf 90 700 Td (b) Tj ET\n"],
                          fonts, extra)
            with pdfplumber.open(str(p)) as doc:
                self.assertEqual(parse_pdf.standard_encoded_fonts(doc), {"Times-Roman-A"})


class SectionsAndReferencesTest(unittest.TestCase):
    def test_section_paths_and_roles(self):
        blocks = [{"kind": "paragraph", "text": "Title page"}, {"kind": "heading", "text": "2 Methods"},
                  {"kind": "heading", "text": "2.1 Stimuli"}, {"kind": "paragraph", "text": "Tones were played."},
                  {"kind": "heading", "text": "3 Results"}, {"kind": "paragraph", "text": "Rats learned."},
                  {"kind": "heading", "text": "References"}, {"kind": "reference", "text": "1. A B. Title."}]
        parse_pdf.assign_sections(blocks)
        self.assertNotIn("section_path", blocks[0])
        self.assertEqual(blocks[3]["section_path"], "2 Methods > 2.1 Stimuli")
        self.assertEqual(blocks[3]["section_role"], "methods")
        self.assertEqual(blocks[5]["section_role"], "results")
        self.assertEqual(blocks[7]["section_role"], "references")

    def test_numbered_entries_after_the_reference_heading(self):
        lines = [line({"text": "References", "top": 100, "bottom": 112, "size": 12, "bold": True}),
                 line({"text": "1. Smith J, Doe A. A study. J Neurosci. 2020.", "top": 120, "bottom": 129, "size": 9}),
                 line({"text": "2. Lee K. Another study. Nature. 2019.", "top": 131, "bottom": 140, "size": 9})]
        ks = [b["kind"] for b in parse_pdf.blocks_from_lines(lines, 1, 10.0, {})]
        self.assertEqual(ks, ["heading", "reference", "reference"])

    def test_bracketed_entries_with_a_period(self):
        """NIH manuscripts number entries "[1]. Ekman P, ..."; a wrapped line joins its entry."""
        lines = [line({"text": "References", "top": 100, "bottom": 112, "size": 12}),
                 line({"text": "[1]. Ekman P, Emotional signals, 1992.", "top": 120, "bottom": 129, "size": 9}),
                 line({"text": "Oxford University Press.", "top": 131, "bottom": 140, "size": 9}),
                 line({"text": "[2]. Lee K, Another study, 2019.", "top": 142, "bottom": 151, "size": 9})]
        bl = parse_pdf.blocks_from_lines(lines, 1, 10.0, {})
        self.assertEqual([b["kind"] for b in bl], ["heading", "reference", "reference"])
        self.assertTrue(bl[1]["text"].endswith("Oxford University Press."))

    def test_body_size_heading_starts_numbered_list(self):
        """Nature Communications: "References" at body size, not bold; entries "1. Goodsell, D. S. ..." set small."""
        lines = [line({"text": "References", "top": 100, "bottom": 110}),
                 line({"text": "1. Goodsell, D. S. The Machinery of Life (Springer, 2009).", "top": 112, "bottom": 120, "size": 7.5}),
                 line({"text": "2. Mitchell, A. L. et al. InterPro in 2019: improving", "top": 121, "bottom": 129, "size": 7.5}),
                 line({"text": "coverage and access. Nucleic Acids Res. 47, D351 (2019).", "top": 130, "bottom": 138, "size": 7.5})]
        bl = parse_pdf.blocks_from_lines(lines, 1, 9.5, {})
        self.assertEqual([b["kind"] for b in bl], ["heading", "reference", "reference"])

    def test_bare_numbered_entries(self):
        """BMJ numbers entries "1 Chen J, ..."; an author-year list is left to the GROBID layer."""
        bmj = [line({"text": "REFERENCES", "top": 100, "bottom": 110, "bold": True}),
               line({"text": "1 Chen J, Li W. Burden of valvular heart disease. J Glob Health", "top": 112, "bottom": 120, "size": 7.5}),
               line({"text": "2020;10:020404.", "top": 121, "bottom": 129, "size": 7.5}),
               line({"text": "2 Iung B, Baron G. A survey of valvular disease. Eur Heart J 2003;24:1231.", "top": 130, "bottom": 138, "size": 7.5})]
        self.assertEqual([b["kind"] for b in parse_pdf.blocks_from_lines(bmj, 1, 10.0, {})], ["heading", "reference", "reference"])
        # a lower-case "references" alone on a line (a wrapped body line) does not start a list
        bl = parse_pdf.blocks_from_lines([line({"text": "references", "top": 100, "bottom": 110}),
                                          line({"text": "1. Smith J. A study. 2020.", "top": 130, "bottom": 140})], 1, 10.0, {})
        self.assertNotIn("reference", [b["kind"] for b in bl])
        # outside a reference list, a bare number opening a line stays text
        self.assertEqual(parse_pdf.blocks_from_lines([line({"text": "12 patients were enrolled."})], 1, 10.0, {})[0]["kind"],
                         "paragraph")


class LayoutLayerTest(unittest.TestCase):
    DOC = {"pages": {"1": {"size": {"width": 612, "height": 792}, "page_no": 1}},
           "texts": [{"self_ref": "#/texts/0", "label": "caption", "text": "Table 1: Counts.", "prov": []},
                     {"self_ref": "#/texts/1", "label": "formula", "text": "", "prov": [
                         {"page_no": 1, "bbox": {"l": 100, "t": 300, "r": 400, "b": 280, "coord_origin": "BOTTOMLEFT"}}]}],
           "tables": [{"prov": [{"page_no": 1, "bbox": {"l": 72, "t": 650, "r": 400, "b": 600,
                                                        "coord_origin": "BOTTOMLEFT"}}],
                       "captions": [{"$ref": "#/texts/0"}],
                       "data": {"num_rows": 2, "num_cols": 2, "table_cells": [
                           {"start_row_offset_idx": r, "start_col_offset_idx": c, "row_span": 1, "col_span": 1,
                            "text": t, "column_header": r == 0,
                            "bbox": {"l": 72 + 100 * c, "t": 140 + 20 * r, "r": 160 + 100 * c, "b": 160 + 20 * r,
                                     "coord_origin": "TOPLEFT"}}
                           for (r, c, t) in [(0, 0, "Gro up"), (0, 1, "n"), (1, 0, "KO"), (1, 1, "9")]]}}],
           "pictures": []}

    def test_compact_converts_coordinates(self):
        res = structure_pdf.compact(self.DOC)
        t = res["tables"][0]
        self.assertEqual((t["page"], t["bbox"]), (1, [72, 142, 400, 192]))
        self.assertEqual(t["caption"], "Table 1: Counts.")
        self.assertEqual([c["text"] for c in t["cells"]], ["Gro up", "n", "KO", "9"])
        self.assertEqual(res["formulas"][0]["bbox"], [100, 492, 400, 512])

    def test_labels_from_pdf_captions(self):
        res = structure_pdf.compact(self.DOC)
        blocks = [{"block_id": "pdf:p1b1", "page": 1, "kind": "caption", "text": "Table 1: Counts.",
                   "bbox": [72, 120, 300, 130]}]
        structure_pdf.attach_labels(res, blocks)
        self.assertEqual((res["tables"][0]["label_key"], res["tables"][0]["caption_block"]), ("table1", "pdf:p1b1"))

    def test_layout_tables_become_records_and_corpus_cells(self):
        ops = ("BT /F1 11 Tf 72 680 Td (Table 1: Counts of animals per group.) Tj ET "
               "BT /F1 9 Tf 72 640 Td (Group) Tj ET BT /F1 9 Tf 172 640 Td (n) Tj ET "
               "BT /F1 9 Tf 72 620 Td (KO) Tj ET BT /F1 9 Tf 172 620 Td (9) Tj ET\n")
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            (w / "source").mkdir(parents=True)
            write_pdf(w / "source" / "user_supplied.pdf", [ops], {"F1": HELV})
            (w / "source" / "metadata.json").write_text("{}")
            (w / "privacy.json").write_text(json.dumps({"privacy": "public"}))
            run = lambda s: subprocess.run([sys.executable, str(SCRIPTS / s), str(w)], capture_output=True, text=True)  # noqa: E731
            self.assertEqual(run("parse_pdf.py").returncode, 0)
            pdfp = json.loads((w / "parsed" / "pdf_blocks.json").read_text())
            cap = next(b for b in pdfp["blocks"] if b["kind"] == "caption")
            res = structure_pdf.compact(self.DOC)
            res["tables"][0].update(label_key="table1", caption_block=cap["block_id"])
            res["tool"] = {"name": "docling", "version": "test"}
            # Docling's cell text ("Gro up") is replaced by the PDF's own words inside each cell box
            self.assertEqual(structure_pdf.cells_from_text_layer(res, w / "source" / "user_supplied.pdf"), 0)
            stale = dict(res, source="other.pdf", version=pdfp["version"])
            (w / "parsed" / "pdf_structure.json").write_text(json.dumps(stale))
            self.assertEqual(load_structure(w, pdfp), {})  # a file from another PDF is never used
            (w / "parsed" / "pdf_structure.json").write_text("[1, 2]")
            self.assertEqual(load_structure(w, pdfp), {})
            res.update(source=pdfp["source"], version=pdfp["version"])
            (w / "parsed" / "pdf_structure.json").write_text(json.dumps(res))
            for s in ("segment.py", "extract_components.py"):
                r = run(s)
                self.assertEqual(r.returncode, 0, r.stderr)
            doc = json.loads((w / "parsed" / "document.json").read_text())
            cells = [b for b in doc["blocks"] if b["kind"] == "table_cell"]
            self.assertEqual({(b["table_label"], b["cell"], b["text"]) for b in cells},
                             {("table1", "0,0", "Group"), ("table1", "0,1", "n"), ("table1", "1,0", "KO"), ("table1", "1,1", "9")})
            self.assertIn("## Tables (cell grids from the PDF layout", (w / "parsed" / "fulltext.md").read_text())
            comp = json.loads((w / "extractions" / "02_components.json").read_text())
            t = comp["tables"][0]
            self.assertEqual((t["id"], t["extraction_routes"][0], len(t["cells"])), ("table1", "pdf_layout", 4))
            self.assertTrue((w / t["csv_path"]).exists())
            self.assertEqual(comp["equations"][0]["evidence"][0]["page"], 1)
            self.assertEqual(len(list((w / "parsed" / "pages").glob("*.png"))), 1)


class ReviewFixesTest(unittest.TestCase):
    def test_float_key_round_trips(self):
        for raw, key in (("Table S1", "tableS1"), ("tableS1", "tableS1"), ("figS2", "figS2"), ("Figs. 3", "fig3"),
                         ("Tables 2", "table2"), ("TABLE II", "tableII"), ("FIG. 2.", "fig2")):
            self.assertEqual(float_key(raw), key, raw)
            self.assertEqual(float_key(float_key(raw)), key, raw)

    def test_panels_of_one_figure_are_joined(self):
        blocks = [{"block_id": "c1", "page": 1, "kind": "caption", "text": "Figure 1: Panels.", "bbox": [72, 500, 400, 510]}]
        res = {"tables": [], "figures": [{"page": 1, "bbox": [72, 300, 400, 490]}, {"page": 1, "bbox": [72, 100, 400, 290]}]}
        structure_pdf.attach_labels(res, blocks)
        structure_pdf.union_panels(res, blocks)
        self.assertEqual(len(res["figures"]), 1)
        self.assertEqual((res["figures"][0]["bbox"], res["figures"][0]["panels"]), ([72, 100, 400, 490], 2))

    def test_named_section_at_body_size_is_a_heading(self):
        lines = [{"text": "2 Methods", "size": 10.0, "bold": False, "col": "full", "page": 1, "x0": 72, "x1": 130,
                  "top": 100, "bottom": 110, "line_top": 100, "wide_gaps": 0}]
        blocks = parse_pdf.blocks_from_lines(lines, 1, 10.0)
        self.assertEqual(blocks[0]["kind"], "heading")


if __name__ == "__main__":
    unittest.main()
