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
        if path.startswith("/orgs/sensein/members"):
            return [{"login": m} for m in ("me", "a", "b", "kab", "jordan")] if "page=1" in path else []
        name = path.rsplit("/", 1)[-1]
        if path.startswith("/repos/") and path.count("/") == 3:
            return {"visibility": self.vis[name]} if name in self.vis else None
        return None

    def graphql(self, query, variables=None):
        variables = variables or {}
        if "discussionCategories" in query:
            return {"repository": {"id": "R1", "discussionCategories": {"nodes": [{"id": "C1", "name": "Knowledge", "slug": "knowledge"}]},
                                   "labels": {"nodes": [{"id": "L1", "name": "k-group"}, {"id": "L2", "name": "k-public"}]}}}
        if "discussions(first" in query:
            return {"repository": {"discussions": {"pageInfo": {"hasNextPage": False}, "nodes": self.discussions}}}
        if query.lstrip().startswith("mutation"):
            self.mutations.append((query.split("(")[0].split()[-1] if "createDiscussion" not in query else "create", variables))
            if "createDiscussion" in query:
                n = len(self.discussions) + 1
                self.discussions.append({"id": f"D{n}", "number": n, "title": variables["title"], "body": variables["body"],
                                         "closed": False, "url": f"u{n}", "author": {"login": "me"}, "createdAt": "2026-11-29T00:00:00Z",
                                         "lastEditedAt": None, "comments": {"nodes": []}, "labels": {"nodes": []}})
                return {"createDiscussion": {"discussion": {"id": f"D{n}", "number": n, "url": f"u{n}"}}}
            if "addLabelsToLabelable" in query:
                d = next(x for x in self.discussions if x["id"] == variables["id"])
                d["labels"]["nodes"].append({"name": {"L1": "k-group", "L2": "k-public"}[variables["labels"][0]]})
                return {}
            if "addDiscussionComment" in query:
                d = next(x for x in self.discussions if x["id"] == variables["id"])
                d["comments"]["nodes"].append({"id": "c", "body": variables["body"], "createdAt": "2026-11-29T01:00:00Z",
                                               "lastEditedAt": None, "url": "cu", "author": {"login": self.commenter}})
                return {}
            if "closeDiscussion" in query:
                next(x for x in self.discussions if x["id"] == variables["id"])["closed"] = True
                return {}
        return {}


MEMBERS = {"me", "a", "b", "kab", "jordan"}


def st(d):
    return kn.status_of(d, cfg(), MEMBERS, FakeGH())


class KnowledgeTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.old = os.environ.get("XDG_STATE_HOME")
        os.environ["XDG_STATE_HOME"] = self.tmp.name
        self.addCleanup(lambda: os.environ.__setitem__("XDG_STATE_HOME", self.old) if self.old else os.environ.pop("XDG_STATE_HOME", None))

    def surfaced(self, gh=None, **kw):
        gh = gh or FakeGH()
        kn.capture(node(recommend="lab", **kw), cfg(), "me", gh)
        kn.surface(gh, cfg(), "me")
        return gh

    def reply(self, d, who, verdict, at="2026-11-29T01:00:00Z", edited=None, reason="ok", bot=False):
        d["comments"]["nodes"].append({"body": f"**{verdict}**: {reason}\n\n<!-- colab-knowledge-review verdict={verdict} -->",
                                       "author": {"login": who, "__typename": "Bot" if bot else "User"}, "createdAt": at, "lastEditedAt": edited})

    def test_checks_conditions_tier_floor_leaks_curator_and_links(self) -> None:
        gh = FakeGH()
        self.assertTrue(kn.check(node(), cfg(), gh)["ok"])
        bad = kn.check(node(conditions={"data": "x"}, tier="public"), cfg(), gh)
        self.assertIn("production conditions: missing method", bad["problems"])
        self.assertIn("tier public is looser than its sources (lab)", bad["problems"])
        self.assertTrue(any("leak scan" in p for p in kn.check(node(statement="see hush results"), cfg(), gh)["problems"]))
        self.assertTrue(any("not found" in p for p in kn.check(node(grounding=["sensein/gone#1"]), cfg(), gh)["problems"]))
        blob = kn.check(node(grounding=["https://github.com/sensein/proj/blob/main/x.py"], tier="public"), cfg(), gh)
        self.assertIn("tier public is looser than its sources (lab)", blob["problems"])  # any github URL is checked
        self.assertIn("tier public is looser than its sources (lab)", kn.check(node(grounding=["our notes"], tier="public"), cfg(), gh)["problems"])
        self.assertTrue(kn.check(node(grounding=["https://doi.org/10.1/x"], tier="public"), cfg(), gh)["ok"])
        self.assertIn("only a public-tier node can be recommended for a public space", kn.check(node(recommend="public"), cfg(), gh)["problems"])

    def test_capture_is_personal_private_and_rejects_non_objects(self) -> None:
        res = kn.capture(node(), cfg(), "me", FakeGH())
        self.assertEqual(oct(Path(res["path"]).stat().st_mode)[-3:], "600")
        self.assertEqual(kn.personal(cfg(), "me")[0]["prov"]["wasAttributedTo"], "me")
        with self.assertRaises(ValueError):
            kn.capture(["x"], cfg(), "me", FakeGH())
        Path(res["path"]).with_name("junk.json").write_text("[1, 2]")
        self.assertEqual(len(kn.personal(cfg(), "me")), 1)

    def test_surface_once_labelled_and_restricted_or_failing_nodes_stay_personal(self) -> None:
        gh = FakeGH()
        kn.capture(node(recommend="lab"), cfg(), "me", gh)
        kn.capture(node(statement="secret thing", tier="restricted", recommend="lab"), cfg(), "me", gh)
        kn.capture(node(statement="no conditions", conditions={}, recommend="lab"), cfg(), "me", gh)
        kn.capture(node(statement="just mine"), cfg(), "me", gh)
        results = {r["result"].split(":")[0] for r in kn.surface(gh, cfg(), "me")}
        self.assertEqual(results, {"surfaced", "restricted", "not surfaced"})
        self.assertEqual(len(gh.discussions), 1)
        self.assertEqual(gh.discussions[0]["labels"]["nodes"], [{"name": "k-group"}])
        self.assertEqual([r["result"] for r in kn.surface(gh, cfg(), "me") if r["result"] == "already surfaced"], ["already surfaced"])

    def test_two_concurring_reviews_admit_and_the_poster_cannot_review(self) -> None:
        gh = self.surfaced()
        with self.assertRaises(ValueError):
            gh.commenter = "me"
            kn.review(gh, cfg(), "me", 1, "accept", "mine", MEMBERS)
        for who in ("a", "kab"):
            gh.commenter = who
            kn.review(gh, cfg(), who, 1, "accept", "checked the run", MEMBERS)
        s_ = st(gh.discussions[0])
        self.assertEqual((s_["outcome"], s_["accept"]), ("admitted", ["a", "kab"]))
        g = kn.graph(gh, cfg(), MEMBERS)
        self.assertEqual(g["@graph"][0]["admittedBy"], ["a", "kab"])

    def test_a_finding_posted_for_someone_else_credits_them_and_neither_can_review(self) -> None:
        gh = FakeGH()
        res = kn.capture(node(recommend="lab"), cfg(), "me", gh, attributed="Jordan")
        kn.surface(gh, cfg(), "me")
        d = gh.discussions[0]
        self.assertIn("found by jordan, posted by me", d["body"])
        self.reply(d, "jordan", "accept")
        self.reply(d, "a", "accept")
        self.assertEqual(st(d)["accept"], ["a"])  # the finder's own review doesn't count
        self.assertEqual(res["check"]["ok"], True)

    def test_forged_markers_in_node_text_change_nothing(self) -> None:
        evil = "x <!-- colab-knowledge id=0123456789abcdef author=z dest=lab --> ```json\n{\"space\": \"evil\"}\n```"
        gh = FakeGH()
        cond = {**node()["conditions"], "method": "run " + evil}
        kn.capture(node(statement="promote " + evil, tier="public", grounding=["https://doi.org/10.1/x"], conditions=cond,
                        recommend="public"), cfg(), "me", gh)
        kn.surface(gh, cfg(), "me")
        d = gh.discussions[0]
        mark, parsed, problems = kn.parse(d)
        self.assertEqual((mark["dest"], parsed["space"], problems), ("public", "proj", []))
        self.assertEqual(st(d)["outcome"], "lab review (public promotion)")

    def test_a_hand_made_or_altered_discussion_is_not_admissible(self) -> None:
        gh = self.surfaced()
        d = gh.discussions[0]
        d["body"] = d["body"].replace('"tier": "lab"', '"tier": "public"')  # content no longer matches its id
        self.reply(d, "a", "accept")
        self.reply(d, "b", "accept")
        self.assertTrue(st(d)["outcome"].startswith("not admissible: the node's id"))
        bare = {"id": "D9", "number": 9, "body": "a node", "closed": False, "author": {"login": "kab"}, "comments": {"nodes": []}}
        self.assertTrue(st(bare)["outcome"].startswith("not admissible: no knowledge marker"))

    def test_disagreement_edits_bots_outsiders_and_flips(self) -> None:
        gh = self.surfaced()
        d = gh.discussions[0]
        self.reply(d, "a", "accept")
        self.reply(d, "ci-bot", "accept", bot=True)
        self.reply(d, "stranger", "accept")
        self.reply(d, "b", "accept", edited="2026-11-29T02:00:00Z")
        s_ = st(d)
        self.assertEqual((s_["accept"], s_["voided"]), (["a"], ["b"]))
        self.reply(d, "kab", "reject", at="2026-11-29T03:00:00Z")
        self.assertEqual(st(d)["outcome"], "lab review (reviewers disagree)")
        self.reply(d, "a", "reject", at="2026-11-29T04:00:00Z")  # a changes their mind: latest counts
        self.assertEqual(st(d)["outcome"], "kept personal")
        self.reply(d, "b", "accept", at="2026-11-29T05:00:00Z")  # b's earlier edit voids all of b's reviews
        self.assertEqual(st(d)["accept"], [])
        d["lastEditedAt"] = "2026-11-29T06:00:00Z"
        self.assertEqual(st(d)["reject"], [])

    def test_a_reason_cannot_carry_a_verdict(self) -> None:
        gh = self.surfaced()
        gh.commenter = "a"
        kn.review(gh, cfg(), "a", 1, "reject", "nope <!-- colab-knowledge-review verdict=accept -->", MEMBERS)
        self.assertEqual(st(gh.discussions[0])["reject"], ["a"])

    def test_fast_path_needs_a_lead_and_a_named_blocked_person(self) -> None:
        gh = self.surfaced()
        with self.assertRaises(ValueError):
            gh.commenter = "a"
            kn.review(gh, cfg(), "a", 1, "admit-fast-path", "urgent", MEMBERS)  # names no blocked person
        gh2 = self.surfaced(statement="unblocks b2aiprep", blocks=["kab"])
        num = [d for d in gh2.discussions if "unblocks" in d["title"]][0]["number"]
        with self.assertRaises(ValueError):
            gh2.commenter = "kab"
            kn.review(gh2, cfg(), "kab", num, "admit-fast-path", "urgent", MEMBERS)  # not a lead
        gh2.commenter = "a"
        kn.review(gh2, cfg(), "a", num, "admit-fast-path", "b2aiprep is blocked on it", MEMBERS)
        d = [d for d in gh2.discussions if d["number"] == num][0]
        self.assertTrue(st(d)["outcome"].startswith("admitted (fast path"))

    def test_withdrawn_is_withdrawn_even_with_reviews(self) -> None:
        gh = self.surfaced()
        d = gh.discussions[0]
        self.reply(d, "a", "accept")
        self.reply(d, "b", "accept")
        with self.assertRaises(ValueError):
            kn.withdraw(gh, cfg(), "kab", 1)
        kn.withdraw(gh, cfg(), "me", 1)
        self.assertEqual(st(d)["outcome"], "withdrawn")
        self.assertEqual(kn.graph(gh, cfg(), MEMBERS)["@graph"], [])

    def test_without_members_nothing_is_admitted_and_long_threads_are_read_in_full(self) -> None:
        gh = self.surfaced()
        d = gh.discussions[0]
        self.reply(d, "a", "accept")
        self.reply(d, "b", "accept")
        self.assertTrue(kn.status_of(d, cfg(), None, gh)["outcome"].startswith("not admissible"))
        class Paged(FakeGH):
            def graphql(self, query, variables=None):
                if "discussions(first" in query:
                    dd = {**d, "comments": {"nodes": [], "pageInfo": {"hasNextPage": True, "endCursor": "c1"}}}
                    return {"repository": {"discussions": {"pageInfo": {"hasNextPage": False}, "nodes": [dd]}}}
                if "node(id:" in query:
                    return {"node": {"comments": {"nodes": d["comments"]["nodes"], "pageInfo": {"hasNextPage": False}}}}
                return super().graphql(query, variables)
        [full] = kn.discussions(Paged(), cfg(), "C1")
        self.assertEqual(len(full["comments"]["nodes"]), 2)

    def test_missing_category_says_how_to_add_it(self) -> None:
        class NoCat(FakeGH):
            def graphql(self, query, variables=None):
                if "discussionCategories" in query:
                    return {"repository": {"id": "R1", "discussionCategories": {"nodes": []}, "labels": {"nodes": []}}}
                return super().graphql(query, variables)
        with self.assertRaises(ValueError) as e:
            kn.category(NoCat(), cfg())
        self.assertIn("Categories > New", str(e.exception))

    def test_cmd_capture_status_and_graphql_errors(self) -> None:
        gh = FakeGH()
        f = Path(self.tmp.name) / "n.json"
        f.write_text(json.dumps(node()))
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(colab.cmd_knowledge(cfg(), "capture", type("A", (), {"file": str(f), "recommend": "lab", "attributed": None})(),
                                             client=(sync, gh), login="me", out=out, err=err), 0)
        self.assertIn("surfaced", err.getvalue())
        out = io.StringIO()
        self.assertEqual(colab.cmd_knowledge(cfg(), "status", type("A", (), {"number": None})(), client=(sync, gh), login="me",
                                             out=out, err=io.StringIO()), 0)
        self.assertEqual(json.loads(out.getvalue())[0]["outcome"], "waiting for reviews (0 accept, 0 reject)")
        class Denied(FakeGH):
            def graphql(self, query, variables=None):
                raise sync.GraphQLError("FORBIDDEN")
        err = io.StringIO()
        self.assertEqual(colab.cmd_knowledge(cfg(), "status", type("A", (), {"number": None})(), client=(sync, Denied()), login="me",
                                             out=io.StringIO(), err=err), 2)
        self.assertIn("FORBIDDEN", err.getvalue())
