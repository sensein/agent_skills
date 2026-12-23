"""`unblock`: what is waiting on the caller, ranked by what it holds up, with a suggested way to unblock each
(sensein/lab-colab#37). Read-only, under the caller's own login; nothing is posted.

Asks of the caller, read now:
1. pull requests with a review requested from them;
2. open threads where someone else spoke last (whose move: colab_threads), including comments that mention them;
3. items they lead or are assigned that are Blocked on the board, or that another item `depends-on`;
4. explicit decision lists aimed at them (a recent comment that mentions them and numbers several choices);
5. Proposed items, in spaces they steward, waiting for acceptance;
6. a part's open interaction points that name them (a `needs:` line in its ```part block): the part's lead waits on
   them for that one thing, as a `Blocks:` ask; the part itself stays with its lead.

Comment text is read only to recognise a decision list; it is never returned. Restricted items are counted, never
listed. Content from other orgs or outside accounts is marked untrusted.
"""
from __future__ import annotations

import re
import urllib.error
from datetime import datetime, timedelta, timezone

from colab_sync import Budget, DetailBudget, _repo_vis, _strictest, quote_within, tier_of
from colab_policy import MAX_BLOCKED, blocked_people
from colab_threads import discussion_hits, last_speakers_bulk, repo_of, search_involved, thread_speakers, whose_move

DECISION_WORDS = re.compile(r"(?i)\b(decide|decision|decisions|choose|choice|pick|approve|which (?:one|option))\b")
NUMBERED = re.compile(r"(?m)^\s*(?:[-*]\s*)?(?:\*\*)?(?:\d{1,2}|[A-Z]\d{1,2})[.):](?:\*\*)?\s+\S"   # 1. / A1) / **A1:**
                      r"|^\s*\|\s*(?:\*\*)?(?:\d{1,2}|[A-Z]\d{1,2})(?:\*\*)?\s*\|")                   # | A1 | table rows
FAR_FUTURE = "2999-01-01T00:00:00Z"
THREAD_LIMIT = 60      # open involved threads read in detail, most recently updated first
LOOKBACK_DAYS = 120    # threads not updated for this long are left out


def _age(at: str, now_t: datetime) -> float | None:
    try:
        return round((now_t - datetime.fromisoformat(str(at).replace("Z", "+00:00"))).total_seconds() / 86400, 1)
    except ValueError:
        return None


def review_requested_urls(gh, login: str, budget: Budget) -> set[str]:
    """Open PRs with a review requested from the caller (search items carry no requested_reviewers)."""
    import urllib.parse  # noqa: PLC0415
    budget.spend()
    res = gh.get(f"/search/issues?q={urllib.parse.quote(f'review-requested:{login} is:pr is:open')}&per_page=100",
                 conditional=False)
    return {i.get("html_url") for i in ((res or {}).get("items") or []) if isinstance(res, dict)}


def decision_count(text: str, login: str, addressed: bool = False) -> int:
    """How many numbered choices (a numbered list or a table keyed 1, 2 or A1, A2) a comment puts to `login`. It must
    use decision words, and mention them unless it is `addressed` to them already (the last word on a thread where
    the move is theirs)."""
    if not addressed and f"@{login}".lower() not in (text or "").lower():
        return 0
    if not DECISION_WORDS.search(text or ""):
        return 0
    n = len(NUMBERED.findall(text or ""))
    return n if n >= 3 else 0


KIND_RANK = {"decisions": 0, "stack": 1, "review_requested": 2, "first_response": 3, "reroute": 3, "depended_on": 4, "interaction": 4,
             "blocked": 5, "your_move": 6, "orphaned": 7, "proposed": 8, "formal_review": 9, "unassigned_repo": 10, "knowledge_review": 9}
ORDER = ["decisions", "review_requested", "first_response", "reroute", "depended_on", "interaction", "blocked", "your_move", "orphaned",
         "proposed", "formal_review"]
FIRST_RESPONSE_MIN_DAYS = 1   # younger items are not yet "waiting"
MEMBER_ISSUE_DAYS = 30        # a member's older unanswered issue is usually their own backlog, not an ask
REROUTE_CHECKS = 40           # open PRs whose requested reviewers are checked per run
LEAD_BUDGET = 80              # calls for a lead's checks: at most a third of the run's budget
NO_LEAD = {"none", "-", "n/a", "na", "tbd", "?", "nobody", "unassigned"}
QUERY_CHARS = 220             # keep each search query short enough for GitHub


def group_stacks(asks: list[dict], goals: list[dict] | None = None, org: str | None = None) -> list[dict]:
    """A stack is one ask, never its separate PRs. First the real stacks, from GitHub's base and head branches
    (colab_stack.stack_groups: PRs into an open Goal's integration branch, or PRs where one's base is another's head):
    one `stack` ask with `stacked` true, its pieces in base order, and the Goal when planned. Then, among the PRs left,
    several open PRs in one repo by the same people waiting on the caller become one `stack` ask with `stacked` false
    (they hold up each other). A decision list in that repo from the same people is what the stack waits on, so it
    holds up the stack too."""
    from colab_stack import stack_groups  # noqa: PLC0415
    from colab import repo_key  # noqa: PLC0415
    key_of = (lambda r: repo_key(r, org).lower()) if org else (lambda r: str(r).lower())
    pr_asks = [a for a in asks if a["kind"] in ("your_move", "review_requested") and a.get("is_pr") and a.get("base_ref")]
    deciding = [a for a in asks if a["kind"] == "decisions" and a.get("is_pr") and a.get("base_ref")]
    rows = [{"repo": a["item"].split("#")[0].lower(), "number": int(a["item"].split("#")[1]), "base": a["base_ref"],
             "head": a.get("head_ref") or "", "head_repo": key_of(a["head_repo"]) if a.get("head_repo") else "",
             "url": a["url"]} for a in pr_asks + deciding]
    real = stack_groups(rows, [{**g, "repo": key_of(g.get("repo") or "")} for g in goals or []])
    in_stack: dict[str, list[dict]] = {}
    for a in pr_asks:
        k = real["of"].get(a["item"].lower())
        if k:
            in_stack.setdefault(k, []).append(a)
    out_list: list[dict] = []
    for st in real["stacks"]:
        group = in_stack.get(st["key"]) or []
        if not group:
            continue
        order = {n: i for i, n in enumerate(st["numbers"])}
        group.sort(key=lambda a: order.get(int(a["item"].split("#")[1]), 0))
        item = st["key"] if st.get("goal") else f"{group[0]['item']}..#{group[-1]['item'].split('#')[1]}"
        out_list.append({**group[0], "kind": "stack", "stacked": True, "stack": st["key"], "goal": st.get("goal") or "",
                         "item": item, "url": st.get("goal_url") or group[0]["url"], "items": [a["item"] for a in group],
                         "urls": [a["url"] for a in group], "holds_up": len(group),
                         "age_days": max((a["age_days"] or 0) for a in group),
                         "who": sorted({w for a in group for w in a["who"]}),
                         "summary": f"{len(group)} PRs in a stack" + (f" (goal {st['goal']})" if st.get("goal") else ", base order"),
                         "reviewed_by_me": all(a.get("reviewed_by_me") for a in group)})
        for a in deciding:  # a decision list on a piece is what the stack waits on: it ranks above the stack
            if real["of"].get(a["item"].lower()) == st["key"]:
                a["holds_up"] = max(a["holds_up"], len(group) + 1)
                a["holds_up_stack"] = item
    stacked = {id(a) for g in in_stack.values() for a in g}
    asks = [a for a in asks if id(a) not in stacked]
    groups: dict[tuple, list[dict]] = {}
    for a in asks:
        if a["kind"] in ("your_move", "review_requested") and a.get("is_pr") and a["who"]:
            groups.setdefault((a["item"].split("#")[0], tuple(a["who"])), []).append(a)
    out = [a for a in asks if not any(a in g for g in groups.values() if len(g) > 1)]
    for (repo, who), group in groups.items():
        if len(group) < 2:
            continue
        group.sort(key=lambda a: int(a["item"].split("#")[1]))
        oldest = max((a["age_days"] or 0) for a in group)
        out.append({**group[0], "kind": "stack", "stacked": False, "item": f"{repo}#{group[0]['item'].split('#')[1]}..#{group[-1]['item'].split('#')[1]}",
                    "items": [a["item"] for a in group], "urls": [a["url"] for a in group], "holds_up": len(group),
                    "age_days": oldest, "summary": f"{len(group)} open PRs", "reviewed_by_me": all(a.get("reviewed_by_me") for a in group)})
        for a in out:
            if a["kind"] == "decisions" and a["item"].split("#")[0] == repo and set(a["who"]) & set(who):
                a["holds_up"] = max(a["holds_up"], len(group) + 1)
                a["holds_up_stack"] = out[-1]["item"]
    return out + out_list


def suggest(ask: dict) -> str:
    """One suggested way to unblock an ask."""
    age = ask.get("age_days") or 0
    kind = ask["kind"]
    if kind == "review_requested":
        if age > 14:
            return "decline with a reason, or delegate to a named reviewer (or an agent check of the fix commits against the review findings)"
        return "review it: approve, or request changes with a reason"
    if kind == "stack":
        first = ("review them together (in base order if they are stacked) and submit formal reviews" if not ask.get("reviewed_by_me")
                 else "answer the open threads together, in base order if they are stacked")
        return f"{first}, or delegate the stack to a named reviewer (or an agent check of the fix commits against the review findings)"
    if kind == "decisions":
        if ask.get("holds_up_stack"):
            return (f"answer these first: {ask['holds_up_stack']} waits on them. Split the {ask.get('decisions', 0)} numbered "
                    "items: decide the ones you can now in one comment, and ask the one short question you still need")
        return f"split the {ask.get('decisions', 0)} decisions: answer the ones you can now in one comment, and ask the one short question you still need"
    if kind == "interaction":
        what = f" ({ask['what']})" if ask.get("what") else ""
        return (f"the part's lead waits on you for a {ask.get('need') or 'step'}{what}: do that one thing, or say on the "
                "part who should; the part stays with its lead")
    if kind == "depended_on":
        return f"finish or hand off: {ask.get('holds_up', 0)} items depend on it"
    if kind == "blocked":
        return "say what it waits on (a person, a decision, a link), or hand it off"
    if kind == "knowledge_review":
        return ("vote on it: 👍 or 👎 (with a reply saying why) on the post, or tell your assistant \"accept\" or \"reject\" "
                "with your reason; two agreeing votes decide")
    if kind == "first_response":
        lead = "they made their first contribution here: welcome them, and " if ask.get("first") else ""
        return f"{lead}reply to say it's seen and what happens next, even if the full review comes later"
    if kind == "reroute":
        return (f"re-request the review from a current lead ({', '.join(ask.get('suggested') or []) or 'see who-can approve'}): "
                f"{', '.join(ask.get('requested') or [])} is not an org member (left, or not yet joined)")
    if kind == "orphaned":
        return f"name a new Lead (or take it), or close it: its Lead {ask.get('former') or ''} is not an org member (left, or not yet joined)"
    if kind == "formal_review":
        return "ask the commenters for a formal review (Approve or Request changes), so queues and the digest can see it"
    if kind == "unassigned_repo":
        who = ask.get("contributors") or []
        lead = f"ask {', '.join(who)} (who work in it) which space it belongs to, then " if who else ""
        return f"{lead}assign it to a space, or add it to [ignored] repos with a reason (a config PR in the meta repo)"
    if kind == "proposed":
        return "accept or decline it in the Proposals view, with a reason when declining"
    if kind == "your_move":
        if age > 30:
            return "close or park it if it's stale, saying why"
        if ask.get("is_pr") and not ask.get("reviewed_by_me"):
            return "submit a formal review so the queue shows it, rather than a comment"
        return "reply: a draft answer, or the short question you need answered first"
    return "look at it"


def gather(gh, config: dict, login: str, now_t: datetime | None = None, board_items: list[dict] | None = None,
           members: set[str] | None = None, budget: Budget | None = None, parts: dict | None = None) -> dict:
    """{"asks": [...ranked], "restricted": n, "notes": [...]}. Each ask: kind, item, url, tier, summary, who (the people
    waiting), since (their last move), age_days, holds_up, suggestion, untrusted."""
    from colab import declared_tiers, field_value, is_external, item_stewards, label_space_tiers, lab_opt_in, parse_links, repo_key, RepoEntryError  # noqa: PLC0415
    now_t = now_t or datetime.now(timezone.utc)
    budget = budget or Budget(200)
    login = login.lower()
    org = config["org"]["name"]
    declared, opt_in = declared_tiers(config), lab_opt_in(config)
    asks: dict[str, dict] = {}
    bots_cfg = {str(b).lower() for b in (config.get("inbox") or {}).get("bots") or []}
    restricted: set[str] = set()
    notes: list[str] = []
    vis_cache: dict[str, str | None] = {}

    def tier_for(full: str, labels: list[str]) -> str:
        key = repo_key(full, org)
        if full not in vis_cache:
            try:
                vis_cache[full] = _repo_vis(gh, full, budget)
            except (DetailBudget, urllib.error.URLError, OSError):
                vis_cache[full] = None  # unknown visibility fails closed: the item is counted as restricted
                if "some repos' tiers could not be checked; their items are counted as restricted" not in notes:
                    notes.append("some repos' tiers could not be checked; their items are counted as restricted")
        return tier_of(vis_cache[full], labels, _strictest(declared.get(key), *label_space_tiers(config, key, labels)),
                       is_external(key), key in opt_in)

    def add(kind: str, full: str, number: int, url: str, title: str, labels: list[str], **extra) -> None:
        key = f"{repo_key(full, org)}#{number}"
        tier = tier_for(full, labels)
        if tier == "restricted":
            restricted.add(key)
            return
        external = is_external(repo_key(full, org))
        summary = quote_within(title, 200) if (title and external) else title
        prev = asks.get(key)
        ask = {"kind": kind, "item": key, "url": url, "tier": tier, "summary": summary, "who": [], "since": "",
               "age_days": None, "holds_up": 0, "untrusted": external, **extra}
        if prev:  # one entry per item: keep the stronger kind, add up what it holds up
            order = ORDER
            keep, other = (prev, ask) if order.index(prev["kind"]) <= order.index(ask["kind"]) else (ask, prev)
            keep["holds_up"] = max(keep["holds_up"], other["holds_up"])
            for k, v in other.items():  # keep what the other kind knew (e.g. a reroute's suggested leads)
                keep.setdefault(k, v)
            keep["who"] = sorted(set(keep["who"]) | set(other["who"]))
            asks[key] = keep
        else:
            asks[key] = ask

    # Duties of a space lead run first, on their own slice of the budget, so neither part starves the other.
    lead_budget = Budget(min(budget.left // 3, LEAD_BUDGET))
    try:
        _lead_asks(gh, config, login, members, lead_budget, now_t, board_items, add, notes)
    except DetailBudget:
        notes.append("the call budget for your spaces ran out; their asks are partial")
    except (urllib.error.URLError, OSError, ValueError) as err:
        notes.append(f"your spaces were not fully checked: {str(err)[:160]}")
    finally:
        budget.spend(min(lead_budget.used, budget.left))
    progress = {"read": 0, "total": 0}
    try:
        # 1-2, 4: open threads I am involved in or asked to review, read in detail
        since = (now_t - timedelta(days=LOOKBACK_DAYS)).strftime("%Y-%m-%d")
        review_urls = review_requested_urls(gh, login, budget)
        hits = sorted(search_involved(gh, login, budget, since=since, open_only=True),
                      key=lambda i: i.get("updated_at") or "", reverse=True)
        # Whose move it is, for every thread at once (one GraphQL call per 50). The threads waiting on you are the ones
        # you haven't touched, so a "most recently updated" window would drop exactly them.
        bulk: dict[str, list[dict]] = {}
        try:
            bulk = last_speakers_bulk(gh, hits, budget, bots_cfg, notes)
        except DetailBudget:
            raise
        except Exception as err:  # noqa: BLE001  GraphQL unavailable: fall back to reading threads one by one
            notes.append(f"whose move was read thread by thread ({str(err)[:80]})")
        # Discussions you opened, commented on or are @mentioned in: read with their speakers, so no bulk read.
        discussions = discussion_hits(gh, org, login, budget, since, bots_cfg, notes, open_only=True)
        bulk.update({i["node_id"]: i["speakers"] for i in discussions if i.get("node_id")})
        hits = sorted(hits + discussions, key=lambda i: i.get("updated_at") or "", reverse=True)
        def waited(i: dict) -> str:
            sp = [x for x in bulk.get(i.get("node_id") or "", []) if not x["bot"] and x["by"]]
            return sp[-1]["at"] if sp else (i.get("updated_at") or "")
        def candidate(i: dict) -> bool:
            sp = bulk.get(i.get("node_id") or "")
            if sp is None:
                return True
            au = str((i.get("user") or {}).get("login") or "").lower()
            return (whose_move(i, sp, login, now_t)["move"] == "yours" or i.get("html_url") in review_urls
                    or ("pull_request" in i and au == login and any(s["kind"] == "comment" and s["by"] != login and not s["bot"] for s in sp)))
        chosen = sorted((i for i in hits if candidate(i)), key=waited)  # oldest wait first: decision reads go there
        detail_left = THREAD_LIMIT  # reads of a last comment (to spot a decision list); every candidate is listed
        progress["total"] = len(chosen)
        for item in chosen:
            full = repo_of(item)
            if not full:
                continue
            labels = [lab["name"] if isinstance(lab, dict) else str(lab) for lab in item.get("labels", [])]
            is_pr = "pull_request" in item
            requested = item.get("html_url") in review_urls
            if tier_for(full, labels) == "restricted":
                restricted.add(f"{repo_key(full, org)}#{item['number']}")
                continue
            speakers = bulk.get(item.get("node_id") or "")
            if speakers is None:
                _, speakers = thread_speakers(gh, full, item, budget, since=FAR_FUTURE, bots=bots_cfg)  # whose move only
            progress["read"] += 1
            move = whose_move(item, speakers, login, now_t)
            refs = {k: item[k] for k in ("base_ref", "head_ref", "head_repo") if is_pr and k in item}  # for stacks
            author = str((item.get("user") or {}).get("login") or "").lower()
            reviewed_by_me = any(s["kind"] == "review" and s["by"] == login for s in speakers)
            decisions = 0
            if move["move"] == "yours" and move["last_by"]:
                last = [s for s in speakers if s["kind"] == "comment" and s["by"] == move["last_by"]]
                if last and detail_left <= 0 and not any("decision lists were checked" in n for n in notes):
                    notes.append(f"decision lists were checked on the first {THREAD_LIMIT} threads waiting on you")
                if last and detail_left > 0:  # read the last comment from them to recognise a decision list; not kept
                    detail_left -= 1
                    budget.spend()
                    api = str(last[-1].get("api") or "").replace("https://api.github.com", "", 1)
                    if api.startswith("/issues/comments/"):  # from the bulk read: complete the repo path
                        api = f"/repos/{full}{api}"
                    try:
                        c = gh.get(api, conditional=False) if api.startswith("/repos/") else None
                    except (urllib.error.URLError, OSError):
                        c = None
                    body = ""
                    if isinstance(c, dict):
                        body = str(c.get("body") or "")
                    decisions = decision_count(body, login, addressed=True)
            waiting = sorted({move["last_by"], author} - {login, ""}) if move["move"] == "yours" else []
            if not decisions and move["move"] == "yours" and move["last_by"] == author and not [s for s in speakers if s["kind"] != "opened"]:
                decisions = decision_count(str(item.get("body") or ""), login)  # the opening post is the last word
            if decisions:
                add("decisions", full, item["number"], item.get("html_url", ""), item.get("title", ""), labels,
                    who=waiting, since=move["last_at"], age_days=move["age_days"], holds_up=len(waiting), decisions=decisions,
                    is_pr=is_pr, reviewed_by_me=reviewed_by_me, **refs)
            elif is_pr and author != login and requested:
                add("review_requested", full, item["number"], item.get("html_url", ""), item.get("title", ""), labels,
                    who=[author], since=item.get("updated_at", ""), age_days=_age(item.get("updated_at", ""), now_t),
                    holds_up=1, is_pr=True, reviewed_by_me=reviewed_by_me, **refs)
            elif move["move"] == "yours":
                add("your_move", full, item["number"], item.get("html_url", ""), item.get("title", ""), labels,
                    who=waiting, since=move["last_at"], age_days=move["age_days"], holds_up=len(waiting), is_pr=is_pr,
                    reviewed_by_me=reviewed_by_me, **refs)
            trusted = not is_external(repo_key(full, org)) and (members is None or author in members)
            commenters = sorted({s["by"] for s in speakers if s["kind"] == "comment" and not s["bot"] and s["by"] not in (login, "")})
            if is_pr and author == login and commenters and not any(s["kind"] == "review" for s in speakers):
                add("formal_review", full, item["number"], item.get("html_url", ""), item.get("title", ""), labels,
                    who=commenters, since=move["last_at"], age_days=move["age_days"], holds_up=0, is_pr=True)
            named = [x for x in blocked_people(str(item.get("body") or "")) if x != login and (members is None or x in members)]
            named = named[:MAX_BLOCKED] if trusted else []  # outsiders' text never steers the ranking
            akey = f"{repo_key(full, org)}#{item['number']}"
            if named and akey in asks:  # blocking is recorded by name: it ranks by who is blocked, not by age
                asks[akey]["blocks"] = named
                asks[akey]["holds_up"] = max(asks[akey]["holds_up"], len(named))
                asks[akey]["who"] = sorted(set(asks[akey]["who"]) | set(named))
    except DetailBudget:
        notes.append(f"read {progress['read']} of {progress['total']} open threads involving you before the time or call "
                     "budget ran out; run again for the rest" if progress["total"] else "the call budget ran out reading threads; the list is partial")
    except (urllib.error.URLError, OSError) as err:
        notes.append(f"threads stopped early: {str(err)[:200]}")

    if board_items is None:
        notes.append("the board was not read: Blocked, depends-on and Proposed asks are missing")
    else:
        stewarded = {name for name in (config.get("spaces") or {}) if login in item_stewards(config, [name])}
        mine: dict[str, dict] = {}
        for it in board_items:
            c = it.get("content") or {}
            if not c.get("repository") or not c.get("number"):
                continue
            key = f"{repo_key(c['repository'], org)}#{c['number']}"
            status = str(field_value(it, "Status") or "").strip().lower()
            lead = str(field_value(it, "Lead") or "").strip().lower()
            spaces = field_value(it, "Spaces")
            spaces = spaces if isinstance(spaces, list) else [x.strip() for x in str(spaces or "").split(",") if x.strip()]
            labels = [str(x) for x in (it.get("labels") or [])]
            if lead == login and status not in ("done", "closed"):
                mine[key] = it
                if status == "blocked":
                    add("blocked", c["repository"], c["number"], c.get("url", ""), c.get("title", ""), labels)
            if status == "proposed" and stewarded & set(spaces):
                add("proposed", c["repository"], c["number"], c.get("url", ""), c.get("title", ""), labels,
                    who=[str(field_value(it, "Contributions") or "").split(":")[0].strip().lower()] if field_value(it, "Contributions") else [],
                    age_days=None)
        dependents: dict[str, list[str]] = {}
        for it in board_items:  # depends-on edges pointing at items I lead
            c = it.get("content") or {}
            if not c.get("repository") or not c.get("number"):  # a draft issue has no repo: it can't depend on anything
                continue
            edges, _ = parse_links(str(c.get("body") or ""))
            src = f"{repo_key(c['repository'], org)}#{c['number']}"
            for e in edges:
                if e["edge"] != "depends-on" or e["target"].startswith("kg:"):
                    continue
                owner_repo, _, num = e["target"].partition("#")
                try:
                    tgt = f"{repo_key(owner_repo, org)}#{num}"
                except RepoEntryError:  # free text in a body: a target the repo rules reject is no edge
                    continue
                if tgt in mine and str(field_value(it, "Status") or "").strip().lower() not in ("done", "closed"):
                    dependents.setdefault(tgt, []).append(src)
        for tgt, srcs in dependents.items():
            c = mine[tgt].get("content") or {}
            add("depended_on", c["repository"], c["number"], c.get("url", ""), c.get("title", ""),
                [str(x) for x in (mine[tgt].get("labels") or [])], holds_up=len(srcs), depended_on_by=sorted(srcs))
    try:  # knowledge waiting for reviews: for the leads of its space and its curator, unless they posted or found it
        _knowledge_asks(gh, config, login, members, now_t, asks, notes)
    except (DetailBudget, urllib.error.URLError, OSError, ValueError, RuntimeError) as err:
        notes.append(f"knowledge reviews were not checked: {str(err)[:120]}")
    try:  # parts' interaction points that ask me: the lead waits on me for that one thing (never a hand-back)
        import colab_parts  # noqa: PLC0415
        pv = parts if parts is not None else colab_parts.list_parts(gh, config, members, budget=budget, limit=20)
        for a in colab_parts.interaction_asks(pv["parts"], login, members):
            full, _, num = a["item"].partition("#")
            add("interaction", full, int(num), a["url"], a["title"], [], who=a["who"], holds_up=1, need=a["need"],
                what=a["what"])
    except (DetailBudget, urllib.error.URLError, OSError, ValueError, RuntimeError) as err:
        notes.append(f"parts' interaction points were not checked: {str(err)[:120]}")
    try:  # repos in no space for over 14 days: asks for the stewards of the triage space only
        import colab_orgview  # noqa: PLC0415
        triage = (config.get("org") or {}).get("triage_space") or colab_orgview.TRIAGE_SPACE
        if triage in (config.get("spaces") or {}) and login in item_stewards(config, [triage]):
            view = colab_orgview.unassigned_repos(gh, config, now_t=now_t, budget=budget,
                                                  state=colab_orgview.read_digest_state(gh, config, budget, author=login)[1])
            for a in colab_orgview.triage_asks(view, config, login, gh, budget):
                asks[f"repo:{a['item']}"] = a
            notes += view["notes"]
    except (DetailBudget, urllib.error.URLError, OSError):
        notes.append("repos in no space were not checked (budget or an API error)")
    voting = {str(a.get("url") or "").split("#")[0] for a in asks.values() if a["kind"] == "knowledge_review"}
    for k in [k for k, a in asks.items() if a["kind"] == "your_move" and "/discussions/" in str(a.get("url") or "")
              and str(a["url"]).split("#")[0] in voting]:
        del asks[k]  # a knowledge discussion waiting on your vote is listed once, as that
    goals: list[dict] = []
    if any(a.get("base_ref") for a in asks.values()):  # planned stacks: the Goals their pieces belong to
        try:
            import colab_stack  # noqa: PLC0415
            goals = colab_stack.open_goals(gh, config, members, budget)
        except (DetailBudget, urllib.error.URLError, OSError) as err:
            notes.append(f"Goals were not read, so planned stacks are grouped by their branches only ({str(err)[:80]})")
    ranked = sorted(group_stacks(list(asks.values()), goals, org), key=lambda a: (-(a["holds_up"] or 0), KIND_RANK.get(a["kind"], 9),
                                                                    -(a["age_days"] or 0)))
    from colab_threads import is_bot  # noqa: PLC0415
    for a in ranked:
        a["who"] = [w for w in a["who"] if w and not is_bot({"login": w})]
        a["suggestion"] = suggest(a)
        if members is not None and any(w and w not in members for w in a["who"]):
            a["untrusted"] = True
    return {"asks": ranked, "restricted": len(restricted), "notes": notes, "calls_used": budget.used}


def _chunked_repo_queries(base: str, repos: list[str]) -> list[str]:
    """`base` plus as many `repo:` qualifiers as fit in one search query, repeated until every repo is covered."""
    out, cur = [], []
    for r in repos:
        if cur and len(base) + sum(len(x) + 6 for x in cur + [r]) > QUERY_CHARS:
            out.append(base + " " + " ".join(f"repo:{x}" for x in cur))
            cur = []
        cur.append(r)
    if cur:
        out.append(base + " " + " ".join(f"repo:{x}" for x in cur))
    return out


def _rate_limited(err: Exception) -> bool:
    """A secondary rate limit, as opposed to a permission or SSO 403."""
    if not isinstance(err, urllib.error.HTTPError):
        return False
    if err.code == 429 or (err.headers and (err.headers.get("Retry-After") or err.headers.get("X-RateLimit-Remaining") == "0")):
        return True
    try:
        return "rate limit" in (err.read() or b"").decode("utf-8", "replace").lower()
    except (OSError, ValueError):
        return False


def _search(gh, q: str, budget: Budget, notes: list[str], label: str, sort: str = "created", order: str = "desc",
            pages: int = 3) -> list[dict]:
    """One search, up to `pages` pages of 100, newest first by default. A truncated result or an error becomes a
    note naming `label`, never a silent gap."""
    import urllib.parse  # noqa: PLC0415
    items: list[dict] = []
    try:
        for page in range(1, pages + 1):
            budget.spend()
            res = gh.get(f"/search/issues?q={urllib.parse.quote(q)}&sort={sort}&order={order}&per_page=100&page={page}",
                         conditional=False)
            batch = (res or {}).get("items") or [] if isinstance(res, dict) else []
            items += batch
            if isinstance(res, dict) and res.get("incomplete_results"):
                notes.append(f"{label}: GitHub returned incomplete search results")
            if len(batch) < 100:
                break
        else:
            notes.append(f"{label}: more than {pages * 100} matches; the {sort == 'created' and 'newest' or 'most recent'} were read")
    except (urllib.error.URLError, OSError, ValueError) as err:  # timeouts, resets and bad JSON too
        notes.append(f"{label}: skipped, " + ("GitHub's search rate limit was hit, run again in a minute" if _rate_limited(err)
                                               else f"GitHub said {str(err)[:100]}"))
    return items


def _lead_asks(gh, config: dict, login: str, members: set[str] | None, budget: Budget, now_t: datetime,
               board_items: list[dict] | None, add, notes: list[str]) -> None:
    """Asks for a space lead, computed now from the current relationships, so they follow the role, not the person:
    board items whose Lead has left, others' items with no reply yet, and reviews requested from people who have
    left. Each part runs on its own: a failed search costs that part only, with a note. Nothing for someone who
    leads no space."""
    from colab import field_value, repo_key, repo_ref  # noqa: PLC0415
    from colab_policy import space_leads  # noqa: PLC0415
    from colab_threads import is_bot  # noqa: PLC0415
    org = config["org"]["name"]
    led = [s for s in (config.get("spaces") or {}) if login in space_leads(config, s)]
    if not led:
        return
    if members is not None:
        notes.append("leads and reviewers who 'left' are checked against the org's members as your login sees them")
    def spaces_of(full: str) -> list[str]:
        return [s for s in led if repo_key(full, org) in {repo_key(r, org) for r in (config["spaces"][s].get("repos") or [])}]
    def labels_of(it: dict) -> list[str]:
        return [lab["name"] if isinstance(lab, dict) else str(lab) for lab in it.get("labels", [])]

    # Orphaned board items: no search needed, so it always runs.
    if members is not None and board_items:
        for it in board_items:
            c = it.get("content") or {}
            raw = field_value(it, "Lead")
            leads_raw = ", ".join(map(str, raw)) if isinstance(raw, list) else str(raw or "")
            names = [x.strip().strip("[]'\"").lstrip("@").lower() for x in re.split(r"[,\s]+", leads_raw) if x.strip()]
            names = [x for x in names if x and x not in NO_LEAD]
            people_ = [x for x in names if "/" not in x and not is_bot({"login": x})]  # a team or a bot is not a person who left
            status = str(field_value(it, "Status") or "").strip().lower()
            spaces = field_value(it, "Spaces")
            spaces = spaces if isinstance(spaces, list) else [x.strip() for x in str(spaces or "").split(",") if x.strip()]
            gone = [x for x in people_ if x not in members]
            if people_ and len(gone) == len(people_) and status not in ("done", "closed") and set(spaces) & set(led) \
                    and c.get("repository") and c.get("number"):
                add("orphaned", c["repository"], c["number"], c.get("url", ""), c.get("title", ""),
                    [str(x) for x in (it.get("labels") or [])], former=", ".join(gone))

    repos = sorted({repo_ref(r, org) for s in led for r in ((config.get("spaces") or {})[s].get("repos") or [])
                    if "/" not in str(r) or str(r).lower().startswith(f"{org.lower()}/")})
    if not repos:
        return
    bots_cfg = {str(b).lower() for b in (config.get("inbox") or {}).get("bots") or []}

    # First replies waiting. `comments:0` misses items whose only comments are bots' (a known gap, in the docs).
    cutoff = (now_t - timedelta(days=FIRST_RESPONSE_MIN_DAYS)).strftime("%Y-%m-%d")
    for q in _chunked_repo_queries(f"is:open comments:0 -author:{login} created:<={cutoff}", repos):
        for it in _search(gh, q, budget, notes, "first replies"):
            author = str((it.get("user") or {}).get("login") or "").lower()
            if not author or is_bot(it.get("user"), bots_cfg) or int(it.get("comments") or 0) > 0:
                continue  # the search index can lag: trust the item's own comment count
            full = repo_of(it)
            assoc = str(it.get("author_association") or "").upper()
            age = _age(it.get("created_at", ""), now_t) or 0
            if author in {x for s in spaces_of(full) for x in space_leads(config, s)}:
                continue  # a lead's own item in their space
            if "pull_request" not in it and assoc in ("OWNER", "MEMBER", "COLLABORATOR") and age > MEMBER_ISSUE_DAYS:
                continue  # a member's older issue: their backlog, not a request waiting on the lead
            if "pull_request" in it:
                budget.spend()
                try:
                    reviews = gh.get(f"/repos/{full}/pulls/{it['number']}/reviews?per_page=20", conditional=False)
                except (urllib.error.URLError, OSError, ValueError):
                    reviews = None
                if isinstance(reviews, list) and any(
                        str((r.get("user") or {}).get("login") or "").lower() != author and not is_bot(r.get("user"), bots_cfg)
                        for r in reviews):
                    continue  # a person other than the author reviewed it
            first = assoc in ("FIRST_TIME_CONTRIBUTOR", "FIRST_TIMER")
            add("first_response", full, it["number"], it.get("html_url", ""), it.get("title", ""), labels_of(it),
                who=[author], since=it.get("created_at", ""), age_days=age, holds_up=1, first=first, is_pr="pull_request" in it)

    # Reviews requested from people who have left: newest activity first, one cap across all chunks.
    if members is not None:
        recent = (now_t - timedelta(days=90)).strftime("%Y-%m-%d")
        checked, capped = 0, False
        for q in _chunked_repo_queries(f"is:pr is:open updated:>={recent}", repos):
            if capped:
                break
            for it in _search(gh, q, budget, notes, "reviews asked of former members", sort="updated", pages=1):
                if checked >= REROUTE_CHECKS:
                    capped = True
                    notes.append(f"reviews asked of former members were checked on the {REROUTE_CHECKS} most recently updated PRs")
                    break
                checked += 1
                full = repo_of(it)
                budget.spend()
                try:
                    rr = gh.get(f"/repos/{full}/pulls/{it['number']}/requested_reviewers", conditional=False)
                except (urllib.error.URLError, OSError, ValueError):
                    continue
                gone = sorted({str(u.get("login") or "").lower() for u in (rr or {}).get("users") or []} - members) \
                    if isinstance(rr, dict) else []
                if gone:
                    author = str((it.get("user") or {}).get("login") or "").lower()
                    suggested = sorted({x for s in spaces_of(full) for x in space_leads(config, s)} - {author})
                    add("reroute", full, it["number"], it.get("html_url", ""), it.get("title", ""), labels_of(it),
                        who=[author], since=it.get("updated_at", ""), age_days=_age(it.get("updated_at", ""), now_t),
                        holds_up=1, requested=gone, suggested=suggested, is_pr=True)


def _knowledge_asks(gh, config: dict, login: str, members: set[str] | None, now_t: datetime, asks: dict, notes: list[str]) -> None:
    """Surfaced knowledge waiting for reviews that this person is asked to look at (`colab_knowledge.reviewers_for`:
    the space's leads and curator, else the group leads; never the finder or poster) and hasn't reviewed."""
    import colab_knowledge as kn  # noqa: PLC0415
    if members is None:
        return
    from colab_policy import space_leads  # noqa: PLC0415
    waiting = []
    # The lab's knowledge discussions, and each project repo whose space this person leads.
    led = [s for s in (config.get("spaces") or {}) if login in space_leads(config, s)]
    for sp in [None] + [s for s in led if kn.home_repo(gh, config, s).get("repo")]:
        try:
            waiting += [{**w, "space_repo": sp} for w in kn.waiting_knowledge(gh, config, members, now_t, space=sp)]
        except Exception as err:  # noqa: BLE001  one bad post or repo must not end unblock
            if "Categories > New" not in str(err):  # no knowledge category yet: nothing to review
                notes.append(f"knowledge reviews{f' in {sp}' if sp else ''} were not checked: {str(err)[:120]}")
    for w in waiting:
        if login not in w["ask"]:
            continue
        where = f"{w['space_repo']} " if w.get("space_repo") else ""
        asks[f"knowledge:{where}{w['number']}"] = {
            "kind": "knowledge_review", "item": f"{where}knowledge #{w['number']}", "url": w["url"],
            "tier": "restricted" if w.get("space_repo") else "lab",
            "summary": w["statement"] or "(restricted: open the link to read it)", "who": sorted(set(w["blocks"])), "since": w["since"], "age_days": w["age_days"],
            "holds_up": len(w["blocks"]), "untrusted": False, "finder": w["finder"], "asked_because": w["why"]}


def unblock_lines(view: dict, limit: int = 25) -> list[str]:
    """A short ranked list for a person: who waits, since when, what they need, the suggestion, the link."""
    labels = {"stack": "PRs from the same people waiting on you", "review_requested": "review requested", "decisions": "decisions for you", "depended_on": "others depend on it",
              "blocked": "Blocked, you lead it", "proposed": "Proposed, waiting for a steward", "your_move": "your move",
              "unassigned_repo": "repo in no space", "first_response": "waiting for a first reply",
              "reroute": "review asked of someone who left", "knowledge_review": "knowledge waiting for your review",
              "interaction": "a part's lead waits on you (Blocks: you)", "orphaned": "Lead has left", "formal_review": "comments but no formal review"}
    lines = []
    for i, a in enumerate(view["asks"][:limit], 1):
        who = f" — {', '.join(a['who'])} waiting" if a["who"] else ""
        if a.get("blocks"):
            who += f" (blocks {', '.join('@' + b for b in a['blocks'])})"
        age = f", {a['age_days']:.0f} days" if a.get("age_days") is not None else ""
        label = labels.get(a["kind"], a["kind"])
        if a["kind"] == "stack" and a.get("stacked"):
            label = f"a stack of {len(a.get('items') or [])} PRs waiting on you (base order: {', '.join(a.get('items') or [])})"
        lines.append(f"{i}. {a['item']}: {label}{who}{age}. Suggest: {a['suggestion']}. {a['url']}")
    if len(view["asks"]) > limit:
        lines.append(f"... and {len(view['asks']) - limit} more")
    if view["restricted"]:
        lines.append(f"{view['restricted']} restricted items also wait on you (counts only: open them where restricted work runs)")
    lines += [f"Note: {n}" for n in dict.fromkeys(view["notes"])]  # the same note once
    return lines or ["Nothing is waiting on you."]
