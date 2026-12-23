---
name: orcd-remote
description: Work with MIT's ORCD/Engaging Slurm cluster (eofe7), both from a laptop or sandbox over SSH (orcd-login.mit.edu) and when already ON the cluster, in a login node, a Claude session there, or inside a job. Use whenever the user mentions ORCD, Engaging, "the MIT cluster", Slurm, sbatch/srun/squeue/sacct, partitions, QOS limits, worker pools, cluster GPUs (H100/H200/A100/L40S), cluster scratch/storage/quotas, ssh trouble reaching orcd-login, or anything too big for a laptop - even without naming ORCD. Detects where it runs and executes locally on the cluster, otherwise over ssh (key + Duo via the OnDemand portal); discovers this user's own partitions, GPUs and storage instead of assuming, plans placement with live fit and node health, guards job allocations, keeps job IO off $HOME, submits and tracks jobs, and diffs cluster config over time.
---

# MIT ORCD Remote Execution

Run work on MIT's ORCD cluster (`orcd-login.mit.edu`, Slurm cluster `eofe7`,
"Engaging") from your own machine over one multiplexed SSH connection, or directly when
already on the cluster (see "On the cluster"). Every script is run with
`uv run` (PEP 723 header, `requires-python >=3.10`, no dependencies).

Every number below is a snapshot: trust script output over docs. When answering
a person, lead with the decision (what to run, where, when it starts); evidence
after.

## Start here, every session

Run the scripts by path from any directory; they find each other.

```bash
uv run <skill>/scripts/orcd_doctor.py        # access working? exact fix if not; exit 0 = reachable
uv run <skill>/scripts/orcd_resources.py --gpus --idle   # what you may run on, what is free now
uv run <skill>/scripts/orcd_storage.py       # where data goes, quotas, tiers
uv run <skill>/scripts/orcd_snapshot.py --save           # baseline config; later --diff (exit 2 = drift)
```

## Connection rules

- sshd requires `publickey` **and** `keyboard-interactive` (Duo). Sign in once
  at <https://orcd-ood.mit.edu/>; while that trust holds, ssh is silent. A Duo
  prompt on ssh means it lapsed: sign in again, or run `ssh orcd` by hand. Keys
  are not the problem.
- **Never set `BatchMode=yes`.** It disables keyboard-interactive, so auth
  always fails with `Permission denied (keyboard-interactive)` -- looks like a
  bad key, is not.
- One `ControlMaster` socket (`ControlPersist 12h`) carries the session.
  `orcd_doctor.py --fix` writes the correct `~/.ssh/config` block; use the
  scripts or `ssh orcd`, never hand-rolled flags.
- 10 failed Duo attempts lock the account for 90 min. Close anything that
  auto-reconnects (VS Code Remote-SSH) before retrying.

## First-time setup

No passwords over ssh: the key is installed through the portal
([references/setup.md](references/setup.md)).

1. `ssh-keygen -t ed25519` (passphrase held in `ssh-agent`).
2. Sign in at <https://orcd-ood.mit.edu/>; **Clusters -> Shell Access**.
3. Append the `.pub` line to `~/.ssh/authorized_keys` there.
4. `uv run orcd_doctor.py --fix --user <mit-username>` (add `--identity <key>`
   if the ORCD key is not the first of `id_ed25519`/`id_ecdsa`/`id_rsa`).

**Cloud or sandbox session** (Claude Code on the web, CI): the key lives in an
ephemeral container, and authorizing it grants that container account access.
Say so. If the doctor's `tcp port 22` check passes, `orcd_doctor.py
--sandbox-setup` mints a dedicated identifiable key and prints the exact
`authorized_keys` command (and its revocation) for the **account owner** to
run -- the agent never adds a key itself. If port 22 is blocked, no key helps;
the environment's network policy must allow ssh egress.

A reachable account may still lack a Slurm association or `orcd_rg_*` storage
groups (the doctor WARNs). Fix: email orcd-help@mit.edu.

## Login nodes are for orchestration, not work

`ssh orcd '<cmd>'` runs on a shared login node. Editing, git, scheduler
queries, quota checks: fine. Anything that computes, compiles, resolves an
environment, unpacks a dataset or checksums a tree: run it in a job.

```bash
ssh orcd 'srun -p mit_quicktest -t 15 -c 4 --mem=8G <cmd>'           # <=15 min, starts ~instantly
ssh orcd -t 'srun -p mit_quicktest -t 15 -n 1 --mem=8G --pty bash'    # interactive shell
```

Longer than 15 min: `ou_*_high` or `mit_normal` with a short `-t`. Large
copies: `mit_data_transfer`. See [references/slurm.md](references/slurm.md).

## Discovering what you can run on

Entitlement is per person (`AllowGroups` plus the partition's own QOS); never
hardcode a partition. `orcd_resources.py` asks the scheduler; `orcd_submit.py
--plan` reports where a real request lands and **when it would start**.

- `sbatch --test-only` is the access oracle but ignores QOS TRES ceilings.
  `--plan` cross-checks the GPU ceilings in `MaxTRESPU` (yours) and `GrpTRES`
  (one pool shared with the whole group) and marks impossible rows `EXCEEDS`;
  CPU/memory ceilings are not checked.
- **Never pass `--qos`** (-> `Invalid qos specification`); the partition
  supplies it.
- **Request GPUs by model**: `--gres=gpu:h100:2`. Untyped may land on an L4 or
  an H200; partitions labelled `untyped` accept only `gpu:N`.
- **`--test-only` start times can be wildly pessimistic** (predicted December,
  started in 90 s). To know what runs *now*, read free GPUs per node, skipping
  `mix-` (planned) nodes and nodes in others' active reservations, net of QOS
  caps and your own pending jobs; then confirm with a 2-minute `sleep` probe
  ([references/slurm.md](references/slurm.md#is-a-gpu-free-now)).
- **Never compute on a login node.** Group partitions, caps and what has been
  free: [references/sensein.md](references/sensein.md#partitions-open-to-satras-account-snapshot-2026-10-27).

## Storage

| Group prefix -> mount | Tier | Use |
| --- | --- | --- |
| `fstor*` -> `/orcd/scratch`, `/orcd/compute` | flash | job IO |
| `hstor*` -> `/orcd/data`, `/orcd/pool` | capacity | datasets, results |
| `core*` -> `/orcd/archive` | archive | cold data |
| `nfs*` -> `$HOME` | home | code and config only |

- **Only `$HOME` is backed up.** Treat every other tier as unprotected.
- **`$HOME` is the slowest tier and the default cwd.** Job IO and stdout go
  elsewhere: `orcd_submit.py --chdir <flash path> --output '%x-%j.out'`.
- **1 M inode caps** on `~` and `~/orcd/scratch`. Unpacked image sets and venvs
  hit them at a few percent of the byte quota; it presents as "disk full".
  Keep datasets as archives or shards.
- **Two flash scratches.** Personal `~/orcd/scratch` (1 TB): Python
  environments and `UV_CACHE_DIR`. Group `/orcd/scratch/bcs/<NNN>/<user>` (as
  listed by `orcd_storage.py`): runs. Group dirs are group-readable and closed to others --
  `orcd_storage.py --setup` creates yours with `chmod o-rwx`; job scripts start
  with `umask 027`.
- **Symlink forms in anything shared**: `~/orcd/scratch`, resolved at runtime
  with `readlink -f`. `/orcd/scratch/orcd/<NNN>/<user>` shards are per-person.
- Quotas appear only in `~/orcd/.quota` (`df` shows the whole filesystem);
  `orcd_storage.py` reads it.
- With uv on scratch, `export UV_LINK_MODE=hardlink` (the default copies about
  60k inodes per venv) and keep `UV_CACHE_DIR` on the same filesystem as the venvs.
- Before placing a dataset, ask for file count and access pattern; size alone
  decides nothing.
- Traps: bare `df -h` hangs on a stale mount (use `/proc/mounts` and
  `timeout`); `/orcd` is autofs (listing a parent is not an inventory).

Measured throughput and the stage-in/stage-out pattern:
[references/storage.md](references/storage.md).

## Group layer: sensein

[references/sensein.md](references/sensein.md) with machine-readable
[assets/sensein.json](assets/sensein.json), loaded by `orcd_storage.py` (other
groups: `--group-config` or `ORCD_GROUP_CONFIG`). Covers which
`/orcd/data/{satra,dandi,linc}` trees are ours, the WebMoira lists that grant
access, and consolidation: one shared `HF_HOME` with every model **pinned by
commit hash, never a floating `main`**; shared `models/`, `datasets/`,
`cache/<tool>` (senselab, structsense ontologies); per-user `users/`. Check
there before downloading anything reusable, and list new shared assets there.

## On the cluster

When already on ORCD (a login node, or a Claude session running there) the
scripts need no ssh: `orcd_common.on_cluster()` is true when `sbatch`, `sinfo`
and `squeue` are all on PATH (override: `ORCD_MODE=local|remote`), and every
cluster call then runs `bash -c` locally from `$HOME`. `--host` still selects
the ssh target in the remote case. The doctor reports the ssh checks (client,
key, config, Duo) as "n/a on cluster".

uv is required: the login node's `python3` is 3.6 and the scripts need 3.10+.
Run them as `$HOME/.local/bin/uv run <skill>/scripts/orcd_<name>.py`. If uv is
missing the scripts print the install step and stop; they never fall back to the
system python3. Install it from a laptop with `uv run orcd_uv.py --install`, or on
the cluster with `curl -LsSf https://astral.sh/uv/install.sh | sh` (writes only
`$HOME/.local/bin`, edits no shell profile). The first `uv run` downloads a
Python (about 30 MB, a few seconds to a minute on the login node) and caches it
under `$HOME`; later runs start immediately. Do no compute on login nodes:
scheduler and storage queries only.

## Claude Code on ORCD with remote control

To keep a Claude Code session running on ORCD for days and drive it from the Claude app, claude.ai/code or a phone, use `scripts/claude_rc/claude-rc-submit.sh` on a login node: `check`, `start -p <partition> [-d <deadline>] [-a <alert partition>]`, `status`, `watch-status`, `stop`. It runs `claude remote-control` as a chain of Slurm jobs that hand over to pre-started successors before each time limit and around maintenance windows, with e-mail alerts, an in-run watchdog and a watch job; never on a login node. Choose the partition with `orcd_submit.py --plan --cpus 2 --mem 16G --time 2-00:00:00`; never assume one. Judge health from the running server's own log (`status`), not the newest log file. Setup, operation and failure modes are in [references/remote-control.md](references/remote-control.md). The person signs in to Claude and answers the first-run "Enable Remote Control?" prompt once, interactively, in their own ssh session; never handle their credentials.

## GitHub tools in Claude Code on ORCD

As of 2026-11-19, the claude.ai GitHub connector does not reach Claude Code sessions on ORCD, including remote-control ones. To give those sessions GitHub's read tools (issues, PRs, files, Projects), add GitHub's official MCP server once per person, signed in with their own `gh` login. Use read-only mode; the token is fetched from `gh` at connect time and never stored. Ask the user first, because the command changes their `~/.claude.json`. The exact command and notes are in [references/github-mcp.md](references/github-mcp.md).

## Python: uv in the cluster `$HOME`

Login-node `python3` is 3.6 and there is no system uv or conda; the skill scripts themselves need uv.

```bash
uv run orcd_uv.py             # installed? version? on PATH?
uv run orcd_uv.py --install   # install or upgrade; never edits shell profiles
```

Scripts call `$HOME/.local/bin/uv` by absolute path. **Any shell-profile edit
(`~/.bashrc`, `~/.bash_profile`, `~/.profile`, by hand or by an installer)
needs the user's explicit yes first**; then `orcd_uv.py --add-to-path
--user-approved`. Build environments inside a `mit_quicktest` job on
`~/orcd/scratch/envs` with `UV_CACHE_DIR=$(readlink -f ~/orcd/scratch)/uv-cache`.

## Getting code onto the cluster

Login nodes have no GitHub credentials, no agent forwarding, and no accepted
GitHub host key, so `git fetch` fails there by default. The doctor reports
`git over ssh (cluster)`; recipes in [references/code.md](references/code.md).

- Test: `ssh orcd 'ssh -o BatchMode=yes -T git@github.com'` (BatchMode is
  right for GitHub; wrong only for ORCD's Duo).
- Enable: a read-only **deploy key** generated on the cluster into a dedicated
  file, with `CheckHostIP no` for `github.com`.
- No key: `git bundle` -- one credential-free file. Resolve `~/orcd/scratch`
  locally first; scp never expands `$VARS`.
- Echo `git rev-parse HEAD` into job output. Reuse checkouts and venvs (a fresh
  `uv sync` costs tens of thousands of inodes).

## Submitting and tracking

```bash
uv run orcd_submit.py --plan --gpus 1 --gpu-type h100 --cpus 8 --mem 64G --time 2:00:00
uv run orcd_submit.py --script train.sh --gpus 1 --gpu-type h100 --cpus 8 --mem 64G --time 4:00:00 \
    --chdir /orcd/scratch/bcs/<NNN>/<user>/runs --output '%x-%j.out'
uv run orcd_submit.py --queue
uv run orcd_submit.py --status <jobid>
```

- Other flags: `--partition` (pin), `--nodes`, `--array`, `--name`,
  `--wrap '<cmd>'` or `--remote-script <path>` instead of `--script`.
- `--plan` before any long job: partition choice moves start time from minutes
  to days, and it names any reservation the `-t` would cross (a maintenance
  window holds such a job until it ends, reported only as `PENDING`).
- **Run `--plan` before every submission.** Node health filtering is automatic:
  nodes that are down, drained/draining, failing, not responding, invalid or in
  maintenance, or whose `Gres` disagrees with `CfgTRES`/`GresUsed` (or whose
  `Reason` names a GPU fault), are skipped for `fits now` and are excluded from
  the real submission to the chosen partition. They are listed with their reason
  under "Skipped nodes" (`skipped_nodes` in `--json`). `--exclude NODES` is an
  optional plain flag, empty by default; no node names are built in.
- **Trust `fits now` over test-only start times.** `--plan` shows each
  partition's MaxTime (`EXCEEDS time limit` when `-t` is above it) and whether
  an allowed, healthy, non-excluded node has the cpus/mem/gres idle right now.
  `sbatch --test-only` ignores backfill and can report days for a job that
  starts at once. `fits now` ignores pending jobs ahead of you (`PEND` column).
  Soonest-start pick ranks fits-now first.
- **Programs can choose a partition**: `orcd_submit.py --plan --json ...` prints
  `rows` (each with `fits_now`, `max_time`, `exceeds_time`, `excluded`,
  `would_start`, `pending_jobs`), `skipped_nodes` (`node`, `partition`, `reason`)
  and `soonest`; e.g. a pipeline's placement hook.
- **Every GPU job script starts with the allocation guard**, so a job never runs
  on GPUs outside its allocation (a node with a bad GRES config or missing
  device confinement would otherwise expose, or collide with, other tenants'
  GPUs). Right after the `#SBATCH` lines:
  ```bash
  "$HOME/.local/bin/uv" run --quiet "$HOME/path/to/orcd-remote/scripts/orcd_alloc_guard.py" || exit 1
  ```
  It checks that `nvidia-smi -L` and `CUDA_VISIBLE_DEVICES` show exactly the
  GPUs in `SLURM_GPUS_ON_NODE`/`SLURM_JOB_GPUS`, that no process outside this
  job (by `/proc/<pid>/cgroup`) is using a visible GPU, and that the cgroup
  devices list is not wide open. On any mismatch it prints what it saw to
  stderr and exits 1. Failure meanings: "shows N GPU(s) but ... allocates M" =
  the node does not confine devices or GRES is misconfigured; "in use by pid"
  = another tenant is on your GPU; "devices.list allows all devices" = no
  confinement. Do not work around it: resubmit with `--exclude <that node>` and
  report the node to ORCD support. Copy the script to the cluster once (e.g.
  under `~/.orcd-jobs/`) so jobs can call it.
- **Always set `--mem`.** Default is 1 GB per CPU; jobs die mid-run.
- **Arrays**: each task is a submitted job. Max array = partition
  `MaxSubmitPU + 1` (`orcd_snapshot.py` prints it); `%K` throttles concurrency
  and does not raise it; the association `MaxSubmit` caps across all
  partitions.
- **Multi-GPU shape**: `-N 1 --gres=gpu:h100:4` = 4 on one node (NVLink);
  `-N 2 --gres=gpu:h100:4` = 8 across nodes (needs a distributed launcher).
  Packed is scarcer -- `--plan` both.
- **Preemptable** (`mit_preemptable`, `ou_*_low`): far more capacity,
  `PreemptMode=REQUEUE`. For checkpointed or idempotent work only: trap
  `--signal=B:USR1@120`, checkpoint, **exit non-zero**.

## Partitions and worker pools

- **Multi-partition submit** `sbatch -p a,b,c` takes ONE `--time/--mem/-c/--gres`.
  With `EnforcePartLimits=ANY` (`scontrol show config | grep -i EnforcePartLimits`)
  the job is accepted if valid on at least one listed partition, so a bad fit
  shows up later as a job that never starts there, not as an error. Size the
  request to be valid on every listed partition (smallest MaxTime/MaxMem, a GPU
  type all have). Each partition applies its own QOS; pending reasons such as
  `QOSGrpCpuLimit` or `QOSMaxGRESPerUser` come from that QOS.
- **Different partitions are different hardware.** Pin `--gres=gpu:h100:1` when
  timing or provenance matters, and record what ran:
  `sacct -j <id> -o Partition,NodeList,AllocTRES`.
- **Prefer a worker pool to one big multi-partition job** for large fan-out: a
  small controller plus per-partition worker entries, each sized to that
  partition's QOS, leasing items from a shared queue, with a host check before
  claiming so bad nodes take nothing. Pattern and mechanics:
  [references/pools.md](references/pools.md).
- **Throttle by counting live jobs**, not by flooding the queue:
  `squeue -h -u $USER -p <p> -t R,PD -o %P | wc -l` against that class's cap.
  Group/QOS caps (e.g. a lab partition's `GrpTRES`) are shared across the lab.

## When something goes wrong

| Symptom | Cause | Fix |
| --- | --- | --- |
| `Permission denied (keyboard-interactive)` | `BatchMode=yes`, or Duo trust lapsed | Remove BatchMode; sign in at the portal |
| Duo prompts on every ssh | web authorization expired | Sign in at the portal once |
| Connection times out; doctor FAILs `tcp port 22` | network policy blocks ssh egress (cloud sandboxes) | Not a key problem; change the policy or run elsewhere |
| Locked out | 10 failed Duo attempts, 90 min | Stop retrying; close auto-reconnecting clients |
| `Invalid qos specification` | passed `--qos` | Drop it; pick the partition |
| `Requested node configuration is not available` | GPU model absent from partition | `orcd_resources.py --gpus` |
| Job dies mid-run, no clear error | 1 GB/CPU default memory | Set `--mem` |
| `Could not open stdout file` at job start | relative `-o` resolved against `$HOME` | Absolute `-o`, or `--chdir`; dir must exist |
| Job waits for days | congested shared partition | `--plan`; private or preemptable partition |
| `PENDING` forever; reason `ReqNodeNotAvail, Reserved for maintenance` | the `-t` crosses a reservation start, so the job is held until the window *ends* (looks like normal queueing) | `scontrol show reservation`; shorten `-t` to fit before it starts, or submit after `EndTime` |
| Job vanished and requeued | `PreemptMode=REQUEUE` | Expected; checkpoint, or non-preemptable partition |
| `QOSMaxSubmitJobPerUserLimit` | array > `MaxSubmitPU`; `%K` does not help | Arrays of `MaxSubmitPU + 1` or fewer |
| Process killed on the login node / everything slow for everyone | computing on a login node | `srun -p mit_quicktest ...` |
| A command hangs forever | bare `df -h`, stale mount | `/proc/mounts`; `timeout` |
| Everything mysteriously slow | job IO in `$HOME` | Move it to flash scratch |
| Disk full but quota looks fine | 1 M inode limit | File columns in `orcd_storage.py` |
| `uv: command not found` on the cluster | not installed / not on PATH | `orcd_uv.py --install`; absolute path, or approved profile edit |
| Worked last month, fails now | cluster config changed | `orcd_snapshot.py --diff` |
| `git` under BatchMode fails on a login node, works by hand | stale IP-keyed GitHub host key in `known_hosts` (intermittent: DNS) | `ssh-keygen -R <ip>` the doctor names; `CheckHostIP no` -- [code.md](references/code.md) |
| `git` on a login node: `Permission denied (publickey)` | no cluster-side key; local keys do not forward | Deploy key on the cluster, or `git bundle` |
| Array runs N at a time though `%K` allows more | `QOSGrpGRES`: the group's concurrent-GPU pool (`LIMIT: GROUP` in `orcd_resources.py`) | Expected; budget wall clock for the waves |
| `sacct` says `COMPLETED`, nothing produced | a step failed; the wrapper exited 0 | `set -eo pipefail` in job scripts; check elapsed vs expected; grep the log |
| Model load fails on a missing weight file | incomplete snapshot in a shared HF cache | Load one model from that cache in `mit_quicktest` before a long array |
| Your agent is killed; the job runs on | a long foreground wait tripped a stall watchdog | Poll with short separate `squeue`/`sacct` calls or the harness's background facility; reattach by job id |
| Task finishes, then idles ~18 min before exiting | Python 3.12.0 only: `multiprocess` `ResourceTracker.__del__` raises (`RLock._recursion_count` missing) | Pin >= 3.12.1; `os._exit` only masks it |
| `rsync` fails on a remote path with `(` or `)` | remote shell expands it | Quote for the remote shell: `orcd:"'/p/with (x)/'"`, or tar over ssh |
| Remote-control job exits: "Remote Control was turned off by your organization's policy" | the signed-in account's org disables it | `claude auth login` with an account whose org allows it |
| Remote-control job exits: "This folder is already served" | another server serves that folder | One server per folder; `claude-rc-submit.sh stop`, end the other, `start` |
| Remote-control chain pends on a group partition, `QOSGrpMemLimit` | group QOS memory cap; `--plan` does not check it | `stop`, `start -p` another partition |
| Every job fails at launch on any partition, `ExitCode 0:53`, no log | personal scratch 1 M inode cap | Clean up from a job with `-o $HOME/... --chdir=$HOME`; `orcd_storage.py` |
| `JOB NOT ENDING WITH SIGNALS`, node drained | leftover processes outlived the job | Reap the job's own PIDs from `scontrol listpids` (numeric, > 1) before exit; never `kill -1` |
| "Environment missing" in Claude Desktop | stale list, or wrong account/org selected | Refresh; check account and org; `claude-rc-submit.sh status` |

## Scripts

| Script | Purpose |
| --- | --- |
| [`orcd_doctor.py`](scripts/orcd_doctor.py) | Verify access with exact remedies. `--fix` writes ssh config; `--sandbox-setup` for cloud sandboxes |
| [`orcd_resources.py`](scripts/orcd_resources.py) | Usable partitions, GPU models, QOS ceilings, live free GPUs |
| [`orcd_storage.py`](scripts/orcd_storage.py) | Writable storage by tier, quotas, group conventions. `--setup` creates locked-down per-user dirs |
| [`orcd_uv.py`](scripts/orcd_uv.py) | Check/install/upgrade uv in the cluster `$HOME`; profile edits only with approval (`--profile` picks the file) |
| [`orcd_submit.py`](scripts/orcd_submit.py) | Plan, submit, track; auto-select partition by start time; `--chdir` |
| [`orcd_snapshot.py`](scripts/orcd_snapshot.py) | Config snapshot; `--save` baseline, `--diff` drift (exit 2), `--baseline <file>` |
| [`orcd_alloc_guard.py`](scripts/orcd_alloc_guard.py) | Start of every GPU job script: verifies the job sees only its allocation |
| [`orcd_common.py`](scripts/orcd_common.py) | Shared ssh plumbing; local execution when on the cluster |

Stdlib-only, run with `uv run` (locally on the cluster, or over ssh from a laptop). All accept `--host`; discovery scripts
accept `--json`.
