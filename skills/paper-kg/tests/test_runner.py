"""Tests for claim origin (this study vs earlier work) and the standalone runner with its two backends.

Both backends are mocked: the orcd path through a fake executor and local_llm's Backend interface, the remote
path through a stand-in for the `anthropic` SDK. No network, no model server, no real paper.
Run: python -m unittest tests.test_runner   (from the skill directory)
"""
from __future__ import annotations

import argparse
import copy
import inspect
import json
import os
import re
import sys
import tempfile
import types
import unittest
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import claim_refs  # noqa: E402
import local_llm as L  # noqa: E402
import paperkg  # noqa: E402
from test_local_llm import args, workdir  # noqa: E402

try:
    import pyshacl  # noqa: F401
    HAVE_SHACL = True
except ImportError:  # pragma: no cover
    HAVE_SHACL = False

MODEL_NAME_RE = re.compile(r"claude-|gpt-|qwen|gemma|llama|mistral|clef|clairic|sonnet|opus|haiku", re.I)


def no_confidential():
    return mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": "", "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL": ""})


# --------------------------------------------------------------------------- claim origin
class ClaimOriginSchemaTest(unittest.TestCase):
    def test_schema_requires_claim_origin(self):
        claim = L.DEFS["Claim"]
        self.assertIn("claim_origin", claim["properties"])
        self.assertIn("claim_origin", claim.get("required", []))
        self.assertIn("cites_references", claim["properties"])
        self.assertEqual(L.enum_values("ClaimOrigin"), ["this_study", "prior_literature", "mixed", "speculative"])


class ClaimRefsTest(unittest.TestCase):
    def kg(self, origin="prior_literature", quote="Earlier work found faster responses"):
        refs = [{"id": "ref1", "ref_number": "1", "raw_text": "Smith J. Responses. J Exp. 2019;1:1."},
                {"id": "ref2", "ref_number": "2", "raw_text": "Lee K, Park S. Timing. J Exp. 2020;2:2.", "year": 2020},
                {"id": "ref3", "ref_number": "3", "raw_text": "Other A. Things. 2021."},
                {"id": "ref4", "ref_number": "4", "raw_text": "Other B. More things. 2021."}]
        claim = {"id": "C1", "claim_origin": origin, "statement_text": "x",
                 "evidence": [{"block_id": "jats:b1", "quote": quote}]}
        return {"references": refs, "claims": [claim]}

    def doc(self, text):
        return {"blocks": [{"block_id": "jats:b1", "text": text}]}

    def test_numbered_markers_after_the_quote(self):
        kg = self.kg()
        n = claim_refs.link_claim_references(kg, self.doc("Earlier work found faster responses [1, 3-4]. We did not."))
        self.assertEqual(n, 1)
        self.assertEqual(kg["claims"][0]["cites_references"], ["ref1", "ref3", "ref4"])

    def test_author_year_unique_match_only(self):
        kg = self.kg()
        claim_refs.link_claim_references(kg, self.doc("Earlier work found faster responses (Lee and Park, 2020)."))
        self.assertEqual(kg["claims"][0]["cites_references"], ["ref2"])
        kg = self.kg()  # "Other, 2021" matches two references: nothing is linked
        claim_refs.link_claim_references(kg, self.doc("Earlier work found faster responses (Other, 2021)."))
        self.assertNotIn("cites_references", kg["claims"][0])

    def test_this_study_claims_and_statistics_are_left_alone(self):
        kg = self.kg(origin="this_study")
        self.assertEqual(claim_refs.link_claim_references(kg, self.doc("Earlier work found faster responses [1].")), 0)
        kg = self.kg()  # a parenthesized lone number is a count, not a citation
        claim_refs.link_claim_references(kg, self.doc("Earlier work found faster responses (12) in mice."))
        self.assertNotIn("cites_references", kg["claims"][0])

    def test_existing_cites_are_kept(self):
        kg = self.kg()
        kg["claims"][0]["cites_references"] = ["ref2"]
        claim_refs.link_claim_references(kg, self.doc("Earlier work found faster responses [1]."))
        self.assertEqual(kg["claims"][0]["cites_references"], ["ref2"])


@unittest.skipUnless(HAVE_SHACL, "pyshacl not installed")
class ClaimOriginShapesTest(unittest.TestCase):
    def kg(self, **claim):
        from test_schema_shapes import EXAMPLE
        kg = copy.deepcopy(EXAMPLE)
        kg["claims"].append({"id": "C9", "label": "earlier work", "statement_text": "Earlier work found X.",
                             "extraction_method": "text_stated", "generated_by": "run:extract",
                             "evidence": [{"quote": "earlier work found", "page": 1, "source_version": "dv:pdf",
                                           "verification": "verified_exact"}], **claim})
        return kg

    def rules(self, kg):
        from test_schema_shapes import build_and_validate
        probs, rep = build_and_validate(kg)
        self.assertEqual(probs, [])
        return json.dumps(rep["violations_by_rule"]), rep

    def test_example_conforms(self):
        rules, rep = self.rules(self.kg(claim_origin="speculative"))
        self.assertTrue(rep["conforms"], rules)

    def test_unlinked_this_study_claim_violates_i21(self):
        rules, _ = self.rules(self.kg(claim_origin="this_study"))
        self.assertIn("I21", rules)

    def test_literature_claim_needs_reference_or_rationale(self):
        rules, _ = self.rules(self.kg(claim_origin="prior_literature"))
        self.assertIn("I22", rules)
        rules, rep = self.rules(self.kg(claim_origin="prior_literature", rationale="no marker in the sentence"))
        self.assertNotIn("I22", rules)


class ClaimOriginReportTest(unittest.TestCase):
    def test_report_tables_and_s1_questions(self):
        import render_report
        self.assertEqual(render_report.origin_counts([{"claim_origin": "this_study"}, {"claim_origin": "mixed"},
                                                      {"claim_origin": None}]),
                         " (1 this study, 1 mixed, 1 without origin)")
        w = workdir()
        kg = {"claims": [{"id": "C1", "statement_text": "we found x", "claim_origin": "this_study",
                          "evidence": [{"quote": "q"}]},
                         {"id": "C2", "statement_text": "earlier work found y", "claim_origin": "prior_literature",
                          "evidence": [{"quote": "q2"}]}],
              "results": [{"id": "R1", "label": "r", "evidence": [{"quote": "q3"}]}],
              "evidence_links": [{"id": "l1", "link_subject": "R1", "link_relation": "supports", "link_object": "C1"},
                                 {"id": "l2", "link_subject": "R1", "link_relation": "supports", "link_object": "C2"}]}
        (w / "extractions" / "verified.json").write_text(json.dumps(kg))
        recs, meta = L.s1_records(w)
        by = {r["id"]: r for r in recs}
        self.assertIn("origin", by["claim:C1"]["questions"])
        self.assertIn("support", by["claim:C1"]["questions"])
        self.assertNotIn("support", by["claim:C2"]["questions"])  # earlier work is not judged by this paper's results
        self.assertEqual(meta["claim:C2"]["origin"], "prior_literature")


class ClaimOriginCompareTest(unittest.TestCase):
    def test_agreement_per_origin(self):
        import subprocess
        runs = []
        for k, origin in ((1, "this_study"), (2, "this_study"), (3, "prior_literature")):
            w = workdir().parent / f"R{k}"
            (w / "extractions").mkdir(parents=True)
            ev = [{"block_id": "jats:b1", "char_start": 0, "char_end": 20, "quote": "q"}]
            (w / "extractions" / "verified.json").write_text(json.dumps(
                {"claims": [{"id": "C1", "claim_origin": origin, "evidence": ev}]}))
            runs.append(w)
        r = subprocess.run([sys.executable, str(SCRIPTS / "compare_runs.py"), *map(str, runs), "--label-by", "name"],
                           capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("| claims:this_study |", r.stdout)
        self.assertIn("| claims:prior_literature |", r.stdout)
        row = next(ln for ln in r.stdout.splitlines() if ln.startswith("| claim origin, same on matched claims"))
        self.assertIn("0.33 [0.00-1.00]", row)  # R1-R2 agree, R1-R3 and R2-R3 do not


# --------------------------------------------------------------------------- remote backend (mocked SDK)
class FakeAnthropic(types.ModuleType):
    """Stand-in for the `anthropic` package: records requests, returns scripted messages."""

    def __init__(self, replies):
        super().__init__("anthropic")
        self.replies, self.requests = list(replies), []

        class APIStatusError(Exception):
            status_code = 500

        class BadRequestError(APIStatusError):
            status_code = 400

        class APIConnectionError(Exception):
            pass

        self.APIStatusError, self.BadRequestError, self.APIConnectionError = APIStatusError, BadRequestError, \
            APIConnectionError
        fake = self

        class Stream:
            def __init__(self, kw):
                fake.requests.append(kw)

            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def get_final_message(self):
                r = fake.replies.pop(0)
                if isinstance(r, Exception):
                    raise r
                stop, text = r
                return types.SimpleNamespace(stop_reason=stop, model="served-model",
                                             content=[types.SimpleNamespace(type="text", text=text)],
                                             usage=types.SimpleNamespace(input_tokens=10, output_tokens=5,
                                                                         cache_read_input_tokens=0))

        class Client:
            def __init__(self, **kw):
                self.messages = types.SimpleNamespace(stream=lambda **kw: Stream(kw))

        self.Anthropic = Client


def fake_sdk(replies):
    sdk = FakeAnthropic(replies)
    return sdk, mock.patch.dict(sys.modules, {"anthropic": sdk})


class AnthropicBackendTest(unittest.TestCase):
    def test_structured_request_files_and_no_temperature(self):
        w = workdir()
        img = w / "parsed" / "fig1.png"
        img.write_bytes(b"\x89PNG fake")
        sdk, patch = fake_sdk([("end_turn", json.dumps({"x": 1}))])
        with patch:
            b = L.AnthropicBackend()
            schema = {"type": "object", "properties": {"x": {"type": "integer", "minimum": 0}}, "required": ["x"]}
            data = b.chat_json("named-model", "PROMPT", [w / "parsed" / "fulltext.md", img], schema, "t",
                               w / "llm" / "o.json", 1000, 0.3, True)
        self.assertEqual(data, {"x": 1})
        kw = sdk.requests[0]
        self.assertEqual(kw["model"], "named-model")
        self.assertNotIn("temperature", kw)
        fmt = kw["output_config"]["format"]
        self.assertEqual(fmt["type"], "json_schema")
        self.assertFalse(fmt["schema"]["additionalProperties"])
        self.assertNotIn("minimum", json.dumps(fmt["schema"]))
        blocks = kw["messages"][0]["content"]
        self.assertEqual([x["type"] for x in blocks], ["text", "image", "text"])
        self.assertIn("cache_control", blocks[1])
        self.assertEqual(blocks[-1]["text"], "PROMPT")
        self.assertEqual(kw["thinking"], {"type": "adaptive"})
        self.assertEqual(b.provenance("named-model", None)["server_model"], "served-model")

    def test_refusal_and_truncation_are_errors(self):
        w = workdir()
        sdk, patch = fake_sdk([("refusal", ""), ("max_tokens", "{")])
        with patch:
            b = L.AnthropicBackend()
            for _ in range(2):
                with self.assertRaises(L.LLMError):
                    b.chat_json("m", "p", [], {"type": "object", "properties": {}}, "t", w / "llm" / "o.json",
                                10, 0, False)

    def test_open_schema_falls_back_to_plain_json(self):
        self.assertIsNone(L.strict_schema({"type": "object", "additionalProperties": True}))
        w = workdir()
        sdk, patch = fake_sdk([("end_turn", "```json\n{\"k\": \"v\"}\n```")])
        with patch:
            data = L.AnthropicBackend().chat_json("m", "p", [], {"type": "object", "additionalProperties": True},
                                                  "t", w / "llm" / "o.json", 10, 0, False)
        self.assertEqual(data, {"k": "v"})
        self.assertNotIn("output_config", sdk.requests[0])
        self.assertIn("JSON Schema", sdk.requests[0]["messages"][0]["content"][-1]["text"])

    def test_same_pass_code_runs_over_the_remote_backend(self):
        """Runner.fragment (the code every pass uses) over the mocked remote backend: stamped, validated."""
        w = workdir()
        reply = {"claims": [{"id": "C1", "label": "c", "statement_text": "all 40 pots were analyzed",
                             "claim_origin": "this_study", "extraction_method": "text_stated", "confidence": 0.9,
                             "evidence": [{"quote": "all 40 pots were analyzed", "source_version": "dv:jats"}]}]}
        sdk, patch = fake_sdk([("end_turn", json.dumps(reply))])
        with patch:
            runner = L.Runner(args(work=w, repair=0), L.AnthropicBackend())
            res = runner.fragment(w, "named-model", "P", [w / "parsed" / "fulltext.md"], L.sub_schema(["claims"]),
                                  "pass_E", w / "extractions" / "50_argument.json", "run:x", "x", "extract")
        frag = json.loads((w / "extractions" / "50_argument.json").read_text())
        self.assertEqual(res["records"], 1)
        self.assertEqual(frag["agents"][0]["label"], "named-model (anthropic)")
        self.assertEqual(frag["claims"][0]["claim_origin"], "this_study")


class BackendSelectionTest(unittest.TestCase):
    def ns(self, **kw):
        base = dict(backend="anthropic", base_url=None, orcd_llm=None, cmd="flow", local_default="local-alias",
                    chat=None)
        base.update(kw)
        return argparse.Namespace(**base)

    def test_confidential_refuses_remote_unless_overridden(self):
        sdk, patch = fake_sdk([])
        with patch, mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": "1", "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL": ""}):
            with self.assertRaises(SystemExit) as e:
                L.make_backend(self.ns())
            self.assertIn("confidential", str(e.exception))
            os.environ["PAPERKG_ALLOW_REMOTE_CONFIDENTIAL"] = "1"
            self.assertIsInstance(L.make_backend(self.ns()), L.AnthropicBackend)

    def test_remote_model_must_be_named(self):
        with mock.patch.dict(os.environ, {"PAPERKG_CHAT_MODEL": ""}):
            with self.assertRaises(SystemExit):
                L.resolve_model(self.ns())
            os.environ["PAPERKG_CHAT_MODEL"] = "from-env"
            a = self.ns()
            L.resolve_model(a)
            self.assertEqual(a.chat, "from-env")
        with mock.patch.dict(os.environ, {"PAPERKG_CHAT_MODEL": ""}):
            a = self.ns(backend="orcd")
            L.resolve_model(a)
            self.assertEqual(a.chat, "local-alias")  # the local backends keep their alias default


# --------------------------------------------------------------------------- runner
class RunnerInputTest(unittest.TestCase):
    def test_classify_input(self):
        self.assertEqual(paperkg.classify_input("PMID12345678"), ("pmid", "12345678"))
        self.assertEqual(paperkg.classify_input("12345678"), ("pmid", "12345678"))
        self.assertEqual(paperkg.classify_input("pmc123"), ("pmcid", "PMC123"))
        self.assertEqual(paperkg.classify_input("https://doi.org/10.1234/abc.5"), ("doi", "10.1234/abc.5"))
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(paperkg.classify_input(d)[0], "work")
        with self.assertRaises(SystemExit):
            paperkg.classify_input("not an id")

    def test_models_from_flag_or_env_never_defaulted(self):
        env = {k: "" for k in paperkg.MODEL_ENV.values()}
        with mock.patch.dict(os.environ, env):
            with self.assertRaises(SystemExit) as e:
                paperkg.parse_models(None)
            self.assertIn("no default model", str(e.exception))
            self.assertEqual(paperkg.parse_models("m1"), {"chat": "m1"})
            self.assertEqual(paperkg.parse_models("chat=a,review=b"), {"chat": "a", "review": "b"})
            os.environ["PAPERKG_DECIDER_MODEL"] = "d"
            self.assertEqual(paperkg.parse_models("a")["decider"], "d")

    def test_no_model_identifier_in_runner_or_remote_backend(self):
        src = (SCRIPTS / "paperkg.py").read_text() + inspect.getsource(L.AnthropicBackend)
        self.assertIsNone(MODEL_NAME_RE.search(src), MODEL_NAME_RE.search(src))

    def test_confidential_refuses_remote(self):
        a = paperkg.build_parser().parse_args(["run", "PMID1", "--backend", "remote", "--confidential",
                                               "--models", "m"])
        with mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": "", "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL": ""}):
            with self.assertRaises(SystemExit) as e:
                paperkg.check_confidential(a)
            self.assertIn("refused", str(e.exception))
            a.allow_remote_confidential = True
            paperkg.check_confidential(a)
            self.assertEqual(os.environ["PAPERKG_ALLOW_REMOTE_CONFIDENTIAL"], "1")


class FakeExec:
    """Plays the pipeline's scripts: records each command, can fail a step or leave a flow pass failed."""

    def __init__(self, w: Path, fail: str | None = None, flow_fails_once: str | None = None):
        self.w, self.fail, self.flow_fails_once, self.calls = w, fail, flow_fails_once, []

    def __call__(self, argv):
        name = Path(argv[1]).name
        verbs = {"classify", "flow", "verify", "gap", "requote", "s1check", "assess", "audit", "review", "ingest"}
        sub = next((x for x in argv[2:] if x in verbs), "")
        key = f"{name}:{sub}"
        self.calls.append((key, argv))
        if self.fail and self.fail in key:
            return 1
        if key == "local_llm.py:flow":
            from pkglib import mark_pass
            passes = argv[argv.index("--passes") + 1].split(",")
            for p in passes:
                bad = p == self.flow_fails_once
                mark_pass(self.w, p, "failed" if bad else "done")
            if self.flow_fails_once in passes:
                self.flow_fails_once = None
                return 1
        if key == "local_llm.py:classify":
            (self.w / "extractions" / "profile.json").write_text(json.dumps({"status": "confirmed"}))
        if key == "run.py:audit":
            return 3  # graph does not conform: the run goes on
        return 0

    def keys(self):
        return [k for k, _ in self.calls]


def run_args(w, *extra):
    return paperkg.build_parser().parse_args(["run", str(w), "--models", "chat=m-chat", *extra])


class RunnerPipelineTest(unittest.TestCase):
    def setUp(self):
        self.w = workdir()
        (self.w / "state.json").write_text(json.dumps({"stages": {}}))

    def test_full_run_with_orcd_backend(self):
        ex = FakeExec(self.w)
        with no_confidential():
            rc = paperkg.cmd_run(run_args(self.w, "--orcd-llm", "/x/orcd_llm.py"), execute=ex)
        self.assertEqual(rc, 0)
        keys = ex.keys()
        self.assertEqual(keys[:3], ["local_llm.py:classify", "local_llm.py:flow", "run.py:verify"])
        self.assertIn("local_llm.py:assess", keys)
        self.assertEqual(keys.count("run.py:audit"), 2)
        review = next(argv for k, argv in ex.calls if k == "local_llm.py:review")
        self.assertIn("--same-model", review)  # no review model named: declared self-review
        self.assertIn("--orcd-llm", review)
        st = json.loads((self.w / "runner.json").read_text())
        self.assertEqual(st["steps"]["s1check"]["status"], "skipped")  # no decider named
        self.assertEqual(st["steps"]["entities"]["status"], "skipped")
        self.assertEqual(st["steps"]["final"]["status"], "done")
        # a second call does nothing: every step is done
        ex2 = FakeExec(self.w)
        with no_confidential():
            paperkg.cmd_run(run_args(self.w), execute=ex2)
        self.assertEqual(ex2.calls, [])

    def test_failed_step_resumes_there(self):
        ex = FakeExec(self.w, fail="local_llm.py:assess")
        with no_confidential():
            self.assertEqual(paperkg.cmd_run(run_args(self.w), execute=ex), 1)
        st = json.loads((self.w / "runner.json").read_text())
        self.assertEqual(st["steps"]["assess"]["status"], "failed")
        ex2 = FakeExec(self.w)
        with no_confidential():
            self.assertEqual(paperkg.cmd_run(run_args(self.w), execute=ex2), 0)
        self.assertEqual(ex2.keys()[0], "local_llm.py:assess")
        self.assertNotIn("local_llm.py:flow", ex2.keys())

    def test_failed_pass_finishes_then_reruns_only_that_pass(self):
        ex = FakeExec(self.w, flow_fails_once="D")
        with no_confidential():
            self.assertEqual(paperkg.cmd_run(run_args(self.w), execute=ex), 0)
        st = json.loads((self.w / "runner.json").read_text())
        self.assertEqual(st["steps"]["flow"]["status"], "partial")
        self.assertTrue(st["partial"])
        self.assertIn("run.py:audit", ex.keys())  # the report is still written
        ex2 = FakeExec(self.w)
        with no_confidential():
            paperkg.cmd_run(run_args(self.w), execute=ex2)
        flow = next(argv for k, argv in ex2.calls if k == "local_llm.py:flow")
        self.assertEqual(flow[flow.index("--passes") + 1], "D")
        self.assertIn("run.py:verify", ex2.keys())  # everything after the reopened step reruns
        self.assertEqual(json.loads((self.w / "runner.json").read_text())["steps"]["flow"]["status"], "done")

    def test_remote_backend_and_decider(self):
        ex = FakeExec(self.w)
        with no_confidential():
            paperkg.cmd_run(run_args(self.w, "--backend", "remote", "--models", "chat=a,review=b,decider=c"),
                            execute=ex)
        flow = next(argv for k, argv in ex.calls if k == "local_llm.py:flow")
        self.assertEqual(flow[flow.index("--backend") + 1], "anthropic")
        self.assertEqual(flow[flow.index("--chat") + 1], "a")
        review = next(argv for k, argv in ex.calls if k == "local_llm.py:review")
        self.assertEqual(review[review.index("--chat") + 1], "b")
        self.assertNotIn("--same-model", review)
        self.assertNotIn("local_llm.py:s1check", ex.keys())  # SystemOne deciders are on orcd only

    def test_repeat_clones_after_classify_and_compares(self):
        ex = FakeExec(self.w)
        with no_confidential():
            self.assertEqual(paperkg.cmd_run(run_args(self.w, "--repeat", "2"), execute=ex), 0)
        self.assertEqual(ex.keys().count("local_llm.py:classify"), 1)
        self.assertEqual(ex.keys().count("local_llm.py:flow"), 2)
        self.assertTrue((self.w.parent / "P1.r2" / "extractions" / "profile.json").is_file())
        cmp_ = next(argv for k, argv in ex.calls if k.startswith("compare_runs.py"))
        self.assertIn("--label-by", cmp_)


if __name__ == "__main__":
    unittest.main()
