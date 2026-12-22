"""Regression tests for the whole-skill review of 0.1: confidential console mode, work-directory naming,
the verification gate (supplied statuses, table cells, whole-number matches), the rubric basis, and
network errors that must not stop a run.

Synthetic inputs only: no network, no real paper.
Run: python -m unittest tests.test_review_fixes   (from the skill directory)
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_pipeline_scripts import make_work, write  # noqa: E402

MARKER = "Zyqvorth"  # a word that occurs nowhere but in the synthetic paper text
QUIET = {"PAPERKG_CONFIDENTIAL": "1"}


def run(script: str, *args: str, env: dict | None = None) -> subprocess.CompletedProcess:
    e = {k: v for k, v in os.environ.items() if k != "PAPERKG_CONFIDENTIAL"}
    e.update(env or {})
    return subprocess.run([sys.executable, str(SCRIPTS / script), *args], capture_output=True, text=True, cwd=SKILL,
                          env=e)


def minimal_pdf(path: Path, pages: list[list[str]]) -> Path:
    """A valid, uncompressed PDF: one text line per string, top to bottom, Helvetica."""
    objs = ["<< /Type /Catalog /Pages 2 0 R >>", None, "<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    kids = []
    for lines in pages:
        ops = "".join(f"BT /F1 11 Tf 72 {740 - 16 * i} Td ({ln}) Tj ET\n" for i, ln in enumerate(lines))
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


def paper_pages(tag: str = "") -> list[list[str]]:
    head = f"{MARKER} running head {tag}".strip()
    return [[head, "Results", f"Group A differed from group B in {MARKER} scores, and 12 of 40 responded."],
            [head, "Discussion", "The effect was small and the sample was modest."],
            [head, "Methods", "Signals were sampled at 100 Hz."]]


def claim(cid: str, quote: str, **kw) -> dict:
    return {"id": cid, "label": cid, "statement_text": "a claim", "claim_origin": "speculative", "extraction_method": "text_stated",
            "evidence": [{"quote": quote, **kw}]}


class ConfidentialConsoleTest(unittest.TestCase):
    """B1: with PAPERKG_CONFIDENTIAL=1 or --quiet-text no script prints paper text."""

    def assert_quiet(self, r: subprocess.CompletedProcess) -> None:
        self.assertNotIn(MARKER, r.stdout + r.stderr, r.stdout + r.stderr)

    def work_with_unverified_quote(self, d: str) -> Path:
        w = make_work(Path(d))
        write(w / "extractions" / "00_versions.json", {"document_versions": [{"id": "dv:jats", "label": "JATS"}]})
        write(w / "extractions" / "40_claims.json", {"claims": [claim("C1", f"the {MARKER} effect was enormous")]})
        write(w / "checks" / "judgment.json", {"findings": [], "negative_facts": [], "checklist_assessments": [
            {"id": "ca:1", "label": "item 1", "evidence": [{"quote": f"{MARKER} was stated somewhere"}]}]})
        return w

    def test_verify_quotes_and_check_quotes(self):
        with tempfile.TemporaryDirectory() as d:
            w = self.work_with_unverified_quote(d)
            run("merge.py", str(w))
            loud = run("verify_quotes.py", str(w))
            self.assertIn(MARKER, loud.stdout)  # the fixture does reach the console without the switch
            quiet = run("verify_quotes.py", str(w), env=QUIET)
            self.assertEqual(quiet.returncode, 0, quiet.stderr)
            self.assert_quiet(quiet)
            self.assertRegex(quiet.stdout, r"notes: \d+ \(text withheld")
            flag = run("verify_quotes.py", str(w), "--quiet-text")
            self.assertEqual(flag.returncode, 0, flag.stderr)
            self.assert_quiet(flag)
            self.assertIn(MARKER, run("verify_check_quotes.py", str(w)).stdout)
            r = run("verify_check_quotes.py", str(w), env=QUIET)
            self.assertEqual(r.returncode, 1)  # the quote is still unverified, only its text is withheld
            self.assert_quiet(r)
            self.assertIn("judgment.json 1", r.stdout)
            rep = json.loads((w / "checks" / "quote_report.json").read_text())
            self.assertIn(MARKER, rep["unverified"][0]["quote"])  # the text stays in the report file

    def test_merge_schema_errors(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            frag = w / "extractions" / "40_claims.json"
            write(frag, {"claims": [{**claim("C1", "Group A differed from group B"), "extraction_method": f"{MARKER}"}]})
            self.assertIn(MARKER, run("merge.py", str(w)).stdout)
            for r in (run("merge.py", str(w), env=QUIET), run("merge.py", "--validate-only", str(frag), "--quiet-text")):
                self.assertEqual(r.returncode, 1)
                self.assert_quiet(r)
                self.assertIn("message withheld", r.stdout)

    def test_parse_pdf_running_heads(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            (w / "source").mkdir(parents=True)
            minimal_pdf(w / "source" / "user_supplied.pdf", paper_pages())
            loud = run("parse_pdf.py", str(w))
            self.assertEqual(loud.returncode, 0, loud.stderr)
            self.assertIn(MARKER, loud.stdout)  # the running head is reported without the switch
            r = run("parse_pdf.py", str(w), env=QUIET)
            self.assertEqual(r.returncode, 0, r.stderr)
            self.assert_quiet(r)

    def test_run_py_passes_the_switch_through(self):
        with tempfile.TemporaryDirectory() as d:
            w = self.work_with_unverified_quote(d)
            r = run("run.py", "verify", str(w), "--quiet-text")
            self.assert_quiet(r)
            self.assertIn("[verify]", r.stdout)
            self.assertRegex(r.stdout, r"notes: \d+ \(text withheld")

    def test_ingest_of_a_pdf_without_identifier(self):
        with tempfile.TemporaryDirectory() as d:
            pdf = minimal_pdf(Path(d) / "manuscript.pdf", paper_pages())
            r = run("run.py", "ingest", "--pdf", str(pdf), "--out", str(Path(d) / "root"), "--offline",
                    "--privacy", "private")  # the declaration alone makes the console quiet
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assert_quiet(r)
            decl = [json.loads(f.read_text()) for f in (Path(d) / "root").glob("*/privacy.json")]
            self.assertEqual([x["privacy"] for x in decl], ["private"])

    def test_redact(self):
        import pkglib
        with mock.patch.dict(os.environ, QUIET):
            self.assertEqual(pkglib.redact(ValueError(MARKER)), "ValueError")
        with mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": "0"}):
            self.assertIn(MARKER, pkglib.redact(ValueError(MARKER)))

    def test_redact_keeps_a_fixed_error_kind_only(self):
        import local_llm
        import pkglib
        e = local_llm.LLMError(f"reply quoted {MARKER}", kind="finish-length")
        with mock.patch.dict(os.environ, QUIET):
            self.assertEqual(pkglib.redact(e), "LLMError[finish-length]")
            self.assertEqual(pkglib.redact(local_llm.LLMError(MARKER, kind=f"x {MARKER}")), "LLMError")
            self.assertEqual(pkglib.redact(local_llm.LLMError(MARKER)), "LLMError")

    def test_client_error_kinds(self):
        import local_llm
        self.assertEqual(local_llm.client_error_kind("needs the whole input in one request: ...", 1), "input-over-budget")
        self.assertEqual(local_llm.client_error_kind("returned a reply that is not JSON (cut off", 1),
                         "not-json-or-cut-off")
        self.assertEqual(local_llm.client_error_kind("something else", 3), "client-exit-3")
        self.assertEqual(local_llm.client_error_kind("qwen4 is not up; run: orcd_llm.py up qwen4", 1), "server-unreachable")
        # a progress log line earlier in stderr does not decide the category; the last (fatal) line does
        self.assertEqual(local_llm.client_error_kind("server refused it as too large; splitting\nboom", 2), "client-exit-2")


class WorkDirTest(unittest.TestCase):
    """B2: a PDF without an identifier gets its own work directory, named from its sha256."""

    def resolve(self, pdf: Path, root: Path) -> tuple[subprocess.CompletedProcess, Path | None]:
        r = run("resolve_ids.py", "--pdf", str(pdf), "--out", str(root), "--offline")
        work = next((ln.split("=", 1)[1] for ln in r.stdout.splitlines() if ln.startswith("work=")), None)
        return r, Path(work) if work else None

    def test_unidentified_pdfs_never_share_a_dir(self):
        import pkglib
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "root"
            a = minimal_pdf(Path(d) / "a.pdf", paper_pages("one"))
            b = minimal_pdf(Path(d) / "b.pdf", paper_pages("two"))
            ra, wa = self.resolve(a, root)
            rb, wb = self.resolve(b, root)
            self.assertEqual((ra.returncode, rb.returncode), (0, 0), ra.stderr + rb.stderr)
            self.assertEqual(wa.name, "pdf-" + pkglib.sha256_file(a)[:12])
            self.assertEqual(wb.name, "pdf-" + pkglib.sha256_file(b)[:12])
            self.assertNotEqual(wa, wb)
            self.assertEqual(pkglib.sha256_file(wa / "source" / "user_supplied.pdf"), pkglib.sha256_file(a))
            # re-ingesting the same PDF reuses its own directory and keeps what is there
            (wa / "extractions" / "40_claims.json").write_text("{}")
            ra2, wa2 = self.resolve(a, root)
            self.assertEqual((ra2.returncode, wa2), (0, wa))
            self.assertTrue((wa / "extractions" / "40_claims.json").exists())

    def test_identified_dir_holding_another_pdf_is_refused(self):
        import pkglib
        with tempfile.TemporaryDirectory() as d:
            root = Path(d) / "root"
            a = minimal_pdf(Path(d) / "a.pdf", paper_pages("one"))
            b = minimal_pdf(Path(d) / "b.pdf", paper_pages("two"))
            # two different PDFs that resolve to the same identifier (here an arXiv id given on the command line)
            r1 = run("resolve_ids.py", "--pdf", str(a), "--arxiv", "2601.00001", "--out", str(root), "--offline")
            self.assertEqual(r1.returncode, 0, r1.stderr)
            r2 = run("resolve_ids.py", "--pdf", str(b), "--arxiv", "2601.00001", "--out", str(root), "--offline")
            self.assertNotEqual(r2.returncode, 0)
            self.assertIn("different PDF", r2.stderr)
            kept = root / "arXiv_2601.00001" / "source" / "user_supplied.pdf"
            self.assertEqual(pkglib.sha256_file(kept), pkglib.sha256_file(a))

    def test_no_title_fallback(self):
        import pkglib
        self.assertEqual(pkglib.paper_id_from({"title": "A title"}, "ab" * 32), "pdf-abababababab")
        with self.assertRaises(ValueError):
            pkglib.paper_id_from({"title": "A title"})


class NumberMatchTest(unittest.TestCase):
    """M1(c): a number matches only a whole, equal token of its quote."""

    def test_whole_tokens_only(self):
        from verify_quotes import num_matches
        self.assertFalse(num_matches(12.4, ["the mean was 12 points"]))
        self.assertFalse(num_matches(3, ["we ran 300 trials"]))
        self.assertFalse(num_matches(0.4, ["see Figure 0 for the layout"]))
        self.assertFalse(num_matches(12, ["the mean was 12.4 points"]))
        self.assertFalse(num_matches(4, ["a value of 0.04 was seen"]))

    def test_equal_tokens_match(self):
        from verify_quotes import num_matches
        self.assertTrue(num_matches(12.4, ["the mean was 12.4 points"]))
        self.assertTrue(num_matches(12.4, ["the mean was 12.40 points"]))
        self.assertTrue(num_matches(300, ["we ran 300 trials"]))
        self.assertTrue(num_matches(1234, ["n = 1,234 people"]))
        self.assertTrue(num_matches(-0.42, ["an effect of −0.42 was seen"]))
        self.assertTrue(num_matches(0.45, ["45% responded"]))
        self.assertTrue(num_matches(0.45, ["45 percent responded"]))
        self.assertFalse(num_matches(0.45, ["45 responded"]))  # a proportion only for a printed percentage


class VerificationGateTest(unittest.TestCase):
    def verified(self, w: Path) -> dict:
        r = run("merge.py", str(w))
        self.assertIn('"schema_errors": 0', r.stdout, r.stdout + r.stderr)
        r = run("verify_quotes.py", str(w))
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        return json.loads((w / "extractions" / "verified.json").read_text())

    def test_supplied_verification_is_stripped(self):
        """M1(a): a fragment cannot mark its own evidence as verified or judge-confirmed."""
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "extractions" / "40_claims.json", {"claims": [
                claim("C1", "Training cures blindness in 99% of mice.", verification="judge_confirmed"),
                claim("C2", "Training cures blindness in 99% of mice.", verification="verified_exact",
                      char_start=0, char_end=10),
                claim("C3", "Group A differed from group B", verification="judge_confirmed")]})
            out = self.verified(w)
            claims = {c["id"]: c for c in out.get("claims", [])}
            self.assertEqual(set(claims), {"C3"})
            self.assertEqual(claims["C3"]["evidence"][0]["verification"], "verified_exact")  # set by the pipeline
            merged = json.loads((w / "extractions" / "merged.json").read_text())
            for c in merged["claims"]:
                self.assertNotIn("verification", c["evidence"][0])
                self.assertNotIn("char_start", c["evidence"][0])

    def test_audit_fragments_cannot_confirm_themselves(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            write(w / "checks" / "judgment.json", {"findings": [], "checklist_assessments": [
                {"id": "ca:1", "label": "item 1",
                 "evidence": [{"quote": "Training cures blindness.", "verification": "judge_confirmed"}]},
                {"id": "ca:2", "label": "item 2", "evidence": [{"page": 1, "verification": "verified_exact"}]}]})
            r = run("verify_check_quotes.py", str(w))
            self.assertEqual(r.returncode, 1, r.stdout)
            jd = json.loads((w / "checks" / "judgment.json").read_text())
            self.assertEqual(jd["checklist_assessments"][0]["evidence"][0]["verification"], "unverified")
            self.assertNotIn("verification", jd["checklist_assessments"][1]["evidence"][0])

    def test_table_cell_must_contain_the_quote(self):
        """M1(b): the quote is the cell text or a part of it; a short cell never vouches for a longer quote."""
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            doc = json.loads((w / "parsed" / "document.json").read_text())
            for i, (cid, text) in enumerate((("1,1", "12 (30.0%)"), ("3,1", "1.49"))):
                doc["blocks"].append({"block_id": f"t1c{i}", "version": "dv:jats", "kind": "table_cell",
                                      "table_label": "Table 1", "cell": cid, "text": text, "text_norm": text.lower()})
            write(w / "parsed" / "document.json", doc)
            def res(rid, quote, value, cell):
                ev = {"table": "table1", "cell": cell, **({"quote": quote} if quote is not None else {})}
                return {"id": rid, "label": rid, "statement_text": "r", "extraction_method": "table_cell",
                        "evidence": [dict(ev)],
                        "values": [{"id": f"{rid}/v", "label": "v", "statistic_kind": "count", "value": value,
                                    "extraction_method": "table_cell", "evidence": [dict(ev)]}]}
            write(w / "extractions" / "45_results.json", {"results": [
                res("R1", "Mortality fell by 1.49 percent in every arm", 1.49, "3,1"),
                res("R2", "1.49", 1.49, "3,1"),
                res("R3", "12", 12, "1,1"),
                res("R4", "30.0%", 0.3, "1,1"),
                res("R5", None, 1.49, "table1/cell/3,1")]})
            out = self.verified(w)
            kept = {r["id"]: r for r in out.get("results", [])}
            values = {r["id"]: r.get("values", []) for r in kept.values()}
            self.assertNotIn("R1", kept)  # the longer quote is not in the cell "1.49"
            for rid in ("R2", "R3", "R4", "R5"):
                self.assertEqual(len(values.get(rid, [])), 1, rid)
            self.assertEqual(values["R5"][0]["evidence"][0]["quote"], "1.49")


class RubricBasisTest(unittest.TestCase):
    """M2: a dimension whose rule found nothing rests on the publication record, so validation passes."""

    def test_minimal_paper_scores_on_pub(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "W"
            write(w / "source" / "metadata.json", {"paper_id": "MIN"})
            write(w / "extractions" / "verified.json", {"paper_id": "MIN", "publication": {
                "id": "pub", "label": "a minimal paper", "title": "a minimal paper", "generated_by": "run:resolve"},
                "extraction_runs": [{"id": "run:resolve", "label": "resolve", "stage": "resolve",
                                     "associated_agent": ["agent:paper-kg"]}],
                "agents": [{"id": "agent:paper-kg", "label": "paper-kg scripts", "agent_kind": "software"}]})
            r = run("score_rubric.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            scores = json.loads((w / "checks" / "reproducibility.json").read_text())["rubric_scores"]
            self.assertTrue(scores)
            for s in scores:
                if s.get("not_applicable"):  # nothing to assess: no data, code or software is used (#191)
                    self.assertIn(s["dimension"], ("D1_data_availability", "D2_code_availability",
                                                   "D3_computational_environment", "D5_materials_availability"))
                    self.assertNotIn("pub", s.get("based_on", []), s["dimension"])
                else:
                    self.assertEqual(s["based_on"], ["pub"], s["dimension"])
            r = run("build_graph.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("validate_graph.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            r = run("render_report.py", str(w))
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
            self.assertTrue((w / "report" / "report.md").exists())


class NetworkErrorTest(unittest.TestCase):
    """M4/L3: a network error from Unpaywall or OLS4 is logged and the run goes on."""

    def test_unpaywall_error_is_logged(self):
        import acquire_source as A
        import requests

        class Sess:
            def get(self, url, timeout=None):
                raise requests.ConnectionError("name resolution failed")

        class BadJson:
            status_code = 200

            def json(self):
                raise ValueError("not JSON")

        class Fetch:
            s = Sess()
            proxy_enabled = False

        with tempfile.TemporaryDirectory() as d, mock.patch.dict(os.environ, {"PAPERKG_EMAIL": "someone@example.org"}):
            src = Path(d) / "source"
            src.mkdir()
            attempts: list = []
            self.assertIsNone(A.fetch_pdf(Fetch(), {"doi": "10.1234/abc"}, src, False, attempts))
            up = [x for x in attempts if x["route"] == "unpaywall_api"]
            self.assertEqual(up[0]["failure"], "network_artifact")
            Fetch.s = mock.Mock(get=mock.Mock(return_value=BadJson()))
            attempts = []
            self.assertIsNone(A.fetch_pdf(Fetch(), {"doi": "10.1234/abc"}, src, False, attempts))
            self.assertEqual([x["failure"] for x in attempts if x["route"] == "unpaywall_api"], ["network_artifact"])
            self.assertNotIn("someone@example.org", json.dumps(attempts))

    def test_ols_error_is_a_warning(self):
        import requests
        import validate_graph as V
        from rdflib import Graph, Literal, URIRef
        g = Graph()
        g.add((URIRef("https://example.org/x"), URIRef("https://brainkb.org/paper-kg/ontologyTerm"),
               URIRef("http://purl.obolibrary.org/obo/UBERON_0000955")))
        g.add((URIRef("https://example.org/x"), URIRef("http://www.w3.org/2000/01/rdf-schema#label"), Literal("x")))
        warnings: list = []
        with mock.patch.object(requests, "get", side_effect=requests.Timeout("slow")):
            self.assertEqual(V.check_ols(g, warnings), [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("not checked", warnings[0])


class ProxySupplementAccessTest(unittest.TestCase):
    """L1: a supplement retrieved through the institutional proxy is not marked open."""

    def test_proxy_route_is_paywalled(self):
        import acquire_source as A
        self.assertEqual(A.retrieved_access_class("institutional_proxy"), "paywalled")
        for route in ("pmc_cloud", "plos", "direct", "unpaywall"):
            self.assertEqual(A.retrieved_access_class(route), "open")


if __name__ == "__main__":
    unittest.main()


class ConfidentialTracebackTest(unittest.TestCase):
    def test_crash_message_withheld(self):
        import subprocess
        code = ("import sys; sys.path.insert(0, 'scripts'); import pkglib; "
                "raise ValueError('MARKERWORDXYZ from the paper')")
        env = dict(os.environ, PAPERKG_CONFIDENTIAL="1")
        r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, env=env,
                           cwd=str(Path(__file__).resolve().parents[1]))
        self.assertNotEqual(r.returncode, 0)
        self.assertNotIn("MARKERWORDXYZ", r.stdout + r.stderr)
        self.assertIn("ValueError", r.stderr)
