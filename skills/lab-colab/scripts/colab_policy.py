"""Roles as relationships (RBAC / ReBAC) for the Lab Colab Space: who can act on an item, which branches are release
paths, and what a person has decided, read at call time from the config (and its git history) and GitHub.

Relationships are facts (a group lead, a space lead, a code owner, an item's author, an agent acting for a person);
permissions are rules over them, so any role can have several holders and nobody is a special case. Everything here
is read-only. See lab-colab docs/design/teamwork.md, "Roles as relationships" and "Roles over time".
"""
from __future__ import annotations

import re
import subprocess
import tomllib
import urllib.error
import urllib.parse
from pathlib import Path

PERMISSIONS = ("approve", "clear", "admit-knowledge", "change-role", "critical")
FALLBACK_BRANCHES = ("main", "master", "alpha")
PUBLISH = re.compile(r"(?i)(pypi|twine upload|uv publish|npm publish|docker/build-push-action|docker push|gh release|"
                     r"softprops/action-gh-release|auto shipit|actions/deploy-pages|gh-pages|peaceiris/actions-gh-pages|"
                     r"create[-_ ]release|semantic-release|goreleaser|deploy)")
TRUST_PATHS = ("/.colab/", "/.github/workflows/", "/.github/CODEOWNERS", "/bus/")


def _norm(login) -> str:
    return str(login or "").lstrip("@").strip().lower()


# --------------------------------------------------------------------------- relationships

def config_at(config_path: Path | None, when: str | None) -> dict | None:
    """The config as it stood at `when` (an ISO date or time), from the meta clone's git history; None if unknown."""
    if not config_path or not when:
        return None
    path = Path(config_path).resolve()
    try:
        top = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             check=True).stdout.strip()
        rel = str(path.relative_to(top))
        rev = subprocess.run(["git", "-C", top, "log", "-1", f"--before={when}", "--format=%H", "--", rel],
                             capture_output=True, text=True, check=True).stdout.strip()
        if not rev:
            return None
        text = subprocess.run(["git", "-C", top, "show", f"{rev}:{rel}"], capture_output=True, text=True, check=True).stdout
        return {**tomllib.loads(text), "_rev": rev}
    except (subprocess.CalledProcessError, OSError, ValueError, tomllib.TOMLDecodeError):
        return None


def group_leads(config: dict, gh=None) -> tuple[list[str], str]:
    """(logins, source): `[org] leads` when set, else the org's admins as read from GitHub."""
    leads = [_norm(x) for x in ((config.get("org") or {}).get("leads") or []) if _norm(x)]
    if leads:
        return sorted(set(leads)), "[org] leads"
    if gh is not None:
        try:
            admins = gh.get(f"/orgs/{config['org']['name']}/members?role=admin&per_page=100", conditional=False)
            if isinstance(admins, list):
                return sorted({_norm(a.get("login")) for a in admins if isinstance(a, dict)}), "org admins (no [org] leads set)"
        except (urllib.error.URLError, OSError):
            pass
    return [], "none found"


def space_leads(config: dict, space: str) -> list[str]:
    spec = (config.get("spaces") or {}).get(space) or {}
    raw = spec.get("leads") or spec.get("stewards") or ([spec["steward"]] if spec.get("steward") else [])
    return sorted({_norm(x) for x in raw if _norm(x)})


def group_repos(config: dict) -> set[str]:
    """Repos whose changes reach every member: the meta repo, the marketplace repo, `[org] group_repos`."""
    org = config.get("org") or {}
    out = {str(org.get("meta_repo") or "").lower()}
    market = str((config.get("marketplace") or {}).get("repo") or "").rsplit("/", 1)[-1].lower()
    out |= {market} | {str(r).rsplit("/", 1)[-1].lower() for r in org.get("group_repos") or []}
    return {r for r in out if r}


def scope_of(config: dict, repo: str) -> dict:
    """{"spaces": [...], "group": bool}: the spaces a repo belongs to, and whether it is group-wide."""
    from colab import repo_key, repo_spaces  # noqa: PLC0415
    key = repo_key(repo, config["org"]["name"])
    return {"spaces": sorted(repo_spaces(config).get(key, [])), "group": key.rsplit("/", 1)[-1] in group_repos(config)}


# --------------------------------------------------------------------------- item facts

def parse_item(ref: str, home: str) -> tuple[str, int]:
    m = re.fullmatch(r"(?:(?P<owner>[A-Za-z0-9_.-]+)/)?(?P<name>[A-Za-z0-9_.-]+)#(?P<n>\d+)", ref.strip())
    if not m:
        raise ValueError(f"item must look like <owner>/<repo>#<n> or <repo>#<n>, got {ref!r}")
    return f"{m['owner'] or home}/{m['name']}", int(m["n"])


def item_facts(gh, full: str, number: int) -> dict:
    """Author, assignees, kind, and (for a PR) the changed paths and target branch."""
    it = gh.get(f"/repos/{full}/issues/{number}", conditional=False) or {}
    facts = {"author": _norm((it.get("user") or {}).get("login")), "assignees": [_norm(a.get("login")) for a in it.get("assignees") or []],
             "pr": "pull_request" in it, "paths": [], "base": None, "title": it.get("title") or ""}
    if facts["pr"]:
        pr = gh.get(f"/repos/{full}/pulls/{number}", conditional=False) or {}
        facts["base"] = ((pr.get("base") or {}).get("ref"))
        files = gh.get(f"/repos/{full}/pulls/{number}/files?per_page=100", conditional=False)
        facts["paths"] = ["/" + f.get("filename", "") for f in files if isinstance(f, dict)] if isinstance(files, list) else []
    return facts


# --------------------------------------------------------------------------- release paths

def _branches_in(text: str) -> list[str]:
    out: list[str] = []
    for m in re.finditer(r"branches:\s*\[([^\]]*)\]", text):
        out += [b.strip().strip("'\"") for b in m[1].split(",") if b.strip()]
    for m in re.finditer(r"branches:\s*\n((?:\s+-\s*\S+\s*\n?)+)", text):
        out += [b.strip().lstrip("-").strip().strip("'\"") for b in m[1].splitlines() if b.strip()]
    return [b for b in out if b and "*" not in b]


def release_paths(gh, config: dict, repo: str) -> dict:
    """Which branches of `repo` are release paths, and why: a workflow there publishes from them, or another repo's
    workflow tracks them (the marketplace's tracker), else main/master/alpha and the default branch. `[release]
    branches` in the config overrides for that repo. {"branches": [{"name", "why"}], "tags": bool, "source": ...}."""
    from colab import repo_key  # noqa: PLC0415
    org = config["org"]["name"]
    full = repo if "/" in repo else f"{org}/{repo}"
    key = repo_key(full, org)
    override = ((config.get("release") or {}).get("branches") or {})
    if isinstance(override, dict) and (override.get(key) or override.get(full)):
        return {"repo": full, "branches": [{"name": b, "why": "[release] branches in the config"} for b in override.get(key) or override.get(full)],
                "tags": False, "source": "config"}
    found: dict[str, str] = {}
    tags = False
    try:
        listing = gh.get(f"/repos/{full}/contents/.github/workflows", conditional=False)
    except (urllib.error.URLError, OSError):
        listing = None
    for f in listing if isinstance(listing, list) else []:
        name = str(f.get("name") or "")
        if not name.endswith((".yml", ".yaml")):
            continue
        try:
            text = gh.get(f"/repos/{full}/contents/.github/workflows/{name}", conditional=False)
        except (urllib.error.URLError, OSError):
            continue
        text = _decode(text)
        if not PUBLISH.search(text):
            continue
        if re.search(r"(?m)^\s*release:\s*$|^\s*tags:", text):
            tags = True
        for b in _branches_in(text):
            found.setdefault(b, f"workflow {name} publishes or releases from it")
    market = str((config.get("marketplace") or {}).get("repo") or "")
    if market and market.rsplit("/", 1)[-1] != full.rsplit("/", 1)[-1]:
        mfull = market if "/" in market else f"{org}/{market}"
        try:
            mlist = gh.get(f"/repos/{mfull}/contents/.github/workflows", conditional=False)
        except (urllib.error.URLError, OSError):
            mlist = None
        for f in mlist if isinstance(mlist, list) else []:
            name = str(f.get("name") or "")
            try:
                text = _decode(gh.get(f"/repos/{mfull}/contents/.github/workflows/{name}", conditional=False))
            except (urllib.error.URLError, OSError):
                continue
            for m in re.finditer(rf"repos/{re.escape(full)}/commits/([A-Za-z0-9._/-]+)", text):
                found.setdefault(m[1], f"{mfull} workflow {name} tracks it into members' plugins")
    if found or tags:
        return {"repo": full, "branches": [{"name": b, "why": w} for b, w in sorted(found.items())], "tags": tags,
                "source": "workflows"}
    try:
        meta = gh.get(f"/repos/{full}", conditional=False) or {}
    except (urllib.error.URLError, OSError):
        meta = {}
    default = meta.get("default_branch")
    names = list(dict.fromkeys([b for b in (default, *FALLBACK_BRANCHES) if b]))
    existing = []
    for b in names:
        try:
            if gh.get(f"/repos/{full}/branches/{urllib.parse.quote(b)}", conditional=False):
                existing.append(b)
        except (urllib.error.URLError, OSError):
            pass
    return {"repo": full, "branches": [{"name": b, "why": "default branch" if b == default else "common release branch name"}
                                       for b in existing], "tags": False, "source": "fallback (no publishing workflow found)"}


def _decode(blob) -> str:
    import base64  # noqa: PLC0415
    if isinstance(blob, str):
        return blob
    if isinstance(blob, dict) and blob.get("content"):
        try:
            return base64.b64decode(blob["content"]).decode("utf-8", "replace")
        except (ValueError, TypeError):
            return ""
    return ""


# --------------------------------------------------------------------------- permissions

def who_can(permission: str, ref: str, config: dict, gh, at_config: dict | None = None) -> dict:
    """Who may take `permission` on item `ref`, and why: the rule, the relationships it used, who is excluded.
    `at_config` evaluates against the config as it stood at an earlier time."""
    if permission not in PERMISSIONS:
        raise ValueError(f"permission must be one of {', '.join(PERMISSIONS)}")
    cfg = at_config or config
    full, number = parse_item(ref, config["org"]["name"])
    facts = item_facts(gh, full, number)
    scope = scope_of(cfg, full)
    leads_g, gsrc = group_leads(cfg, gh)
    space_l = sorted({x for s in scope["spaces"] for x in space_leads(cfg, s)})
    from colab import code_owners  # noqa: PLC0415
    owners = sorted({_norm(o) for o in code_owners(cfg)})
    out = {"permission": permission, "item": f"{full}#{number}", "author": facts["author"], "scope": scope,
           "eligible": [], "excluded": [], "rule": "", "needs": "", "relations": {}}
    rp = release_paths(gh, cfg, full)
    out["release_paths"] = rp
    if any("members' plugins" in b["why"] for b in rp["branches"]):
        scope["group"] = True  # every member runs what lands there: a group-wide scope
        out["scope"] = scope
    if facts["pr"]:
        out["enters_release"] = facts["base"] in {b["name"] for b in rp["branches"]}
    trust = any(p.startswith(t) for p in facts["paths"] for t in TRUST_PATHS)
    out["touches_trust_paths"] = trust

    def exclude(pool: list[str], who: list[str], why: str) -> list[str]:
        for w in who:
            if w and w in pool:
                out["excluded"].append({"login": w, "why": why})
        return [p for p in pool if p not in who]

    if permission == "approve":
        if scope["group"]:
            pool, rel = leads_g, f"group lead ({gsrc})"
        elif space_l:
            pool, rel = space_l, f"lead of space {', '.join(scope['spaces'])}"
        else:
            pool, rel = leads_g, f"group lead ({gsrc}); the repo is in no space"
        out["relations"]["lead"] = rel
        out["eligible"] = exclude(pool, [facts["author"]], "author of the change")
        out["rule"] = "a lead of the change's scope, other than its author"
        if trust:
            out["code_owners"] = exclude(owners, [facts["author"]], "author of the change")
            out["needs"] = "plus a code owner other than the author: it touches trust paths (" + ", ".join(
                p for p in facts["paths"] if any(p.startswith(t) for t in TRUST_PATHS))[:300] + ")"
    elif permission == "clear":
        out["eligible"] = exclude(space_l, [facts["author"], *facts["assignees"]], "assignee or author")
        out["rule"] = "a lead of the item's spaces, other than its assignee, its claimant, and the person acting"
        out["needs"] = "the claimant and the person acting are excluded at clear time"
    elif permission == "admit-knowledge":
        out["eligible"] = exclude(sorted(set(space_l) | set(leads_g)), [facts["author"]], "author")
        out["rule"] = "two distinct people other than the author (a person and their agents count as one); anyone in the group may review"
        out["needs"] = "two concurring reviews; listed people are suggested reviewers, not the only ones"
    elif permission == "change-role":
        out["eligible"] = exclude(leads_g, [facts["author"]], "author of the change")
        out["rule"] = "a group lead other than the author (for space leads, a lead of that space also counts)"
        if space_l:
            out["also"] = exclude(space_l, [facts["author"]], "author of the change")
    elif permission == "critical":
        out["eligible"] = ["anyone in the org"]
        out["notifies"] = space_l or leads_g
        out["rule"] = "anyone may raise it; it @mentions the scope's leads"
    if at_config is not None:
        out["evaluated_at_config"] = at_config.get("_rev")
    return out


# --------------------------------------------------------------------------- decisions

def decisions(gh, config: dict, login: str, since: str, budget_pages: int = 3) -> dict:
    """What `login` has decided since `since`: PR approvals, security clears, and role or config changes, each with
    a link. Read-only; the relationship each relied on is evaluated by the caller (who_can --at) when needed."""
    org, meta = config["org"]["name"], config["org"]["meta_repo"]
    login = _norm(login)
    out = {"login": login, "since": since, "approvals": [], "clears": [], "config_changes": [], "notes": []}
    try:
        for page in range(1, budget_pages + 1):
            q = urllib.parse.quote(f"org:{org} is:pr reviewed-by:{login} updated:>={since[:10]}")
            res = gh.get(f"/search/issues?q={q}&per_page=50&page={page}", conditional=False) or {}
            items = res.get("items") or [] if isinstance(res, dict) else []
            for it in items:
                full = str(it.get("repository_url") or "").split("/repos/")[-1]
                reviews = gh.get(f"/repos/{full}/pulls/{it['number']}/reviews?per_page=100", conditional=False)
                for r in reviews if isinstance(reviews, list) else []:
                    if _norm((r.get("user") or {}).get("login")) == login and r.get("state") == "APPROVED" \
                            and str(r.get("submitted_at") or "") >= since:
                        out["approvals"].append({"item": f"{full}#{it['number']}", "at": r.get("submitted_at"),
                                                 "url": r.get("html_url") or it.get("html_url")})
            if len(items) < 50:
                break
    except (urllib.error.URLError, OSError) as err:
        out["notes"].append(f"approvals not fully read: {str(err)[:160]}")
    audit = (config.get("security") or {}).get("audit_issue")
    if audit:
        try:
            from colab import CLEAR_MARKER  # noqa: PLC0415
            comments = gh.get(f"/repos/{org}/{meta}/issues/{audit}/comments?per_page=100&since={since}", conditional=False)
            for c in comments if isinstance(comments, list) else []:
                m = CLEAR_MARKER.search(str(c.get("body") or ""))
                if m and _norm((c.get("user") or {}).get("login")) == login:
                    out["clears"].append({"item": m["item"], "at": c.get("created_at"), "url": c.get("html_url"),
                                          "edited": c.get("updated_at") != c.get("created_at")})
        except (urllib.error.URLError, OSError) as err:
            out["notes"].append(f"security clears not read: {str(err)[:160]}")
    try:
        commits = gh.get(f"/repos/{org}/{meta}/commits?path=.colab/config.toml&author={urllib.parse.quote(login)}"
                         f"&since={since}&per_page=100", conditional=False)
        for c in commits if isinstance(commits, list) else []:
            out["config_changes"].append({"commit": str(c.get("sha") or "")[:12], "at": ((c.get("commit") or {}).get("author") or {}).get("date"),
                                          "message": str(((c.get("commit") or {}).get("message") or "")).splitlines()[0][:120],
                                          "url": c.get("html_url")})
    except (urllib.error.URLError, OSError) as err:
        out["notes"].append(f"config changes not read: {str(err)[:160]}")
    return out
