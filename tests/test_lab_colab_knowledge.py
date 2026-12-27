"""The knowledge flow (piece 5a): personal capture, machine checks, surfacing as discussions, reviews, two-review
admission, withdrawal, the lab graph. No network: an in-memory fake."""
from __future__ import annotations

import io
import json
import os
import tempfile
import unittest
from unittest import mock
from pathlib import Path

import test_lab_colab_people as people  # noqa: E402

colab, sync = people.colab, people.sync
import colab_knowledge as kn  # noqa: E402


REAL = colab._gh_json


def setUpModule() -> None:
    people.setUpModule()
    seen = {"proj": "private", "lab-colab": "private", "pub": "public"}  # what the names check in front of a post reads
    colab._gh_json = lambda args: {"visibility": seen[args[1].split("/")[-1]]} if args[1].split("/")[-1] in seen else None


def tearDownModule() -> None:
    colab._gh_json = REAL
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
        if path.startswith("/orgs/sensein/outside_collaborators"):
            return None if getattr(self, "no_outside", False) else [{"login": "collab"}]
        if path.startswith("/orgs/sensein/members"):
            return [{"login": m} for m in ("me", "a", "b", "kab", "jordan")] if "page=1" in path else []
        name = path.rsplit("/", 1)[-1]
        if path.startswith("/repos/") and path.count("/") == 3:
            return {"visibility": self.vis[name]} if name in self.vis else None
        return None

    def graphql(self, query, variables=None):
        variables = variables or {}
        if ("hasDiscussionsEnabled" in query or "discussionCategories" in query) and variables.get("name") not in (None, "lab-colab"):
            return {"repository": {"id": "R2", "isPrivate": True, "hasDiscussionsEnabled": True, "discussionCategories": {"nodes": []}}}
        if "discussionCategories" in query:
            return {"repository": {"id": "R1", "isPrivate": True, "discussionCategories": {"nodes": [{"id": "C1", "name": "Knowledge", "slug": "knowledge"}]},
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

    def test_two_concurring_reviews_admit(self) -> None:
        gh = self.surfaced()
        for who in ("a", "kab"):
            gh.commenter = who
            kn.review(gh, cfg(), who, 1, "accept", "checked the run", MEMBERS)
        s_ = st(gh.discussions[0])
        self.assertEqual((s_["outcome"], s_["accept"]), ("admitted", ["a", "kab"]))
        g = kn.graph(gh, cfg(), MEMBERS)
        self.assertEqual(g["@graph"][0]["admittedBy"], ["a", "kab"])

    def test_a_finding_posted_for_someone_else_credits_them_and_finder_and_poster_may_vote(self) -> None:
        gh = FakeGH()
        res = kn.capture(node(recommend="lab"), cfg(), "me", gh, attributed="Jordan")
        kn.surface(gh, cfg(), "me", members=MEMBERS)
        d = gh.discussions[0]
        self.assertIn("found by @jordan, posted by me", d["body"])  # never a self-mention
        self.reply(d, "jordan", "accept")
        self.reply(d, "me", "accept")
        self.assertEqual((st(d)["accept"], st(d)["outcome"]), (["jordan", "me"], "admitted"))  # any two, finder and poster included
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
        self.assertEqual(st(d)["outcome"], "waiting for reviews (0 accept, 0 reject)")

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
        self.reply(d, "departed", "accept", edited="2026-11-29T00:40:00Z")  # not a member now; edited, so voided
        self.reply(d, "b", "accept", edited="2026-11-29T02:00:00Z")
        s_ = st(d)
        self.assertEqual((s_["accept"], s_["voided"]), (["a"], ["b", "departed"]))
        self.reply(d, "kab", "reject", at="2026-11-29T03:00:00Z")
        self.assertEqual(st(d)["outcome"], "lab review (reviewers disagree)")
        self.reply(d, "a", "reject", at="2026-11-29T04:00:00Z")  # a changes their mind: latest counts
        self.assertEqual(st(d)["outcome"], "kept personal")
        self.reply(d, "b", "accept", at="2026-11-29T05:00:00Z")  # b's edit voided what came before it, not this later vote
        self.assertEqual(st(d)["accept"], ["b"])
        d["lastEditedAt"] = "2026-11-29T06:00:00Z"
        self.assertEqual(st(d)["reject"], [])

    def test_review_by_someone_who_has_left_still_counts_and_public_needs_a_group_lead(self) -> None:
        gh = self.surfaced()
        d = gh.discussions[0]
        self.reply(d, "a", "accept"); self.reply(d, "departed", "accept")
        self.assertEqual(st(d)["outcome"], "admitted")

    def test_public_promotion_takes_two_reviews_not_the_fast_path(self) -> None:
        gh = FakeGH(vis={"proj": "public"})
        kn.capture(node(recommend="public", tier="public", blocks=["kab"]), cfg(), "me", gh)
        kn.surface(gh, cfg(), "me", members=MEMBERS)
        d = gh.discussions[0]
        sp = lambda d: kn.status_of(d, cfg(), MEMBERS, gh)
        self.reply(d, "a", "admit-fast-path")
        self.assertTrue(sp(d)["outcome"].startswith("waiting"), sp(d)["outcome"])
        gh.commenter = "a"
        with self.assertRaises(ValueError):
            kn.review(gh, cfg(), "a", 1, "admit-fast-path", "ok", MEMBERS)
        self.reply(d, "a", "accept", at="2026-11-29T02:00:00Z"); self.reply(d, "kab", "accept", at="2026-11-29T03:00:00Z")
        self.assertTrue(sp(d)["outcome"].startswith("accepted for public"))
        self.assertTrue(kn.graph(gh, cfg(), MEMBERS)["@graph"][0]["acceptedForPublic"])
        self.reply(d, "b", "reject", at="2026-11-29T04:00:00Z")
        self.assertEqual(sp(d)["outcome"], "lab review (reviewers disagree)")

    def test_public_knowledge_repo_is_refused(self) -> None:
        class Public(FakeGH):
            def graphql(self, query, variables=None):
                r = super().graphql(query, variables)
                if "discussionCategories" in query:
                    r["repository"]["isPrivate"] = False
                return r
        with self.assertRaises(ValueError) as e:
            kn.category(Public(), cfg())
        self.assertIn("BrainKB", str(e.exception))

    def test_reviewers_fall_back_to_group_leads_when_space_leads_found_or_posted_it(self) -> None:
        c = cfg(); c["spaces"]["proj"]["stewards"] = ["me", "jordan"]; c["org"]["leads"] = ["me", "kab", "b"]
        gh = FakeGH()
        kn.capture(node(recommend="lab", curator="me"), c, "me", gh, attributed="jordan")
        kn.surface(gh, c, "me", members=MEMBERS)
        [w] = kn.waiting_knowledge(gh, c, MEMBERS)
        self.assertEqual(w["ask"], ["b", "kab"])
        self.assertIn("group leads", w["why"])

    def test_outside_collaborators_never_count_and_unknown_list_means_members_only(self) -> None:
        gh = self.surfaced()
        d = gh.discussions[0]
        self.reply(d, "a", "accept"); self.reply(d, "collab", "accept")
        self.assertEqual(st(d)["accept"], ["a"])
        d["comments"]["nodes"].pop()
        self.reply(d, "departed", "accept")
        g = FakeGH(); g.no_outside = True
        self.assertEqual(kn.status_of(d, cfg(), MEMBERS, g)["accept"], ["a"])
        self.assertEqual(kn.status_of(d, cfg(), MEMBERS, FakeGH())["accept"], ["a", "departed"])

    def test_one_accept_in_a_one_lead_space_still_asks_enough_people(self) -> None:
        c = cfg(); c["spaces"]["proj"]["stewards"] = ["a"]; c["org"]["leads"] = ["kab", "b"]
        gh = FakeGH()
        kn.capture(node(recommend="lab", curator="a"), c, "me", gh)
        kn.surface(gh, c, "me", members=MEMBERS)
        self.reply(gh.discussions[0], "a", "accept")
        [w] = kn.waiting_knowledge(gh, c, MEMBERS)
        self.assertEqual(w["ask"], ["b", "kab"])

    def test_wrong_types_are_not_admissible_not_a_crash(self) -> None:
        self.assertIn("wrong type for space", kn.check(node(space=["x"]), cfg(), FakeGH())["problems"][0])
        self.assertIn("wrong type for blocks", kn.check(node(blocks=[{}]), cfg(), FakeGH())["problems"][0])
        gh = self.surfaced()
        n = {**json.loads(gh.discussions[0]["body"].split("```json\n")[1].split("\n```")[0]), "space": ["x"]}
        n["id"] = kn.node_id(n)
        gh.discussions.append({**gh.discussions[0], "id": "B", "number": 2, "comments": {"nodes": []},
                               "body": kn.body_for(kn.sanitise({**n, "space": "proj"}), "me", "lab").replace('"space": "proj"', '"space": ["x"]')})
        self.assertIn("wrong type", st(gh.discussions[1])["outcome"])
        self.assertEqual(len(kn.waiting_knowledge(gh, cfg(), MEMBERS)), 1)
        kn.graph(gh, cfg(), MEMBERS)


    def react(self, d, who, content, at="2026-11-29T01:30:00Z"):
        d.setdefault("reactions", {"totalCount": 0, "nodes": []})
        d["reactions"]["nodes"].append({"content": content, "createdAt": at, "user": {"login": who}})
        d["reactions"]["totalCount"] = len(d["reactions"]["nodes"])

    def test_reactions_are_votes_latest_per_person_and_thumbs_down_wants_a_reason(self) -> None:
        gh = self.surfaced()
        d = gh.discussions[0]
        self.react(d, "a", "THUMBS_UP"); self.react(d, "kab", "THUMBS_UP"); self.react(d, "b", "HEART")
        self.assertEqual((st(d)["outcome"], st(d)["accept"]), ("admitted", ["a", "kab"]))
        self.react(d, "collab", "THUMBS_DOWN"); self.react(d, "dependabot[bot]", "THUMBS_DOWN")
        self.assertEqual(st(d)["outcome"], "admitted")              # outsiders and bots don't vote
        self.react(d, "b", "THUMBS_DOWN")
        s_ = st(d)
        self.assertEqual((s_["outcome"], s_["reject_reason_missing"]), ("lab review (reviewers disagree)", ["b"]))
        d["comments"]["nodes"].append({"body": "the run used old data", "author": {"login": "b"}, "createdAt": "2026-11-29T01:40:00Z"})
        self.assertEqual(st(d)["reject_reason_missing"], [])
        self.reply(d, "kab", "reject", at="2026-11-29T02:00:00Z")    # a later review replaces kab's 👍
        self.assertEqual(st(d)["accept"], ["a"])
        d["lastEditedAt"] = "2026-11-29T03:00:00Z"                  # the node changed: earlier votes lapse
        self.assertEqual((st(d)["accept"], st(d)["reject"]), ([], []))
        d["reactions"]["totalCount"] = 500
        self.assertIn("too many reactions", st(d)["outcome"])

    def test_fast_path_is_never_the_finder_or_poster_and_reasons_must_follow_the_vote(self) -> None:
        c = cfg(); c["spaces"]["proj"]["stewards"] = ["me", "a"]
        gh = FakeGH()
        kn.capture(node(recommend="lab", blocks=["kab"]), c, "me", gh)
        kn.surface(gh, c, "me", members=MEMBERS)
        d = gh.discussions[0]
        gh.commenter = "me"
        with self.assertRaises(ValueError):
            kn.review(gh, c, "me", 1, "admit-fast-path", "mine", MEMBERS)
        self.reply(d, "me", "admit-fast-path")
        self.assertTrue(kn.status_of(d, c, MEMBERS, gh)["outcome"].startswith("waiting"))
        self.reply(d, "a", "admit-fast-path", at="2026-11-29T01:10:00Z")
        self.assertTrue(kn.status_of(d, c, MEMBERS, gh)["outcome"].startswith("admitted (fast path"))
        gh2 = self.surfaced()
        d2 = gh2.discussions[0]
        d2["comments"]["nodes"].append({"body": "early thoughts", "author": {"login": "b"}, "createdAt": "2026-11-29T00:30:00Z"})
        d2["lastEditedAt"] = "2026-11-29T00:45:00Z"
        self.react(d2, "b", "THUMBS_DOWN", at="2026-11-29T01:00:00Z")
        self.assertEqual(st(d2)["reject_reason_missing"], ["b"])   # a reply on an earlier version isn't the reason
        self.reply(d2, "kab", "reject", at="2026-11-29T01:05:00Z")
        self.react(d2, "kab", "THUMBS_DOWN", at="2026-11-29T01:06:00Z")
        self.assertNotIn("kab", st(d2)["reject_reason_missing"])  # their reject review gave the reason
        self.react(d2, "a", "THUMBS_UP", at="2026-11-29T00:40:00Z")
        self.assertEqual(st(d2)["lapsed"], ["a"])                  # voted before the edit: cast again

    def test_people_facing_text_says_what_to_ask_not_a_command(self) -> None:
        gh = self.surfaced()
        self.assertNotIn("colab.py", gh.discussions[0]["body"].split("<details>")[0])
        gh2 = FakeGH(); gh2.commenter = "me"
        kn.agenda_add(gh2, cfg(), "me", "x", "y", MEMBERS)
        self.assertNotIn("colab.py", gh2.discussions[0]["body"])
        gh2.discussions[0]["comments"]["nodes"].append({"body": "Y, because Z <!-- colab-agenda-add -->", "author": {"login": "a"},
                                                        "createdAt": "2026-11-29T02:00:00Z", "lastEditedAt": None, "url": "h"})
        self.assertEqual(kn.agenda(gh2, cfg(), MEMBERS)["added"][-1]["text"], "Y, because Z")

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
                    return {"repository": {"id": "R1", "isPrivate": True, "discussionCategories": {"nodes": []}, "labels": {"nodes": []}}}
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


class AgendaTests(unittest.TestCase):
    """Piece 5b: the lab review agenda and knowledge-review asks."""
    setUp, surfaced, reply = KnowledgeTests.setUp, KnowledgeTests.surfaced, KnowledgeTests.reply

    def test_statement_cap_is_1000(self) -> None:
        self.assertEqual(len(kn.sanitise(node(statement="x" * 1500))["statement"]), 1000)

    def test_add_creates_agenda_once_and_only_members_add_or_close(self) -> None:
        gh = FakeGH()
        gh.commenter = "me"
        kn.agenda_add(gh, cfg(), "me", "plugin release tags", "needs a joint call", MEMBERS)
        kn.agenda_add(gh, cfg(), "me", "who leads", "group leads unset", MEMBERS)
        self.assertEqual([d["title"] for d in gh.discussions], [kn.AGENDA_TITLE])
        with self.assertRaises(ValueError):
            kn.agenda_add(gh, cfg(), "stranger", "x", "y", MEMBERS)
        with self.assertRaises(ValueError):
            kn.agenda_add(gh, cfg(), "me", "x", " ", MEMBERS)
        with self.assertRaises(ValueError):
            kn.agenda_close(gh, cfg(), "stranger", "", MEMBERS)
        a = kn.agenda(gh, cfg(), MEMBERS)
        self.assertEqual(len(a["added"]), 2)
        self.assertIn("plugin release tags", a["added"][0]["text"])

    def test_close_starts_a_new_agenda_and_outsider_or_edited_items_are_ignored(self) -> None:
        gh = FakeGH()
        gh.commenter = "me"
        kn.agenda_add(gh, cfg(), "me", "old item", "decided", MEMBERS)
        ag = gh.discussions[0]
        ag["comments"]["nodes"][0]["createdAt"] = "2026-11-28T00:00:00Z"
        kn.agenda_close(gh, cfg(), "me", "held", MEMBERS)
        ag["comments"]["nodes"][1]["createdAt"] = "2026-11-28T12:00:00Z"
        kn.agenda_add(gh, cfg(), "me", "new item", "open", MEMBERS)
        ag["comments"]["nodes"].append({"body": "**spam**: x\n\n<!-- colab-agenda-add -->", "createdAt": "2026-11-29T02:00:00Z",
                                        "author": {"login": "outsider"}, "url": "o", "lastEditedAt": None})
        ag["comments"]["nodes"].append({"body": "Lab review held.\n\n<!-- colab-agenda-closed -->", "createdAt": "2026-11-29T03:00:00Z",
                                        "author": {"login": "outsider"}, "url": "o2", "lastEditedAt": None})
        a = kn.agenda(gh, cfg(), MEMBERS)
        self.assertEqual([x["text"].split("**")[1] for x in a["added"]], ["new item"])
        self.assertEqual(a["since_last_meeting"], "2026-11-28T12:00:00Z")

    def test_lookalike_agenda_from_outsider_is_ignored(self) -> None:
        gh = FakeGH()
        gh.discussions.append({"id": "X", "number": 9, "title": kn.AGENDA_TITLE, "body": "", "closed": False, "url": "x",
                               "author": {"login": "outsider"}, "createdAt": "2026-01-01T00:00:00Z", "lastEditedAt": None,
                               "comments": {"nodes": [{"body": "**evil**: y\n\n<!-- colab-agenda-add -->", "author": {"login": "me"},
                                                       "createdAt": "2026-01-02T00:00:00Z", "lastEditedAt": None, "url": "e"}]},
                               "labels": {"nodes": []}})
        self.assertEqual(kn.agenda(gh, cfg(), MEMBERS)["added"], [])
        gh.commenter = "me"
        kn.agenda_add(gh, cfg(), "me", "real", "item", MEMBERS)
        self.assertEqual(len([d for d in gh.discussions if d["title"] == kn.AGENDA_TITLE]), 2)

    def test_agenda_sorts_knowledge_into_discussion_and_record(self) -> None:
        gh = self.surfaced()                         # waiting, fresh: neither
        self.surfaced(gh, statement="second finding, reviewers disagree")
        self.surfaced(gh, statement="third finding, admitted")
        self.surfaced(gh, statement="fourth finding, stale")
        d1, d2, d3, d4 = gh.discussions
        self.reply(d2, "a", "accept"); self.reply(d2, "b", "reject")
        self.reply(d3, "a", "accept"); self.reply(d3, "kab", "accept")
        d4["createdAt"] = "2026-11-01T00:00:00Z"
        from datetime import datetime, timezone
        a = kn.agenda(gh, cfg(), MEMBERS, now_t=datetime(2026, 11, 29, 12, tzinfo=timezone.utc))
        self.assertEqual(sorted(x["number"] for x in a["discuss"]), [2, 4])
        self.assertEqual([x["number"] for x in a["record"]], [3])
        text = "\n".join(kn.agenda_lines(a))
        self.assertIn("For the record", text)
        self.assertIn("by a, kab", text)

    def test_unblock_asks_space_leads_but_not_finder_poster_or_reviewer(self) -> None:
        import colab_unblock as unblock
        from datetime import datetime, timezone
        gh = self.surfaced(statement="lead review wanted")
        now = datetime(2026, 11, 30, tzinfo=timezone.utc)
        asks, notes = {}, []
        unblock._knowledge_asks(gh, cfg(), "a", MEMBERS, now, asks, notes)
        self.assertEqual([x["kind"] for x in asks.values()], ["knowledge_review"])
        self.assertIn("vote on it", unblock.suggest(next(iter(asks.values()))))
        self.assertNotIn("colab.py", unblock.suggest(next(iter(asks.values()))))
        for who in ("me", "kab"):                    # the poster; not a lead of proj
            asks = {}
            unblock._knowledge_asks(gh, cfg(), who, MEMBERS, now, asks, notes)
            self.assertEqual(asks, {})
        self.reply(gh.discussions[0], "a", "accept")
        asks = {}
        unblock._knowledge_asks(gh, cfg(), "a", MEMBERS, now, asks, notes)
        self.assertEqual(asks, {})

    def outsider_node(self, gh, body=None, who="outsider"):
        n = kn.sanitise({**node(), "id": "evil", "curator": "a"})
        gh.discussions.append({"id": "E", "number": 77, "title": "[knowledge] x", "closed": False, "url": "e",
                               "body": body if body is not None else kn.body_for(n, who, "lab"),
                               "author": {"login": who}, "createdAt": "2026-11-01T00:00:00Z", "lastEditedAt": None,
                               "comments": {"nodes": []}, "labels": {"nodes": []}})

    def test_outsider_nodes_and_spam_stay_off_asks_agenda_and_graph(self) -> None:
        import colab_unblock as unblock
        from datetime import datetime, timezone
        gh = FakeGH()
        self.outsider_node(gh)
        self.assertIn("the poster isn't a lab member", st(gh.discussions[0])["outcome"])
        asks = {}
        unblock._knowledge_asks(gh, cfg(), "a", MEMBERS, datetime(2026, 11, 30, tzinfo=timezone.utc), asks, [])
        self.assertEqual(asks, {})
        self.outsider_node(gh, body="spam")
        a = kn.agenda(gh, cfg(), MEMBERS, now_t=datetime(2026, 11, 30, tzinfo=timezone.utc))
        self.assertEqual((a["discuss"], a["ignored_discussions"]), ([], 2))
        self.assertIn("not nodes posted by members", "\n".join(kn.agenda_lines(a)))

    def test_admitted_node_survives_its_poster_leaving_and_free_text_never_pings(self) -> None:
        gh = self.surfaced(statement="cc @torvalds @sensein/all")
        d = gh.discussions[0]
        self.assertNotIn("@torvalds", d["body"].split("<details>")[0])
        self.assertNotIn("@torvalds", d["title"])
        self.reply(d, "a", "accept"); self.reply(d, "kab", "accept")
        self.assertEqual(kn.status_of(d, cfg(), MEMBERS - {"me"}, FakeGH())["outcome"], "admitted")
        d["comments"]["nodes"].clear()
        self.assertIn("isn't a lab member", kn.status_of(d, cfg(), MEMBERS - {"me"}, FakeGH())["outcome"])

    def test_agenda_needs_marker_cant_be_withdrawn_and_status_skips_it(self) -> None:
        gh = FakeGH()
        gh.commenter = "me"
        gh.discussions.append({"id": "T", "number": 5, "title": kn.AGENDA_TITLE, "body": "retitled, no marker", "closed": False,
                               "url": "t", "author": {"login": "me"}, "createdAt": "2026-01-01T00:00:00Z", "lastEditedAt": None,
                               "comments": {"nodes": [{"body": "**old**: x\n\n<!-- colab-agenda-add -->", "author": {"login": "me"},
                                                       "createdAt": "2026-01-02T00:00:00Z", "lastEditedAt": None, "url": "o"}]},
                               "labels": {"nodes": []}})
        kn.agenda_add(gh, cfg(), "me", "real", "item", MEMBERS)
        self.assertEqual([x["text"].split("**")[1] for x in kn.agenda(gh, cfg(), MEMBERS)["added"]], ["real"])
        with self.assertRaises(ValueError):
            kn.withdraw(gh, cfg(), "me", gh.discussions[-1]["number"])
        out = io.StringIO()
        colab.cmd_knowledge(cfg(), "status", type("A", (), {"number": None})(), client=(sync, gh), login="me", out=out, err=io.StringIO())
        self.assertNotIn(kn.AGENDA_TITLE, out.getvalue())
        self.assertEqual(len(json.loads(out.getvalue())), 1)  # the retitled look-alike is listed, the real agenda isn't

    def test_cli_review_agenda(self) -> None:
        gh = FakeGH()
        gh.commenter = "me"
        out, err = io.StringIO(), io.StringIO()
        args = type("A", (), {"item": "release tags", "why": "joint call"})()
        self.assertEqual(colab.cmd_review_agenda(cfg(), "add", args, client=(sync, gh), login="me", out=out, err=err), 0)
        out = io.StringIO()
        with mock.patch.object(colab, "_gh_json", lambda a, **k: {"total_count": 0 if "seen+again" in a[1] else 2}):
            self.assertEqual(colab.cmd_review_agenda(cfg(), None, type("A", (), {"text": True})(), client=(sync, gh), login="me", out=out, err=err), 0)
        self.assertIn("release tags", out.getvalue())
        self.assertIn("- Rare cases: 2 parked; none seen again", out.getvalue())
        self.assertEqual(colab.cmd_review_agenda(cfg(), "add", args, client=(sync, gh), login="stranger", out=out, err=err), 2)


class MentionTests(unittest.TestCase):
    def test_curator_finder_poster_are_mentions_and_odd_names_are_not(self) -> None:
        n = kn.sanitise({**node(curator="satra"), "id": "x", "prov": {"wasAttributedTo": "wilke0818"}})
        body = kn.body_for(n, "satra", "lab", {"satra", "wilke0818"})
        self.assertIn("curator satra · found by @wilke0818, posted by satra", body)  # the poster isn't @mentioned
        self.assertIn("curator @satra · found by @wilke0818, posted by kab", kn.body_for(n, "kab", "lab", {"satra", "wilke0818", "kab"}))
        ZW = "@\u200b"
        self.assertIn(f"curator satra · found by wilke0818", kn.body_for(n, "satra", "lab"))  # members unknown: no pings
        self.assertEqual(kn.mention("torvalds", {"satra"}), "torvalds")     # not a member: plain text
        self.assertEqual(kn.mention("@sensein/all", {"satra"}), "sensein/all")
        self.assertNotIn("@a", kn.mention("x @a", {"a"}).replace(ZW, ""))
        self.assertEqual(kn.mention("@satra", {"satra"}), "@satra")


class TwoRepoGH(FakeGH):
    """The lab's repo (lab-colab) plus a space's own private repo (proj), each with its own discussions."""

    def __init__(self, vis=None):
        super().__init__(vis or {"proj": "private", "lab-colab": "private"})
        self.by_repo = {"lab-colab": self.discussions, "proj": []}
        self.cur = "lab-colab"
        self.setup_state = {"proj": {"disc": True, "labels": set(), "cat": True}}

    def graphql(self, query, variables=None):
        variables = variables or {}
        if "name" in variables and variables.get("name") in self.by_repo:
            self.cur = variables["name"]
        if "hasDiscussionsEnabled" in query and "query" in query.split("{")[0]:
            st_ = self.setup_state.get(variables["name"], {"disc": True, "labels": {"k-group", "k-public", "k-personal", "k-project"}, "cat": True})
            return {"repository": {"id": f"R-{variables['name']}", "isPrivate": True, "hasDiscussionsEnabled": st_["disc"],
                                   "discussionCategories": {"nodes": [{"name": "Knowledge", "slug": "knowledge"}] if st_["cat"] else []},
                                   "labels": {"nodes": [{"name": n} for n in st_["labels"]]}}}
        if "updateRepository" in query:
            self.mutations.append(("enable", variables)); self.setup_state["proj"]["disc"] = True
            return {}
        if "createLabel" in query:
            self.mutations.append(("label", variables)); self.setup_state["proj"]["labels"].add(variables["name"])
            return {}
        if "discussionCategories" in query:
            return {"repository": {"id": f"R-{self.cur}", "isPrivate": True,
                                   "discussionCategories": {"nodes": [{"id": f"C-{self.cur}", "name": "Knowledge", "slug": "knowledge"}]},
                                   "labels": {"nodes": [{"id": "L1", "name": "k-group"}, {"id": "L2", "name": "k-public"}, {"id": "L4", "name": "k-project"}]}}}
        if "discussions(first" in query:
            return {"repository": {"discussions": {"pageInfo": {"hasNextPage": False}, "nodes": self.by_repo[self.cur]}}}
        if "createDiscussion" in query:
            repo = variables["repo"].split("-", 1)[1]
            lst = self.by_repo[repo]
            n = len(lst) + 1 + (100 if repo == "proj" else 0)
            lst.append({"id": f"D{repo}{n}", "number": n, "title": variables["title"], "body": variables["body"], "closed": False,
                        "url": f"https://github.com/sensein/{repo}/discussions/{n}", "author": {"login": self.poster},
                        "createdAt": "2026-11-29T00:00:00Z", "lastEditedAt": None, "comments": {"nodes": []}, "labels": {"nodes": []}})
            self.mutations.append(("create", variables))
            return {"createDiscussion": {"discussion": {"id": f"D{repo}{n}", "number": n, "url": lst[-1]["url"]}}}
        if "addLabelsToLabelable" in query or "addDiscussionComment" in query or "closeDiscussion" in query:
            d = next(x for lst in self.by_repo.values() for x in lst if x["id"] == variables["id"])
            if "addLabelsToLabelable" in query:
                d["labels"]["nodes"].append({"name": {"L1": "k-group", "L2": "k-public", "L4": "k-project"}[variables["labels"][0]]})
            elif "addDiscussionComment" in query:
                d["comments"]["nodes"].append({"body": variables["body"], "author": {"login": self.poster}, "createdAt": "2026-11-29T01:00:00Z"})
            else:
                d["closed"] = True
                self.mutations.append(("close", variables))
            return {}
        return super().graphql(query, variables)


def pcfg_project():
    c = cfg()
    c["spaces"]["proj"]["knowledge_repo"] = "proj"
    c["tiers"]["restricted"] = ["hush", "proj"]
    return c


class ProjectKnowledgeTests(unittest.TestCase):
    setUp, react = KnowledgeTests.setUp, KnowledgeTests.react

    def test_where_needs_the_space_to_own_the_repo(self) -> None:
        c = pcfg_project()
        self.assertEqual(kn.where(c, "proj"), ("sensein", "proj"))
        c["spaces"]["proj"]["knowledge_repo"] = "lab-colab"
        with self.assertRaises(ValueError):
            kn.where(c, "proj")
        self.assertEqual(kn.project_spaces(pcfg_project()), ["proj"])

    def test_setup_enables_discussions_creates_labels_and_lists_the_browser_step(self) -> None:
        gh = TwoRepoGH()
        gh.setup_state["proj"].update(disc=False, cat=False)
        dry = kn.setup(gh, pcfg_project(), "proj")
        self.assertIn("turn on Discussions", dry["needs"])
        self.assertTrue(dry["browser"] and "no API for categories" in dry["browser"][0])
        self.assertFalse([m for m in gh.mutations if m[0] in ("enable", "label")])
        done = kn.setup(gh, pcfg_project(), "proj", act=True)
        self.assertIn("turned on Discussions", done["done"])
        self.assertEqual(sorted(gh.setup_state["proj"]["labels"]), ["k-group", "k-personal", "k-project", "k-public"])

    def test_restricted_project_knowledge_surfaces_only_in_its_repo_and_pings_leads(self) -> None:
        gh = TwoRepoGH(); gh.poster = "me"
        c = pcfg_project()
        kn.capture(node(grounding=["sensein/proj#650"], recommend="project"), c, "me", gh)
        [r] = kn.surface(gh, c, "me", members=MEMBERS)
        self.assertEqual((r["result"], r["repo"], r["label"]), ("surfaced", "sensein/proj", "k-project"))
        d = gh.by_repo["proj"][0]
        self.assertIn("Leads of proj (@a @b)", d["body"])
        self.assertEqual(gh.by_repo["lab-colab"], [])
        other = kn.capture(node(statement="another", grounding=["sensein/proj#651"], recommend="lab"), c, "me", gh)["id"]
        res = {r["id"]: r["result"] for r in kn.surface(gh, c, "me", members=MEMBERS)}
        self.assertIn("restricted: stays personal", res[other])
        self.assertEqual(len(gh.by_repo["proj"]), 1)                       # not surfaced twice
        self.assertIn('"tier": "restricted"', d["body"])                   # stated at its sources' tier
        [w] = kn.waiting_knowledge(gh, c, MEMBERS, space="proj")
        self.assertEqual((w["tier"], w["statement"]), ("restricted", ""))   # never the text of restricted knowledge
        import colab_unblock as unblock
        from datetime import datetime, timezone
        asks = {}
        unblock._knowledge_asks(gh, c, "a", MEMBERS, datetime(2026, 11, 30, tzinfo=timezone.utc), asks, [])
        [ask] = asks.values()
        self.assertEqual((ask["tier"], ask["summary"]), ("restricted", "(restricted: open the link to read it)"))

    def test_the_home_repo_is_found_not_configured(self) -> None:
        c = cfg(); c["spaces"]["proj"]["repos"] = ["pub", "proj"]
        gh = TwoRepoGH(); gh.vis["pub"] = "public"
        orig = gh.graphql
        def g(q, v=None):
            if "hasDiscussionsEnabled" in q and v and v.get("name") == "pub":
                return {"repository": {"id": "R-pub", "isPrivate": False, "hasDiscussionsEnabled": True, "discussionCategories": {"nodes": []}}}
            return orig(q, v)
        gh.graphql = g
        self.assertEqual(kn.home_repo(gh, c, "proj")["repo"], "sensein/proj")              # the private one
        self.assertEqual(kn.home_repo(gh, c, "proj", node(grounding=["sensein/pub#1"]))["repo"], "sensein/proj")
        gh.setup_state["proj"]["cat"] = False
        gh._kn_memo = {}
        h = kn.home_repo(gh, c, "proj")
        self.assertIn("discussions/categories/new", h["prompt"])                              # asks for the category
        c["spaces"]["proj"]["repos"] = ["pub"]
        gh._kn_memo = {}
        self.assertIsNone(kn.home_repo(gh, c, "proj")["repo"])                                # public only: the lab's
        gh.poster = "me"
        kn.capture(node(grounding=["sensein/pub#1"], recommend="project"), c, "me", gh)
        [r] = kn.surface(gh, c, "me", members=MEMBERS)
        self.assertEqual((r["repo"], r["label"]), ("sensein/lab-colab", "k-project"))

    def test_batch_surfaces_quietly_and_announces_once(self) -> None:
        gh = TwoRepoGH(); gh.poster = "me"
        c = pcfg_project()
        for i in range(3):
            kn.capture(node(statement=f"finding {i}", grounding=["sensein/proj#650"], recommend="project"), c, "me", gh)
        posted = []
        gh.get_orig = gh.get
        gh.get = lambda path, cache=False, conditional=True: ({"node_id": "I44"} if path.endswith("/issues/44") else
                                                             {"private": True} if path in ("/repos/sensein/lab-colab", "/repos/sensein/proj") else gh.get_orig(path, cache, conditional))
        res = kn.surface(gh, c, "me", members=MEMBERS, ping=False)
        self.assertTrue(all("@a" not in d["body"] and "@b" not in d["body"] for d in gh.by_repo["proj"]))
        orig = gh.graphql
        gh.graphql = lambda q, v=None: posted.append(v) or {} if "addComment" in q else orig(q, v)
        a = kn.announce(gh, c, "me", res, MEMBERS, "sensein/proj#44")
        self.assertEqual((a["announced"], a["pinged"]), (3, ["a", "b"]))
        self.assertIn("@a @b: 3 knowledge findings", posted[0]["body"])
        again = kn.surface(gh, c, "me", members=MEMBERS, ping=False)               # a re-run still announces the batch
        self.assertEqual(kn.announce(gh, c, "me", again, MEMBERS, "sensein/proj#44")["announced"], 3)
        with self.assertRaisesRegex(ValueError, "not everyone who reads sensein/lab-colab"):   # proj is restricted here
            kn.announce(gh, c, "me", again, MEMBERS, "sensein/lab-colab#44")
        gh.get = lambda path, cache=False, conditional=True: {"private": False} if path == "/repos/sensein/pub" else None
        with self.assertRaises(ValueError):
            kn.announce_target(gh, c, "sensein/pub#1")

    def test_a_lead_promotes_to_the_lab_as_k_project_and_the_original_closes(self) -> None:
        gh = TwoRepoGH(); gh.poster = "me"
        c = pcfg_project()
        kn.capture(node(grounding=["sensein/proj#650"], recommend="project"), c, "me", gh)
        kn.surface(gh, c, "me", members=MEMBERS)
        n = gh.by_repo["proj"][0]["number"]
        with self.assertRaises(ValueError):
            kn.promote(gh, c, "kab", "proj", n, MEMBERS)                    # not a lead of proj
        gh.poster = "a"
        res = kn.promote(gh, c, "a", "proj", n, MEMBERS)
        lab = gh.by_repo["lab-colab"][0]
        self.assertIn("cleared by a for lab review and intake", lab["body"])     # posted by a: no self-mention
        self.assertEqual(lab["labels"]["nodes"], [{"name": "k-project"}])
        self.assertTrue(gh.by_repo["proj"][0]["closed"])
        self.assertIn(res["to"], gh.by_repo["proj"][0]["comments"]["nodes"][-1]["body"])
        s_ = kn.status_of(lab, c, MEMBERS, gh)
        self.assertEqual((s_["tier"], s_["cleared_by"], s_["dest"]), ("lab", "a", "project"))
        self.assertTrue(s_["outcome"].startswith("waiting"))
        lab["author"] = {"login": "kab"}                                    # a copy someone else posted isn't cleared
        self.assertIn("restricted", kn.status_of(lab, c, MEMBERS, gh)["outcome"])
        s2 = kn.status_of(lab, c, MEMBERS, gh)
        self.assertEqual((s2["tier"], s2["outcome_public"]), ("restricted", "not admissible"))
        a_ = kn.agenda(gh, c, MEMBERS)
        self.assertEqual([x["statement"] for x in a_["discuss"]], [""])    # never restricted text on the agenda
        self.assertEqual(a_["discuss"][0]["outcome"], "not admissible")
        n2 = kn.capture({**node(), "prov": {"clearedBy": "a", "migratedFrom": "x"}}, c, "kab", gh)
        self.assertNotIn("clearedBy", kn.personal(c, "kab")[0]["prov"])   # only promote sets a clearance
