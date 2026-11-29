"""Org-level teamwork signals for the digest (piece 4): waiting on whom, blocked people, merged without a person's
review, first replies waiting, spaces short of a lead. No network: an in-memory fake."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone

import test_lab_colab_people as people  # noqa: E402

colab, sync = people.colab, people.sync
import colab_waiting as waiting  # noqa: E402

NOW = datetime(2026, 11, 29, 12, 0, tzinfo=timezone.utc)


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


def item(repo, n, by, pr=False, body="", assoc="MEMBER", created="2026-11-20T00:00:00Z", labels=()):
    it = {"number": n, "node_id": f"{repo}{n}", "user": {"login": by}, "repository_url": f"https://api.github.com/repos/sensein/{repo}",
          "html_url": f"https://github.com/sensein/{repo}/issues/{n}", "updated_at": "2026-11-27T00:00:00Z", "created_at": created,
          "body": body, "author_association": assoc, "labels": [{"name": x} for x in labels]}
    if pr:
        it["pull_request"] = {}
    return it


def node(nid, author, comments=(), reviews=()):
    return {"__typename": "PullRequest", "id": nid, "createdAt": "2026-11-20T00:00:00Z", "author": {"login": author, "__typename": "User"},
            "comments": {"nodes": [{"databaseId": i, "createdAt": at, "url": "u", "author": {"login": w, "__typename": "User"}}
                                   for i, (w, at) in enumerate(comments)]},
            "reviews": {"nodes": [{"submittedAt": at, "state": st, "url": "r", "author": {"login": w, "__typename": "User"}}
                                  for w, at, st in reviews]}}


class FakeGH:
    def __init__(self, open_items=(), merged=(), first=(), nodes=None, vis=None):
        self.open_items, self.merged, self.first, self.nodes = list(open_items), list(merged), list(first), nodes or {}
        self.vis = vis or {}

    def get(self, path, cache=False, conditional=True):
        import urllib.parse
        if path.startswith("/search/issues"):
            q = urllib.parse.unquote(path.split("q=")[1].split("&")[0])
            pick = self.merged if "is:merged" in q else self.first if "comments:0" in q else self.open_items
            return {"items": pick if "page=1" in path else []}
        if path.startswith("/repos/sensein/") and path.count("/") == 3:
            return {"visibility": self.vis.get(path.rsplit("/", 1)[-1], "private")}
        return None

    def graphql(self, query, variables=None):
        return {"nodes": [self.nodes[i] for i in variables["ids"] if i in self.nodes]}


def cfg():
    c = people.pcfg()
    c["spaces"]["proj"]["stewards"] = ["a"]
    c["spaces"]["infra"]["stewards"] = ["gone"]
    c["tiers"]["restricted"] = ["hush"]
    return c


MEMBERS = {"a", "b", "kab", "me"}


class WaitingSignalsTests(unittest.TestCase):
    def run_(self, gh):
        return waiting.waiting_signals(gh, cfg(), "2026-11-22T00:00:00Z", now_t=NOW, budget=sync.Budget(100), members=MEMBERS)

    def test_waiting_on_whom_reviews_and_replies_and_blocked(self) -> None:
        gh = FakeGH(open_items=[item("proj", 1, "b", pr=True, body="Blocks: @kab, @stranger"),
                                item("proj", 2, "kab"), item("hush", 3, "b")],
                    nodes={"proj1": node("proj1", "b", reviews=[("a", "2026-11-25T00:00:00Z", "CHANGES_REQUESTED")]),
                           "proj2": node("proj2", "kab", comments=[("kab", "2026-11-24T00:00:00Z"), ("b", "2026-11-26T00:00:00Z")]),
                           "hush3": node("hush3", "b", comments=[("a", "2026-11-26T00:00:00Z")])})
        v = self.run_(gh)
        self.assertEqual(v["waiting"]["b"]["reviews"], ["proj#1 (4 days)"])   # a reviewed b's PR: b's move
        self.assertEqual(v["waiting"]["kab"]["replies"], ["proj#2 (3 days)"])  # b replied on kab's issue
        self.assertEqual(v["blocked"], {"kab": ["proj#1 (2 days)"]})           # non-members never named
        self.assertEqual(v["restricted"], 1)
        text = "\n".join(waiting.waiting_lines(v))
        self.assertNotIn("hush", text)
        self.assertIn("- kab is blocked by: proj#1", text)

    def test_merged_without_a_person_review(self) -> None:
        gh = FakeGH(merged=[item("proj", 5, "me", pr=True), item("proj", 6, "me", pr=True)],
                    nodes={"proj5": node("proj5", "me", reviews=[("me", "2026-11-25T00:00:00Z", "COMMENTED")]),
                           "proj6": node("proj6", "me", reviews=[("a", "2026-11-25T00:00:00Z", "APPROVED")])})
        self.assertEqual(self.run_(gh)["unreviewed_merges"], ["proj#5 by me"])

    def test_first_replies_by_space_and_lead_gaps(self) -> None:
        gh = FakeGH(first=[item("proj", 7, "outsider", assoc="FIRST_TIMER", created="2026-11-25T00:00:00Z"),
                           item("proj", 8, "b", created="2026-08-01T00:00:00Z"),       # member backlog
                           item("proj", 9, "a", created="2026-11-25T00:00:00Z"),       # the lead's own
                           item("nospace", 10, "x"), {**item("proj", 11, "kab", created="2026-11-25T00:00:00Z"), "comments": 1}])
        v = self.run_(gh)
        self.assertEqual(v["first_replies"]["proj"]["items"], ["proj#7 (4 days, first-time contributor)"])
        self.assertEqual(v["first_replies"]["proj"]["leads"], ["a"])
        self.assertIn("infra: no listed lead is an org member (gone: left, or not yet joined)", v["lead_gaps"])

    def test_budget_and_errors_are_notes(self) -> None:
        v = waiting.waiting_signals(FakeGH(), cfg(), "2026-11-22T00:00:00Z", now_t=NOW, budget=sync.Budget(0), members=MEMBERS)
        self.assertTrue(any("budget ran out" in n for n in v["notes"]))
