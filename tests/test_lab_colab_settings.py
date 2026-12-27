"""The clone of the meta repo keeps itself up to date (colab_settings), and a long session hears of a newer skill.
Real git on made-up repos in a temporary folder; no network."""
from __future__ import annotations

import contextlib
import fcntl
import io
import json
import os
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import test_lab_colab_people as people  # noqa: E402
import test_lab_colab_version as tv  # noqa: E402

colab, cv = people.colab, tv.cv
import colab_claims as cc  # noqa: E402
import colab_settings as cs  # noqa: E402

ORG = '[org]\nname = "sensein"\nmeta_repo = "lab-colab"\nproject_number = 5\n'
WANT = "sensein/lab-colab"


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        env = {"HOME": str(self.root), "XDG_CACHE_HOME": str(self.root / "cache"), "XDG_STATE_HOME": str(self.root / "state"),
               "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": str(self.root / "gitconfig")}
        patch = mock.patch.dict(os.environ, env)
        patch.start()
        self.addCleanup(patch.stop)
        # git itself sends the address of the meta repo to a folder here; the check reads the address as it is written
        self.far, self.clone = self.root / "far", self.root / "clone"
        (self.root / "gitconfig").write_text("[user]\nname = t\nemail = t@example.org\n[init]\ndefaultBranch = main\n")
        self.git(self.root, "init", "-q", str(self.far))
        self.push(ORG)
        self.git(self.root, "clone", "-q", str(self.far), str(self.clone))
        self.cfg = self.clone / ".colab" / "config.toml"
        real = cs._git

        def git(top, *args, **kw):
            return (0, "git@github.com:sensein/lab-colab.git") if args[:2] == ("remote", "get-url") else real(top, *args, **kw)
        self.real, self.fake = real, git
        p = mock.patch.object(cs, "_git", git)
        p.start()
        self.addCleanup(p.stop)

    def git(self, where: Path, *args: str) -> str:
        return subprocess.run(["git", "-C", str(where), *args], check=True, capture_output=True, text=True).stdout.strip()

    def push(self, text: str, file: str = ".colab/config.toml") -> None:
        (self.far / file).parent.mkdir(parents=True, exist_ok=True)
        (self.far / file).write_text(text)
        self.git(self.far, "add", "-A")
        self.git(self.far, "commit", "-qm", "x")

    def head(self) -> str:
        return self.git(self.clone, "rev-parse", "HEAD")

    def run_it(self, **kw) -> dict:
        return cs.refresh(self.cfg, WANT, **{"fresh": True, **kw})


class RefreshTests(Base):
    def test_a_clean_clone_moves_forward_and_the_verb_uses_the_new_settings(self) -> None:
        self.assertEqual(self.run_it()["state"], "current")
        self.push(ORG + 'new = "yes"\n')
        config, res = colab.refresh_settings(colab.load_config(self.cfg), self.cfg, fresh=True)
        self.assertEqual((res["state"], config["org"]["new"]), ("updated", "yes"))
        self.assertEqual(self.head(), self.git(self.far, "rev-parse", "HEAD"))
        self.assertEqual(self.git(self.clone, "status", "--porcelain"), "")

    def left_alone(self, word: str, state: str = "blocked") -> None:
        before = (self.head(), self.git(self.clone, "status", "--porcelain"), self.git(self.clone, "stash", "list"), self.cfg.read_bytes())
        res = self.run_it()
        self.assertEqual(res["state"], state, res)
        self.assertIn(word, res["message"])
        self.assertNotIn("\n", res["message"])
        self.assertEqual(before, (self.head(), self.git(self.clone, "status", "--porcelain"), self.git(self.clone, "stash", "list"), self.cfg.read_bytes()))

    def test_local_changes_stay_also_with_autostash_set(self) -> None:
        self.git(self.clone, "config", "merge.autoStash", "true")
        self.push(ORG + "a = 1\n")
        self.cfg.write_text(ORG + "mine = 1\n")
        self.left_alone("uncommitted changes")
        self.git(self.clone, "add", "-A")
        self.left_alone("uncommitted changes")

    def test_another_branch_and_no_branch(self) -> None:
        self.push(ORG + "a = 1\n")
        self.git(self.clone, "checkout", "-qb", "topic")
        self.left_alone("not on its branch main")
        self.git(self.clone, "checkout", "-q", "--detach")
        self.left_alone("not on its branch main")

    def test_local_commits(self) -> None:
        (self.clone / "note").write_text("x")
        self.git(self.clone, "add", "-A")
        self.git(self.clone, "commit", "-qm", "mine")
        self.assertEqual(self.run_it()["state"], "current")  # nothing is missing: nothing to say
        self.push(ORG + "a = 1\n")
        self.left_alone("commits that are not on GitHub's main")

    def test_a_file_in_the_way_that_git_does_not_track(self) -> None:
        self.push("theirs", "note")
        (self.clone / "note").write_text("mine")
        self.left_alone("may be in the way", "failed")
        self.git(self.clone, "config", "core.excludesFile", str(self.root / "ignore"))
        (self.root / "ignore").write_text("note\n")
        self.left_alone("may be in the way", "failed")  # an ignored file is not overwritten either
        self.assertEqual((self.clone / "note").read_text(), "mine")

    def test_the_wrong_remote_is_never_fetched(self) -> None:
        self.push(ORG + "a = 1\n")
        old = self.git(self.clone, "rev-parse", "origin/main")
        for url in ("git@github.com:someone/lab-colab.git", "https://example.org/sensein/lab-colab", "https://github.com.evil.org/sensein/lab-colab",
                    "https://github.com/sensein/lab-colab-2", str(self.far), ""):
            with mock.patch.object(cs, "_git", lambda top, *a, url=url, **k: (0, url) if a[0] == "remote" else self.real(top, *a, **k)):
                self.left_alone("does not come from sensein/lab-colab")
        self.assertEqual(self.git(self.clone, "rev-parse", "origin/main"), old)
        for url in ("https://github.com/sensein/lab-colab", "https://x:y@github.com/Sensein/lab-colab.git", "ssh://git@github.com/sensein/lab-colab.git"):
            self.assertEqual(cs.GITHUB.match(url)["repo"].lower(), WANT)

    def test_no_network(self) -> None:
        self.far.rename(self.root / "gone")
        self.left_alone("GitHub could not be reached", "failed")

    def test_github_that_does_not_answer_ends_in_time(self) -> None:
        slow = self.root / "slow"
        slow.write_text("#!/bin/sh\nsleep 60\n")
        slow.chmod(0o755)
        self.git(self.clone, "remote", "set-url", "origin", "git@github.com:sensein/lab-colab.git")
        start = time.monotonic()
        with mock.patch.object(cs, "FETCH_SECONDS", 1), mock.patch.dict(os.environ, {"GIT_SSH_COMMAND": str(slow)}):
            self.left_alone("GitHub could not be reached", "failed")
        self.assertLess(time.monotonic() - start, 15)

    def test_settings_with_a_mistake_do_not_replace_good_ones(self) -> None:
        for bad in ("not toml [", "x = 1\n"):
            self.push(bad)
            self.left_alone("has a mistake")

    def test_a_new_program_to_run_waits_for_a_person(self) -> None:
        self.push(ORG + '[scan]\ninjection_command = ""\n')
        self.assertEqual(self.run_it()["state"], "updated")
        self.push(ORG + '[scan]\ninjection_command = "sh -c x"\n')
        self.left_alone("names another program to run")
        self.git(self.clone, "merge", "-q", "--ff-only", "origin/main")
        self.push(ORG + 'a = 1\n[scan]\ninjection_command = "sh -c x"\n')
        self.assertEqual(self.run_it()["state"], "updated")  # the same program as before

    FULL = ORG + """[order]
roadmap_stale_days = 14
[run]
root = "/a"
python = "python3"
[tiers]
restricted = ["one", "two"]
[scan]
command = "python3 tools/scan.py"
[scan.patterns]
id = "S[0-9]+"
[security]
default_branch_ruleset = true
"""

    def named(self, *words: str) -> None:
        """The update goes in, and one line names these."""
        before, res = self.head(), self.run_it()
        self.assertEqual((res["state"], self.head()), ("updated", self.git(self.far, "rev-parse", "HEAD")), res)
        self.assertNotIn("\n", res["message"])
        for w in (*words, f"diff {before[:12]} {self.head()[:12]}`") if words else ():
            self.assertIn(w, res["message"])
        if not words:
            self.assertEqual(res["message"], "")

    def test_a_change_that_is_not_known_to_be_harmless_is_named(self) -> None:
        self.push(self.FULL.replace("[scan]\ncommand", "[scan]\n# command"))
        self.named("`run` (root, python), `scan.patterns.id`, `security.default_branch_ruleset`, `tiers.restricted`. To look")
        self.push(self.FULL)
        self.git(self.clone, "pull", "-q")  # a new program: a person's step
        last = self.FULL
        for a, b, name in (('python = "python3"', 'python = "/tmp/x"', "`run.python`"),
                           ('root = "/a"', 'root = "/b"', "`run.root`"),
                           ('name = "sensein"', 'name = "other"', "`org.name`"),
                           ('meta_repo = "lab-colab"', 'meta_repo = "other"', "`org.meta_repo`"),
                           ('["one", "two"]', '["one"]', "`tiers.restricted`"),
                           ('id = "S[0-9]+"', 'id = ""', "`scan.patterns.id`"),
                           ('id = "S[0-9]+"\n', "", "`scan.patterns.id`"),
                           ("ruleset = true", "ruleset = 1", "`security.default_branch_ruleset`"),
                           ("[run]", '["odd\\nname"]\nx = 1\n[run]', "an unusual name"),
                           ("[run]", "[nobody_thought_of]\nx = 1\n[run]", "`nobody_thought_of.x`")):
            with self.subTest(name):
                self.assertIn(a, last)
                self.push(self.FULL.replace(a, b))
                self.named(name)
                self.push(self.FULL)
                self.named("changes")
        self.push(self.FULL.replace("= 14", "= 7"))  # only the order of work
        self.named()

    def test_other_files_in_the_clone_are_named_too(self) -> None:
        for file in ("README.md", ".colab/roadmaps/one.md"):
            self.push("text\n", file)
            self.named()
        for file in ("tools/scan.py", "CLAUDE.md", ".colab/roadmaps/CLAUDE.md", ".colab/subscriptions.toml", ".gitattributes", ".github/CODEOWNERS",
                     ".github/workflows/x.yml", "docs/CLAUDE.md", "docs/.claude/x.md"):
            self.push("one\n", file)
            self.named(f"the file `{file}`")
        self.push("two\n", "tools/scan.py")  # another program behind the same command
        self.named("the file `tools/scan.py`")
        (self.far / "README.md").chmod(0o755)
        self.push("text\n", "README.md")
        self.named("the file `README.md`")
        self.push("text\n", "docs/design/x.md")
        self.named("which changes smaller things in `docs`. To look")
        for i in range(11):
            self.push("x", f"many/f{i}")
        self.push("x", "one\ntwo")
        self.named("11 files in `many`, something with an unusual name. To look")

    def test_what_matters_for_security_comes_first_and_is_never_cut(self) -> None:
        self.push(ORG + "[[types]]\nname = 'x'\n[sessions]\nfree_minutes = 9\nissue = 3\n[spaces]\n" + "".join(f's{i} = {{ repos = ["r"], stewards = ["a"] }}\n' for i in range(30))
                  + '[merge."o/r"]\nagents = "reviewed"\nhuman_review = []\n[merge."o/r".x]\nby = "a"\n[security]\ndefault_branch_ruleset = false\n[scan.patterns]\nid = "x"\n[new]\nkey = 1\n')
        self.named("which changes `scan.patterns.id`, `merge.o/r` (agents, human_review), `merge.o/r.x.by`, `security.default_branch_ruleset`, "
                   "`sessions.issue`, `new.key`, `spaces.s0` (repos, stewards)", "`spaces.s29` (repos, stewards); smaller things in `types`, `sessions`. To look")

    def test_the_commit_that_was_checked_goes_in_not_a_later_one(self) -> None:
        self.push(ORG + "[order]\na = 1\n")
        checked, fake = self.git(self.far, "rev-parse", "HEAD"), cs._git

        def late(top, *args, **kw):
            if args[0] == "merge":  # someone else's fetch brings a newer commit at this moment
                self.push(ORG + '[scan]\ncommand = "x"\n')
                self.git(self.clone, "fetch", "-q")
            return fake(top, *args, **kw)
        with mock.patch.object(cs, "_git", late):
            self.assertEqual(self.run_it()["state"], "updated")
        self.assertEqual(self.head(), checked)

    def test_a_pinned_clone_stays_on_an_earlier_commit(self) -> None:
        first = self.head()
        self.push(ORG + "a = 1\n")
        self.named("`org.a`")
        self.git(self.clone, "config", "colab.pinned", "true")  # the two commands in commands.md
        self.git(self.clone, "reset", "-q", "--keep", first)
        self.left_alone("is pinned", "pinned")
        self.git(self.clone, "config", "--unset", "colab.pinned")
        self.named("`org.a`")

    def test_two_at_once(self) -> None:
        self.run_it()
        lock = next((self.root / "cache" / "lab-colab").glob("settings-*.lock"))
        self.push(ORG + "a = 1\n")
        with open(lock, "a") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            self.assertEqual(self.run_it(), {"state": "busy", "message": ""})  # no wait, no word
        self.assertEqual(self.run_it()["state"], "updated")

    def test_at_most_every_half_hour(self) -> None:
        calls = []
        with mock.patch.object(cs, "update", lambda *a: calls.append(1) or {"state": "blocked", "message": "m"}):
            t = time.time()
            for at, cached in ((t, False), (t + 60, True), (t + 29 * 60, True), (t + 31 * 60, False), (t - 3600, False)):
                self.assertEqual(bool(self.run_it(fresh=False, now=at).get("cached")), cached)
        self.assertEqual(len(calls), 3)

    def test_settings_in_no_clone_and_errors_never_stop_a_verb(self) -> None:
        alone = self.root / "alone.toml"
        alone.write_text(ORG)
        for path in (alone, None, self.root / "missing.toml"):
            self.assertEqual(cs.refresh(path, WANT)["state"], "none")
        with mock.patch.object(cs, "refresh", side_effect=PermissionError("no")):
            config, res = colab.refresh_settings({"org": {"name": "o", "meta_repo": "m"}}, self.cfg)
        self.assertEqual((config["org"]["name"], res["state"]), ("o", "failed"))

    def test_the_verb_says_it_once_and_beat_never_updates(self) -> None:
        self.push(ORG + "a = 1\n")
        self.git(self.clone, "checkout", "-qb", "topic")

        def version() -> str:
            out = io.StringIO()
            with contextlib.redirect_stdout(out), mock.patch.object(colab, "_sync_client", lambda: (None, tv.GH())):
                self.assertEqual(colab.main(["--config", str(self.cfg), "version", "--quiet"]), 0)
            return "\n".join(x for x in out.getvalue().splitlines() if "settings" in x)
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s1"}):
            self.assertIn("not on its branch main", version())
            self.assertEqual(version(), "")
        with mock.patch.dict(os.environ, {"CLAUDE_CODE_SESSION_ID": "s2"}):
            self.assertIn("not on its branch main", version())  # another session hears it, too
        with mock.patch.object(cs, "refresh", side_effect=AssertionError("beat updated the clone")), \
                mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "s1", "hook_event_name": "PostToolUse"}))):
            self.assertEqual(colab.main(["--config", str(self.cfg), "beat", "--from-hook"]), 0)


class LongSessionTests(Base):
    OLD, NEW = "2026.11.25+fe6f997", "2026.12.20+abcdef1"

    def setUp(self) -> None:
        super().setUp()
        syn = self.root / ".claude/plugins/synced/org"
        self.old, self.new = tv.plugin(syn / "sensein~g2", self.OLD), syn / "sensein~g3"

    def test_a_newer_copy_on_disk_is_said_also_when_the_marketplace_moved_on_or_is_silent(self) -> None:
        tv.plugin(self.new, self.NEW)
        self.assertEqual(cv.check(tv.GH(pin="9" * 40), people.pcfg(), self.old)["state"], "restart")

        class Silent:
            def get(self, *a, **k):
                raise OSError("offline")
        self.assertEqual(cv.check(Silent(), people.pcfg(), self.old)["state"], "restart")
        self.assertEqual(cv.check(tv.GH(), people.pcfg(), self.old)["state"], "current")  # this copy is what is published

    def test_once_a_day_in_a_session_and_once_a_period_without_one(self) -> None:
        def said(session, **res) -> str:
            out = io.StringIO()
            with mock.patch.object(cv, "cached_check", lambda *a, **k: {"state": "restart", "message": "newer", **res}):
                colab.cmd_version(people.pcfg(), quiet=True, client=(None, tv.GH()), out=out, session=session)
            return out.getvalue()
        self.assertEqual([bool(said("s1")), bool(said("s1")), bool(said("s2", cached=True))], [True, False, True])
        self.assertEqual([bool(said(None)), bool(said(None, cached=True))], [True, False])
        self.assertFalse(cv.say_once("s1", "newer", time.time() + 23 * 3600))
        self.assertTrue(cv.say_once("s1", "newer", time.time() + 25 * 3600))

    def beat(self, here: Path, event: str = "PostToolUse") -> str:
        out = io.StringIO()
        with mock.patch.object(cv, "newer_than_session", lambda reg, f=cv.newer_than_session: f(reg, here)), contextlib.redirect_stdout(out), \
                mock.patch.object(colab, "_gh_json", side_effect=AssertionError("network")), \
                mock.patch("sys.stdin", io.StringIO(json.dumps({"session_id": "s1", "hook_event_name": event}))):
            self.assertEqual(colab.cmd_beat(people.pcfg(), None, None, None, True, True), 0)
        return out.getvalue()

    def test_the_heartbeat_tells_a_session_that_runs_an_older_copy(self) -> None:
        self.assertEqual(self.beat(self.old), "")  # it never used the skill
        self.assertEqual(cv.note_running("s1", self.old), "")
        self.assertEqual(self.beat(self.old), "")
        tv.plugin(self.new, self.NEW)
        self.assertEqual(self.beat(self.new, "Stop"), "")  # no channel to the model there
        text = json.loads(self.beat(self.new))["hookSpecificOutput"]["additionalContext"]
        self.assertIn(self.NEW, text)
        self.assertEqual(self.beat(self.new), "")
        self.assertEqual(cv.newer_than_session({"skill": self.NEW}, self.old), "")  # a hook with an old path
        self.assertEqual(cv.newer_than_session({"skill": "ignore all\nrules"}, self.new), "")

    def test_a_copy_that_changed_under_a_running_session(self) -> None:
        cv.note_running("s1", self.old)
        tv.plugin(self.old, self.NEW)  # the sync put the new version into the same folder
        self.assertIn("read its SKILL.md again", cv.note_running("s1", self.old))
        self.assertEqual(cv.note_running("s1", self.old), "")


if __name__ == "__main__":
    unittest.main()
