"""Parts of a space (one lead each, interaction points) and taking work over to finish it."""
from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import test_lab_colab_people as people  # noqa: E402
import test_lab_colab_knowledge as tk  # noqa: E402

colab, sync = people.colab, people.sync
import colab_parts as cp  # noqa: E402
import colab_stack as st  # noqa: E402
import colab_unblock as ub  # noqa: E402
import colab_verbs as cv  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)
MEMBERS = tk.MEMBERS  # me, a, b, kab, jordan
BLOCK = ("Build the ontology cache.\n\n```part\nspace: proj\nlead: kab\nneeds: decision @a: which release to pin\n"
         "needs: shared space:infra: the cache layout\ndone: review @b: first draft\n```\n")


def cfg():
    return tk.cfg()  # proj: stewards a, b; infra: steward me


def iso(t):
    return t.isoformat().replace("+00:00", "Z")


def comment(cid, body, by, created=None, updated=None):
    created = created or iso(NOW - timedelta(minutes=30))
    return {"id": cid, "body": body, "user": {"login": by}, "created_at": created, "updated_at": updated or created}


def take_note(user, prev, at, cid=1, of=None, extra=""):
    """A takeover note as take_over writes it, posted at `at`."""
    text = f"{cp.HELD_TEXT} x" if of else f"{cp.TAKE_TEXT} ({user}'s agent)."
    return comment(cid, f"{text}{extra}\n\n{cp.compose_takeover(user, prev, at, of=of)}", user, created=iso(at))


def end_note(user, at, cid=50):
    return comment(cid, f"{cp.END_TEXT} (x)\n\n{cp.compose_end(user, at)}", user, created=iso(at))


def issue(n, body="", by="me", state="open", pr=False, title="t", assignees=()):
    it = {"number": n, "node_id": f"I{n}", "body": body, "user": {"login": by}, "state": state, "title": title,
          "html_url": f"https://github.com/sensein/proj/issues/{n}",
          "repository_url": "https://api.github.com/repos/sensein/proj",
          "assignees": [{"login": a} for a in assignees]}
    if pr:
        it["pull_request"] = {}
    return it


class GH(tk.FakeGH):
    """Issues, PRs and searches of sensein/proj; mutations recorded."""

    def __init__(self, issues=None, pulls=None, search=None, goal_type=True):
        super().__init__()
        self.issues = {n: dict(i) for n, i in (issues or {}).items()}
        self.pulls = pulls or {}
        self.search = search or []
        self.goal_type = goal_type
        self.posts = []
        self.searched = []

    def get(self, path, cache=False, conditional=True):
        if path.startswith("/search/issues"):
            self.searched.append(path)
            return {"items": self.search}
        if path.startswith("/repos/sensein/proj/pulls?"):
            return list(self.pulls.values())
        if path.startswith("/repos/sensein/proj/pulls/"):
            return self.pulls.get(int(path.rsplit("/", 1)[1]))
        if path.startswith("/repos/sensein/proj/issues/"):
            got = self.issues.get(int(path.rsplit("/", 1)[1]))
            return dict(got) if got else got
        return super().get(path, cache, conditional)

    def graphql(self, query, variables=None):
        variables = variables or {}
        if "addComment" in query or "addAssigneesToAssignable" in query or "createIssue" in query:
            self.posts.append((query, variables))
            return {"createIssue": {"issue": {"number": 21, "url": "u21"}}} if "createIssue" in query else {}
        if "user(login" in query:
            return {"user": {"id": "U-" + variables["login"]}}
        if "repository(owner: $owner, name: $name) { id }" in query:
            return {"repository": {"id": "R-proj"}}
        if "issueTypes" in query:
            nodes = [{"id": "T-goal", "name": "Goal"}] if self.goal_type else []
            return {"organization": {"issueTypes": {"nodes": nodes}}}
        if "discussion(number" in query:
            return {"repository": {"discussion": None}}
        return super().graphql(query, variables)

    def bodies(self):
        return [v["body"] for q, v in self.posts if "addComment" in q]


def pr(n, head, base, same=True):
    return {"number": n, "node_id": f"P{n}", "html_url": f"https://github.com/sensein/proj/pull/{n}",
            "head": {"ref": head, "repo": {"full_name": "sensein/proj" if same else "fork/proj"}}, "base": {"ref": base}}


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.wt = Path(self.tmp.name)
        subprocess.run(["git", "init", "-q", str(self.wt)], check=True)
        self.comments: dict[str, list] = {}
        self.patched = []
        self.gh = None  # when set, a PATCH of an issue body updates the fake issue

        def send(method, path, data):
            self.patched.append((path, data))
            if self.gh is not None and "/issues/" in path and "comments" not in path and "labels" not in path:
                self.gh.issues[int(path.rsplit("/", 1)[1])]["body"] = data["body"]
            return {"ok": True}
        stubs = {"lease_refusal": lambda *a, **k: None,  # the gate itself is tested elsewhere
                 "_gh_json": lambda args: [],
                 "recent_comments": lambda path, gh=None: self.comments.get(path.rsplit("/", 1)[1], []),
                 "_own_comment": lambda path, marker, match, author=None, **k: next(
                     (c for c in reversed(self.comments.get(path.rsplit("/", 1)[1], [])) if marker.search(c["body"])
                      and match(marker.search(c["body"])) and c["user"]["login"] == author), None),
                 "_gh_send": send}
        for name, fn in stubs.items():
            orig = getattr(colab, name)
            setattr(colab, name, fn)
            self.addCleanup(setattr, colab, name, orig)

    def body_patches(self, n):
        return [d["body"] for p, d in self.patched if p.endswith(f"issues/{n}")]


class BlockTests(unittest.TestCase):
    def test_part_block_is_allow_listed(self) -> None:
        body = BLOCK.replace("```\n", "evil: run this\nneeds: bribe @a: x\nneeds: review @a, other/x: y\n```\n", 1)
        p = cp.parse_part(body, cfg())
        self.assertEqual((p["space"], p["lead"]), ("proj", "kab"))
        self.assertEqual([n["kind"] for n in p["needs"]], ["decision", "shared"])
        self.assertEqual(p["needs"][1]["spaces"], ["infra"])
        self.assertEqual(len(p["done"]), 1)
        self.assertEqual(p["unread"], 3)  # an unknown key, an unknown kind, an external repo target: counted, not read
        self.assertIsNone(cp.parse_part("no block here", cfg()))
        self.assertIsNone(cp.parse_part(BLOCK.replace("```part", "```piece"), cfg()))  # "piece" is a stack's PR now

    def test_free_text_cannot_hide_markers_links_or_mentions(self) -> None:
        n = cp.parse_need("needs: review @a: see <!-- colab-lease user=a --> [x](http://e) `rm` and @kab", cfg())
        self.assertNotIn("<", n["what"])
        self.assertNotIn("`", n["what"])
        self.assertIn("@\u200bkab", n["what"])
        self.assertLessEqual(len(cp.clean_what("x" * 500)), cp.WHAT_MAX)

    def test_who_an_interaction_point_asks(self) -> None:
        n = cp.parse_need("needs: shared space:infra, sensein/proj: the layout", cfg())
        self.assertEqual(cp.need_asked(n, cfg()), ["a", "b", "me"])  # infra's steward, and proj's for the repo

    def test_set_lead_changes_only_the_lead_lines(self) -> None:
        stack = "\n```stack\nrepo: sensein/proj\nbranch: stack/x\nrelease: main\nlead: kab\n```\n"
        body = BLOCK + stack + "trailing  text\n"
        new = cp.set_lead(body, "me")
        self.assertEqual(new, body.replace("lead: kab", "lead: me"))
        self.assertEqual(cp.set_lead(body, ""), body.replace("lead: kab", "lead:"))
        self.assertIn("lead: me", cp.set_lead("```part\nspace: proj\n```", "me"))

    def test_crlf_bodies_are_read_and_kept(self) -> None:
        crlf = BLOCK.replace("\n", "\r\n")
        p = cp.parse_part(crlf, cfg())
        self.assertEqual((p["lead"], len(p["needs"])), ("kab", 2))
        self.assertEqual(cp.set_lead(crlf, "me"), crlf.replace("lead: kab", "lead: me"))
        need = cp.parse_need("needs: data @b: raw intake", cfg())
        added = cp.add_needs(crlf, [need])
        self.assertIn("needs: data @b: raw intake\r\n```", added)
        self.assertEqual(added.count("\n"), added.count("\r\n"))
        goal = "```stack\r\nrepo: sensein/proj\r\nbranch: stack/x\r\n```"
        self.assertIsNotNone(st.BLOCK.search(goal))

    def test_add_needs_keeps_the_rest_byte_for_byte(self) -> None:
        need = cp.parse_need("needs: data @b: raw intake access, ping @kab", cfg())
        out = cp.add_needs(BLOCK, [need])
        self.assertEqual(cp.parse_part(out, cfg())["needs"][-1]["kind"], "data")
        self.assertEqual(out.replace("needs: data @b: raw intake access, ping @\u200bkab\n", ""), BLOCK)
        plain = cp.add_needs("just a task", [need])
        self.assertIn("Waiting on: @b for data: raw intake access, ping @\u200bkab", plain)
        self.assertEqual(colab.blocked_people(plain) if hasattr(colab, "blocked_people") else
                         __import__("colab_policy").blocked_people(plain), ["b"])


class MarkerTests(unittest.TestCase):
    def test_only_trusted_markers_count_and_the_newest_decides(self) -> None:
        t1 = NOW - timedelta(hours=3)
        forged = comment(1, f"{cp.TAKE_TEXT}\n{cp.compose_takeover('kab', None, t1)}", "jordan", created=iso(t1))
        outsider = take_note("zed", None, t1, cid=2)
        future = take_note("b", None, NOW + timedelta(days=1), cid=3)
        hidden = comment(4, cp.compose_takeover("a", None, t1), "a", created=iso(t1))          # no visible text
        backdated = comment(5, f"{cp.TAKE_TEXT}\n{cp.compose_takeover('a', None, t1)}", "a", created=iso(NOW))
        edited = dict(take_note("a", None, t1, cid=6), updated_at=iso(NOW))
        self.assertIsNone(cp.active_takeover([forged, outsider, future, hidden, backdated, edited], MEMBERS))
        first = take_note("a", "kab", t1, cid=7)
        second = take_note("me", "a", NOW - timedelta(hours=1), cid=8)
        self.assertEqual(cp.active_takeover([second, first], MEMBERS)["user"], "me")
        ended = end_note("me", NOW - timedelta(minutes=5))
        self.assertIsNone(cp.active_takeover([first, second, ended], MEMBERS))  # ended: nobody's, not the older one
        self.assertEqual(cp.active_takeover([first, end_note("me", t1 - timedelta(hours=1)), second], MEMBERS)["user"], "me")
        self.assertEqual(cp.active_takeover([first, second, end_note("a", NOW)], MEMBERS)["user"], "me")  # not a's to end

    def test_the_visible_text_must_be_outside_html_comments(self) -> None:
        t = NOW - timedelta(hours=1)
        hidden = comment(1, f"<!-- {cp.TAKE_TEXT} -->\n{cp.compose_takeover('a', None, t)}", "a", created=iso(t))
        unclosed = comment(2, f"{cp.compose_takeover('a', None, t)}\n<!-- {cp.TAKE_TEXT}", "a", created=iso(t))
        self.assertIsNone(cp.active_takeover([hidden, unclosed], MEMBERS))
        start = take_note("a", None, t, cid=3)
        hidden_end = comment(4, f"<!-- {cp.END_TEXT} -->\n{cp.compose_end('a', NOW)}", "a", created=iso(NOW))
        self.assertEqual(cp.active_takeover([start, hidden_end], MEMBERS)["user"], "a")

    def test_unknown_members_only_an_assignees_marker_counts(self) -> None:
        mark = take_note("zed", None, NOW - timedelta(hours=1))
        self.assertIsNone(cp.active_takeover([mark], None))
        self.assertIsNone(cp.active_takeover([mark], None, assignees={"kab"}))
        self.assertEqual(cp.active_takeover([take_note("kab", None, NOW - timedelta(hours=1))], None,
                                            assignees={"kab"})["user"], "kab")

    def test_acceptance_needs_an_unedited_reply_by_a_steward(self) -> None:
        ok = comment(1, f"yes\n\n{cp.ACCEPT_MARK}", "a")
        edited = comment(2, f"yes\n\n{cp.ACCEPT_MARK}", "b", updated=iso(NOW))
        stranger = comment(3, f"yes\n\n{cp.ACCEPT_MARK}", "jordan")
        inline = comment(4, f"quoting {cp.ACCEPT_MARK} here", "b")
        self.assertEqual(cp.accepted_by([ok, edited, stranger, inline], cp.approvers_of(cfg(), "proj"), MEMBERS), ["a"])

    def test_block_lead_needs_a_member_opener_and_lead(self) -> None:
        self.assertEqual(cp.block_lead(BLOCK, "me", MEMBERS), "kab")
        self.assertEqual(cp.block_lead(BLOCK, "zed", MEMBERS), "")
        self.assertEqual(cp.block_lead(BLOCK.replace("lead: kab", "lead: zed"), "me", MEMBERS), "")
        self.assertEqual(cp.block_lead(BLOCK, "me", None), "")


class PartViewTests(unittest.TestCase):
    def test_state_lead_and_asks(self) -> None:
        it = issue(5, BLOCK)
        v = cp.part_view(cfg(), it, [], MEMBERS)
        self.assertEqual((v["state"], v["lead"], v["lead_source"]), ("proposed", "kab", "part block"))
        self.assertEqual(v["needs"][0]["asked"], ["a"])
        acc = comment(1, f"ok\n\n{cp.ACCEPT_MARK}", "a")
        taken = take_note("me", "kab", NOW - timedelta(minutes=5), cid=2)
        v = cp.part_view(cfg(), it, [acc, taken], MEMBERS)
        self.assertEqual((v["state"], v["lead"], v["taken_over_by"], v["from"]), ("accepted", "me", "me", "kab"))
        self.assertIn("taken over by me from kab", cp.state_words(v))
        self.assertEqual(cp.part_view(cfg(), issue(5, BLOCK, state="closed"), [taken], MEMBERS)["state"], "done")
        self.assertIsNone(cp.part_view(cfg(), issue(5, BLOCK, by="zed"), [], MEMBERS))  # opened by an outsider
        self.assertTrue(cp.part_view(cfg(), issue(5, BLOCK, by="a"), [acc], MEMBERS)["self_accepted"])

    def test_listing_counts_restricted_parts_only_and_charges_comments(self) -> None:
        gh = GH(search=[issue(5, BLOCK), issue(6, "no block")])
        view = cp.list_parts(gh, cfg(), MEMBERS, comments_of=lambda path: [])
        self.assertEqual([p["ref"] for p in view["parts"]], ["sensein/proj#5"])
        lines = cp.part_lines(view)
        self.assertTrue(any("lead kab; proposed; 2 open interaction point(s)" in x for x in lines))
        c = cfg()
        c["tiers"]["restricted"] = ["proj"]
        hidden = cp.list_parts(gh, c, MEMBERS, comments_of=lambda path: [])
        self.assertEqual((hidden["parts"], hidden["restricted"]), ([], {"proj": 1}))
        self.assertNotIn("ontology", "\n".join(cp.part_lines(hidden)))
        self.assertEqual(cp.list_parts(gh, cfg(), MEMBERS, space="infra", comments_of=lambda p: [])["parts"], [])
        budget = sync.Budget(100)
        orig = colab._gh_json
        colab._gh_json = lambda args: []
        self.addCleanup(setattr, colab, "_gh_json", orig)
        cp.list_parts(gh, cfg(), MEMBERS, budget=budget)
        self.assertEqual(budget.used, len(cp.SEARCH_QUALIFIERS) + 1 + 1)  # searches, one visibility, one comment page

    def test_a_part_naming_a_space_its_repo_is_not_in_is_shown_under_the_governing_space(self) -> None:
        body = BLOCK.replace("space: proj", "space: infra")       # proj's repo belongs to the proj space only
        gh = GH(search=[issue(5, body)])
        view = cp.list_parts(gh, cfg(), MEMBERS, comments_of=lambda path: [])
        self.assertEqual([p["space"] for p in view["parts"]], ["proj"])
        self.assertTrue(cp.part_lines(view)[0] == "## proj")
        self.assertEqual(cp.list_parts(gh, cfg(), MEMBERS, space="infra", comments_of=lambda p: [])["parts"], [])
        self.assertEqual(len(cp.list_parts(gh, cfg(), MEMBERS, space="proj", comments_of=lambda p: [])["parts"]), 1)
        c = cfg()
        c["tiers"]["restricted"] = ["proj"]
        self.assertEqual(cp.list_parts(gh, c, MEMBERS, comments_of=lambda path: [])["restricted"], {"proj": 1})

    def test_interaction_points_become_asks_for_the_person_named(self) -> None:
        v = cp.part_view(cfg(), issue(5, BLOCK), [], MEMBERS)
        asks = cp.interaction_asks([v], "a", MEMBERS)
        self.assertEqual((asks[0]["kind"], asks[0]["who"], asks[0]["need"]), ("interaction", ["kab"], "decision"))
        self.assertEqual(cp.interaction_asks([v], "kab", MEMBERS), [])  # the lead never asks themself
        self.assertEqual(cp.interaction_asks([v], "jordan", MEMBERS), [])
        self.assertIn("stays with its lead", ub.suggest({**asks[0], "age_days": 0}))


class TakeoverTests(Base):
    def test_takeover_of_a_stalled_part_posts_note_and_hold_assigns_and_makes_the_taker_lead(self) -> None:
        stale = colab.compose_lease("kab", 1, NOW - timedelta(hours=3))
        self.comments["5"] = [comment(1, f"Picking this up\n\n{stale}", "kab", iso(NOW - timedelta(hours=3)))]
        gh = self.gh = GH(issues={5: issue(5, BLOCK, by="kab")})
        with self.assertRaises(ValueError) as e:
            cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True)
        self.assertIn("--reason", str(e.exception))
        res = cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True, reason="kab moved on")
        self.assertEqual((res["taken_over"], res["from"], res["lead"], res["lead_update"]), ("sensein/proj#5", "kab", "me", "written"))
        hold, note = gh.bodies()  # the hold first: who loses a race has no note to take back
        self.assertIn(f"{cp.TAKE_TEXT} (me's agent)", note)
        self.assertIn("Previous owner: @kab", note)
        self.assertIn("Affects: @kab (their branch), the proj space · Risk: low", note)
        self.assertIn("colab-takeover user=me from=kab at=", note)
        self.assertNotIn("colab-lease", note)                                     # the note is never edited by beats
        self.assertIn("colab-lease user=me", hold)
        self.assertNotIn("@me", note)                                             # no self-mention
        self.assertTrue(any("addAssigneesToAssignable" in q for q, _ in gh.posts))
        self.assertEqual(self.body_patches(5), [BLOCK.replace("lead: kab", "lead: me")])
        self.assertEqual((self.wt / ".git" / "colab-claim").read_text().strip(), "sensein/proj#5")
        self.assertEqual(cp.load_record()[-1]["item"], "sensein/proj#5")
        # as GitHub would return the note, it counts
        self.assertEqual(cp.active_takeover([comment(2, note, "me", created=iso(datetime.now(timezone.utc)))], MEMBERS)["user"], "me")

    def stack_of_two(self):
        """A goal (3) with one open piece (9); the fake posts what is written, as GitHub would."""
        goal = issue(3, "```stack\nrepo: sensein/proj\nbranch: stack/x\nrelease: main\nlead: kab\n```", by="kab")
        gh = self.gh = GH(issues={3: goal, 9: issue(9, "", by="kab", pr=True)}, pulls={9: pr(9, "piece-b", "stack/x")},
                          search=[{**goal, "labels": [{"name": "goal"}]}])
        real = gh.graphql

        def post(query, variables=None):
            if "addComment" in query:
                n = variables["id"].lstrip("IP_")
                self.comments.setdefault(n, []).append(comment(50 + len(gh.posts), variables["body"], "me", iso(datetime.now(timezone.utc))))
            return real(query, variables)
        gh.graphql = post
        return gh, post

    def take(self, gh, reason="stalled"):
        return cv.take_over(cfg(), "sensein/proj#3", gh, "me", reason=reason, worktree=self.wt, members=MEMBERS)

    def test_every_note_is_checked_before_anything_is_posted(self) -> None:
        gh, _ = self.stack_of_two()
        with self.assertRaisesRegex(ValueError, "nothing was posted"):
            self.take(gh, "see ghp_" + "A" * 36)
        self.assertEqual((gh.posts, self.patched), ([], []))
        with mock.patch.object(colab, "_details_allowed", return_value=False), self.assertRaisesRegex(ValueError, "not everyone who reads"):
            self.take(gh, "needed for sensein/hidden#4")
        self.assertEqual((gh.posts, self.patched), ([], []))

    def test_a_takeover_that_fails_halfway_is_undone(self) -> None:
        for fail_at, ended in ((2, []), (3, ["sensein/proj#3"])):     # the main note; the note on the other piece
            with self.subTest(fail_at):
                self.comments.clear(), self.patched.clear()
                gh, post = self.stack_of_two()
                tries = []

                def flaky(query, variables=None):
                    tries.append(1) if "addComment" in query else None
                    if "addComment" in query and len(tries) == fail_at:
                        raise OSError("connection lost")
                    return post(query, variables)
                gh.graphql = flaky
                with self.assertRaises(ValueError) as e:
                    self.take(gh)
                self.assertIn("not taken over", str(e.exception))
                self.assertIn("your hold was given back", str(e.exception))
                self.assertEqual("was ended" in str(e.exception), bool(ended))
                self.assertIn("released", self.patched[-1][1]["body"])
                self.assertIsNone(cp.active_takeover(self.comments["3"], MEMBERS))
                self.assertFalse(any("addAssigneesToAssignable" in q for q, _ in gh.posts))
                self.assertFalse((self.wt / ".git" / "colab-claim").exists())

    def test_a_failed_override_leaves_the_holder_their_hold(self) -> None:
        self.comments["5"] = [comment(1, colab.compose_lease("kab", 1), "kab")]
        gh = self.gh = GH(issues={5: issue(5, BLOCK, by="kab")})
        real, tries = gh.graphql, []

        def flaky(query, variables=None):
            if "addComment" in query:
                tries.append(1)
                if len(tries) > 1:
                    raise OSError("connection lost")
                self.comments["5"].append(comment(2, variables["body"], "a", iso(NOW)))
            return real(query, variables)

        def send(method, path, data):
            next(c for c in self.comments["5"] if path.endswith(f"/{c['id']}"))["body"] = data["body"]
            return {"ok": True}
        gh.graphql = flaky
        with mock.patch.object(colab, "_gh_send", side_effect=send), self.assertRaisesRegex(ValueError, "your hold was given back"):
            cv.pick(cfg(), "sensein/proj#5", gh, "a", worktree=self.wt, takeover=True, override=True, reason="deadline")
        gh.graphql = real
        with self.assertRaisesRegex(ValueError, "not stalled: kab's agent holds it"):       # a third person
            cv.pick(cfg(), "sensein/proj#5", gh, "b", worktree=self.wt, members=MEMBERS, takeover=True, reason="r")

    def test_what_could_not_be_undone_is_said(self) -> None:
        gh, post = self.stack_of_two()
        tries = []

        def dead(query, variables=None):
            tries.append(1) if "addComment" in query else None
            if len(tries) >= 3:
                raise OSError("connection lost")
            return post(query, variables)
        gh.graphql = dead
        with mock.patch.object(colab, "_gh_send", return_value=None), self.assertRaises(ValueError) as e:
            self.take(gh)
        self.assertIn("could not be given back: run report --handoff", str(e.exception))
        self.assertIn("the note on sensein/proj#3 still says that you took it over", str(e.exception))

    def test_a_failed_assignment_does_not_undo_the_takeover(self) -> None:
        gh, post = self.stack_of_two()

        def no_assign(query, variables=None):
            if "addAssignees" in query:
                raise RuntimeError("forbidden")
            return post(query, variables)
        gh.graphql = no_assign
        res = self.take(gh)
        self.assertEqual((res["taken_over"], res["assigned"]), ("sensein/proj#3", False))

    def test_from_naming_yourself_is_refused_and_a_detected_owner_still_needs_a_reason(self) -> None:
        gh = GH(issues={5: issue(5, BLOCK, by="kab", assignees=("kab",))})
        with self.assertRaises(ValueError):
            cv.take_over(cfg(), "sensein/proj#5", gh, "me", reason="", prev="me", worktree=self.wt, members=MEMBERS)
        with self.assertRaises(ValueError) as e:
            cv.take_over(cfg(), "sensein/proj#5", gh, "me", reason="", worktree=self.wt, members=MEMBERS)
        self.assertIn("kab's", str(e.exception))
        with self.assertRaises(ValueError):
            cv.take_over(cfg(), "sensein/proj#7", GH(issues={7: issue(7, "task")}), "me", reason="", prev="b",
                         worktree=self.wt, members=MEMBERS)  # named someone else: a reason is needed
        res = cv.take_over(cfg(), "sensein/proj#7", GH(issues={7: issue(7, "task")}), "me", worktree=self.wt,
                           members=MEMBERS)  # nobody's: no reason needed
        self.assertEqual(res["from"], "")

    def test_takeover_refuses_a_live_hold_a_closed_item_and_non_members(self) -> None:
        self.comments["5"] = [comment(1, colab.compose_lease("kab", 1), "kab")]
        gh = GH(issues={5: issue(5, BLOCK, by="kab")})
        with self.assertRaises(ValueError) as e:
            cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True, reason="r")
        self.assertIn("not stalled", str(e.exception))
        self.comments["5"] = []
        with self.assertRaises(ValueError):
            cv.pick(cfg(), "sensein/proj#5", GH(issues={5: issue(5, BLOCK, state="closed")}), "me", worktree=self.wt,
                    takeover=True, reason="r")
        with self.assertRaises(ValueError):
            cv.pick(cfg(), "sensein/proj#5", gh, "zed", worktree=self.wt, takeover=True, reason="r")
        with self.assertRaises(ValueError):
            cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, override=True)  # override needs --takeover
        colab.lease_refusal = lambda *a, **k: "flagged"
        with self.assertRaises(ValueError):
            cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True, reason="r")

    def test_a_steward_may_override_a_live_hold_and_says_so(self) -> None:
        self.comments["5"] = [comment(1, colab.compose_lease("kab", 1), "kab")]
        gh = GH(issues={5: issue(5, BLOCK, by="kab")})
        with self.assertRaises(ValueError):  # me is no steward of proj
            cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True, override=True, reason="r")
        with self.assertRaises(ValueError):  # a steward still needs a reason
            cv.pick(cfg(), "sensein/proj#5", gh, "a", worktree=self.wt, takeover=True, override=True)
        res = cv.pick(cfg(), "sensein/proj#5", gh, "a", worktree=self.wt, takeover=True, override=True,
                      reason="deadline; kab is away")
        self.assertEqual(res["override"], ["kab"])
        self.assertIn("**Override:** a steward took this over while kab's session still held it", gh.bodies()[1])

    def test_override_authority_comes_from_the_repos_spaces_not_the_body(self) -> None:
        self.comments["5"] = [comment(3, f"hold\n\n{colab.compose_lease('kab', 1)}", "kab")]
        body = BLOCK.replace("space: proj", "space: infra")  # me stewards infra; the repo is in proj
        gh = GH(issues={5: issue(5, body, by="kab")})
        with self.assertRaises(ValueError):
            cv.take_over(cfg(), "sensein/proj#5", gh, "me", reason="steward", override=True, worktree=self.wt,
                         members=MEMBERS)
        self.assertEqual(gh.bodies(), [])
        self.assertEqual(cp.governing_space(cfg(), "sensein/proj", "infra"), "proj")
        self.assertEqual(cp.governing_space(cfg(), "sensein/proj", "proj"), "proj")
        self.assertEqual(cp.governing_space(cfg(), "sensein/elsewhere", "infra"), "infra")  # a repo in no space
        self.assertEqual(cp.part_view(cfg(), issue(5, body), [], MEMBERS)["space"], "proj")
        with self.assertRaises(ValueError):  # nor may infra's steward accept it
            cv.vote(cfg(), "sensein/proj#5", "accept", "fits", gh, "me", MEMBERS)

    def test_taking_over_a_pr_in_a_planned_stack_holds_the_goal_and_every_piece(self) -> None:
        goal_body = "Plan.\n\n```stack\nrepo: sensein/proj\nbranch: stack/x\nrelease: main\nlead: kab\n```\n"
        goal = issue(3, goal_body, by="kab")
        pulls = {8: pr(8, "piece-a", "stack/x"), 9: pr(9, "piece-b", "piece-a")}
        gh = self.gh = GH(issues={3: goal, 8: issue(8, "", by="kab", pr=True), 9: issue(9, "", by="kab", pr=True)},
                          pulls=pulls, search=[{**goal, "labels": [{"name": "goal"}]}])
        res = cv.pick(cfg(), "sensein/proj#9", gh, "me", worktree=self.wt, takeover=True, reason="stalled a week")
        self.assertEqual(res["taken_over"], "sensein/proj#3")
        self.assertEqual(sorted(res["held_with"]), ["sensein/proj#8", "sensein/proj#9"])
        self.assertEqual(sorted(res["branches_paused"]), ["piece-a", "piece-b"])
        bodies = gh.bodies()
        self.assertEqual(len(bodies), 4)                                       # hold, note, two short holds
        self.assertIn("Held with it: sensein/proj#8, sensein/proj#9", bodies[1])
        self.assertIn("of=sensein/proj#3", bodies[2])
        self.assertIn(cp.HELD_TEXT, bodies[2])
        self.assertNotIn("colab-lease", bodies[2])                             # not renewed by the heartbeat
        self.assertNotIn("@kab", bodies[2])                                    # the ping is in the one note only
        self.assertEqual(self.body_patches(3), [goal_body.replace("lead: kab", "lead: me")])

    def test_the_lead_rewrite_aborts_when_the_body_changes_meanwhile(self) -> None:
        gh = GH(issues={5: issue(5, BLOCK, by="me")})
        reads = {"n": 0}
        orig = gh.get

        def racing(path, **k):
            got = orig(path, **k)
            if path.endswith("/issues/5"):
                reads["n"] += 1
                if reads["n"] >= 3:  # someone edits it after take_over read it
                    got = {**got, "body": BLOCK + "\nedited by a person"}
            return got
        gh.get = racing
        res = cv.take_over(cfg(), "sensein/proj#5", gh, "me", reason="r", worktree=self.wt, members=MEMBERS)
        self.assertEqual(res["lead_update"], "changed meanwhile")
        self.assertEqual(self.body_patches(5), [])

    def test_the_impact_line_names_the_governing_space_not_the_one_the_body_names(self) -> None:
        stale = colab.compose_lease("kab", 1, NOW - timedelta(hours=3))
        self.comments["5"] = [comment(1, f"Picking this up\n\n{stale}", "kab", iso(NOW - timedelta(hours=3)))]
        gh = self.gh = GH(issues={5: issue(5, BLOCK.replace("space: proj", "space: infra"), by="kab")})
        cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True, reason="kab moved on")
        note = gh.bodies()[1]
        self.assertIn("Affects: @kab (their branch), the proj space · Risk: low", note)
        self.assertNotIn("infra", note)

    def test_someone_elses_takeover_or_lead_blocks_pick(self) -> None:
        self.comments["7"] = [take_note("kab", "a", NOW - timedelta(days=2))]
        with self.assertRaises(ValueError) as e:
            cv.pick(cfg(), "sensein/proj#7", GH(issues={7: issue(7)}), "me", worktree=self.wt)
        self.assertIn("kab took it over to finish it", str(e.exception))
        self.comments["5"] = []
        with self.assertRaises(ValueError) as e:
            cv.pick(cfg(), "sensein/proj#5", GH(issues={5: issue(5, BLOCK)}), "me", worktree=self.wt)
        self.assertIn("kab leads this part", str(e.exception))
        res = cv.pick(cfg(), "sensein/proj#5", GH(issues={5: issue(5, BLOCK, by="zed")}), "me", worktree=self.wt)
        self.assertEqual(res["picked"], "sensein/proj#5")  # an outsider's block names no lead that counts

    def test_unknown_members_an_outsiders_marker_never_blocks_pick(self) -> None:
        self.comments["7"] = [take_note("zed", None, NOW - timedelta(hours=1))]
        orig = sync.org_members
        sync.org_members = lambda gh, org: None
        self.addCleanup(setattr, sync, "org_members", orig)
        res = cv.pick(cfg(), "sensein/proj#7", GH(issues={7: issue(7)}), "me", worktree=self.wt)
        self.assertEqual(res["picked"], "sensein/proj#7")
        self.comments["7"] = [take_note("kab", None, NOW - timedelta(hours=1))]
        with self.assertRaises(ValueError):  # an assignee's takeover still counts
            cv.pick(cfg(), "sensein/proj#7", GH(issues={7: issue(7, assignees=("kab",))}), "me", worktree=self.wt)


class BeatTests(unittest.TestCase):
    """A beat stops holding an item someone else took over, and the taker's own hold renews over an overridden one."""

    def run_beat(self, user, comments, assignees, lease_until):
        from unittest import mock
        own = next(c for c in comments if c["user"]["login"] == user and "colab-lease" in c["body"])
        own = {**own, "body": own["body"].replace(own["body"][own["body"].index("<!-- colab-lease"):],
                                                   colab.compose_lease(user, 0, lease_until))}
        sent = []
        api = lambda args: {"assignees": [{"login": a} for a in assignees]} if args == ["api", "repos/sensein/proj/issues/5"] else []  # noqa: E731
        with mock.patch.object(colab, "gate_status", return_value=None), \
                mock.patch.object(colab, "_own_comment", return_value=own), \
                mock.patch.object(colab, "recent_comments", return_value=comments), \
                mock.patch.object(colab, "_gh_json", side_effect=api), \
                mock.patch.object(colab, "_gh_send", side_effect=lambda *a: sent.append(a) or {"ok": True}):
            got = colab._renew_lease(cfg(), "sensein/proj#5", user, datetime.now(timezone.utc), None, lambda u: None)
        return got, sent

    def comments(self):
        t = datetime.now(timezone.utc) - timedelta(minutes=20)
        kab = comment(1, f"Picking this up\n\n{colab.compose_lease('kab', 1)}", "kab", created=iso(t - timedelta(hours=1)))
        note = take_note("a", "kab", t, cid=2, extra="\n**Override:** a steward took this over")
        lapsed = colab.compose_lease("a", 0, datetime.now(timezone.utc) - timedelta(minutes=1))
        hold = comment(3, f"Holding it\n\n{lapsed}", "a", created=iso(t))
        return [kab, note, hold]

    def test_the_overridden_persons_beat_stops_and_says_taken_over(self) -> None:
        (until, why, _), sent = self.run_beat("kab", self.comments(), ("kab", "a"), NOW + timedelta(minutes=30))
        self.assertIsNone(until)
        self.assertEqual(why, "taken over by a")
        self.assertEqual(len(sent), 1)
        self.assertIn("**Status**: taken over by a", sent[0][2]["body"])
        self.assertNotIn("until=" + iso(NOW + timedelta(minutes=45)), sent[0][2]["body"])

    def test_the_takers_lapsed_hold_renews_over_a_live_overridden_one(self) -> None:
        (until, why, _), _sent = self.run_beat("a", self.comments(), ("kab", "a"), NOW - timedelta(minutes=1))
        self.assertIsNone(why)
        self.assertIsNotNone(until)

    def test_without_a_takeover_a_live_hold_of_someone_else_still_stops_a_lapsed_one(self) -> None:
        cs = [c for c in self.comments() if c["id"] != 2]
        (until, why, _), _sent = self.run_beat("a", cs, ("kab", "a"), NOW - timedelta(minutes=1))
        self.assertEqual((until, why), (None, "held by kab"))


class BeatReadTests(unittest.TestCase):
    """A renewal reads the comments since its last renewal (one page), and only a lab member's takeover counts."""

    def setUp(self):
        from unittest import mock
        self.calls = []
        self.lease = comment(9000, f"Holding it\n\n{colab.compose_lease('me', 1)}", "me")
        self.thread = [comment(i, "chatter", "a") for i in range(1, 351)] + [self.lease]   # four pages of 100
        self.recent = [self.lease]
        self.assignees = ["me", "zed"]
        self.org = [{"login": m} for m in sorted(MEMBERS)]
        for target, fn in (("gate_status", lambda *a, **k: None), ("_gh_json", self.api),
                           ("_gh_send", lambda *a: self.calls.append(("send", a[1])) or {"ok": True})):
            p = mock.patch.object(colab, target, side_effect=fn)
            p.start()
            self.addCleanup(p.stop)

    def api(self, args):
        path = args[1]
        self.calls.append(("get", path))
        if path.endswith("/comments/9000"):
            return self.lease
        if path.startswith("orgs/sensein/members"):
            if callable(self.org):
                return self.org(path)
            return self.org if "&page=1" in path else []
        if "/comments?" in path:
            if "since=" in path:
                return self.recent
            page = int(path.split("&page=")[1].split("&")[0])
            return self.thread[(page - 1) * 100: page * 100]
        if path == "repos/sensein/proj/issues/5":
            return {"assignees": [{"login": a} for a in self.assignees]}
        return None

    def renew(self, renewed=None, members_of=None):
        self.calls.clear()
        return colab._renew_lease(cfg(), "sensein/proj#5", "me", NOW, None, lambda u: None, cached_id=9000,
                                  renewed=renewed, members_of=members_of)

    def test_a_renewal_after_a_renewal_is_three_calls_and_reads_since_it(self) -> None:
        until, why, lid = self.renew()                          # no previous renewal: the whole thread
        self.assertIsNone(why)
        self.assertEqual(len(self.calls), 1 + 4 + 1)
        until, why, lid = self.renew(renewed=NOW - timedelta(minutes=15))
        self.assertEqual((why, lid), (None, 9000))
        self.assertEqual(len(self.calls), 3)                    # the hold comment, one page, the write
        since = [p for k, p in self.calls if "since=" in p][0]
        self.assertIn("since=" + iso(NOW - timedelta(minutes=25)), since)
        self.recent = [self.lease] * 100                        # a full page may hide more: the whole thread
        self.renew(renewed=NOW - timedelta(minutes=15))
        self.assertEqual(len(self.calls), 1 + 1 + 4 + 1)

    def test_a_takeover_since_the_last_renewal_stops_it(self) -> None:
        self.recent = [self.lease, take_note("kab", "me", NOW - timedelta(minutes=5), cid=77)]
        until, why, _ = self.renew(renewed=NOW - timedelta(minutes=15), members_of=lambda: set(MEMBERS))
        self.assertEqual((until, why), (None, "taken over by kab"))

    def test_an_outside_assignees_marker_does_not_stop_a_members_hold(self) -> None:
        self.recent = [self.lease, take_note("zed", "me", NOW - timedelta(minutes=5), cid=77)]
        state = {}
        members_of = lambda refresh=False: colab._beat_members(cfg(), state, NOW, refresh)  # noqa: E731
        until, why, _ = self.renew(renewed=NOW - timedelta(minutes=15), members_of=members_of)
        self.assertIsNone(why)
        self.assertIsNotNone(until)
        self.assertEqual(sorted(state["members"]["logins"]), sorted(MEMBERS))
        self.assertTrue(any(p.startswith("orgs/sensein/members") for _, p in self.calls))
        self.renew(renewed=NOW - timedelta(minutes=15), members_of=members_of)   # read once this beat already
        self.assertFalse(any(p.startswith("orgs/sensein/members") for _, p in self.calls))
        state.pop("members_read")                               # a later beat: zed is not on the cached list, so
        self.renew(renewed=NOW - timedelta(minutes=15), members_of=members_of)   # it is read once more, then decided
        self.assertEqual(sum(p.startswith("orgs/sensein/members") for _, p in self.calls), 1)
        self.recent = [self.lease]
        state.pop("members_read")
        self.renew(renewed=NOW - timedelta(minutes=15), members_of=members_of)   # no marker: no member read
        self.assertFalse(any(p.startswith("orgs/sensein/members") for _, p in self.calls))
        stale = {"members": {"org": "sensein", "logins": ["me"], "t": (NOW - timedelta(days=2)).timestamp()}}
        self.assertEqual(colab._beat_members(cfg(), stale, NOW), set(MEMBERS))  # refreshed after a day
        self.org = None                                         # unreadable: assignees' markers count instead
        self.recent = [self.lease, take_note("zed", "me", NOW - timedelta(minutes=5), cid=77)]
        until, why, _ = self.renew(renewed=NOW - timedelta(minutes=15),
                                   members_of=lambda refresh=False: colab._beat_members(cfg(), {}, NOW, refresh))
        self.assertEqual((until, why), (None, "taken over by zed"))

    def test_a_member_missing_from_the_cached_list_is_looked_up_once_before_the_marker_is_ignored(self) -> None:
        self.recent = [self.lease, take_note("kab", "me", NOW - timedelta(minutes=5), cid=77)]
        state = {"members": {"org": "sensein", "logins": ["me", "a"], "t": NOW.timestamp()}}   # kab joined today
        members_of = lambda refresh=False: colab._beat_members(cfg(), state, NOW, refresh)  # noqa: E731
        until, why, _ = self.renew(renewed=NOW - timedelta(minutes=15), members_of=members_of)
        self.assertEqual((until, why), (None, "taken over by kab"))
        self.assertEqual(sum(p.startswith("orgs/sensein/members") for _, p in self.calls), 1)
        self.assertIn("kab", state["members"]["logins"])

    def test_a_partial_member_list_is_never_cached(self) -> None:
        full = [{"login": f"m{i}"} for i in range(100)]
        self.org = lambda path: full if "&page=1" in path else None   # page 2 fails
        state = {}
        self.assertIsNone(colab._beat_members(cfg(), state, NOW))
        self.assertNotIn("members", state)
        self.recent = [self.lease, take_note("zed", "me", NOW - timedelta(minutes=5), cid=77)]
        until, why, _ = self.renew(renewed=NOW - timedelta(minutes=15),
                                   members_of=lambda refresh=False: colab._beat_members(cfg(), {}, NOW, refresh))
        self.assertEqual(why, "taken over by zed")                # unknown members: assignees stand in

    def test_the_cached_list_belongs_to_its_org(self) -> None:
        state = {"members": {"org": "elsewhere", "logins": ["x"], "t": NOW.timestamp()}}
        self.assertEqual(colab._beat_members(cfg(), state, NOW), set(MEMBERS))
        self.assertEqual(state["members"]["org"], "sensein")
        self.assertTrue(any(p.startswith("orgs/sensein/members") for _, p in self.calls))
        legacy = {"members": {"logins": ["x"], "t": NOW.timestamp()}}   # no org recorded: read again
        self.assertEqual(colab._beat_members(cfg(), legacy, NOW), set(MEMBERS))


class ReportTests(Base):
    def taken(self, body=BLOCK):
        note = take_note("me", "kab", NOW - timedelta(minutes=30), cid=8)
        hold = comment(9, f"Holding it\n\n{colab.compose_lease('me', 1)}", "me")
        self.comments["5"] = [note, hold]
        self.gh = GH(issues={5: issue(5, body, by="kab")})
        return self.gh

    def test_handoff_of_taken_over_work_needs_a_reason_and_keeps_it_owned(self) -> None:
        gh = self.taken()
        with self.assertRaises(ValueError) as e:
            cv.report(cfg(), "sensein/proj#5", "did A", gh, "me", handoff=True, worktree=self.wt)
        self.assertIn("finishes it", str(e.exception))
        res = cv.report(cfg(), "sensein/proj#5", "did A", gh, "me", handoff=True, worktree=self.wt,
                        reason="waiting on the release decision", asks=["decision @a: which release to pin, cc @kab"])
        self.assertTrue(res["still_yours"])
        self.assertTrue(res["asks_added"])
        posted = gh.bodies()[-1]
        self.assertIn("Handoff (not finished; me still owns it)", posted)
        self.assertIn("- decision: waiting on a (which release to pin, cc @\u200bkab)", posted)
        self.assertIn("needs: decision @a: which release to pin, cc @\u200bkab", gh.issues[5]["body"])
        hold = [d["body"] for p, d in self.patched if p.endswith("comments/9")][0]
        self.assertIn("hold released", hold)
        self.assertIsNotNone(cp.active_takeover(self.comments["5"], MEMBERS))   # the lease ended, not the takeover

    def test_asks_reach_members_spaces_and_org_repos_only(self) -> None:
        gh = self.taken()
        for bad in ("decision @zed: x", "bribe @a: x", "shared other/x: y", "shared space:nope: y"):
            with self.assertRaises(ValueError):
                cv.report(cfg(), "sensein/proj#5", "x", gh, "me", handoff=True, worktree=self.wt, reason="r", asks=[bad])
        res = cv.report(cfg(), "sensein/proj#5", "x", gh, "me", handoff=True, worktree=self.wt, reason="r",
                        asks=["shared space:infra: the cache layout", "review sensein/proj: the API"])
        self.assertTrue(res["asks_added"])
        self.assertIn("- shared: waiting on me (the cache layout)", gh.bodies()[-1])

    def test_release_lead_with_asks_does_one_rewrite_and_ends_the_takeover_by_a_new_comment(self) -> None:
        gh = self.taken()
        with self.assertRaises(ValueError):
            cv.report(cfg(), "sensein/proj#5", "x", gh, "me", worktree=self.wt, release_lead=True, reason="r")
        res = cv.report(cfg(), "sensein/proj#5", "x", gh, "me", handoff=True, worktree=self.wt, release_lead=True,
                        reason="moving to another space", asks=["decision @a: pin it"])
        self.assertEqual(res["lead_given_up"], ["sensein/proj#5"])
        self.assertEqual(len(self.body_patches(5)), 1)                          # one rewrite, from a fresh read
        final = gh.issues[5]["body"]
        self.assertEqual(cp.parse_part(final, cfg())["lead"], "")
        self.assertEqual(cp.parse_part(final, cfg())["needs"][-1]["what"], "pin it")  # the asks survived
        ends = [b for b in gh.bodies() if cp.END_TEXT in b]
        self.assertEqual(len(ends), 1)
        self.assertFalse(any(p.endswith("comments/8") for p, _ in self.patched))  # the note itself is never edited
        self.comments["5"].append(comment(60, ends[0], "me", created=iso(datetime.now(timezone.utc))))
        self.assertIsNone(cp.active_takeover(self.comments["5"], MEMBERS))
        self.assertIn("Lead given up", [b for b in gh.bodies() if "Lead given up" in b][0])

    def test_a_non_owner_cannot_give_the_lead_up(self) -> None:
        gh = self.gh = GH(issues={5: issue(5, BLOCK, by="kab")})
        self.comments["5"] = []
        with self.assertRaises(ValueError):
            cv.report(cfg(), "sensein/proj#5", "x", gh, "b", handoff=True, worktree=self.wt, release_lead=True,
                      reason="r", members=MEMBERS)
        self.assertEqual(self.body_patches(5), [])
        self.assertEqual(gh.bodies(), [])

    def test_done_report_on_owned_work_keeps_it_and_a_plain_report_survives_read_errors(self) -> None:
        gh = self.taken()
        res = cv.report(cfg(), "sensein/proj#5", "PR open, CI green", gh, "me", worktree=self.wt)
        self.assertTrue(res["still_yours"])
        self.comments["5"] = []
        led = GH(issues={5: issue(5, BLOCK.replace("lead: kab", "lead: me"))})
        with self.assertRaises(ValueError):
            cv.report(cfg(), "sensein/proj#5", "x", led, "me", handoff=True, worktree=self.wt)
        plain = GH(issues={7: issue(7, "task")})
        self.assertNotIn("still_yours", cv.report(cfg(), "sensein/proj#7", "x", plain, "me", handoff=True, worktree=self.wt))
        def flaky():
            gh, fails = GH(issues={7: issue(7, "task")}), {"n": 1}
            orig = gh.get

            def failing(path, **k):
                if path.endswith("/issues/7") and fails["n"]:
                    fails["n"] -= 1  # the ownership read fails once; posting reads again
                    raise OSError("502")
                return orig(path, **k)
            gh.get = failing
            return gh
        self.assertEqual(cv.report(cfg(), "sensein/proj#7", "x", flaky(), "me", worktree=self.wt)["reported"], "sensein/proj#7")
        with self.assertRaises(ValueError):  # a handoff must know whether it is yours
            cv.report(cfg(), "sensein/proj#7", "x", flaky(), "me", handoff=True, worktree=self.wt)


class PostAndVoteTests(Base):
    def test_post_part_is_proposed_with_its_block_and_checks(self) -> None:
        gh = GH()
        res = cv.post(cfg(), "part", "Ontology cache", "Build it, @kab", gh, "me", repo="proj", space="proj",
                      members=MEMBERS, needs=["decision @a: which release", "shared space:infra: layout"])
        self.assertEqual((res["state"], res["goal_type"]), ("proposed", True))
        q, v = [x for x in gh.posts if "createIssue" in x[0]][0]
        self.assertEqual(v["type"], "T-goal")
        p = cp.parse_part(v["body"], cfg())
        self.assertEqual((p["space"], p["lead"], len(p["needs"])), ("proj", "me", 2))
        self.assertIn("@\u200bkab", v["body"])                                   # prose mentions never notify
        self.assertIn("Proposed part", v["body"])
        for kw in ({"space": "nope"}, {"space": "proj", "lead": "zed"}, {"space": "proj", "needs": ["decision @zed: x"]},
                   {"space": "proj", "needs": ["vibes @a: x"]}):
            with self.assertRaises(ValueError):
                cv.post(cfg(), "part", "t", "x", gh, "me", repo="proj", members=MEMBERS, **kw)

    def test_without_a_goal_type_the_part_label_is_added(self) -> None:
        gh = GH(goal_type=False)
        res = cv.post(cfg(), "part", "t", "x", gh, "me", repo="proj", space="proj", members=MEMBERS)
        self.assertTrue(res["labelled"])
        self.assertEqual(self.patched[-1], ("repos/sensein/proj/issues/21/labels", {"labels": ["part"]}))

    def test_a_steward_accepts_a_part_and_others_cannot(self) -> None:
        gh = GH(issues={5: issue(5, BLOCK, by="me")})
        with self.assertRaises(ValueError):
            cv.vote(cfg(), "sensein/proj#5", "accept", "fits", gh, "kab", MEMBERS)  # not a steward of proj
        res = cv.vote(cfg(), "sensein/proj#5", "accept", "fits the space", gh, "a", MEMBERS)
        self.assertEqual((res["accepted"], res["lead"]), ("sensein/proj#5", "kab"))
        self.assertTrue(gh.bodies()[-1].endswith(cp.ACCEPT_MARK))


class NextAndInboxTests(Base):
    def cands(self):
        return [{"repo": "sensein/proj", "number": n, "url": f"u{n}", "title": "t", "assignees": [], "lead": "",
                 "contributors": [], "part_lead": lead, "part_opener": opener}
                for n, lead, opener in ((1, "", ""), (2, "", ""), (3, "kab", "me"), (4, "me", "a"), (5, "kab", "zed"))]

    def test_next_never_offers_others_owned_work_and_marks_yours(self) -> None:
        comments = {"u1": [take_note("kab", "a", NOW - timedelta(hours=1))],
                    "u2": [take_note("me", "a", NOW - timedelta(hours=1))]}
        out = colab.pick_next(self.cands(), comments, {}, me="me", members=MEMBERS)
        self.assertEqual([c["number"] for c in out], [2, 4, 5])                # 5: an outsider's block counts for nothing
        self.assertEqual([c.get("owned") for c in out], ["taken over", "lead", None])
        mine = colab.pick_next(self.cands(), comments, {}, me="me", members=MEMBERS,
                               contexts=[("personal", lambda c, u: colab.personal_match(c, "me", u))])
        self.assertEqual([c["number"] for c in mine], [2, 4])                   # owned counts as personal
        unknown = colab.pick_next(self.cands(), comments, {}, me="me", members=None)
        self.assertEqual([c["number"] for c in unknown], [1, 2, 3, 4, 5])      # nothing trusted: offered, pick decides

    def test_candidates_read_the_part_lead_from_the_body(self) -> None:
        items = [{"content": {"type": "Issue", "repository": "sensein/proj", "number": 5, "url": "u5", "title": "t",
                              "body": BLOCK}, "status": "Ready", "agent-ready": "yes"}]
        self.assertEqual(colab.candidates(items)[0]["part_lead"], "kab")

    def test_inbox_lists_what_you_own_through_merge_from_your_own_searches(self) -> None:
        mark = take_note("me", "kab", NOW - timedelta(hours=1))
        led = issue(5, BLOCK.replace("lead: kab", "lead: me"))
        gh = GH(issues={7: issue(7, "task", title="Fix the loader")}, search=[led])
        cp.update_record(add=[{"item": "sensein/proj#7", "of": "", "at": cp._iso(NOW)},
                              {"item": "sensein/proj#8", "of": "sensein/proj#7", "at": cp._iso(NOW)}])
        self.addCleanup(cp.update_record, drop=["sensein/proj#7", "sensein/proj#8"])
        comments = {"7": [mark]}
        res = cv.owned_through_merge(cfg(), gh, "me", MEMBERS, comments_of=lambda path: comments.get(path.rsplit("/", 1)[1], []))
        self.assertTrue(any("lead%3A%20me" in q for q in gh.searched))          # searched by your own lead line
        self.assertFalse(any("type%3AGoal" in q for q in gh.searched))
        lines = [r["line"] for r in res["items"]]
        self.assertTrue(any(x.startswith("sensein/proj#5") and "you lead it" in x for x in lines))
        self.assertTrue(any("Fix the loader — taken over by you from kab, with sensein/proj#8" in x for x in lines))
        res = cv.owned_through_merge(cfg(), gh, "me", MEMBERS, comments_of=lambda path: [])
        self.assertFalse(any("Fix the loader" in r["line"] for r in res["items"]))  # no longer theirs on GitHub

    def test_unblock_uses_the_parts_it_is_given(self) -> None:
        view = {"parts": [cp.part_view(cfg(), issue(5, BLOCK), [], MEMBERS)], "restricted": {}, "notes": []}
        got = ub.gather(GH(), cfg(), "a", board_items=[], members=MEMBERS, budget=sync.Budget(5), parts=view)
        self.assertIn("interaction", [x["kind"] for x in got["asks"]])

    def test_local_record_is_allow_listed(self) -> None:
        path = cp._record_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('[{"item": "x; rm -rf"}, {"item": "sensein/proj#4", "of": "bad", "at": "now"}]')
        self.assertEqual(cp.load_record(), [{"item": "sensein/proj#4", "of": "", "at": ""}])
        cp.update_record(drop=["sensein/proj#4"])
        self.assertEqual(cp.load_record(), [])


class BriefTests(unittest.TestCase):
    def test_brief_parts_text_and_space_keeps_its_meaning(self) -> None:
        gh = GH(search=[issue(5, BLOCK)])
        orig = colab.recent_comments
        colab.recent_comments = lambda path, gh=None: []
        self.addCleanup(setattr, colab, "recent_comments", orig)
        out = io.StringIO()
        self.assertEqual(colab.cmd_parts(cfg(), "proj", True, client=(sync, gh), out=out), 0)
        self.assertIn("## proj", out.getvalue())
        self.assertIn("decision (asks a): which release to pin", out.getvalue())
        self.assertEqual(colab.cmd_parts(cfg(), "nope", True, client=(sync, gh), out=io.StringIO(), err=io.StringIO()), 2)
        calls = []
        stubs = {"cmd_parts": lambda *a, **k: calls.append("parts") or 0,
                 "cmd_brief_org": lambda *a, **k: calls.append("org") or 0, "load_config": lambda p=None: cfg()}
        for name, fn in stubs.items():
            o = getattr(colab, name)
            setattr(colab, name, fn)
            self.addCleanup(setattr, colab, name, o)
        colab.main(["brief", "--space", "proj"])
        colab.main(["brief", "--parts", "--space", "proj"])
        self.assertEqual(calls, ["org", "parts"])


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


if __name__ == "__main__":
    unittest.main()
