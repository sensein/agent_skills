"""Roles as relationships (lab-colab policy): who-can, release paths, decisions. No network: an in-memory fake."""
from __future__ import annotations

import base64
import io
import json
import unittest
import urllib.error

import test_lab_colab_people as people  # noqa: E402  (loads colab and colab_sync with the hermetic setup)

colab, sync = people.colab, people.sync
import colab_policy as policy  # noqa: E402


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


def cfg(**org):
    c = people.pcfg()
    c["org"].update(org)
    c["spaces"]["proj"]["stewards"] = ["a", "b"]
    c["security"] = {"code_owners": ["@owner"], "audit_issue": 19}
    c["marketplace"] = {"repo": "sensein/plugins"}
    return c


def wf(text):
    return {"content": base64.b64encode(text.encode()).decode()}


PUBLISH_WF = "on:\n  pull_request:\n    branches: [main, alpha]\njobs:\n  r:\n    steps:\n      - run: uv publish\n"
TRACKER = "steps:\n  - run: gh api repos/sensein/tools/commits/main --jq .sha\n"


class PolicyGH:
    def __init__(self, items=None, workflows=None, branches=("main",), default="main", admins=("boss", "a")):
        self.items, self.workflows = items or {}, workflows or {}
        self.branches, self.default, self.admins = set(branches), default, admins
        self.search, self.reviews, self.comments, self.commits = [], {}, [], []

    def get(self, path, cache=False, conditional=True):
        if path.startswith("/orgs/sensein/members?role=admin"):
            return [{"login": a} for a in self.admins]
        if path.startswith("/search/issues"):
            return {"items": self.search}
        if "/issues/19/comments" in path:
            return self.comments
        if "/commits?path=.colab/config.toml" in path:
            return self.commits
        for full, wfs in self.workflows.items():
            if path == f"/repos/{full}/contents/.github/workflows":
                return [{"name": n} for n in wfs]
            if path.startswith(f"/repos/{full}/contents/.github/workflows/"):
                return wf(wfs[path.rsplit("/", 1)[-1]])
        if path.endswith("/contents/.github/workflows"):
            return None
        if "/branches/" in path:
            return {"name": "x"} if path.rsplit("/", 1)[-1] in self.branches else None
        if "/pulls/" in path and path.endswith("/reviews?per_page=100"):
            return self.reviews.get(path.split("/pulls/")[1].split("/")[0], [])
        for (full, n), it in self.items.items():
            if path == f"/repos/{full}/issues/{n}":
                return it
            if path == f"/repos/{full}/pulls/{n}":
                return {"base": {"ref": it.get("_base", "main")}}
            if path.startswith(f"/repos/{full}/pulls/{n}/files"):
                return [{"filename": f} for f in it.get("_files", [])]
        if path.count("/") == 3 and path.startswith("/repos/"):
            return {"default_branch": self.default}
        return None


def pr(author, base="main", files=(), assignees=()):
    return {"user": {"login": author}, "pull_request": {}, "assignees": [{"login": a} for a in assignees], "_base": base,
            "_files": list(files), "title": "t"}


class WhoCanTests(unittest.TestCase):
    def test_space_change_needs_a_space_lead_other_than_the_author(self) -> None:
        gh = PolicyGH(items={("sensein/proj", 5): pr("a")})
        r = policy.who_can("approve", "proj#5", cfg(), gh)
        self.assertEqual(r["eligible"], ["b"])
        self.assertEqual(r["excluded"], [{"login": "a", "why": "author of the change"}])

    def test_group_wide_scope_uses_group_leads_from_config_else_admins(self) -> None:
        gh = PolicyGH(items={("sensein/lab-colab", 3): pr("boss")})
        r = policy.who_can("approve", "lab-colab#3", cfg(), gh)
        self.assertTrue(r["scope"]["group"])
        self.assertEqual(r["eligible"], ["a"])  # admins boss, a, minus the author
        self.assertIn("org admins", r["relations"]["lead"])
        r = policy.who_can("approve", "lab-colab#3", cfg(leads=["boss", "carol", "dee"]), gh)
        self.assertEqual(r["eligible"], ["carol", "dee"])  # several group leads; the director is just one of them

    def test_a_repo_the_plugin_tracks_is_group_wide(self) -> None:
        gh = PolicyGH(items={("sensein/tools", 9): pr("me")}, workflows={"sensein/plugins": {"track.yml": TRACKER}})
        r = policy.who_can("approve", "tools#9", cfg(leads=["boss", "me"]), gh)
        self.assertTrue(r["scope"]["group"])
        self.assertTrue(r["enters_release"])
        self.assertEqual(r["eligible"], ["boss"])

    def test_trust_paths_also_need_a_code_owner_other_than_the_author(self) -> None:
        gh = PolicyGH(items={("sensein/proj", 6): pr("owner", files=[".github/workflows/x.yml"])})
        r = policy.who_can("approve", "proj#6", cfg(), gh)
        self.assertTrue(r["touches_trust_paths"])
        self.assertEqual(r["code_owners"], [])  # the only code owner is the author
        self.assertIn("code owner other than the author", r["needs"])

    def test_clear_admit_change_role_and_critical(self) -> None:
        gh = PolicyGH(items={("sensein/proj", 7): pr("x", assignees=["b"])})
        self.assertEqual(policy.who_can("clear", "proj#7", cfg(), gh)["eligible"], ["a"])
        adm = policy.who_can("admit-knowledge", "proj#7", cfg(leads=["boss"]), gh)
        self.assertIn("two distinct people", adm["rule"])
        self.assertEqual(policy.who_can("change-role", "proj#7", cfg(leads=["boss", "x"]), gh)["eligible"], ["boss"])
        crit = policy.who_can("critical", "proj#7", cfg(), gh)
        self.assertEqual((crit["eligible"], crit["notifies"]), (["anyone in the org"], ["a", "b"]))

    def test_bad_permission_or_item(self) -> None:
        with self.assertRaises(ValueError):
            policy.who_can("merge", "proj#1", cfg(), PolicyGH())
        with self.assertRaises(ValueError):
            policy.parse_item("proj-1", "sensein")


class ReleasePathTests(unittest.TestCase):
    def test_publishing_workflow_branches_and_tags(self) -> None:
        gh = PolicyGH(workflows={"sensein/proj": {"rel.yml": PUBLISH_WF, "pub.yml": "on:\n  release:\n    types: [published]\nsteps:\n - run: twine upload x\n",
                                                  "tests.yml": "on:\n  push:\n    branches: [dev]\n"}})
        r = policy.release_paths(gh, cfg(), "proj")
        self.assertEqual([b["name"] for b in r["branches"]], ["alpha", "main"])  # dev only runs tests
        self.assertTrue(r["tags"])
        self.assertEqual(r["source"], "workflows")

    def test_fallback_and_override(self) -> None:
        gh = PolicyGH(branches=("main", "alpha", "trunk"), default="trunk")
        r = policy.release_paths(gh, cfg(), "proj")
        self.assertEqual([b["name"] for b in r["branches"]], ["trunk", "main", "alpha"])
        self.assertIn("fallback", r["source"])
        c = cfg()
        c["release"] = {"branches": {"proj": ["stable"]}}
        self.assertEqual([b["name"] for b in policy.release_paths(gh, c, "proj")["branches"]], ["stable"])


class DecisionsTests(unittest.TestCase):
    def test_approvals_clears_and_config_changes(self) -> None:
        gh = PolicyGH()
        gh.search = [{"number": 4, "repository_url": "https://api.github.com/repos/sensein/proj", "html_url": "u"}]
        gh.reviews = {"4": [{"user": {"login": "Tek"}, "state": "APPROVED", "submitted_at": "2026-11-20T00:00:00Z", "html_url": "r"},
                            {"user": {"login": "tek"}, "state": "COMMENTED", "submitted_at": "2026-11-21T00:00:00Z"}]}
        gh.comments = [{"user": {"login": "tek"}, "body": "ok <!-- colab-security-clear item=sensein/proj#2 -->",
                        "created_at": "2026-11-22T00:00:00Z", "updated_at": "2026-11-22T00:00:00Z", "html_url": "c"}]
        gh.commits = [{"sha": "abc123def4567", "commit": {"author": {"date": "2026-11-23T00:00:00Z"}, "message": "stewards: add x\n\nbody"},
                       "html_url": "k"}]
        d = policy.decisions(gh, cfg(), "@Tek", "2026-11-01T00:00:00Z")
        self.assertEqual([a["item"] for a in d["approvals"]], ["sensein/proj#4"])
        self.assertEqual([c["item"] for c in d["clears"]], ["sensein/proj#2"])
        self.assertEqual(d["config_changes"][0]["message"], "stewards: add x")

    def test_cmds_print_json(self) -> None:
        gh = PolicyGH(items={("sensein/proj", 5): pr("a")})
        out, err = io.StringIO(), io.StringIO()
        self.assertEqual(colab.cmd_who_can(cfg(), "approve", "proj#5", client=(sync, gh), out=out, err=err), 0)
        self.assertEqual(json.loads(out.getvalue())["eligible"], ["b"])
        out = io.StringIO()
        self.assertEqual(colab.cmd_release_paths(cfg(), "proj", client=(sync, gh), out=out, err=io.StringIO()), 0)
        out = io.StringIO()
        self.assertEqual(colab.cmd_decisions(cfg(), "a", "30d", client=(sync, gh), out=out, err=io.StringIO()), 0)
        self.assertEqual(json.loads(out.getvalue())["login"], "a")
        self.assertEqual(colab.cmd_who_can(cfg(), "approve", "proj#5", at="2026-01-01", client=(sync, gh),
                                           out=io.StringIO(), err=io.StringIO()), 2)  # no history without a clone


if __name__ == "__main__":
    unittest.main()
