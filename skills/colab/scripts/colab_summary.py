"""One summariser for what changed, shared by `inbox` and the nightly digest (sensein/lab-colab#54), so the two
always agree: noise is hidden by the same rules, and events collapse the same way, by space, then repo, then item,
with counts. Restricted events are counts only.
"""
from __future__ import annotations

import re
from collections import Counter, defaultdict

# Accounts whose activity is churn by default (also anything GitHub marks as a bot, or ending in [bot]).
DEFAULT_BOTS = {"dependabot", "dependabot[bot]", "regro-cf-autotick-bot", "renovate", "renovate[bot]", "github-actions",
                "github-actions[bot]", "pre-commit-ci", "pre-commit-ci[bot]", "codecov", "codecov[bot]", "allcontributors",
                "allcontributors[bot]", "claude[bot]"}
CI_TITLE = re.compile(r"(?i)^\s*(\[pre-commit\.ci\]|chore\(deps|build\(deps|bump |update dependency|\[bot\]|ci:)")


def bot_logins(config: dict) -> set[str]:
    return DEFAULT_BOTS | {str(b).lower() for b in ((config.get("inbox") or {}).get("bots") or [])}


def noise_reason(e: dict, login: str, bots: set[str]) -> str | None:
    """Why an event is hidden by default, or None: a bot's, the caller's own, or CI/dependency churn."""
    actor = str(e.get("actor") or "").lower()
    if actor and (actor in bots or actor.endswith("[bot]")):
        return "bots"
    if actor and actor == login.lower() and e.get("transition") in ("opened", "published"):  # actor is the item's author
        return "yours"
    if e.get("tier") != "restricted" and CI_TITLE.match(str(e.get("summary") or "").strip('"')):
        return "ci"
    return None


def _space_of(e: dict) -> str:
    for t in e.get("topics") or []:
        if str(t).startswith("space:"):
            return t.split(":", 1)[1]
    sp = e.get("spaces") or []
    return sp[0] if sp else "other"


def _item_key(e: dict) -> str:
    m = re.match(r"^(.*?:(?:issue|pull_request|discussion|release):[^:]+)", str(e.get("id") or ""))
    return m.group(1) if m else str(e.get("source") or e.get("id"))


def _stack_of(e: dict, stacks: dict | None) -> dict | None:
    if not stacks or e.get("kind") != "pull_request":
        return None
    parts = str(e.get("id") or "").split(":")
    num = next((parts[i + 1] for i, x in enumerate(parts[:-1]) if x == "pull_request"), None)
    return stacks.get(f"{str(e.get('repo') or '').lower()}#{num}") if num else None


def collapse(events: list[dict], login: str, bots: set[str], show_all: bool = False, stacks: dict | None = None) -> dict:
    """{"spaces": [{space, total, repos: [{repo, total, counts, items: [...]}]}], "hidden": {reason: n},
    "restricted": n}. Items keep their transitions together (opened and closed in the window is one line). With
    `stacks` ({"repo#n": stack} for PR pieces, from colab_threads.tag_stacks), a stack's pieces are one line: the
    stack, with its pieces counted, never its separate PRs."""
    hidden: Counter = Counter()
    restricted = 0
    by_space: dict[str, dict[str, dict[str, dict]]] = defaultdict(lambda: defaultdict(dict))
    for e in events:
        why = None if show_all else noise_reason(e, login, bots)
        if why:
            hidden[why] += 1
            continue
        if e.get("tier") == "restricted":
            restricted += 1  # counts only: no repo, title, author or link
            continue
        space, repo, key = _space_of(e), str(e.get("repo") or ""), _item_key(e)
        st = _stack_of(e, stacks)
        if st:
            from colab_stack import stack_label  # noqa: PLC0415
            key = f"stack:{st['key']}"
        it = by_space[space][repo].setdefault(key, {"kind": "stack" if st else e.get("kind"),
                                                    "summary": stack_label(st) if st else (e.get("summary") or ""),
                                                    "url": (st.get("goal_url") or (st.get("urls") or [""])[0]) if st else (e.get("source") or ""),
                                                    "transitions": [], "people": set(), "comments": 0, "at": "",
                                                    "untrusted": False, **({"stack": st["key"]} if st else {})})
        it["transitions"].append(e.get("transition"))
        it["people"] |= set(e.get("authors") or ([e["actor"]] if e.get("actor") else []))
        it["comments"] += int(e.get("count") or 0) if e.get("transition") in ("commented", "reviewed") else 0
        it["at"] = max(it["at"], str(e.get("at") or ""))
        it["untrusted"] = it["untrusted"] or bool(e.get("untrusted"))
    spaces = []
    for space, repos in by_space.items():
        rlist = []
        for repo, items in repos.items():
            counts = Counter(t for it in items.values() for t in it["transitions"])
            ordered = sorted(items.values(), key=lambda i: (i["comments"], len(i["people"]), i["at"]), reverse=True)
            rlist.append({"repo": repo, "total": len(items), "counts": dict(counts), "items": ordered})
        rlist.sort(key=lambda r: -r["total"])
        spaces.append({"space": space, "total": sum(r["total"] for r in rlist), "repos": rlist})
    spaces.sort(key=lambda s: -s["total"])
    return {"spaces": spaces, "hidden": dict(hidden), "restricted": restricted}


def _counts_text(counts: dict) -> str:
    order = ("opened", "closed", "commented", "reviewed", "published")
    return ", ".join(f"{counts[k]} {k}" for k in order if counts.get(k))


def safe_title(text, untrusted: bool = False, room: int = 90) -> str:
    """A title fit to post: cut first, then @mentions, #refs and Markdown neutralised so nothing pings, links or
    renders; outside contributions are marked."""
    t = str(text or "").strip().strip('"')[:room]
    t = t.replace("@", "@\u200b").replace("#", "#\u200b")
    t = re.sub(r"([\\`*_\[\]()<>!|~])", r"\\\1", t)
    return ("(outside) " if untrusted else "") + t


def shown(summary: dict, max_spaces: int = 8, items_per_space: int = 2) -> list[dict]:
    """Exactly the items `lines` prints: each space's top items, conversations first."""
    out = []
    for s in summary["spaces"][:max_spaces]:
        tops = sorted((it for r in s["repos"] for it in r["items"]), key=lambda i: (i["comments"], len(i["people"]), i["at"]), reverse=True)
        out += tops[:items_per_space]
    return out


def lines(summary: dict, max_spaces: int = 8, items_per_space: int = 2, quote=None) -> list[str]:
    """About one screen: a line per space with counts, its busiest repos, and its top items (conversations first)."""
    out = []
    for s in summary["spaces"][:max_spaces]:
        repos = ", ".join(f"{r['repo']} ({r['total']})" for r in s["repos"][:3]) + ("" if len(s["repos"]) <= 3 else f", +{len(s['repos']) - 3} more")
        out.append(f"- **{s['space']}**: {s['total']} item{'s' if s['total'] != 1 else ''} in {repos}")
        for it in shown({"spaces": [s]}, 1, items_per_space):
            what = "+".join(dict.fromkeys(it["transitions"]))
            talk = f", {it['comments']} comments" if it["comments"] else ""
            title = quote(it["summary"]) if quote else safe_title(it["summary"], it["untrusted"])
            out.append(f"  - {title} ({what}{talk}) {it['url']}")
    if len(summary["spaces"]) > max_spaces:
        rest = summary["spaces"][max_spaces:]
        out.append(f"- and {sum(s['total'] for s in rest)} items in {len(rest)} more spaces (`--space <name>` to see one)")
    if summary["restricted"]:
        out.append(f"- plus {summary['restricted']} in restricted repos (counts only)")
    if summary["hidden"]:
        h = summary["hidden"]
        out.append("- hidden: " + ", ".join(f"{n} {k}" for k, n in sorted(h.items())) + " (`--all` shows them)")
    return out or ["- nothing new"]
