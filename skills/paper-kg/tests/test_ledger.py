"""Coverage ledger: units, dispositions, and the introspection step that labels what nothing cites."""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
SCRIPTS = HERE.parent / "scripts"
sys.path.insert(0, str(SCRIPTS))

import ledger  # noqa: E402
import local_llm as L  # noqa: E402

S1 = "Rats were trained for twelve weeks in a sound booth with a nosepoke."
S2 = "This is described below."
S3 = "The booth was calibrated with a microphone before each session."
P = f"{S1} {S2} {S3}"
CAP = "Fig 1 Task schematic. A. The rat starts a trial. B. Responses by group."


def block(bid, kind, text, sec="Methods", **kw):
    return {"block_id": bid, "version": "dv:jats", "kind": kind, "text": text, "section_path": sec, **kw}


def make_work() -> Path:
    w = Path(tempfile.mkdtemp()) / "P1"
    for d in ("parsed", "extractions", "checks", "llm", "source"):
        (w / d).mkdir(parents=True)
    (w / "source" / "g1.png").write_bytes(b"\x89PNG\r\n\x1a\n")
    blocks = [block("b0", "title", "A paper title", "Title"), block("b1", "paragraph", P),
              block("b2", "caption", CAP, figure_label="Fig 1"),
              block("c1", "table_cell", "Stage", table_label="Table 1", cell="0,0"),
              block("c2", "table_cell", "12", table_label="Table 1", cell="1,0"),
              block("r1", "reference", "Smith J. A study of rats. J Rats. 2020;1:1-2.", "References"),
              block("f1", "small", "RESEARCH ARTICLE", "Front matter")]
    (w / "parsed" / "document.json").write_text(json.dumps({"blocks": blocks}))
    (w / "parsed" / "supplements.json").write_text(json.dumps({"supplements": [{"id": "s1"}]}))
    s1_end = len(S1)
    kg = {"sections": [{"id": "sec:1", "heading": "A paper title"}],
          "figures": [{"id": "fig1", "figure_label": "Fig 1", "caption": CAP[6:], "image_path": "source/g1.png",
                       "evidence": [{"quote": CAP[6:30], "block_id": "b2", "figure": "fig1", "bbox": [0, 0, 1, 1]}]}],
          "tables": [{"id": "table1", "table_label": "Table 1", "cells": [{"row": 0, "col": 0, "raw_text": "Stage"}]}],
          "references": [{"id": "ref1", "raw_text": "Smith J. A study of rats. J Rats. 2020;1:1-2."}],
          "process_steps": [{"id": "step:1", "label": "training", "evidence": [
              {"quote": S1, "block_id": "b1", "char_start": 0, "char_end": s1_end, "verification": "verified_exact"}]}],
          "parameters": [{"id": "par:1", "label": "stage count", "evidence": [
              {"quote": "12", "block_id": "c2", "table": "Table 1", "cell": "1,0"}]}]}
    (w / "extractions" / "verified.json").write_text(json.dumps(kg))
    ents = {"entity_mentions": [{"id": "em:1", "label": "microphone", "evidence": [
        {"quote": "microphone", "block_id": "b1", "char_start": P.index("microphone"),
         "char_end": P.index("microphone") + 10, "verification": "verified_exact"}]}]}
    (w / "checks" / "entities.json").write_text(json.dumps(ents))
    (w / "state.json").write_text(json.dumps({"stages": {}}))
    return w


def by_id(led):
    return {u["id"]: u for u in led["units"]}


class LedgerTest(unittest.TestCase):
    def test_units_and_dispositions(self):
        w = make_work()
        led = ledger.build_ledger(w)
        u = by_id(led)
        s2_id = f"b1#{len(S1) + 1}-{len(S1) + 1 + len(S2)}"
        self.assertEqual(u[f"b1#0-{len(S1)}"]["disposition"], "extracted")
        self.assertEqual(u[f"b1#0-{len(S1)}"]["via"], ["record"])
        self.assertEqual(u[f"b1#0-{len(S1)}"]["share"], 1.0)
        self.assertEqual(u[s2_id]["disposition"], "uncovered")  # nothing cites it, nobody examined it
        s3 = next(x for x in led["units"] if x.get("block_id") == "b1" and x["char_start"] > len(S1) + len(S2))
        self.assertEqual(s3["via"], ["entity"])  # an entity mention is information drawn from the sentence
        self.assertEqual(u["b0#0-13"]["kind"], "heading")
        self.assertTrue(u["b0#0-13"]["component_only"])  # carried by a Section record: structure only
        self.assertEqual(u["c2"]["disposition"], "extracted")
        self.assertTrue(u["c1"]["component_only"])  # transcribed into the Table record: structure only
        self.assertEqual(u["table:Table 1"]["disposition"], "extracted")
        self.assertEqual(u["r1"]["disposition"], "extracted")
        self.assertEqual(u["f1"]["disposition"], "nothing_to_extract")
        self.assertEqual(u["f1"]["judged_by"], "rule:page_furniture")
        # the Figure record's caption quote and located region do not read the image
        self.assertEqual(u["figure:fig1"]["disposition"], "uncovered")
        self.assertIn("caption only", u["figure:fig1"]["note"])
        self.assertEqual({u["panel:fig1:A"]["disposition"], u["panel:fig1:B"]["disposition"]}, {"uncovered"})
        self.assertEqual(u["supplement:s1"]["disposition"], "deferred")
        t = led["summary"]["total"]
        self.assertEqual(t["units"], len(led["units"]))
        self.assertEqual(sum(t[d] for d in ledger.DISPOSITIONS), t["units"])
        self.assertEqual(t["unexamined"], t["uncovered"])

    def test_missing_image_is_deferred_and_read_panels_extracted(self):
        w = make_work()
        kg = json.loads((w / "extractions" / "verified.json").read_text())
        kg["figures"][0]["panels"] = [{"id": "p1", "panel_label": "A"}]
        (w / "extractions" / "verified.json").write_text(json.dumps(kg))
        u = by_id(ledger.build_ledger(w))
        self.assertEqual(u["panel:fig1:A"]["disposition"], "extracted")
        self.assertEqual(u["panel:fig1:B"]["disposition"], "uncovered")
        (w / "source" / "g1.png").unlink()
        kg["figures"][0]["panels"] = []
        (w / "extractions" / "verified.json").write_text(json.dumps(kg))
        self.assertEqual(by_id(ledger.build_ledger(w))["figure:fig1"]["disposition"], "deferred")

    def test_introspection_labels_close_the_ledger(self):
        w = make_work()
        led = ledger.build_ledger(w)
        open_ids = [u["id"] for u in led["units"] if u["disposition"] == "uncovered"]
        labels = {i: {"label": "nothing_to_extract", "reason": "rhetorical", "model": "m"} for i in open_ids}
        some = next(i for i in open_ids if "#" in i)
        labels[some] = {"label": "has_information", "reason": "a parameter", "model": "m"}
        (w / "llm" / "introspect.json").write_text(json.dumps({"units": labels}))
        led = ledger.build_ledger(w)
        t = led["summary"]["total"]
        self.assertEqual(t["unexamined"], 0)
        self.assertEqual(t["missed"], 1)
        x = by_id(led)[some]
        self.assertEqual((x["disposition"], x["flag"]), ("uncovered", "missed"))

    def test_panel_styles_and_read_panels(self):
        P = ledger.panel_letters
        self.assertEqual(P("Rates (A.) in one, (B.) in two, (C.) and (D.)."), ["A", "B", "C", "D"])
        self.assertEqual(P("Firing (A-C) and (D)."), ["A", "B", "C", "D"])
        self.assertEqual(P("Rates (A, B) and (C)."), ["A", "B", "C"])
        self.assertEqual(P("Title. A, Firing rate. B, Spikes."), ["A", "B"])
        self.assertEqual(P("Group A. was larger than group B in size."), [])
        self.assertEqual(P("Rates (a) in one; (b) in two."), ["A", "B"])
        self.assertEqual(P("Overview. a) Rates by group. b) Spikes."), ["A", "B"])
        w = make_work()
        kg = json.loads((w / "extractions" / "verified.json").read_text())
        kg["figures"][0]["panels"] = [{"id": "p", "panel_label": "E"}]  # read, though the caption names A and B only
        (w / "extractions" / "verified.json").write_text(json.dumps(kg))
        u = by_id(ledger.build_ledger(w))
        self.assertEqual(u["panel:fig1:E"]["disposition"], "extracted")

    def test_parsed_supplement_blocks_are_units(self):
        w = make_work()
        doc = json.loads((w / "parsed" / "document.json").read_text())
        doc["blocks"].append({"block_id": "supp:1:b1", "version": "supp:1", "kind": "paragraph",
                              "text": "Supplementary methods describe the booth in full detail here."})
        (w / "parsed" / "document.json").write_text(json.dumps(doc))
        (w / "parsed" / "supplements.json").write_text(json.dumps({"supplements": [
            {"id": "supp:1", "status": "parsed", "blocks": 1}, {"id": "supp:2", "status": "not_machine_readable"},
            {"id": "supp:3", "status": "image"}]}))
        led = ledger.build_ledger(w)
        u = by_id(led)
        (sx,) = [x for x in led["units"] if x.get("block_id") == "supp:1:b1"]
        self.assertEqual(sx["section"], "supplement")
        self.assertEqual(sorted(k for k in u if k.startswith("supplement:")),
                         ["supplement:supp:1", "supplement:supp:2", "supplement:supp:3"])  # each once
        self.assertEqual(u["supplement:supp:1"]["disposition"], "uncovered")  # parsed, its sentence not yet examined
        self.assertEqual(u["supplement:supp:2"]["disposition"], "deferred")
        self.assertIn("image", u["supplement:supp:3"]["reason"])

    def test_quote_matching_does_not_spill_over(self):
        w = make_work()
        a = "During predictable trials, the response to the predictor sound was higher in knockouts."
        b = "During predictable trials, the response to the target sound did not differ between groups."
        doc = json.loads((w / "parsed" / "document.json").read_text())
        doc["blocks"].append(block("b9", "paragraph", f"{a} {b}", "Results"))
        doc["blocks"].append(block("c9", "table_cell", "n = 12", table_label="Table 1", cell="2,0"))
        (w / "parsed" / "document.json").write_text(json.dumps(doc))
        kg = json.loads((w / "extractions" / "verified.json").read_text())
        kg["results"] = [{"id": "res:1", "evidence": [{"quote": a, "block_id": "b9", "verification": "verified_normalized"}]},
                         {"id": "res:2", "evidence": [{"quote": "12", "block_id": "pdf:p3b2"}]},
                         {"id": "res:3", "evidence": [{"quote": CAP[6:40], "block_id": "b2", "figure": "fig1",
                                                       "verification": "verified_exact"}]},
                         {"id": "res:4", "values": [{"extraction_method": "table_cell", "evidence": [
                             {"quote": "Stage", "table": "table1", "cell": "0,0"}]}]}]
        (w / "extractions" / "verified.json").write_text(json.dumps(kg))
        u = by_id(ledger.build_ledger(w))
        self.assertEqual(u[f"b9#0-{len(a)}"]["disposition"], "extracted")
        self.assertEqual(u[f"b9#{len(a) + 1}-{len(a) + 1 + len(b)}"]["disposition"], "uncovered")
        self.assertEqual(u["c9"]["disposition"], "uncovered")  # a short off-version quote is ambiguous
        self.assertEqual(u["figure:fig1"]["disposition"], "uncovered")  # a caption quote did not read the image
        self.assertIn("res:4", u["c1"]["records"])  # nested value evidence, by table id

    def test_ledger_file_holds_no_paper_text(self):
        w = make_work()
        led = ledger.build_ledger(w)
        dump = json.dumps(led)
        for s in (S1, S2, S3, "Stage", "RESEARCH ARTICLE"):
            self.assertNotIn(s, dump)


def ns(w, **kw):
    base = dict(work=w, chat="m-chat", decider=None, threshold=None, chunk=40, figures=1, max_tokens=1000,
                attempts=1, repair=0, think=False, backend="openai", base_url="http://127.0.0.1:1/v1", orcd_llm=None)
    base.update(kw)
    return argparse.Namespace(**base)


class FakeChat(L.Backend):
    def __init__(self):
        self.prompts, self.files = [], []

    def chat_json(self, model, prompt, files, schema, name, out, max_tokens, temperature, think):
        self.prompts.append(prompt)
        self.files.append(files)
        ids = schema["properties"]["units"]["items"]["properties"]["id"]["enum"]
        lab = schema["properties"]["units"]["items"]["properties"]["label"]["enum"]
        return {"units": [{"id": i, "label": lab[0] if i == "c1" else lab[-1], "reason": "why"} for i in ids]}

    def provenance(self, model, out):
        return {}


class FakeImageChat(FakeChat, L.AnthropicBackend):  # a backend that sends images
    pass


class FakeOrcd(L.OrcdBackend):
    def __init__(self):
        self.calls = []

    def batch(self, verb, models, spec_flag, spec, inp, out, threshold):
        self.calls.append((verb, models))
        rows = [json.loads(x) for x in Path(inp).read_text().splitlines()]
        out.write_text("".join(json.dumps({"id": r["id"], "status": "ok", "answers": {"content": {"probabilities": {
            "rhetorical": 0.7, "has_information": 0.3}}}}) + "\n" for r in rows))


class IntrospectTest(unittest.TestCase):
    def test_chat_path_labels_text_units_and_reads_the_figure(self):
        w = make_work()
        fake = FakeImageChat()
        with mock.patch.object(L, "make_backend", return_value=fake), mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": ""}):
            self.assertEqual(L.cmd_introspect(ns(w)), 0)
        res = json.loads((w / "llm" / "introspect.json").read_text())["units"]
        self.assertTrue(all(v["label"] == "nothing_to_extract" for k, v in res.items() if "#" in k))
        self.assertIn("figure:fig1", res)
        self.assertTrue(any(f for f in fake.files))  # the figure image was attached
        led = json.loads((w / "checks" / "coverage_ledger.json").read_text())
        self.assertEqual(led["summary"]["total"]["unexamined"], 0)
        n = len(fake.prompts)
        with mock.patch.object(L, "make_backend", return_value=fake):
            L.cmd_introspect(ns(w))  # resume: nothing left to ask
        self.assertEqual(len(fake.prompts), n)
        led = json.loads((w / "checks" / "coverage_ledger.json").read_text())
        self.assertNotIn("why", json.dumps(led))  # the model's own words stay in llm/introspect.json
        self.assertEqual(os.stat(w / "llm" / "introspect.json").st_mode & 0o077, 0)

    def test_text_only_backend_leaves_figures_unexamined(self):
        w = make_work()
        fake = FakeChat()
        with mock.patch.object(L, "make_backend", return_value=fake):
            rc = L.cmd_introspect(ns(w))
        self.assertEqual(rc, 0)  # figures are not its to label on this backend
        self.assertFalse(any(f for f in fake.files))
        res = json.loads((w / "llm" / "introspect.json").read_text())["units"]
        self.assertNotIn("figure:fig1", res)

    def test_decider_failure_falls_back_to_chat_and_failed_chunk_is_partial(self):
        w = make_work()

        class Broken(FakeOrcd):
            def batch(self, *a, **k):
                raise L.LLMError("server down")
        chat = FakeChat()
        with mock.patch.object(L, "make_backend", return_value=Broken()), \
                mock.patch.object(L.Runner, "ask", lambda self, m, p, f, sch, *x, **k: (chat.chat_json(m, p, f, sch, *x, 0, 0, 0), {})):
            self.assertEqual(L.cmd_introspect(ns(w, decider="clef-flash", backend="orcd", figures=0)), 0)
        res = json.loads((w / "llm" / "introspect.json").read_text())["units"]
        self.assertTrue(res and {v["model"] for v in res.values()} == {"m-chat"})
        w2 = make_work()
        with mock.patch.object(L, "make_backend", return_value=FakeChat()), \
                mock.patch.object(L.Runner, "ask", side_effect=L.LLMError("timeout")):
            self.assertEqual(L.cmd_introspect(ns(w2, figures=0)), 2)

    def test_orcd_decider_scores_text_units(self):
        w = make_work()
        fake = FakeOrcd()
        with mock.patch.object(L, "make_backend", return_value=fake), \
                mock.patch.object(L.Runner, "ask", side_effect=AssertionError("the decider scored every unit")):
            L.cmd_introspect(ns(w, decider="clef-flash", backend="orcd", figures=0))
        self.assertEqual(fake.calls, [("decide", "clef-flash")])
        res = json.loads((w / "llm" / "introspect.json").read_text())["units"]
        self.assertEqual({v["category"] for v in res.values()}, {"rhetorical"})
        self.assertEqual({v["model"] for v in res.values()}, {"clef-flash"})


if __name__ == "__main__":
    unittest.main()
