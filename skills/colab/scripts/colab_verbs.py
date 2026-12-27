"""The verbs people and their agents use for group teamwork (sensein/lab-colab#53): setup, inbox, pick, report, post,
vote, brief. Each is a thin layer over the machinery underneath (unblock, next, leases, knowledge, stacks, the agenda,
the org brief and digest), so nobody needs to know the older commands; they stay as hidden aliases for a release.

An agent always acts for its person, through that person's own GitHub login, and does what the person could do by
hand: every verb writes an ordinary GitHub record (a comment, an assignment, a reaction-equivalent reply, a discussion).
"""
from __future__ import annotations

import contextlib
import io
import json
import re
import sys
from pathlib import Path

ITEM_REF = re.compile(r"^(?:https://github\.com/)?(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)"
                      r"(?:#|/(?P<kind>issues|pull|discussions)/)(?P<n>\d+)$")
M_ASSIGN = """mutation($id: ID!, $users: [ID!]!) { addAssigneesToAssignable(input: {assignableId: $id, assigneeIds: $users}) {
  clientMutationId } }"""
POST_MARK = "<!-- colab-post -->"
M_COMMENT = """mutation($id: ID!, $body: String!) { addComment(input: {subjectId: $id, body: $body}) {
  commentEdge { node { url } } } }"""
Q_USER = """query($login: String!) { user(login: $login) { id } }"""
Q_DISCUSSION = """query($owner: String!, $name: String!, $n: Int!) { repository(owner: $owner, name: $name) {
  discussion(number: $n) { id url category { slug } } } }"""
Q_CATEGORIES = """query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id isPrivate
  discussionCategories(first: 50) { nodes { id slug name } } } }"""
M_DISCUSS = """mutation($repo: ID!, $cat: ID!, $title: String!, $body: String!) { createDiscussion(input: {repositoryId: $repo,
  categoryId: $cat, title: $title, body: $body}) { discussion { number url } } }"""
M_DCOMMENT = """mutation($id: ID!, $body: String!) { addDiscussionComment(input: {discussionId: $id, body: $body}) {
  comment { url } } }"""
KINDS = ("idea", "question", "task", "part", "knowledge", "critical", "agenda")
Q_ISSUE_TYPES = """query($org: String!) { organization(login: $org) { issueTypes(first: 50) { nodes { id name } } } }"""


def parse_ref(ref: str, org: str) -> dict:
    """{owner, repo, n, kind} from owner/repo#n, repo#n or a github.com URL (issues, pull or discussions)."""
    ref = ref.strip()
    if re.fullmatch(r"[A-Za-z0-9_.-]+#\d+", ref):
        ref = f"{org}/{ref}"
    m = ITEM_REF.match(ref)
    if not m:
        raise ValueError(f"need owner/repo#n or a GitHub link, got {ref!r}")
    return {"owner": m["owner"], "repo": m["repo"], "n": int(m["n"]), "kind": m["kind"] or "",
            "full": f"{m['owner']}/{m['repo']}", "ref": f"{m['owner']}/{m['repo']}#{m['n']}"}


def _discussion(gh, ref: dict) -> dict | None:
    d = ((gh.graphql(Q_DISCUSSION, {"owner": ref["owner"], "name": ref["repo"], "n": ref["n"]}) or {}).get("repository") or {}).get("discussion")
    return d or None


def _clean_text(config: dict, text: str, dest: str) -> None:
    """Every post is scanned first (secrets, paths, participant ids, restricted names), and may name nothing from a
    stricter tier than `dest`: a finding stops it."""
    from colab import scan_text  # noqa: PLC0415
    patterns = (config.get("scan") or {}).get("patterns") or {}
    if not patterns:
        raise ValueError("no [scan] patterns in the config, so the text can't be scanned; nothing was posted")
    hits = scan_text(text, patterns)
    if any(hits.values()):
        raise ValueError(f"the scan found something in the text ({ {k: v for k, v in hits.items() if v} }); nothing was posted")
    import colab_order as co  # noqa: PLC0415
    co.keep_names(config, dest, text)


def _comment(gh, config: dict, ref: dict, body: str) -> str:
    """Comment on an issue, PR or discussion, after the scan. A name from a stricter tier than the place is refused."""
    _clean_text(config, body, ref["full"])
    if ref["kind"] == "discussions":
        d = _discussion(gh, ref)
        if not d:
            raise ValueError(f"{ref['ref']} is not a readable discussion")
        res = gh.graphql(M_DCOMMENT, {"id": d["id"], "body": body}) or {}
        return str(((res.get("addDiscussionComment") or {}).get("comment") or {}).get("url") or d["url"])
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    if not it.get("node_id"):
        d = _discussion(gh, ref)  # a bare owner/repo#n can be a discussion too
        if d:
            return _comment(gh, config, {**ref, "kind": "discussions"}, body)
        raise ValueError(f"{ref['ref']} was not found, or this login can't read it")
    res = gh.graphql(M_COMMENT, {"id": it["node_id"], "body": body}) or {}
    node = ((res.get("addComment") or {}).get("commentEdge") or {}).get("node") or {}
    return str(node.get("url") or it.get("html_url") or ref["ref"])


def _place_hold(gh, config: dict, ref: dict, login: str, body: str, before: list[dict]) -> str:
    """Post a hold, then read again: of two taken at the same time the earlier one stands, and the other is given back.
    What cannot be read again is given back too. Returns the comment's url."""
    import colab  # noqa: PLC0415
    import colab_clock as cl  # noqa: PLC0415
    url = _comment(gh, config, ref, body)
    after = colab.recent_comments(f"repos/{ref['full']}/issues/{ref['n']}")
    first = cl.first_taker(before, after, url, body) if after is not None else None
    if after is not None and not first:
        return url
    back = _release(ref, login, url.rpartition("#issuecomment-")[2] if "#issuecomment-" in url else None)
    why = (f"{first} took {ref['ref']} a moment earlier" if first else
           f"{ref['ref']} could not be read again to see whether somebody else took it at the same time")
    raise ValueError(f"not picked: {why}" + ("; your hold was given back" if back else "; your hold could not be given back: run report --handoff on it"))


# --------------------------------------------------------------------------- inbox

def inbox(config: dict, limit: int = 8, space: str | None = None, since: str | None = None, peek: bool = False,
          show_all: bool = False, client=None, login: str | None = None, out=None, err=None) -> int:
    """About one screen: what you own through to merge, what needs you (ranked by who it holds up, as `unblock`), what
    changed since your last look (collapsed by space, repo and item; bots, CI churn and your own activity hidden with a
    count), and what you could pick up. What is shown is marked seen afterwards, unless `peek`. The parts of the org
    are listed once and shared by the first two."""
    from colab import cmd_inbox, cmd_unblock  # noqa: PLC0415
    out, err = out or sys.stdout, err or sys.stderr
    me = (login or __import__("colab").gh_login()).lower()
    try:
        gh = client[1] if client else __import__("colab")._sync_client()[1]
        members = _members(gh, config, None)
        shared = shared_parts(config, gh, members)
        mine = owned_through_merge(config, gh, me, members, shared=shared)
    except Exception as e:  # noqa: BLE001 - this part never breaks the inbox
        shared, mine = None, {"items": [], "notes": [f"what you own was not read ({str(e)[:120]})"]}
    if mine["items"] or mine["notes"]:
        print("## Yours through to merge (taken over or led; never offered to others)", file=out)
        for row in mine["items"]:
            print(f"- {row['line']}", file=out)
        for n in mine["notes"]:
            print(f"- note: {n}", file=out)
        print("", file=out)
    print("## Needs you", file=out)
    rc = cmd_unblock(config, True, True, limit, client=client, login=login, out=out, err=err, seconds=UNBLOCK_SECONDS,
                     record=not peek, parts=shared)
    print("", file=out)
    rc2 = cmd_inbox(config, space=space, since=since, peek=peek, no_sync=True, client=client, login=login, out=out,
                    err=err, view="digest", show_all=show_all, seconds=EVENTS_SECONDS)
    print("\n## You could pick up", file=out)
    picks = _next_picks(config, client=client, err=err)
    shown = [p for p in picks if p.get("claimable")][:3]
    for p in shown:
        print(f"- {p.get('repo')}#{p.get('number')}: {p.get('title', '')} {p.get('url', '')}" + (f" ({p['why']})" if p.get("why") else ""), file=out)
        for d in p.get("check_first") or []:
            print(f"  - check with the coordinator first: {d}", file=out)
        if p.get("access"):
            print(f"  - {p['access']}", file=out)
    if not shown:
        print("- nothing open to agents right now", file=out)
    if shown and not peek:
        import colab_receipts as receipts  # noqa: PLC0415
        import colab_sync as sync  # noqa: PLC0415
        receipts.record(sync, config, me, [f"{p['repo']}#{p['number']}" for p in shown])
    print(f"\n_{__import__('colab_receipts').LIMIT}_", file=out)
    return rc or (rc2 if isinstance(rc2, int) else 0)


UNBLOCK_SECONDS, EVENTS_SECONDS = 30, 30  # the whole inbox stays about a minute, and says what it didn't read
PARTS_CALLS = 60  # the org's parts, listed once per inbox (searches, visibility, comment pages)
OWNED_CALLS = 30  # what you own: your own searches and takeovers, checked now


def shared_parts(config: dict, gh, members: set[str] | None, comments_of=None) -> dict:
    """The org's open parts, listed once for the inbox (unblock's asks and what you own), every call counted."""
    import colab_parts as cp  # noqa: PLC0415
    import colab_sync as sync  # noqa: PLC0415
    budget = sync.Budget(PARTS_CALLS)
    try:
        return cp.list_parts(gh, config, members, budget=budget, comments_of=comments_of or cp.counted_comments(budget))
    except sync.DetailBudget:
        return {"parts": [], "restricted": {}, "notes": ["the call budget ran out listing parts"]}


def owned_through_merge(config: dict, gh, login: str, members: set[str] | None = None, comments_of=None,
                        shared: dict | None = None) -> dict:
    """What `login` owns through to merge: parts they lead or took over (searched by their lead line and their
    assignment, plus any in `shared`), and other items they took over (this machine's record, each checked on GitHub
    now: still open and still theirs). {"items": [{ref, kind, line}], "notes": [...]}."""
    import colab  # noqa: PLC0415
    import colab_parts as cp  # noqa: PLC0415
    import colab_sync as sync  # noqa: PLC0415
    if gh is None:
        gh = colab._sync_client()[1]
    members = _members(gh, config, members)
    budget = sync.Budget(OWNED_CALLS)
    comments_of = comments_of or cp.counted_comments(budget)
    items: list[dict] = []
    notes: list[str] = []
    try:
        view = cp.list_parts(gh, config, members, budget=budget, comments_of=comments_of, limit=20,
                             queries=(f'in:body "lead: {login}"', f"assignee:{login}"))
    except sync.DetailBudget:
        view = {"parts": [], "notes": ["the call budget ran out reading your parts"]}
    notes += view["notes"]
    found = {p["ref"]: p for p in (shared or {}).get("parts") or []}
    found.update({p["ref"]: p for p in view["parts"]})
    seen = set()
    for pc in found.values():
        if pc["lead"] == login and pc["state"] != "done":
            seen.add(pc["ref"])
            how = f"taken over from {pc['from']}" if pc.get("taken_over_by") and pc.get("from") else \
                ("taken over by you" if pc.get("taken_over_by") else "you lead it")
            items.append({"ref": pc["ref"], "kind": "part", "line": f"{pc['ref']}: {pc['title']} — part of {pc['space'] or '?'}, "
                          f"{how}; {pc['state']}; {len(pc['needs'])} open interaction point(s) {pc['url']}"})
    record = cp.load_record()
    for r in record:
        if r["item"] in seen or r["of"]:
            continue  # stack pieces held with a main item are listed under it
        full, _, n = r["item"].partition("#")
        try:
            budget.spend()
            it = gh.get(f"/repos/{full}/issues/{n}", conditional=False) or {}
            if str(it.get("state") or "") != "open":
                continue
            comments = comments_of(f"repos/{full}/issues/{n}") or []
        except (sync.DetailBudget, OSError):
            notes.append("some takeovers were not checked (call budget)")
            break
        taken = cp.active_takeover(comments, members)
        if not taken or taken["user"] != login:
            continue
        held = [x["item"] for x in record if x["of"] == r["item"]]
        items.append({"ref": r["item"], "kind": "takeover", "line": f"{r['item']}: {it.get('title') or ''} — taken over by you"
                      + (f" from {taken['from']}" if taken["from"] else "") + (f", with {', '.join(held)}" if held else "")
                      + f" {it.get('html_url') or ''}"})
    return {"items": items, "notes": notes}


def _next_picks(config: dict, client=None, err=None) -> list[dict]:
    from colab import cmd_next  # noqa: PLC0415
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(io.StringIO()):
            cmd_next(config, None, 10, client=client, err=io.StringIO(), no_sync=True)  # no sync, no second inbox read
        text = buf.getvalue()
        return json.loads(text[text.index("["): text.rindex("]") + 1]) if "[" in text else []
    except (ValueError, OSError, RuntimeError, SystemExit):
        return []


# --------------------------------------------------------------------------- pick and report

def pick(config: dict, item: str | None, gh, login: str, worktree: Path | None = None, hours: float | None = None,
         session: str | None = None, takeover: bool = False, reason: str = "", prev: str | None = None,
         members: set[str] | None = None, override: bool = False, access_ok: bool = False) -> dict:
    """Pick up a task: refuse what may not be claimed (external, flagged), say so on the item with a hold, assign the
    person, and remember it for this session (with the worktree's path) and in this worktree, so the hooks keep the
    hold alive wherever the session runs them. With no item, take the first open task from `inbox`'s list, and only
    when neither this worktree nor this session is already on one (an idle agent takes one task at a time).
    An item on hold, or one this person has no access to, is refused; other doubts come back as `check_first`
    (colab_order). `access_ok`: the person confirmed the access that could not be checked.
    With `takeover`, take the item over to finish it (see `take_over`)."""
    from colab import claimed_item, compose_lease, lease_refusal  # noqa: PLC0415
    import colab_claims as cc  # noqa: PLC0415
    import colab_clock as cl  # noqa: PLC0415
    if takeover:
        if not item:
            raise ValueError("name the item, part or stack to take over")
        return take_over(config, item, gh, login, reason=reason, prev=prev, worktree=worktree, hours=hours,
                         session=session, members=members, override=override, access_ok=access_ok)
    if override:
        raise ValueError("--override goes with --takeover")
    org = config["org"]["name"]
    here = worktree or Path.cwd()
    session = session or cc.session_from_env()
    current = claimed_item(str(here)) or next((c["item"] for c in (cc.load(session)["claims"] if session else [])), None)
    if not item:
        if current:
            raise ValueError(f"this session is already on {current}; report on it first")
        picks = [p for p in _next_picks(config) if p.get("claimable")]
        if not picks:
            raise ValueError("nothing is open to agents in your spaces right now")
        sure = [p for p in picks if not p.get("check_first")]
        if not sure:
            raise ValueError("every open item may be out of date, so none was taken. Check with the coordinator, then name one. "
                             + "; ".join(f"{p['repo']}#{p['number']}: {p['check_first'][0]}" for p in picks[:3]))
        picks = sure
        item = f"{picks[0]['repo']}#{picks[0]['number']}"
    ref = parse_ref(item, org)
    refusal = lease_refusal(config, ref["ref"], acting_for=login)
    if refusal:
        raise ValueError(f"refused: {refusal}")
    freed: list[str] = []
    before: list[dict] = []
    why = claim_blockers(ref, gh, login, members=_members(gh, config, members), config=config, notes=freed, read=before)
    if why:
        raise ValueError(f"not picked: {why}")
    wanted = _still_wanted(config, ref, access_ok)
    if wanted["stop"]:
        raise ValueError(f"not picked: {'; '.join(wanted['stop'])}")
    hours = hours if hours is not None else cl.lease_hours(config)
    body = f"Picking this up ({login}'s agent). I'll report back here.\n\n{compose_lease(login, hours, cl.github_now())}"
    url = _place_hold(gh, config, ref, login, body, before)
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    uid = ((gh.graphql(Q_USER, {"login": login}) or {}).get("user") or {}).get("id")
    if it.get("node_id") and uid:
        gh.graphql(M_ASSIGN, {"id": it["node_id"], "users": [uid]})
    git_dir = _git_dir(here)
    if git_dir:
        (git_dir / "colab-claim").write_text(ref["ref"] + "\n")
    if session:  # the hooks find it from any cwd
        cc.add_claim(session, ref["ref"], here)
    import colab_receipts as receipts  # noqa: PLC0415
    import colab_sync as sync  # noqa: PLC0415
    receipts.record(sync, config, login, [ref["ref"]])
    if (config.get("sync") or {}).get("seen_reaction") and it.get("node_id"):
        receipts.react_eyes(gh, it["node_id"])  # optional: a visible 👀 on GitHub itself
    return {"picked": ref["ref"], "url": url, "hold_hours": hours, "remembered": bool(git_dir or session),
            "session": session, **({"was_held": freed} if freed else {}),
            **{k: wanted[k] for k in ("check_first", "coordinator", "access") if wanted.get(k)}}


def _still_wanted(config: dict, ref: dict, access_ok: bool) -> dict:
    """colab_order.judge for one item, read now, with the space's lead to check with."""
    import colab  # noqa: PLC0415
    import colab_lead as le  # noqa: PLC0415
    import colab_order as co  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415
    r = co.Reader(config, colab._gh_json, datetime.now(timezone.utc))
    full = f"{ref['full']}#{ref['n']}"
    path = f"repos/{ref['full']}/issues/{ref['n']}"
    f = co.facts([full], colab._gh_json).get(full)
    if f is None and isinstance(it := colab._gh_json(["api", path]), dict):  # a pull request
        f = co.from_rest(it)
    got = co.judge(r, full, f, colab.recent_comments(path) or [], access_ok)
    if got["check_first"]:
        got["coordinator"] = next((x for s in r.spaces(ref["full"]) if (x := le.space_lead(config, s))), "")
    return got


def _members(gh, config: dict, members: set[str] | None) -> set[str] | None:
    if members is not None:
        return members
    import colab_sync as sync  # noqa: PLC0415
    try:
        return sync.org_members(gh, config["org"]["name"])
    except (OSError, ValueError, AttributeError):
        return None


def _assignees(it: dict) -> set[str]:
    return {str((a or {}).get("login") or "").lower() for a in it.get("assignees") or [] if isinstance(a, dict)}


def claim_blockers(ref: dict, gh, login: str, members: set[str] | None = None, config: dict | None = None,
                   notes: list[str] | None = None, read: list[dict] | None = None) -> str | None:
    """Why this person may not pick the item now, or None: it is closed, something it depends on is still open, someone
    else holds it and it is not free to take yet (colab_clock.why_not_free: the newest sign, the times in the config),
    someone else took it over to finish it (that lasts until merge or close), or it is a part someone else leads (`next`
    never offers those either). Unreadable comments fail closed (a live hold can't be ruled out). `read` gets the
    comments this was decided on."""
    import colab  # noqa: PLC0415
    import colab_parts as cp  # noqa: PLC0415
    me = login.lower()
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    if not it:
        return f"{ref['ref']} was not found, or this login can't read it"
    if it.get("state") and it.get("state") != "open":
        return f"{ref['ref']} is closed"
    path = f"repos/{ref['full']}/issues/{ref['n']}"
    blockers = colab._gh_json(["api", f"{path}/dependencies/blocked_by"])
    if blockers is None:
        return f"{ref['ref']}'s dependencies couldn't be read"
    if any(isinstance(b, dict) and b.get("state") == "open" for b in blockers):
        return f"{ref['ref']} waits on an open item it depends on"
    comments = colab.recent_comments(path)
    if comments is None:
        return f"{ref['ref']}'s comments couldn't be read, so a live hold can't be ruled out"
    if read is not None:
        read += comments
    # with the member list unknown, only a marker by one of its assignees counts: an outsider can't block picks
    taken = cp.active_takeover(comments, members, assignees=_assignees(it))
    if taken and taken["user"] != me:
        return (f"{taken['user']} took it over to finish it ({taken['at']}); it stays theirs until it is merged or "
                "closed: ask them, or say why you should take it over (pick --takeover --reason)")
    lead = cp.block_lead(it.get("body"), str((it.get("user") or {}).get("login") or ""), members)
    if lead and lead != me and not taken:
        return f"{lead} leads this part: ask them, or take it over to finish it (pick --takeover --reason)"
    import colab_clock as cl  # noqa: PLC0415
    return cl.why_not_free(config or colab.load_config(), ref["ref"], it, comments, me, notes=notes)


def _previous_owner(it: dict, comments: list[dict], part: dict | None, login: str, members: set[str] | None) -> str:
    """Who had the item before: the current takeover's taker, else the latest hold's user (a hold that was
    not released first), else the part's lead, else a PR's author, else its first assignee. Never the taker, and only a
    well-formed login."""
    import colab  # noqa: PLC0415
    import colab_claims as cc  # noqa: PLC0415
    import colab_parts as cp  # noqa: PLC0415
    me = login.lower()
    taken = cp.active_takeover(comments, members, assignees=_assignees(it))
    holds = [m["user"].lower() for c in sorted(comments or [], key=lambda c: not cc.is_released(c.get("body")))
             for m in colab.own_lease_markers(c)]
    cands = ([taken["user"]] if taken else []) + holds[::-1] + ([part["lead"]] if part and part.get("lead") else []) + \
        ([str((it.get("user") or {}).get("login") or "")] if "pull_request" in it else []) + \
        [str((a or {}).get("login") or "") for a in it.get("assignees") or [] if isinstance(a, dict)]
    return next((c.lower() for c in cands if c and c.lower() != me and cp.LOGIN_RX.match(c)), "")


def _branch_of(gh, config: dict, ref: dict, it: dict) -> str:
    """A PR's head branch, when it lives in the item's own repo and is safe to show (refname characters, no scan hit)."""
    if "pull_request" not in it:
        return ""
    import colab_claims as cc  # noqa: PLC0415
    from colab import scan_text  # noqa: PLC0415
    pr = gh.get(f"/repos/{ref['full']}/pulls/{ref['n']}", conditional=False) or {}
    head = pr.get("head") or {}
    branch = str(head.get("ref") or "")
    same = str((head.get("repo") or {}).get("full_name") or "").lower() == ref["full"].lower()
    patterns = (config.get("scan") or {}).get("patterns") or {}
    if not (same and cc.BRANCH_RX.match(branch)) or any(scan_text(branch, patterns).values()):
        return ""
    return branch


def _rewrite_body(gh, ref: dict, change, expected: str | None = None) -> str:
    """Rewrite the item's description with `change(body) -> body`, from a fresh read, and only if it has not changed
    in the meantime: the body is read again just before the write and compared with what `change` saw (and with
    `expected`, when given). Returns "written", "unchanged", or why not ("changed meanwhile", "unreadable", "failed")."""
    import colab  # noqa: PLC0415
    path = f"/repos/{ref['full']}/issues/{ref['n']}"
    try:
        first = gh.get(path, conditional=False) or {}
    except (OSError, ValueError):
        return "unreadable"
    if "body" not in first and not first.get("node_id"):
        return "unreadable"
    body = str(first.get("body") or "")
    if expected is not None and body != expected:
        return "changed meanwhile"
    new = change(body)
    if new == body:
        return "unchanged"
    try:
        again = str((gh.get(path, conditional=False) or {}).get("body") or "")
    except (OSError, ValueError):
        return "unreadable"
    if again != body:
        return "changed meanwhile"
    return "written" if colab._gh_send("PATCH", path.lstrip("/"), {"body": new}) else "failed"


def _stewards_of(config: dict, ref: dict, part: dict | None) -> set[str]:
    import colab  # noqa: PLC0415
    # authority comes from the config: the repo's own spaces; the block's space (editable by anyone who can edit the
    # body) counts only when the repo belongs to no space
    spaces = set(colab.repo_spaces(config).get(colab.repo_key(ref["full"], config["org"]["name"]), []))
    if not spaces and part and part.get("space"):
        spaces.add(part["space"])
    return set(colab.item_stewards(config, sorted(spaces)))


def take_over(config: dict, item: str, gh, login: str, reason: str = "", prev: str | None = None,
              worktree: Path | None = None, hours: float | None = None, session: str | None = None,
              members: set[str] | None = None, override: bool = False, now=None, access_ok: bool = False) -> dict:
    """Take an item, a part or a stack over to finish it. The rule: whoever takes it over finishes it, through to merge
    or close; only named interaction points go back to others.

    Refuses what `pick` refuses at the gate (external, flagged, unscanned), a closed item, unreadable comments, and an
    item whose hold is live for someone else (an active session: ask them), unless a steward of the item's space
    overrides it (`override`, said so in the note). A reason is needed whenever the item was someone else's (detected,
    or named with `prev`, which may not be the taker). A part or Goal holds its open stack pieces with it; a PR in a
    stack holds its Goal (or its chain) and the other pieces. One note on the main item (the rule, the previous owner,
    the branches to stop pushing to, the impact check line) carrying the takeover marker, a separate hold comment that
    the heartbeat renews, and a short "Held as part of" note on each other piece. The taker is assigned everywhere and
    becomes the part's lead (its ```part and ```stack `lead:` lines; nothing else in the body changes). Nothing is
    added to the Project."""
    import colab  # noqa: PLC0415
    import colab_claims as cc  # noqa: PLC0415
    import colab_clock as cl  # noqa: PLC0415
    import colab_parts as cp  # noqa: PLC0415
    import colab_stack as st  # noqa: PLC0415
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    now = now or cl.github_now()
    if now is None:
        raise ValueError("GitHub's time couldn't be read; nothing was taken over: try again")
    org = config["org"]["name"]
    me = login.lower()
    members = _members(gh, config, members)
    if members is None:
        raise ValueError("the org's member list couldn't be read; nothing was taken over")
    if me not in members:
        raise ValueError("only a lab member can take work over")
    named = (prev or "").lstrip("@").lower()
    if named and not cp.LOGIN_RX.match(named):
        raise ValueError("--from takes a GitHub login")
    if named == me:
        raise ValueError("--from names the previous owner, not you")
    ref = parse_ref(item, org)
    if ref["kind"] == "discussions":
        raise ValueError("a discussion carries no hold: take over the issue or PR it leads to")
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    if not it.get("node_id"):
        raise ValueError(f"{ref['ref']} was not found, or this login can't read it")
    main, others, _ = cp.stack_items(gh, config, ref["ref"], it, members)
    targets = [main] + [r for r in others if r.lower() != main.lower()]
    read: dict[str, tuple[dict, dict, list]] = {}
    overridden: list[str] = []
    for t in targets:
        tr = parse_ref(t, org)
        refusal = colab.lease_refusal(config, tr["ref"], acting_for=me)
        if refusal:
            raise ValueError(f"refused ({tr['ref']}): {refusal}")
        ti = it if tr["ref"].lower() == ref["ref"].lower() else \
            (gh.get(f"/repos/{tr['full']}/issues/{tr['n']}", conditional=False) or {})
        if not ti.get("node_id"):
            raise ValueError(f"{tr['ref']} was not found, or this login can't read it")
        if str(ti.get("state") or "open") != "open":
            if tr["ref"] == main:
                raise ValueError(f"{tr['ref']} is closed: there is nothing left to finish")
            continue
        comments = colab.recent_comments(f"repos/{tr['full']}/issues/{tr['n']}")
        if comments is None:
            raise ValueError(f"{tr['ref']}'s comments couldn't be read, so a live hold can't be ruled out")
        busy = [(who, why) for who, why in cl.busy_holds(config, tr["ref"], ti, comments, me, now=now) if who != me]
        if busy:
            if not override:
                raise ValueError(f"{tr['ref']} is not stalled: {busy[0][1]}. Ask them, or wait until it is free (a steward of its "
                                 "space may override with --override --reason)")
            overridden += [who for who, _ in busy]
        read[tr["ref"]] = (tr, ti, comments)
    mref, mit, mcomments = read[main]
    body = str(mit.get("body") or "")
    part = cp.parse_part(body, config)
    if overridden and me not in _stewards_of(config, mref, part):
        raise ValueError("only a steward of the item's space may override a live hold")
    detected = _previous_owner(mit, mcomments, part, me, members)
    before = named or detected
    if (detected or named or overridden) and not reason.strip():
        who = before or overridden[0]
        raise ValueError(f"{mref['ref']} was {who}'s: say why you are taking it over (--reason); {cp.RULE}")
    wanted = _still_wanted(config, mref, access_ok)  # the same access as for picking it up, and no explicit hold
    if wanted["stop"]:
        raise ValueError(f"not taken over: {'; '.join(wanted['stop'])}")
    branches = [b for b in (_branch_of(gh, config, tr, ti) for tr, ti, _ in read.values()) if b]
    hours = hours if hours is not None else cl.lease_hours(config)
    space = cp.governing_space(config, mref["full"], (part or {}).get("space") or "")  # as part_view shows it
    held_with = [r for r in read if r != mref["ref"]]
    pause = (f"Please hold pushes to {', '.join(f'`{b}`' for b in branches)} until this is merged or closed"
             if branches else "Please hold pushes to its branch until this is merged or closed")
    whom = f"@{before}" if before in members else (before or "")
    affects = ", ".join(x for x in (f"{whom} (their branch)" if before else "", f"the {space} space" if space else mref["full"]) if x)
    impact = (f"Affects: {affects} · Risk: low; nothing is merged, closed or force-pushed, and pushes to the branch are "
              f"asked to pause · Blocks or unblocks: unblocks {mref['ref']} · Review: the usual review for each piece")
    why = neutralise_mentions(reason.strip())
    lines = [f"{cp.TAKE_TEXT} ({me}'s agent). {cp.RULE}",
             (f"**Override:** a steward took this over while {', '.join(sorted(set(overridden)))}'s session still held "
              "it." if overridden else ""),
             f"Previous owner: {whom}." if before else "",
             f"Reason: {why}" if why else "",
             f"{pause}; say here if you'd rather finish it yourself." if before or overridden else "",
             f"Held with it: {', '.join(held_with)}." if held_with else "",
             impact]
    note = "\n\n".join(x for x in lines if x) + "\n\n" + cp.compose_takeover(me, before or None, now)
    held = f"Holding it while I finish it ({me}'s agent).\n\n{colab.compose_lease(me, hours, now)}"
    notes = [(mref, note)]
    for r in held_with:
        tr, ti, _ = read[r]
        b = _branch_of(gh, config, tr, ti)
        short = (f"{cp.HELD_TEXT} {me}'s takeover of {mref['ref']}, to finish it"
                 + (f"; please hold pushes to `{b}` until it is merged or closed." if b else ".")
                 + "\n\n" + cp.compose_takeover(me, before or None, now, of=mref["ref"]))
        notes.append((tr, short))
    for tr, text in [(mref, held), *notes]:  # all of them, before the first one is posted
        _clean_text(config, text, tr["full"])
    # the hold the heartbeat renews lives in its own comment, so the takeover note is never edited. It goes first: when
    # somebody else was a moment earlier, there is no note to take back
    hold_url = _place_hold(gh, config, mref, me, held, mcomments)
    urls: dict[str, str] = {}
    for tr, text in notes:
        try:
            urls[tr["ref"]] = _comment(gh, config, tr, text)
        except Exception as e:  # noqa: BLE001 - whatever stopped it, half a takeover must not stay
            raise ValueError(f"not taken over: the note on {tr['ref']} could not be posted ({str(e).removesuffix('; nothing was posted')[:160]}). "
                             + _undo_takeover(gh, config, mref, me, members, now, hold_url, [t for t, _ in notes], urls)) from e
    assigned = True
    try:
        uid = ((gh.graphql(Q_USER, {"login": me}) or {}).get("user") or {}).get("id")
        for tr, ti, _ in read.values():
            if ti.get("node_id") and uid:
                gh.graphql(M_ASSIGN, {"id": ti["node_id"], "users": [uid]})
    except (OSError, ValueError, RuntimeError):  # the notes say who has it: this only shows it
        assigned = False
    lead_update = None
    if part is not None or st.BLOCK.search(body):
        lead_update = _rewrite_body(gh, mref, lambda b: cp.set_lead(b, me), expected=body)
    here = worktree or Path.cwd()
    session = session or cc.session_from_env()
    git_dir = _git_dir(here)
    if git_dir:
        (git_dir / "colab-claim").write_text(mref["ref"] + "\n")
    if session:
        cc.add_claim(session, mref["ref"], here)
    try:
        cp.update_record(add=[{"item": r, "of": "" if r == mref["ref"] else mref["ref"], "at": cp._iso(now)} for r in read])
    except (OSError, RuntimeError):
        pass  # the local record only speeds up `inbox`; GitHub holds the takeover
    import colab_receipts as receipts  # noqa: PLC0415
    import colab_sync as sync  # noqa: PLC0415
    receipts.record(sync, config, me, list(read))
    return {"taken_over": mref["ref"], "held_with": held_with, "from": before, "override": sorted(set(overridden)),
            "urls": urls, "lead": me, "lead_update": lead_update, "assigned": assigned, "branches_paused": branches, "rule": cp.RULE,
            "note": "it stays yours until it is merged or closed; report --handoff needs --reason, and only named "
                    "interaction points (--ask) go back to others",
            **{k: wanted[k] for k in ("check_first", "coordinator", "access") if wanted.get(k)}}


def _undo_takeover(gh, config: dict, ref: dict, me: str, members: set[str], at, hold_url: str, refs: list[dict],
                   urls: dict[str, str]) -> str:
    """After a takeover that failed halfway: end the notes that were posted (also one that arrived although its answer
    was lost) and give the hold back. Returns what happened, in words."""
    import colab  # noqa: PLC0415
    import colab_parts as cp  # noqa: PLC0415
    ended, left = [], []
    for tr in refs:
        try:
            got = cp.active_takeover(colab.recent_comments(f"repos/{tr['full']}/issues/{tr['n']}"), members)
            if tr["ref"] not in urls and not (got and got["user"] == me and got["at"] == cp._iso(at)):
                continue
            _comment(gh, config, tr, f"{cp.END_TEXT} ({me}'s agent): it could not be completed, so nothing changes here.\n\n"
                                     f"{cp.compose_end(me, at)}")
            ended.append(tr["ref"])
        except Exception:  # noqa: BLE001
            if tr["ref"] in urls:
                left.append(tr["ref"])
    try:
        back = _release(ref, me, hold_url.rpartition("#issuecomment-")[2] if "#issuecomment-" in hold_url else None)
    except Exception:  # noqa: BLE001
        back = False
    said = ["your hold was given back" if back else f"your hold on {ref['ref']} could not be given back: run report --handoff on it"]
    said += [f"the note on {', '.join(ended)} was ended with a new comment"] if ended else []
    said += [f"the note on {', '.join(left)} still says that you took it over: run report --handoff --release-lead --reason on it"] if left else []
    return "; ".join(said)


def _release(ref: dict, login: str, comment_id: str | None = None) -> bool:
    """End this person's hold on the item: their own hold comment (the one named, else the newest that was not
    released yet) is edited to expire now (a new marker can't shorten an older, longer one)."""
    import colab  # noqa: PLC0415
    import colab_claims as cc  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415
    path = f"repos/{ref['full']}/issues/{ref['n']}"
    mine = colab._own_comment(path, colab.LEASE, lambda m: m["user"].lower() == login.lower() and not cc.is_released(m.string),
                              author=login, cached_id=comment_id)
    if not mine:
        return False
    at = datetime.now(timezone.utc)
    now = at.replace(microsecond=0).isoformat().replace("+00:00", "Z")
    text = colab.LEASE.sub(f"<!-- colab-lease user={login} until={now} -->", mine["body"])
    text = cc.with_status(text, cc.released_block(at), colab.LEASE)  # readers see released, not stopped
    return bool(colab._gh_send("PATCH", f"repos/{ref['full']}/issues/comments/{mine['id']}", {"body": text}))


def _git_dir(here: Path) -> Path | None:
    import subprocess  # noqa: PLC0415
    try:
        p = subprocess.run(["git", "-C", str(here), "rev-parse", "--absolute-git-dir"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def report(config: dict, item: str | None, text: str, gh, login: str, handoff: bool = False,
           worktree: Path | None = None, session: str | None = None, reason: str = "", asks: list[str] | None = None,
           release_lead: bool = False, members: set[str] | None = None) -> dict:
    """Post the outputs back where the task came from (issue, PR or discussion), and release the hold. `handoff`
    says it isn't finished: what was done, what's next, for whoever picks it up. The session registry drops the item
    and the session's comment says `released` at once.

    On an item you took over, or a part you lead, the rule expects you to finish it: a handoff needs `reason`, the
    item stays yours (the takeover holds until merge or close), and only the interaction points named in `asks`
    (`<kind> <@login|space:name|org/repo>: what`) go back to others, as asks in the item's description. `release_lead`
    (only on what you own, with a handoff and a reason) gives the lead up: the takeover ends with a new comment on the
    item and its stack, and the lead lines are cleared, in the same rewrite of the description as the asks."""
    from colab import claimed_item  # noqa: PLC0415
    import colab_claims as cc  # noqa: PLC0415
    here = worktree or Path.cwd()
    session = session or cc.session_from_env()
    mine = cc.load(session)["claims"] if session else []
    item = item or claimed_item(str(here)) or (mine[0]["item"] if len(mine) == 1 else None)
    if not item:
        raise ValueError("say which item this reports on (nothing is picked up in this session)")
    if not text.strip():
        raise ValueError("give the outputs to report (a file or text)")
    ref = parse_ref(item, config["org"]["name"])
    if release_lead and not handoff:
        raise ValueError("giving the lead up is a handoff: add --handoff and --reason")
    owned = _ownership(config, ref, gh, login, members, strict=handoff) if ref["kind"] != "discussions" else {}
    if release_lead and not owned.get("owned"):
        raise ValueError(f"{ref['ref']} isn't yours to give up: only the person who took it over, or the part's lead, "
                         "can release the lead")
    if handoff and owned.get("owned") and not reason.strip():
        import colab_parts as cp  # noqa: PLC0415
        raise ValueError(f"{ref['ref']} is {owned.get('why') or 'yours to finish'}. {cp.RULE} Say why it can't be "
                         "finished now (--reason); name only what others must do (--ask '<kind> @login: what')")
    needs = _parse_asks(config, asks or [], _members(gh, config, members)) if asks else []
    if owned.get("owned") and handoff:
        lead = "Lead given up (not finished)" if release_lead else f"Handoff (not finished; {login} still owns it)"
    else:
        lead = "Handoff (not finished)" if handoff else "Done"
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    parts = [f"**{lead}** ({login}'s agent):"]
    if reason.strip():
        parts.append(f"Reason: {neutralise_mentions(reason.strip())}")
    parts.append(text.strip())
    if needs:
        import colab_parts as cp  # noqa: PLC0415
        parts.append("Asks (the item stays with its owner; these go back to others):\n" + "\n".join(
            f"- {n['kind']}: waiting on {', '.join(cp.need_asked(n, config)) or 'nobody resolvable'}"
            + (f" ({n['what']})" if n["what"] else "") for n in needs))
    # the marker tells the Security gate this is a tool's post under your login (it may carry others' words), never
    # text only you wrote
    body = "\n\n".join(parts) + f"\n\n{POST_MARK}"
    url = _comment(gh, config, ref, body)
    rewrite = _description(config, ref, gh, needs, release_lead, owned) if (needs or release_lead) else None
    ended = _end_takeovers(config, ref, gh, login) if release_lead else []
    released = ref["kind"] != "discussions" and _release(ref, login)
    git_dir = _git_dir(here)
    if git_dir and (git_dir / "colab-claim").exists() and (git_dir / "colab-claim").read_text().strip() == ref["ref"]:
        (git_dir / "colab-claim").unlink()
    import colab  # noqa: PLC0415
    colab.announce_release(config, ref["ref"])  # every kind, discussions too: the registry and the claim files
    res = {"reported": ref["ref"], "url": url, "handoff": handoff, "hold_released": released}
    if owned.get("owned"):
        res["still_yours"] = not release_lead
        res["owned_because"] = owned.get("why")
    if rewrite is not None:
        res["description"] = rewrite
    if needs:
        res["asks_added"] = rewrite == "written"
    if release_lead:
        res["lead_given_up"] = ended
    return res


def _ownership(config: dict, ref: dict, gh, login: str, members: set[str] | None, strict: bool = True) -> dict:
    """Whether `login` owns the item through to merge: they took it over (an active takeover), or it is a part they
    lead (opened by a member, the lead a member). {owned, why, taken, part}. A plain report (not `strict`) goes ahead
    when the item can't be read; a handoff can't."""
    import colab  # noqa: PLC0415
    import urllib.error  # noqa: PLC0415
    import colab_parts as cp  # noqa: PLC0415
    try:
        it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    except (urllib.error.URLError, OSError, ValueError):
        it = None
    comments = colab.recent_comments(f"repos/{ref['full']}/issues/{ref['n']}") if it is not None else None
    if it is None or comments is None:
        if not strict:
            return {}
        raise ValueError(f"{ref['ref']} couldn't be read, so whether you took it over is unknown; try again")
    members = _members(gh, config, members)
    taken = cp.active_takeover(comments, members, assignees=_assignees(it))
    part = cp.parse_part(it.get("body"), config)
    me = login.lower()
    if taken and taken["user"] == me:
        return {"owned": True, "why": f"yours: you took it over to finish it ({taken['at']})", "taken": taken, "part": part}
    if not taken and cp.block_lead(it.get("body"), str((it.get("user") or {}).get("login") or ""), members) == me:
        return {"owned": True, "why": "a part you lead", "taken": None, "part": part}
    return {"owned": False, "taken": taken, "part": part}


def _parse_asks(config: dict, asks: list[str], members: set[str] | None) -> list[dict]:
    """`--ask '<kind> <target>: what'` into interaction points. Targets: @login (a lab member), space:<declared space>
    (its leads) or <org>/<repo> (the leads of its spaces); asks never go outside the lab."""
    import colab_parts as cp  # noqa: PLC0415
    out = []
    for a in asks:
        n = cp.parse_need(f"needs: {a}", config)
        if n is None:
            raise ValueError(f"--ask takes '<kind> <@login|space:name|{config['org']['name']}/repo>: what' with kind one of "
                             f"{', '.join(cp.NEED_KINDS)}; got {a[:80]!r}")
        if members is None or any(p not in members for p in n["people"]):
            raise ValueError("--ask names lab members only (or the member list couldn't be read)")
        if not cp.need_asked(n, config):
            raise ValueError(f"--ask {a[:60]!r} reaches nobody: the space or repo has no leads")
        out.append(n)
    return out


def _description(config: dict, ref: dict, gh, needs: list[dict], clear_lead: bool, owned: dict) -> str:
    """One rewrite of the description from a fresh read: the asks added (a part's block, else `Waiting on:` lines) and,
    when the lead is given up, the lead lines cleared. Aborted if the body changes meanwhile."""
    import colab_parts as cp  # noqa: PLC0415
    import colab_stack as st  # noqa: PLC0415

    def change(body: str) -> str:
        new = cp.add_needs(body, needs) if needs else body
        if clear_lead and (cp.PART_BLOCK.search(new) or st.BLOCK.search(new)):
            new = cp.set_lead(new, "")
        return new
    return _rewrite_body(gh, ref, change)


def _end_takeovers(config: dict, ref: dict, gh, login: str) -> list[str]:
    """End this person's takeover on the item and on what it held with it (its stack, and this machine's record): a new
    comment, "Takeover ended", on each item where it is still theirs. Returns the items ended."""
    from datetime import datetime, timezone  # noqa: PLC0415
    import colab  # noqa: PLC0415
    import colab_parts as cp  # noqa: PLC0415
    now = datetime.now(timezone.utc)
    org = config["org"]["name"]
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    members = _members(gh, config, None)
    try:
        main, others, _ = cp.stack_items(gh, config, ref["ref"], it, members)
    except (ValueError, OSError):
        main, others = ref["ref"], []
    local = [r["item"] for r in cp.load_record() if r["item"] == ref["ref"] or r["of"] in (ref["ref"], main)]
    ended = []
    for r in dict.fromkeys([ref["ref"], main, *others, *local]):
        tr = parse_ref(r, org)
        comments = colab.recent_comments(f"repos/{tr['full']}/issues/{tr['n']}") or []
        ti = it if tr["ref"] == ref["ref"] else (gh.get(f"/repos/{tr['full']}/issues/{tr['n']}", conditional=False) or {})
        taken = cp.active_takeover(comments, members, assignees=_assignees(ti))
        if not taken or taken["user"] != login.lower():
            continue
        _comment(gh, config, tr, f"{cp.END_TEXT} ({login}'s agent): the lead is given up; the space's leads stand in "
                                 f"until a steward names one.\n\n{cp.compose_end(login.lower(), now)}")
        ended.append(tr["ref"])
    try:
        cp.update_record(drop=ended)
    except (OSError, RuntimeError):
        pass
    return ended


# --------------------------------------------------------------------------- post

def post(config: dict, kind: str, title: str, text: str, gh, login: str, repo: str | None = None,
         space: str | None = None, members: set[str] | None = None, yes: bool = False, lead: str | None = None,
         needs: list[str] | None = None) -> dict:
    """Something new for the group, in the right place: an idea (Ideas discussion), a question (Q&A discussion), a
    task (an issue), a knowledge finding (`text` is the node JSON; it goes to its space's home or the lab's Knowledge
    discussions), a critical P0 (an issue that @mentions the leads; shown first, posted with `yes`), or an item for the
    next lab review (`agenda`). Ideas, questions and tasks go to `repo` when given, else the meta repo.

    A `part` is an issue (type Goal when the org has it, else labelled `part`) holding a ```part block: its space, its one lead (`lead`,
    default you) and its interaction points (`needs`: '<kind> @login|space:<name>|<org>/<repo>: what'). It is Proposed
    until a steward or lead of the space accepts it (`vote <part> accept`)."""
    import colab_knowledge as kn  # noqa: PLC0415
    if kind not in KINDS:
        raise ValueError(f"kind must be one of {', '.join(KINDS)}")
    org = config["org"]["name"]
    full = repo if repo and "/" in repo else f"{org}/{repo or config['org']['meta_repo']}"
    if kind == "knowledge":
        node = json.loads(text)
        if not isinstance(node, dict):
            raise ValueError("a knowledge finding is one JSON object")
        node.setdefault("recommend", "project" if node.get("space") else "lab")
        res = kn.capture(node, config, login, gh)
        if not res["check"]["ok"]:
            # The capture check doesn't know where it will live; surfacing re-checks in place.
            pass
        return {"knowledge": kn.surface(gh, config, login, res["id"], members)}
    if kind == "agenda":
        return kn.agenda_add(gh, config, login, title, text, members)
    if kind == "critical":
        from colab import cmd_critical  # noqa: PLC0415
        if not space:
            raise ValueError("a critical issue names its space (--space)")
        out = io.StringIO()
        rc = cmd_critical(config, space, title, text, repo, False, yes, client=(None, gh), out=out, err=out)
        return {"critical": out.getvalue()[-1500:], "posted": bool(yes and rc == 0)}
    block = ""
    if kind == "part":
        import colab_parts as cp  # noqa: PLC0415
        if not space or space not in (config.get("spaces") or {}):
            raise ValueError("a part names its space (--space, one of [spaces])")
        who = (lead or login).lstrip("@").lower()
        if members is None or who not in members:
            raise ValueError("a part's lead is one lab member (or the member list couldn't be read)")
        points = []
        for n in needs or []:
            pt = cp.parse_need(f"needs: {n}", config)
            if pt is None:
                raise ValueError(f"--need takes '<kind> <@login|space:name|{config['org']['name']}/repo>: what', kind one of "
                                 f"{', '.join(cp.NEED_KINDS)}; got {n[:80]!r}")
            if any(x not in members for x in pt["people"]):
                raise ValueError("an interaction point names lab members only")
            points.append(pt)
        block = cp.compose_block(space, who, points)
    _clean_text(config, title + "\n" + text + "\n" + block, full)
    from colab import is_external, repo_key  # noqa: PLC0415
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    if is_external(repo_key(full, org)):
        raise ValueError(f"{full} is outside {org}: external repos are read-only here")
    vis = (gh.get(f"/repos/{full}", conditional=False) or {})
    if vis.get("private") is not True and vis.get("visibility") not in ("private", "internal") and not yes:
        raise ValueError(f"{full} is public (or couldn't be read): confirm with --yes that this may be posted publicly")
    text, title = neutralise_mentions(text), neutralise_mentions(title)
    if kind == "part":  # the block goes in after the mentions are neutralised: mentions in a code block never notify
        text = (f"{text.rstrip()}\n\n{block}\n\nProposed part: waiting for a steward or lead of `{space}` to accept it. "
                f"One lead carries it end to end; the `needs:` lines are where it waits on others.")
    text = f"{text.rstrip()}\n\n{POST_MARK}"  # a tool's post: the Security gate never treats it as only your words
    if kind in ("task", "part"):
        res = gh.graphql("""query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id } }""",
                         {"owner": full.split("/")[0], "name": full.split("/")[1]}) or {}
        rid = (res.get("repository") or {}).get("id")
        if not rid:
            raise ValueError(f"{full} was not found, or this login can't read it")
        goal_type = _goal_type(gh, config) if kind == "part" else None
        if goal_type:
            made = gh.graphql("""mutation($repo: ID!, $title: String!, $body: String!, $type: ID!) { createIssue(input: {
              repositoryId: $repo, title: $title, body: $body, issueTypeId: $type}) { issue { number url } } }""",
                              {"repo": rid, "title": title, "body": text, "type": goal_type}) or {}
        else:
            made = gh.graphql("""mutation($repo: ID!, $title: String!, $body: String!) { createIssue(input: {repositoryId: $repo,
              title: $title, body: $body}) { issue { number url } } }""", {"repo": rid, "title": title, "body": text}) or {}
        issue = ((made.get("createIssue") or {}).get("issue") or {})
        if kind == "part":
            labelled = False
            if not goal_type and issue.get("number"):  # labels are created on first use
                import colab  # noqa: PLC0415
                labelled = bool(colab._gh_send("POST", f"repos/{full}/issues/{issue['number']}/labels", {"labels": ["part"]}))
            return {"part": issue, "state": "proposed", "goal_type": bool(goal_type), "labelled": labelled,
                    "note": "proposed until a steward or lead of the space accepts it" +
                            ("" if goal_type or labelled else "; neither the Goal type nor the `part` label could be set, "
                                                             "so add the label by hand to have it listed")}
        return {"task": issue}
    slug = {"idea": "ideas", "question": "q-a"}[kind]
    r = (gh.graphql(Q_CATEGORIES, {"owner": full.split("/")[0], "name": full.split("/")[1]}) or {}).get("repository") or {}
    cat = next((c["id"] for c in (r.get("discussionCategories") or {}).get("nodes") or [] if c.get("slug") == slug), None)
    if not r.get("id") or not cat:
        raise ValueError(f"{full} has no {slug!r} discussion category: ask an admin to add one at "
                         f"https://github.com/{full}/discussions/categories/new")
    made = gh.graphql(M_DISCUSS, {"repo": r["id"], "cat": cat, "title": title, "body": text}) or {}
    return {kind: ((made.get("createDiscussion") or {}).get("discussion") or {})}


def _goal_type(gh, config: dict) -> str | None:
    """The org's Goal issue type id, or None (no such type, or it can't be read)."""
    try:
        res = gh.graphql(Q_ISSUE_TYPES, {"org": config["org"]["name"]}) or {}
    except (OSError, ValueError, RuntimeError):
        return None
    nodes = (((res.get("organization") or {}).get("issueTypes") or {}).get("nodes") or []) if isinstance(res, dict) else []
    return next((str(n["id"]) for n in nodes if isinstance(n, dict) and str(n.get("name") or "").lower() == "goal" and n.get("id")), None)


# --------------------------------------------------------------------------- vote

def vote(config: dict, target: str, verdict: str, reason: str, gh, login: str, members: set[str] | None = None,
         sha: str | None = None) -> dict:
    """A vote on a knowledge finding (accept, reject, or fast-path for a space lead) or a review of a stack piece (pass
    or changes, for the commit `sha` you checked). Reactions in the browser count the same way."""
    import colab_knowledge as kn  # noqa: PLC0415
    import colab_stack as st  # noqa: PLC0415
    org = config["org"]["name"]
    ref = parse_ref(target, org)
    if verdict in ("pass", "changes"):
        pr = gh.get(f"/repos/{ref['full']}/pulls/{ref['n']}", conditional=False) or {}
        if not pr.get("node_id"):
            raise ValueError(f"{ref['ref']} is not a readable PR")
        head, base = str((pr.get("head") or {}).get("sha") or ""), str((pr.get("base") or {}).get("ref") or "")
        if not sha or len(sha) < 7 or not head.startswith(sha.lower()):
            raise ValueError(f"name the commit you reviewed (--sha); the PR's head is now {head[:10]}")
        if members is None:
            raise ValueError("the org's member list couldn't be read; nothing was posted")
        if login not in members:
            raise ValueError("only a lab member's piece review counts")
        import colab_claims as cc  # noqa: PLC0415
        body = st.review_body(verdict, head, reason, cc.session_from_env() or None, base)
        _clean_text(config, body, ref["full"])
        gh.graphql(st.M_COMMENT, {"id": pr["node_id"], "body": body})
        return {"voted": ref["ref"], "verdict": verdict}
    if verdict == "accept" and ref["kind"] != "discussions":
        accepted = _accept_part(config, ref, reason, gh, login, members)
        if accepted is not None:
            return accepted
    kv = {"accept": "accept", "reject": "reject", "fast-path": "admit-fast-path"}.get(verdict)
    if not kv:
        raise ValueError("verdict is accept, reject or fast-path (knowledge), or pass or changes (a stack piece)")
    if members is None:
        raise ValueError("the org's member list couldn't be read; nothing was posted")
    lab = "/".join(kn.where(config)).lower()
    space = None
    if ref["full"].lower() != lab:  # a project's own knowledge repo: find its space
        for s in (config.get("spaces") or {}):
            try:
                if str(kn.home_repo(gh, config, s).get("repo") or "").lower() == ref["full"].lower():
                    space = s
                    break
            except ValueError:
                continue  # an unreadable repo in another space doesn't stop this vote
        if space is None:
            raise ValueError(f"{ref['full']} isn't a knowledge home of any space")
    return kn.review(gh, config, login, ref["n"], kv, reason, members, space)


def _accept_part(config: dict, ref: dict, reason: str, gh, login: str, members: set[str] | None) -> dict | None:
    """Accept a proposed part, as a steward or lead of its space (agents propose, people accept): one unedited reply
    ending in the accept marker. None when the item is not a part (the vote is then a knowledge vote)."""
    import colab_parts as cp  # noqa: PLC0415
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    if "pull_request" in it or not it.get("node_id"):
        return None
    part = cp.parse_part(it.get("body"), config)
    if part is None:
        return None
    if members is None or login.lower() not in members:
        raise ValueError("only a lab member accepts a part (or the member list couldn't be read)")
    opener = str((it.get("user") or {}).get("login") or "").lower()
    if opener not in members:
        raise ValueError("a part must be opened by a lab member")
    space = cp.governing_space(config, ref["full"], part["space"])
    if login.lower() not in cp.approvers_of(config, space):
        raise ValueError(f"a steward or lead of {space or 'its space'} accepts a part (agents propose, people accept)")
    body = (f"Accepted as a part of `{space}`" + (f", led by {part['lead']}" if part["lead"] else "") + f" ({login}). "
            f"Reason: {neutralise_mentions(reason.strip())}\n\n{cp.ACCEPT_MARK}")
    url = _comment(gh, config, ref, body)
    return {"accepted": ref["ref"], "space": space, "lead": part["lead"], "url": url,
            "self_accepted": login.lower() == opener}

