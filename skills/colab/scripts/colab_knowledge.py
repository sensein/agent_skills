"""The knowledge flow (sensein/lab-colab#47, section 1): knowledge is personal first; agents' recommendations surface
for review automatically as discussions in the meta repo's Knowledge category; two concurring votes from two
different people (anyone with access, the finder and poster included) admit a node to the lab graph; the rest goes to
the lab review meeting. A vote is a 👍 or 👎 reaction on the post (a 👎 wants a reply giving the reason), or a reply
written by `colab.py knowledge review`.

Knowledge never goes through a PR. Restricted nodes never surface. Integrity rules:
- node text is sanitised before it is posted (no HTML comments, no code fences, one line per field, capped), and the
  node's marker and JSON are read only from the end of the discussion body, so text inside a node can't forge them;
- a surfaced node is re-checked before it counts: its marker is present, its id matches its own hash, its marker's
  author is the discussion's author, its tier isn't restricted, a public promotion is public tier, and the machine
  checks pass;
- a vote is GitHub's record of who reacted or replied (never a name in text): a lab member (or a former one), not a
  bot or an outside collaborator; one per person (their latest reaction or review), and an edited review reply voids
  that person's review;
- a closed discussion is withdrawn, whatever its reviews.
A person and their agents act through one login, so they count as one reviewer. Labels (`k-group`, `k-public`,
`k-personal` by default) are set for browsing; the marker stays authoritative. BrainKB replaces the Discussions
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
FIELDS = ("@type", "id", "statement", "grounding", "space", "tier", "confidence", "conditions", "curator", "recommend",
          "blocks", "prov")
NODE_MARK = re.compile(r"<!-- colab-knowledge id=(?P<id>[0-9a-f]{16}) author=(?P<author>[A-Za-z0-9-]+) dest=(?P<dest>lab|public|project) -->\s*\Z")
REVIEW_MARK = re.compile(r"<!-- colab-knowledge-review verdict=(?P<verdict>accept|reject|admit-fast-path) -->\s*\Z")
NODE_BLOCK = re.compile(r"```json\n(?P<json>\{[^\n]*\})\n```\n</details>\s*\n\s*<!-- colab-knowledge [^\n]*-->\s*\Z")
GITHUB_URL = re.compile(r"^https?://github\.com/(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)(?:[/#?].*)?$")
SHORT_REF = re.compile(r"^(?P<owner>[A-Za-z0-9_.-]+)/(?P<repo>[A-Za-z0-9_.-]+)#\d+$")
WEB_URL = re.compile(r"^https?://[^\s/]+\.[^\s/]+(?:/\S*)?$")
MAX_GROUNDING, MAX_LEN, STATEMENT_MAX, CONDITION_MAX = 20, 300, 1000, 600
DEFAULT_LABELS = {"lab": "k-group", "public": "k-public", "personal": "k-personal", "project": "k-project"}
DESTS = ("lab", "public", "project")
LABEL_COLORS = {"k-group": "1d76db", "k-public": "0e8a16", "k-personal": "c5def5", "k-project": "fbca04"}


def store_dir(org: str, login: str) -> Path:
    """The member's personal knowledge store: local, 0700, never shared."""
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    safe = re.sub(r"[^A-Za-z0-9._-]", "-", f"{org}-{login}".lower())[:120]
    return base / "lab-colab" / "knowledge" / safe


def _clean(text, cap: int = MAX_LEN) -> str:
    """One line, no HTML comment or code fence, capped: text from a node can never forge a marker or a block."""
    t = " ".join(str(text or "").split())
    t = t.replace("<!--", "&lt;!--").replace("-->", "--&gt;").replace("```", "'''")
    return t[:cap]


def sanitise(node: dict) -> dict:
    """The fields that may be posted, cleaned. `id` is recomputed on the cleaned content."""
    out = {k: node[k] for k in FIELDS if k in node}
    for k in ("statement", "space", "tier", "curator", "recommend", "@type"):
        if k in out:
            out[k] = _clean(out[k], STATEMENT_MAX if k == "statement" else 80)
    out["grounding"] = [_clean(g) for g in (node.get("grounding") or [])][:MAX_GROUNDING]
    out["conditions"] = {c: _clean((node.get("conditions") or {}).get(c), CONDITION_MAX) for c in CONDITIONS} \
        if isinstance(node.get("conditions"), dict) else {}
    out["blocks"] = [_clean(b, 40).lstrip("@").lower() for b in (node.get("blocks") or [])][:5]
    if isinstance(out.get("prov"), dict):
        out["prov"] = {k: _clean(v, 120) for k, v in out["prov"].items() if isinstance(v, (str, int, float))}
    out["id"] = node_id(out)
    return out


def node_id(node: dict) -> str:
    """A hash of what the node claims, its scope and its conditions: a changed claim is a new node."""
    keys = ("statement", "grounding", "space", "tier", "conditions")
    return hashlib.sha256(json.dumps({k: node.get(k) for k in keys}, sort_keys=True).encode()).hexdigest()[:16]


def attributed_to(node: dict) -> str:
    return str(((node.get("prov") or {}) if isinstance(node.get("prov"), dict) else {}).get("wasAttributedTo") or "").lower()


# --------------------------------------------------------------------------- machine checks

def _memo(gh) -> dict:
    """A per-client cache for one run: repo lookups, the group leads, the outside collaborators."""
    if gh is None:
        return {}
    try:
        return gh.__dict__.setdefault("_kn_memo", {})
    except AttributeError:
        return {}


def _group_leads(config: dict, gh) -> list[str]:
    from colab_policy import group_leads  # noqa: PLC0415
    m = _memo(gh)
    if "leads" not in m:
        m["leads"] = group_leads(config, gh)
    return m["leads"][0] if m else group_leads(config, gh)[0]


def _outside(config: dict, gh) -> set[str] | None:
    """Lower-cased outside collaborators of the org; None when they can't be read (then only members' reviews count)."""
    m = _memo(gh)
    if "outside" in m:
        return m["outside"]
    out: set[str] | None = set()
    try:
        for page in range(1, 21):
            batch = gh.get(f"/orgs/{config['org']['name']}/outside_collaborators?per_page=100&page={page}", conditional=False)
            if not isinstance(batch, list):
                out = None
                break
            out |= {str(x.get("login") or "").lower() for x in batch if isinstance(x, dict)}
            if len(batch) < 100:
                break
        else:
            out = None  # more than we read: don't treat a partial list as complete
    except (urllib.error.URLError, OSError, ValueError, AttributeError):
        out = None
    if m is not None:
        m["outside"] = out
    return out


def _space_repos(config: dict, space) -> set[str]:
    from colab import repo_key  # noqa: PLC0415
    if not isinstance(space, str) or space not in (config.get("spaces") or {}):
        return set()
    return {repo_key(str(r), config["org"]["name"]) for r in (config["spaces"][space].get("repos") or [])}


def check(node: dict, config: dict, gh=None, home: str | None = None, cleared: str | None = None) -> dict:
    """The machine checks before a node may surface or count: required fields and production conditions, a curator,
    a tier at least as strict as each source's (a GitHub source by its repo's visibility and declared tier; unknown
    fails closed; plain text that isn't a link counts as lab), a public recommendation only for public tier, and no
    leak or restricted name in its text. {"ok", "problems", "tier", "curator"}.
    `home`: the node sits in its own space's private knowledge repo, where restricted is allowed and that space's repo
    names aren't leaks. `cleared`: a lead of the node's space cleared it for the lab, so sources in that space's repos
    count as lab and their names aren't leaks (the caller verifies the clearance)."""
    from colab import declared_tiers, repo_key, scan_text  # noqa: PLC0415
    from colab_policy import space_leads  # noqa: PLC0415
    from colab_sync import RANK, _strictest  # noqa: PLC0415
    if not isinstance(node, dict):
        return {"ok": False, "problems": ["a node must be a JSON object"], "tier": "restricted", "curator": ""}
    problems: list[str] = []
    bad = [k for k in ("space", "curator", "tier", "statement", "recommend") if node.get(k) is not None and not isinstance(node.get(k), str)]
    bad += [k for k in ("grounding", "blocks") if node.get(k) is not None
            and (not isinstance(node.get(k), list) or not all(isinstance(x, str) for x in node.get(k)))]
    if bad:
        return {"ok": False, "problems": [f"wrong type for {', '.join(bad)}"], "tier": "restricted", "curator": ""}
    for f in REQUIRED:
        if node.get(f) in (None, "", [], {}):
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
    grounding = node.get("grounding") if isinstance(node.get("grounding"), list) else []
    if len(grounding) > MAX_GROUNDING:
        problems.append(f"at most {MAX_GROUNDING} grounding entries")
    space = node.get("space")
    spaces = config.get("spaces") or {}
    if space and space not in spaces:
        problems.append(f"unknown space {space!r}")
    curator = node.get("curator") or (space_leads(config, space)[0] if space in spaces and space_leads(config, space) else "")
    if not curator:
        problems.append("no curator: name one, or give the space a lead")
    org = config["org"]["name"]
    declared = declared_tiers(config)
    floor = "public"
    for g in grounding:
        g = str(g).strip()
        m = GITHUB_URL.match(g) or SHORT_REF.match(g)
        if m:
            key = repo_key(f"{m['owner']}/{m['repo']}", org)
            vis = None
            if gh is not None:
                try:
                    memo = _memo(gh).setdefault("repo", {})
                    path = f"/repos/{m['owner']}/{m['repo']}"
                    if path not in memo:
                        memo[path] = gh.get(path, conditional=False)
                    meta = memo[path]
                    vis = (meta or {}).get("visibility")
                    if meta is None:
                        problems.append(f"source not found or not readable: {g[:120]}")
                except (urllib.error.URLError, OSError, ValueError):
                    problems.append(f"source could not be checked: {g[:120]}")
            own = key in _space_repos(config, node.get("space"))
            if own and (cleared or home):
                floor = _strictest(floor, "lab" if cleared else declared.get(key), "lab" if gh is None else None,
                                   "lab" if vis in ("private", "internal") else None,
                                   "restricted" if vis is None and gh is not None and not cleared else None)
                continue
            floor = _strictest(floor, declared.get(key), "lab" if vis in ("private", "internal") else None,
                               "restricted" if vis is None and gh is not None else None, "lab" if gh is None else None)
        elif not WEB_URL.match(g):
            floor = _strictest(floor, "lab")  # free text: assume it came from the lab
    tier = node.get("tier") if node.get("tier") in RANK else "restricted"
    if RANK[_strictest(tier, floor)] > RANK[tier]:
        problems.append(f"tier {tier} is looser than its sources ({floor})")
        tier = _strictest(tier, floor)
    if node.get("recommend") == "public" and tier != "public":
        problems.append("only a public-tier node can be recommended for a public space")
    if home:  # in its own space's private repo the node simply takes its sources' tier (restricted is fine there)
        problems = [p for p in problems if not p.startswith("tier ")]
    patterns = dict((config.get("scan") or {}).get("patterns") or {})
    exempt = _space_repos(config, node.get("space")) if (home or cleared) else set()
    names = [k.rsplit("/", 1)[-1] for k, t in declared.items() if t == "restricted" and k not in exempt]
    if names:
        patterns["restricted_name"] = [r"(?i)(?<![A-Za-z0-9_.-])" + re.escape(n) + r"(?![A-Za-z0-9_-])" for n in names]
    hits = scan_text(json.dumps(node, ensure_ascii=False), patterns)
    if any(hits.values()):
        problems.append(f"leak scan: {hits}")
    return {"ok": not problems, "problems": problems, "tier": tier, "curator": curator}


# --------------------------------------------------------------------------- personal store

def _write_private(path: Path, text: str) -> None:
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags, 0o600)
    with os.fdopen(fd, "w") as fh:
        fh.write(text)


def capture(node: dict, config: dict, login: str, gh=None, now_t: datetime | None = None, attributed: str | None = None) -> dict:
    """Save a node to the member's personal store, with provenance and the check result. Personal knowledge needs
    no check to be kept; the check decides whether it may surface. `attributed` credits someone else's finding (the
    caller still posts it, and neither of them can review it)."""
    if not login:
        raise ValueError("no GitHub login: run gh auth login")
    if not isinstance(node, dict):
        raise ValueError("a node must be a JSON object")
    now_t = now_t or datetime.now(timezone.utc)
    prov = node.get("prov") if isinstance(node.get("prov"), dict) else {}
    prov = {k: v for k, v in prov.items() if k not in ("clearedBy", "clearedAt", "migratedFrom")}  # only promote sets these
    rec = sanitise({**node, "@type": node.get("@type") or "Finding",
                    "prov": {**prov, "wasAttributedTo": (attributed or prov.get("wasAttributedTo") or login).lower(),
                             "postedBy": login.lower(), "generatedAtTime": prov.get("generatedAtTime") or now_t.strftime("%Y-%m-%dT%H:%M:%SZ")}})
    res = check(rec, config, gh)
    d = store_dir(config["org"]["name"], login)
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(d, 0o700)
    path = d / f"{rec['id']}.json"
    _write_private(path, json.dumps({**rec, "check": res}, indent=1, sort_keys=True))
    return {"id": rec["id"], "path": str(path), "check": res}


def personal(config: dict, login: str) -> list[dict]:
    d = store_dir(config["org"]["name"], login)
    out = []
    for p in sorted(d.glob("*.json")) if d.exists() else []:
        try:
            rec = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


# --------------------------------------------------------------------------- discussions

Q_CATEGORY = """query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id isPrivate
  discussionCategories(first: 50) { nodes { id name slug } }
  labels(first: 50, query: "k-") { nodes { id name } } } }"""
Q_DISCUSSIONS = """query($owner: String!, $name: String!, $cat: ID!, $after: String) { repository(owner: $owner, name: $name) {
  discussions(first: 50, after: $after, categoryId: $cat, orderBy: {field: CREATED_AT, direction: DESC}) {
    pageInfo { hasNextPage endCursor }
    nodes { id number title body closed url author { login } createdAt lastEditedAt labels(first: 10) { nodes { name } }
      reactions(first: 100) { totalCount nodes { content createdAt user { login } } }
      comments(first: 100) { pageInfo { hasNextPage endCursor }
        nodes { id body createdAt lastEditedAt url author { login __typename } } } } } } }"""
Q_MORE_COMMENTS = """query($id: ID!, $after: String) { node(id: $id) { ... on Discussion { comments(first: 100, after: $after) {
  pageInfo { hasNextPage endCursor } nodes { id body createdAt lastEditedAt url author { login __typename } } } } } }"""
M_CREATE = """mutation($repo: ID!, $cat: ID!, $title: String!, $body: String!) { createDiscussion(input: {repositoryId: $repo,
  categoryId: $cat, title: $title, body: $body}) { discussion { id number url } } }"""
M_LABEL = """mutation($id: ID!, $labels: [ID!]!) { addLabelsToLabelable(input: {labelableId: $id, labelIds: $labels}) {
  clientMutationId } }"""
M_COMMENT = """mutation($id: ID!, $body: String!) { addDiscussionComment(input: {discussionId: $id, body: $body}) {
  comment { url } } }"""
M_CLOSE = """mutation($id: ID!) { closeDiscussion(input: {discussionId: $id, reason: OUTDATED}) { discussion { number } } }"""
M_CLOSE_DUP = """mutation($id: ID!) { closeDiscussion(input: {discussionId: $id, reason: DUPLICATE}) { discussion { number } } }"""
MAX_PAGES = 40


Q_REPO_INFO = """query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id isPrivate
  hasDiscussionsEnabled discussionCategories(first: 50) { nodes { name slug } } } }"""


def _repo_info(gh, full: str) -> dict:
    """{private, discussions, categories} for owner/name, memoised per run; {"error": ...} when it can't be read
    (not memoised, so a transient failure is retried)."""
    memo = _memo(gh).setdefault("repo_info", {})
    if full in memo:
        return memo[full]
    owner, name = full.split("/", 1)
    try:
        r = (gh.graphql(Q_REPO_INFO, {"owner": owner, "name": name}) or {}).get("repository") or {}
    except (urllib.error.URLError, OSError, RuntimeError, ValueError) as err:
        return {"error": str(err)[:160] or "unreadable"}
    if not r:
        return {"error": "not found, or this login can't read it"}
    cats = {str(c.get(k) or "").lower() for c in (r.get("discussionCategories") or {}).get("nodes") or [] for k in ("slug", "name")}
    memo[full] = {"private": r.get("isPrivate") is True, "discussions": bool(r.get("hasDiscussionsEnabled")), "categories": cats}
    return memo[full]


def home_repo(gh, config: dict, space: str | None, node: dict | None = None) -> dict:
    """Where a space's knowledge lives, found rather than configured, and the same for every node of the space (so
    posting, status, review and promote always agree): the space's repos in config order; the first private one that
    already has the knowledge category wins, else the first private one (which then needs that category: `prompt`
    says so). No private repo: {"repo": None}, and the knowledge goes to the lab's discussions. A repo that can't be
    read stops the search with an error rather than sending knowledge elsewhere. `[spaces.<s>] knowledge_repo`
    overrides the search. (`node` is accepted for callers' convenience and ignored.)"""
    from colab import repo_key  # noqa: PLC0415
    org = config["org"]["name"]
    want = str((config.get("knowledge") or {}).get("category") or "knowledge").lower()
    spec = ((config.get("spaces") or {}).get(space) or {}) if isinstance(space, str) else {}
    if not spec:
        return {"repo": None, "why": "no such space"}
    own = str(spec.get("knowledge_repo") or "")
    if own:
        full = own if "/" in own else f"{org}/{own}"
        if repo_key(full, org) not in _space_repos(config, space):
            raise ValueError(f"{own} is not one of space {space!r}'s repos")
        if gh is None:
            return {"repo": full, "why": "configured"}
        cands = [full]
    else:
        cands = list(dict.fromkeys(r if "/" in str(r) else f"{org}/{r}" for r in spec.get("repos") or []))
    if gh is None:
        return {"repo": None, "why": "no GitHub client to look with"}
    private = []
    for c in cands:
        info = _repo_info(gh, c)
        if info.get("error"):
            raise ValueError(f"{c} couldn't be read ({info['error']}), so {space}'s knowledge home isn't known; try again")
        if info.get("private"):
            private.append(c)
    if not private:
        return {"repo": None, "why": f"none of {space}'s repos is private: its knowledge goes to the lab's discussions"}
    ready = [c for c in private if want in _repo_info(gh, c).get("categories", set())]
    full = ready[0] if ready else private[0]
    out = {"repo": full, "why": ("configured" if own else "found") + f": {full} is private"}
    if not ready:
        steps = [] if _repo_info(gh, full).get("discussions") else ["turn on its Discussions (`knowledge setup --space "
                                                                     f"{space} --yes` does that)"]
        steps.append(f"have an admin add a {want!r} discussion category (open-ended format) at "
                     f"https://github.com/{full}/discussions/categories/new")
        out["prompt"] = f"{full} holds {space}'s knowledge but isn't set up yet: " + "; then ".join(steps) + \
            f"; then `knowledge setup --space {space} --yes` adds the labels"
    return out


def where(config: dict, space: str | None = None, gh=None, node: dict | None = None) -> tuple[str, str]:
    """(owner, repo) holding the knowledge discussions: for a space, its home repo (found by `home_repo`, ValueError
    if it has none); otherwise `[knowledge] repo` (owner/name or name), else the meta repo."""
    org = config["org"]["name"]
    if space is not None:
        home = home_repo(gh, config, space, node)
        if not home.get("repo"):
            raise ValueError(home.get("why") or f"space {space!r} has no private repo for knowledge")
        return tuple(home["repo"].split("/", 1))
    repo = str((config.get("knowledge") or {}).get("repo") or config["org"]["meta_repo"])
    return (repo.split("/", 1)[0], repo.split("/", 1)[1]) if "/" in repo else (org, repo)


def project_spaces(config: dict, gh=None) -> list[str]:
    """Spaces whose knowledge has a home repo of their own (configured, or found by `home_repo` when `gh` is given)."""
    out = []
    for s, v in (config.get("spaces") or {}).items():
        if not isinstance(v, dict):
            continue
        if v.get("knowledge_repo") or (gh is not None and home_repo(gh, config, s).get("repo")):
            out.append(s)
    return sorted(out)


def labels_cfg(config: dict) -> dict:
    return {**DEFAULT_LABELS, **((config.get("knowledge") or {}).get("labels") or {})}


def category(gh, config: dict, with_labels: bool = False, space: str | None = None):
    """(repository id, category id[, {label name: id}]) for the knowledge category (`[knowledge] category`, default
    "knowledge", in `[knowledge] repo`, default the meta repo, or in a space's knowledge_repo). ValueError when it
    doesn't exist."""
    org, meta = where(config, space, gh)
    want = str((config.get("knowledge") or {}).get("category") or "knowledge").lower()
    data = gh.graphql(Q_CATEGORY, {"owner": org, "name": meta}) or {}
    repo = data.get("repository") or {}
    if repo.get("isPrivate") is not True:  # unknown fails closed
        raise ValueError(f"{org}/{meta} is not private (or its visibility couldn't be read): lab knowledge lives only in a "
                         "private repo; public knowledge goes to BrainKB")
    for c in ((repo.get("discussionCategories") or {}).get("nodes") or []):
        if str(c.get("slug") or "").lower() == want or str(c.get("name") or "").lower() == want:
            if with_labels:
                return repo.get("id"), c["id"], {str(x.get("name")): x.get("id") for x in ((repo.get("labels") or {}).get("nodes") or [])}
            return repo.get("id"), c["id"]
    raise ValueError(f"the {org}/{meta} Discussions have no {want!r} category yet: an admin adds it in the browser "
                     "(Discussions > Categories > New, open-ended discussion format)")


def discussions(gh, config: dict, cat: str, space: str | None = None) -> list[dict]:
    """Every discussion in the category, each with all its comments (paginated) and `_space` (the space whose own
    repo holds it, or None for the lab's). ValueError past MAX_PAGES, so nothing is decided on a partial read."""
    org, meta = where(config, space, gh)
    out, after = [], None
    for _ in range(MAX_PAGES):
        data = gh.graphql(Q_DISCUSSIONS, {"owner": org, "name": meta, "cat": cat, "after": after}) or {}
        block = ((data.get("repository") or {}).get("discussions") or {})
        for d in block.get("nodes") or []:
            com = d.get("comments") or {}
            nodes = list(com.get("nodes") or [])
            info, pages = com.get("pageInfo") or {}, 0
            while info.get("hasNextPage") and pages < MAX_PAGES:
                more = ((gh.graphql(Q_MORE_COMMENTS, {"id": d["id"], "after": info.get("endCursor")}) or {}).get("node") or {}).get("comments") or {}
                nodes += more.get("nodes") or []
                info, pages = more.get("pageInfo") or {}, pages + 1
            if info.get("hasNextPage"):
                raise ValueError(f"knowledge discussion #{d.get('number')} has too many replies to read in full")
            d["comments"] = {"nodes": nodes}
            d["_space"] = space
            out.append(d)
        info = block.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return out
        after = info.get("endCursor")
    raise ValueError("too many knowledge discussions to read in full; nothing was decided")


GH_LOGIN = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9]|-(?=[A-Za-z0-9])){0,38}")


def quiet(text) -> str:
    """Free text shown in a post: any @ is neutralised so it pings no one (the node JSON keeps the original)."""
    return str(text or "").replace("@", "@\u200b")


def mention(login, members: set[str] | None = None) -> str:
    """A GitHub @mention for an org member, so the curator, finder and poster are notified; anyone else (and any
    name when the member list is unknown) is shown as plain text that pings no one."""
    login = str(login or "").strip().lstrip("@")
    if members is not None and GH_LOGIN.fullmatch(login) and login.lower() in members:
        return f"@{login}"
    return _clean(login, 80).replace("@", "@\u200b")


def body_for(n: dict, poster: str, dest: str, members: set[str] | None = None, config: dict | None = None,
             home: bool = False, ping: bool = True) -> str:
    """The discussion body for a sanitised node `n`: readable summary first, the node and marker last. Never
    @mentions the poster (no self-mentions); `ping=False` names the leads without notifying them (a batch is announced
    once instead, so nobody is @mentioned in the post)."""
    members = {m for m in (members or set()) if m != poster.lower()} if members is not None else None
    if not ping:
        members = set()  # a batch: nobody is notified here; the announcement pings the leads once
    lead_members = members
    cond = n.get("conditions") or {}
    rows = "\n".join(f"| {k} | {quiet(cond.get(k, ''))} |" for k in CONDITIONS)
    links = "\n".join(f"- {quiet(g)}" for g in n.get("grounding") or [])
    blocks = ", ".join("@​" + b for b in n.get("blocks") or []) or "none named"
    who = attributed_to(n)
    credit = (f" · found by {mention(who, members)}" + (f", posted by {mention(poster, members)}" if who != poster else "")) if who else ""
    from colab_policy import space_leads  # noqa: PLC0415
    lead_line = ""
    space = n.get("space")
    if config is not None and space in (config.get("spaces") or {}):
        leads = " ".join(mention(x, lead_members) for x in space_leads(config, space))
        prov = n.get("prov") or {}
        if home and leads:
            lead_line = f"Leads of {space} ({leads}): this is knowledge for the {space} project. Please vote.\n\n"
        elif prov.get("clearedBy") and str(prov["clearedBy"]).lower() == poster.lower():
            lead_line = (f"Project-specific knowledge from {space}, cleared by {mention(prov['clearedBy'], members)} for lab "
                         f"review and intake. Original: {quiet(prov.get('migratedFrom', ''))}\n\n")
    return (lead_line + f"**{quiet(n.get('statement', ''))}**\n\n"
            f"`Affects: {n.get('space')} · Risk: knowledge others may rely on · Blocks or unblocks: {blocks} · "
            f"Vote: 👍 to accept, 👎 plus a reply saying why to reject; two agreeing votes decide, disagreement goes to the lab review`\n\n"
            f"Suggested destination: **{dest}** · tier {n.get('tier')} · confidence {n.get('confidence')} · "
            f"curator {mention(n.get('curator', ''), members)}{credit}\n\n"
            f"| Production condition | |\n|---|---|\n{rows}\n\nEvidence:\n{links}\n\n"
            "To vote, react to this post (👍 accept, 👎 reject, with a reply giving your reason), or ask your assistant "
            "with the lab-colab skill, e.g. \"accept this knowledge finding: the run checks out\".\n\n"
            f"<details><summary>Node</summary>\n\n```json\n{json.dumps(n, sort_keys=True)}\n```\n</details>\n\n"
            f"<!-- colab-knowledge id={n['id']} author={poster} dest={dest} -->")


def _target(config: dict, node: dict, dest: str, gh=None) -> str | None:
    """Where a recommended node goes: `project` to its space's home repo when it has a private one (else the lab's,
    labelled k-project); `lab` and `public` to the lab's. None: not a destination."""
    space = node.get("space")
    if dest == "project" and home_repo(gh, config, space, node).get("repo"):
        return space
    return "" if dest in DESTS else None


def surface(gh, config: dict, login: str, nid: str | None = None, members: set[str] | None = None,
            ping: bool = True) -> list[dict]:
    """Surface the member's recommended nodes that pass the checks (re-run now), each as one discussion of theirs
    (never twice), labelled by destination. A `project` node goes to its space's own private repo when the space has
    one, pinging the space's leads; restricted nodes surface only there, and otherwise stay personal."""
    import colab_order as co  # noqa: PLC0415
    names = labels_cfg(config)
    repos: dict[str, tuple] = {}

    def repo_for(space_key: str):
        if space_key not in repos:
            sp = space_key or None
            repo_id, cat, label_ids = category(gh, config, with_labels=True, space=sp)
            mine: dict[str, str] = {}
            for d in discussions(gh, config, cat, space=sp):
                m = NODE_MARK.search(str(d.get("body") or ""))
                if m and str((d.get("author") or {}).get("login") or "").lower() == login.lower():
                    mine[m["id"]] = str(d.get("url") or "")
            repos[space_key] = (repo_id, cat, label_ids, mine)
        return repos[space_key]
    out = []
    for rec in personal(config, login):
        if nid and rec.get("id") != nid:
            continue
        dest = rec.get("recommend")
        if dest not in DESTS:
            continue
        node = sanitise({k: v for k, v in rec.items() if k != "check"})
        target = _target(config, node, dest, gh)
        if target:
            prompt = home_repo(gh, config, target, node).get("prompt")
            if prompt:
                out.append({"id": node["id"], "result": "needs setup: " + prompt})
                continue
        home = target or None
        res = check(node, config, gh, home=home)
        if target is None:
            continue
        if home and res["tier"] != node.get("tier"):  # in its space's repo it takes its sources' tier, stated honestly
            node = sanitise({**node, "tier": res["tier"]})
            res = check(node, config, gh, home=home)
        if (res["tier"] == "restricted" or node.get("tier") == "restricted") and not home:
            out.append({"id": node["id"], "result": "restricted: stays personal (recommend `project` for a space with its "
                                                    "own knowledge repo)"})
            continue
        if not res["ok"]:
            out.append({"id": node["id"], "result": "not surfaced: " + "; ".join(res["problems"])[:300]})
            continue
        repo_id, cat, label_ids, mine = repo_for(target)
        if node["id"] in mine:
            out.append({"id": node["id"], "result": "already surfaced", "url": mine[node["id"]], "space": node.get("space")})
            continue
        node["curator"] = node.get("curator") or res["curator"]
        title = f"[knowledge] {quiet(_clean(node.get('statement'), 120))}"
        body = body_for(node, login.lower(), dest, members, config, home=bool(home), ping=ping)
        try:
            co.keep_names(config, "/".join(where(config, home, gh)), title, body)
        except ValueError as e:
            out.append({"id": node["id"], "result": f"not surfaced: {e}"})
            continue
        data = gh.graphql(M_CREATE, {"repo": repo_id, "cat": cat, "title": title, "body": body}) or {}
        d = ((data.get("createDiscussion") or {}).get("discussion") or {})
        label = label_ids.get(names.get(dest, ""))
        if label and d.get("id"):
            try:
                gh.graphql(M_LABEL, {"id": d["id"], "labels": [label]})
            except Exception:  # noqa: BLE001  a label is for browsing; the marker decides
                pass
        mine[node["id"]] = str(d.get("url") or "")
        out.append({"id": node["id"], "result": "surfaced", "number": d.get("number"), "url": d.get("url"), "space": node.get("space"),
                    "label": names.get(dest) if label else None, "repo": "/".join(where(config, home, gh))})
    return out


def _find(gh, config: dict, number: int, space: str | None = None) -> dict:
    _, cat = category(gh, config, space=space)
    for d in discussions(gh, config, cat, space=space):
        if int(d.get("number") or 0) == number:
            return d
    raise ValueError(f"no knowledge discussion #{number}")


def parse(d: dict) -> tuple[dict | None, dict, list[str]]:
    """(mark, node, problems) from a discussion, reading the marker and node only from the end of its body."""
    body = str(d.get("body") or "")
    m = NODE_MARK.search(body)
    if not m:
        return None, {}, ["no knowledge marker at the end of the post"]
    problems: list[str] = []
    b = NODE_BLOCK.search(body)
    node: dict = {}
    if b:
        try:
            node = json.loads(b["json"])
        except ValueError:
            node = {}
    if not isinstance(node, dict) or not node:
        problems.append("the node's JSON could not be read")
        node = {}
    elif node.get("id") != m["id"] or node_id(node) != m["id"]:
        problems.append("the node's id doesn't match its content")
    if m["author"].lower() != str((d.get("author") or {}).get("login") or "").lower():
        problems.append("the marker's author isn't the discussion's author")
    return m.groupdict(), node, problems


def status_of(d: dict, config: dict, members: set[str] | None = None, gh=None) -> dict:
    """Where one surfaced node stands, computed now. Votes are 👍/👎 reactions on the post and unedited replies ending
    in a verdict marker, by members or former members (never bots or outside collaborators), one per person: their
    latest, in time order; an edited marker reply voids that person's review. The finder and poster may vote. A 👎
    without a reply from the same person is still a reject, flagged "reason missing". The node is re-checked first."""
    from colab_policy import space_leads  # noqa: PLC0415
    from colab_threads import is_bot  # noqa: PLC0415
    mark, node, problems = parse(d)
    tier_now = "restricted"  # until checked: unknown is treated as restricted (no text shown)
    typed = check(node, config, None)["problems"] if node else []
    if typed and typed[0].startswith("wrong type"):
        problems.append(typed[0])
        node = {}  # unusable: never read its fields
    poster = str((d.get("author") or {}).get("login") or "").lower()
    finder = attributed_to(node)
    home = d.get("_space") if d.get("_space") and d.get("_space") == node.get("space") else None
    cleared_by = str((node.get("prov") or {}).get("clearedBy") or "").lower() if isinstance(node.get("prov"), dict) else ""
    # A clearance counts when the lab's copy was posted by the lead who cleared it, and they lead the node's space.
    cleared = cleared_by if (not home and cleared_by and cleared_by == poster
                             and cleared_by in space_leads(config, node.get("space"))) else None
    if mark and node:
        res = check(node, config, gh, home=home, cleared=cleared)
        tier_now = res["tier"]
        problems += [f"check: {p}" for p in res["problems"]]
        if res["tier"] == "restricted" and not home:
            problems.append("restricted: never admitted outside its space's own repo")
        if mark["dest"] == "public" and res["tier"] != "public":
            problems.append("a public promotion must be public tier")
    if members is None:
        problems.append("the org's member list could not be read, so reviews can't be counted")
    outsider = members is not None and bool(mark) and poster not in members  # decided below, after the reviews
    names = labels_cfg(config)
    labels = {str(x.get("name")) for x in ((d.get("labels") or {}).get("nodes") or [])}
    if mark and names.get(mark["dest"]) and labels and names[mark["dest"]] not in labels:
        problems_note = f"its label doesn't match its destination ({mark['dest']}); the marker decides"
    else:
        problems_note = ""
    latest: dict[str, dict] = {}
    voided: set[str] = set()
    ignored = 0
    events = []
    reasons = []  # (who, at) of unedited plain replies on the current version, and of reject reviews
    node_at = str(d.get("lastEditedAt") or "")
    for c in (d.get("comments") or {}).get("nodes") or []:
        who = str((c.get("author") or {}).get("login") or "").lower()
        at = str(c.get("createdAt") or "")
        r = REVIEW_MARK.search(str(c.get("body") or ""))
        if not r:
            if not c.get("lastEditedAt") and at >= node_at:
                reasons.append((who, at))  # a plain top-level reply: the reason for a 👎
            continue
        if r["verdict"] == "reject":
            reasons.append((who, at))
        # rank 1: on a tie in the same second, the review reply (the explicit record) wins over a reaction
        events.append({"who": who, "verdict": r["verdict"], "at": at, "rank": 1, "url": c.get("url"),
                       "bot": (c.get("author") or {}).get("__typename") == "Bot", "edited": bool(c.get("lastEditedAt")),
                       "edited_at": str(c.get("lastEditedAt") or ""), "via": "review"})
    rx = d.get("reactions") or {}
    if int(rx.get("totalCount") or 0) > len(rx.get("nodes") or []):
        problems.append("too many reactions to read in full")
    for x in rx.get("nodes") or []:
        verdict = {"THUMBS_UP": "accept", "THUMBS_DOWN": "reject"}.get(str(x.get("content") or ""))
        if verdict:
            events.append({"who": str((x.get("user") or {}).get("login") or "").lower(), "verdict": verdict, "rank": 0,
                           "at": str(x.get("createdAt") or ""), "url": d.get("url"), "bot": False, "edited": False, "via": "reaction"})
    lapsed: set[str] = set()
    for e in sorted(events, key=lambda e: (e["at"], e["rank"])):
        who = e["who"]
        # Someone who has since left still counts: the repo is private (category() refuses otherwise), so a vote means
        # they had access when they cast it. Outside collaborators never count; if they can't be listed, only members do.
        if not who or e["bot"] or is_bot({"login": who}):
            ignored += 1
            continue
        if members is not None and who not in members and (gh is None or (outside := _outside(config, gh)) is None or who in outside):
            ignored += 1
            continue
        if e["edited"]:  # an edited review voids that review, and their earlier votes; a later vote still counts
            ignored += 1
            if latest.get(who, {}).get("at", "") <= e["edited_at"]:
                latest.pop(who, None)
                voided.add(who)
            continue
        if e["at"] < node_at:
            ignored += 1  # a vote on an earlier version of the node
            lapsed.add(who)
            continue
        latest[who] = {"verdict": e["verdict"], "at": e["at"], "url": e["url"], "via": e["via"]}
        voided.discard(who)
        lapsed.discard(who)
    accepts = sorted(w for w, v in latest.items() if v["verdict"] == "accept")
    rejects = sorted(w for w, v in latest.items() if v["verdict"] == "reject")
    no_reason = sorted(w for w, v in latest.items() if v["verdict"] == "reject" and v["via"] == "reaction"
                       and not any(rw == w and ra >= node_at for rw, ra in reasons))
    leads = space_leads(config, node.get("space")) if node.get("space") in (config.get("spaces") or {}) else []
    dest = mark["dest"] if mark else None
    # The fast path is for unblocking lab work; a public promotion always takes two reviews.
    # One person admitting alone: never the finder or the poster, and never a public promotion.
    fast = sorted(w for w, v in latest.items() if v["verdict"] == "admit-fast-path" and w in leads and node.get("blocks")
                  and dest != "public" and w not in (poster, finder))
    if d.get("closed"):
        outcome = "withdrawn"
    elif problems:
        outcome = "not admissible: " + "; ".join(problems)[:300]
    elif dest == "public" and len(accepts) >= 2 and not rejects:
        outcome = "accepted for public (goes to BrainKB; lab knowledge meanwhile)"
    elif rejects and (accepts or fast):
        outcome = "lab review (reviewers disagree)"
    elif len(accepts) >= 2:
        outcome = "admitted"
    elif fast:
        outcome = "admitted (fast path; listed at the next lab review)"
    elif len(rejects) >= 2:
        outcome = "kept personal"
    else:
        outcome = f"waiting for reviews ({len(accepts)} accept, {len(rejects)} reject)"
    if outsider and not outcome.startswith(("admitted", "accepted for public", "kept personal", "withdrawn")):
        outcome = "not admissible: the poster isn't a lab member"  # a node admitted while they were a member stays
    return {"number": d.get("number"), "url": d.get("url"), "id": (mark or {}).get("id"), "poster": poster, "finder": finder,
            "space_repo": home, "cleared_by": cleared, "tier": tier_now,
            "outcome_public": outcome.split(":", 1)[0] if tier_now == "restricted" else outcome,
            "dest": dest, "accept": accepts, "reject": rejects, "fast_path": fast, "ignored_reviews": ignored, "reject_reason_missing": no_reason, "lapsed": sorted(lapsed - set(latest)),
            "voided": sorted(voided), "outcome": outcome,
            "decided_at": max([str(v["at"] or "") for v in latest.values()] or [""]), "node": node, "closed": bool(d.get("closed")),
            "problems": problems, "note": problems_note}


def review(gh, config: dict, login: str, number: int, verdict: str, reason: str, members: set[str] | None = None,
           space: str | None = None) -> dict:
    """Post one review reply. Anyone may accept or reject, the finder and poster included; a fast-path admission needs
    a lead of the node's space who neither found nor posted it, and a node that names who it unblocks, and is listed at
    the next lab review."""
    from colab_policy import space_leads  # noqa: PLC0415
    if verdict not in ("accept", "reject", "admit-fast-path"):
        raise ValueError("verdict must be accept, reject or admit-fast-path")
    if not reason.strip():
        raise ValueError("give a reason")
    d = _find(gh, config, number, space)
    st = status_of(d, config, members, gh)
    if members is not None and login.lower() not in members:
        raise ValueError("only lab members' reviews count")
    space = st["node"].get("space")
    if verdict == "admit-fast-path":
        if login.lower() not in (space_leads(config, space) if space in (config.get("spaces") or {}) else []):
            raise ValueError("only a lead of the node's space can admit on the fast path")
        if st["dest"] == "public":
            raise ValueError("a public promotion takes two reviews; the fast path is for unblocking lab work")
        if login.lower() in (st["poster"], st["finder"]):
            raise ValueError("the fast path is one person admitting alone, so never the finder or the poster")
        if not st["node"].get("blocks"):
            raise ValueError("the fast path is for unblocking items: the node must name who it unblocks (\"blocks\")")
    body = f"**{verdict}**: {_clean(reason, 1500)}\n\n<!-- colab-knowledge-review verdict={verdict} -->"
    import colab_order as co  # noqa: PLC0415
    co.keep_names(config, _repo_of(d, config), body)
    gh.graphql(M_COMMENT, {"id": d["id"], "body": body})
    return {"number": number, "verdict": verdict}


def _repo_of(d: dict, config: dict) -> str:
    """The repo a discussion is in, from its link."""
    m = re.match(r"https://github\.com/([^/\s]+/[^/\s]+)/discussions/", str(d.get("url") or ""))
    return m[1] if m else "/".join(where(config))


def withdraw(gh, config: dict, login: str, number: int, space: str | None = None) -> dict:
    d = _find(gh, config, number, space)
    if str((d.get("author") or {}).get("login") or "").lower() != login.lower():
        raise ValueError("only the poster can withdraw a node")
    if is_agenda(d):
        raise ValueError("that is the lab review agenda, not a node; `review-agenda close` marks a meeting held")
    gh.graphql(M_CLOSE, {"id": d["id"]})
    return {"number": number, "withdrawn": True}


def graph(gh, config: dict, members: set[str] | None = None) -> dict:
    """The lab graph: every admitted node (re-checked now), as JSON-LD, with the reviewers who admitted it."""
    _, cat = category(gh, config)
    nodes = []
    for d in discussions(gh, config, cat):
        try:
            st = status_of(d, config, members, gh)
        except Exception:  # noqa: BLE001  one bad post is skipped, not the whole graph
            continue
        if st["outcome"].startswith(("admitted", "accepted for public")) and st["node"]:
            nodes.append({**st["node"], "admittedBy": st["accept"] or st["fast_path"], "discussion": st["url"],
                          **({"scope": f"project:{st['node'].get('space')}"} if st["dest"] == "project" else {}),
                          **({"acceptedForPublic": True} if st["outcome"].startswith("accepted for public") else {})})
    return {"@context": {"kg": "https://github.com/sensein/lab-colab/knowledge#"}, "@graph": nodes}


def reviewers_for(st: dict, config: dict, gh=None) -> tuple[list[str], str]:
    """Who to ask to review a waiting node: its space's leads and its curator, then the group leads. The finder and
    poster may vote but aren't asked (they know it's there), nor is anyone whose vote already counts; enough of them to supply the accepts still needed. (logins, why)."""
    from colab_policy import space_leads  # noqa: PLC0415
    out = {st["poster"], st["finder"]} | set(st["accept"]) | set(st["reject"]) | set(st.get("fast_path") or [])
    need = max(2 - len(st["accept"]), 1)
    space = st["node"].get("space")
    first = (set(space_leads(config, space)) if space in (config.get("spaces") or {}) else set()) | {str(st["node"].get("curator") or "").lower()}
    first = {a for a in first if a} - out
    if len(first) >= need:
        return sorted(first), f"leads of {space} and the curator"
    more = set(_group_leads(config, gh)) - out - first
    why = "group leads: the space's leads and curator found, posted or already reviewed it" if not first else \
        f"leads of {space} and the curator, and the group leads (too few left to supply {need} reviews)"
    return sorted(first | more), why


def waiting_knowledge(gh, config: dict, members: set[str] | None, now_t: datetime | None = None,
                      space: str | None = None) -> list[dict]:
    """Surfaced nodes posted by members that wait for reviews, each with who is asked and who has reviewed."""
    now_t = now_t or datetime.now(timezone.utc)
    _, cat = category(gh, config, space=space)
    out = []
    for d in discussions(gh, config, cat, space=space):
        if is_agenda(d) or d.get("closed") or members is None or str((d.get("author") or {}).get("login") or "").lower() not in members:
            continue
        try:
            st = status_of(d, config, members, gh)
        except Exception:  # noqa: BLE001  one bad post is skipped, not the whole list
            continue
        if not st["outcome"].startswith("waiting"):
            continue
        ask, why = reviewers_for(st, config, gh)
        try:
            age = (now_t - datetime.fromisoformat(str(d.get("createdAt")).replace("Z", "+00:00"))).days
        except (ValueError, TypeError):
            age = None
        text = "" if st["tier"] == "restricted" else _clean(st["node"].get("statement"), 160)  # restricted: no text
        st = {**st, "outcome": st["outcome_public"]}
        out.append({"number": st["number"], "url": st["url"], "statement": text, "tier": st["tier"],
                    "space": st["node"].get("space"), "outcome": st["outcome"], "ask": ask,
                    "why": why, "finder": st["finder"], "poster": st["poster"], "blocks": st["node"].get("blocks") or [],
                    "since": d.get("createdAt", ""), "age_days": age})
    return out


def announce_target(gh, config: dict, target_ref: str) -> tuple[str, int, str]:
    """(full name, number, node id) of the issue or PR an announcement goes on: it must be readable and in a private
    repo (an announcement lists links into private repos). Checked before a batch is posted."""
    from colab_policy import parse_item  # noqa: PLC0415
    full, number = parse_item(target_ref, config["org"]["name"])
    repo = gh.get(f"/repos/{full}", conditional=False) or {}
    if repo.get("private") is not True and repo.get("visibility") not in ("private", "internal"):
        raise ValueError(f"{full} is not private (or can't be read): announce knowledge only in a private repo")
    node_id = (gh.get(f"/repos/{full}/issues/{number}", conditional=False) or {}).get("node_id")
    if not node_id:
        raise ValueError(f"{full}#{number} was not found, or this login can't read it")
    return full, number, node_id


def announce(gh, config: dict, login: str, results: list[dict], members: set[str] | None, target_ref: str) -> dict:
    """One comment for a batch of surfaced nodes (newly surfaced or already up, so a failed run can be repeated),
    @mentioning each space's leads once (never the poster), on an issue or PR in a private repo (`owner/repo#n`)."""
    from colab_policy import space_leads  # noqa: PLC0415
    done = [r for r in results if r.get("result") in ("surfaced", "already surfaced") and r.get("url")]
    if not done:
        raise ValueError("nothing is up for votes, so there is nothing to announce")
    full, number, node_id = announce_target(gh, config, target_ref)
    spaces = sorted({r.get("space") for r in done if r.get("space")})
    leads = sorted({x for s in spaces for x in space_leads(config, s)} - {login.lower()})
    pinged = [x for x in leads if members is not None and x in members]
    who = " ".join(mention(x, members) for x in leads) or "Leads"
    n = len(done)
    lines = [f"{who}: {n} knowledge finding{'s are' if n != 1 else ' is'} up for your votes. On each, react 👍 to accept, "
             "or 👎 plus a reply saying why to reject; two agreeing votes decide. If you use the lab-colab skill, you can "
             "tell your assistant instead.", ""] + [f"- {r['url']}" for r in done]
    import colab_order as co  # noqa: PLC0415
    co.keep_names(config, full, *lines)
    gh.graphql("""mutation($id: ID!, $body: String!) { addComment(input: {subjectId: $id, body: $body}) { clientMutationId } }""",
               {"id": node_id, "body": "\n".join(lines)})
    out = {"announced": n, "on": f"{full}#{number}", "pinged": pinged}
    if not pinged:
        out["warning"] = "nobody was notified: no lead other than you is an org member (or the member list couldn't be read)"
    return out


# --------------------------------------------------------------------------- project knowledge

Q_SETUP = """query($owner: String!, $name: String!) { repository(owner: $owner, name: $name) { id isPrivate hasDiscussionsEnabled
  discussionCategories(first: 50) { nodes { name slug } } labels(first: 50, query: "k-") { nodes { name } } } }"""
M_ENABLE = """mutation($id: ID!) { updateRepository(input: {repositoryId: $id, hasDiscussionsEnabled: true}) {
  repository { hasDiscussionsEnabled } } }"""
M_NEW_LABEL = """mutation($id: ID!, $name: String!, $color: String!, $desc: String!) { createLabel(input: {repositoryId: $id,
  name: $name, color: $color, description: $desc}) { label { name } } }"""
LABEL_DESCRIPTIONS = {"k-group": "Knowledge affecting the group", "k-public": "Knowledge that should be broadly disseminated",
                      "k-personal": "Knowledge affecting an individual", "k-project": "Project-specific knowledge"}


def setup(gh, config: dict, space: str | None = None, act: bool = False) -> dict:
    """What the knowledge repo (the lab's, or a space's own) needs, and, with `act`, do what the API allows: turn on
    Discussions and create the k- labels. The category can only be made in the browser (GitHub has no API for it), so
    it is listed for an admin. The repo must be private: nothing is changed on a public one."""
    org, name = where(config, space, gh)
    repo = (gh.graphql(Q_SETUP, {"owner": org, "name": name}) or {}).get("repository") or {}
    if not repo.get("id"):
        raise ValueError(f"{org}/{name} was not found, or this login can't read it")
    if repo.get("isPrivate") is not True:
        raise ValueError(f"{org}/{name} is not private: knowledge lives only in private repos; nothing was changed")
    want_cat = str((config.get("knowledge") or {}).get("category") or "knowledge").lower()
    have_cat = any(want_cat in (str(c.get("slug") or "").lower(), str(c.get("name") or "").lower())
                   for c in (repo.get("discussionCategories") or {}).get("nodes") or [])
    have_labels = {str(x.get("name")) for x in (repo.get("labels") or {}).get("nodes") or []}
    missing = [n for n in labels_cfg(config).values() if n not in have_labels]
    steps, done = [], []
    if not repo.get("hasDiscussionsEnabled"):
        steps.append("turn on Discussions")
        if act:
            gh.graphql(M_ENABLE, {"id": repo["id"]})
            done.append("turned on Discussions")
    for label in missing:
        steps.append(f"create label {label}")
        if act:
            gh.graphql(M_NEW_LABEL, {"id": repo["id"], "name": label, "color": LABEL_COLORS.get(label, "ededed"),
                                     "desc": LABEL_DESCRIPTIONS.get(label, "Knowledge")})
            done.append(f"created label {label}")
    browser = [] if have_cat else [f"an admin of {org}/{name} adds a Discussions category named {want_cat!r} (open-ended "
                                   f"discussion format) in the browser: https://github.com/{org}/{name}/discussions/categories/new "
                                   "(GitHub has no API for categories)"]
    return {"repo": f"{org}/{name}", "space": space, "needs": steps, "done": done, "browser": browser,
            "ready": not browser and (act or not steps)}


def promote(gh, config: dict, login: str, space: str, number: int, members: set[str] | None = None,
            now_t: datetime | None = None) -> dict:
    """A lead of `space` clears one of its project-knowledge discussions for lab review and intake: a copy goes to
    the lab's knowledge discussions labelled k-project, saying it is project-specific and who cleared it, at lab tier
    (the lead's clearance lifts its sources in the space's own repos); the original gets a link and is closed (GitHub
    can't move a discussion between repos). The lab's copy is then voted on like any other node."""
    from colab_policy import space_leads  # noqa: PLC0415
    login = login.lower()
    if login not in space_leads(config, space):
        raise ValueError(f"only a lead of {space} can clear its knowledge for the lab")
    if members is None or login not in members:
        raise ValueError("the org's member list couldn't be read, or you aren't a member")
    d = _find(gh, config, number, space)
    if d.get("closed"):
        raise ValueError("that discussion is closed (withdrawn, or already promoted)")
    st = status_of(d, config, members, gh)
    if not st["node"] or st["outcome"].startswith("not admissible"):
        raise ValueError(f"it can't be promoted as it stands: {st['outcome_public']}")
    if st["node"].get("space") != space:
        raise ValueError(f"it is knowledge for {st['node'].get('space')}, not {space}")
    now_t = now_t or datetime.now(timezone.utc)
    prov = {**(st["node"].get("prov") or {}), "clearedBy": login, "clearedAt": now_t.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "migratedFrom": str(d.get("url") or "")}
    node = sanitise({**st["node"], "tier": "lab", "recommend": "project", "prov": prov})
    res = check(node, config, gh, cleared=login)
    if not res["ok"]:
        raise ValueError("the lab copy fails the checks (" + ", ".join(sorted({p.split(":", 1)[0] for p in res["problems"]}))[:300] + ")")
    repo_id, cat, label_ids = category(gh, config, with_labels=True)
    title = f"[knowledge:{space}] {quiet(_clean(node.get('statement'), 110))}"
    body = body_for(node, login, "project", members, config)
    import colab_order as co  # noqa: PLC0415
    org = config["org"]["name"]  # the lead clears the names of their own space's repos, and no others
    co.keep_names(config, "/".join(where(config)), title, body,
                  cleared=[x if "/" in x else f"{org}/{x}" for x in config["spaces"][space].get("repos", [])])
    made = ((gh.graphql(M_CREATE, {"repo": repo_id, "cat": cat, "title": title, "body": body}) or {})
            .get("createDiscussion") or {}).get("discussion") or {}
    label = label_ids.get(labels_cfg(config)["project"])
    if label and made.get("id"):
        try:
            gh.graphql(M_LABEL, {"id": made["id"], "labels": [label]})
        except Exception:  # noqa: BLE001  a label is for browsing
            pass
    gh.graphql(M_COMMENT, {"id": d["id"], "body": f"Cleared by {mention(login, members)} for lab review and intake; "
                                                  f"continued in the lab's knowledge discussions: {made.get('url')}"})
    gh.graphql(M_CLOSE_DUP, {"id": d["id"]})
    return {"from": d.get("url"), "to": made.get("url"), "number": made.get("number"), "cleared_by": login}


# --------------------------------------------------------------------------- the lab review agenda

AGENDA_TITLE = "Lab review agenda"
ADD_MARK = re.compile(r"<!-- colab-agenda-add -->\s*\Z")
CLOSE_MARK = re.compile(r"<!-- colab-agenda-closed -->\s*\Z")
AGENDA_MARK = re.compile(r"<!-- colab-agenda -->\s*\Z")
STALE_DAYS = 7


def is_agenda(d: dict) -> bool:
    """An agenda discussion by its title and body marker (who started it is checked by `_agendas`)."""
    return d.get("title") == AGENDA_TITLE and bool(AGENDA_MARK.search(str(d.get("body") or "")))


def _agendas(ds: list[dict], members: set[str] | None) -> list[dict]:
    """Open agenda discussions started by members, oldest first (a look-alike from anyone else is ignored). Normally
    one; two members adding at once may make two, and their replies are read together."""
    return sorted((d for d in ds if is_agenda(d) and not d.get("closed") and members is not None
                   and str((d.get("author") or {}).get("login") or "").lower() in members),
                  key=lambda d: str(d.get("createdAt") or ""))


def _agenda_of(ds: list[dict], members: set[str] | None) -> dict | None:
    found = _agendas(ds, members)
    return found[0] if found else None


def agenda_add(gh, config: dict, login: str, item: str, why: str, members: set[str] | None = None) -> dict:
    """Pull anything that needs a joint decision onto the next lab review: a reply in the agenda discussion (created in
    the knowledge category on first use)."""
    if not item.strip() or not why.strip():
        raise ValueError("give the item and why it needs a joint decision")
    if members is None or login not in members:
        raise ValueError("only a lab member can add to the lab review agenda")
    import colab_order as co  # noqa: PLC0415
    co.keep_names(config, "/".join(where(config)), item, why)
    repo_id, cat = category(gh, config)
    d = _agenda_of(discussions(gh, config, cat), members)
    if d is None:
        made = gh.graphql(M_CREATE, {"repo": repo_id, "cat": cat, "title": AGENDA_TITLE,
                                     "body": "Items pulled in for the next lab review. To add one, ask your assistant with the "
                                             "lab-colab skill (\"put X on the lab review agenda, because …\"), or reply here with "
                                             "the item and why, with `<!-- colab-agenda-add -->` as its last line. Ask it for \"the lab "
                                             "review agenda\" to see what's on it, and to \"mark the lab review as held\" after a "
                                             "meeting.\n\n"
                                             "<!-- colab-agenda -->"}) or {}
        d = {"id": ((made.get("createDiscussion") or {}).get("discussion") or {}).get("id")}
        if not d["id"]:
            raise ValueError("the agenda discussion could not be created")
    body = f"**{_clean(item, 200)}**: {_clean(why, 800)} (added by {login})\n\n<!-- colab-agenda-add -->"
    gh.graphql(M_COMMENT, {"id": d["id"], "body": body})
    return {"added": _clean(item, 200)}


def agenda_close(gh, config: dict, login: str, note: str = "", members: set[str] | None = None,
                 decided: list[str] | None = None) -> dict:
    """Mark a lab review as held: the next agenda starts after it. `decided`: the priorities the group set, one dated
    record per space, which `pick` and `inbox` follow (colab_order). An agent passes on only what people decided."""
    if members is None or login not in members:
        raise ValueError("only a lab member can mark a lab review as held")
    _, cat = category(gh, config)
    d = _agenda_of(discussions(gh, config, cat), members)
    if d is None:
        raise ValueError("there is no agenda yet")
    import colab_order as co  # noqa: PLC0415
    record = co.compose_decisions(config, decided or [])
    co.keep_names(config, "/".join(where(config)), note, record)
    gh.graphql(M_COMMENT, {"id": d["id"], "body": f"Lab review held. {_clean(note, 800)} (closed by {login})\n\n"
                                                  + (f"{record}\n\n" if record else "") + "<!-- colab-agenda-closed -->"})
    return {"closed": True}


def agenda(gh, config: dict, members: set[str] | None, now_t: datetime | None = None) -> dict:
    """The next lab review's agenda: knowledge that needs the group (disagreement, not admissible,
    short of two reviews after STALE_DAYS) and items pulled in since the last meeting; plus, for the record, what was
    admitted or kept personal without a meeting since then."""
    now_t = now_t or datetime.now(timezone.utc)
    _, cat = category(gh, config)
    ds = discussions(gh, config, cat)
    if members is None:
        raise ValueError("the org's member list could not be read, so the agenda can't be built")
    since = ""
    added = []
    replies = [c for ag in _agendas(ds, members) for c in ag.get("comments", {}).get("nodes", [])]
    edited = 0
    for c in sorted(replies, key=lambda c: str(c.get("createdAt") or "")):
        body = str(c.get("body") or "")
        who = str((c.get("author") or {}).get("login") or "").lower()
        if who not in members:
            continue  # only unedited replies by members count
        if c.get("lastEditedAt"):
            edited += bool(ADD_MARK.search(body) or CLOSE_MARK.search(body))
            continue
        if CLOSE_MARK.search(body):
            since, added = str(c.get("createdAt") or ""), []
        elif ADD_MARK.search(body):
            added.append({"text": _clean(ADD_MARK.sub("", body).rstrip(), 1100), "by": who, "url": c.get("url")})
    discuss, record, ignored = [], [], 0
    for d in ds:
        if is_agenda(d):
            continue
        if not NODE_MARK.search(str(d.get("body") or "")) or str((d.get("author") or {}).get("login") or "").lower() not in members:
            ignored += not d.get("closed")  # not a node, or not posted by a member: never on the agenda
            continue
        st = status_of(d, config, members, gh)
        line = {"number": st["number"], "url": st["url"],
                "statement": "" if st["tier"] == "restricted" else _clean(st["node"].get("statement"), 160),
                "space": st["node"].get("space"), "dest": st["dest"], "outcome": st["outcome_public"],
                "accept": st["accept"], "reject": st["reject"], "fast_path": st["fast_path"],
                "reason_missing": st.get("reject_reason_missing") or [], "lapsed": st.get("lapsed") or []}
        age = 0
        try:
            age = (now_t - datetime.fromisoformat(str(d.get("createdAt")).replace("Z", "+00:00"))).days
        except (ValueError, TypeError):
            pass
        if st["outcome"] == "withdrawn":
            continue
        if st["outcome"].startswith(("lab review", "not admissible")) or (st["outcome"].startswith("waiting") and age >= STALE_DAYS):
            discuss.append(line)
        elif st["outcome"].startswith(("admitted", "accepted for public", "kept personal")):
            if st["decided_at"] >= since:  # the latest counted review, not any reply
                record.append(line)
    return {"since_last_meeting": since or None, "discuss": discuss, "added": added, "record": record,
            "ignored_discussions": ignored, "edited_replies_ignored": edited}


def agenda_lines(a: dict) -> list[str]:
    lines = ["# Lab review agenda" + (f" (since {a['since_last_meeting'][:10]})" if a["since_last_meeting"] else "")]
    lines += ["", "## For discussion", ""]
    for x in a["discuss"]:
        miss = f" (👎 with no reason from {', '.join(x['reason_missing'])})" if x.get("reason_missing") else ""
        miss += f" (votes from before the last edit, to cast again: {', '.join(x['lapsed'])})" if x.get("lapsed") else ""
        lines.append(f"- #{x['number']} ({x['space']}, {x['dest']}): {x['statement']}: {x['outcome']}{miss} {x['url']}")
    for x in a["added"]:
        lines.append(f"- {x['text']} {x['url']}")
    if not a["discuss"] and not a["added"]:
        lines.append("- nothing")
    if a.get("parked"):
        lines.append(f"- Rare cases: {a['parked']}")
    lines += ["", "## For the record (decided without the meeting)", ""]
    lines += [f"- #{x['number']} ({x['space']}): {x['statement']}: {x['outcome']} by {', '.join(x['accept'] or x['fast_path'] or x['reject'])}"
              for x in a["record"]] or ["- nothing"]
    notes = []
    if a.get("ignored_discussions"):
        notes.append(f"{a['ignored_discussions']} open discussions in the category are not nodes posted by members; not listed")
    if a.get("edited_replies_ignored"):
        notes.append(f"{a['edited_replies_ignored']} edited agenda replies were ignored (add the item again instead of editing)")
    return lines + (["", *[f"Note: {n}" for n in notes]] if notes else [])
