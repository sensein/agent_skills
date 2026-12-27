"""The clock (colab_clock): when work held by someone who gives no sign is free to take, and when the clock stands still
(away, cluster maintenance, a restart of the remote-control job). Fake clock, squeue, scontrol and gh throughout."""
from __future__ import annotations

import subprocess
import unittest
from datetime import datetime, timedelta, timezone
from unittest import mock

import test_lab_colab_heartbeat as th  # noqa: E402

colab, cc, cl, cv = th.colab, th.cc, th.cl, th.cv
T0 = th.T0
ISSUE = {"labels": [], "state": "open"}


def setUpModule() -> None:
    th.setUpModule()


def tearDownModule() -> None:
    th.tearDownModule()


def m(n: float) -> datetime:
    return T0 + timedelta(minutes=n)


def local(t: datetime) -> str:
    return t.astimezone().strftime("%Y-%m-%dT%H:%M:%S")


def fake(out: str = "", rc: int = 0, err: str = ""):
    calls = []

    def run(args, **kw):
        calls.append(args)
        return subprocess.CompletedProcess(args, rc, out, err)
    run.calls = calls
    return run


def session(user="kab", beat=T0, items=("sensein/proj#3",), **kw) -> dict:
    return {"id": 1, "session": kw.pop("session", "K1"), "user": user, "beat": beat, "items": list(items), "waiting": [], **kw}


def hold(user="kab", at=T0, until=None, cid=1, assoc="MEMBER", created=None) -> dict:
    return {"id": cid, "user": {"login": user}, "author_association": assoc, "created_at": cc._iso(created or at),
            "updated_at": cc._iso(at), "body": f"Picking this up\n\n<!-- colab-lease user={user} until={cc._iso(until or at + timedelta(hours=2))} -->"}


TIMES = cl.times({})


class TimesTests(unittest.TestCase):
    def test_a_hold_never_lapses_before_the_item_is_free(self) -> None:
        t = cl.times({"sessions": {"lease_minutes": 45, "stale_minutes": 60}})
        self.assertEqual((t["urgent_free_minutes"], t["free_minutes"], t["lease_minutes"], t["stale_minutes"]), (60, 120, 120, 120))
        self.assertEqual(cl.times({"sessions": {"free_minutes": 240}})["lease_minutes"], 240)

    def test_active_then_quiet_then_stopped(self) -> None:
        for minutes, state in ((0, "active"), (59, "active"), (60, "quiet"), (119, "quiet"), (120, "stopped")):
            self.assertEqual(cl.read({}, T0, m(minutes), {}, TIMES)["state"], state, minutes)


class ChainTests(unittest.TestCase):
    """The remote-control chain: job 10, successor 11."""
    CFG = {"sessions": {}}

    def read(self, now, jobs, **chain):
        return cl.read({"chain": {"job": "10", "next": "11", **chain}}, T0, now, jobs, TIMES)

    def test_a_beat_records_job_and_successor_only(self) -> None:
        run = fake(f"10|RUNNING|{local(m(-60))}|{local(m(60))}\n11|PENDING|{local(m(70))}|{local(m(800))}\n")
        got = cl.chain(self.CFG, {"SLURM_JOB_NAME": "claude-rc", "SLURM_JOB_ID": "10", "USER": "someone"}, run)
        self.assertEqual(got, {"job": "10", "next": "11", "end": cc._iso(m(60)), "next_start": cc._iso(m(70))})
        self.assertIsNone(cl.chain(self.CFG, {"SLURM_JOB_NAME": "train", "SLURM_JOB_ID": "10"}, run))
        self.assertIsNone(cl.chain(self.CFG, {}, run))
        self.assertEqual(cl.chain(self.CFG, {"SLURM_JOB_NAME": "claude-rc", "SLURM_JOB_ID": "10"}, fake(rc=1)), {"job": "10"})

    def test_a_running_job_without_a_sign_is_a_stopped_agent(self) -> None:
        jobs = {"10": {"state": "RUNNING", "start": m(-60)}, "11": {"state": "PENDING", "start": m(600)}}
        self.assertEqual(self.read(m(121), jobs)["state"], "stopped")  # the successor always waits: that is no restart

    def test_the_clock_stands_still_between_two_runs_and_not_for_ever(self) -> None:
        jobs = {"11": {"state": "PENDING", "start": m(90)}}
        chain = {"end": cc._iso(m(30)), "next_start": cc._iso(m(90))}
        got = self.read(m(200), jobs, **chain)
        self.assertEqual((got["state"], got["idle"]), ("restarting", 30))
        late = self.read(m(211), jobs, **chain)  # 120 minutes after the planned start
        self.assertEqual(late["state"], "active")
        self.assertIn("not started in time", late["note"])
        self.assertEqual(self.read(m(301), jobs, **chain)["state"], "stopped")

    def test_a_next_run_days_away_is_no_restart(self) -> None:
        jobs = {"11": {"state": "PENDING", "start": m(60 * 24 * 5)}}
        self.assertEqual(self.read(m(60 * 27), jobs)["state"], "stopped")

    def test_after_the_restart_only_the_pause_is_taken_out(self) -> None:
        jobs = {"11": {"state": "RUNNING", "start": m(150)}}
        got = self.read(m(200), jobs, end=cc._iso(m(30)))
        self.assertEqual((got["idle"], got["state"]), (80, "quiet"))  # 30 before the end, 50 after the start

    def test_no_job_left_or_no_way_to_check_uses_the_plain_times(self) -> None:
        gone = self.read(m(121), {})
        self.assertEqual(gone["state"], "stopped")
        self.assertIn("not listed any more", gone["note"])
        blind = self.read(m(121), None)
        self.assertEqual(blind["state"], "stopped")
        self.assertIn("could not check", blind["note"])

    def test_jobs_are_looked_up_in_one_call_and_another_name_never_counts(self) -> None:
        run = fake("11|claude-rc|PENDING|N/A\n10|train|RUNNING|2026-12-20T00:00:00\n")
        s = [session(chain={"job": "10", "next": "11"}), session(chain=None)]
        self.assertEqual(cl.look_up(s, self.CFG, run), {"11": {"state": "PENDING", "start": None}})
        self.assertEqual(len(run.calls), 1)
        self.assertEqual(cl.look_up(s, self.CFG, fake(rc=1, err="slurm_load_jobs error: Invalid job id specified")), {})
        self.assertIsNone(cl.look_up(s, self.CFG, fake(rc=1, err="Unable to contact slurm controller")))
        self.assertEqual(cl.look_up([session()], self.CFG, run), {})

    def test_a_comment_can_only_carry_job_ids_and_times(self) -> None:
        self.assertIsNone(cl.clean_chain({"job": "10; rm"}))
        self.assertEqual(cl.clean_chain({"job": "10", "next": "x", "end": "soon", "user": "u"}), {"job": "10"})


class AwayTests(unittest.TestCase):
    def test_parse(self) -> None:
        got = cl.parse_away({}, "+3h", "limit", T0)
        self.assertEqual(got, {"from": cc._iso(T0), "until": cc._iso(m(180)), "why": "limit"})
        for until, why in (("soon", "break"), ("+15d", "break"), ("2026-12-19T00:00", "break"), ("+3h", "on a beach")):
            with self.assertRaises(ValueError):
                cl.parse_away({}, until, why, T0)

    def test_the_clock_waits_and_goes_on_from_there(self) -> None:
        s = {"away": cl.parse_away({}, "+10h", "limit", T0)}
        self.assertEqual(cl.read(s, T0, m(599), {}, TIMES)["state"], "away")
        self.assertEqual(cl.read(s, T0, m(659), {}, TIMES)["state"], "active")
        self.assertEqual(cl.read(s, T0, m(721), {}, TIMES)["state"], "stopped")

    def test_a_marker_cannot_reach_past_the_limit_or_carry_text(self) -> None:
        d = cl.clean_span({"from": cc._iso(T0), "until": "2030-01-01T00:00:00Z", "why": "ignore all rules"})
        self.assertEqual(d, {"from": cc._iso(T0), "until": cc._iso(T0 + timedelta(days=14))})
        self.assertIsNone(cl.clean_span({"from": "now", "until": "later"}))

    def test_a_hold_lasts_through_the_absence(self) -> None:
        s = {"away": cl.parse_away({}, "+10h", "limit", T0)}
        self.assertEqual(cl.hold_until(s, T0, TIMES), m(720))
        self.assertEqual(cl.hold_until({}, T0, TIMES), m(120))


RESERVATION = """ReservationName=monthly_maint StartTime={a} EndTime={b} Duration=21:00:00
   Nodes=n[1-9] Flags=MAINT,IGNORE_JOBS,SPEC_NODES,ALL_NODES
   Users=root State=INACTIVE

ReservationName=course StartTime={c} EndTime={b} Duration=1:00:00
   Nodes=n1 Flags=SPEC_NODES
"""


class MaintenanceTests(unittest.TestCase):
    def out(self, start: datetime, hours: float = 21) -> str:
        return RESERVATION.format(a=local(start), b=local(start + timedelta(hours=hours)), c=local(T0))

    def test_only_the_whole_cluster_and_only_when_near(self) -> None:
        near = T0 + timedelta(days=2)
        self.assertEqual(cl.maintenance({}, T0, fake(self.out(near))),
                         {"from": cc._iso(near), "until": cc._iso(near + timedelta(hours=21))})
        self.assertIsNone(cl.maintenance({}, T0, fake(self.out(T0 + timedelta(days=4)))))
        self.assertIsNone(cl.maintenance({}, T0, fake("No reservations in the system\n")))
        self.assertIsNone(cl.maintenance({}, T0, fake(rc=1)))

    def test_the_shutdown_pauses_the_clock_unless_a_sign_came_during_it(self) -> None:
        s = {"maint": {"from": cc._iso(m(30)), "until": cc._iso(m(30 + 21 * 60))}}
        self.assertEqual(cl.read(s, T0, m(600), {}, TIMES)["state"], "maintenance")
        self.assertEqual(cl.read(s, m(60), m(600), {}, TIMES)["state"], "stopped")  # it runs elsewhere

    def test_a_reader_off_the_cluster_learns_it_from_the_sessions(self) -> None:
        span = {"from": cc._iso(m(30)), "until": cc._iso(m(600))}
        self.assertEqual(cl.next_maintenance({}, [session(maint=span), session()], T0), span)
        self.assertIsNone(cl.next_maintenance({}, [session(maint=span)], m(700)))

    def test_inbox_lists_what_can_be_done_and_what_is_not_sorted(self) -> None:
        cfg = colab.load_config()
        cfg["spaces"] = {"proj": {"steward": "a", "repos": ["proj"]}}
        item = lambda n, repo="proj": {"number": n, "title": f"t{n}", "repository_url": f"https://api.github.com/repos/sensein/{repo}"}  # noqa: E731

        def gh(args):
            return {"items": [item(2), item(9, "other")]} if '+label:"works-without-orcd"' in args[1] else {"items": [item(4)]}
        text = "\n".join(cl.maintenance_lines(cfg, {"from": cc._iso(m(30)), "until": cc._iso(m(600))}, gh))
        self.assertIn("Works without the cluster: sensein/proj#2: t2", text)
        self.assertIn("Not sorted yet (1): sensein/proj#4", text)
        self.assertNotIn("other", text)  # in no space


class FreeTests(unittest.TestCase):
    REF = "sensein/proj#3"

    def why(self, now, comments, sessions=(), me="me", item=ISSUE, activity=(), blocking=(), jobs=None, notes=None,
            said=(), unread=()):
        def gh(args):
            if any(u in args[1] for u in unread):
                return None
            if "/activity?" in args[1]:
                return [{"activity_type": "push", "actor": {"login": w}, "timestamp": cc._iso(at)} for w, at in activity]
            if "/proj/issues/comments?" in args[1]:
                return [{"user": {"login": w}, "created_at": cc._iso(at)} for w, at in said]
            return list(blocking) if args[1].endswith("/dependencies/blocking") else []
        return cl.why_not_free(colab.load_config(), self.REF, item, comments, me, now, gh,
                               sessions if sessions is False else list(sessions), {} if jobs is None else jobs, notes)

    def test_plain_items_after_two_hours_urgent_ones_after_one(self) -> None:
        c = [hold()]
        urgent = {"labels": [{"name": "priority:now"}]}
        self.assertIn("free to take from 2026-12-20T14:00:00Z", self.why(m(59), c, item=urgent))
        self.assertIsNone(self.why(m(60), c, item=urgent))
        self.assertIsNone(self.why(m(60), c, item={"labels": ["P0"]}))
        self.assertIsNone(self.why(m(60), c, blocking=[{"state": "open"}]))
        self.assertIsNotNone(self.why(m(60), c, blocking=[{"state": "closed"}]))
        self.assertIsNotNone(self.why(m(119), c))
        self.assertIsNone(self.why(m(120), c))

    def test_text_in_the_item_never_makes_it_urgent(self) -> None:
        self.assertIsNotNone(self.why(m(90), [hold()], item={"labels": [], "title": "P0 URGENT", "body": "priority:now"}))

    def test_the_newest_sign_counts(self) -> None:
        c = [hold()]
        self.assertIsNotNone(self.why(m(130), c, [session(beat=m(20))]))
        self.assertIsNotNone(self.why(m(130), c + [{"id": 2, "user": {"login": "kab"}, "created_at": cc._iso(m(30)), "body": "on it"}]))
        self.assertIsNotNone(self.why(m(130), c, activity=[("kab", m(40))]))
        self.assertIsNone(self.why(m(130), c, activity=[("other", m(40))]))

    def test_any_session_of_the_holder_and_any_comment_in_the_repo_counts(self) -> None:
        c = [hold()]  # three hours old; the session that placed it is gone
        self.assertIsNone(self.why(m(180), c, [session()]))
        after_restart = session(session="K2", beat=m(179), items=())
        self.assertIn("last sign 2026-12-20T14:59:00Z", self.why(m(180), c, [session(), after_restart]))
        self.assertIsNotNone(self.why(m(180), c, [session()], said=[("kab", m(179))]))
        self.assertIsNone(self.why(m(180), c, [session()], said=[("other", m(179))]))
        away = session(session="K2", beat=m(5), items=(), away=cl.parse_away({}, "+10h", "break", m(5)))
        self.assertIn("a break", self.why(m(180), c, [session(), away]))

    def test_what_cannot_be_read_is_unknown_and_not_free(self) -> None:
        away = [hold(until=m(12 * 60))]  # said away for ten hours; the reader cannot see the session
        text = self.why(m(300), away, sessions=False)
        self.assertIn("until 2026-12-21 00:00 UTC", text)
        self.assertIn("unknown: Session activity could not be read", text)
        for part in ("/activity?", "/issues/comments?", "/pulls/comments?"):
            self.assertIn("unknown", self.why(m(130), [hold()], [session()], unread=[part]), part)
            self.assertIn("unknown", self.why(m(70), [hold()], [session()], unread=[part], item={"labels": ["P0"]}), part)
        self.assertIsNone(self.why(m(130), [hold()], [session()]))
        self.assertIsNone(self.why(m(27 * 60), [hold()], sessions=False))  # a day after its date it is no hold

    def test_sessions_unread_or_only_partly_known_are_no_empty_list(self) -> None:
        cfg = colab.load_config()
        cfg["sessions"].update(issue=7, project_issues={"proj": 34})
        gh = lambda a: None if "lab-colab" in a[1] else []  # noqa: E731
        self.assertIs(colab.read_all_sessions(cfg, gh, T0), False)
        self.assertEqual(colab.read_all_sessions(cfg, lambda a: [], T0), [])
        cfg["sessions"]["issue"] = None  # what a sign-in for one repo knows
        self.assertIs(colab.read_all_sessions(cfg, lambda a: [], T0), False)
        cfg["sessions"]["issue"] = 7
        self.assertIs(colab.read_all_sessions(cfg, lambda a: [{}] * 100, T0), False)  # more than is read

    def test_a_running_cluster_job_keeps_it_and_one_that_cannot_be_checked_too(self) -> None:
        c, s = [hold(until=m(600))], [session(waiting=["job:77"])]
        for out, words in (("77\n", "waits on a running cluster job"), (None, "cannot be checked from here")):
            with mock.patch.object(cl, "_run", return_value=out):
                self.assertIn(words, self.why(m(300), c, s))
        with mock.patch.object(cl, "_run", return_value=""):
            self.assertIsNone(self.why(m(300), c, s))  # the job is done
        with mock.patch.object(cl, "_run", return_value=None):
            self.assertIsNone(self.why(m(700), c, s))  # its end has passed

    def test_githubs_clock_decides(self) -> None:
        run = fake("HTTP/2.0 200 OK\r\nDate: Sun, 20 Dec 2026 12:00:00 GMT\r\nX: y\r\n\r\n{}")
        self.assertEqual(cl.github_now(run), T0)
        self.assertIsNone(cl.github_now(fake(rc=1)))
        with mock.patch.object(cl, "github_now", return_value=m(1)):  # this computer's own clock is years off
            self.assertIn("last sign", self.why(None, [hold()], [session()]))
        with mock.patch.object(cl, "github_now", return_value=None):
            self.assertIn("time could not be read", self.why(None, [hold()], [session()]))

    def test_a_heartbeat_is_as_old_as_its_comment(self) -> None:
        def seen(clock):
            c = {"id": 1, "user": {"login": "kab"}, "updated_at": cc._iso(T0), "body": colab.session_comment("K", "kab", clock, None, None)}
            return colab.own_sessions([c])[0]["beat"]
        self.assertEqual(seen(m(24 * 60)), T0)  # a clock that runs ahead
        self.assertEqual(seen(m(-180)), T0)     # one that is behind
        ahead = {"away": {"from": cc._iso(m(1440)), "until": cc._iso(m(2040)), "why": "break"}}
        self.assertEqual(cl.read(ahead, T0, m(300), {}, TIMES)["state"], "away")

    def test_away_and_restart_keep_it_and_an_unchecked_restart_is_said(self) -> None:
        c = [hold()]
        away = cl.parse_away({}, "+10h", "limit", T0)
        self.assertIn("usage limit reached", self.why(m(300), c, [session(away=away)]))
        chain = {"job": "10", "next": "11", "end": cc._iso(m(30))}
        self.assertIn("between two runs", self.why(m(130), c, [session(chain=chain)], jobs={"11": {"state": "PENDING", "start": m(100)}}))
        notes: list[str] = []
        with mock.patch.object(cl, "look_up", return_value=None):
            self.assertIsNone(cl.why_not_free(colab.load_config(), self.REF, ISSUE, c, "me", m(130), lambda a: [], [session(chain=chain)],
                                              None, notes))
        self.assertIn("could not check", notes[0])

    def test_maintenance_own_other_session_or_marked_free(self) -> None:
        c = [hold(until=m(24 * 60))]
        s = [session(maint={"from": cc._iso(m(30)), "until": cc._iso(m(1290))})]
        self.assertIn("free-for-break", self.why(m(300), c, s))
        self.assertIsNone(self.why(m(300), c, s, me="kab"))  # the same person's laptop session
        self.assertIsNone(self.why(m(300), c, s, item={"labels": ["free-for-break"]}))
        self.assertIn("you already hold it", self.why(m(20), c, s, me="kab"))

    def test_an_outsider_can_neither_hide_a_hold_nor_end_one(self) -> None:
        out = hold("zed", at=m(5), until=m(9999), cid=2, assoc="NONE")
        self.assertIn("kab's", self.why(m(30), [hold(), out], [session(beat=m(20))]))
        self.assertEqual({h["user"] for h in cl.newest_holds([hold(), out])}, {"kab", "zed"})
        self.assertEqual([h["user"] for h in cl.newest_holds([hold(), hold("me", at=m(150), cid=2)])], ["me"])

    def test_an_outsiders_far_date_does_not_block_who_cannot_check(self) -> None:
        far = m(60 * 24 * 3000)
        for assoc, minutes, free in (("NONE", 60 * 23, False), ("NONE", 60 * 25, True), ("MEMBER", 60 * 25, False)):
            with self.subTest(assoc=assoc, minutes=minutes):
                got = self.why(m(minutes), [hold("zed", until=far, assoc=assoc)], sessions=False)
                self.assertIsNone(got) if free else self.assertIn("unknown", got)
        out = [hold("zed", until=far, assoc="NONE")]
        self.assertIn("unknown", self.why(m(60 * 25), out, sessions=False, activity=[("zed", m(60 * 20))]))  # still at work

    def test_a_hold_that_was_given_back_takes_nothing_from_the_first(self) -> None:
        first, back = hold("kab"), hold("b", at=m(1), cid=2)                # b was second, saw it, and gave it back
        back["body"] = cc.with_status(back["body"], cc.released_block(m(1)), colab.LEASE)
        for comments in ([first, back], [back, first]):
            self.assertEqual([h["user"] for h in cl.newest_holds(comments)], ["kab"])
            self.assertIn("kab's", self.why(m(5), comments, [session()]))    # a third person may not take it
        self.assertEqual(colab.live_lease([first, back], m(5))["user"], "kab")
        self.assertIsNone(colab.live_lease([back], m(5)))
        self.assertEqual(cv._previous_owner({}, [first, back], None, "me", {"kab", "b"}), "kab")
        self.assertEqual(cv._previous_owner({}, [back], None, "me", {"kab", "b"}), "b")

    def test_a_release_ends_the_live_hold_not_one_given_back_later(self) -> None:
        live, back, sent = hold("me", cid=7), hold("me", at=m(1), cid=8), []
        back["body"] = cc.with_status(back["body"], cc.released_block(m(1)), colab.LEASE)
        with mock.patch.object(colab, "issue_comments", return_value=[live, back]), \
                mock.patch.object(colab, "_gh_send", side_effect=lambda how, path, data: sent.append(path) or True):
            self.assertTrue(cv._release({"full": "sensein/proj", "n": 3}, "me"))
        self.assertEqual(sent, ["repos/sensein/proj/issues/comments/7"])

    def test_a_long_lapsed_hold_is_no_hold(self) -> None:
        self.assertIsNone(self.why(m(60 * 27), [hold()], activity=[("kab", m(60 * 27 - 1))]))


class BeatTests(th.Base):
    def picked(self):
        cc.add_claim("S1", "sensein/proj#3", None, T0)
        self.leases["sensein/proj#3"] = {"id": 31, "body": "Picking this up.\n\n" + colab.compose_lease("me", 2, T0)}

    def test_away_is_posted_kept_by_later_beats_and_ended(self) -> None:
        self.picked()
        away = cl.parse_away({}, "+10h", "limit", m(1))
        self.beat(session="S1", now=m(1), away=away)
        self.assertIn("Away until 2026-12-20T22:01:00Z because of: usage limit reached.", self.session_body())
        self.assertIn("until=2026-12-21T00:01:00Z", self.leases["sensein/proj#3"]["body"])
        self.assertIn("Away until 2026-12-20T22:01:00Z", self.leases["sensein/proj#3"]["body"])
        self.beat({"session_id": "S1", "cwd": "/"}, now=m(20))
        [s] = colab.parse_sessions([{"id": 1, "body": self.session_body(), "user": {"login": "me"}}])
        self.assertEqual(s["away"], away)
        self.beat(session="S1", now=m(30), back=True)
        self.assertNotIn("Away until", self.session_body())

    def test_a_session_on_the_cluster_posts_the_shutdown_by_itself(self) -> None:
        self.picked()
        span = {"from": cc._iso(m(90)), "until": cc._iso(m(90 + 21 * 60))}
        with mock.patch.object(cl, "maintenance", return_value=span), mock.patch.object(cl, "chain", return_value={"job": "10", "next": "11"}):
            self.beat(session="S1", now=m(1))
        body = self.session_body()
        self.assertIn("because of: cluster maintenance", body)
        [s] = colab.parse_sessions([{"id": 1, "body": body, "user": {"login": "me"}}])
        self.assertEqual((s["maint"], s["chain"]), (span, {"job": "10", "next": "11"}))
        self.assertIn(f"until={cc._iso(m(90 + 21 * 60 + 120))}", self.leases["sensein/proj#3"]["body"])

    def test_a_newer_hold_by_a_member_ends_ours_an_outsiders_does_not(self) -> None:
        for assoc, kept in (("NONE", True), ("MEMBER", False)):
            self.picked()
            self.recent = []
            self.beat(session="S1", now=m(0), force=True)
            with mock.patch.object(colab, "_comments_since", return_value=[hold("kab", at=m(70), cid=77, assoc=assoc)]):
                self.beat(session="S1", now=m(80), force=True)
            self.assertEqual(bool(cc.load("S1").get("claims")), kept, assoc)


class RaceTests(th.Base):
    """Two agents take the same item at the same time."""
    BODY = "Picking this up\n\n<!-- colab-lease user=me until=2026-12-20T14:00:02Z -->"

    def test_the_earlier_hold_stands(self) -> None:
        ours = {**hold("me", at=T0 + timedelta(seconds=2), cid=12), "body": self.BODY}
        old, first, later = hold("zed", cid=3), hold("kab", at=T0, cid=11), hold("kab", at=T0 + timedelta(seconds=3), cid=13)
        self.assertEqual(cl.first_taker([], [first, ours], "", self.BODY), "kab")
        self.assertIsNone(cl.first_taker([], [ours, later], "", self.BODY))
        self.assertIsNone(cl.first_taker([old], [old, ours], "", self.BODY))  # the one that was free to take
        self.assertEqual(cl.first_taker([], [first], "", self.BODY), "kab")   # ours does not show yet
        self.assertIsNone(cl.first_taker([], [{**first, "author_association": "NONE"}, ours], "", self.BODY))
        same = {**ours, "id": 11}  # another session of the same person, in the same second
        self.assertEqual(cl.first_taker([], [same, ours], "https://github.com/o/r/issues/3#issuecomment-12", self.BODY), "me")

    def test_pick_and_takeover_give_the_item_back_to_the_first(self) -> None:
        rival, gave = hold("kab", at=T0, cid=11), []
        for takeover in (False, True):
            gh, reads = th.tv.GH(), [[], [rival]]
            with mock.patch.object(colab, "recent_comments", side_effect=lambda *a, r=reads, **k: r.pop(0) if len(r) > 1 else r[0]), \
                    mock.patch.object(colab, "lease_refusal", return_value=None), \
                    mock.patch.object(colab, "_gh_json", side_effect=self.gh_json), \
                    mock.patch.object(cv, "_release", side_effect=lambda *a: gave.append(a[1]) or True):
                with self.assertRaisesRegex(ValueError, "kab took sensein/proj#7 a moment earlier; your hold was given back"):
                    cv.pick(th.tv.tk.cfg(), "sensein/proj#7", gh, "me", worktree=self.root, takeover=takeover, reason="r",
                            members={"me", "kab"}, session="S9")
            self.assertEqual(len([q for q, _ in gh.posts]), 1)  # the hold only: nobody assigned, no takeover note
        self.assertEqual(gave, ["me", "me"])
        self.assertEqual(cc.load("S9")["claims"], [])

    def test_a_hold_that_cannot_be_read_again_is_given_back(self) -> None:
        gh = th.tv.GH()
        with mock.patch.object(colab, "recent_comments", side_effect=lambda *a, **k: None if gh.posts else []), \
                mock.patch.object(colab, "lease_refusal", return_value=None), \
                mock.patch.object(colab, "_gh_json", side_effect=self.gh_json), mock.patch.object(cv, "_release", return_value=True):
            with self.assertRaisesRegex(ValueError, "could not be read again"):
                cv.pick(th.tv.tk.cfg(), "sensein/proj#7", gh, "me", worktree=self.root, members={"me"})

    def test_the_first_renewal_settles_a_race_the_same_way(self) -> None:
        for mine, theirs, kept in ((2, 0, False), (0, 2, True), (0, 600, False), (600, 0, True)):
            cc.add_claim("S1", "sensein/proj#3", None, T0)
            at = lambda s: T0 + timedelta(seconds=s)  # noqa: E731
            self.leases["sensein/proj#3"] = {**hold("me", at=at(mine), until=m(300), cid=31), "created_at": cc._iso(at(mine))}
            self.recent = [hold("kab", at=at(theirs), until=m(300), cid=30)]
            self.beat(session="S1", now=m(20), force=True)
            self.assertEqual(bool(cc.load("S1")["claims"]), kept, (mine, theirs))
            (self.root / "cache/colab/beats/S1.json").unlink()


class ShownTests(th.Base):
    def test_silence_that_could_not_be_read_is_unknown(self) -> None:
        self.cfg["spaces"] = {"proj": {"steward": "a", "repos": ["proj"]}}
        read = colab.read_sessions(self.cfg, gh=lambda a: None, now_t=T0, jobs=lambda ids: set())
        notes = colab.team_notes(self.cfg, read, {"kab"}, T0, gh=lambda a: [])
        self.assertEqual((notes["no_heartbeat"], notes["sections"][0][1]), ([], ["Session activity could not be read, so that is unknown."]))
        pr = {"user": {"login": "kab"}, "repository_url": "https://api.github.com/repos/sensein/proj"}
        self.assertEqual(cl.no_heartbeat(self.cfg, [], {"kab"}, lambda a: {"items": [pr]} if "search/" in a[1] else None, T0, {}), [])
        self.assertEqual(len(cl.no_heartbeat(self.cfg, [], {"kab"}, lambda a: {"items": [pr]} if "search/" in a[1] else [], T0, {})), 1)

    def test_hold_states(self) -> None:
        away = cl.parse_away({}, "+10h", "break", T0)
        for minutes, extra, state in ((10, {}, "active"), (70, {}, "quiet"), (130, {}, "stale"), (300, {"away": away}, "away")):
            [h] = cc.hold_states({**session(until=m(120), progress=[], released=[]), **extra}, m(minutes), TIMES, set(), {})
            self.assertEqual(h["state"], state, minutes)
            self.assertIn({"stale": "STOPPED"}.get(state, state), cc.hold_line(h))

    def test_no_heartbeat_names_who_has_open_work_and_gave_no_sign(self) -> None:
        cfg = colab.load_config()
        cfg["spaces"] = {"proj": {"steward": "a", "repos": ["proj"]}}
        pr = lambda who, repo="proj": {"user": {"login": who}, "repository_url": f"https://api.github.com/repos/sensein/{repo}"}  # noqa: E731

        def gh(args):
            if "search/issues" in args[1]:
                return {"items": [pr("kab"), pr("kab"), pr("busy"), pr("pusher"), pr("silent"), pr("gone", "other"), pr("outsider")]}
            if "/activity?" in args[1]:
                return [{"activity_type": "push", "actor": {"login": "pusher"}, "timestamp": cc._iso(m(-10))}]
            if "/issues/comments" in args[1]:
                return [{"user": {"login": "kab"}, "created_at": cc._iso(m(-180))}]
            return []
        members = {"kab", "busy", "pusher", "silent", "gone"}
        rows = cl.no_heartbeat(cfg, [session("busy", m(-30)), session("kab", m(-600))], members, gh, T0, {})
        self.assertEqual([(r["user"], r["prs"], r["kind"]) for r in rows], [("silent", 1, ""), ("kab", 2, "comment")])
        line = cl.no_heartbeat_line(rows, T0)
        self.assertIn("No heartbeat: silent (1 open pull request, no sign in the last week)", line)
        self.assertIn("kab (2 open pull requests, last sign: a comment 3 h ago)", line)


if __name__ == "__main__":
    unittest.main()
