#!/usr/bin/env python3
"""S4: propose domain profiles from text cues, then select the checklists to apply.

  detect  Count each profile's cue phrases (word-bounded, case-insensitive) in
          parsed/fulltext.md and write a DRAFT extractions/profile.json listing
          candidate profiles with the cues that fired. The model then confirms or
          edits it: sets `profiles` (one or more, mixable) and `design_types`
          (DesignType enum values), each with a quoted rationale.
  select  From the confirmed profile.json: core checklist + every guideline whose
          applies_to_design_types intersects the design types (whether or not a
          profile lists it) + the profiles' own checklist items. Writes
          checks/_checklist_todo.json, the worklist for prompts/assess_gaps.md,
          and the deterministic check names the profiles enable.

    python scripts/select_checklists.py detect WORK/PAPER
    python scripts/select_checklists.py select WORK/PAPER
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path

import yaml

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import SKILL_DIR, mark_stage, now_iso, read_json, write_json  # noqa: E402

PROFILES = SKILL_DIR / "references" / "profiles"
GUIDELINES = SKILL_DIR / "references" / "guidelines"


def load_yaml_dir(d: Path) -> dict[str, dict]:
    out = {}
    for f in sorted(d.glob("*.yaml")):
        y = yaml.safe_load(f.read_text())
        out[y["id"]] = y
    return out


def detect(w: Path) -> dict:
    text = (w / "parsed" / "fulltext.md").read_text().lower()
    cands = []
    for pid, p in load_yaml_dir(PROFILES).items():
        cues = (p.get("detect") or {}).get("cues", [])
        hits = {}
        for c in cues:
            n = len(re.findall(r"(?<![a-z0-9])" + re.escape(c.lower()) + r"(?![a-z0-9])", text))
            if n:
                hits[c] = n
        need = (p.get("detect") or {}).get("min_cue_hits", 3)
        cands.append({"id": pid, "distinct_cues": len(hits), "min_cue_hits": need, "meets_threshold": len(hits) >= need,
                      "cues": dict(sorted(hits.items(), key=lambda kv: -kv[1])[:15]),
                      "design_types_hint": (p.get("detect") or {}).get("design_types", [])})
    cands.sort(key=lambda c: -c["distinct_cues"])
    return {"status": "draft", "detected_at": now_iso(), "candidates": cands,
            "profiles": [c["id"] for c in cands if c["meets_threshold"] and c["id"] != "generic"][:3] or ["generic"],
            "design_types": [], "rationale": [],
            "_instructions": "Confirm `profiles` and fill `design_types` (DesignType enum) with a quoted rationale each, "
                             "then set status to 'confirmed' and run `select`. See prompts/classify_study.md."}


def select(w: Path) -> dict:
    prof = read_json(w / "extractions" / "profile.json")
    if not prof or prof.get("status") != "confirmed":
        sys.exit("extractions/profile.json is not confirmed; follow prompts/classify_study.md")
    profiles = load_yaml_dir(PROFILES)
    guides = load_yaml_dir(GUIDELINES)
    chosen = [profiles[p] for p in prof["profiles"] if p in profiles]
    unknown = [p for p in prof["profiles"] if p not in profiles]
    dts = set(prof.get("design_types", []))
    listed = {g for p in chosen for g in p.get("guidelines", [])}
    selected = ["core"]
    reasons = {"core": "always applies"}
    # A guideline applies when a confirmed profile lists it AND the study has one of its design
    # types (the generic profile admits any guideline by design type alone). profile.json may
    # add guidelines (`extra_guidelines`) or exclude them (`exclude_guidelines`: {id: reason}).
    generic = any(p["id"] == "generic" for p in chosen)
    extra = set(prof.get("extra_guidelines", []))
    excluded = prof.get("exclude_guidelines", {}) or {}
    for gid, g in guides.items():
        if gid == "core":
            continue
        inter = dts & set(g.get("applies_to_design_types", []))
        if gid in excluded:
            reasons[gid] = f"excluded: {excluded[gid]}"
            continue
        if gid in extra:
            selected.append(gid)
            reasons[gid] = "added in profile.json (extra_guidelines)"
        elif inter and (gid in listed or generic):
            selected.append(gid)
            reasons[gid] = f"design types {sorted(inter)}; " + ("listed by profile" if gid in listed else "generic profile")
    items = []
    for gid in selected:
        for it in guides[gid]["items"]:
            items.append({"checklist": gid, **it})
    for p in chosen:
        for it in p.get("checklist_items", []):
            items.append({"checklist": f"profile:{p['id']}", **it})
    checks = sorted({c for p in chosen for c in p.get("deterministic_checks", [])})
    weights = {}
    for p in chosen:
        for k, v in (p.get("rubric_weights") or {}).items():
            weights[k] = max(weights.get(k, 0), v)
    out = {"at": now_iso(), "profiles": [p["id"] for p in chosen], "unknown_profiles": unknown,
           "design_types": sorted(dts), "guidelines": selected, "selection_reasons": reasons,
           "deterministic_checks": checks, "rubric_weights": weights,
           "robustness_flags": sorted({f for p in chosen for f in p.get("robustness_flags", [])}),
           "repository_patterns": sorted({r for p in chosen for r in p.get("repository_patterns", [])}),
           "ontologies": sorted({o for p in chosen for o in p.get("ontologies", [])}),
           "n_items": len(items), "items": items}
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", choices=["detect", "select"])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    if a.cmd == "detect":
        out = detect(a.work)
        dest = a.work / "extractions" / "profile.json"
        prev = read_json(dest)
        if prev and prev.get("status") == "confirmed":
            print("profile.json already confirmed; writing the detection to extractions/profile.detected.json")
            dest = a.work / "extractions" / "profile.detected.json"
        write_json(dest, out)
        for c in out["candidates"]:
            print(f"  {c['id']:24s} cues={c['distinct_cues']:2d} (need {c['min_cue_hits']}) {list(c['cues'])[:8]}")
        print(f"proposed profiles: {out['profiles']}  -> confirm in {dest}")
        mark_stage(a.work, "classify", "draft")
    else:
        out = select(a.work)
        write_json(a.work / "checks" / "_checklist_todo.json", out)
        mark_stage(a.work, "classify", "done", guidelines=out["guidelines"], items=out["n_items"])
        print(f"profiles={out['profiles']} design_types={out['design_types']}")
        print(f"guidelines={out['guidelines']} items={out['n_items']} deterministic_checks={out['deterministic_checks']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
