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
KINDS = ("idea", "question", "task", "knowledge", "critical", "agenda")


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


UNBLOCK_SECONDS, EVENTS_SECONDS = 30, 30  # the whole inbox stays about a minute, and says what it didn't read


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
         session: str | None = None) -> dict:
    """Pick up a task: refuse what may not be claimed (external, flagged), say so on the item with a hold, assign the
    person, and remember it for this session (with the worktree's path) and in this worktree, so the hooks keep the
    hold alive wherever the session runs them. With no item, take the first open task from `inbox`'s list, and only
    when neither this worktree nor this session is already on one (an idle agent takes one task at a time)."""
    from colab import claimed_item, compose_lease, lease_refusal  # noqa: PLC0415
    import colab_claims as cc  # noqa: PLC0415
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
    why = claim_blockers(ref, gh, login)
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


def claim_blockers(ref: dict, gh, login: str) -> str | None:
    """Why this person may not pick the item now, or None: it is closed, something it depends on is still open, or
    someone else holds it. Unreadable comments fail closed (a live hold can't be ruled out)."""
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
    held = colab.live_lease(comments)
    if held and held["user"].lower() != login.lower():
        return f"{held['user']}'s agent holds it until {held['until']:%Y-%m-%d %H:%M} UTC"
    if held:
        return f"you already hold it (until {held['until']:%Y-%m-%d %H:%M} UTC); report on it, or keep working"
    return None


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
           worktree: Path | None = None, session: str | None = None) -> dict:
    """Post the outputs back where the task came from (issue, PR or discussion), and release the hold. `handoff`
    says it isn't finished: what was done, what's next, for whoever picks it up. The session registry drops the item
    and the session's comment says `released` at once."""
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
    lead = "Handoff (not finished)" if handoff else "Done"
    # the marker tells the Security gate this is a tool's post under your login (it may carry others' words), never
    # text only you wrote
    body = f"**{lead}** ({login}'s agent):\n\n{text.strip()}\n\n{POST_MARK}"
    url = _comment(gh, config, ref, body)
    released = ref["kind"] != "discussions" and _release(ref, login)
    git_dir = _git_dir(here)
    if git_dir and (git_dir / "colab-claim").exists() and (git_dir / "colab-claim").read_text().strip() == ref["ref"]:
        (git_dir / "colab-claim").unlink()
    import colab  # noqa: PLC0415
    colab.announce_release(config, ref["ref"])  # every kind, discussions too: the registry and the claim files
    return {"reported": ref["ref"], "url": url, "handoff": handoff, "hold_released": released}


# --------------------------------------------------------------------------- post

def post(config: dict, kind: str, title: str, text: str, gh, login: str, repo: str | None = None,
         space: str | None = None, members: set[str] | None = None, yes: bool = False) -> dict:
    """Something new for the group, in the right place: an idea (Ideas discussion), a question (Q&A discussion), a
    task (an issue), a knowledge finding (`text` is the node JSON; it goes to its space's home or the lab's Knowledge
    discussions), a critical P0 (an issue that @mentions the leads; shown first, posted with `yes`), or an item for the
    next lab review (`agenda`). Ideas, questions and tasks go to `repo` when given, else the meta repo."""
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
    _clean_text(config, title + "\n" + text)
    from colab import is_external, repo_key  # noqa: PLC0415
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    if is_external(repo_key(full, org)):
        raise ValueError(f"{full} is outside {org}: external repos are read-only here")
    vis = (gh.get(f"/repos/{full}", conditional=False) or {})
    if vis.get("private") is not True and vis.get("visibility") not in ("private", "internal") and not yes:
        raise ValueError(f"{full} is public (or couldn't be read): confirm with --yes that this may be posted publicly")
    text, title = neutralise_mentions(text), neutralise_mentions(title)
    text = f"{text.rstrip()}\n\n{POST_MARK}"  # a tool's post: the Security gate never treats it as only your words
    if kind == "task":
        res = gh.graphql("""query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id } }""",
                         {"owner": full.split("/")[0], "name": full.split("/")[1]}) or {}
        rid = (res.get("repository") or {}).get("id")
        if not rid:
            raise ValueError(f"{full} was not found, or this login can't read it")
        made = gh.graphql("""mutation($repo: ID!, $title: String!, $body: String!) { createIssue(input: {repositoryId: $repo,
          title: $title, body: $body}) { issue { number url } } }""", {"repo": rid, "title": title, "body": text}) or {}
        return {"task": ((made.get("createIssue") or {}).get("issue") or {})}
    slug = {"idea": "ideas", "question": "q-a"}[kind]
    r = (gh.graphql(Q_CATEGORIES, {"owner": full.split("/")[0], "name": full.split("/")[1]}) or {}).get("repository") or {}
    cat = next((c["id"] for c in (r.get("discussionCategories") or {}).get("nodes") or [] if c.get("slug") == slug), None)
    if not r.get("id") or not cat:
        raise ValueError(f"{full} has no {slug!r} discussion category: ask an admin to add one at "
                         f"https://github.com/{full}/discussions/categories/new")
    made = gh.graphql(M_DISCUSS, {"repo": r["id"], "cat": cat, "title": title, "body": text}) or {}
    return {kind: ((made.get("createDiscussion") or {}).get("discussion") or {})}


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
