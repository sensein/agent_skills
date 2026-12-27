"""Is this the latest lab-colab? Checked at the start of every use of the skill.

The chain: a commit on sensein/agent_skills -> the org marketplace (sensein/claude-plugins) pins it as the plugin's
`version` and `source.sha` -> claude.ai syncs that to each member's Claude Code -> a versioned folder on disk
(`.../plugins/synced/<org>/sensein~gN`, the bundled plugin, with this skill at `skills/colab/`; its
`.claude-plugin/plugin.json` sits at the plugin root). This compares the running copy with
the newest copy on disk, the marketplace's pin, and the newest commit to the skill upstream, and says in one line what,
if anything, the person should do. Results are cached for CACHE_MINUTES so it stays cheap.
"""
from __future__ import annotations

import calendar
import glob
import json
import os
import re
import subprocess
import time
import urllib.error
import urllib.parse
from pathlib import Path

CACHE_MINUTES = 30
VERSION_RE = re.compile(r"^[0-9A-Za-z.+~-]{1,64}$")
SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
BUMP_GRACE_HOURS = 2  # the marketplace tracker runs hourly
HERE = Path(__file__).resolve().parent.parent  # the skill folder


def _plugin_json(folder: Path) -> dict:
    try:
        return json.loads((folder / ".claude-plugin" / "plugin.json").read_text())
    except (OSError, ValueError):
        return {}


def _sha_of(version: str) -> str:
    m = re.search(r"\+([0-9a-f]{7,40})$", str(version or ""))
    return m.group(1) if m else ""


def plugin_root(here: Path) -> Path:
    """The plugin this skill folder belongs to: itself (a plugin of one skill) or two levels up (a bundled plugin's
    skills/<name>/)."""
    for p in (here, here.parent.parent):
        if (p / ".claude-plugin" / "plugin.json").is_file():
            return p
    return here


def installed(here: Path = HERE) -> dict:
    """The running copy: its plugin version, or, in a git checkout, its commit."""
    v = str(_plugin_json(plugin_root(here)).get("version") or "")
    if v:
        return {"kind": "plugin", "version": v, "sha": _sha_of(v), "path": str(here)}
    try:
        sha = subprocess.run(["git", "-C", str(here), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        sha = ""
    return {"kind": "checkout", "version": "", "sha": sha, "path": str(here)}


PLUGIN, SKILL = "sensein", "colab"


def newest_synced(name: str = PLUGIN, root: str = "~/.claude/plugins/synced") -> dict:
    """The newest synced copy on disk, ranked as the hooks' launcher ranks it (colab_launcher.copy_key: not marked
    stale, then plugin.json version, then ~gN, then folder time)."""
    from colab_launcher import copy_key  # noqa: PLC0415
    best, bestkey = None, None
    dirs = glob.glob(os.path.expanduser(f"{root}/*/{name}")) + glob.glob(os.path.expanduser(f"{root}/*/{name}~g*"))
    for d in dirs:
        if not (os.path.isfile(os.path.join(d, "SKILL.md")) or os.path.isfile(os.path.join(d, "skills", SKILL, "SKILL.md"))):
            continue
        try:
            key = copy_key(d, name=name)
        except OSError:
            continue
        if key is not None and (bestkey is None or key > bestkey):
            best, bestkey = d, key
    if not best:
        return {}
    v = str(_plugin_json(Path(best)).get("version") or "")
    return {"path": best, "version": v, "sha": _sha_of(v)}


def marketplace(gh, repo: str, name: str = PLUGIN) -> dict:
    """The marketplace's pin for the plugin: {version, sha, url, path}; {} if it can't be read."""
    from colab_policy import _decode  # noqa: PLC0415
    try:
        data = json.loads(_decode(gh.get(f"/repos/{repo}/contents/.claude-plugin/marketplace.json", conditional=False)) or "{}")
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    for p in data.get("plugins") or []:
        if isinstance(p, dict) and p.get("name") == name:
            src = p.get("source") or {}
            version = str(p.get("version") or "")
            sha = str(src.get("sha") or "") or _sha_of(version)
            url, path = str(src.get("url") or ""), str(src.get("path") or "")
            # Marketplace content is untrusted: anything odd is dropped, never passed on.
            if not VERSION_RE.match(version) or (sha and not SHA_RE.match(sha)):
                return {}
            if not re.fullmatch(r"https://github\.com/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(?:\.git)?", url):
                url = ""
            if not re.fullmatch(r"[A-Za-z0-9_./-]{1,200}", path) or ".." in path:
                path = ""
            return {"version": version, "sha": sha, "url": url, "path": path}
    return {}


def upstream(gh, url: str, path: str) -> dict:
    """The newest commit touching the skill on the source repo's default branch: {sha, date}; {} if unknown."""
    m = re.search(r"github\.com[/:]([^/]+/[A-Za-z0-9_.-]+?)(?:\.git)?$", url or "")
    if not m or not path:
        return {}
    try:
        commits = gh.get(f"/repos/{m.group(1)}/commits?path={urllib.parse.quote(path)}&per_page=1", conditional=False)
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    if not isinstance(commits, list) or not commits:
        return {}
    c = commits[0]
    if not SHA_RE.match(str(c.get("sha") or "")):
        return {}
    return {"sha": str(c.get("sha") or ""), "date": str(((c.get("commit") or {}).get("committer") or {}).get("date") or ""),
            "repo": m.group(1)}


def included(gh, repo: str, pinned: str, newest: str) -> bool | None:
    """Whether commit `newest` is already part of `pinned` (the marketplace pins a branch head, which usually is a
    later commit than the last one touching the skill). None when GitHub can't say."""
    if _same(pinned, newest):
        return True
    try:
        cmp = gh.get(f"/repos/{repo}/compare/{pinned}...{newest}", conditional=False) or {}
    except (urllib.error.URLError, OSError, ValueError):
        return None
    status = cmp.get("status")
    return True if status in ("behind", "identical") else False if status in ("ahead", "diverged") else None


def _same(a: str, b: str) -> bool:
    return bool(a) and bool(b) and (a.startswith(b) or b.startswith(a))


def _same_copy(x: dict, y: dict) -> bool:
    """Two copies are the same when their commits match, or, with no commit in either version, the versions do."""
    if x.get("sha") and y.get("sha"):
        return _same(x["sha"], y["sha"])
    return bool(x.get("version")) and x.get("version") == y.get("version")


def _newer(x: dict, y: dict) -> bool:
    """Whether copy x has a higher version than y, as the hooks' launcher ranks them (two of one day are not ordered)."""
    from colab_launcher import version_key  # noqa: PLC0415
    return version_key(x["path"]) > version_key(plugin_root(Path(y["path"])))


SAY_AGAIN_HOURS = 24


def say_once(session: str | None, text: str, now: float | None = None) -> bool:
    """Whether to say `text` in this session now: the first time, and again after SAY_AGAIN_HOURS. Without a session, or
    when its registry can't be used, the caller decides (True)."""
    import colab_claims as cc  # noqa: PLC0415
    if not session:
        return True
    now = now or time.time()

    def recent(data: dict) -> dict:
        said = data.get("said")
        return {k: v for k, v in said.items() if isinstance(v, (int, float)) and now - v < SAY_AGAIN_HOURS * 3600} \
            if isinstance(said, dict) else {}
    try:
        if text in recent(cc.load(session)):
            return False
        with cc.locked(session, timeout=1):
            data = cc.load(session)
            if text in (said := recent(data)):
                return False
            data["said"] = {**said, text: now}
            cc.save(session, data)
    except (OSError, cc.LockTimeout):
        pass
    return True


def _running_version(here: Path = HERE) -> str:
    v = str(_plugin_json(plugin_root(here)).get("version") or "")  # one small file; no git, no network
    return v if VERSION_RE.match(v) else ""


def note_running(session: str | None, here: Path = HERE) -> str:
    """At a verb: remember which version this session runs. A line when it changed under a running session (the hooks'
    launcher, or a sync into the same folder): what the agent read at its start is then older than what runs."""
    import colab_claims as cc  # noqa: PLC0415
    v = _running_version(here)
    if not session or not v:
        return ""
    try:
        old = cc.load(session).get("skill")
        if old == v:
            return ""
        with cc.locked(session, timeout=1):
            data = cc.load(session)
            old, data["skill"] = data.get("skill"), v
            cc.save(session, data)
    except (OSError, cc.LockTimeout):
        return ""
    return f"the skill went from {old} to {v} since this session first used it; read its SKILL.md again, or start a new session" \
        if isinstance(old, str) and VERSION_RE.match(old) and old != v and _numbers(old) <= _numbers(v) else ""


def _numbers(version: str) -> tuple[int, ...]:
    return tuple(int(x) for x in re.findall(r"\d+", version.partition("+")[0]))


def newer_than_session(registry: dict, here: Path = HERE) -> str:
    """In the heartbeat, which the launcher runs from the newest copy on disk: a line when this session's verbs run an
    older one. Local files only."""
    old, v = registry.get("skill"), _running_version(here)
    if not isinstance(old, str) or not VERSION_RE.match(old) or not v or old == v or _numbers(old) > _numbers(v):
        return ""  # the last: a hook that names an old copy itself
    return f"a newer lab-colab ({v}) is on this computer and this session runs {old}; start a new Claude Code session to load it"


def _age_hours(iso: str, now: float) -> float | None:
    try:
        return (now - calendar.timegm(time.strptime(iso[:19], "%Y-%m-%dT%H:%M:%S"))) / 3600  # GitHub dates are UTC
    except (ValueError, OverflowError):
        return None


def check(gh, config: dict, here: Path = HERE, now: float | None = None) -> dict:
    """{state, message, installed, synced, marketplace, upstream}. States: current; restart (a newer copy is synced on
    disk); sync_pending (the marketplace has a newer pin than this machine); marketplace_behind (a newer skill commit
    upstream isn't pinned yet, past the tracker's grace); checkout (running from a git checkout); unknown."""
    now = now or time.time()
    plug = (config.get("plugin") or {}) if isinstance(config.get("plugin"), dict) else {}
    repo, name = str(plug.get("marketplace") or "sensein/claude-plugins"), str(plug.get("name") or PLUGIN)
    me, disk = installed(here), newest_synced(name)
    mk = marketplace(gh, repo, name)
    up = upstream(gh, mk.get("url", ""), mk.get("path", "")) if mk else {}
    out = {"installed": me, "synced": disk, "marketplace": mk, "upstream": up}
    if me["kind"] == "checkout":
        state = "checkout"
        msg = f"running lab-colab from a git checkout ({me['sha'][:7] or 'unknown commit'}), not the installed plugin"
    elif disk and not _same_copy(disk, me) and not (mk and _same_copy(me, mk)) and (_same_copy(disk, mk) or _newer(disk, me)):
        state = "restart"  # also when the marketplace has moved on since, or can't be read
        msg = f"a newer lab-colab ({disk['version']}) is already synced; start a new Claude Code session to load it"
    elif not mk:
        state, msg = "unknown", f"couldn't read the {repo} marketplace to compare versions"
    elif not _same_copy(me, mk):
        state = "sync_pending"
        msg = (f"lab-colab {mk['version']} is published but this machine runs {me['version']}; start a new Claude Code "
               "session to get it (if that doesn't help within an hour, check the org plugin sync in claude.ai)")
    elif up and included(gh, up.get("repo", ""), mk.get("sha", ""), up["sha"]) is False \
            and (_age_hours(up["date"], now) or 0) > BUMP_GRACE_HOURS:
        state = "marketplace_behind"
        msg = (f"the skill changed upstream ({up['sha'][:7]}, {up['date'][:16]}) but the {repo} marketplace still pins "
               f"{mk['version']}; its tracker should bump it hourly")
    else:
        state, msg = "current", f"lab-colab {me['version']} is the latest"
    return {"state": state, "message": msg, **out}


def cached_check(gh, config: dict, here: Path = HERE, cache_dir: str | None = None, fresh: bool = False) -> dict:
    """check(), cached for CACHE_MINUTES in the user's cache folder (keyed by the running copy)."""
    base = Path(cache_dir or os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")) / "lab-colab"
    path = base / "version.json"
    me = installed(here)
    key = str(me.get("version") or me.get("sha"))
    if not fresh:
        try:
            c = json.loads(path.read_text())
            r = c.get("result")
            if (c.get("key") == key and time.time() - float(c.get("at", 0)) < CACHE_MINUTES * 60
                    and isinstance(r, dict) and isinstance(r.get("state"), str) and isinstance(r.get("message"), str)):
                return {**r, "cached": True, "repeat": r.get("state") == "unknown"}  # an unknown result is said once per period
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            pass
    res = check(gh, config, here)
    try:
        base.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"key": key, "at": time.time(), "result": res}))
    except OSError:
        pass
    return res


def remember_failure(message: str, cache_dir: str | None = None) -> dict:
    """Record a failed check as `unknown` for CACHE_MINUTES, so a missing login or no network is said once, not on
    every use."""
    base = Path(cache_dir or os.environ.get("XDG_CACHE_HOME") or os.path.expanduser("~/.cache")) / "lab-colab"
    path = base / "failure.json"
    try:
        c = json.loads(path.read_text())
        if time.time() - float(c.get("at", 0)) < CACHE_MINUTES * 60:
            return {"state": "unknown", "message": message, "repeat": True}
    except (OSError, ValueError, TypeError, AttributeError):
        pass
    try:
        base.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"at": time.time()}))
    except OSError:
        pass
    return {"state": "unknown", "message": message}
