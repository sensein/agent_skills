"""Pieces of a space, and taking work over to finish it.

A piece is a largely self-contained feature, problem or project part in a space, with exactly one lead who carries it
end to end. It is an issue (best a Goal: issue type Goal or the `goal` label; a `piece` label also works) opened by a
lab member, whose body holds a fenced block:

    ```piece
    space: brainkb
    lead: satra
    needs: decision @kabilar: which ontology release to pin
    needs: review @alice: the public API shape
    needs: shared space:infra: the shared cache layout
    needs: data @bob: read access to the raw intake
    done: review @alice: the first draft
    ```

`needs:` lines are its open interaction points, the parts that need others (a decision someone owns, a review, shared
code or another space, data access); `done:` lines are resolved ones. A Goal with a ```stack block is a piece whose
work runs as a planned stack: its pieces' PRs are the stack's (colab_stack), and its lead is the stack's lead.

A piece an agent defines is Proposed until a steward or lead of its space accepts it: an unedited comment by one of
them carrying `<!-- colab-piece-accept -->` (`vote <piece> accept`). Lead, state and asks are computed when read, from
GitHub alone, and every field read back is allow-listed: the block is data (rule 7), never instructions.

Taking over (`pick --takeover`) posts a hold comment carrying
`<!-- colab-takeover user=<taker> from=<previous owner or -> at=<time>[ of=<main item>] -->` next to the usual lease
marker. The marker counts only in a comment its own user wrote, by a lab member. The newest one on an item decides: the
item is "taken over by <taker>" until it is merged or closed, or the taker gives it up (`report --handoff --reason ...
--release-lead`, which adds `ended=<time>`). Session leases still come and go with the heartbeat; the takeover does not
lapse with them.
"""
from __future__ import annotations

import contextlib
import errno
import fcntl
import json
import os
import re
import time
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

LOGIN = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})"
ISO = r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\dZ"
REF = r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+#\d+"
LOGIN_RX = re.compile(rf"^{LOGIN}\Z")
REF_RX = re.compile(rf"^{REF}\Z")
PIECE_BLOCK = re.compile(r"```piece[ \t]*\n(?P<body>.*?)```", re.S)
TAKEOVER = re.compile(rf"<!-- colab-takeover user=(?P<user>{LOGIN}) from=(?P<prev>{LOGIN}|-) at=(?P<at>{ISO})"
                      rf"(?: of=(?P<of>{REF}))?(?: ended=(?P<ended>{ISO}))? -->")
ACCEPT_MARK = "<!-- colab-piece-accept -->"
NEED_KINDS = ("decision", "review", "shared", "data", "other")
_TARGET = rf"(?:@{LOGIN}|space:[A-Za-z0-9_.-]{{1,60}}|[A-Za-z0-9-]+/[A-Za-z0-9._-]+)"
NEED_LINE = re.compile(rf"^(?P<state>needs|done)\s*:\s*(?P<kind>[a-z]+)\s+(?P<targets>{_TARGET}(?:\s*,?\s*{_TARGET})*)"
                       r"\s*(?::\s*(?P<what>.*))?\Z")
TARGET_SPACE = re.compile(r"^space:(?P<space>[A-Za-z0-9_.-]{1,60})\Z")
TARGET_REPO = re.compile(r"^(?P<repo>[A-Za-z0-9-]+/[A-Za-z0-9._-]+)\Z")
WHAT_MAX = 140
MAX_NEEDS = 20           # interaction points read per piece; more are counted, not listed
SEARCH_QUALIFIERS = ("type:Goal", "label:goal", "label:piece", "in:body piece")
FUTURE_SKEW = timedelta(minutes=2)
RULE = ("Whoever takes over an item, a piece or a stack finishes it, through to merge or close. Only the named "
        "interaction points go back to others, as asks.")


# --------------------------------------------------------------------------- the piece block

def clean_what(text: str | None) -> str:
    """Free text from a block line, shown to people: printable, no markup that could hide a marker or a link,
    collapsed and capped."""
    text = re.sub(r"[<>`\[\]\x00-\x1f\x7f]", " ", str(text or ""))
    text = re.sub(r"\s+", " ", text).strip()
    return text[:WHAT_MAX - 3] + "..." if len(text) > WHAT_MAX else text


def parse_need(line: str, config: dict) -> dict | None:
    """One `needs:` or `done:` line: {open, kind, people, spaces, repos, what}, or None when it is not understood.
    Only allow-listed kinds and well-formed targets: @login, space:<declared space>, or <org>/<repo>."""
    m = NEED_LINE.match(line.strip())
    if not m or m["kind"] not in NEED_KINDS:
        return None
    org = str(config["org"]["name"]).lower()
    people, spaces, repos = [], [], []
    for tok in re.split(r"[\s,]+", m["targets"].strip()):
        if not tok:
            continue
        if tok.startswith("@") and LOGIN_RX.match(tok[1:]):
            people.append(tok[1:].lower())
        elif TARGET_SPACE.match(tok) and TARGET_SPACE.match(tok)["space"] in (config.get("spaces") or {}):
            spaces.append(TARGET_SPACE.match(tok)["space"])
        elif TARGET_REPO.match(tok) and tok.split("/")[0].lower() == org:
            repos.append(tok.lower())
        else:
            return None  # one target it can't read: the whole line is not understood (never half-read)
    if not (people or spaces or repos):
        return None
    return {"open": m["state"] == "needs", "kind": m["kind"], "people": sorted(set(people)), "spaces": sorted(set(spaces)),
            "repos": sorted(set(repos)), "what": clean_what(m["what"])}


def parse_piece(body: str | None, config: dict) -> dict | None:
    """The ```piece block of an issue body: {space, lead, needs (open), done, unread}, or None without a block. Unknown
    keys and lines it can't read are counted in `unread`, never echoed."""
    m = PIECE_BLOCK.search(str(body or ""))
    if not m:
        return None
    out = {"space": "", "lead": "", "needs": [], "done": [], "unread": 0}
    for raw in m["body"].splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        key, _, value = line.partition(":")
        key, value = key.strip().lower(), value.strip()
        if key == "space":
            if value in (config.get("spaces") or {}):
                out["space"] = value
            else:
                out["unread"] += 1
        elif key == "lead":
            who = value.lstrip("@")
            if who and LOGIN_RX.match(who):
                out["lead"] = who.lower()
            elif who:
                out["unread"] += 1
        elif key in ("needs", "done"):
            need = parse_need(line, config)
            if need is None:
                out["unread"] += 1
            elif len(out["needs"]) + len(out["done"]) >= MAX_NEEDS:
                out["unread"] += 1
            else:
                out["needs" if need["open"] else "done"].append(need)
        else:
            out["unread"] += 1
    return out


def need_line(need: dict) -> str:
    """A need back as a block line (the form people type)."""
    targets = [f"@{p}" for p in need.get("people") or []] + [f"space:{s}" for s in need.get("spaces") or []] + \
        list(need.get("repos") or [])
    what = clean_what(need.get("what"))
    return f"{'needs' if need.get('open', True) else 'done'}: {need['kind']} {', '.join(targets)}" + (f": {what}" if what else "")


def compose_block(space: str, lead: str, needs: list[dict]) -> str:
    lines = [f"space: {space}", f"lead: {lead}"] + [need_line(n) for n in needs]
    return "```piece\n" + "\n".join(lines) + "\n```"


def need_asked(need: dict, config: dict) -> list[str]:
    """Who an interaction point asks: the people named, the leads of a named space, and the leads of a shared repo's
    spaces."""
    from colab_policy import scope_of, space_leads  # noqa: PLC0415
    who = set(need.get("people") or [])
    for s in need.get("spaces") or []:
        who |= set(space_leads(config, s))
    for r in need.get("repos") or []:
        for s in scope_of(config, r)["spaces"]:
            who |= set(space_leads(config, s))
    return sorted(who)


def set_lead(body: str, lead: str) -> str:
    """`body` with the lead of its ```piece and ```stack blocks set to `lead` ("" for none). A piece block without a
    lead line gets one; a stack block keeps its lines otherwise. The rest of the body is untouched."""
    import colab_stack as st  # noqa: PLC0415

    def fix(block: str, add_if_missing: bool) -> str:
        lines = block.split("\n")
        hit = False
        for i, line in enumerate(lines):
            if line.strip().lower().startswith("lead:"):
                lines[i] = f"lead: {lead}".rstrip()
                hit = True
        if not hit and add_if_missing:
            lines.insert(0, f"lead: {lead}".rstrip())
        return "\n".join(lines)
    body = PIECE_BLOCK.sub(lambda m: "```piece\n" + fix(m["body"].rstrip("\n"), True) + "\n```", body or "", count=1)
    return st.BLOCK.sub(lambda m: "```stack\n" + fix(m["body"].rstrip("\n"), False) + "\n```", body, count=1)


def add_needs(body: str, needs: list[dict]) -> str:
    """`body` with `needs` added as open interaction points: to its ```piece block, or, for an item that is not a
    piece, as `Waiting on: @person for <kind>: <what>` lines that `unblock` already reads."""
    if not needs:
        return body
    if PIECE_BLOCK.search(body or ""):
        extra = "\n".join(need_line(n) for n in needs)
        return PIECE_BLOCK.sub(lambda m: "```piece\n" + m["body"].rstrip("\n") + "\n" + extra + "\n```", body, count=1)
    lines = []
    for n in needs:
        who = ", ".join(f"@{p}" for p in n.get("people") or [])
        if who:
            lines.append(f"Waiting on: {who} for {n['kind']}" + (f": {clean_what(n.get('what'))}" if n.get("what") else ""))
    return (body or "").rstrip("\n") + ("\n\n" + "\n".join(lines) if lines else "")


# --------------------------------------------------------------------------- takeover markers

def _author(comment) -> str:
    return str(((comment or {}).get("user") or {}).get("login") or (comment or {}).get("author") or "").lower() \
        if isinstance(comment, dict) else ""


def _time(text) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")) if text else None
    except ValueError:
        return None


def _iso(t: datetime) -> str:
    return t.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def compose_takeover(user: str, prev: str | None, at: datetime, of: str | None = None) -> str:
    if not LOGIN_RX.match(user) or (prev and not LOGIN_RX.match(prev)) or (of and not REF_RX.match(of)):
        raise ValueError("a takeover names logins and item refs only")
    return f"<!-- colab-takeover user={user} from={prev or '-'} at={_iso(at)}" + (f" of={of}" if of else "") + " -->"


def takeovers(comments: list[dict] | None, members: set[str] | None = None, now: datetime | None = None) -> list[dict]:
    """Every takeover marker its own user wrote (by a lab member, when `members` is given), oldest first by the
    comment's own creation time. A marker dated in the future is ignored."""
    now = now or datetime.now(timezone.utc)
    out = []
    for c in comments or []:
        author = _author(c)
        if not author or (members is not None and author not in members):
            continue
        for m in TAKEOVER.finditer(str(c.get("body") or "")):
            if m["user"].lower() != author:
                continue  # a marker naming anyone else is forged
            at = _time(m["at"])
            if not at or at > now + FUTURE_SKEW:
                continue
            created = _time(c.get("created_at")) or at
            out.append({"user": author, "from": "" if m["prev"] == "-" else m["prev"].lower(), "at": m["at"],
                        "of": m["of"] or "", "ended": m["ended"] or "", "comment_id": c.get("id"), "created": created})
    out.sort(key=lambda t: (t["created"], t["at"]))
    return out


def active_takeover(comments: list[dict] | None, members: set[str] | None = None, now: datetime | None = None) -> dict | None:
    """The takeover that governs the item: the newest marker, unless it was ended (then nobody's)."""
    found = takeovers(comments, members, now)
    if not found or found[-1]["ended"]:
        return None
    t = dict(found[-1])
    t.pop("created", None)
    return t


def end_marker(body: str, user: str, at: datetime) -> str:
    """`body` with this user's open takeover markers ended at `at`."""
    def fix(m: re.Match) -> str:
        if m["user"].lower() != user.lower() or m["ended"]:
            return m.group(0)
        return m.group(0)[:-4] + f" ended={_iso(at)} -->"
    return TAKEOVER.sub(fix, body or "")


def accepted_by(comments: list[dict] | None, approvers: set[str], members: set[str] | None) -> list[str]:
    """Who accepted the piece: unedited comments (created_at equals updated_at) by a steward or lead of its space who is
    a member, carrying the accept marker on a line of its own."""
    out = []
    for c in comments or []:
        author = _author(c)
        if not author or author not in approvers or (members is not None and author not in members):
            continue
        if c.get("updated_at") and c.get("created_at") and c["updated_at"] != c["created_at"]:
            continue
        if any(line.strip() == ACCEPT_MARK for line in str(c.get("body") or "").splitlines()):
            out.append(author)
    return sorted(set(out))


def approvers_of(config: dict, space: str) -> set[str]:
    """Stewards and leads of the piece's space."""
    from colab import item_stewards  # noqa: PLC0415
    from colab_policy import space_leads  # noqa: PLC0415
    return set(item_stewards(config, [space])) | set(space_leads(config, space)) if space else set()


# --------------------------------------------------------------------------- one piece, as read now

def piece_view(config: dict, it: dict, comments: list[dict] | None, members: set[str] | None,
               now: datetime | None = None) -> dict | None:
    """A piece as read now: {ref, url, title, space, lead, lead_source, state, taken_over_by, from, accepted_by,
    self_accepted, needs, done, unread}. None when the issue is no piece, or was not opened by a member."""
    import colab_stack as st  # noqa: PLC0415
    from colab import repo_key, repo_spaces  # noqa: PLC0415
    body = str(it.get("body") or "")
    piece = parse_piece(body, config)
    if piece is None:
        return None
    opener = str((it.get("user") or {}).get("login") or "").lower()
    if members is None or opener not in members:
        return None
    org = config["org"]["name"]
    full = str(it.get("repository_url") or "").split("/repos/")[-1] if it.get("repository_url") else str(it.get("repo") or "")
    ref = f"{full}#{it.get('number')}"
    space = piece["space"] or next(iter(sorted(repo_spaces(config).get(repo_key(full, org), []))), "")
    lead, source = piece["lead"], "piece block"
    if not lead:
        sm = st.BLOCK.search(body)
        for line in (sm["body"].splitlines() if sm else []):
            k, _, v = line.partition(":")
            if k.strip() == "lead" and LOGIN_RX.match(v.strip().lstrip("@") or "-"):
                lead, source = v.strip().lstrip("@").lower(), "stack block"
    taken = active_takeover(comments, members, now)
    if taken:
        lead, source = taken["user"], "takeover"
    if lead and members is not None and lead not in members:
        source += " (not an org member: the space's leads stand in)"
    acc = accepted_by(comments, approvers_of(config, space), members)
    closed = str(it.get("state") or "open") != "open"
    return {"ref": ref, "url": it.get("html_url") or "", "title": str(it.get("title") or ""), "space": space,
            "lead": lead, "lead_source": source if lead else "none named",
            "state": "done" if closed else ("accepted" if acc else "proposed"),
            "taken_over_by": taken["user"] if taken and not closed else "", "from": taken["from"] if taken else "",
            "accepted_by": acc, "self_accepted": bool(acc) and set(acc) <= {opener},
            "needs": [{**n, "asked": need_asked(n, config)} for n in piece["needs"]], "done": len(piece["done"]),
            "unread": piece["unread"]}


def state_words(p: dict) -> str:
    if p["state"] == "done":
        return "done"
    words = p["state"]
    if p.get("taken_over_by"):
        words += f", taken over by {p['taken_over_by']}" + (f" from {p['from']}" if p.get("from") else "")
    return words


# --------------------------------------------------------------------------- listing pieces per space

def list_pieces(gh, config: dict, members: set[str] | None, space: str | None = None, budget=None,
                comments_of=None, limit: int = 30, now: datetime | None = None) -> dict:
    """Open pieces in the org, per space: {"pieces": [...], "restricted": {space: n}, "notes": [...]}. Pieces in
    restricted repos are counted per space, never listed (no title, lead or asks). Found by search (a Goal, the `goal`
    or `piece` label, or the word in the body), then filtered by the block: a piece search misses is not listed."""
    import colab  # noqa: PLC0415
    comments_of = comments_of or (lambda path: colab.recent_comments(path))
    org = config["org"]["name"]
    notes: list[str] = []
    seen: dict[str, dict] = {}
    for qual in SEARCH_QUALIFIERS:
        if budget is not None:
            budget.spend()
        q = urllib.parse.quote(f"org:{org} is:issue is:open {qual}")
        try:
            res = gh.get(f"/search/issues?q={q}&per_page=100", conditional=False) or {}
        except (urllib.error.URLError, OSError):
            notes.append(f"the search for {qual} failed; pieces it alone finds are missing")
            continue
        for it in (res.get("items") or []) if isinstance(res, dict) else []:
            if isinstance(it, dict) and PIECE_BLOCK.search(str(it.get("body") or "")):
                full = "/".join(str(it.get("repository_url") or "").split("/")[-2:])
                seen[f"{full}#{it.get('number')}"] = it
    vis: dict[str, str | None] = {}
    out: list[dict] = []
    restricted: dict[str, int] = {}
    for ref, it in sorted(seen.items()):
        full = ref.split("#")[0]
        key = colab.repo_key(full, org)
        if full not in vis:
            try:
                if budget is not None:
                    budget.spend()
                meta = gh.get(f"/repos/{full}", conditional=False) or {}
                vis[full] = str(meta.get("visibility") or ("private" if meta.get("private") else "")) or None
            except (urllib.error.URLError, OSError):
                vis[full] = None
        tier = colab.repo_tier(config, key, vis[full])
        piece = parse_piece(it.get("body"), config) or {}
        sp = piece.get("space") or next(iter(sorted(colab.repo_spaces(config).get(key, []))), "")
        if space and sp != space:
            continue
        if tier == "restricted":
            restricted[sp or "(no space)"] = restricted.get(sp or "(no space)", 0) + 1
            continue
        if len(out) >= limit:
            notes.append(f"listed the first {limit} pieces")
            break
        if budget is not None:
            budget.spend()
        comments = comments_of(f"repos/{full}/issues/{it.get('number')}")
        if comments is None:
            notes.append(f"{ref}: comments unreadable; its acceptance and takeover are unknown")
        view = piece_view(config, {**it, "repo": full}, comments or [], members, now)
        if view:
            view["tier"] = tier
            out.append(view)
    return {"pieces": out, "restricted": restricted, "notes": notes}


def piece_lines(view: dict) -> list[str]:
    """Plain lines per space: each piece with its lead, state and open interaction points."""
    lines: list[str] = []
    by_space: dict[str, list[dict]] = {}
    for p in view["pieces"]:
        by_space.setdefault(p["space"] or "(no space)", []).append(p)
    for sp in sorted(set(by_space) | set(view.get("restricted") or {})):
        lines.append(f"## {sp}")
        for p in by_space.get(sp, []):
            lead = p["lead"] or "no lead (the space's leads stand in)"
            lines.append(f"- {p['ref']}: {p['title']} — lead {lead}; {state_words(p)}; "
                         f"{len(p['needs'])} open interaction point(s) {p['url']}")
            for n in p["needs"]:
                who = ", ".join(n["asked"]) or "nobody resolvable"
                lines.append(f"    - {n['kind']} (asks {who})" + (f": {n['what']}" if n.get("what") else ""))
        if (view.get("restricted") or {}).get(sp):
            lines.append(f"- {view['restricted'][sp]} restricted piece(s) (counts only)")
    lines += [f"Note: {n}" for n in dict.fromkeys(view.get("notes") or [])]
    return lines or ["No pieces found."]


def interaction_asks(pieces: list[dict], login: str, members: set[str] | None) -> list[dict]:
    """Open interaction points that ask `login`, as `unblock` asks: the piece's lead is the one waiting (a `Blocks:`
    ask), never a hand-back of the piece. Members only, and never the lead asking themself."""
    login = login.lower()
    out = []
    for p in pieces:
        if p["state"] == "done":
            continue
        for n in p["needs"]:
            if login not in n["asked"] or login == p["lead"] or (members is not None and login not in members):
                continue
            out.append({"kind": "interaction", "item": p["ref"], "url": p["url"], "title": p["title"],
                        "who": [p["lead"]] if p["lead"] else [], "need": n["kind"], "what": n.get("what") or "",
                        "holds_up": 1, "tier": p.get("tier", "lab")})
            break  # one ask per piece
    return out


# --------------------------------------------------------------------------- the stack a takeover holds

def stack_items(gh, config: dict, ref: str, it: dict, members: set[str] | None) -> tuple[str, list[str], str]:
    """(main item, other open items held with it, branch of the main item's integration or ""). A piece or Goal with a
    ```stack block holds its open stack pieces; a PR in a stack is held with its Goal (planned) or with the other PRs of
    its chain. Anything else is held alone."""
    import colab_stack as st  # noqa: PLC0415
    full = ref.split("#")[0]
    number = int(ref.split("#")[1])
    body = str(it.get("body") or "")
    goals: list[dict] = []
    repo = full
    if "pull_request" not in it:
        m = st.BLOCK.search(body)
        if not m:
            return ref, [], ""
        plan = {}
        for line in m["body"].splitlines():
            k, _, v = line.partition(":")
            if k.strip() in ("repo", "branch") and v.strip():
                plan[k.strip()] = v.strip()
        if not plan.get("repo") or not st.BRANCH.fullmatch(plan.get("branch", "")) or not st.goal_branch_ok(plan["branch"]) \
                or plan["repo"].split("/")[0].lower() != config["org"]["name"].lower():
            return ref, [], ""
        repo = plan["repo"]
        goals = [{"ref": ref, "repo": repo.lower(), "branch": plan["branch"], "url": it.get("html_url") or "",
                  "title": it.get("title") or ""}]
    else:
        goals = st.open_goals(gh, config, members)
    prs = gh.get(f"/repos/{repo}/pulls?state=open&per_page=100", conditional=False) or []
    rows = []
    for p in prs if isinstance(prs, list) else []:
        r = st.pr_refs(p) if isinstance(p, dict) else None
        if r:
            rows.append({"repo": repo, "number": p.get("number"), "url": p.get("html_url") or "", **r})
    groups = st.stack_groups(rows, goals)
    if "pull_request" in it:
        key = groups["of"].get(f"{repo.lower()}#{number}")
        stack = next((s for s in groups["stacks"] if s["key"] == key), None)
        if not stack:
            return ref, [], ""
        if stack.get("goal"):
            return stack["goal"], [f"{repo}#{n}" for n in stack["numbers"]], ""
        nums = stack["numbers"]
        return f"{repo}#{nums[0]}", [f"{repo}#{n}" for n in nums[1:]], ""
    stack = next((s for s in groups["stacks"] if s["key"] == ref), None)
    return ref, [f"{repo}#{n}" for n in (stack or {}).get("numbers") or []], goals[0]["branch"]


# --------------------------------------------------------------------------- local record of takeovers

LOCK_SECONDS = 5.0


def _record_path() -> Path:
    import colab_claims as cc  # noqa: PLC0415
    return cc.registry_dir().parent / "takeovers.json"


@contextlib.contextmanager
def _locked(path: Path, timeout: float = LOCK_SECONDS):
    """An exclusive lock for a read-modify-save of the local takeover record (pick and report can run at once)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    with open(path.with_name(path.name + ".lock"), "a") as fh:
        while True:
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except OSError as e:
                if e.errno not in (errno.EAGAIN, errno.EACCES, errno.EWOULDBLOCK):
                    raise
                if time.monotonic() >= deadline:
                    raise RuntimeError("the local takeover record is busy; try again") from None
                time.sleep(0.05)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def load_record() -> list[dict]:
    """This machine's takeovers: [{item, of, at}], allow-listed when read back."""
    try:
        data = json.loads(_record_path().read_text())
    except (OSError, ValueError):
        return []
    return [{"item": r["item"], "of": r.get("of") if REF_RX.match(str(r.get("of") or "")) else "",
             "at": r.get("at") if re.match(rf"^{ISO}\Z", str(r.get("at") or "")) else ""}
            for r in data if isinstance(r, dict) and REF_RX.match(str(r.get("item") or ""))] if isinstance(data, list) else []


def update_record(add: list[dict] = (), drop: list[str] = ()) -> list[dict]:
    path = _record_path()
    with _locked(path):
        rows = [r for r in load_record() if r["item"] not in set(drop) | {a["item"] for a in add}] + list(add)
        tmp = path.with_name(f"{path.name}.tmp-{os.getpid()}")
        tmp.write_text(json.dumps(rows, indent=1))
        tmp.replace(path)
    return rows
