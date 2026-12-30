"""`colab.py setup`: a hook whose Python is gone, the settings file's permissions, and the lab's default models."""
import importlib.util
import json
import os
import re
import shlex
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
SKILL = ROOT / "skills" / "colab"
sys.path.insert(0, str(SKILL / "scripts"))
spec = importlib.util.spec_from_file_location("colab_setup_models", SKILL / "scripts" / "colab.py")
colab = importlib.util.module_from_spec(spec)
sys.modules["colab_setup_models"] = colab
spec.loader.exec_module(colab)

GH_OK = "github.com\n  - Logged in\n  - Token scopes: 'project', 'read:org', 'repo'\n"
MODELS = '[assistant]\nsubagent_model = "sonnet"\nexplore_model = "haiku"\n'


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        (self.home / ".claude").mkdir(parents=True)
        self.settings = self.home / ".claude" / "settings.json"
        self.explore = self.home / ".claude" / "agents" / "Explore.md"
        self.cfg = Path(tmp.name) / "config.toml"
        self.config("")

    def config(self, more: str) -> None:
        self.cfg.write_text('[org]\nname = "x"\nmeta_repo = "m"\n' + more)

    def setup(self, hooks=False, models=False):
        def runner(cmd, **kw):
            return mock.Mock(returncode=0, stdout=GH_OK if cmd[:3] == ["gh", "auth", "status"] else "1\n", stderr="")
        checks, rc = colab.cmd_setup(self.cfg, hooks, home=self.home, env={}, runner=runner,
                                     which=lambda n: None if n == "python3.99" else f"/usr/bin/{n}", skill_dir=SKILL,
                                     install_models=models)
        return {c["name"]: c for c in checks}, rc

    def saved(self) -> dict:
        return json.loads(self.settings.read_text())


class LostPythonTests(Base):
    def hook(self, python: str, script=SKILL / "scripts" / "colab.py") -> str:
        return f"GH_CONFIG_DIR=/x COLAB_CONFIG='/a b/c.toml' {python} {script} beat --from-hook --background 2>/dev/null || true"

    def write(self, command: str) -> None:
        self.settings.write_text(json.dumps({"hooks": {e: [{"matcher": "*", "hooks": [{"type": "command", "command": command}]}]
                                                       for e in colab.HOOK_EVENTS}}))

    def test_a_hook_whose_python_is_gone_is_reported_and_repaired(self) -> None:
        for gone in ("/no/such/python3.11", "'/no such/python3.11'", "python3.99"):
            with self.subTest(gone):
                self.write(self.hook(gone))
                got, rc = self.setup()
                self.assertEqual((got["hooks"]["status"], rc), ("fail", 1))
                self.assertIn("no longer on this computer", got["hooks"]["details"])
                self.assertTrue(got["hooks"]["step"].startswith(sys.executable))  # not the Python that is gone
                got, _ = self.setup(hooks=True)
                self.assertEqual(got["hooks"]["status"], "ok")
                for event in colab.HOOK_EVENTS:  # in place, and only the Python changed
                    [entry] = self.saved()["hooks"][event]
                    self.assertEqual(entry["hooks"][0]["command"], self.hook(shlex.quote(sys.executable)))
                self.assertEqual(self.setup()[0]["hooks"]["status"], "ok")
                before = self.settings.read_text()
                self.setup(hooks=True)
                self.assertEqual(self.settings.read_text(), before)

    def test_the_command_setup_writes_is_judged_whatever_its_paths(self) -> None:
        for folder in ("/a b", "/Dropbox (MIT)", "/R&D", "/x;y"):
            with self.subTest(folder):
                command = colab.hook_command(f"{folder}/c.toml", f"{folder}/python3.11", Path(f"{folder}/skill"))
                self.assertEqual(colab.lost_python(command, lambda n: None), f"{folder}/python3.11")

    def test_one_broken_event_is_not_hidden_by_the_others(self) -> None:
        self.write(self.hook(sys.executable))
        data = self.saved()
        data["hooks"]["SubagentStop"][0]["hooks"][0]["command"] = self.hook("/no/such/python3.11")
        self.settings.write_text(json.dumps(data))
        self.assertEqual(self.setup()[0]["hooks"]["status"], "fail")

    def test_a_python_that_is_there_or_not_named_is_left_alone(self) -> None:
        for command in (self.hook(sys.executable), self.hook("python3.12"), self.hook("").replace("  ", " ")):
            with self.subTest(command):
                self.assertIsNone(colab.lost_python(command, lambda n: f"/usr/bin/{n}"))
        self.assertIsNone(colab.lost_python("/no/such/python3.11 other.py", lambda n: None))  # not a beat hook

    def test_a_command_of_another_shape_is_never_touched(self) -> None:
        script = SKILL / "scripts" / "colab.py"
        for start in ("python3.99 -u", "/no/python3 -I", "uv run", "uv run python3.99", "cd /tmp &&", "timeout 20", "$(which python3)",
                      '"$(command -v python3)"', "PY=python3; $PY", "$NO_SUCH/python3", "/my\\ dir/python3", "PATH=/x:$PATH python3.99",
                      "py", "env python3.99"):
            with self.subTest(start):
                self.write(f"COLAB_CONFIG=/c.toml {start} {script} beat --from-hook")
                before = self.saved()
                self.assertEqual(self.setup()[0]["hooks"]["status"], "ok")
                self.assertEqual(colab.replace_lost_python(self.saved(), "/new/python", lambda n: None), [])
                self.setup(hooks=True)
                self.assertEqual(self.saved(), before)

    def test_a_verb_sends_the_heartbeat_when_the_hook_cannot(self) -> None:
        self.write(self.hook("/no/such/python3.11"))
        with mock.patch.object(colab, "cmd_beat") as beat, mock.patch.object(colab, "_touch_mod") as touch:
            touch.return_value.tell_once.return_value = ""
            colab.beat_without_hook({}, "s1", self.home)
            self.assertEqual(beat.call_count, 1)
            self.write(self.hook(sys.executable))
            colab.beat_without_hook({}, "s1", self.home)
            self.assertEqual(beat.call_count, 1)


class PermissionTests(Base):
    def test_settings_keep_their_permissions_and_a_new_file_is_private(self) -> None:
        old = os.umask(0o022)
        self.addCleanup(os.umask, old)
        colab._write_settings(self.settings, {"a": 1})
        self.assertEqual(self.settings.stat().st_mode & 0o777, 0o600)
        for mode in (0o600, 0o640):
            self.settings.chmod(mode)
            backup = colab._write_settings(self.settings, {"a": 2})
            self.assertEqual((self.settings.stat().st_mode & 0o777, backup.stat().st_mode & 0o777), (mode, mode))

    def test_a_leftover_temporary_file_does_not_stop_it(self) -> None:
        self.settings.with_name("settings.json.colab-tmp").write_text("half")
        colab._write_settings(self.settings, {"a": 1})
        self.assertEqual(self.saved(), {"a": 1})


    def test_a_linked_settings_file_stays_a_link(self) -> None:
        real = self.home / "dotfiles.json"
        real.write_text("{}")
        self.settings.symlink_to(real)
        colab._write_settings(self.settings, {"a": 1})
        self.assertTrue(self.settings.is_symlink())
        self.assertEqual(json.loads(real.read_text()), {"a": 1})


class ModelTests(Base):
    def test_nothing_is_said_or_written_without_the_lab_setting(self) -> None:
        got, _ = self.setup(models=True)
        self.assertFalse({"subagent model", "search agent"} & set(got))
        self.assertFalse(self.settings.exists() or self.explore.exists())

    def test_the_check_says_what_it_would_do_and_writes_nothing(self) -> None:
        self.config(MODELS)
        self.settings.write_text('{"env": {"A": "1"}}')
        got, _ = self.setup()
        for name in ("subagent model", "search agent"):
            self.assertEqual(got[name]["status"], "info")
            self.assertIn("--install-models", got[name]["note"])
        self.assertEqual(self.settings.read_text(), '{"env": {"A": "1"}}')
        self.assertFalse(self.explore.exists())

    def test_install_fills_in_what_is_missing_once(self) -> None:
        self.config(MODELS)
        self.settings.write_text('{"env": {"A": "1"}, "hooks": {}}')
        got, _ = self.setup(models=True)
        self.assertEqual(self.saved(), {"env": {"A": "1", colab.SUBAGENT_MODEL: "sonnet"}, "hooks": {}})
        text = self.explore.read_text()
        self.assertIn("\nname: Explore\n", text)
        self.assertIn("\nmodel: haiku\n", text)
        self.assertIn("To undo", got["subagent model"]["note"] + got["search agent"]["note"])
        backups = len(list(self.settings.parent.glob("*.colab-bak-*")))
        got, _ = self.setup(models=True)
        self.assertEqual({got[n]["status"] for n in ("subagent model", "search agent")}, {"ok"})
        self.assertEqual(len(list(self.settings.parent.glob("*.colab-bak-*"))), backups)

    def test_hooks_and_models_together_keep_both(self) -> None:
        self.config(MODELS)
        self.setup(hooks=True, models=True)
        self.assertEqual(self.saved()["env"][colab.SUBAGENT_MODEL], "sonnet")
        self.assertEqual(set(self.saved()["hooks"]), set(colab.HOOK_EVENTS))

    def test_a_members_own_choice_is_kept(self) -> None:
        self.config(MODELS)
        self.settings.write_text(json.dumps({"env": {colab.SUBAGENT_MODEL: "opus"}}))
        own = self.explore.parent / "deep" / "search.md"
        own.parent.mkdir(parents=True)
        own.write_text("---\nname: Explore\nmodel: opus\n---\nmine\n")
        got, _ = self.setup(models=True)
        self.assertEqual(self.saved()["env"][colab.SUBAGENT_MODEL], "opus")
        self.assertFalse(self.explore.exists())
        self.assertIn("leaves yours alone", got["subagent model"]["say"])
        self.assertIn(str(own), got["search agent"]["note"])

    def test_odd_settings_are_left_alone(self) -> None:
        self.config(MODELS)
        for text in ('{"env": null}', '{"env": []}', '{"env": "x"}', json.dumps({"env": {colab.SUBAGENT_MODEL: ""}})):
            with self.subTest(text):
                self.settings.write_text(text)
                checks: list = []
                colab._model_checks(lambda name, status, *a, **k: checks.append((name, status)), {"assistant": {"subagent_model": "sonnet"}},
                                    self.home, self.settings, json.loads(text), None, True)
                self.assertEqual((checks, self.settings.read_text()), ([("subagent model", "info")], text))
        for text in ('{"env": ["a"]}', '{"env": "x"}'):  # the whole check, with no config named anywhere else
            self.settings.write_text(text)
            colab.cmd_setup(None, False, home=self.home, env={}, runner=lambda c, **k: mock.Mock(returncode=1, stdout="", stderr=""),
                            which=lambda n: None, skill_dir=SKILL)
            self.assertEqual(self.settings.read_text(), text)
        self.settings.write_text("{}")
        self.explore.parent.write_text("a file, not a folder")
        self.assertEqual(self.setup(models=True)[0]["search agent"]["status"], "info")

    def test_bad_input_changes_nothing(self) -> None:
        self.config('[assistant]\nsubagent_model = "sonnet; rm x"\nexplore_model = "a\\nb"\n')
        got, _ = self.setup(models=True)
        self.assertEqual(got["models"]["status"], "info")
        self.assertFalse(self.settings.exists() or self.explore.exists())
        self.config(MODELS)
        self.settings.write_text("{broken")
        self.setup(models=True)
        self.assertEqual(self.settings.read_text(), "{broken")


class AgentFileTests(unittest.TestCase):
    def test_each_agent_file_names_itself_and_a_model(self) -> None:
        files = sorted((ROOT / "agents").glob("*.md")) + [colab.EXPLORE_TEMPLATE]
        self.assertEqual([f.stem for f in files], ["implementer", "reviewer", "Explore"])
        for f in files:
            with self.subTest(f.name):
                head = f.read_text().split("---\n")[1]
                keys = dict(line.split(": ", 1) for line in head.splitlines())
                self.assertEqual(keys["name"], f.stem)
                self.assertRegex(keys["model"], r"\A(sonnet|opus|\{model\})\Z")
                self.assertIn("Agent", re.split(r",\s*", keys["disallowedTools"]))


if __name__ == "__main__":
    unittest.main()
