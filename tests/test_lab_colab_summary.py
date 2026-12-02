"""The shared summariser (sensein/lab-colab#54): noise hidden, events collapsed, ranked, restricted as counts; and
the inbox digest: one screen, seen only after it is shown, a thread or space can be marked seen."""
from __future__ import annotations

import io
import json
import unittest

import test_lab_colab_people as people  # noqa: E402

colab, sync = people.colab, people.sync
import colab_summary as cs  # noqa: E402


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


def ev(n, transition="opened", repo="proj", actor="kab", space="proj", tier="lab", summary="thing", count=0, at="2026-11-20T00:00:00Z"):
    return {"id": f"{repo}:pull_request:{n}:{transition}", "kind": "pull_request", "transition": transition, "repo": repo,
            "source": f"https://github.com/sensein/{repo}/pull/{n}", "tier": tier, "at": at, "topics": [f"space:{space}"],
            "summary": summary, "untrusted": False, "actor": actor, "count": count, "authors": [actor] if count else []}


class SummaryTests(unittest.TestCase):
    def test_noise_is_hidden_with_counts_and_all_shows_it(self) -> None:
        events = [ev(1, actor="dependabot[bot]"), ev(2, actor="regro-cf-autotick-bot"), ev(3, actor="me"),
                  ev(4, summary="chore(deps): bump x"), ev(5), ev(5, "closed")]
        s = cs.collapse(events, "me", cs.bot_logins({}))
        self.assertEqual(s["hidden"], {"bots": 2, "yours": 1, "ci": 1})
        self.assertEqual(s["spaces"][0]["total"], 1)                     # #5 opened and closed: one item
        self.assertEqual(s["spaces"][0]["repos"][0]["items"][0]["transitions"], ["opened", "closed"])
        self.assertEqual(cs.collapse(events, "me", cs.bot_logins({}), show_all=True)["spaces"][0]["total"], 5)
        self.assertIn("hidden: 2 bots, 1 ci, 1 yours (`--all` shows them)", "\n".join(cs.lines(s)))

    def test_ranking_conversations_first_and_spaces_by_size(self) -> None:
        events = [ev(1), ev(2), ev(3, "commented", count=4), ev(9, space="big"), ev(10, space="big"), ev(11, space="big"),
                  ev(12, space="big")]
        s = cs.collapse(events, "me", set())
        self.assertEqual([x["space"] for x in s["spaces"]], ["big", "proj"])
        proj = next(x for x in s["spaces"] if x["space"] == "proj")
        self.assertIn("/pull/3", proj["repos"][0]["items"][0]["url"])        # the conversation leads
        self.assertLessEqual(len(cs.lines(s, max_spaces=1)), 5)

    def test_restricted_are_counts_only(self) -> None:
        s = cs.collapse([ev(1, tier="restricted", summary="secret")], "me", set())
        self.assertEqual((s["restricted"], s["spaces"]), (1, []))
        self.assertNotIn("secret", "\n".join(cs.lines(s)))

    def test_a_large_backlog_is_one_screen(self) -> None:
        events = [ev(i, repo=f"r{i % 30}", space=f"s{i % 12}") for i in range(800)]
        self.assertLessEqual(len(cs.lines(cs.collapse(events, "me", set()))), 30)


class InboxDigestTests(unittest.TestCase):
    def setUp(self):
        path = sync.state_path("inbox", "sensein", "me")  # each test starts with no inbox state
        if path.exists():
            path.unlink()

    def run_inbox(self, gh, **kw):
        out, err = io.StringIO(), io.StringIO()
        rc = colab.cmd_inbox(people.pcfg(), client=(sync, gh), login="me", out=out, err=err, now_t=people.NOW,
                             no_sync=True, **kw)
        return rc, out.getvalue(), err.getvalue()

    def test_digest_is_seen_only_after_it_is_shown_and_a_thread_can_be_marked_seen(self) -> None:
        personal = colab.personal_subscriptions_path()
        personal.parent.mkdir(parents=True, exist_ok=True)
        personal.write_text('[[subscribe]]\ntopic = "repo:proj"\n')
        try:
            gh = people.FakeSyncGH(issues={"sensein/proj": [people.issue(1, by="kab", title="new thing"),
                                                            people.issue(2, by="kab", title="other thing")]})
            rc, out, _ = self.run_inbox(gh, view="digest", peek=True)
            self.assertIn("## What changed since", out)
            self.assertIn("2 items in proj", out)
            rc, out, _ = self.run_inbox(gh, view="digest", peek=True)          # peek: still unseen
            self.assertIn("2 items in proj", out)
            self.assertEqual(self.run_inbox(gh, seen="sensein/proj#1")[0], 0)  # one thread marked seen
            rc, out, _ = self.run_inbox(gh, view="digest", peek=True)
            self.assertIn("1 item in proj", out)
            rc, out, _ = self.run_inbox(gh, view="digest")                     # shown, then marked seen
            receipts = sync.load_state(sync.state_path("receipts", "sensein", "me")).get("seen") or {}
            self.assertTrue(any(k.endswith("#2") for k in receipts))           # a receipt once the digest was shown
            rc, out, _ = self.run_inbox(gh, view="digest", peek=True)
            self.assertIn("nothing new", out)
        finally:
            personal.unlink()

    def test_a_repo_not_read_resumes_from_its_own_cursor_without_freezing_the_rest(self) -> None:
        personal = colab.personal_subscriptions_path()
        personal.parent.mkdir(parents=True, exist_ok=True)
        personal.write_text('[[subscribe]]\ntopic = "repo:proj"\n')
        orig = sync.inbox_events
        try:
            gh = people.FakeSyncGH(issues={"sensein/proj": [people.issue(1, by="kab", title="new thing")]})
            def partial(*a, **k):
                r = orig(*a, **k)
                r["not_read"] = ["other"]
                r["notes"].append("1 repos were not read in time or within the call budget; run again for them")
                return r
            sync.inbox_events = partial
            rc, out, _ = self.run_inbox(gh, view="digest")                      # not a peek, but a repo wasn't read
            self.assertIn("not read", out)
            sync.inbox_events = orig
            state = sync.load_state(sync.state_path("inbox", "sensein", "me"))
            self.assertIn("other", state["looks_repo"]["me"])                   # the unread repo resumes on its own
            self.assertIn("me", state["looks"])                                 # the rest moves on: no freeze
        finally:
            sync.inbox_events = orig
            personal.unlink()

    def test_seen_keys(self) -> None:
        self.assertEqual(colab._seen_key("sensein/proj#7", "sensein"), "item:proj#7")
        self.assertEqual(colab._seen_key("nipy/nipype#3815", "sensein"), "item:nipy/nipype#3815")
        self.assertEqual(colab._seen_key("space:sails", "sensein"), "space:sails")
        self.assertIsNone(colab._seen_key("nonsense", "sensein"))


class SafetyTests(unittest.TestCase):
    def test_titles_never_ping_link_or_render(self) -> None:
        t = cs.safe_title('cc @satra and @sensein/all, see #12 ![x](http://e/x.png) [a](b)', untrusted=True)
        self.assertNotIn("@satra", t)
        self.assertNotIn("#12", t)
        self.assertNotIn("![", t)
        self.assertTrue(t.startswith("(outside) "))
        s = cs.collapse([ev(1, summary="hi @kab")], "me", set())
        self.assertNotIn("@kab", "\n".join(cs.lines(s)))

    def test_closing_your_own_item_by_someone_else_is_not_hidden(self) -> None:
        s = cs.collapse([ev(1, "closed", actor="me")], "me", set())
        self.assertEqual(s["hidden"], {})
