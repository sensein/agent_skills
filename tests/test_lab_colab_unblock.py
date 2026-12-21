"""`unblock` (sensein/lab-colab#37): asks waiting on the caller, ranked, with suggestions. No network."""
from __future__ import annotations

import io
import json
import unittest
import urllib.error
from datetime import datetime, timezone

import test_lab_colab_threads as t  # noqa: E402  (fakes for search, comments, reviews)

colab, sync, people = t.colab, t.sync, t.people
import colab_unblock as unblock  # noqa: E402

NOW = datetime(2026, 11, 24, 12, 0, tzinfo=timezone.utc)
DECISIONS = "@me please decide:\n| A1 | merge order |\n| A2 | keep the cache |\n| A3 | drop py3.10 |\n"


def setUpModule() -> None:
    t.setUpModule()


def tearDownModule() -> None:
    t.tearDownModule()


class UnblockGH(t.DiscussionGH):
    """ThreadGH plus review-request search and single-comment reads (for decision lists)."""

    def __init__(self, review_requested=(), bodies=None, **kw):
        super().__init__(**kw)
        self.review_requested, self.bodies = list(review_requested), bodies or {}

    def get(self, path, cache=False, conditional=True):
        if path.startswith("/search/issues") and "review-requested%3A" in path and "involves" not in path:
            return {"items": [{"html_url": u} for u in self.review_requested]}
        if "/issues/comments/" in path:
            return {"body": self.bodies.get(path.rsplit("/", 1)[-1], "")}
        return super().get(path, cache, conditional)


def c(by, at, cid):
    row = t.comment(by, at)
    row["url"] = f"https://api.github.com/repos/sensein/proj/issues/comments/{cid}"
    return row


def board(n, status, lead="", spaces=("proj",), body="", contributions=""):
    return {"status": status, "lead": lead, "spaces": list(spaces), "contributions": contributions, "labels": [],
            "content": {"repository": "sensein/proj", "number": n, "url": f"https://github.com/sensein/proj/issues/{n}",
                        "title": f"item {n}", "body": body}}


def gather(gh, items=None, cfg=None):
    return unblock.gather(gh, cfg or people.pcfg(), "me", now_t=NOW, board_items=items, members={"me", "b", "kab"},
                          budget=sync.Budget(300))


class UnblockTests(unittest.TestCase):
    def test_decision_list_ranks_above_the_stack_it_holds_up(self) -> None:
        hits = [t.hit("sensein/proj", 7, by="b", comments=1)] + [t.hit("sensein/proj", n, by="b", pr=True, comments=1) for n in (8, 9, 10)]
        comments = {"sensein/proj#7": [c("b", "2026-11-22T00:00:00Z", 70)]}
        comments.update({f"sensein/proj#{n}": [c("b", "2026-11-15T00:00:00Z", n)] for n in (8, 9, 10)})
        v = gather(UnblockGH(hits=hits, comments=comments, bodies={"70": DECISIONS}), items=[])
        kinds = [a["kind"] for a in v["asks"]]
        self.assertEqual(kinds[:2], ["decisions", "stack"])
        dec, stack = v["asks"][0], v["asks"][1]
        self.assertEqual((dec["decisions"], dec["holds_up_stack"], stack["items"]), (3, "proj#8..#10", ["proj#8", "proj#9", "proj#10"]))
        self.assertIn("answer these first", dec["suggestion"])
        self.assertNotIn("merge order", json.dumps(v))  # comment text is read to classify, never returned

    def test_review_requested_and_stale_threads_get_their_own_suggestions(self) -> None:
        hits = [t.hit("sensein/proj", 3, by="kab", pr=True, updated="2026-11-01T00:00:00Z"),
                {**t.hit("sensein/proj", 4, by="b", comments=1), "created_at": "2026-08-01T00:00:00Z"}]
        gh = UnblockGH(hits=hits, review_requested=["https://github.com/sensein/proj/pull/3"],
                       comments={"sensein/proj#4": [c("b", "2026-09-01T00:00:00Z", 40)]})
        by = {a["item"]: a for a in gather(gh, items=[])["asks"]}
        self.assertEqual(by["proj#3"]["kind"], "review_requested")
        self.assertIn("decline with a reason, or delegate", by["proj#3"]["suggestion"])  # over 14 days old
        self.assertEqual(by["proj#4"]["kind"], "your_move")
        self.assertIn("close or park", by["proj#4"]["suggestion"])

    def test_my_own_last_word_is_not_an_ask(self) -> None:
        gh = UnblockGH(hits=[t.hit("sensein/proj", 5, by="b", comments=1)], comments={"sensein/proj#5": [c("me", "2026-11-22T00:00:00Z", 50)]})
        self.assertEqual(gather(gh, items=[])["asks"], [])

    def test_draft_issue_and_kg_edge_on_the_board_do_not_crash(self) -> None:
        draft = {"status": "Ready", "lead": "", "spaces": ["proj"], "contributions": "", "labels": [],
                 "content": {"title": "a draft issue", "body": "```links\ndepends-on: sensein/proj#21\n```"}}
        items = [board(21, "In progress", lead="me"), draft,
                 board(22, "Ready", body="```links\ndepends-on: kg:concept/x\ndepends-on: my_org/repo#3\n"
                                         "depends-on: a/..#1\ndepends-on: sensein/proj#21\n```")]
        by = {a["item"]: a for a in gather(UnblockGH(), items=items)["asks"]}  # used to raise RepoEntryError
        self.assertEqual((by["proj#21"]["kind"], by["proj#21"]["depended_on_by"]), ("depended_on", ["proj#22"]))

    def test_board_blocked_depended_on_and_proposed(self) -> None:
        items = [board(20, "Blocked", lead="me"), board(21, "In progress", lead="me"),
                 board(22, "Ready", body="```links\ndepends-on: sensein/proj#21\n```"),
                 board(23, "Ready", body="```links\ndepends-on: sensein/proj#21\n```"),
                 board(24, "Proposed", spaces=("infra",), contributions="kab: request"),
                 board(25, "Proposed", spaces=("proj",))]  # a space I don't steward
        by = {a["item"]: a for a in gather(UnblockGH(), items=items)["asks"]}
        self.assertEqual(by["proj#20"]["kind"], "blocked")
        self.assertEqual((by["proj#21"]["kind"], by["proj#21"]["holds_up"], by["proj#21"]["depended_on_by"]),
                         ("depended_on", 2, ["proj#22", "proj#23"]))
        self.assertEqual((by["proj#24"]["kind"], by["proj#24"]["who"]), ("proposed", ["kab"]))
        self.assertNotIn("proj#25", by)
        self.assertEqual(list(by)[0], "proj#21")  # holds up the most

    def test_restricted_are_counts_and_outsiders_untrusted(self) -> None:
        hits = [t.hit("sensein/proj", 1, by="b", comments=1, labels=["tier:restricted"], title="secret"),
                t.hit("sensein/proj", 2, by="stranger", comments=1)]
        gh = UnblockGH(hits=hits, comments={"sensein/proj#1": [c("b", "2026-11-22T00:00:00Z", 1)],
                                             "sensein/proj#2": [c("stranger", "2026-11-22T00:00:00Z", 2)]})
        v = gather(gh, items=[])
        self.assertEqual(v["restricted"], 1)
        self.assertNotIn("secret", json.dumps(v))
        [a] = v["asks"]
        self.assertTrue(a["untrusted"])
        self.assertIn("1 restricted items also wait on you", "\n".join(unblock.unblock_lines(v)))

    def test_no_board_is_a_note_and_empty_says_so(self) -> None:
        v = gather(UnblockGH())
        self.assertTrue(any("the board was not read" in n for n in v["notes"]))
        self.assertEqual(unblock.unblock_lines({"asks": [], "restricted": 0, "notes": []}), ["Nothing is waiting on you."])

    def test_decision_count_rules(self) -> None:
        self.assertEqual(unblock.decision_count(DECISIONS, "me"), 3)
        self.assertEqual(unblock.decision_count(DECISIONS.replace("@me ", ""), "me"), 0)  # not addressed, no mention
        self.assertEqual(unblock.decision_count(DECISIONS.replace("@me ", ""), "me", addressed=True), 3)
        self.assertEqual(unblock.decision_count("@me\n1. a\n2. b\n3. c\n", "me"), 0)  # numbered, but no decision words

    def test_cmd_text_output(self) -> None:
        out, err = io.StringIO(), io.StringIO()
        rc = colab.cmd_unblock(people.pcfg(), text=True, client=(sync, UnblockGH()), login="me", out=out, err=err,
                               now_t=NOW, board_items=[board(20, "Blocked", lead="me")])
        self.assertEqual(rc, 0)
        self.assertTrue(out.getvalue().startswith("1. proj#20: Blocked, you lead it"))
        self.assertIn("unblock: 1 asks waiting on me", err.getvalue())


class DiscussionAskTests(unittest.TestCase):
    def test_a_discussion_that_names_you_is_your_move(self) -> None:
        gh = UnblockGH(discussions=[t.discussion(100, body="Thoughts?", comments=[
            t.post("b", "2026-11-23T00:00:00Z", "@me what do you think?")])])
        view = gather(gh)
        [a] = [a for a in view["asks"] if "/discussions/" in a["url"]]
        self.assertEqual((a["kind"], a["item"], a["who"]), ("your_move", "proj#100", ["b"]))


if __name__ == "__main__":
    unittest.main()


class UnblockBudgetTests(unittest.TestCase):
    def test_budget_spent_before_the_board_fails_closed_instead_of_crashing(self) -> None:
        v = unblock.gather(UnblockGH(), people.pcfg(), "me", now_t=NOW, board_items=[board(20, "Blocked", lead="me")],
                           members={"me"}, budget=sync.Budget(3))
        self.assertEqual(v["asks"], [])
        self.assertEqual(v["restricted"], 1)  # unknown tier: counted, never listed
        self.assertTrue(any("counted as restricted" in n for n in v["notes"]))



class TriageAskTests(unittest.TestCase):
    def test_repos_unassigned_over_14_days_are_asks_for_triage_stewards_only(self) -> None:
        import test_lab_colab_orgview as ov
        class Org(UnblockGH):
            def get(self, path, cache=False, conditional=True):
                if path.startswith("/orgs/sensein/repos"):
                    return ov.REPOS if "page=1" in path else []
                return super().get(path, cache, conditional)
        cfg = people.pcfg()
        cfg["spaces"]["lab-infra"] = {"stewards": ["me"], "repos": ["tools"]}
        v = unblock.gather(Org(), cfg, "me", now_t=NOW, board_items=[], members={"me"}, budget=sync.Budget(100))
        repo_asks = [a for a in v["asks"] if a["kind"] == "unassigned_repo"]
        self.assertIn("busy", [a["item"] for a in repo_asks])
        self.assertNotIn("fresh", [a["item"] for a in repo_asks])  # only 4 days
        self.assertIn("assign it to a space, or add it to [ignored] repos", repo_asks[0]["suggestion"])
        self.assertIn("repo in no space", "\n".join(unblock.unblock_lines(v)))
        v = unblock.gather(Org(), cfg, "b", now_t=NOW, board_items=[], members={"me"}, budget=sync.Budget(100))
        self.assertEqual([a for a in v["asks"] if a["kind"] == "unassigned_repo"], [])


class BlockedRankingTests(unittest.TestCase):
    def test_a_named_blocked_person_ranks_first(self) -> None:
        hits = [{**t.hit("sensein/proj", 1, by="b", comments=1), "body": "Blocks: @kab, @b"},
                {**t.hit("sensein/proj", 2, by="b", comments=1), "body": "plain"}]
        gh = UnblockGH(hits=hits, comments={"sensein/proj#1": [c("b", "2026-11-22T00:00:00Z", 1)],
                                             "sensein/proj#2": [c("b", "2026-11-01T00:00:00Z", 2)]})
        v = gather(gh, items=[])
        self.assertEqual(v["asks"][0]["item"], "proj#1")
        self.assertEqual(v["asks"][0]["blocks"], ["b", "kab"])
        self.assertIn("(blocks @b, @kab)", unblock.unblock_lines(v)[0])


class BlockedTrustTests(unittest.TestCase):
    def test_outsiders_and_external_items_never_steer_the_ranking_and_counts_are_capped(self) -> None:
        many = "Blocks: " + " ".join(f"@m{i}" for i in range(9))
        hits = [{**t.hit("sensein/proj", 1, by="stranger", comments=1), "body": "Blocks: @kab"},
                {**t.hit("up/lib", 2, by="b", comments=1), "body": "Blocks: @kab"},
                {**t.hit("sensein/proj", 3, by="b", comments=1), "body": many + " @b @kab"}]
        comments = {f"sensein/proj#{n}": [c("b", "2026-11-22T00:00:00Z", n)] for n in (1, 3)}
        comments["up/lib#2"] = [c("b", "2026-11-22T00:00:00Z", 2)]
        members = {"me", "b", "kab"} | {f"m{i}" for i in range(9)}
        v = unblock.gather(UnblockGH(hits=hits, comments=comments), people.pcfg(), "me", now_t=NOW, board_items=[],
                           members=members, budget=sync.Budget(300))
        by = {a["item"]: a for a in v["asks"]}
        self.assertNotIn("blocks", by.get("proj#1", {}))   # opened by someone outside the lab
        self.assertNotIn("blocks", by.get("up/lib#2", {}))  # another org's item
        self.assertEqual(len(by["proj#3"]["blocks"]), 5)    # capped


class BulkAndLeadTests(unittest.TestCase):
    def node(self, n, author, comments=(), reviews=()):
        return {"__typename": "Issue", "id": f"N{n}", "createdAt": "2026-11-01T00:00:00Z", "author": {"login": author, "__typename": "User"},
                "comments": {"nodes": [{"databaseId": 100 + i, "createdAt": at, "url": f"u{i}", "author": {"login": who, "__typename": "User"}}
                                       for i, (who, at) in enumerate(comments)]},
                "reviews": {"nodes": [{"submittedAt": at, "state": "COMMENTED", "author": {"login": who, "__typename": "User"}} for who, at in reviews]}}

    def test_whose_move_is_read_for_every_thread_in_bulk_not_just_recent_ones(self) -> None:
        hits = [{**t.hit("sensein/proj", n, by="b", comments=1, updated=f"2026-11-{10 + n}T00:00:00Z"), "node_id": f"N{n}"} for n in range(1, 4)]
        nodes = {"N1": self.node(1, "b", [("b", "2026-11-05T00:00:00Z")]),         # waiting on me, oldest
                 "N2": self.node(2, "b", [("me", "2026-11-06T00:00:00Z")]),        # waiting on b
                 "N3": self.node(3, "b", [("b", "2026-11-07T00:00:00Z")])}
        class Bulk(UnblockGH):
            calls = 0
            def graphql(self, query, variables=None):
                if "nodes(ids:" in query:
                    Bulk.calls += 1
                    return {"nodes": [nodes[i] for i in variables["ids"]]}
                return super().graphql(query, variables)
        orig = unblock.THREAD_LIMIT
        try:
            unblock.THREAD_LIMIT = 1  # even a tiny detail budget keeps every waiting thread in the list
            v = gather(Bulk(hits=hits), items=[])
        finally:
            unblock.THREAD_LIMIT = orig
        self.assertEqual(sorted(a["item"] for a in v["asks"]), ["proj#1", "proj#3"])
        self.assertEqual(Bulk.calls, 1)

    def test_lead_asks_first_reply_member_backlog_and_own_items(self) -> None:
        c2 = people.pcfg()
        c2["spaces"]["proj"]["stewards"] = ["me", "a"]
        def item(n, by, assoc, created, pr=False):
            it = {**t.hit("sensein/proj", n, by=by, pr=pr), "author_association": assoc, "created_at": created}
            return it
        found = [item(1, "outsider", "FIRST_TIME_CONTRIBUTOR", "2026-11-20T00:00:00Z"),
                 item(2, "b", "MEMBER", "2026-08-01T00:00:00Z"),        # a member's old issue: backlog
                 item(3, "b", "MEMBER", "2026-11-15T00:00:00Z"),        # a member's fresh ask
                 item(4, "a", "MEMBER", "2026-11-15T00:00:00Z"),        # another lead's own item
                 item(5, "kab", "MEMBER", "2026-08-01T00:00:00Z", pr=True)]
        class Lead(UnblockGH):
            def get(self, path, cache=False, conditional=True):
                if path.startswith("/search/issues") and "comments%3A0" in path:
                    return {"items": found}
                if path.startswith("/search/issues") and "is%3Apr%20is%3Aopen%20updated" in path:
                    return {"items": [item(5, "kab", "MEMBER", "2026-08-01T00:00:00Z", pr=True)]}
                if path.endswith("/requested_reviewers"):
                    return {"users": [{"login": "gone"}], "teams": []}
                return super().get(path, cache, conditional)
        v = unblock.gather(Lead(), c2, "me", now_t=NOW, board_items=[{"status": "Ready", "lead": "gone", "spaces": ["proj"],
                           "content": {"repository": "sensein/proj", "number": 9, "url": "u9", "title": "t"}}],
                           members={"me", "a", "b", "kab"}, budget=sync.Budget(300))
        by = {a["item"]: a for a in v["asks"]}
        self.assertEqual(by["proj#1"]["kind"], "first_response")
        self.assertTrue(by["proj#1"]["first"])
        self.assertIn("welcome them", by["proj#1"]["suggestion"])
        self.assertIn("proj#3", by)
        self.assertNotIn("proj#2", by)
        self.assertNotIn("proj#4", by)
        self.assertEqual(by["proj#5"]["kind"], "first_response")   # a PR counts at any age (kept over the reroute)
        self.assertEqual(by["proj#9"]["kind"], "orphaned")
        self.assertIn("its Lead gone is not an org member", by["proj#9"]["suggestion"])

    def test_reroute_when_a_requested_reviewer_left(self) -> None:
        c2 = people.pcfg()
        c2["spaces"]["proj"]["stewards"] = ["me", "a"]
        pr6 = {**t.hit("sensein/proj", 6, by="kab", pr=True, comments=0), "author_association": "MEMBER", "created_at": "2026-11-01T00:00:00Z"}
        class Lead(UnblockGH):
            def get(self, path, cache=False, conditional=True):
                if path.startswith("/search/issues") and "comments%3A0" in path:
                    return {"items": []}
                if path.startswith("/search/issues") and "is%3Apr%20is%3Aopen%20updated" in path:
                    return {"items": [pr6]}
                if path.endswith("/requested_reviewers"):
                    return {"users": [{"login": "gone"}], "teams": []}
                return super().get(path, cache, conditional)
        v = unblock.gather(Lead(), c2, "me", now_t=NOW, board_items=[], members={"me", "a", "kab"}, budget=sync.Budget(300))
        [a] = [a for a in v["asks"] if a["kind"] == "reroute"]
        self.assertEqual((a["requested"], a["suggested"]), (["gone"], ["a", "me"]))

    def test_formal_review_on_my_pr_with_comments_only(self) -> None:
        hit = {**t.hit("sensein/proj", 7, by="me", pr=True, comments=2), "node_id": "N7"}
        node = {**self.node(7, "me", [("b", "2026-11-22T00:00:00Z"), ("me", "2026-11-23T00:00:00Z")]), "__typename": "PullRequest"}
        class Bulk(UnblockGH):
            def graphql(self, query, variables=None):
                return {"nodes": [node]} if "nodes(ids:" in query else super().graphql(query, variables)
        by = {a["item"]: a for a in gather(Bulk(hits=[hit]), items=[])["asks"]}
        self.assertEqual((by["proj#7"]["kind"], by["proj#7"]["who"]), ("formal_review", ["b"]))
        self.assertIn("formal review", by["proj#7"]["suggestion"])


class Piece3ReviewTests(unittest.TestCase):
    def lead_cfg(self):
        c2 = people.pcfg()
        c2["spaces"]["proj"]["stewards"] = ["me", "a"]
        return c2

    def test_a_failed_search_costs_only_its_part_and_is_noted(self) -> None:
        import io as _io
        class RateLimited(UnblockGH):
            def get(self, path, cache=False, conditional=True):
                if path.startswith("/search/issues") and ("comments%3A0" in path or "is%3Apr%20is%3Aopen%20updated" in path):
                    raise urllib.error.HTTPError(path, 403, "Forbidden", {"Retry-After": "60"}, _io.BytesIO(b"{}"))
                return super().get(path, cache, conditional)
        v = unblock.gather(RateLimited(), self.lead_cfg(), "me", now_t=NOW,
                           board_items=[{"status": "Ready", "lead": "gone", "spaces": ["proj"],
                                         "content": {"repository": "sensein/proj", "number": 9, "url": "u", "title": "t"}}],
                           members={"me", "a"}, budget=sync.Budget(300))
        self.assertEqual([a["kind"] for a in v["asks"]], ["orphaned"])  # orphans still found
        self.assertTrue(any("first replies: skipped, GitHub's search rate limit" in n for n in v["notes"]))
        self.assertTrue(any("former members: skipped" in n for n in v["notes"]))

    def test_first_replies_read_newest_first_across_pages_and_note_truncation(self) -> None:
        olds = [{**t.hit("sensein/proj", 100 + i, by="b"), "author_association": "MEMBER", "created_at": "2026-06-01T00:00:00Z"} for i in range(100)]
        fresh = {**t.hit("sensein/proj", 7, by="newbie"), "author_association": "FIRST_TIMER", "created_at": "2026-11-22T00:00:00Z"}
        seen = []
        class Paged(UnblockGH):
            def get(self, path, cache=False, conditional=True):
                if path.startswith("/search/issues") and "comments%3A0" in path:
                    seen.append(path)
                    return {"items": [fresh] + olds[:99] if "page=1" in path else olds[99:]}
                return super().get(path, cache, conditional)
        v = unblock.gather(Paged(), self.lead_cfg(), "me", now_t=NOW, board_items=[], members={"me", "a", "b"}, budget=sync.Budget(300))
        self.assertIn("proj#7", [a["item"] for a in v["asks"]])
        self.assertTrue(all("order=desc" in p for p in seen))

    def test_bot_and_author_reviews_do_not_count_as_a_reply(self) -> None:
        pr = {**t.hit("sensein/proj", 8, by="kab", pr=True), "author_association": "MEMBER", "created_at": "2026-11-20T00:00:00Z"}
        class Revs(UnblockGH):
            def get(self, path, cache=False, conditional=True):
                if path.startswith("/search/issues") and "comments%3A0" in path:
                    return {"items": [pr]}
                if "/pulls/8/reviews" in path:
                    return [{"user": {"login": "kab"}}, {"user": {"login": "ci-bot", "type": "Bot"}}]
                return super().get(path, cache, conditional)
        v = unblock.gather(Revs(), self.lead_cfg(), "me", now_t=NOW, board_items=[], members={"me", "a", "kab"}, budget=sync.Budget(300))
        self.assertIn("proj#8", [a["item"] for a in v["asks"]])

    def test_a_team_or_list_lead_is_not_orphaned_unless_everyone_left(self) -> None:
        def item(lead, n):
            return {"status": "Ready", "lead": lead, "spaces": ["proj"], "content": {"repository": "sensein/proj", "number": n, "url": "u", "title": "t"}}
        v = unblock.gather(UnblockGH(), self.lead_cfg(), "me", now_t=NOW,
                           board_items=[item("sensein/core", 1), item("a, gone", 2), item("gone, gone2", 3)],
                           members={"me", "a"}, budget=sync.Budget(300))
        self.assertEqual([a["item"] for a in v["asks"] if a["kind"] == "orphaned"], ["proj#3"])

    def test_a_failed_bulk_chunk_is_noted_and_falls_back(self) -> None:
        hits = [{**t.hit("sensein/proj", 1, by="b", comments=1), "node_id": "N1"}]
        class Broken(UnblockGH):
            def graphql(self, query, variables=None):
                if "nodes(ids:" in query:
                    raise RuntimeError("boom")
                return super().graphql(query, variables)
        v = gather(Broken(hits=hits, comments={"sensein/proj#1": [c("b", "2026-11-22T00:00:00Z", 1)]}), items=[])
        self.assertIn("proj#1", [a["item"] for a in v["asks"]])
        self.assertTrue(any("not read in bulk" in n for n in v["notes"]))


class Piece3BudgetTests(unittest.TestCase):
    def test_lead_checks_get_their_own_slice_and_a_timeout_does_not_crash(self) -> None:
        c2 = people.pcfg()
        c2["spaces"]["proj"]["stewards"] = ["me"]
        hits = [t.hit("sensein/proj", 1, by="b", comments=1)]
        class Slow(UnblockGH):
            def get(self, path, cache=False, conditional=True):
                if path.startswith("/search/issues") and "comments%3A0" in path:
                    raise TimeoutError("read timed out")
                return super().get(path, cache, conditional)
        v = unblock.gather(Slow(hits=hits, comments={"sensein/proj#1": [c("b", "2026-11-22T00:00:00Z", 1)]}), c2, "me",
                           now_t=NOW, board_items=[{"status": "Ready", "lead": "['none']", "spaces": ["proj"],
                                                   "content": {"repository": "sensein/proj", "number": 9, "url": "u", "title": "t"}}],
                           members={"me", "b"}, budget=sync.Budget(300))
        kinds = {a["item"]: a["kind"] for a in v["asks"]}
        self.assertEqual(kinds.get("proj#1"), "your_move")   # the thread asks survive
        self.assertNotIn("proj#9", kinds)                     # a placeholder Lead is not someone who left
        self.assertTrue(any("first replies: skipped" in n for n in v["notes"]))
