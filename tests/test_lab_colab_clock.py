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

    def why(self, now, comments, sessions=(), me="me", item=ISSUE, activity=(), blocking=(), jobs=None, notes=None):
        def gh(args):
            if "/activity?" in args[1]:
                return [{"activity_type": "push", "actor": {"login": w}, "timestamp": cc._iso(at)} for w, at in activity]
            return list(blocking) if args[1].endswith("/dependencies/blocking") else []
        with mock.patch.object(colab, "_running_jobs", return_value=set()):
            return cl.why_not_free(colab.load_config(), self.REF, item, comments, me, now, gh, list(sessions),
                                   {} if jobs is None else jobs, notes)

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


class ShownTests(th.Base):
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
