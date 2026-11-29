"""The knowledge flow (piece 5a): personal capture, machine checks, surfacing as discussions, reviews, two-review
admission, withdrawal, the lab graph. No network: an in-memory fake."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from pathlib import Path

import test_lab_colab_people as people  # noqa: E402

colab, sync = people.colab, people.sync
import colab_knowledge as kn  # noqa: E402


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


def cfg():
    c = people.pcfg()
    c["spaces"]["proj"]["stewards"] = ["a", "b"]
    c["tiers"]["restricted"] = ["hush"]
    return c


def node(**kw):
    n = {"statement": "float64 resampling makes 160/160 recordings identical across CPUs", "space": "proj", "tier": "lab",
         "confidence": 0.9, "grounding": ["sensein/proj#650"],
         "conditions": {"data": "public test audio", "method": "reproducible run, pinned versions", "checked": "agent checks",
                        "produced_by": "me with an agent"}}
    n.update(kw)
    return n


class FakeGH:
    def __init__(self, vis=None):
        self.vis = vis or {"proj": "private"}
        self.discussions, self.mutations = [], []

    def get(self, path, cache=False, conditional=True):
        name = path.rsplit("/", 1)[-1]
        if path.startswith("/repos/") and path.count("/") == 3:
            return {"visibility": self.vis[name]} if name in self.vis else None
        return None

    def graphql(self, query, variables=None):
        variables = variables or {}
        if "discussionCategories" in query:
            return {"repository": {"id": "R1", "discussionCategories": {"nodes": [{"id": "C1", "name": "Knowledge", "slug": "knowledge"}]}}}
        if "discussions(first" in query:
            return {"repository": {"discussions": {"pageInfo": {"hasNextPage": False}, "nodes": self.discussions}}}
        if query.lstrip().startswith("mutation"):
            self.mutations.append((query.split("(")[0].split()[-1] if "createDiscussion" not in query else "create", variables))
            if "createDiscussion" in query:
                n = len(self.discussions) + 1
                self.discussions.append({"id": f"D{n}", "number": n, "title": variables["title"], "body": variables["body"],
                                         "closed": False, "url": f"u{n}", "author": {"login": "me"}, "createdAt": "2026-11-29T00:00:00Z",
                                         "lastEditedAt": None, "comments": {"nodes": []}})
                return {"createDiscussion": {"discussion": {"number": n, "url": f"u{n}"}}}
            if "addDiscussionComment" in query:
                d = next(x for x in self.discussions if x["id"] == variables["id"])
                d["comments"]["nodes"].append({"id": "c", "body": variables["body"], "createdAt": "2026-11-29T01:00:00Z",
                                               "lastEditedAt": None, "url": "cu", "author": {"login": self.commenter}})
                return {}
            if "closeDiscussion" in query:
                next(x for x in self.discussions if x["id"] == variables["id"])["closed"] = True
                return {}
        return {}


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.tmp.name
        self.addCleanup(lambda: os.environ.__setitem__("XDG_STATE_HOME", self.old) if self.old else os.environ.pop("XDG_STATE_HOME", None))

    def test_checks_conditions_tier_floor_leaks_and_curator(self) -> None:
        gh = FakeGH()
        self.assertTrue(kn.check(node(), cfg(), gh)["ok"])
        bad = kn.check(node(conditions={"data": "x"}, tier="public"), cfg(), gh)
        self.assertIn("production conditions: missing method", bad["problems"])
        self.assertIn("tier public is looser than its sources (lab)", bad["problems"])
        leak = kn.check(node(statement="see hush results"), cfg(), gh)
        self.assertTrue(any("leak scan" in p for p in leak["problems"]))
        self.assertTrue(any("not found" in p for p in kn.check(node(grounding=["sensein/gone#1"]), cfg(), gh)["problems"]))

    def test_capture_is_personal_and_private_on_disk(self) -> None:
        res = kn.capture(node(), cfg(), "me", FakeGH())
        p = Path(res["path"])
        self.assertTrue(p.exists())
        self.assertEqual(oct(p.stat().st_mode)[-3:], "600")
        self.assertEqual(kn.personal(cfg(), "me")[0]["prov"]["wasAttributedTo"], "me")

    def test_surface_once_and_restricted_or_failing_nodes_stay_personal(self) -> None:
        gh = FakeGH()
        kn.capture(node(recommend="lab"), cfg(), "me", gh)
        kn.capture(node(statement="secret thing", tier="restricted", recommend="lab"), cfg(), "me", gh)
        kn.capture(node(statement="no conditions", conditions={}, recommend="lab"), cfg(), "me", gh)
        kn.capture(node(statement="just mine"), cfg(), "me", gh)  # not recommended
        results = {r["result"].split(":")[0] for r in kn.surface(gh, cfg(), "me")}
        self.assertEqual(results, {"surfaced", "restricted", "not surfaced"})
        self.assertEqual(len(gh.discussions), 1)
        self.assertIn("<!-- colab-knowledge id=", gh.discussions[0]["body"])
        self.assertEqual([r["result"] for r in kn.surface(gh, cfg(), "me") if r["result"] == "already surfaced"], ["already surfaced"])

    def test_two_concurring_reviews_admit_and_the_author_cannot_review(self) -> None:
        gh = FakeGH()
        kn.capture(node(recommend="lab"), cfg(), "me", gh)
        kn.surface(gh, cfg(), "me")
        with self.assertRaises(ValueError):
            gh.commenter = "me"
            kn.review(gh, cfg(), "me", 1, "accept", "mine")
        for who in ("a", "kab"):
            gh.commenter = who
            kn.review(gh, cfg(), who, 1, "accept", "checked the run")
        st = kn.status_of(gh.discussions[0], cfg())
        self.assertEqual((st["outcome"], st["accept"]), ("admitted", ["a", "kab"]))
        g = kn.graph(gh, cfg())
        self.assertEqual(len(g["@graph"]), 1)
        self.assertEqual(g["@graph"][0]["admittedBy"], ["a", "kab"])

    def test_disagreement_edits_and_impersonation_dont_admit(self) -> None:
        gh = FakeGH()
        kn.capture(node(recommend="lab"), cfg(), "me", gh)
        kn.surface(gh, cfg(), "me")
        d = gh.discussions[0]
        d["comments"]["nodes"] += [
            {"body": "**accept** <!-- colab-knowledge-review verdict=accept -->", "author": {"login": "a"}, "createdAt": "2026-11-29T01:00:00Z", "lastEditedAt": None},
            {"body": "by kab: **accept** <!-- colab-knowledge-review verdict=accept -->", "author": {"login": "me"}, "createdAt": "2026-11-29T01:00:00Z", "lastEditedAt": None},
            {"body": "**accept** <!-- colab-knowledge-review verdict=accept -->", "author": {"login": "b"}, "createdAt": "2026-11-29T01:00:00Z", "lastEditedAt": "2026-11-29T02:00:00Z"}]
        st = kn.status_of(d, cfg())
        self.assertEqual((st["accept"], st["ignored_reviews"]), (["a"], 2))  # the author's own and an edited review don't count
        self.assertTrue(st["outcome"].startswith("waiting"))
        d["comments"]["nodes"].append({"body": "**reject** <!-- colab-knowledge-review verdict=reject -->", "author": {"login": "kab"},
                                       "createdAt": "2026-11-29T03:00:00Z", "lastEditedAt": None})
        self.assertEqual(kn.status_of(d, cfg())["outcome"], "lab review (reviewers disagree)")
        d["lastEditedAt"] = "2026-11-29T04:00:00Z"  # the author changed the node after the reviews
        self.assertEqual(kn.status_of(d, cfg())["accept"], [])

    def test_fast_path_only_for_a_space_lead_public_waits_for_review_and_withdraw(self) -> None:
        gh = FakeGH()
        kn.capture(node(recommend="lab"), cfg(), "me", gh)
        kn.capture(node(statement="promote me", recommend="public"), cfg(), "me", gh)
        kn.surface(gh, cfg(), "me")
        with self.assertRaises(ValueError):
            gh.commenter = "kab"
            kn.review(gh, cfg(), "kab", 1, "admit-fast-path", "urgent")
        gh.commenter = "a"
        kn.review(gh, cfg(), "a", 1, "admit-fast-path", "b2aiprep is blocked on it")
        self.assertTrue(kn.status_of(gh.discussions[0], cfg())["outcome"].startswith("admitted (fast path"))
        pub = [d for d in gh.discussions if "promote me" in d["title"]][0]
        self.assertEqual(kn.status_of(pub, cfg())["outcome"], "lab review (public promotion)")
        with self.assertRaises(ValueError):
            kn.withdraw(gh, cfg(), "kab", pub["number"])
        kn.withdraw(gh, cfg(), "me", pub["number"])
        self.assertEqual(kn.status_of(pub, cfg())["outcome"], "withdrawn")

    def test_missing_category_says_how_to_add_it(self) -> None:
        class NoCat(FakeGH):
            def graphql(self, query, variables=None):
                if "discussionCategories" in query:
                    return {"repository": {"id": "R1", "discussionCategories": {"nodes": []}}}
                return super().graphql(query, variables)
        with self.assertRaises(ValueError) as e:
            kn.category(NoCat(), cfg())
        self.assertIn("Categories > New", str(e.exception))

    def test_cmd_capture_and_status(self) -> None:
        gh = FakeGH()
        f = Path(self.tmp.name) / "n.json"
        f.write_text(json.dumps(node()))
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(colab.cmd_knowledge(cfg(), "capture", type("A", (), {"file": str(f), "recommend": "lab"})(),
                                             client=(sync, gh), login="me", out=out, err=err), 0)
        self.assertIn("surfaced", err.getvalue())
        out = io.StringIO()
        self.assertEqual(colab.cmd_knowledge(cfg(), "status", type("A", (), {"number": None})(), client=(sync, gh), login="me",
                                             out=out, err=io.StringIO()), 0)
        self.assertEqual(json.loads(out.getvalue())[0]["outcome"], "waiting for reviews (0 accept, 0 reject)")
