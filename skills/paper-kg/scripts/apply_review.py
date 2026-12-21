#!/usr/bin/env python3
"""S12: apply an independent review (checks/_review.json) as a logged overlay.

Operations (see prompts/judge_review.md):
  confirm      target                         -> note appended; candidate findings become confirmed
  set_status   target, finding_status, note   -> finding status changed (refuted needs evidence)
  set_severity target, severity, note         -> finding severity changed (old value kept in notes)
  note         target, note[, evidence]       -> annotation only; nothing else changes
  correct      target, slot, value, note      -> one slot changed; old value kept in notes
  drop         target, note                   -> record and every reference to it removed
  add_finding  record                         -> new Finding (generated_by_kind "reviewer")

Nothing in extractions/ or checks/ is edited. The result is checks/zz_review.json, a fragment
marked `_overlay` (its records replace earlier ones with the same id) with `_drop` ids and its
own ExtractionRun and reviewer Agent, so the graph records who changed what. Every operation,
applied or refused, is logged in checks/review_log.json.

Provenance (PROV-O): a changed record keeps generated_by (the run that first generated it) and
gains revised_by run:review (prov:wasInfluencedBy). run:review is informed_by (prov:wasInformedBy)
the runs that generated the records its operations name (targets, and the concerns of added
findings); when no operation names a known record, by every run of the graph it reviewed.

The review runs before the rubric, claim evidence and entity stages (run.py AUDIT), which rebuild
their records afterwards, so an overlay edit of one of those records is not applied here (an overlay
would replace the rebuilt record with a stale copy):
  - `correct` / `set_status` on a rubric score (`rubric:*`) is logged as `deferred`: score_rubric.py reads
    it from checks/_review.json and applies a valid `correct` itself (revised_by run:review);
  - any other edit of a rubric score, the reproducibility assessment, claim evidence (computed from the
    claims and their links: correct those instead) or an entity record is refused;
  - `drop` is applied to any record, these included: zz_review.json is the last checks/ fragment merged,
    so its drop list also removes records the later stages write.
run:review is never informed_by the runs of those later stages (run:rubric, run:claim-evidence,
run:entities-*): they run after the review, and the link would make a cycle in the run order.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from merge import container_classes, load_kg_inputs, merge_fragments, schema_errors  # noqa: E402
from pkglib import mark_stage, now_iso, read_json, say, write_json  # noqa: E402

RUN = "run:review"


MAX_LABEL = 60  # shapes/paper_kg/naming.ttl, I11
# containers rebuilt by stages that run after the review (run.py AUDIT: rubric, claim_evidence, entities)
LATER_STAGE_KEYS = {"rubric_scores": "rubric", "reproducibility": "rubric", "claim_evidence": "claim_evidence",
                    "entities": "entities", "entity_mentions": "entities", "entity_types": "entities"}


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    a = ap.parse_args()
    w = a.work
    rev = read_json(w / "checks" / "_review.json")
    if not rev:
        sys.exit("checks/_review.json not found; follow prompts/judge_review.md")
    out_p = w / "checks" / "zz_review.json"
    if out_p.exists():
        out_p.unlink()  # re-apply from scratch, never on top of an earlier overlay
    kg = load_kg_inputs(w)
    cc = container_classes()
    index: dict[str, tuple[str, dict]] = {}
    for key, recs in kg.items():
        if key in cc and isinstance(recs, list):
            for r in recs:
                if isinstance(r, dict) and r.get("id"):
                    index[r["id"]] = (key, r)
    reviewer = rev.get("reviewer") or {"id": "agent:judge", "label": "independent judge", "agent_kind": "language_model"}
    changed: dict[str, tuple[str, dict]] = {}
    drops, added, log = [], [], []

    named: set[str] = set()  # known record ids the operations name (for informed_by)
    revised: set[str] = set()  # ids an applied operation changed

    class Deferred(Exception):
        pass

    def later(tid, kind):
        key = index[tid][0] if tid in index else ("rubric_scores" if isinstance(tid, str) and tid.startswith("rubric:")
                                                  else None)
        if key not in LATER_STAGE_KEYS:
            return
        if key == "rubric_scores" and kind in ("correct", "set_status"):
            raise Deferred("applied by the rubric stage (score_rubric.py reads it from checks/_review.json)")
        hint = {"rubric_scores": " (correct a rubric score with `correct` on slot score or not_applicable)",
                "reproducibility": " (use checks/_rubric.json)",
                "claim_evidence": " (claim evidence is computed: correct the claim or its links instead)"}.get(key, "")
        raise ValueError(f"{key} records are rebuilt by the {LATER_STAGE_KEYS[key]} stage after the review{hint}")

    def rec_for(tid):
        if tid in changed:
            return changed[tid]
        if tid in index:
            key, r = index[tid]
            changed[tid] = (key, copy.deepcopy(r))
            return changed[tid]
        return None

    def note(r, text):
        r["notes"] = ((r.get("notes") + " | ") if r.get("notes") else "") + f"review ({RUN}): {text}"

    for i, op in enumerate(rev.get("operations", [])):
        kind, tid = op.get("op"), op.get("target")
        entry = {"i": i, "op": kind, "target": tid, "note": op.get("note")}
        if isinstance(tid, str) and tid in index:
            named.add(tid)
        try:
            if kind not in ("add_finding", "drop"):  # a new finding may concern any record; a drop applies last
                later(tid, kind)
            if kind == "add_finding":
                r = dict(op["record"])
                r.setdefault("generated_by_kind", "reviewer")
                r["generated_by"] = RUN
                if not r.get("id") or r["id"] in index or any(x.get("id") == r["id"] for x in added):
                    raise ValueError("add_finding needs a new, unique id")
                if not r.get("concerns"):  # a Finding names the node(s) it concerns (I8): the target, if it is one
                    if tid not in index:
                        raise ValueError("add_finding needs concerns (I8): the record(s) the finding is about")
                    r["concerns"] = [tid]
                named.update(c for c in r["concerns"] if isinstance(c, str) and c in index)
                if len(str(r.get("label") or "")) > MAX_LABEL:
                    raise ValueError(f"label longer than {MAX_LABEL} characters (I11): a label is a name; put the "
                                     "sentence in title or rationale")
                added.append(r)
                entry["status"] = "applied"
            elif kind == "drop":
                if tid not in index:
                    raise ValueError("unknown target")
                if not op.get("note"):
                    raise ValueError("drop needs a note")
                drops.append(tid)
                entry["status"] = "applied"
            else:
                got = rec_for(tid)
                if not got:
                    raise ValueError("unknown target")
                key, r = got
                if kind == "confirm":
                    if key == "findings" and r.get("finding_status") == "candidate":
                        r["finding_status"] = "confirmed"
                    note(r, f"confirmed. {op.get('note', '')}".strip())
                elif kind == "note":
                    if not op.get("note"):
                        raise ValueError("note needs a note")
                    note(r, op["note"])
                    if op.get("evidence"):
                        r["evidence"] = (r.get("evidence") or []) + op["evidence"]
                elif kind == "set_severity":
                    if key != "findings":
                        raise ValueError("set_severity applies to findings only")
                    sv = op.get("severity")
                    if sv not in ("critical", "major", "minor", "info"):
                        raise ValueError(f"bad severity {sv!r}")
                    if not op.get("note"):
                        raise ValueError("set_severity needs a note")
                    note(r, f"severity {r.get('severity')} -> {sv}. {op['note']}")
                    r["severity"] = sv
                elif kind == "set_status":
                    if key != "findings":
                        raise ValueError("set_status applies to findings only")
                    st = op.get("finding_status")
                    if st not in ("confirmed", "candidate", "not_checkable", "refuted"):
                        raise ValueError(f"bad finding_status {st!r}")
                    if not op.get("note"):
                        raise ValueError("set_status needs a note")
                    if st == "refuted" and not op.get("evidence") and r.get("generated_by_kind") != "deterministic_check":
                        raise ValueError("refuting a judgment finding needs evidence quotes")
                    note(r, f"status {r.get('finding_status')} -> {st}. {op['note']}")
                    r["finding_status"] = st
                    if op.get("evidence"):
                        r["evidence"] = (r.get("evidence") or []) + op["evidence"]
                elif kind == "correct":
                    slot = op.get("slot")
                    if not slot or slot in ("id", "generated_by"):
                        raise ValueError("correct needs a slot other than id/generated_by")
                    if not op.get("note"):
                        raise ValueError("correct needs a note")
                    if slot == "label" and len(str(op.get("value") or "")) > MAX_LABEL:
                        raise ValueError(f"label longer than {MAX_LABEL} characters (I11)")
                    old = r.get(slot)
                    r[slot] = op.get("value")
                    if op.get("evidence"):
                        r["evidence"] = (r.get("evidence") or []) + op["evidence"]
                    note(r, f"{slot} corrected from {json.dumps(old, ensure_ascii=False)} to "
                            f"{json.dumps(op.get('value'), ensure_ascii=False)}. {op['note']}")
                else:
                    raise ValueError(f"unknown op {kind!r}")
                revised.add(tid)
                entry["status"] = "applied"
        except Deferred as ex:
            entry["status"] = "deferred"
            entry["reason"] = str(ex)
        except (ValueError, KeyError, TypeError) as ex:
            entry["status"] = "refused"
            entry["reason"] = str(ex)
        log.append(entry)

    def runs_of(ids):
        return {index[t][1]["generated_by"] for t in ids if isinstance(index[t][1].get("generated_by"), str)}

    run_ids = {r.get("id") for r in kg.get("extraction_runs", []) if isinstance(r, dict)}
    # runs of the stages after the review (their records, or their stage) never inform it: no cycle in the run order
    after = runs_of(t for t, (key, _) in index.items() if key in LATER_STAGE_KEYS) | {
        r.get("id") for r in kg.get("extraction_runs", []) if isinstance(r, dict)
        and r.get("stage") in set(LATER_STAGE_KEYS.values())}
    informed = runs_of(named) - after or runs_of(index) - after  # nothing named: the review read the whole graph
    informed = sorted(x for x in informed if x in run_ids and x != RUN)
    run = {"id": RUN, "label": "independent review", "stage": "review", "started_at": now_iso(),
           "associated_agent": [reviewer["id"]]}
    if informed:
        run["informed_by"] = informed
    frag: dict = {"_overlay": True, "_drop": drops, "extraction_runs": [run], "agents": [reviewer]}
    for tid, (key, r) in changed.items():
        if tid in drops or tid not in revised:  # a refused operation changes nothing
            continue
        if RUN not in (r.get("revised_by") or []):
            r["revised_by"] = list(r.get("revised_by") or []) + [RUN]
        frag.setdefault(key, []).append(r)
    if added:
        frag.setdefault("findings", []).extend(added)
    probe, _ = merge_fragments([("zz_review.json", copy.deepcopy({k: v for k, v in frag.items() if k != "_drop"}))],
                               kg.get("paper_id") or w.name)
    errs = schema_errors(probe, limit=20)
    write_json(out_p, frag)
    counts = {}
    for e in log:
        k = f"{e['op']}:{e['status']}"
        counts[k] = counts.get(k, 0) + 1
    write_json(w / "checks" / "review_log.json", {"at": now_iso(), "counts": counts, "operations": log,
                                                   "coverage_gaps": rev.get("coverage_gaps", []), "schema_errors": errs})
    mark_stage(w, "review", "done", **{k.replace(":", "_"): v for k, v in counts.items()})
    print("review:", json.dumps(counts))
    for e in log:
        if e["status"] in ("refused", "deferred"):
            say(f"  {e['status']} op {e['i']} {e['op']} {e['target']}: {e['reason']}",
                quiet=f"  {e['status']} op {e['i']} {e['op']} {e['target']}")
    for e in errs:  # jsonschema messages embed the offending value
        say("  schema:", e, quiet=f"  schema: at /{e.split(': ', 1)[0]} (message withheld: confidential mode)")
    return 1 if errs else 0


if __name__ == "__main__":
    sys.exit(main())
