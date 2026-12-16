"""Tests for the claude-rc chain's run planning (no cluster needed: scontrol is stubbed)."""
from __future__ import annotations

import os
import shutil
import stat
import subprocess
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

RC = Path(__file__).resolve().parents[1] / "skills" / "orcd-remote" / "scripts" / "claude_rc"
SBATCH = RC / "claude-rc.sbatch"
SUBMIT = RC / "claude-rc-submit.sh"


def epoch(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%d %H:%M").replace(tzinfo=timezone.utc).timestamp())


@unittest.skipUnless(shutil.which("bash") and shutil.which("date"), "needs bash and GNU date")
class ClaudeRcPlanTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        bin_ = Path(self.tmp.name) / "bin"
        bin_.mkdir()
        self.reservation = Path(self.tmp.name) / "reservation"
        self.reservation.write_text("")
        stub = bin_ / "scontrol"   # `scontrol show reservation -o` prints the file's content
        stub.write_text(f"#!/bin/sh\ncat '{self.reservation}'\n")
        stub.chmod(stub.stat().st_mode | stat.S_IEXEC)
        clean = {k: v for k, v in os.environ.items() if not k.startswith("RC_")}
        self.env = {**clean, "PATH": f"{bin_}:{os.environ['PATH']}", "TZ": "UTC",
                    "RC_DIR": self.tmp.name, "RC_WORKDIR": self.tmp.name}

    def run_rc(self, *args, now, deadline, max_run=172800):
        env = {**self.env, "RC_NOW": str(now), "RC_DEADLINE": str(deadline), "RC_MAX_RUN": str(max_run)}
        out = subprocess.run(["bash", str(SBATCH), *args], env=env, capture_output=True, text=True, check=True)
        return out.stdout.split()

    def test_syntax(self):
        for f in (SBATCH, SUBMIT):
            subprocess.run(["bash", "-n", str(f)], check=True)

    def test_limit_capped_by_max_run(self):
        now = epoch("2026-12-01 00:00")   # third Tuesday of Dec 2026 is the 15th
        self.assertEqual(self.run_rc("limit", now=now, deadline=now + 30 * 86400), [str(172800 // 60)])

    def test_limit_capped_by_deadline(self):
        now = epoch("2026-12-01 00:00")
        self.assertEqual(self.run_rc("limit", now=now, deadline=now + 3600), ["60"])

    def test_limit_stops_before_default_maintenance_day(self):
        now = epoch("2026-12-14 00:00")
        ms = epoch("2026-12-15 00:00")
        self.assertEqual(self.run_rc("limit", now=now, deadline=now + 30 * 86400), [str((ms - 300 - now) // 60)])

    def test_limit_uses_scheduled_maint_reservation(self):
        self.reservation.write_text(
            "ReservationName=maint StartTime=2026-12-02T06:00:00 EndTime=2026-12-02T18:00:00 "
            "Duration=12:00:00 Nodes=ALL Flags=MAINT,IGNORE_JOBS,ALL_NODES\n")
        now = epoch("2026-12-01 00:00")
        ms = epoch("2026-12-02 06:00")
        self.assertEqual(self.run_rc("limit", now=now, deadline=now + 30 * 86400), [str((ms - 300 - now) // 60)])

    def test_plan_successor_starts_two_hours_early(self):
        now = epoch("2026-12-01 00:00")
        end = epoch("2026-12-03 00:00")
        begin, mins = self.run_rc("plan", str(end), now=now, deadline=now + 30 * 86400)
        self.assertEqual(int(begin), end - 7200)
        self.assertEqual(int(mins), 172800 // 60)

    def test_plan_successor_waits_out_maintenance(self):
        now = epoch("2026-12-14 00:00")
        end = epoch("2026-12-14 23:30")   # ends within an hour of the maintenance day
        begin, _ = self.run_rc("plan", str(end), now=now, deadline=now + 30 * 86400)
        self.assertEqual(int(begin), epoch("2026-12-16 00:00"))

    def test_submit_without_args_prints_usage(self):
        out = subprocess.run(["bash", str(SUBMIT)], env=self.env, capture_output=True, text=True)
        self.assertEqual(out.returncode, 2)
        self.assertIn("claude-rc-submit.sh check", out.stdout)

    def _stub(self, name, body):
        f = Path(self.tmp.name) / "bin" / name
        f.write_text("#!/bin/sh\n" + body + "\n")
        f.chmod(f.stat().st_mode | stat.S_IEXEC)

    def _start_env(self):
        home = Path(self.tmp.name) / "home"
        (home / ".claude").mkdir(parents=True, exist_ok=True)
        (home / ".claude" / ".credentials.json").write_text("{}")
        self._stub("sbatch", '[ "$1" = "--test-only" ] && exit 0; echo SBATCH "$@"')
        self._stub("squeue", "exit 0")
        self._stub("claude", "echo 2.0.0")
        # A maintenance reservation 60 days out, so the first run isn't cut short by the third-Tuesday fallback
        # when the suite happens to run in the days before one.
        self._stub("scontrol", 'case "$*" in *reservation*) echo "ReservationName=maint '
                               'StartTime=$(date -d "+60 days" +%Y-%m-%dT%H:%M:%S) '
                               'EndTime=$(date -d "+61 days" +%Y-%m-%dT%H:%M:%S) Nodes=ALL Flags=MAINT,ALL_NODES" ;; '
                               '*) echo "PartitionName=$3 MaxTime=$MAXTIME" ;; esac')
        env = {**self.env, "HOME": str(home), "RC_DIR": str(Path(self.tmp.name) / "state"), "MAXTIME": "2-00:00:00"}
        env.pop("ANTHROPIC_API_KEY", None)
        return env, home

    def submit(self, env, *args, cwd=None):
        return subprocess.run(["bash", str(SUBMIT), *args], env=env, capture_output=True, text=True,
                              stdin=subprocess.DEVNULL, cwd=cwd)

    def test_status_with_no_logs_succeeds(self):
        self._stub("squeue", "exit 0")
        out = self.submit(self.env, "status")
        self.assertEqual(out.returncode, 0, out.stderr)

    def test_start_refuses_home_missing_and_comma_folders(self):
        env, home = self._start_env()
        bad = Path(self.tmp.name) / "a,b"
        bad.mkdir()
        cases = ((str(home), "home folder"), ("/", "home folder"), ("/nonexistent", "No such folder"),
                 ("/nonexistent/sub", "No such folder"), (str(bad), "commas"))
        for folder, msg in cases:
            out = self.submit(env, "start", "-p", "x", "-w", folder)
            self.assertEqual(out.returncode, 2, folder)
            self.assertIn(msg, out.stdout)

    def test_start_refuses_short_partition(self):
        env, _ = self._start_env()
        env["MAXTIME"] = "04:00:00"
        work = Path(self.tmp.name) / "work"
        work.mkdir()
        out = self.submit(env, "start", "-p", "short", "-w", str(work))
        self.assertEqual(out.returncode, 2)
        self.assertIn("at least 12 hours", out.stdout)

    def test_start_passes_absolute_paths_to_the_chain(self):
        env, _ = self._start_env()
        # Pin the plan's clock two weeks before a maintenance day, so the first run is the full MaxTime
        # whatever today's date (the real deadline, 3 days from now, is always later than this).
        env["RC_NOW"] = str(epoch("2026-12-01 00:00"))
        work = Path(self.tmp.name) / "work"
        work.mkdir()
        out = self.submit(env, "start", "-p", "long", "-w", "work", "-d", "+3 days", cwd=self.tmp.name)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        self.assertIn(f"RC_WORKDIR={work.resolve()}", out.stdout)
        self.assertIn("-p long -t 2880 -c 2 --mem=16G", out.stdout)

    def _record(self, name):
        log = Path(self.tmp.name) / f"{name}.calls"
        self._stub(name, f'echo "$*" >> \'{log}\'')
        return log

    def _calls(self, log):
        return log.read_text().splitlines() if log.exists() else []

    def _func(self, *names):
        return "".join(subprocess.run(["sed", "-n", f"/^{n}() {{/,/^}}/p", str(SBATCH)], capture_output=True,
                                      text=True, check=True).stdout for n in names)

    def _vars(self, *names):
        return "".join(subprocess.run(["sed", "-n", f"/^{n}=/p", str(SBATCH)], capture_output=True,
                                      text=True, check=True).stdout for n in names)

    def test_reap_kills_only_this_jobs_numeric_pids(self):
        self._stub("scontrol", "printf 'PID JOBID STEPID LOCALID GLOBALID\\n-1 555 batch 0 0\\n1 555 batch 0 0\\n"
                               "4321 555 batch - -\\n4322 555 0 0 0\\n999 777 batch - -\\n'; echo \"$SELF 555 batch - -\"")
        self._stub("sleep", "exit 0")
        prog = 'kill() { echo "KILL $*"; }; SELF=$$; export SELF; SLURM_JOB_ID=555\n' + self._func("reap_job") + "reap_job\n"
        out = subprocess.run(["bash", "-c", prog], env=self.env, capture_output=True, text=True).stdout
        kills = [l for l in out.splitlines() if l.startswith("KILL")]
        self.assertEqual(kills, ["KILL -TERM 4321 4322", "KILL -KILL 4321 4322"])

    def test_server_temp_files_on_scratch_swept_and_removed(self):
        tmp = Path(self.tmp.name) / "tmp"
        (tmp / "111").mkdir(parents=True)   # a job that is gone: swept
        (tmp / "222").mkdir()               # a job still in the queue: kept
        self._stub("squeue", 'printf "222\\n999\\n"')
        e = {**self.env, "USER": "user", "SLURM_JOB_ID": "999", "RC_DEADLINE": "1",
             "RC_WORKDIR": str(Path(self.tmp.name) / "missing")}  # refuses to start right after the temp setup
        out = subprocess.run(["bash", "-c", f'trap "" USR1; source "{SBATCH}"; echo "TMP=$TMPDIR CC=$CLAUDE_CODE_TMPDIR"'],
                             env=e, capture_output=True, text=True)
        self.assertNotEqual(out.returncode, 0)
        self.assertFalse((tmp / "111").exists())
        self.assertTrue((tmp / "222").exists())
        self.assertFalse((tmp / "999").exists())   # removed at exit
        self.assertEqual(stat.S_IMODE(tmp.stat().st_mode), 0o700)
        text = SBATCH.read_text()
        self.assertIn('export CLAUDE_CODE_TMPDIR=$RC_TMP TMPDIR=$RC_TMP', text)
        self.assertLess(text.index("RC_TMP=$RC_DIR/tmp"), text.index('claude remote-control" /dev/null'))
        self.assertGreater(text.index("RC_TMP=$RC_DIR/tmp"), text.index("watch) watch_chain"))

    def test_sweep_skipped_when_squeue_fails(self):
        tmp = Path(self.tmp.name) / "tmp"
        (tmp / "111").mkdir(parents=True)
        self._stub("squeue", "exit 1")
        e = {**self.env, "USER": "user", "SLURM_JOB_ID": "999", "RC_DEADLINE": "1",
             "RC_WORKDIR": str(Path(self.tmp.name) / "missing")}
        subprocess.run(["bash", "-c", f'trap "" USR1; source "{SBATCH}"'], env=e, capture_output=True, text=True)
        self.assertTrue((tmp / "111").exists())
        self.assertFalse((tmp / "999").exists())

    def _watch(self, now, deadline, running="", **env):
        self._stub("squeue", f'case "$*" in *"-t R"*) printf "{running}" ;; esac')
        sb = self._record("sbatch")
        e = {**self.env, "RC_NOW": str(now), "RC_DEADLINE": str(deadline), "USER": "user", **env}
        subprocess.run(["bash", str(SBATCH), "watch"], env=e, capture_output=True, text=True, check=True)
        return self._calls(sb)

    def test_watch_alerts_when_no_server_is_live_and_resubmits(self):
        now = epoch("2026-12-01 00:00")
        calls = self._watch(now, now + 86400)
        alerts = [c for c in calls if "--mail-type=BEGIN" in c]
        self.assertEqual(len(alerts), 1)
        self.assertIn("-J claude-rc ALERT: no live server", alerts[0])
        self.assertIn("-p mit_quicktest", alerts[0])
        watch = [c for c in calls if "claude-rc-watch" in c]
        self.assertEqual(len(watch), 1)
        self.assertIn("--begin=now+30minutes", watch[0])
        self.assertTrue(watch[0].endswith("claude-rc.sbatch watch"))

    def test_watch_quiet_while_the_running_servers_log_grows(self):
        now = epoch("2026-12-01 00:00")
        log = Path(self.tmp.name) / "claude-rc-42.out"
        log.write_text("x")
        os.utime(log, (now - 60, now - 60))
        calls = self._watch(now, now + 86400, running="42\\n", RC_ALERT_PARTITION="alerts")
        self.assertFalse([c for c in calls if "--mail-type=BEGIN" in c])
        self.assertEqual(len(calls), 1)
        self.assertIn("-p alerts", calls[0])

    def test_watch_stops_after_deadline(self):
        now = epoch("2026-12-01 00:00")
        self.assertEqual(self._watch(now, now - 60), [])

    def test_watchdog_alerts_then_restarts_a_silent_server(self):
        self._stub("sleep", "exit 0")
        sb = self._record("sbatch")
        log = Path(self.tmp.name) / "silent.out"
        log.write_text("x")
        self._stub("ss", "exit 0")          # no connection
        self._stub("pgrep", "exit 1")
        prog = ('kill() { [ "$1" = -0 ] && return 0; echo "KILL $*"; }; child=1; SLURM_JOB_ID=7; '
                f'LOG={log}; RC_DIR={self.tmp.name}\n' + self._vars("WARN_IDLE", "STALL_IDLE")
                + self._func("alert", "descendants", "server_connected", "watchdog") + "watchdog\n")
        out = subprocess.run(["bash", "-c", prog], env=self.env, capture_output=True, text=True, check=True).stdout
        alerts = self._calls(sb)
        self.assertEqual(len(alerts), 1)
        self.assertIn("server silent and disconnected 900s", alerts[0])
        self.assertIn("restarting server", out)
        self.assertTrue((Path(self.tmp.name) / ".stalled-7").exists())

    def test_watchdog_keeps_a_quiet_but_connected_server(self):
        self._stub("sleep", "exit 0")
        sb = self._record("sbatch")
        self._stub("pgrep", 'case "$*" in "-P 1") echo 55 ;; *) exit 1 ;; esac')
        self._stub("ss", "echo '0 0 10.0.0.1:5000 1.2.3.4:443 users:((\"2.1.339\",pid=55,fd=21))'")
        log = Path(self.tmp.name) / "quiet.out"
        log.write_text("x")                  # never grows
        n = Path(self.tmp.name) / "n"
        n.write_text("0")
        # the server is up for 45 minutes of checks, then exits
        prog = (f'kill() {{ [ "$1" = -0 ] || {{ echo "KILL $*"; return; }}; c=$(cat {n}); echo $((c+1)) > {n}; [ "$c" -lt 45 ]; }}; '
                f'child=1; SLURM_JOB_ID=8; LOG={log}; RC_DIR={self.tmp.name}\n' + self._vars("WARN_IDLE", "STALL_IDLE")
                + self._func("alert", "descendants", "server_connected", "watchdog") + "watchdog\n")
        out = subprocess.run(["bash", "-c", prog], env=self.env, capture_output=True, text=True, check=True).stdout
        self.assertFalse(self._calls(sb))
        self.assertNotIn("restarting server", out)
        self.assertTrue((Path(self.tmp.name) / ".alive-8").exists())

    def test_watch_counts_the_alive_heartbeat(self):
        now = epoch("2026-12-01 00:00")
        log = Path(self.tmp.name) / "claude-rc-43.out"
        log.write_text("x")
        os.utime(log, (now - 7200, now - 7200))   # quiet log
        alive = Path(self.tmp.name) / ".alive-43"
        alive.write_text("")
        os.utime(alive, (now - 60, now - 60))
        calls = self._watch(now, now + 86400, running="43\\n", RC_ALERT_PARTITION="alerts")
        self.assertFalse([c for c in calls if "--mail-type=BEGIN" in c])

    def test_start_submits_the_watch_job(self):
        env, _ = self._start_env()
        work = Path(self.tmp.name) / "work"
        work.mkdir()
        out = self.submit(env, "start", "-p", "long", "-w", str(work), "-a", "alerts")
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)
        watch = [l for l in out.stdout.splitlines() if "claude-rc-watch" in l]
        self.assertEqual(len(watch), 1)
        self.assertIn("-p alerts", watch[0])
        self.assertIn("RC_ALERT_PARTITION=alerts", watch[0])

    def test_status_reads_the_running_servers_log_not_the_newest(self):
        self._stub("squeue", 'case "$*" in *"-t R"*) printf "2026-12-02T10:00:00 42\\n2026-12-01T00:00:00 41\\n" ;; esac')
        old, new = Path(self.tmp.name) / "claude-rc-41.out", Path(self.tmp.name) / "claude-rc-42.out"
        old.write_text("SERVER LINE\n")
        new.write_text("waiting for predecessor 41\n")
        os.utime(old, (1, 1))
        out = self.submit({**self.env, "USER": "user"}, "status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn("SERVER LINE", out.stdout)
        self.assertNotIn("waiting for predecessor", out.stdout)

    def test_stop_cancels_the_chain_and_its_watch(self):
        sc = self._record("scancel")
        out = self.submit({**self.env, "USER": "user"}, "stop")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertEqual(self._calls(sc), ["-u user -n claude-rc", "-u user -n claude-rc-watch"])

    def test_watch_status_lists_the_watch_job(self):
        sq = self._record("squeue")
        out = self.submit({**self.env, "USER": "user"}, "watch-status")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(any("-n claude-rc-watch" in c for c in self._calls(sq)))


if __name__ == "__main__":
    unittest.main()
