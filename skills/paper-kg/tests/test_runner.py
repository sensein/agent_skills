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
from pkglib import normalize_text  # noqa: E402
from test_local_llm import FakeBackend, args, workdir  # noqa: E402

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
    STYLE = {"block_id": "intro", "text": "Background [1]. More [2]. Even more [3, 4]."}  # the paper uses brackets

    def kg(self, origin="prior_literature", quote="Earlier work found faster responses", verification="verified_exact",
           n_refs=4):
        refs = [{"id": "ref1", "ref_number": "1", "raw_text": "Smith J. Responses. J Exp. 2019;1:1."},
                {"id": "ref2", "ref_number": "2", "raw_text": "Lee K, Park S. Timing. J Exp. 2020;2:2.", "year": 2020},
                {"id": "ref3", "ref_number": "3", "raw_text": "Other A. Things. 2021."},
                {"id": "ref4", "ref_number": "4", "raw_text": "Other B. More things. 2021."}]
        refs += [{"id": f"ref{i}", "ref_number": str(i), "raw_text": f"Author{i} X. T. J. 2000."} for i in range(5, n_refs + 1)]
        claim = {"id": "C1", "claim_origin": origin, "statement_text": "x",
                 "evidence": [{"block_id": "b1", "quote": quote, "verification": verification}]}
        return {"references": refs, "claims": [claim]}

    def doc(self, text, style=True):
        return {"blocks": ([self.STYLE] if style else []) + [{"block_id": "b1", "text": text}]}

    def link(self, kg, text, style=True, jats=None):
        return claim_refs.link_claim_references(kg, self.doc(text, style), jats)

    def cites(self, kg):
        return kg["claims"][0].get("cites_references")

    def test_numbered_markers_after_the_quote(self):
        kg = self.kg()
        rep = self.link(kg, "Earlier work found faster responses [1, 3-4]. We did not.")
        self.assertEqual(rep["claims_linked"], 1)
        self.assertEqual(self.cites(kg), ["ref1", "ref3", "ref4"])

    def test_author_year_whole_first_author_surname(self):
        kg = self.kg()
        self.link(kg, "Earlier work found faster responses (Lee and Park, 2020).", style=False)
        self.assertEqual(self.cites(kg), ["ref2"])
        kg = self.kg()  # "Other, 2021" matches two references: nothing is linked
        self.link(kg, "Earlier work found faster responses (Other, 2021).", style=False)
        self.assertIsNone(self.cites(kg))

    def test_surname_substring_does_not_link_review_blocker(self):
        kg = self.kg()
        kg["references"].append({"id": "refL", "raw_text": "Lindsey A, Park B. Something. Neuron. 2019;12:1-9."})
        kg["references"].append({"id": "refP", "raw_text": "Smith J, Li Q. Other. Neuron. 2018."})
        self.link(kg, "Earlier work found faster responses (Li et al., 2019).", style=False)
        self.assertIsNone(self.cites(kg))  # Li is not Lindsey, and Li is not the first author of refP
        kg = self.kg()
        self.link(kg, "Earlier work found faster responses. Smith (2019) agreed.", style=False)
        self.assertIsNone(self.cites(kg))  # the marker is in another sentence

    def test_statistics_ranges_and_lists_are_not_citations_review_blocker(self):
        cases = {
            "Earlier work found faster responses [12], with a group effect, F(1, 32) = 5.1.": ["ref12"],
            "Earlier work found faster responses in young adults (18-25) as reported [7].": ["ref7"],
            "Earlier work found faster responses in Experiments (1, 2) as in earlier work [9].": ["ref9"],
            "Earlier work found faster responses at ages [18–65] [3].": ["ref3"],
            "Earlier work found faster responses, accuracy ranged [40,50] [3].": ["ref3"],
            "Earlier work found faster responses [2-60].": None,  # past the last reference: nothing, no endpoints
        }
        for text, want in cases.items():
            kg = self.kg(n_refs=59)
            self.link(kg, text)
            self.assertEqual(self.cites(kg), want, text)

    def test_parenthesized_numbers_are_never_read_without_jats(self):
        kg = self.kg()
        self.link(kg, "Earlier work found faster responses (1, 2).")
        self.assertIsNone(self.cites(kg))
        kg = self.kg()  # a paper without bracket markers does not get its brackets read either
        self.link(kg, "Earlier work found faster responses [1].", style=False)
        self.assertIsNone(self.cites(kg))

    def test_only_verified_spans_count_review_blocker(self):
        kg = self.kg(verification="unverified")
        self.link(kg, "Earlier work found faster responses [1].")
        self.assertIsNone(self.cites(kg))
        kg = self.kg()  # the verified block is used, not the quote alone
        kg["claims"][0]["evidence"][0]["block_id"] = "intro"
        self.link(kg, "Earlier work found faster responses [1].")
        self.assertIsNone(self.cites(kg))

    def test_jats_xrefs_are_authoritative(self):
        text = "Earlier work found faster responses [1, 3–4], F(1, 2) = 4.0."
        jats = {"references": [{"id": f"r{i}", "label": str(i)} for i in range(1, 5)],
                "citations": [{"rid": "r1", "printed": "1", "context": text}, {"rid": "r3", "printed": "3", "context": text},
                              {"rid": "r4", "printed": "4", "context": text}]}
        kg = self.kg()
        rep = self.link(kg, text, style=False, jats=jats)
        self.assertEqual(rep["mode"], "jats")
        self.assertEqual(self.cites(kg), ["ref1", "ref3", "ref4"])  # not ref2 from "F(1, 2)"
        jats["citations"] = jats["citations"][:1]
        kg = self.kg()
        self.link(kg, text, style=False, jats=jats)
        self.assertEqual(self.cites(kg), ["ref1"])  # brackets without an xref are not read

    def test_jats_xref_is_matched_by_position_followup_low(self):
        other = "Prior studies used rats [12]. "
        claim = "Earlier work found larger effects in mice (12) than rats."
        text = other + claim
        jats = {"references": [{"id": f"r{i}", "label": str(i)} for i in range(1, 13)],
                "citations": [{"rid": "r12", "printed": "12", "context": text, "offset": text.index("[12]") + 1}]}
        kg = self.kg(quote="Earlier work found larger effects in mice", n_refs=12)
        rep = self.link(kg, text, style=False, jats=jats)
        self.assertEqual(rep["mode"], "jats")
        self.assertIsNone(self.cites(kg))  # the bare "(12)" is not the xref
        kg = self.kg(quote="Prior studies used rats", n_refs=12)
        self.link(kg, text, style=False, jats=jats)
        self.assertEqual(self.cites(kg), ["ref12"])  # the xref inside the span still links

    def test_jats_parser_records_xref_offsets_followup_low(self):
        from lxml import etree
        import parse_jats
        p = etree.fromstring('<p>See  earlier <italic>work</italic> <xref ref-type="bibr" rid="r1">1</xref> here</p>')
        xr = p.find("xref")
        off = claim_refs.norm_offset(parse_jats.itertext(p, stop_at=xr))
        self.assertEqual(claim_refs.norm(parse_jats.itertext(p))[off:off + 1], "1")

    def test_jats_offset_survives_nfkc_expansion_entfollow(self):
        from lxml import etree
        import parse_jats
        xml = ('<p>The \ufb01rst \ufb01ndings\u2026 were con\ufb01rmed\u2026 in \ufb01ve labs\u2026 '
               'Earlier work found faster responses <xref ref-type="bibr" rid="r12">12</xref>.</p>')
        p = etree.fromstring(xml)
        text = parse_jats.itertext(p)
        off = claim_refs.norm_offset(parse_jats.itertext(p, stop_at=p.find("xref")))
        jats = {"references": [{"id": f"r{i}", "label": str(i)} for i in range(1, 13)],
                "citations": [{"rid": "r12", "printed": "12", "context": text, "offset": off}]}
        kg = self.kg(n_refs=12)
        self.link(kg, claim_refs.norm(text), style=False, jats=jats)
        self.assertEqual(self.cites(kg), ["ref12"])
        jats["citations"][0]["offset"] = off + 3  # no tolerance: a wrong offset links nothing
        kg = self.kg(n_refs=12)
        self.link(kg, claim_refs.norm(text), style=False, jats=jats)
        self.assertIsNone(self.cites(kg))

    def test_bracket_rule_both_directions_entfollow(self):
        keep = {"Earlier work found higher depression scores [8, 9].": ["ref8", "ref9"],
                "Earlier work found normative values [12] were usable.": ["ref12"],
                "Earlier work found cortisol levels [5] rise with stress.": ["ref5"],
                "Earlier work found sleep stages [3] were scored manually.": ["ref3"],
                "Earlier work found the Likert scales [4] were translated.": ["ref4"],
                "Earlier work found a previous study [6] and data from [7].": ["ref6", "ref7"],
                "Earlier work found the effect [12, 4].": ["ref12", "ref4"]}
        drop = {"Earlier work found scores were [2, 5] in earlier work [8].": ["ref8"],
                "Earlier work found mean = [2, 5].": None,
                "Earlier work found faster responses, F[1, 3] = 4.2.": None,
                "Earlier work found ages [8–11] years.": None,
                "Earlier work found the effect in Figure [2] and Table [3].": None,
                "Earlier work found the effect [12, 40].": None}  # 40 is not a reference number
        for text, want in {**keep, **drop}.items():
            kg = self.kg(quote="Earlier work found", n_refs=12)
            self.link(kg, text)
            got = self.cites(kg)
            self.assertEqual(sorted(got) if got else got, sorted(want) if want else want, text)

    def test_plain_bracketed_lists_are_not_citations_followup_low(self):
        cases = {"Earlier work found scores were [2, 5] in earlier work [8].": ["ref8"],
                 "Earlier work found faster responses in panels [2, 3].": None,
                 "Earlier work found faster responses [5, 2].": ["ref2", "ref5"],  # unsorted, all references
                 "Earlier work found faster responses, x = [2, 5].": None,
                 "Earlier work found faster responses [2, 5].": ["ref2", "ref5"]}
        for text, want in cases.items():
            kg = self.kg(quote="Earlier work found", n_refs=12)
            self.link(kg, text)
            self.assertEqual(self.cites(kg), want, text)

    def test_value_assignment_brackets_are_not_citations_entfollow2(self):
        drop = ["Earlier work found values ranged from [2, 5].", "Earlier work found scores of [2, 5] were observed.",
                "Earlier work found accuracy increased to [3, 4].", "Earlier work found that we set k to [2, 4, 8].",
                "Earlier work found for k in [2, 4, 8] we report gains.", "Earlier work found it varied between [3, 6].",
                "Earlier work found 5 of [6, 7] models agree."]
        keep = {"Earlier work found data from [7] agree.": ["ref7"],
                "Earlier work found values taken from [3].": ["ref3"],
                "Earlier work found effects in [4] and [5].": ["ref4", "ref5"],
                "Earlier work found results similar to [6].": ["ref6"]}
        for text in drop:
            kg = self.kg(quote="Earlier work found", n_refs=12)
            self.link(kg, text)
            self.assertIsNone(self.cites(kg), text)
        for text, want in keep.items():
            kg = self.kg(quote="Earlier work found", n_refs=12)
            self.link(kg, text)
            self.assertEqual(sorted(self.cites(kg) or []), sorted(want), text)

    def test_marker_links_are_reported_entfollow4(self):
        kg = self.kg(quote="Earlier work found", n_refs=12)
        rep = self.link(kg, "Earlier work found sessions [2, 3] differ.")
        self.assertEqual(sorted((x["reference"], x["marker"]) for x in rep["marker_links"]),
                         [("ref2", "[2, 3]"), ("ref3", "[2, 3]")])

    def test_legacy_jats_offsets_keep_the_old_tolerance_entfollow3(self):
        text = "The \ufb01rst \ufb01ndings were confirmed. Earlier work found faster responses [12]."  # NFKC shift 2
        raw_off = text.index("[12]") + 1  # #145's parser: offset on the text without NFKC
        cites = [{"rid": "r12", "printed": "12", "context": text, "offset": raw_off}]
        refs = [{"id": f"r{i}", "label": str(i)} for i in range(1, 13)]
        kg = self.kg(n_refs=12)
        rep = self.link(kg, claim_refs.norm(text), style=False, jats={"references": refs, "citations": cites})
        self.assertEqual(self.cites(kg), ["ref12"])  # legacy file: tolerant match, not a silent drop
        self.assertIn("re-parse", rep["jats_offsets"])
        kg = self.kg(n_refs=12)  # a file that claims the new basis is matched exactly
        rep = self.link(kg, claim_refs.norm(text), style=False,
                        jats={"references": refs, "citations": cites, "offset_basis": claim_refs.OFFSET_BASIS})
        self.assertIsNone(self.cites(kg))
        self.assertNotIn("jats_offsets", rep)

    def test_this_study_claims_are_left_alone(self):
        kg = self.kg(origin="this_study")
        self.assertEqual(self.link(kg, "Earlier work found faster responses [1].")["claims_linked"], 0)
        self.assertIsNone(self.cites(kg))

    def test_unconfirmed_extractor_link_is_removed_review_blocker(self):
        kg = self.kg()
        kg["claims"][0]["cites_references"] = ["ref2"]
        rep = self.link(kg, "Earlier work found faster responses [1].")
        self.assertEqual(self.cites(kg), ["ref1"])
        self.assertEqual(rep["unconfirmed_removed"], [{"claim": "C1", "reference": "ref2"}])
        kg = self.kg()  # nothing confirmed: the claim has no link and needs a rationale (I22)
        kg["claims"][0]["cites_references"] = ["ref2"]
        self.link(kg, "Earlier work found faster responses.")
        self.assertIsNone(self.cites(kg))

    def test_verify_stage_links_after_verification(self):
        import subprocess
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "P1"
            (w / "extractions").mkdir(parents=True)
            (w / "parsed").mkdir()
            kg = self.kg(verification=None)
            kg["claims"][0]["evidence"][0]["block_id"] = "wrong-id"  # the model's block id is not trusted
            (w / "extractions" / "merged.json").write_text(json.dumps(kg))
            (w / "parsed" / "document.json").write_text(json.dumps(
                {"blocks": [dict(b, version="v1", kind="paragraph", text_norm=normalize_text(b["text"])) for b in
                            (self.STYLE, {"block_id": "b1", "text": "Earlier work found faster responses [1]."})]}))
            r = subprocess.run([sys.executable, str(SCRIPTS / "verify_quotes.py"), str(w)], capture_output=True, text=True)
            self.assertEqual(r.returncode, 0, r.stderr)
            out = json.loads((w / "extractions" / "verified.json").read_text())
            self.assertEqual(out["claims"][0].get("cites_references"), ["ref1"])
            rep = json.loads((w / "extractions" / "verification_report.json").read_text())
            self.assertEqual(rep["citation_links"]["claims_linked"], 1)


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


class ClaimOriginMigrationTest(unittest.TestCase):
    """Work extracted before claim_origin existed still merges; the gap is loud (I23) and has a fix."""

    @unittest.skipUnless(HAVE_SHACL, "pyshacl not installed")
    def test_unknown_origin_violates_i23(self):
        rules, _ = ClaimOriginShapesTest.rules(self, ClaimOriginShapesTest.kg(self, claim_origin="unknown"))
        self.assertIn("I23", rules)

    def test_merge_sets_unknown_and_names_the_fix(self):
        import merge
        kg = {"claims": [{"id": "C1", "statement_text": "x"}, {"id": "C2", "claim_origin": "this_study"}]}
        probs = merge.fill_unknown_origin(kg)
        self.assertEqual(kg["claims"][0]["claim_origin"], "unknown")
        self.assertEqual(kg["claims"][1]["claim_origin"], "this_study")
        self.assertIn("local_llm.py origin", probs[0])

    def test_confidential_schema_error_shows_the_fixed_hint(self):
        import merge
        q = merge.quiet_schema("claims/0: 'claim_origin' is a required property")
        self.assertIn("claim_origin: run `local_llm.py origin WORK`", q)
        q = merge.quiet_schema("claims/0/label: 'a secret label' is too long")
        self.assertNotIn("secret", q)
        self.assertIn("withheld", q)

    def test_extractors_never_get_unknown(self):
        self.assertNotIn("unknown", L.enum_values("ClaimOrigin"))

    def test_origin_command_classifies_only_missing_claims(self):
        w = workdir()
        frag = {"claims": [{"id": "C1", "statement_text": "we found x", "evidence": [{"quote": "we found x"}]},
                           {"id": "C2", "statement_text": "y", "claim_origin": "prior_literature"},
                           {"id": "C3", "statement_text": "z", "claim_origin": "unknown"}]}
        (w / "extractions" / "50_argument.json").write_text(json.dumps(frag))
        fb = FakeBackend([{"claims": [{"id": "C1", "claim_origin": "this_study", "rationale": "we found"},
                                      {"id": "C3", "claim_origin": "speculative", "rationale": "may"}]}])
        a = args(work=w, chat="m", chunk=60)
        with mock.patch.object(L, "make_backend", return_value=fb):
            self.assertEqual(L.cmd_origin(a), 0)
        out = json.loads((w / "extractions" / "50_argument.json").read_text())
        self.assertEqual([c["claim_origin"] for c in out["claims"]], ["this_study", "prior_literature", "speculative"])
        self.assertEqual(fb.calls[0]["schema"]["properties"]["claims"]["items"]["properties"]["id"]["enum"], ["C1", "C3"])
        self.assertNotIn("unknown", json.dumps(fb.calls[0]["schema"]))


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

    def test_dropped_input_is_logged_and_bad_request_names_the_error_type(self):
        w = workdir()
        odd = w / "parsed" / "table.xlsx"
        odd.write_bytes(b"x")
        sdk, patch = fake_sdk([])
        err = sdk.BadRequestError("rejected")
        err.body = {"error": {"type": "invalid_request_error", "message": "provider detail text"}}
        sdk.replies.append(err)
        import io
        buf = io.StringIO()
        with patch, mock.patch.object(sys, "stderr", buf):
            b = L.AnthropicBackend()
            blocks = b.content("P", [w / "parsed" / "fulltext.md", odd])
            with self.assertRaises(L.LLMError) as e:
                b.chat_json("m", "p", [], {"type": "object", "properties": {}}, "t", w / "llm" / "o.json", 10, 0, False)
        self.assertEqual(len(blocks), 2)
        self.assertIn("table.xlsx not sent", buf.getvalue())
        self.assertIn("invalid_request_error", str(e.exception))
        self.assertNotIn("provider detail", str(e.exception))  # the provider's message is not echoed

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

    def test_openai_endpoint_off_cluster_is_remote_review_medium(self):
        env = {"PAPERKG_CONFIDENTIAL": "1", "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL": "", "PAPERKG_LOCAL_LLM_HOSTS": "",
               "PAPER_KG_LLM_BASE_URL": ""}
        with mock.patch.dict(os.environ, env):
            for url in ("https://api.example.com/v1", "http://node1234.example.org:8000/v1"):
                with self.assertRaises(SystemExit) as e:
                    L.make_backend(self.ns(backend="openai", base_url=url))
                self.assertIn("confidential", str(e.exception))
            os.environ["PAPER_KG_LLM_BASE_URL"] = "https://hosted.example.com/v1"  # the env route too
            with self.assertRaises(SystemExit):
                L.make_backend(self.ns(backend="openai"))
            for url in ("http://127.0.0.1:8000/v1", "http://localhost:8000/v1", "http://node2803:8000/v1",
                        "http://10.1.2.3:8000/v1"):
                self.assertIsInstance(L.make_backend(self.ns(backend="openai", base_url=url)), L.OpenAIBackend)
            os.environ["PAPERKG_LOCAL_LLM_HOSTS"] = ".cluster.example.edu"
            self.assertIsInstance(L.make_backend(self.ns(backend="openai", base_url="http://gpu.cluster.example.edu/v1")),
                                  L.OpenAIBackend)
            os.environ["PAPERKG_ALLOW_REMOTE_CONFIDENTIAL"] = "1"
            self.assertIsInstance(L.make_backend(self.ns(backend="openai", base_url="https://api.example.com/v1")),
                                  L.OpenAIBackend)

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

    def __init__(self, w: Path, fail: str | None = None, flow_fails_once: str | None = None, audit_rc: int = 3):
        self.w, self.fail, self.flow_fails_once, self.calls = w, fail, flow_fails_once, []
        self.audit_rc = audit_rc

    def __call__(self, argv):
        name = Path(argv[1]).name
        verbs = {"classify", "flow", "verify", "gap", "requote", "s1check", "assess", "audit", "introspect", "review",
                 "ingest"}
        sub = next((x for x in argv[2:] if x in verbs), "")
        key = f"{name}:{sub}"
        self.calls.append((key, argv))
        if self.fail and self.fail in key:
            return 1
        w = Path(argv[argv.index(sub) + 1]) if sub else self.w  # the work dir the command was given (clones too)
        if key == "local_llm.py:flow":
            from pkglib import mark_pass
            passes = argv[argv.index("--passes") + 1].split(",")
            for p in passes:
                bad = p == self.flow_fails_once
                mark_pass(w, p, "failed" if bad else "done")
                if not bad:
                    (w / "extractions" / paperkg.pass_fragment(p)).write_text("{}")
            if self.flow_fails_once in passes:
                self.flow_fails_once = None
                return 1
        if key == "local_llm.py:classify":
            (w / "extractions" / "profile.json").write_text(json.dumps({"status": "confirmed"}))
        if key == "run.py:audit":
            return self.audit_rc  # 3: graph does not conform, 4: another advisory stage failed; the run goes on
        return 0

    def keys(self):
        return [k for k, _ in self.calls]


def run_args(w, *extra):
    privacy = [] if "--privacy" in extra or "--confidential" in extra else ["--privacy", "public"]
    return paperkg.build_parser().parse_args(["run", str(w), "--models", "chat=m-chat", *privacy, *extra])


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
        self.assertEqual(st["steps"]["entities"]["status"], "done")  # the entity layer is installed
        self.assertIn("entities.py:", keys)  # entities.py run WORK --chat ... (verb not in the fake's list)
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

    def test_flow_that_writes_no_pass_is_a_failure_review_blocker(self):
        ex = FakeExec(self.w, fail="local_llm.py:flow")  # e.g. the model server is not up: exit 1, nothing recorded
        with no_confidential():
            self.assertEqual(paperkg.cmd_run(run_args(self.w), execute=ex), 1)
        st = json.loads((self.w / "runner.json").read_text())
        self.assertEqual(st["steps"]["flow"]["status"], "failed")
        self.assertNotIn("verify", st["steps"])
        ex2 = FakeExec(self.w)
        with no_confidential():
            self.assertEqual(paperkg.cmd_run(run_args(self.w), execute=ex2), 0)
        self.assertEqual(ex2.keys()[0], "local_llm.py:flow")  # the next call retries it
        flow = ex2.calls[0][1]
        self.assertEqual(flow[flow.index("--passes") + 1], "A,B,C,D,E,F")  # the figure pass goes with D

    def test_pass_recorded_done_without_its_fragment_is_not_done(self):
        from pkglib import mark_pass
        for p in "ABCDE":
            mark_pass(self.w, p, "done")
        (self.w / "extractions" / paperkg.pass_fragment("A")).write_text("{}")
        self.assertEqual(paperkg.flow_outcome(self.w, list("ABCDE")), (["A"], list("BCDE")))

    def test_audit_exit_4_lets_the_run_finish(self):
        ex = FakeExec(self.w, audit_rc=4)
        with no_confidential():
            self.assertEqual(paperkg.cmd_run(run_args(self.w), execute=ex), 0)
        self.assertEqual(json.loads((self.w / "runner.json").read_text())["steps"]["final"]["status"], "done")

    def test_entity_hook_adapter_review_medium(self):
        with tempfile.TemporaryDirectory() as d:
            here = Path(d)
            pipe = paperkg.Pipeline(run_args(self.w, "--orcd-llm", "/x/orcd_llm.py"), {"chat": "c", "decider": "dd"})
            with mock.patch.object(paperkg, "HERE", here):
                self.assertIsNone(pipe.entities_argv(self.w))
                (here / "entities.py").write_text(
                    "sub = ap.add_subparsers()\nr = sub.add_parser('run')\nr.add_argument('--chat')\n"
                    "r.add_argument('--decider')\nr.add_argument('--backend')\ng = sub.add_parser('ground')\n")
                argv = pipe.entities_argv(self.w)
                self.assertEqual(argv[2:5], ["run", str(self.w), "--chat"])
                self.assertEqual(argv[argv.index("--chat") + 1], "c")
                self.assertEqual(argv[argv.index("--decider") + 1], "dd")
                self.assertEqual(argv[argv.index("--backend") + 1], "orcd")
                (here / "entities.py").write_text("ap.add_argument('work')\n")  # an older bare-WORK script
                self.assertEqual(pipe.entities_argv(self.w)[2:], [str(self.w)])

    def test_summary_counts_findings_with_the_csv_module(self):
        (self.w / "report").mkdir(exist_ok=True)
        (self.w / "report" / "findings.csv").write_text('id,quote\nF1,"two\nlines"\nF2,x\n')
        self.assertEqual(paperkg.summary(self.w)["findings"], 2)

    def test_doi_resume_is_case_insensitive(self):
        root = self.w.parent
        (self.w / "source").mkdir(exist_ok=True)
        (self.w / "source" / "metadata.json").write_text(json.dumps({"doi": "10.1234/abc"}))
        ex = FakeExec(self.w)
        a = paperkg.build_parser().parse_args(["run", "10.1234/ABC", "--out", str(root), "--models", "m",
                                               "--privacy", "public"])
        with no_confidential(), mock.patch.object(paperkg.Pipeline, "ingest", side_effect=AssertionError("new dir")):
            self.assertEqual(paperkg.cmd_run(a, execute=ex), 0)
        self.assertIn("local_llm.py:flow", ex.keys())

    def test_introspect_step_uses_the_decider_on_orcd_only(self):
        ex = FakeExec(self.w)
        with no_confidential():
            paperkg.cmd_run(run_args(self.w, "--models", "chat=a,review=b,decider=d"), execute=ex)
        argv = next(argv for k, argv in ex.calls if k == "local_llm.py:introspect")
        self.assertEqual(argv[argv.index("--decider") + 1], "d")
        keys = ex.keys()
        self.assertLess(keys.index("local_llm.py:introspect"), keys.index("local_llm.py:review"))
        w2 = workdir()
        (w2 / "state.json").write_text(json.dumps({"stages": {}}))
        ex2 = FakeExec(w2)
        with no_confidential():
            paperkg.cmd_run(run_args(w2, "--backend", "remote", "--models", "chat=a,review=b,decider=d"), execute=ex2)
        argv = next(argv for k, argv in ex2.calls if k == "local_llm.py:introspect")
        self.assertNotIn("--decider", argv)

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

    def test_repeat_clone_starts_from_clean_state_review_medium(self):
        from pkglib import mark_pass, mark_stage
        mark_stage(self.w, "parse_jats", "done")
        for p, ok in zip("ABCDE", [1, 1, 1, 0, 1]):
            mark_pass(self.w, p, "done" if ok else "failed")
        for stg in ("merge", "verify", "coverage", "validate", "report"):
            mark_stage(self.w, stg, "done")
        d = paperkg.clone_for_repeat(self.w, 1)
        st = json.loads((d / "state.json").read_text())
        self.assertEqual(set(st["stages"]), {"parse_jats"})
        self.assertEqual(paperkg.incomplete_passes(d), [])
        self.assertEqual(paperkg.flow_outcome(d, list("ABCDE"))[1], list("ABCDE"))  # r1 runs every pass

    def test_repeat_clone_keeps_the_checklist_selection(self):
        # classify is shared, so its checklist worklist must reach every clone: assess reads it
        (self.w / "checks").mkdir(exist_ok=True)
        (self.w / "checks" / "_checklist_todo.json").write_text('{"n_items": 3, "items": []}')
        (self.w / "checks" / "_s1_checks.json").write_text("{}")  # the base's own check results stay behind
        d = paperkg.clone_for_repeat(self.w, 1)
        self.assertEqual(json.loads((d / "checks" / "_checklist_todo.json").read_text())["n_items"], 3)
        self.assertFalse((d / "checks" / "_s1_checks.json").exists())


if __name__ == "__main__":
    unittest.main()
