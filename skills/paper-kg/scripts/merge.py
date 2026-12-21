#!/usr/bin/env python3
"""Merge per-stage PaperKG JSON fragments into one document and validate it.

Every file under extractions/ (except merged.json / verified.json) and checks/
is a *partial* PaperKG: the same top-level keys, local ids. Each fragment
declares the extraction run that produced it in `extraction_runs` (exactly one
run per fragment); records without `generated_by` inherit it. Fragments
written by the model that omit a run get one named after the file.

    python scripts/merge.py WORK/PAPER                 # -> extractions/merged.json + merge_report.json
    python scripts/merge.py --validate-only WORK/PAPER/extractions/20_methods.json   # one fragment
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import GEN_DIR, empirical_evidence, normalize_design_types, now_iso, read_json, say, write_json  # noqa: E402

SKIP = {"merged.json", "verified.json", "verification_report.json", "merge_report.json",
        "profile.json", "profile.detected.json", "quantity_index.json"}
# checks/ files that are work files, not fragments: instructions a script reads (check requests, table
# transcriptions) or logs it writes; a run block in one does not make its other keys records
CHECK_WORK_FILES = {"check_requests.json", "table_transcriptions.json", "review_log.json", "coverage_ledger.json"}
RDFMAP = read_json(GEN_DIR / "rdf_map.json")
EVIDENCED = {c for c, m in RDFMAP["classes"].items() if "EvidencedNode" in m["ancestors"]}


# evidence slots only the pipeline sets (verify_quotes.py / verify_check_quotes.py), never a fragment
PIPELINE_EVIDENCE_SLOTS = ("verification", "normalization", "char_start", "char_end")


def strip_supplied_verification(obj) -> int:
    """Remove every verification status and match offset a fragment supplies for its evidence, at any depth,
    so a fragment cannot mark its own quote as verified or judge-confirmed. Returns how many were removed."""
    n = 0
    if isinstance(obj, dict):
        for k, v in obj.items():
            if k in ("evidence", "citing_evidence") and isinstance(v, list):
                for ev in v:
                    if isinstance(ev, dict):
                        for slot in PIPELINE_EVIDENCE_SLOTS:
                            if slot in ev:
                                del ev[slot]
                                n += slot == "verification"
            else:
                n += strip_supplied_verification(v)
    elif isinstance(obj, list):
        for x in obj:
            n += strip_supplied_verification(x)
    return n


def container_classes() -> dict[str, str]:
    return {k: v["range"] for k, v in RDFMAP["slots"]["PaperKG"].items() if v["kind"] == "inlined"}


def json_validator():
    import jsonschema

    schema = read_json(GEN_DIR / "paper_kg.schema.json")
    cls = jsonschema.validators.validator_for(schema)
    return cls(schema)


def quiet_schema(e: str) -> str:
    """The console form of a schema error in confidential mode: the path only (jsonschema messages embed values),
    plus a fixed hint when the error is about claim_origin (the hint holds no paper text)."""
    where = e.split(": ", 1)[0]
    if "claim_origin" in e:
        return f"schema: at /{where}: {ORIGIN_HINT}"
    return f"schema: at /{where} (message withheld: confidential mode)"


def schema_errors(doc: dict, limit: int = 200) -> list[str]:
    v = json_validator()
    errs = []
    for e in sorted(v.iter_errors(doc), key=lambda e: list(e.absolute_path)):
        path = "/".join(str(p) for p in e.absolute_path)
        errs.append(f"{path}: {e.message[:300]}")
        if len(errs) >= limit:
            break
    return errs


ORIGIN_HINT = ("claims need claim_origin: run `local_llm.py origin WORK` (classifies only the claims missing it) "
               "or rerun pass E")


def fill_unknown_origin(kg: dict) -> list[str]:
    """A claim without claim_origin comes from a fragment written before the slot existed: it is set to "unknown"
    so the old work still merges, and shape I23 reports every such claim until it is classified."""
    ids = []
    for c in kg.get("claims", []) or []:
        if isinstance(c, dict) and not c.get("claim_origin"):
            c["claim_origin"] = "unknown"
            ids.append(str(c.get("id")))
    return [f"claims: {len(ids)} claim(s) without claim_origin set to unknown ({', '.join(ids[:10])}"
            f"{', ...' if len(ids) > 10 else ''}); {ORIGIN_HINT}"] if ids else []


def default_run(name: str, stage: str) -> dict:
    return {"id": f"run:{name}", "label": f"run {name}"[:60], "stage": stage,
            "started_at": now_iso(), "associated_agent": ["agent:host-model"]}


def fill_inlined(rec: dict, cls: str, run_id: str | None) -> None:
    """Give inlined objects a deterministic local id (<parent>/<slot>/<i>) and let
    inlined evidenced records inherit the parent's generating run."""
    for sname, val in list(rec.items()):
        meta = RDFMAP["slots"].get(cls, {}).get(sname)
        if not meta or meta["kind"] != "inlined":
            continue
        vals = val if isinstance(val, list) else [val]
        for i, v in enumerate(vals):
            if not isinstance(v, dict):
                continue
            if not v.get("id") and rec.get("id"):
                v["id"] = f"{rec['id']}/{sname}/{i}"
            child = meta["range"]
            if child in EVIDENCED and run_id and not v.get("generated_by"):
                v["generated_by"] = run_id
            fill_inlined(v, child, v.get("generated_by") or run_id)


# slots where a later declaration of the same record never conflicts: the first value is kept
KEEP_FIRST = {"generated_by", "label", "confidence", "extraction_method", "notes"}


def additive_merge(prev: dict, rec: dict, cls: str) -> dict | None:
    """The merge rule for a record declared again in a later fragment (e.g. a figure re-declared to add panels, a
    step re-declared to attach a parameter): slots the first declaration lacks are added, list slots are unioned
    (inlined objects appended with fresh ids, references deduplicated), and equal or keep-first slots
    (KEEP_FIRST) stay. Returns the merged record, or None when a scalar slot holds a different value (a real
    conflict: the later record is kept and the conflict reported, unless the fragment says `_overlay`)."""
    out = dict(prev)
    rid = prev.get("id")
    for k, v in rec.items():
        if k == "id" or k not in out:
            if k != "id":
                out[k] = v
            continue
        pv = out[k]
        if pv == v or k in KEEP_FIRST:
            continue
        if isinstance(pv, list) and isinstance(v, list):
            meta = RDFMAP["slots"].get(cls, {}).get(k) or {}
            merged = list(pv)
            if meta.get("kind") == "inlined":
                known = {x.get("id") for x in merged if isinstance(x, dict) and x.get("id")}
                strip = lambda x: {kk: vv for kk, vv in x.items() if kk not in ("id", "generated_by")}  # noqa: E731
                seen = [strip(x) for x in merged if isinstance(x, dict)]
                for x in v:
                    if not isinstance(x, dict):
                        continue
                    auto = str(x.get("id", "")).startswith(f"{rid}/{k}/")
                    if (x.get("id") and x.get("id") in known and not auto) or strip(x) in seen:
                        continue
                    x = dict(x)
                    if auto or not x.get("id"):
                        x["id"] = f"{rid}/{k}/{len(merged)}"
                    merged.append(x)
                    seen.append(strip(x))
            else:
                merged += [x for x in v if x not in merged]
            out[k] = merged
            continue
        return None
    return out


def merge_fragments(frags: list[tuple[str, dict]], paper_id: str) -> tuple[dict, list[str]]:
    cc = container_classes()
    out: dict = {"schema_version": "0.1.0", "paper_id": paper_id}
    seen: dict[str, tuple[str, dict]] = {}
    problems: list[str] = []
    agents = {"agent:host-model": {"id": "agent:host-model", "label": "host language model",
                                   "agent_kind": "language_model", "name": "host model"}}
    drops: dict[str, str] = {}
    for fname, frag in frags:
        for rid in frag.get("_drop") or []:
            drops[rid] = fname
        overlay = bool(frag.get("_overlay"))
        runs = frag.get("extraction_runs") or []
        if not runs:
            runs = [default_run(Path(fname).stem, Path(fname).stem)]
            frag["extraction_runs"] = runs
        run_id = runs[0]["id"]
        for a in frag.get("agents") or []:
            agents[a["id"]] = a
        for key, val in frag.items():
            if key in ("schema_version", "paper_id", "agents", "$schema", "_comment", "_drop", "_overlay"):
                continue
            if key not in cc:
                problems.append(f"{fname}: unknown top-level key {key!r}")
                continue
            recs = val if isinstance(val, list) else [val]
            for rec in recs:
                if not isinstance(rec, dict):
                    problems.append(f"{fname}:{key}: non-object record")
                    continue
                cls = cc[key]
                if cls in EVIDENCED and not rec.get("generated_by"):
                    rec["generated_by"] = run_id
                fill_inlined(rec, cls, rec.get("generated_by") or run_id)
                rid = rec.get("id")
                if rid in seen:
                    pf, prev = seen[rid]
                    if prev != rec and not overlay:
                        merged = additive_merge(prev, rec, cls)
                        if merged is not None:
                            rec = merged
                        else:
                            problems.append(f"duplicate id {rid!r} in {pf} and {fname} with different content (later "
                                            "kept; a later declaration may only add slots or list items, or set "
                                            "_overlay to replace)")
                    if key in ("publication", "reproducibility"):
                        out[key] = rec
                    else:
                        out[key] = [r for r in out.get(key, []) if r.get("id") != rid] + [rec]
                    seen[rid] = (fname, rec)
                    continue
                if rid:
                    seen[rid] = (fname, rec)
                if key in ("publication", "reproducibility"):
                    out[key] = rec
                else:
                    out.setdefault(key, []).append(rec)
    if drops:
        scrub(out, set(drops))
    used = {a for r in out.get("extraction_runs", []) for a in (r.get("associated_agent") or [])}
    out["agents"] = [a for a in agents.values() if a["id"] in used]
    return out, problems


def scrub(kg: dict, dropped: set[str]) -> None:
    """Remove records whose id is in `dropped` and every reference to them (review drops). An inlined object
    in a list (an entity's record link, a group count) whose single-valued reference to another record pointed
    at a dropped one goes with it: without that reference it states nothing, and a required slot would be left
    empty. Which slots are references comes from the schema (rdf_map): an Evidence object is never removed this
    way (its figure or table is where a record is stated), a value in a multivalued slot only leaves that list,
    and generated_by is provenance, not a reference. The ids of objects removed so are scrubbed in turn."""
    classes = container_classes()

    def clean(rec: dict, cls: str | None, gone: list) -> bool:
        """Clean in place; True when `rec` lost a single-valued record reference."""
        lost = False
        slots = RDFMAP["slots"].get(cls or "", {})
        for k in list(rec):
            v = rec[k]
            meta = slots.get(k) or {}
            if isinstance(v, str) and v in dropped and k != "id":
                del rec[k]
                lost = lost or (meta.get("kind") == "ref" and not meta.get("multivalued") and k != "generated_by")
            elif isinstance(v, list):
                child = meta.get("range") if meta.get("kind") == "inlined" else None
                kept = []
                for x in v:
                    if isinstance(x, str) and x in dropped:
                        continue
                    if isinstance(x, dict) and clean(x, child, gone) and child and child != "Evidence":
                        if x.get("id"):
                            gone.append(x["id"])
                        continue  # an inlined link whose target is gone
                    kept.append(x)
                rec[k] = kept
                if not rec[k]:
                    del rec[k]
            elif isinstance(v, dict):
                clean(v, meta.get("range") if meta.get("kind") == "inlined" else None, gone)
        return lost

    dropped = set(dropped)
    while True:
        gone: list = []
        for key, val in list(kg.items()):
            if isinstance(val, list):
                kg[key] = [r for r in val if not (isinstance(r, dict) and r.get("id") in dropped)]
                for r in kg[key]:
                    if isinstance(r, dict):
                        clean(r, classes.get(key), gone)
            elif isinstance(val, dict):  # publication, reproducibility
                clean(val, classes.get(key), gone)
        new = set(gone) - dropped
        if not new:
            break
        dropped |= new  # a removed inlined object may itself be referenced (a finding's concerns)
    kg["evidence_links"] = [l for l in kg.get("evidence_links", []) if l.get("link_subject") and l.get("link_object")]
    kg["findings"] = [f for f in kg.get("findings", []) if f.get("concerns")]
    for k in ("evidence_links", "findings"):
        if not kg[k]:
            del kg[k]


MAX_LABEL = 60  # I11 (schema/shapes/paper_kg/naming.ttl); checked here so a fragment fails before the graph does


def label_problems(kg: dict) -> list[str]:
    """Records (at any depth) whose label is longer than the I11 limit; ids and lengths only."""
    out = []

    def walk(x):
        if isinstance(x, dict):
            lab = x.get("label")
            if isinstance(lab, str) and len(lab) > MAX_LABEL:
                out.append(f"{x.get('id', '?')}: label is {len(lab)} characters (max {MAX_LABEL}; a label is a name, "
                           "put prose in statement_text, description or rationale)")
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
    walk({k: v for k, v in kg.items() if k not in ("extraction_runs", "agents")})
    return out


def dangling_refs(kg: dict, known: set[str] | None = None) -> list[str]:
    ids = set(known or ())

    def collect(rec, cls):
        if isinstance(rec, dict):
            if rec.get("id"):
                ids.add(rec["id"])
            for s, v in rec.items():
                m = RDFMAP["slots"].get(cls, {}).get(s)
                if m and m["kind"] == "inlined":
                    for x in (v if isinstance(v, list) else [v]):
                        collect(x, m["range"])

    cc = container_classes()
    for key, val in kg.items():
        if key in cc:
            for r in (val if isinstance(val, list) else [val]):
                collect(r, cc[key])
    out = []

    def check(rec, cls, path):
        if not isinstance(rec, dict):
            return
        for s, v in rec.items():
            m = RDFMAP["slots"].get(cls, {}).get(s)
            if not m:
                continue
            for i, x in enumerate(v if isinstance(v, list) else [v]):
                if m["kind"] == "ref" and isinstance(x, str) and x not in ids and not x.startswith("http"):
                    out.append(f"{path}.{s}: {x!r}")
                elif m["kind"] == "inlined":
                    check(x, m["range"], f"{path}.{s}[{i}]")

    for key, val in kg.items():
        if key in cc:
            for r in (val if isinstance(val, list) else [val]):
                check(r, cc[key], f"{key}:{r.get('id') if isinstance(r, dict) else '?'}")
    return out


def _comparable(a: str, b: str) -> tuple[datetime, datetime] | None:
    """Two ISO times, parsed, when they can be compared without assuming a time zone: both carry an offset, or
    neither does (then both were written on the same clock). None otherwise, or when either does not parse."""
    try:
        ta, tb = datetime.fromisoformat(str(a).replace("Z", "+00:00")), datetime.fromisoformat(str(b).replace("Z", "+00:00"))
    except ValueError:
        return None
    return (ta, tb) if (ta.tzinfo is None) == (tb.tzinfo is None) else None


def drop_late_starts(frag: dict, fname: str) -> list[str]:
    """A run cannot start after it ended. A run whose started_at is later than its own ended_at (both in the same
    fragment) holds at least one time that was not read from a clock; started_at is removed (the slot is optional;
    ended_at is kept) and the removal is returned as a problem. Decided from the fragment's content only. Record
    times (checked_at, retrieved_at) are not compared: scripts stamp a run's started_at when they write the fragment,
    which can be a second after the records they stamped first."""
    if not isinstance(frag, dict):
        return []
    out = []
    for r in frag.get("extraction_runs") or []:
        if not isinstance(r, dict) or "started_at" not in r or "ended_at" not in r:
            continue
        both = _comparable(r["started_at"], r["ended_at"])
        if both and both[0] > both[1]:
            out.append(f"{fname}: run {r.get('id')!r} started_at {r['started_at']} is after its ended_at "
                       f"{r['ended_at']}; started_at removed (write the actual time or leave it out)")
            del r["started_at"]
    return out


def late_start_notes(frag: dict, path: Path, fname: str) -> list[str]:
    """Notes only, nothing removed: a started_at later than the time the fragment file was last modified. A
    hand-written start time later than the audit stages that read the fragment, with no ended_at or a consistent
    one (issue 190), is not visible in the content; the file time is the only hint, and it is not reliable enough
    to remove anything (archives round it, copies may keep or reset it, file servers and time zones shift it)."""
    if not isinstance(frag, dict):
        return []
    try:
        written = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
    except OSError:
        return []
    out = []
    for r in frag.get("extraction_runs") or []:
        if not isinstance(r, dict) or "started_at" not in r:
            continue
        try:
            t = datetime.fromisoformat(str(r["started_at"]).replace("Z", "+00:00"))
        except ValueError:
            continue
        if t.tzinfo is not None and t > written:  # a time without offset is not compared (its zone is unknown)
            out.append(f"note: {fname}: run {r.get('id')!r} started_at {r['started_at']} is later than the file's "
                       f"modification time ({written.isoformat(timespec='seconds')}); kept, check that it was read "
                       "from a clock")
    return out


def load_fragments(w: Path, problems: list[str] | None = None) -> list[tuple[str, dict]]:
    frags = []
    for f in sorted((w / "extractions").glob("*.json")):
        if f.name in SKIP or f.name.startswith("_"):
            continue
        frag = read_json(f)
        strip_supplied_verification(frag)
        normalize_design_types(frag, str(f.relative_to(w)))
        late = drop_late_starts(frag, str(f.relative_to(w))) + late_start_notes(frag, f, str(f.relative_to(w)))
        if problems is not None:
            problems += late
        frags.append((str(f.relative_to(w)), frag))
    return frags


DESIGN_NA = "checklist_design_na.json"


# what the last rule_precedence() call did, for the report: {"dropped": [ids], "withheld": [evidence ids]}
LAST_PRECEDENCE: dict = {}


def rule_precedence(frags: list[tuple[str, dict]]) -> list[str]:
    """The design rule (checks/checklist_design_na.json, written by select_checklists.py select while the rule
    applies, removed when it does not) decides its items: a model ChecklistAssessment with the same id in another
    fragment (a stale checks/checklists.json from an assessment run before the rule applied) is dropped, with a
    note naming the ids. The rule file can itself be stale (select ran before the flow extracted empirical records):
    it is applied only when pkglib.empirical_evidence finds nothing in the other inputs; otherwise it is removed
    from the inputs (withheld) and the model records stay, with a note to re-run select. Edits `frags` in place;
    returns the dropped ids. LAST_PRECEDENCE records the outcome for the report."""
    LAST_PRECEDENCE.clear()
    rule = next((d for name, d in frags if Path(name).name == DESIGN_NA), None)
    if not rule:
        return []
    others: dict = {}
    for name, d in frags:
        if Path(name).name != DESIGN_NA and isinstance(d, dict):
            for k, v in d.items():
                if isinstance(v, list):
                    others.setdefault(k, []).extend(v)
    ev = [e["id"] for e in empirical_evidence(others)]
    if ev:
        frags[:] = [(n, d) for n, d in frags if Path(n).name != DESIGN_NA]
        LAST_PRECEDENCE["withheld"] = ev
        print(f"merge: the design rule ({DESIGN_NA}) is withheld: the inputs hold {len(ev)} empirical record(s) "
              f"({', '.join(ev)}); re-run select_checklists.py select", file=sys.stderr)
        return []
    na_ids = {r.get("id") for r in rule.get("checklist_assessments") or [] if isinstance(r, dict)}
    dropped = []
    for name, d in frags:
        if Path(name).name == DESIGN_NA or not isinstance(d.get("checklist_assessments"), list):
            continue
        keep = [r for r in d["checklist_assessments"] if not (isinstance(r, dict) and r.get("id") in na_ids)]
        dropped += [r["id"] for r in d["checklist_assessments"] if isinstance(r, dict) and r.get("id") in na_ids]
        d["checklist_assessments"] = keep
    LAST_PRECEDENCE["dropped"] = dropped
    if dropped:  # ids only
        print(f"merge: {len(dropped)} model checklist assessment(s) superseded by the design rule ({DESIGN_NA}): "
              + ", ".join(dropped), file=sys.stderr)
    return dropped


def load_kg_inputs(w: Path, inputs: list[Path] | None = None, time_notes: bool = False) -> dict:
    """Base document (verified > merged) plus checks/ and rubric fragments. A started_at after its run's ended_at is
    removed on every load; the removal, and the file-time notes (late_start_notes), are printed only with
    time_notes (build_graph.py, once per audit), not by every stage that loads the inputs."""
    state = read_json(w / "source" / "metadata.json", {})
    paper_id = state.get("paper_id")
    if inputs:
        frags = [(str(p), read_json(p)) for p in inputs]
        paper_id = paper_id or next((f.get("paper_id") for _, f in frags if f.get("paper_id")), None)
    else:
        base = w / "extractions" / "verified.json"
        if not base.exists():
            base = w / "extractions" / "merged.json"
        frags = [(str(base.relative_to(w)), read_json(base))]
        files = [base]
        for f in sorted((w / "checks").glob("*.json")):
            if f.name.endswith("_report.json") or f.name.startswith("_") or f.name in CHECK_WORK_FILES:
                continue
            d = read_json(f)
            if isinstance(d, dict) and any(k in container_classes() for k in d):
                frags.append((str(f.relative_to(w)), d))
                files.append(f)
        # the base document was cleaned and reported by merge.py; the checks/ fragments are checked here
        late = [p for f, (fname, d) in list(zip(files, frags))[1:]
                for p in drop_late_starts(d, fname) + late_start_notes(d, f, fname)]
    for fname, d in frags:
        normalize_design_types(d, fname)
    rule_precedence(frags)
    kg, problems = merge_fragments(frags, paper_id or w.name)
    if not inputs and time_notes:
        problems = late + problems
    if problems:
        for p in problems:
            print("merge:", p, file=sys.stderr)  # ids, file names and key names only
    return kg


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path, nargs="?")
    ap.add_argument("--validate-only", type=Path, help="validate one fragment against the JSON Schema and exit")
    a = ap.parse_args()
    if a.validate_only:
        frag = read_json(a.validate_only)
        kg, _ = merge_fragments([(str(a.validate_only), json.loads(json.dumps(frag)))], frag.get("paper_id") or "fragment")
        errs = schema_errors(kg)
        labels = label_problems(kg)
        # references resolve against every other fragment of the paper; ids reserved in
        # extractions/_idplan.json for passes still running are reported as pending, not errors
        work = a.work or next((p for p in a.validate_only.resolve().parents if (p / "extractions").is_dir()), None)
        known, planned = set(), set()
        if work:
            for f in list((work / "extractions").glob("*.json")) + list((work / "checks").glob("*.json")):
                if f.resolve() == a.validate_only.resolve() or f.name.startswith("_") or f.name in SKIP - {"verified.json"}:
                    continue
                d = read_json(f, {}) or {}
                if isinstance(d, dict):
                    for k, v in d.items():
                        for r in (v if isinstance(v, list) else [v]):
                            if isinstance(r, dict) and r.get("id"):
                                known.add(r["id"])
                                for c in r.get("cells", []) or []:
                                    if isinstance(c, dict) and c.get("id"):
                                        known.add(c["id"])
            plan = read_json(work / "extractions" / "_idplan.json", {}) or {}
            planned = {i for k, v in plan.items() if isinstance(v, dict) and k != "owners" for i in v}
        dang = dangling_refs(kg, known)
        pending = [d for d in dang if d.split(": ")[-1].strip("'") in planned]
        missing = [d for d in dang if d not in pending]
        for e in errs:  # jsonschema messages embed the offending value (a label, a quote)
            say("schema:", e, quiet=quiet_schema(e))
        for d in missing:
            print("dangling:", d)
        for lp in labels:
            print("label:", lp)
        print(f"{len(errs)} schema error(s); {len(missing)} unresolved reference(s); {len(labels)} label(s) too long; "
              f"{len(pending)} reference(s) to planned ids not yet written (pending)")
        return 1 if (errs or missing or labels) else 0
    meta = read_json(a.work / "source" / "metadata.json", {})
    late: list[str] = []
    frags = load_fragments(a.work, late)
    kg, problems = merge_fragments(frags, meta.get("paper_id") or a.work.name)
    problems = late + problems
    problems += fill_unknown_origin(kg)
    errs = schema_errors(kg)
    dangling = dangling_refs(kg)
    write_json(a.work / "extractions" / "merged.json", kg)
    counts = {k: len(v) for k, v in kg.items() if isinstance(v, list)}
    problems += [f"label: {lp}" for lp in label_problems(kg)]
    rep = {"fragments": [f for f, _ in frags], "counts": counts, "merge_problems": problems,
           "schema_errors": errs, "dangling_refs": dangling, "at": now_iso()}
    write_json(a.work / "extractions" / "merge_report.json", rep)
    print(json.dumps({"counts": counts, "merge_problems": len(problems), "schema_errors": len(errs),
                      "dangling_refs": len(dangling)}, indent=1))
    for e in (problems + errs + dangling)[:40]:
        say("  -", e, quiet=("  - " + quiet_schema(e)) if e in errs else f"  - {e}")
    return 1 if (errs or dangling) else 0


if __name__ == "__main__":
    raise SystemExit(main())
