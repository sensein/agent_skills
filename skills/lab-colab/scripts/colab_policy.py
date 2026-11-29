"""Roles as relationships (RBAC / ReBAC) for the Lab Colab Space: who can act on an item, which branches are release
paths, and what a person has decided, read at call time from the config (and its git history) and GitHub.

Relationships are facts (a group lead, a space lead, a code owner, an item's author, an agent acting for a person);
permissions are rules over them, so any role can have several holders and nobody is a special case. Everything here
is read-only. See lab-colab docs/design/teamwork.md, "Roles as relationships" and "Roles over time".
"""
from __future__ import annotations

import fnmatch
import re
import subprocess
import tomllib
import urllib.error
import urllib.parse
from datetime import datetime, timezone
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

def normalise_when(when: str) -> str:
    """An ISO date or time as a UTC timestamp (a date means the end of that day, UTC). ValueError otherwise."""
    text = when.strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", text):
        text += "T23:59:59+00:00"
    t = datetime.fromisoformat(text.replace("Z", "+00:00"))
    if t.tzinfo is None:
        t = t.replace(tzinfo=timezone.utc)
    return t.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def config_at(config_path: Path | None, when: str | None) -> dict | None:
    """The config as it stood at `when` on the meta repo's default branch (origin's HEAD, else the local HEAD), from the
    clone's git history; None if unknown. Raises ValueError for a date it cannot read."""
    if not config_path or not when:
        return None
    stamp = normalise_when(when)
    path = Path(config_path).resolve()
    try:
        top = subprocess.run(["git", "-C", str(path.parent), "rev-parse", "--show-toplevel"], capture_output=True, text=True,
                             check=True).stdout.strip()
        rel = str(path.relative_to(top))
        ref = subprocess.run(["git", "-C", top, "rev-parse", "--verify", "--quiet", "refs/remotes/origin/HEAD"],
                             capture_output=True, text=True).stdout.strip() or "HEAD"
        rev = subprocess.run(["git", "-C", top, "log", "-1", f"--before={stamp}", "--format=%H", ref, "--", rel],
                             capture_output=True, text=True, check=True).stdout.strip()
        if not rev:
            return None
        text = subprocess.run(["git", "-C", top, "show", f"{rev}:{rel}"], capture_output=True, text=True, check=True).stdout
        return {**tomllib.loads(text), "_rev": rev, "_at": stamp, "_ref": "origin default branch" if ref != "HEAD" else "local HEAD"}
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
    it = gh.get(f"/repos/{full}/issues/{number}", conditional=False)
    if not isinstance(it, dict) or not it.get("user"):
        raise ValueError(f"{full}#{number} was not found, or this login cannot read it")
    facts = {"author": _norm((it.get("user") or {}).get("login")), "assignees": [_norm(a.get("login")) for a in it.get("assignees") or []],
             "pr": "pull_request" in it, "paths": [], "base": None, "title": it.get("title") or ""}
    if facts["pr"]:
        pr = gh.get(f"/repos/{full}/pulls/{number}", conditional=False) or {}
        facts["base"] = ((pr.get("base") or {}).get("ref"))
        paths: list[str] = []
        for page in range(1, 31):  # GitHub lists at most 3000 files
            files = gh.get(f"/repos/{full}/pulls/{number}/files?per_page=100&page={page}", conditional=False)
            files = files if isinstance(files, list) else []
            for f in files:
                if isinstance(f, dict):
                    paths += ["/" + f.get("filename", "")] + (["/" + f["previous_filename"]] if f.get("previous_filename") else [])
            if len(files) < 100:
                break
        else:
            facts["files_truncated"] = True  # unseen files: treated as touching trust paths
        facts["paths"] = paths
    return facts


# --------------------------------------------------------------------------- release paths

def _branches_in(text: str) -> list[str]:
    """Branch names and patterns (globs kept) from `branches:` lists, comments removed."""
    text = re.sub(r"(?m)\s+#.*$", "", text)
    out: list[str] = []
    for m in re.finditer(r"branches:\s*\[([^\]]*)\]", text):
        out += [b.strip().strip("'\"") for b in m[1].split(",") if b.strip()]
    for m in re.finditer(r"branches:\s*\n((?:[ \t]+-[ \t]*\S+[ \t]*\n?)+)", text):
        out += [b.strip().lstrip("-").strip().strip("'\"") for b in m[1].splitlines() if b.strip()]
    return [b for b in out if b and not b.startswith("!")]


def _tag_or_release_trigger(text: str) -> bool:
    """A workflow triggered by a published release, or by pushing tags (not a docker action's `tags:` input)."""
    if re.search(r"(?m)^[ ]{0,4}release:\s*$", text):
        return True
    m = re.search(r"(?m)^[ ]{0,4}push:[ \t]*\n((?:[ ]{4,}.*\n?)+)", text)
    return bool(m and re.search(r"(?m)^\s+tags:", m[1]))


def matches_release(base: str | None, paths: dict) -> bool:
    """Whether a target branch is one of the release paths (patterns matched with fnmatch)."""
    return bool(base) and any(fnmatch.fnmatchcase(base, b["name"]) for b in paths.get("branches") or [])


def release_paths(gh, config: dict, repo: str) -> dict:
    """Which branches of `repo` are release paths, and why: a workflow there publishes from them, or another repo's
    workflow tracks them (the marketplace's tracker), else main/master/alpha and the default branch. `[release]
    branches` in the config overrides for that repo. {"branches": [{"name", "why"}], "tags": bool, "source": ...}."""
    from colab import repo_key  # noqa: PLC0415
    org = config["org"]["name"]
    full = repo if "/" in repo else f"{org}/{repo}"
    key = repo_key(full, org)
    override = ((config.get("release") or {}).get("branches") or {})
    chosen = None
    if isinstance(override, dict):
        for k, v in override.items():
            if str(k).lower() in (key, full.lower()):
                chosen = v
    if chosen is not None:
        if not isinstance(chosen, list) or not all(isinstance(b, str) and b for b in chosen):
            raise ValueError(f"[release] branches for {key} must be a list of branch names")
        found_t: dict[str, str] = {}
        tracked = _tracked_by_marketplace(gh, config, full, org, found_t, [])
        return {"repo": full, "branches": [{"name": b, "why": "[release] branches in the config"} for b in chosen]
                + [{"name": b, "why": w} for b, w in found_t.items() if b not in chosen],
                "tags": False, "tracked": tracked, "source": "config"}
    found: dict[str, str] = {}
    tags = False
    errors: list[str] = []
    try:
        listing = gh.get(f"/repos/{full}/contents/.github/workflows", conditional=False)
    except (urllib.error.URLError, OSError) as err:
        listing, _ = None, errors.append(f"workflows not listed: {str(err)[:120]}")
    for f in listing if isinstance(listing, list) else []:
        name = str(f.get("name") or "")
        if not name.endswith((".yml", ".yaml")):
            continue
        try:
            text = _decode(gh.get(f"/repos/{full}/contents/.github/workflows/{name}", conditional=False))
        except (urllib.error.URLError, OSError) as err:
            errors.append(f"workflow {name} not read: {str(err)[:120]}")
            continue
        if not PUBLISH.search(text):
            continue
        if _tag_or_release_trigger(text):
            tags = True
        for b in _branches_in(text):
            found.setdefault(b, f"workflow {name} publishes or releases from it")
    tracked = _tracked_by_marketplace(gh, config, full, org, found, errors)
    meta: dict = {}
    if not found or errors:
        try:
            meta = gh.get(f"/repos/{full}", conditional=False) or {}
        except (urllib.error.URLError, OSError) as err:
            errors.append(f"repo not read: {str(err)[:120]}")
    default = meta.get("default_branch")
    if found and not errors:
        return {"repo": full, "branches": [{"name": b, "why": w} for b, w in sorted(found.items())], "tags": tags,
                "tracked": tracked, "source": "workflows"}
    # No publishing branches found, tags-only publishing, or something failed to read: add the common release
    # branches too, so a read error never makes a release path look like none (fail closed).
    why = ("tagged releases are cut from it" if tags and not found else
           "fallback: a read failed" if errors else "fallback (no publishing workflow found)")
    for b in [x for x in (default, *FALLBACK_BRANCHES) if x]:
        if b in found:
            continue
        exists = True
        if not errors:
            try:
                exists = bool(gh.get(f"/repos/{full}/branches/{urllib.parse.quote(b)}", conditional=False))
            except (urllib.error.URLError, OSError):
                exists = True
        if exists:
            found[b] = "default branch" if b == default and not tags else why
    out = {"repo": full, "branches": [{"name": b, "why": w} for b, w in found.items()], "tags": tags, "tracked": tracked,
           "source": "workflows + fallback" if tags or errors else "fallback (no publishing workflow found)"}
    if errors:
        out["incomplete"], out["notes"] = True, errors
    return out


def _tracked_by_marketplace(gh, config: dict, full: str, org: str, found: dict, errors: list) -> bool:
    """Whether the marketplace's workflows track `full` into members' plugins; adds the tracked branch to `found`
    (the default branch when the tracker names the repo but its branch can't be read)."""
    market = str((config.get("marketplace") or {}).get("repo") or "")
    if not market or market.rsplit("/", 1)[-1].lower() == full.rsplit("/", 1)[-1].lower():
        return False
    mfull = market if "/" in market else f"{org}/{market}"
    try:
        mlist = gh.get(f"/repos/{mfull}/contents/.github/workflows", conditional=False)
    except (urllib.error.URLError, OSError) as err:
        errors.append(f"{mfull} workflows not listed: {str(err)[:120]}")
        return False
    tracked = False
    for f in mlist if isinstance(mlist, list) else []:
        name = str(f.get("name") or "")
        try:
            text = _decode(gh.get(f"/repos/{mfull}/contents/.github/workflows/{name}", conditional=False))
        except (urllib.error.URLError, OSError) as err:
            errors.append(f"{mfull} workflow {name} not read: {str(err)[:120]}")
            continue
        hits = list(re.finditer(rf"repos/{re.escape(full)}/(?:commits|branches)/([A-Za-z0-9._/-]+)", text, re.I))
        for m in hits:
            found.setdefault(m[1], f"{mfull} workflow {name} tracks it into members' plugins")
            tracked = True
        if not hits and re.search(rf"(?<![A-Za-z0-9_.-]){re.escape(full)}(?![A-Za-z0-9_-])", text, re.I):
            found.setdefault("__default__", f"{mfull} workflow {name} names the repo; tracked branch unresolved, so the default branch counts")
            tracked = True
    if "__default__" in found:
        why = found.pop("__default__")
        try:
            default = (gh.get(f"/repos/{full}", conditional=False) or {}).get("default_branch") or "main"
        except (urllib.error.URLError, OSError):
            default = "main"
        found.setdefault(default, why)
    return tracked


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
    if rp.get("tracked"):
        scope["group"] = True  # every member runs what lands there: a group-wide scope
        out["scope"] = scope
    if facts["pr"]:
        out["enters_release"] = matches_release(facts["base"], rp)
    trust = bool(facts.get("files_truncated")) or any(p.startswith(t) for p in facts["paths"] for t in TRUST_PATHS)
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
        if not out["eligible"] and pool is not leads_g:  # every lead of the space is the author: the next scope up
            out["eligible"] = [g for g in leads_g if g != facts["author"]]
            out["relations"]["lead"] += f"; no other space lead, so group leads ({gsrc})"
        out["rule"] = "a lead of the change's scope, other than its author"
        if trust:
            out["code_owners"] = exclude(owners, [facts["author"]], "author of the change")
            seen = [p for p in facts["paths"] if any(p.startswith(t) for t in TRUST_PATHS)]
            out["needs"] = "plus a code owner other than the author: " + (
                "it touches trust paths (" + ", ".join(seen)[:300] + ")" if seen else "not every changed file could be read")
            if any("/" in o for o in owners):
                out["needs"] += "; a team code owner counts only through a member who is not the author"
    elif permission == "clear":
        pool = space_l if (space_l and not scope["group"]) else sorted(set(space_l) | set(leads_g))
        out["eligible"] = exclude(pool, [facts["author"], *facts["assignees"]], "assignee or author")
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
        out["notifies"] = sorted(set(space_l) | set(leads_g)) if scope["group"] else (space_l or leads_g)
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
        else:
            out["notes"].append(f"more than {budget_pages * 50} reviewed PRs; the oldest approvals may be missing")
    except (urllib.error.URLError, OSError) as err:
        out["notes"].append(f"approvals not fully read: {str(err)[:160]}")
    audit = (config.get("security") or {}).get("audit_issue")
    if audit:
        try:
            from colab import CLEAR_MARKER  # noqa: PLC0415
            comments: list = []
            for page in range(1, 21):
                batch = gh.get(f"/repos/{org}/{meta}/issues/{audit}/comments?per_page=100&since={since}&page={page}",
                               conditional=False)
                batch = batch if isinstance(batch, list) else []
                comments += batch
                if len(batch) < 100:
                    break
            else:
                out["notes"].append("more than 2000 audit comments since then; the newest clears may be missing")
            for c in comments:
                m = CLEAR_MARKER.search(str(c.get("body") or ""))
                if m and _norm((c.get("user") or {}).get("login")) == login:
                    out["clears"].append({"item": m["item"], "at": c.get("created_at"), "url": c.get("html_url"),
                                          "edited": c.get("updated_at") != c.get("created_at")})
        except (urllib.error.URLError, OSError) as err:
            out["notes"].append(f"security clears not read: {str(err)[:160]}")
    try:
        commits: list = []
        for page in range(1, 11):
            batch = gh.get(f"/repos/{org}/{meta}/commits?path=.colab/config.toml&author={urllib.parse.quote(login)}"
                           f"&since={since}&per_page=100&page={page}", conditional=False)
            batch = batch if isinstance(batch, list) else []
            commits += batch
            if len(batch) < 100:
                break
        else:
            out["notes"].append("more than 1000 config commits since then; the oldest may be missing")
        for c in commits:
            out["config_changes"].append({"commit": str(c.get("sha") or "")[:12], "at": ((c.get("commit") or {}).get("author") or {}).get("date"),
                                          "message": (str(((c.get("commit") or {}).get("message") or "")).splitlines() or [""])[0][:120],
                                          "url": c.get("html_url")})
    except (urllib.error.URLError, OSError) as err:
        out["notes"].append(f"config changes not read: {str(err)[:160]}")
    return out


# --------------------------------------------------------------------------- blocking, and critical issues

BLOCKS_LINE = re.compile(r"(?im)^\s*(?:[-*]\s*)?(?:\*\*)?(?:blocks|blocked|blocking|waiting on)(?:\*\*)?\s*:\s*(.+)$")


MAX_BLOCKED = 5


def blocked_people(text: str) -> list[str]:
    """The people an item names as blocked or waiting: lines such as `blocks: @x, @y` or `Waiting on: @x for ...`,
    outside code blocks and quotes. Emails and @org/team mentions don't count. Blocking is a fact recorded by name,
    never guessed from age; callers keep only lab members and cap the count (it is still data, rule 7)."""
    text = re.sub(r"(?ms)^\s*```.*?^\s*```", "", text or "")
    out: list[str] = []
    for m in BLOCKS_LINE.finditer(text):
        out += [_norm(x).rstrip("-") for x in re.findall(r"(?<![\w.@])@([A-Za-z0-9](?:[A-Za-z0-9-]{0,38}))(?![\w/-])", m[1])]
    return sorted(set(x for x in out if x))


def neutralise_mentions(text: str) -> str:
    """Stop @mentions in free text from notifying anyone: only the leads line of a critical issue notifies."""
    return re.sub(r"(?<![\w.])@(?=[A-Za-z0-9])", "@\u200b", text or "")


def critical_issue(config: dict, gh, space: str, title: str, body: str, repo: str | None = None,
                   sensitive: bool = False) -> dict:
    """Plan a critical (P0) issue: which repo, which leads to @mention, and the text. It goes in the space's repo, or in
    the private meta repo when that repo is public (or unreadable) and the matter is sensitive. Writes nothing."""
    from colab import repo_key, repo_ref, scan_text  # noqa: PLC0415
    org, meta = config["org"]["name"], config["org"]["meta_repo"]
    spaces = config.get("spaces") or {}
    if space != "group" and space not in spaces:
        raise ValueError(f"unknown space {space!r} (or use 'group')")
    if space == "group":
        if repo:
            raise ValueError("--repo does not apply to the 'group' scope: it goes in the meta repo")
        target, leads = f"{org}/{meta}", group_leads(config, gh)[0]
    else:
        own = [repo_ref(r, org) for r in (spaces[space].get("repos") or [])
               if "/" not in str(r) or str(r).lower().startswith(f"{org.lower()}/")]
        if repo:
            target = repo_ref(repo, org)
            if repo_key(target, org) not in {repo_key(r, org) for r in own}:
                raise ValueError(f"{repo} is not one of space {space}'s repos in {org}")
        else:
            target = own[0] if own else f"{org}/{meta}"
        leads = space_leads(config, space)
        if scope_of(config, target)["group"]:
            leads = sorted(set(leads) | set(group_leads(config, gh)[0]))
    def visibility(full: str) -> str | None:
        try:
            return (gh.get(f"/repos/{full}", conditional=False) or {}).get("visibility")
        except (urllib.error.URLError, OSError):
            return None
    why, problems = "", []
    vis = visibility(target)
    if sensitive and vis != "private" and target != f"{org}/{meta}":
        why = f"{target} is {vis or 'not readable'} and the matter is sensitive, so the issue goes in the private meta repo"
        target, vis = f"{org}/{meta}", visibility(f"{org}/{meta}")
    if sensitive and vis != "private":
        problems.append(f"{target} is {vis or 'not readable'}: a sensitive critical issue needs a private repo")
    if not leads:
        problems.append("no leads are listed for this scope, so nobody would be notified: tell an org admin")
    patterns = (config.get("scan") or {}).get("patterns") or {}
    if not patterns:
        problems.append("no [scan] patterns in the config: the text cannot be leak-scanned")
    title_1 = " ".join(str(title).split())
    mentions = " ".join(f"@{x}" for x in leads)
    text = (f"**Critical:** {neutralise_mentions(title_1)}\n\n{mentions}: this needs attention now.\n\n"
            f"`Affects: {space} · Risk: high · Blocks or unblocks: see below · Review: the leads above`\n\n"
            f"{neutralise_mentions(body.strip())}\n\n<!-- colab-critical -->")
    hits = scan_text(text, patterns)
    return {"repo": target, "title": neutralise_mentions(f"[critical] {title_1}")[:250], "body": text, "leads": leads,
            "visibility": vis, "routed_private": bool(why), "why": why, "scan": hits, "problems": problems,
            "ok": not any(hits.values()) and not problems}
