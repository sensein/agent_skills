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

tp_real = colab._gh_json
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

    def test_a_parked_case_comes_last_unless_a_person_wants_it(self) -> None:
        parked = {"labels": {"parked"}}
        got = self.go({"sensein/proj#1": {**parked, "assignees": {"me"}, "author": "kab"}, "sensein/proj#2": {"prs": [("sensein/proj#8", "OPEN")]}, "sensein/proj#3": {}})
        self.assertEqual([c["number"] for c in got], [3, 2, 1])
        self.assertIn("parked", got[2]["why"])
        self.assertTrue(got[2]["check_first"])  # so `pick` without an item leaves it
        self.assertFalse(got[2].get("stop"))
        got = self.go({"sensein/proj#1": {}, "sensein/proj#2": {**parked, "assignees": {"me"}, "author": "a"}, "sensein/proj#3": parked,
                       "sensein/proj#4": {"labels": {"parked", "p0"}}}, {"proj": {"at": iso(1), "items": ["sensein/proj#3"]}})
        self.assertEqual([c["number"] for c in got], [4, 3, 2, 1])

    def test_the_parked_list_in_one_line(self) -> None:
        def line(n, again, vis="public"):
            row = lambda i: {"number": i, "repository_url": "https://api.github.com/repos/sensein/proj"}  # noqa: E731
            hub = Hub(vis)
            return co.parked(reader(lambda a: ({"total_count": len(again), "items": [row(i) for i in again]} if "seen+again" in a[1] else
                                               None if n is None else {"total_count": n}) if a[1].startswith("search/") else hub(a)))
        self.assertEqual((line(0, []), line(None, []), line(3, [])), ("", "the parked list could not be read", "3 parked; none seen again"))
        self.assertEqual(line(3, [7]), "3 parked; 1 seen again: sensein/proj#7. A lead decides what comes back")
        self.assertIn("sensein/proj#5 and 2 more", line(9, [1, 2, 3, 4, 5, 6, 7]))
        c = cfg()
        c.setdefault("tiers", {})["restricted"] = ["proj"]
        with mock.patch(f"{__name__}.cfg", lambda: c):
            self.assertEqual(line(3, [7]), "3 parked; 1 seen again. A lead decides what comes back")  # a restricted repo is not named

    def test_one_call_reads_all_items(self) -> None:
        calls = []

        def gh(args):
            calls.append(args)
            return {"data": {"i0": {"item": {"state": "OPEN", "createdAt": iso(1), "author": {"login": "A"}, "labels": {"nodes": [{"name": "P0"}]}}},
                             "i1": {"item": None}, "i2": {"item": {"prState": "MERGED", "createdAt": iso(1), "author": None}}}}
        got = co.facts(["sensein/proj#1", "sensein/proj#2", "sensein/proj#3"], gh)
        self.assertEqual((len(calls), list(got), got["sensein/proj#1"]["labels"], got["sensein/proj#1"]["author"]),
                         (1, ["sensein/proj#1", "sensein/proj#3"], {"p0"}, "a"))
        self.assertEqual((got["sensein/proj#3"]["state"], got["sensein/proj#3"]["prs"]), ("merged", []))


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


class ReadTests(unittest.TestCase):
    """What GitHub answers in part, a tier however it is written, and a list of sessions that could not be read."""

    def test_one_unreadable_repo_does_not_hide_the_others(self) -> None:
        answer = '{"data": {"i0": {"item": {"state": "OPEN"}}, "i1": null}, "errors": [{"type": "NOT_FOUND"}]}'
        with mock.patch.object(colab.subprocess, "run", return_value=mock.Mock(returncode=1, stdout=answer, stderr="gh: not found")):
            self.assertEqual(list(co.facts(["sensein/proj#1", "sensein/gone#2"], tp_real)), ["sensein/proj#1"])
            self.assertIsNone(tp_real(["api", "graphql", "-f", "query=query{x}"]))      # any other query: an error is an error
        with mock.patch.object(colab.subprocess, "run", return_value=mock.Mock(returncode=1, stdout="", stderr="no network")):
            self.assertEqual(co.facts(["sensein/proj#1"], tp_real), {})

    def test_a_tier_counts_however_it_is_written(self) -> None:
        r = reader(Hub(vis="public"))
        for need in ("tier:restricted", "tier:Restricted", "Tier: restricted", "tier :RESTRICTED", "tier:secret"):
            f = fact(body=f"needs-access: {need}")
            with self.subTest(need):
                self.assertTrue(co.needs_yes(r, REF, f))
                self.assertIsNone(co.access(r, REF, f)[0])
        self.assertFalse(co.needs_yes(r, REF, fact(body="needs-access: tier:Lab")))

    def test_the_text_of_an_item_never_confirms_access(self) -> None:
        r = reader(Hub(vis="private"))
        for body in ("", "needs-access: tier:public", "needs-access: sensein/infra"):
            with self.subTest(body):
                ok, why = co.access(r, REF, fact(body=body))
                self.assertIsNone(ok)
                self.assertIn("access not confirmed", why)

    def test_unread_sessions_are_not_an_empty_space(self) -> None:
        self.assertEqual(co.Reader(cfg(), Hub(), NOW, False, {}).agents(["proj"]), 1)
        self.assertEqual(co.Reader(cfg(), Hub(), NOW, [], {}).agents(["proj"]), 0)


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

    HIDDEN = ("sensein/hidden", "Sensein/Hidden.", "sensein/hidden#4", "https://github.com/sensein/hidden", "`sensein/hidden`",
              "https://github.com/sensein/hidden/blob/main/a.py", "git@github.com:sensein/hidden.git", "_sensein/hidden_",
              "https://api.github.com/repos/sensein/hidden/issues", "https://raw.githubusercontent.com/sensein/hidden/main/a",
              "https://sensein.github.io/hidden/", "hidden#4", "(hidden#4)", "up/secret", "git clone https://github.com/up/secret.git",
              "https://github.com/sensein%2Fhidden", "sensein/hid\u200bden", "[x](https://github.com/sensein/hidden)", "@sensein/hidden")

    def config(self):
        c = cfg()
        c["spaces"]["proj"]["repos"] += ["hidden", "up/secret", "locked"]
        vis = {"sensein/open": "public", "up/secret": "private", "sensein/hidden": "private", "sensein/quiet": "private", "sensein/lab-colab": "private"}
        p = mock.patch.object(colab, "_gh_json", side_effect=lambda a: {"visibility": vis[a[1][6:]]} if a[1][6:] in vis else None)
        p.start()
        self.addCleanup(p.stop)
        return c

    def test_every_form_of_a_name(self) -> None:
        c = self.config()
        for text in self.HIDDEN:
            with self.subTest(text), self.assertRaises(ValueError) as e:
                co.keep_names(c, "sensein/open", f"see {text}, please")
            self.assertNotRegex(str(e.exception), "(?i)hidden|secret")
        for text in ("quiet#3", "sensein/quiet", "sensein/not-readable", "locked#2"):  # in no space, or listed and not readable
            with self.subTest(text), self.assertRaises(ValueError):
                co.keep_names(c, "sensein/open", text)

    def test_what_is_no_private_name(self) -> None:
        c = self.config()
        for text in ("sensein/open#3", "open#3", "@sensein/all", "PR#4", "other/x#1", "and/or", "share/sensein/colab/bin", "sensein/lab-colab#2",
                     "https://doi.org/10.1/x", "a hidden file", ""):
            with self.subTest(text):
                co.keep_names(c, "sensein/open", text)
        co.keep_names(c, "sensein/hidden", "sensein/hidden#4")
        co.keep_names(c, "sensein/open", "sensein/hidden#4", cleared=["Sensein/hidden"])

    def test_the_commands_refuse_before_they_post(self) -> None:
        import io
        import colab_run as cr
        import colab_stack as st
        c, posts = self.config(), []
        c["security"] = {"audit_issue": 9}

        class GH:
            def get(self, path, *a, **k):
                return {"visibility": "public", "node_id": "N", "private": False}

            def graphql(self, q, v=None):
                posts.append(q) if "mutation" in q else None
                return {"repository": {"id": "R", "hasDiscussionsEnabled": True, "discussionCategories": {"nodes": [{"id": "C", "name": "Ideas", "slug": "ideas"}]}}}

            def send(self, *a, **k):
                posts.append(a)
        gh, bad, words = GH(), "see up/secret#1", "not everyone who reads"
        ref = {"owner": "sensein", "repo": "open", "n": 1}
        self.assertFalse(cr.names_ok(c, ref, bad))
        self.assertTrue(cr.names_ok(c, ref, "all fine"))
        err = io.StringIO()
        self.assertFalse(colab._post_audit({**c, "tiers": {"restricted": ["up/secret"], "lab": []}}, bad, lambda a: posts.append(a), err, "sensein/open#1"))
        self.assertIn(words, err.getvalue())
        plan = {"repo": "sensein/open", "title": "t", "body": bad, "scan": {}, "problems": [], "why": ""}
        import colab_policy
        with mock.patch.object(colab_policy, "critical_issue", return_value=plan):
            err = io.StringIO()
            self.assertEqual(colab.cmd_critical(c, "proj", "t", bad, post=True, client=(None, gh), out=io.StringIO(), err=err), 2)
            self.assertIn(words, err.getvalue())
        s = {"release_pr": None, "blockers": [], "approvers": [], "body": bad}
        with mock.patch.object(st, "release_summary", return_value=s), self.assertRaisesRegex(ValueError, words):
            st.open_release(gh, c, {"repo": "sensein/open", "title": "t", "release": "main", "branch": "b"}, MEMBERS)
        for kind in ("task", "idea", "question"):
            with self.subTest(kind), self.assertRaisesRegex(ValueError, words):
                cv.post(c, kind, bad, "text", gh, "me", repo="open", members=MEMBERS, yes=True)
        pr = {"node_id": "P", "head": {"sha": "a" * 40}, "base": {"ref": "main"}}
        with mock.patch.object(GH, "get", return_value=pr), self.assertRaisesRegex(ValueError, words):
            cv.vote(c, "sensein/open#1", "changes", bad, gh, "me", MEMBERS, sha="a" * 8)
        d = {"id": "D", "url": "https://github.com/sensein/open/discussions/3"}
        with mock.patch.object(kn, "_find", return_value=d), \
                mock.patch.object(kn, "status_of", return_value={"node": {"space": "proj"}}), self.assertRaisesRegex(ValueError, words):
            kn.review(gh, c, "me", 3, "reject", bad, MEMBERS)
        c["knowledge"] = {"repo": "open"}
        with self.assertRaisesRegex(ValueError, words):
            kn.agenda_add(gh, c, "me", bad, "why", MEMBERS)
        with self.assertRaisesRegex(ValueError, words):
            kn.agenda_add(gh, c, "me", "an item", bad, MEMBERS)
        self.assertEqual(posts, [])

    # Posts without the names check, and why.
    EXEMPT = {
        "colab_bus": "the relay: fixed texts, and deliveries that move only to an equal or stricter tier",
        "colab_digest": "machine-made, written for its own tier",
        "colab_receipts": "a proposal made from the config, in the meta repo",
        "colab.build_plan": "a fixed command text for a steward", "colab._main": "command-line options",
        "colab._renew_lease": "the hold's own text, with a new time", "colab._test_beat": "a fixed text",
        "colab._beat": "never names a repo from a stricter tier (_details_allowed)",
        "colab_run.post_issue_comment": "its caller asks names_ok first (this test looks at the callers)",
        "colab_verbs._rewrite_body": "the part's own lines; asks were checked with the report they came in",
        "colab_verbs._release": "the hold's own text, with a new time",
    }

    def test_no_command_posts_without_the_check(self) -> None:
        import ast
        from pathlib import Path
        missing = []
        for path in sorted(Path(co.__file__).parent.glob("*.py")):
            if path.stem in self.EXEMPT:
                continue
            tree = ast.parse(path.read_text())
            for fn in [x for x in ast.walk(tree) if isinstance(x, ast.FunctionDef)]:
                posts = checks = False
                for x in ast.walk(fn):
                    if isinstance(x, ast.Call):
                        name = getattr(x.func, "attr", getattr(x.func, "id", ""))
                        checks |= name in ("keep_names", "names_ok", "_clean_text")
                        if name in ("_gh_send", "send", "graphql", "jdumps"):
                            posts |= any(isinstance(d, ast.Dict) and any(getattr(k, "value", "") == "body" for k in d.keys) for d in x.args)
                        posts |= name == "post_issue_comment"
                    posts |= isinstance(x, ast.Constant) and x.value in ("--body", "body=")
                if posts and not checks and f"{path.stem}.{fn.name}" not in self.EXEMPT:
                    missing.append(f"{path.stem}.{fn.name}")
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
