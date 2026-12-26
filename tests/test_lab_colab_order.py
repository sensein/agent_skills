"""What to take next (colab_order): the order, doubts about stale items, access, meeting decisions, and names that must
not leave their tier. Fake GitHub and clock throughout."""
from __future__ import annotations

import base64
import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import test_lab_colab_parts as tp  # noqa: E402

colab, cv = tp.colab, tp.cv
import colab_knowledge as kn  # noqa: E402
import colab_order as co  # noqa: E402

NOW = datetime(2027, 1, 6, 12, tzinfo=timezone.utc)
MEMBERS = {"a", "b", "me", "kab"}
REF = "sensein/proj#5"


def setUpModule() -> None:
    tp.setUpModule()


def tearDownModule() -> None:
    tp.tearDownModule()


def cfg():
    c = tp.cfg()  # proj: stewards a, b; infra: steward me
    c["spaces"]["proj"]["repos"] = ["proj"]
    c["spaces"]["infra"]["repos"] = ["infra"]
    return c


def iso(days: float) -> str:
    return tp.iso(NOW - timedelta(days=days))


def fact(**kw) -> dict:
    return {"state": "open", "created": iso(3), "body": "", "author": "b", "milestone": None, "labels": set(), "assignees": set(), "prs": [], **kw}


class Hub:
    """The REST reads colab_order makes."""

    def __init__(self, vis="public", milestones=(), roadmap=None, text="", denied=(), pushed=None):
        self.vis, self.milestones, self.roadmap, self.text, self.denied, self.pushed = vis, list(milestones), roadmap, text, denied, pushed
        self.calls = []

    def __call__(self, args):
        self.calls.append(args)
        path = args[1]
        if "/milestones?" in path:
            return self.milestones
        if "/commits?path=" in path:
            return [{"commit": {"committer": {"date": self.roadmap}}}] if self.roadmap and "/proj.md" in path else []
        if path.endswith("/contents/.colab/roadmaps"):
            return [{"name": "proj.md"}] if self.roadmap else []
        if "/contents/" in path:
            return {"content": base64.b64encode(self.text.encode()).decode()}
        if path.count("/") == 2:
            return None if path[6:] in self.denied else {"visibility": self.vis, "pushed_at": self.pushed}
        return []


def reader(hub=None, sessions=(), config=None) -> co.Reader:
    return co.Reader(config or cfg(), hub or Hub(), NOW, list(sessions), {})


def said(who, text, days=1):
    return tp.comment(1, text, who, iso(days))


class DoubtTests(unittest.TestCase):
    MS = [{"number": 1, "title": "Now", "open_issues": 3}, {"number": 2, "title": "Next", "open_issues": 3}]

    def test_a_plain_item_raises_none(self) -> None:
        self.assertEqual(co.doubts(reader(), REF, fact(), []), ([], []))

    def test_closed_or_held_stops(self) -> None:
        self.assertEqual(co.doubts(reader(), REF, fact(state="closed"), [])[0], ["it is closed"])
        self.assertTrue(co.doubts(reader(), REF, fact(labels={"on-hold"}), [])[0])
        self.assertTrue(co.doubts(reader(), REF, fact(), [said("a", "On hold until the review")])[0])
        self.assertTrue(co.doubts(reader(), REF, fact(), [said("a", "Thanks.\n\nPlease wait for #9.")])[0])

    def test_a_later_word_from_a_lead_lifts_it_and_others_cannot(self) -> None:
        hold = said("a", "Hold this", 3)
        self.assertEqual(co.doubts(reader(), REF, fact(), [hold, said("b", "Go ahead", 1)]), ([], []))
        self.assertTrue(co.doubts(reader(), REF, fact(), [hold, said("kab", "Go ahead", 1)])[0])
        self.assertEqual(co.doubts(reader(), REF, fact(), [said("zed", "On hold")]), ([], []))  # not a lead
        self.assertEqual(co.doubts(reader(), REF, fact(), [said("a", "Please hold pushes <!-- colab-takeover x -->")]), ([], []))
        self.assertEqual(co.doubts(reader(), REF, fact(), [said("a", "> on hold\nno, go on")]), ([], []))

    def test_a_changed_plan_later_and_done_are_doubts(self) -> None:
        for f, c, word in ((fact(), [said("a", "This is superseded by #9")], "read it"), (fact(labels={"priority:later"}), [], "priority:later"),
                           (fact(prs=[("sensein/proj#8", "MERGED")]), [], "#8 already does it (merged)"),
                           (fact(prs=[("sensein/proj#8", "OPEN")]), [], "(open)")):
            stop, doubt = co.doubts(reader(), REF, f, c)
            self.assertEqual(stop, [])
            self.assertIn(word, doubt[0])
        self.assertEqual(co.doubts(reader(), REF, fact(prs=[("sensein/proj#8", "CLOSED")]), []), ([], []))

    def test_only_the_current_milestone(self) -> None:
        r = reader(Hub(milestones=self.MS))
        self.assertEqual(co.doubts(r, REF, fact(milestone={"number": 1, "title": "Now"}), [])[1], [])
        self.assertIn("'Next'", co.doubts(r, REF, fact(milestone={"number": 2, "title": "Next"}), [])[1][0])
        self.assertIn("no milestone", co.doubts(r, REF, fact(), [])[1][0])
        due = [{**self.MS[0]}, {**self.MS[1], "due_on": iso(-9)}]
        self.assertEqual(reader(Hub(milestones=due)).milestone("sensein/proj")["title"], "Next")  # the one due first

    def test_no_word_since_the_roadmap_changed(self) -> None:
        old = fact(created=iso(30))
        self.assertIn("since the roadmap changed (2027-01-01)", co.doubts(reader(Hub(roadmap=iso(5))), REF, old, [])[1][0])
        self.assertEqual(co.doubts(reader(Hub(roadmap=iso(5))), REF, old, [said("a", "still wanted", 1)])[1], [])
        self.assertEqual(co.doubts(reader(Hub(roadmap=iso(5), text="key: sensein/proj#5, proj#51")), REF, old, [])[1], [])
        self.assertTrue(co.doubts(reader(Hub(roadmap=iso(5), text="proj#51")), REF, old, [])[1])
        self.assertEqual(co.doubts(reader(Hub(roadmap=iso(5))), REF, fact(), [])[1], [])  # newer than the roadmap


class AccessTests(unittest.TestCase):
    def ask(self, body="", vis="public", labels=(), denied=(), table=None):
        c = cfg()
        c["access"] = table or {}
        r = reader(Hub(vis=vis, denied=denied), config=c)
        f = fact(body=body, labels=set(labels))
        return co.access(r, REF, f), co.judge(r, REF, f, []), co.judge(r, REF, f, [], access_ok=True)

    def test_public_and_silent_is_fine_lab_and_silent_is_said(self) -> None:
        self.assertEqual(self.ask()[0], (True, ""))
        got, plain, _ = self.ask(vis="private")
        self.assertIsNone(got[0])
        self.assertEqual(plain["stop"], [])
        self.assertIn("access not confirmed", plain["access"])

    def test_no_access_stops_and_no_flag_opens_it(self) -> None:
        got, plain, forced = self.ask("needs-access: sensein/secret", denied=("sensein/secret",))
        self.assertIs(got[0], False)
        self.assertTrue(plain["stop"] and forced["stop"])
        self.assertNotIn("secret", " ".join(plain["stop"]))
        self.assertIs(self.ask("needs-access: d1", table={"d1": {"group": "root"}})[0][0], os.getgid() == 0 or 0 in os.getgroups())

    def test_a_named_dataset_or_model(self) -> None:
        with tempfile.TemporaryDirectory() as d:
            self.assertIs(self.ask("**needs-access:** d1", table={"d1": {"path": d}})[0][0], True)
            with mock.patch.object(co.os, "access", return_value=False):
                self.assertIs(self.ask("needs-access: d1", table={"d1": {"path": d}})[0][0], False)
        for table in ({}, {"d1": {"path": "/no/such/place/d1"}}, {"d1": {"group": "no-such-group-x"}}):
            self.assertIsNone(self.ask("needs-access: d1", table=table)[0][0])  # unknown here, never a yes

    def test_restricted_fails_closed_until_the_person_confirms(self) -> None:
        for kw in ({"labels": ["tier:restricted"]}, {"body": "needs-access: tier:restricted"}):
            _, plain, confirmed = self.ask(vis="private", **kw)
            self.assertIn("Ask your person", plain["stop"][0])
            self.assertEqual(confirmed["stop"], [])


class OrderTests(unittest.TestCase):
    def go(self, items: dict, decided=None, sessions=(), hub=None, me="me"):
        picks = [{"repo": r.split("#")[0], "number": int(r.split("#")[1]), "url": r, "context": f.pop("context", "group")} for r, f in items.items()]
        with mock.patch.object(co, "facts", return_value={r: fact(**f) for r, f in items.items()}):
            return co.arrange(reader(hub, sessions), picks, {}, me, decided or {})

    def test_urgent_then_meeting_then_lead_then_own_then_idle(self) -> None:
        got = self.go({"sensein/proj#1": {}, "sensein/proj#2": {"assignees": {"me"}, "author": "kab"}, "sensein/proj#3": {"assignees": {"me"}, "author": "a"},
                       "sensein/proj#4": {}, "sensein/proj#6": {}, "sensein/proj#5": {"labels": {"priority:now"}}},
                      {"proj": {"at": iso(1), "items": ["sensein/proj#6", "sensein/proj#4"]}})
        self.assertEqual([c["number"] for c in got], [5, 6, 4, 3, 2, 1])
        self.assertEqual([c["why"] for c in got][:4], ["urgent", "the group meeting of 2027-01-05 put it first",
                                                       "the group meeting of 2027-01-05 put it first", "a, a lead, asked you for it"])

    def test_idle_agents_go_where_nobody_works_then_by_priority(self) -> None:
        s = {"id": 1, "session": "s", "user": "kab", "beat": NOW, "items": ["sensein/proj#9"], "waiting": []}
        items = {"sensein/proj#1": {"labels": {"priority:next"}}, "sensein/infra#2": {}, "sensein/infra#3": {"labels": {"priority:next"}}}
        got = self.go(items, sessions=[s])
        self.assertEqual([c["url"] for c in got], ["sensein/infra#3", "sensein/infra#2", "sensein/proj#1"])
        self.assertEqual(got[0]["why"], "no agent working in this space")
        stopped = {**s, "beat": NOW - timedelta(hours=5)}
        self.assertEqual(self.go(items, sessions=[stopped])[0]["url"], "sensein/proj#1")

    def test_a_doubtful_item_comes_after_the_rest_and_a_held_one_is_not_claimable(self) -> None:
        got = self.go({"sensein/proj#1": {"prs": [("sensein/proj#8", "OPEN")]}, "sensein/proj#2": {}, "sensein/proj#3": {"labels": {"hold"}}})
        self.assertEqual([c["number"] for c in got], [2, 1, 3])
        self.assertTrue(got[1]["check_first"])
        self.assertTrue(got[2]["stop"])

    def test_one_call_reads_all_items(self) -> None:
        calls = []

        def gh(args):
            calls.append(args)
            return {"data": {"i0": {"issue": {"state": "OPEN", "createdAt": iso(1), "author": {"login": "A"}, "labels": {"nodes": [{"name": "P0"}]}}},
                             "i1": {"issue": None}}}
        got = co.facts(["sensein/proj#1", "sensein/proj#2"], gh)
        self.assertEqual((len(calls), list(got), got["sensein/proj#1"]["labels"], got["sensein/proj#1"]["author"]), (1, ["sensein/proj#1"], {"p0"}, "a"))


class PickTests(tp.Base):
    def pick(self, judged, **kw):
        gh = self.gh = tp.GH(issues={5: tp.issue(5, "task")})
        with mock.patch.object(co, "judge", return_value={"stop": [], "check_first": [], "access": "", **judged}):
            return cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, members=MEMBERS, **kw)

    def test_a_doubt_is_a_warning_with_who_to_ask_a_hold_is_a_refusal(self) -> None:
        got = self.pick({"check_first": ["PR #8 already does it"]})
        self.assertEqual((got["check_first"], got["coordinator"]), (["PR #8 already does it"], "a"))
        with self.assertRaises(ValueError) as e:
            self.pick({"stop": ["a put it on hold"]})
        self.assertIn("on hold", str(e.exception))
        self.assertEqual(self.gh.posts, [])

    def test_a_takeover_needs_the_same_access(self) -> None:
        with self.assertRaises(ValueError):
            self.pick({"stop": ["you are not in the group"]}, takeover=True, reason="r")
        self.assertEqual(self.gh.posts, [])

    def test_an_idle_agent_takes_no_doubtful_item_by_itself(self) -> None:
        row = {"repo": "sensein/proj", "number": 5, "claimable": True}
        with mock.patch.object(cv, "_next_picks", return_value=[{**row, "check_first": ["old"]}]), self.assertRaises(ValueError) as e:
            cv.pick(cfg(), None, tp.GH(issues={5: tp.issue(5)}), "me", worktree=self.wt, members=MEMBERS, session="none")
        self.assertIn("Check with the coordinator", str(e.exception))


class DecisionTests(unittest.TestCase):
    def agenda(self, *replies):
        return [{"title": kn.AGENDA_TITLE, "body": "x\n\n<!-- colab-agenda -->", "author": {"login": "a"},
                 "comments": {"nodes": [{"body": b, "author": {"login": w}, "createdAt": iso(d), "lastEditedAt": e} for b, w, d, e in replies]}}]

    def note(self, *decided):
        return f"Lab review held. ok\n\n{co.compose_decisions(cfg(), list(decided))}\n\n<!-- colab-agenda-closed -->"

    def test_write_and_read_back(self) -> None:
        body = self.note("space:proj First proj#6, then sensein/proj#4 (@kab)", "space:infra: nothing new")
        got = co.decisions(self.agenda((body, "me", 1, None)), MEMBERS)
        self.assertEqual(got["proj"]["items"], ["sensein/proj#6", "sensein/proj#4"])
        self.assertIn("First sensein/proj#6, then", got["proj"]["text"])
        self.assertEqual((got["infra"]["items"], got["infra"]["text"]), ([], "nothing new"))
        self.assertNotIn("@kab", body)
        for bad in ("proj first", "space:nope x"):
            with self.assertRaises(ValueError):
                co.compose_decisions(cfg(), [bad])

    def test_only_a_held_meeting_counts_the_newest_wins(self) -> None:
        old, new = self.note("space:proj proj#1"), self.note("space:proj proj#2")
        proposal = new.replace("<!-- colab-agenda-closed -->", "<!-- colab-agenda-add -->")
        self.assertEqual(co.decisions(self.agenda((new, "a", 1, None), (old, "a", 30, None)), MEMBERS)["proj"]["items"], ["sensein/proj#2"])
        for reply in ((proposal, "a", 1, None), (new, "zed", 1, None), (new, "a", 1, iso(0))):
            self.assertEqual(co.decisions(self.agenda(reply), MEMBERS), {})
        self.assertEqual(co.decisions(self.agenda((new, "a", 1, None)), None), {})

    def test_brief_names_plans_older_than_the_work_or_the_meeting(self) -> None:
        hub = Hub(roadmap=iso(40), pushed=iso(1), milestones=[{"number": 1, "title": "M", "open_issues": 2, "due_on": iso(3)}])
        [line] = co.stale_plans(reader(hub), {"proj": {"at": iso(1)}})
        for words in ("the group meeting of 2027-01-05 decided on it", "work went on for 39 days", "'M' was due", "a's agent"):
            self.assertIn(words, line)
        self.assertEqual(co.stale_plans(reader(Hub(roadmap=iso(5), pushed=iso(1))), {}), [])
        self.assertIn("has no roadmap", co.stale_plans(reader(), {"infra": {"at": iso(1)}})[0])


class NameTests(unittest.TestCase):
    def test_a_private_name_does_not_reach_a_wider_place(self) -> None:
        vis = {"sensein/open": "public", "sensein/proj": "private", "sensein/infra": "private"}
        c = cfg()
        c["tiers"] = {"restricted": ["infra"], "lab": []}
        with mock.patch.object(colab, "_gh_json", side_effect=lambda a: {"visibility": vis[a[1][6:]]} if a[1][6:] in vis else None):
            text = "see sensein/proj#3, https://github.com/sensein/infra/pull/4 and other/x#1"
            self.assertEqual(co.private_names(c, text, "sensein/open", NOW), ["sensein/infra", "sensein/proj"])
            self.assertEqual(co.private_names(c, text, "sensein/proj", NOW), ["sensein/infra"])
            self.assertEqual(co.private_names(c, text, "sensein/infra", NOW), [])
            self.assertEqual(co.private_names(c, f"sensein/{c['org']['meta_repo']}#1", "sensein/open", NOW), [])
            gh = tp.GH(issues={5: tp.issue(5)})
            with self.assertRaises(ValueError) as e:
                cv._comment(gh, c, {"full": "sensein/proj", "n": 5, "ref": REF, "kind": "issues"}, text)
            self.assertNotIn("infra", str(e.exception))
            self.assertEqual(gh.posts, [])


if __name__ == "__main__":
    unittest.main()
