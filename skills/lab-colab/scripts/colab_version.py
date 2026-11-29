"""Is this the latest lab-colab? Checked at the start of every use of the skill.

The chain: a commit on sensein/agent_skills -> the org marketplace (sensein/claude-plugins) pins it as the plugin's
`version` and `source.sha` -> claude.ai syncs that to each member's Claude Code -> a versioned folder on disk
(`.../plugins/synced/<org>/lab-colab~gN`, carrying `.claude-plugin/plugin.json`). This compares the running copy with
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
from pathlib import Path

CACHE_MINUTES = 30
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


def installed(here: Path = HERE) -> dict:
    """The running copy: its plugin version, or, in a git checkout, its commit."""
    v = str(_plugin_json(here).get("version") or "")
    if v:
        return {"kind": "plugin", "version": v, "sha": _sha_of(v), "path": str(here)}
    try:
        sha = subprocess.run(["git", "-C", str(here), "rev-parse", "HEAD"], capture_output=True, text=True, timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        sha = ""
    return {"kind": "checkout", "version": "", "sha": sha, "path": str(here)}


def newest_synced(name: str = "lab-colab", root: str = "~/.claude/plugins/synced") -> dict:
    """The newest synced copy on disk (highest ~gN), as the hooks' launcher picks it."""
    best, bestn = None, -1
    for d in glob.glob(os.path.expanduser(f"{root}/*/{name}*")):
        if not os.path.isfile(os.path.join(d, "SKILL.md")):
            continue
        m = re.search(r"~g(\d+)$", d)
        n = int(m.group(1)) if m else 0
        if n > bestn:
            best, bestn = d, n
    if not best:
        return {}
    v = str(_plugin_json(Path(best)).get("version") or "")
    return {"path": best, "version": v, "sha": _sha_of(v)}


def marketplace(gh, repo: str, name: str = "lab-colab") -> dict:
    """The marketplace's pin for the plugin: {version, sha, url, path}; {} if it can't be read."""
    from colab_policy import _decode  # noqa: PLC0415
    try:
        data = json.loads(_decode(gh.get(f"/repos/{repo}/contents/.claude-plugin/marketplace.json", conditional=False)) or "{}")
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    for p in data.get("plugins") or []:
        if isinstance(p, dict) and p.get("name") == name:
            src = p.get("source") or {}
            return {"version": str(p.get("version") or ""), "sha": str(src.get("sha") or "") or _sha_of(p.get("version")),
                    "url": str(src.get("url") or ""), "path": str(src.get("path") or "")}
    return {}


def upstream(gh, url: str, path: str) -> dict:
    """The newest commit touching the skill on the source repo's default branch: {sha, date}; {} if unknown."""
    m = re.search(r"github\.com[/:]([^/]+/[^/.]+?)(?:\.git)?$", url or "")
    if not m:
        return {}
    try:
        commits = gh.get(f"/repos/{m.group(1)}/commits?path={path}&per_page=1", conditional=False)
    except (urllib.error.URLError, OSError, ValueError):
        return {}
    if not isinstance(commits, list) or not commits:
        return {}
    c = commits[0]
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
    repo, name = str(plug.get("marketplace") or "sensein/claude-plugins"), str(plug.get("name") or "lab-colab")
    me, disk = installed(here), newest_synced(name)
    mk = marketplace(gh, repo, name)
    up = upstream(gh, mk.get("url", ""), mk.get("path", "")) if mk else {}
    out = {"installed": me, "synced": disk, "marketplace": mk, "upstream": up}
    if me["kind"] == "checkout":
        state = "checkout"
        msg = f"running lab-colab from a git checkout ({me['sha'][:7] or 'unknown commit'}), not the installed plugin"
    elif not mk:
        state, msg = "unknown", f"couldn't read the {repo} marketplace to compare versions"
    elif disk and disk.get("sha") and not _same(disk["sha"], me["sha"]) and _same(disk["sha"], mk.get("sha", "")):
        state = "restart"
        msg = f"a newer lab-colab ({disk['version']}) is already synced; start a new Claude Code session to load it"
    elif not _same(me["sha"], mk.get("sha", "")):
        state = "sync_pending"
        msg = (f"lab-colab {mk['version']} is published but this machine runs {me['version']}; Claude Code picks it up at "
               "the start of a session (if it doesn't within an hour, check the org plugin sync in claude.ai)")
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
    key = str(installed(here).get("version") or installed(here).get("sha"))
    if not fresh:
        try:
            c = json.loads(path.read_text())
            if c.get("key") == key and time.time() - float(c.get("at", 0)) < CACHE_MINUTES * 60:
                return c["result"]
        except (OSError, ValueError, KeyError, TypeError):
            pass
    res = check(gh, config, here)
    try:
        base.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps({"key": key, "at": time.time(), "result": res}))
    except OSError:
        pass
    return res
