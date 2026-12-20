"""Session heartbeats: claims kept per session (not per cwd), progress from git and GitHub metadata, waits, and hold
states (active, waiting, stopped, released) shown in next, inbox and on the item."""
from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import test_lab_colab_people as people  # noqa: E402
import test_lab_colab_verbs as tv  # noqa: E402

colab, sync = people.colab, people.sync
import colab_claims as cc  # noqa: E402
import colab_verbs as cv  # noqa: E402

T0 = datetime(2026, 12, 20, 12, tzinfo=timezone.utc)


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


def git(cwd, *args) -> str:
    env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t",
           "GIT_COMMITTER_EMAIL": "t@example.org"}
    return subprocess.run(["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True, env=env).stdout


def make_repo(root: Path, name: str, remote_url: str | None = None) -> Path:
    """A clone of a bare remote, branch `feat` pushed with one commit, then one more commit and one dirty file."""
    bare = root / f"{name}.git"
    git(root, "init", "-q", "--bare", str(bare))
    wt = root / name
    git(root, "clone", "-q", str(bare), str(wt))
    git(wt, "checkout", "-q", "-b", "feat")
    (wt / "a.txt").write_text("1\n")
    git(wt, "add", "a.txt")
    git(wt, "commit", "-q", "-m", "one")
    git(wt, "push", "-q", "-u", "origin", "feat")
    (wt / "a.txt").write_text("2\n")
    git(wt, "commit", "-q", "-am", "two")
    (wt / "b.txt").write_text("new\n")
    if remote_url:
        git(wt, "remote", "set-url", "origin", remote_url)
    return wt


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        patch = mock.patch.dict(os.environ, {"XDG_CACHE_HOME": str(self.root / "cache"),
                                             "XDG_STATE_HOME": str(self.root / "state")})
        patch.start()
        self.addCleanup(patch.stop)
        self.cfg = colab.load_config()
        self.cfg["sessions"]["issue"] = 7
        self.sent = []
        self.leases = {}  # item -> lease comment
        self.recent = []  # what recent_comments reads on an item

    visibility = {"sensein/proj": "private", "sensein/a": "private", "sensein/b": "private",
                  "sensein/lab-colab": "private"}

    def gh_json(self, args):
        if args == ["api", "user"]:
            return {"login": "me"}
        if len(args) == 2 and args[0] == "api" and args[1].startswith("repos/") and args[1].count("/") == 2:
            vis = self.visibility.get(args[1][6:].lower())
            return {"visibility": vis} if vis else None
        if args[:2] == ["pr", "list"]:
            return [{"number": 5, "isDraft": False, "reviewDecision": "REVIEW_REQUIRED",
                     "reviewRequests": [{"login": "kab"}],
                     "statusCheckRollup": [{"status": "COMPLETED", "conclusion": "SUCCESS"}]}]
        return []

    def own_comment(self, path, marker, match, author=None, **kw):
        if marker is colab.LEASE:
            for item, c in self.leases.items():
                repo, n = item.split("#")
                m = marker.search(c["body"])
                if path == f"repos/{repo}/issues/{n}" and m and match(m):
                    return c
        return None

    def send(self, method, path, body):
        self.sent.append((method, path, body))
        for c in self.leases.values():
            if path.endswith(f"/comments/{c['id']}"):
                c["body"] = body["body"]
        return {"id": 99}

    def beat(self, stdin: dict | None = None, **kw):
        with mock.patch.object(colab, "_gh_json", side_effect=self.gh_json), \
                mock.patch.object(colab, "_gh_send", side_effect=self.send), \
                mock.patch.object(colab, "_own_comment", side_effect=self.own_comment), \
                mock.patch.object(colab, "gate_status", return_value={"state": "ok", "reason": ""}), \
                mock.patch.object(colab, "_running_jobs", side_effect=lambda ids: set(ids)), \
                mock.patch.object(colab, "slurm_end", return_value=None), \
                mock.patch.object(colab, "recent_comments", side_effect=lambda *a, **k: self.recent), \
                mock.patch("sys.stdin", io.StringIO(json.dumps(stdin or {}))):
            return colab.cmd_beat(self.cfg, kw.pop("session", None), kw.pop("item", None), kw.pop("job", None),
                                  stdin is not None, False, **kw)

    def session_body(self) -> str:
        return [b["body"] for m, p, b in self.sent if "/issues/7" in p or "lab-colab/issues/comments" in p][-1]


class ClaimRegistryTests(Base):
    def test_beat_from_another_cwd_renews_the_hold(self) -> None:
        wt = make_repo(self.root, "proj", "https://github.com/sensein/proj.git")
        cc.add_claim("S1", "sensein/proj#3", wt, T0)
        self.leases["sensein/proj#3"] = {"id": 31, "body": "Picking this up (me's agent).\n\n" + colab.compose_lease("me", 0.75, T0)}
        elsewhere = self.root / "elsewhere"
        elsewhere.mkdir()
        self.assertEqual(self.beat({"session_id": "S1", "cwd": str(elsewhere)}, now=T0 + timedelta(minutes=30)), 0)
        lease = self.leases["sensein/proj#3"]["body"]
        self.assertIn("until=2026-12-20T13:15:00Z", lease)  # renewed: 45 minutes from this beat
        self.assertIn("<!-- colab-status -->", lease)
        self.assertIn("PR sensein/proj#5 (CI passing; review requested from @kab)", lease)
        self.assertEqual(len(colab.LEASE.findall(lease)), 1)
        body = self.session_body()
        self.assertIn("Working on sensein/proj#3: in review", body)
        self.assertNotIn(str(self.root), body)  # worktree paths are never posted
        [s] = colab.parse_sessions([{"id": 1, "body": body}])
        self.assertEqual(s["items"], ["sensein/proj#3"])
        self.assertEqual(s["progress"][0]["lease_until"], "2026-12-20T13:15:00Z")
        self.assertEqual((s["progress"][0]["ahead"], s["progress"][0]["dirty"]), (1, 1))

    def test_several_worktrees_in_one_session(self) -> None:
        a = make_repo(self.root, "a", "git@github.com:sensein/a.git")
        b = make_repo(self.root, "b", "git@github.com:sensein/b.git")
        cc.add_claim("S2", "sensein/a#1", a, T0)
        cc.add_claim("S2", "sensein/b#2", b, T0)
        for i, item in enumerate(("sensein/a#1", "sensein/b#2")):
            self.leases[item] = {"id": 40 + i, "body": colab.compose_lease("me", 0.75, T0)}
        self.beat({"session_id": "S2", "cwd": str(self.root)}, now=T0 + timedelta(minutes=5))
        patched = {p for m, p, _ in self.sent if m == "PATCH"}
        self.assertTrue({"repos/sensein/a/issues/comments/40", "repos/sensein/b/issues/comments/41"} <= patched)
        [s] = colab.parse_sessions([{"id": 1, "body": self.session_body()}])
        self.assertEqual(sorted(s["items"]), ["sensein/a#1", "sensein/b#2"])
        self.assertEqual(s["item"], s["items"][0])  # older readers see the first one

    def test_pick_records_the_session_and_worktree_and_report_releases(self) -> None:
        wt = self.root / "wt"
        subprocess.run(["git", "init", "-q", str(wt)], check=True)
        stubs = {"lease_refusal": lambda *a, **k: None, "_gh_json": lambda args: [],
                 "recent_comments": lambda path, gh=None: [],
                 "_own_comment": lambda *a, **k: None, "_gh_send": lambda *a: {"id": 1}}
        with mock.patch.multiple(colab, **stubs), mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "S3"}):
            gh = tv.GH()
            res = cv.pick(tv.tk.cfg(), "sensein/proj#7", gh, "me", worktree=wt)
            self.assertEqual(res["session"], "S3")
            [claim] = cc.load("S3")["claims"]
            self.assertEqual((claim["item"], Path(claim["worktree"]).resolve()), ("sensein/proj#7", wt.resolve()))
            with self.assertRaises(ValueError):  # this session is already on one: no second auto-pick
                cv.pick(tv.tk.cfg(), None, gh, "me", worktree=self.root)
            with mock.patch.object(colab, "cmd_beat") as beat:
                cv.report(tv.tk.cfg(), None, "done", gh, "me", worktree=self.root)  # found through the session
            self.assertEqual(beat.call_args.args[1], "S3")
            self.assertTrue(beat.call_args.kwargs["force"])
        data = cc.load("S3")
        self.assertEqual(data["claims"], [])
        self.assertEqual([r["item"] for r in data["released"]], ["sensein/proj#7"])

    def test_report_posts_released_to_the_session_comment(self) -> None:
        cc.add_claim("S4", "sensein/proj#3", None, T0)
        self.leases["sensein/proj#3"] = {"id": 32, "body": colab.compose_lease("me", 0.75, T0)}
        self.beat(session="S4", now=T0)
        colab_now = T0 + timedelta(minutes=1)
        with mock.patch.object(colab, "_gh_json", side_effect=self.gh_json), \
                mock.patch.object(colab, "_gh_send", side_effect=self.send), \
                mock.patch.object(colab, "_own_comment", side_effect=self.own_comment):
            self.assertEqual(colab.announce_release(self.cfg, "sensein/proj#3", now=colab_now), ["S4"])
        body = self.session_body()
        self.assertIn("Released sensein/proj#3 at 2026-12-20T12:01:00Z.", body)
        [s] = colab.parse_sessions([{"id": 1, "body": body}])
        self.assertEqual(s["items"], [])
        [h] = cc.hold_states(s, colab_now + timedelta(hours=3), 60, set())
        self.assertEqual(h["state"], "released")

    def test_released_block_replaces_the_status_on_the_item(self) -> None:
        body = cc.with_status("Picking this up.\n\n" + colab.compose_lease("me", 1, T0),
                              cc.status_block({"stage": "pushed"}, T0, [], T0 + timedelta(minutes=45)), colab.LEASE)
        body = cc.with_status(body, cc.released_block(T0), colab.LEASE)
        self.assertEqual(body.count("<!-- colab-status"), 1)
        self.assertTrue(cc.is_released(body))
        self.assertIn("hold released at", body)
        self.assertTrue(body.startswith("Picking this up."))
        self.assertFalse(colab.injection_scan(body, self.cfg, model=False)["flag"])


class ProgressTests(Base):
    def test_progress_from_a_temp_repo(self) -> None:
        wt = make_repo(self.root, "p")
        p = cc.git_progress(str(wt))
        self.assertEqual((p["branch"], p["upstream_branch"], p["ahead"], p["behind"], p["dirty"]), ("feat", "feat", 1, 0, 1))
        self.assertIn("pushed_at", p)
        self.assertIsNone(p["repo"])  # not a GitHub remote: no PR lookup
        self.assertEqual(cc.stage(p), "partly pushed")
        git(wt, "checkout", "-q", "-b", "local-only")
        p = cc.git_progress(str(wt))
        self.assertIsNone(p["upstream_branch"])
        self.assertEqual(p["ahead"], 1)  # the one commit on no remote
        self.assertEqual(cc.git_progress(str(self.root / "gone")), {"worktree": "missing"})

    def test_pr_ci_and_review(self) -> None:
        rows = lambda rollup, **kw: lambda args: [{"number": 9, "reviewRequests": [], "statusCheckRollup": rollup, **kw}]  # noqa: E731
        self.assertEqual(cc.pr_progress("o/r", "b", rows([{"status": "IN_PROGRESS"}]))["ci"], "running")
        self.assertEqual(cc.pr_progress("o/r", "b", rows([{"status": "COMPLETED", "conclusion": "FAILURE"}]))["ci"], "failing")
        self.assertEqual(cc.pr_progress("o/r", "b", rows([{"state": "SUCCESS"}]))["ci"], "passing")
        self.assertIsNone(cc.pr_progress("o/r", "b", rows([]))["ci"])
        p = cc.pr_progress("o/r", "b", rows([], reviewDecision="APPROVED"))
        self.assertEqual(cc.stage(p), "approved")
        self.assertEqual(cc.pr_progress("o/r", "b", lambda a: None), {})

    def test_a_branch_the_scan_flags_is_not_shown(self) -> None:
        wt = make_repo(self.root, "q")
        p = cc.progress(str(wt), gh_json=lambda a: [], safe=lambda text: False)
        self.assertTrue(p["branch_hidden"])
        self.assertNotIn("branch", cc.public(p))


class WaitTests(Base):
    def test_wait_persists_across_hook_beats_and_clears(self) -> None:
        self.assertEqual(self.beat(session="S5", waits=["job:123", "review:@kab"], now=T0), 0)
        self.assertEqual(cc.load("S5")["waiting"], ["job:123", "review:kab"])
        body = self.session_body()
        self.assertIn("Waiting on Slurm job 123; review by @kab.", body)
        self.assertIn("job=123", body)  # the old marker still carries the job
        self.sent.clear()
        self.beat({"session_id": "S5", "cwd": str(self.root)}, now=T0 + timedelta(minutes=11))  # a plain hook beat
        self.assertIn("Waiting on Slurm job 123", self.session_body())
        self.beat(session="S5", job="456", now=T0 + timedelta(minutes=12))  # --job replaces the earlier job
        self.assertEqual(cc.load("S5")["waiting"], ["review:kab", "job:456"])
        self.beat(session="S5", clear_wait=True, now=T0 + timedelta(minutes=13))
        self.assertEqual(cc.load("S5")["waiting"], [])

    def test_bad_waits_are_refused(self) -> None:
        self.assertIsNone(cc.parse_wait("note:anything at all"))
        self.assertIsNone(cc.parse_wait("job:12; rm"))
        self.assertEqual(cc.parse_wait("pr:sensein/proj#4"), ("pr", "sensein/proj#4"))
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.assertEqual(colab.main(["beat", "--session", "x", "--wait", "free text"]), 2)
        self.assertIn("--wait takes", err.getvalue())

    def test_waiting_state_when_beats_stop_but_the_hold_is_live(self) -> None:
        body = colab.session_comment("w", "me", T0, None, "o/r#1", progress=[{"item": "o/r#1", "lease_until": "2026-12-20T15:00:00Z"}],
                                     waiting=["ci:42"])
        [s] = colab.parse_sessions([{"id": 1, "body": body}])
        self.assertEqual(colab.session_state(s, T0 + timedelta(hours=2), 60, set()), "waiting")
        self.assertEqual(colab.session_state(s, T0 + timedelta(hours=4), 60, set()), "stale")


class HoldStateTests(Base):
    def comments(self):
        def c(sid, user, beat, **kw):
            return {"id": len(sid), "user": {"login": user}, "body": colab.session_comment(sid, user, beat, None, None, **kw)}
        return [
            c("act", "me", T0 - timedelta(minutes=5), progress=[{"item": "o/r#1", "stage": "pushed", "lease_until": "2026-12-20T12:40:00Z"}]),
            c("held", "kab", T0 - timedelta(hours=2), progress=[{"item": "o/r#2", "stage": "uncommitted", "dirty": 3,
                                                                  "lease_until": "2026-12-20T12:30:00Z"}]),
            c("gone", "kab", T0 - timedelta(hours=5), progress=[{"item": "o/r#3", "lease_until": "2026-12-20T07:45:00Z"}]),
            c("done", "ann", T0 - timedelta(hours=5), progress=[], released=[{"item": "o/r#4", "at": "2026-12-20T07:00:00Z"}]),
            {"id": 9, "user": {"login": "mallory"}, "body": colab.session_comment("fake", "kab", T0, None, "o/r#9")},
            {"id": 11, "body": colab.session_comment("noauthor", "kab", T0, None, "o/r#8")},
            {"id": 10, "user": {"login": "old"}, "body": colab.compose_session("legacy", "old", T0 - timedelta(hours=3), "77", "o/r#5")},
        ]

    def read(self):
        cfg = {"org": {"name": "sensein", "meta_repo": "lab-colab"}, "sessions": {"issue": 4, "stale_minutes": 60}}
        rows = self.comments()
        return colab.read_sessions(cfg, gh=lambda a: rows if "page=1" in a[1] else [], now_t=T0, jobs=lambda ids: set())

    def test_states_at_read_time(self) -> None:
        read = self.read()
        states = {h["item"]: (h["state"], h["note"]) for h in read["holds"]}
        self.assertEqual(states["o/r#1"], ("active", None))
        self.assertEqual(states["o/r#2"], ("stale", "stopped; hold lapses at 2026-12-20T12:30:00Z"))
        self.assertEqual(states["o/r#3"], ("stale", "stopped; hold expired without a release"))
        self.assertEqual(states["o/r#4"][0], "released")
        self.assertEqual(states["o/r#5"], ("stale", "stopped"))
        self.assertNotIn("o/r#9", states)  # a marker in someone else's comment is ignored
        self.assertNotIn("o/r#8", states)  # and one whose author is unknown
        self.assertEqual(read["counts"], {"active": 1, "waiting": 0, "stale": 4})
        lines = colab.hold_notes(read["holds"], "kab")
        self.assertTrue(lines[0].startswith("@kab o/r#3: STOPPED") or lines[0].startswith("@kab o/r#2: STOPPED"))
        self.assertTrue(any("@ann o/r#4: released (released at 2026-12-20T07:00:00Z)" in x for x in lines))
        self.assertTrue(any("3 uncommitted file(s)" in x for x in lines))

    def test_next_and_inbox_show_holds(self) -> None:
        read = self.read()
        err = io.StringIO()
        with mock.patch.object(colab, "_project_items", return_value=[]), \
                mock.patch.object(colab, "auto_sync"), \
                mock.patch.object(colab, "read_sessions", return_value=read), \
                mock.patch.object(colab, "cmd_inbox", return_value={}), \
                mock.patch.object(colab, "_gh_json", return_value={"login": "me"}), mock.patch("sys.stdout", io.StringIO()):
            colab.cmd_next(people.pcfg(), None, 5, me=True, login_fn=lambda: "me", err=err)
        text = err.getvalue()
        self.assertIn("hold: @me o/r#1: active", text)
        self.assertIn("STOPPED (stopped; hold expired without a release)", text)
        self.assertIn("released", text)
        out = io.StringIO()
        with mock.patch.object(colab, "read_sessions", return_value=read):
            colab.cmd_inbox(people.pcfg(), client=(sync, people.FakeSyncGH()), login="me", out=out, err=io.StringIO(),
                            now_t=people.NOW, no_sync=True, peek=True)
        holds = json.loads(out.getvalue())["holds"]
        self.assertEqual({h["state"] for h in holds}, {"active", "stale", "released"})
        out = io.StringIO()
        with mock.patch.object(colab, "read_sessions", return_value=read):
            colab.cmd_inbox(people.pcfg(), client=(sync, people.FakeSyncGH()), login="me", out=out, err=io.StringIO(),
                            now_t=people.NOW, no_sync=True, peek=True, view="digest")
        self.assertIn("## Holds", out.getvalue())


class BackCompatTests(Base):
    def test_old_comment_and_old_claim_file(self) -> None:
        old = colab.compose_session("legacy", "me", T0, "88", "sensein/p#4")
        [s] = colab.parse_sessions([{"id": 1, "body": "Session `legacy` of @me.\n\n" + old}])
        self.assertEqual((s["items"], s["waiting"], s["released"]), (["sensein/p#4"], ["job:88"], []))
        # a new comment still matches the old marker regex exactly
        new = colab.session_comment("n", "me", T0, "88", "sensein/p#4", progress=[{"item": "sensein/p#4", "stage": "pushed"}])
        self.assertEqual(colab.SESSION.search(new)["item"], "sensein/p#4")
        # a colab-claim file in the hook's cwd is still honoured, and adopted for later beats from anywhere
        wt = self.root / "legacy"
        subprocess.run(["git", "init", "-q", str(wt)], check=True)
        (wt / ".git" / "colab-claim").write_text("sensein/p#4\n")
        self.leases["sensein/p#4"] = {"id": 50, "body": colab.compose_lease("me", 0.75, T0)}
        self.beat({"session_id": "S6", "cwd": str(wt)}, now=T0)
        self.assertIn("until=2026-12-20T12:45:00Z", self.leases["sensein/p#4"]["body"])
        self.assertEqual([c["item"] for c in cc.load("S6")["claims"]], ["sensein/p#4"])

    def test_no_claim_stays_quiet(self) -> None:
        with mock.patch.object(colab, "_gh_json", side_effect=AssertionError("network")), \
                mock.patch.object(colab, "_gh_send", side_effect=AssertionError("write")), \
                mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "quiet", "cwd": str(self.root)}))):
            self.assertEqual(colab.cmd_beat(self.cfg, None, None, None, True, False), 0)
        self.assertFalse(cc._path("quiet").exists())

    def test_someone_elses_hold_after_ours_lapsed_drops_the_claim(self) -> None:
        cc.add_claim("S7", "sensein/p#8", None, T0)
        self.leases["sensein/p#8"] = {"id": 60, "body": colab.compose_lease("me", 0.75, T0 - timedelta(hours=3))}
        other = [{"body": colab.compose_lease("kab", 1, T0), "user": {"login": "kab"}}]
        self.recent = other
        with mock.patch("sys.stderr", io.StringIO()):
            self.beat(session="S7", now=T0)
        self.assertEqual(cc.load("S7")["claims"], [])
        self.assertFalse(any(p.endswith("/comments/60") for _, p, _ in self.sent))


class TierTests(Base):
    def test_a_private_worktree_shows_the_stage_only_on_a_public_item(self) -> None:
        wt = make_repo(self.root, "private", "https://github.com/sensein/sailsprep.git")
        self.visibility.update({"sensein/sailsprep": "private", "sensein/site": "public"})
        cc.add_claim("T1", "sensein/site#2", wt, T0)
        self.leases["sensein/site#2"] = {"id": 70, "body": colab.compose_lease("me", 0.75, T0)}
        self.beat({"session_id": "T1", "cwd": str(self.root)}, now=T0)
        lease = self.leases["sensein/site#2"]["body"]
        self.assertIn("**Status** (updated by the session's heartbeat at 2026-12-20T12:00:00Z): in review.", lease)
        for leak in ("feat", "sailsprep", "#5", "kab", "CI"):
            self.assertNotIn(leak, lease)
        # the lab-tier Session activity issue may show it: the private repo is lab tier too
        self.assertIn("PR sensein/sailsprep#5", self.session_body())

    def test_restricted_or_unknown_source_gives_the_stage_only_in_session_activity(self) -> None:
        wt = make_repo(self.root, "secret", "https://github.com/sensein/restricted-data.git")
        self.cfg.setdefault("tiers", {})["restricted"] = ["restricted-data"]
        self.visibility["sensein/restricted-data"] = "private"
        cc.add_claim("T2", "sensein/restricted-data#4", wt, T0)
        self.leases["sensein/restricted-data#4"] = {"id": 71, "body": colab.compose_lease("me", 0.75, T0)}
        self.beat({"session_id": "T2", "cwd": str(self.root)}, now=T0)
        self.assertIn("PR sensein/restricted-data#5", self.leases["sensein/restricted-data#4"]["body"])  # same repo
        [s] = colab.parse_sessions([{"id": 1, "body": self.session_body()}])
        self.assertEqual(set(s["progress"][0]), {"item", "stage", "lease_until"})
        self.assertNotIn("feat", self.session_body())


class ReleaseStaysReleasedTests(Base):
    def test_a_later_beat_never_revives_a_released_hold(self) -> None:
        wt = self.root / "wt"
        subprocess.run(["git", "init", "-q", str(wt)], check=True)
        (wt / ".git" / "colab-claim").write_text("sensein/proj#3\n")
        cc.add_claim("R1", "sensein/proj#3", wt, T0)
        released = cc.with_status(colab.compose_lease("me", 0.75, T0).replace("until=2026-12-20T12:45:00Z",
                                                                               "until=2026-12-20T12:10:00Z"),
                                  cc.released_block(T0 + timedelta(minutes=10)), colab.LEASE)
        self.leases["sensein/proj#3"] = {"id": 80, "body": released}  # reported from another machine
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.beat({"session_id": "R1", "cwd": str(wt)}, now=T0 + timedelta(minutes=30))
        self.assertEqual(self.leases["sensein/proj#3"]["body"], released)  # not renewed, block untouched
        self.assertFalse(any(p.endswith("/comments/80") for _, p, _ in self.sent))
        self.assertIn("no hold", err.getvalue())
        self.assertEqual(cc.load("R1")["claims"], [])
        self.assertFalse((wt / ".git" / "colab-claim").exists())  # the claim file is gone too
        # a claim file that reappears for a released item is not adopted again
        (wt / ".git" / "colab-claim").write_text("sensein/proj#3\n")
        self.beat({"session_id": "R1", "cwd": str(wt)}, now=T0 + timedelta(minutes=45))
        self.assertEqual(cc.load("R1")["claims"], [])

    def test_report_from_another_worktree_removes_the_claim_file_where_it_was_picked(self) -> None:
        picked, other = self.root / "picked", self.root / "other"
        for d in (picked, other):
            subprocess.run(["git", "init", "-q", str(d)], check=True)
        (picked / ".git" / "colab-claim").write_text("sensein/proj#7\n")
        (other / ".git" / "colab-claim").write_text("sensein/proj#99\n")  # another item: left alone
        cc.add_claim("R2", "sensein/proj#7", picked, T0)
        stubs = {"_gh_json": lambda args: [], "_own_comment": lambda *a, **k: None, "_gh_send": lambda *a: {"id": 1}}
        with mock.patch.multiple(colab, **stubs), mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "R2"}), \
                mock.patch.object(colab, "cmd_beat") as beat:
            cv.report(tv.tk.cfg(), "sensein/proj#7", "done", tv.GH(), "me", worktree=other)
        self.assertFalse((picked / ".git" / "colab-claim").exists())
        self.assertTrue((other / ".git" / "colab-claim").exists())
        self.assertFalse(beat.call_args.kwargs["use_cwd"])  # the reporter's cwd is never adopted into other sessions
        self.assertEqual(cc.load("R2")["claims"], [])

    def test_discussion_items_are_released_from_the_registry_too(self) -> None:
        cc.add_claim("R3", "sensein/proj#12", None, T0)
        gh = tv.GH()
        stubs = {"_gh_json": lambda args: [], "_own_comment": lambda *a, **k: None, "_gh_send": lambda *a: {"id": 1}}
        with mock.patch.multiple(colab, **stubs), mock.patch.object(colab, "cmd_beat"), \
                mock.patch.object(cv, "parse_ref", return_value={"ref": "sensein/proj#12", "kind": "discussions",
                                                                 "full": "sensein/proj", "n": 12}), \
                mock.patch.object(cv, "_comment", return_value="u"):
            cv.report(tv.tk.cfg(), "sensein/proj#12", "done", gh, "me", worktree=self.root, session="R3")
        self.assertEqual(cc.load("R3")["claims"], [])


class RegistryLockTests(Base):
    def test_concurrent_writes_lose_nothing(self) -> None:
        import threading
        items = [f"sensein/proj#{i}" for i in range(1, 25)]
        threads = [threading.Thread(target=cc.add_claim, args=("L1", item, None, T0)) for item in items]
        threads += [threading.Thread(target=cc.update_waiting, args=("L1", [f"job:{i}"], False)) for i in range(1, 9)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        data = cc.load("L1")
        self.assertEqual(sorted(c["item"] for c in data["claims"]), sorted(items))
        self.assertEqual(len(data["waiting"]), 8)


class MarkerValidationTests(Base):
    def test_rejected_fields_are_dropped(self) -> None:
        bad = {"item": "o/r#1", "stage": "pwned", "branch": "x`@everyone", "ci": "great", "pr": "not a ref",
               "reviewers": ["ok", "bad login!"], "pushed_at": "yesterday", "dirty": -1, "ahead": 2, "extra": "text",
               "lease_until": "2026-12-20T12:00:00Z", "review": "approved"}
        body = colab.session_comment("v", "me", T0, None, "o/r#1", progress=[bad],
                                     released=[{"item": "o/r#2", "at": "<b>"}])
        [s] = colab.parse_sessions([{"id": 1, "body": body}])
        self.assertEqual(s["progress"], [{"item": "o/r#1", "ahead": 2, "lease_until": "2026-12-20T12:00:00Z",
                                          "review": "approved"}])
        self.assertEqual(s["released"], [{"item": "o/r#2"}])
        self.assertNotIn("@everyone", body)
        self.assertNotIn("`@", body)
        p = {"branch": "a`b", "upstream_branch": None, "stage": "local"}
        self.assertNotIn("branch", cc.public(p))

    def test_branch_names_with_odd_characters_are_hidden(self) -> None:
        wt = make_repo(self.root, "odd")
        git(wt, "checkout", "-q", "-b", "fix@kab")
        p = cc.progress(str(wt), gh_json=lambda a: [])
        self.assertTrue(p["branch_hidden"])
        self.assertNotIn("kab", cc.describe(cc.public(p)))

    def test_active_needs_a_live_hold(self) -> None:
        body = colab.session_comment("x", "me", T0, None, "o/r#1", progress=[{"item": "o/r#1", "lease_until": "2026-12-20T11:00:00Z"}])
        [s] = colab.parse_sessions([{"id": 1, "body": body}])
        [h] = cc.hold_states(s, T0 + timedelta(minutes=5), 60, set())
        self.assertEqual(h["state"], "stale")


class FollowupTests(Base):
    """Review follow-ups: a partial read never drops a live hold, the lock never hangs a hook, discussions cost no
    calls, an adopted lapsed hold is not revived, and a bad beat state file is treated as empty."""

    def test_a_partial_first_read_keeps_a_live_hold_found_by_the_strict_read(self) -> None:
        lease = {"id": 41, "user": {"login": "me"}, "updated_at": "2026-12-20T12:00:00Z",
                 "body": "Picking this up.\n\n" + colab.compose_lease("me", 0.75, T0)}
        calls = []

        def gh(args):
            if args[-1].startswith("repos/sensein/proj/issues/3/comments"):
                calls.append(args[-1])
                return None if len(calls) == 1 else [lease]  # the first read fails part way; the strict one succeeds
            return self.gh_json(args)

        cc.add_claim("P1", "sensein/proj#3", None, T0)
        with mock.patch.object(colab, "_gh_json", side_effect=gh), \
                mock.patch.object(colab, "_gh_send", side_effect=self.send), \
                mock.patch.object(colab, "gate_status", return_value={"state": "ok", "reason": ""}), \
                mock.patch.object(colab, "slurm_end", return_value=None), \
                mock.patch("sys.stderr", io.StringIO()):
            self.assertEqual(colab.cmd_beat(self.cfg, "P1", None, None, False, False, now=T0 + timedelta(minutes=30)), 0)
        self.assertEqual(len(calls), 2)  # one partial read, one strict read: no third read for the decision
        patched = [b["body"] for m, p, b in self.sent if p.endswith("/issues/comments/41")]
        self.assertEqual(len(patched), 1)
        self.assertIn("until=2026-12-20T13:15:00Z", patched[0])
        self.assertEqual([c["item"] for c in cc.load("P1")["claims"]], ["sensein/proj#3"])  # kept, not released
        self.assertEqual(cc.load("P1")["released"], [])

    def test_a_busy_registry_lock_skips_the_beat_quietly(self) -> None:
        import fcntl
        import time
        wt = self.root / "wt"
        subprocess.run(["git", "init", "-q", str(wt)], check=True)
        (wt / ".git" / "colab-claim").write_text("sensein/proj#3\n")
        lock = cc._path("K1").with_name("K1.lock")
        lock.parent.mkdir(parents=True, exist_ok=True)
        with open(lock, "a") as held, mock.patch.object(cc, "LOCK_SECONDS", 0.3), \
                mock.patch.object(colab, "_gh_json", side_effect=AssertionError("network")), \
                mock.patch.object(colab, "_gh_send", side_effect=AssertionError("write")):
            fcntl.flock(held.fileno(), fcntl.LOCK_EX)  # another beat, pick or report is writing
            t = time.monotonic()
            with mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "K1", "cwd": str(wt)}))):
                self.assertEqual(colab.cmd_beat(self.cfg, None, None, None, True, False, now=T0), 0)
            self.assertLess(time.monotonic() - t, 3)
            err = io.StringIO()
            with mock.patch("sys.stderr", err):  # by hand it says so
                self.assertEqual(colab.cmd_beat(self.cfg, "K1", None, None, False, False, now=T0, waits=["job:5"]), 1)
            self.assertIn("busy", err.getvalue())
            with self.assertRaises(cc.LockTimeout):
                cc.add_claim("K1", "sensein/proj#4", None, T0)
        self.assertEqual(cc.load("K1")["claims"], [])
        cc.add_claim("K1", "sensein/proj#4", None, T0)  # free again
        self.assertEqual([c["item"] for c in cc.load("K1")["claims"]], ["sensein/proj#4"])

    def test_a_discussion_claim_is_never_renewed_and_costs_no_calls_after_the_first(self) -> None:
        cc.add_claim("D1", "sensein/proj#12", None, T0)
        calls = []
        base = self.gh_json

        def gh(args):
            calls.append(args)
            if args == ["api", "repos/sensein/proj/issues/12"]:
                return None
            if args[:2] == ["api", "graphql"]:
                return {"data": {"repository": {"discussion": {"id": "D_kw1"}}}}
            return base(args)

        self.gh_json = gh
        reads = []
        self.own_comment = lambda path, *a, **k: (reads.append(path) if "/proj/" in path else None) or None
        self.recent = None
        with mock.patch("sys.stderr", io.StringIO()):
            self.beat(session="D1", now=T0)
            first = len(calls)
            self.beat(session="D1", now=T0 + timedelta(minutes=20))
        later = calls[first:]
        self.assertEqual(reads, [])  # no comment reads, no gate check, no renewal
        self.assertFalse(any(a[:2] == ["api", "graphql"] or a[-1].endswith("/issues/12") for a in later))
        self.assertFalse(any("/proj/issues/" in p for _, p, _ in self.sent))
        self.assertEqual([c["item"] for c in cc.load("D1")["claims"]], ["sensein/proj#12"])  # kept, not "unreadable"
        [s] = colab.parse_sessions([{"id": 1, "body": self.session_body()}])
        self.assertEqual(s["items"], ["sensein/proj#12"])
        self.assertNotIn("lease_until", s["progress"][0])

    def test_an_adopted_claim_file_never_revives_a_lapsed_hold(self) -> None:
        # a hold released by the older report: expired, and no released marker
        wt = self.root / "old"
        subprocess.run(["git", "init", "-q", str(wt)], check=True)
        (wt / ".git" / "colab-claim").write_text("sensein/p#9\n")
        old = colab.compose_lease("me", 0.75, T0 - timedelta(hours=2))
        self.leases["sensein/p#9"] = {"id": 90, "body": old}
        err = io.StringIO()
        with mock.patch("sys.stderr", err):
            self.beat({"session_id": "A1", "cwd": str(wt)}, now=T0)
        self.assertEqual(self.leases["sensein/p#9"]["body"], old)
        self.assertFalse(any(p.endswith("/comments/90") for _, p, _ in self.sent))
        self.assertIn("lapsed before", err.getvalue())
        data = cc.load("A1")
        self.assertEqual((data["claims"], data["released"]), ([], []))  # forgotten, not reported as released
        self.assertFalse((wt / ".git" / "colab-claim").exists())
        # a claim this session picked itself is still renewed after a lapse when nobody else holds the item
        cc.add_claim("A2", "sensein/p#10", None, T0)
        self.leases["sensein/p#10"] = {"id": 91, "body": colab.compose_lease("me", 0.75, T0 - timedelta(hours=2))}
        self.beat(session="A2", now=T0)
        self.assertIn("until=2026-12-20T12:45:00Z", self.leases["sensein/p#10"]["body"])
        # an adopted claim whose hold is live is renewed once, then counts as the session's own
        wt3 = self.root / "live"
        subprocess.run(["git", "init", "-q", str(wt3)], check=True)
        (wt3 / ".git" / "colab-claim").write_text("sensein/p#11\n")
        self.leases["sensein/p#11"] = {"id": 92, "body": colab.compose_lease("me", 0.75, T0)}
        self.beat({"session_id": "A3", "cwd": str(wt3)}, now=T0 + timedelta(minutes=10))
        self.assertIn("until=2026-12-20T12:55:00Z", self.leases["sensein/p#11"]["body"])
        self.assertNotIn("adopted", cc.load("A3")["claims"][0])

    def test_a_corrupt_beat_state_file_is_treated_as_empty(self) -> None:
        cc.add_claim("C1", "sensein/proj#3", None, T0)
        self.leases["sensein/proj#3"] = {"id": 31, "body": colab.compose_lease("me", 0.75, T0)}
        beats = self.root / "cache" / "colab" / "beats"
        beats.mkdir(parents=True)
        for bad in ('{"at": "2026-12-20T1', "[]", '{"at": "yesterday"}'):
            (beats / "C1.json").write_text(bad)
            self.assertEqual(self.beat(session="C1", now=T0), 0)
            data = json.loads((beats / "C1.json").read_text())
            self.assertEqual((data["at"], data["items"]), (T0.isoformat(), ["sensein/proj#3"]))
        self.assertEqual(sorted(f.name for f in beats.iterdir()), ["C1.json"])  # no temp files left behind


class SessionKeyTests(unittest.TestCase):
    def test_colab_session_is_not_a_registry_key(self) -> None:
        self.assertIsNone(cc.session_from_env({"COLAB_SESSION": "x"}))
        self.assertEqual(cc.session_from_env({"COLAB_SESSION": "x", "CLAUDE_CODE_SESSION_ID": "y"}), "y")


if __name__ == "__main__":
    unittest.main()
