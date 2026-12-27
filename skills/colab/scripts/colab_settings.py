"""Keep the member's clone of the meta repo (the one COLAB_CONFIG points into) up to date.

Run at the start of a verb, next to the version check, at most every CHECK_MINUTES for one clone. It fetches the default
branch and fast-forwards to it. It never makes a merge commit, never stashes, resets or checks out, and leaves the clone
alone when it is on another branch, has uncommitted changes or commits of its own, or comes from another repo. Then, if
the clone lacks something, one plain line says so and what to do. Nothing here can stop a verb.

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


def update(top: Path, expected: str, file: str = ".colab/config.toml") -> dict:
    """Bring the clone at `top` up to date with the default branch of `expected` ("owner/repo"), if that is safe
    and the settings `file` there can be read.
    {"state": "current" | "updated" | "blocked" | "failed", "message"}."""
    at, pull = shlex.quote(str(top)), f"`git -C {shlex.quote(str(top))} pull --ff-only`"

    def no(state: str, why: str, todo: str) -> dict:
        return {"state": state, "message": f"the lab's settings on this computer were not updated: {why}. {todo}"}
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
    rc, behind = _git(top, "rev-list", "--count", f"HEAD..{ref}")
    if rc or not behind.isdigit():
        return no("failed", f"{at} could not be compared with GitHub", f"By hand: {pull}")
    if behind == "0":
        return {"state": "current", "message": ""}
    missing = f"{behind} change{'' if behind == '1' else 's'} from GitHub missing"
    rc, branch = _git(top, "symbolic-ref", "--quiet", "--short", "HEAD")
    if rc or branch != main:
        return no("blocked", f"{at} is not on its branch {main} ({missing})", f"Finish the work there, then `git -C {at} switch {shlex.quote(main)}` and {pull}")
    rc, ahead = _git(top, "rev-list", "--count", f"{ref}..HEAD")
    if rc or ahead != "0":
        return no("blocked", f"{at} has commits that are not on GitHub's {main} ({missing})", "Move them to a branch and open a pull request")
    rc, dirty = _git(top, "status", "--porcelain", "--untracked-files=no")
    if rc or dirty:
        return no("blocked", f"{at} has uncommitted changes ({missing})", f"Commit them on a branch or undo them, then {pull}")
    rc, text = _git(top, "show", f"{ref}:{file}")
    try:
        new = {} if rc else tomllib.loads(text)
        good = new["org"]["name"] and new["org"]["meta_repo"]
    except (tomllib.TOMLDecodeError, KeyError, TypeError):
        good = False
    if not good:  # a mistake merged there must not stop everyone's verbs
        return no("blocked", f"the newest {file} in {expected} has a mistake and cannot be read, so the older one stays in use", "Tell a steward")
    try:
        old = tomllib.loads((top / file).read_text())
    except (OSError, ValueError):
        old = {}
    if any(run and run != _programs(old).get(key) for key, run in _programs(new).items()):
        return no("blocked", f"the newest {file} in {expected} names another program to run on this computer", f"A person looks at `[scan]` there first, then {pull}")
    rc, _ = _git(top, "merge", "--ff-only", "--no-autostash", "--no-overwrite-ignore", "--quiet", "--no-stat", ref)
    if rc:
        return no("failed", f"git did not move {at} forward ({missing}); a file that git does not track may be in the way", f"By hand: {pull}")
    return {"state": "updated", "message": ""}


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
