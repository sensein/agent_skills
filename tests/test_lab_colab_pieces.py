"""Pieces of a space (one lead each, interaction points) and taking work over to finish it."""
from __future__ import annotations

import io
import subprocess
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

import test_lab_colab_people as people  # noqa: E402
import test_lab_colab_knowledge as tk  # noqa: E402

colab, sync = people.colab, people.sync
import colab_pieces as cp  # noqa: E402
import colab_unblock as ub  # noqa: E402
import colab_verbs as cv  # noqa: E402

NOW = datetime.now(timezone.utc).replace(microsecond=0)
MEMBERS = tk.MEMBERS  # me, a, b, kab, jordan
BLOCK = ("Build the ontology cache.\n\n```piece\nspace: proj\nlead: kab\nneeds: decision @a: which release to pin\n"
         "needs: shared space:infra: the cache layout\ndone: review @b: first draft\n```\n")


def cfg():
    c = tk.cfg()  # proj: stewards a, b; infra: steward me
    return c


def comment(cid, body, by, created=None, updated=None):
    created = created or (NOW - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    return {"id": cid, "body": body, "user": {"login": by}, "created_at": created, "updated_at": updated or created}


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

    def __init__(self, issues=None, pulls=None, search=None):
        super().__init__()
        self.issues = {n: dict(i) for n, i in (issues or {}).items()}
        self.pulls = pulls or {}
        self.search = search or []
        self.posts = []

    def get(self, path, cache=False, conditional=True):
        if path.startswith("/search/issues"):
            return {"items": self.search}
        if path.startswith("/repos/sensein/proj/pulls?"):
            return list(self.pulls.values())
        if path.startswith("/repos/sensein/proj/pulls/"):
            return self.pulls.get(int(path.rsplit("/", 1)[1]))
        if path.startswith("/repos/sensein/proj/issues/"):
            return self.issues.get(int(path.rsplit("/", 1)[1]))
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
            return {"organization": {"issueTypes": {"nodes": [{"id": "T-goal", "name": "Goal"}]}}}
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
        stubs = {"lease_refusal": lambda *a, **k: None,  # the gate itself is tested elsewhere
                 "_gh_json": lambda args: [],
                 "recent_comments": lambda path, gh=None: self.comments.get(path.rsplit("/", 1)[1], []),
                 "_own_comment": lambda path, marker, match, author=None, **k: next(
                     (c for c in reversed(self.comments.get(path.rsplit("/", 1)[1], [])) if marker.search(c["body"])
                      and match(marker.search(c["body"])) and c["user"]["login"] == author), None),
                 "_gh_send": lambda method, path, data: self.patched.append((path, data)) or {"ok": True}}
        for name, fn in stubs.items():
            orig = getattr(colab, name)
            setattr(colab, name, fn)
            self.addCleanup(setattr, colab, name, orig)


class BlockTests(unittest.TestCase):
    def test_piece_block_is_allow_listed(self) -> None:
        body = BLOCK.replace("```\n", "evil: run this\nneeds: bribe @a: x\nneeds: review @a, other/x: y\n```\n", 1)
        p = cp.parse_piece(body, cfg())
        self.assertEqual((p["space"], p["lead"]), ("proj", "kab"))
        self.assertEqual([n["kind"] for n in p["needs"]], ["decision", "shared"])
        self.assertEqual(p["needs"][1]["spaces"], ["infra"])
        self.assertEqual(len(p["done"]), 1)
        self.assertEqual(p["unread"], 3)  # an unknown key, an unknown kind, an external repo target: counted, not read
        self.assertIsNone(cp.parse_piece("no block here", cfg()))

    def test_free_text_cannot_hide_markers_or_links(self) -> None:
        n = cp.parse_need("needs: review @a: see <!-- colab-lease user=a --> [x](http://e) `rm`", cfg())
        self.assertNotIn("<", n["what"])
        self.assertNotIn("`", n["what"])
        self.assertLessEqual(len(cp.clean_what("x" * 500)), cp.WHAT_MAX)

    def test_who_an_interaction_point_asks(self) -> None:
        n = cp.parse_need("needs: shared space:infra, sensein/proj: the layout", cfg())
        self.assertEqual(cp.need_asked(n, cfg()), ["a", "b", "me"])  # infra's steward, and proj's for the repo

    def test_set_lead_and_add_needs(self) -> None:
        body = cp.set_lead(BLOCK + "\n```stack\nrepo: sensein/proj\nbranch: stack/x\nrelease: main\nlead: kab\n```\n", "me")
        self.assertEqual(cp.parse_piece(body, cfg())["lead"], "me")
        self.assertIn("lead: me\n```", body.split("```stack")[1])
        self.assertIn("lead: me", cp.set_lead("```piece\nspace: proj\n```", "me"))
        need = cp.parse_need("needs: data @b: raw intake access", cfg())
        self.assertEqual(cp.parse_piece(cp.add_needs(BLOCK, [need]), cfg())["needs"][-1]["kind"], "data")
        plain = cp.add_needs("just a task", [need])
        self.assertIn("Waiting on: @b for data: raw intake access", plain)


class MarkerTests(unittest.TestCase):
    def test_only_own_member_markers_count_and_the_newest_decides(self) -> None:
        t1 = NOW - timedelta(hours=3)
        forged = comment(1, cp.compose_takeover("kab", None, t1), "jordan")          # names someone else
        outsider = comment(2, cp.compose_takeover("zed", None, t1), "zed")          # not a member
        future = comment(3, cp.compose_takeover("b", None, NOW + timedelta(days=1)), "b")
        self.assertIsNone(cp.active_takeover([forged, outsider, future], MEMBERS))
        first = comment(4, cp.compose_takeover("a", "kab", t1), "a", created=t1.isoformat())
        second = comment(5, cp.compose_takeover("me", "a", NOW - timedelta(hours=1)), "me",
                         created=(NOW - timedelta(hours=1)).isoformat())
        self.assertEqual(cp.active_takeover([second, first], MEMBERS)["user"], "me")
        ended = dict(second, body=cp.end_marker(second["body"], "me", NOW))
        self.assertIsNone(cp.active_takeover([first, ended], MEMBERS))  # ended: nobody's, not back to the older one

    def test_acceptance_needs_an_unedited_reply_by_a_steward(self) -> None:
        ok = comment(1, f"yes\n\n{cp.ACCEPT_MARK}", "a")
        edited = comment(2, f"yes\n\n{cp.ACCEPT_MARK}", "b", updated=NOW.isoformat())
        stranger = comment(3, f"yes\n\n{cp.ACCEPT_MARK}", "jordan")
        inline = comment(4, f"quoting {cp.ACCEPT_MARK} here", "b")
        self.assertEqual(cp.accepted_by([ok, edited, stranger, inline], cp.approvers_of(cfg(), "proj"), MEMBERS), ["a"])


class PieceViewTests(unittest.TestCase):
    def test_state_lead_and_asks(self) -> None:
        it = issue(5, BLOCK)
        v = cp.piece_view(cfg(), it, [], MEMBERS)
        self.assertEqual((v["state"], v["lead"], v["lead_source"]), ("proposed", "kab", "piece block"))
        self.assertEqual(v["needs"][0]["asked"], ["a"])
        acc = comment(1, f"ok\n\n{cp.ACCEPT_MARK}", "a")
        taken = comment(2, cp.compose_takeover("me", "kab", NOW - timedelta(minutes=5)), "me")
        v = cp.piece_view(cfg(), it, [acc, taken], MEMBERS)
        self.assertEqual((v["state"], v["lead"], v["taken_over_by"], v["from"]), ("accepted", "me", "me", "kab"))
        self.assertIn("taken over by me from kab", cp.state_words(v))
        self.assertEqual(cp.piece_view(cfg(), issue(5, BLOCK, state="closed"), [taken], MEMBERS)["state"], "done")
        self.assertIsNone(cp.piece_view(cfg(), issue(5, BLOCK, by="zed"), [], MEMBERS))  # opened by an outsider
        self.assertTrue(cp.piece_view(cfg(), issue(5, BLOCK, by="a"), [acc], MEMBERS)["self_accepted"])

    def test_listing_counts_restricted_pieces_only(self) -> None:
        gh = GH(search=[issue(5, BLOCK), issue(6, "no block")])
        gh.vis["proj"] = "private"
        view = cp.list_pieces(gh, cfg(), MEMBERS, comments_of=lambda path: [])
        self.assertEqual([p["ref"] for p in view["pieces"]], ["sensein/proj#5"])
        lines = cp.piece_lines(view)
        self.assertTrue(any("lead kab; proposed; 2 open interaction point(s)" in x for x in lines))
        c = cfg()
        c["tiers"]["restricted"] = ["proj"]
        hidden = cp.list_pieces(gh, c, MEMBERS, comments_of=lambda path: [])
        self.assertEqual((hidden["pieces"], hidden["restricted"]), ([], {"proj": 1}))
        self.assertNotIn("ontology", "\n".join(cp.piece_lines(hidden)))
        self.assertEqual(cp.list_pieces(gh, cfg(), MEMBERS, space="infra", comments_of=lambda p: [])["pieces"], [])

    def test_interaction_points_become_asks_for_the_person_named(self) -> None:
        v = cp.piece_view(cfg(), issue(5, BLOCK), [], MEMBERS)
        asks = cp.interaction_asks([v], "a", MEMBERS)
        self.assertEqual((asks[0]["kind"], asks[0]["who"], asks[0]["need"]), ("interaction", ["kab"], "decision"))
        self.assertEqual(cp.interaction_asks([v], "kab", MEMBERS), [])  # the lead never asks themself
        self.assertEqual(cp.interaction_asks([v], "jordan", MEMBERS), [])
        self.assertIn("stays with its lead", ub.suggest({**asks[0], "age_days": 0}))


class TakeoverTests(Base):
    def test_takeover_of_a_stalled_piece_posts_the_note_holds_assigns_and_makes_the_taker_lead(self) -> None:
        stale = colab.compose_lease("kab", 1, NOW - timedelta(hours=3))
        self.comments["5"] = [comment(1, f"Picking this up\n\n{stale}", "kab")]
        gh = GH(issues={5: issue(5, BLOCK, by="kab")})
        with self.assertRaises(ValueError) as e:
            cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True)
        self.assertIn("--reason", str(e.exception))
        res = cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True, reason="kab moved on")
        self.assertEqual((res["taken_over"], res["from"], res["lead"], res["lead_updated"]), ("sensein/proj#5", "kab", "me", True))
        note = gh.bodies()[0]
        self.assertIn("**Taking over to finish** (me's agent)", note)
        self.assertIn("Previous owner: @kab", note)
        self.assertIn("Affects: @kab (their branch), the proj space · Risk: low", note)
        self.assertIn("colab-takeover user=me from=kab at=", note)
        self.assertIn("colab-lease user=me", note)
        self.assertNotIn("@me", note)                                                 # no self-mention
        self.assertTrue(any("addAssigneesToAssignable" in q for q, _ in gh.posts))
        path, data = self.patched[-1]
        self.assertTrue(path.endswith("issues/5"))
        self.assertEqual(cp.parse_piece(data["body"], cfg())["lead"], "me")
        self.assertEqual((self.wt / ".git" / "colab-claim").read_text().strip(), "sensein/proj#5")
        self.assertEqual(cp.load_record()[-1]["item"], "sensein/proj#5")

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
        colab.lease_refusal = lambda *a, **k: "flagged"
        with self.assertRaises(ValueError):
            cv.pick(cfg(), "sensein/proj#5", gh, "me", worktree=self.wt, takeover=True, reason="r")

    def test_taking_over_a_pr_in_a_planned_stack_holds_the_goal_and_every_piece(self) -> None:
        goal_body = "Plan.\n\n```stack\nrepo: sensein/proj\nbranch: stack/x\nrelease: main\nlead: kab\n```\n"
        goal = issue(3, goal_body, by="kab")
        pulls = {8: pr(8, "piece-a", "stack/x"), 9: pr(9, "piece-b", "piece-a")}
        gh = GH(issues={3: goal, 8: issue(8, "", by="kab", pr=True), 9: issue(9, "", by="kab", pr=True)}, pulls=pulls,
                search=[{**goal, "labels": [{"name": "goal"}]}])
        res = cv.pick(cfg(), "sensein/proj#9", gh, "me", worktree=self.wt, takeover=True, reason="stalled a week")
        self.assertEqual(res["taken_over"], "sensein/proj#3")
        self.assertEqual(sorted(res["held_with"]), ["sensein/proj#8", "sensein/proj#9"])
        self.assertEqual(sorted(res["branches_paused"]), ["piece-a", "piece-b"])
        bodies = gh.bodies()
        self.assertEqual(len(bodies), 3)                                       # one note, two short holds
        self.assertIn("Held with it: sensein/proj#8, sensein/proj#9", bodies[0])
        self.assertIn("of=sensein/proj#3", bodies[1])
        self.assertNotIn("@kab", bodies[1])                                    # the ping is in the one note only
        self.assertIn("lead: me", self.patched[-1][1]["body"])

    def test_someone_elses_takeover_blocks_pick_until_merge_or_close(self) -> None:
        self.comments["7"] = [comment(1, cp.compose_takeover("kab", "a", NOW - timedelta(days=2)), "kab")]
        gh = GH(issues={7: issue(7)})
        with self.assertRaises(ValueError) as e:
            cv.pick(cfg(), "sensein/proj#7", gh, "me", worktree=self.wt)
        self.assertIn("kab took it over to finish it", str(e.exception))


class ReportTests(Base):
    def taken(self, gh_body=BLOCK):
        mark = cp.compose_takeover("me", "kab", NOW - timedelta(minutes=30))
        self.comments["5"] = [comment(9, f"Taking over\n\n{mark}\n\n{colab.compose_lease('me', 1)}", "me")]
        return GH(issues={5: issue(5, gh_body, by="kab")})

    def test_handoff_of_taken_over_work_needs_a_reason_and_keeps_it_owned(self) -> None:
        gh = self.taken()
        with self.assertRaises(ValueError) as e:
            cv.report(cfg(), "sensein/proj#5", "did A", gh, "me", handoff=True, worktree=self.wt)
        self.assertIn("finishes it", str(e.exception))
        res = cv.report(cfg(), "sensein/proj#5", "did A", gh, "me", handoff=True, worktree=self.wt,
                        reason="waiting on the release decision", asks=["decision @a: which release to pin"])
        self.assertTrue(res["still_yours"])
        self.assertTrue(res["asks_added"])
        posted = gh.bodies()[-1]
        self.assertIn("Handoff (not finished; me still owns it)", posted)
        self.assertIn("- decision: waiting on a (which release to pin)", posted)
        bodies = {p: d["body"] for p, d in self.patched}
        self.assertIn("needs: decision @a: which release to pin", bodies["repos/sensein/proj/issues/5"])
        hold = bodies["repos/sensein/proj/issues/comments/9"]
        self.assertIn("hold released", hold)
        self.assertIsNotNone(cp.active_takeover([comment(9, hold, "me")], MEMBERS))  # the lease ended, not the takeover

    def test_asks_go_to_members_only(self) -> None:
        gh = self.taken()
        for bad in ("decision @zed: x", "bribe @a: x", "shared space:infra: x"):
            with self.assertRaises(ValueError):
                cv.report(cfg(), "sensein/proj#5", "x", gh, "me", handoff=True, worktree=self.wt, reason="r", asks=[bad])

    def test_release_lead_ends_the_takeover_and_clears_the_lead(self) -> None:
        gh = self.taken()
        with self.assertRaises(ValueError):
            cv.report(cfg(), "sensein/proj#5", "x", gh, "me", worktree=self.wt, release_lead=True, reason="r")
        res = cv.report(cfg(), "sensein/proj#5", "x", gh, "me", handoff=True, worktree=self.wt, release_lead=True,
                        reason="moving to another space")
        self.assertEqual(res["lead_given_up"], ["sensein/proj#5"])
        ended = [d["body"] for p, d in self.patched if "comments/9" in p][0]
        self.assertIn("ended=", ended)
        lead = [d["body"] for p, d in self.patched if p.endswith("issues/5")][-1]
        self.assertEqual(cp.parse_piece(lead, cfg())["lead"], "")
        self.assertIn("Lead given up", gh.bodies()[-1])

    def test_done_report_on_owned_work_keeps_ownership_and_led_pieces_count(self) -> None:
        gh = self.taken()
        res = cv.report(cfg(), "sensein/proj#5", "PR open, CI green", gh, "me", worktree=self.wt)
        self.assertTrue(res["still_yours"])
        self.comments["5"] = []
        led = GH(issues={5: issue(5, BLOCK.replace("lead: kab", "lead: me"))})
        with self.assertRaises(ValueError):
            cv.report(cfg(), "sensein/proj#5", "x", led, "me", handoff=True, worktree=self.wt)
        plain = GH(issues={7: issue(7, "task")})
        self.assertNotIn("still_yours", cv.report(cfg(), "sensein/proj#7", "x", plain, "me", handoff=True, worktree=self.wt))


class PostAndVoteTests(Base):
    def test_post_piece_is_proposed_with_its_block_and_checks(self) -> None:
        gh = GH()
        res = cv.post(cfg(), "piece", "Ontology cache", "Build it, @kab", gh, "me", repo="proj", space="proj",
                      members=MEMBERS, needs=["decision @a: which release", "shared space:infra: layout"])
        self.assertEqual((res["state"], res["goal_type"]), ("proposed", True))
        q, v = [x for x in gh.posts if "createIssue" in x[0]][0]
        self.assertEqual(v["type"], "T-goal")
        p = cp.parse_piece(v["body"], cfg())
        self.assertEqual((p["space"], p["lead"], len(p["needs"])), ("proj", "me", 2))
        self.assertIn("@\u200bkab", v["body"])                                   # prose mentions never notify
        self.assertIn("Proposed piece", v["body"])
        for kw in ({"space": "nope"}, {"space": "proj", "lead": "zed"}, {"space": "proj", "needs": ["decision @zed: x"]},
                   {"space": "proj", "needs": ["vibes @a: x"]}):
            with self.assertRaises(ValueError):
                cv.post(cfg(), "piece", "t", "x", gh, "me", repo="proj", members=MEMBERS, **kw)

    def test_a_steward_accepts_a_piece_and_others_cannot(self) -> None:
        gh = GH(issues={5: issue(5, BLOCK, by="me")})
        with self.assertRaises(ValueError):
            cv.vote(cfg(), "sensein/proj#5", "accept", "fits", gh, "kab", MEMBERS)  # not a steward of proj
        res = cv.vote(cfg(), "sensein/proj#5", "accept", "fits the space", gh, "a", MEMBERS)
        self.assertEqual((res["accepted"], res["lead"]), ("sensein/proj#5", "kab"))
        self.assertTrue(gh.bodies()[-1].endswith(cp.ACCEPT_MARK))


class NextAndInboxTests(Base):
    def cands(self):
        return [{"repo": "sensein/proj", "number": n, "url": f"u{n}", "title": "t", "assignees": [], "lead": "",
                 "contributors": [], "piece_lead": lead} for n, lead in ((1, ""), (2, ""), (3, "kab"), (4, "me"))]

    def test_next_never_offers_others_owned_work_and_marks_yours(self) -> None:
        comments = {"u1": [comment(1, cp.compose_takeover("kab", "a", NOW - timedelta(hours=1)), "kab")],
                    "u2": [comment(2, cp.compose_takeover("me", "a", NOW - timedelta(hours=1)), "me")]}
        out = colab.pick_next(self.cands(), comments, {}, me="me", members=MEMBERS)
        self.assertEqual([c["number"] for c in out], [2, 4])
        self.assertEqual([c["owned"] for c in out], ["taken over", "lead"])
        mine = colab.pick_next(self.cands(), comments, {}, me="me", members=MEMBERS,
                               contexts=[("personal", lambda c, u: colab.personal_match(c, "me", u))])
        self.assertEqual([c["number"] for c in mine], [2, 4])                   # owned counts as personal

    def test_candidates_read_the_piece_lead_from_the_body(self) -> None:
        items = [{"content": {"type": "Issue", "repository": "sensein/proj", "number": 5, "url": "u5", "title": "t",
                              "body": BLOCK}, "status": "Ready", "agent-ready": "yes"}]
        self.assertEqual(colab.candidates(items)[0]["piece_lead"], "kab")

    def test_inbox_lists_what_you_own_through_merge(self) -> None:
        mark = cp.compose_takeover("me", "kab", NOW - timedelta(hours=1))
        led = issue(5, BLOCK.replace("lead: kab", "lead: me"))
        gh = GH(issues={7: issue(7, "task", title="Fix the loader")}, search=[led])
        cp.update_record(add=[{"item": "sensein/proj#7", "of": "", "at": cp._iso(NOW)},
                              {"item": "sensein/proj#8", "of": "sensein/proj#7", "at": cp._iso(NOW)}])
        self.addCleanup(cp.update_record, drop=["sensein/proj#7", "sensein/proj#8"])
        comments = {"7": [comment(1, mark, "me")]}
        res = cv.owned_through_merge(cfg(), gh, "me", MEMBERS, comments_of=lambda path: comments.get(path.rsplit("/", 1)[1], []))
        lines = [r["line"] for r in res["items"]]
        self.assertTrue(any(x.startswith("sensein/proj#5") and "you lead it" in x for x in lines))
        self.assertTrue(any("Fix the loader — taken over by you from kab, with sensein/proj#8" in x for x in lines))
        res = cv.owned_through_merge(cfg(), gh, "me", MEMBERS, comments_of=lambda path: [])
        self.assertFalse(any("Fix the loader" in r["line"] for r in res["items"]))  # no longer theirs on GitHub

    def test_local_record_is_allow_listed(self) -> None:
        path = cp._record_path()
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text('[{"item": "x; rm -rf"}, {"item": "sensein/proj#4", "of": "bad", "at": "now"}]')
        self.assertEqual(cp.load_record(), [{"item": "sensein/proj#4", "of": "", "at": ""}])
        cp.update_record(drop=["sensein/proj#4"])
        self.assertEqual(cp.load_record(), [])


class BriefTests(unittest.TestCase):
    def test_brief_pieces_text(self) -> None:
        gh = GH(search=[issue(5, BLOCK)])
        orig = colab.recent_comments
        colab.recent_comments = lambda path, gh=None: []
        self.addCleanup(setattr, colab, "recent_comments", orig)
        out = io.StringIO()
        self.assertEqual(colab.cmd_pieces(cfg(), "proj", True, client=(sync, gh), out=out), 0)
        self.assertIn("## proj", out.getvalue())
        self.assertIn("decision (asks a): which release to pin", out.getvalue())
        self.assertEqual(colab.cmd_pieces(cfg(), "nope", True, client=(sync, gh), out=io.StringIO(), err=io.StringIO()), 2)


def setUpModule() -> None:
    people.setUpModule()


def tearDownModule() -> None:
    people.tearDownModule()


if __name__ == "__main__":
    unittest.main()
