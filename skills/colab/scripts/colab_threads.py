"""Comment and review threads, read under the caller's own login: new comments and reviews on the items a member is
involved in, each reported once, and whose move it is on each open thread (sensein/lab-colab#32).

Nothing here writes to GitHub. Comment text is never returned: only authors, times, counts and links, so content
written by someone else is quoted only when a person asks for it, and never acted on. A restricted item's events
carry no summary. Accounts outside the lab are marked untrusted; bots are counted apart.
"""
from __future__ import annotations

import re
import urllib.error
import urllib.parse
from datetime import datetime, timedelta, timezone

from colab_sync import Budget, DetailBudget, _labels, _repo_vis, _strictest, quote_within, tier_of

INVOLVED = "involved:me"
DROP_DAYS = 90       # a thread's "reported up to" entry is dropped this long after its last activity, or when it closes
SEARCH_PAGES = 3     # pages of 100 search results per query
COMMENT_PAGES = 5    # pages of 100 new comments read per thread; beyond that the thread is marked truncated


def _iso(t: datetime) -> str:
    return t.strftime("%Y-%m-%dT%H:%M:%SZ")


BOT_LOGINS = {"codecov-commenter", "coveralls", "sonarcloud", "pre-commit-ci", "allcontributors", "netlify",
              "vercel", "readthedocs", "lgtm-com", "deepsource-autofix"}  # plain user accounts that post automatically


def is_bot(user: dict | None, extra: set[str] | frozenset = frozenset()) -> bool:
    """GitHub App bots (type Bot, login ending [bot]), well-known automation accounts, and [inbox] bots."""
    user = user or {}
    login = str(user.get("login") or "").lower()
    return user.get("type") == "Bot" or login.endswith("[bot]") or login.endswith("-bot") or login in BOT_LOGINS or login in extra


def repo_of(item: dict) -> str:
    """owner/name from a search hit's repository_url (…/repos/owner/name)."""
    parts = str(item.get("repository_url") or "").rstrip("/").split("/")
    return "/".join(parts[-2:]) if len(parts) >= 2 else ""


def search_involved(gh, login: str, budget: Budget, since: str | None = None, open_only: bool = False,
                    extra: str = "", order: str = "desc", meta: dict | None = None) -> list[dict]:
    """Issues and PRs the caller is involved in (author, assignee, mentioned, commenter: GitHub's `involves:`) or asked
    to review (`review-requested:`), anywhere the caller can see, by last update (`order`). Deduplicated by URL.
    `meta`, when given, gets "truncated": True if a query had more than SEARCH_PAGES pages."""
    seen: dict[str, dict] = {}
    for qual in (f"involves:{login}", f"review-requested:{login}"):
        q = qual + (f" updated:>={since}" if since else "") + (" is:open" if open_only else "") + (f" {extra}" if extra else "")
        for page in range(1, SEARCH_PAGES + 1):
            budget.spend()
            res = gh.get(f"/search/issues?q={urllib.parse.quote(q)}&sort=updated&order={order}&per_page=100&page={page}",
                         conditional=False)
            items = (res or {}).get("items") if isinstance(res, dict) else None
            for it in items or []:
                seen.setdefault(it.get("html_url") or str(it.get("id")), it)
            if not items or len(items) < 100:
                break
        else:
            if meta is not None:
                meta["truncated"] = True
                last = str((items or [{}])[-1].get("updated_at") or "")
                if last:  # read up to here for this query: in ascending order nothing later was seen
                    meta.setdefault("cutoffs", []).append(last)
    return list(seen.values())


Q_DISCUSSIONS = """query($q: String!, $after: String) { search(type: DISCUSSION, query: $q, first: 50, after: $after) {
  pageInfo { hasNextPage endCursor }
  nodes { ... on Discussion { id number url title closed createdAt updatedAt body
    repository { nameWithOwner } author { login __typename } labels(first: 20) { nodes { name } }
    comments(last: 30) { totalCount nodes { createdAt url body author { login __typename }
      replies(last: 10) { nodes { createdAt url body author { login __typename } } } } } } } } }"""
DISCUSSION_COMMENTS = 30  # comments(last: 30) in Q_DISCUSSIONS: a mention in an older comment is not seen
DISCUSSION_RESERVE = 10  # calls that must be left to read discussions at all (see discussion_hits)


def _mentions(text: str, login: str) -> bool:
    """`@login` in a post, outside a quoted (`>`) line: being asked by name, not quoted by someone else."""
    pat = re.compile(rf"(?<![\w/@.-])@{re.escape(login)}(?![\w-])", re.IGNORECASE)
    return any(pat.search(line) for line in str(text or "").splitlines() if not line.lstrip().startswith(">"))


def search_discussions(gh, org: str, login: str, budget: Budget, since: str | None = None, open_only: bool = False,
                       bots: set[str] | frozenset = frozenset(), meta: dict | None = None) -> list[dict]:
    """Discussions in `org` the caller is involved in: opened, commented or replied on, or @mentioned in (outside a
    quote). GitHub's discussion search ignores `involves:` and `mentions:`, so this lists the org's discussions updated
    since `since` (one GraphQL call per 50, with their last DISCUSSION_COMMENTS comments) and checks each here.
    Returned in the shape of an issue search hit plus `discussion: True` and `speakers` (as thread_speakers gives
    them), so the thread code can treat them as threads. Post text is read only to find the mention and is not kept.
    `meta`, when given, gets "truncated": True if more than SEARCH_PAGES pages matched."""
    login = login.lower()
    q = f"org:{org} sort:updated-desc" + (f" updated:>={since}" if since else "")
    out, after = [], None

    def person(a: dict | None) -> tuple[str, bool]:
        a = a or {}
        who = str(a.get("login") or "").lower()
        return who, a.get("__typename") == "Bot" or is_bot({"login": who}, bots)
    for _page in range(SEARCH_PAGES):
        budget.spend()
        res = (gh.graphql(Q_DISCUSSIONS, {"q": q, "after": after}) or {}).get("search") or {}
        for d in res.get("nodes") or []:
            if not isinstance(d, dict) or not d.get("number") or (open_only and d.get("closed")):
                continue
            full = str((d.get("repository") or {}).get("nameWithOwner") or "")
            by, bot = person(d.get("author"))
            speakers = [{"by": by, "at": d.get("createdAt") or "", "kind": "opened", "bot": bot, "url": d.get("url") or "",
                         "state": "", "api": ""}]
            involved = by == login or _mentions(d.get("body"), login)
            for c in (d.get("comments") or {}).get("nodes") or []:
                for post in [c] + list(((c or {}).get("replies") or {}).get("nodes") or []):
                    pb, pbot = person((post or {}).get("author"))
                    speakers.append({"by": pb, "at": post.get("createdAt") or "", "kind": "comment", "bot": pbot,
                                     "url": post.get("url") or "", "state": "", "api": ""})
                    involved = involved or pb == login or _mentions(post.get("body"), login)
            if not involved:
                continue
            speakers.sort(key=lambda s: s["at"])
            out.append({"number": d["number"], "title": d.get("title") or "", "html_url": d.get("url") or "",
                        "state": "closed" if d.get("closed") else "open", "node_id": d.get("id") or "",
                        "user": {"login": by, "type": "Bot" if bot else "User"},
                        "created_at": d.get("createdAt") or "", "updated_at": d.get("updatedAt") or "",
                        "repository_url": f"https://api.github.com/repos/{full}",
                        "labels": [{"name": x.get("name")} for x in (d.get("labels") or {}).get("nodes") or [] if x],
                        "comments": int((d.get("comments") or {}).get("totalCount") or 0),
                        "discussion": True, "speakers": speakers})
        page = res.get("pageInfo") or {}
        if not page.get("hasNextPage"):
            break
        after = page.get("endCursor")
    else:
        if meta is not None:
            meta["truncated"] = True
    return out


def discussion_hits(gh, org: str, login: str, budget: Budget, since: str | None, bots: set[str] | frozenset,
                    notes: list[str], open_only: bool = False) -> list[dict]:
    """search_discussions for the thread readers: a failure other than the budget running out is a note, never a
    crash, and the issues and PRs are still read. Discussions come last: with fewer than DISCUSSION_RESERVE calls
    left they are skipped, with a note, so the reads after them (repo tiers, parts) are not starved."""
    if budget.left < DISCUSSION_RESERVE:
        notes.append("discussions were not read (the call budget was nearly spent)")
        return []
    meta: dict = {}
    try:
        found = search_discussions(gh, org, login, budget, since=since, open_only=open_only, bots=bots, meta=meta)
    except DetailBudget:
        raise
    except Exception as err:  # noqa: BLE001  GraphQL errors, HTTP errors: issues and PRs still come
        notes.append(f"discussions were not read ({str(err)[:80]})")
        return []
    if meta.get("truncated"):
        notes.append(f"more than {SEARCH_PAGES * 50} discussions changed; only the newest pages were read")
    return found


def thread_speakers(gh, ref: str, item: dict, budget: Budget, since: str,
                    bots: set[str] | frozenset = frozenset(), meta: dict | None = None) -> tuple[list[dict], list[dict]]:
    """(new, last): comments and reviews at or after `since` (oldest first), and the item's last few speakers overall
    (the opening post, the last comment page, all reviews), each {"by", "at", "kind", "bot", "url", "state"}.
    `meta`, when given, gets "truncated": True if more than COMMENT_PAGES pages of new comments were left unread."""
    n = item["number"]
    opened = {"by": str((item.get("user") or {}).get("login") or "").lower(), "at": item.get("created_at") or "",
              "kind": "opened", "bot": is_bot(item.get("user"), bots), "url": item.get("html_url", ""), "state": ""}
    speakers = [opened]
    new: list[dict] = []
    count = int(item.get("comments") or 0)
    if count:
        batch: list = []
        for page in range(1, COMMENT_PAGES + 1):  # `since` filters on updated_at: an old comment edited later comes too
            budget.spend()
            got = gh.get(f"/repos/{ref}/issues/{n}/comments?per_page=100&since={since}&page={page}", conditional=False)
            got = got if isinstance(got, list) else []
            batch += got
            if len(got) < 100:
                break
        else:
            if meta is not None:
                meta["truncated"] = True
        for c in batch:
            sp = {"by": str((c.get("user") or {}).get("login") or "").lower(), "at": c.get("created_at") or "",
                  "kind": "comment", "bot": is_bot(c.get("user"), bots), "url": c.get("html_url", ""), "state": "",
                  "api": c.get("url", "")}
            if sp["at"] >= since:
                new.append(sp)
            speakers.append(sp)
        if not any(str(c.get("created_at") or "") >= since for c in batch):  # nothing new: read the true last comment
            budget.spend()
            last = gh.get(f"/repos/{ref}/issues/{n}/comments?per_page=1&page={count}", conditional=False)
            for c in last if isinstance(last, list) else []:
                speakers.append({"by": str((c.get("user") or {}).get("login") or "").lower(), "at": c.get("created_at") or "",
                                 "kind": "comment", "bot": is_bot(c.get("user"), bots), "url": c.get("html_url", ""), "state": "",
                  "api": c.get("url", "")})
    if "pull_request" in item:
        budget.spend()
        reviews = gh.get(f"/repos/{ref}/pulls/{n}/reviews?per_page=100", conditional=False)
        for r in reviews if isinstance(reviews, list) else []:
            if not r.get("submitted_at"):
                continue  # a pending review is not visible to others yet
            sp = {"by": str((r.get("user") or {}).get("login") or "").lower(), "at": r["submitted_at"], "kind": "review",
                  "bot": is_bot(r.get("user"), bots), "url": r.get("html_url", ""), "state": str(r.get("state") or "").lower()}
            if sp["at"] >= since:
                new.append(sp)
            speakers.append(sp)
    new.sort(key=lambda s: s["at"])
    speakers.sort(key=lambda s: s["at"])
    return new, speakers


def whose_move(item: dict, speakers: list[dict], login: str, now_t: datetime) -> dict:
    """Whose move it is on an open thread. On a PR whose open review requests are known (`requested_reviewers`, from
    the REST pull or last_speakers_bulk), the review request decides: "yours" when you are asked to review, "waiting"
    on the requested reviewers (and teams, as `team:<slug>`) when someone else is and the last word is from a
    requested reviewer, the author or you; a thank-you comment changes nothing, while a question from anyone else
    goes by who spoke last. A team request is never resolved to you (team membership is not read).
    A submitted review clears GitHub's request, so the move goes back by who spoke last; re-requesting a review hands
    it over again. Otherwise (issues, PRs with no open request, requests unknown) who spoke last decides: "yours" when
    someone else spoke last, "waiting" (on the last other speaker) when it was you. `reason` says which rule
    decided: "review_requested" or "last_spoke"."""
    login = login.lower()
    people = [s for s in speakers if not s["bot"] and s["by"]]
    last = people[-1] if people else {"by": "", "at": ""}
    age = None
    try:
        if last["at"]:
            age = round((now_t - datetime.fromisoformat(last["at"].replace("Z", "+00:00"))).total_seconds() / 86400, 1)
    except ValueError:
        pass
    base = {"last_by": last["by"], "last_at": last["at"], "age_days": age}
    if "pull_request" in item and "requested_reviewers" in item:
        requested = [str(u.get("login") or "").lower() for u in item.get("requested_reviewers") or [] if isinstance(u, dict)]
        teams = [f"team:{str(t.get('slug') or '').lower()}" for t in item.get("requested_teams") or []
                 if isinstance(t, dict) and t.get("slug")]
        if login in requested:
            return {"move": "yours", "waiting_on": [login], "reason": "review_requested", **base}
        pending = [r for r in requested if r and r != login] + teams
        author = str((item.get("user") or {}).get("login") or "").lower()
        # The request decides while the last word is from a requested reviewer, the PR's author, or you (a thank-you,
        # a "done, please look"); a question from anyone else is a real turn, decided by who spoke last.
        if pending and (not last["by"] or last["by"] in set(requested) | {login, author}):
            return {"move": "waiting", "waiting_on": pending, "reason": "review_requested", **base}
    if not people:
        return {"move": "unknown", "waiting_on": [], "reason": "last_spoke", **base}
    if last["by"] != login:
        return {"move": "yours", "waiting_on": [login], "reason": "last_spoke", **base}
    others = [s["by"] for s in reversed(people) if s["by"] != login]
    return {"move": "waiting", "waiting_on": others[:1], "reason": "last_spoke", **base}


def thread_events(gh, config: dict, login: str, start: str, state: dict, now_t: datetime, members: set[str] | None,
                  budget: Budget, move_state: bool = True, goals: list[dict] | None = None) -> dict:
    """_thread_events, with the budget's deadline (the inbox's) also bounding the client's retries and sleeps."""
    from colab_sync import bounded  # noqa: PLC0415
    with bounded(gh, deadline=budget.deadline):
        return _thread_events(gh, config, login, start, state, now_t, members, budget, move_state, goals)


def _thread_events(gh, config: dict, login: str, start: str, state: dict, now_t: datetime, members: set[str] | None,
                   budget: Budget, move_state: bool = True, goals: list[dict] | None = None) -> dict:
    """New `commented` and `reviewed` events on the items the caller is involved in, since `start` and since what was
    already reported per item (state["threads"]), plus whose move it is on each open thread. The caller's own comments
    are not events. With move_state, state["threads"] advances to what was reported and drops closed or old entries.
    {"events": [...], "threads": [...], "notes": [...]}."""
    from colab import declared_tiers, is_external, label_space_tiers, lab_opt_in, repo_key  # noqa: PLC0415
    org = config["org"]["name"]
    login = login.lower()
    declared, opt_in = declared_tiers(config), lab_opt_in(config)
    cursors = state.setdefault("threads", {}) if move_state else dict(state.get("threads") or {})
    moves = state.setdefault("moves", {}) if move_state else dict(state.get("moves") or {})  # whose move, last computed
    bots = {str(b).lower() for b in (config.get("inbox") or {}).get("bots") or []}
    out = {"events": [], "threads": [], "notes": [], "restricted": 0, "complete": True, "processed_until": None}
    vis_cache: dict[str, str | None] = {}
    try:
        smeta: dict = {}
        hits = search_involved(gh, login, budget, since=start[:19] + "Z" if len(start) >= 19 else start, order="asc", meta=smeta)
        if smeta.get("truncated"):  # oldest first, so what was read is a prefix: the rest come next run
            out["complete"] = False
            out["notes"].append(f"more than {SEARCH_PAGES * 100} involved items changed; the oldest were read, the rest come next run")
        cutoff_at = min(smeta.get("cutoffs") or [""]) if order_is_capped(smeta) else ""
        hits += discussion_hits(gh, org, login, budget, start[:19] + "Z" if len(start) >= 19 else start, bots, out["notes"])
        # Threads that changed since they were last reported, read in bulk (one GraphQL call per 50) rather than one
        # REST read each; a thread whose new comments may run past the bulk window is read in full below.
        changed = [i for i in hits if not i.get("discussion") and str(i.get("updated_at") or "") > cursors.get(
            f"{repo_key(repo_of(i) or '', org)}#{i.get('number')}", "") and (not cutoff_at or str(i.get("updated_at") or "") <= cutoff_at)]
        bulk = last_speakers_bulk(gh, changed, budget, bots, out["notes"]) if changed else {}
        for item in sorted(hits, key=lambda i: i.get("updated_at") or ""):
            if cutoff_at and str(item.get("updated_at") or "") > cutoff_at:
                break  # past where a capped query stopped: those items come next run, from the watermark
            full = repo_of(item)
            if not full:
                continue
            key = repo_key(full, org)
            kind = "discussion" if item.get("discussion") else "pull_request" if "pull_request" in item else "issue"
            tkey = f"{key}#{item['number']}"
            if full not in vis_cache:
                vis_cache[full] = _repo_vis(gh, full, budget)
            vis = vis_cache[full]
            external = is_external(key)
            labels = _labels(item)
            tier = tier_of(vis, labels, _strictest(declared.get(key), *label_space_tiers(config, key, labels)), external, key in opt_in)
            restricted = tier == "restricted"
            updated = str(item.get("updated_at") or "")
            cached = moves.get(tkey)
            if cursors.get(tkey, "") >= updated and isinstance(cached, dict) and not restricted:
                # nothing changed since it was last reported: no detail reads, whose move from the last read
                if item.get("state") == "open":
                    title = quote_within(item.get("title") or "", 200) if external else (item.get("title") or "")
                    out["threads"].append({"item": tkey, "kind": kind, "url": item.get("html_url", ""), "tier": tier,
                                           "summary": title, "untrusted": external, **cached,
                                           "age_days": _age_days(cached.get("last_at", ""), now_t)})
                out["processed_until"] = updated
                continue
            since = max(start, cursors.get(tkey, ""))
            meta: dict = {}
            sp = bulk.get(item.get("node_id") or "")
            fresh = [s for s in sp or [] if s["kind"] in ("comment", "review") and s["at"] >= since]
            if item.get("discussion"):  # read with the search: its last DISCUSSION_COMMENTS comments and their replies
                speakers = item["speakers"]
                new = [s for s in speakers if s["kind"] == "comment" and s["at"] >= since]
            elif sp is not None and not (sum(s["kind"] == "comment" for s in fresh) >= BULK_COMMENTS
                                       and int(item.get("comments") or 0) > BULK_COMMENTS) \
                    and sum(s["kind"] == "review" for s in fresh) < BULK_REVIEWS:
                new, speakers = fresh, sp
            else:
                new, speakers = thread_speakers(gh, full, item, budget, since, bots, meta)
            if meta.get("truncated"):
                out["complete"] = False
                out["notes"].append(f"{tkey}: more than {COMMENT_PAGES * 100} new comments; the rest come next run")
            new = [s for s in new if s["by"] != login and s["at"] > cursors.get(tkey, "")]
            if restricted and any(not s["bot"] for s in new):
                out["restricted"] += 1  # counts only: no repo, link, author or time for a restricted item
            title = "" if restricted else (item.get("title") or "")
            if title and external:
                title = quote_within(title, 200)
            for transition, group in (("commented", [s for s in new if s["kind"] == "comment"]),
                                      ("reviewed", [s for s in new if s["kind"] == "review"])):
                people = [s for s in group if not s["bot"]]
                n_bots = len(group) - len(people)
                if not people or restricted:
                    continue
                authors = sorted({s["by"] for s in people})
                outsiders = [a for a in authors if members is not None and a not in members]
                out["events"].append({
                    "id": f"{key}:{kind}:{item['number']}:{transition}:{people[-1]['at']}", "kind": kind, "transition": transition,
                    "repo": key, "source": people[-1]["url"] or item.get("html_url", ""), "tier": tier, "at": people[-1]["at"],
                    "topics": [INVOLVED], "summary": title, "count": len(people), "authors": authors, "bots": n_bots,
                    "states": sorted({s["state"] for s in people if s["state"]}) if transition == "reviewed" else [],
                    "untrusted": bool(external or outsiders), "_env": None})
            if move_state:  # closed items keep their cursor too (dropped after DROP_DAYS), so nothing is reported twice
                latest = max([s["at"] for s in new] + [cursors.get(tkey, ""), updated if not meta.get("truncated") else ""])
                if latest:
                    cursors[tkey] = latest
            if item.get("state") == "open" and not restricted:
                move = whose_move(item, speakers, login, now_t)
                refs = {k: item[k] for k in ("base_ref", "head_ref", "head_repo") if k in item}
                moves[tkey] = {**{k: move[k] for k in ("move", "last_by", "last_at", "waiting_on", "reason")}, **refs}
                out["threads"].append({"item": tkey, "kind": kind, "url": item.get("html_url", ""), "tier": tier,
                                       "summary": title, "untrusted": external, **move, **refs})
            else:
                moves.pop(tkey, None)
            if not meta.get("truncated"):
                out["processed_until"] = updated
    except DetailBudget:
        out["complete"] = False
        out["notes"].append("the call budget ran out reading comment threads; run again for the rest")
    except (urllib.error.URLError, OSError) as err:
        out["complete"] = False
        out["notes"].append(f"comment threads stopped early: {str(err)[:200]}")
    if move_state:
        cutoff = _iso(now_t - timedelta(days=DROP_DAYS))
        for k in [k for k, v in cursors.items() if v < cutoff]:
            cursors.pop(k)
            moves.pop(k, None)
    out["threads"].sort(key=lambda t: (t["move"] != "yours", -(t["age_days"] or 0)))
    out["stacks"] = tag_stacks(out["threads"], goals, org=org)
    return out


def tag_stacks(threads: list[dict], goals: list[dict] | None = None, org: str | None = None) -> list[dict]:
    """Mark each PR thread that is a piece of a stack with `stack` (the stack's key), and return the stacks, each
    listed once with whose move it is across its pieces: "yours" when any piece is yours, else "waiting" (on everyone
    its pieces wait on), in base order. PRs whose base and head are not known are left alone."""
    from colab import repo_key  # noqa: PLC0415
    from colab_stack import stack_groups  # noqa: PLC0415
    key_of = (lambda r: repo_key(r, org).lower()) if org else (lambda r: str(r).lower())  # thread keys drop the org
    prs = []
    for t in threads:
        if t.get("kind") == "pull_request" and t.get("base_ref"):
            repo, _, n = str(t["item"]).rpartition("#")
            prs.append({"repo": repo.lower(), "number": int(n), "base": t["base_ref"], "head": t.get("head_ref") or "",
                        "head_repo": key_of(t["head_repo"]) if t.get("head_repo") else "", "url": t.get("url") or ""})
    goals = [{**g, "repo": key_of(g.get("repo") or "")} for g in goals or []]
    groups = stack_groups(prs, goals)
    by_key = {s["key"]: {**s, "threads": []} for s in groups["stacks"]}
    for t in threads:
        key = groups["of"].get(str(t.get("item") or "").lower())
        if key:
            t["stack"] = key
            by_key[key]["threads"].append(t)
    out = []
    for st in by_key.values():
        mine = [t for t in st["threads"] if t.get("move") == "yours"]
        waiting = sorted({w for t in st["threads"] if t.get("move") == "waiting" for w in t.get("waiting_on") or []})
        out.append({k: v for k, v in st.items() if k != "threads"} | {
            "move": "yours" if mine else ("waiting" if waiting else "unknown"), "yours": len(mine),
            "waiting_on": waiting if not mine else [], "pieces": len(st["threads"]),
            "age_days": max((t.get("age_days") or 0) for t in st["threads"]) if st["threads"] else None})
    return sorted(out, key=lambda s: (s["move"] != "yours", -(s["age_days"] or 0)))


def order_is_capped(meta: dict) -> bool:
    return bool(meta.get("truncated") and meta.get("cutoffs"))


def _age_days(at: str, now_t: datetime) -> float | None:
    try:
        return round((now_t - datetime.fromisoformat(str(at).replace("Z", "+00:00"))).total_seconds() / 86400, 1)
    except ValueError:
        return None


def waiting_by_person(threads: list[dict]) -> dict[str, list[dict]]:
    """Open threads grouped by who they wait on, oldest first: the "waiting on a reply" list for `brief`."""
    out: dict[str, list[dict]] = {}
    for t in threads:
        for who in t.get("waiting_on") or []:
            out.setdefault(who, []).append(t)
    return {k: sorted(v, key=lambda t: -(t.get("age_days") or 0)) for k, v in sorted(out.items())}



Q_LAST_SPEAKERS = """query($ids: [ID!]!) { nodes(ids: $ids) { __typename
  ... on Issue { id createdAt author { login __typename } comments(last: 5) { nodes { databaseId createdAt url author { login __typename } } } }
  ... on PullRequest { id createdAt author { login __typename } comments(last: 5) { nodes { databaseId createdAt url author { login __typename } } }
       reviews(last: 3) { nodes { submittedAt state url author { login __typename } } }
       baseRefName headRefName headRepository { nameWithOwner }
       reviewRequests(first: 20) { nodes { requestedReviewer { __typename ... on User { login } ... on Bot { login }
         ... on Team { slug } } } } } } }"""
BULK = 50
BULK_COMMENTS = 5  # comments(last: 5) in Q_LAST_SPEAKERS
BULK_REVIEWS = 3   # reviews(last: 3): as many fresh reviews as that means some may be missing, so read in full


def last_speakers_bulk(gh, items: list[dict], budget: Budget, bots: set[str] | frozenset = frozenset(),
                       notes: list[str] | None = None) -> dict[str, list[dict]]:
    """For many issues and PRs at once (one GraphQL call per 50), the opening post plus the last few comments and
    reviews, in the same shape as thread_speakers: enough to say whose move it is without one REST call per thread.
    {node_id: speakers}. A chunk that fails is noted and skipped (its threads fall back to per-item reads); earlier
    chunks are kept. The budget running out still raises.

    For PRs it also annotates the items passed in, in place: `requested_reviewers` and `requested_teams` (the open
    review requests, which decide whose move it is: see whose_move) and `base_ref`, `head_ref`, `head_repo` (so a
    stack can be listed as one stack: colab_stack.stack_groups)."""
    def person(a: dict | None) -> tuple[str, bool]:
        a = a or {}
        login = str(a.get("login") or "").lower()
        return login, a.get("__typename") == "Bot" or is_bot({"login": login}, bots)
    out: dict[str, list[dict]] = {}
    by_id = {i["node_id"]: i for i in items if i.get("node_id")}
    ids = list(by_id)
    for k in range(0, len(ids), BULK):
        budget.spend()
        try:
            data = gh.graphql(Q_LAST_SPEAKERS, {"ids": ids[k:k + BULK]}) or {}
        except DetailBudget:
            raise
        except Exception as err:  # noqa: BLE001  GraphQL errors, HTTP errors: keep what was read
            if notes is not None:
                notes.append(f"whose move for {len(ids[k:k + BULK])} threads was not read in bulk ({str(err)[:80]})")
            continue
        for n in (data.get("nodes") or []):
            if not isinstance(n, dict) or not n.get("id"):
                continue
            by, bot = person(n.get("author"))
            sp = [{"by": by, "at": n.get("createdAt") or "", "kind": "opened", "bot": bot, "url": "", "state": "", "api": ""}]
            for c in ((n.get("comments") or {}).get("nodes") or []):
                cb, cbot = person(c.get("author"))
                sp.append({"by": cb, "at": c.get("createdAt") or "", "kind": "comment", "bot": cbot, "url": c.get("url") or "",
                           "state": "", "api": f"/issues/comments/{c['databaseId']}" if c.get("databaseId") else ""})
            for r in ((n.get("reviews") or {}).get("nodes") or []):
                if not r.get("submittedAt"):
                    continue
                rb, rbot = person(r.get("author"))
                sp.append({"by": rb, "at": r["submittedAt"], "kind": "review", "bot": rbot, "url": r.get("url") or "",
                           "state": str(r.get("state") or "").lower(), "api": ""})
            sp.sort(key=lambda s: s["at"])
            out[n["id"]] = sp
            it = by_id.get(n["id"])
            if it is not None and n.get("__typename") == "PullRequest":
                users, teams = [], []
                for rq in ((n.get("reviewRequests") or {}).get("nodes") or []):
                    who = (rq or {}).get("requestedReviewer") or {}
                    if who.get("__typename") == "Team" and who.get("slug"):
                        teams.append({"slug": str(who["slug"]).lower()})
                    elif who.get("login"):
                        users.append({"login": str(who["login"]).lower()})
                it["requested_reviewers"], it["requested_teams"] = users, teams
                it["base_ref"], it["head_ref"] = n.get("baseRefName") or "", n.get("headRefName") or ""
                it["head_repo"] = ((n.get("headRepository") or {}).get("nameWithOwner") or "").lower()
    return out
