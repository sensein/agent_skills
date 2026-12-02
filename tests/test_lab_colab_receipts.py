"""Seen receipts and space freshness (sensein/lab-colab#55): who saw what (person or agent), refs only, written to
the board idempotently; freshness per space; proposals instead of [spaces] edits."""
from __future__ import annotations

import json
import unittest
from datetime import datetime, timezone

import test_lab_colab_people as people  # noqa: E402

colab, sync = people.colab, people.sync
import colab_receipts as rc  # noqa: E402

NOW = datetime(2026, 12, 2, tzinfo=timezone.utc)


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


def cfg():
    c = people.pcfg()
    c["org"]["project_number"] = 67
    c["spaces"] = {"proj": {"stewards": ["a", "b"], "repos": ["proj"]}, "ext": {"stewards": ["a"], "repos": ["other-org/x"]},
                   "lab-infra": {"stewards": ["me"], "repos": ["lab-colab"]}}
    return c


class GH:
    def __init__(self, board):
        self.board, self.writes = board, []

    def graphql(self, q, v=None):
        if "lastSeen: field(" in q:
            return {"organization": {"projectV2": {"id": "PRJ", "lastSeen": {"id": "F1"}, "seenBy": {"id": "F2"}}}}
        if "items(first" in q:
            return {"organization": {"projectV2": {"id": "PRJ", "items": {"pageInfo": {"hasNextPage": False}, "nodes": self.board}}}}
        if "updateProjectV2ItemFieldValue" in q:
            self.writes.append(v)
            for n in self.board:
                if n["id"] == v["item"]:
                    if "date" in v:
                        n["lastSeen"] = {"date": v["date"]}
                    else:
                        n["seenBy"] = {"text": v["text"]}
            return {}
        if "createIssue" in q:
            self.writes.append(v)
            return {"createIssue": {"issue": {"number": 9, "url": "u9"}}}
        if "repository(owner" in q:
            return {"repository": {"id": "R"}}
        return {}

    def get(self, path, cache=False, conditional=True):
        return []


def node(n, repo="sensein/proj", updated="2026-11-30T00:00:00Z", last="", by="", private=True):
    return {"id": f"I{n}", "lastSeen": {"date": last} if last else None, "seenBy": {"text": by} if by else None,
            "content": {"__typename": "Issue", "number": n, "updatedAt": updated,
                        "repository": {"nameWithOwner": repo, "isPrivate": private}}}


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        p = sync.state_path("receipts", "sensein", "me")
        if p.exists():
            p.unlink()

    def test_agent_and_person_receipts_hold_refs_only(self) -> None:
        self.assertEqual(rc.who("me", {}), "me")
        self.assertEqual(rc.who("me", {"CLAUDECODE": "1"}), "agent:claude-code")
        self.assertEqual(rc.who("me", {"COLAB_AGENT_NAME": "night-runner"}), "agent:night-runner")
        rc.record(sync, cfg(), "me", ["https://github.com/sensein/proj/issues/7", "proj#8", "not a ref"], NOW, {"CLAUDECODE": "1"})
        state = sync.load_state(sync.state_path("receipts", "sensein", "me"))
        self.assertEqual(sorted(state["seen"]), ["sensein/proj#7", "sensein/proj#8"])
        self.assertEqual(state["seen"]["sensein/proj#7"], {"at": "2026-12-02T00:00:00Z", "by": "agent:claude-code", "for": "me"})
        self.assertNotIn("title", json.dumps(state))

    def test_writes_are_logins_only_and_idempotent(self) -> None:
        board = [node(7, by="kab")]
        gh = GH(board)
        rc.record(sync, cfg(), "me", ["sensein/proj#7", "sensein/proj#99"], NOW, {"CLAUDECODE": "1"})
        res = rc.write_to_board(sync, gh, cfg(), "me")
        self.assertEqual(res["written"], 1)                                  # #99 isn't on the board: stays local
        self.assertEqual(board[0]["seenBy"], {"text": "kab me"})            # the login, never "agent:..."
        self.assertEqual(board[0]["lastSeen"], {"date": "2026-12-02"})
        n = len(gh.writes)
        self.assertEqual(rc.write_to_board(sync, gh, cfg(), "me")["written"], 0)
        self.assertEqual(len(gh.writes), n)

    def test_freshness_not_covered_unseen_stale_and_lopsided(self) -> None:
        items = rc.read_board(GH([node(1, last="2026-11-30", by="a"), node(2, updated="2026-12-01T00:00:00Z"),
                                  node(3, updated="2026-09-01T00:00:00Z"), node(4, last="2026-09-01", by="b", updated="2026-08-01T00:00:00Z")]), "sensein", 67)[1]
        base = {"receipts_since": "2026-09-01", "spaces": {"proj": {"since": "2026-09-01", "stewards": "a,b"}}}
        f = rc.freshness(cfg(), items, NOW, {"layalink": 3}, base)
        self.assertFalse(rc.freshness(cfg(), items, NOW)["proj"]["lopsided"])  # no baseline (plain brief): nothing judged
        self.assertTrue(f["ext"]["not_covered"])
        p = f["proj"]
        self.assertEqual((p["last_receipt"], p["unseen"], p["stale"], p["lopsided"]), ({"a": "2026-11-30", "b": "2026-09-01"}, 1, False, True))
        self.assertEqual(f["_no_space_active"], ["layalink"])
        text = "\n".join(rc.freshness_lines(f))
        self.assertIn("ext: not covered", text)
        self.assertIn(rc.LIMIT, text)
        self.assertFalse(rc.freshness(cfg(), [], NOW)["proj"]["stale"])       # no receipts yet: too new to judge
        self.assertIn("aren't judged yet", "\n".join(rc.freshness_lines(rc.freshness(cfg(), [], NOW))))

    def test_one_proposal_per_space_never_a_config_edit(self) -> None:
        gh = GH([])
        old = rc.read_board(GH([node(4, last="2026-09-01", by="b")]), "sensein", 67)[1]
        base = {"receipts_since": "2026-09-01", "spaces": {"proj": {"since": "2026-09-01", "stewards": "a,b"},
                                                           "lab-infra": {"since": "2026-09-01", "stewards": "me"}}}
        f = rc.freshness(cfg(), old, NOW, None, base)
        made = rc.proposals(gh, cfg(), f, "satra", post=True)
        self.assertEqual(sorted(m["space"] for m in made), ["proj"])          # lab-infra has no board items: not judged
        self.assertEqual(rc.proposals(GH([]), cfg(), rc.freshness(cfg(), [], NOW), "satra", post=True), [])  # nothing to judge
        body = next(w for w in gh.writes if "body" in w)["body"]
        self.assertIn("Nothing changes in `[spaces]`", body)
        gh.get = lambda path, **k: {"items": [{"body": w["body"], "state": "open"} for w in gh.writes if "body" in w]}
        self.assertEqual(rc.proposals(gh, cfg(), f, "satra", post=True), [])  # already open: not again
        gh.get = lambda path, **k: {"items": [{"body": w["body"], "state": "closed", "closed_at": "2026-11-20T00:00:00Z"}
                                              for w in gh.writes if "body" in w]}
        self.assertEqual(rc.proposals(gh, cfg(), f, "satra", post=True, now_t=NOW), [])  # declined lately: not again

    def test_baseline_restarts_when_stewards_change(self) -> None:
        b1 = rc.next_baseline({}, cfg(), {"_since": "2026-12-01"}, NOW)
        self.assertEqual((b1["receipts_since"], b1["spaces"]["proj"]), ("2026-12-02", {"since": "2026-12-02", "stewards": "a,b"}))
        later = datetime(2027, 3, 1, tzinfo=timezone.utc)
        c = cfg(); c["spaces"]["proj"]["stewards"] = ["a", "c"]
        b2 = rc.next_baseline(b1, c, None, later)
        self.assertEqual((b2["receipts_since"], b2["spaces"]["proj"]["since"], b2["spaces"]["ext"]["since"]),
                         ("2026-12-02", "2027-03-01", "2026-12-02"))

    def test_receipts_are_pruned_and_written_once(self) -> None:
        board = [node(7)]
        gh = GH(board)
        rc.record(sync, cfg(), "me", ["sensein/proj#7"], datetime.now(timezone.utc))
        self.assertEqual(rc.write_to_board(sync, gh, cfg(), "me")["written"], 1)
        n = len(gh.writes)
        self.assertEqual(rc.write_to_board(sync, gh, cfg(), "me")["written"], 0)  # past the watermark: no board read
        self.assertEqual(len(gh.writes), n)
        rc.record(sync, cfg(), "me", ["sensein/proj#7"], datetime(2026, 1, 1, tzinfo=timezone.utc))
        rc.write_to_board(sync, gh, cfg(), "me")
        self.assertEqual(sync.load_state(sync.state_path("receipts", "sensein", "me"))["seen"], {})  # old one pruned

    def test_a_receipt_for_an_item_not_yet_on_the_board_is_retried(self) -> None:
        gh = GH([])
        rc.record(sync, cfg(), "me", ["sensein/proj#8"], datetime.now(timezone.utc))
        self.assertEqual(rc.write_to_board(sync, gh, cfg(), "me")["written"], 0)
        gh.board.append(node(8))
        self.assertEqual(rc.write_to_board(sync, gh, cfg(), "me")["written"], 1)

    def test_typed_seen_by_text_is_dropped(self) -> None:
        items = rc.read_board(GH([node(1, by="kab agent:x <b>hi</b> me")]), "sensein", 67)[1]
        self.assertEqual(items[0]["seen_by"], ["kab", "me"])
