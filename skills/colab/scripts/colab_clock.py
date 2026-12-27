"""The clock that says how long someone gave no sign, and so when their work is free to take (sensein/lab-colab#103).

A sign is a heartbeat, a push or a comment; the newest counts. Up to `urgent_free_minutes` without one: active. Then
urgent items are free to take, and after `free_minutes` everything is. The clock does not run while
- the person said "away until ..." (`beat --away`),
- the cluster is down for maintenance (posted by the sessions that run there),
- the remote-control job is between two runs: no job of its chain runs and one is pending. A pending job alone means
  nothing, since a successor always waits while the present one runs. If a job runs and there is no sign, the agent has
  stopped, and the clock runs.
A reader who cannot look the jobs up uses the plain times and says so. Any session of a person counts for all they hold.
What cannot be read is unknown, never silence, and unknown work is not free to take. "Now" is GitHub's clock, and so are
the times of the signs: a computer's own clock can be wrong. Everything read back from a comment is
allow-listed: times, job ids and a fixed set of reasons.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

import colab_claims as cc

DEFAULTS = {"urgent_free_minutes": 60, "free_minutes": 120, "restart_wait_minutes": 120, "away_max_days": 14,
            "maintenance_notice_days": 3}
RESTART_MAX_HOURS = 24  # a chain whose next run is days away is no restart: others wait no longer than this
REASONS = {"limit": "usage limit reached", "other-work": "more urgent work", "offline": "offline", "break": "a break",
           "maintenance": "cluster maintenance"}
LABELS = {"offline_label": "works-without-orcd", "cluster_label": "needs-orcd", "break_label": "free-for-break"}
URGENT_LABELS = ("p0", "priority:now")
RUNNING = {"RUNNING", "SUSPENDED"}
PENDING = {"PENDING", "CONFIGURING", "REQUEUED", "REQUEUE_HOLD"}
JOB_ID = re.compile(r"^\d{1,12}\Z")


def times(config: dict) -> dict:
    """The times from [sessions], in minutes. A hold never lapses before the item is free to take."""
    sess = config.get("sessions") or {}
    t = {k: float(sess.get(k, v)) for k, v in DEFAULTS.items()}
    t["free_minutes"] = max(t["free_minutes"], t["urgent_free_minutes"])
    t["lease_minutes"] = max(float(sess.get("lease_minutes", 0)), t["free_minutes"])
    t["stale_minutes"] = max(float(sess.get("stale_minutes", 0)), t["free_minutes"])
    return t


def lease_hours(config: dict) -> float:
    return times(config)["lease_minutes"] / 60


def labels(config: dict) -> dict:
    sess = config.get("sessions") or {}
    return {k: str(sess.get(k) or v) for k, v in LABELS.items()}


# --------------------------------------------------------------------------- what a beat records

def _run(args: list[str], run=None) -> str | None:
    """The command's output, or None when it is not there or fails."""
    if run is None and not shutil.which(args[0]):
        return None
    try:
        p = (run or subprocess.run)(args, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    if p.returncode != 0:  # squeue answers so for a single id that is gone
        return "" if "Invalid job id" in (p.stderr or "") else None
    return p.stdout


def github_now(run=None) -> datetime | None:
    """The time by GitHub's clock (the Date of a reply that costs no quota); None when GitHub did not answer."""
    m = re.search(r"(?im)^date:[ \t]*(.+?)[ \t\r]*$", _run(["gh", "api", "-i", "rate_limit"], run) or "")
    try:
        return parsedate_to_datetime(m[1]).astimezone(timezone.utc) if m else None
    except (TypeError, ValueError):
        return None


def _local(text: str) -> datetime | None:
    """A time as Slurm prints it (the cluster's local time, no zone)."""
    try:
        return datetime.fromisoformat(text).astimezone(timezone.utc)
    except (TypeError, ValueError):
        return None


def chain(config: dict, env=None, run=None) -> dict | None:
    """The remote-control job this session runs in and its successor: what a reader on the cluster needs to look them
    up. Job ids and times only; None for a session that does not run in one."""
    env = os.environ if env is None else env
    name = str((config.get("sessions") or {}).get("remote_job") or "claude-rc")
    job = str(env.get("SLURM_JOB_ID") or "")
    if env.get("SLURM_JOB_NAME") != name or not JOB_ID.match(job):
        return None
    out = {"job": job}
    rows = [r.split("|") for r in (_run(["squeue", "-h", "--me", "-n", name, "-o", "%i|%T|%S|%e"], run) or "").splitlines()]
    rows = [r for r in rows if len(r) == 4]
    out.update({"end": cc._iso(t) for r in rows if r[0] == job and (t := _local(r[3]))})
    later = sorted((_local(r[2]) or datetime.max.replace(tzinfo=timezone.utc), r[0]) for r in rows if r[0] != job and r[1] in PENDING)
    if later:
        out["next"] = later[0][1]
        if later[0][0].year < 9999:
            out["next_start"] = cc._iso(later[0][0])
    return clean_chain(out)


def maintenance(config: dict, now: datetime, run=None) -> dict | None:
    """The next (or running) whole-cluster maintenance, from `scontrol show reservation`, once it is
    `maintenance_notice_days` away: {"from", "until"}. None where there is none, or no Slurm."""
    text = _run(["scontrol", "show", "reservation"], run)
    found = []
    for block in re.split(r"\n\s*\n", text or ""):
        f = dict(re.findall(r"(\w+)=(\S+)", block))
        flags = set(f.get("Flags", "").split(","))
        start, end = _local(f.get("StartTime", "")), _local(f.get("EndTime", ""))
        if {"MAINT", "ALL_NODES"} <= flags and start and end and end > now:
            found.append((start, end))
    if not found:
        return None
    start, end = min(found)
    if start - now > timedelta(days=times(config)["maintenance_notice_days"]):
        return None
    return {"from": cc._iso(start), "until": cc._iso(end)}


def parse_away(config: dict, until: str, why: str, now: datetime) -> dict:
    """`beat --away <time or +3h/+2d> --because <reason>` as {"from", "until", "why"}. A time without a zone is local."""
    m = re.match(r"^\+(\d{1,3})([hd])\Z", until.strip())
    try:
        end = now + timedelta(hours=int(m[1]) * (24 if m[2] == "d" else 1)) if m else datetime.fromisoformat(until.strip()).astimezone(timezone.utc)
    except ValueError:
        raise ValueError("--away takes a time (2027-01-05T09:00) or a span (+3h, +2d)") from None
    if why not in REASONS:
        raise ValueError(f"--because takes one of: {', '.join(REASONS)}")
    most = times(config)["away_max_days"]
    if end <= now:
        raise ValueError("--away takes a time in the future")
    if end - now > timedelta(days=most):
        raise ValueError(f"--away reaches at most {most:g} days ahead; for longer, hand the work off (report --handoff)")
    return {"from": cc._iso(now), "until": cc._iso(end), "why": why}


# --------------------------------------------------------------------------- reading it back

def _iso_ok(v) -> bool:
    return isinstance(v, str) and bool(cc.ISO_RX.match(v))


def clean_chain(d) -> dict | None:
    if not isinstance(d, dict) or not JOB_ID.match(str(d.get("job") or "")):
        return None
    out = {"job": str(d["job"])}
    if JOB_ID.match(str(d.get("next") or "")):
        out["next"] = str(d["next"])
    return {**out, **{k: d[k] for k in ("end", "next_start") if _iso_ok(d.get(k))}}


def clean_span(d, max_days: float = DEFAULTS["away_max_days"]) -> dict | None:
    """An away or maintenance span, never longer than `max_days` whatever the comment says."""
    if not isinstance(d, dict) or not _iso_ok(d.get("from")) or not _iso_ok(d.get("until")):
        return None
    start, end = cc._parse(d["from"]), min(cc._parse(d["until"]), cc._parse(d["from"]) + timedelta(days=max_days))
    if end <= start:
        return None
    return {"from": d["from"], "until": cc._iso(end), **({"why": d["why"]} if d.get("why") in REASONS else {})}


def away_words(d: dict) -> str:
    return f"away until {d['until']}" + (f" because of: {REASONS[d['why']]}" if d.get("why") else "")


def look_up(sessions: list[dict], config: dict, run=None) -> dict | None:
    """{job id: {state, start}} for every chain the sessions name, in one squeue call; None when this computer cannot
    check. A job of another name never counts."""
    ids = sorted({c[k] for s in sessions if (c := s.get("chain")) for k in ("job", "next") if c.get(k)})
    if not ids:
        return {}
    text = _run(["squeue", "-h", "-j", ",".join(ids), "-o", "%i|%j|%T|%S"], run)
    if text is None:
        return None
    name = str((config.get("sessions") or {}).get("remote_job") or "claude-rc")
    rows = [r.split("|") for r in text.splitlines()]
    return {r[0]: {"state": r[2], "start": _local(r[3])} for r in rows if len(r) == 4 and r[1] == name}


# --------------------------------------------------------------------------- the clock

def _restart(c: dict, sign: datetime, now: datetime, jobs: dict | None, t: dict) -> tuple[tuple | None, str]:
    """The time the chain spent between two runs since `sign`, as (from, until), and what to say about it."""
    if jobs is None:
        return None, "could not check its cluster job from here, so the plain times count"
    seen = {k: jobs[c[k]] for k in ("job", "next") if c.get(k) in jobs}
    if not seen:
        return None, "its cluster jobs are not listed any more, so the plain times count"
    if (seen.get("job") or {}).get("state") in RUNNING:
        return None, ""
    end = cc._parse(c.get("end"))
    gone = max(sign, end) if end and end <= now else sign
    if (seen.get("next") or {}).get("state") in RUNNING:
        began = seen["next"]["start"]
        return ((gone, began), "") if began and began > gone else (None, "")
    if not any(x["state"] in PENDING for x in seen.values()):
        return None, ""
    due = max(filter(None, (cc._parse(c.get("next_start")) or (seen.get("next") or {}).get("start"), gone)))
    limit = min(due + timedelta(minutes=t["restart_wait_minutes"]), gone + timedelta(hours=RESTART_MAX_HOURS))
    if now < limit:
        return (gone, limit), f"its cluster job is between two runs; counted again from {cc._iso(limit)} at the latest"
    return (gone, limit), "its next cluster job has not started in time, so the clock runs again"


def read(s: dict, sign: datetime, now: datetime, jobs: dict | None, t: dict) -> dict:
    """How long `s` (a parsed session) gave no sign: {"idle": minutes, "state", "note", "until"}. State: active; quiet
    (urgent items are free); stopped (everything is); or, while the clock stands still: away, maintenance, restarting."""
    spans, state, note, until = [], "", "", None
    for key in ("away", "maint"):
        d = clean_span(s.get(key), t["away_max_days"])
        if not d:
            continue
        a, b = cc._parse(d["from"]), cc._parse(d["until"])
        if key == "away":
            a = min(a, sign)  # it was said with a sign, so it cannot begin later (a clock that runs ahead)
        if key == "maint" and sign > a:
            continue  # it gave a sign after the shutdown began, so it was not away
        spans.append((a, b))
        if a <= now < b:
            kind = "maintenance" if key == "maint" or d.get("why") == "maintenance" else "away"
            state, note, until = kind, away_words({**d, "why": d.get("why") or ("maintenance" if key == "maint" else None)}), b
    if s.get("chain") and (now - sign).total_seconds() >= t["urgent_free_minutes"] * 60:
        span, words = _restart(s["chain"], sign, now, jobs, t)
        if span:
            spans.append(span)
            if not state and now < span[1] and span[0] <= now:
                state, until = "restarting", span[1]
        note = note or words
    idle = (now - sign).total_seconds()
    at = sign
    for a, b in sorted(spans):  # take the pauses out, counting an overlap once
        a, b = max(a, at), min(b, now)
        if b > a:
            idle -= (b - a).total_seconds()
            at = b
    idle = max(0.0, idle / 60)
    if not state:
        state = "active" if idle < t["urgent_free_minutes"] else "quiet" if idle < t["free_minutes"] else "stopped"
    return {"idle": idle, "state": state, "note": note, "until": until}


def hold_until(s: dict, now: datetime, t: dict) -> datetime:
    """When a hold renewed now lapses: `lease_minutes` from now, plus the pause that begins before then."""
    until = now + timedelta(minutes=t["lease_minutes"])
    for d in filter(None, (clean_span(s.get(k), t["away_max_days"]) for k in ("away", "maint"))):
        if cc._parse(d["from"]) <= until and cc._parse(d["until"]) > now:
            until = max(until, cc._parse(d["until"]) + timedelta(minutes=t["free_minutes"]))
    return until


# --------------------------------------------------------------------------- pushes and comments as signs

PUSHES = {"push", "force_push", "branch_creation", "pr_merge", "merge_queue_merge"}


def signs(gh_json, repo: str, now: datetime, who: str | None = None, since: datetime | None = None,
          missed: list[str] | None = None) -> dict[str, tuple[datetime, str]]:
    """The newest push or comment of each person in `repo` (or only of `who`) in the last week, or after `since`,
    {login: (when, "push"|"comment")}: three reads, straight from GitHub. What could not be read, or not to the end, is
    named in `missed`."""
    since = since or now - timedelta(days=7)
    missed = [] if missed is None else missed
    out: dict[str, tuple[datetime, str]] = {}

    def add(who, at, kind: str) -> None:
        when, who = cc._parse(at), str(who or "").lower()
        if who and when and (who not in out or out[who][0] < when):
            out[who] = (when, kind)
    got = gh_json(["api", f"repos/{repo}/activity?per_page=100&time_period={'day' if now - since < timedelta(hours=23) else 'week'}"
                          + (f"&actor={who}" if who else "")])
    if not isinstance(got, list):
        missed.append(f"the pushes to {repo}")
    for a in got if isinstance(got, list) else []:
        if isinstance(a, dict) and a.get("activity_type") in PUSHES:
            add((a.get("actor") or {}).get("login"), a.get("timestamp"), "push")
    for kind in ("issues", "pulls"):
        got = gh_json(["api", f"repos/{repo}/{kind}/comments?per_page=100&sort=created&direction=desc&since={cc._iso(since)}"])
        if not isinstance(got, list) or (who and len(got) >= 100 and not any(
                isinstance(c, dict) and str((c.get("user") or {}).get("login") or "").lower() == who for c in got)):
            missed.append(f"the comments in {repo}")
        for c in got if isinstance(got, list) else []:
            if isinstance(c, dict):
                add((c.get("user") or {}).get("login"), c.get("created_at"), "comment")
    return out


# --------------------------------------------------------------------------- may this item be taken?

TRUSTED = {"OWNER", "MEMBER", "COLLABORATOR"}


def trusted(comment: dict) -> bool:
    """Whether GitHub says the comment's author belongs to the repo's group. Anyone can comment on a public repo."""
    return str(comment.get("author_association") or "MEMBER").upper() in TRUSTED


def newest_holds(comments: list[dict]) -> list[dict]:
    """Each person's latest hold on an item that was not released, live or lapsed: [{"user", "until", "seen", "id"}],
    where `seen` is when its comment was last written, so its last heartbeat. Markers count only in a comment by their
    own user. A hold ends when a member placed another after its last heartbeat, unless that one was released: a hold
    that was given back (a lost race, a takeover that failed) takes nothing from the first holder."""
    from colab import own_lease_markers  # noqa: PLC0415
    best: dict[str, dict] = {}
    placed = []
    for c in comments or []:
        if cc.is_released(c.get("body") if isinstance(c, dict) else ""):
            continue
        marks = own_lease_markers(c)
        if marks and trusted(c) and (at := cc._parse(c.get("created_at"))):
            placed.append((at, marks[0]["user"].lower()))
        for m in marks:
            until, who = cc._parse(m["until"]), m["user"].lower()
            if until and (who not in best or until > best[who]["until"]):
                best[who] = {"user": who, "until": until, "id": c.get("id"), "trusted": trusted(c),
                             "seen": cc._parse(c.get("updated_at") or c.get("created_at"))}
    return [h for h in best.values() if not (h["seen"] and any(w != h["user"] and at > h["seen"] for at, w in placed))]


RACE = timedelta(minutes=2)  # two holds placed this close together were taken at the same time: the earlier one stands


def first_taker(before: list[dict], after: list[dict], url: str, body: str) -> str | None:
    """After placing a hold: who placed one on the same item a moment earlier, or None when ours came first. `before`:
    the comments the check was made on; `after`: read again since; `url` and `body`: our hold's comment."""
    from colab import own_lease_markers  # noqa: PLC0415
    seen, ours, others = {c.get("id") for c in before or [] if isinstance(c, dict)}, [], []
    for c in after or []:
        marks = own_lease_markers(c)
        if not marks or c.get("id") in seen or cc.is_released(c.get("body")):
            continue
        key = (str(c.get("created_at") or ""), c.get("id") or 0)
        if url.endswith(f"#issuecomment-{c.get('id')}") or ("#issuecomment-" not in url and c.get("body") == body):
            ours.append(key)
        elif trusted(c):
            others.append((key, marks[0]["user"]))
    first = min(others, default=None)
    return first[1] if first and (not ours or first[0] < min(ours)) else None


STATES = ("active", "away", "restarting", "maintenance", "quiet", "stopped")  # from "at work" to "free to take"


def is_urgent(config: dict, item: dict, blocks_others) -> bool:
    """P0 or priority:now (labels, which only people with triage rights set), or an open item waits on this one."""
    want = {str(x).lower() for x in (config.get("sessions") or {}).get("urgent_labels") or URGENT_LABELS}
    return bool(_labels(item) & want) or bool(blocks_others())


def _labels(item: dict) -> set[str]:
    return {str(x.get("name") if isinstance(x, dict) else x).lower() for x in (item or {}).get("labels") or []}


def busy_holds(config: dict, ref: str, item: dict, comments: list[dict], me: str, now: datetime | None = None,
               gh_json=None, sessions=None, jobs=None, notes: list[str] | None = None) -> list[tuple[str, str]]:
    """[(holder, why `me` may not take `ref` from them)]; empty when nobody holds it or it is free to take. The newest
    sign counts: a heartbeat of any of the holder's sessions, their comment in the item's repo, their push to it.
    `sessions`: the sessions when already read, False when they could not be. `notes` gets what the person should know
    when it is free (say, that a restart could not be checked)."""
    import colab  # noqa: PLC0415
    gh_json, t, out = gh_json or colab._gh_json, times(config), []
    holds = newest_holds(comments)
    now = now or (github_now() if holds else None)
    if holds and now is None:
        return [(h["user"], f"{h['user']}'s agent holds it, and GitHub's time could not be read: try again") for h in holds]
    if holds and sessions is None:
        sessions = colab.read_all_sessions(config, gh_json, now)
    for hold in holds:
        why = _why_held(config, ref, item, comments, me, hold, now, gh_json, sessions, jobs, t, notes)
        if why:
            out.append((hold["user"], why))
    return out


def why_not_free(*args, **kw) -> str | None:
    """The first of `busy_holds`, or None."""
    return next((why for _, why in busy_holds(*args, **kw)), None)


def _why_held(config, ref, item, comments, me, hold, now, gh_json, sessions, jobs, t, notes) -> str | None:
    import colab  # noqa: PLC0415
    who, live = hold["user"], hold["until"] > now
    if not live and now - hold["until"] > timedelta(hours=RESTART_MAX_HOURS):
        return None  # long lapsed: no session renews it, and an announced absence keeps a hold alive
    theirs = [s for s in sessions or [] if s["user"].lower() == who]
    held = [s for s in theirs if ref.lower() in {str(i).lower() for i in s["items"]}]
    until = f"until {hold['until']:%Y-%m-%d %H:%M} UTC"
    if who == me.lower():
        if not live:
            return None
        s = max(held, key=lambda x: x["beat"], default={})
        if s and jobs is None:
            jobs = look_up([s], config)
        if s and s["session"] != cc.sid(cc.session_from_env() or "") and read(s, s["beat"], now, jobs, t)["state"] != "active":
            return None  # your other session is away, stopped or down with the cluster: this one may go on
        return f"you already hold it ({until}); report on it, or keep working"
    waits = {w[4:] for s in held for w in s.get("waiting") or [] if w.startswith("job:")}
    if live and waits:
        listed = _run(["squeue", "-h", "-j", ",".join(sorted(waits)), "-o", "%i"])
        if listed is None:
            return f"{who}'s agent holds it {until}, for a cluster job that cannot be checked from here"
        if listed.strip():
            return f"{who}'s agent holds it {until} and waits on a running cluster job"
    own = [cc._parse(c.get("created_at")) for c in comments if isinstance(c, dict) and colab._author(c) == who]
    sign = max([x for x in own if x] + [s["beat"] for s in theirs] + ([hold["seen"]] if hold["seen"] else []), default=None)
    if not sign:
        return f"{who}'s agent holds it {until}" if live else None
    near = [s for s in theirs if now - s["beat"] < timedelta(hours=2 * RESTART_MAX_HOURS)]
    if jobs is None:
        jobs = look_up(near, config)
    # any session counts: the best of what each one says
    clock = lambda at: min((read(s, at, now, jobs, t) for s in theirs or [{}]), key=lambda g: (STATES.index(g["state"]), g["idle"]))  # noqa: E731
    got, missed = clock(sign), [] if sessions is not False else ["Session activity"]
    if got["state"] in ("quiet", "stopped"):  # only now does the rest of the repo matter
        found = signs(gh_json, ref.partition("#")[0], now, who, sign, missed).get(who)
        if found and found[0] > sign:
            sign = found[0]
            got = clock(sign)
    if got["state"] == "maintenance":
        if labels(config)["break_label"].lower() in _labels(item):
            return None
        return (f"{who}'s agents are {got['note']}. Only their own sessions elsewhere may go on, unless the item has the "
                f"label `{labels(config)['break_label']}`")
    if got["state"] in ("away", "restarting"):
        return f"{who}'s agent holds it: {got['note']}"
    urgent = got["state"] == "quiet" and is_urgent(config, item, lambda: _blocks(gh_json, ref))
    # an outsider chooses the date on their hold, so without a full check it counts for a day after their last sign
    lapsed = not hold["trusted"] and now - sign > timedelta(hours=RESTART_MAX_HOURS)
    if missed and not lapsed and (urgent or got["state"] == "stopped"):
        return (f"{who}'s agent holds it ({until}), and whether they are at work is unknown: {' and '.join(missed)} could not "
                "be read from here; somebody who can read it may pick it")
    if notes is not None:
        notes.append(f"{who}'s last sign was {cc._iso(sign)}" + (f"; {got['note']}" if got["note"] else ""))
    if urgent or got["state"] == "stopped":
        return None
    said = f"{who}'s agent holds it, last sign {cc._iso(sign)}"
    free = cc._iso(now + timedelta(minutes=t["free_minutes"] - got["idle"]))
    return (f"{said}; without a new one it is free to take from {free}"
            + ("" if got["state"] == "quiet" else f" (an urgent item after {t['urgent_free_minutes']:g} minutes)")
            + (f"; {got['note']}" if got["note"] else ""))


def _blocks(gh_json, ref: str) -> bool:
    repo, _, n = ref.partition("#")
    got = gh_json(["api", f"repos/{repo}/issues/{n}/dependencies/blocking"])
    return any(isinstance(b, dict) and b.get("state") == "open" for b in got) if isinstance(got, list) else False


# --------------------------------------------------------------------------- what inbox and brief say

def no_heartbeat(config: dict, sessions: list[dict], members: set[str] | None, gh_json, now: datetime, jobs=None,
                 limit: int = 10) -> list[dict]:
    """Members with an open pull request in a space, moved in the last week, and no sign for `free_minutes`: neither a
    heartbeat nor a push nor a comment. Pauses count here too. [{"user", "prs", "last", "kind"}], longest silent first."""
    from colab import repo_key, repo_spaces  # noqa: PLC0415
    t, org = times(config), config["org"]["name"]
    if not members:
        return []
    week = cc._iso(now - timedelta(days=7))[:10]
    found = gh_json(["api", f"search/issues?q=org:{org}+is:pr+is:open+archived:false+updated:>={week}&per_page=100&sort=updated"])
    spaces, by = repo_spaces(config), {}
    for it in (found or {}).get("items") or [] if isinstance(found, dict) else []:
        repo = "/".join(str(it.get("repository_url") or "").split("/")[-2:])
        who = str((it.get("user") or {}).get("login") or "").lower()
        if who in members and repo_key(repo, org) in spaces:
            by.setdefault(who, []).append(repo)
    last: dict[str, tuple[datetime, str]] = {}
    quiet = {}
    for who, repos in by.items():
        mine = [s for s in sessions if s["user"].lower() == who]
        if any(read(s, s["beat"], now, jobs, t)["state"] not in ("quiet", "stopped") for s in mine):
            continue
        quiet[who] = repos
        if mine:
            last[who] = (max(s["beat"] for s in mine), "heartbeat")
    for repo in sorted({r for rs in quiet.values() for r in rs})[:limit]:
        missed: list[str] = []
        found = signs(gh_json, repo, now, missed=missed)
        if missed:  # unknown, so nobody at work there is called silent
            quiet = {w: rs for w, rs in quiet.items() if repo not in rs}
        for who, (when, kind) in found.items():
            if who in quiet and (who not in last or last[who][0] < when):
                last[who] = (when, kind)
    rows = [{"user": w, "prs": len(rs), "last": cc._iso(last[w][0]) if w in last else "", "kind": last[w][1] if w in last else ""}
            for w, rs in quiet.items() if w not in last or now - last[w][0] >= timedelta(minutes=t["free_minutes"])]
    return sorted(rows, key=lambda r: (r["last"], r["user"]))


def no_heartbeat_line(rows: list[dict], now: datetime, limit: int = 8) -> str:
    def one(r: dict) -> str:
        when = f"last sign: a {r['kind']} {_ago(now - cc._parse(r['last']))} ago" if r["last"] else "no sign in the last week"
        return f"{r['user']} ({r['prs']} open pull request{'s' if r['prs'] != 1 else ''}, {when})"
    return "No heartbeat: " + "; ".join(map(one, rows[:limit])) + (f"; and {len(rows) - limit} more" if len(rows) > limit else "")


def _ago(d: timedelta) -> str:
    hours = d.total_seconds() / 3600
    return f"{hours * 60:.0f} min" if hours < 1 else f"{hours:.0f} h" if hours < 48 else f"{hours / 24:.0f} days"


def next_maintenance(config: dict, sessions: list[dict], now: datetime, run=None) -> dict | None:
    """The shutdown that is near: from this computer when it is on the cluster, else from what sessions there posted."""
    own = maintenance(config, now, run)
    if own:
        return own
    told = [d for s in sessions if (d := clean_span(s.get("maint"))) and cc._parse(d["until"]) > now]
    return min(told, key=lambda d: d["from"]) if told else None


def maintenance_lines(config: dict, span: dict, gh_json, limit: int = 5) -> list[str]:
    """When the cluster is down, and the open issues in the spaces that can be done without it."""
    from colab import BOOKKEEPING_ISSUES, repo_key, repo_spaces  # noqa: PLC0415
    org, spaces, lab = config["org"]["name"], repo_spaces(config), labels(config)
    here = lambda text: cc._parse(text).astimezone().strftime("%a %b %-d, %H:%M %Z")  # noqa: E731

    def find(q: str) -> list[dict]:
        got = gh_json(["api", f"search/issues?q=org:{org}+is:issue+is:open+archived:false+{q}&per_page=100&sort=updated"])
        out = []
        for it in (got or {}).get("items") or [] if isinstance(got, dict) else []:
            repo = "/".join(str(it.get("repository_url") or "").split("/")[-2:])
            if repo_key(repo, org) in spaces and it.get("title") not in BOOKKEEPING_ISSUES:
                out.append({"ref": f"{repo}#{it.get('number')}", "title": str(it.get("title") or "")})
        return out
    lines = [f"The cluster is down for maintenance from {here(span['from'])} to {here(span['until'])}. Sessions there are "
             "away for that time; a session on a laptop or in the cloud can go on."]
    can = find(f'label:"{lab["offline_label"]}"')
    unsorted = find(f'-label:"{lab["offline_label"]}"+-label:"{lab["cluster_label"]}"')
    lines += [f"Works without the cluster: {i['ref']}: {i['title']}" for i in can[:limit]]
    if len(can) > limit:
        lines.append(f"... and {len(can) - limit} more with the label `{lab['offline_label']}`")
    if not can:
        lines.append(f"No open issue has the label `{lab['offline_label']}` yet.")
    if unsorted:
        more = "at least " if len(unsorted) >= 100 else ""
        lines.append(f"Not sorted yet ({more}{len(unsorted)}): " + ", ".join(i["ref"] for i in unsorted[:limit])
                     + (", ..." if len(unsorted) > limit else ""))
    return lines
