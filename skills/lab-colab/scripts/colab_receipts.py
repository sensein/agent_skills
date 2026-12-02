"""Seen receipts and space freshness (sensein/lab-colab#55).

GitHub records no views, so lab-colab keeps its own receipts: a record that a person, or an agent acting for a
person, was shown an item through lab-colab. A receipt means "shown through lab-colab", not "read"; no receipt means
"not seen through lab-colab", not "not seen".

- Receipts live in the caller's own local state (who: the login, or `agent:<name>` acting for it; when). Never any
  item text, only the item's ref.
- `sync` writes them to the board as two Project fields: "Last seen" (a date) and "Seen by" (logins only, the last
  few). Writes are idempotent: an item already carrying that date and login is skipped.
- Space freshness, for `brief --org` and the digest: each steward's last receipt in their space, items updated
  recently with no receipt since ("unseen work"), stale spaces (no steward receipt for `[sync] stale_space_days`),
  lopsided ones (several stewards, only one looking), and "not covered" for spaces of other orgs' repos only.
- A stale or lopsided space becomes a proposal for the triage space's stewards to accept; agents never edit
  `[spaces]`.
"""
from __future__ import annotations

import os
import time
from datetime import datetime, timedelta, timezone

SEEN_BY_KEEP = 5
STALE_SPACE_DAYS, UNSEEN_DAYS = 60, 7
LIMIT = "A receipt means shown through lab-colab, not read; no receipt means not seen through lab-colab."
FIELD_NAMES = ("Last seen", "Seen by")
Q_FIELDS = ("query($org: String!, $n: Int!) { organization(login: $org) { projectV2(number: $n) { id "
            "lastSeen: field(name: \"Last seen\") { ... on ProjectV2FieldCommon { id } } "
            "seenBy: field(name: \"Seen by\") { ... on ProjectV2FieldCommon { id } } } } }")
Q_BOARD = ("query($org: String!, $n: Int!, $after: String) { organization(login: $org) { projectV2(number: $n) { id "
           "items(first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { id "
           "lastSeen: fieldValueByName(name: \"Last seen\") { ... on ProjectV2ItemFieldDateValue { date } } "
           "seenBy: fieldValueByName(name: \"Seen by\") { ... on ProjectV2ItemFieldTextValue { text } } "
           "content { __typename "
           "... on Issue { number updatedAt repository { nameWithOwner isPrivate } } "
           "... on PullRequest { number updatedAt repository { nameWithOwner isPrivate } } } } } } } }")
M_DATE = ("mutation($project: ID!, $item: ID!, $field: ID!, $date: Date!) { updateProjectV2ItemFieldValue("
          "input: {projectId: $project, itemId: $item, fieldId: $field, value: {date: $date}}) { projectV2Item { id } } }")
M_TEXT = ("mutation($project: ID!, $item: ID!, $field: ID!, $text: String!) { updateProjectV2ItemFieldValue("
          "input: {projectId: $project, itemId: $item, fieldId: $field, value: {text: $text}}) { projectV2Item { id } } }")
M_REACT = "mutation($id: ID!) { addReaction(input: {subjectId: $id, content: EYES}) { reaction { content } } }"


def thresholds(config: dict) -> tuple[int, int]:
    s = config.get("sync") or {}
    try:
        return int(s.get("stale_space_days") or STALE_SPACE_DAYS), int(s.get("unseen_days") or UNSEEN_DAYS)
    except (TypeError, ValueError):
        return STALE_SPACE_DAYS, UNSEEN_DAYS


def who(login: str, env=None) -> str:
    """The caller, or `agent:<name>` when an agent shows it for them (COLAB_AGENT_NAME, else Claude Code's CLAUDECODE)."""
    env = env if env is not None else os.environ
    name = env.get("COLAB_AGENT_NAME") or ("claude-code" if env.get("CLAUDECODE") else "")
    return f"agent:{name}" if name else login.lower()


def normal_ref(ref: str, org: str) -> str | None:
    """owner/repo#n (lower case), from owner/repo#n, repo#n (in the org) or a GitHub URL."""
    import re  # noqa: PLC0415
    m = re.search(r"(?:github\.com/)?(?:(?P<o>[A-Za-z0-9_.-]+)/)?(?P<r>[A-Za-z0-9_.-]+)(?:#|/(?:issues|pull)/)(?P<n>\d+)\b",
                  str(ref or ""))
    if not m:
        return None
    return f"{(m.group('o') or org)}/{m.group('r')}#{m.group('n')}".lower()


def record(sync, config: dict, login: str, refs, now_t: datetime | None = None, env=None) -> int:
    """Record that `login` (or its agent) was shown these items. Refs only; returns how many were recorded."""
    now_t = now_t or datetime.now(timezone.utc)
    org = config["org"]["name"]
    path = sync.state_path("receipts", org, login.lower())
    state = sync.load_state(path)
    seen = state.setdefault("seen", {})
    by, stamp, n = who(login, env), now_t.strftime("%Y-%m-%dT%H:%M:%SZ"), 0
    for ref in refs:
        key = normal_ref(ref, org)
        if not key:
            continue
        seen[key] = {"at": stamp, "by": by, "for": login.lower()}
        n += 1
    if n:
        sync.save_state(path, state)
    return n


def read_board(gh, org: str, number: int, budget=None, pages: int = 20) -> tuple[str | None, list[dict]]:
    project, out, after = None, [], None
    for _ in range(pages):
        if budget is not None:
            budget.spend()
        node = ((gh.graphql(Q_BOARD, {"org": org, "n": number, "after": after}) or {}).get("organization") or {}).get("projectV2") or {}
        project = project or node.get("id")
        block = node.get("items") or {}
        for it in block.get("nodes") or []:
            c = it.get("content") or {}
            if c.get("__typename") not in ("Issue", "PullRequest"):
                continue
            repo = c.get("repository") or {}
            out.append({"item": it["id"], "ref": f"{repo.get('nameWithOwner')}#{c.get('number')}".lower(),
                        "repo": str(repo.get("nameWithOwner") or "").lower(), "public": repo.get("isPrivate") is False,
                        "updated_at": c.get("updatedAt") or "", "last_seen": ((it.get("lastSeen") or {}).get("date")) or "",
                        "seen_by": [x for x in str((it.get("seenBy") or {}).get("text") or "").replace(",", " ").split() if x]})
        info = block.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return project, out
        after = info.get("endCursor")
    raise ValueError(f"more than {pages * 100} board items; receipts were not written")


def write_to_board(sync, gh, config: dict, login: str, budget=None, pace: float = 0.0, dry_run: bool = False) -> dict:
    """Write this member's receipts to the board's Last seen and Seen by fields: logins only (an agent's receipt
    is written as the login it acted for), the last SEEN_BY_KEEP. Idempotent: an item already showing that date with
    that login is skipped. Receipts for items not on the board stay local."""
    org, number = config["org"]["name"], int(config["org"].get("project_number") or 0)
    path = sync.state_path("receipts", org, login.lower())
    state = sync.load_state(path)
    seen = state.get("seen") or {}
    if not number or not seen:
        return {"written": 0}
    f = ((gh.graphql(Q_FIELDS, {"org": org, "n": number}) or {}).get("organization") or {}).get("projectV2") or {}
    last_id, by_id = (f.get("lastSeen") or {}).get("id"), (f.get("seenBy") or {}).get("id")
    if not (last_id and by_id):
        return {"written": 0, "note": "the Project has no Last seen / Seen by fields yet (`plan` adds them)"}
    project, items = read_board(gh, org, number, budget)
    on_board = {it["ref"]: it for it in items}
    written, skipped = [], 0
    for ref, rc in sorted(seen.items(), key=lambda kv: kv[1]["at"]):
        it = on_board.get(ref)
        if not it:
            continue
        date = rc["at"][:10]
        person = str(rc.get("for") or login).lower()
        names = [x for x in it["seen_by"] if x.lower() != person] + [person]
        names = names[-SEEN_BY_KEEP:]
        if it["last_seen"] >= date and person in [x.lower() for x in it["seen_by"]]:
            skipped += 1
            continue
        if dry_run:
            written.append(ref)
            continue
        if budget is not None:
            budget.spend(2)
        if it["last_seen"] < date:
            gh.graphql(M_DATE, {"project": project, "item": it["item"], "field": last_id, "date": date})
        gh.graphql(M_TEXT, {"project": project, "item": it["item"], "field": by_id, "text": " ".join(names)})
        it["last_seen"], it["seen_by"] = max(it["last_seen"], date), names
        written.append(ref)
        if pace:
            time.sleep(pace)
    return {"written": len(written), "already": skipped, "refs": written if dry_run else []}


def react_eyes(gh, node_id: str) -> bool:
    """A visible, attributable receipt on GitHub itself (optional: `[sync] seen_reaction = true`)."""
    try:
        gh.graphql(M_REACT, {"id": node_id})
        return True
    except Exception:  # noqa: BLE001
        return False


def freshness(config: dict, items: list[dict], now_t: datetime | None = None, active_repos: dict | None = None) -> dict:
    """Per space: stewards with their last receipt there, unseen work (items updated in the last 30 days with no
    receipt since the update), stale (no steward receipt within stale_space_days), lopsided (several stewards, only
    one looking), and not covered (only other orgs' repos). `active_repos`: {repo key: updates} from the brief."""
    from colab import is_external, repo_key, repo_spaces  # noqa: PLC0415
    from colab_policy import space_leads  # noqa: PLC0415
    now_t = now_t or datetime.now(timezone.utc)
    stale_days, _ = thresholds(config)
    org = config["org"]["name"]
    member_of = repo_spaces(config)
    recent = (now_t - timedelta(days=30)).strftime("%Y-%m-%d")
    stale_cut = (now_t - timedelta(days=stale_days)).strftime("%Y-%m-%d")
    first = min([it["last_seen"] for it in items if it["last_seen"]] or [""])
    judged = bool(first) and first <= stale_cut  # receipts must have been kept for a whole window before "stale" means anything
    out = {"_judged": judged, "_since": first}
    for space, spec in (config.get("spaces") or {}).items():
        repos = [repo_key(str(r), org) for r in spec.get("repos") or []]
        stewards = space_leads(config, space)
        if repos and all(is_external(r) for r in repos):
            out[space] = {"not_covered": True, "stewards": stewards}
            continue
        mine = [it for it in items if space in member_of.get(repo_key(it["repo"], org), [])]
        last = {s: max([it["last_seen"] for it in mine if s in [x.lower() for x in it["seen_by"]]] or [""]) for s in stewards}
        unseen = [it for it in mine if it["updated_at"][:10] >= recent and it["last_seen"] < it["updated_at"][:10]]
        looking = [s for s, d in last.items() if d and d >= stale_cut]
        out[space] = {"stewards": stewards, "last_receipt": last, "unseen": len(unseen),
                      "unseen_refs": [it["ref"] for it in unseen if it["public"]][:3],
                      "active_repos": sorted(r for r in repos if (active_repos or {}).get(r)),
                      "stale": judged and not looking, "lopsided": judged and len(stewards) >= 2 and len(looking) == 1}
    out["_no_space_active"] = sorted(r for r, n in (active_repos or {}).items() if n and r not in member_of)
    return out


def freshness_lines(f: dict) -> list[str]:
    lines = [LIMIT]
    if not f.get("_judged"):
        lines.append(f"Receipts are too new to judge stale spaces yet (first receipt: {f.get('_since') or 'none'}).")
    for space, row in sorted((k, v) for k, v in f.items() if not k.startswith("_")):
        if row.get("not_covered"):
            lines.append(f"- {space}: not covered (its repos are in other orgs)")
            continue
        last = ", ".join(f"{s} {d or 'never'}" for s, d in row["last_receipt"].items()) or "no stewards"
        flags = ", ".join(x for x, on in (("stale space", row["stale"]), ("lopsided", row["lopsided"])) if on)
        lines.append(f"- {space}: last steward receipt {last}; {row['unseen']} unseen updated items"
                     + (f"; {flags}" if flags else "") + (f"; active repos: {', '.join(row['active_repos'])}" if row["active_repos"] else ""))
    if f.get("_no_space_active"):
        lines.append(f"- active repos in no space: {', '.join(f['_no_space_active'])}")
    return lines


PROPOSAL_MARK = "<!-- colab-space-proposal space={space} -->"


def proposals(gh, config: dict, f: dict, login: str, post: bool = False) -> list[dict]:
    """One proposal issue per stale or lopsided space, in the meta repo, for the triage space's stewards to accept
    (reassign a steward, merge, retire, add repos). Never edits [spaces]. One open proposal per space."""
    from colab import item_stewards  # noqa: PLC0415
    org, meta = config["org"]["name"], config["org"]["meta_repo"]
    triage = (config.get("org") or {}).get("triage_space") or "lab-infra"
    leads = [s for s in item_stewards(config, [triage]) if s != login.lower()]
    todo = [(s, r) for s, r in f.items() if not s.startswith("_") and not r.get("not_covered") and (r["stale"] or r["lopsided"])]
    out = []
    if not todo:
        return out
    open_bodies = [str(i.get("body") or "") for i in (gh.get(f"/repos/{org}/{meta}/issues?state=open&per_page=100", conditional=False) or [])
                   if isinstance(i, dict)]
    rid = ((gh.graphql("query($o: String!, $n: String!) { repository(owner: $o, name: $n) { id } }", {"o": org, "n": meta}) or {})
           .get("repository") or {}).get("id")
    for space, row in todo:
        mark = PROPOSAL_MARK.format(space=space)
        if any(mark in b for b in open_bodies):
            continue
        why = "no steward receipt for a while (stale space)" if row["stale"] else "only one steward is looking (lopsided)"
        body = (f"{' '.join('@' + x for x in leads)}: the **{space}** space has {why}; {row['unseen']} items were updated "
                f"recently with no receipt since. Proposed, for the {triage} stewards to accept or decline: reassign or add "
                "a steward, merge it with another space, retire it, or add repos. Nothing changes in `[spaces]` until someone "
                f"edits the config by PR.\n\n{LIMIT}\n\n{mark}")
        item = {"space": space, "why": why}
        if post and rid:
            made = gh.graphql("""mutation($repo: ID!, $title: String!, $body: String!) { createIssue(input: {repositoryId: $repo,
              title: $title, body: $body}) { issue { number url } } }""",
                              {"repo": rid, "title": f"Space {space}: {why}", "body": body}) or {}
            item["url"] = ((made.get("createIssue") or {}).get("issue") or {}).get("url")
        out.append(item)
    return out
