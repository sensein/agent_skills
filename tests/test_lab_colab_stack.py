"""Planned stacks (teamwork piece 6b): the Goal, piece readiness (CI, scan, review from another session), merging into
the integration branch with retargeting first, and the release pass. No network: an in-memory fake."""
from __future__ import annotations

import io
import json
import unittest

import test_lab_colab_people as people  # noqa: E402

colab, sync = people.colab, people.sync
import colab_stack as st  # noqa: E402

SHA = "a" * 40
SHA2 = "b" * 40
MEMBERS = {"me", "a", "b", "kab"}
GOAL_BODY = "Plan.\n\n```stack\nrepo: sensein/proj\nbranch: stack/x\nrelease: main\nlead: a\n```\n"


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


def cfg():
    c = people.pcfg()
    c["spaces"]["proj"]["stewards"] = ["a", "b"]
    return c


def pr(n, base="stack/x", head=None, author="me", sha=SHA, state="open", merged=False, body="<!-- colab-session=s1 -->"):
    return {"number": n, "title": f"piece {n}", "user": {"login": author}, "html_url": f"u{n}", "node_id": f"P{n}",
            "base": {"ref": base}, "head": {"ref": head or f"p{n}", "sha": sha, "repo": {"full_name": "sensein/proj"}}, "state": state,
            "merged_at": "2026-11-29" if merged else None, "body": body, "mergeable": True, "merge_commit_sha": f"m{n}" if merged else None}


def comment(who, verdict="pass", sha=SHA, session="s2", edited=False, bot=False, base="stack/x"):
    tail = f" sha={sha} base={base}" + (f" session={session}" if session else "")
    return {"user": {"login": who, "type": "Bot" if bot else "User"}, "created_at": "2026-11-29T01:00:00Z",
            "updated_at": "2026-11-29T02:00:00Z" if edited else "2026-11-29T01:00:00Z", "html_url": "c",
            "body": f"ok\n\n<!-- colab-piece-review verdict={verdict}{tail} -->"}


class FakeGH:
    def __init__(self):
        self.prs = [pr(1), pr(2, base="p1"), pr(3, merged=True, state="closed", author="b")]
        self.comments = {1: [comment("a")], 2: [comment("a", base="p1")]}
        self.compare = {"commits": [{"sha": "m3"}], "total_commits": 1}
        self.ci = {SHA: [{"conclusion": "success"}]}
        self.patch = "+x = 1"
        self.commits = [{"author": {"login": "me"}, "committer": {"login": "me"}, "parents": [{}]}]
        self.goal = {"user": {"login": "a"}, "title": "Teamwork", "html_url": "g", "type": {"name": "Goal"}, "body": GOAL_BODY, "labels": []}
        self.mutations = []

    def get(self, path, cache=False, conditional=True):
        if path.startswith("/orgs/sensein/members"):
            return [{"login": m} for m in MEMBERS] if "page=1" in path else []
        if path == "/repos/sensein/proj/issues/10":
            return self.goal
        if path.startswith("/repos/sensein/proj/contents/.github/workflows"):
            return []
        if path.startswith("/repos/sensein/proj/pulls?"):
            q = path.split("?", 1)[1]
            base = q.split("base=")[1].split("&")[0]
            state = q.split("state=")[1].split("&")[0]
            return [p for p in self.prs if p["base"]["ref"] == base and (state == "all" or p["state"] == state)] if "page=1" in q else []
        if path.startswith("/repos/sensein/proj/pulls/") and path.endswith("/files?per_page=100&page=1"):
            return [{"filename": "x.py", "patch": self.patch, "changes": 1}]
        if path.startswith("/repos/sensein/proj/pulls/") and "/commits?" in path:
            return self.commits
        if path.startswith("/repos/sensein/proj/pulls/"):
            n = int(path.rsplit("/", 1)[1])
            return next((p for p in self.prs if p["number"] == n), None)
        if "/issues/" in path and "/comments" in path:
            n = int(path.split("/issues/")[1].split("/")[0])
            return self.comments.get(n, []) if "page=1" in path else []
        if "/compare/" in path:
            return self.compare
        if "/check-suites" in path:
            return {"check_suites": [{"app": {"slug": "github-actions"}, "status": "completed"}]}
        if "/check-runs" in path:
            runs = self.ci.get(path.split("/commits/")[1].split("/")[0], [])
            return {"check_runs": runs, "total_count": len(runs)}
        if path.endswith("/status"):
            return {"statuses": []}
        if path.startswith("/repos/sensein/proj"):
            return {"visibility": "private", "default_branch": "main"}
        return None

    def graphql(self, query, variables=None):
        name = query.split("{", 2)[1].split("(")[0].strip()
        self.mutations.append((name, variables))
        if "mergePullRequest" in query:
            return {"mergePullRequest": {"pullRequest": {"number": 1, "merged": True}}}
        if "createPullRequest" in query:
            return {"createPullRequest": {"pullRequest": {"number": 9, "url": "r9", "id": "R9"}}}
        if "repository(owner" in query:
            return {"repository": {"id": "REPO"}}
        if "user(login" in query:
            return {"user": {"id": f"U-{variables['login']}"}}
        return {}


def goal(gh=None):
    return st.goal_of(gh or FakeGH(), cfg(), "sensein/proj#10", MEMBERS)


class StackTests(unittest.TestCase):
    def test_goal_block_lead_and_validation(self) -> None:
        g = goal()
        self.assertEqual((g["repo"], g["branch"], g["release"], g["lead"], g["lead_ok"]), ("sensein/proj", "stack/x", "main", "a", True))
        gh = FakeGH(); gh.goal = {**gh.goal, "user": {"login": "outsider"}}
        with self.assertRaises(ValueError):
            goal(gh)
        gh = FakeGH(); gh.goal = {**gh.goal, "type": None}
        with self.assertRaises(ValueError):
            goal(gh)
        gh.goal["labels"] = [{"name": "goal"}]
        self.assertEqual(goal(gh)["branch"], "stack/x")
        for bad in ("release: stack/x", "repo: other/proj", "branch: ../x"):
            gh = FakeGH(); k = bad.split(":")[0]
            gh.goal["body"] = "\n".join(l if not l.startswith(k + ":") else bad for l in GOAL_BODY.splitlines())
            with self.assertRaises(ValueError, msg=bad):
                goal(gh)

    def test_departed_goal_lead_falls_back_and_blocks_release(self) -> None:
        gh = FakeGH(); gh.goal["body"] = GOAL_BODY.replace("lead: a", "lead: gone")
        g = goal(gh)
        self.assertFalse(g["lead_ok"])
        self.assertEqual(g["stand_in"], ["a", "b"])
        gh.prs = [pr(3, merged=True, state="closed", author="me")]
        gh.comments[3] = [comment("a")]
        with self.assertRaises(ValueError) as e:
            st.open_release(gh, cfg(), g, MEMBERS)
        self.assertIn("goal lead", str(e.exception))

    def test_ready_needs_ci_scan_and_review_from_another_session(self) -> None:
        gh = FakeGH()
        rows = {r["number"]: r for r in st.pieces(gh, cfg(), goal(gh), MEMBERS)}
        self.assertTrue(rows[1]["ready"])
        self.assertFalse(rows[2]["ready"])
        self.assertIn("stacked on p1", rows[2]["waits"][0])
        self.assertEqual(rows[3]["state"], "merged")
        cases = [
            ("ci none", lambda g: g.ci.clear(), "no CI ran"),
            ("ci pending", lambda g: g.ci.__setitem__(SHA, [{"conclusion": None, "status": "in_progress"}]), "CI is running"),
            ("secret", lambda g: setattr(g, "patch", "+token = ghp_" + "A" * 36), "scan: hits"),
            ("binary", lambda g: setattr(g, "patch", None), "scan: unscanned"),
            ("own session", lambda g: g.comments.__setitem__(1, [comment("me", session="s1")]), "agent review"),
            ("no session", lambda g: g.comments.__setitem__(1, [comment("me", session=None)]), "agent review"),
            ("old sha", lambda g: g.comments.__setitem__(1, [comment("a", sha=SHA2)]), "agent review"),
            ("edited", lambda g: g.comments.__setitem__(1, [comment("a", edited=True)]), "agent review"),
            ("bot", lambda g: g.comments.__setitem__(1, [comment("ci", bot=True)]), "agent review"),
            ("outsider", lambda g: g.comments.__setitem__(1, [comment("stranger")]), "agent review"),
            ("changes", lambda g: g.comments.__setitem__(1, [comment("a", verdict="changes")]), "changes asked by a"),
        ]
        for name, change, expect in cases:
            gh = FakeGH(); change(gh)
            r = {x["number"]: x for x in st.pieces(gh, cfg(), goal(gh), MEMBERS)}[1]
            self.assertFalse(r["ready"], name)
            self.assertTrue(any(expect in w for w in r["waits"]), (name, r["waits"]))
        gh = FakeGH(); gh.comments[1] = [comment("me", session="s9")]  # the author's agent in another session
        self.assertTrue({x["number"]: x for x in st.pieces(gh, cfg(), goal(gh), MEMBERS)}[1]["ready"])

    def test_release_path_integration_branch_is_refused(self) -> None:
        gh = FakeGH()
        gh.goal["body"] = GOAL_BODY.replace("branch: stack/x", "branch: master")
        with self.assertRaises(ValueError) as e:
            goal(gh)
        self.assertIn("release path", str(e.exception))

    def test_merge_then_retarget_children_and_dry_run_merges_nothing(self) -> None:
        gh = FakeGH()
        dry = st.merge_ready(gh, cfg(), goal(gh), MEMBERS)
        self.assertEqual(dry["would_merge"], [{"number": 1, "retarget": [2]}])
        self.assertFalse([m for m in gh.mutations if m[0] in ("mergePullRequest", "updatePullRequest")])
        res = st.merge_ready(gh, cfg(), goal(gh), MEMBERS, act=True)
        names = [m[0] for m in gh.mutations]
        self.assertLess(names.index("mergePullRequest"), names.index("updatePullRequest"))
        self.assertEqual(dict(gh.mutations)["mergePullRequest"], {"id": "P1", "sha": SHA})
        self.assertTrue(res["merged"][0]["merged"])

    def test_release_pass_excludes_authors_and_waits_for_open_pieces(self) -> None:
        gh = FakeGH()
        s = st.release_summary(gh, cfg(), goal(gh), MEMBERS)
        self.assertEqual((s["approvers"], s["open"]), (["a"], [1, 2]))  # b authored #3
        gh.compare = {"commits": [{"sha": "m3"}, {"sha": "direct"}], "total_commits": 2}
        self.assertTrue(any("from no reviewed piece" in b for b in st.release_summary(gh, cfg(), goal(gh), MEMBERS)["blockers"]))
        gh.compare = {"commits": [{"sha": "m3"}], "total_commits": 1}
        self.assertEqual(st.release_summary(gh, cfg(), goal(gh), MEMBERS - {"a"})["approvers"], [])  # departed lead
        gh.compare = None
        self.assertTrue(any("couldn't be compared" in b for b in st.release_summary(gh, cfg(), goal(gh), MEMBERS)["blockers"]))
        gh.compare = {"commits": [{"sha": "m3"}], "total_commits": 1}
        with self.assertRaises(ValueError):
            st.open_release(gh, cfg(), goal(gh), MEMBERS)
        gh.prs = [pr(3, merged=True, state="closed", author="b")]
        gh.comments[3] = []
        self.assertTrue(any("without a passing piece review" in b for b in st.release_summary(gh, cfg(), goal(gh), MEMBERS)["blockers"]))
        gh.comments[3] = [comment("a", verdict="changes")]
        self.assertTrue(any("without a passing piece review" in b for b in st.release_summary(gh, cfg(), goal(gh), MEMBERS)["blockers"]))
        gh.comments[3] = [comment("a")]
        res = st.open_release(gh, cfg(), goal(gh), MEMBERS)
        self.assertEqual((res["release_pr"], res["requested"]), ("r9", ["a"]))
        self.assertEqual(dict(gh.mutations)["requestReviews"], {"id": "R9", "users": ["U-a"]})

    def test_review_bound_to_base_failures_dont_stop_others_and_fork_heads_arent_parents(self) -> None:
        gh = FakeGH()
        gh.prs[1]["base"]["ref"] = "stack/x"            # #2 retargeted by hand: its review was against p1
        r2 = {x["number"]: x for x in st.pieces(gh, cfg(), goal(gh), MEMBERS)}[2]
        self.assertTrue(any("given against base p1" in i["why"] for i in r2["ignored_reviews"]))
        self.assertFalse(r2["ready"])
        gh = FakeGH()
        gh.prs.append(pr(4))
        gh.comments[4] = [comment("a")]
        def boom(query, variables=None, _orig=gh.graphql):
            if "mergePullRequest" in query and variables["id"] == "P1":
                raise RuntimeError("head moved")
            return _orig(query, variables)
        gh.graphql = boom
        res = st.merge_ready(gh, cfg(), goal(gh), MEMBERS, act=True)
        self.assertEqual(([f["number"] for f in res["failed"]], [m["number"] for m in res["merged"]]), ([1], [4]))
        self.assertFalse([m for m in gh.mutations if m[0] == "updatePullRequest"])  # #2 not retargeted: #1 failed
        gh = FakeGH()
        gh.prs[0]["head"] = {"ref": "main", "sha": SHA, "repo": {"full_name": "fork/proj"}}
        gh.prs.append(pr(5, base="main"))
        self.assertNotIn(5, [x["number"] for x in st.pieces(gh, cfg(), goal(gh), MEMBERS)])

    def test_ci_needs_all_pages_suites_and_named_checks(self) -> None:
        gh = FakeGH()
        gh.ci[SHA] = []
        self.assertEqual(st._ci(gh, cfg(), "sensein/proj", SHA), "none")
        gh.ci[SHA] = [{"name": "tests", "conclusion": "success"}]
        c = cfg(); c["stack"] = {"required_checks": ["tests", "lint"]}
        self.assertEqual(st._ci(gh, c, "sensein/proj", SHA), "pending")
        gh.ci[SHA].append({"name": "lint", "conclusion": "failure"})
        self.assertEqual(st._ci(gh, c, "sensein/proj", SHA), "fail")
        c["stack"]["required_checks"] = ["tests"]
        self.assertEqual(st._ci(gh, c, "sensein/proj", SHA), "pass")

    def test_cli_review_posts_marker_for_head_sha(self) -> None:
        gh = FakeGH()
        out, err = io.StringIO(), io.StringIO()
        moved = type("A", (), {"pr": "sensein/proj#1", "verdict": "pass", "reason": "ok", "session": "s7", "sha": SHA2[:10], "base": None})()
        self.assertEqual(colab.cmd_stack(cfg(), "review", moved, client=(sync, gh), login="a", out=out, err=err), 2)
        self.assertIn("not the commit you reviewed", err.getvalue())
        args = type("A", (), {"pr": "sensein/proj#1", "verdict": "pass", "reason": "tests and diff checked", "session": "s7",
                              "sha": SHA[:12], "base": "stack/x"})()
        self.assertEqual(colab.cmd_stack(cfg(), "review", args, client=(sync, gh), login="a", out=out, err=err), 0, err.getvalue())
        body = dict(gh.mutations)["addComment"]["body"]
        self.assertTrue(st.PIECE_MARK.search(body))
        self.assertIn(f"sha={SHA} base=stack/x session=s7", body)
        self.assertEqual(colab.cmd_stack(cfg(), "review", args, client=(sync, gh), login="stranger", out=out, err=err), 2)
        out = io.StringIO()
        self.assertEqual(colab.cmd_stack(cfg(), "status", type("A", (), {"goal": "sensein/proj#10", "text": True})(),
                                         client=(sync, gh), login="a", out=out, err=err), 0)
        self.assertIn("#1 piece 1 (me): ready to merge", out.getvalue())
        with self.assertRaises(ValueError):
            st.review_body("pass", SHA, " ", None)
        json.dumps(st.merge_ready(gh, cfg(), goal(gh), MEMBERS))
