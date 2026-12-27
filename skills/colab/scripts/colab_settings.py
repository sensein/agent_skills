"""Keep the member's clone of the meta repo (the one COLAB_CONFIG points into) up to date.

Run at the start of a verb, next to the version check, at most every CHECK_MINUTES for one clone. It fetches the default
branch and fast-forwards to it. It never makes a merge commit, never stashes, resets or checks out, and leaves the clone
alone when it is on another branch, has uncommitted changes or commits of its own, comes from another repo, or is pinned
(PIN). Then one plain line says what the clone lacks and what to do, or, after an update, which changes in it are not
known to be harmless, those that may matter for security first and in full. Nothing here can stop a verb.

`beat` never calls this: see design.md, "Local copies stay up to date".
"""
from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shlex
import signal
import subprocess
import time
import tomllib
from pathlib import Path

CHECK_MINUTES = 30
FETCH_SECONDS = 8  # GitHub gets this long
LOCAL_SECONDS = 10  # each local git call
GITHUB = re.compile(r"(?i)^(?:https://(?:[^@/]+@)?github\.com/|ssh://git@github\.com(?::22)?/|git@github\.com:)(?P<repo>[\w.-]+/[\w.-]+?)(?:\.git)?/?\Z")
NOT_INHERITED = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_COMMON_DIR", "GIT_OBJECT_DIRECTORY", "GIT_NAMESPACE",
                 "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_PREFIX")  # set when a verb runs inside someone's git hook
# no hooks, no clean-up in the background, nothing that asks a question
QUIET = ["-c", "core.hooksPath=/dev/null", "-c", "gc.auto=0", "-c", "maintenance.auto=false", "-c", "core.fsmonitor=false"]
# What changes without a word: how things look and are sorted, and texts that nothing here runs or obeys. Any other
# change goes in too, and one line names it. Add only what can change neither what runs, who decides, nor what is protected.
HARMLESS = (("labels",), ("labels_space",), ("fields",), ("order",), ("sync", "board_days"), ("sync", "recent_days"))
HARMLESS_FILE = re.compile(r"(?i)(?:README\.md|\.colab/roadmaps/(?!claude|agents|gemini)[\w-]+\.md|\.colab/staging/knowledge/[\w.-]+\.jsonld)\Z")
# What the line only sums up, by table or folder, after the rest. All that is in neither pair of lists is named in full.
MINOR = (("types",), ("edges",), ("org", "project_title"), ("run", "comment_every"), ("run", "comment_every_seconds"),
         *(("sessions", x) for x in ("urgent_free_minutes", "free_minutes", "lease_minutes", "stale_minutes", "restart_wait_minutes",
                                     "away_max_days", "maintenance_notice_days", "beat_min_seconds")))
MINOR_FILE = re.compile(r"(?i)docs/(?:\w[\w.-]*/)*(?!claude|agents|gemini)[\w-]+\.md\Z")
FIRST = ("run", "scan", "merge", "security", "tiers", "org")  # of the settings named in full; [spaces] is last, it is the longest
NAME = re.compile(r"[\w ./-]{1,120}\Z", re.ASCII)
MANY = 10  # with more changed files than this in one folder, the line names the folder and how many
PIN = "colab.pinned"  # git's own setting in the clone: true stops the update on this computer


def _git(top: Path, *args: str, seconds: float = LOCAL_SECONDS) -> tuple[int, str]:
    """(exit code, stdout). -1 when it did not end in time or could not run. Its errors are not kept: they can hold
    an address with a token, or text from the other side."""
    env = {k: v for k, v in os.environ.items() if k not in NOT_INHERITED}
    env |= {"GIT_TERMINAL_PROMPT": "0", "SSH_ASKPASS_REQUIRE": "never", "GIT_ASKPASS": "true", "LC_ALL": "C"}
    try:
        p = subprocess.Popen(["git", "-C", str(top), *QUIET, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.DEVNULL, text=True, env=env, start_new_session=True)
    except OSError:
        return -1, ""
    try:
        out, _ = p.communicate(timeout=seconds)
        return p.returncode, out.strip()
    except subprocess.TimeoutExpired:
        for sig in (signal.SIGTERM, signal.SIGKILL):  # first a signal that lets git remove its lock files
            try:
                os.killpg(p.pid, sig)
                p.communicate(timeout=2)
                break
            except subprocess.TimeoutExpired:
                continue
            except OSError:
                break
        return -1, ""


def clone_of(config_path: str | Path | None) -> Path | None:
    """The top folder of the clone that holds the settings file, or None when the file is in no clone."""
    if not config_path:
        return None
    path = Path(config_path).expanduser().resolve()
    return next((p for p in path.parents if (p / ".git").exists()), None) if path.is_file() else None


def _programs(settings: dict) -> dict:
    """The settings that name a program for this computer to run."""
    scan = settings.get("scan")
    return {k: str(scan.get(k) or "") for k in ("command", "injection_command")} if isinstance(scan, dict) else {}


def _flat(value, path: tuple = ()) -> dict:
    """{path: value as text} for each single setting. As text, so that `true` and `1` are two different values."""
    if isinstance(value, dict) and value:
        return {k: v for key, below in value.items() for k, v in _flat(below, (*path, str(key))).items()}
    return {path: json.dumps(value, sort_keys=True, default=repr)}


def _to_name(top: Path, head: str, new: str, file: str, old: dict, now: dict) -> str:
    """What changes between two commits and a person should hear of, for the line; "" for nothing. First, in full, what
    may matter for security: every setting and file that is in no list above, so also what nobody thought of. Then the
    names of the tables and folders with minor changes. HARMLESS and HARMLESS_FILE are left out."""
    a, b = _flat(old), _flat(now)
    within = lambda k, those: any(k[:len(h)] == h for h in those)  # noqa: E731
    keys = [k for k in [*b, *(k for k in a if k not in b)] if a.get(k) != b.get(k) and not within(k, HARMLESS)]
    minor, tables, folders, odd = dict.fromkeys(k[0] for k in keys if within(k, MINOR)), {}, {}, False
    for k in keys:
        if not NAME.match(".".join(k)):
            odd = True
        elif not within(k, MINOR):
            tables.setdefault(k[:-1], []).append(k[-1])
    rc, raw = _git(top, "diff-tree", "-r", "-z", "--raw", "--no-renames", "--no-ext-diff", head, new)
    parts = raw.rstrip("\0").split("\0") if raw else []
    unread = bool(rc or len(parts) % 2)
    for info, path in zip(parts[::2], parts[1::2]) if not unread else ():
        plain = set(info.lstrip(":").split()[:2]) <= ({"100644"} if path == file else {"100644", "000000"})
        if plain and (path == file or HARMLESS_FILE.match(path)):
            continue
        if plain and MINOR_FILE.match(path):
            minor["docs"] = None
        elif NAME.match(path):
            folders.setdefault(path.rpartition("/")[0], []).append(path)
        else:
            odd = True

    def order(table: tuple) -> int:
        return FIRST.index(table[0]) if table and table[0] in FIRST else len(FIRST) + (table[:1] == ("spaces",))
    out = [f"`{'.'.join((*t, *names))}`" if len(names) == 1 else f"`{'.'.join(t)}` ({', '.join(names)})"
           for t, names in sorted(((t, n) for t, n in tables.items() if t), key=lambda x: order(x[0]))]
    out[:0] = [f"`{x}`" for x in tables.get((), [])]
    for folder, paths in folders.items():
        out += [f"{len(paths)} files in `{folder or '.'}`"] if len(paths) > MANY else [f"the file `{x}`" for x in paths]
    out += ["something with an unusual name"] * odd + ["files that could not be compared"] * unread
    small = "smaller things in " + ", ".join(f"`{x}`" for x in minor if NAME.match(x)) if minor else ""
    return "; ".join(x for x in (", ".join(out), small) if x)


def update(top: Path, expected: str, file: str = ".colab/config.toml") -> dict:
    """Bring the clone at `top` up to date with the default branch of `expected` ("owner/repo"), if that is safe
    and the settings `file` there can be read.
    {"state": "current" | "updated" | "pinned" | "blocked" | "failed", "message"}."""
    at, pull = shlex.quote(str(top)), f"`git -C {shlex.quote(str(top))} pull --ff-only`"

    def no(state: str, why: str, todo: str) -> dict:
        return {"state": state, "message": f"the lab's settings on this computer were not updated: {why}. {todo}"}
    if _git(top, "config", "--type=bool", "--get", PIN) == (0, "true"):
        return no("pinned", f"{at} is pinned to the commit it is on", f"To let it update again: `git -C {at} config --unset {PIN}`")
    rc, url = _git(top, "remote", "get-url", "origin")
    m = GITHUB.match(url)
    if rc or not m or m["repo"].lower() != expected.lower():
        return no("blocked", f"{at} does not come from {expected}", "Point COLAB_CONFIG at a clone of that repo (`colab.py setup --clone` makes one)")
    rc, ref = _git(top, "symbolic-ref", "--quiet", "refs/remotes/origin/HEAD")
    main = ref.removeprefix("refs/remotes/origin/")
    if rc or not main:
        return no("blocked", f"{at} does not record the default branch", f"Run `git -C {at} remote set-head origin --auto`")
    ssh = []
    if not os.environ.get("GIT_SSH_COMMAND") and not os.environ.get("GIT_SSH") and _git(top, "config", "core.sshCommand")[0]:
        ssh = ["-c", f"core.sshCommand=ssh -o BatchMode=yes -o ConnectTimeout={FETCH_SECONDS - 3}"]
    rc, _ = _git(top, *ssh, "fetch", "--quiet", "--no-tags", "--no-recurse-submodules", "origin",
                 f"+refs/heads/{main}:{ref}", seconds=FETCH_SECONDS)
    if rc:
        return no("failed", "GitHub could not be reached, or did not let this computer read it", f"It is tried again later; by hand: {pull}")
    (rc, new), (rc2, head) = (_git(top, "rev-parse", "--verify", "--quiet", f"{x}^{{commit}}") for x in (ref, "HEAD"))
    rc, behind = (1, "") if rc or rc2 else _git(top, "rev-list", "--count", f"{head}..{new}")
    if rc or not behind.isdigit():
        return no("failed", f"{at} could not be compared with GitHub", f"By hand: {pull}")
    if behind == "0":
        return {"state": "current", "message": ""}
    missing = f"{behind} change{'' if behind == '1' else 's'} from GitHub missing"
    rc, branch = _git(top, "symbolic-ref", "--quiet", "--short", "HEAD")
    if rc or branch != main:
        return no("blocked", f"{at} is not on its branch {main} ({missing})", f"Finish the work there, then `git -C {at} switch {shlex.quote(main)}` and {pull}")
    rc, ahead = _git(top, "rev-list", "--count", f"{new}..{head}")
    if rc or ahead != "0":
        return no("blocked", f"{at} has commits that are not on GitHub's {main} ({missing})", "Move them to a branch and open a pull request")
    rc, dirty = _git(top, "status", "--porcelain", "--untracked-files=no")
    if rc or dirty:
        return no("blocked", f"{at} has uncommitted changes ({missing})", f"Commit them on a branch or undo them, then {pull}")
    # from here on only the two commits read above count, not what a name points to by now
    rc, text = _git(top, "show", f"{new}:{file}")
    try:
        now = {} if rc else tomllib.loads(text)
        good = now["org"]["name"] and now["org"]["meta_repo"]
    except (tomllib.TOMLDecodeError, KeyError, TypeError):
        good = False
    if not good:  # a mistake merged there must not stop everyone's verbs
        return no("blocked", f"the newest {file} in {expected} has a mistake and cannot be read, so the older one stays in use", "Tell a steward")
    try:
        old = tomllib.loads((top / file).read_text())
    except (OSError, ValueError):
        old = {}
    if any(run and run != _programs(old).get(key) for key, run in _programs(now).items()):
        return no("blocked", f"the newest {file} in {expected} names another program to run on this computer", f"A person looks at `[scan]` there first, then {pull}")
    rc, _ = _git(top, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "--quiet", "--no-stat", new)
    if rc:
        return no("failed", f"git did not move {at} forward ({missing}); a file that git does not track may be in the way", f"By hand: {pull}")
    if not (named := _to_name(top, head, new, file, old, now)):
        return {"state": "updated", "message": ""}
    return {"state": "updated", "message": f"the lab's settings on this computer were updated to commit {new[:12]}, which changes "
                                           f"{named}. To look: `git -C {at} diff {head[:12]} {new[:12]}`"}


def refresh(config_path: str | Path | None, expected: str, fresh: bool = False, cache_dir: str | None = None,
            now: float | None = None) -> dict:
    """update(), at most every CHECK_MINUTES for one clone and by one session at a time. States as there, and "none"
    (no clone) and "busy" (another session is at it). `cached`: the result is from an earlier run."""
    now = now or time.time()
    top = clone_of(config_path)
    if top is None:
        return {"state": "none", "message": ""}
    base = Path(cache_dir or os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")) / "lab-colab"
    key = hashlib.sha256(f"{top}\n{expected.lower()}".encode()).hexdigest()[:16]
    path = base / f"settings-{key}.json"

    def last() -> dict | None:
        try:
            c = json.loads(path.read_text())
            if not fresh and 0 <= now - float(c["at"]) < CHECK_MINUTES * 60 and isinstance(c["state"], str) and isinstance(c["message"], str):
                return {"state": c["state"], "message": c["message"], "cached": True}
        except (OSError, ValueError, KeyError, TypeError):
            pass
        return None
    if got := last():
        return got
    base.mkdir(parents=True, exist_ok=True)
    with open(path.with_suffix(".lock"), "a") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return {"state": "busy", "message": ""}
        if got := last():  # another session did it a moment ago
            return got
        res = update(top, expected, Path(config_path).expanduser().resolve().relative_to(top).as_posix())
        tmp = path.with_suffix(f".tmp-{os.getpid()}")
        tmp.write_text(json.dumps({"at": now, **res}))
        tmp.replace(path)
    return res
