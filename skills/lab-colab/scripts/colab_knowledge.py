"""The knowledge flow (sensein/lab-colab#47, section 1): knowledge is personal first; agents' recommendations surface
for review automatically as discussions in the meta repo's Knowledge category; two concurring reviews from two
different people other than the author admit a node to the lab graph; the rest goes to the lab review meeting.

Knowledge never goes through a PR. Restricted nodes never surface (they are counted only). Review verdicts are
reply comments carrying a marker, and the reviewer is GitHub's author of the comment, never a name in the text; an
edited comment does not count. A person and their agents count as one reviewer. BrainKB replaces the Discussions
staging once the lab's private space is ready.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import urllib.error
from datetime import datetime, timezone
from pathlib import Path

REQUIRED = ("statement", "grounding", "conditions", "tier", "confidence", "space")
CONDITIONS = ("data", "method", "checked", "produced_by")
NODE_MARK = re.compile(r"<!-- colab-knowledge id=(?P<id>[0-9a-f]{16}) author=(?P<author>[A-Za-z0-9-]+) dest=(?P<dest>lab|public) -->")
REVIEW_MARK = re.compile(r"<!-- colab-knowledge-review verdict=(?P<verdict>accept|reject|admit-fast-path) -->")
NODE_BLOCK = re.compile(r"```json\s*\n(?P<json>\{.*?\})\s*\n```", re.S)
GITHUB_REF = re.compile(r"^(?:https://github\.com/)?(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)(?:#|/(?:issues|pull)/)(?P<n>\d+)$")


def store_dir(org: str, login: str) -> Path:
    """The member's personal knowledge store: local, 0700, never shared."""
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", f"{org}-{login}".lower())[:120]
    return base / "lab-colab" / "knowledge" / safe


def node_id(node: dict) -> str:
    return hashlib.sha256(json.dumps({k: node.get(k) for k in ("statement", "grounding", "space")}, sort_keys=True).encode()).hexdigest()[:16]


# --------------------------------------------------------------------------- machine checks

def check(node: dict, config: dict, gh=None) -> dict:
    """The machine checks before a node may surface: required fields and production conditions, a curator, tier at
    least as strict as each GitHub source's tier, no leak or restricted name in its text. {"ok", "problems", "tier"}."""
    from colab import declared_tiers, repo_key, scan_text  # noqa: PLC0415
    from colab_policy import space_leads  # noqa: PLC0415
    from colab_sync import RANK, _strictest  # noqa: PLC0415
    problems: list[str] = []
    for f in REQUIRED:
        if node.get(f) in (None, "", []):
            problems.append(f"missing {f}")
    cond = node.get("conditions") if isinstance(node.get("conditions"), dict) else {}
    for c in CONDITIONS:
        if not cond.get(c):
            problems.append(f"production conditions: missing {c}")
    if node.get("tier") not in ("public", "lab", "restricted"):
        problems.append("tier must be public, lab or restricted")
    try:
        conf = float(node.get("confidence"))
        if not 0 <= conf <= 1:
            raise ValueError
    except (TypeError, ValueError):
        problems.append("confidence must be a number from 0 to 1")
    space = node.get("space")
    if space and space not in (config.get("spaces") or {}):
        problems.append(f"unknown space {space!r}")
    curator = node.get("curator") or (space_leads(config, space)[0] if space and space_leads(config, space) else "")
    if not curator:
        problems.append("no curator: name one, or give the space a lead")
    org = config["org"]["name"]
    declared = declared_tiers(config)
    floor = "public"
    for g in node.get("grounding") or []:
        m = GITHUB_REF.match(str(g).strip())
        if not m:
            continue
        key = repo_key(f"{m['owner']}/{m['repo']}", org)
        vis = None
        if gh is not None:
            try:
                meta = gh.get(f"/repos/{m['owner']}/{m['repo']}", conditional=False)
                vis = (meta or {}).get("visibility")
                if meta is None:
                    problems.append(f"source not found or not readable: {g}")
            except (urllib.error.URLError, OSError, ValueError):
                problems.append(f"source could not be checked: {g}")
        floor = _strictest(floor, declared.get(key), "lab" if vis in ("private", "internal") else None,
                           "restricted" if vis is None and gh is not None else None)
    tier = node.get("tier") if node.get("tier") in RANK else "restricted"
    if RANK[_strictest(tier, floor)] > RANK[tier]:
        problems.append(f"tier {tier} is looser than its sources ({floor})")
        tier = _strictest(tier, floor)
    patterns = dict((config.get("scan") or {}).get("patterns") or {})
    restricted_names = [r"(?i)(?<![A-Za-z0-9_.-])" + re.escape(k) + r"(?![A-Za-z0-9_-])"
                        for k, t in declared.items() if t == "restricted" and "/" not in k]
    if restricted_names:
        patterns["restricted_name"] = restricted_names
    hits = scan_text(json.dumps(node, ensure_ascii=False), patterns)
    if any(hits.values()):
        problems.append(f"leak scan: {hits}")
    return {"ok": not problems, "problems": problems, "tier": tier, "curator": curator}


# --------------------------------------------------------------------------- personal store

def capture(node: dict, config: dict, login: str, gh=None, now_t: datetime | None = None) -> dict:
    """Save a node to the member's personal store, with provenance and the check result. Personal knowledge needs
    no check to be kept; the check decides whether it may surface."""
    now_t = now_t or datetime.now(timezone.utc)
    nid = node_id(node)
    rec = {**node, "@id": f"kg:colab/{nid}", "@type": node.get("@type") or "Finding", "id": nid,
           "prov": {"wasAttributedTo": login, "generatedAtTime": now_t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    **(node.get("prov") or {})}}
    res = check(rec, config, gh)
    rec["check"] = res
    d = store_dir(config["org"]["name"], login)
    d.mkdir(parents=True, exist_ok=True)
    os.chmod(d, 0o700)
    path = d / f"{nid}.json"
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(json.dumps(rec, indent=1, sort_keys=True))
    return {"id": nid, "path": str(path), "check": res}


def personal(config: dict, login: str) -> list[dict]:
    d = store_dir(config["org"]["name"], login)
    out = []
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            out.append(json.loads(p.read_text()))
        except (OSError, ValueError):
            continue
    return out


# --------------------------------------------------------------------------- discussions

Q_CATEGORY = """query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id
  discussionCategories(first: 50) { nodes { id name slug } } } }"""
Q_DISCUSSIONS = """query($owner: String!, $name: String!, $cat: ID!, $after: String) { repository(owner: $owner, name: $name) {
  discussions(first: 50, after: $after, categoryId: $cat, orderBy: {field: CREATED_AT, direction: DESC}) {
    pageInfo { hasNextPage endCursor }
    nodes { id number title body closed url author { login } createdAt lastEditedAt
      comments(first: 100) { nodes { id body createdAt lastEditedAt url author { login } } } } } } }"""
M_CREATE = """mutation($repo: ID!, $cat: ID!, $title: String!, $body: String!) { createDiscussion(input: {repositoryId: $repo,
  categoryId: $cat, title: $title, body: $body}) { discussion { number url } } }"""
M_COMMENT = """mutation($id: ID!, $body: String!) { addDiscussionComment(input: {discussionId: $id, body: $body}) {
  comment { url } } }"""
M_CLOSE = """mutation($id: ID!) { closeDiscussion(input: {discussionId: $id, reason: OUTDATED}) { discussion { number } } }"""


def where(config: dict) -> tuple[str, str]:
    """(owner, repo) holding the knowledge discussions: `[knowledge] repo` (owner/name or name), else the meta repo."""
    org = config["org"]["name"]
    repo = str((config.get("knowledge") or {}).get("repo") or config["org"]["meta_repo"])
    return (repo.split("/", 1)[0], repo.split("/", 1)[1]) if "/" in repo else (org, repo)


def category(gh, config: dict) -> tuple[str, str]:
    """(repository id, category id) for the knowledge category (`[knowledge] category`, default "knowledge", in
    `[knowledge] repo`, default the meta repo). ValueError when it doesn't exist (an admin creates it in the browser)."""
    org, meta = where(config)
    want = str((config.get("knowledge") or {}).get("category") or "knowledge").lower()
    data = gh.graphql(Q_CATEGORY, {"owner": org, "name": meta}) or {}
    repo = data.get("repository") or {}
    for c in ((repo.get("discussionCategories") or {}).get("nodes") or []):
        if str(c.get("slug") or "").lower() == want or str(c.get("name") or "").lower() == want:
            return repo.get("id"), c["id"]
    raise ValueError(f"the {org}/{meta} Discussions have no {want!r} category yet: an admin adds it in the browser "
                     "(Discussions > Categories > New, open-ended discussion format)")


def discussions(gh, config: dict, cat: str, pages: int = 4) -> list[dict]:
    org, meta = where(config)
    out, after = [], None
    for _ in range(pages):
        data = gh.graphql(Q_DISCUSSIONS, {"owner": org, "name": meta, "cat": cat, "after": after}) or {}
        block = ((data.get("repository") or {}).get("discussions") or {})
        out += block.get("nodes") or []
        info = block.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            break
        after = info.get("endCursor")
    return out


def body_for(node: dict, author: str, dest: str) -> str:
    cond = node.get("conditions") or {}
    rows = "\n".join(f"| {k} | {str(cond.get(k, ''))[:200]} |" for k in CONDITIONS)
    links = "\n".join(f"- {g}" for g in node.get("grounding") or [])
    return (f"**{str(node.get('statement', ''))[:400]}**\n\n"
            f"`Affects: {node.get('space')} · Risk: knowledge others may rely on · Blocks or unblocks: — · "
            f"Review: two people other than the author, or the lab review`\n\n"
            f"Suggested destination: **{dest}** · tier {node.get('tier')} · confidence {node.get('confidence')} · "
            f"curator {node.get('check', {}).get('curator') or node.get('curator') or ''}\n\n"
            f"| Production condition | |\n|---|---|\n{rows}\n\nEvidence:\n{links}\n\n"
            "To review: `colab.py knowledge review <number> accept|reject --reason \"...\"` (a person and their agents "
            "count as one reviewer; the author can't review).\n\n"
            f"<details><summary>Node</summary>\n\n```json\n{json.dumps(node, indent=1, sort_keys=True)}\n```\n</details>\n\n"
            f"<!-- colab-knowledge id={node['id']} author={author} dest={dest} -->")


def surface(gh, config: dict, login: str, nid: str | None = None) -> list[dict]:
    """Surface the member's recommended nodes that pass the checks, each as one discussion (never twice). Restricted
    nodes stay personal. Returns what happened per node."""
    repo_id, cat = category(gh, config)
    existing = {m["id"] for d in discussions(gh, config, cat) for m in [NODE_MARK.search(str(d.get("body") or ""))] if m}
    out = []
    for node in personal(config, login):
        if nid and node.get("id") != nid:
            continue
        dest = node.get("recommend")
        if dest not in ("lab", "public"):
            continue
        res = node.get("check") or {}
        if node.get("id") in existing:
            out.append({"id": node["id"], "result": "already surfaced"})
        elif res.get("tier") == "restricted" or node.get("tier") == "restricted":
            out.append({"id": node["id"], "result": "restricted: stays personal"})
        elif not res.get("ok"):
            out.append({"id": node["id"], "result": "not surfaced: " + "; ".join(res.get("problems") or [])[:300]})
        else:
            title = f"[knowledge] {str(node.get('statement', ''))[:120]}"
            data = gh.graphql(M_CREATE, {"repo": repo_id, "cat": cat, "title": title, "body": body_for(node, login, dest)}) or {}
            d = ((data.get("createDiscussion") or {}).get("discussion") or {})
            out.append({"id": node["id"], "result": "surfaced", "number": d.get("number"), "url": d.get("url")})
    return out


def _find(gh, config: dict, number: int) -> tuple[dict, str]:
    _, cat = category(gh, config)
    for d in discussions(gh, config, cat):
        if int(d.get("number") or 0) == number:
            return d, cat
    raise ValueError(f"no knowledge discussion #{number}")


def status_of(d: dict, config: dict) -> dict:
    """Where one surfaced node stands, computed now: the reviews that count (unedited replies with a verdict marker,
    by people other than the author, one per person: their latest), and the outcome."""
    from colab_policy import space_leads  # noqa: PLC0415
    m = NODE_MARK.search(str(d.get("body") or ""))
    author = str((d.get("author") or {}).get("login") or "").lower()
    node = {}
    b = NODE_BLOCK.search(str(d.get("body") or ""))
    if b:
        try:
            node = json.loads(b["json"])
        except ValueError:
            node = {}
    latest: dict[str, dict] = {}
    ignored = 0
    for c in ((d.get("comments") or {}).get("nodes") or []):
        r = REVIEW_MARK.search(str(c.get("body") or ""))
        who = str((c.get("author") or {}).get("login") or "").lower()
        if not r:
            continue
        if not who or who == author or c.get("lastEditedAt") or str(c.get("createdAt") or "") < str(d.get("lastEditedAt") or ""):
            ignored += 1  # edited reviews, the author's own, and reviews of an earlier version of the node don't count
            continue
        latest[who] = {"verdict": r["verdict"], "at": c.get("createdAt"), "url": c.get("url")}
    accepts = sorted(w for w, v in latest.items() if v["verdict"] == "accept")
    rejects = sorted(w for w, v in latest.items() if v["verdict"] == "reject")
    leads = space_leads(config, node.get("space")) if node.get("space") else []
    fast = sorted(w for w, v in latest.items() if v["verdict"] == "admit-fast-path" and w in leads)
    dest = m["dest"] if m else "lab"
    if d.get("closed") and not latest:
        outcome = "withdrawn"
    elif dest == "public":
        outcome = "lab review (public promotion)"
    elif len(accepts) >= 2 and not rejects:
        outcome = "admitted"
    elif fast and not rejects:
        outcome = "admitted (fast path; listed at the next lab review)"
    elif len(rejects) >= 2 and not accepts:
        outcome = "kept personal"
    elif accepts and rejects:
        outcome = "lab review (reviewers disagree)"
    else:
        outcome = f"waiting for reviews ({len(accepts)} accept, {len(rejects)} reject)"
    return {"number": d.get("number"), "url": d.get("url"), "id": m["id"] if m else None, "author": author, "dest": dest,
            "accept": accepts, "reject": rejects, "fast_path": fast, "ignored_reviews": ignored, "outcome": outcome,
            "node": node, "closed": bool(d.get("closed"))}


def review(gh, config: dict, login: str, number: int, verdict: str, reason: str) -> dict:
    """Post one review reply. The author can't review their own node; a fast-path admission needs a lead of the node's
    space (the caller), and is listed at the next lab review."""
    from colab_policy import space_leads  # noqa: PLC0415
    if verdict not in ("accept", "reject", "admit-fast-path"):
        raise ValueError("verdict must be accept, reject or admit-fast-path")
    d, _ = _find(gh, config, number)
    st = status_of(d, config)
    if st["author"] == login.lower():
        raise ValueError("the author can't review their own node (a person and their agents count as one)")
    if verdict == "admit-fast-path" and login.lower() not in (space_leads(config, st["node"].get("space")) if st["node"].get("space") else []):
        raise ValueError("only a lead of the node's space can admit on the fast path")
    if not reason.strip():
        raise ValueError("give a reason")
    body = f"**{verdict}**: {reason.strip()[:1500]}\n\n<!-- colab-knowledge-review verdict={verdict} -->"
    gh.graphql(M_COMMENT, {"id": d["id"], "body": body})
    return {"number": number, "verdict": verdict}


def withdraw(gh, config: dict, login: str, number: int) -> dict:
    d, _ = _find(gh, config, number)
    if str((d.get("author") or {}).get("login") or "").lower() != login.lower():
        raise ValueError("only the author can withdraw a node")
    gh.graphql(M_CLOSE, {"id": d["id"]})
    return {"number": number, "withdrawn": True}


def graph(gh, config: dict) -> dict:
    """The lab graph: every admitted node, as JSON-LD, with its reviewers as provenance."""
    _, cat = category(gh, config)
    nodes = []
    for d in discussions(gh, config, cat):
        st = status_of(d, config)
        if st["outcome"].startswith("admitted") and st["node"]:
            nodes.append({**st["node"], "admittedBy": st["accept"] or st["fast_path"], "discussion": st["url"]})
    return {"@context": {"kg": "https://github.com/sensein/lab-colab/knowledge#"}, "@graph": nodes}
