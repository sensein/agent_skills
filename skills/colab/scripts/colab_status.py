"""Status from GitHub state, and the triage list (sensein/lab-colab, 2026-12-01).

The Project's Status is a field the lab owns, so it is set here even on items from other orgs' repos (their content
stays read-only). Rules:
- an item with an empty Status that closed as completed, or a merged PR, becomes Done; one closed as not planned or a
  duplicate becomes Dropped; a closed PR that wasn't merged, and anything with a Status, is left alone;
- what sync set is recorded in the member's own state, so a reopened item whose Status sync set (Done or Dropped) is
  cleared again, and a Status a person set is never touched;
- an ordinary sync only acts on items that closed after its watermark (set on its first run), so the history waits for
  an explicit, approved `sync --backfill-status` (a dry run first);
- open items with no Status are "needs triage", split by how long they have been on the board (`[sync]
  triage_stale_days`, default 30). They are never set to Proposed automatically.
"""
from __future__ import annotations

import time
from datetime import datetime, timezone

Q_BOARD = ("query($org: String!, $n: Int!, $after: String) { organization(login: $org) { projectV2(number: $n) { id "
           "items(first: 100, after: $after) { pageInfo { hasNextPage endCursor } nodes { id createdAt isArchived "
           "status: fieldValueByName(name: \"Status\") { ... on ProjectV2ItemFieldSingleSelectValue { name } } "
           "content { __typename "
           "... on Issue { number state stateReason createdAt closedAt repository { nameWithOwner isPrivate } } "
           "... on PullRequest { number state merged createdAt closedAt mergedAt repository { nameWithOwner isPrivate } } "
           "} } } } } }")
Q_STATUS_FIELD = ("query($org: String!, $n: Int!) { organization(login: $org) { projectV2(number: $n) { "
                  "status: field(name: \"Status\") { ... on ProjectV2SingleSelectField { id options { id name } } } } } }")
M_SELECT = ("mutation($project: ID!, $item: ID!, $field: ID!, $option: String!) { updateProjectV2ItemFieldValue("
            "input: {projectId: $project, itemId: $item, fieldId: $field, value: {singleSelectOptionId: $option}}) "
            "{ projectV2Item { id } } }")
Q_ITEM_STATUS = ("query($id: ID!) { node(id: $id) { ... on ProjectV2Item { "
                 "status: fieldValueByName(name: \"Status\") { ... on ProjectV2ItemFieldSingleSelectValue { name } } } } }")
M_CLEAR = ("mutation($project: ID!, $item: ID!, $field: ID!) { clearProjectV2ItemFieldValue("
           "input: {projectId: $project, itemId: $item, fieldId: $field}) { projectV2Item { id } } }")
STALE_DAYS = 30
PAGES = 20


def _age(at: str, now_t: datetime) -> float | None:
    try:
        return round((now_t - datetime.fromisoformat(str(at).replace("Z", "+00:00"))).total_seconds() / 86400, 1)
    except ValueError:
        return None


def read_board(gh, org: str, number: int, budget=None) -> tuple[str | None, list[dict]]:
    """(project id, items), each {item, ref, public, open, outcome, closed_at, on_board_since, status}. `outcome` is
    "Done" (closed as completed, or merged), "Dropped" (not planned, duplicate) or None. Draft notes and archived items
    (past the board window) are skipped."""
    project, items, after = None, [], None
    for _ in range(PAGES):
        if budget is not None:
            budget.spend()
        node = ((gh.graphql(Q_BOARD, {"org": org, "n": number, "after": after}) or {}).get("organization") or {}).get("projectV2") or {}
        project = project or node.get("id")
        block = node.get("items") or {}
        for it in block.get("nodes") or []:
            c = it.get("content") or {}
            if c.get("__typename") not in ("Issue", "PullRequest") or it.get("isArchived"):
                continue
            repo = (c.get("repository") or {})
            state = str(c.get("state") or "").upper()
            if c["__typename"] == "PullRequest":
                outcome = "Done" if c.get("merged") else None
                closed_at = c.get("mergedAt") or c.get("closedAt") or ""
            else:
                reason = str(c.get("stateReason") or "").upper()
                outcome = {"COMPLETED": "Done", "NOT_PLANNED": "Dropped", "DUPLICATE": "Dropped"}.get(reason) if state == "CLOSED" else None
                closed_at = c.get("closedAt") or ""
            items.append({"item": it.get("id"), "ref": f"{repo.get('nameWithOwner')}#{c.get('number')}",
                          "public": repo.get("isPrivate") is False, "open": state == "OPEN", "outcome": outcome,
                          "closed_at": closed_at, "on_board_since": it.get("createdAt") or c.get("createdAt") or "",
                          "status": str(((it.get("status") or {}).get("name")) or "")})
        info = block.get("pageInfo") or {}
        if not info.get("hasNextPage"):
            return project, items
        after = info.get("endCursor")
    raise ValueError(f"more than {PAGES * 100} board items; nothing was decided on a partial read")


def status_field(gh, org: str, number: int) -> tuple[str | None, dict[str, str]]:
    f = ((((gh.graphql(Q_STATUS_FIELD, {"org": org, "n": number}) or {}).get("organization") or {}).get("projectV2") or {})
         .get("status") or {})
    return f.get("id"), {o["name"]: o["id"] for o in f.get("options") or []}


def prune(items: list[dict], state: dict) -> None:
    """Forget what sync set on items that no longer carry it: a person has changed that Status since."""
    record = state.get("status_set") or {}
    for it in items:
        if it["item"] in record and it["status"] != record[it["item"]]:
            record.pop(it["item"], None)


def decide(items: list[dict], state: dict, backfill: bool = False) -> list[dict]:
    """The Status changes to make: set Done/Dropped on empty-Status items that closed (after the watermark, or any with
    `backfill`), and clear a Done/Dropped that sync set on an item that is open again."""
    record = state.get("status_set") or {}
    mark = state.get("status_watermark") or ""
    out = []
    for it in items:
        mine = record.get(it["item"])
        if it["open"]:
            if mine and it["status"] == mine and mine in ("Done", "Dropped"):
                out.append({**it, "to": None, "why": f"reopened; sync had set {mine}"})
            continue
        if it["status"] or not it["outcome"]:
            continue  # a person's Status is never touched; a closed PR that wasn't merged stays as it is
        if not backfill and (not mark or it["closed_at"] <= mark):
            continue  # history waits for the approved backfill
        out.append({**it, "to": it["outcome"], "why": "closed as completed or merged" if it["outcome"] == "Done"
                    else "closed as not planned or a duplicate"})
    return out


def apply(gh, project: str, field: str, options: dict[str, str], changes: list[dict], state: dict, budget=None,
          pace: float = 0.0) -> dict:
    """Make the changes, recording each Status sync set (and forgetting it when cleared). Idempotent: an item already
    carrying the value is skipped by `decide` on the next run. One write per `pace` seconds."""
    from colab_sync import DetailBudget  # noqa: PLC0415
    record = state.setdefault("status_set", {})
    done, failed, skipped = [], [], []
    for ch in changes:
        try:
            if budget is not None:
                budget.spend(2)
            # Re-read just before writing: a person may have set a Status since the board was read.
            now = (((gh.graphql(Q_ITEM_STATUS, {"id": ch["item"]}) or {}).get("node") or {}).get("status") or {}).get("name") or ""
            if now != ch["status"]:
                record.pop(ch["item"], None)
                skipped.append(ch["ref"])
                continue
        except DetailBudget:
            return {"changed": done, "failed": failed, "skipped": skipped,
                    "note": f"the call budget ran out after {len(done)} of {len(changes)}; run it again for the rest"}
        except Exception as err:  # noqa: BLE001
            failed.append({"ref": ch["ref"], "error": str(err)[:120]})
            continue
        try:
            if ch["to"] is None:
                gh.graphql(M_CLEAR, {"project": project, "item": ch["item"], "field": field})
                record.pop(ch["item"], None)
            else:
                if ch["to"] not in options:
                    failed.append({"ref": ch["ref"], "error": f"the Status field has no {ch['to']!r} option"})
                    continue
                gh.graphql(M_SELECT, {"project": project, "item": ch["item"], "field": field, "option": options[ch["to"]]})
                record[ch["item"]] = ch["to"]
            done.append(ch["ref"])
        except Exception as err:  # noqa: BLE001  one failed write doesn't stop the rest
            failed.append({"ref": ch["ref"], "error": str(err)[:120]})
        if pace:
            time.sleep(pace)
    return {"changed": done, "failed": failed, "skipped": skipped}


def summary(changes: list[dict]) -> dict:
    """Counts and refs only (never titles): what a dry run prints."""
    by = {}
    for ch in changes:
        key = "clear" if ch["to"] is None else ch["to"]
        by.setdefault(key, []).append(ch["ref"])
    return {"counts": {k: len(v) for k, v in by.items()}, "refs": by}


def triage(items: list[dict], now_t: datetime | None = None, stale_days: int = STALE_DAYS) -> dict:
    """Open items with no Status, oldest first, split at `stale_days` on the board: {"fresh", "stale"}, each
    [{ref, age_days, public}]."""
    now_t = now_t or datetime.now(timezone.utc)
    rows = [{"ref": it["ref"], "age_days": _age(it["on_board_since"], now_t), "public": it["public"]}
            for it in items if it["open"] and not it["status"]]
    rows.sort(key=lambda r: -(r["age_days"] or 0))
    return {"fresh": [r for r in rows if (r["age_days"] or 0) < stale_days],
            "stale": [r for r in rows if (r["age_days"] or 0) >= stale_days], "stale_days": stale_days}


def triage_lines(t: dict, oldest: int = 3) -> list[str]:
    """Counts plus the oldest few, as refs (no titles: refs only for non-public items, and short for public ones)."""
    def show(rows):
        return ", ".join(f"{r['ref']} ({int(r['age_days'] or 0)}d)" for r in rows[:oldest])
    out = []
    if t["stale"]:
        out.append(f"- Needs triage, {t['stale_days']}+ days on the board: {len(t['stale'])} (oldest: {show(t['stale'])})")
    if t["fresh"]:
        out.append(f"- Needs triage (under {t['stale_days']} days): {len(t['fresh'])} (oldest: {show(t['fresh'])})")
    return out or ["- Needs triage: none"]


def stale_days(config: dict) -> int:
    try:
        return int(((config.get("sync") or {}).get("triage_stale_days")) or STALE_DAYS)
    except (TypeError, ValueError):
        return STALE_DAYS
