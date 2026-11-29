"""Planned stacks (teamwork piece 6b): a Goal item names a lead and a plan; the plan's pieces are small PRs into the
stack's integration branch; each piece merges there on its own once CI passes, the scan is clean and an agent review
from another session passes; one human pass happens when the integration branch enters a release.

The Goal is an issue of type "Goal" (or labelled `goal`) whose body holds a fenced block:

    ```stack
    repo: sensein/agent_skills
    branch: stack/teamwork-layer
    release: main
    lead: satra
    ```

Pieces are the PRs whose base is `branch`. A piece review is a PR comment ending in
`<!-- colab-piece-review verdict=pass|changes sha=<head sha> session=<id> -->`, by a member who is not a bot. If the
reviewer is the PR's author, the review must name a session other than the one in the PR body
(`<!-- colab-session=<id> -->`): the design asks for an agent in another session, ideally another member's.

Nothing here merges into a release path: a piece whose base is a release branch is never "ready"."""
from __future__ import annotations

import re
import urllib.error

from colab_policy import _norm, group_leads, matches_release, release_paths, scope_of, space_leads

BLOCK = re.compile(r"```stack[ \t]*\n(?P<body>.*?)```", re.S)
PIECE_MARK = re.compile(r"<!-- colab-piece-review verdict=(?P<verdict>pass|changes) sha=(?P<sha>[0-9a-f]{40})"
                        r"(?: session=(?P<session>[A-Za-z0-9_.:-]{1,80}))? -->\s*\Z")
SESSION_MARK = re.compile(r"<!-- colab-session=(?P<session>[A-Za-z0-9_.:-]{1,80}) -->")
BRANCH = re.compile(r"[A-Za-z0-9._/-]{1,200}")
CI_OK = {"success", "neutral", "skipped"}
M_MERGE = """mutation($id: ID!, $sha: GitObjectID!) { mergePullRequest(input: {pullRequestId: $id, mergeMethod: SQUASH,
  expectedHeadOid: $sha}) { pullRequest { number merged } } }"""
M_RETARGET = """mutation($id: ID!, $base: String!) { updatePullRequest(input: {pullRequestId: $id, baseRefName: $base}) {
  pullRequest { number } } }"""
M_COMMENT = """mutation($id: ID!, $body: String!) { addComment(input: {subjectId: $id, body: $body}) { clientMutationId } }"""
M_CREATE_PR = """mutation($repo: ID!, $base: String!, $head: String!, $title: String!, $body: String!) {
  createPullRequest(input: {repositoryId: $repo, baseRefName: $base, headRefName: $head, title: $title, body: $body}) {
  pullRequest { number url id } } }"""
M_REQUEST = """mutation($id: ID!, $users: [ID!]!) { requestReviews(input: {pullRequestId: $id, userIds: $users, union: true}) {
  clientMutationId } }"""
Q_REPO = """query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id } }"""
Q_USER = """query($login: String!) { user(login: $login) { id } }"""


def _pages(gh, path: str, limit: int = 20) -> list:
    out: list = []
    for page in range(1, limit + 1):
        batch = gh.get(f"{path}{'&' if '?' in path else '?'}per_page=100&page={page}", conditional=False)
        if not isinstance(batch, list):
            break
        out += batch
        if len(batch) < 100:
            return out
    raise ValueError(f"{path}: more than {limit} pages; nothing was decided on a partial read")


# --------------------------------------------------------------------------- the goal

def goal_of(gh, config: dict, ref: str, members: set[str] | None) -> dict:
    """The Goal item `ref` (owner/repo#n): its plan block, lead, and who stands in when the lead has left."""
    from colab_policy import parse_item  # noqa: PLC0415
    full, number = parse_item(ref, config["org"]["name"])
    it = gh.get(f"/repos/{full}/issues/{number}", conditional=False)
    if not isinstance(it, dict) or not it.get("user"):
        raise ValueError(f"{full}#{number} was not found, or this login cannot read it")
    kind = str(((it.get("type") or {}) if isinstance(it.get("type"), dict) else {}).get("name") or "")
    labels = {str((x or {}).get("name") or "").lower() for x in it.get("labels") or [] if isinstance(x, dict)}
    if kind.lower() != "goal" and "goal" not in labels:
        raise ValueError(f"{full}#{number} is not a Goal (issue type Goal, or the `goal` label)")
    m = BLOCK.search(str(it.get("body") or ""))
    if not m:
        raise ValueError(f"{full}#{number} has no ```stack block naming repo, branch, release and lead")
    plan = {}
    for line in m["body"].splitlines():
        k, _, v = line.partition(":")
        if k.strip() in ("repo", "branch", "release", "lead") and v.strip():
            plan[k.strip()] = v.strip()
    missing = [k for k in ("repo", "branch", "release") if k not in plan]
    if missing:
        raise ValueError(f"the stack block is missing {', '.join(missing)}")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", plan["repo"]):
        raise ValueError("repo must be owner/name")
    if plan["repo"].split("/")[0].lower() != config["org"]["name"].lower():
        raise ValueError("a stack's repo must be in the org (external repos are read-only here)")
    for k in ("branch", "release"):
        if not BRANCH.fullmatch(plan[k]) or ".." in plan[k]:
            raise ValueError(f"{k} is not a valid branch name")
    if plan["branch"] == plan["release"]:
        raise ValueError("the integration branch can't be the release branch")
    lead = _norm(plan.get("lead", "").lstrip("@"))
    notes = []
    stand_in: list[str] = []
    if not lead or (members is not None and lead not in members):
        scope = scope_of(config, plan["repo"])
        stand_in = sorted({x for s in scope["spaces"] for x in space_leads(config, s)}) or group_leads(config, gh)[0]
        notes.append(("the goal names no lead" if not lead else f"the goal lead {lead} is not an org member")
                     + f"; duties fall back to {', '.join(stand_in) or 'no one'}, and the stack can't enter a release "
                       "until a goal lead is named")
    return {"ref": f"{full}#{number}", "title": it.get("title") or "", "url": it.get("html_url"), "lead": lead,
            "lead_ok": bool(lead) and not stand_in, "stand_in": stand_in, "notes": notes, **plan}


# --------------------------------------------------------------------------- pieces

def _ci(gh, repo: str, sha: str) -> str:
    """pass, pending, fail, or none (no checks at all: not ready, CI is required)."""
    runs = (gh.get(f"/repos/{repo}/commits/{sha}/check-runs?per_page=100", conditional=False) or {}).get("check_runs") or []
    status = gh.get(f"/repos/{repo}/commits/{sha}/status", conditional=False) or {}
    states = [str(r.get("conclusion") or r.get("status") or "") for r in runs if isinstance(r, dict)]
    states += [str(s.get("state") or "") for s in status.get("statuses") or [] if isinstance(s, dict)]
    if not states:
        return "none"
    if any(s in ("queued", "in_progress", "pending", "waiting", "requested", "") for s in states):
        return "pending"
    return "pass" if all(s in CI_OK for s in states) else "fail"


def _scan(gh, config: dict, repo: str, number: int) -> dict:
    """The secrets/paths/participant scan over the piece's diff. Unscanned files (binary, too large, or past the
    listing limit) make it "unscanned", which is never clean."""
    from colab import scan_text  # noqa: PLC0415
    patterns = (config.get("scan") or {}).get("patterns") or {}
    try:
        files = _pages(gh, f"/repos/{repo}/pulls/{number}/files", limit=30)
    except ValueError:
        return {"state": "unscanned", "why": "too many files to list"}
    hits: dict[str, int] = {}
    unscanned = []
    for f in files:
        if not isinstance(f, dict):
            continue
        if f.get("patch") is None and int(f.get("changes") or 0) > 0:
            unscanned.append(str(f.get("filename")))
            continue
        for k, v in scan_text(str(f.get("filename") or "") + "\n" + str(f.get("patch") or ""), patterns).items():
            hits[k] = hits.get(k, 0) + v
    if unscanned:
        return {"state": "unscanned", "why": f"no diff for {', '.join(unscanned[:5])}"}
    return {"state": "clean" if not any(hits.values()) else "hits", "hits": hits}


def _review(gh, repo: str, pr: dict, members: set[str] | None) -> dict:
    """The latest counted piece review for the PR's current head."""
    from colab_threads import is_bot  # noqa: PLC0415
    author = _norm((pr.get("user") or {}).get("login"))
    sha = str((pr.get("head") or {}).get("sha") or "")
    own = SESSION_MARK.search(str(pr.get("body") or ""))
    latest: dict | None = None
    ignored = []
    for c in sorted(_pages(gh, f"/repos/{repo}/issues/{pr['number']}/comments"), key=lambda c: str(c.get("created_at") or "")):
        m = PIECE_MARK.search(str(c.get("body") or ""))
        if not m:
            continue
        who = _norm((c.get("user") or {}).get("login"))
        why = None
        if str((c.get("user") or {}).get("type") or "") == "Bot" or is_bot({"login": who}):
            why = "a bot"
        elif members is None or who not in members:
            why = "not a member (or the member list is unknown)"
        elif c.get("updated_at") and c.get("updated_at") != c.get("created_at"):
            why = "edited"
        elif m["sha"] != sha:
            why = "for an earlier commit"
        elif who == author and (not own or not m["session"] or m["session"] == own["session"]):
            why = "the author's own session (an agent in another session must review)"
        if why:
            ignored.append({"by": who, "why": why})
            continue
        latest = {"verdict": m["verdict"], "by": who, "url": c.get("html_url"), "at": c.get("created_at")}
    return {"review": latest, "ignored": ignored}


def pieces(gh, config: dict, goal: dict, members: set[str] | None, detail: bool = True) -> list[dict]:
    """Every PR into the integration branch (and open PRs stacked on those), base order, with what it waits on."""
    repo = goal["repo"]
    rp = release_paths(gh, config, repo)
    out = []
    prs = _pages(gh, f"/repos/{repo}/pulls?state=all&base={goal['branch']}")
    heads = {str((p.get("head") or {}).get("ref") or "") for p in prs if p.get("state") == "open"}
    for h in sorted(heads):  # pieces stacked on an open piece: listed, never ready until retargeted
        prs += [p for p in _pages(gh, f"/repos/{repo}/pulls?state=open&base={h}")]
    for p in sorted(prs, key=lambda p: p.get("number") or 0):
        n = p.get("number")
        base = str((p.get("base") or {}).get("ref") or "")
        merged = bool(p.get("merged_at"))
        row = {"number": n, "title": p.get("title") or "", "author": _norm((p.get("user") or {}).get("login")),
               "url": p.get("html_url"), "base": base, "head": str((p.get("head") or {}).get("ref") or ""),
               "sha": str((p.get("head") or {}).get("sha") or ""), "node_id": p.get("node_id"),
               "state": "merged" if merged else str(p.get("state") or ""), "waits": []}
        if row["state"] == "open" and detail:
            if base != goal["branch"]:
                row["waits"].append(f"stacked on {base}: merges after that piece, once retargeted")
            if matches_release(base, rp):
                row["waits"].append("its base is a release path: never merged here")
            full = gh.get(f"/repos/{repo}/pulls/{n}", conditional=False) or {}
            row["ci"] = _ci(gh, repo, row["sha"])
            if row["ci"] != "pass":
                row["waits"].append({"none": "no CI ran (CI is required)", "pending": "CI is running", "fail": "CI fails"}[row["ci"]])
            row["scan"] = _scan(gh, config, repo, n)
            if row["scan"]["state"] != "clean":
                row["waits"].append(f"scan: {row['scan']['state']}")
            rv = _review(gh, repo, {**p, "body": full.get("body", p.get("body"))}, members)
            row["review"], row["ignored_reviews"] = rv["review"], rv["ignored"]
            if not rv["review"]:
                row["waits"].append("an agent review from another session")
            elif rv["review"]["verdict"] != "pass":
                row["waits"].append(f"changes asked by {rv['review']['by']}")
            if full.get("mergeable") is not True:
                row["waits"].append("not mergeable yet (conflicts, or GitHub is still computing)")
            row["ready"] = not row["waits"]
        out.append(row)
    return out


# --------------------------------------------------------------------------- actions

def review_body(verdict: str, sha: str, reason: str, session: str | None) -> str:
    if verdict not in ("pass", "changes"):
        raise ValueError("verdict must be pass or changes")
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise ValueError("the piece's head sha is needed")
    if not reason.strip():
        raise ValueError("give a reason: what you checked")
    if session is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", session):
        raise ValueError("session ids are letters, digits and ._:-")
    from colab_knowledge import _clean, quiet  # noqa: PLC0415
    tail = f" sha={sha}" + (f" session={session}" if session else "")
    return f"**piece review: {verdict}**: {quiet(_clean(reason, 1500))}\n\n<!-- colab-piece-review verdict={verdict}{tail} -->"


def merge_ready(gh, config: dict, goal: dict, members: set[str] | None, act: bool = False) -> dict:
    """Merge every ready piece into the integration branch, base order. Before each merge, open PRs stacked on it are
    retargeted to the integration branch (deleting the piece's branch later would otherwise close them). Dry run unless
    `act`."""
    rows = pieces(gh, config, goal, members)
    done, planned = [], []
    for r in rows:
        if r["state"] != "open" or not r.get("ready"):
            continue
        children = [c for c in rows if c["state"] == "open" and c["base"] == r["head"]]
        step = {"number": r["number"], "retarget": [c["number"] for c in children]}
        if not act:
            planned.append(step)
            continue
        for c in children:
            gh.graphql(M_RETARGET, {"id": c["node_id"], "base": goal["branch"]})
        res = gh.graphql(M_MERGE, {"id": r["node_id"], "sha": r["sha"]}) or {}
        step["merged"] = bool(((res.get("mergePullRequest") or {}).get("pullRequest") or {}).get("merged"))
        done.append(step)
    waiting = [{"number": r["number"], "waits": r["waits"]} for r in rows if r["state"] == "open" and not r.get("ready")]
    return {"goal": goal["ref"], "branch": goal["branch"], "merged" if act else "would_merge": done if act else planned,
            "waiting": waiting}


def approvers(gh, config: dict, goal: dict, authors: set[str]) -> tuple[list[str], str]:
    """Who gives the human pass when the stack enters its release: a lead of the repo's scope (group leads for a
    group-wide or tracked repo, else its spaces' leads), never an author of a piece."""
    scope = scope_of(config, goal["repo"])
    rp = release_paths(gh, config, goal["repo"])
    if scope["group"] or rp.get("tracked") or not scope["spaces"]:
        pool, why = group_leads(config, gh)[0], "group leads"
    else:
        pool, why = sorted({x for s in scope["spaces"] for x in space_leads(config, s)}), f"leads of {', '.join(scope['spaces'])}"
    return sorted(set(pool) - authors), why + " (authors of the stack's pieces excluded)"


def release_summary(gh, config: dict, goal: dict, members: set[str] | None) -> dict:
    rows = pieces(gh, config, goal, members, detail=False)
    merged = [r for r in rows if r["state"] == "merged"]
    open_ = [r for r in rows if r["state"] == "open"]
    authors = {r["author"] for r in merged}
    who, why = approvers(gh, config, goal, authors)
    existing = [p for p in _pages(gh, f"/repos/{goal['repo']}/pulls?state=open&base={goal['release']}")
                if str((p.get("head") or {}).get("ref") or "") == goal["branch"]]
    blockers = list(goal["notes"]) if not goal["lead_ok"] else []
    if open_:
        blockers.append(f"{len(open_)} pieces still open: " + ", ".join(f"#{r['number']}" for r in open_))
    if not who:
        blockers.append("no eligible approver: every lead of the scope authored a piece")
    from colab_knowledge import quiet  # noqa: PLC0415
    lines = [f"Goal: {goal['ref']} ({quiet(goal['title'])}), lead {goal['lead'] or 'none'}.", "",
             f"Human pass: one look at the stack as a whole, in base order, against the plan; one summary comment. "
             f"Approvers: {', '.join(who) or 'none'} ({why}).", "", "| Piece | Author | |", "|---|---|---|"]
    lines += [f"| #{r['number']} | {r['author']} | {quiet(r['title'])} |" for r in merged]
    return {"goal": goal["ref"], "release": goal["release"], "branch": goal["branch"], "approvers": who, "why": why,
            "merged": [r["number"] for r in merged], "open": [r["number"] for r in open_], "blockers": blockers,
            "release_pr": (existing[0].get("html_url") if existing else None), "body": "\n".join(lines)}


def open_release(gh, config: dict, goal: dict, members: set[str] | None) -> dict:
    """Open the PR from the integration branch into the release branch, with the summary, and request reviews from
    the approvers. Refused while pieces are open, the goal has no lead, or no one may approve."""
    s = release_summary(gh, config, goal, members)
    if s["release_pr"]:
        return {**s, "opened": False, "note": "a release PR is already open"}
    if s["blockers"]:
        raise ValueError("not ready for the release pass: " + "; ".join(s["blockers"]))
    owner, name = goal["repo"].split("/")
    repo_id = ((gh.graphql(Q_REPO, {"owner": owner, "name": name}) or {}).get("repository") or {}).get("id")
    made = ((gh.graphql(M_CREATE_PR, {"repo": repo_id, "base": goal["release"], "head": goal["branch"],
                                      "title": f"Goal: {goal['title'][:180]}", "body": s["body"]}) or {})
            .get("createPullRequest") or {}).get("pullRequest") or {}
    ids = []
    for login in s["approvers"]:
        try:
            uid = ((gh.graphql(Q_USER, {"login": login}) or {}).get("user") or {}).get("id")
        except (urllib.error.URLError, OSError, RuntimeError):
            uid = None
        if uid:
            ids.append(uid)
    if made.get("id") and ids:
        gh.graphql(M_REQUEST, {"id": made["id"], "users": ids})
    return {**s, "opened": True, "release_pr": made.get("url"), "requested": s["approvers"] if ids else []}


def status_lines(goal: dict, rows: list[dict]) -> list[str]:
    from colab_knowledge import quiet  # noqa: PLC0415
    lines = [f"{goal['ref']}: {quiet(goal['title'])} (lead {goal['lead'] or 'none'}; {goal['branch']} -> {goal['release']})"]
    lines += [f"note: {n}" for n in goal["notes"]]
    for r in rows:
        if r["state"] == "open":
            state = "ready to merge" if r.get("ready") else "waits on " + "; ".join(r["waits"])
        else:
            state = r["state"]
        lines.append(f"- #{r['number']} {quiet(r['title'])} ({r['author']}): {state}")
    return lines
