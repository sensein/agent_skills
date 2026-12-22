"""Entity layer: type inventory per paper, block-aware mention verification, resolution, grounding
decisions, record links, graph shapes and the report section. No network and no model server: the
structsense grounder, the registries and the models are replaced by small fakes.

Run: python -m unittest tests.test_entities   (from the skill directory)
"""
from __future__ import annotations

import copy
import json
import sys
import tempfile
import unittest
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))

import entities  # noqa: E402
from entity_grounders import RegistryGrounder, candidate  # noqa: E402
from entity_models import Escalating, FileDecider  # noqa: E402
from pkglib import normalize_text  # noqa: E402

BIO = ("Rats with Gene7 knockout (KO) and wildtype littermates were trained in an operant chamber. "
       "All rats were housed in pairs.")
BIO2 = "The KO rats responded more often to distractors than WT rats; the KOREA cohort was not used."
CAP = "Fig 2. Responses of KO and WT rats across sessions."
ML = ("We fine-tune the model org-x/tiny-encoder-7 on the BenchQA benchmark and report exact match. "
      "Lemma 3 bounds the generalization error of the fine-tuned model.")


def block(bid, text, kind="paragraph", section="Results"):
    return {"block_id": bid, "version": "dv:jats", "kind": kind, "section_path": section, "section_role": "results",
            "text": text, "text_norm": normalize_text(text), "page": 1}


def make_work(root: Path, blocks: list[dict], profiles: list[str], name="P1") -> Path:
    w = root / name
    for d in ("parsed", "extractions", "checks", "source", "entities"):
        (w / d).mkdir(parents=True, exist_ok=True)
    (w / "parsed" / "document.json").write_text(json.dumps({"blocks": blocks, "versions": ["dv:jats"]}))
    (w / "source" / "metadata.json").write_text(json.dumps({"paper_id": name}))
    (w / "extractions" / "profile.json").write_text(json.dumps({"status": "confirmed", "profiles": profiles}))
    return w


def write(p: Path, data) -> None:
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(data, indent=1))


class FakeStructsense:
    """Stands in for entity_grounders.StructsenseGrounder: one exact hit, one set of index candidates."""
    available, reason, stale, fresh, cm = True, "", [], ["fake"], None

    def knows_label(self, label):
        return label in ("Species", "Gene", "Method")

    def candidates(self, query, label, context=None):
        q = query.lower()
        if label == "Species" and q in ("rats", "rat"):
            return [candidate("http://purl.obolibrary.org/obo/NCBITaxon_10116", "Rattus norvegicus",
                              "structsense:trusted:ncbitaxon", "exact_synonym", curie="NCBITaxon:10116",
                              relation="exactMatch", tool_accepted=True, sha256="ab" * 32, query=query)]
        if label == "Gene" and "gene7" in q:
            return [candidate("http://purl.obolibrary.org/obo/PR_000000001", "gene 7 protein", "structsense:trusted:pr",
                              "index_candidate:bm25", curie="PR:000000001", sha256="cd" * 32, query=query),
                    candidate("http://purl.obolibrary.org/obo/PR_000000002", "gene 17 protein", "structsense:trusted:pr",
                              "index_candidate:bm25", curie="PR:000000002", sha256="cd" * 32, query=query)]
        return []

    def summary(self):
        return {"available": True, "fresh": self.fresh, "stale": [], "missing": [], "versions": {}}


class UnavailableStructsense(FakeStructsense):
    available, reason, fresh = False, "structsense lexicon not built", []

    def summary(self):
        return {"available": False, "reason": self.reason, "fresh": [], "stale": []}


class FakeDecider:
    """Answers by a rule; returns probabilities like a decision model. `unsure` ids are not decided."""

    def __init__(self, answers: dict, unsure: set | None = None):
        self.answers, self.unsure, self.asked = answers, unsure or set(), []

    def decide(self, items):
        self.asked += [it["id"] for it in items]
        out = {}
        for it in items:
            pref = it["id"].split(":", 1)[0]
            ans = self.answers.get(it["id"], self.answers.get(pref))
            if it["id"] in self.unsure or ans is None or ans not in it["options"]:
                out[it["id"]] = {"answer": None, "p": None, "status": "unsure", "method": "decider"}
            else:
                out[it["id"]] = {"answer": ans, "p": 0.9, "status": "ok", "method": "decider"}
        return out


def http_fake(url: str):
    if url.startswith("https://huggingface.co/api/models/org-x/tiny-encoder-7"):
        return 200, json.dumps({"id": "org-x/tiny-encoder-7", "sha": "0123abcd"})
    if "wbsearchentities" in url and "BenchQA" in url:
        return 200, json.dumps({"search": [{"id": "Q999001", "label": "BenchQA", "description": "question answering benchmark"},
                                           {"id": "Q999002", "label": "BenchQA-2", "description": "a later version"}]})
    if "wbgetentities" in url:
        return 200, json.dumps({"entities": {"Q999001": {"lastrevid": 42}, "Q999002": {"lastrevid": 7}}})
    return 404, ""


BIO_TYPES = {"status": "confirmed", "types": [
    {"name": "organism", "description": "species", "origin": "seed", "grounders": ["structsense:Species"]},
    {"name": "gene", "description": "a gene", "origin": "seed", "grounders": ["structsense:Gene"]},
    {"name": "strain_or_line", "description": "a line", "origin": "seed", "grounders": ["rrid"]},
    {"name": "instrument_or_device", "description": "apparatus", "origin": "seed", "grounders": []}]}
BIO_MENTIONS = {"mentions": [
    {"text": "Rats", "type": "organism", "block_id": "jats:b1", "name": "rat"},
    {"text": "rats", "type": "organism", "block_id": "jats:b2", "name": "rat"},
    {"text": "Gene7", "type": "gene", "block_id": "jats:b1", "name": "Gene7"},
    {"text": "KO", "type": "strain_or_line", "block_id": "jats:b1", "name": "Gene7 knockout rat"},
    {"text": "KO", "type": "strain_or_line", "block_id": "jats:b2", "name": "Gene7 knockout rat"},
    {"text": "KO", "type": "strain_or_line", "block_id": "jats:b3", "name": "Gene7 knockout rat"},
    {"text": "operant chamber", "type": "instrument_or_device", "block_id": "jats:b2", "name": "operant chamber"},
    {"text": "littermate controls", "type": "strain_or_line", "block_id": "jats:b1", "name": "wildtype littermates"},
    {"text": "WT", "type": "not_a_type", "block_id": "jats:b2", "name": "wildtype"}]}


def bio_work(root: Path) -> Path:
    w = make_work(root, [block("jats:b1", BIO), block("jats:b2", BIO2), block("jats:b3", CAP, "caption", "Figures")],
                  ["wet_lab_biology"])
    write(w / "entities" / "types.json", BIO_TYPES)
    write(w / "entities" / "mentions.json", BIO_MENTIONS)
    write(w / "extractions" / "verified.json", {"paper_id": "P1", "materials": [
        {"id": "mat:chamber", "label": "operant chamber", "name": "operant chamber", "material_type": "instrument_device",
         "extraction_method": "text_stated", "evidence": [{"quote": "trained in an operant chamber", "block_id": "jats:b1",
                                                           "verification": "verified_exact"}]}],
        "groups": [{"id": "grp:ko", "label": "KO", "extraction_method": "text_stated",
                    "evidence": [{"quote": "The KO rats responded more often", "block_id": "jats:b2",
                                  "verification": "verified_exact"}]}]})
    return w


class TestInventory(unittest.TestCase):
    def test_seed_types_follow_the_profile(self):
        bio = {t["name"] for t in entities.seed_types(["wet_lab_biology"])}
        ml = {t["name"] for t in entities.seed_types(["computational_ml"])}
        self.assertIn("gene", bio)
        self.assertNotIn("gene", ml)
        self.assertTrue({"model_or_architecture", "dataset_or_benchmark", "metric", "formal_statement"} <= ml)
        self.assertIn("organization_or_consortium", bio & ml)  # generic seeds are always offered
        self.assertIn("software_tool", bio)
        # L5: in an ML paper the specific types replace the generic ones, so one thing is not typed two ways
        self.assertTrue({"software_tool", "dataset_or_resource"}.isdisjoint(ml))

    def test_proposed_type_needs_a_verifiable_quote_and_known_grounders(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d), [block("jats:b1", ML)], ["computational_ml"])
            corpus = entities.Corpus(w)
            kept, problems = entities.validate_types({"types": [
                {"name": "formal_statement", "description": "x", "origin": "seed", "grounders": ["made_up"]},
                {"name": "bound", "description": "x", "origin": "proposed", "grounders": [], "justification": "y",
                 "quote": "Lemma 3 bounds the generalization error", "block_id": "jats:b9"},
                {"name": "invented", "description": "x", "origin": "proposed", "grounders": [], "justification": "y",
                 "quote": "a sentence the paper never says", "block_id": "jats:b1"},
                {"name": "Bad Name", "description": "x", "origin": "seed"}]}, corpus)
            self.assertEqual([t["name"] for t in kept], ["formal_statement", "bound"])
            self.assertEqual(kept[0]["grounders"], [])
            self.assertEqual(kept[1]["block_id"], "jats:b1")  # relocated to the one block holding the quote
            self.assertEqual(len(problems), 3)

    def test_plan_with_a_model(self):
        class Chat:
            def ask_json(self, prompt, schema, name):
                self.schema = schema
                return ({"decisions": [{"name": "model_or_architecture", "present": True, "reason": "fine-tuned model"},
                                       {"name": "dataset_or_benchmark", "present": False, "reason": "none named"},
                                       {"name": "gene", "present": True, "reason": "not offered"}],
                         "proposed": [{"name": "generalization_bound", "description": "a stated bound", "grounders": [],
                                       "justification": "Lemma 3", "quote": "bounds the generalization error",
                                       "block_id": "jats:b1"}]},
                        {"id": "agent:llm-x", "label": "x", "agent_kind": "language_model"})
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d), [block("jats:b1", ML)], ["computational_ml"])
            chat = Chat()
            self.assertEqual(entities.cmd_plan(w, chat), 0)
            inv = json.loads((w / "entities" / "types.json").read_text())
            self.assertEqual([t["name"] for t in inv["types"]], ["model_or_architecture", "generalization_bound"])
            dec = chat.schema["properties"]["decisions"]
            self.assertNotIn("gene", dec["items"]["properties"]["name"]["enum"])
            self.assertTrue(any("no decision" in p for p in inv["problems"]))  # seeds left undecided are reported
            n = len(dec["items"]["properties"]["name"]["enum"])
            self.assertEqual((dec["minItems"], dec["maxItems"]), (n, n))  # a decision for every seed, none skipped


class TestMentions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = bio_work(Path(self.tmp.name))
        self.corpus = entities.Corpus(self.w)
        self.types = {t["name"]: t for t in BIO_TYPES["types"]}

    def tearDown(self):
        self.tmp.cleanup()

    def test_block_aware_offsets_and_drops(self):
        ok, dropped = entities.verify_mentions(BIO_MENTIONS["mentions"], self.corpus, self.types)
        reasons = {d["text"]: d["reason"] for d in dropped}
        self.assertIn("not in the inventory", reasons["WT"])
        self.assertIn("not in the cited block", reasons["littermate controls"])
        ko2 = next(m for m in ok if m["text"] == "KO" and m["hit"]["block"]["block_id"] == "jats:b2")
        self.assertEqual(BIO2[ko2["hit"]["start"]:ko2["hit"]["end"]], "KO")
        self.assertEqual(ko2["hit"]["start"], BIO2.index("KO rats"))  # whole word: never inside "KOREA"

    def test_wrong_block_is_relocated_only_when_unique(self):
        ok, dropped = entities.verify_mentions([
            {"text": "littermates", "type": "strain_or_line", "block_id": "jats:b2", "name": "x"},
            {"text": "KO", "type": "strain_or_line", "block_id": "jats:b9", "name": "x"}], self.corpus, self.types)
        self.assertEqual([m["hit"]["block"]["block_id"] for m in ok], ["jats:b1"])
        self.assertEqual(len(dropped), 1)

    def test_resolution_joins_mentions_by_name(self):
        ok, _ = entities.verify_mentions(BIO_MENTIONS["mentions"], self.corpus, self.types)
        ents = entities.resolve(ok, {"KO": "knockout"})
        by = {(e["type"], e["name"]): e for e in ents}
        self.assertEqual(len(by[("strain_or_line", "Gene7 knockout rat")]["mentions"]), 3)
        self.assertEqual(len(by[("organism", "rat")]["mentions"]), 2)


class TestGroundBio(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = bio_work(Path(self.tmp.name))

    def tearDown(self):
        self.tmp.cleanup()

    def ground(self, **kw):
        kw.setdefault("grounder", FakeStructsense())
        kw.setdefault("offline", True)
        self.assertEqual(entities.cmd_ground(self.w, **kw), 0)
        frag = json.loads((self.w / "checks" / "entities.json").read_text())
        return frag, {e["name"]: e for e in frag["entities"]}

    def test_tool_rule_and_requests_without_a_decider(self):
        frag, by = self.ground()
        rat = by["rat"]
        self.assertEqual(rat["grounding_status"], "grounded")
        self.assertEqual(rat["exact_match"], ["http://purl.obolibrary.org/obo/NCBITaxon_10116"])
        g = rat["groundings"][0]
        self.assertEqual((g["decided_by"], g["mapping_relation"], g["mapped_curie"]), ("tool_rule", "exactMatch", "NCBITaxon:10116"))
        self.assertEqual(g["resource_sha256"], "ab" * 32)
        self.assertEqual(by["Gene7"]["grounding_status"], "undecided")
        self.assertNotIn("groundings", by["Gene7"])  # index candidates are never accepted by retrieval
        self.assertEqual(by["operant chamber"]["grounding_status"], "no_grounder")
        req = json.loads((self.w / "entities" / "decision_requests.json").read_text())
        self.assertEqual([it["id"] for it in req["items"]], ["match:ent:gene:gene7"])
        self.assertEqual(set(req["items"][0]["options"]), {"c1", "c2", "none"})

    def test_agent_decisions_take_two_rounds(self):
        self.ground()
        pr1 = "http://purl.obolibrary.org/obo/PR_000000001"
        write(self.w / "entities" / "decisions.json", {"match:ent:gene:gene7": {"answer": "c1", "term": pr1}})
        _, by = self.ground()
        self.assertEqual(by["Gene7"]["grounding_status"], "undecided")  # relation still open
        req = json.loads((self.w / "entities" / "decision_requests.json").read_text())
        self.assertEqual([it["id"] for it in req["items"]], ["rel:ent:gene:gene7"])
        write(self.w / "entities" / "decisions.json", {"match:ent:gene:gene7": {"answer": "c1", "term": pr1},
                                                       "rel:ent:gene:gene7": {"answer": "related", "term": pr1}})
        _, by = self.ground()
        g = by["Gene7"]["groundings"][0]
        self.assertEqual((g["decided_by"], g["mapping_relation"]), ("agent_decision", "relatedMatch"))
        self.assertEqual(by["Gene7"]["related_match"], ["http://purl.obolibrary.org/obo/PR_000000001"])

    def test_decider_rejects_and_flags_type_disagreement(self):
        dec = FakeDecider({"match": "none", "type:ent:organism:rat": "strain_or_line"})
        _, by = self.ground(decider=dec)
        self.assertEqual(by["Gene7"]["grounding_status"], "candidates_rejected")
        rep = json.loads((self.w / "entities" / "entities_report.json").read_text())
        self.assertEqual(rep["decisions"]["type_disagreements"][0]["decider"], "strain_or_line")
        self.assertEqual(by["rat"]["entity_type"], "etype:organism")  # flagged, not changed

    def test_unsure_decider_escalates_to_chat(self):
        chat = FakeDecider({"match": "c2", "rel": "exact"})
        dec = Escalating(FakeDecider({}, unsure={"match:ent:gene:gene7"}), chat)
        _, by = self.ground(decider=dec)
        self.assertIn("match:ent:gene:gene7", chat.asked)
        self.assertEqual(by["Gene7"]["groundings"][0]["mapped_term"], "http://purl.obolibrary.org/obo/PR_000000002")

    def test_structsense_unavailable_is_reported(self):
        _, by = self.ground(grounder=UnavailableStructsense())
        self.assertEqual(by["rat"]["grounding_status"], "grounder_unavailable")
        lines = "\n".join(entities.report_lines(self.w, json.loads((self.w / "checks" / "entities.json").read_text())))
        self.assertIn("Ontology grounding unavailable", lines)

    def test_missing_structsense_directory(self):
        from entity_grounders import StructsenseGrounder
        g = StructsenseGrounder(Path(self.tmp.name) / "nope")
        self.assertFalse(g.available)
        self.assertIn("not found", g.reason)

    def test_links_to_flow_records(self):
        _, by = self.ground()
        ch = by["operant chamber"]["record_links"]
        self.assertIn({"linked_record": "mat:chamber", "link_basis": "names_entity", "linked_slot": "name"}, ch)
        self.assertIn({"linked_record": "mat:chamber", "link_basis": "evidence_overlap"}, ch)
        ko = by["Gene7 knockout rat"]["record_links"]
        self.assertIn({"linked_record": "grp:ko", "link_basis": "evidence_overlap"}, ko)

    def test_mentions_carry_located_evidence(self):
        frag, _ = self.ground()
        cap = [m for m in frag["entity_mentions"] if m["evidence"][0]["block_id"] == "jats:b3"]
        self.assertEqual(cap[0]["extraction_method"], "caption_stated")
        ev = cap[0]["evidence"][0]
        self.assertEqual(CAP[ev["char_start"]:ev["char_end"]], ev["quote"])


class TestGroundML(unittest.TestCase):
    """The same step on an ML snippet: different types, registry grounders, no ontology."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.w = make_work(Path(self.tmp.name), [block("jats:b1", ML, section="Methods")], ["computational_ml"])
        seeds = {t["name"]: t for t in entities.seed_types(["computational_ml"])}
        write(self.w / "entities" / "types.json", {"status": "confirmed", "types": [
            seeds["model_or_architecture"], seeds["dataset_or_benchmark"], seeds["formal_statement"]]})
        write(self.w / "entities" / "mentions.json", {"mentions": [
            {"text": "org-x/tiny-encoder-7", "type": "model_or_architecture", "block_id": "jats:b1",
             "name": "tiny-encoder-7", "identifier": "org-x/tiny-encoder-7"},
            {"text": "BenchQA", "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": "BenchQA"},
            {"text": "Lemma 3", "type": "formal_statement", "block_id": "jats:b1", "name": "Lemma 3"}]})

    def tearDown(self):
        self.tmp.cleanup()

    def test_registries_and_decider(self):
        dec = FakeDecider({"match": "c1"})
        self.assertEqual(entities.cmd_ground(self.w, decider=dec, http_get=http_fake), 0)
        by = {e["name"]: e for e in json.loads((self.w / "checks" / "entities.json").read_text())["entities"]}
        m = by["tiny-encoder-7"]["groundings"][0]
        self.assertEqual((m["grounding_source"], m["decided_by"], m["resource_version"]),
                         ("huggingface_model", "tool_rule", "0123abcd"))
        b = by["BenchQA"]["groundings"][0]
        self.assertEqual((b["mapped_term"], b["decided_by"], b["decision_probability"], b["resource_version"]),
                         ("http://www.wikidata.org/entity/Q999001", "decider", 0.9, "revision 42"))
        self.assertEqual(by["Lemma 3"]["grounding_status"], "no_grounder")

    def test_offline_says_unavailable(self):
        self.assertEqual(entities.cmd_ground(self.w, offline=True, http_get=http_fake), 0)
        by = {e["name"]: e for e in json.loads((self.w / "checks" / "entities.json").read_text())["entities"]}
        self.assertEqual(by["BenchQA"]["grounding_status"], "grounder_unavailable")
        self.assertEqual(by["tiny-encoder-7"]["grounding_status"], "grounder_unavailable")

    def test_extract_with_a_model_is_constrained_to_the_inventory(self):
        class Chat:
            def ask_json(self, prompt, schema, name):
                self.schema = schema
                return {"mentions": [{"text": "BenchQA", "type": "dataset_or_benchmark", "block_id": "jats:b1",
                                      "name": "BenchQA", "identifier": None}]}, {"id": "agent:llm-x", "label": "x",
                                                                                  "agent_kind": "language_model"}
        chat = Chat()
        self.assertEqual(entities.cmd_extract(self.w, chat), 0)
        props = chat.schema["properties"]["mentions"]["items"]["properties"]
        self.assertEqual(props["block_id"]["enum"], ["jats:b1"])
        self.assertEqual(set(props["type"]["enum"]), {"model_or_architecture", "dataset_or_benchmark", "formal_statement"})


class TestExtractSplit(unittest.TestCase):
    def test_a_failing_chunk_is_split_and_a_hard_block_is_recorded(self):
        from local_llm import LLMError
        blocks = [block(f"jats:b{i}", f"Rats of strain W{i} were tested.") for i in range(1, 5)]

        class Chat:
            def __init__(self):
                self.sizes = []

            def ask_json(self, prompt, schema, name):
                ids = schema["properties"]["mentions"]["items"]["properties"]["block_id"]["enum"]
                self.sizes.append(len(ids))
                if "jats:b3" in ids:
                    raise LLMError("no valid reply")
                return {"mentions": [{"text": "Rats", "type": "organism", "block_id": b, "name": "rat"} for b in ids]}, \
                    {"id": "agent:llm-x", "label": "x", "agent_kind": "language_model"}
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d), blocks, ["wet_lab_biology"])
            (w / "entities" / "types.json").write_text(json.dumps({"status": "confirmed", "types": [
                {"name": "organism", "description": "x", "origin": "seed", "grounders": []}]}))
            chat = Chat()
            self.assertEqual(entities.cmd_extract(w, chat, chunk_chars=10_000), 0)
            got = json.loads((w / "entities" / "mentions.json").read_text())
            self.assertEqual(got["failed_blocks"], ["jats:b3"])
            self.assertEqual(sorted(m["block_id"] for m in got["mentions"]), ["jats:b1", "jats:b2", "jats:b4"])
            self.assertEqual(chat.sizes, [4, 2, 2, 1, 1])  # all 4; halves b1-2 (ok) and b3-4; then b3 alone, b4 alone


class TestPrinted(unittest.TestCase):
    def test_printed_identifiers_offline_are_kept_not_grounded(self):
        reg = RegistryGrounder(offline=True)
        got, printed = reg.printed("rrid", ["antibody (RRID: AB_123456)", "see arXiv:2101.00001v2"], ["RRID:AB_999"])
        self.assertEqual((got, printed), ([], ["RRID:AB_123456"]))
        self.assertEqual(reg.printed("arxiv", ["see arXiv:2101.00001v2"])[1], ["arXiv:2101.00001v2"])

    def test_file_decider_ignores_unknown_answers(self):
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "decisions.json"
            p.write_text(json.dumps({"a": {"answer": "c9", "term": "x"}, "b": {"answer": "none"}}))
            got = FileDecider(p, asked={"b": ["y"]}).decide([{"id": "a", "options": {"c1": "", "none": ""}, "candidates": {"c1": "y"}},
                                         {"id": "b", "options": {"c1": "", "none": ""}, "candidates": {"c1": "y"}}])
            self.assertEqual(list(got), ["b"])


# ---------------------------------------------------------------- review regressions (B1-B4, M1-M7, L1, L6)


def recorder(responses=None):
    calls = []

    def get(url):
        calls.append(url)
        for k, v in (responses or {}).items():
            if k in url:
                return v
        return 404, ""
    get.calls = calls
    return get


class TestReviewRegressions(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def ml_work(self, text, mentions, types=("model_or_architecture",)):
        w = make_work(self.root, [block("jats:b1", text, section="Methods")], ["computational_ml"], name="W")
        seeds = {t["name"]: t for t in entities.seed_types(["computational_ml"])}
        write(w / "entities" / "types.json", {"status": "confirmed", "types": [seeds[t] for t in types]})
        write(w / "entities" / "mentions.json", {"mentions": mentions})
        return w

    def ents(self, w):
        return {e["name"]: e for e in json.loads((w / "checks" / "entities.json").read_text())["entities"]}

    def test_b1_model_written_name_is_not_a_printed_identifier(self):
        get = recorder({"/api/models/org-x/tiny-encoder-7": (200, json.dumps({"id": "org-x/tiny-encoder-7", "sha": "1"}))})
        w = self.ml_work("We fine-tune our encoder on the task.",
                         [{"text": "our encoder", "type": "model_or_architecture", "block_id": "jats:b1",
                           "name": "org-x/tiny-encoder-7"}])
        entities.cmd_ground(w, http_get=get)
        e = self.ents(w)["org-x/tiny-encoder-7"]
        self.assertNotEqual(e["grounding_status"], "grounded")
        self.assertNotIn("exact_match", e)
        self.assertFalse(any("/api/models/org-x" in u for u in get.calls))  # the name is only searched

    def test_b2_only_the_identifier_attached_to_the_mention_is_accepted(self):
        get = recorder({"doi.org/api/handles/": (200, json.dumps({"responseCode": 1}))})
        w = self.ml_work("We used DatasetA (doi:10.1234/aaa) and DatasetB (doi:10.1234/bbb); DatasetC, introduced "
                         "in doi:10.1234/ccc, was held out.",
                         [{"text": n, "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": n}
                          for n in ("DatasetA", "DatasetB", "DatasetC")], types=("dataset_or_benchmark",))
        entities.cmd_ground(w, http_get=get)
        by = self.ents(w)
        self.assertEqual(by["DatasetA"]["exact_match"], ["https://doi.org/10.1234/aaa"])
        self.assertEqual(by["DatasetB"]["exact_match"], ["https://doi.org/10.1234/bbb"])
        # an id that is only nearby (possibly a paper about the dataset) is a candidate for the decider
        self.assertEqual(by["DatasetC"]["grounding_status"], "undecided")
        req = json.loads((w / "entities" / "decision_requests.json").read_text())["items"]
        near = {it["id"]: set(it["candidates"].values()) for it in req if it["id"].startswith("match:")}
        self.assertIn("https://doi.org/10.1234/ccc", near["match:ent:dataset_or_benchmark:datasetc"])
        # accepted by a decider, it still needs the relation question (relatedMatch for a describing paper)
        item = next(it for it in req if it["id"] == "match:ent:dataset_or_benchmark:datasetc")
        key = next(k for k, v in item["candidates"].items() if v.endswith("/ccc"))
        dec = FakeDecider({"match:ent:dataset_or_benchmark:datasetc": key, "rel": "related"})
        entities.cmd_ground(w, http_get=get, decider=dec)
        g = self.ents(w)["DatasetC"]["groundings"][0]
        self.assertEqual((g["mapped_term"], g["mapping_relation"]), ("https://doi.org/10.1234/ccc", "relatedMatch"))

    def test_b3_agent_decisions_follow_the_term_not_the_position(self):
        hits = [{"id": "Q999001", "label": "BenchQA"}, {"id": "Q999002", "label": "BenchQA-2"}]
        get1 = recorder({"wbsearchentities": (200, json.dumps({"search": hits}))})
        w = self.ml_work("We report results on BenchQA.",
                         [{"text": "BenchQA", "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": "BenchQA"}],
                         types=("dataset_or_benchmark",))
        entities.cmd_ground(w, http_get=get1)
        q1 = "http://www.wikidata.org/entity/Q999001"
        write(w / "entities" / "decisions.json", {"match:ent:dataset_or_benchmark:benchqa": {"answer": "c1", "term": q1}})
        get2 = recorder({"wbsearchentities": (200, json.dumps({"search": hits[::-1]}))})  # order changed
        entities.cmd_ground(w, http_get=get2)
        self.assertEqual(self.ents(w)["BenchQA"]["exact_match"], [q1])
        # an answer without its term is not applied
        write(w / "entities" / "decisions.json", {"match:ent:dataset_or_benchmark:benchqa": {"answer": "c1"}})
        entities.cmd_ground(w, http_get=get2)
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "undecided")

    def test_b4_confidential_paper_makes_no_external_lookups(self):
        import os
        from unittest import mock
        w = self.ml_work("We evaluate on SecretCohortBench.",
                         [{"text": "SecretCohortBench", "type": "dataset_or_benchmark", "block_id": "jats:b1",
                           "name": "SecretCohortBench"}], types=("dataset_or_benchmark",))
        get = recorder()
        with mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": "1"}):
            entities.cmd_ground(w, http_get=get)
            self.assertEqual(get.calls, [])
            self.assertEqual(self.ents(w)["SecretCohortBench"]["grounding_status"], "grounder_unavailable")
            rep = json.loads((w / "entities" / "entities_report.json").read_text())
            self.assertEqual(rep["offline_reason"], "confidential")
            entities.cmd_ground(w, http_get=get, allow_network=True)  # explicit override only
            self.assertTrue(get.calls)
        # run.py passes --offline to the entity stage for a confidential paper and after ingest --offline
        import run
        seen = []
        with mock.patch.object(run.subprocess, "call", lambda cmd: seen.append(cmd) or 0), \
                mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": "1"}):
            run.run_stage("entities", w)
        self.assertIn("--offline", seen[-1])
        write(w / "state.json", {"stages": {}, "offline": True})
        with mock.patch.object(run.subprocess, "call", lambda cmd: seen.append(cmd) or 0), \
                mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": ""}):
            run.run_stage("entities", w)
        self.assertIn("--offline", seen[-1])

    def test_m1_decider_failure_leaves_items_undecided(self):
        from entity_models import OrcdDecider

        class Down:
            name = "orcd"

            def batch(self, *a, **k):
                raise RuntimeError("servers down")
        w = bio_work(self.root)
        (w / "llm").mkdir(exist_ok=True)
        self.assertEqual(entities.cmd_ground(w, decider=OrcdDecider(Down(), "m", w), grounder=FakeStructsense(),
                                             offline=True), 0)
        self.assertEqual(self.ents(w)["Gene7"]["grounding_status"], "undecided")

    def test_m3_fallback_or_broader_scope_hit_goes_to_the_decider(self):
        w = bio_work(self.root)
        write(w / "entities" / "types.json", {"status": "confirmed", "types": [
            {"name": "strain_or_line", "description": "a line", "origin": "seed", "grounders": ["structsense:Species"]}]})
        write(w / "entities" / "mentions.json", {"mentions": [
            {"text": "rats", "type": "strain_or_line", "block_id": "jats:b2", "name": "Long-Evans Gene7 deletion line"}]})
        entities.cmd_ground(w, grounder=FakeStructsense(), offline=True)
        e = self.ents(w)["Long-Evans Gene7 deletion line"]
        self.assertEqual(e["grounding_status"], "undecided")
        self.assertNotIn("exact_match", e)
        # the seed's scope rule holds even when the name is printed: a line is not its species
        write(w / "entities" / "mentions.json", {"mentions": [
            {"text": "rats", "type": "strain_or_line", "block_id": "jats:b2", "name": "rats"}]})
        entities.cmd_ground(w, grounder=FakeStructsense(), offline=True)
        self.assertEqual(self.ents(w)["rats"]["grounding_status"], "undecided")

    def test_m4_generic_text_does_not_merge_entities(self):
        hit = {"block": {"block_id": "b"}, "start": 0, "end": 1}
        ms = [{"type": "model_or_architecture", "text": "BERT", "name": "BERT", "hit": hit},
              {"type": "model_or_architecture", "text": "the model", "name": "BERT", "hit": hit},
              {"type": "model_or_architecture", "text": "GPT", "name": "GPT", "hit": hit},
              {"type": "model_or_architecture", "text": "the model", "name": "GPT", "hit": hit}]
        ents = {e["name"]: e for e in entities.resolve(ms, {})}
        self.assertEqual(set(ents), {"BERT", "GPT"})
        self.assertNotIn("GPT", ents["BERT"]["alternate_names"])

    def test_m5_report_on_the_console_is_redacted(self):
        w = bio_work(self.root)
        entities.cmd_ground(w, grounder=FakeStructsense(), offline=True)
        txt = "\n".join(entities.report_lines(w, {}, redact=True))
        self.assertNotIn("rat", txt.replace("withheld", "").replace("grounded", ""))
        self.assertIn("withheld", txt)

    def test_m6_skipped_step_removes_stale_output(self):
        w = bio_work(self.root)
        entities.cmd_ground(w, grounder=FakeStructsense(), offline=True)
        (w / "entities" / "mentions.json").unlink()
        entities.cmd_ground(w, grounder=FakeStructsense(), offline=True)
        self.assertFalse((w / "checks" / "entities.json").exists())
        self.assertFalse((w / "entities" / "entities_report.json").exists())

    def test_m7_string_confirmed_by_and_m9_decider_agent(self):
        w = bio_work(self.root)
        inv = json.loads((w / "entities" / "types.json").read_text())
        write(w / "entities" / "types.json", {**inv, "confirmed_by": "host agent"})
        dec = FakeDecider({"match": "c1", "rel": "related"})
        dec.agents = lambda: [{"id": "agent:decider-x", "label": "x", "agent_kind": "language_model", "name": "x"}]
        dec.params = lambda: ["decider_models=x"]
        self.assertEqual(entities.cmd_ground(w, decider=dec, grounder=FakeStructsense(), offline=True), 0)
        frag = json.loads((w / "checks" / "entities.json").read_text())
        ids = {a["id"] for a in frag["agents"]}
        self.assertTrue({"agent:host-agent", "agent:decider-x"} <= ids)
        run = next(r for r in frag["extraction_runs"] if r["id"] == "run:entities-ground")
        self.assertIn("agent:decider-x", run["associated_agent"])
        self.assertIn("decider_models=x", run["run_parameters"])

    def test_l1_alternate_names_do_not_repeat_the_name(self):
        hit = {"block": {"block_id": "b"}, "start": 0, "end": 1}
        e = entities.resolve([{"type": "organism", "text": "Rats", "name": "rats", "hit": hit},
                              {"type": "organism", "text": "rats", "name": "rats", "hit": hit}], {})[0]
        self.assertNotIn(e["name"], e["alternate_names"])

    def test_r10_tripped_circuit_breaker_reports_unavailable_for_every_entity(self):
        names = ["AlphaQA", "BetaQA", "GammaQA", "DeltaQA", "EpsQA"]
        w = self.ml_work("We evaluate on " + ", ".join(names) + ".",
                         [{"text": n, "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": n} for n in names],
                         types=("dataset_or_benchmark",))
        seeds = {t["name"]: t for t in entities.seed_types(["computational_ml"])}
        write(w / "entities" / "types.json", {"status": "confirmed", "types": [
            {**seeds["dataset_or_benchmark"], "grounders": ["wikidata"]}]})
        calls = []
        entities.cmd_ground(w, http_get=lambda u: calls.append(u) or (0, ""))
        self.assertEqual(len(calls), 3)  # the breaker trips after three failures
        self.assertEqual({e["grounding_status"] for e in self.ents(w).values()}, {"grounder_unavailable"})

    def test_r11_citation_in_the_parenthetical_is_not_the_entity_identifier(self):
        get = recorder({"doi.org/api/handles/": (200, json.dumps({"responseCode": 1}))})
        w = self.ml_work("We used DatasetC (Smith et al., 2020, doi:10.1234/paper) for training.",
                         [{"text": "DatasetC", "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": "DatasetC"}],
                         types=("dataset_or_benchmark",))
        entities.cmd_ground(w, http_get=get)
        e = self.ents(w)["DatasetC"]
        self.assertEqual(e["grounding_status"], "undecided")
        self.assertNotIn("exact_match", e)
        req = json.loads((w / "entities" / "decision_requests.json").read_text())["items"]
        self.assertIn("https://doi.org/10.1234/paper", set(req[0]["candidates"].values()))
        self.assertTrue(entities.identifier_only("doi:10.1234/aaa"))
        self.assertTrue(entities.identifier_only("RRID: AB_1; RRID:AB_2"))
        self.assertFalse(entities.identifier_only("Smith et al., 2020, doi:10.1234/paper"))

    def test_r12_model_attributed_identifier_must_be_attached_to_the_mention(self):
        get = recorder({"doi.org/api/handles/": (200, json.dumps({"responseCode": 1}))})
        w = self.ml_work("We used DatasetA and, separately, DatasetB (doi:10.1234/bbb).",
                         [{"text": "DatasetA", "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": "DatasetA",
                           "identifier": "10.1234/bbb"},
                          {"text": "DatasetB", "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": "DatasetB"}],
                         types=("dataset_or_benchmark",))
        entities.cmd_ground(w, http_get=get)
        by = self.ents(w)
        self.assertNotIn("exact_match", by["DatasetA"])
        self.assertNotIn("identifiers", by["DatasetA"])
        self.assertEqual(by["DatasetA"]["grounding_status"], "undecided")  # sent to the decider
        self.assertEqual(by["DatasetB"]["exact_match"], ["https://doi.org/10.1234/bbb"])

    def test_r13_confidential_override_in_the_audit_path_and_reason(self):
        import os
        from unittest import mock
        import run
        w = self.ml_work("We evaluate on BenchQA.",
                         [{"text": "BenchQA", "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": "BenchQA"}],
                         types=("dataset_or_benchmark",))
        seen = []
        call = lambda cmd: seen.append(cmd) or 0  # noqa: E731
        with mock.patch.object(run.subprocess, "call", call), mock.patch.dict(
                os.environ, {"PAPERKG_CONFIDENTIAL": "1", "PAPERKG_ENTITY_ALLOW_NETWORK": "1"}):
            run.run_stage("entities", w)
        self.assertNotIn("--offline", seen[-1])
        with mock.patch.object(run.subprocess, "call", call), mock.patch.dict(
                os.environ, {"PAPERKG_CONFIDENTIAL": "1", "PAPERKG_ENTITY_ALLOW_NETWORK": ""}):
            run.run_stage("entities", w, ["--allow-network"])
            self.assertNotIn("--offline", seen[-1])
            self.assertIn("--allow-network", seen[-1])
            run.run_stage("entities", w)
            self.assertIn("--offline", seen[-1])
            # run.py's --offline for a confidential paper is recorded as confidential, not as requested
            entities.cmd_ground(w, offline=True, http_get=recorder())
            rep = json.loads((w / "entities" / "entities_report.json").read_text())
            self.assertEqual(rep["offline_reason"], "confidential")
        with mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": ""}):
            entities.cmd_ground(w, offline=True, http_get=recorder())
            rep = json.loads((w / "entities" / "entities_report.json").read_text())
            self.assertEqual(rep["offline_reason"], "requested")

    # ---- replay of recorded model decisions (follow-up review of the rebased PR)

    def bench_work(self, hits):
        w = self.ml_work("We report results on BenchQA.",
                         [{"text": "BenchQA", "type": "dataset_or_benchmark", "block_id": "jats:b1", "name": "BenchQA"}],
                         types=("dataset_or_benchmark",))
        return w, recorder({"wbsearchentities": (200, json.dumps({"search": hits}))})

    HITS = [{"id": "Q999001", "label": "BenchQA"}, {"id": "Q999002", "label": "BenchQA-2"}]

    def test_entfollow1_replayed_rejection_does_not_hide_new_candidates(self):
        w, get = self.bench_work(self.HITS)
        entities.cmd_ground(w, http_get=get, decider=FakeDecider({"match": "none"}))
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "candidates_rejected")
        entities.cmd_ground(w, http_get=get)  # same candidates, no model: the rejection replays
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "candidates_rejected")
        _, get2 = self.bench_work(self.HITS + [{"id": "Q777", "label": "BenchQA"}])
        entities.cmd_ground(w, http_get=get2)  # a new candidate: asked again
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "undecided")
        req = json.loads((w / "entities" / "decision_requests.json").read_text())["items"]
        self.assertIn("http://www.wikidata.org/entity/Q777", set(req[0]["candidates"].values()))

    def test_entfollow2_latest_model_run_replaces_the_recorded_decision(self):
        w, get = self.bench_work(self.HITS)
        entities.cmd_ground(w, http_get=get, decider=FakeDecider({"match": "c1"}))
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "grounded")
        entities.cmd_ground(w, http_get=get, decider=FakeDecider({}, unsure={"match:ent:dataset_or_benchmark:benchqa"}))
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "undecided")
        entities.cmd_ground(w, http_get=get)  # model-less audit: the stale acceptance does not come back
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "undecided")

    def test_entfollow3_agent_answers_take_precedence_in_model_runs(self):
        w, get = self.bench_work(self.HITS)
        entities.cmd_ground(w, http_get=get)  # writes the request the agent answers
        write(w / "entities" / "decisions.json", {"match:ent:dataset_or_benchmark:benchqa": {"answer": "none"}})
        dec = FakeDecider({"match": "c1"})
        entities.cmd_ground(w, http_get=get, decider=dec)
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "candidates_rejected")
        self.assertNotIn("match:ent:dataset_or_benchmark:benchqa", dec.asked)  # the model was not asked
        entities.cmd_ground(w, http_get=get)
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "candidates_rejected")

    def test_entfollow4_unscoped_agent_none_covers_only_the_request_it_answered(self):
        w, get = self.bench_work(self.HITS)
        entities.cmd_ground(w, http_get=get)  # request: Q999001, Q999002
        write(w / "entities" / "decisions.json", {"match:ent:dataset_or_benchmark:benchqa": {"answer": "none"}})
        entities.cmd_ground(w, http_get=get)
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "candidates_rejected")
        scopes = json.loads((w / "entities" / "decision_scopes.json").read_text())
        self.assertEqual(len(scopes["match:ent:dataset_or_benchmark:benchqa"]), 2)
        entities.cmd_ground(w, http_get=get)  # no request file now: the fixed scope still applies
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "candidates_rejected")
        _, get2 = self.bench_work(self.HITS + [{"id": "Q777", "label": "BenchQA"}])
        entities.cmd_ground(w, http_get=get2)  # a new candidate: asked again
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "undecided")
        entities.cmd_ground(w, http_get=get2)  # the larger request does not widen the old answer
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "undecided")
        req = json.loads((w / "entities" / "decision_requests.json").read_text())
        self.assertIn("rejected", req["note"])

    def test_entfollow4_none_without_any_request_is_not_applied(self):
        w, get = self.bench_work(self.HITS)
        write(w / "entities" / "decisions.json", {"match:ent:dataset_or_benchmark:benchqa": {"answer": "none"}})
        entities.cmd_ground(w, http_get=get)
        self.assertEqual(self.ents(w)["BenchQA"]["grounding_status"], "undecided")

    def test_l6_tool_match_without_a_tier_goes_to_the_decider(self):
        class NoTier(FakeStructsense):
            def candidates(self, query, label, context=None):
                return [candidate("http://x/T1", "rat", "structsense:trusted:x", "odd_type", relation=None,
                                  tool_accepted=True, sha256="ab" * 32, query=query)]
        w = bio_work(self.root)
        entities.cmd_ground(w, grounder=NoTier(), offline=True)
        req = json.loads((w / "entities" / "decision_requests.json").read_text())["items"]
        self.assertIn("match:ent:organism:rat", {it["id"] for it in req})


# ---------------------------------------------------------------- runner hook, end to end with mocked backends


class FakeChatBackend:
    """Stands in for local_llm's openai/anthropic backends: answers by the schema it is given."""
    name = "fake"

    def __init__(self):
        self.calls = []

    def chat_json(self, model, prompt, files, schema, schema_name, out, max_tokens, temperature, think):
        self.calls.append((model, schema_name))
        props = schema.get("properties", {})
        if schema_name == "entity_types":
            return {"decisions": [{"name": "organism", "present": True, "reason": "rats are the subjects"},
                                  {"name": "gene", "present": True, "reason": "a knockout gene"}], "proposed": []}
        if schema_name.startswith("mentions_"):
            return {"mentions": [{"text": "Rats", "type": "organism", "block_id": "jats:b1", "name": "rat"},
                                 {"text": "Gene7", "type": "gene", "block_id": "jats:b1", "name": "Gene7"}]}
        enum = props["answer"]["enum"]
        return {"answer": "related" if "related" in enum else ("c1" if "c1" in enum else enum[0]), "reason": "r"}

    def provenance(self, model, out):
        return {"model": model}


class ChatDeciderConcurrencyTest(unittest.TestCase):
    def test_items_run_in_flight_and_keep_their_answers(self):
        import threading
        import time
        from entity_models import ChatDecider, raw_name

        class Slow:
            def __init__(self):
                self.live = self.peak = 0
                self.names = []
                self.lock = threading.Lock()

            def ask_json(self, prompt, schema, name):
                with self.lock:
                    self.live += 1
                    self.peak = max(self.peak, self.live)
                    self.names.append(name)
                time.sleep(0.05)
                with self.lock:
                    self.live -= 1
                if "boom" in prompt:
                    raise RuntimeError("x")
                return {"answer": schema["properties"]["answer"]["enum"][0], "reason": "r"}, {"id": "agent:m", "name": "m"}

        items = [{"id": f"type:ent:g:{i}", "state": "boom" if i == 3 else "s", "question": "q",
                  "options": {f"o{i}": "x", "none": "n"}} for i in range(8)]
        chat = Slow()
        res = ChatDecider(chat, concurrency=4).decide(items)
        self.assertGreater(chat.peak, 1)
        self.assertLessEqual(chat.peak, 4)
        self.assertEqual(res["type:ent:g:0"]["answer"], "o0")
        self.assertEqual(res["type:ent:g:7"]["answer"], "o7")
        self.assertEqual(res["type:ent:g:3"]["status"], "error")
        self.assertEqual(len(set(chat.names)), 8)  # one raw file per item, none overwritten
        self.assertEqual(raw_name("match:ent:g:0"), raw_name("match:ent:g:0"))
        self.assertNotEqual(raw_name("match:ent:g:0"), raw_name("type:ent:g:0"))
        serial = Slow()
        ChatDecider(serial, concurrency=1).decide(items)
        self.assertEqual(serial.peak, 1)


class FakeOrcdBackend(FakeChatBackend):
    """Adds orcd-llm's batch decide: probabilities per option."""
    name = "orcd"

    def __init__(self):
        super().__init__()
        self.batches = 0

    def batch(self, verb, models, flag, spec, inp, out, threshold):
        self.batches += 1
        rows = []
        for ln in Path(inp).read_text().splitlines():
            r = json.loads(ln)
            opts = list(r["questions"]["decision"]["criteria"])
            pick = "related" if "related" in opts else ("c1" if "c1" in opts else opts[0])
            rows.append({"id": r["id"], "status": "ok", "answers": {"decision": {"probabilities": {pick: 0.93}}}})
        Path(out).write_text("".join(json.dumps(x) + "\n" for x in rows))


class TestRunnerHookEndToEnd(unittest.TestCase):
    """paperkg.py's entity hook builds `entities.py run WORK ...`; run that command in-process with the backend
    mocked, for each backend kind, then replay the recorded decisions in a model-less ground (the audit)."""

    def setUp(self):
        import os
        from unittest import mock
        self.tmp = tempfile.TemporaryDirectory()
        self.w = make_work(Path(self.tmp.name), [block("jats:b1", BIO), block("jats:b2", BIO2)], ["wet_lab_biology"])
        self.env = mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": "", "PAPERKG_ALLOW_REMOTE_CONFIDENTIAL": "",
                                                "PAPERKG_ENTITY_CHAT": "", "PAPERKG_ENTITY_DECIDER": ""})
        self.env.start()
        self.ss = mock.patch("entity_grounders.StructsenseGrounder", lambda *a, **k: FakeStructsense())
        self.ss.start()

    def tearDown(self):
        self.ss.stop()
        self.env.stop()
        self.tmp.cleanup()

    def hook_argv(self, *runner_flags):
        import paperkg
        a = paperkg.build_parser().parse_args(["run", str(self.w), "--models", "chat=m-chat,decider=m-dec",
                                               *runner_flags])
        pipe = paperkg.Pipeline(a, paperkg.parse_models(a.models), execute=lambda argv: 0)
        argv = pipe.entities_argv(self.w)
        self.assertEqual(Path(argv[1]).name, "entities.py")
        return argv

    def run_hook(self, backend, *runner_flags):
        from unittest import mock
        import local_llm
        argv = self.hook_argv(*runner_flags)
        with mock.patch.object(local_llm, "make_backend", lambda a: backend), mock.patch.object(sys, "argv", argv[1:]):
            self.assertEqual(entities.main(), 0)
        return argv

    def check_grounded(self, method):
        by = {e["name"]: e for e in json.loads((self.w / "checks" / "entities.json").read_text())["entities"]}
        self.assertEqual(by["rat"]["groundings"][0]["decided_by"], "tool_rule")
        g = by["Gene7"]["groundings"][0]
        self.assertEqual((g["decided_by"], g["mapping_relation"]), (method, "relatedMatch"))
        types = json.loads((self.w / "entities" / "types.json").read_text())
        self.assertEqual({t["name"] for t in types["types"]}, {"organism", "gene"})

    def test_orcd_backend_uses_batch_decide(self):
        be = FakeOrcdBackend()
        argv = self.run_hook(be, "--backend", "orcd", "--orcd-llm", "/x/orcd_llm.py")
        self.assertEqual(argv[argv.index("--backend") + 1], "orcd")
        self.assertGreater(be.batches, 0)
        self.check_grounded("decider")
        frag = json.loads((self.w / "checks" / "entities.json").read_text())
        self.assertIn("agent:decider-m-dec", {a["id"] for a in frag["agents"]})
        # the audit grounds again without models: the recorded model decisions are replayed, by term
        self.assertEqual(entities.cmd_ground(self.w, offline=True), 0)
        self.check_grounded("decider")

    def test_remote_backends_use_the_decision_model_as_a_choice_call(self):
        for flags in (["--backend", "remote", "--remote-api", "anthropic"],
                      ["--backend", "remote", "--remote-api", "openai", "--base-url", "http://10.0.0.5:8000/v1"]):
            be = FakeChatBackend()
            argv = self.run_hook(be, *flags)
            self.assertIn(argv[argv.index("--backend") + 1], ("anthropic", "openai"))
            # the decision model, not the chat model
            self.assertTrue(any(m == "m-dec" and n.startswith("decide_") for m, n in be.calls), be.calls)
            self.check_grounded("decider")

    def test_confidential_paper_refuses_a_remote_backend(self):
        import os
        from unittest import mock
        argv = self.hook_argv("--backend", "remote", "--remote-api", "anthropic")
        with mock.patch.dict(os.environ, {"PAPERKG_CONFIDENTIAL": "1"}), mock.patch.object(sys, "argv", argv[1:]):
            with self.assertRaises(SystemExit) as cm:
                entities.main()
        self.assertIn("refused in confidential mode", str(cm.exception))
        self.assertFalse((self.w / "entities" / "mentions.json").exists())


try:
    import pyshacl  # noqa: F401
    HAVE_SHACL = True
except ImportError:  # pragma: no cover
    HAVE_SHACL = False


@unittest.skipUnless(HAVE_SHACL, "pyshacl not installed")
class TestEntityShapes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        w = bio_work(Path(cls.tmp.name))
        (w / "extractions" / "verified.json").unlink()  # record links would point outside the example graph
        entities.cmd_ground(w, grounder=FakeStructsense(), offline=True)
        cls.frag = json.loads((w / "checks" / "entities.json").read_text())
        from tests.test_schema_shapes import EXAMPLE
        dv = EXAMPLE["document_versions"][0]["id"]
        for m in cls.frag["entity_mentions"]:
            m["evidence"][0]["source_version"] = dv  # the example graph's document version

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def kg(self, frag=None):
        import merge
        from tests.test_schema_shapes import EXAMPLE
        kg, problems = merge.merge_fragments([("ex", copy.deepcopy(EXAMPLE)), ("entities", copy.deepcopy(frag or self.frag))],
                                             EXAMPLE["paper_id"])
        self.assertEqual(problems, [])
        # (the shared example has its own pre-existing schema notes; only the entity records are checked here)
        self.assertEqual([e for e in merge.schema_errors(kg) if e.startswith(("entit", "agents", "extraction_runs"))], [])
        return kg

    def validate(self, kg):
        from tests.test_schema_shapes import build_and_validate
        problems, rep = build_and_validate(kg)
        self.assertEqual(problems, [])
        return rep

    def test_entity_fragment_conforms(self):
        rep = self.validate(self.kg())
        self.assertTrue(rep["conforms"], json.dumps(rep["violation_summary"], indent=1))

    def test_grounded_without_grounding_is_rejected(self):
        frag = copy.deepcopy(self.frag)
        e = next(x for x in frag["entities"] if x["name"] == "Gene7")
        e["grounding_status"] = "grounded"
        e["exact_match"] = ["http://purl.obolibrary.org/obo/PR_000000009"]
        rep = self.validate(self.kg(frag))
        msgs = list(rep["violation_summary"])
        self.assertTrue(any("E4: an entity marked grounded" in m for m in msgs), msgs)
        self.assertTrue(any("E4: a skos match" in m for m in msgs), msgs)

    def test_mention_without_offsets_is_rejected(self):
        frag = copy.deepcopy(self.frag)
        del frag["entity_mentions"][0]["evidence"][0]["char_start"]
        rep = self.validate(self.kg(frag))
        self.assertTrue(any("E1:" in m for m in rep["violation_summary"]), rep["violation_summary"])

    def test_structsense_grounding_without_version_is_rejected(self):
        frag = copy.deepcopy(self.frag)
        g = next(x for x in frag["entities"] if x["name"] == "rat")["groundings"][0]
        del g["resource_sha256"]
        rep = self.validate(self.kg(frag))
        self.assertTrue(any("E3:" in m for m in rep["violation_summary"]), rep["violation_summary"])


TINY_TTL = """@prefix owl: <http://www.w3.org/2002/07/owl#> .
@prefix rdfs: <http://www.w3.org/2000/01/rdf-schema#> .
@prefix oio: <http://www.geneontology.org/formats/oboInOwl#> .
<http://purl.obolibrary.org/obo/ncbitaxon.owl> a owl:Ontology ;
    owl:versionIRI <http://purl.obolibrary.org/obo/ncbitaxon/2000-01-01/ncbitaxon.owl> .
<http://purl.obolibrary.org/obo/NCBITaxon_10116> a owl:Class ; rdfs:label "Rattus norvegicus" ;
    oio:hasExactSynonym "rat" .
<http://purl.obolibrary.org/obo/NCBITaxon_10114> a owl:Class ; rdfs:label "Rattus" .
"""


class TestStructsenseFixture(unittest.TestCase):
    """The real structsense lookup on a two-class fixture ontology indexed into a temporary lexicon."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        d = Path(cls.tmp.name)
        ss = SKILL.parent / "structsense"
        if not (ss / "scripts" / "concept_mapping.py").exists():
            raise unittest.SkipTest("structsense not in this checkout")
        (d / "onto").mkdir()
        (d / "onto" / "tiny.ttl").write_text(TINY_TTL)
        (d / "onto" / "priority.md").write_text(
            "| Priority | Name | File | CURIE prefix | Namespace | Labels | Notes |\n|---|---|---|---|---|---|---|\n"
            "| 1 | tiny | tiny.ttl | - | - | * | fixture |\n")
        cfg = json.loads((ss / "concept_mapping.json").read_text())
        cfg["trusted_ontologies"].update(directory=str(d / "onto"), priority_file=str(d / "onto" / "priority.md"),
                                         lexicon_dir=str(d / "lex"))
        cfg["curated_mappings"] = {}
        (d / "cm.json").write_text(json.dumps(cfg))
        cls.cfg_path = d / "cm.json"
        from entity_grounders import StructsenseGrounder
        cold = StructsenseGrounder(ss, config=cls.cfg_path)
        if "import failed" in cold.reason:
            raise unittest.SkipTest(cold.reason)
        cls.cold = cold
        import concept_mapping as cm  # structsense, importable once the grounder added its path
        lex = cm.Lexicon(cm.load_config(cls.cfg_path))
        lex.build()
        lex.db().close()
        cls.g = StructsenseGrounder(ss, config=cls.cfg_path)

    @classmethod
    def tearDownClass(cls):
        for g in (getattr(cls, "g", None), getattr(cls, "cold", None)):
            db = getattr(getattr(getattr(g, "tm", None), "lexicon", None), "_db", None)
            if db is not None:
                db.close()
        cls.tmp.cleanup()

    def test_unbuilt_lexicon_is_unavailable(self):
        self.assertFalse(self.cold.available)
        self.assertIn("lexicon not built", self.cold.reason)

    def test_exact_synonym_is_tool_accepted_with_version(self):
        self.assertTrue(self.g.available, self.g.reason)
        c = self.g.candidates("rat", "Species")[0]
        self.assertEqual((c["term"], c["tool_accepted"], c["relation"]),
                         ("http://purl.obolibrary.org/obo/NCBITaxon_10116", True, "exactMatch"))
        self.assertEqual(c["curie"], "NCBITaxon:10116")
        self.assertTrue(c["sha256"])
        self.assertIn("2000-01-01", c["version"])

    def test_route_filters_and_index_candidates_are_not_accepted(self):
        self.assertEqual(self.g.candidates("rat", "Gene"), [])  # Gene routes to HGNC/NCBIGene only
        cands = self.g.candidates("norvegicus rats", "Species")
        self.assertTrue(cands)
        self.assertFalse(any(c["tool_accepted"] for c in cands))


if __name__ == "__main__":
    unittest.main()
