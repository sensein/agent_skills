#!/usr/bin/env python3
"""Entity layer: a per-paper entity-type inventory, verified mentions, resolved entities, groundings
and links to the flow records.

    python scripts/entities.py plan WORK    [--chat M]          # type inventory  -> entities/types.json
    python scripts/entities.py extract WORK  --chat M           # mentions        -> entities/mentions.json
    python scripts/entities.py ground WORK  [--decider D] [--chat M] [--offline]
                                                                # verify, resolve, ground, link -> checks/entities.json
    python scripts/entities.py run WORK      --chat M [--decider D]   # plan + extract + ground
    python scripts/entities.py report WORK                      # entities section as Markdown (stdout)

Models are part of the step, behind scripts/entity_models.py: a constrained-JSON chat model proposes
the type inventory and extracts mentions; a decision model (SystemOne-style, via orcd-llm) accepts or
rejects ontology/registry candidates and checks type assignments, escalating to the chat model when
unsure. Without models the host agent does the same work by following prompts/extract_entities.md:
`plan` writes the seed list to confirm, `ground` writes entities/decision_requests.json for the
agent to answer in entities/decisions.json. Model names come from flags or PAPERKG_ENTITY_CHAT /
PAPERKG_ENTITY_DECIDER; none is written in code.

Deterministic tools do everything that can be checked: a mention's text must occur in the block it
cites (block id + character offsets, exact or after pkg-norm-v1), a proposed type's justification
quote must verify, ontology lookups and index searches go through structsense, registry ids are
resolved by their registries and pinned to a version. A grounding is accepted only by a tool's own
rule, a decider, a chat escalation or the agent, and records which. A type whose grounders cannot run
(no structsense index, offline) is reported as such; the step never guesses a CURIE.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections import Counter, defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL = HERE.parent
sys.path.insert(0, str(HERE))
from pkglib import NORMALIZATION, confidential, normalize_text, now_iso, read_json, say, write_json  # noqa: E402

SUBCOMMANDS = ("plan", "extract", "ground", "run", "report")  # paperkg.py's entity hook reads this line
NETWORK_OVERRIDE_ENV = "PAPERKG_ENTITY_ALLOW_NETWORK"  # set to 1 to allow registry lookups for a confidential paper

TEXT_KINDS = {"title", "paragraph", "caption", "table_cell", "abstract", "heading"}
LINK_CONTAINERS = ("populations", "groups", "materials", "variables", "process_steps", "parameters", "analyses",
                   "software", "datasets", "sample_sets", "hypotheses", "results", "claims", "study_designs")
NAME_SLOTS = ("name", "label", "test_name", "organism", "software_function", "measured_quantity")
TYPE_NAME = re.compile(r"^[a-z][a-z0-9_]{1,40}$")
RELATIONS = {"exact": "exactMatch", "close": "closeMatch", "broader": "broadMatch", "narrower": "narrowMatch",
             "related": "relatedMatch"}
RELATION_OPTIONS = {
    "exact": "the term means the same thing as the entity in this paper",
    "close": "nearly the same; interchangeable for most purposes",
    "broader": "the term is more general than the entity",
    "narrower": "the term is more specific than the entity",
    "related": "related, but neither the same nor a parent or child",
    "none": "not a correct grounding for this entity"}



def source_label(c: dict) -> str:
    """Where a grounding came from, naming the term's own ontology when the lexicon it was found in is another's:
    an ontology file imports terms (UBERON's carries CHEBI and NCBITaxon classes), so 'structsense:trusted:uberon'
    alone would credit a CHEBI term to UBERON. The lexicon's own prefix comes from structsense's priority table
    (cell_taxonomy's terms are BKE); without it, the lexicon's name is compared."""
    src = c["source"]
    pre = (c.get("curie") or "").split(":", 1)[0]
    if not src.startswith("structsense:") or not pre or src == "structsense:curated":
        return src
    own = c.get("source_prefix") or src.rsplit(":", 1)[-1]
    if pre.lower() != str(own).lower():
        return f"{src} (a {pre} term found in that lexicon)"
    return src

def edir(w: Path) -> Path:
    d = w / "entities"
    d.mkdir(exist_ok=True)
    return d


def slug(s: str, n: int = 40) -> str:
    return re.sub(r"[^a-z0-9]+", "-", normalize_text(s)).strip("-")[:n] or "x"


# ---------------------------------------------------------------- type inventory


def load_seeds() -> dict:
    import yaml
    return yaml.safe_load((SKILL / "references" / "entity_types.yaml").read_text())


def paper_profiles(w: Path) -> list[str]:
    prof = read_json(w / "extractions" / "profile.json", {}) or {}
    return list(prof.get("profiles") or prof.get("proposed_profiles") or [])


def seed_types(profiles: list[str]) -> list[dict]:
    seeds = load_seeds()["seeds"]
    out: dict[str, dict] = {}
    gone: set[str] = set()
    for p in ["generic", *profiles]:
        for t in seeds.get(p) or []:
            cur = out.setdefault(t["name"], {"name": t["name"], "description": t["description"], "origin": "seed",
                                             "profiles": [], "grounders": []})
            cur["profiles"] = list(dict.fromkeys(cur["profiles"] + [p]))
            cur["grounders"] = list(dict.fromkeys(cur["grounders"] + list(t.get("grounders") or [])))
            for k in ("tool_accept",):
                if k in t:
                    cur[k] = t[k]
            gone |= set(t.get("supersedes") or [])  # a profile's specific type replaces a generic one
    return [t for n, t in out.items() if n not in gone]


def allowed_grounder(g: str) -> bool:
    return g in load_seeds()["grounders"] or bool(re.match(r"^structsense:[A-Za-z]+$", g))


class Corpus:
    """The parsed blocks, for block-aware verification of mentions and justification quotes."""

    def __init__(self, w: Path):
        doc = read_json(w / "parsed" / "document.json", {"blocks": []}) or {"blocks": []}
        self.blocks = {b["block_id"]: b for b in doc.get("blocks", [])}

    def text_blocks(self) -> list[dict]:
        bl = [b for b in self.blocks.values() if b.get("kind") in TEXT_KINDS and (b.get("text") or "").strip()]
        versions = Counter(b["version"] for b in bl)
        # one text layer: the version with the most text blocks (JATS when present), so a mention is read once
        keep = "dv:jats" if versions.get("dv:jats") else (versions.most_common(1)[0][0] if versions else None)
        return [b for b in bl if b["version"] == keep]

    def locate(self, text: str, block_id: str | None, context: str | None = None) -> dict | None:
        """Find `text` in the cited block (inside `context` when given); else in exactly one block anywhere."""
        if not text or not normalize_text(text):
            return None
        cands = [self.blocks[block_id]] if block_id in self.blocks else []
        for b in cands:
            hit = self._in_block(text, b, context)
            if hit:
                return hit
        hits = [h for b in self.text_blocks() for h in [self._in_block(text, b, context)] if h]
        if len(hits) == 1:
            return {**hits[0], "relocated": True}
        return None

    @staticmethod
    def _in_block(text: str, b: dict, context: str | None) -> dict | None:
        raw, norm = b.get("text") or "", b.get("text_norm") or normalize_text(b.get("text") or "")
        i = -1
        if context:
            c = raw.find(context)
            if c >= 0:  # inside the context span first
                i = _word_find(raw[: c + len(context)], text, c)
        if i < 0:
            i = _word_find(raw, text, 0)
        if i >= 0:
            q = raw[i:i + len(text)]
            ocr = any(i <= o < i + len(text) for o in b.get("ocr_offsets") or [])  # a glyph read from the page image
            return {"block": b, "start": i, "end": i + len(text), "quote": q,
                    "verification": "verified_ocr" if ocr else "verified_exact"}
        qn = normalize_text(text)
        j = _word_find(norm, qn, 0)
        if j >= 0:
            ocr = any(normalize_text(g) and normalize_text(g) in qn for g in b.get("ocr_glyphs") or [])
            return {"block": b, "start": j, "end": j + len(qn), "quote": text, "normalized": True,
                    "verification": "verified_ocr" if ocr else "verified_normalized"}
        return None


def _word_find(hay: str, needle: str, start: int) -> int:
    """First occurrence of `needle` at or after `start` that does not cut a word ("KO" is not in "KOREA")."""
    pre = r"(?<!\w)" if needle[:1].isalnum() else ""
    post = r"(?!\w)" if needle[-1:].isalnum() else ""
    m = re.compile(pre + re.escape(needle) + post).search(hay, start)
    return m.start() if m else -1


def seed_flags() -> dict[str, bool]:
    """Seed types whose ontology grounder is a broader scope (tool_accept: false), from any profile."""
    return {t["name"]: t["tool_accept"] for ts in load_seeds()["seeds"].values() for t in ts or [] if "tool_accept" in t}


def validate_types(data: dict, corpus: Corpus) -> tuple[list[dict], list[str]]:
    """Keep well-formed types; a proposed type needs a justification and a quote that verifies."""
    kept, problems, seen = [], [], set()
    for t in data.get("types") or []:
        name = t.get("name") or ""
        if not TYPE_NAME.match(name) or name in seen:
            problems.append(f"type {name!r}: not a unique snake_case name")
            continue
        bad = [g for g in t.get("grounders") or [] if not allowed_grounder(g)]
        if bad:
            problems.append(f"type {name}: unknown grounder(s) {bad} (kept without them)")
            t["grounders"] = [g for g in t["grounders"] if allowed_grounder(g)]
        if t.get("origin", "seed") == "seed" and "tool_accept" not in t and name in seed_flags():
            t["tool_accept"] = seed_flags()[name]  # a seed's scope rule holds however the inventory was written
        if t.get("origin") == "proposed":
            hit = corpus.locate(t.get("quote") or "", t.get("block_id")) if t.get("quote") else None
            if not (t.get("justification") or "").strip() or not hit:
                problems.append(f"type {name}: proposed without a justification and a verifiable quote (dropped)")
                continue
            t["block_id"] = hit["block"]["block_id"]
        seen.add(name)
        kept.append(t)
    return kept, problems


def plan_prompt(seeds: list[dict], profiles: list[str], excerpt: str) -> str:
    return ((SKILL / "prompts" / "extract_entities.md").read_text() +
            "\n\n## Your task: step 1 only (the type inventory)\n\nProfiles: " + ", ".join(profiles or ["generic"]) +
            "\n\nSeed types (decide each one: present true if the paper has entities of it, else false):\n" +
            "\n".join(f"- {t['name']}: {t['description']}" for t in seeds) +
            "\n\nGrounders an open type may name: " + ", ".join(load_seeds()["grounders"]) +
            ", or structsense:<Label> (Species, Gene, Protein, CellType, Anatomy, Disease, Phenotype, Chemical, Drug, "
            "Method, StatisticalMethod, BehavioralAssay, CognitiveConstruct, Software, Algorithm, Tool), or none.\n\n"
            "## Paper text (block id, section, text)\n" + excerpt)


def plan_schema(seeds: list[dict]) -> dict:
    # one decision per seed, count pinned: a free "keep" list let a constrained model answer with nothing at all
    names = [t["name"] for t in seeds]
    return {"type": "object", "additionalProperties": False, "required": ["decisions", "proposed"], "properties": {
        "decisions": {"type": "array", "minItems": len(names), "maxItems": len(names), "items": {
            "type": "object", "additionalProperties": False, "required": ["name", "present", "reason"],
            "properties": {"name": {"type": "string", "enum": names}, "present": {"type": "boolean"},
                           "reason": {"type": "string"}}}},
        "proposed": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                     "required": ["name", "description", "grounders", "justification", "quote", "block_id"],
                     "properties": {"name": {"type": "string", "pattern": TYPE_NAME.pattern},
                                    "description": {"type": "string"}, "grounders": {"type": "array", "items": {"type": "string"}},
                                    "justification": {"type": "string"}, "quote": {"type": "string"},
                                    "block_id": {"type": "string"}}}}}}


def block_lines(blocks: list[dict], limit: int | None = None) -> str:
    out, n = [], 0
    for b in blocks:
        ln = f"[{b['block_id']} | {b.get('section_path') or b.get('kind')}] {b['text']}"
        n += len(ln)
        if limit and n > limit:
            break
        out.append(ln)
    return "\n\n".join(out)


def cmd_plan(w: Path, chat=None) -> int:
    corpus = Corpus(w)
    profiles = paper_profiles(w)
    seeds = seed_types(profiles)
    write_json(edir(w) / "types.seed.json", {"profiles": profiles, "seeds": seeds,
                                            "grounders": load_seeds()["grounders"], "at": now_iso()})
    if chat is None:
        print(f"entities/types.seed.json: {len(seeds)} seed type(s) for profiles {profiles or ['generic']}; confirm them "
              "into entities/types.json (prompts/extract_entities.md, step 1) or rerun with --chat")
        return 0
    data, agent = chat.ask_json(plan_prompt(seeds, profiles, block_lines(corpus.text_blocks(), 60000)),
                                plan_schema(seeds), "entity_types")
    by = {t["name"]: t for t in seeds}
    seen: set[str] = set()
    types = []
    for k in data.get("decisions") or []:
        if k.get("name") in by and k["name"] not in seen:
            seen.add(k["name"])
            if k.get("present"):
                types.append({**by[k["name"]], "justification": k.get("reason")})
    types += [{**p, "origin": "proposed", "profiles": []} for p in data.get("proposed") or []]
    kept, problems = validate_types({"types": types}, corpus)
    problems += [f"seed type {n}: no decision from the model (not kept)" for n in by if n not in seen]
    write_json(edir(w) / "types.json", {"status": "confirmed", "profiles": profiles, "types": kept,
                                       "confirmed_by": agent, "problems": problems, "at": now_iso()})
    print(f"entities/types.json: {len(kept)} type(s) ({sum(t['origin'] == 'proposed' for t in kept)} proposed); "
          f"{len(problems)} problem(s)")
    return 0


# ---------------------------------------------------------------- mention extraction


def extract_schema(types: list[str], block_ids: list[str]) -> dict:
    return {"type": "object", "additionalProperties": False, "required": ["mentions"], "properties": {"mentions": {
        "type": "array", "items": {"type": "object", "additionalProperties": False,
                                   "required": ["text", "type", "block_id", "name"],
                                   "properties": {"text": {"type": "string", "minLength": 1},
                                                  "type": {"type": "string", "enum": types},
                                                  "block_id": {"type": "string", "enum": block_ids},
                                                  "name": {"type": "string", "minLength": 1},
                                                  "identifier": {"type": ["string", "null"]}}}}}}


def chunks(blocks: list[dict], size: int) -> list[list[dict]]:
    out, cur, n = [], [], 0
    for b in blocks:
        if cur and n + len(b["text"]) > size:
            out.append(cur)
            cur, n = [], 0
        cur.append(b)
        n += len(b["text"])
    return out + ([cur] if cur else [])


def cmd_extract(w: Path, chat, chunk_chars: int = 12000) -> int:
    inv = read_json(edir(w) / "types.json")
    if not inv:
        print("entities/types.json missing: run `entities.py plan` first", file=sys.stderr)
        return 2
    if not inv.get("types"):
        print("entities/types.json lists no entity types: check entities/types.json and rerun "
              "`entities.py plan` (or `run --replan`)", file=sys.stderr)
        return 2
    if chat is None:
        print("extract needs --chat (or PAPERKG_ENTITY_CHAT); without a model, follow prompts/extract_entities.md "
              "step 2 and write entities/mentions.json", file=sys.stderr)
        return 2
    types = inv["types"]
    corpus = Corpus(w)
    started = now_iso()
    from local_llm import LLMError, redact
    mentions, agent, failed = [], None, []
    parts = chunks(corpus.text_blocks(), chunk_chars)
    guide = (SKILL / "prompts" / "extract_entities.md").read_text()
    # a chunk with no valid reply is split in half and asked again, down to single blocks; a block that still has no
    # valid reply is recorded in mentions.json (failed_blocks) and counted in the report, never silently skipped
    queue = [(str(i), part) for i, part in enumerate(parts)]
    while queue:
        tag, part = queue.pop(0)
        prompt = (guide + "\n\n## Your task: step 2 only (mentions) for the blocks below\n\nEntity types:\n" +
                  "\n".join(f"- {t['name']}: {t['description']}" for t in types) +
                  "\n\n## Blocks\n" + block_lines(part))
        try:
            data, agent = chat.ask_json(prompt, extract_schema([t["name"] for t in types], [b["block_id"] for b in part]),
                                        f"mentions_{tag}")
        except LLMError as e:
            if len(part) > 1:
                half = (len(part) + 1) // 2
                print(f"  chunk {tag}: no valid reply ({redact(e)[-200:]}); asking its {len(part)} blocks in two halves",
                      file=sys.stderr)
                queue[:0] = [(f"{tag}a", part[:half]), (f"{tag}b", part[half:])]
            else:
                print(f"  chunk {tag}: no valid reply for block {part[0]['block_id']}", file=sys.stderr)
                failed.append(part[0]["block_id"])
            continue
        mentions += data.get("mentions") or []
        print(f"  chunk {tag} ({len(part)} block(s)): {len(data.get('mentions') or [])} mention(s)", file=sys.stderr)
    write_json(edir(w) / "mentions.json", {"mentions": mentions, "extracted_by": agent, "started_at": started,
                                          "ended_at": now_iso(), "failed_blocks": failed})
    print(f"entities/mentions.json: {len(mentions)} mention(s) from {len(parts)} chunk(s)"
          + (f"; {len(failed)} block(s) without a valid reply (failed_blocks)" if failed else ""))
    if not mentions and failed:
        return 1  # nothing extracted at all: the model, not the paper, is the problem
    return 0


# ---------------------------------------------------------------- verify, resolve, ground, link


def as_agent(x, default_id: str = "agent:host-model") -> dict | None:
    """An agent record from what a file says: a record with an id is kept; a plain string (an agent that wrote
    "host agent") becomes a language-model agent labelled with it; anything else is None."""
    if isinstance(x, dict) and x.get("id"):
        return x
    if isinstance(x, str) and x.strip():
        return {"id": default_id if not slug(x) else f"agent:{slug(x)}", "label": x.strip()[:60],
                "agent_kind": "language_model", "name": x.strip()[:200]}
    return None


def verify_mentions(raw: list[dict], corpus: Corpus, types: dict) -> tuple[list[dict], list[dict]]:
    ok, dropped, seen = [], [], set()
    for m in raw:
        why = None
        if m.get("type") not in types:
            why = f"type {m.get('type')!r} is not in the inventory"
        hit = None if why else corpus.locate(m.get("text") or "", m.get("block_id"), m.get("context"))
        if not why and not hit:
            why = "text not in the cited block (and not unique elsewhere)"
        if why:
            dropped.append({"text": (m.get("text") or "")[:80], "block_id": m.get("block_id"), "reason": why})
            continue
        key = (hit["block"]["block_id"], hit["start"], m["type"])
        if key in seen:
            continue
        seen.add(key)
        ident = (m.get("identifier") or "").strip()
        if ident and _word_find(hit["block"].get("text", ""), ident, 0) < 0:
            ident = ""  # an identifier is kept only as printed in the same block
        rec = {**m, "hit": hit, "identifier": None, "identifier_nearby": None}
        # the extractor's attribution is not evidence: an identifier counts as the entity's own only when it is
        # attached to this mention (inside its text, or the identifier-only parenthetical right after it);
        # printed elsewhere in the block it is a nearby identifier, for the decider
        if ident and any(ident in t for t in attached_texts(rec)):
            rec["identifier"] = ident
        elif ident:
            rec["identifier_nearby"] = ident
        ok.append(rec)
    return ok, dropped


def resolve(mentions: list[dict], abbrev: dict[str, str]) -> list[dict]:
    """Group mentions into entities: same type and same normalized name, joined through shared surface forms and
    the paper's own abbreviation definitions."""
    parent: dict[tuple, tuple] = {}

    def find(x):
        while parent.setdefault(x, x) != x:
            x = parent[x]
        return x

    def union(a, b):
        parent[find(a)] = find(b)

    def key(t, s):
        s = s.strip()
        return (t, normalize_text(abbrev.get(s, abbrev.get(s[:-1], s) if s.endswith("s") else s)))

    # a surface form joins entities only when it is the paper's own abbreviation or is used for one name only;
    # generic text ("the model", "the task") given for several names never merges them
    names_of: dict[tuple, set] = defaultdict(set)
    for m in mentions:
        names_of[key(m["type"], m["text"])].add(key(m["type"], m.get("name") or m["text"]))
    for m in mentions:
        k = key(m["type"], m.get("name") or m["text"])
        tk = key(m["type"], m["text"])
        if len(names_of[tk]) == 1 or m["text"].strip() in abbrev:
            union(tk, k)
        else:
            find(k)
    groups: dict[tuple, list[dict]] = defaultdict(list)
    for m in mentions:
        groups[find(key(m["type"], m.get("name") or m["text"]))].append(m)
    ents = []
    for (t, _), ms in groups.items():
        names = Counter((m.get("name") or m["text"]).strip() for m in ms)
        name = names.most_common(1)[0][0]
        name = abbrev.get(name, name)
        alts = sorted(({m["text"].strip() for m in ms} | set(names)) - {name})
        ents.append({"type": t, "name": name, "alternate_names": alts, "mentions": ms,
                     "identifiers": sorted({m["identifier"] for m in ms if m.get("identifier")})})
    ents.sort(key=lambda e: (e["type"], e["name"].lower()))
    return ents


def abbreviations(corpus: Corpus, ss, structsense_dir: Path | None = None) -> dict[str, str]:
    """The paper's own abbreviation definitions, by structsense's detector when it is importable (whether or not
    any type grounds through structsense)."""
    if ss is not None and hasattr(ss, "cm"):  # the grounder already imported structsense (or stands in for it)
        fn = getattr(ss.cm, "abbreviation_table", None) if ss.cm is not None else None
    else:
        from entity_grounders import abbreviation_detector
        fn = abbreviation_detector(structsense_dir)
    if fn is None:
        return {}
    try:
        return fn([b.get("text") for b in corpus.text_blocks()]) or {}
    except Exception:  # noqa: BLE001  the detector is a convenience; without it names are matched as written
        return {}


def surface_forms(ent: dict, abbrev: dict[str, str]) -> set[str]:
    """Normalized forms the paper itself prints for the entity: verified mention texts, their singular/plural
    variants, and the paper's expansions of them."""
    out = set()
    for m in ent["mentions"]:
        t = m["text"].strip()
        for x in (t, abbrev.get(t, "")):
            n = normalize_text(x)
            if n:
                out |= {n, n[:-1] if n.endswith("s") else n + "s"}
    return out


ID_ONLY_PARTS = re.compile(r"(?i)\b10\.\d{4,9}/\S+|arXiv:\s?\d{4}\.\d{4,5}(?:v\d+)?|RRID:\s?\S+|https?://\S+|"
                           r"\b(?:doi|rrid|arxiv)\b:?|[\s,;:]+")


def identifier_only(text: str) -> bool:
    """True when the text holds identifiers and nothing else ("doi:10.1/x", "RRID: AB_1; RRID: AB_2"); a
    parenthetical that also carries a citation ("Smith et al., 2020, doi:...") or words is not one."""
    return bool(text.strip()) and not ID_ONLY_PARTS.sub("", text).strip(" .()[]")


def attached_texts(m: dict) -> list[str]:
    """Text attached to the mention: its own text and an identifier-only parenthetical or bracket that starts
    right after it ("DatasetA (doi:10.x/y)", "mice (RRID:IMSR_JAX:000664)", "antibody, RRID:AB_1")."""
    out = [m["text"]]
    h = m["hit"]
    if h["verification"] in ("verified_exact", "verified_ocr") and not h.get("normalized"):
        after = (h["block"].get("text") or "")[h["end"]: h["end"] + 240]
        g = re.match(r"\s*[(\[]([^()\[\]]{1,220})[)\]]", after) or re.match(r"\s*[,:]?\s*(RRID:\s?\S+)", after)
        if g and identifier_only(g.group(1)):
            out.append(g.group(1))
    return out


def carried_texts(m: dict) -> list[str]:
    """Text that is the mention's own identifier: the attached text, and the extractor's `identifier` once
    verify_mentions has found it attached."""
    return attached_texts(m) + ([m["identifier"]] if m.get("identifier") else [])


def context_of(m: dict, width: int = 160) -> str:
    b, s, e = m["hit"]["block"], m["hit"]["start"], m["hit"]["end"]
    t = b.get("text") or ""
    if m["hit"]["verification"] not in ("verified_exact", "verified_ocr") or m["hit"].get("normalized"):
        return t[: 2 * width]
    return ("…" if s > width else "") + t[max(0, s - width): e + width] + ("…" if e + width < len(t) else "")


def gather_candidates(ent: dict, tdef: dict, ss, reg, abbrev: dict | None = None) -> tuple[list[dict], list[str], list[str]]:
    """(candidates, printed identifiers, grounders that could not run).

    A tool's own acceptance stands only for a query the paper prints: the entity's name when it is one of
    its verified surface forms (or the paper's expansion of one), for a type whose grounders denote the
    entity itself (`tool_accept` is not false). A hit on a model-written name, on the fallback query, or for
    a type grounded through a broader scope goes to the decider with the relation question."""
    cands, printed, unavailable = [], [], []
    forms = surface_forms(ent, abbrev or {})
    verified_texts = [m["text"] for m in ent["mentions"]] + ent["identifiers"]  # identifiers: attached ones only
    carried = [x for m in ent["mentions"] for x in carried_texts(m)]
    nearby = [context_of(m, 120) for m in ent["mentions"]] + [m["identifier_nearby"] for m in ent["mentions"]
                                                               if m.get("identifier_nearby")]
    for g in tdef.get("grounders") or []:
        before = getattr(reg, "failures", 0)
        if g.startswith("structsense:"):
            label = g.split(":", 1)[1]
            if ss is None or not ss.available:
                unavailable.append(g)
                continue
            if not ss.knows_label(label):
                unavailable.append(f"{g} (no structsense route)")
                continue
            if hasattr(ss, "route_served") and not ss.route_served(label):
                unavailable.append(f"{g} (no indexed ontology serves this route)")
                continue
            trusted_name = normalize_text(ent["name"]) in forms and tdef.get("tool_accept", True) is not False
            got = ss.candidates(ent["name"], label, context_of(ent["mentions"][0], 100))
            if not trusted_name:
                got = [demote(c) for c in got]
            if not got and ent["name"] != ent["mentions"][0]["text"]:
                got = [demote(c) for c in ss.candidates(ent["mentions"][0]["text"], label, context_of(ent["mentions"][0], 100))]
            cands += got
        elif g in ("huggingface_model", "huggingface_dataset"):
            if reg.offline:
                unavailable.append(f"{g} (offline)")
                continue
            got = reg.huggingface(g, verified_texts, ent["name"])
            cands += got
            if not got and net_failed(reg, before):
                unavailable.append(f"{g} (network)")
        elif g in ("doi", "arxiv", "rrid"):
            got, pr = reg.printed(g, carried, nearby)
            printed += pr
            cands += got
            if reg.offline and pr:
                unavailable.append(f"{g} (offline: printed identifier kept, not resolved)")
            elif pr and not got and net_failed(reg, before):
                unavailable.append(f"{g} (network)")
        elif g == "wikidata":
            if reg.offline:
                unavailable.append(f"{g} (offline)")
                continue
            got = reg.wikidata(ent["name"])
            cands += got
            if not got and net_failed(reg, before):
                unavailable.append(f"{g} (network)")
    seen, out = set(), []
    for c in cands:
        if c["tool_accepted"] and c.get("relation") not in RELATIONS.values():
            c = demote(c)  # a tool match without a known SKOS tier goes to the decider, not nowhere
        if c["term"] not in seen:
            seen.add(c["term"])
            out.append(c)
    return out, list(dict.fromkeys(printed)), unavailable


def net_failed(reg, before: int) -> bool:
    """A registry call in this grounder failed, or the registries were already counted as down (calls then
    return nothing without trying, which must not read as "no candidates")."""
    return getattr(reg, "down", False) or getattr(reg, "failures", 0) > before


def demote(c: dict) -> dict:
    """The same candidate, without the tool's acceptance: a decider has to accept it and say the relation."""
    return {**c, "tool_accepted": False, "relation": None}


def needs_relation(c: dict) -> bool:
    """Ontology terms and nearby identifiers need the relation question; a registry record found by name search
    is the entity itself when accepted."""
    return c["source"].startswith("structsense:") or c.get("match_type") == "nearby_identifier"


def decision_items(ents: list[dict], types: dict) -> tuple[list[dict], list[dict]]:
    """Round 1: which candidate (if any) is the entity; type check per entity."""
    match, typeq = [], []
    for e in ents:
        ctx = f"ENTITY: {e['name']} (type {e['type']}: {types[e['type']]['description']})\nIN THE PAPER: " \
              f"{context_of(e['mentions'][0])}"
        open_ = [c for c in e["candidates"] if not c["tool_accepted"]]
        if open_ and not e["accepted"]:
            opts = {f"c{i + 1}": f"{c['label'] or c['term']} [{c['source']}]" + (f": {c['definition'][:200]}" if c.get("definition") else "")
                    for i, c in enumerate(open_)}
            opts["none"] = "none of these is this entity"
            match.append({"id": f"match:{e['id']}", "state": ctx, "options": opts,
                          "candidates": {f"c{i + 1}": c["term"] for i, c in enumerate(open_)},
                          "question": "Which candidate, if any, denotes the entity as this paper uses it?",
                          "_cands": open_})
        typeq.append({"id": f"type:{e['id']}", "state": f"ENTITY: {e['name']}\nIN THE PAPER: {context_of(e['mentions'][0])}",
                      "question": "Which entity type fits this entity as the paper uses it?",
                      "options": {**{k: v["description"] for k, v in types.items()}, "none": "none of these types"}})
    return match, typeq


def relation_item(e: dict, c: dict) -> dict:
    return {"id": f"rel:{e['id']}", "state": f"ENTITY: {e['name']}\nIN THE PAPER: {context_of(e['mentions'][0])}\n"
            f"TERM: {c['label']} [{c['source']}]" + (f"\nDEFINITION: {c['definition'][:300]}" if c.get("definition") else ""),
            "question": "How does the term relate to the entity as the paper uses it?", "options": RELATION_OPTIONS,
            "term": c["term"]}


def accept(e: dict, c: dict, relation: str, method: str, p: float | None) -> None:
    e["accepted"].append({**c, "relation": relation, "decided_by": method, "p": p})


def apply_decisions(ents: list[dict], types: dict, decider, requests_path: Path) -> dict:
    by_id = {e["id"]: e for e in ents}
    match, typeq = decision_items(ents, types)
    stats = Counter()
    answers = decider.decide(match + typeq) if decider is not None else {}
    rel_items, rel_owner, open_ids = [], {}, set()
    for it in match:
        e = by_id[it["id"].split(":", 1)[1]]
        d = answers.get(it["id"])
        if not d or d.get("status") != "ok" or not d.get("answer"):
            e["undecided"] = True
            open_ids.add(it["id"])
            stats["match_undecided"] += 1
            continue
        if d["answer"] == "none":
            e["rejected"] = True
            stats["match_rejected"] += 1
            continue
        term = it["candidates"].get(d["answer"])
        c = next((x for x in it["_cands"] if x["term"] == term), None)
        if c is None:  # an answer that names no current candidate is not applied
            e["undecided"] = True
            open_ids.add(it["id"])
            stats["match_undecided"] += 1
            continue
        if needs_relation(c):
            ri = relation_item(e, c)
            rel_items.append(ri)
            rel_owner[ri["id"]] = (e, c, d)
        else:
            accept(e, c, "exactMatch", d["method"], d.get("p"))
            stats["match_accepted"] += 1
    rel = decider.decide(rel_items) if (decider is not None and rel_items) else {}
    for rid, (e, c, d) in rel_owner.items():
        r = rel.get(rid)
        if not r or r.get("status") != "ok":
            e["undecided"] = True
            open_ids.add(rid)
            stats["relation_undecided"] += 1
        elif r["answer"] == "none":
            e["rejected"] = True
            stats["match_rejected"] += 1
        else:
            accept(e, c, RELATIONS[r["answer"]], r.get("method") or d["method"], r.get("p"))
            stats["match_accepted"] += 1
    disagreements = []
    for it in typeq:
        d = answers.get(it["id"])
        e = by_id[it["id"].split(":", 1)[1]]
        if d and d.get("status") == "ok" and d.get("answer") and d["answer"] != e["type"]:
            disagreements.append({"entity": e["id"], "extracted": e["type"], "decider": d["answer"], "p": d.get("p"),
                                  "method": d.get("method")})
    pending = [{k: v for k, v in it.items() if not k.startswith("_")} for it in match + rel_items
               if it["id"] in open_ids]
    write_json(requests_path, {"note": "Answer each item in entities/decisions.json as {id: {answer: <option key>, "
                                       "term: <the chosen candidate's IRI from `candidates`, or the item's `term`>, "
                                       "rejected: <for answer none: every IRI in `candidates`>, reason}} "
                                       "(prompts/extract_entities.md, step 3), then rerun `entities.py ground`. A none "
                                       "covers only the candidates it lists (or, without `rejected`, those of this "
                                       "request): a new candidate is asked about.",
                               "items": pending, "at": now_iso()})
    stats["requests_open"] = len(pending)
    return {"counts": dict(stats), "type_disagreements": disagreements}


def link_records(ents: list[dict], kg: dict) -> int:
    n = 0
    for e in ents:
        forms = {normalize_text(x) for x in [e["name"], *e["alternate_names"]] if x}
        spans = [(m["hit"]["block"]["block_id"], normalize_text(m["text"])) for m in e["mentions"]]
        links: dict[tuple, dict] = {}
        for key in LINK_CONTAINERS:
            for r in kg.get(key) or []:
                if not isinstance(r, dict) or not r.get("id"):
                    continue
                for s in NAME_SLOTS:
                    v = r.get(s)
                    if isinstance(v, str) and normalize_text(v) in forms:
                        links.setdefault((r["id"], "names_entity"), {"linked_record": r["id"], "link_basis": "names_entity",
                                                                     "linked_slot": s})
                for ev in r.get("evidence") or []:
                    if ev.get("verification") not in ("verified_exact", "verified_normalized", "verified_ocr", "judge_confirmed"):
                        continue
                    q = normalize_text(ev.get("quote") or "")
                    if any(ev.get("block_id") == b and re.search(rf"(?<!\w){re.escape(t)}(?!\w)", q) for b, t in spans):
                        links.setdefault((r["id"], "evidence_overlap"), {"linked_record": r["id"],
                                                                         "link_basis": "evidence_overlap"})
        e["record_links"] = list(links.values())
        n += len(links)
    return n


def method_of(block: dict) -> str:
    return {"caption": "caption_stated", "table_cell": "table_cell"}.get(block.get("kind"), "text_stated")


def build_fragment(w: Path, inv: dict, ents: list[dict], mrun: dict, extracted_by, ss_summary: dict,
                   decider=None) -> dict:
    runs, agents = [], [{"id": "agent:paper-kg", "label": "paper-kg scripts", "agent_kind": "software"}]
    ex_agent = as_agent(extracted_by) or {"id": "agent:host-model", "label": "host language model",
                                          "agent_kind": "language_model", "name": "host model"}
    agents.append(ex_agent)
    conf = as_agent(inv.get("confirmed_by"))
    if conf and conf["id"] != ex_agent["id"]:
        agents.append(conf)
    dec_agents = [a for a in (getattr(decider, "agents", list)() if decider is not None else [])
                  if a["id"] not in {x["id"] for x in agents}]
    agents += dec_agents
    runs.append({"id": "run:entities-extract", "label": "entity mentions", "stage": "entities",
                 "started_at": mrun.get("started_at") or now_iso(), "associated_agent": [ex_agent["id"]]})
    params = [f"structsense_available={ss_summary.get('available')}",
              f"ontologies_indexed={len(ss_summary.get('fresh') or [])}"]
    params += getattr(decider, "params", list)() if decider is not None else []
    runs.append({"id": "run:entities-ground", "label": "entity grounding", "stage": "entities", "started_at": now_iso(),
                 "associated_agent": ["agent:paper-kg"] + [a["id"] for a in dec_agents], "run_parameters": params})
    etypes = []
    for t in inv["types"]:
        rec = {"id": f"etype:{t['name']}", "label": t["name"][:60], "name": t["name"], "description": t["description"],
               "type_origin": t.get("origin", "seed"), "profiles": t.get("profiles") or [],
               "grounders": t.get("grounders") or [], "generated_by": "run:entities-extract"}
        if t.get("justification"):
            rec["justification"] = t["justification"]
        etypes.append(rec)
    comps = read_json(w / "extractions" / "02_components.json", {}) or {}
    table_ids = {t.get("table_label"): t["id"] for t in comps.get("tables", []) if t.get("id")}
    out_m, out_e = [], []
    for e in ents:
        mids = []
        for m in e["mentions"]:
            h, b = m["hit"], m["hit"]["block"]
            mid = f"em:{len(out_m) + 1}"
            ev = {"quote": h["quote"], "block_id": b["block_id"], "source_version": b["version"],
                  "char_start": h["start"], "char_end": h["end"], "verification": h["verification"]}
            for k in ("page", "section_path"):
                if b.get(k):
                    ev[k] = b[k]
            if h["verification"] == "verified_normalized" or h.get("normalized"):
                ev["normalization"] = NORMALIZATION
            meth = method_of(b)
            if meth == "table_cell":
                if b.get("table_label") in table_ids and b.get("cell"):
                    ev["table"], ev["cell"] = table_ids[b["table_label"]], b["cell"]
                else:
                    meth = "text_stated"
            out_m.append({"id": mid, "label": m["text"][:60], "mention_of": e["id"], "entity_type": f"etype:{e['type']}",
                          "extraction_method": meth, "evidence": [ev], "generated_by": "run:entities-extract"})
            mids.append(mid)
        rec = {"id": e["id"], "label": e["name"][:60], "name": e["name"], "entity_type": f"etype:{e['type']}",
               "mentions": mids, "grounding_status": e["status"], "generated_by": "run:entities-ground"}
        if e["alternate_names"]:
            rec["alternate_names"] = e["alternate_names"]
        if e["identifiers"] or e.get("printed"):
            rec["identifiers"] = sorted(set(e["identifiers"]) | set(e.get("printed") or []))
        gs = []
        for c in e["accepted"]:
            g = {"mapped_term": c["term"], "mapping_relation": c["relation"], "grounding_source": source_label(c),
                 "decided_by": c["decided_by"], "generated_by": "run:entities-ground"}
            for k, v in (("mapped_curie", c.get("curie")), ("mapped_label", c.get("label")), ("match_type", c.get("match_type")),
                         ("mapping_query", c.get("query")), ("resource_version", c.get("version")),
                         ("resource_sha256", c.get("sha256")), ("decision_probability", c.get("p"))):
                if v is not None:
                    g[k] = v
            gs.append(g)
            slot = {"exactMatch": "exact_match", "closeMatch": "close_match", "broadMatch": "broad_match",
                    "narrowMatch": "narrow_match", "relatedMatch": "related_match"}[c["relation"]]
            rec.setdefault(slot, []).append(c["term"])
        if gs:
            rec["groundings"] = gs
        if e.get("record_links"):
            rec["record_links"] = e["record_links"]
        out_e.append(rec)
    return {"extraction_runs": runs, "agents": agents, "entity_types": etypes, "entities": out_e,
            "entity_mentions": out_m}


def clear_outputs(w: Path) -> list[str]:
    """Remove what an earlier ground run wrote, so a skipped step leaves nothing stale for the graph."""
    gone = []
    for p in (w / "checks" / "entities.json", w / "entities" / "entities_report.json",
              w / "entities" / "decision_requests.json"):
        if p.exists():
            p.unlink()
            gone.append(str(p.relative_to(w)))
    return gone


def network_allowed(offline: bool, allow_network: bool = False) -> bool:
    """Registry lookups send entity names off the cluster: never for a confidential paper unless the user asked
    for it explicitly (--allow-network or PAPERKG_ENTITY_ALLOW_NETWORK=1)."""
    if offline:
        return False
    if confidential():
        return allow_network or os.environ.get(NETWORK_OVERRIDE_ENV, "").strip() in ("1", "true", "yes")
    return True


def cmd_ground(w: Path, decider=None, offline: bool = False, structsense_dir: Path | None = None,
               lexicon_dir: Path | None = None, http_get=None, grounder=None, allow_network: bool = False) -> int:
    from entity_grounders import RegistryGrounder, StructsenseGrounder
    from entity_models import ChatDecider, Escalating, FileDecider, Recording
    d = edir(w)
    inv, raw = read_json(d / "types.json"), read_json(d / "mentions.json")
    skip = (None if inv and inv.get("types") and raw is not None else
            "no entities/types.json (prompts/extract_entities.md, or entities.py plan --chat)"
            if not inv or not inv.get("types") else
            "no entities/mentions.json (prompts/extract_entities.md, or entities.py extract --chat)")
    if skip:
        gone = clear_outputs(w)
        print(f"[entities] skipped: {skip}" + (f"; removed earlier output {', '.join(gone)}" if gone else ""))
        return 0
    # confidential without an override is the reason even when a caller (run.py) also passed --offline
    conf_offline = confidential() and not network_allowed(False, allow_network)
    offline = not network_allowed(offline, allow_network)
    corpus = Corpus(w)
    kept_types, tproblems = validate_types(inv, corpus)
    inv["types"] = kept_types
    types = {t["name"]: t for t in kept_types}
    ok, dropped = verify_mentions(raw.get("mentions") or [], corpus, types)
    needs_ss = any(g.startswith("structsense:") for t in kept_types for g in t.get("grounders") or [])
    ss = grounder if grounder is not None else (StructsenseGrounder(structsense_dir, lexicon_dir) if needs_ss else None)
    reg = RegistryGrounder(http_get=http_get, offline=offline)
    abbrev = abbreviations(corpus, ss, structsense_dir)
    ents = resolve(ok, abbrev)
    used: Counter = Counter()
    for e in ents:
        base = f"ent:{e['type']}:{slug(e['name'])}"
        used[base] += 1
        e["id"] = base if used[base] == 1 else f"{base}-{used[base]}"
        tdef = types[e["type"]]
        e["candidates"], e["printed"], e["unavailable"] = gather_candidates(e, tdef, ss, reg, abbrev)
        e["accepted"] = []
        for c in e["candidates"]:
            if c["tool_accepted"] and c.get("relation") in RELATIONS.values():
                accept(e, c, c["relation"], "tool_rule", None)
    cache = d / "model_decisions.json"
    recorder = None
    # an agent's "none" covers the candidates of the request it answered: the last request file, and the scopes
    # already fixed when such an answer was first applied
    prev = read_json(d / "decision_requests.json", {}) or {}
    asked = {it["id"]: sorted(it["candidates"].values()) for it in prev.get("items") or []
             if isinstance(it, dict) and isinstance(it.get("candidates"), dict)}
    scopes = read_json(d / "decision_scopes.json", {}) or {}
    agent = FileDecider(d / "decisions.json", asked=asked, scopes=scopes) if (d / "decisions.json").exists() else None
    if decider is None:  # no model now: the agent's answers first, then the recorded model decisions (by term)
        files = [x for x in (agent, FileDecider(cache, keep_method=True) if cache.exists() else None) if x is not None]
        decider = files[0] if len(files) == 1 else (Escalating(files[0], files[1]) if files else None)
    else:  # the agent's answers take precedence here too; the model is asked only what they leave open
        recorder = Recording(decider)
        decider = Escalating(agent, recorder) if agent is not None else recorder
    dec = apply_decisions(ents, types, decider, d / "decision_requests.json")
    if recorder is not None:
        recorder.save(cache)
    if agent is not None and agent.scopes:
        write_json(d / "decision_scopes.json", agent.scopes)
    for e in ents:
        tdef = types[e["type"]]
        if e["accepted"]:
            e["status"] = "grounded"
        elif not tdef.get("grounders"):
            e["status"] = "no_grounder"
        elif e.get("undecided"):
            e["status"] = "undecided"
        elif e.get("rejected"):
            e["status"] = "candidates_rejected"
        elif e["unavailable"]:  # some grounder could not run: absence is not established
            e["status"] = "grounder_unavailable"
        else:
            e["status"] = "no_candidates"
    kg = read_json(w / "extractions" / "verified.json", {}) or {}
    n_links = link_records(ents, kg)
    ss_summary = ss.summary() if ss is not None else {"available": None, "reason": "no type uses structsense"}
    frag = build_fragment(w, inv, ents, raw, raw.get("extracted_by"), ss_summary, decider)
    write_json(w / "checks" / "entities.json", frag)
    by_type = defaultdict(Counter)
    for e in ents:
        by_type[e["type"]][e["status"]] += 1
    report = {"at": now_iso(), "types": len(kept_types), "type_problems": tproblems,
              "mentions_in": len(raw.get("mentions") or []), "mentions_verified": len(ok), "mentions_dropped": len(dropped),
              "blocks_not_extracted": len(raw.get("failed_blocks") or []),
              "dropped": dropped, "entities": len(ents), "by_type": {k: dict(v) for k, v in by_type.items()},
              "grounded": sum(e["status"] == "grounded" for e in ents),
              "accepted_by": dict(Counter(c["decided_by"] for e in ents for c in e["accepted"])),
              "record_links": n_links,
              "links_by_basis": dict(Counter(x["link_basis"] for e in ents for x in e.get("record_links") or [])),
              "decisions": dec, "structsense": ss_summary, "offline": offline,
              "offline_reason": "confidential" if conf_offline else ("requested" if offline else None),
              "registry_network_failures": reg.failures, "registry_down": reg.down,
              "type_check": ("same chat model that extracted the mentions (a self-check, not independent)"
                             if isinstance(getattr(recorder, "inner", None), ChatDecider)
                             and getattr(recorder.inner, "method", "") == "chat_escalation" else
                             "decision model" if recorder is not None
                             else "agent decisions / recorded model decisions" if decider is not None else "none"),
              "unavailable_grounders": dict(Counter(u for e in ents for u in e["unavailable"])),
              "decider": "model" if recorder is not None
              else ("agent decisions and recorded model decisions (replayed by term)" if decider is not None else "none")}
    write_json(d / "entities_report.json", report)
    print(f"checks/entities.json: {len(ents)} entities from {len(ok)} verified mention(s) ({len(dropped)} dropped); "
          f"{report['grounded']} grounded; {n_links} record link(s); {dec['counts'].get('requests_open', 0)} open "
          "decision request(s)")
    if conf_offline:
        print("  registry lookups skipped: confidential paper (entity names stay on the cluster); "
              f"set {NETWORK_OVERRIDE_ENV}=1 or pass --allow-network to override")
    if reg.down:
        print(f"  registries unreachable ({reg.failures} failed request(s)); their entities are grounder_unavailable")
    if ss is not None and not ss.available:
        print(f"  structsense grounding unavailable: {ss.reason}")
    elif ss is not None and ss.stale:
        print(f"  structsense: {len(ss.fresh)} ontologies indexed and current; {len(ss.stale)} stale index(es) not "
              "queried (rebuild with structsense `concept_mapping index`)")
    for p in tproblems[:10]:
        say(f"  type: {p}", quiet="  type problem (text withheld: confidential mode)")
    return 0


# ---------------------------------------------------------------- report section


def report_lines(w: Path, kg: dict, redact: bool = False) -> list[str]:
    """The report section. `redact`: counts only (no entity names, labels or type names), for the console in
    confidential mode."""
    if redact:
        rep = read_json(w / "entities" / "entities_report.json")
        if not rep:
            return ["## 10. Entities", "", "The entity step was not run.", ""]
        return ["## 10. Entities", "", f"{rep.get('types')} type(s); {rep.get('mentions_verified')} verified mention(s) of "
                f"{rep.get('mentions_in')}; {rep.get('entities')} entities, {rep.get('grounded')} grounded; "
                f"{rep.get('record_links')} record link(s)"
                + (f"; {rep['blocks_not_extracted']} block(s) not extracted (no valid model reply)"
                   if rep.get("blocks_not_extracted") else "") + ". Names withheld (confidential mode); the full section is in "
                "WORK/report/.", ""]
    rep = read_json(w / "entities" / "entities_report.json")
    L = ["## 10. Entities", ""]
    if not rep:
        return L + ["The entity step was not run (prompts/extract_entities.md).", ""]
    ents, etypes = kg.get("entities", []), {t["id"]: t for t in kg.get("entity_types", [])}
    ss = rep.get("structsense") or {}
    L += [f"Type inventory: {len(etypes)} type(s) "
          f"({sum(t.get('type_origin') == 'proposed' for t in etypes.values())} proposed for this paper). "
          f"Mentions: {rep['mentions_verified']} verified of {rep['mentions_in']} extracted "
          f"({rep['mentions_dropped']} dropped: text not in the cited block). Entities: {len(ents)}, "
          f"{sum(e.get('grounding_status') == 'grounded' for e in ents)} grounded; "
          f"{rep.get('record_links', 0)} link(s) to flow records."
          + (f" **{rep['blocks_not_extracted']} text block(s) were not extracted** (no valid model reply after "
             "splitting; listed in entities/mentions.json `failed_blocks`)." if rep.get("blocks_not_extracted") else ""),
          ""]
    if ss.get("available") is False:
        L += [f"**Ontology grounding unavailable:** {ss.get('reason')}. Entities of ontology-grounded types are "
              "reported as `grounder_unavailable`, not as absent from any ontology.", ""]
    elif ss.get("available"):
        L += [f"Ontology grounding: structsense, {len(ss.get('fresh') or [])} ontologies with a current index"
              + (f"; {len(ss['stale'])} with a stale index were not queried" if ss.get("stale") else "") + ".", ""]
    if rep.get("offline"):
        why = "confidential paper, names stay on the cluster" if rep.get("offline_reason") == "confidential" else "offline"
        L += [f"Registry grounders (Hugging Face, DOI, arXiv, RRID, Wikidata) did not run: {why}.", ""]
    elif rep.get("registry_down"):
        L += [f"Registries were unreachable ({rep.get('registry_network_failures')} failed request(s)); entities they "
              "would ground are reported as `grounder_unavailable`.", ""]
    statuses = ["grounded", "undecided", "candidates_rejected", "no_candidates", "grounder_unavailable", "no_grounder"]
    tab = defaultdict(Counter)
    for e in ents:
        tab[e.get("entity_type")][e.get("grounding_status")] += 1
    L += ["| type | origin | entities | " + " | ".join(s.replace("_", " ") for s in statuses) + " |",
          "|---|---|---|" + "---|" * len(statuses)]
    for tid, cnt in sorted(tab.items()):
        t = etypes.get(tid, {})
        L.append(f"| {t.get('name', tid)} | {t.get('type_origin', '')} | {sum(cnt.values())} | "
                 + " | ".join(str(cnt[s]) for s in statuses) + " |")
    acc = rep.get("accepted_by") or {}
    lb = rep.get("links_by_basis") or {}
    L += ["", f"Groundings accepted by: {', '.join(f'{k} {v}' for k, v in sorted(acc.items())) or 'none'}. "
          f"Decisions: {json.dumps(rep.get('decisions', {}).get('counts', {}))}. Type check by: {rep.get('type_check', 'none')}.",
          ""]
    if lb:
        L += [f"Record links: {lb.get('names_entity', 0)} by name (a record names the entity), "
              f"{lb.get('evidence_overlap', 0)} by co-mention (the mention is inside a record's verified quote; "
              "a weak link: the record mentions the entity, it is not necessarily about it).", ""]
    g = [e for e in ents if e.get("groundings")]
    if g:
        L += ["<details><summary>Grounded entities</summary>", "", "| entity | type | term | relation | source | version | accepted by |",
              "|---|---|---|---|---|---|---|"]
        for e in g:
            for x in e["groundings"]:
                L.append(f"| {e.get('name')} | {etypes.get(e.get('entity_type'), {}).get('name', '')} | "
                         f"{x.get('mapped_curie') or x.get('mapped_term')} ({x.get('mapped_label', '')}) | {x.get('mapping_relation')} | "
                         f"{x.get('grounding_source')} | {x.get('resource_version') or (x.get('resource_sha256') or '')[:12]} | "
                         f"{x.get('decided_by')} |")
        L += ["", "</details>", ""]
    dis = (rep.get("decisions") or {}).get("type_disagreements") or []
    if dis:
        L += [f"{len(dis)} type assignment(s) the decider disagreed with (kept as extracted; for review): "
              + ", ".join(f"{d['entity']} ({d['extracted']} vs {d['decider']})" for d in dis[:10]), ""]
    return L


# ---------------------------------------------------------------- CLI


def add_model_args(sp) -> None:
    sp.add_argument("--chat", help="chat model name (default $PAPERKG_ENTITY_CHAT)")
    sp.add_argument("--decider", help="decision model(s): orcd-llm batch decide on the orcd backend (a cascade "
                    "'a,b' allowed), else enum-constrained choice calls on the chosen backend "
                    "(default $PAPERKG_ENTITY_DECIDER)")
    sp.add_argument("--threshold", help="cascade escalation threshold; fit it on labelled items, do not guess")
    sp.add_argument("--backend", choices=["orcd", "openai", "anthropic"],
                    help="as local_llm.py: remote backends are refused for a confidential paper without the override")
    sp.add_argument("--orcd-llm", help="path to orcd_llm.py (default $ORCD_LLM)")
    sp.add_argument("--base-url", help="OpenAI-compatible base URL (default $PAPER_KG_LLM_BASE_URL)")
    sp.add_argument("--max-tokens", type=int, default=16384)
    sp.add_argument("--attempts", type=int, default=3)
    sp.add_argument("--no-think", action="store_true")
    sp.add_argument("--concurrency", type=int, help="chat-model decisions in flight when no decision model batches "
                    "them (default $PAPERKG_DECIDE_CONCURRENCY or 4; the server runs <= 4 at once)")


def run_all(a, chat, decider) -> int:
    w = a.work
    if a.cmd in ("plan", "run") and not (a.cmd == "run" and (edir(w) / "types.json").exists() and not a.replan):
        rc = cmd_plan(w, chat)
        if rc or a.cmd == "plan":
            return rc
    if a.cmd in ("extract", "run"):
        rc = cmd_extract(w, chat, a.chunk_chars)
        if rc or a.cmd == "extract":
            return rc
    return cmd_ground(w, decider, a.offline, a.structsense_dir, a.lexicon_dir,
                      allow_network=getattr(a, "allow_network", False))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in SUBCOMMANDS:
        sp = sub.add_parser(name)
        sp.add_argument("work", type=Path)
        if name != "report":
            add_model_args(sp)
            sp.add_argument("--offline", action="store_true", help="no registry lookups (HF, DOI, arXiv, RRID, Wikidata); "
                            "implied for a confidential paper")
            sp.add_argument("--allow-network", action="store_true", help="registry lookups even for a confidential "
                            f"paper (sends entity names to public APIs; or {NETWORK_OVERRIDE_ENV}=1)")
            sp.add_argument("--structsense-dir", type=Path, help="default $PAPERKG_STRUCTSENSE_DIR or ../structsense")
            sp.add_argument("--lexicon-dir", type=Path, help="structsense lexicon index (default $PAPERKG_LEXICON_DIR "
                            "or structsense's configured one)")
            sp.add_argument("--chunk-chars", type=int, default=12000, help="text per extraction request")
            sp.add_argument("--replan", action="store_true", help="run: rewrite entities/types.json")
    a = ap.parse_args()
    a.work = a.work.resolve()
    if a.cmd == "report":
        from merge import load_kg_inputs
        print("\n".join(report_lines(a.work, load_kg_inputs(a.work), redact=confidential())))
        return 0
    a.think = not a.no_think
    (a.work / "llm").mkdir(exist_ok=True)
    from entity_models import make
    try:
        chat, decider = make(a, a.work)
    except (SystemExit, Exception) as e:  # noqa: BLE001  no backend configured or reachable
        if a.cmd != "ground":
            raise
        print(f"[entities] models unavailable ({type(e).__name__}); grounding without them: tool rules and "
              "agent decisions only, open items written to entities/decision_requests.json")
        chat, decider = None, None
    return run_all(a, chat, decider)


if __name__ == "__main__":
    raise SystemExit(main())
