"""Stacks are one unit, and review requests decide whose move it is (lab-colab#32 follow-up).

A stack (PRs into an open Goal's integration branch, or a chain of PRs where one's base is another's head) is listed as
one stack: never as its separate PRs on the board, in `inbox`, or in `unblock`. On a PR with an open review request,
the request decides whose move it is, whoever spoke last. No network: every GitHub call goes to an in-memory fake.
"""
from __future__ import annotations

import sys
import unittest
from datetime import datetime, timezone

import test_lab_colab_people as pp  # noqa: E402  (loads colab once, with the hermetic setup)

sys.path.insert(0, str(pp.ops.SKILL / "scripts"))
import colab_stack as cst  # noqa: E402
import colab_summary as csum  # noqa: E402
import colab_sync as sync  # noqa: E402
import colab_threads as th  # noqa: E402
import colab_unblock as ub  # noqa: E402

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)


def setUpModule() -> None:
    pp.setUpModule()


def tearDownModule() -> None:
    pp.tearDownModule()


def sp(by, at, kind="comment", bot=False):
    return {"by": by, "at": at, "kind": kind, "bot": bot, "url": "", "state": "", "api": ""}


def pr(n, base, head, repo="sensein/proj", head_repo=None, state="open"):
    return {"repo": repo, "number": n, "base": base, "head": head, "head_repo": head_repo or repo,
            "url": f"https://github.com/{repo}/pull/{n}", "state": state}


class WhoseMoveTests(unittest.TestCase):
    PR = {"pull_request": {}, "user": {"login": "author"}}

    def test_review_request_makes_it_yours_even_when_you_spoke_last(self) -> None:
        item = {**self.PR, "requested_reviewers": [{"login": "me"}]}
        mv = th.whose_move(item, [sp("author", "2026-11-10T00:00:00Z", "opened"), sp("me", "2026-11-11T00:00:00Z")], "me", NOW)
        self.assertEqual((mv["move"], mv["reason"], mv["waiting_on"]), ("yours", "review_requested", ["me"]))

    def test_a_thank_you_does_not_flip_a_requested_review(self) -> None:
        item = {**self.PR, "requested_reviewers": [{"login": "rev"}], "requested_teams": [{"slug": "core"}]}
        speakers = [sp("author", "2026-11-10T00:00:00Z", "opened"), sp("rev", "2026-11-11T00:00:00Z")]
        mv = th.whose_move(item, speakers, "author", NOW)  # the reviewer commented last ("thanks"), the request still stands
        self.assertEqual((mv["move"], mv["waiting_on"], mv["reason"]), ("waiting", ["rev", "team:core"], "review_requested"))
        self.assertEqual(mv["last_by"], "rev")

    def test_without_a_request_who_spoke_last_decides(self) -> None:
        item = {**self.PR, "requested_reviewers": []}  # the review was submitted: GitHub cleared the request
        speakers = [sp("author", "2026-11-10T00:00:00Z", "opened"), sp("rev", "2026-11-11T00:00:00Z", "review")]
        mv = th.whose_move(item, speakers, "author", NOW)
        self.assertEqual((mv["move"], mv["reason"]), ("yours", "last_spoke"))
        issue = {"user": {"login": "x"}, "requested_reviewers": [{"login": "me"}]}  # issues have no review requests
        self.assertEqual(th.whose_move(issue, [sp("me", "2026-11-11T00:00:00Z")], "me", NOW)["move"], "waiting")

    def test_unknown_requests_fall_back_to_who_spoke_last(self) -> None:
        mv = th.whose_move(dict(self.PR), [sp("rev", "2026-11-11T00:00:00Z")], "me", NOW)
        self.assertEqual((mv["move"], mv["reason"]), ("yours", "last_spoke"))
        self.assertEqual(th.whose_move(dict(self.PR), [], "me", NOW)["move"], "unknown")

    def test_bulk_read_annotates_requests_and_branches(self) -> None:
        class G:
            def graphql(self, q, v):
                assert "reviewRequests" in q and "baseRefName" in q
                return {"nodes": [{"__typename": "PullRequest", "id": "P1", "createdAt": "2026-11-10T00:00:00Z",
                                   "author": {"login": "Author"}, "comments": {"nodes": []}, "reviews": {"nodes": []},
                                   "baseRefName": "feat/a", "headRefName": "feat/b", "headRepository": {"nameWithOwner": "Sensein/Proj"},
                                   "reviewRequests": {"nodes": [{"requestedReviewer": {"__typename": "User", "login": "Me"}},
                                                                {"requestedReviewer": {"__typename": "Team", "slug": "Core"}}]}}]}
        item = {"node_id": "P1", "pull_request": {}}
        th.last_speakers_bulk(G(), [item], sync.Budget(10))
        self.assertEqual(item["requested_reviewers"], [{"login": "me"}])
        self.assertEqual(item["requested_teams"], [{"slug": "core"}])
        self.assertEqual((item["base_ref"], item["head_ref"], item["head_repo"]), ("feat/a", "feat/b", "sensein/proj"))


class ReviewFixTests(unittest.TestCase):
    """Findings from the independent review of agent_skills#116."""

    def test_a_fork_pr_on_a_members_branch_does_not_hide_it(self) -> None:
        g = cst.stack_groups([pr(1, "main", "feat"), pr(2, "feat", "x", head_repo="evil/proj")])
        self.assertEqual(g["of"], {})
        g = cst.stack_groups([pr(1, "main", "feat"), {**pr(2, "feat", "x"), "head_repo": ""}])  # a deleted fork
        self.assertEqual(g["of"], {})

    def test_gitflow_develop_is_a_shared_base_not_a_stack(self) -> None:
        rows = [pr(10, "main", "develop"), pr(11, "develop", "f1"), pr(12, "develop", "f2"), pr(13, "develop", "f3")]
        self.assertEqual(cst.stack_groups(rows)["of"], {})
        wide = [pr(1, "main", "base")] + [pr(n, "base", f"f{n}") for n in range(2, 7)]  # five PRs on one branch
        self.assertEqual(cst.stack_groups(wide)["of"], {})
        goals = [{"ref": "sensein/x#1", "repo": "sensein/proj", "branch": "main", "url": "", "title": ""}]
        self.assertEqual(cst.stack_groups([pr(8, "main", "q")], goals)["of"], {})  # a Goal on main hides nothing

    def test_closed_prs_never_link_a_chain(self) -> None:
        g = cst.stack_groups([pr(1, "main", "a", state="merged"), pr(2, "a", "b")])
        self.assertEqual(g["of"], {})

    def test_a_third_persons_question_is_a_real_turn(self) -> None:
        item = {"pull_request": {}, "user": {"login": "me"}, "requested_reviewers": [{"login": "bob"}]}
        speakers = [sp("me", "2026-11-10T00:00:00Z", "opened"), sp("carol", "2026-11-11T00:00:00Z")]
        mv = th.whose_move(item, speakers, "me", NOW)
        self.assertEqual((mv["move"], mv["reason"]), ("yours", "last_spoke"))
        speakers.append(sp("me", "2026-11-12T00:00:00Z"))  # answered: back to waiting on the reviewer
        self.assertEqual(th.whose_move(item, speakers, "me", NOW)["waiting_on"], ["bob"])

    def test_tag_stacks_uses_goals(self) -> None:
        threads = [{"item": "proj#9", "kind": "pull_request", "url": "u9", "move": "yours", "waiting_on": ["me"],
                    "age_days": 1, "base_ref": "stack/x", "head_ref": "p9", "head_repo": "sensein/proj"}]
        goals = [{"ref": "sensein/lab-colab#47", "repo": "sensein/proj", "branch": "stack/x", "url": "G", "title": "t"}]
        stacks = th.tag_stacks(threads, goals, org="sensein")
        self.assertEqual([s["goal"] for s in stacks], ["sensein/lab-colab#47"])


class StackGroupTests(unittest.TestCase):
    def test_a_chain_is_one_stack_in_base_order(self) -> None:
        g = cst.stack_groups([pr(12, "b", "c"), pr(10, "main", "a"), pr(11, "a", "b"), pr(20, "main", "z")])
        self.assertEqual(len(g["stacks"]), 1)
        st = g["stacks"][0]
        self.assertEqual((st["numbers"], st["base"], st["goal"]), ([10, 11, 12], "main", ""))
        self.assertNotIn("sensein/proj#20", g["of"])  # a lone PR into main is not a stack
        self.assertEqual(g["of"]["sensein/proj#11"], st["key"])
        self.assertIn("stack of 3 PRs (#10..#12, base order)", cst.stack_label(st))

    def test_a_goal_branch_makes_even_one_pr_a_planned_stack(self) -> None:
        goals = [{"ref": "sensein/lab-colab#47", "repo": "sensein/proj", "branch": "stack/x", "url": "G", "title": "t"}]
        g = cst.stack_groups([pr(5, "stack/x", "p1"), pr(6, "p1", "p2"), pr(7, "stack/x", "p3"), pr(8, "main", "q")], goals)
        self.assertEqual([s["key"] for s in g["stacks"]], ["sensein/lab-colab#47"])  # several roots: one stack
        self.assertEqual(sorted(g["stacks"][0]["numbers"]), [5, 6, 7])
        self.assertNotIn("sensein/proj#8", g["of"])
        alone = cst.stack_groups([pr(9, "stack/x", "p9")], goals)
        self.assertEqual(alone["of"], {"sensein/proj#9": "sensein/lab-colab#47"})

    def test_a_fork_head_never_links_a_chain(self) -> None:
        g = cst.stack_groups([pr(1, "main", "a", head_repo="someone/proj"), pr(2, "a", "b")])
        self.assertEqual(g["stacks"], [])

    def test_open_goals_counts_members_goals_with_a_stack_block_only(self) -> None:
        block = "```stack\nrepo: sensein/proj\nbranch: stack/x\nrelease: main\nlead: me\n```"
        class G:
            def get(self, path, conditional=True):
                return {"items": [
                    {"number": 47, "user": {"login": "me"}, "body": block, "html_url": "G", "title": "t", "node_id": "I_g",
                     "repository_url": "https://api.github.com/repos/sensein/lab-colab"},
                    {"number": 48, "user": {"login": "outsider"}, "body": block.replace("stack/x", "main"),
                     "repository_url": "https://api.github.com/repos/sensein/lab-colab"},
                    {"number": 49, "user": {"login": "me"}, "body": "no block",
                     "repository_url": "https://api.github.com/repos/sensein/lab-colab"}]}
        goals = cst.open_goals(G(), pp.pcfg(), {"me"})
        self.assertEqual([(x["ref"], x["branch"]) for x in goals], [("sensein/lab-colab#47", "stack/x")])


class InboxStackTests(unittest.TestCase):
    def threads(self):
        def t(n, base, head, move="yours"):
            return {"item": f"proj#{n}", "kind": "pull_request", "url": f"u{n}", "move": move, "waiting_on": ["me"] if move == "yours" else ["rev"],
                    "age_days": n, "base_ref": base, "head_ref": head, "head_repo": "sensein/proj"}
        return [t(10, "main", "a", "waiting"), t(11, "a", "b"), t(12, "b", "c", "waiting"),
                {"item": "proj#3", "kind": "issue", "url": "i3", "move": "yours", "waiting_on": ["me"], "age_days": 1}]

    def test_threads_of_a_stack_are_tagged_and_the_stack_listed_once(self) -> None:
        threads = self.threads()
        stacks = th.tag_stacks(threads, org="sensein")
        self.assertEqual(len(stacks), 1)
        self.assertEqual((stacks[0]["numbers"], stacks[0]["move"], stacks[0]["yours"]), ([10, 11, 12], "yours", 1))
        self.assertEqual([t.get("stack") is not None for t in threads], [True, True, True, False])

    def test_what_changed_shows_a_stack_as_one_line(self) -> None:
        threads = self.threads()
        stacks = th.tag_stacks(threads, org="sensein")
        stack_of = {t["item"]: stacks[0] for t in threads if t.get("stack")}
        events = [{"id": f"proj:pull_request:{n}:commented:2026-11-12T0{n % 10}:00:00Z", "kind": "pull_request",
                   "transition": "commented", "repo": "proj", "source": f"u{n}", "tier": "lab", "at": "2026-11-12T00:00:00Z",
                   "authors": ["rev"], "count": 1, "summary": f"PR {n}", "spaces": ["proj"]} for n in (10, 11, 12)]
        events.append({**events[0], "id": "proj:pull_request:20:commented:x", "summary": "lone PR", "source": "u20"})
        summary = csum.collapse(events, "me", set(), stacks=stack_of)
        items = summary["spaces"][0]["repos"][0]["items"]
        self.assertEqual(len(items), 2)
        stack = next(i for i in items if i["kind"] == "stack")
        self.assertEqual(stack["comments"], 3)
        self.assertIn("stack of 3 PRs", stack["summary"])
        self.assertNotIn("PR 11", "\n".join(csum.lines(summary)))


class UnblockStackTests(unittest.TestCase):
    def ask(self, n, kind="review_requested", base=None, head=None, who=("author",), decisions=0):
        a = {"kind": kind, "item": f"proj#{n}", "url": f"u{n}", "tier": "lab", "summary": "", "who": list(who), "since": "",
             "age_days": n, "holds_up": 1, "untrusted": False, "is_pr": True}
        if base:
            a.update(base_ref=base, head_ref=head, head_repo="sensein/proj")
        if decisions:
            a["decisions"] = decisions
        return a

    def test_a_real_stack_is_one_ask_and_a_decision_list_ranks_above_it(self) -> None:
        asks = [self.ask(10, base="main", head="a"), self.ask(11, "your_move", base="a", head="b", who=("other",)),
                self.ask(12, "decisions", base="b", head="c", decisions=4),
                self.ask(30, base="main", head="x", who=("p",)), self.ask(31, base="main", head="y", who=("p",))]
        out = ub.group_stacks(asks, org="sensein")
        stacks = [a for a in out if a["kind"] == "stack"]
        real = next(a for a in stacks if a.get("stacked"))
        self.assertEqual(real["items"], ["proj#10", "proj#11"])
        self.assertEqual(sorted(real["who"]), ["author", "other"])
        heuristic = next(a for a in stacks if not a.get("stacked"))  # not stacked, same people: grouped as before
        self.assertEqual(heuristic["items"], ["proj#30", "proj#31"])
        dec = next(a for a in out if a["kind"] == "decisions")
        self.assertEqual(dec["holds_up_stack"], real["item"])
        self.assertGreater(dec["holds_up"], real["holds_up"])
        text = "\n".join(ub.unblock_lines({"asks": [{**real, "suggestion": "s"}], "restricted": 0, "notes": []}))
        self.assertIn("a stack of 2 PRs waiting on you (base order: proj#10, proj#11)", text)


class BoardGH(pp.FakeSyncGH):
    """FakeSyncGH plus pulls listings, the Goal search, the board's PR items, and item deletion."""

    BLOCK = "```stack\nrepo: sensein/proj\nbranch: stack/x\nrelease: main\nlead: me\n```"

    def __init__(self, pulls=(), board=(), **kw):
        super().__init__(**kw)
        self.pulls = list(pulls)
        self.board = list(board)

    def get(self, path, cache=False, conditional=True):
        if path.startswith("/repos/sensein/proj/pulls?"):
            self.gets.append(path)
            state = "open" if "state=open" in path else "closed"
            return [p for p in self.pulls if (p["state"] == "open") == (state == "open")] if "page=1" in path else []
        if path.startswith("/search/issues?"):
            self.gets.append(path)
            return {"items": [{"number": 47, "user": {"login": "me"}, "body": self.BLOCK, "html_url": "G", "title": "goal",
                               "node_id": "I_goal", "repository_url": "https://api.github.com/repos/sensein/lab-colab"}]}
        return super().get(path, cache, conditional)

    def graphql(self, query, variables=None):
        if "items(first: 100" in query:
            return {"organization": {"projectV2": {"items": {"pageInfo": {"hasNextPage": False}, "nodes": self.board}}}}
        if "deleteProjectV2Item" in query:
            self.writes.append(("delete", variables))
            return {"deleteProjectV2Item": {"deletedItemId": variables["item"]}}
        return super().graphql(query, variables)


def rest_pr(n, base, head, state="open"):
    return {"number": n, "html_url": f"https://github.com/sensein/proj/pull/{n}", "state": state, "merged_at": None,
            "base": {"ref": base}, "head": {"ref": head, "repo": {"full_name": "sensein/proj"}}}


class BoardTests(unittest.TestCase):
    def cfg(self):
        return pp.pcfg(project_add=["issue", "pull_request"])

    def test_sync_keeps_stack_pieces_off_the_board_and_credits_the_goal(self) -> None:
        items = [pp.issue(1), pp.issue(5, pr=True), pp.issue(6, pr=True), pp.issue(8, pr=True)]
        pulls = [rest_pr(5, "stack/x", "p1"), rest_pr(6, "p1", "p2"), rest_pr(8, "main", "q")]
        nodes = {"I_5": {**pp.node(), "reviews": {"nodes": [{"author": {"login": "me"}}]}},
                 "I_goal": pp.node(on_board="PVTI_goal", contributions="b: review")}
        gh = BoardGH(pulls=pulls, issues={"sensein/proj": items}, nodes=nodes)
        state: dict = {}
        report = sync.sync_once(gh, self.cfg(), "Me", state, now_t=NOW, sleep=lambda s: None)
        adds = [v["content"] for k, v in gh.writes if k == "add"]
        self.assertIn("I_1", adds)
        self.assertIn("I_8", adds)  # a PR outside any stack goes on the board
        self.assertNotIn("I_5", adds)
        self.assertNotIn("I_6", adds)
        self.assertEqual(sorted(report["stacked"]), ["sensein/proj#5", "sensein/proj#6"])
        self.assertEqual(report["goals_credited"], ["sensein/lab-colab#47"])
        texts = [v["text"] for k, v in gh.writes if "text" in v and v["item"] == "PVTI_goal"]
        self.assertEqual(texts, ["b: review; me: fix"])  # the piece's author: fix
        self.assertEqual(state["goals"]["list"][0]["branch"], "stack/x")  # Goals cached a day: refs and branches only

    def test_only_open_prs_join_the_board(self) -> None:
        items = [pp.issue(1, state="closed"), pp.issue(5, pr=True, state="closed"), pp.issue(6, pr=True)]
        gh = BoardGH(pulls=[rest_pr(6, "main", "q")], issues={"sensein/proj": items})
        report = sync.sync_once(gh, self.cfg(), "Me", {}, now_t=NOW, sleep=lambda s: None)
        adds = [v["content"] for k, v in gh.writes if k == "add"]
        self.assertEqual(sorted(adds), ["I_1", "I_6"])  # closed issues still join (history of the lab's work)
        self.assertEqual(report["closed_prs_skipped"], 1)

    def test_a_closed_pr_someone_put_on_the_board_still_gets_contributions(self) -> None:
        items = [pp.issue(5, pr=True, state="closed")]
        board = [{"id": "PVTI_5", "content": {"__typename": "PullRequest", "number": 5,
                                               "repository": {"nameWithOwner": "sensein/proj"}}}]
        nodes = {"I_5": pp.node(on_board="PVTI_5", contributions="b: review")}
        gh = BoardGH(issues={"sensein/proj": items}, board=board, nodes=nodes)
        state: dict = {}
        report = sync.sync_once(gh, self.cfg(), "Me", state, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(report["closed_prs_skipped"], 0)
        self.assertEqual(report["contributions_set"], ["sensein/proj#5"])  # the author's fix, merged in
        self.assertEqual(state["board_prs"]["refs"], ["sensein/proj#5"])  # refs only, cached a day

    def test_an_unreadable_board_is_unknown_never_empty(self) -> None:
        class NoBoard(BoardGH):
            def graphql(self, query, variables=None):
                if "items(first: 100" in query:
                    return {"organization": {"projectV2": None}}
                return super().graphql(query, variables)
        state: dict = {}
        self.assertIs(sync.board_pr_refs(NoBoard(), "sensein", 5, state, sync.Budget(50), NOW), False)
        self.assertNotIn("board_prs", state)  # a failed read is never cached
        self.assertIs(sync.board_pr_refs(BoardGH(), "sensein", 5, state, sync.Budget(2), NOW), False)  # budget kept
        items = [pp.issue(5, pr=True, state="closed")]
        gh = NoBoard(issues={"sensein/proj": items}, nodes={"I_5": pp.node(on_board="PVTI_5")})
        report = sync.sync_once(gh, self.cfg(), "Me", {}, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(report["closed_prs_skipped"], 0)  # unknown: read the PR, which is on the board
        self.assertEqual(report["contributions_set"], ["sensein/proj#5"])

    def board_item(self, n, base, head, contributions=""):
        return {"id": f"PVTI_{n}", "content": {"__typename": "PullRequest", "number": n, "url": f"u{n}", "state": "OPEN",
                                               "baseRefName": base, "headRefName": head,
                                               "headRepository": {"nameWithOwner": "sensein/proj"},
                                               "repository": {"nameWithOwner": "sensein/proj", "isPrivate": True}},
                "contributions": {"text": contributions} if contributions else None}  # unknown visibility: counts only

    def test_prune_lists_then_removes_pieces_moving_contributions_to_the_goal(self) -> None:
        board = [self.board_item(5, "stack/x", "p1", "kab: review"), self.board_item(8, "main", "q"),
                 {"id": "PVTI_i", "content": {"__typename": "Issue", "number": 1}}]
        nodes = {"I_goal": pp.node(on_board="PVTI_goal", contributions="me: report")}
        gh = BoardGH(pulls=[rest_pr(5, "stack/x", "p1"), rest_pr(8, "main", "q")], board=board, nodes=nodes)
        dry = sync.prune_board(gh, self.cfg(), "me", {}, yes=False, now_t=NOW, sleep=lambda s: None)
        self.assertEqual([r["item"] for r in dry["remove"]], ["sensein/proj#5"])
        self.assertEqual([k for k, _ in gh.writes], [])  # a dry run writes nothing
        done = sync.prune_board(gh, self.cfg(), "me", {}, yes=True, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(done["removed"], ["sensein/proj#5"])
        self.assertEqual(done["carried"], ["sensein/proj#5 -> sensein/lab-colab#47"])
        moved = [v["text"] for k, v in gh.writes if "text" in v]
        self.assertEqual(moved, ["kab: review; me: report"])
        self.assertEqual([v["item"] for k, v in gh.writes if k == "delete"], ["PVTI_5"])

    def test_prune_removes_every_pr_when_prs_are_left_off_the_board(self) -> None:
        gh = BoardGH(board=[self.board_item(8, "main", "q")])
        res = sync.prune_board(gh, pp.pcfg(), "me", {}, yes=False, now_t=NOW, sleep=lambda s: None)
        self.assertEqual([(r["item"], r["why"][:6]) for r in res["remove"]], [("sensein/proj#8", "PRs ar")])

    def test_prune_keeps_credit_with_nowhere_to_go_and_never_touches_closed_prs(self) -> None:
        closed = self.board_item(9, "main", "z", "b: review")
        closed["content"]["state"] = "MERGED"
        gh = BoardGH(board=[self.board_item(8, "main", "q", "kab: review"), self.board_item(7, "main", "w"), closed])
        res = sync.prune_board(gh, pp.pcfg(), "me", {}, yes=True, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(res["removed"], ["sensein/proj#7"])
        self.assertEqual([k["item"] for k in res["kept"]], ["sensein/proj#8"])
        self.assertEqual([v["item"] for k, v in gh.writes if k == "delete"], ["PVTI_7"])

    def test_a_piece_whose_goal_cannot_take_its_contributions_is_kept(self) -> None:
        gh = BoardGH(pulls=[rest_pr(5, "stack/x", "p1")], board=[self.board_item(5, "stack/x", "p1", "kab: review")])
        cfg = self.cfg()
        orig = gh.graphql
        def no_contrib(query, variables=None):
            reply = orig(query, variables)
            if "contributions: field" in query:
                reply["organization"]["projectV2"]["contributions"] = None
            return reply
        gh.graphql = no_contrib
        res = sync.prune_board(gh, cfg, "me", {}, yes=True, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(res["removed"], [])
        self.assertTrue(res["failed"] and "kept" in res["failed"][0])
        self.assertIn("sensein/lab-colab#47", res["failed"][0])  # a Goal that is not restricted is named


if __name__ == "__main__":
    unittest.main()
