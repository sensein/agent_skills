"""The teamwork verbs (pick, report, post, vote, inbox, brief): thin layers that write ordinary GitHub records."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

import test_lab_colab_people as people  # noqa: E402
import test_lab_colab_knowledge as tk  # noqa: E402

colab, sync = people.colab, people.sync
import colab_verbs as cv  # noqa: E402

SHA = "a" * 40


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


class GH(tk.FakeGH):
    def __init__(self):
        super().__init__()
        self.posts = []

    def get(self, path, cache=False, conditional=True):
        if path.startswith("/repos/sensein/proj/issues/7"):
            return {"node_id": "I7", "html_url": "https://github.com/sensein/proj/issues/7"}
        if path.startswith("/repos/sensein/proj/pulls/9"):
            return {"node_id": "P9", "head": {"sha": SHA}, "base": {"ref": "stack/x"}}
        return super().get(path, cache, conditional)

    def graphql(self, query, variables=None):
        variables = variables or {}
        if "addComment" in query or "addAssigneesToAssignable" in query or "createIssue" in query:
            self.posts.append((query.split("(", 2)[1].split("{")[-1].strip(), variables))
            if "createIssue" in query:
                return {"createIssue": {"issue": {"number": 11, "url": "u11"}}}
            return {}
        if "user(login" in query:
            return {"user": {"id": "U-" + variables["login"]}}
        if "repository(owner: $owner, name: $name) { id }" in query:
            return {"repository": {"id": "R-proj"}}
        if "discussion(number" in query:
            return {"repository": {"discussion": None}}
        return super().graphql(query, variables)


class VerbTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wt = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.wt)], check=True)
        orig = colab.lease_refusal
        colab.lease_refusal = lambda *a, **k: None  # the security gate itself is tested elsewhere
        self.addCleanup(lambda: setattr(colab, "lease_refusal", orig))

    def test_pick_says_so_holds_assigns_and_remembers_then_report_releases(self) -> None:
        gh = GH()
        res = cv.pick(tk.cfg(), "sensein/proj#7", gh, "me", worktree=self.wt)
        self.assertEqual(res["picked"], "sensein/proj#7")
        bodies = [v.get("body", "") for _, v in gh.posts if "body" in v]
        self.assertIn("Picking this up (me's agent)", bodies[0])
        self.assertIn("colab-lease user=me", bodies[0])
        self.assertTrue(any("users" in v for _, v in gh.posts))                  # assigned
        self.assertEqual((self.wt / ".git" / "colab-claim").read_text().strip(), "sensein/proj#7")
        with self.assertRaises(ValueError):
            cv.pick(tk.cfg(), None, gh, "me", worktree=self.wt)                   # already on one: report first
        out = cv.report(tk.cfg(), None, "results: 3 of 3 checks pass", gh, "me", worktree=self.wt)
        self.assertEqual(out["reported"], "sensein/proj#7")
        self.assertIn("**Done** (me's agent)", gh.posts[-1][1]["body"])
        self.assertFalse((self.wt / ".git" / "colab-claim").exists())

    def test_report_handoff_and_scan(self) -> None:
        gh = GH()
        cv.report(tk.cfg(), "sensein/proj#7", "did A; next B", gh, "me", handoff=True, worktree=self.wt)
        self.assertIn("Handoff (not finished)", gh.posts[-1][1]["body"])
        with self.assertRaises(ValueError):
            cv.report(tk.cfg(), "sensein/proj#7", "token ghp_" + "A" * 36, gh, "me", worktree=self.wt)

    def test_post_task_and_idea_needs_a_category(self) -> None:
        gh = GH()
        res = cv.post(tk.cfg(), "task", "Profile the triage stack", "steps...", gh, "me", repo="proj")
        self.assertEqual(res["task"]["number"], 11)
        with self.assertRaises(ValueError) as e:
            cv.post(tk.cfg(), "idea", "x", "y", gh, "me", repo="proj")
        self.assertIn("discussions/categories/new", str(e.exception))

    def test_vote_on_a_stack_piece_needs_the_commit_and_a_knowledge_vote_routes(self) -> None:
        gh = GH()
        with self.assertRaises(ValueError):
            cv.vote(tk.cfg(), "sensein/proj#9", "pass", "ok", gh, "me", tk.MEMBERS, sha="b" * 7)
        cv.vote(tk.cfg(), "sensein/proj#9", "pass", "tests and diff", gh, "me", tk.MEMBERS, sha=SHA[:8])
        self.assertIn(f"sha={SHA} base=stack/x", gh.posts[-1][1]["body"])
        with self.assertRaises(ValueError):
            cv.vote(tk.cfg(), "sensein/proj#9", "maybe", "x", gh, "me", tk.MEMBERS)

    def test_pick_refuses_what_the_gate_refuses(self) -> None:
        colab.lease_refusal = lambda *a, **k: "flagged"
        with self.assertRaises(ValueError):
            cv.pick(tk.cfg(), "sensein/proj#7", GH(), "me", worktree=self.wt)

    def test_help_lists_only_the_verbs(self) -> None:
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
            colab.main(["-h"])
        head = buf.getvalue().split("options:")[0]
        self.assertIn("{setup,inbox,pick,report,post,vote,brief,plan,apply,scan,stack}", head)
        self.assertNotIn("  unblock ", head)
