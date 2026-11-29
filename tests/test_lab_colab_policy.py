"""Roles as relationships (lab-colab policy): who-can, release paths, decisions. No network: an in-memory fake."""
from __future__ import annotations

import base64
import io
import json
import unittest
import urllib.error
from pathlib import Path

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


class FailClosedTests(unittest.TestCase):
    def test_missing_item_is_an_error_not_every_lead(self) -> None:
        with self.assertRaises(ValueError):
            policy.who_can("approve", "proj#999", cfg(), PolicyGH())
        err = io.StringIO()
        self.assertEqual(colab.cmd_who_can(cfg(), "approve", "proj#999", client=(sync, PolicyGH()), out=io.StringIO(), err=err), 2)

    def test_read_errors_fall_back_to_common_release_branches(self) -> None:
        class Broken(PolicyGH):
            def get(self, path, cache=False, conditional=True):
                if "/contents/.github/workflows" in path:
                    raise urllib.error.HTTPError(path, 403, "rate limited", {}, None)
                return super().get(path, cache, conditional)
        r = policy.release_paths(Broken(branches=()), cfg(), "proj")
        self.assertTrue(r["incomplete"])
        self.assertEqual([b["name"] for b in r["branches"]][:3], ["main", "master", "alpha"])

    def test_tag_or_release_only_publishers_still_flag_the_default_branch(self) -> None:
        for text in ("on:\n  release:\n    types: [published]\njobs:\n  p:\n    steps:\n      - run: uv publish\n",
                     "on:\n  push:\n    tags: ['v*']\njobs:\n  p:\n    steps:\n      - run: twine upload d\n"):
            r = policy.release_paths(PolicyGH(workflows={"sensein/proj": {"pub.yml": text}}), cfg(), "proj")
            self.assertTrue(r["tags"])
            self.assertIn("main", [b["name"] for b in r["branches"]])

    def test_a_docker_tags_input_is_not_a_tag_trigger(self) -> None:
        text = "on:\n  push:\n    branches: [main]\njobs:\n  b:\n    steps:\n      - uses: docker/build-push-action@v5\n        with:\n          tags: x:latest\n"
        r = policy.release_paths(PolicyGH(workflows={"sensein/proj": {"img.yml": text}}), cfg(), "proj")
        self.assertFalse(r["tags"])
        self.assertEqual([b["name"] for b in r["branches"]], ["main"])

    def test_globs_and_comments_in_branch_lists(self) -> None:
        text = "on:\n  push:\n    branches:\n      - main # prod\n      - alpha\n  pull_request:\n    branches: [main, 'release/**']\nsteps:\n - run: uv publish\n"
        r = policy.release_paths(PolicyGH(workflows={"sensein/proj": {"rel.yml": text}}), cfg(), "proj")
        names = [b["name"] for b in r["branches"]]
        self.assertEqual(sorted(names), ["alpha", "main", "release/**"])
        self.assertTrue(policy.matches_release("release/1.x", r))
        self.assertFalse(policy.matches_release("feature/x", r))

    def test_tracker_with_a_variable_branch_or_other_case_still_counts(self) -> None:
        for text in ("- run: gh api repos/SenseIn/Tools/commits/main\n", "- run: gh api repos/sensein/tools/commits/${{ env.B }}\n",
                     "- run: git ls-remote https://github.com/sensein/tools.git\n"):
            r = policy.release_paths(PolicyGH(workflows={"sensein/plugins": {"t.yml": text}}), cfg(), "tools")
            self.assertTrue(r["tracked"], text)
            self.assertIn("main", [b["name"] for b in r["branches"]])

    def test_more_than_100_files_counts_as_touching_trust_paths(self) -> None:
        class Many(PolicyGH):
            def get(self, path, cache=False, conditional=True):
                if "/pulls/8/files" in path:
                    return [{"filename": f"src/f{i}.py"} for i in range(100)]
                return super().get(path, cache, conditional)
        r = policy.who_can("approve", "proj#8", cfg(), Many(items={("sensein/proj", 8): pr("a")}))
        self.assertTrue(r["touches_trust_paths"])
        self.assertIn("not every changed file could be read", r["needs"])

    def test_a_rename_out_of_a_trust_path_counts(self) -> None:
        class Renamed(PolicyGH):
            def get(self, path, cache=False, conditional=True):
                if "/pulls/9/files" in path:
                    return [{"filename": "docs/x.yml", "previous_filename": ".github/workflows/x.yml"}]
                return super().get(path, cache, conditional)
        self.assertTrue(policy.who_can("approve", "proj#9", cfg(), Renamed(items={("sensein/proj", 9): pr("a")}))["touches_trust_paths"])

    def test_no_other_space_lead_falls_back_to_group_leads(self) -> None:
        c = cfg(leads=["boss"])
        c["spaces"]["proj"]["stewards"] = ["a"]
        r = policy.who_can("approve", "proj#5", c, PolicyGH(items={("sensein/proj", 5): pr("a")}))
        self.assertEqual(r["eligible"], ["boss"])
        self.assertIn("group leads", r["relations"]["lead"])

    def test_critical_on_a_group_wide_repo_notifies_group_leads_too(self) -> None:
        c = cfg(leads=["boss"])
        c["spaces"]["infra"]["repos"] = ["tools", "lab-colab"]
        r = policy.who_can("critical", "lab-colab#3", c, PolicyGH(items={("sensein/lab-colab", 3): pr("x")}))
        self.assertIn("boss", r["notifies"])
        self.assertIn("me", r["notifies"])

    def test_override_must_be_a_list_and_matches_any_case(self) -> None:
        c = cfg()
        c["release"] = {"branches": {"Proj": "stable"}}
        with self.assertRaises(ValueError):
            policy.release_paths(PolicyGH(), c, "proj")
        c["release"] = {"branches": {"Proj": ["stable"]}}
        self.assertEqual([b["name"] for b in policy.release_paths(PolicyGH(), c, "proj")["branches"]], ["stable"])

    def test_decisions_note_truncation(self) -> None:
        gh = PolicyGH()
        gh.search = [{"number": i, "repository_url": "https://api.github.com/repos/sensein/proj"} for i in range(50)]
        d = policy.decisions(gh, cfg(), "tek", "2026-11-01T00:00:00Z", budget_pages=1)
        self.assertIn("more than 50 reviewed PRs", d["notes"][0])
        gh.commits = [{"sha": "a", "commit": {"author": {"date": "x"}, "message": ""}}]
        self.assertEqual(policy.decisions(PolicyGH(), cfg(), "tek", "2026-11-01")["config_changes"], [])
        gh2 = PolicyGH()
        gh2.commits = [{"sha": "a", "commit": {"author": {"date": "x"}, "message": ""}}]
        self.assertEqual(policy.decisions(gh2, cfg(), "tek", "2026-11-01")["config_changes"][0]["message"], "")


class AtTests(unittest.TestCase):
    def test_config_at_reads_history_and_rejects_bad_dates(self) -> None:
        import os
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@x", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@x"}
            run = lambda *a, **kw: subprocess.run(["git", "-C", d, *a], check=True, capture_output=True, env={**env, **kw})
            run("init", "-q")
            os.makedirs(f"{d}/.colab")
            for date, lead in (("2026-01-01T12:00:00+00:00", "old"), ("2026-06-01T12:00:00+00:00", "new")):
                with open(f"{d}/.colab/config.toml", "w") as fh:
                    fh.write(f'[org]\nname = "sensein"\nmeta_repo = "lab-colab"\nleads = ["{lead}"]\n')
                run("add", ".")
                run("commit", "-qm", lead, GIT_AUTHOR_DATE=date, GIT_COMMITTER_DATE=date)
            path = Path(f"{d}/.colab/config.toml")
            self.assertEqual(policy.config_at(path, "2026-03-01")["org"]["leads"], ["old"])
            self.assertEqual(policy.config_at(path, "2026-07-01")["org"]["leads"], ["new"])
            self.assertIsNone(policy.config_at(path, "2025-01-01"))
            with self.assertRaises(ValueError):
                policy.config_at(path, "garbagexx")


class BlockingAndCriticalTests(unittest.TestCase):
    def test_blocked_people_are_read_from_named_lines(self) -> None:
        text = "intro\nBlocks: @Wilke0818, @kab\n- **Waiting on:** @satra for A1\nnot @noone here"
        self.assertEqual(policy.blocked_people(text), ["kab", "satra", "wilke0818"])
        self.assertEqual(policy.blocked_people("no names"), [])

    def test_critical_goes_to_the_space_repo_or_private_meta_when_sensitive(self) -> None:
        class Vis(PolicyGH):
            def get(self, path, cache=False, conditional=True):
                if path == "/repos/sensein/proj":
                    return {"visibility": "public"}
                return super().get(path, cache, conditional)
        c = cfg()
        p = policy.critical_issue(c, Vis(), "proj", "main is broken", "CI red since 10:00")
        self.assertEqual((p["repo"], p["leads"], p["routed_private"]), ("sensein/proj", ["a", "b"], False))
        self.assertIn("@a @b", p["body"])
        p = policy.critical_issue(c, Vis(), "proj", "token leaked", "rotate it", sensitive=True)
        self.assertEqual(p["repo"], "sensein/lab-colab")
        self.assertTrue(p["routed_private"])
        with self.assertRaises(ValueError):
            policy.critical_issue(c, Vis(), "nope", "x", "y")
        with self.assertRaises(ValueError):
            policy.critical_issue(c, Vis(), "proj", "x", "y", repo="tools")

    def test_cmd_critical_shows_first_posts_only_with_post_and_refuses_a_leak(self) -> None:
        class Rec(PolicyGH):
            sent = []
            def send(self, method, path, body):
                self.sent.append((method, path, body["title"]))
                return {"html_url": "u"}
        gh = Rec()
        self.assertEqual(colab.cmd_critical(cfg(), "proj", "down", "x", client=(sync, gh), out=io.StringIO(), err=io.StringIO()), 0)
        self.assertEqual(gh.sent, [])
        self.assertEqual(colab.cmd_critical(cfg(), "proj", "down", "x", post=True, client=(sync, gh), out=io.StringIO(), err=io.StringIO()), 0)
        self.assertEqual(gh.sent, [("POST", "/repos/sensein/proj/issues", "[critical] down")])
        leak = "token ghp_" + "a" * 36
        self.assertEqual(colab.cmd_critical(cfg(), "proj", "down", leak, post=True, client=(sync, gh), out=io.StringIO(), err=io.StringIO()), 3)
        self.assertEqual(len(gh.sent), 1)


class Piece2ReviewTests(unittest.TestCase):
    def test_emails_teams_code_blocks_and_trailing_hyphens(self) -> None:
        self.assertEqual(policy.blocked_people("Blocks: me@example.com"), [])
        self.assertEqual(policy.blocked_people("Blocks: @org/team"), [])
        self.assertEqual(policy.blocked_people("```\nBlocks: @x\n```\nBlocks: @y"), ["y"])
        self.assertEqual(policy.blocked_people("> Blocks: @v"), [])

    def test_mentions_in_free_text_are_neutralised(self) -> None:
        class Vis(PolicyGH):
            def get(self, path, cache=False, conditional=True):
                return {"visibility": "private"} if path.startswith("/repos/sensein/") and path.count("/") == 3 else super().get(path, cache, conditional)
        p = policy.critical_issue(cfg(), Vis(), "proj", "ping @everyone\nnow", "cc @stranger, mail me@x.org")
        self.assertIn("@a @b:", p["body"])
        self.assertNotIn("@everyone", p["body"].replace("@​", "#"))
        self.assertNotIn("@stranger", p["body"].replace("@​", "#"))
        self.assertIn("me@x.org", p["body"])  # emails untouched
        self.assertNotIn("\n", p["title"])

    def test_refusals_no_leads_public_meta_group_repo_and_send_failure(self) -> None:
        c = cfg()
        c["spaces"]["proj"]["stewards"] = []
        self.assertIn("no leads", " ".join(policy.critical_issue(c, PolicyGH(), "proj", "x", "y")["problems"]))
        class PublicMeta(PolicyGH):
            def get(self, path, cache=False, conditional=True):
                return {"visibility": "public"} if path.count("/") == 3 and path.startswith("/repos/") else super().get(path, cache, conditional)
        self.assertIn("needs a private repo", " ".join(policy.critical_issue(cfg(), PublicMeta(), "proj", "x", "y", sensitive=True)["problems"]))
        with self.assertRaises(ValueError):
            policy.critical_issue(cfg(), PolicyGH(), "group", "x", "y", repo="tools")
        class Refuses(PolicyGH):
            def send(self, method, path, body):
                raise urllib.error.HTTPError(path, 410, "issues disabled", {}, None)
        err = io.StringIO()
        self.assertEqual(colab.cmd_critical(cfg(), "proj", "down", "x", post=True, client=(sync, Refuses()), out=io.StringIO(), err=err), 1)
        self.assertIn("not opened", err.getvalue())
        self.assertEqual(colab.cmd_critical(c, "proj", "down", "x", post=True, client=(sync, PolicyGH()), out=io.StringIO(), err=io.StringIO()), 2)
