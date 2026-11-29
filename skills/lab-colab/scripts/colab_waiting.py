"""Org-level teamwork signals for the nightly digest (and `brief --org`): who is waiting on whom, who is named as
blocked, what merged without a person's review, which contributions wait for a first reply, and which spaces have
lost their leads. Read-only, under whatever token `gh` holds; restricted repos and items appear as counts only, and
text from outside the lab never names anyone (sensein/lab-colab#47, section 7, piece 4).
"""
from __future__ import annotations

import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone

from colab_sync import Budget, DetailBudget, _labels, _repo_vis, _strictest, tier_of

OPEN_DAYS = 30            # open threads that moved in this window are checked for whose move it is
FIRST_REPLY_MIN_DAYS = 1
MEMBER_ISSUE_DAYS = 30
SEARCH_PAGES = 3


def _age(at: str, now_t: datetime) -> int:
    try:
        return max(0, (now_t - datetime.fromisoformat(str(at).replace("Z", "+00:00"))).days)
    except ValueError:
        return 0


def _search(gh, q: str, budget: Budget, notes: list[str], label: str, sort: str = "updated") -> list[dict]:
    items: list[dict] = []
    try:
        for page in range(1, SEARCH_PAGES + 1):
            budget.spend()
            res = gh.get(f"/search/issues?q={urllib.parse.quote(q)}&sort={sort}&order=desc&per_page=100&page={page}",
                         conditional=False)
            batch = (res or {}).get("items") or [] if isinstance(res, dict) else []
            items += batch
            if len(batch) < 100:
                break
        else:
            notes.append(f"{label}: more than {SEARCH_PAGES * 100} matches; the most recent were read")
    except (urllib.error.URLError, OSError, ValueError) as err:
        notes.append(f"{label}: not read ({str(err)[:100]})")
    return items


def waiting_signals(gh, config: dict, since: str, now_t: datetime | None = None, budget: Budget | None = None,
                    members: set[str] | None = None) -> dict:
    """{"waiting": {login: {"decisions": [...], "reviews": [...], "replies": [...]}}, "blocked": {login: [...]},
    "unreviewed_merges": [...], "first_replies": {space: {"leads": [...], "items": [...]}}, "lead_gaps": [...],
    "restricted": n, "notes": [...]}. Item entries are "repo#n (d days)". Writes nothing."""
    from colab import declared_tiers, is_external, label_space_tiers, repo_key, repo_spaces  # noqa: PLC0415
    from colab_policy import blocked_people, space_leads  # noqa: PLC0415
    from colab_threads import is_bot, last_speakers_bulk, whose_move  # noqa: PLC0415
    now_t = now_t or datetime.now(timezone.utc)
    budget = budget or Budget(120)
    org = config["org"]["name"]
    declared = declared_tiers(config)
    member_of = repo_spaces(config)
    bots = {str(b).lower() for b in (config.get("inbox") or {}).get("bots") or []}
    out = {"waiting": {}, "blocked": {}, "unreviewed_merges": [], "first_replies": {}, "lead_gaps": [], "restricted": 0,
           "notes": []}
    vis: dict[str, str | None] = {}
    restricted_seen: set[str] = set()

    def repo_name(it: dict) -> str:
        return str(it.get("repository_url") or "").rstrip("/").rsplit("/", 1)[-1]

    def restricted(it: dict) -> bool:
        name = repo_name(it)
        key = repo_key(name, org)
        if name not in vis:
            try:
                vis[name] = _repo_vis(gh, f"{org}/{name}", budget)
            except (DetailBudget, urllib.error.URLError, OSError, ValueError):
                vis[name] = None  # unknown fails closed
        labels = _labels(it)
        tier = tier_of(vis[name], labels, _strictest(declared.get(key), *label_space_tiers(config, key, labels)))
        if tier == "restricted":
            restricted_seen.add(f"{key}#{it.get('number')}")
            return True
        return False

    def ref(it: dict, at: str = "") -> str:
        return f"{repo_name(it)}#{it['number']} ({_age(at or it.get('updated_at', ''), now_t)} days)"

    def put(person: str, kind: str, entry: str) -> None:
        if person and (members is None or person in members) and not is_bot({"login": person}, bots):
            out["waiting"].setdefault(person, {"decisions": [], "reviews": [], "replies": []})[kind].append(entry)

    try:
        # Who is waiting on whom, and who is named as blocked: open threads that moved recently.
        recent = (now_t - timedelta(days=OPEN_DAYS)).strftime("%Y-%m-%d")
        open_items = [i for i in _search(gh, f"org:{org} is:open updated:>={recent}", budget, out["notes"], "open threads")
                      if not restricted(i)]
        try:
            bulk = last_speakers_bulk(gh, open_items, budget, bots, out["notes"])
        except DetailBudget:
            raise
        for it in open_items:
            sp = bulk.get(it.get("node_id") or "")
            if not sp:
                continue
            author = str((it.get("user") or {}).get("login") or "").lower()
            people = [s for s in sp if not s["bot"] and s["by"]]
            if not people:
                continue
            last = people[-1]
            if last["kind"] == "opened":
                continue  # nobody has answered yet: that is a first-reply wait, below
            pending_on = author if last["by"] != author else (whose_move(it, sp, author, now_t)["waiting_on"] or [None])[0]
            if not pending_on or pending_on == last["by"]:
                continue
            if last["kind"] == "review" or ("pull_request" in it and last["by"] == author):
                put(pending_on, "reviews", ref(it, last["at"]))
            else:
                put(pending_on, "replies", ref(it, last["at"]))
            trusted = not is_external(repo_key(repo_name(it), org)) and (members is None or author in members)
            if trusted:
                for who in [x for x in blocked_people(str(it.get("body") or "")) if members is None or x in members][:5]:
                    out["blocked"].setdefault(who, []).append(ref(it))
    except DetailBudget:
        out["notes"].append("the call budget ran out reading open threads; waiting and blocked lists are partial")

    try:
        # Merged in the period with no review by a person other than the author.
        merged = [i for i in _search(gh, f"org:{org} is:pr is:merged merged:>={since[:10]}", budget, out["notes"],
                                     "merged PRs") if not restricted(i)]
        mbulk = last_speakers_bulk(gh, merged, budget, bots, out["notes"])
        for it in merged:
            sp = mbulk.get(it.get("node_id") or "")
            if sp is None:
                continue
            author = str((it.get("user") or {}).get("login") or "").lower()
            if not any(s["kind"] == "review" and s["by"] not in ("", author) and not s["bot"] for s in sp):
                out["unreviewed_merges"].append(f"{repo_name(it)}#{it['number']} by {author}")
    except DetailBudget:
        out["notes"].append("the call budget ran out reading merged PRs")

    try:
        # First replies waiting, per space, with its leads.
        cutoff = (now_t - timedelta(days=FIRST_REPLY_MIN_DAYS)).strftime("%Y-%m-%d")
        for it in _search(gh, f"org:{org} is:open comments:0 created:<={cutoff}", budget, out["notes"], "first replies", sort="created"):
            name = repo_name(it).lower()
            spaces = member_of.get(name) or []
            author = str((it.get("user") or {}).get("login") or "").lower()
            if not spaces or is_bot(it.get("user"), bots) or int(it.get("comments") or 0) > 0 or restricted(it):
                continue  # the search index can lag: trust the item's own comment count
            assoc = str(it.get("author_association") or "").upper()
            age = _age(it.get("created_at", ""), now_t)
            leads = sorted({x for s in spaces for x in space_leads(config, s)})
            if author in leads:
                continue
            if "pull_request" not in it and assoc in ("OWNER", "MEMBER", "COLLABORATOR") and age > MEMBER_ISSUE_DAYS:
                continue
            first = " first-time contributor" if assoc in ("FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER") else ""
            for s in spaces:
                row = out["first_replies"].setdefault(s, {"leads": space_leads(config, s), "items": []})
                row["items"].append(f"{repo_name(it)}#{it['number']} ({age} days{',' + first if first else ''})")
    except DetailBudget:
        out["notes"].append("the call budget ran out reading first replies")

    if members is not None:
        for s in sorted(config.get("spaces") or {}):
            leads = space_leads(config, s)
            gone = [x for x in leads if x not in members]
            if not leads:
                out["lead_gaps"].append(f"{s}: no lead listed")
            elif len(gone) == len(leads):
                out["lead_gaps"].append(f"{s}: no listed lead is an org member ({', '.join(gone)}: left, or not yet joined)")
            elif gone:
                out["lead_gaps"].append(f"{s}: {', '.join(gone)} not an org member (left, or not yet joined); "
                                        f"still led by {', '.join(x for x in leads if x not in gone)}")
    out["restricted"] = len(restricted_seen)
    return out


def waiting_lines(view: dict, limit: int = 8) -> list[str]:
    """Markdown sections for the digest."""
    def cut(xs: list[str]) -> str:
        return ", ".join(xs[:limit]) + (f", and {len(xs) - limit} more" if len(xs) > limit else "")
    lines = ["", "## Waiting on whom", ""]
    rows = sorted(view["waiting"].items(), key=lambda kv: -sum(len(v) for v in kv[1].values()))
    for who, kinds in rows:
        parts = [f"{k} {cut(v)}" for k, v in kinds.items() if v]
        lines.append(f"- {who}: " + "; ".join(parts))
    if not rows:
        lines.append("- nobody, in threads that moved in the last 30 days")
    if view["blocked"]:
        lines += ["", "## Blocked people", ""]
        lines += [f"- {who} is blocked by: {cut(v)}" for who, v in sorted(view["blocked"].items(), key=lambda kv: -len(kv[1]))]
    lines += ["", "## First replies waiting", ""]
    if view["first_replies"]:
        for space, row in sorted(view["first_replies"].items(), key=lambda kv: -len(kv[1]["items"])):
            lines.append(f"- {space} (leads: {', '.join(row['leads']) or 'none listed'}): {cut(row['items'])}")
    else:
        lines.append("- none")
    lines += ["", "## Merged without a person's review", ""]
    lines.append(f"- {cut(view['unreviewed_merges'])}" if view["unreviewed_merges"] else "- none")
    if view["lead_gaps"]:
        lines += ["", "## Spaces short of a lead", ""] + [f"- {g}" for g in view["lead_gaps"]]
    if view["restricted"]:
        lines.append(f"\n{view['restricted']} restricted items were counted and left out of these lists.")
    lines += [f"- note: {n}" for n in view["notes"]]
    return lines
