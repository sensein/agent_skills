"""Tests for scripts/local_llm.py with a fake backend (no server, no network, no GPU).

Run: python -m unittest tests.test_local_llm   (from the skill directory)
"""
from __future__ import annotations

import argparse
import inspect
import json
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import local_llm as L  # noqa: E402

EV = [{"quote": "all 40 pots were analyzed", "page": 2}]


class FakeBackend(L.Backend):
    name = "fake"

    def __init__(self, replies):
        self.replies, self.calls = list(replies), []

    def chat_json(self, model, prompt, files, schema, schema_name, out, max_tokens, temperature, think):
        self.calls.append({"prompt": prompt, "schema": schema, "temperature": temperature})
        r = self.replies.pop(0)
        if isinstance(r, Exception):
            raise r
        out.write_text(json.dumps(r))
        return r

    def provenance(self, model, out):
        return {"models": {model: {"hf_repo": "org/model", "sha": "a" * 40, "image": "img.sqsh", "engine": "vllm"}}}


def args(**kw):
    base = dict(max_tokens=1000, attempts=3, repair=2, think=False)
    base.update(kw)
    return argparse.Namespace(**base)


def workdir() -> Path:
    w = Path(tempfile.mkdtemp()) / "P1"
    for d in ("extractions", "checks", "llm", "parsed"):
        (w / d).mkdir(parents=True)
    (w / "extractions" / "01_sources.json").write_text(json.dumps({"document_versions": [{"id": "dv:jats"}]}))
    (w / "parsed" / "fulltext.md").write_text("all 40 pots were analyzed")
    return w


class SchemaTest(unittest.TestCase):
    def test_sub_schema_is_closed_and_self_contained(self):
        s = L.sub_schema(["claims"])
        self.assertEqual(list(s["properties"]), ["claims"])
        self.assertFalse(s["additionalProperties"])
        used: set[str] = set()
        L._refs({"p": s["properties"]}, used)
        self.assertTrue(used <= set(s["$defs"]))
        self.assertNotIn("format", json.dumps(s))
        self.assertIn("Claim", s["$defs"])

    def test_every_pass_key_exists_in_the_schema(self):
        for _, keys, _ in L.PASSES.values():
            for k in keys:
                self.assertIn(k, L.SCHEMA["properties"])

    def test_retains_guard(self):
        before = {"groups": [{"id": f"g{i}"} for i in range(10)]}
        self.assertTrue(L.retains(before, {"groups": [{"id": f"g{i}"} for i in range(9)]}))
        self.assertFalse(L.retains(before, {"groups": [{"id": "g1"}]}))


class GuardTest(unittest.TestCase):
    def test_labels_capped_in_grammar_and_after(self):
        s = L.sub_schema(["claims"])
        self.assertEqual(s["$defs"]["Claim"]["properties"]["label"]["maxLength"], 60)
        rec = {"claims": [{"label": "word " * 20}]}
        L.short_labels(rec)
        self.assertLessEqual(len(rec["claims"][0]["label"]), 60)

    def test_model_evidence_ids_removed(self):
        frag = {"groups": [{"id": "g", "evidence": [{"id": ":e4", "quote": "q"}]}]}
        L.drop_evidence_ids(frag)
        self.assertNotIn("id", frag["groups"][0]["evidence"][0])
        self.assertNotIn("id", L.sub_schema(["groups"])["$defs"]["Evidence"]["properties"])

    def test_evidence_pointers_grounded_to_this_paper(self):
        w = workdir()
        (w / "extractions" / "02_components.json").write_text(json.dumps({"tables": [{"id": "table1"}], "figures": []}))
        ev = L.ground(L.sub_schema(["claims"]), w)["$defs"]["Evidence"]["properties"]
        self.assertEqual(ev["source_version"]["anyOf"][1]["enum"], ["dv:jats"])
        self.assertEqual(ev["table"]["anyOf"][1]["enum"], ["table1"])
        self.assertEqual(ev["figure"], {"type": "null"})

    def test_document_versions_come_from_the_parsed_corpus(self):
        # a PDF-only paper: the user PDF is recorded in 00_metadata and has blocks; there is no JATS
        w = workdir()
        (w / "extractions" / "01_sources.json").unlink()
        (w / "extractions" / "00_metadata.json").write_text(json.dumps({"document_versions": [{"id": "dv:user_pdf"}]}))
        self.assertEqual(L.doc_versions(w), ["dv:user_pdf"])
        (w / "parsed" / "document.json").write_text(json.dumps({"blocks": [
            {"block_id": "pdf:p1b1", "version": "dv:user_pdf"}, {"block_id": "pdf:p1b2", "version": "dv:user_pdf"}]}))
        self.assertEqual(L.doc_versions(w), ["dv:user_pdf"])
        # both routes: every version with blocks is allowed, whatever 01_sources lists
        (w / "extractions" / "01_sources.json").write_text(json.dumps({"document_versions": [{"id": "dv:jats"}]}))
        (w / "parsed" / "document.json").write_text(json.dumps({"blocks": [
            {"block_id": "jats:b1", "version": "dv:jats"}, {"block_id": "pdf:p1b1", "version": "dv:user_pdf"}]}))
        self.assertEqual(L.doc_versions(w), ["dv:jats", "dv:user_pdf"])
        ev = L.ground(L.sub_schema(["claims"]), w)["$defs"]["Evidence"]["properties"]
        self.assertEqual(ev["source_version"]["anyOf"][1]["enum"], ["dv:jats", "dv:user_pdf"])
        # supplement blocks (supp:N) are not document versions; segment's versions list is read first
        (w / "parsed" / "document.json").write_text(json.dumps({"versions": ["dv:user_pdf", "supp:1"], "blocks": [
            {"block_id": "jats:b1", "version": "dv:jats"}]}))
        self.assertEqual(L.doc_versions(w), ["dv:user_pdf"])
        # nothing recorded anywhere: the old default
        self.assertEqual(L.doc_versions(workdir().parent / "none"), ["dv:jats"])

    def test_quote_required_outside_figure_reads(self):
        s = L.quoted(L.sub_schema(["claims"]))
        self.assertIn("quote", s["$defs"]["Evidence"]["required"])

    def test_required_keys_and_nonempty(self):
        s = L.sub_schema(["claims", "limitations"], nonempty=["claims"])
        self.assertEqual(s["required"], ["claims", "limitations"])
        self.assertEqual(s["properties"]["claims"]["minItems"], 1)
        self.assertNotIn("minItems", s["properties"]["limitations"])
        self.assertIn("evidence", s["$defs"]["Claim"]["required"])

    def test_result_without_analysis_or_rationale_is_a_problem(self):
        probs = L.contract_problems({"results": [{"id": "R1"}, {"id": "R2", "produced_by": ["an:x"]},
                                                 {"id": "R3", "rationale": "no analysis described"}]})
        self.assertEqual(len(probs), 1)
        self.assertIn("R1", probs[0])


class AgentTest(unittest.TestCase):
    def test_agent_names_model_and_pinned_revision(self):
        rec = L.agent_record(FakeBackend([]), "qwen4", FakeBackend([]).provenance("qwen4", None))
        self.assertEqual(rec["id"], "agent:llm-qwen4")
        self.assertEqual(rec["name"], "org/model")
        self.assertEqual(rec["version"], "a" * 40)
        self.assertEqual(rec["agent_kind"], "language_model")

    def test_nothing_guessed_without_provenance(self):
        rec = L.agent_record(FakeBackend([]), "m", {})
        self.assertNotIn("name", rec)
        self.assertNotIn("version", rec)


class FragmentTest(unittest.TestCase):
    good = {"groups": [{"id": "grp:a", "label": "a", "extraction_method": "text_stated", "evidence": EV}]}
    bad = {"groups": [{"id": "grp:a", "label": "a", "extraction_method": "made_up", "evidence": EV}]}

    def test_valid_reply_written_with_provenance(self):
        w = workdir()
        be = FakeBackend([self.good])
        res = L.Runner(args(), be).fragment(w, "qwen4", "P", [], {}, "pass_A", w / "extractions" / "10_design.json",
                                            "run:x", "x", "extract")
        frag = json.loads((w / "extractions" / "10_design.json").read_text())
        self.assertEqual(res["problems"], 0)
        self.assertEqual(frag["extraction_runs"][0]["associated_agent"], ["agent:llm-qwen4"])
        self.assertEqual(frag["agents"][0]["version"], "a" * 40)
        self.assertEqual(len(be.calls), 1)

    def test_invalid_reply_is_repaired_with_validator_errors(self):
        w = workdir()
        be = FakeBackend([self.bad, self.good])
        res = L.Runner(args(), be).fragment(w, "qwen4", "P", [], {}, "pass_A", w / "extractions" / "10_design.json",
                                            "run:x", "x", "extract")
        self.assertEqual(res["problems"], 0)
        self.assertEqual(len(be.calls), 2)
        self.assertIn("made_up", be.calls[1]["prompt"])  # the error list went back to the model

    def test_retry_raises_temperature(self):
        w = workdir()
        be = FakeBackend([L.LLMError("cut off"), self.good])
        L.Runner(args(), be).ask("qwen4", "P", [], {}, "x", w / "llm" / "x.json")
        self.assertEqual([c["temperature"] for c in be.calls], L.TEMPERATURES[:2])

    def test_gives_up_after_attempts(self):
        w = workdir()
        be = FakeBackend([L.LLMError("a")] * 3)
        with self.assertRaises(L.LLMError):
            L.Runner(args(), be).ask("qwen4", "P", [], {}, "x", w / "llm" / "x.json")

    def test_values_inherit_the_parent_quote_holding_their_number(self):
        frag = {"results": [{"id": "R1", "evidence": [{"quote": "mean age 41.2 years"}, {"quote": "89 participants"}],
                             "values": [{"value": 89, "raw_text": "89 participants"}, {"value": 41.2},
                                        {"value": 7, "raw_text": "seven"}]}]}
        self.assertEqual(L.inherit_value_evidence(frag), 2)
        vals = frag["results"][0]["values"]
        self.assertEqual(vals[0]["evidence"][0]["quote"], "89 participants")
        self.assertEqual(vals[1]["evidence"][0]["quote"], "mean age 41.2 years")
        self.assertNotIn("evidence", vals[2])  # not located: left for the verifier to drop

    def test_pending_links_split_off_pass_e(self):
        d = {"claims": [], "pending_links": [{"claim": "C1"}]}
        self.assertEqual(L.pending_split(d), [{"claim": "C1"}])
        self.assertNotIn("pending_links", d)


class RangeTest(unittest.TestCase):
    def test_wrong_kind_reference_is_found(self):
        kg = {"groups": [{"id": "grp:a"}], "sample_sets": [{"id": "ss:all"}],
              "results": [{"id": "R1", "values": [{"id": "sv:1", "groups": ["grp:a", "ss:all"]}]}]}
        probs = L.range_problems(kg)
        self.assertEqual(len(probs), 1)
        self.assertIn("'ss:all' is a SampleSet", probs[0])


class ChecklistTest(unittest.TestCase):
    def test_one_record_per_item_with_computed_absences(self):
        w = workdir()
        (w / "extractions" / "02_components.json").write_text(json.dumps({"sections": [{"id": "sec:1"}]}))
        items = [{"checklist": "core", "id": "core:a", "text": "t"}, {"checklist": "core", "id": "core:b", "text": "u"}]
        reply = {"assessments": [
            {"item": "core:a", "verdict": "reported", "rationale": "r", "searched_sections": ["sec:1"],
             "evidence": [{"quote": "all 40 pots were analyzed"}], "confidence": 0.9},
            {"item": "core:b", "verdict": "not_reported", "rationale": "r", "searched_sections": ["sec:1"],
             "evidence": [], "confidence": 0.8}]}
        be = FakeBackend([reply])
        L.assess_checklists(args(chunk=40, chat="qwen4"), L.Runner(args(chunk=40), be), w, "B", [], {"items": items})
        recs = json.loads((w / "checks" / "checklists.json").read_text())["checklist_assessments"]
        self.assertEqual([r["id"] for r in recs], ["ca:core:a", "ca:core:b"])
        self.assertEqual([r["extraction_method"] for r in recs], ["text_stated", "computed"])
        sch = be.calls[0]["schema"]["properties"]["assessments"]
        self.assertEqual((sch["minItems"], sch["maxItems"]), (2, 2))

    def test_a_failing_chunk_is_split_and_the_rest_is_kept(self):
        w = workdir()
        (w / "extractions" / "02_components.json").write_text(json.dumps({"sections": [{"id": "sec:1"}]}))
        items = [{"checklist": "core", "id": f"core:{k}", "text": "t"} for k in "abc"]

        def ok(i):
            return {"item": f"core:{i}", "verdict": "not_reported", "rationale": "r", "searched_sections": ["sec:1"],
                    "evidence": [], "confidence": 0.5}
        bad = L.LLMError("bad reply")
        # chunk a-c fails 3x; split into a-b (ok) and c (fails 3x)
        be = FakeBackend([bad] * 3 + [{"assessments": [ok("a"), ok("b")]}] + [bad] * 3)
        failed = L.assess_checklists(args(chunk=40, chat="qwen4"), L.Runner(args(chunk=40), be), w, "B", [],
                                     {"items": items})
        self.assertEqual(failed, ["core:c"])
        recs = json.loads((w / "checks" / "checklists.json").read_text())["checklist_assessments"]
        self.assertEqual([r["id"] for r in recs], ["ca:core:a", "ca:core:b"])  # written despite the failure
        sizes = [len(c["schema"]["properties"]["assessments"]["items"]["properties"]["item"]["enum"]) for c in be.calls]
        self.assertEqual(sizes, [3, 3, 3, 2, 1, 1, 1])

    def test_items_a_reply_skips_are_asked_again(self):
        w = workdir()
        (w / "extractions" / "02_components.json").write_text(json.dumps({"sections": [{"id": "sec:1"}]}))
        items = [{"checklist": "core", "id": f"core:{k}", "text": "t"} for k in "abc"]

        def ok(i):
            return {"item": f"core:{i}", "verdict": "not_reported", "rationale": "r", "searched_sections": ["sec:1"],
                    "evidence": [], "confidence": 0.5}
        # first reply repeats a instead of answering c; c is then asked alone and answered
        be = FakeBackend([{"assessments": [ok("a"), ok("b"), ok("a")]}, {"assessments": [ok("c")]}])
        failed = L.assess_checklists(args(chunk=40, chat="qwen4"), L.Runner(args(chunk=40), be), w, "B", [],
                                     {"items": items})
        self.assertEqual(failed, [])
        recs = json.loads((w / "checks" / "checklists.json").read_text())["checklist_assessments"]
        self.assertEqual(sorted(r["id"] for r in recs), ["ca:core:a", "ca:core:b", "ca:core:c"])


class ReviewSplitTest(unittest.TestCase):
    def test_kg_parts_divide_records_and_share_metadata(self):
        kg = {"title": "t", "claims": [{"id": f"c{i}"} for i in range(3)], "findings": [{"id": "f0"}]}
        parts = L.kg_parts(kg, 2)
        self.assertEqual([L.kg_records(p) for p in parts], [2, 2])
        self.assertTrue(all(p["title"] == "t" for p in parts))
        self.assertEqual([r["id"] for p in parts for k in ("claims", "findings") for r in p.get(k, [])],
                         ["c0", "c1", "c2", "f0"])

    def run_review(self, replies):
        w = workdir()
        (w / "extractions" / "verified.json").write_text(json.dumps(
            {"claims": [{"id": f"cl:{i}", "statement": "s"} for i in range(3)]}))
        (w / "checks" / "_s1_checks.json").write_text(json.dumps({"items": [{"id": "s1marker-zq7"}]}))
        be = FakeBackend(replies)
        a = args(work=w, chat="gemma4", same_model=False)
        with mock.patch.object(L, "make_backend", return_value=be):
            rc = L.cmd_review(a)
        return w, be, rc

    def test_over_budget_review_is_split_until_each_part_fits(self):
        over = L.LLMError("too long", kind="input-over-budget")
        gap = {"section": "Methods", "missing": "m"}
        w, be, rc = self.run_review([over, {"operations": [{"op": "confirm", "target": "cl:0", "note": "n"}],
                                            "coverage_gaps": [gap]},
                                     {"operations": [{"op": "confirm", "target": "cl:2", "note": "n"}],
                                      "coverage_gaps": [gap]}])
        self.assertEqual(rc, 0)
        self.assertEqual(len(be.calls), 3)  # one try of the whole (no retries: retrying cannot fit it), two halves
        self.assertIn("s1marker-zq7", be.calls[1]["prompt"])      # SystemOne items go to the first part only
        self.assertNotIn("s1marker-zq7", be.calls[2]["prompt"])
        rev = json.loads((w / "checks" / "_review.json").read_text())
        self.assertEqual([o["target"] for o in rev["operations"]], ["cl:0", "cl:2"])
        self.assertEqual(rev["coverage_gaps"], [gap])  # deduplicated
        self.assertEqual(rev["reviewer"]["id"], "agent:judge")
        self.assertTrue((w / "llm" / "review.raw.part1.json").exists())

    def test_parts_merge_duplicates_and_route_s1_items(self):
        over = L.LLMError("too long", kind="input-over-budget")
        fin = {"op": "add_finding", "target": "", "note": "n", "record": {"id": "finding:r1", "label": "x"}}
        same = {"op": "confirm", "target": "cl:0", "note": "a"}
        w = workdir()
        (w / "extractions" / "verified.json").write_text(json.dumps(
            {"claims": [{"id": f"cl:{i}", "statement": "s"} for i in range(4)]}))
        (w / "checks" / "_s1_checks.json").write_text(json.dumps(
            {"counts": {"x": 2}, "strength": [{"claim": "cl:3", "tag": "zq-late"}, {"sentence": "zq-free"}]}))
        be = FakeBackend([over, {"operations": [same, fin]}, {"operations": [{**same, "note": "b"}, {**fin, "record": {"id": "finding:r1", "label": "y"}}]}])
        with mock.patch.object(L, "make_backend", return_value=be):
            self.assertEqual(L.cmd_review(args(work=w, chat="gemma4", same_model=False)), 0)
        p1, p2 = be.calls[1]["prompt"], be.calls[2]["prompt"]
        self.assertIn("zq-free", p1)       # names no record: first part
        self.assertNotIn("zq-late", p1)    # names cl:3, which is in the second part
        self.assertIn("zq-late", p2)
        self.assertNotIn("zq-free", p2)
        ops = json.loads((w / "checks" / "_review.json").read_text())["operations"]
        self.assertEqual([o["op"] for o in ops], ["confirm", "add_finding", "add_finding"])  # confirm once
        self.assertEqual([o["record"]["id"] for o in ops if o["op"] == "add_finding"], ["finding:r1", "finding:r1-p2"])

    def test_a_rerun_reuses_parts_already_answered(self):
        over = L.LLMError("too long", kind="input-over-budget")
        w = workdir()
        (w / "extractions" / "verified.json").write_text(json.dumps(
            {"claims": [{"id": f"cl:{i}", "statement": "s"} for i in range(2)]}))
        (w / "llm" / "review.raw.part1.json").write_text(json.dumps({"operations": [
            {"op": "confirm", "target": "cl:0", "note": "saved"}]}))
        be = FakeBackend([over, {"operations": [{"op": "confirm", "target": "cl:1", "note": "new"}]}])
        with mock.patch.object(L, "make_backend", return_value=be):
            self.assertEqual(L.cmd_review(args(work=w, chat="gemma4", same_model=False)), 0)
        self.assertEqual(len(be.calls), 2)  # the whole (over budget), then part 2 only
        ops = json.loads((w / "checks" / "_review.json").read_text())["operations"]
        self.assertEqual([o["target"] for o in ops], ["cl:0", "cl:1"])

    def test_other_failures_are_not_split(self):
        bad = L.LLMError("loop", kind="finish-length")
        with self.assertRaises(L.LLMError):
            self.run_review([bad] * 3)


class ReviewSchemaTest(unittest.TestCase):
    def test_free_text_is_length_capped(self):
        # a constrained model looping inside a string must be forced to close it
        sch = L.review_schema()
        op = sch["properties"]["operations"]["items"]["properties"]
        for k in ("target", "note", "slot", "value"):
            self.assertIn("maxLength", op[k], k)
        gap = sch["properties"]["coverage_gaps"]["items"]["properties"]
        self.assertTrue(all("maxLength" in gap[k] for k in ("section", "missing")))

    def test_strings_inside_records_are_capped_too(self):
        sch = L.review_schema()
        fin = sch["$defs"]["Finding"]["properties"]
        self.assertIn("maxLength", fin["suggested_verification"])  # seen looping there
        self.assertNotIn("maxLength", sch["properties"]["operations"]["items"]["properties"]["op"])  # enums left alone

        def strings(n, out):
            if isinstance(n, dict):
                t = n.get("type")
                if (t == "string" or (isinstance(t, list) and "string" in t)) and not any(
                        k in n for k in ("enum", "pattern", "const", "format")):
                    out.append(n)
                for v in n.values():
                    strings(v, out)
            elif isinstance(n, list):
                for v in n:
                    strings(v, out)
            return out
        self.assertTrue(all("maxLength" in n for n in strings(sch, [])))


class S1Test(unittest.TestCase):
    def test_records_and_missed_claim_candidates(self):
        w = workdir()
        (w / "extractions" / "verified.json").write_text(json.dumps({
            "claims": [{"id": "C1", "statement_text": "X improves Y", "claim_origin": "this_study", "claim_strength": "causal", "hedged": False,
                        "claim_location": "abstract", "evidence": [{"quote": "We show that X improves Y."}]}],
            "results": [{"id": "R1", "label": "r", "values": [{"raw_text": "p < .01"}], "evidence": [{"quote": "q"}]}],
            "evidence_links": [{"id": "link:1", "link_subject": "R1", "link_object": "C1",
                                "link_relation": "supports"}]}))
        (w / "parsed" / "document.json").write_text(json.dumps({"blocks": [
            {"block_id": "b1", "version": "dv:jats", "kind": "paragraph", "section_path": "Discussion",
             "text": "We show that X improves Y. Our results suggest that Z may predict W in older adults."}]}))
        recs, meta = L.s1_records(w)
        ids = [r["id"] for r in recs]
        self.assertIn("claim:C1", ids)
        self.assertIn("link:link:1", ids)
        cands = [m for k, m in meta.items() if k.startswith("cand:")]
        self.assertEqual(len(cands), 1)  # the covered sentence is not a candidate
        self.assertIn("may", cands[0]["hedge_words"])
        claim = next(r for r in recs if r["id"] == "claim:C1")
        self.assertEqual(set(claim["questions"]), {"strength", "hedged", "support", "origin"})
        self.assertEqual(set(claim["questions"]["strength"]["criteria"]), set(L.enum_values("ClaimStrength")))

    def test_answer_shapes_from_systemone(self):
        ans = {"strength": {"type": "choice", "choice": "b", "probabilities": {"a": 0.3, "b": 0.7}},
               "hedged": {"type": "noul", "noul": 0.81}}
        self.assertEqual(L.top(L.p_of(ans, "strength")), ("b", 0.7))
        self.assertEqual(L.p_of(ans, "hedged"), 0.81)

    def test_top_option(self):
        self.assertEqual(L.top({"a": 0.2, "b": 0.8}), ("b", 0.8))
        self.assertEqual(L.top(None), (None, None))


class OpenAILayoutTest(unittest.TestCase):
    """The OpenAI-compatible request: files first (text inline, images as data URIs), the instructions last."""

    def test_files_then_prompt_and_images_sent(self):
        with tempfile.TemporaryDirectory() as td:
            md, png = Path(td) / "fulltext.md", Path(td) / "fig1.png"
            md.write_text("paper body")
            png.write_bytes(b"\x89PNG\r\n\x1a\n")
            sent = {}

            class Reply:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return json.dumps({"model": "m", "choices": [{"finish_reason": "stop",
                                                                  "message": {"content": "{\"ok\": true}"}}]}).encode()

            def fake_open(req, timeout=None):
                sent.update(json.loads(req.data))
                return Reply()

            be = L.OpenAIBackend("http://127.0.0.1:9/v1")
            with mock.patch("urllib.request.urlopen", fake_open):
                be.chat_json("m", "INSTRUCTIONS", [md, png], {"type": "object"}, "x", Path(td) / "out.json", 100, 0.1, True)
            parts = sent["messages"][0]["content"]
            self.assertEqual([p["type"] for p in parts], ["text", "image_url", "text"])
            self.assertIn("paper body", parts[0]["text"])
            self.assertTrue(parts[1]["image_url"]["url"].startswith("data:image/png;base64,"))
            self.assertEqual(parts[-1]["text"], "INSTRUCTIONS")


    def test_images_refused_retry_text_only(self):
        import urllib.error
        with tempfile.TemporaryDirectory() as td:
            md, png = Path(td) / "fulltext.md", Path(td) / "fig1.png"
            md.write_text("paper body")
            png.write_bytes(b"\x89PNG\r\n\x1a\n")
            calls = []

            class Reply:
                def __enter__(self):
                    return self

                def __exit__(self, *a):
                    return False

                def read(self):
                    return json.dumps({"choices": [{"finish_reason": "stop", "message": {"content": "{}"}}]}).encode()

            def fake_open(req, timeout=None):
                body = json.loads(req.data)
                calls.append([p["type"] for p in body["messages"][0]["content"]])
                if any(t == "image_url" for t in calls[-1]):
                    raise urllib.error.HTTPError(req.full_url, 400, "bad", {}, None)
                return Reply()

            with mock.patch("urllib.request.urlopen", fake_open):
                L.OpenAIBackend("http://127.0.0.1:9/v1").chat_json("m", "P", [md, png], {"type": "object"}, "x",
                                                                   Path(td) / "o.json", 10, 0.1, False)
            self.assertEqual(calls, [["text", "image_url", "text"], ["text", "text"]])


class FigurePassTest(unittest.TestCase):
    """Pass F reads each figure image in its own request and writes extractions/45_figures.json."""

    def setUp(self):
        from PIL import Image
        self.w = workdir()
        figs = []
        for k in (1, 2):
            img = self.w / "parsed" / "figures" / f"fig{k}.png"
            img.parent.mkdir(parents=True, exist_ok=True)
            Image.new("RGB", (40, 30), "white").save(img)
            figs.append({"id": f"fig{k}", "figure_label": f"Figure {k}", "caption": f"Figure {k}. Pots.",
                         "page": k, "image_path": f"parsed/figures/fig{k}.png", "extraction_method": "caption_stated"})
        (self.w / "extractions" / "02_components.json").write_text(json.dumps({"figures": figs}))

    def reply(self, fid):
        return {"figures": [{"id": fid, "label": fid, "extraction_method": "figure_read",
                             "evidence": [{"figure": fid, "page": 1, "quote": "Pots."}],
                             "panels": [{"id": f"{fid}:A", "panel_label": "A", "plot_type": "bar",
                                         "extraction_method": "figure_read"}]}], "results": []}

    def test_one_request_per_figure_with_its_image(self):
        class Seeing(FakeBackend):
            sees_images = True

            def chat_json(self, model, prompt, files, schema, *rest):
                self.files = getattr(self, "files", []) + [[Path(f).name for f in files]]
                return super().chat_json(model, prompt, files, schema, *rest)

        be = Seeing([self.reply("fig1"), self.reply("fig2")])
        runner = L.Runner(args(chat="m", repair=0, figures=-1, concurrency=1), be)
        out = L.figure_pass(runner.a, runner, self.w, {})
        frag = json.loads((self.w / "extractions" / "45_figures.json").read_text())
        self.assertEqual(sorted(f["id"] for f in frag["figures"]), ["fig1", "fig2"])
        self.assertEqual((out["panels"], out["problems"]), (2, 0))
        self.assertEqual([fs[-1] for fs in be.files], ["fig1.png", "fig2.png"])  # each request: its own image
        self.assertEqual(be.calls[0]["schema"]["$defs"]["Figure"]["properties"]["id"]["enum"], ["fig1"])

    def test_backend_without_images_reads_none_and_says_so(self):
        be = FakeBackend([])
        runner = L.Runner(args(chat="m", repair=0, figures=-1, concurrency=1), be)
        out = L.figure_pass(runner.a, runner, self.w, {})
        self.assertEqual((out["unread"], be.calls), (2, []))
        self.assertEqual(json.loads((self.w / "extractions" / "45_figures.json").read_text()), {})

    def test_pass_d_reads_only_images_pass_f_does_not_cover(self):
        from PIL import Image
        self.assertEqual(L.d_images(args(figures=-1, figure_pass=True), self.w), [])
        self.assertEqual(len(L.d_images(args(figures=-1, figure_pass=False), self.w)), 2)
        page = self.w / "supp" / "s1_p1.png"
        page.parent.mkdir(parents=True, exist_ok=True)
        Image.new("RGB", (20, 20), "white").save(page)
        (self.w / "parsed" / "supplements.json").write_text(json.dumps({"supplements": [
            {"status": "image", "pages": [{"path": "supp/s1_p1.png"}]}]}))
        self.assertEqual([p.name for p in L.d_images(args(figures=-1, figure_pass=True), self.w)], ["s1_p1.png"])

    def test_figures_zero_still_writes_the_fragment(self):
        be = FakeBackend([])
        runner = L.Runner(args(chat="m", repair=0, figures=0, concurrency=1, sees=True), be)
        be.sees_images = True
        out = L.figure_pass(runner.a, runner, self.w, {})
        self.assertEqual((out["unread"], be.calls), (2, []))
        self.assertEqual(json.loads((self.w / "extractions" / "45_figures.json").read_text()), {})

    def test_schema_leaves_component_slots_alone(self):
        props = L.figure_schema("fig1")["$defs"]["Figure"]["properties"]
        self.assertFalse({"caption", "page", "image_path", "figure_label", "label"} & set(props))
        self.assertIn("panels", props)

    def test_schema_offers_values_only_numeric_tiers(self):
        # a qualitative trend or description has no number: it is a Result statement, never a value (refs #192)
        defs = L.figure_schema("fig1")["$defs"]
        self.assertEqual(defs["StatisticValue"]["properties"]["reading_tier"]["enum"],
                         ["printed_annotation", "digitized_value"])
        # the panel tiers on their own: follow the items' $ref, if any, to the enum a panel may use
        items = defs["FigurePanel"]["properties"]["reading_tiers"]["items"]
        if "$ref" in items:
            items = defs[items["$ref"].rsplit("/", 1)[-1]]
        self.assertTrue({"qualitative_trend", "descriptive"} <= set(items["enum"]), items)
        self.assertIn("reading tier `descriptive` (in the panel's reading_tiers)", inspect.getsource(L.figure_pass))
        prompt = (SKILL / "prompts" / "read_figure.md").read_text()
        self.assertIn("never a StatisticValue", prompt)
        self.assertNotIn("| omit | omit |", prompt)

    def test_resume_of_d_alone_keeps_figures_with_done_f(self):
        from pkglib import mark_pass
        a = args(figures=-1)
        self.assertEqual(L.figure_flags(a, self.w, ["D"]), (True, True))
        mark_pass(self.w, "F", "done")
        (self.w / "extractions" / "45_figures.json").write_text("{}")  # done, but nothing read: redo
        self.assertEqual(L.figure_flags(a, self.w, ["D"]), (True, True))
        (self.w / "extractions" / "45_figures.json").write_text(json.dumps(self.reply("fig1")))
        self.assertEqual(L.figure_flags(a, self.w, ["D"]), (True, False))  # D still leaves figures to F
        self.assertEqual(L.figure_flags(args(figures=0), self.w, ["D"]), (False, False))
        self.assertEqual(L.figure_flags(a, self.w, ["F"]), (True, True))

    def test_failed_figure_costs_only_that_figure(self):
        class Flaky(FakeBackend):
            sees_images = True

            def chat_json(self, model, prompt, files, schema, *rest):
                if any(Path(f).name == "fig1.png" for f in files):
                    raise OSError("unreadable image")
                return super().chat_json(model, prompt, files, schema, *rest)

        runner = L.Runner(args(chat="m", repair=0, figures=-1, concurrency=2), Flaky([self.reply("fig2")]))
        out = L.figure_pass(runner.a, runner, self.w, {})
        self.assertEqual((out["read"], out["panels"]), (1, 1))
        self.assertIn("fig1", out["error"])


if __name__ == "__main__":
    unittest.main()
