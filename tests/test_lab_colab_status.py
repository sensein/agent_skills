"""Status from GitHub state (Done/Dropped on empty Status only, never over a person's; reopened items lose what sync
set), the approved backfill, and the needs-triage split. No network."""
from __future__ import annotations

import unittest
from datetime import datetime, timezone

import test_lab_colab_people as people  # noqa: E402

colab = people.colab
import colab_status as cst  # noqa: E402

NOW = datetime(2026, 12, 1, tzinfo=timezone.utc)


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


def it(n, open_=False, outcome="Done", status="", closed="2026-11-20T00:00:00Z", since="2026-11-01T00:00:00Z", public=True):
    return {"item": f"P{n}", "ref": f"o/r#{n}", "public": public, "open": open_, "outcome": None if open_ else outcome,
            "closed_at": "" if open_ else closed, "on_board_since": since, "status": status}


class StatusTests(unittest.TestCase):
    def test_backfill_sets_only_empty_status_and_maps_reasons(self) -> None:
        items = [it(1), it(2, outcome="Dropped"), it(3, status="Review"), it(4, outcome=None), it(5, open_=True)]
        ch = cst.decide(items, {}, backfill=True)
        self.assertEqual([(c["ref"], c["to"]) for c in ch], [("o/r#1", "Done"), ("o/r#2", "Dropped")])
        self.assertEqual(cst.summary(ch), {"counts": {"Done": 1, "Dropped": 1}, "refs": {"Done": ["o/r#1"], "Dropped": ["o/r#2"]}})

    def test_ordinary_sync_only_acts_after_its_watermark(self) -> None:
        items = [it(1, closed="2026-11-20T00:00:00Z"), it(2, closed="2026-11-30T00:00:00Z")]
        self.assertEqual(cst.decide(items, {}), [])                                   # no watermark yet: nothing
        ch = cst.decide(items, {"status_watermark": "2026-11-25T00:00:00Z"})
        self.assertEqual([c["ref"] for c in ch], ["o/r#2"])

    def test_reopened_items_lose_only_what_sync_set(self) -> None:
        state = {"status_set": {"P1": "Done"}}
        items = [it(1, open_=True, status="Done"), it(2, open_=True, status="Done")]  # P2's Done was set by a person
        ch = cst.decide(items, state)
        self.assertEqual([(c["ref"], c["to"]) for c in ch], [("o/r#1", None)])

    def test_apply_records_writes_and_is_idempotent(self) -> None:
        class GH:
            calls = []

            def graphql(self, q, v=None):
                self.calls.append(v)
                return {"node": {"status": None}} if "node(id" in q else {}
        state = {}
        res = cst.apply(GH(), "PRJ", "F", {"Done": "o1", "Dropped": "o2"}, cst.decide([it(1)], state, backfill=True), state)
        self.assertEqual((res["changed"], state["status_set"]), (["o/r#1"], {"P1": "Done"}))
        self.assertEqual(cst.decide([it(1, status="Done")], state, backfill=True), [])  # done once
        res = cst.apply(GH(), "PRJ", "F", {}, cst.decide([it(1)], {}, backfill=True), {})
        self.assertIn("no 'Done' option", res["failed"][0]["error"])

    def test_a_status_set_since_the_read_is_never_overwritten_and_stale_records_are_dropped(self) -> None:
        class GH:
            def __init__(self, live):
                self.live, self.writes = live, []

            def graphql(self, q, v=None):
                if "node(id" in q:
                    return {"node": {"status": {"name": self.live}}}
                self.writes.append(v)
                return {}
        state = {}
        gh = GH("Review")                                            # a person set Review after the board was read
        res = cst.apply(gh, "PRJ", "F", {"Done": "o1"}, cst.decide([it(1)], state, backfill=True), state)
        self.assertEqual((res["skipped"], gh.writes, state.get("status_set")), (["o/r#1"], [], {}))
        state = {"status_set": {"P1": "Done"}}
        cst.prune([it(1, status="Review")], state)                   # a person changed what sync had set
        self.assertEqual(state["status_set"], {})

    def test_a_spent_budget_stops_cleanly_with_what_was_done(self) -> None:
        import colab_sync as sync

        class GH:
            def graphql(self, q, v=None):
                return {"node": {"status": None}} if "node(id" in q else {}
        state = {}
        changes = cst.decide([it(1), it(2), it(3)], state, backfill=True)
        res = cst.apply(GH(), "PRJ", "F", {"Done": "o1"}, changes, state, sync.Budget(5))
        self.assertEqual(len(res["changed"]), 2)
        self.assertIn("run it again", res["note"])
        self.assertEqual(len(state["status_set"]), 2)                # recorded, so a reopen can still clear them

    def test_needs_triage_split_by_days_on_the_board(self) -> None:
        items = [it(1, open_=True, since="2026-11-25T00:00:00Z"), it(2, open_=True, since="2026-09-01T00:00:00Z"),
                 it(3, open_=True, status="Proposed")]
        t = cst.triage(items, NOW, 30)
        self.assertEqual(([r["ref"] for r in t["fresh"]], [r["ref"] for r in t["stale"]]), (["o/r#1"], ["o/r#2"]))
        text = "\n".join(cst.triage_lines(t))
        self.assertIn("Needs triage, 30+ days on the board: 1 (oldest: o/r#2 (91d))", text)
        self.assertEqual(cst.stale_days({"sync": {"triage_stale_days": 45}}), 45)

    def test_one_triage_view_replaces_the_split(self) -> None:
        names = {v["name"]: v["filter"] for v in colab.desired_views(people.pcfg())}
        self.assertEqual(names["Triage"], "is:issue is:open no:status")
        self.assertNotIn("Needs triage", names)
        old = [{"name": "Needs triage", "id": "A", "filter": "is:open no:status created:>=@today-30d"},
               {"name": "Needs triage, 30+ days", "id": "B", "filter": "is:open no:status created:<@today-30d"},
               {"name": "Needs triage, 30+ days", "id": "C", "filter": "is:open no:status created:<@today-30d is:issue"}]
        self.assertEqual([v["id"] for v in colab.legacy_views(people.pcfg(), old)], ["A", "B"])  # C was edited
