# Claude Code on ORCD with remote control

Goal: a Claude Code session that runs on ORCD for days, which you drive from the Claude app, claude.ai/code or your phone. The work, and any data it reads, stays on the cluster. It runs as a chain of Slurm jobs, not on a login node.

The scripts are in [`scripts/claude_rc/`](../scripts/claude_rc/): `claude-rc-submit.sh` (what you run, on a login node) and `claude-rc.sbatch` (the job).

## Before you start

1. **An ORCD account and ssh access**: see [setup.md](setup.md). You need a key installed through the OnDemand portal.
2. **A partition you can use for days.** Pick it with the planner, at the size the chain asks for:

   ```bash
   uv run <skill>/scripts/orcd_submit.py --plan --cpus 2 --mem 16G --time 2-00:00:00
   ```

   A group partition is best; `mit_normal` (12 h) works too, with more hand-overs. `start` refuses partitions under 12 hours, because each successor starts 2 hours early and waits. `check` lists the partitions you may submit to and marks the too-short, preemptable and transfer-only ones. `--plan` does not check CPU or memory QOS ceilings; see "Failure modes".
3. **Claude Code on ORCD**, installed in your home without root:

   ```bash
   curl -fsSL https://claude.ai/install.sh | bash      # official installer; puts `claude` in ~/.local/bin
   ```

4. **Sign in once, interactively**, in your ssh session, in the folder you will serve (default `~/orcd/scratch`):
   - `claude auth login` with a claude.ai account whose organization allows Remote Control (it prints a link to open on your laptop or phone);
   - `claude`, answer the folder-trust prompt, then `/exit`;
   - `claude remote-control`, answer `Enable Remote Control? (y/n)` with `y`, then Ctrl-C. The answer persists; a batch job cannot give it.

   Unset `ANTHROPIC_API_KEY` before starting: remote control uses the claude.ai sign-in, and jobs would inherit the key.

## Operating it

Run these on a login node:

```bash
RC=<orcd-remote skill dir>/scripts/claude_rc
bash $RC/claude-rc-submit.sh check                  # ✓/✗ per prerequisite, and the partitions you can use
bash $RC/claude-rc-submit.sh start -p <partition>   # default: serve ~/orcd/scratch for 14 days, 2 CPUs, 16G
bash $RC/claude-rc-submit.sh status                 # jobs, and the running server's log with its last-write age
bash $RC/claude-rc-submit.sh watch-status           # the watch job and the last open alert
bash $RC/claude-rc-submit.sh stop                   # cancel the chain and the watch job
```

`start` options:
- `-d "2026-12-20 09:00"` or `-d "+30 days"` sets the deadline;
- `-c` and `-m` set CPUs and memory;
- `-w <folder>` sets the folder served. Run `claude` in it once and trust it first, or the session waits at that prompt. `start` refuses your home folder and any folder above it, which hold your keys and sign-ins;
- `-a <partition>` runs the alert and watch jobs there (default `mit_quicktest`).

Once the job starts, the log shows "Connected", and the session is listed in your Claude app and at claude.ai/code, where you can start conversations in it.

To change the deadline, partition or size: `stop`, then `start` again. One chain per person: `start` refuses while a `claude-rc` or `claude-rc-watch` job exists.

## What the chain does

- `start` copies the job script into `RC_DIR` (by default `claude-rc/` in your resolved `~/orcd/scratch`, mode 700) and submits that copy with an absolute `-o RC_DIR/claude-rc-<jobid>.out`. Successors use the copy, so updating the skill never changes a running chain.
- Each run lasts up to the partition's MaxTime (read from `scontrol show partition`), capped at 2 days, the deadline, and 5 minutes before the next maintenance window. The window is the next `MAINT` reservation on all nodes, or else the third Tuesday of the month from 00:00 for 24 hours.
- `claude update` runs at each start.
- Claude Code's temp files (command output, task logs, the scratchpad) go to `RC_DIR/tmp/<jobid>` (mode 700), through `CLAUDE_CODE_TMPDIR` and `TMPDIR`, not the node's `/tmp`. A shared node's `/tmp` can be filled by other users' jobs. The folder is removed when the job exits, and folders left by jobs that are gone are swept at the next start.
- About 90 seconds after `claude remote-control` starts, the run submits its successor with `--begin` 2 hours before the run ends. The successor starts, waits for its predecessor to leave the queue (a job in `COMPLETING` counts as gone), then starts its server: the hand-over is a short reconnect.
- A server that exits within 90 seconds with "already served" (the predecessor's server has not released the folder yet) is retried every 30 seconds, up to 20 times.
- `--signal=B:USR1@600`: 10 minutes before the time limit the run stops its server, submits a successor after itself if none was pre-submitted, and exits.
- At the end the job reaps its leftover processes (`reap_job`): only PIDs that `scontrol listpids` lists for this job, numeric and greater than 1.
- Alerts are e-mails from Slurm: a 1-second job on the alert partition with `--mail-type=BEGIN` and the message in its job name (`claude-rc ALERT: ...`). Slurm sends them to the address it has for your account.
- **In-run watchdog**: once a minute the job checks that the server is alive: its log grew, or one of its processes holds an established HTTPS connection (`ss -tnp`). Newer Claude Code versions print nothing while idle, so log growth alone is not a health signal. After 15 minutes with neither, it alerts; after 30 minutes it kills the server and starts a new one in the same job. Its own alert line does not count as output. Each healthy check touches `RC_DIR/.alive-<jobid>`.
- **Watch job** (`claude-rc-watch`): a 5-minute job on the alert partition every 30 minutes until the deadline, each resubmitting the next (scrontab is disabled on ORCD). It alerts "no live server" when no running `claude-rc` job touched its `.alive-<jobid>` heartbeat or wrote to its own log in the last 15 minutes (outside maintenance windows, at most every 3 hours), and "recovered" when one does again.

## Sessions across restarts

- A remote-control server serves one folder; a second server on the same folder fails with "This folder is already served".
- A restart within about 4 hours usually reattaches the same environment and its sessions, even on another node. Longer gaps may create a new environment.
- Only the default session is created when the server starts. Other sessions reattach when you reopen them.
- `claude remote-control --continue` switches to single-session mode; do not use it for the server.
- `scontrol requeue` kills the batch script at once, so nothing after it in the script runs. That is why the chain hands over to pre-started successor jobs instead of requeueing itself.

## Health check

Read the **running server's own log**: the oldest running `claude-rc` job's `RC_DIR/claude-rc-<jobid>.out`, as `status` does. Not the newest-modified file: during a hand-over the waiting successor's log is newer and idle by design. An idle server may write nothing for hours (Claude Code 2.1.339 and later), so a quiet log is normal. The health signal is the `.alive-<jobid>` heartbeat, which the job touches each minute while the server is connected.

## Failure modes

| Symptom | Cause | Fix |
| --- | --- | --- |
| Log: "Remote Control was turned off by your organization's policy" | the signed-in account's organization disables Remote Control | `claude auth login` with an account whose organization allows it |
| Job sits at `Enable Remote Control? (y/n)` | first-run prompt never answered | Run `claude remote-control` once interactively and answer `y` |
| Log: "This folder is already served", job exits | another server (an old chain, an interactive run) serves the folder | `stop`, end the other server, `start`; during a hand-over the chain retries by itself |
| Group partition job pends with `QOSGrpMemLimit` | the group QOS memory cap is used up; `--plan` does not check it | `stop`, then `start -p` another partition |
| Chain gone; `sacct` shows `CANCELLED by 0` | an admin drain (driver updates) cancelled the jobs | The watch job alerts; `start` again |
| Every job fails at launch, on any partition: `ExitCode 0:53`, no log | the personal scratch 1 M inode cap is reached | Clean up from a job that logs to home: `sbatch -p <partition> -o $HOME/cleanup-%j.out --chdir=$HOME ...`; check with `orcd_storage.py` |
| `JOB NOT ENDING WITH SIGNALS`, node drained | leftover session processes outlived the job | `reap_job` prevents it; a chain started from an older copy of the script: `stop`, then `start` |
| All your processes on a node died at a hand-over, the waiting successor too | an older `reap_job` passed the `-1` row of `scontrol listpids` to `kill` | `stop`, then `start`, to install the current script |
| "Environment missing" in Claude Desktop | usually a stale list, or the wrong account or organization selected | Refresh; check the account and organization; `status` shows whether the server is live |
| Every command in the session fails with `ENOSPC` on `/tmp/claude-<uid>` | other users' jobs filled the node's `/tmp`; a chain started from an older copy of the script keeps Claude Code's temp files there | `stop`, then `start`, to install the current script (it uses `RC_DIR/tmp`). Slurm runs each job with the script it was submitted with, so a queued successor keeps the old behavior until the chain is restarted |
| An alert e-mail "server silent 900s" every 16 minutes while the server works | a chain started from an older script judged health by log growth, and Claude Code 2.1.339 no longer writes while idle | Install the current script (`stop`, then `start`); a running job keeps its old watchdog until its successor takes over |
| Alert "server silent" or "no live server" | hung server, or no job running | `status`; the watchdog restarts a hung server after 30 minutes |

## Notes

- Sessions on ORCD don't get the claude.ai GitHub connector. Add GitHub's MCP server per [github-mcp.md](github-mcp.md), and run `gh auth login` on ORCD for the `gh` CLI.
- Restricted data rules still apply: the session sends what it reads to the model API. Process restricted data only in jobs with open models.
