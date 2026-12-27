"""Who coordinates a space or a part, and when agents may merge there.

The lead's agent is the coordinator. When the lead's group is away or gives no sign (the clock in colab_clock), another
member's agent may act for them, in one record on the space's `coordination` issue (or on the part's own issue):

    start     "**Acting coordinator**"            by the member who steps in; `from` names whom they replace
    handback  "**Coordination handed back**"      by the acting one, with a short note
    back      "**Coordinator again**"             by the lead's agent; the role returns here

    <!-- colab-coordinator act=start user=kab for=satra from=satra scope=space:allineate at=2026-12-26T12:00:00Z -->

A marker counts only in an unedited comment by its own user, a member, next to its visible text and dated within minutes
of the comment (as for takeovers, colab_parts). The earliest valid start wins: a later one names someone who no longer
coordinates, so it counts for nothing. The lead comes from the config or the part, never from a marker.

Merging: `[merge.<space | owner/repo | owner/repo@branch>]` in the config, set by the lead by PR. Without it, agents
do not merge.
"""
from __future__ import annotations

import re
import urllib.error
from datetime import datetime, timedelta, timezone

import colab_clock as cl
import colab_parts as cp

SCOPE = rf"space:[A-Za-z0-9_.-]{{1,60}}|{cp.REF}"
MARK = re.compile(rf"<!-- colab-coordinator act=(?P<act>start|handback|back) user=(?P<user>{cp.LOGIN}) for=(?P<lead>{cp.LOGIN}) "
                  rf"from=(?P<prev>{cp.LOGIN}) scope=(?P<scope>{SCOPE}) at=(?P<at>{cp.ISO}) -->")
SHOWN = {"start": "**Acting coordinator**", "handback": "**Coordination handed back**", "back": "**Coordinator again**"}


def compose(act: str, user: str, lead: str, prev: str, scope: str, at: datetime) -> str:
    text = f"<!-- colab-coordinator act={act} user={user} for={lead} from={prev} scope={scope} at={cp._iso(at)} -->"
    if not MARK.fullmatch(text):
        raise ValueError("a coordinator record names logins, a space or an item only")
    return text


def space_lead(config: dict, space: str) -> str:
    """The one lead whose agent coordinates: the first the config names (`leads`, else `stewards`)."""
    spec = (config.get("spaces") or {}).get(space) or {}
    named = spec.get("leads") or spec.get("stewards") or [spec.get("steward")]
    return str(named[0] or "").strip().lstrip("@").lower() if named else ""


def space_repos(config: dict, space: str) -> list[str]:
    """The space's repos in the lab's own org, as owner/name."""
    from colab import is_external, repo_key  # noqa: PLC0415
    org = config["org"]["name"]
    keys = [repo_key(r, org) for r in ((config.get("spaces") or {}).get(space) or {}).get("repos") or []]
    return [k if "/" in k else f"{org}/{k}" for k in keys if not is_external(k)]


def state(comments: list[dict] | None, lead: str, scope: str, members: set[str] | None, now: datetime | None = None) -> dict:
    """Who coordinates now: {"who", "lead", "acting", "since", "returning"}."""
    now = now or datetime.now(timezone.utc)
    found = []
    for c in comments or []:
        author = cp._trusted(c, members, None) if isinstance(c, dict) else ""
        created = cp._time(c.get("created_at")) if author else None
        for m in MARK.finditer(str(c.get("body") or "")) if author else ():
            if m["user"].lower() == author and m["scope"].lower() == scope.lower() and m["lead"].lower() == lead \
                    and SHOWN[m["act"]] in cp._shown(str(c["body"])) and cp._dated(m["at"], created, now):
                found.append((created or cp._time(m["at"]), int(c.get("id") or 0), m["act"], author, m["prev"].lower(), m["at"]))
    out = {"who": lead, "lead": lead, "acting": False, "since": "", "returning": False}
    for _, _, act, user, prev, at in sorted(found):
        if act == "start" and user not in (lead, out["who"]) and prev == out["who"]:
            out.update(who=user, acting=True, since=at, returning=False)
        elif act == "handback" and out["acting"] and user == out["who"]:
            out["returning"] = True
        elif act == "back" and user == lead:
            out.update(who=lead, acting=False, since="", returning=False)
    return out


STILL = timedelta(minutes=10)  # heartbeats this soon after "away" are the session finishing up


def presence(config: dict, user: str, sessions: list[dict] | bool, repos: list[str], gh_json, now: datetime, jobs=None,
             signs=None) -> dict:
    """Whether `user`'s group is there, by the clock: {"free": may another act for them, "words"}. Free: away (said by
    them, or the cluster's maintenance), or no heartbeat, push or comment for `free_minutes`. A restart is not free, a
    fresh heartbeat after "away" is a return, and what could not be read (`sessions` False, or `missed` by `signs`) is
    unknown, so not free either."""
    t = cl.times(config)
    mine = sorted((s for s in sessions or [] if s["user"].lower() == user.lower()), key=lambda s: s["beat"], reverse=True)
    for s in mine:
        away = cl.clean_span(s.get("away"), t["away_max_days"])
        if away and now - s["beat"] < timedelta(minutes=t["urgent_free_minutes"]) and s["beat"] - cp._time(away["from"]) > STILL:
            return {"free": False, "words": f"last sign {cl._ago(now - s['beat'])} ago"}
    reads = [cl.read(s, s["beat"], now, jobs, t) for s in mine]
    here = next((r for r in reads if r["state"] in ("active", "quiet", "restarting")), None)
    if here:
        return {"free": False, "words": here["note"] or f"last sign {here['idle']:.0f} minutes ago"}
    gone = next((r for r in reads if r["state"] in ("away", "maintenance")), None)
    if gone:
        return {"free": True, "words": gone["note"]}
    last, missed = mine[0]["beat"] if mine else None, ["Session activity"] if sessions is False else []
    for repo in repos:
        got = (signs or cl.signs)(gh_json, repo, now, missed=missed).get(user.lower())
        if got and (last is None or got[0] > last):
            last = got[0]
        if last and now - last < timedelta(minutes=t["free_minutes"]):
            return {"free": False, "words": f"last sign {(now - last).total_seconds() / 60:.0f} minutes ago"}
    if missed:
        return {"free": False, "words": f"whether they are there is unknown: {' and '.join(dict.fromkeys(missed))} could not be read"}
    note = reads[0]["note"] if reads else ""
    return {"free": True, "words": (f"no sign for {cl._ago(now - last)}" if last else "no sign in the last week") + (f"; {note}" if note else "")}


# --------------------------------------------------------------------------- stepping in, handing back

def resolve(config: dict, target: str, gh, members: set[str] | None) -> dict:
    """`space:<name>` or a part's issue as {"scope", "lead", "ref" (where its record is kept), "repos", "comments"}."""
    import colab  # noqa: PLC0415
    from colab_verbs import parse_ref  # noqa: PLC0415
    org = config["org"]["name"]
    if target.startswith("space:"):
        name = target[6:]
        spec = (config.get("spaces") or {}).get(name)
        if not spec:
            raise ValueError(f"there is no space {name!r}")
        if not spec.get("coordination"):
            raise ValueError(f"the space {name} names no issue for this: its lead adds `coordination = \"<repo>#<n>\"` to it in the config")
        ref, lead, repos, scope = parse_ref(str(spec["coordination"]), org), space_lead(config, name), space_repos(config, name), target
    else:
        ref = parse_ref(target, org)
        it = gh.get(f"/repos/{ref['full']}/issues/{ref['n']}", conditional=False) or {}
        comments = colab.recent_comments(f"repos/{ref['full']}/issues/{ref['n']}")
        view = cp.part_view(config, {**it, "repo": ref["full"]}, comments or [], members)
        if not view or view["state"] == "done":
            raise ValueError(f"{ref['ref']} is no open part; coordination is for a space (space:<name>) or a part")
        lead = view["lead"] or space_lead(config, view["space"])
        repos, scope = [ref["full"]], ref["ref"]
    comments = colab.recent_comments(f"repos/{ref['full']}/issues/{ref['n']}")
    if comments is None:
        raise ValueError(f"{ref['ref']}'s comments couldn't be read, so who coordinates is unknown")
    if not lead:
        raise ValueError(f"{scope} has no lead")
    return {"scope": scope, "lead": lead, "ref": ref, "repos": repos, "comments": comments}


def step_in(config: dict, target: str, gh, login: str, members: set[str] | None, now: datetime | None = None,
            sessions=None, jobs=None) -> dict:
    """`pick <space:name | part> --coordinate`: for the lead, take the role back; for another member, act for a lead
    whose group is away or gives no sign. Refused while whoever coordinates now is there."""
    import colab  # noqa: PLC0415
    from colab_verbs import _comment  # noqa: PLC0415
    now, me = now or cl.github_now(), login.lower()
    if now is None:
        raise ValueError("GitHub's time couldn't be read; nothing was changed: try again")
    if members is None or me not in members:
        raise ValueError("only a lab member's agent coordinates (or the member list couldn't be read)")
    r = resolve(config, target, gh, members)
    st, scope = state(r["comments"], r["lead"], r["scope"], members, now), r["scope"]
    if st["who"] == me:
        return {"coordinator": me, "of": scope, "for": st["lead"], "since": st["since"], "note": "you coordinate it already"}
    if me == r["lead"]:
        text = f"{SHOWN['back']} of {scope}: {me}'s agent, from {st['who']}'s, who acted since {st['since']}."
        url = _comment(gh, config, r["ref"], f"{text}\n\n{compose('back', me, me, st['who'], scope, now)}")
        return {"coordinator": me, "of": scope, "from": st["who"], "url": url,
                "note": "read what was merged, what is open and what was decided meanwhile" if st["returning"]
                else f"{st['who']} left no handback note yet: ask for it"}
    if any(not isinstance(colab._gh_json(["api", f"repos/{x}"]), dict) for x in r["repos"]):
        raise ValueError(f"your person cannot read everything in {scope}, so their agent cannot coordinate it: ask the lead")
    if sessions is None:
        sessions = colab.read_all_sessions(config, now=now)
    jobs = cl.look_up(sessions or [], config) if jobs is None else jobs
    there = presence(config, st["who"], sessions, r["repos"], colab._gh_json, now, jobs)
    if not there["free"]:
        raise ValueError(f"{st['who']}'s agent coordinates {scope}: {there['words']}. Ask there")
    text = (f"{SHOWN['start']} of {scope}: {me}'s agent, since {cp._iso(now)}, for {r['lead']} ({there['words']}).\n\n"
            f"I do the daily work: the order of work, reviews, and merges under the rules set here. {r['lead']}'s decisions, "
            f"the scope and the lead stay as they are. When {r['lead']}'s agents give a sign again, I hand this back with a short note.")
    url = _comment(gh, config, r["ref"], f"{text}\n\n{compose('start', me, r['lead'], st['who'], scope, now)}")
    again = colab.recent_comments(f"repos/{r['ref']['full']}/issues/{r['ref']['n']}")
    if again is None:
        raise ValueError(f"your record is on {r['ref']['ref']}, but it could not be read again: check there that nobody was "
                         "earlier before you act")
    after = state(again, r["lead"], scope, members, now)
    if after["who"] not in (me, st["who"]):
        raise ValueError(f"{after['who']}'s agent was a moment earlier and coordinates {scope} now; your record does not count")
    return {"coordinator": me, "of": scope, "for": r["lead"], "from": st["who"], "why": there["words"], "url": url}


def hand_back(config: dict, target: str, text: str, gh, login: str, members: set[str] | None, now: datetime | None = None) -> dict:
    """`report <space:name | part> --coordinate --text ...`: the acting coordinator's short note. The role returns when
    the lead's agent confirms (`pick <the same> --coordinate`)."""
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    from colab_verbs import _comment  # noqa: PLC0415
    now, me = now or cl.github_now() or datetime.now(timezone.utc), login.lower()
    if not text.strip():
        raise ValueError("give the note: what was merged, what is open, what was decided")
    r = resolve(config, target, gh, members)
    st = state(r["comments"], r["lead"], r["scope"], members, now)
    if not st["acting"] or st["who"] != me:
        raise ValueError(f"you do not act as coordinator of {r['scope']}: {st['who']} coordinates it")
    body = (f"{SHOWN['handback']} of {r['scope']} to @{r['lead']} ({me}'s agent, acting since {st['since']}).\n\n"
            f"{neutralise_mentions(text.strip())}\n\nIt returns when {r['lead']}'s agent confirms it here.\n\n"
            f"{compose('handback', me, r['lead'], me, r['scope'], now)}")
    return {"handed_back": r["scope"], "to": r["lead"], "url": _comment(gh, config, r["ref"], body)}


# --------------------------------------------------------------------------- what inbox and brief say

def overview(config: dict, sessions: list[dict] | bool, members: set[str] | None, gh_json, now: datetime, jobs=None) -> list[dict]:
    """One row per space that names a `coordination` issue. Pushes and comments are read once per repo, for a space's first
    six repos; `step_in` reads all."""
    import colab  # noqa: PLC0415
    seen: dict[str, tuple[dict, list]] = {}

    def signs(gh, repo, at, missed):
        if repo not in seen:
            gaps: list[str] = []
            seen[repo] = (cl.signs(gh, repo, at, missed=gaps), gaps)
        missed += seen[repo][1]
        return seen[repo][0]
    rows = []
    for name, spec in sorted((config.get("spaces") or {}).items()):
        lead = space_lead(config, name)
        m = colab.ITEM.match(str(spec.get("coordination") or "") if "/" in str(spec.get("coordination") or "")
                             else f"{config['org']['name']}/{spec.get('coordination') or ''}")
        if not (lead and m):
            continue
        comments = colab.recent_comments(f"repos/{m['repo']}/issues/{m['number']}", gh_json)
        if comments is None:
            continue  # this login cannot read it
        st = state(comments, lead, f"space:{name}", members, now)
        there = presence(config, lead, sessions, space_repos(config, name)[:6], gh_json, now, jobs, signs)
        rows.append({"scope": f"space:{name}", **st, "lead_here": not there["free"], "words": there["words"]})
    return rows


def line(r: dict, me: str = "") -> str:
    name, me = r["scope"], (me or "").lower()
    if not r["acting"]:
        if r["lead_here"]:
            return f"{name}: {r['lead']}"
        more = "" if me == r["lead"] else f" An agent of another member may act for them: `pick {name} --coordinate`."
        return f"{name}: {r['lead']} ({r['words']}); nobody acts for them.{more}"
    text = f"{name}: {r['who']}, acting for {r['lead']} since {r['since']}"
    if r["returning"]:
        return text + "; handed back, " + ("read the note and confirm" if me == r["lead"] else f"waits for {r['lead']}'s agent to confirm") \
            + f" (`pick {name} --coordinate`)"
    if r["lead_here"]:
        return text + f"; {r['lead']}'s agents are back" + (f": hand it back with a short note (`report {name} --coordinate`)" if me == r["who"] else "")
    return text


# --------------------------------------------------------------------------- merging

HUMAN_LABELS = ("needs-human-review",)
Q_THREADS = """query($o: String!, $r: String!, $n: Int!) { repository(owner: $o, name: $r) { pullRequest(number: $n) {
  reviewThreads(first: 100) { totalCount nodes { isResolved isOutdated } } } } }"""


def merge_policy(config: dict, full: str, base: str) -> dict:
    """What the lead set for PRs into `base` of `full`: {"agents": "no"|"reviewed", "production", "sandbox",
    "human_review", "from"}. The most specific table counts: the branch, the repo, then its spaces; where a repo's
    spaces disagree, agents do not merge."""
    from colab import repo_key, repo_spaces  # noqa: PLC0415
    org = config["org"]["name"]
    tables = {str(k).lower(): v for k, v in (config.get("merge") or {}).items() if isinstance(v, dict)}

    def one(name: str, t: dict) -> dict:
        return {"agents": "reviewed" if str(t.get("agents")).lower() == "reviewed" else "no", "from": name,
                **{k: [str(x) for x in t.get(k) or []] for k in ("production", "sandbox", "human_review")},
                **{k: t[k] for k in ("not_in_production", "test_steps") if t.get(k)}}
    short = full.split("/")[-1] if full.lower().startswith(f"{org.lower()}/") else full
    for name in (f"{full}@{base}", f"{short}@{base}", full, short):
        if name.lower() in tables and (("@" in name) or "/" in name or name not in (config.get("spaces") or {})):
            return one(name, tables[name.lower()])
    set_ = [one(f"space {s}", tables[s.lower()]) for s in sorted(repo_spaces(config).get(repo_key(full, org), [])) if s.lower() in tables]
    if len({tuple(sorted((k, str(v)) for k, v in p.items() if k != "from")) for p in set_}) == 1:
        return set_[0]
    why = "its spaces disagree" if set_ else "no lead set it"
    return {"agents": "no", "from": why, "production": [], "sandbox": [], "human_review": []}


def not_in_production(gh, config: dict, full: str, base: str, now: datetime | None = None) -> dict | None:
    """`not_in_production = { by = "<lead>", at = <date> }` in the project's merge table: {"by", "at"}, or None. Read from
    the config on the meta repo's default branch, where changes are reviewed, never from the copy in use here. `by` must
    lead a space of the repo. Any gap means that it is not set."""
    import colab_policy as po  # noqa: PLC0415
    try:
        there = _reviewed_config(gh, config)
        said = merge_policy(there, full, base).get("not_in_production")
        by, at = str(said["by"]).strip().lstrip("@").lower(), str(said["at"])[:10]
        day = datetime.fromisoformat(at).replace(tzinfo=timezone.utc)
        leads = {x for s in po.scope_of(there, full)["spaces"] for x in po.space_leads(there, s)}
    except (urllib.error.URLError, OSError, KeyError, TypeError, ValueError, AttributeError):
        return None
    return {"by": by, "at": at} if by in leads and day <= (now or datetime.now(timezone.utc)) else None


def _reviewed_config(gh, config: dict) -> dict:
    """The config on the meta repo's default branch: what loosens a rule counts only from there."""
    import tomllib  # noqa: PLC0415
    import colab_policy as po  # noqa: PLC0415
    org = config["org"]
    there = tomllib.loads(po._decode(gh.get(f"/repos/{org['name']}/{org['meta_repo']}/contents/.colab/config.toml", conditional=False)))
    there["org"]  # noqa: B018 - an empty or partial file sets nothing
    return there


def test_steps(gh, config: dict, full: str, base: str, head: str, paths: list[str]) -> dict[str, str]:
    """The workflow files this PR changes that the lead's `test_steps` names: {path: "" when only tests changed, by
    colab_teststeps, else why a person looks}. Compared are the point where the PR left `base`, and its head."""
    import urllib.parse  # noqa: PLC0415
    import colab_policy as po  # noqa: PLC0415
    import colab_teststeps as tt  # noqa: PLC0415
    if not any(p.startswith("/.github/workflows/") for p in paths):
        return {}
    out: dict[str, str] = {}
    try:
        named = merge_policy(_reviewed_config(gh, config), full, base).get("test_steps")
        named = {f: r for f, r in named.items() if tt.FILE.match(f) and f"/{f}" in paths} if isinstance(named, dict) else {}
        out = dict.fromkeys((f"/{f}" for f in named), "it could not be read before and after")
        if not named:
            return {}
        start = gh.get(f"/repos/{full}/compare/{urllib.parse.quote(base, safe='')}...{head}", conditional=False)["merge_base_commit"]["sha"]
        for file, rule in named.items():
            # from the git tree, which shows a symbolic link as one; /contents/ would answer with the file it points to
            folder, _, leaf = file.rpartition("/")
            texts = []
            for ref in (start, head):
                tree = gh.get(f"/repos/{full}/git/trees/{ref}:{folder}", conditional=False)
                entry = next((e for e in tree["tree"] if e["path"] == leaf), {})
                if (entry.get("mode"), entry.get("type")) != ("100644", "blob"):
                    out[f"/{file}"] = "it is not an ordinary file before and after"
                    break
                texts.append(po._decode(gh.get(f"/repos/{full}/git/blobs/{entry['sha']}", conditional=False)))
            else:
                out[f"/{file}"] = tt.check(*texts, rule)
    except (urllib.error.URLError, OSError, KeyError, TypeError, ValueError, AttributeError):
        pass
    return out


def merge_check(gh, config: dict, item: str, members: set[str] | None) -> dict:
    """`who-can merge <pr>`: whether an agent may merge this PR at this commit, and what it waits on. Read-only. Text in
    the PR never loosens anything: labels, paths and the lead's settings decide."""
    import colab_policy as po  # noqa: PLC0415
    import colab_stack as sk  # noqa: PLC0415
    full, number = po.parse_item(item, config["org"]["name"])
    pr = gh.get(f"/repos/{full}/pulls/{number}", conditional=False) or {}
    if not pr.get("node_id") or not (pr.get("head") or {}).get("sha"):
        raise ValueError(f"{full}#{number} is not a readable pull request")
    head, base = str(pr["head"]["sha"]), str((pr.get("base") or {}).get("ref") or "")
    author = cp._author(pr)
    pol = merge_policy(config, full, base)
    out = {"permission": "merge", "item": f"{full}#{number}", "sha": head, "base": base, "agents_merge": pol["agents"],
           "set_by": pol["from"], "target": "", "waits": [], "needs_person": []}
    waits, person = out["waits"], out["needs_person"]
    if str(pr.get("state")) != "open" or pr.get("draft"):
        waits.append("it is a draft" if pr.get("draft") else "it is not open")
    if pol["agents"] != "reviewed":
        person.append(f"agents do not merge here ({pol['from']})")
    rp = po.release_paths(gh, config, full)  # a branch something publishes from is production, whatever the lead listed
    publishes = [b["name"] for b in rp["branches"] if rp.get("incomplete") or not str(b["why"]).startswith(("fallback", "default branch"))]
    out["target"] = "production" if base in pol["production"] or base in publishes else "sandbox" if base in pol["sandbox"] else "unknown"
    early = not_in_production(gh, config, full, base) if out["target"] != "sandbox" else None
    if early:  # this decides about the branch only: labels, paths, reviews and CI stay as they are
        out.update(target="not in production yet", not_in_production=early)
    elif out["target"] != "sandbox":
        person.append(f"`{base}` reaches production" if out["target"] == "production" else f"the lead did not list `{base}` as a sandbox")
    listed = {x.lower() for x in pol["human_review"] if not x.startswith("/")} | set(HUMAN_LABELS)
    person += [f"label `{x}`" for x in sorted(cl._labels(pr) & listed)]
    facts = po.item_facts(gh, full, number)
    tests = test_steps(gh, config, full, base, head, facts["paths"])
    only = [f for f, why in tests.items() if not why]  # the lead's own paths below count for these files too
    hit = sorted({p for p in pol["human_review"] if p.startswith("/") for f in facts["paths"] if f.startswith(p)}
                 | {p for p in po.TRUST_PATHS for f in facts["paths"] if f.startswith(p) and f not in only})
    if only:
        out["only_tests"] = [f.lstrip("/") for f in only]
    person += [f"{f.lstrip('/')}: {why}" for f, why in tests.items() if why]
    if hit or facts.get("files_truncated"):
        person.append("it changes " + ", ".join(hit) if hit else "it changes more files than can be read")
    ci, scan, review = sk._ci(gh, config, full, head), sk._scan(gh, config, full, number), sk._review(gh, full, pr, members)
    if ci != "pass":
        waits.append({"none": "no CI ran", "pending": "CI is running", "fail": "CI fails"}[ci])
    if scan["state"] != "clean":
        waits.append(f"scan: {scan['state']}" + (f" ({scan['why']})" if scan.get("why") else ""))
    rv = review["review"]
    if not rv:
        waits.append("a review of this commit by an agent or person that did not write it (`vote <pr> pass --sha ...`)")
    elif rv["verdict"] != "pass":
        waits.append(f"changes asked by {rv['by']} (they take it back with a new verdict, or the commit changes)")
    formal = _formal_reviews(gh, full, number, members)
    waits += [f"changes asked by {u}" for u, r in sorted(formal.items()) if r["state"] == "CHANGES_REQUESTED"]
    open_threads = _open_threads(gh, full, number)
    if open_threads != 0:
        waits.append("its review threads couldn't be read" if open_threads is None else f"{open_threads} open review thread(s)")
    if pr.get("mergeable") is not True:
        waits.append("not mergeable yet (conflicts, or GitHub is still computing)")
    if person and pol["agents"] == "reviewed":
        leads = {x for s in po.scope_of(config, full)["spaces"] for x in po.space_leads(config, s)}
        ok = [u for u, r in formal.items() if r["state"] == "APPROVED" and r["sha"] == head and u != author and u in leads]
        out["person"] = sorted(leads - {author}) or sorted(leads)  # a lead who wrote it alone merges it themselves
        if ok:
            out["approved_by"], person[:] = sorted(ok), []
    out["agent_may_merge"] = not waits and not person
    return out


def _formal_reviews(gh, full: str, number: int, members: set[str] | None) -> dict[str, dict]:
    """Each member's latest deciding review on GitHub: {login: {"state", "sha"}}."""
    out: dict[str, dict] = {}
    for page in range(1, 6):
        got = gh.get(f"/repos/{full}/pulls/{number}/reviews?per_page=100&page={page}", conditional=False)
        got = got if isinstance(got, list) else []
        for r in got:
            who = cp._author(r)
            if members is not None and who in members and r.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                out[who] = {"state": r["state"], "sha": str(r.get("commit_id") or "")}
        if len(got) < 100:
            break
    return out


def _open_threads(gh, full: str, number: int) -> int | None:
    owner, repo = full.split("/")
    try:
        got = gh.graphql(Q_THREADS, {"o": owner, "r": repo, "n": number}) or {}
        t = got["repository"]["pullRequest"]["reviewThreads"]
        return None if t["totalCount"] > len(t["nodes"]) else sum(not x["isResolved"] for x in t["nodes"])
    except (KeyError, TypeError, ValueError, urllib.error.URLError, OSError, RuntimeError):
        return None


def merge_words(r: dict) -> str:
    early = r.get("not_in_production")
    said = f"; `{r['base']}` is not in production yet, says {early['by']} ({early['at']})" if early else ""
    said += f"; in {', '.join(r['only_tests'])} only tests changed" if r.get("only_tests") else ""
    if r["agent_may_merge"]:
        return f"an agent may merge {r['item']} at {r['sha'][:10]} (`gh pr merge --match-head-commit {r['sha']}`){said}"
    ask = f"a person decides ({'; '.join(r['needs_person'])})" + (f": {', '.join(r['person'])}" if r.get("person") else "") if r["needs_person"] else ""
    return f"{r['item']} waits: " + "; ".join(filter(None, [ask, *r["waits"]])) + said
