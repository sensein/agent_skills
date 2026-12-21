#!/usr/bin/env python3
"""S4: propose domain profiles from text cues, then select the checklists to apply.

  detect  Count each profile's cue phrases (word-bounded, case-insensitive) in
          parsed/fulltext.md and write a DRAFT extractions/profile.json listing
          candidate profiles with the cues that fired. The model then confirms or
          edits it: sets `profiles` (one or more, mixable) and `design_types`
          (DesignType enum values), each with a quoted rationale.
  select  From the confirmed profile.json: core checklist + every guideline whose
          applies_to_design_types intersects the design types and that a confirmed
          profile lists (any, for the generic profile) + the profiles' own checklist
          items. A guideline marked `requires_ml` (ML-REPRO) also needs evidence that
          machine learning is involved (see ml_evidence), decided at the first select and
          kept (ml_decision); new contradicting evidence adds it with a flag. Writes
          checks/_checklist_todo.json, the worklist for prompts/assess_gaps.md,
          and the deterministic check names the profiles enable.
          A guideline marked `select_by_design_type: true` applies whenever the
          design types meet its applies_to_design_types, whichever profiles were
          confirmed. An item listing `not_applicable_to_design_types` is set
          not_applicable by rule when EVERY confirmed design type is in that list
          (an analytic study has no sampled units to randomize, blind or
          preregister): it leaves the worklist and is written, with the rule as
          its rationale, to checks/checklist_design_na.json. Consistency guard: when every
          confirmed design type is analytic but the extracted graph (verified.json or
          merged.json, once the flow has run) holds empirical records (pkglib.empirical_evidence:
          populations, sample sets, groups, ethics/consent statements, analyses other than a
          test-free numerical verification, statistic values other than a numerical check's),
          the rule is withheld: those items stay on the worklist,
          the contradicting records are listed under `design_na_withheld`, and run_checks raises
          design_classification_consistent. A re-run of select (the audit runs it first, and
          local_llm assess before reading the worklist) applies this as soon as the graph exists.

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
from pkglib import (SKILL_DIR, analytic_designs, empirical_evidence, extracted_kg, load_profile, mark_stage, now_iso,  # noqa: E402
                    read_json, write_json)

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
                      "cues": dict(sorted(hits.items(), key=lambda kv: -kv[1])),
                      "design_types_hint": (p.get("detect") or {}).get("design_types", [])})
    cands.sort(key=lambda c: -c["distinct_cues"])
    return {"status": "draft", "detected_at": now_iso(), "candidates": cands,
            "profiles": [c["id"] for c in cands if c["meets_threshold"] and c["id"] != "generic"] or ["generic"],
            "design_types": [], "rationale": [],
            "_instructions": "Confirm `profiles` and fill `design_types` (DesignType enum) with a quoted rationale each, "
                             "then set status to 'confirmed' and run `select`. See prompts/classify_study.md."}


# A guideline with `requires_ml: true` (ML-REPRO) applies only when machine learning is involved, whatever the
# design type: a simulation or benchmark without a learned model is covered by core. Evidence, any of:
ML_PROFILE = "computational_ml"
ML_DESIGN_TYPES = {"prediction_model"}
ML_ANALYSIS_TYPES = {"classification", "clustering", "dimensionality_reduction"}
ML_ENTITY_TYPES = {"model_or_architecture"}
# a regression counts as machine learning when it is used to predict: a validation scheme (any analysis with one
# counts already) or a result of it carrying a prediction/validation metric (StatisticKind values)
PREDICTION_METRICS = {"auc", "accuracy", "precision", "recall", "sensitivity", "specificity", "f1", "error_rate", "rmse"}


def ml_evidence(w: Path, prof: dict) -> list[str]:
    """Why the study involves machine learning (empty when nothing says so): the confirmed computational_ml
    profile, a prediction_model design type, an extracted Analysis of an ML type or with a validation scheme, or an
    entity mention of an ML model type. Each reason names its source."""
    why = []
    if ML_PROFILE in (prof.get("profiles") or []):
        why.append(f"profile {ML_PROFILE} confirmed")
    if ML_DESIGN_TYPES & set(prof.get("design_types") or []):
        why.append(f"design type {sorted(ML_DESIGN_TYPES & set(prof.get('design_types') or []))}")
    kg = read_json(w / "extractions" / "verified.json") or read_json(w / "extractions" / "merged.json") or {}
    an = [a["id"] for a in kg.get("analyses", []) or [] if a.get("id") and
          (a.get("analysis_type") in ML_ANALYSIS_TYPES or a.get("validation_scheme"))]
    if an:
        why.append(f"{len(an)} ML analysis record(s) (type {sorted(ML_ANALYSIS_TYPES)} or a validation scheme)")
    regs = {a["id"] for a in kg.get("analyses", []) or [] if a.get("id") and a.get("analysis_type") == "regression"}
    pred, kinds = set(), set()
    for r in kg.get("results", []) or []:
        by = r.get("produced_by") or []
        by = [by] if isinstance(by, str) else by
        km = {v.get("statistic_kind") for v in r.get("values") or [] if isinstance(v, dict)} & PREDICTION_METRICS
        if km and regs & set(by):
            pred |= regs & set(by)
            kinds |= km
    if pred:
        why.append(f"{len(pred)} regression analysis record(s) with a prediction/validation metric ({', '.join(sorted(kinds))})")
    ments = (read_json(w / "entities" / "mentions.json", {}) or {}).get("mentions", []) or []
    n = sum(1 for m in ments if m.get("type") in ML_ENTITY_TYPES)
    if n:
        why.append(f"{n} entity mention(s) of type {sorted(ML_ENTITY_TYPES)}")
    return why


def select(w: Path) -> dict:
    prof = load_profile(w) or None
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
    ml_why = ml_evidence(w, prof)
    # The ML decision is frozen at the first select (it runs at classification, before the analyses are extracted)
    # and stored with its reasons in the worklist. A later select keeps it; when new evidence contradicts a "no ML"
    # decision, ML-REPRO is added with a flag and a note, its items marked as added on re-selection, never left
    # silently unassessed.
    prev = (read_json(w / "checks" / "_checklist_todo.json", {}) or {}).get("ml_decision")
    frozen = prev or {"machine_learning": bool(ml_why), "reasons": ml_why, "at": now_iso()}
    contradicted = bool(prev) and not frozen.get("machine_learning") and bool(ml_why)
    notes: list[str] = []
    readded: set[str] = set()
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
            if g.get("requires_ml") and not frozen.get("machine_learning") and not contradicted:
                reasons[gid] = (f"not selected: design types {sorted(inter)} match, but no machine learning is involved "
                                f"(no {ML_PROFILE} profile, prediction_model design, ML analysis or ML model entity)")
                continue
            selected.append(gid)
            reasons[gid] = f"design types {sorted(inter)}; " + ("listed by profile" if gid in listed else "generic profile")
            if g.get("requires_ml") and contradicted:
                reasons[gid] += (f"; FLAG: added at re-selection: the first select ({frozen.get('at')}) found no machine "
                                 f"learning, but new evidence contradicts it: {'; '.join(ml_why)}")
                notes.append(f"{gid} added at re-selection on new machine-learning evidence; its items are on the "
                             f"worklist (added_on_reselect) and must be assessed before the audit is complete")
                readded.add(gid)
            elif g.get("requires_ml"):
                reasons[gid] += f"; machine learning (decided at the first select): {'; '.join(frozen.get('reasons') or [])}"
                if prev and not ml_why:
                    reasons[gid] += "; the current evidence no longer shows machine learning, the frozen decision is kept"
    # guidelines that apply by design type alone (e.g. the theory checklist), kept apart from the profile rule above
    for gid, g in guides.items():
        if g.get("select_by_design_type") and gid not in selected and gid not in excluded:
            inter = dts & set(g.get("applies_to_design_types", []))
            if inter:
                selected.append(gid)
                reasons[gid] = f"design types {sorted(inter)}; selected by design type (select_by_design_type)"
    # the consistency guard (module docstring): empirical records in the graph withhold the design rule
    contradicting = empirical_evidence(extracted_kg(w)) if analytic_designs(dts) else []
    items, design_na, withheld = [], [], []
    for gid in selected:
        for it in guides[gid]["items"]:
            entry = {"checklist": gid, **it, **({"added_on_reselect": True} if gid in readded else {})}
            na_for = set(entry.pop("not_applicable_to_design_types", None) or [])
            if dts and na_for and dts <= na_for:
                (withheld if contradicting else design_na).append(entry)
            else:
                items.append(entry)
    items += withheld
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
           "ml_decision": frozen, "notes": notes, "n_items": len(items), "items": items}
    if withheld:
        out["design_na_withheld"] = {
            "reason": "every confirmed design type is analytic, but the extracted graph holds empirical records; the "
                      "not-applicable rule is withheld and these items stay on the worklist",
            "items": [{"checklist": it["checklist"], "id": it["id"]} for it in withheld],
            "contradicting": contradicting}
    if design_na:
        out["design_not_applicable"] = [{"checklist": it["checklist"], "id": it["id"]} for it in design_na]
    out["_design_na_items"] = design_na
    return out


NA_RUN = "run:select-checklists"


def design_na_fragment(design_na: list[dict], dts: list[str]) -> dict:
    """ChecklistAssessment records (verdict not_applicable, computed) for items the confirmed design types rule out."""
    recs = []
    for it in design_na:
        item_id = str(it["id"]).split(":")[-1]
        recs.append({"id": f"ca:{it['checklist']}:{item_id}", "label": f"{it['checklist']} {item_id}"[:60],
                     "checklist": it["checklist"], "item_id": item_id, "item_text": it.get("text", ""),
                     "verdict": "not_applicable", "extraction_method": "computed", "generated_by": NA_RUN,
                     "rationale": f"Rule: every confirmed design type ({', '.join(dts)}) is in this item's "
                                  f"not_applicable_to_design_types; the item concerns sampled units, allocation or "
                                  f"statistical inference, which a deterministic analytic study does not have."})
    return {"extraction_runs": [{"id": NA_RUN, "label": "checklist selection", "stage": "classify",
                                 "started_at": now_iso(), "associated_agent": ["agent:paper-kg"]}],
            "agents": [{"id": "agent:paper-kg", "label": "paper-kg scripts", "agent_kind": "software"}],
            "checklist_assessments": recs}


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
        design_na = out.pop("_design_na_items")
        write_json(a.work / "checks" / "_checklist_todo.json", out)
        na_path = a.work / "checks" / "checklist_design_na.json"
        if design_na:
            write_json(na_path, design_na_fragment(design_na, out["design_types"]))
            print(f"{len(design_na)} item(s) not applicable by design type -> {na_path.relative_to(a.work)}")
        elif na_path.exists():
            na_path.unlink()  # a stale rule result from an earlier design classification
        held = out.get("design_na_withheld")
        if held:  # ids and counts only (confidential papers included)
            print(f"{len(held['items'])} item(s) kept on the worklist: the design types are analytic but the graph holds "
                  f"{len(held['contradicting'])} empirical record(s): {', '.join(c['id'] for c in held['contradicting'])}")
        mark_stage(a.work, "classify", "done", guidelines=out["guidelines"], items=out["n_items"])
        print(f"profiles={out['profiles']} design_types={out['design_types']}")
        print(f"guidelines={out['guidelines']} items={out['n_items']} deterministic_checks={out['deterministic_checks']}")
        for n in out["notes"]:
            print("note:", n)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
