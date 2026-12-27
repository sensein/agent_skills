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
`<!-- colab-piece-review verdict=pass|changes sha=<head sha> base=<base branch> session=<id> -->`, by a member who is
not a bot, for the PR's current head and current base (a piece reviewed while stacked on another piece is reviewed
again once retargeted). The design asks for an agent in another session, ideally another member's: a review by
another member counts outright; a review by the author's own agent counts only when it names a session other than
the one in the PR body (`<!-- colab-session=<id> -->`), and is shown as self-attested, since sessions can't be
verified. A member who pushed commits to the PR did not only review it, so their "pass" does not count. A "changes"
verdict counts from anyone, the author included, and stands on that commit until the same reviewer takes it back.

Nothing here merges into a release path: a piece whose base is a release branch is never "ready"."""
from __future__ import annotations

import re
import urllib.error

from colab_policy import _norm, group_leads, matches_release, release_paths, scope_of, space_leads

BLOCK = re.compile(r"```stack[ \t]*\r?\n(?P<body>.*?)```", re.S)
PIECE_MARK = re.compile(r"(?m)^<!-- colab-piece-review verdict=(?P<verdict>pass|changes) sha=(?P<sha>[0-9a-f]{40})"
                        r" base=(?P<base>[A-Za-z0-9._/-]{1,200})(?: session=(?P<session>[A-Za-z0-9_.:-]{1,80}))? -->\s*\Z")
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
    if members is None or _norm((it.get("user") or {}).get("login")) not in members:
        raise ValueError("a Goal must be opened by a member (or the member list couldn't be read)")
    if matches_release(plan["branch"], release_paths(gh, config, plan["repo"])):
        raise ValueError(f"the integration branch {plan['branch']} is a release path of {plan['repo']}")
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


# --------------------------------------------------------------------------- stacks as one unit
# A stack is listed as one stack, never as its separate PRs: on the board (its Goal stands for it), in `inbox` and in
# `unblock`. Two kinds are recognised, both from GitHub's own base and head branches:
#   - a planned stack: PRs whose base is an open Goal's integration branch, and the PRs stacked on those;
#   - a chain: two or more PRs in one repo where one's base is another's head branch (same repo, not a fork).

def pr_refs(item: dict) -> dict | None:
    """Base, head and head repo of a PR, from a REST pull (base.ref, head.ref, head.repo.full_name) or from an item
    annotated by colab_threads.last_speakers_bulk (base_ref, head_ref, head_repo). None when they are not known."""
    if isinstance(item.get("base"), dict) or isinstance(item.get("head"), dict):
        base = str((item.get("base") or {}).get("ref") or "")
        head = str((item.get("head") or {}).get("ref") or "")
        head_repo = str(((item.get("head") or {}).get("repo") or {}).get("full_name") or "")
    elif "base_ref" in item:
        base, head, head_repo = str(item.get("base_ref") or ""), str(item.get("head_ref") or ""), str(item.get("head_repo") or "")
    else:
        return None
    return {"base": base, "head": head, "head_repo": head_repo} if base else None


LONG_LIVED = re.compile(r"(?i)^(main|master|develop|devel|dev|trunk|gh-pages|release|releases?/.*|integration/.*|stack/.*|hotfix/.*)$")
CHAIN_FANOUT = 3  # a branch with more open PRs on it than this is a shared base (gitflow), not a stack piece


def goal_branch_ok(branch: str) -> bool:
    """A Goal's integration branch may be `stack/...` or any short-lived name, never a long-lived one such as main or
    develop: a Goal naming one would hide every PR into it."""
    return bool(branch) and (branch.lower().startswith("stack/") or not LONG_LIVED.match(branch))


def stack_groups(prs: list[dict], goals: list[dict] | None = None) -> dict:
    """Group PRs into stacks. `prs`: {"repo": owner/name, "number", "base", "head", "head_repo", "url"?, "title"?,
    "state"?}; `goals`: open Goals as from open_goals ({"ref", "repo", "branch", "url", "title"}).
    Returns {"stacks": [{"key", "repo", "goal", "goal_url", "base", "numbers" (base order), "urls", "open"}],
    "of": {"owner/name#n": stack key}}. A PR in no stack is in neither."""
    goals = [g for g in goals or [] if goal_branch_ok(str(g.get("branch") or ""))]
    by_repo: dict[str, list[dict]] = {}
    for p in prs:
        if p.get("repo") and p.get("number") is not None and p.get("base"):
            by_repo.setdefault(str(p["repo"]).lower(), []).append(p)
    stacks: list[dict] = []
    of: dict[str, str] = {}
    for repo, rows in by_repo.items():
        rows = list({int(r["number"]): r for r in rows}.values())
        def own(r: dict) -> bool:  # head in this repo (not a fork; a deleted fork's head is unknown, so not)
            return str(r.get("head_repo") or "").lower() == repo
        def live(r: dict) -> bool:
            return str(r.get("state") or "open").lower() == "open"
        fanout: dict[str, int] = {}
        for r in rows:
            if live(r):
                fanout[str(r["base"])] = fanout.get(str(r["base"]), 0) + 1
        # a chain links open PRs only, both heads in this repo, never through a long-lived or widely shared branch
        heads = {str(r["head"]): r for r in rows if r.get("head") and own(r) and live(r)
                 and not LONG_LIVED.match(str(r["head"])) and fanout.get(str(r["head"]), 0) <= CHAIN_FANOUT}
        parent = {int(r["number"]): int(r["number"]) for r in rows}
        def find(n: int) -> int:
            while parent[n] != n:
                parent[n] = parent[parent[n]]
                n = parent[n]
            return n
        for r in rows:  # child's base is the parent's head
            up = heads.get(str(r["base"])) if own(r) and live(r) else None
            if up is not None and int(up["number"]) != int(r["number"]):
                parent[find(int(r["number"]))] = find(int(up["number"]))
        goal_of = {g["branch"]: g for g in goals if str(g.get("repo") or "").lower() == repo and g.get("branch")}
        comps: dict[int, list[dict]] = {}
        for r in rows:
            comps.setdefault(find(int(r["number"])), []).append(r)
        for comp in comps.values():
            nums = {int(r["number"]) for r in comp}
            roots = [r for r in comp if not (heads.get(str(r["base"])) and int(heads[str(r["base"])]["number"]) in nums
                                             and int(heads[str(r["base"])]["number"]) != int(r["number"]))]
            goal = next((goal_of[str(r["base"])] for r in roots if str(r["base"]) in goal_of), None)
            if len(comp) < 2 and goal is None:
                continue
            order: list[dict] = []
            level = sorted(roots, key=lambda r: int(r["number"]))
            placed: set[int] = set()
            while level:  # base order: each piece after the one it is stacked on
                nxt = []
                for r in level:
                    if int(r["number"]) in placed:
                        continue
                    placed.add(int(r["number"]))
                    order.append(r)
                    nxt += [c for c in comp if str(c["base"]) == str(r.get("head")) and int(c["number"]) not in placed
                            and heads.get(str(r.get("head"))) is r]
                level = sorted(nxt, key=lambda r: int(r["number"]))
            order += sorted((r for r in comp if int(r["number"]) not in placed), key=lambda r: int(r["number"]))
            base = str(roots[0]["base"]) if roots else str(order[0]["base"])
            key = goal["ref"] if goal else f"{repo}@{base}#{order[0]['number']}"
            if goal and any(s["key"] == key for s in stacks):  # a Goal with several roots: one stack
                st = next(s for s in stacks if s["key"] == key)
                st["numbers"] += [int(r["number"]) for r in order]
                st["urls"] += [r.get("url") or "" for r in order]
                st["open"] += sum(str(r.get("state") or "open") == "open" for r in order)
            else:
                stacks.append({"key": key, "repo": repo, "goal": goal["ref"] if goal else "", "goal_url": (goal or {}).get("url") or "",
                               "title": (goal or {}).get("title") or "", "base": base,
                               "numbers": [int(r["number"]) for r in order], "urls": [r.get("url") or "" for r in order],
                               "open": sum(str(r.get("state") or "open") == "open" for r in order)})
            for r in order:
                of[f"{repo}#{int(r['number'])}"] = key
    return {"stacks": stacks, "of": of}


def stack_label(st: dict) -> str:
    """One line for a stack: its Goal when planned, else the repo and the PR range in base order."""
    nums = st["numbers"]
    span = f"#{nums[0]}" if len(nums) == 1 else f"#{nums[0]}..#{nums[-1]}"
    what = f"stack of {len(nums)} PR{'s' if len(nums) != 1 else ''} ({span}, base order)"
    return f"{st['goal']} {what}" if st.get("goal") else f"{st['repo']} {what} onto {st['base']}"


def open_goals(gh, config: dict, members: set[str] | None, budget=None) -> list[dict]:
    """Open Goals in the org with a ```stack block (repo and branch), opened by a member: two searches (issue type
    Goal, label goal). Only members' Goals count, so text from outside never hides PRs from the board. A failed search
    gives what the other found."""
    import urllib.parse  # noqa: PLC0415
    org = config["org"]["name"]
    seen: dict[str, dict] = {}
    for qual in ("type:Goal", "label:goal"):
        if budget is not None:
            budget.spend()
        try:
            res = gh.get(f"/search/issues?q={urllib.parse.quote(f'org:{org} is:issue is:open {qual}')}&per_page=100",
                         conditional=False) or {}
        except (urllib.error.URLError, OSError):
            continue
        for it in (res.get("items") or []) if isinstance(res, dict) else []:
            if members is None or _norm((it.get("user") or {}).get("login")) not in members:
                continue
            m = BLOCK.search(str(it.get("body") or ""))
            if not m:
                continue
            plan = {}
            for line in m["body"].splitlines():
                k, _, v = line.partition(":")
                if k.strip() in ("repo", "branch") and v.strip():
                    plan[k.strip()] = v.strip()
            if not plan.get("repo") or not BRANCH.fullmatch(plan.get("branch", "")) or ".." in plan["branch"] \
                    or not goal_branch_ok(plan["branch"]):
                continue
            if plan["repo"].split("/")[0].lower() != org.lower():
                continue
            full = "/".join(str(it.get("repository_url") or "").split("/")[-2:])
            ref = f"{full}#{it.get('number')}"
            seen[ref] = {"ref": ref, "repo": plan["repo"].lower(), "branch": plan["branch"], "url": it.get("html_url") or "",
                         "title": it.get("title") or "", "node_id": it.get("node_id") or ""}
    return list(seen.values())


# --------------------------------------------------------------------------- pieces

def _ci(gh, config: dict, repo: str, sha: str) -> str:
    """pass, pending, fail, or none. With `[stack] required_checks`, each named check must have a successful run.
    Otherwise every check run (all pages) and commit status must have finished well, every GitHub Actions suite must
    be complete, and at least one check run must exist (a lone commit status, which anyone with push access can
    post, is not CI)."""
    runs: list = []
    for page in range(1, 11):
        data = gh.get(f"/repos/{repo}/commits/{sha}/check-runs?per_page=100&page={page}", conditional=False) or {}
        batch = [r for r in data.get("check_runs") or [] if isinstance(r, dict)]
        runs += batch
        if len(batch) < 100 or len(runs) >= int(data.get("total_count") or 0):
            break
    else:
        return "pending"  # more runs than we read: not decided
    status = gh.get(f"/repos/{repo}/commits/{sha}/status", conditional=False) or {}
    suites = (gh.get(f"/repos/{repo}/commits/{sha}/check-suites?per_page=100", conditional=False) or {}).get("check_suites") or []

    def state(r: dict) -> str:
        return str(r.get("conclusion") or (r.get("status") if r.get("status") != "completed" else "") or "pending")
    required = [str(x) for x in ((config.get("stack") or {}).get("required_checks") or [])]
    if required:
        by_name = {}
        for r in runs:
            by_name.setdefault(str(r.get("name")), []).append(state(r))
        if any(n not in by_name for n in required):
            return "pending"
        got = [s for n in required for s in by_name[n]]
        return "pending" if any(s not in CI_OK and s not in ("failure", "cancelled", "timed_out", "action_required") for s in got) \
            else ("pass" if all(s in CI_OK for s in got) else "fail")
    if not runs:
        return "none"
    states = [state(r) for r in runs] + [str(s.get("state") or "") for s in status.get("statuses") or [] if isinstance(s, dict)]
    actions_open = any(isinstance(x, dict) and str(((x.get("app") or {}).get("slug")) or "") == "github-actions"
                       and x.get("status") != "completed" for x in suites)
    if actions_open or any(s in ("queued", "in_progress", "pending", "waiting", "requested", "") for s in states):
        return "pending"
    return "pass" if all(s in CI_OK for s in states) else "fail"


def _scan(gh, config: dict, repo: str, number: int) -> dict:
    """The secrets/paths/participant scan over the piece's diff. Unscanned files (binary, too large, or past the
    listing limit) make it "unscanned", which is never clean."""
    from colab import scan_text  # noqa: PLC0415
    patterns = (config.get("scan") or {}).get("patterns") or {}
    if not patterns:
        return {"state": "unscanned", "why": "no [scan] patterns in the config"}
    try:
        files = _pages(gh, f"/repos/{repo}/pulls/{number}/files", limit=30)
    except ValueError:
        return {"state": "unscanned", "why": "too many files to list"}
    hits: dict[str, int] = {}
    unscanned = []
    for f in files:
        if not isinstance(f, dict):
            continue
        quiet_ok = f.get("status") == "removed" or (f.get("status") == "renamed" and int(f.get("changes") or 0) == 0)
        if f.get("patch") is None and not quiet_ok:
            unscanned.append(str(f.get("filename")))  # binary, too large, or otherwise without a diff
            continue
        text = "\n".join([str(f.get("filename") or ""), str(f.get("previous_filename") or ""), str(f.get("patch") or "")])
        for k, v in scan_text(text, patterns).items():
            hits[k] = hits.get(k, 0) + v
    if unscanned:
        return {"state": "unscanned", "why": f"no diff for {', '.join(unscanned[:5])}"}
    return {"state": "clean" if not any(hits.values()) else "hits", "hits": hits}


def _review(gh, repo: str, pr: dict, members: set[str] | None) -> dict:
    """The counted piece review of the PR's current head and base. Of each reviewer the newest verdict counts, and one
    open `changes` stands until that reviewer takes it back, whatever others say. "session" ids do not split a reviewer:
    a login is one."""
    from colab_threads import is_bot  # noqa: PLC0415
    author = _norm((pr.get("user") or {}).get("login"))
    sha = str((pr.get("head") or {}).get("sha") or "")
    base = str((pr.get("base") or {}).get("ref") or "")
    own = SESSION_MARK.search(str(pr.get("body") or ""))
    newest: dict[str, dict] = {}
    ignored = []
    wrote: set[str] | None = None
    try:
        comments = _pages(gh, f"/repos/{repo}/issues/{pr['number']}/comments")
    except ValueError:
        return {"review": None, "ignored": [{"by": "", "why": "too many comments to read; review it again in a new PR"}]}
    for c in sorted(comments, key=lambda c: str(c.get("created_at") or "")):
        m = PIECE_MARK.search(str(c.get("body") or ""))
        if not m:
            continue
        who = _norm((c.get("user") or {}).get("login"))
        why = None
        self_attested = False
        if str((c.get("user") or {}).get("type") or "") == "Bot" or is_bot({"login": who}):
            why = "a bot"
        elif members is None or who not in members:
            why = "not a member (or the member list is unknown)"
        elif c.get("updated_at") and c.get("updated_at") != c.get("created_at") and m["verdict"] == "pass":
            why = "edited"
        elif m["sha"] != sha:
            why = "for an earlier commit"
        elif m["base"] != base:
            why = f"given against base {m['base']}; the base is now {base}"
        elif who == author and m["verdict"] == "pass":
            if not own or not m["session"] or m["session"] == own["session"]:
                why = "the author's own session (an agent in another session, or another member, must review)"
            self_attested = True
        elif m["verdict"] == "pass":
            wrote = _commit_authors(gh, repo, pr["number"]) if wrote is None else wrote
            if who in wrote or "" in wrote:
                why = "pushed commits to it" if who in wrote else "who wrote its commits couldn't be read"
        if why:
            ignored.append({"by": who, "why": why})
            continue
        newest.pop(who, None)
        newest[who] = {"verdict": m["verdict"], "by": who, "url": c.get("html_url"), "at": c.get("created_at"),
                       "self_attested": self_attested}
    counted = list(newest.values())
    return {"review": ([r for r in counted if r["verdict"] != "pass"] or counted or [None])[-1], "ignored": ignored}


def _commit_authors(gh, repo: str, number: int) -> set[str]:
    """Who wrote the PR's commits; "" is in it when that couldn't be read. GitHub's own merges of the base don't count."""
    try:
        commits = _pages(gh, f"/repos/{repo}/pulls/{number}/commits", limit=3)
    except (ValueError, OSError, urllib.error.URLError):
        return {""}
    out = set() if commits and len(commits) < 250 else {""}  # GitHub lists 250 at most
    for c in commits:
        if len(c.get("parents") or []) > 1 and _norm((c.get("committer") or {}).get("login")) == "web-flow":
            continue
        out |= {who for k in ("author", "committer") if (who := _norm((c.get(k) or {}).get("login"))) and who != "web-flow"}
    return out


def pieces(gh, config: dict, goal: dict, members: set[str] | None, detail: bool = True) -> list[dict]:
    """Every PR into the integration branch (and open PRs stacked on those), base order, with what it waits on."""
    repo = goal["repo"]
    rp = release_paths(gh, config, repo)
    out = []
    prs = _pages(gh, f"/repos/{repo}/pulls?state=all&base={goal['branch']}")
    heads = {str((p.get("head") or {}).get("ref") or "") for p in prs if p.get("state") == "open"
             and str(((p.get("head") or {}).get("repo") or {}).get("full_name") or "").lower() == repo.lower()}
    heads = {h for h in heads if h and not matches_release(h, rp) and h not in (goal["branch"], goal["release"])}
    for h in sorted(heads):  # pieces stacked on an open piece (same repo): listed, never ready until retargeted
        prs += [p for p in _pages(gh, f"/repos/{repo}/pulls?state=open&base={h}")]
    for p in sorted(prs, key=lambda p: p.get("number") or 0):
        n = p.get("number")
        base = str((p.get("base") or {}).get("ref") or "")
        merged = bool(p.get("merged_at"))
        row = {"number": n, "title": p.get("title") or "", "author": _norm((p.get("user") or {}).get("login")),
               "url": p.get("html_url"), "base": base, "head": str((p.get("head") or {}).get("ref") or ""),
               "sha": str((p.get("head") or {}).get("sha") or ""), "node_id": p.get("node_id"),
               "state": "merged" if merged else str(p.get("state") or ""), "waits": [],
               "merge_sha": p.get("merge_commit_sha"), "merged_at": p.get("merged_at"),
               "head_repo": str(((p.get("head") or {}).get("repo") or {}).get("full_name") or "")}
        if row["state"] == "open" and detail:
            if base != goal["branch"]:
                row["waits"].append(f"stacked on {base}: merges after that piece, once retargeted")
            if matches_release(base, rp):
                row["waits"].append("its base is a release path: never merged here")
            full = gh.get(f"/repos/{repo}/pulls/{n}", conditional=False) or {}
            row["ci"] = _ci(gh, config, repo, row["sha"])
            if row["ci"] != "pass":
                row["waits"].append({"none": "no CI ran (CI is required)", "pending": "CI is running", "fail": "CI fails"}[row["ci"]])
            row["scan"] = _scan(gh, config, repo, n)
            if row["scan"]["state"] != "clean":
                row["waits"].append(f"scan: {row['scan']['state']}")
            rv = _review(gh, repo, {**p, "body": full.get("body", p.get("body")), "base": full.get("base") or p.get("base")}, members)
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

def review_body(verdict: str, sha: str, reason: str, session: str | None, base: str = "") -> str:
    """The review reply for one commit and base; the CLI refuses unless that commit is the one the reviewer checked."""
    if verdict not in ("pass", "changes"):
        raise ValueError("verdict must be pass or changes")
    if not re.fullmatch(r"[0-9a-f]{40}", sha or ""):
        raise ValueError("the piece's head sha is needed")
    if not reason.strip():
        raise ValueError("give a reason: what you checked")
    if not BRANCH.fullmatch(base or ""):
        raise ValueError("the piece's base branch is needed")
    if session is not None and not re.fullmatch(r"[A-Za-z0-9_.:-]{1,80}", session):
        raise ValueError("session ids are letters, digits and ._:-")
    from colab_knowledge import _clean, quiet  # noqa: PLC0415
    tail = f" sha={sha} base={base}" + (f" session={session}" if session else "")
    return f"**piece review: {verdict}**: {quiet(_clean(reason, 1500))}\n\n<!-- colab-piece-review verdict={verdict}{tail} -->"


def merge_ready(gh, config: dict, goal: dict, members: set[str] | None, act: bool = False) -> dict:
    """Merge every ready piece into the integration branch, base order. Each piece's base is re-read just before its
    merge; open PRs stacked on it are retargeted only after it merged (so a failed merge leaves them as they were; they
    need a review against the new base before they can merge). One failure doesn't stop the others. Dry run unless
    `act`."""
    rows = pieces(gh, config, goal, members)
    done, planned, failed = [], [], []
    for r in rows:
        if r["state"] != "open" or not r.get("ready"):
            continue
        # Only same-repo pieces have children, and only the piece author's own stacked PRs are moved: a shared branch's
        # other PRs are listed for their authors to retarget by hand.
        stacked = [c for c in rows if c["state"] == "open" and c["base"] == r["head"]
                   and r["head_repo"].lower() == goal["repo"].lower() and c["head_repo"].lower() == goal["repo"].lower()]
        children = [c for c in stacked if c["author"] == r["author"]]
        step = {"number": r["number"], "retarget": [c["number"] for c in children]}
        if len(stacked) > len(children):
            step["retarget_by_hand"] = [c["number"] for c in stacked if c not in children]
        if not act:
            planned.append(step)
            continue
        try:
            now = gh.get(f"/repos/{goal['repo']}/pulls/{r['number']}", conditional=False) or {}
            if str((now.get("base") or {}).get("ref") or "") != goal["branch"] or str((now.get("head") or {}).get("sha") or "") != r["sha"]:
                raise ValueError("its base or head changed since it was checked")
            res = gh.graphql(M_MERGE, {"id": r["node_id"], "sha": r["sha"]}) or {}
            step["merged"] = bool(((res.get("mergePullRequest") or {}).get("pullRequest") or {}).get("merged"))
            if not step["merged"]:
                raise ValueError("GitHub did not merge it")
            for c in children:
                try:
                    gh.graphql(M_RETARGET, {"id": c["node_id"], "base": goal["branch"]})
                except (RuntimeError, OSError, urllib.error.URLError) as err:
                    step.setdefault("retarget_errors", []).append({"number": c["number"], "error": str(err)[:160]})
            done.append(step)
        except (ValueError, RuntimeError, OSError, urllib.error.URLError) as err:
            failed.append({**step, "error": str(err)[:200]})
    waiting = [{"number": r["number"], "waits": r["waits"]} for r in rows if r["state"] == "open" and not r.get("ready")]
    out = {"goal": goal["ref"], "branch": goal["branch"], "waiting": waiting}
    if act:
        out.update(merged=done, failed=failed)
    else:
        out["would_merge"] = planned
    return out


def approvers(gh, config: dict, goal: dict, authors: set[str], members: set[str] | None = None) -> tuple[list[str], str]:
    """Who gives the human pass when the stack enters its release: a lead of the repo's scope (group leads for a
    group-wide or tracked repo, else its spaces' leads), never an author of a piece."""
    scope = scope_of(config, goal["repo"])
    rp = release_paths(gh, config, goal["repo"])
    if scope["group"] or rp.get("tracked") or not scope["spaces"]:
        pool, why = group_leads(config, gh)[0], "group leads"
    else:
        pool, why = sorted({x for s in scope["spaces"] for x in space_leads(config, s)}), f"leads of {', '.join(scope['spaces'])}"
    pool = set(pool) & members if members is not None else set()  # unknown member list: no one, fail closed
    return sorted(pool - authors), why + " who are members (authors of the stack's pieces excluded)"


def release_summary(gh, config: dict, goal: dict, members: set[str] | None) -> dict:
    """The one human pass: the merged pieces in merge order, any commits on the integration branch that no piece
    brought in (direct pushes: a blocker), self-attested piece reviews flagged, and the approvers."""
    rows = pieces(gh, config, goal, members, detail=False)
    merged = sorted((r for r in rows if r["state"] == "merged" and r["base"] == goal["branch"]), key=lambda r: str(r["merged_at"] or ""))
    open_ = [r for r in rows if r["state"] == "open"]
    authors = {r["author"] for r in merged}
    who, why = approvers(gh, config, goal, authors, members)
    existing = [p for p in _pages(gh, f"/repos/{goal['repo']}/pulls?state=open&base={goal['release']}")
                if str((p.get("head") or {}).get("ref") or "") == goal["branch"]
                and str(((p.get("head") or {}).get("repo") or {}).get("full_name") or "").lower() == goal["repo"].lower()]
    blockers = list(goal["notes"]) if not goal["lead_ok"] else []
    if open_:
        blockers.append(f"{len(open_)} pieces still open: " + ", ".join(f"#{r['number']}" for r in open_))
    if not who:
        blockers.append("no eligible approver: no lead of the scope is a member who didn't author a piece")
    cmp = gh.get(f"/repos/{goal['repo']}/compare/{goal['release']}...{goal['branch']}", conditional=False)
    if not isinstance(cmp, dict) or "commits" not in cmp:
        blockers.append(f"{goal['branch']} couldn't be compared with {goal['release']}; check it by hand")
        cmp = {}
    commits = [c for c in cmp.get("commits") or [] if isinstance(c, dict)]
    known = {r["merge_sha"] for r in merged if r["merge_sha"]}
    stray = [str(c.get("sha") or "")[:10] for c in commits if c.get("sha") not in known]
    if int(cmp.get("total_commits") or len(commits)) > len(commits):
        blockers.append("the integration branch has more commits than GitHub lists; check it by hand")
    if stray:
        blockers.append(f"{len(stray)} commits on {goal['branch']} came from no reviewed piece: {', '.join(stray[:10])}")
    for r in merged:
        try:
            p = gh.get(f"/repos/{goal['repo']}/pulls/{r['number']}", conditional=False) or {}
            rv = _review(gh, goal["repo"], p, members)["review"] if p else None
        except (ValueError, RuntimeError, OSError, urllib.error.URLError):
            rv = None
        r["piece_review"] = "none found" if not rv else (f"{rv['by']} (self-attested session)" if rv["self_attested"] else rv["by"])
        if rv and rv["verdict"] != "pass":
            r["piece_review"] = "none found"  # its latest counted review asks for changes
    unreviewed = [f"#{r['number']}" for r in merged if r["piece_review"] == "none found"]
    if unreviewed:
        blockers.append(f"merged without a passing piece review: {', '.join(unreviewed)} (review them now with `stack review`)")
    from colab_knowledge import quiet  # noqa: PLC0415
    lines = [f"Goal: {goal['ref']} ({quiet(goal['title'])}), lead {goal['lead'] or 'none'}.", "",
             f"Human pass: one look at the stack as a whole, in merge order, against the plan; one summary comment. "
             f"Approvers: {', '.join(who) or 'none'} ({why}).", "", "| Piece | Author | Piece review | |", "|---|---|---|---|"]
    lines += [f"| #{r['number']} | {r['author']} | {r['piece_review']} | {quiet(r['title'])} |" for r in merged]
    return {"goal": goal["ref"], "release": goal["release"], "branch": goal["branch"], "approvers": who, "why": why,
            "merged": [r["number"] for r in merged], "open": [r["number"] for r in open_], "blockers": blockers,
            "stray_commits": stray, "release_pr": (existing[0].get("html_url") if existing else None), "body": "\n".join(lines)}


def open_release(gh, config: dict, goal: dict, members: set[str] | None) -> dict:
    """Open the PR from the integration branch into the release branch, with the summary, and request reviews from
    the approvers. Refused while pieces are open, the goal has no lead, or no one may approve."""
    s = release_summary(gh, config, goal, members)
    if s["release_pr"]:
        return {**s, "opened": False, "note": "a release PR is already open"}
    if s["blockers"]:
        raise ValueError("not ready for the release pass: " + "; ".join(s["blockers"]))
    import colab_order as co  # noqa: PLC0415
    co.keep_names(config, goal["repo"], goal["title"], s["body"])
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
    request_error = None
    if made.get("id") and ids:
        try:
            gh.graphql(M_REQUEST, {"id": made["id"], "users": ids})
        except (urllib.error.URLError, OSError, RuntimeError) as err:
            ids, request_error = [], str(err)[:200]
    return {**s, "opened": True, "release_pr": made.get("url"), "requested": s["approvers"] if ids else [],
            **({"request_error": request_error} if request_error else {})}


def status_lines(goal: dict, rows: list[dict]) -> list[str]:
    from colab_knowledge import quiet  # noqa: PLC0415
    lines = [f"{goal['ref']}: {quiet(goal['title'])} (lead {goal['lead'] or 'none'}; {goal['branch']} -> {goal['release']})"]
    lines += [f"note: {n}" for n in goal["notes"]]
    for r in rows:
        if r["state"] == "open":
            state = "ready to merge" if r.get("ready") else "waits on " + "; ".join(r["waits"])
            if r.get("review") and r["review"].get("self_attested"):
                state += " (piece review self-attested: the author's agent in another session)"
        else:
            state = r["state"]
        lines.append(f"- #{r['number']} {quiet(r['title'])} ({r['author']}): {state}")
    return lines
