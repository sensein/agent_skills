"""Per-session claims and progress for session heartbeats.

A hook runs `beat` in the session's working directory, which is often not the worktree where `pick` ran (a session
uses several worktrees, or `cd`s inside commands). So `pick` records each claim in a per-session registry, keyed by
the Claude Code session id and holding the worktree's path, and beats read the claims from there, whatever their cwd.
`<git dir>/colab-claim` is still written and read as a fallback (a beat adopts it into the registry).

Progress comes from git and GitHub metadata only, never file contents: the branch, commits ahead and behind its
upstream, the number of uncommitted files, when the upstream ref last moved, and the branch's open PR with its CI
state and requested reviewers. Worktree paths stay in the local registry and are never posted.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import shutil
import subprocess
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

ITEM_RX = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+#\d+\Z")
WAIT_KINDS = {
    "job": re.compile(r"^\d{1,12}\Z"),                                   # a Slurm job id
    "ci": re.compile(r"^(?:[A-Za-z0-9-]+/[A-Za-z0-9._-]+/)?\d{1,20}\Z"),  # a workflow run id, optionally owner/repo/
    "review": re.compile(r"^@?[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})(?:/[A-Za-z0-9_.-]+)?\Z"),  # a login or org/team
    "pr": re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+#\d+\Z"),
}
WAIT_WORDS = {"job": "Slurm job", "ci": "CI run", "review": "review by", "pr": "PR"}
RELEASED_KEEP_HOURS = 24
# The registry key is the agent runtime's own session id, the same one hooks receive as `session_id`. COLAB_SESSION
# is not read: hooks would not see it, and pick and the hooks must agree. Agents without hooks pass --session to both.
SESSION_ENV = ("CLAUDE_CODE_SESSION_ID", "CLAUDE_SESSION_ID")
PROGRESS = re.compile(r"<!-- colab-progress (?P<json>\{.*?\}) -->", re.S)
STATUS_BLOCK = re.compile(r"\n*<!-- colab-status(?: released)? -->.*?<!-- /colab-status -->\n*", re.S)
RELEASED_MARK = "<!-- colab-status released -->"


def sid(session: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]", "-", session)[:64]


def session_from_env(env=None) -> str | None:
    """The calling session's id, when the agent's runtime exports one (Claude Code does)."""
    env = os.environ if env is None else env
    return next((env[k] for k in SESSION_ENV if env.get(k)), None)


def registry_dir(env=None) -> Path:
    env = os.environ if env is None else env
    if env.get("COLAB_CLAIMS_DIR"):
        return Path(env["COLAB_CLAIMS_DIR"])
    return Path(env.get("XDG_STATE_HOME") or Path(env.get("HOME") or Path.home()) / ".local" / "state") / "colab" / "claims"


def _path(session: str) -> Path:
    return registry_dir() / f"{sid(session)}.json"


LOCK_SECONDS = 5.0  # how long to wait for a session's lock; hooks run in a 30 s budget and must never hang


class LockTimeout(RuntimeError):
    """The session's registry stayed locked past the deadline (another beat, pick or report is writing it)."""


@contextlib.contextmanager
def locked(session: str, timeout: float | None = None):
    """An exclusive lock on one session's file for a read-modify-save (hooks, pick and report can run at once).
    Tried without blocking until `timeout` seconds (LOCK_SECONDS) pass, then LockTimeout: a hook skips that beat."""
    path = _path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + (LOCK_SECONDS if timeout is None else timeout)
    with open(path.with_name(path.stem + ".lock"), "a") as fh:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise LockTimeout(f"the claims registry of session {sid(session)} is busy") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load(session: str) -> dict:
    try:
        data = json.loads(_path(session).read_text())
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict):
        data = {}
    data["claims"] = [c for c in data.get("claims") or [] if isinstance(c, dict) and ITEM_RX.match(str(c.get("item")))]
    data["waiting"] = [w for w in data.get("waiting") or [] if isinstance(w, str) and parse_wait(w)]
    data["released"] = [r for r in data.get("released") or [] if isinstance(r, dict) and ITEM_RX.match(str(r.get("item")))]
    return data


def save(session: str, data: dict) -> None:
    """Write the session's file atomically; call it while holding `locked(session)`."""
    path = _path(session)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}-{threading.get_ident()}")
    tmp.write_text(json.dumps(data, indent=1))
    tmp.replace(path)


def toplevel(here: str | Path | None) -> str | None:
    """The worktree's root directory, or None outside git."""
    out = _git(here, "rev-parse", "--show-toplevel")
    return out or None


def add_claim(session: str, item: str, worktree: str | Path | None, now: datetime | None = None) -> dict:
    """Record `item` as claimed by `session` in `worktree` (one entry per item: a re-pick moves it). Only `pick` calls
    this: a pick ends an earlier release of the same item."""
    now = now or datetime.now(timezone.utc)
    path = (toplevel(worktree) or str(worktree)) if worktree else ""
    with locked(session):
        data = load(session)
        data["claims"] = [c for c in data["claims"] if c["item"] != item]
        data["claims"].append({"item": item, "worktree": path, "at": _iso(now)})
        data["released"] = [r for r in data["released"] if r["item"] != item]
        save(session, data)
    return data


def remove_claim_file(worktree: str | None, item: str) -> None:
    """Delete `<git dir>/colab-claim` in `worktree` when it names `item`, so nothing re-adopts a released claim."""
    if not worktree:
        return
    git_dir = _git(worktree, "rev-parse", "--absolute-git-dir")
    f = Path(git_dir, "colab-claim") if git_dir else None
    try:
        if f and f.read_text().strip() == item:
            f.unlink()
    except OSError:
        pass


def drop_claim(item: str, now: datetime | None = None, session: str | None = None) -> list[str]:
    """Remove `item` from every session's registry (or one session's), recording it as released there, so the next
    beat of that session says so, and delete the claim file in each recorded worktree. Returns the sessions it was in.
    When a session has no claims left, its waits end."""
    now = now or datetime.now(timezone.utc)
    hit = []
    root = registry_dir()
    files = [_path(session)] if session else (sorted(root.glob("*.json")) if root.is_dir() else [])
    for f in files:
        s = f.stem
        with locked(s):
            data = load(s)
            gone = [c for c in data["claims"] if c["item"] == item]
            if not gone:
                continue
            data["claims"] = [c for c in data["claims"] if c["item"] != item]
            data["released"] = [r for r in data["released"] if r["item"] != item] + [{"item": item, "at": _iso(now)}]
            if not data["claims"]:
                data["waiting"] = []
            save(s, data)
        for c in gone:
            remove_claim_file(c.get("worktree"), item)
        hit.append(s)
    return hit


def claims_for(session: str | None, cwd: str | None, fallback_item: str | None = None,
               now: datetime | None = None) -> list[dict]:
    """The session's claims: the registry's, plus a `<git dir>/colab-claim` in the cwd (adopted into the registry
    with that worktree, so later beats from elsewhere still find it). A claim file for an item this session has
    released is never adopted (it is deleted instead): a released hold stays released. An adopted claim is marked
    `adopted` until a beat renews its hold: if that hold had already lapsed when it was adopted, the beat does not
    renew it (the hold may have been released before release markers existed) and forgets the claim instead."""
    data = load(session) if session else {"claims": [], "released": []}
    claims = list(data["claims"])
    if fallback_item and not any(c["item"] == fallback_item for c in claims):
        if any(r["item"] == fallback_item for r in data.get("released") or []):
            remove_claim_file(cwd, fallback_item)
        elif session:
            wt = (toplevel(cwd) or cwd or "") if cwd else ""
            with locked(session):
                data = load(session)
                if not any(c["item"] == fallback_item for c in data["claims"]) and \
                        not any(r["item"] == fallback_item for r in data["released"]):
                    # `adopted`: this session did not pick it, so a hold that already lapsed is not renewed
                    data["claims"].append({"item": fallback_item, "worktree": wt, "adopted": True,
                                           "at": _iso(now or datetime.now(timezone.utc))})
                    save(session, data)
            claims = data["claims"]
        else:
            claims.append({"item": fallback_item, "worktree": str(toplevel(cwd) or cwd or ""), "adopted": True})
    return claims


def confirm_claim(session: str, item: str) -> None:
    """An adopted claim whose hold this session has renewed is the session's own from then on."""
    with locked(session):
        data = load(session)
        hit = [c for c in data["claims"] if c["item"] == item and c.get("adopted")]
        for c in hit:
            c.pop("adopted", None)
        if hit:
            save(session, data)


def forget_claim(session: str, item: str) -> None:
    """Drop an adopted claim whose hold had already lapsed (released before release markers existed, or abandoned),
    and delete its claim file, without recording a release: this session never held it."""
    with locked(session):
        data = load(session)
        gone = [c for c in data["claims"] if c["item"] == item]
        if not gone:
            return
        data["claims"] = [c for c in data["claims"] if c["item"] != item]
        if not data["claims"]:
            data["waiting"] = []
        save(session, data)
    for c in gone:
        remove_claim_file(c.get("worktree"), item)


def recent_released(data: dict, now: datetime) -> list[dict]:
    keep = now - timedelta(hours=RELEASED_KEEP_HOURS)
    out = []
    for r in data.get("released") or []:
        t = _parse(r.get("at"))
        if t and t > keep:
            out.append({"item": r["item"], "at": r["at"]})
    return out


def parse_wait(text: str) -> tuple[str, str] | None:
    """`kind:value` with kind job, ci, review or pr, and a value of ids, logins or refs only (never free text)."""
    kind, _, value = str(text or "").strip().partition(":")
    rx = WAIT_KINDS.get(kind.lower())
    return (kind.lower(), value.lstrip("@") if kind.lower() == "review" else value) if rx and rx.match(value) else None


def wait_repo(wait: str) -> str | None:
    """The repo a wait names (`pr:owner/repo#n`, `ci:owner/repo/<run>`), if any."""
    kind, _, value = wait.partition(":")
    if kind == "pr":
        return value.partition("#")[0]
    return value.rpartition("/")[0] or None if kind == "ci" else None


def update_waiting(session: str, add: list[str], clear: bool, running_jobs=None, replace_jobs: bool = False) -> list[str]:
    """Persist what the session waits on: `add` entries join (validated), `clear` empties it first, `replace_jobs`
    drops earlier Slurm jobs (`beat --job` names the one job now waited on). With `running_jobs`, a Slurm job that
    squeue (when present) no longer lists is dropped; squeue runs outside the lock. Returns the list now."""
    adds = []
    for w in add:
        p = parse_wait(w)
        if not p:
            raise ValueError(f"--wait takes job:<id>, ci:<run id>, review:<login>, or pr:<owner/repo#n>, got {w!r}")
        adds.append(f"{p[0]}:{p[1]}")
    finished: set[str] = set()
    if running_jobs is not None and shutil.which("squeue"):
        jobs = {w[4:] for w in load(session)["waiting"] + adds if w.startswith("job:")}
        if jobs:
            finished = jobs - set(running_jobs(jobs))
    if not (adds or clear or replace_jobs or finished):
        return load(session)["waiting"]  # nothing to change: no lock, no write
    with locked(session):
        data = load(session)
        waits = [] if clear else [w for w in data["waiting"] if not (replace_jobs and w.startswith("job:"))]
        for norm in adds:
            if norm not in waits:
                waits.append(norm)
        waits = [w for w in waits if not (w.startswith("job:") and w[4:] in finished)]
        if waits != data["waiting"]:
            data["waiting"] = waits
            save(session, data)
    return waits


def wait_words(waits: list[str]) -> str:
    out = []
    for w in waits:
        kind, _, value = w.partition(":")
        out.append(f"{WAIT_WORDS.get(kind, kind)} {'@' + value if kind == 'review' and '/' not in value else value}")
    return "; ".join(out)


# --------------------------------------------------------------------------- progress (local git, then one gh read)

def _git(here, *args: str) -> str:
    try:
        p = subprocess.run(["git", "-C", str(here or "."), *args], capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return ""
    return p.stdout.strip() if p.returncode == 0 else ""


GITHUB_URL = re.compile(r"github\.com[:/](?P<repo>[A-Za-z0-9-]+/[A-Za-z0-9._-]+?)(?:\.git)?/?\Z")


def git_progress(worktree: str | None) -> dict:
    """Branch, ahead/behind its upstream, uncommitted file count, and when the upstream ref last moved. Local only."""
    if not worktree or not Path(worktree).is_dir() or not _git(worktree, "rev-parse", "--git-dir"):
        return {"worktree": "missing"}
    out: dict = {"branch": _git(worktree, "rev-parse", "--abbrev-ref", "HEAD") or None}
    status = _git(worktree, "status", "--porcelain=v1", "--untracked-files=normal")
    out["dirty"] = len([line for line in status.splitlines() if line.strip()])
    upstream = _git(worktree, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if upstream:
        counts = _git(worktree, "rev-list", "--left-right", "--count", "@{u}...HEAD").split()
        if len(counts) == 2 and all(c.isdigit() for c in counts):
            out["behind"], out["ahead"] = int(counts[0]), int(counts[1])
        remote, _, rbranch = upstream.partition("/")
        out["upstream_branch"] = rbranch or None
        m = GITHUB_URL.search(_git(worktree, "remote", "get-url", remote))
        out["repo"] = m["repo"] if m else None
        moved = re.search(r"@\{(\d+)", _git(worktree, "log", "-g", "-1", "--format=%gd", "--date=unix",
                                             f"refs/remotes/{upstream}"))
        if moved:
            out["pushed_at"] = _iso(datetime.fromtimestamp(int(moved.group(1)), timezone.utc))
    else:
        n = _git(worktree, "rev-list", "--count", "HEAD", "--not", "--remotes")  # commits on no remote
        out["ahead"] = int(n) if n.isdigit() else 0
        out["upstream_branch"] = None
    return out


FAILED = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}


def ci_state(rollup) -> str | None:
    """passing, failing, running, or None (no checks), from a PR's statusCheckRollup."""
    if not rollup:
        return None
    pending = failing = False
    for c in rollup:
        if not isinstance(c, dict):
            continue
        state = str(c.get("conclusion") or c.get("state") or "").upper()
        if (c.get("status") and str(c["status"]).upper() != "COMPLETED") or state in ("PENDING", "EXPECTED", ""):
            pending = True
        elif state in FAILED:
            failing = True
    return "failing" if failing else "running" if pending else "passing"


def pr_progress(repo: str | None, branch: str | None, gh_json) -> dict:
    """The branch's open PR in `repo`: number, draft, CI state of its head, review decision, requested reviewers."""
    if not (repo and branch) or gh_json is None:
        return {}
    rows = gh_json(["pr", "list", "--repo", repo, "--head", branch, "--state", "open", "--limit", "1", "--json",
                    "number,isDraft,reviewDecision,reviewRequests,statusCheckRollup"])
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        return {}
    pr = rows[0]
    reviewers = []
    for r in pr.get("reviewRequests") or []:
        if isinstance(r, dict):
            name = r.get("login") or (r.get("slug") or r.get("name"))
            if name and re.match(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z", str(name)):
                reviewers.append(str(name))
    return {"pr": f"{repo}#{pr.get('number')}", "draft": bool(pr.get("isDraft")), "ci": ci_state(pr.get("statusCheckRollup")),
            "review": str(pr.get("reviewDecision") or "").lower() or None, "reviewers": reviewers[:5]}


def stage(p: dict) -> str:
    """How far the work has got: local, pushed, PR open (draft), in review, approved; `uncommitted` when only
    uncommitted changes exist."""
    if p.get("worktree") == "missing":
        return "worktree gone"
    if p.get("pr"):
        if p.get("review") == "approved":
            return "approved"
        if p.get("reviewers") or p.get("review") == "review_required":
            return "in review"
        return "draft PR" if p.get("draft") else "PR open"
    if p.get("upstream_branch"):
        return "pushed" if not p.get("ahead") else "partly pushed"
    return "uncommitted" if p.get("dirty") and not p.get("ahead") else "local"


def progress(worktree: str | None, gh_json=None, safe=None) -> dict:
    """Progress of one claim's worktree. `safe(text)` vets a branch name before it may be shown (the config's scan);
    a branch it rejects is dropped."""
    p = git_progress(worktree)
    branch = p.get("upstream_branch") or p.get("branch")
    if branch and (not BRANCH_RX.match(branch) or (safe and not safe(branch))):  # odd characters or a scan hit: hidden
        p["branch"] = p["upstream_branch"] = None
        p["branch_hidden"] = True
    else:
        p.update(pr_progress(p.get("repo"), p.get("upstream_branch"), gh_json))
    p["stage"] = stage(p)
    return p


STAGES = ("worktree gone", "uncommitted", "local", "partly pushed", "pushed", "PR open", "draft PR", "in review",
          "approved")
BRANCH_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/+-]{0,99}\Z")  # refname characters only: no backticks, no @
LOGIN_RX = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,99}\Z")
ISO_RX = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ\Z")
_COUNT = lambda v: isinstance(v, int) and not isinstance(v, bool) and 0 <= v < 10 ** 7  # noqa: E731
FIELDS = {  # every progress field that may be posted or read back, with its check; anything else is dropped
    "stage": lambda v: v in STAGES,
    "branch": lambda v: isinstance(v, str) and bool(BRANCH_RX.match(v)) and ".." not in v,
    "ahead": _COUNT, "behind": _COUNT, "dirty": _COUNT,
    "pushed_at": lambda v: isinstance(v, str) and bool(ISO_RX.match(v)),
    "lease_until": lambda v: isinstance(v, str) and bool(ISO_RX.match(v)),
    "pr": lambda v: isinstance(v, str) and bool(ITEM_RX.match(v)),
    "draft": lambda v: isinstance(v, bool),
    "ci": lambda v: v in ("passing", "failing", "running"),
    "review": lambda v: v in ("approved", "changes_requested", "review_required"),
    "reviewers": lambda v: isinstance(v, list) and len(v) <= 5 and all(isinstance(x, str) and LOGIN_RX.match(x) for x in v),
    "branch_hidden": lambda v: isinstance(v, bool),
}


def clean(entry: dict) -> dict:
    """Only allow-listed, well-formed fields (plus a valid item ref)."""
    out = {k: v for k, v in entry.items() if k in FIELDS and v not in (None, [], "") and FIELDS[k](v)}
    if isinstance(entry.get("item"), str) and ITEM_RX.match(entry["item"]):
        out = {"item": entry["item"], **out}
    return out


def public(p: dict, details: bool = True) -> dict:
    """The fields that may be posted (never the worktree path or the remote's URL). Without `details` (the
    destination is looser than the worktree's repo, or that repo is unknown), the stage only."""
    out = dict(p)
    if p.get("upstream_branch"):
        out["branch"] = p["upstream_branch"]
    out = clean(out)
    if not details:
        out = {k: v for k, v in out.items() if k in ("item", "stage", "lease_until")}
    return out


def describe(p: dict) -> str:
    """One line in plain words, e.g. `in review: branch x, 2 ahead, 3 uncommitted files, PR o/r#5 (CI passing,
    review requested from @a)`."""
    bits = []
    if p.get("branch"):
        bits.append(f"branch `{p['branch']}`")
    if p.get("ahead"):
        bits.append(f"{p['ahead']} unpushed commit(s)")
    if p.get("behind"):
        bits.append(f"{p['behind']} behind")
    if p.get("dirty"):
        bits.append(f"{p['dirty']} uncommitted file(s)")
    if p.get("pr"):
        extra = [f"CI {p['ci']}" if p.get("ci") else "no CI checks"]
        if p.get("reviewers"):
            extra.append("review requested from " + ", ".join("@" + r for r in p["reviewers"]))
        elif p.get("review"):
            extra.append(f"review: {p['review'].replace('_', ' ')}")
        bits.append(f"PR {p['pr']} ({'; '.join(extra)})")
    if p.get("pushed_at"):
        bits.append(f"upstream ref last moved {p['pushed_at']}")
    return f"{p.get('stage') or 'unknown'}" + (f": {', '.join(bits)}" if bits else "")


def compose_progress(items: list[dict], waiting: list[str], released: list[dict], **more) -> str:
    """A second marker after the session marker (older readers ignore it): per-item progress, waits, releases, and
    `more` keys that have a value (an older reader ignores those it does not know)."""
    data = {"v": 1, "items": items, "waiting": waiting, "released": released, **{k: v for k, v in more.items() if v}}
    text = json.dumps(data, separators=(",", ":"), sort_keys=True).replace("--", "-\\u002d").replace(">", "\\u003e")
    return f"<!-- colab-progress {text} -->"


def parse_progress(body: str) -> dict | None:
    m = PROGRESS.search(body or "")
    if not m:
        return None
    try:
        data = json.loads(m["json"])
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    items = [clean(i) for i in data.get("items") or [] if isinstance(i, dict) and ITEM_RX.match(str(i.get("item")))]
    released = [{"item": r["item"], **({"at": r["at"]} if isinstance(r.get("at"), str) and ISO_RX.match(r["at"]) else {})}
                for r in data.get("released") or [] if isinstance(r, dict) and ITEM_RX.match(str(r.get("item")))]
    import colab_clock  # noqa: PLC0415 - both import this module
    import colab_touch  # noqa: PLC0415
    return {"away": colab_clock.clean_span(data.get("away")), "maint": colab_clock.clean_span(data.get("maint")),
            "chain": colab_clock.clean_chain(data.get("chain")), "items": items, "agents": colab_touch.clean_agents(data.get("agents")), "waiting": [w for w in data.get("waiting") or [] if isinstance(w, str) and parse_wait(w)],
            "released": released}


def status_block(p: dict, beat: datetime, waiting: list[str], until: datetime | None, away: str = "") -> str:
    """What the item's own hold comment shows, so anyone reading the item sees progress and whether the session is
    still alive. Edited in place at each renewal."""
    lines = ["<!-- colab-status -->", f"**Status** (updated by the session's heartbeat at {_iso(beat)}): {describe(p)}."]
    if waiting:
        lines.append(f"Waiting on {wait_words(waiting)}.")
    if away:
        lines.append(f"{away[:1].upper()}{away[1:]}.")
    if until:
        lines.append(f"Held until {_iso(until)}; if that passes with no newer update, the session has stopped "
                     "without releasing it.")
    lines.append("<!-- /colab-status -->")
    return "\n".join(lines)


def is_released(body: str | None) -> bool:
    """A hold comment that `report` released: never renewed again."""
    return RELEASED_MARK in (body or "")


def released_block(at: datetime) -> str:
    return f"{RELEASED_MARK}\n**Status**: hold released at {_iso(at)} (reported).\n<!-- /colab-status -->"


def with_status(body: str, block: str, lease_rx: re.Pattern) -> str:
    """`body` with its status block replaced by `block`, placed just before the lease marker."""
    body = STATUS_BLOCK.sub("\n\n", body or "").strip("\n")
    m = lease_rx.search(body)
    if not m:
        return body + "\n\n" + block
    head = body[:m.start()].rstrip("\n")
    return (head + "\n\n" if head else "") + block + "\n\n" + body[m.start():]


# --------------------------------------------------------------------------- hold states at read time

def hold_states(s: dict, now: datetime, t: dict, running: set[str], jobs: dict | None = None) -> list[dict]:
    """One row per hold of a parsed session: active, waiting, quiet (no sign for a while: urgent items are free to take),
    away, restarting (its clock stands still), stale (`stopped`: free to take), or released. `t`: colab_clock.times."""
    import colab_clock  # noqa: PLC0415
    clock = colab_clock.read(s, s["beat"], now, jobs, t)
    fresh = clock["state"] == "active"
    waits = s.get("waiting") or ([f"job:{s['job']}"] if s.get("job") else [])
    job_running = any(w.startswith("job:") and w[4:] in running for w in waits)
    rows = []
    entries = s.get("progress") or [{"item": i} for i in s.get("items") or []]
    for e in entries:
        until = _parse(e.get("lease_until"))
        if fresh and (until is None or until > now):  # no date: an older comment, judged by its beat alone
            state, note = ("waiting" if waits else "active"), None
        elif fresh:
            state, note = "stale", "beats continue but the hold expired (not renewed)"
        elif job_running or (waits and until and until > now):
            state, note = "waiting", None
        elif clock["state"] in ("away", "maintenance", "restarting"):
            state, note = "restarting" if clock["state"] == "restarting" else "away", clock["note"]
        elif clock["state"] == "quiet":
            state = "quiet"
            note = f"no heartbeat for {clock['idle']:.0f} minutes; an urgent item is free to take" + \
                (f"; {clock['note']}" if clock["note"] else "")
        elif until and until > now:
            state, note = "stale", f"stopped; hold lapses at {_iso(until)}"
        else:
            state, note = "stale", "stopped; hold expired without a release" if until else "stopped"
        rows.append({"session": s["session"], "user": s["user"], "item": e["item"], "state": state, "note": note,
                     "beat": _iso(s["beat"]), "waiting": waits, "progress": {k: v for k, v in e.items() if k != "item"}})
    for r in s.get("released") or []:
        rows.append({"session": s["session"], "user": s["user"], "item": r["item"], "state": "released",
                     "note": f"released at {r.get('at')}", "beat": _iso(s["beat"]), "waiting": [], "progress": {}})
    return rows


def agent_states(s: dict, now: datetime, t: dict, jobs: dict | None = None) -> list[dict]:
    """One row per item a session's subagent is on, apart from the coordinator's own holds: `at work`, or `silent`
    once the subagent itself gave no sign for `urgent_free_minutes`, however busy the coordinator is."""
    import colab_clock  # noqa: PLC0415
    rows = []
    for a in s.get("agents") or []:
        at = _parse(a["at"])
        silent = colab_clock.read(s, at, now, jobs, t)["idle"] >= t["urgent_free_minutes"]
        rows.append({"session": s["session"], "user": s["user"], "item": a.get("item"), "at": a["at"],
                     "state": "silent" if silent else "at work"})
    return rows


def agent_line(a: dict) -> str:
    return (f"@{a['user']}'s subagent on {a.get('item') or 'no named item'}: "
            + (f"SILENT since {a['at']}" if a["state"] == "silent" else f"at work, last active {a['at']}"))


def hold_line(h: dict) -> str:
    p = h.get("progress") or {}
    words = {"stale": "STOPPED"}.get(h["state"], h["state"])
    text = f"@{h['user']} {h['item']}: {words}"
    if h.get("note"):
        text += f" ({h['note']})"
    if p and h["state"] != "released":
        text += f"; {describe(p)}"
    if h.get("waiting") and h["state"] != "released":
        text += f"; waiting on {wait_words(h['waiting'])}"
    return text + f"; last beat {h['beat']}"


# --------------------------------------------------------------------------- time

def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def _parse(text) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")) if text else None
    except ValueError:
        return None
