"""What a hook's tool call says about lab work: did it write to a repo of a configured space, and which subagent made
it. Everything here is local (the hook's JSON, the config, one `git remote` read): no network, and nothing read here is
ever posted except an item ref (owner/repo#n) in a repo of a space.

Facts this rests on (Claude Code 2.1, checked with a logging hook): PostToolUse fires inside subagents too, with the
same `session_id` as the coordinator plus an `agent_id`; SubagentStop carries that `agent_id`; and a PostToolUse hook
that prints `hookSpecificOutput.additionalContext` hands that text to the model without blocking the call.
"""
from __future__ import annotations

import json
import os
import re
import shlex
from datetime import datetime, timedelta
from pathlib import Path

import colab_claims as cc

TOUCH_HOURS = 4           # a session counts as lab work this long after its last write to a space's repo
AGENT_KEEP_HOURS = 24     # a subagent silent for longer is no longer listed
AGENT_EVERY_SECONDS = 60  # a subagent's last activity is written to the local registry at most this often
AGENT_LIMIT = 12          # subagents named in the session's comment
NO_HOOK = "the heartbeat hook is not installed, so only the lab-colab verbs send one"
AGENT_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}\Z")
REPO = re.compile(r"^[A-Za-z0-9-]+/[A-Za-z0-9._-]+\Z")
URL = re.compile(r"github\.com/(?P<repo>[A-Za-z0-9-]+/[A-Za-z0-9._-]+)(?:/(?:issues|pull|discussions)/(?P<n>\d+))?")
CREATED = re.compile(r"https://github\.com/(?P<repo>[A-Za-z0-9-]+/[A-Za-z0-9._-]+)/(?:issues|pull)/(?P<n>\d+)\s*\Z")
MAYBE = re.compile(r"\bpush\b|\bgh\b|colab\.py")  # nothing else is looked at any further
HEREDOC = re.compile(r"(?<!<)<<-?(?!<)[ \t]*(['\"]?)([A-Za-z_]\w*)\1([^\n]*)\n(?:.*?\n)??[ \t]*\2[ \t]*(?=\n|\)|\Z)", re.S)
ASSIGN = re.compile(r"^([A-Za-z_]\w*)=(.*)\Z", re.S)
WRAPPERS = {"env", "time", "timeout", "nohup", "command", "sudo", "then", "do", "else", "if", "while", "!", "{", "exec"}
GH_WRITES = {"pr": {"create", "comment", "merge", "edit", "close", "reopen", "ready", "review", "update-branch"},
             "issue": {"create", "comment", "edit", "close", "reopen"}}
GH_SWITCHES = {"--squash", "--merge", "--rebase", "--auto", "--delete-branch", "--approve", "--request-changes", "--comment",
               "--undo", "--admin", "--edit-last", "-s", "-d", "-a"}  # gh flags without a value: the item may follow them
MCP_WRITE = re.compile(r"^mcp__\w*github\w*__(?:add|create|update|merge|push|delete|request|issue_write|sub_issue_write|"
                       r"pull_request_review_write)", re.I)
VERBS = {"pick", "report", "post", "vote"}


# --------------------------------------------------------------------------- reading a shell command

def commands(text: str) -> list[list[str]]:
    """The simple commands in a shell command line, as words. The text of a here-document is dropped (a comment that
    quotes `git push` pushes nothing), and so is anything that does not parse."""
    text = HEREDOC.sub(lambda m: m.group(3), text.replace("\\\n", " "))
    lex = shlex.shlex(text, posix=True, punctuation_chars=";&|()\n")
    lex.whitespace, lex.whitespace_split, lex.commenters = " \t\r", True, ""
    out: list[list[str]] = [[]]
    try:
        for word in lex:
            if word and set(word) <= set(";&|()\n"):
                out.append([])
            else:
                out[-1].append(word)
    except ValueError:
        return []
    return [c for c in out if c]


def _strip(words: list[str], names: dict[str, str]) -> list[str]:
    """`words` without leading assignments (kept in `names`) and wrappers, with $NAME filled in where it is known."""
    words = [re.sub(r"\$(?:\{(\w+)\}|(\w+))", lambda m: names.get(m[1] or m[2], m[0]), w) for w in words]
    while words:
        m = ASSIGN.match(words[0])
        if m:
            names[m[1]] = m[2]
        elif words[0] == "timeout":
            words = words[1:]
            while words and (words[0].startswith("-") or re.match(r"^[\d.]+[smhd]?\Z", words[0])):
                words = words[1:]
            continue
        elif words[0] not in WRAPPERS:
            break
        words = words[1:]
    return [w for w in words if "<" not in w and ">" not in w]


def _flag(words: list[str], *names: str) -> str | None:
    for i, w in enumerate(words):
        if w in names and i + 1 < len(words):
            return words[i + 1]
        for n in names:
            if n.startswith("--") and w.startswith(n + "="):
                return w[len(n) + 1:]
            if not n.startswith("--") and w.startswith(n) and len(w) > len(n):
                return w[len(n):]
    return None


def _remote_repo(where: str | None, remote: str | None = None) -> str | None:
    """owner/repo behind a git remote of the worktree at `where` (local git only)."""
    if not where:
        return None
    if not remote:
        remote = cc._git(where, "rev-parse", "--abbrev-ref", "@{push}").partition("/")[0] or "origin"
    m = cc.GITHUB_URL.search(cc._git(where, "remote", "get-url", "--push", remote))
    return m["repo"] if m else None


def _git_push(words: list[str], cwd: str | None) -> str | None:
    i, where = 1, cwd
    while i < len(words) and words[i].startswith("-"):
        if words[i] == "-C" and i + 1 < len(words):
            where = _join(where, words[i + 1])
        i += 2 if words[i] in ("-C", "-c") else 1
    if i >= len(words) or words[i] != "push" or {"--dry-run", "-n"} & set(words[i:]):
        return None
    rest, skip = [], False
    for w in words[i + 1:]:
        if skip:
            skip = False
        elif w in ("-o", "--push-option", "--receive-pack", "--exec"):
            skip = True
        elif not w.startswith("-"):
            rest.append(w)
    m = cc.GITHUB_URL.search(rest[0]) if rest else None
    return m["repo"] if m else _remote_repo(where, rest[0] if rest else None)


def _join(base: str | None, path: str) -> str | None:
    new = os.path.join(base or ".", os.path.expanduser(path))
    return new if os.path.isdir(new) else base  # the hook's cwd may already be where `cd` went


def _gh(words: list[str], cwd: str | None, stdout: str) -> tuple[str | None, int | None]:
    if len(words) < 3:
        return None, None
    kind, verb, rest = words[1], words[2], words[3:]
    if kind == "api":
        method = (_flag(words, "-X", "--method") or "").upper()
        body = any(w in ("-f", "-F", "--field", "--raw-field", "--input") or w.startswith(("--field=", "--raw-field=", "--input="))
                   for w in words)
        m = next((m for m in (re.match(r"^/?repos/([^/]+/[^/?]+)(?:/(?:issues|pulls)/(\d+))?", w) for w in words[2:]) if m), None)
        if m and (method not in ("", "GET") or (not method and body)):
            return m[1], int(m[2]) if m[2] else None
        return None, None
    if verb not in GH_WRITES.get(kind, ()):
        return None, None
    repo, n = _flag(rest, "-R", "--repo"), None
    if verb == "create":
        m = CREATED.search(stdout.strip())  # gh prints the new item's address last
        if m:
            return m["repo"], int(m["n"])
    else:
        word = next((w for i, w in enumerate(rest) if not w.startswith("-")
                     and (not i or not rest[i - 1].startswith("-") or "=" in rest[i - 1] or rest[i - 1] in GH_SWITCHES)), "")
        m = URL.search(word)
        if m and m["n"]:
            return m["repo"], int(m["n"])
        n = int(word) if word.isdigit() else None
    if repo:
        repo = repo.removeprefix("https://").removeprefix("github.com/")
        return (repo, n) if REPO.match(repo) else (None, None)
    return _remote_repo(cwd), n


def _colab(words: list[str], org: str, meta: str) -> tuple[str | None, int | None]:
    at = next((i for i, w in enumerate(words[:3]) if w.endswith("colab.py")), None)
    if at is None:
        return None, None
    rest = words[at + 1:]
    if rest and rest[0] == "--config":
        rest = rest[2:]
    if not rest or rest[0] not in VERBS | {"beat"}:
        return None, None
    named = _flag(rest, "--item") if rest[0] == "beat" else (rest[1] if len(rest) > 1 else "")
    m = URL.search(named or "")
    ref = f"{m['repo']}#{m['n']}" if m and m["n"] else named or ""
    if re.match(r"^[A-Za-z0-9._-]+#\d+\Z", ref):
        ref = f"{org}/{ref}"
    if cc.ITEM_RX.match(ref):
        repo, _, n = ref.partition("#")
        return repo, int(n)
    return (None, None) if rest[0] == "beat" else (f"{org}/{meta}", None)


# --------------------------------------------------------------------------- what the call touched

def space_repo(config: dict, repo: str | None) -> bool:
    """Is `repo` one of a configured space's repos, or the meta repo? With no Session activity issue set up (the
    bundled defaults), any repo of the lab's org counts, so the session can be told what is missing."""
    from colab import beat_targets, repo_key, repo_spaces  # noqa: PLC0415
    if not repo or not REPO.match(repo):
        return False
    org, meta = config["org"]["name"], config["org"]["meta_repo"]
    if repo_key(repo, org) in repo_spaces(config) or repo.lower() == f"{org}/{meta}".lower():
        return True
    return not beat_targets(config, "*") and repo.lower().startswith(org.lower() + "/")


def touched(hook: dict, config: dict) -> dict | None:
    """{"repo", "item"} when this tool call wrote to a repo of a configured space (a push, or a gh, GitHub connector or
    colab.py write), else None. The last such write in the call decides."""
    tool, given, reply = str(hook.get("tool_name") or ""), hook.get("tool_input"), hook.get("tool_response")
    if not isinstance(given, dict):
        return None
    hits: list[tuple[str | None, int | None]] = []
    if MCP_WRITE.match(tool):
        n = next((given[k] for k in ("issue_number", "pullNumber", "pull_number") if given.get(k)), None)
        hits.append((f"{given.get('owner')}/{given.get('repo')}", int(n) if str(n or "").isdigit() else None))
    elif tool == "Bash" and MAYBE.search(str(given.get("command") or "")):
        reply = reply if isinstance(reply, dict) else {}
        if reply.get("interrupted"):
            return None
        cwd, names = hook.get("cwd"), {}
        for words in commands(str(given["command"])):
            words = _strip(words, names)
            name = os.path.basename(words[0]) if words else ""
            if name == "cd" and len(words) > 1:
                cwd = _join(cwd, words[1])
            elif name == "git" and "push" in words:
                hits.append((_git_push(words, cwd), None))
            elif name == "gh":
                hits.append(_gh(words, cwd, str(reply.get("stdout") or "")))
            elif any(w.endswith("colab.py") for w in words[:3]):
                hits.append(_colab(words, config["org"]["name"], config["org"]["meta_repo"]))
    for repo, n in reversed(hits):
        if space_repo(config, repo):
            return {"repo": repo, "item": f"{repo}#{n}" if n else None}
    return None


# --------------------------------------------------------------------------- the session's registry

def is_lab_work(data: dict, now: datetime) -> bool:
    at = cc._parse(data.get("touched"))
    return bool(at and now - at < timedelta(hours=TOUCH_HOURS))


def note(session: str, hook: dict, touch: dict | None, now: datetime) -> dict:
    """Record a touch, and which subagent is at work on which item, in the session's local registry. Returns the
    registry. Nothing is written for a session that is not lab work."""
    data = cc.load(session)
    agent = str(hook.get("agent_id") or "")
    agent = agent if AGENT_ID.match(agent) else ""
    done = agent if hook.get("hook_event_name") == "SubagentStop" else _finished(hook)
    if not (touch or data["claims"] or data["waiting"] or is_lab_work(data, now)):
        return data
    agents = _agents(data)
    old = agents.get(agent) or {}
    item = (touch or {}).get("item") or _worktree_item(data, hook.get("cwd")) or old.get("item")
    seen = cc._parse(old.get("at"))
    fresh = bool(seen and (now - seen).total_seconds() < AGENT_EVERY_SECONDS and old.get("item") == item)
    if not (touch or (done and done in agents) or (agent and not done and not fresh)):
        return data
    with cc.locked(session):
        data = cc.load(session)
        agents = {k: v for k, v in _agents(data).items()
                  if (cc._parse(v.get("at")) or now) > now - timedelta(hours=AGENT_KEEP_HOURS)}
        if done:
            agents.pop(done, None)
        elif agent:
            agents[agent] = {"at": cc._iso(now), **({"item": item} if item else {})}
        data["agents"] = agents
        if touch:
            data["touched"] = cc._iso(now)
            data["repo"] = touch.get("repo") or data.get("repo")  # where a sign-in for one repo can write
        cc.save(session, data)
    return data


def _finished(hook: dict) -> str:
    """The subagent a finished Agent call ran, for sessions whose settings have no SubagentStop hook."""
    reply = hook.get("tool_response")
    if hook.get("tool_name") in ("Agent", "Task") and isinstance(reply, dict) and reply.get("status") == "completed":
        done = str(reply.get("agentId") or "")
        return done if AGENT_ID.match(done) else ""
    return ""


def _agents(data: dict) -> dict:
    got = data.get("agents")
    return {k: v for k, v in got.items() if isinstance(v, dict)} if isinstance(got, dict) else {}


def _worktree_item(data: dict, cwd: str | None) -> str | None:
    """The claim whose worktree the call ran in (by path, no git call)."""
    here = Path(cwd) if cwd else None
    return next((c["item"] for c in data["claims"] if here and c.get("worktree")
                 and Path(c["worktree"]) in (here, *here.parents)), None)


def agent_rows(data: dict, now: datetime) -> list[dict]:
    """What the session's comment says of its subagents: the item (when known) and when each was last active, never an
    id, a name or a prompt. The newest first, one row per item, and one for all that named none."""
    best: dict[str, str] = {}
    for a in _agents(data).values():
        at = cc._parse(a.get("at"))
        if at and now - at < timedelta(hours=AGENT_KEEP_HOURS):
            key = a.get("item") or ""
            best[key] = max(best.get(key, ""), cc._iso(at))
    rows = [{**({"item": k} if k else {}), "at": v} for k, v in best.items()]
    return clean_agents(sorted(rows, key=lambda r: r["at"], reverse=True))


def clean_agents(rows) -> list[dict]:
    out = []
    for r in rows if isinstance(rows, list) else []:
        if isinstance(r, dict) and cc.ISO_RX.match(str(r.get("at") or "")):
            item = r.get("item")
            if item is None or (isinstance(item, str) and cc.ITEM_RX.match(item)):
                out.append({**({"item": item} if item else {}), "at": r["at"]})
    return out[:AGENT_LIMIT]


# --------------------------------------------------------------------------- telling the agent, once

def tell_once(session: str, reason: str) -> str | None:
    """The line for the agent when its heartbeat does not go out, or None when this session was told of it already."""
    if reason in _told(cc.load(session)):
        return None
    with cc.locked(session):
        data = cc.load(session)
        if reason in _told(data):
            return None
        data["told"] = [*_told(data), reason]
        cc.save(session, data)
    return (f"lab-colab: you are working on a lab repo, but no heartbeat goes out: {reason}. Others cannot see that "
            "this session is at work. Tell the person you act for; `colab.py setup` shows how to fix it.")


def _told(data: dict) -> list[str]:
    told = data.get("told")
    return [told] if isinstance(told, str) else [str(t) for t in told] if isinstance(told, list) else []


def works_again(session: str) -> None:
    """A heartbeat arrived: if it stops again later, say so again (that no hook is installed stays said)."""
    keep = [t for t in _told(cc.load(session)) if t == NO_HOOK]
    if _told(cc.load(session)) == keep:
        return
    with cc.locked(session):
        data = cc.load(session)
        data["told"] = keep
        cc.save(session, data)


def hook_text(hook: dict, text: str) -> str | None:
    """`text` as a PostToolUse hook hands it to the model; other events have no such channel."""
    if hook.get("hook_event_name") != "PostToolUse":
        return None
    return json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": text}})
