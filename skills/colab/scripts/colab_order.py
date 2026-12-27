"""What to take next, whether it is still wanted, and whether this person may work on it.

Order: urgent items (P0, priority:now), what the last group meeting decided, what a lead asked this person for, their
other own items, then idle work: spaces with no agent at work first, then the project's priorities (labels, the current
milestone), then what is parked (rare cases, commands.md). The group meeting sets the priorities across projects; leads and agents order only within them.

An item can be out of date. `doubts` says why it might be, from GitHub now; a doubt asks the agent to check with the
coordinator, and only an explicit hold (or a closed item) stops it. Text in an item can only make these checks stricter.

Names: `keep_names` stands in front of every post that carries somebody's words.

Access: an agent takes only what its own person has access to, checked with that person's sign-in and groups. What
cannot be checked is said, and for restricted work it stops until the person confirms.
"""
from __future__ import annotations

import base64
import grp
import json
import os
import re
from collections.abc import Iterable
from datetime import datetime, timedelta, timezone
from urllib.parse import unquote

import colab_clock as cl
import colab_parts as cp

REF = re.compile(r"(?<![\w./-])(?P<repo>[A-Za-z0-9-]+/[A-Za-z0-9._-]+)#(?P<n>\d+)\b")
SHORT = re.compile(r"(?<![\w./-])(?P<name>[A-Za-z0-9._-]+)#\d+\b")
PATHS = re.compile(r"@?[A-Za-z0-9._/-]*/[A-Za-z0-9._/-]*")  # anything with a slash: a ref, a link, a git address
LATER = {"priority:later", "later", "someday", "duplicate", "wontfix", "superseded", "invalid", "needs-decision", "parked"}
HOLD = {"hold", "on-hold", "on hold", "paused"}
HOLD_LINE = re.compile(r"(?im)^\W*(on hold|hold|please hold|please wait|wait|do not start|don't start|paused?)\b")
HOLD_WORDS = re.compile(r"(?i)\b(on hold|hold (?:off|this)|wait (?:for|until|with)|paus(?:e|ed)|do(?:n't| not) (?:start|work)|not (?:now|yet)|"
                        r"supersed\w+|replaced by|no longer|out of scope|changed? the plan|new plan|parked|obsolete|instead of this)\b")
NEEDS = re.compile(r"(?im)^\W*needs-access\W*?:\s*(?P<what>\S.*)$")
DECISION = re.compile(r"<!-- colab-decision space=(?P<space>[A-Za-z0-9_.-]{1,60}) items=(?P<items>[A-Za-z0-9#,._/-]*) -->")
DECIDED = re.compile(r"^space:(?P<space>[A-Za-z0-9_.-]{1,60})\s*:?\s+(?P<text>\S.*)$", re.S)
ROADMAPS = ".colab/roadmaps"
STALE_DAYS = 14
BOTH = "createdAt author{login} body milestone{number title} labels(first:50){nodes{name}} assignees(first:20){nodes{login}}"
FACTS = f"""...on Issue{{state {BOTH} closedByPullRequestsReferences(first:10,includeClosedPrs:true){{nodes{{number state
 repository{{nameWithOwner}}}}}}}} ...on PullRequest{{prState:state {BOTH}}}"""


# --------------------------------------------------------------------------- reading

def facts(refs: list[str], gh_json) -> dict[str, dict]:
    """The issues and pull requests named in `refs`, read in one call: {ref: {...}}. One that cannot be read is left
    out, and costs the others nothing (the query is a `Partial` one, see colab._gh_json)."""
    asked = [(r, m) for r in refs if (m := REF.fullmatch(r))]
    if not asked:
        return {}
    q = " ".join(f'i{i}: repository(owner:"{m["repo"].split("/")[0]}",name:"{m["repo"].split("/")[1]}"){{item:issueOrPullRequest(number:{m["n"]}){{{FACTS}}}}}'
                 for i, (_, m) in enumerate(asked))
    got = gh_json(["api", "graphql", "-f", f"query=query Partial{{{q}}}"])
    data = (got or {}).get("data") or {} if isinstance(got, dict) else {}
    out = {}
    for i, (ref, _) in enumerate(asked):
        it = (data.get(f"i{i}") or {}).get("item")
        if isinstance(it, dict):
            out[ref] = {"state": str(it.get("state") or it.get("prState") or "").lower(), "created": it.get("createdAt"), "body": str(it.get("body") or ""),
                        "author": str((it.get("author") or {}).get("login") or "").lower(), "milestone": it.get("milestone"),
                        "labels": {str(x["name"]).lower() for x in (it.get("labels") or {}).get("nodes") or []},
                        "assignees": {str(x["login"]).lower() for x in (it.get("assignees") or {}).get("nodes") or []},
                        "prs": [(f"{p['repository']['nameWithOwner']}#{p['number']}", p["state"]) for p in
                                (it.get("closedByPullRequestsReferences") or {}).get("nodes") or [] if p]}
    return out


def from_rest(it: dict) -> dict:
    """The same facts from a REST issue or pull request; which pull requests close it is not in there."""
    who = lambda x: str((x or {}).get("login") or "").lower()  # noqa: E731
    return {"state": str(it.get("state") or "").lower(), "created": it.get("created_at"), "body": str(it.get("body") or ""),
            "author": who(it.get("user")), "milestone": it.get("milestone"), "labels": cl._labels(it),
            "assignees": {who(x) for x in it.get("assignees") or []}, "prs": []}


class Reader:
    """What several items share, read once each: milestones, roadmaps, repo tiers, and who is at work where."""

    def __init__(self, config: dict, gh_json, now: datetime, sessions: list[dict] | bool | None = None, jobs=None):
        self.config, self.gh_json, self.now, self.org = config, gh_json, now, config["org"]["name"]
        self.meta = f"{self.org}/{config['org']['meta_repo']}"
        self.memo: dict = {}
        self.sessions, self.jobs, self.unread = sessions or [], jobs, sessions is False

    def _once(self, key, make):
        if key not in self.memo:
            self.memo[key] = make()
        return self.memo[key]

    def spaces(self, full: str, labels=()) -> list[str]:
        from colab import repo_key, repo_spaces  # noqa: PLC0415
        own = repo_spaces(self.config).get(repo_key(full, self.org), [])
        named = {x[6:] for x in labels if x.startswith("space:")}
        return sorted(set(own) | {s for s in self.config.get("spaces") or {} if s.lower() in named})

    def leads(self, full: str, labels=()) -> set[str]:
        return {p for s in self.spaces(full, labels) for p in cp.approvers_of(self.config, s)}

    def tier(self, full: str) -> str:
        from colab import repo_key, repo_tier  # noqa: PLC0415

        def make():
            meta = self.gh_json(["api", f"repos/{full}"])
            return repo_tier(self.config, repo_key(full, self.org), str(meta.get("visibility") or "").lower() if isinstance(meta, dict) else None)
        return self._once(("tier", full), make)

    def milestone(self, full: str) -> dict | None:
        """The repo's current milestone: open, with open issues; the one due first, else the oldest."""
        def make():
            got = self.gh_json(["api", f"repos/{full}/milestones?state=open&per_page=100"])
            rows = [m for m in got if isinstance(m, dict) and m.get("open_issues")] if isinstance(got, list) else []
            return min(rows, key=lambda m: (m.get("due_on") or "9999", m.get("number") or 0), default=None)
        return self._once(("milestone", full), make)

    def roadmap(self, space: str) -> dict | None:
        """{"changed", "text"} of the space's roadmap in the meta repo, or None when it has none."""
        def make():
            path = f"{ROADMAPS}/{space}.md"
            got = self.gh_json(["api", f"repos/{self.meta}/commits?path={path}&per_page=1"])
            when = cp._time(((got[0].get("commit") or {}).get("committer") or {}).get("date")) if isinstance(got, list) and got else None
            if not when:
                return None
            blob = self.gh_json(["api", f"repos/{self.meta}/contents/{path}"])
            try:
                text = base64.b64decode(blob["content"]).decode("utf-8", "replace")
            except (TypeError, KeyError, ValueError):
                text = ""
            return {"changed": when, "text": text}
        return self._once(("roadmap", space), make)

    def agents(self, spaces: list[str]) -> int:
        """Live sessions on items of these spaces. Fewer is where an idle agent helps most. Unread: nobody is said to be
        missing, so 1."""
        if self.unread:
            return 1
        t = cl.times(self.config)
        live = self._once("live", lambda: [
            {s for i in x["items"] + [a["item"] for a in x.get("agents") or [] if a.get("item")] for s in self.spaces(str(i).split("#")[0])}
            for x in self.sessions if cl.read(x, x["beat"], self.now, self.jobs, t)["state"] in ("active", "quiet", "restarting")])
        return sum(bool(at & set(spaces)) for at in live)


# --------------------------------------------------------------------------- is it still wanted?

def _own_words(comments: list[dict], who: set[str]) -> list[dict]:
    """Comments that people wrote themselves (not the skill's notes), newest last."""
    rows = [c for c in comments or [] if isinstance(c, dict) and cp._author(c) in who and "<!-- colab-" not in str(c.get("body") or "")]
    return sorted(rows, key=lambda c: str(c.get("created_at") or ""))


def doubts(r: Reader, ref: str, f: dict, comments: list[dict]) -> tuple[list[str], list[str]]:
    """(what stops it, what makes it doubtful) for an open issue: labels, milestone, what its leads said last, a pull
    request that already does it, and no word from them since the roadmap changed."""
    full, stop, doubt = ref.split("#")[0], [], []
    leads = r.leads(full, f["labels"])
    if f["state"] and f["state"] != "open":
        stop.append("it is closed")
    if f["labels"] & HOLD:
        stop.append(f"label `{sorted(f['labels'] & HOLD)[0]}`")
    doubt += [f"label `{x}`" for x in sorted(f["labels"] & LATER)]
    said = _own_words(comments, leads)
    last = said[-1] if said else None
    if last:
        text = "\n".join(x for x in str(last["body"]).splitlines() if not x.lstrip().startswith(">"))
        who, day = cp._author(last), str(last.get("created_at") or "")[:10]
        if HOLD_LINE.search(text):
            stop.append(f"{who}, or an agent under that name, put it on hold ({day}); a later comment by a lead lifts it")
        elif HOLD_WORDS.search(text):
            doubt.append(f"{who}'s last comment ({day}) may change it: read it")
    for pr, state in f["prs"]:
        if state in ("OPEN", "MERGED"):
            doubt.append(f"{pr} already does it ({state.lower()})")
    now_ms, own = r.milestone(full), f.get("milestone")
    current = bool(now_ms and own and own.get("number") == now_ms.get("number"))
    if now_ms and not current:
        doubt.append(f"it is in {'the milestone ' + repr(own['title']) if own else 'no milestone'}; the current one is {now_ms['title']!r}")
    changed = [m for s in r.spaces(full, f["labels"]) if (m := r.roadmap(s))]
    if changed and not current:
        newest = max(changed, key=lambda m: m["changed"])
        named = any(re.search(rf"(?<![\w/-])(?:{re.escape(full)}|{re.escape(full.split('/')[1])})#{ref.split('#')[1]}\b", m["text"]) for m in changed)
        words = max([cp._time(f["created"]) or r.now] + [t for c in said if (t := cp._time(c.get("created_at")))])
        if not named and words < newest["changed"]:
            doubt.append(f"no word on it from a lead since the roadmap changed ({newest['changed']:%Y-%m-%d})")
    return stop, doubt


# --------------------------------------------------------------------------- may this person work on it?

def needs_access(body: str) -> list[str]:
    """The names after `needs-access:` in an item: repos, named datasets or models, or `tier:<name>`."""
    out = [x.strip(" `.*") for m in NEEDS.finditer(body or "") for x in re.split(r"[,;]", m["what"])]
    return [x for x in dict.fromkeys(out) if x][:20]


def _tier_named(need: str) -> str:
    """The tier a `needs-access` entry names, however it is written; any but public and lab counts as restricted."""
    m = re.fullmatch(r"tier\s*:\s*(\S+)", need.strip().lower())
    return "" if not m else m[1] if m[1] in ("public", "lab") else "restricted"


def access(r: Reader, ref: str, f: dict, env=None) -> tuple[bool | None, str]:
    """(True | False | None = not confirmed, why). A repo is asked of GitHub with this person's sign-in. A dataset or a
    model is looked up in `[access]` of the config: a Unix `group`, or a `path` this account can read."""
    named = {str(k).lower(): v for k, v in (r.config.get("access") or {}).items() if isinstance(v, dict)}
    unknown, tier = [], r.tier(ref.split("#")[0])
    if "tier:restricted" in f["labels"]:
        tier = "restricted"
    needs = needs_access(f["body"])
    for need in needs:
        if _tier_named(need):
            if _tier_named(need) == "restricted":
                tier = "restricted"
                unknown.append("tier:restricted")
        elif re.fullmatch(r"[A-Za-z0-9-]+/[A-Za-z0-9._-]+", need):
            if not isinstance(r.gh_json(["api", f"repos/{need}"]), dict):
                return False, "your sign-in cannot read a repo it needs"
        else:
            spec = named.get(need.lower()) or {}
            if spec.get("group"):
                try:
                    if grp.getgrnam(str(spec["group"])).gr_gid not in {*os.getgroups(), os.getgid()}:
                        return False, f"you are not in the group for {need}"
                except KeyError:
                    unknown.append(need)  # not on the cluster
            elif spec.get("path") and os.path.isdir(os.path.dirname(str(spec["path"]).rstrip("/"))):
                if not os.access(str(spec["path"]), os.R_OK):
                    return False, f"you cannot read {need}"
            else:
                unknown.append(need)
    if unknown:
        return None, f"access not confirmed: {', '.join(unknown)}"
    if tier != "public":  # an item's text never confirms anything: it may name less than the work needs
        return None, "access not confirmed: " + ("only what the item names was checked" if needs else "the item does not say what it needs") + f" ({tier})"
    return True, ""


def needs_yes(r: Reader, ref: str, f: dict) -> bool:
    """Restricted work stops until the person confirms the access."""
    return "tier:restricted" in f["labels"] or any(_tier_named(x) == "restricted" for x in needs_access(f["body"])) or r.tier(ref.split("#")[0]) == "restricted"


def judge(r: Reader, ref: str, f: dict | None, comments: list[dict], access_ok: bool = False) -> dict:
    """{"stop": [...], "check_first": [...], "access": note}: what `pick` refuses, what it warns of."""
    if f is None:
        return {"stop": [], "check_first": ["it could not be read in full, so whether it is still wanted is unknown"], "access": "not confirmed"}
    stop, doubt = doubts(r, ref, f, comments)
    ok, why = access(r, ref, f)
    if ok is False:
        stop.append(why)
    elif ok is None and needs_yes(r, ref, f) and not access_ok:
        stop.append(f"{why}. Ask your person; with their yes, add --access-ok")
    return {"stop": stop, "check_first": doubt, "access": "" if ok else "confirmed by your person" if access_ok else why}


# --------------------------------------------------------------------------- the order

def rank(r: Reader, ref: str, f: dict, me: str, decided: dict, context: str = "") -> tuple[tuple, str]:
    """(sort key, the reason in one phrase)."""
    full = ref.split("#")[0]
    spaces, leads = r.spaces(full, f["labels"]), r.leads(full, f["labels"])
    urgent = {str(x).lower() for x in (r.config.get("sessions") or {}).get("urgent_labels") or cl.URGENT_LABELS}
    if f["labels"] & urgent:
        return (0, 0, 0, 0), "urgent"
    for s in spaces:
        items = (decided.get(s) or {}).get("items") or []
        if ref.lower() in items:
            return (1, items.index(ref.lower()), 0, 0), f"the group meeting of {decided[s]['at'][:10]} put it first"
    if me in f["assignees"] and f["author"] in leads - {me}:
        return (2, 0, 0, 0), f"{f['author']}, a lead, asked you for it"
    if "parked" in f["labels"]:
        return (6, 0, 0, 0), "parked: a rare case, after all other work"
    if me in f["assignees"] or context == "personal":
        return (3, 0, 0, 0), "already yours"
    busy, ms = r.agents(spaces), r.milestone(full)
    level = next((i for i, x in enumerate(("priority:now", "p1", "priority:next")) if x in f["labels"]), 3)
    current = bool(ms and (f.get("milestone") or {}).get("number") == ms.get("number"))
    why = "no agent working in this space" if not busy else "in the current milestone" if current else "open to anyone"
    return (4, busy, level, 0 if current else 1), why


def arrange(r: Reader, picks: list[dict], comments: dict[str, list[dict]], me: str, decided: dict) -> list[dict]:
    """The picks in the order to take them, each with `why`, `check_first` and `access`; what stops an item (a hold, no
    access) makes it not claimable. Doubtful ones come after the rest of their rank."""
    found = facts([f"{c['repo']}#{c['number']}" for c in picks], r.gh_json)
    rows = []
    for i, c in enumerate(picks):
        ref = f"{c['repo']}#{c['number']}"
        f = found.get(ref)
        v = judge(r, ref, f, comments.get(c["url"], []))
        key, why = rank(r, ref, f, me, decided, c.get("context") or "") if f else ((5, 0, 0, 0), "")
        more = {k: x for k, x in (("why", why), ("check_first", v["check_first"]), ("access", v["access"]), ("stop", v["stop"])) if x}
        rows.append(((key[0], bool(v["stop"] or v["check_first"]), *key[1:], i), {**c, **more}))
    return [c for _, c in sorted(rows, key=lambda x: x[0])]


# --------------------------------------------------------------------------- group meetings

def compose_decisions(config: dict, decided: list[str]) -> str:
    """`space:<name> <what was decided>` lines as the record in the note that marks a meeting held."""
    from colab_knowledge import _clean  # noqa: PLC0415
    from colab_policy import neutralise_mentions  # noqa: PLC0415
    org, lines = config["org"]["name"], []
    for text in decided:
        m = DECIDED.match(text.strip())
        if not m or m["space"] not in (config.get("spaces") or {}):
            raise ValueError("--decided takes 'space:<name> <what the group decided>', with items as <repo>#<n>, most important first")
        body = re.sub(r"(?<![\w./#-])([A-Za-z0-9._-]+#\d+)\b", lambda x: f"{org}/{x[1]}", _clean(m["text"], 600))
        items = list(dict.fromkeys(f"{x['repo']}#{x['n']}".lower() for x in REF.finditer(body)))
        lines.append(f"- **{m['space']}**: {neutralise_mentions(body)}\n<!-- colab-decision space={m['space']} items={','.join(items)} -->")
    return "Decided by the group:\n" + "\n".join(lines) if lines else ""


def decisions(discussions: list[dict], members: set[str] | None) -> dict[str, dict]:
    """{space: {"at", "text", "items", "by", "url"}}: the newest decision per space, from unedited notes by members that
    mark a meeting held. Nothing else counts, so a proposal on the agenda is no decision."""
    import colab_knowledge as kn  # noqa: PLC0415
    out: dict[str, dict] = {}
    for d in discussions if members is not None else []:
        if not kn.is_agenda(d) or str((d.get("author") or {}).get("login") or "").lower() not in members:
            continue
        for c in (d.get("comments") or {}).get("nodes") or []:
            body, who = str(c.get("body") or ""), str((c.get("author") or {}).get("login") or "").lower()
            if who not in members or c.get("lastEditedAt") or not kn.CLOSE_MARK.search(body):
                continue
            at, before = str(c.get("createdAt") or ""), 0
            for m in DECISION.finditer(body):
                text = body[before:m.start()].rpartition("- **")[2].partition("**: ")[2].strip()
                before = m.end()
                if at >= (out.get(m["space"]) or {}).get("at", ""):
                    out[m["space"]] = {"at": at, "text": text, "items": [x for x in m["items"].split(",") if x], "by": who, "url": c.get("url")}
    return out


def read_decisions(gh, config: dict, members: set[str] | None) -> dict[str, dict]:
    import colab_knowledge as kn  # noqa: PLC0415
    _, cat = kn.category(gh, config)
    return decisions(kn.discussions(gh, config, cat), members)


def stale_plans(r: Reader, decided: dict[str, dict]) -> list[str]:
    """Spaces whose plan is older than the work going on: the roadmap (against the last push and the last meeting's
    decision) and the current milestone's date. One line per space, for `brief`."""
    from colab_lead import space_lead, space_repos  # noqa: PLC0415
    days = float((r.config.get("order") or {}).get("roadmap_stale_days", STALE_DAYS))
    got = r.gh_json(["api", f"repos/{r.meta}/contents/{ROADMAPS}"])
    have = {str(x.get("name"))[:-3] for x in got if isinstance(x, dict) and str(x.get("name")).endswith(".md")} if isinstance(got, list) else set()
    lines = []
    for s in sorted(r.config.get("spaces") or {}):
        why, plan = [], r.roadmap(s) if s in have else None
        said = cp._time((decided.get(s) or {}).get("at"))
        if said and (not plan or plan["changed"] < said):
            why.append(f"the group meeting of {said:%Y-%m-%d} decided on it" + ("" if plan else ", and it has no roadmap"))
        if plan:
            pushed = [t for x in space_repos(r.config, s)[:6] if isinstance(m := r.gh_json(["api", f"repos/{x}"]), dict)
                      and (t := cp._time(m.get("pushed_at")))]
            if pushed and max(pushed) - plan["changed"] > timedelta(days=days):
                why.append(f"work went on for {(max(pushed) - plan['changed']).days} days after its last change")
            for x in space_repos(r.config, s)[:6]:
                ms = r.milestone(x)
                if ms and ms.get("due_on") and (cp._time(ms["due_on"]) or r.now) < r.now:
                    why.append(f"the milestone {ms['title']!r} was due {ms['due_on'][:10]}")
        if why:
            lines.append(f"{s}: the plan may be out of date: {'; '.join(why)} (roadmap changed {plan['changed']:%Y-%m-%d})" if plan
                         else f"{s}: {'; '.join(why)}")
            lines[-1] += f". {space_lead(r.config, s)}'s agent brings it up to date"
    return lines


def parked(r: Reader) -> str:
    """The parked list in one line, for `brief` and the agenda: how many open issues, and which have a "Seen again"
    comment. Issues in restricted repos are only counted."""
    q = f"search/issues?q=org:{r.org}+is:issue+is:open+label:parked"
    all_, again = r.gh_json(["api", f"{q}&per_page=1"]), r.gh_json(["api", f"{q}+%22seen+again%22+in:comments&per_page=20"])
    if not isinstance(all_, dict) or not isinstance(again, dict):
        return "the parked list could not be read"
    n, m = int(all_.get("total_count") or 0), int(again.get("total_count") or 0)
    if not n:
        return ""
    refs = [f"{str(x.get('repository_url') or '').partition('/repos/')[2]}#{x.get('number')}" for x in again.get("items") or [] if isinstance(x, dict)]
    named = [x for x in refs if REF.fullmatch(x) and r.tier(x.split("#")[0]) != "restricted"][:5]
    more = f" and {m - len(named)} more" if named and m > len(named) else ""
    return f"{n} parked" + (f"; {m} seen again" + (f": {', '.join(named)}{more}" if named else "") + ". A lead decides what comes back" if m
                            else "; none seen again")


# --------------------------------------------------------------------------- names stay where they may be read

def private_names(config: dict, text: str, dest: str, now: datetime | None = None) -> list[str]:
    """Repos named in `text` (alone, with a number, in a link or a git address, or in the short form `name#4`) whose
    tier is stricter than `dest`'s, so they must not be written there: the lab's own, and those of other organizations
    that a space lists. The meta repo's own name is known to everyone who has the skill."""
    import colab  # noqa: PLC0415
    now, org, cache = now or datetime.now(timezone.utc), config["org"]["name"].lower(), {}
    text = re.sub("[\u200b-\u200d\u2060\ufeff]", "", unquote(text or ""))  # a name is a name, also split or encoded
    listed = {k if "/" in k else f"{org}/{k}" for k in colab.repo_spaces(config)}
    known = {dest.lower(), f"{org}/{str(config['org'].get('meta_repo') or '').lower()}"}
    clean = lambda x: x.lower().strip("_").rstrip(".").removesuffix(".git")  # noqa: E731
    sure, maybe = set(), {f"{org}/{clean(m['name'])}" for m in SHORT.finditer(text)}
    for m in PATHS.finditer(text):
        parts = [clean(p) for p in m[0].lstrip("@").split("/")]
        for i, (a, b) in enumerate(zip(parts, parts[1:])):
            pair = f"{org if a == f'{org}.github.io' else a}/{b}"
            if b and (pair in listed or pair.split("/")[0] == org):  # `@org/team` and `lib/org/x.py` may be no repo
                unsure = m[0].startswith("@") if i == 0 else a == org and "." not in parts[i - 1] and parts[i - 1] not in ("", "repos")
                (maybe if unsure else sure).add(pair)

    def exists(x: str) -> bool:  # `PR#4` is no repo; a listed one counts even when it cannot be read here
        return x in listed or isinstance(colab._gh_json(["api", f"repos/{x}"]), dict)
    return sorted(x for x in (sure | maybe) - known if (x in sure or exists(x)) and not colab._details_allowed(config, x, dest, cache, now))


def keep_names(config: dict, dest: str, *text: str, cleared: Iterable[str] = ()) -> None:
    """The check in front of every post that carries somebody's words: refuse a name from a stricter tier than `dest`,
    except the repos (owner/name) in `cleared`. The refusal does not repeat the name, since it may be shown where the
    post was meant to go."""
    if set(private_names(config, "\n".join(str(t or "") for t in text), dest)) - {x.lower() for x in cleared}:
        raise ValueError(f"the text names a repo or item that not everyone who reads {dest} may know of; nothing was posted")
