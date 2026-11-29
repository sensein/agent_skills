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
    hits = scan_text(text, (config.get("scan") or {}).get("patterns") or {})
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

def inbox(config: dict, limit: int = 15, client=None, login: str | None = None, out=None, err=None) -> int:
    """What is waiting on me (asks, reviews, votes, ranked by who they hold up) and what I could pick up."""
    from colab import cmd_next, cmd_unblock  # noqa: PLC0415
    out, err = out or sys.stdout, err or sys.stderr
    print("## Waiting on you", file=out)
    rc = cmd_unblock(config, True, True, limit, client=client, login=login, out=out, err=err)
    print("\n## You could pick up", file=out)
    picks = _next_picks(config, client=client, err=err)
    shown = [p for p in picks if p.get("claimable")][:5]
    for p in shown:
        print(f"- {p.get('repo')}#{p.get('number')}: {p.get('title', '')} {p.get('url', '')}", file=out)
    if not shown:
        print("- nothing open to agents right now", file=out)
    return rc


def _next_picks(config: dict, client=None, err=None) -> list[dict]:
    from colab import cmd_next  # noqa: PLC0415
    buf = io.StringIO()
    try:
        with contextlib.redirect_stdout(buf):
            cmd_next(config, None, 10, client=client, err=err or sys.stderr)
        text = buf.getvalue()
        return json.loads(text[text.index("["): text.rindex("]") + 1]) if "[" in text else []
    except (ValueError, OSError, RuntimeError, SystemExit):
        return []


# --------------------------------------------------------------------------- pick and report

def pick(config: dict, item: str | None, gh, login: str, worktree: Path | None = None, hours: float | None = None) -> dict:
    """Pick up a task: refuse what may not be claimed (external, flagged), say so on the item with a hold, assign the
    person, and remember it in this worktree so the hooks keep the hold alive. With no item, take the first open task
    from `inbox`'s list, and only when this worktree isn't already on one (an idle agent takes one task at a time)."""
    from colab import claimed_item, compose_lease, lease_refusal  # noqa: PLC0415
    org = config["org"]["name"]
    here = worktree or Path.cwd()
    current = claimed_item(str(here))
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
    return {"picked": ref["ref"], "url": url, "hold_hours": hours, "remembered": bool(git_dir)}


def _git_dir(here: Path) -> Path | None:
    import subprocess  # noqa: PLC0415
    try:
        p = subprocess.run(["git", "-C", str(here), "rev-parse", "--absolute-git-dir"], capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return Path(p.stdout.strip()) if p.returncode == 0 and p.stdout.strip() else None


def report(config: dict, item: str | None, text: str, gh, login: str, handoff: bool = False,
           worktree: Path | None = None) -> dict:
    """Post the outputs back where the task came from (issue, PR or discussion), and release the hold. `handoff`
    says it isn't finished: what was done, what's next, for whoever picks it up."""
    from colab import claimed_item, compose_lease  # noqa: PLC0415
    here = worktree or Path.cwd()
    item = item or claimed_item(str(here))
    if not item:
        raise ValueError("say which item this reports on (nothing is picked up in this session)")
    if not text.strip():
        raise ValueError("give the outputs to report (a file or text)")
    ref = parse_ref(item, config["org"]["name"])
    lead = "Handoff (not finished)" if handoff else "Done"
    body = f"**{lead}** ({login}'s agent):\n\n{text.strip()}\n\n{compose_lease(login, 0)}"
    url = _comment(gh, config, ref, body)
    git_dir = _git_dir(here)
    if git_dir and (git_dir / "colab-claim").exists() and (git_dir / "colab-claim").read_text().strip() == ref["ref"]:
        (git_dir / "colab-claim").unlink()
    return {"reported": ref["ref"], "url": url, "handoff": handoff}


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
        if members is None or login not in members:
            raise ValueError("only a lab member's piece review counts")
        body = st.review_body(verdict, head, reason, None, base)
        gh.graphql(st.M_COMMENT, {"id": pr["node_id"], "body": body})
        return {"voted": ref["ref"], "verdict": verdict}
    kv = {"accept": "accept", "reject": "reject", "fast-path": "admit-fast-path"}.get(verdict)
    if not kv:
        raise ValueError("verdict is accept, reject or fast-path (knowledge), or pass or changes (a stack piece)")
    lab = kn.where(config)
    space = None
    if (ref["owner"], ref["repo"]) != lab:  # a project's own knowledge repo: find its space
        space = next((s for s in (config.get("spaces") or {}) if kn.home_repo(gh, config, s).get("repo") == ref["full"]), None)
        if space is None:
            raise ValueError(f"{ref['full']} isn't a knowledge home of any space")
    return kn.review(gh, config, login, ref["n"], kv, reason, members, space)
