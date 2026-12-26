"""Who coordinates (colab_lead): one coordinator per space or part, stepping in for an absent lead, handing back; and
when agents may merge. Fake GitHub and clock throughout."""
from __future__ import annotations

import unittest
from datetime import datetime, timedelta, timezone

import test_lab_colab_parts as tp  # noqa: E402
import test_lab_colab_stack as ts  # noqa: E402

colab = tp.colab
import colab_clock as cl  # noqa: E402
import colab_lead as le  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)
MEMBERS = {"a", "b", "me", "kab"}
S = "space:proj"


def setUpModule() -> None:
    tp.setUpModule()


def tearDownModule() -> None:
    tp.tearDownModule()


def cfg():
    c = tp.cfg()
    c["spaces"]["proj"].update(leads=["a", "b"], coordination="proj#7")
    return c


def rec(act, user, prev="a", minutes=0, cid=1, lead="a", shown=None, edited=False, scope=S):
    at = NOW - timedelta(minutes=600 - minutes)
    c = tp.comment(cid, f"{le.SHOWN[act] if shown is None else shown} x\n\n{le.compose(act, user, lead, prev, scope, at)}", user, tp.iso(at))
    return {**c, "updated_at": tp.iso(NOW)} if edited else c


def beat(user, minutes, **kw):
    return {"id": 1, "session": f"s-{user}", "user": user, "beat": NOW - timedelta(minutes=minutes), "items": [], "waiting": [], **kw}


class StateTests(unittest.TestCase):
    def who(self, *comments, members=MEMBERS):
        return le.state(list(comments), "a", S, members, NOW)

    def test_the_lead_until_someone_steps_in_and_until_the_lead_confirms(self) -> None:
        self.assertEqual(self.who()["who"], "a")
        start, hand, back = rec("start", "kab"), rec("handback", "kab", "kab", 60, 2), rec("back", "a", "kab", 70, 3)
        self.assertEqual((self.who(start)["who"], self.who(start)["acting"]), ("kab", True))
        st = self.who(start, hand)
        self.assertEqual((st["who"], st["returning"]), ("kab", True))
        self.assertEqual((self.who(start, hand, back)["who"], self.who(start, hand, back)["acting"]), ("a", False))

    def test_the_earliest_record_wins_whatever_order_they_are_read_in(self) -> None:
        one, two = rec("start", "kab", minutes=0, cid=5), rec("start", "me", minutes=0, cid=6)
        self.assertEqual(self.who(two, one)["who"], "kab")
        self.assertEqual(self.who(one, rec("start", "me", "kab", 60, 7))["who"], "me")  # later, for a silent acting one

    def test_what_does_not_count(self) -> None:
        for bad in (rec("start", "zed"), rec("start", "kab", edited=True), rec("start", "kab", shown="hello"),
                    rec("start", "kab", lead="b"), rec("start", "kab", scope="space:other")):
            self.assertEqual(self.who(bad)["who"], "a")
        forged = rec("start", "kab")
        forged["user"]["login"] = "me"
        self.assertEqual(self.who(forged)["who"], "a")
        self.assertEqual(self.who(rec("start", "kab"), members=None)["who"], "a")
        start = rec("start", "kab")
        self.assertEqual(self.who(start, rec("back", "me", "kab", 9, 2))["who"], "kab")  # only the lead ends it
        self.assertFalse(self.who(start, rec("handback", "me", "me", 9, 2))["returning"])


class PresenceTests(unittest.TestCase):
    def read(self, *sessions, signs=None, jobs=None):
        return le.presence(cfg(), "a", list(sessions), ["sensein/proj"], None, NOW, {} if jobs is None else jobs,
                           lambda gh, repo, at: signs or {})

    def test_same_clock_and_exceptions(self) -> None:
        self.assertFalse(self.read(beat("a", 119))["free"])
        self.assertTrue(self.read(beat("a", 120))["free"])
        self.assertTrue(self.read()["free"])
        self.assertFalse(self.read(beat("a", 500), beat("a", 5))["free"])  # one of the group's sessions is enough
        self.assertFalse(self.read(beat("a", 500), signs={"a": (NOW - timedelta(minutes=9), "push")})["free"])
        away = {"from": cl.cc._iso(NOW - timedelta(minutes=5)), "until": cl.cc._iso(NOW + timedelta(hours=5)), "why": "limit"}
        got = self.read(beat("a", 5, away=away))
        self.assertTrue(got["free"])
        self.assertIn("away until", got["words"])
        restart = beat("a", 150, chain={"job": "1", "next": "2", "end": cl.cc._iso(NOW - timedelta(minutes=140))})
        self.assertFalse(self.read(restart, jobs={"2": {"state": "PENDING", "start": NOW}})["free"])


class StepInTests(tp.Base):
    readable = True

    def test_without_access_to_the_repos_nobody_coordinates(self) -> None:
        self.readable = False
        with self.assertRaises(ValueError) as e:
            self.go("kab", [beat("a", 500)])
        self.assertIn("cannot read everything", str(e.exception))
        self.assertEqual(self.gh.posts, [])

    def go(self, login, sessions=(), target=S, gh=None):
        self.gh = gh or tp.GH(issues={7: tp.issue(7, "status")})
        colab._gh_json = lambda args: {"visibility": "private"} if self.readable else None
        return le.step_in(cfg(), target, self.gh, login, MEMBERS, NOW, list(sessions), {})

    def test_refused_while_the_lead_is_there(self) -> None:
        with self.assertRaises(ValueError) as e:
            self.go("kab", [beat("a", 10)])
        self.assertIn("a's agent coordinates space:proj", str(e.exception))
        self.assertEqual(self.gh.posts, [])
        for who in ("zed",):
            with self.assertRaises(ValueError):
                self.go(who, [beat("a", 500)])

    def test_step_in_hand_back_confirm(self) -> None:
        res = self.go("kab", [beat("a", 500)])
        self.assertEqual((res["coordinator"], res["for"]), ("kab", "a"))
        [body] = self.gh.bodies()
        self.assertIn("**Acting coordinator** of space:proj: kab's agent", body)
        self.assertIn("the scope and the lead stay as they are", body)
        self.comments["7"] = [tp.comment(1, body, "kab", tp.iso(NOW))]
        with self.assertRaises(ValueError):  # another group does not act at the same time
            self.go("me", [beat("a", 500), beat("kab", 1)])
        with self.assertRaises(ValueError):
            le.hand_back(cfg(), S, "", self.gh, "kab", MEMBERS, NOW)
        with self.assertRaises(ValueError):
            le.hand_back(cfg(), S, "note", self.gh, "me", MEMBERS, NOW)
        le.hand_back(cfg(), S, "Merged #1. Open: #2. Decided: nothing.", self.gh, "kab", MEMBERS, NOW)
        note = self.gh.bodies()[-1]
        self.assertIn("to @a", note)
        self.comments["7"].append(tp.comment(2, note, "kab", tp.iso(NOW)))
        res = self.go("a")
        self.assertIn("**Coordinator again**", self.gh.bodies()[-1])
        self.comments["7"].append(tp.comment(3, self.gh.bodies()[-1], "a", tp.iso(NOW)))
        self.assertEqual(le.state(self.comments["7"], "a", S, MEMBERS, NOW)["who"], "a")

    def test_a_later_record_is_refused(self) -> None:
        reads = iter([[], [tp.comment(1, f"{le.SHOWN['start']}\n{le.compose('start', 'me', 'a', 'a', S, NOW)}", "me", tp.iso(NOW)),
                           tp.comment(2, f"{le.SHOWN['start']}\n{le.compose('start', 'kab', 'a', 'a', S, NOW)}", "kab", tp.iso(NOW))]])
        colab.recent_comments = lambda path, gh=None: next(reads)
        with self.assertRaises(ValueError) as e:
            self.go("kab", [beat("a", 500)])
        self.assertIn("me's agent was a moment earlier", str(e.exception))

    def test_a_space_without_an_issue_says_what_to_set(self) -> None:
        with self.assertRaises(ValueError) as e:
            self.go("kab", target="space:infra")
        self.assertIn("coordination =", str(e.exception))

    def test_a_part_keeps_its_record_on_its_own_issue(self) -> None:
        gh = tp.GH(issues={5: tp.issue(5, tp.BLOCK, by="kab")})
        res = self.go("me", [beat("kab", 500)], "proj#5", gh)
        self.assertEqual((res["of"], res["for"]), ("sensein/proj#5", "kab"))
        view = tp.cp.part_view(cfg(), gh.issues[5], [tp.comment(1, gh.bodies()[0], "me", tp.iso(NOW))], MEMBERS, NOW)
        self.assertEqual((view["lead"], view["coordinator"]), ("kab", "me"))
        self.assertIn("coordinated by me for kab", tp.cp.state_words(view))


class LineTests(unittest.TestCase):
    def test_each_reader_is_told_what_to_do(self) -> None:
        r = {"scope": S, "who": "a", "lead": "a", "acting": False, "since": "", "returning": False, "lead_here": True, "words": "w"}
        self.assertEqual(le.line(r), "space:proj: a")
        self.assertIn("pick space:proj --coordinate", le.line({**r, "lead_here": False}, "kab"))
        acting = {**r, "who": "kab", "acting": True, "since": "T"}
        self.assertIn("hand it back", le.line(acting, "kab"))
        self.assertNotIn("hand it back", le.line(acting, "me"))
        self.assertIn("read the note and confirm", le.line({**acting, "returning": True}, "a"))


class MergeGH(ts.FakeGH):
    def __init__(self, **kw):
        super().__init__()
        self.prs = [ts.pr(1, base="sandbox", **kw)]
        self.comments = {1: [ts.comment("a", base="sandbox")]}
        self.labels, self.files, self.reviews, self.threads = [], ["x.py"], [], []
        self.workflow = None

    def get(self, path, cache=False, conditional=True):
        if path == "/repos/sensein/proj/issues/1":
            return {"user": self.prs[0]["user"], "pull_request": {}, "title": "t"}
        if "/pulls/1/files" in path:
            return [{"filename": f, "patch": self.patch, "changes": 1} for f in self.files] if path.endswith("&page=1") else []
        if "/pulls/1/reviews" in path:
            return self.reviews
        if path.endswith("/pulls/1"):
            return {**self.prs[0], "labels": [{"name": x} for x in self.labels]}
        if path.endswith("/contents/.github/workflows") and self.workflow:
            return [{"name": "d.yml"}]
        if path.endswith("/workflows/d.yml"):
            return self.workflow
        return super().get(path, cache, conditional)

    def graphql(self, query, variables=None):
        if "reviewThreads" in query:
            return {"repository": {"pullRequest": {"reviewThreads": {"totalCount": len(self.threads), "nodes": self.threads}}}}
        return super().graphql(query, variables)


class MergeTests(unittest.TestCase):
    SET = {"agents": "reviewed", "production": ["main"], "sandbox": ["sandbox"], "human_review": ["design", "/deploy/"]}

    def check(self, gh=None, table=None, **change):
        c = ts.cfg()
        c["merge"] = {"proj": {**self.SET, **change}} if table is None else table
        c["spaces"]["proj"]["leads"] = ["a", "b"]
        return le.merge_check(gh or MergeGH(), c, "sensein/proj#1", set(ts.MEMBERS))

    def test_a_clear_result_in_the_sandbox_is_enough(self) -> None:
        got = self.check()
        self.assertTrue(got["agent_may_merge"], got)
        self.assertIn("--match-head-commit " + ts.SHA, le.merge_words(got))

    def test_the_default_is_no(self) -> None:
        for table in ({}, {"proj": {"sandbox": ["sandbox"]}}, {"proj": {"agents": "yes", "sandbox": ["sandbox"]}}):
            got = self.check(table=table)
            self.assertFalse(got["agent_may_merge"])
            self.assertIn("agents do not merge here", got["needs_person"][0])

    def test_each_missing_piece_waits(self) -> None:
        def case(**kw):
            gh = MergeGH()
            for k, v in kw.items():
                setattr(gh, k, v)
            return self.check(gh)
        for kw, word in (({"ci": {}}, "no CI"), ({"ci": {ts.SHA: [{"conclusion": "failure"}]}}, "CI fails"), ({"comments": {}}, "a review"),
                         ({"comments": {1: [ts.comment("me", session="s1", base="sandbox")]}}, "a review"),
                         ({"comments": {1: [ts.comment("a", sha="0" * 40, base="sandbox")]}}, "a review"),
                         ({"comments": {1: [ts.comment("a", "changes", base="sandbox")]}}, "changes asked by a"),
                         ({"threads": [{"isResolved": False}]}, "1 open review thread"),
                         ({"reviews": [{"user": {"login": "b"}, "state": "CHANGES_REQUESTED", "commit_id": ts.SHA}]}, "changes asked by b")):
            got = case(**kw)
            self.assertFalse(got["agent_may_merge"], kw)
            self.assertIn(word, "; ".join(got["waits"]))

    def test_a_person_decides_on_production_labels_paths_and_unlisted_branches(self) -> None:
        gh = MergeGH()
        gh.labels = ["needs-human-review"]
        self.assertFalse(self.check(gh)["agent_may_merge"])
        gh.labels = ["Design"]
        self.assertIn("label `design`", self.check(gh)["needs_person"])
        gh.labels, gh.files = [], ["deploy/x.sh"]
        self.assertIn("it changes /deploy/", self.check(gh)["needs_person"])
        gh.files = [".github/workflows/ci.yml"]
        self.assertFalse(self.check(gh)["agent_may_merge"])
        gh.files = ["x.py"]
        self.assertFalse(self.check(gh, sandbox=[])["agent_may_merge"])
        self.assertEqual(self.check(gh, production=["sandbox"])["target"], "production")

    def test_a_branch_a_workflow_publishes_from_is_production_even_when_listed_as_sandbox(self) -> None:
        gh = MergeGH()
        gh.workflow = "on:\n  push:\n    branches: [sandbox]\njobs:\n  d:\n    steps:\n      - uses: pypa/gh-action-pypi-publish@v1\n"
        self.assertEqual(self.check(gh)["target"], "production")

    def test_a_persons_approval_of_this_commit_by_a_lead_opens_it(self) -> None:
        gh = MergeGH()
        gh.labels = ["needs-human-review"]
        for by, sha, ok in (("a", ts.SHA, True), ("a", "0" * 40, False), ("me", ts.SHA, False), ("zed", ts.SHA, False)):
            gh.reviews = [{"user": {"login": by}, "state": "APPROVED", "commit_id": sha}]
            self.assertEqual(self.check(gh)["agent_may_merge"], ok, (by, sha))

    def test_most_specific_table_and_disagreeing_spaces(self) -> None:
        c = ts.cfg()
        c["spaces"]["twin"] = {"stewards": ["b"], "repos": ["proj"]}
        c["merge"] = {"proj": self.SET, "twin": {"agents": "no"}}
        self.assertEqual(le.merge_policy(c, "sensein/proj", "sandbox")["agents"], "no")
        c["merge"]["sensein/proj"] = self.SET
        self.assertEqual(le.merge_policy(c, "sensein/proj", "sandbox")["agents"], "reviewed")
        c["merge"]["sensein/proj@sandbox"] = {"agents": "no"}
        self.assertEqual(le.merge_policy(c, "sensein/proj", "sandbox")["agents"], "no")


if __name__ == "__main__":
    unittest.main()
