"""The board age window (lab-colab): the board holds items active in the last [sync] board_days (90); Overview
shows the last [sync] recent_days (30) (with [sync] space_views, so do the Space views, and "Older" the rest), keyed on the Last activity field that sync sets
from the issue/PR's own updated_at (the Project's `updated:` filter follows the board item, which every field write
bumps). `sync --prune` archives items past the window and fills in Last activity. No network: in-memory fakes only.
"""
from __future__ import annotations

import io
import json
import sys
import unittest
from datetime import datetime, timezone

import test_lab_colab_people as pp  # noqa: E402  (loads colab once, with the hermetic setup)
import test_lab_colab_stacks as stk  # noqa: E402

colab = pp.colab
sys.path.insert(0, str(pp.ops.SKILL / "scripts"))
import colab_sync as sync  # noqa: E402

NOW = datetime(2026, 11, 13, 12, 0, tzinfo=timezone.utc)  # window edge: 2026-08-15 (90 days), working set from 2026-10-14


def setUpModule() -> None:
    pp.setUpModule()


def tearDownModule() -> None:
    pp.tearDownModule()


class WindowGH(pp.FakeSyncGH):
    """FakeSyncGH plus the Last activity field, archive/unarchive/date mutations, the item reads it was asked for, and
    (with `ignore_since`) a listing that returns every issue whatever `since` says."""

    def __init__(self, last_activity=True, ignore_since=False, **kw):
        super().__init__(**kw)
        self.last_activity, self.ignore_since, self.read_ids, self.field_lookups = last_activity, ignore_since, [], 0

    def get(self, path, cache=False, conditional=True):
        if self.ignore_since and "/issues?state=all&sort=updated" in path:
            self.gets.append(path)
            full = path.split("/repos/")[1].split("/issues")[0]
            return list(self.issues.get(full, [])) if "page=1" in path else []
        return super().get(path, cache, conditional)

    def graphql(self, query, variables=None):
        variables = variables or {}
        if "lastActivity: field(name" in query:
            self.field_lookups += 1
            return {"organization": {"projectV2": {"id": "PVT", "lastActivity": {"id": "F_LA"} if self.last_activity else None}}}
        for name in ("unarchiveProjectV2Item", "archiveProjectV2Item"):
            if name in query:
                self.writes.append((name.replace("ProjectV2Item", ""), variables))
                return {name: {"item": {"id": variables["item"]}}}
        if "value: {date: $date}" in query:
            self.writes.append(("date", variables))
            return {}
        if "node(id: $id)" in query:
            self.read_ids.append(variables["id"])
        return super().graphql(query, variables)


def on_board(item_id, archived=False, last=None, **kw):
    n = pp.node(on_board=item_id, **kw)
    n["projectItems"]["nodes"][0].update(isArchived=archived, lastActivity={"date": last} if last else None)
    return n


class SyncWindowTests(unittest.TestCase):
    def run_sync(self, gh, **kw):
        return sync.sync_once(gh, kw.pop("cfg", pp.pcfg()), "Me", kw.pop("state", {}), now_t=NOW, sleep=lambda s: None, **kw)

    def test_too_old_items_are_never_added_even_with_since(self) -> None:
        issues = {"sensein/proj": [pp.issue(1, updated="2026-07-01T00:00:00Z"), pp.issue(2, updated="2026-11-12T01:00:00Z")]}
        gh = WindowGH(issues=issues)
        report = self.run_sync(gh, since=sync.parse_since("365d", NOW))
        self.assertEqual(report["added"], ["sensein/proj#2"])
        self.assertTrue(any("since=2026-08-15T12:00:00Z" in g for g in gh.gets if "/issues?" in g))  # listing clamped
        self.assertTrue(any("board window" in n for n in report["notes"]))
        # the per-item guard, for a listing that returns older items anyway: skipped before any item read, counted
        gh = WindowGH(issues=issues, ignore_since=True)
        state: dict = {}
        report = self.run_sync(gh, since=sync.parse_since("365d", NOW), state=state)
        self.assertEqual((report["added"], report["too_old"]), (["sensein/proj#2"], 1))
        self.assertNotIn("I_1", gh.read_ids)
        self.assertNotIn("I_1", [v.get("content") for _, v in gh.writes])
        gh = WindowGH(issues={"sensein/proj": [pp.issue(1, updated="2026-07-01T00:00:00Z")]}, ignore_since=True)
        state = {}
        report = self.run_sync(gh, state=state)
        self.assertEqual((report["too_old"], gh.writes), (1, []))
        self.assertEqual(state["cursors"]["proj"], "2026-07-01T00:00:00Z")  # the cursor still moves past it
        self.assertNotIn("nobody may print", json.dumps(report))

    def test_last_activity_is_set_from_updated_at_only_when_it_differs(self) -> None:
        gh = WindowGH(issues={"sensein/proj": [pp.issue(1, updated="2026-11-12T01:00:00Z"),
                                               pp.issue(3, by="kab", updated="2026-11-10T05:00:00Z", comments=1)]},
                      nodes={"I_3": on_board("PVTI_3", last="2026-11-10", comments=["me"], spaces=["proj"],
                                             contributions="kab: report")})
        report = self.run_sync(gh)
        dates = [(v["item"], v["date"], v["field"]) for k, v in gh.writes if k == "date"]
        self.assertEqual(dates, [("PVTI_I_1", "2026-11-12", "F_LA")])  # #3 already shows its date
        self.assertEqual(report["last_activity_set"], ["sensein/proj#1"])

    def test_a_missing_last_activity_field_is_skipped_with_a_note(self) -> None:
        gh = WindowGH(last_activity=False, issues={"sensein/proj": [pp.issue(1)]})
        report = self.run_sync(gh)
        self.assertEqual(report["added"], ["sensein/proj#1"])
        self.assertFalse([k for k, _ in gh.writes if k == "date"])
        self.assertTrue(any("Last activity" in n for n in report["notes"]))

    def test_an_archived_item_active_again_is_unarchived(self) -> None:
        gh = WindowGH(issues={"sensein/proj": [pp.issue(3, by="kab", comments=1)]},
                      nodes={"I_3": on_board("PVTI_3", archived=True, last="2026-05-01", comments=["me"], spaces=["proj"])})
        report = self.run_sync(gh)
        self.assertEqual(report["unarchived"], ["sensein/proj#3"])
        self.assertEqual(report["added"], [])
        self.assertEqual([v["item"] for k, v in gh.writes if k == "unarchive"], ["PVTI_3"])
        self.assertIn(("date", "PVTI_3"), [(k, v["item"]) for k, v in gh.writes if k == "date"])
        # dry run: reported, nothing written
        gh = WindowGH(issues=gh.issues, nodes=gh.nodes)
        report = self.run_sync(gh, dry_run=True)
        self.assertEqual((report["unarchived"], gh.writes), (["sensein/proj#3"], []))


def board_node(item_id, kind="Issue", n=1, repo="sensein/proj", updated="2026-11-01T00:00:00Z", status=None, last=None,
               private=True, state="OPEN", labels=(), archived=False):
    c = {"__typename": kind, "updatedAt": updated}
    if kind != "DraftIssue":
        c.update(number=n, state=state, repository={"nameWithOwner": repo, "isPrivate": private},
                 labels={"nodes": [{"name": x} for x in labels]})
    return {"id": item_id, "isArchived": archived, "content": c, "status": {"name": status} if status else None,
            "lastActivity": {"date": last} if last else None}


class AgeGH(WindowGH):
    """WindowGH plus a paged board for the age pass."""

    def __init__(self, board=(), page=100, **kw):
        super().__init__(**kw)
        self.board, self.page, self.board_reads = list(board), page, 0

    def graphql(self, query, variables=None):
        if "items(first: 100" in query and "lastActivity: fieldValueByName" in query:
            self.board_reads += 1
            start = int(variables.get("after") or 0)
            chunk = self.board[start:start + self.page]
            more = start + self.page < len(self.board)
            return {"organization": {"projectV2": {"items": {"pageInfo": {"hasNextPage": more, "endCursor": str(start + self.page)},
                                                             "nodes": chunk}}}}
        return super().graphql(query, variables)


def age_cfg():
    cfg = pp.pcfg()
    cfg["tiers"] = {"restricted": ["secret"], "lab": []}
    return cfg


AGE_BOARD = [
    board_node("PVTI_old", n=1, updated="2026-06-01T00:00:00Z", status="In progress", state="CLOSED"),
    board_node("PVTI_pr", kind="PullRequest", n=2, updated="2026-11-01T09:00:00Z"),
    board_node("PVTI_ok", n=3, updated="2026-11-02T00:00:00Z", last="2026-11-02"),
    board_node("PVTI_d", kind="DraftIssue", updated="2026-05-01T00:00:00Z"),
    board_node("PVTI_sec", n=4, repo="sensein/secret", updated="2026-01-01T00:00:00Z", status="Ready", state="CLOSED"),
    board_node("PVTI_drift", n=5, updated="2026-10-20T00:00:00Z", last="2026-09-01"),
    {"id": "PVTI_red", "content": {}},  # redacted: a repo this login cannot read
]


class PruneAgedTests(unittest.TestCase):
    def test_dry_run_lists_archives_and_dates_with_refs_status_and_counts_only(self) -> None:
        gh = AgeGH(board=AGE_BOARD, page=3)
        res = sync.prune_aged(gh, age_cfg(), "me", yes=False, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(gh.writes, [])
        self.assertEqual(gh.board_reads, 3)  # paged to the end
        self.assertEqual(res["board_items"], 7)
        self.assertEqual(res["archive"], [{"item": "sensein/proj#1", "status": "In progress"}, {"item": "draft:PVTI_d"}])
        self.assertEqual(res["archive_restricted"], 1)  # a declared restricted repo: counted, never named
        self.assertNotIn("secret", json.dumps(res))
        self.assertEqual(res["set_date"], ["sensein/proj#2", "sensein/proj#5"])
        self.assertEqual((res["unknown"], res["counts"]), (1, {"archive": 3, "set_date": 2, "status_set_on_archived": 2,
                                                          "open_with_status_archived": 0}))

    def test_yes_archives_first_then_sets_dates_paced_and_within_budget(self) -> None:
        sleeps: list = []
        gh = AgeGH(board=AGE_BOARD)
        res = sync.prune_aged(gh, age_cfg(), "me", yes=True, budget_calls=sync.LOOKUP_CALLS + 1 + 2, now_t=NOW,
                              sleep=sleeps.append)
        self.assertEqual([(k, v["item"]) for k, v in gh.writes], [("archive", "PVTI_old"), ("archive", "PVTI_d")])
        self.assertEqual(len(sleeps), 2)  # a pause after each write
        self.assertTrue(any("run again for the rest" in n for n in res["notes"]))
        # the next run (the board read leaves out archived items) finishes the rest
        gh2 = AgeGH(board=[b for b in AGE_BOARD if b["id"] not in ("PVTI_old", "PVTI_d")])
        res = sync.prune_aged(gh2, age_cfg(), "me", yes=True, now_t=NOW, sleep=sleeps.append)
        self.assertEqual([(k, v["item"]) for k, v in gh2.writes],
                         [("archive", "PVTI_sec"), ("date", "PVTI_pr"), ("date", "PVTI_drift")])
        self.assertEqual([v["date"] for k, v in gh2.writes if k == "date"], ["2026-11-01", "2026-10-20"])
        self.assertEqual((res["archived"], res["dates_set"], res["restricted_done"]),
                         ([], ["sensein/proj#2", "sensein/proj#5"], 1))
        self.assertFalse(any(k == "delete" for k, _ in gh2.writes))  # archived, never deleted
        # idempotent: a board already right gets no writes
        gh3 = AgeGH(board=[board_node("PVTI_ok", n=3, updated="2026-11-02T00:00:00Z", last="2026-11-02")])
        res = sync.prune_aged(gh3, age_cfg(), "me", yes=True, now_t=NOW, sleep=sleeps.append)
        self.assertEqual((gh3.writes, res["counts"]["archive"], res["counts"]["set_date"]), ([], 0, 0))

    def test_no_last_activity_field_still_archives(self) -> None:
        gh = AgeGH(board=AGE_BOARD, last_activity=False)
        res = sync.prune_aged(gh, age_cfg(), "me", yes=False, now_t=NOW, sleep=lambda s: None)
        self.assertEqual((res["counts"]["archive"], res["set_date"]), (3, []))
        self.assertTrue(any("Last activity" in n for n in res["notes"]))

    def test_cmd_sync_prune_runs_both_passes(self) -> None:
        gh = AgeGH(board=AGE_BOARD)
        out, err = io.StringIO(), io.StringIO()
        rc = colab.cmd_sync(age_cfg(), prune=True, client=(sync, gh), login="me", out=out, err=err, now_t=NOW)
        self.assertEqual(rc, 0)
        res = json.loads(out.getvalue())
        self.assertIn("remove", res)  # the PR-stack pass, as before
        self.assertEqual(res["age"]["counts"]["archive"], 3)
        self.assertIn("would be archived", err.getvalue())
        self.assertEqual(gh.writes, [])


class ReviewFixTests(unittest.TestCase):
    """Fixes from the PR #126 review."""

    def test_prune_skips_archived_counts_goal_dates_and_label_restricted(self) -> None:
        board = [board_node("PVTI_arch", n=7, updated="2026-01-01T00:00:00Z", archived=True),
                 board_node("PVTI_goal", n=47, repo="sensein/lab-colab", updated="2026-07-01T00:00:00Z", last="2026-11-12"),
                 board_node("PVTI_lab", n=8, updated="2026-05-01T00:00:00Z", labels=["tier:restricted"]),
                 board_node("PVTI_busy", n=9, updated="2026-05-01T00:00:00Z", status="Ready")]
        gh = AgeGH(board=board)
        res = sync.prune_aged(gh, age_cfg(), "me", yes=False, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(res["already_archived"], 1)  # skipped whether or not GitHub leaves archived items out
        self.assertNotIn("sensein/lab-colab#47", json.dumps(res))  # a Goal dated by its active pieces stays
        self.assertEqual(res["archive_restricted"], 1)  # a tier:restricted label: counts only
        self.assertNotIn("sensein/proj#8", json.dumps(res))
        self.assertEqual(res["archive"], [{"item": "sensein/proj#9", "status": "Ready"}])
        self.assertEqual(res["counts"]["open_with_status_archived"], 1)
        out, err = io.StringIO(), io.StringIO()
        colab.cmd_sync(age_cfg(), prune=True, client=(sync, AgeGH(board=board)), login="me", out=out, err=err, now_t=NOW)
        self.assertIn("1 of them are open with a Status a person set", err.getvalue())

    def test_a_space_label_tier_is_restricted_too(self) -> None:
        cfg = age_cfg()
        cfg["spaces"]["hush"] = {"stewards": ["a"], "repos": [], "tier": "restricted"}
        gh = AgeGH(board=[board_node("PVTI_h", n=3, updated="2026-05-01T00:00:00Z", labels=["space:hush"])])
        res = sync.prune_aged(gh, cfg, "me", yes=False, now_t=NOW, sleep=lambda s: None)
        self.assertEqual((res["archive"], res["archive_restricted"]), ([], 1))

    def test_the_per_item_guard_needs_seven_calls(self) -> None:
        cfg = pp.pcfg()
        cfg["spaces"] = {"infra": {"stewards": ["me"], "repos": ["tools"]}}
        base = sync.LOOKUP_CALLS + 2  # the field lookup, then the repo's visibility and its listing
        for left, handled in ((6, False), (7, True)):  # read, board reads, add, Spaces, Last activity, Contributions
            gh = WindowGH(issues={"sensein/tools": [pp.issue(1)]})
            report = sync.sync_once(gh, cfg, "Me", {}, now_t=NOW, sleep=lambda s: None, budget_calls=base + left)
            self.assertEqual(("I_1" in gh.read_ids, "tools" in report["carried"]), (handled, not handled))

    def test_cached_ids_without_last_activity_are_read_again(self) -> None:
        stale = {"number": 5, "at": NOW.isoformat(), "ids": {"project": "PVT", "field": "F_SP", "options": {"proj": "o_proj"},
                                                            "contributions": "F_C", "last_activity": None}}
        gh = WindowGH(issues={"sensein/proj": [pp.issue(1)]})
        state = {"project_ids": stale}
        report = sync.sync_once(gh, pp.pcfg(), "Me", state, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(state["project_ids"]["ids"]["last_activity"], "F_LA")
        self.assertEqual(report["last_activity_set"], ["sensein/proj#1"])
        gh = WindowGH(issues={"sensein/proj": [pp.issue(2)]})  # cached with the field: not read again
        sync.sync_once(gh, pp.pcfg(), "Me", state, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(gh.field_lookups, 0)

    def goal_gh(self, goal_node, items=None):
        class GoalGH(stk.BoardGH):
            def graphql(gself, query, variables=None):
                if "lastActivity: field(name" in query:
                    return {"organization": {"projectV2": {"id": "PVT", "lastActivity": {"id": "F_LA"}}}}
                for name in ("unarchiveProjectV2Item", "archiveProjectV2Item"):
                    if name in query:
                        gself.writes.append((name.replace("ProjectV2Item", ""), variables))
                        return {}
                if "value: {date: $date}" in query:
                    gself.writes.append(("date", variables))
                    return {}
                return super().graphql(query, variables)
        items = items or [pp.issue(5, pr=True, updated="2026-11-12T05:00:00Z"),
                          pp.issue(6, pr=True, by="kab", updated="2026-11-10T05:00:00Z")]
        nodes = {"I_5": {**pp.node(), "reviews": {"nodes": []}}, "I_6": {**pp.node(), "reviews": {"nodes": []}},
                 "I_goal": goal_node}
        return GoalGH(pulls=[stk.rest_pr(5, "stack/x", "p1"), stk.rest_pr(6, "p1", "p2")],
                      issues={"sensein/proj": items}, nodes=nodes)

    def test_an_archived_goal_is_unarchived_and_dated_from_its_newest_piece(self) -> None:
        goal = on_board("PVTI_goal", archived=True, last="2026-06-01", contributions="b: review")
        goal["updatedAt"] = "2026-07-01T00:00:00Z"
        gh = self.goal_gh(goal)
        report = sync.sync_once(gh, stk.BoardTests.cfg(None), "Me", {}, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(report["unarchived"], ["sensein/lab-colab#47"])
        self.assertEqual([(v["item"], v["date"]) for k, v in gh.writes if k == "date"], [("PVTI_goal", "2026-11-12")])
        # never moved back: a Goal already dated later than its pieces keeps its date
        goal = on_board("PVTI_goal", last="2026-11-13")
        goal["updatedAt"] = "2026-07-01T00:00:00Z"
        gh = self.goal_gh(goal)
        sync.sync_once(gh, stk.BoardTests.cfg(None), "Me", {}, now_t=NOW, sleep=lambda s: None)
        self.assertFalse([k for k, _ in gh.writes if k in ("date", "unarchive")])

    def test_a_goal_added_by_sync_gets_last_activity_at_once(self) -> None:
        goal = pp.node()
        goal["updatedAt"] = "2026-11-12T09:00:00Z"  # the Goal itself is newer than its pieces
        gh = self.goal_gh(goal)
        cfg = stk.BoardTests.cfg(None)
        cfg["spaces"]["infra"]["repos"].append("lab-colab")  # spaces decide: the Goal's repo must be in one
        report = sync.sync_once(gh, cfg, "Me", {}, now_t=NOW, sleep=lambda s: None)
        self.assertEqual(report["added"], ["sensein/lab-colab#47"])  # the caller authored piece #5: fix
        self.assertEqual([(v["item"], v["date"]) for k, v in gh.writes if k == "date"], [("PVTI_I_goal", "2026-11-12")])

    def test_the_relay_dates_an_item_it_adds_on_open(self) -> None:
        bus = pp.ops.bus

        class GH:
            def __init__(self):
                self.mutations = []

            def graphql(self, query, variables=None):
                if query.lstrip().startswith("mutation"):
                    self.mutations.append((query.split("{", 2)[1].split("(")[0].strip(), variables))
                    return {"addProjectV2ItemById": {"item": {"id": "ITEM-1"}}} if "addProjectV2ItemById" in query else {}
                if "lastActivity: field(name" in query:
                    return {"organization": {"projectV2": {"id": "PVT", "lastActivity": {"id": "F_LA"}}}}
                return {"organization": {"projectV2": {"id": "PVT", "field": {"id": "FLD", "options": [{"id": "o", "name": "proj"}]}}}}

        c = pp.ops.cfg()
        c["org"]["project_number"] = 7
        c["bus"].update(project_sync=True, write_interval_seconds=0)
        gh = GH()
        import tempfile  # noqa: PLC0415
        from pathlib import Path  # noqa: PLC0415
        with tempfile.TemporaryDirectory() as tmp:
            project = bus.ProjectSync(gh, c, {}, Path(tmp), {"errors": 0}, {"proj": ["proj"]})
            project.interval = 0
            project.add({"id": "proj:issue:1:opened", "repo": "proj", "node_id": "I_1", "kind": "issue", "spaces": ["proj"],
                         "transition": "opened", "at": "2026-11-12T08:00:00Z"})
        dates = [v for n, v in gh.mutations if n == "updateProjectV2ItemFieldValue" and "date" in v]
        self.assertEqual([(v["item"], v["date"], v["field"]) for v in dates], [("ITEM-1", "2026-11-12", "F_LA")])


class StatusSkipsArchivedTests(unittest.TestCase):
    def test_status_and_triage_skip_archived_items(self) -> None:
        import colab_status as cst  # noqa: PLC0415

        def node(i, archived):
            return {"id": f"PVTI_{i}", "createdAt": "2026-01-01T00:00:00Z", "isArchived": archived, "status": None,
                    "content": {"__typename": "Issue", "number": i, "state": "OPEN", "createdAt": "2026-01-01T00:00:00Z",
                                "repository": {"nameWithOwner": "sensein/proj", "isPrivate": True}}}

        class GH:
            def graphql(self, query, variables=None):
                return {"organization": {"projectV2": {"id": "PVT", "items": {
                    "pageInfo": {"hasNextPage": False}, "nodes": [node(1, False), node(2, True)]}}}}
        _, items = cst.read_board(GH(), "sensein", 5)
        self.assertEqual([it["ref"] for it in items], ["sensein/proj#1"])


class ViewTests(unittest.TestCase):
    def test_overview_shows_the_working_set_and_space_views_are_opt_in(self) -> None:
        views = {v["name"]: v for v in colab.desired_views(pp.pcfg())}
        self.assertEqual(views["Overview"]["filter"], "is:issue is:open last-activity:>=@today-30d")
        self.assertFalse(any(n.startswith("Space: ") or n == "Older" for n in views))
        cfg = pp.pcfg()
        cfg["sync"].update(recent_days=14, board_days=60)
        self.assertEqual({v["name"]: v["filter"] for v in colab.desired_views(cfg)}["Overview"],
                         "is:issue is:open last-activity:>=@today-14d")

    def test_space_views_show_the_working_set_and_older_is_one_bucket(self) -> None:
        on = pp.pcfg()
        on["sync"]["space_views"] = True
        views = {v["name"]: v for v in colab.desired_views(on)}
        self.assertEqual(views["Space: proj"]["filter"], "spaces:proj last-activity:>=@today-30d")
        self.assertEqual(views["Older"], {"name": "Older", "layout": "TABLE_LAYOUT", "filter": "last-activity:<@today-30d"})
        self.assertEqual(views["Agent queue"]["filter"], "status:Ready agent-ready:yes")  # the queues are unchanged
        cfg = pp.pcfg()
        cfg["sync"].update(recent_days=14, board_days=60, space_views=True)
        views = {v["name"]: v["filter"] for v in colab.desired_views(cfg)}
        self.assertEqual(views["Space: infra"], "spaces:infra last-activity:>=@today-14d")
        self.assertEqual(views["Older"], "last-activity:<@today-14d")  # a fixed name: the window lives in the filter

    def test_stale_space_views_accept_both_plan_filters_and_nothing_else(self) -> None:
        views = [{"name": "Space: gone", "filter": "spaces:gone"},
                 {"name": "Space: old", "filter": "spaces:old  last-activity:>=@today-30d"},
                 {"name": "Space: two words", "filter": 'spaces:"two words" last-activity:>=@today-7d'},
                 {"name": "Space: mine", "filter": "spaces:mine is:open"},
                 {"name": "Space: odd", "filter": "spaces:odd last-activity:<@today-30d"},
                 {"name": "Space: other", "filter": "spaces:else last-activity:>=@today-30d"},
                 {"name": "Space: proj", "filter": "spaces:proj last-activity:>=@today-30d"}]
        stale = [v["space"] for v in colab.stale_space_views(views, ["proj"])]
        self.assertEqual(stale, ["gone", "old", "two words"])


if __name__ == "__main__":
    unittest.main()
