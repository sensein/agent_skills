"""Version check (lab-colab is the latest?): installed vs synced vs marketplace vs upstream. No network."""
from __future__ import annotations

import base64
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

import test_lab_colab_people as people  # noqa: E402

colab = people.colab
import colab_version as cv  # noqa: E402

PIN = "fe6f9970520ef1e9ea54883f71c8423abbf420e0"


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


class GH:
    def __init__(self, pin=PIN, newest="3962f11d46b273343e0db633523bb70d8c0d0813", status="behind", date="2026-11-25T09:01:56Z"):
        self.pin, self.newest, self.status, self.date = pin, newest, status, date

    def get(self, path, cache=False, conditional=True):
        if path.endswith("marketplace.json"):
            m = {"plugins": [{"name": "lab-colab", "version": f"2026.11.25+{self.pin[:7]}",
                              "source": {"url": "https://github.com/sensein/agent_skills.git", "path": "skills/lab-colab", "sha": self.pin}}]}
            return {"content": base64.b64encode(json.dumps(m).encode()).decode(), "encoding": "base64"}
        if "/commits?path=" in path:
            return [{"sha": self.newest, "commit": {"committer": {"date": self.date}}}]
        if "/compare/" in path:
            return {"status": self.status}
        return None


def plugin(folder: Path, version: str) -> Path:
    (folder / ".claude-plugin").mkdir(parents=True, exist_ok=True)
    (folder / ".claude-plugin" / "plugin.json").write_text(json.dumps({"name": "lab-colab", "version": version}))
    (folder / "SKILL.md").write_text("x")
    return folder


class VersionTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.old = os.environ.get("HOME")
        os.environ["HOME"] = str(self.root)
        self.addCleanup(lambda: os.environ.__setitem__("HOME", self.old))
        self.syn = self.root / ".claude/plugins/synced/org"

    def test_states(self) -> None:
        cfg = people.pcfg()
        here = plugin(self.syn / "lab-colab~g2", "2026.11.25+fe6f997")
        self.assertEqual(cv.check(GH(), cfg, here)["state"], "current")          # newest skill commit is in the pin
        plugin(self.syn / "lab-colab~g3", "2026.11.29+abcdef1")
        self.assertEqual(cv.check(GH(pin="abcdef1" + "0" * 33), cfg, here)["state"], "restart")
        self.assertEqual(cv.check(GH(pin="1234567" + "0" * 33), cfg, here)["state"], "sync_pending")
        (self.syn / "lab-colab~g3" / ".claude-plugin" / "plugin.json").unlink()
        import calendar
        old = calendar.timegm(time.strptime("2026-11-29T00:00:00", "%Y-%m-%dT%H:%M:%S"))
        r = cv.check(GH(status="ahead", date="2026-11-28T00:00:00Z"), cfg, here, now=old)
        self.assertEqual(r["state"], "marketplace_behind")
        r = cv.check(GH(status="ahead", date="2026-11-28T23:30:00Z"), cfg, here, now=old)
        self.assertEqual(r["state"], "current")                                   # within the tracker's grace
        self.assertEqual(cv.check(GH(), cfg, self.root / "nowhere")["state"], "checkout")

    def test_quiet_cli_prints_only_when_something_is_needed_and_never_fails(self) -> None:
        import io
        out = io.StringIO()
        class Boom:
            def get(self, *a, **k):
                raise OSError("offline")
        self.assertEqual(colab.cmd_version(people.pcfg(), quiet=True, fresh=True, client=(None, Boom()), out=out), 0)  # never blocks
        r = cv.check(Boom(), people.pcfg(), plugin(self.syn / "lab-colab~g2", "2026.11.25+fe6f997"))
        self.assertEqual(r["state"], "unknown")                                   # offline: says so, doesn't guess
        out = io.StringIO()
        os.environ["XDG_CACHE_HOME"] = str(self.root / "cache")
        self.addCleanup(lambda: os.environ.pop("XDG_CACHE_HOME", None))
        res = cv.cached_check(GH(), people.pcfg(), here=plugin(self.syn / "lab-colab~g2", "2026.11.25+fe6f997"))
        self.assertEqual(res["state"], "current")
        self.assertTrue((self.root / "cache/lab-colab/version.json").exists())
