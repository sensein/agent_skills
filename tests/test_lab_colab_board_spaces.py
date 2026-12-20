"""Spaces decide what is on the board (lab-colab): only items from repos in a configured space join the Project, sync
sets Spaces on every board item whose value is empty or wrong (whatever its age or --since), without rewriting values
already right, `sync --prune` lists and removes items from repos in no space, and transient GitHub failures are retried
or stop the run cleanly with its progress kept. No network: in-memory fakes only.
"""
from __future__ import annotations

import http.client
import io
import json
import sys
import tempfile
import unittest
import urllib.error
from datetime import datetime, timezone
from pathlib import Path
from unittest import mock

import test_lab_colab_people as pp  # noqa: E402  (loads colab once, with the hermetic setup)
import test_lab_colab_stacks as stk  # noqa: E402

colab = pp.colab
bus = pp.ops.bus
sys.path.insert(0, str(pp.ops.SKILL / "scripts"))
import colab_sync as sync  # noqa: E402

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)


def setUpModule() -> None:
    pp.setUpModule()


def tearDownModule() -> None:
    pp.tearDownModule()


def board_node(n, repo="sensein/proj", spaces=(), labels=(), kind="Issue", private=True, contributions=None, state="OPEN",
               last=None):
    return {"id": f"PVTI_{n}", "isArchived": False,
            "content": {"__typename": kind, "id": f"I_{n}", "number": n, "url": f"u{n}", "state": state,
                        "repository": {"nameWithOwner": repo, "isPrivate": private},
                        "labels": {"nodes": [{"name": x} for x in labels]}},
            "spaces": {"options": [{"name": s} for s in spaces]} if spaces else None,
            "lastActivity": {"date": last} if last else None,
            "contributions": {"text": contributions} if contributions else None}


class SpacesGH(pp.FakeSyncGH):
    """FakeSyncGH plus the board (in pages, with cursors c1, c2...), board items read by id, renamed repos, the
    Project's workflows, and item deletion."""

    def __init__(self, board=(), pages=None, renamed=None, workflows=(), pitems=None, **kw):
        super().__init__(**kw)
        self.pages = pages if pages is not None else [list(board)]
        self.renamed = dict(renamed or {})
        self.workflows = list(workflows)
        self.pitems = dict(pitems or {})
        self.board_reads, self.pitem_reads = [], []

    def get(self, path, cache=False, conditional=True):
        reply = super().get(path, cache, conditional)
        full = path.split("?")[0][len("/repos/"):] if path.startswith("/repos/") else ""
        if isinstance(reply, dict) and full.count("/") == 1 and "visibility" in reply:
            reply = {**reply, "full_name": self.renamed.get(full, full)}
        return reply

    def graphql(self, query, variables=None):
        variables = variables or {}
        if "workflows(first" in query:
            return {"organization": {"projectV2": {"workflows": {"nodes": [{"name": w, "enabled": True} for w in self.workflows]
                                                                + [{"name": "Item closed", "enabled": True}]}}}}
        if "... on ProjectV2Item {" in query:
            self.pitem_reads.append(variables["id"])
            return {"node": self.pitems.get(variables["id"])}
        if "items(first: 100" in query:
            self.board_reads.append(variables.get("after"))
            i = 0 if not variables.get("after") else int(variables["after"][1:])
            more = i + 1 < len(self.pages)
            return {"organization": {"projectV2": {"items": {
                "pageInfo": {"hasNextPage": more, "endCursor": f"c{i + 1}" if more else None}, "nodes": self.pages[i]}}}}
        if "deleteProjectV2Item" in query:
            self.writes.append(("delete", variables))
            return {"deleteProjectV2Item": {"deletedItemId": variables["item"]}}
        return super().graphql(query, variables)

    def spaces_writes(self):
        return {v["item"]: v["options"] for _, v in self.writes if "options" in v}


def run(gh, state=None, cfg=None, **kw):
    state = {} if state is None else state
    report = sync.sync_once(gh, cfg or pp.pcfg(), "Me", state, now_t=NOW, sleep=lambda s: None, **kw)
    return report, state


class BackfillTests(unittest.TestCase):
    def test_sets_empty_and_wrong_spaces_whatever_their_age_and_leaves_right_ones(self) -> None:
        board = [board_node(1),  # empty, and last active long before the board window
                 board_node(2, spaces=["proj"]),  # right: never rewritten
                 board_node(3, spaces=["infra"]),  # wrong
                 board_node(4, repo="up/lib", private=False),  # another org's repo in a space
                 board_node(5, repo="other/x"),  # in no space: left alone (prune's job), counted
                 board_node(6, spaces=["proj"], labels=["space:infra"]),  # a space: label adds a space
                 board_node(7, repo="sensein/Tools", spaces=["infra"])]  # case and the org's prefix do not matter
        gh = SpacesGH(board=board)
        report, state = run(gh, backfill=True, since="2026-11-01T00:00:00Z")
        self.assertEqual(gh.spaces_writes(), {"PVTI_1": ["o_proj"], "PVTI_3": ["o_proj"], "PVTI_4": ["o_proj"],
                                              "PVTI_6": ["o_infra", "o_proj"]})
        self.assertEqual(sorted(report["spaces_backfilled"]),
                         ["sensein/proj#1", "sensein/proj#3", "sensein/proj#6", "up/lib#4"])
        self.assertEqual(report["board_out_of_space"], 1)
        self.assertNotIn("spaces_scan", state)  # the whole board was checked
        fixed = [board_node(1, spaces=["proj"]), board_node(2, spaces=["proj"]), board_node(3, spaces=["proj"]),
                 board_node(4, repo="up/lib", spaces=["proj"]), board_node(5, repo="other/x"),
                 board_node(6, spaces=["infra", "proj"], labels=["space:infra"])]
        again = SpacesGH(board=fixed)
        report, _ = run(again, backfill=True)
        self.assertEqual((again.writes, report["spaces_backfilled"]), ([], []))  # idempotent: nothing rewritten

    def test_restricted_items_are_counted_never_named(self) -> None:
        cfg = pp.pcfg()
        cfg["tiers"]["restricted"] = ["proj"]
        report, _ = run(SpacesGH(board=[board_node(1)]), cfg=cfg, backfill=True)
        self.assertEqual((report["spaces_backfilled"], report["spaces_backfilled_restricted"]), ([], 1))

    def test_resumes_where_the_budget_stopped_it(self) -> None:
        pages = [[board_node(1), board_node(2), board_node(3)], [board_node(4), board_node(5), board_node(6)]]
        gh = SpacesGH(pages=pages)
        report, state = run(gh, backfill=True, budget_calls=sync.LOOKUP_CALLS + 8)  # 8 left: half kept for the rest
        self.assertEqual(sorted(gh.spaces_writes()), ["PVTI_1", "PVTI_2", "PVTI_3"])
        self.assertEqual(state["spaces_scan"], {"project": "PVT", "after": "c1"})
        self.assertTrue(any("Spaces check" in n for n in report["notes"]))
        gh2 = SpacesGH(pages=pages)
        report, state = run(gh2, state=state, backfill=True)
        self.assertEqual(gh2.board_reads[0], "c1")  # starts on the page it stopped on
        self.assertEqual(sorted(gh2.spaces_writes()), ["PVTI_4", "PVTI_5", "PVTI_6"])
        self.assertNotIn("spaces_scan", state)

    def test_a_renamed_repo_counts_under_its_old_name(self) -> None:
        cfg = pp.pcfg()
        cfg["spaces"]["infra"]["repos"].append("oldname")
        repos = {**pp.FakeSyncGH().repos, "sensein/oldname": "public"}
        gh = SpacesGH(repos=repos, renamed={"sensein/oldname": "sensein/newname"},
                      board=[board_node(1, repo="sensein/newname", private=False)])
        report, state = run(gh, cfg=cfg, backfill=True)
        self.assertEqual(report["renamed"], ["sensein/oldname -> sensein/newname"])
        self.assertTrue(any("update [spaces]" in n for n in report["notes"]))
        self.assertEqual(state["visibility"]["oldname"]["name"], "sensein/newname")
        gh2 = SpacesGH(repos=repos, renamed=gh.renamed, board=gh.pages[0])
        report, _ = run(gh2, state=state, cfg=cfg, backfill=True)  # the next run knows the new name
        self.assertEqual(gh2.spaces_writes(), {"PVTI_1": ["o_infra"]})
        self.assertEqual(report["board_out_of_space"], 0)

    def test_cmd_sync_checks_the_board_except_on_the_automatic_run(self) -> None:
        gh = SpacesGH(board=[board_node(1)])
        out = io.StringIO()
        self.assertEqual(colab.cmd_sync(pp.pcfg(), client=(sync, gh), login="me", out=out, err=io.StringIO(), now_t=NOW,
                                        dry_run=True), 0)
        self.assertEqual(json.loads(out.getvalue())["spaces_backfilled"], ["sensein/proj#1"])
        self.assertEqual(gh.writes, [])  # a dry run writes nothing
        auto = SpacesGH(board=[board_node(1)])
        colab.cmd_sync(pp.pcfg(), auto=True, client=(sync, auto), login="auto-only", err=io.StringIO(), now_t=NOW)
        self.assertTrue(auto.gets)  # it ran
        self.assertEqual(auto.board_reads, [])  # the automatic run never pages through the board


class NoRewriteTests(unittest.TestCase):
    """Another org's issue or PR does not list this org's Project among its projectItems: sync must read the board
    item instead of re-adding it and rewriting values that are already right."""

    def external(self):
        return {"up/lib": [pp.issue(11, by="outsider", comments=1)]}, {"I_11": pp.node(comments=["b"])}

    def test_the_board_index_spares_the_add_and_the_rewrite(self) -> None:
        issues, nodes = self.external()
        gh = SpacesGH(issues=issues, nodes=nodes, board=[board_node(11, repo="up/lib", spaces=["proj"], private=False)])
        report, _ = run(gh, backfill=True)
        self.assertEqual((gh.writes, report["added"], report["spaces_set"]), ([], [], []))

    def test_a_stored_board_item_is_read_by_id(self) -> None:
        issues, nodes = self.external()
        pitem = {"id": "PVTI_11", "isArchived": False, "project": {"id": "PVT"}, "spaces": {"options": [{"name": "proj"}]}}
        gh = SpacesGH(issues=issues, nodes=nodes, pitems={"PVTI_11": pitem})
        state = {"items": {"up/lib#11": {"updated_at": "2026-11-01T00:00:00Z", "project_item": "PVTI_11"}}}
        report, _ = run(gh, state=state)
        self.assertEqual(gh.pitem_reads, ["PVTI_11"])
        self.assertEqual((gh.writes, report["added"]), ([], []))

    def test_an_add_that_finds_the_item_already_there_does_not_rewrite_it(self) -> None:
        issues, nodes = self.external()
        pitem = {"id": "PVTI_I_11", "project": {"id": "PVT"}, "spaces": {"options": [{"name": "proj"}]}}
        gh = SpacesGH(issues=issues, nodes=nodes, pitems={"PVTI_I_11": pitem})
        report, _ = run(gh)
        self.assertEqual(gh.kinds(), ["add"])  # the add is idempotent; Spaces were right
        self.assertEqual((report["added"], report["spaces_set"]), ([], []))


class MembershipTests(unittest.TestCase):
    def test_a_goal_in_a_repo_in_no_space_never_joins_the_board(self) -> None:
        items = [stk.pp.issue(5, pr=True), stk.pp.issue(6, pr=True)]
        pulls = [stk.rest_pr(5, "stack/x", "p1"), stk.rest_pr(6, "p1", "p2")]
        nodes = {"I_5": {**pp.node(), "reviews": {"nodes": [{"author": {"login": "me"}}]}}}
        cfg = pp.pcfg(project_add=["issue", "pull_request"])  # the Goal lives in sensein/lab-colab: in no space here
        gh = stk.BoardGH(pulls=pulls, issues={"sensein/proj": items}, nodes=nodes)
        report = sync.sync_once(gh, cfg, "Me", {}, now_t=NOW, sleep=lambda s: None)
        self.assertNotIn("I_goal", [v["content"] for k, v in gh.writes if k == "add"])
        self.assertEqual(report["added"], [])
        cfg["spaces"]["infra"]["repos"].append("lab-colab")
        gh = stk.BoardGH(pulls=pulls, issues={"sensein/proj": items}, nodes=nodes)
        sync.sync_once(gh, cfg, "Me", {}, now_t=NOW, sleep=lambda s: None)
        self.assertIn("I_goal", [v["content"] for k, v in gh.writes if k == "add"])

    def test_the_relay_adds_only_items_from_space_repos(self) -> None:
        gh = pp.ops.MissingProjectFieldTests.GH()
        with tempfile.TemporaryDirectory() as tmp:
            project, _ = pp.ops.MissingProjectFieldTests().sync(gh, {}, tmp)
            project.interval = 0
            project.add({"id": "elsewhere:issue:1:opened", "repo": "elsewhere", "node_id": "I_9", "kind": "issue",
                         "spaces": ["proj"], "transition": "opened"})
            entry: dict = {}
            project.track_external({"id": "up/x:issue:1:opened", "repo": "up/x", "node_id": "I_8", "kind": "issue",
                                    "tier": "public", "spaces": []}, {"me": ["comment"]}, entry, True, True)
            self.assertEqual(gh.mutations, [])
            self.assertNotIn("project_item", entry)
            project.add({"id": "proj:issue:1:opened", "repo": "proj", "node_id": "I_1", "kind": "issue",
                         "spaces": ["proj"], "transition": "opened"})
            self.assertEqual([n for n, _ in gh.mutations][:1], ["addProjectV2ItemById"])


class PruneOutOfSpaceTests(unittest.TestCase):
    def setup(self):
        cfg = pp.pcfg(project_add=["issue", "pull_request"])
        cfg["spaces"]["infra"]["repos"].append("oldname")
        repos = {**pp.FakeSyncGH().repos, "sensein/oldname": "public"}
        board = [board_node(1, spaces=["proj"]),
                 board_node(2, repo="other/x", contributions="me: fix"),
                 board_node(9, repo="Other/X", kind="PullRequest", state="MERGED"),
                 board_node(3, repo="sensein/newname", private=False),
                 {"id": "PVTI_draft", "content": {"__typename": "DraftIssue"}},
                 {"id": "PVTI_hidden", "content": None}]
        return cfg, SpacesGH(repos=repos, renamed={"sensein/oldname": "sensein/newname"}, board=board,
                             workflows=["Auto-add sub-issues to project"])

    def test_lists_then_removes_items_from_repos_in_no_space(self) -> None:
        cfg, gh = self.setup()
        dry = sync.prune_board(gh, cfg, "me", {}, yes=False, now_t=NOW, sleep=lambda s: None)
        self.assertEqual([(r["item"], r["contributions"]) for r in dry["remove"]], [("other/x#2", "me: fix"), ("other/x#9", "")])
        self.assertEqual(dry["out_of_space"], {"other/x": 2})
        self.assertTrue(any("oldname -> sensein/newname" in n for n in dry["notes"]))  # renamed: kept, noted
        self.assertTrue(any("Auto-add sub-issues to project" in n and "Item closed" not in n for n in dry["notes"]))
        self.assertEqual(gh.writes, [])
        done = sync.prune_board(gh, cfg, "me", {}, yes=True, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(done["removed"], ["other/x#2", "other/x#9"])
        self.assertEqual([v["item"] for k, v in gh.writes if k == "delete"], ["PVTI_2", "PVTI_9"])
        self.assertEqual(gh.sent, [])  # the issues themselves are never touched

    def test_cmd_sync_prune_says_how_many_come_from_repos_in_no_space(self) -> None:
        cfg, gh = self.setup()
        err = io.StringIO()
        colab.cmd_sync(cfg, prune=True, client=(sync, gh), login="me", out=io.StringIO(), err=err, now_t=NOW)
        self.assertIn("2 item(s) would be removed from the board (2 from repos in no space", err.getvalue())


class ResponseStub:
    def __init__(self, body=b"{}", fail=None):
        self.body, self.fail, self.headers = body, fail, {}

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def read(self):
        if self.fail:
            raise self.fail
        return self.body


def http_error(code, retry_after=None):
    return urllib.error.HTTPError("u", code, "x", {"Retry-After": retry_after} if retry_after else {}, None)


class ClientResilienceTests(unittest.TestCase):
    def client(self):
        sleeps: list = []
        gh = sync.GitHub("t", {}, sleep=sleeps.append)
        gh._clock = lambda: 100.0
        return gh, sleeps

    def test_transient_failures_are_retried_with_backoff(self) -> None:
        gh, sleeps = self.client()
        replies = [ResponseStub(fail=http.client.IncompleteRead(b"par")), http_error(502), ConnectionResetError("reset"),
                   ResponseStub(b'{"ok": 1}')]

        def urlopen(req, timeout=0):
            r = replies.pop(0)
            if isinstance(r, Exception):
                raise r
            return r
        with mock.patch.object(urllib.request, "urlopen", urlopen):
            self.assertEqual(gh.get("/repos/sensein/proj", conditional=False), {"ok": 1})
        self.assertEqual(sleeps, list(sync.RETRY_DELAYS))
        self.assertEqual(gh.retries, 3)

    def test_a_persistent_failure_is_a_clean_network_error(self) -> None:
        gh, sleeps = self.client()
        with mock.patch.object(urllib.request, "urlopen", side_effect=http_error(502)):
            with self.assertRaises(sync.GitHubUnavailable) as caught:
                gh.graphql("query { viewer { login } }")
        self.assertIsInstance(caught.exception, urllib.error.URLError)  # every `except URLError/OSError` stops on it
        self.assertEqual(len(sleeps), len(sync.RETRY_DELAYS))
        with mock.patch.object(urllib.request, "urlopen", return_value=ResponseStub(fail=http.client.IncompleteRead(b""))):
            with self.assertRaises(OSError):
                gh.get("/x", conditional=False)

    def test_what_is_not_transient_is_not_retried(self) -> None:
        gh, sleeps = self.client()
        with mock.patch.object(urllib.request, "urlopen", side_effect=http_error(404)) as op:
            self.assertIsNone(gh.get("/x"))
        self.assertEqual((op.call_count, sleeps), (1, []))
        with mock.patch.object(urllib.request, "urlopen", side_effect=http_error(403)) as op:
            with self.assertRaises(urllib.error.HTTPError):
                gh.get("/x")
        self.assertEqual(op.call_count, 1)
        with mock.patch.object(urllib.request, "urlopen", side_effect=http_error(429, "1")) as op:
            with self.assertRaises(sync.GitHubUnavailable):
                gh.get("/x")
        self.assertEqual(op.call_count, len(sync.RETRY_DELAYS) + 1)

    def test_only_idempotent_mutations_are_resent_and_writes_are_spaced(self) -> None:
        gh, sleeps = self.client()
        with mock.patch.object(urllib.request, "urlopen", side_effect=http_error(502)) as op:
            with self.assertRaises(urllib.error.URLError):
                gh.graphql("mutation($s: ID!) { addComment(input: {subjectId: $s, body: \"x\"}) { clientMutationId } }")
        self.assertEqual(op.call_count, 1)  # a comment is never sent twice
        sleeps.clear()
        with mock.patch.object(urllib.request, "urlopen", return_value=ResponseStub(b'{"data": {}}')):
            gh.graphql(sync.M_SET, {})
            gh.graphql(sync.M_CLEAR, {})
        self.assertEqual(sleeps, [sync.WRITE_GAP_SECONDS, sync.WRITE_GAP_SECONDS])  # never two writes within a second
        with mock.patch.object(urllib.request, "urlopen", side_effect=[http_error(503), ResponseStub(b'{"data": {}}')]) as op:
            gh.graphql(sync.M_SET, {})
        self.assertEqual(op.call_count, 2)  # setting a field value twice is harmless: retried


class CleanStopTests(unittest.TestCase):
    def test_a_dropped_reply_stops_the_run_with_a_note_and_keeps_progress(self) -> None:
        items = [pp.issue(n, updated=f"2026-11-12T0{n}:00:00Z") for n in (1, 2, 3)]

        class Flaky(SpacesGH):
            def graphql(self, query, variables=None):
                if "node(id: $id)" in query and (variables or {}).get("id") == "I_2":
                    raise http.client.IncompleteRead(b"")
                return super().graphql(query, variables)
        gh = Flaky(issues={"sensein/proj": items})
        report, state = run(gh)  # no traceback
        self.assertTrue(any(n.startswith("stopped early") for n in report["notes"]))
        self.assertEqual(state["resume_repo"], "proj")
        self.assertEqual(state["cursors"]["proj"], "2026-11-12T01:00:00Z")  # item 1 was handled; 2 is read again
        self.assertEqual(report["added"], ["sensein/proj#1"])
        out, err = io.StringIO(), io.StringIO()
        gh = Flaky(issues={"sensein/proj": items})
        self.assertEqual(colab.cmd_sync(pp.pcfg(), client=(sync, gh), login="stopper", out=out, err=err, now_t=NOW), 0)
        self.assertIn("stopped early", out.getvalue())
        self.assertNotIn("Traceback", err.getvalue())


if __name__ == "__main__":
    unittest.main()
