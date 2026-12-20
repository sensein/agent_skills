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
M_COMMENT = """mutation($id: ID!, $body: String!) { addComment(input: {subjectId: $id, body: $body}) { clientMutationId } }"""
Q_USER = """query($login: String!) { user(login: $login) { id } }"""
Q_DISCUSSION = """query($owner: String!, $name: String!, $n: Int!) { repository(owner: $owner, name: $name) {
  discussion(number: $n) { id url category { slug } } } }"""
Q_CATEGORIES = """query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id isPrivate
  discussionCategories(first: 50) { nodes { id slug name } } } }"""
M_DISCUSS = """mutation($repo: ID!, $cat: ID!, $title: String!, $body: String!) { createDiscussion(input: {repositoryId: $repo,
  categoryId: $cat, title: $title, body: $body}) { discussion { number url } } }"""
M_DCOMMENT = """mutation($id: ID!, $body: String!) { addDiscussionComment(input: {discussionId: $id, body: $body}) {
  comment { url } } }"""
KINDS = ("idea", "question", "task", "piece", "knowledge", "critical", "agenda")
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


def _clean_text(config: dict, text: str) -> None:
    """Every post is scanned first (secrets, paths, participant ids, restricted names): a finding stops it."""
    from colab import scan_text  # noqa: PLC0415
    patterns = (config.get("scan") or {}).get("patterns") or {}
    if not patterns:
        raise ValueError("no [scan] patterns in the config, so the text can't be scanned; nothing was posted")
    hits = scan_text(text, patterns)
    if any(hits.values()):
        raise ValueError(f"the scan found something in the text ({ {k: v for k, v in hits.items() if v} }); nothing was posted")


def _comment(gh, config: dict, ref: dict, body: str) -> str:
    """Comment on an issue, PR or discussion, after the scan."""
    _clean_text(config, body)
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
    gh.graphql(M_COMMENT, {"id": it["node_id"], "body": body})
    return str(it.get("html_url") or ref["ref"])


# --------------------------------------------------------------------------- inbox

def inbox(config: dict, limit: int = 8, space: str | None = None, since: str | None = None, peek: bool = False,
          show_all: bool = False, client=None, login: str | None = None, out=None, err=None) -> int:
    """About one screen: what needs you (ranked by who it holds up, as `unblock`), what changed since your last look
    (collapsed by space, repo and item; bots, CI churn and your own activity hidden with a count), and what you could
    pick up. What is shown is marked seen afterwards, unless `peek`."""
    from colab import cmd_inbox, cmd_unblock  # noqa: PLC0415
    out, err = out or sys.stdout, err or sys.stderr
    print("## Needs you", file=out)
    rc = cmd_unblock(config, True, True, limit, client=client, login=login, out=out, err=err, seconds=UNBLOCK_SECONDS,
                     record=not peek)
    print("", file=out)
    try:
        mine = owned_through_merge(config, client[1] if client else None, (login or __import__("colab").gh_login()).lower())
    except Exception as e:  # noqa: BLE001 - this part never breaks the inbox
        mine = {"items": [], "notes": [f"what you own was not read ({str(e)[:120]})"]}
    if mine["items"] or mine["notes"]:
        print("## Yours through to merge (taken over or led; never offered to others)", file=out)
        for row in mine["items"]:
            print(f"- {row['line']}", file=out)
        for n in mine["notes"]:
            print(f"- note: {n}", file=out)
        print("", file=out)
    rc2 = cmd_inbox(config, space=space, since=since, peek=peek, no_sync=True, client=client, login=login, out=out,
                    err=err, view="digest", show_all=show_all, seconds=EVENTS_SECONDS)
    print("\n## You could pick up", file=out)
    picks = _next_picks(config, client=client, err=err)
    shown = [p for p in picks if p.get("claimable")][:3]
    for p in shown:
        print(f"- {p.get('repo')}#{p.get('number')}: {p.get('title', '')} {p.get('url', '')}", file=out)
    if not shown:
        print("- nothing open to agents right now", file=out)
    if shown and not peek:
        import colab_receipts as receipts  # noqa: PLC0415
        import colab_sync as sync  # noqa: PLC0415
        from colab import gh_login  # noqa: PLC0415
        receipts.record(sync, config, (login or gh_login()).lower(), [f"{p['repo']}#{p['number']}" for p in shown])
    print(f"\n_{__import__('colab_receipts').LIMIT}_", file=out)
    return rc or (rc2 if isinstance(rc2, int) else 0)


UNBLOCK_SECONDS, EVENTS_SECONDS = 30, 30
OWNED_CALLS = 40  # the "yours through to merge" part reads at most this many calls


def owned_through_merge(config: dict, gh, login: str, members: set[str] | None = None, comments_of=None) -> dict:
    """What `login` owns through to merge: pieces they lead (found by search) and items they took over (this machine's
    record, each checked on GitHub now: still open and still theirs). {"items": [{ref, kind, line}], "notes": [...]}."""
    import colab  # noqa: PLC0415
    import colab_pieces as cp  # noqa: PLC0415
    import colab_sync as sync  # noqa: PLC0415
    if gh is None:
        gh = colab._sync_client()[1]
    comments_of = comments_of or (lambda path: colab.recent_comments(path))
    members = _members(gh, config, members)
    budget = sync.Budget(OWNED_CALLS)
    items: list[dict] = []
    notes: list[str] = []
    try:
        view = cp.list_pieces(gh, config, members, budget=budget, comments_of=comments_of, limit=15)
    except sync.DetailBudget:
        view = {"pieces": [], "notes": ["the call budget ran out listing pieces"]}
    notes += view["notes"]
    seen = set()
    for pc in view["pieces"]:
        if pc["lead"] == login and pc["state"] != "done":
            seen.add(pc["ref"])
            how = f"taken over from {pc['from']}" if pc.get("taken_over_by") and pc.get("from") else "you lead it"
            items.append({"ref": pc["ref"], "kind": "piece", "line": f"{pc['ref']}: {pc['title']} — piece of {pc['space'] or '?'}, "
                          f"{how}; {pc['state']}; {len(pc['needs'])} open interaction point(s) {pc['url']}"})
    for r in cp.load_record():
        if r["item"] in seen or r["of"]:
            continue  # pieces held with a main item are listed under it
        full, _, n = r["item"].partition("#")
        try:
            budget.spend(2)
            it = gh.get(f"/repos/{full}/issues/{n}", conditional=False) or {}
        except (sync.DetailBudget, OSError):
            notes.append("some takeovers were not checked (call budget)")
            break
        if str(it.get("state") or "") != "open":
            continue
        taken = cp.active_takeover(comments_of(f"repos/{full}/issues/{n}") or [], members)
        if not taken or taken["user"] != login:
            continue
        held = [x["item"] for x in cp.load_record() if x["of"] == r["item"]]
        items.append({"ref": r["item"], "kind": "takeover", "line": f"{r['item']}: {it.get('title') or ''} — taken over by you"
                      + (f" from {taken['from']}" if taken["from"] else "") + (f", with {', '.join(held)}" if held else "")
                      + f" {it.get('html_url') or ''}"})
    return {"items": items, "notes": notes}  # the whole inbox stays about a minute, and says what it didn't read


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
         members: set[str] | None = None) -> dict:
    """Pick up a task: refuse what may not be claimed (external, flagged), say so on the item with a hold, assign the
    person, and remember it for this session (with the worktree's path) and in this worktree, so the hooks keep the
    hold alive wherever the session runs them. With no item, take the first open task from `inbox`'s list, and only
    when neither this worktree nor this session is already on one (an idle agent takes one task at a time).
    With `takeover`, take the item over to finish it (see `take_over`)."""
    from colab import claimed_item, compose_lease, lease_refusal  # noqa: PLC0415
    import colab_claims as cc  # noqa: PLC0415
    if takeover:
        if not item:
            raise ValueError("name the item, piece or stack to take over")
        return take_over(config, item, gh, login, reason=reason, prev=prev, worktree=worktree, hours=hours,
                         session=session, members=members)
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
        item = f"{picks[0]['repo']}#{picks[0]['number']}"
    ref = parse_ref(item, org)
    refusal = lease_refusal(config, ref["ref"], acting_for=login)
    if refusal:
        raise ValueError(f"refused: {refusal}")
    why = claim_blockers(ref, gh, login, members=_members(gh, config, members))
    if why:
        raise ValueError(f"not picked: {why}")
    hours = hours if hours is not None else float((config.get("sessions") or {}).get("lease_minutes", 45)) / 60
    body = f"Picking this up ({login}'s agent). I'll report back here.\n\n{compose_lease(login, hours)}"
    url = _comment(gh, config, ref, body)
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
            "session": session}


def _members(gh, config: dict, members: set[str] | None) -> set[str] | None:
    if members is not None:
        return members
    import colab_sync as sync  # noqa: PLC0415
    try:
        return sync.org_members(gh, config["org"]["name"])
    except (OSError, ValueError, AttributeError):
        return None


def claim_blockers(ref: dict, gh, login: str, members: set[str] | None = None) -> str | None:
    """Why this person may not pick the item now, or None: it is closed, something it depends on is still open, someone
    else holds it, or someone else took it over to finish it (that lasts until merge or close). Unreadable comments
    fail closed (a live hold can't be ruled out)."""
    import colab  # noqa: PLC0415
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
    import colab_pieces as cp  # noqa: PLC0415
    taken = cp.active_takeover(comments, members)
    if taken and taken["user"] != login.lower():
        return (f"{taken['user']} took it over to finish it ({taken['at']}); it stays theirs until it is merged or "
                "closed: ask them, or say why you should take it over (pick --takeover --reason)")
    if members is None and any(t["user"] != login.lower() and not t["ended"] for t in cp.takeovers(comments)[-1:]):
        return "the org's member list couldn't be read, so a takeover on it can't be checked"
    held = colab.live_lease(comments)
    if held and held["user"].lower() != login.lower():
        return f"{held['user']}'s agent holds it until {held['until']:%Y-%m-%d %H:%M} UTC"
    if held:
        return f"you already hold it (until {held['until']:%Y-%m-%d %H:%M} UTC); report on it, or keep working"
    return None


def _previous_owner(it: dict, comments: list[dict], piece: dict | None, login: str, members: set[str] | None) -> str:
    """Who had the item before: the current takeover's taker, else the latest hold's user, else the piece's lead, else
    a PR's author, else its first assignee. Never the taker, and only a well-formed login."""
    import colab  # noqa: PLC0415
    import colab_pieces as cp  # noqa: PLC0415
    me = login.lower()
    found = cp.takeovers(comments, members)
    holds = [m["user"].lower() for c in comments or [] for m in colab.own_lease_markers(c)]
    cands = ([found[-1]["user"]] if found and not found[-1]["ended"] else []) + holds[::-1] + \
        ([piece["lead"]] if piece and piece.get("lead") else []) + \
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


def take_over(config: dict, item: str, gh, login: str, reason: str = "", prev: str | None = None,
              worktree: Path | None = None, hours: float | None = None, session: str | None = None,
              members: set[str] | None = None, now=None) -> dict:
    """Take an item, a piece or a stack over to finish it. The rule: whoever takes it over finishes it, through to merge
    or close; only named interaction points go back to others.

    Refuses what `pick` refuses at the gate (external, flagged, unscanned), a closed item, unreadable comments, and an
    item whose hold is live for someone else (an active session: ask them). Taking over from a previous owner needs a
    reason. A piece or Goal holds its open stack pieces with it; a PR in a stack holds its Goal (or its chain) and the
    other pieces. One note on the main item (the impact check line, the previous owner, the branches to stop pushing
    to); a short hold on each other piece. Each carries a takeover marker and a lease marker; the taker is assigned
    everywhere and becomes the lead of the piece (its ```piece and ```stack `lead:` lines)."""
    from datetime import datetime, timezone  # noqa: PLC0415
    import colab  # noqa: PLC0415
    import colab_claims as cc  # noqa: PLC0415
    import colab_pieces as cp  # noqa: PLC0415
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    now = now or datetime.now(timezone.utc)
    org = config["org"]["name"]
    me = login.lower()
    members = _members(gh, config, members)
    if members is None:
        raise ValueError("the org's member list couldn't be read; nothing was taken over")
    if me not in members:
        raise ValueError("only a lab member can take work over")
    ref = parse_ref(item, org)
    if ref["kind"] == "discussions":
        raise ValueError("a discussion carries no hold: take over the issue or PR it leads to")
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    if not it.get("node_id"):
        raise ValueError(f"{ref['ref']} was not found, or this login can't read it")
    main, others, _ = cp.stack_items(gh, config, ref["ref"], it, members)
    targets = [main] + [r for r in others if r.lower() != main.lower()]
    read: dict[str, tuple[dict, dict, list]] = {}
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
        held = colab.live_lease(comments)
        if held and held["user"].lower() != me:
            raise ValueError(f"{held['user']}'s session holds {tr['ref']} until {held['until']:%Y-%m-%d %H:%M} UTC: it is "
                             "not stalled. Ask them, or wait until the hold lapses")
        read[tr["ref"]] = (tr, ti, comments)
    mref, mit, mcomments = read[main] if main in read else read[next(iter(read))]
    piece = cp.parse_piece(mit.get("body"), config)
    before = (prev or "").lstrip("@").lower() or _previous_owner(mit, mcomments, piece, me, members)
    if before and not cp.LOGIN_RX.match(before):
        raise ValueError("--from takes a GitHub login")
    if before == me:
        before = ""
    if before and not reason.strip():
        raise ValueError(f"{mref['ref']} was {before}'s: say why you are taking it over (--reason); {cp.RULE}")
    branches = [b for b in (_branch_of(gh, config, tr, ti) for tr, ti, _ in read.values()) if b]
    hours = hours if hours is not None else float((config.get("sessions") or {}).get("lease_minutes", 45)) / 60
    space = (piece or {}).get("space") or next(iter(colab.repo_spaces(config).get(colab.repo_key(mref["full"], org), [])), "")
    held_with = [r for r in read if r != mref["ref"]]
    pause = (f"Please hold pushes to {', '.join(f'`{b}`' for b in branches)} until this is merged or closed"
             if branches else "Please hold pushes to its branch until this is merged or closed")
    whom = f"@{before}" if before in members else (before or "")
    affects = ", ".join(x for x in (f"{whom} (their branch)" if before else "", f"the {space} space" if space else mref["full"]) if x)
    impact = (f"Affects: {affects} · Risk: low; nothing is merged, closed or force-pushed, and pushes to the branch are "
              f"asked to pause · Blocks or unblocks: unblocks {mref['ref']} · Review: the usual review for each piece")
    lines = [f"**Taking over to finish** ({me}'s agent). {cp.RULE}",
             f"Previous owner: {whom}. Reason: {neutralise_mentions(reason.strip())}" if before
             else (f"Reason: {neutralise_mentions(reason.strip())}" if reason.strip() else ""),
             f"{pause}; say here if you'd rather finish it yourself." if before else "",
             f"Held with it: {', '.join(held_with)}." if held_with else "",
             impact]
    note = "\n\n".join(x for x in lines if x) + "\n\n" + cp.compose_takeover(me, before or None, now) + "\n\n" + \
        colab.compose_lease(me, hours, now)
    urls = {mref["ref"]: _comment(gh, config, mref, note)}
    for r in held_with:
        tr, ti, _ = read[r]
        b = _branch_of(gh, config, tr, ti)
        short = (f"Held as part of {me}'s takeover of {mref['ref']}, to finish it"
                 + (f"; please hold pushes to `{b}` until it is merged or closed." if b else ".")
                 + "\n\n" + cp.compose_takeover(me, before or None, now, of=mref["ref"]) + "\n\n"
                 + colab.compose_lease(me, hours, now))
        urls[r] = _comment(gh, config, tr, short)
    uid = ((gh.graphql(Q_USER, {"login": me}) or {}).get("user") or {}).get("id")
    for tr, ti, _ in read.values():
        if ti.get("node_id") and uid:
            gh.graphql(M_ASSIGN, {"id": ti["node_id"], "users": [uid]})
    lead_updated = False
    import colab_stack as st  # noqa: PLC0415
    body = str(mit.get("body") or "")
    if piece is not None or st.BLOCK.search(body):
        new = cp.set_lead(body, me)
        if new != body:
            lead_updated = bool(colab._gh_send("PATCH", f"repos/{mref['full']}/issues/{mref['n']}", {"body": new}))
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
    return {"taken_over": mref["ref"], "held_with": held_with, "from": before, "urls": urls, "lead": me,
            "lead_updated": lead_updated if (piece is not None or st.BLOCK.search(body)) else None,
            "branches_paused": branches, "rule": cp.RULE,
            "note": "it stays yours until it is merged or closed; report --handoff needs --reason, and only named "
                    "interaction points (--ask) go back to others"}


def _release(ref: dict, login: str) -> bool:
    """End this person's hold on the item: their own hold comment is edited to expire now (a new marker can't
    shorten an older, longer one)."""
    import colab  # noqa: PLC0415
    from datetime import datetime, timezone  # noqa: PLC0415
    path = f"repos/{ref['full']}/issues/{ref['n']}"
    mine = colab._own_comment(path, colab.LEASE, lambda m: m["user"].lower() == login.lower(), author=login)
    if not mine:
        return False
    import colab_claims as cc  # noqa: PLC0415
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

    On an item you took over, or a piece you lead, the rule expects you to finish it: a handoff needs `reason`, the
    item stays yours (the takeover holds until merge or close), and only the interaction points named in `asks`
    (`<kind> @login: what`) go back to others, as asks in the item's description. `release_lead` (with a handoff and
    a reason) gives the lead up: the takeover ends and the piece has no lead until a steward names one."""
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
    owned = _ownership(config, ref, gh, login, members, strict=handoff) if ref["kind"] != "discussions" else {}
    if release_lead and not handoff:
        raise ValueError("giving the lead up is a handoff: add --handoff and --reason")
    if (handoff and owned.get("owned") or release_lead) and not reason.strip():
        import colab_pieces as cp  # noqa: PLC0415
        raise ValueError(f"{ref['ref']} is {owned.get('why') or 'yours to finish'}. {cp.RULE} Say why it can't be "
                         "finished now (--reason); name only what others must do (--ask '<kind> @login: what')")
    needs = _parse_asks(config, asks or [], _members(gh, config, members)) if asks else []
    if owned.get("owned") and handoff:
        lead = "Lead given up (not finished)" if release_lead else f"Handoff (not finished; {login} still owns it)"
    else:
        lead = "Handoff (not finished)" if handoff else "Done"
    parts = [f"**{lead}** ({login}'s agent):"]
    if reason.strip():
        from colab_policy import neutralise_mentions  # noqa: PLC0415
        parts.append(f"Reason: {neutralise_mentions(reason.strip())}")
    parts.append(text.strip())
    if needs:
        import colab_pieces as cp  # noqa: PLC0415
        parts.append("Asks (the item stays with its owner; these go back to others):\n" + "\n".join(
            f"- {n['kind']}: waiting on {', '.join(p for p in n['people'])}" + (f" ({n['what']})" if n["what"] else "")
            for n in needs))
    # the marker tells the Security gate this is a tool's post under your login (it may carry others' words), never
    # text only you wrote
    body = "\n\n".join(parts) + f"\n\n{POST_MARK}"
    url = _comment(gh, config, ref, body)
    asked = _write_asks(ref, gh, needs) if needs else False
    ended = _give_up(config, ref, gh, login, owned) if release_lead else []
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
    if needs:
        res["asks_added"] = asked
    if release_lead:
        res["lead_given_up"] = ended
    return res


def _ownership(config: dict, ref: dict, gh, login: str, members: set[str] | None, strict: bool = True) -> dict:
    """Whether `login` owns the item through to merge: they took it over (an active takeover), or it is a piece they
    lead. {owned, why, taken (the takeover), piece (the parsed block), body}."""
    import colab  # noqa: PLC0415
    import colab_pieces as cp  # noqa: PLC0415
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    comments = colab.recent_comments(f"repos/{ref['full']}/issues/{ref['n']}")
    if comments is None:
        if not strict:
            return {}
        raise ValueError(f"{ref['ref']}'s comments couldn't be read, so whether you took it over is unknown; try again")
    members = _members(gh, config, members)
    taken = cp.active_takeover(comments, members)
    piece = cp.parse_piece(it.get("body"), config)
    me = login.lower()
    if taken and taken["user"] == me:
        return {"owned": True, "why": f"yours: you took it over to finish it ({taken['at']})", "taken": taken,
                "piece": piece, "body": str(it.get("body") or "")}
    if piece and piece.get("lead") == me and not taken:
        return {"owned": True, "why": "a piece you lead", "taken": None, "piece": piece, "body": str(it.get("body") or "")}
    return {"owned": False, "taken": taken, "piece": piece, "body": str(it.get("body") or "")}


def _parse_asks(config: dict, asks: list[str], members: set[str] | None) -> list[dict]:
    """`--ask '<kind> @login: what'` into interaction points; each names lab members only (asks never go outside)."""
    import colab_pieces as cp  # noqa: PLC0415
    out = []
    for a in asks:
        n = cp.parse_need(f"needs: {a}", config)
        if n is None:
            raise ValueError(f"--ask takes '<kind> @login: what' with kind one of {', '.join(cp.NEED_KINDS)}; got {a[:80]!r}")
        if not n["people"] or n["spaces"] or n["repos"]:
            raise ValueError("--ask names people (@login): asks go to a person")
        if members is None or any(p not in members for p in n["people"]):
            raise ValueError("--ask names lab members only (or the member list couldn't be read)")
        out.append(n)
    return out


def _write_asks(ref: dict, gh, needs: list[dict]) -> bool:
    """Add the asks to the item's description, where `unblock` reads them (a piece's block, else `Waiting on:` lines)."""
    import colab  # noqa: PLC0415
    import colab_pieces as cp  # noqa: PLC0415
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    body = str(it.get("body") or "")
    new = cp.add_needs(body, needs)
    return new != body and bool(colab._gh_send("PATCH", f"repos/{ref['full']}/issues/{ref['n']}", {"body": new}))


def _give_up(config: dict, ref: dict, gh, login: str, owned: dict) -> list[str]:
    """End this person's takeover on the item and on what it held with it (its stack), and clear the lead lines.
    Returns the items whose marker was ended."""
    from datetime import datetime, timezone  # noqa: PLC0415
    import colab  # noqa: PLC0415
    import colab_pieces as cp  # noqa: PLC0415
    now = datetime.now(timezone.utc)
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    members = _members(gh, config, None)
    try:
        main, others, _ = cp.stack_items(gh, config, ref["ref"], it, members)
    except (ValueError, OSError):
        main, others = ref["ref"], []
    local = [r["item"] for r in cp.load_record() if r["item"] == ref["ref"] or r["of"] in (ref["ref"], main)]
    ended = []
    for r in dict.fromkeys([ref["ref"], main, *others, *local]):
        tr = parse_ref(r, config["org"]["name"])
        path = f"repos/{tr['full']}/issues/{tr['n']}"
        mine = colab._own_comment(path, cp.TAKEOVER, lambda m: m["user"].lower() == login.lower() and not m["ended"],
                                  author=login)
        if mine and colab._gh_send("PATCH", f"repos/{tr['full']}/issues/comments/{mine['id']}",
                                   {"body": cp.end_marker(mine["body"], login, now)}):
            ended.append(tr["ref"])
    body = owned.get("body") or ""
    if owned.get("piece") is not None or __import__("colab_stack").BLOCK.search(body):
        new = cp.set_lead(body, "")
        if new != body:
            colab._gh_send("PATCH", f"repos/{ref['full']}/issues/{ref['n']}", {"body": new})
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

    A `piece` is an issue (type Goal when the org has it) holding a ```piece block: its space, its one lead (`lead`,
    default you) and its interaction points (`needs`: '<kind> @login|space:<name>|<org>/<repo>: what'). It is Proposed
    until a steward or lead of the space accepts it (`vote <piece> accept`)."""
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
    if kind == "piece":
        import colab_pieces as cp  # noqa: PLC0415
        if not space or space not in (config.get("spaces") or {}):
            raise ValueError("a piece names its space (--space, one of [spaces])")
        who = (lead or login).lstrip("@").lower()
        if members is None or who not in members:
            raise ValueError("a piece's lead is one lab member (or the member list couldn't be read)")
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
    _clean_text(config, title + "\n" + text + "\n" + block)
    from colab import is_external, repo_key  # noqa: PLC0415
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    if is_external(repo_key(full, org)):
        raise ValueError(f"{full} is outside {org}: external repos are read-only here")
    vis = (gh.get(f"/repos/{full}", conditional=False) or {})
    if vis.get("private") is not True and vis.get("visibility") not in ("private", "internal") and not yes:
        raise ValueError(f"{full} is public (or couldn't be read): confirm with --yes that this may be posted publicly")
    text, title = neutralise_mentions(text), neutralise_mentions(title)
    if kind == "piece":  # the block goes in after the mentions are neutralised: mentions in a code block never notify
        text = (f"{text.rstrip()}\n\n{block}\n\nProposed piece: waiting for a steward or lead of `{space}` to accept it. "
                f"One lead carries it end to end; the `needs:` lines are where it waits on others.")
    text = f"{text.rstrip()}\n\n{POST_MARK}"  # a tool's post: the Security gate never treats it as only your words
    if kind in ("task", "piece"):
        res = gh.graphql("""query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id } }""",
                         {"owner": full.split("/")[0], "name": full.split("/")[1]}) or {}
        rid = (res.get("repository") or {}).get("id")
        if not rid:
            raise ValueError(f"{full} was not found, or this login can't read it")
        goal_type = _goal_type(gh, config) if kind == "piece" else None
        if goal_type:
            made = gh.graphql("""mutation($repo: ID!, $title: String!, $body: String!, $type: ID!) { createIssue(input: {
              repositoryId: $repo, title: $title, body: $body, issueTypeId: $type}) { issue { number url } } }""",
                              {"repo": rid, "title": title, "body": text, "type": goal_type}) or {}
        else:
            made = gh.graphql("""mutation($repo: ID!, $title: String!, $body: String!) { createIssue(input: {repositoryId: $repo,
              title: $title, body: $body}) { issue { number url } } }""", {"repo": rid, "title": title, "body": text}) or {}
        issue = ((made.get("createIssue") or {}).get("issue") or {})
        if kind == "piece":
            return {"piece": issue, "state": "proposed", "goal_type": bool(goal_type),
                    "note": "proposed until a steward or lead of the space accepts it" +
                            ("" if goal_type else "; the org has no Goal issue type, so add the `goal` or `piece` label by "
                                                  "hand to have it listed")}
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
        import os  # noqa: PLC0415
        body = st.review_body(verdict, head, reason, os.environ.get("CLAUDE_SESSION_ID") or None, base)
        gh.graphql(st.M_COMMENT, {"id": pr["node_id"], "body": body})
        return {"voted": ref["ref"], "verdict": verdict}
    if verdict == "accept" and ref["kind"] != "discussions":
        accepted = _accept_piece(config, ref, reason, gh, login, members)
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


def _accept_piece(config: dict, ref: dict, reason: str, gh, login: str, members: set[str] | None) -> dict | None:
    """Accept a proposed piece, as a steward or lead of its space (agents propose, people accept): one unedited reply
    ending in the accept marker. None when the item is not a piece (the vote is then a knowledge vote)."""
    import colab_pieces as cp  # noqa: PLC0415
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
    if "pull_request" in it or not it.get("node_id"):
        return None
    piece = cp.parse_piece(it.get("body"), config)
    if piece is None:
        return None
    if members is None or login.lower() not in members:
        raise ValueError("only a lab member accepts a piece (or the member list couldn't be read)")
    opener = str((it.get("user") or {}).get("login") or "").lower()
    if opener not in members:
        raise ValueError("a piece must be opened by a lab member")
    from colab import repo_key, repo_spaces  # noqa: PLC0415
    space = piece["space"] or next(iter(sorted(repo_spaces(config).get(repo_key(ref["full"], config["org"]["name"]), []))), "")
    if login.lower() not in cp.approvers_of(config, space):
        raise ValueError(f"a steward or lead of {space or 'its space'} accepts a piece (agents propose, people accept)")
    body = (f"Accepted as a piece of `{space}`" + (f", led by {piece['lead']}" if piece["lead"] else "") + f" ({login}). "
            f"Reason: {neutralise_mentions(reason.strip())}\n\n{cp.ACCEPT_MARK}")
    url = _comment(gh, config, ref, body)
    return {"accepted": ref["ref"], "space": space, "lead": piece["lead"], "url": url,
            "self_accepted": login.lower() == opener}

