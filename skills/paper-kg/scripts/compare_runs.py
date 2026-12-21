#!/usr/bin/env python3
"""Compare several paper-kg runs of the same paper: counts per record type, sentence coverage, and run-to-run
agreement.

Prints aggregates only (counts, overlap scores, coverage percentages), never quoted text, section names or labels,
so it is safe on a confidential paper.
Records of two runs match when their evidence spans overlap in the same source block (any overlap of the
character ranges); agreement per type is the F1 of matched records in both directions.

Agreement between runs is consistency, not accuracy: two runs can agree on the same mistake.

Sentence coverage is coverage.py's measure (a sentence is cited when a record's evidence overlaps it), per run,
plus how many Methods sentences every run left uncited: those are what the extraction systematically misses.

    python scripts/compare_runs.py RUN_WORKDIR [RUN_WORKDIR ...] [--label-by parent|name] [--json OUT]

Run labels come from the work directory's parent (ROOT/orcd1/PMID… -> orcd1) or its own name; labels that differ
only by digits form one group (orcd1, orcd2 -> orcd) and agreement is reported within and across groups.
"""
from __future__ import annotations

import argparse
import csv
import itertools
import json
import statistics
import sys
from collections import Counter
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from coverage import coverage  # noqa: E402

MODEL_TYPES = ["study_designs", "populations", "eligibility_criteria", "groups", "sample_sets", "materials",
               "variables", "process_steps", "parameters", "software", "datasets", "analyses", "results",
               "research_questions", "hypotheses", "claims", "limitations", "evidence_links", "assumptions"]
ORIGINS = ["this_study", "prior_literature", "mixed", "speculative"]
ORIGIN_TYPES = [f"claims:{o}" for o in ORIGINS]


def load(path: Path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def spans(rec: dict) -> set[tuple]:
    out = set()
    for e in rec.get("evidence") or []:
        if isinstance(e, dict) and e.get("block_id") is not None and e.get("char_start") is not None:
            out.add((e["block_id"], int(e["char_start"]), int(e["char_end"])))
    return out


def overlaps(a: set[tuple], b: set[tuple]) -> bool:
    return any(x[0] == y[0] and x[1] < y[2] and y[1] < x[2] for x in a for y in b)


def run_summary(w: Path) -> dict:
    v = load(w / "extractions" / "verified.json", {})
    recs = {t: [spans(r) for r in v.get(t) or [] if isinstance(r, dict)] for t in MODEL_TYPES}
    for o in ORIGINS:  # agreement per claim origin: this study's findings and cited work are judged apart
        recs[f"claims:{o}"] = [spans(c) for c in v.get("claims") or [] if isinstance(c, dict)
                               and c.get("claim_origin") == o]
    findings = []
    f = w / "report" / "findings.csv"
    if f.is_file():
        with open(f, newline="") as fh:
            for r in csv.DictReader(fh):
                findings.append((r.get("source") or "", r.get("type") or "", r.get("severity") or "",
                                 r.get("status") or ""))
    rubric = load(w / "checks" / "rubric_report.json", {})
    prof = load(w / "extractions" / "profile.json", {})
    val = next(iter(sorted((w / "graph").glob("*.validation.json"))), None)
    valj = load(val, {}) if val else {}
    claims = v.get("claims") or []
    doc = load(w / "parsed" / "document.json", None)
    cov, uncited = coverage(doc, v) if doc and v else ({}, [])
    return {
        "coverage": cov,
        "uncited_methods": {(u["block_id"], u["char_start"]) for u in uncited},
        "counts": {t: len(recs[t]) for t in MODEL_TYPES},
        "spans": recs,
        "findings": Counter(findings),
        "findings_by_source": Counter(s for s, *_ in findings),
        "rubric": rubric.get("weighted_total"),
        "rubric_max": rubric.get("max_total"),
        "profiles": sorted(prof.get("profiles") or prof.get("confirmed_profiles") or []),
        "claim_strength": Counter(c.get("claim_strength") for c in claims if isinstance(c, dict)),
        "claim_origin": Counter(c.get("claim_origin") for c in claims if isinstance(c, dict)),
        "claim_spans": [(spans(c), c.get("claim_origin")) for c in claims if isinstance(c, dict)],
        "conforms": valj.get("conforms"),
        "violations": valj.get("violations", valj.get("n_violations")),
    }


def f1(a: list[set], b: list[set]) -> float | None:
    a = [x for x in a if x]
    b = [x for x in b if x]
    if not a and not b:
        return None
    if not a or not b:
        return 0.0
    ra = sum(1 for x in a if any(overlaps(x, y) for y in b)) / len(a)
    rb = sum(1 for y in b if any(overlaps(y, x) for x in a)) / len(b)
    return 0.0 if ra + rb == 0 else 2 * ra * rb / (ra + rb)


def same_origin(a: list[tuple], b: list[tuple]) -> float | None:
    """Of the claims of run a that overlap a claim of run b, the share given the same claim_origin."""
    pairs = [(oa, next(ob for sb, ob in b if overlaps(sa, sb))) for sa, oa in a if sa and any(overlaps(sa, sb) for sb, _ in b)]
    return None if not pairs else sum(1 for x, y in pairs if x == y) / len(pairs)


def stat(xs: list[float]) -> str:
    xs = [x for x in xs if x is not None]
    if not xs:
        return "-"
    if len(xs) == 1:
        return f"{xs[0]:.2f}"
    return f"{statistics.mean(xs):.2f} [{min(xs):.2f}-{max(xs):.2f}]"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("runs", nargs="+", type=Path)
    ap.add_argument("--json", type=Path)
    ap.add_argument("--label-by", choices=["parent", "name"], default="parent")
    a = ap.parse_args()
    runs = {}
    for w in a.runs:
        label = w.parent.name if a.label_by == "parent" else w.name
        base, k = label, 2
        while label in runs:
            label, k = f"{base}#{k}", k + 1
        runs[label] = run_summary(w)
    labels = list(runs)
    kind = {l: "".join(ch for ch in l if not ch.isdigit()) for l in labels}

    print("## Counts per run\n")
    print("| type | " + " | ".join(labels) + " |")
    print("|---|" + "---:|" * len(labels))
    for t in MODEL_TYPES:
        print(f"| {t} | " + " | ".join(str(runs[l]["counts"][t]) for l in labels) + " |")
    print("| **all model records** | " + " | ".join(str(sum(runs[l]["counts"].values())) for l in labels) + " |")
    for key, name in (("rubric", "rubric total"), ("conforms", "graph conforms"), ("violations", "SHACL violations")):
        print(f"| {name} | " + " | ".join(str(runs[l][key]) for l in labels) + " |")
    srcs = sorted(set().union(*[runs[l]["findings_by_source"] for l in labels]))
    for s in srcs:
        print(f"| findings: {s or '(none)'} | " + " | ".join(str(runs[l]["findings_by_source"][s]) for l in labels)
              + " |")
    for key, name in (("methods", "Methods sentences cited"), ("total", "all sentences cited")):
        print(f"| {name} | " + " | ".join(
            (f"{runs[l]['coverage'][key]['cited']}/{runs[l]['coverage'][key]['sentences']} "
             f"({runs[l]['coverage'][key]['pct']}%)") if runs[l]["coverage"] else "-" for l in labels) + " |")
    common = set.intersection(*[runs[l]["uncited_methods"] for l in labels]) if labels else set()
    print("| profiles | " + " | ".join(",".join(runs[l]["profiles"]) or "-" for l in labels) + " |")
    print("| claim strength | " + " | ".join(
        ", ".join(f"{k}:{n}" for k, n in sorted(runs[l]["claim_strength"].items(), key=str)) or "-"
        for l in labels) + " |")
    print("| claim origin | " + " | ".join(
        ", ".join(f"{k}:{n}" for k, n in sorted(runs[l]["claim_origin"].items(), key=str)) or "-"
        for l in labels) + " |")

    groups = {}
    for x, y in itertools.combinations(labels, 2):
        g = "-".join(sorted({kind[x], kind[y]})) if kind[x] != kind[y] else f"{kind[x]} vs {kind[x]}"
        groups.setdefault(g, []).append((x, y))
    print("\n## Run-to-run agreement (evidence-span F1; mean [min-max] over pairs)\n")
    gnames = sorted(groups)
    print("| type | " + " | ".join(f"{g} (n={len(groups[g])})" for g in gnames) + " |")
    print("|---|" + "---:|" * len(gnames))
    out = {}
    for t in MODEL_TYPES + ORIGIN_TYPES + ["ALL"]:
        row = []
        for g in gnames:
            vals = []
            for x, y in groups[g]:
                if t == "ALL":
                    sx = [s for tt in MODEL_TYPES for s in runs[x]["spans"][tt]]
                    sy = [s for tt in MODEL_TYPES for s in runs[y]["spans"][tt]]
                else:
                    sx, sy = runs[x]["spans"][t], runs[y]["spans"][t]
                vals.append(f1(sx, sy))
            row.append(stat(vals))
            out.setdefault(t, {})[g] = vals
        print(f"| {t} | " + " | ".join(row) + " |")
    origin_agree = {g: [same_origin(runs[x]["claim_spans"], runs[y]["claim_spans"]) for x, y in groups[g]]
                    for g in gnames}
    print("| claim origin, same on matched claims | " + " | ".join(stat(origin_agree[g]) for g in gnames) + " |")
    out["claim_origin_same"] = origin_agree
    print(f"\nMethods sentences left uncited by every run: {len(common)} (a systematic gap: see "
          "prompts/extract_gaps.md; checks/_uncited_methods.json in each run lists them).")
    print("\nAgreement measures consistency between runs, not correctness: runs can agree on the same mistake.")
    if a.json:
        a.json.write_text(json.dumps({"labels": labels, "counts": {l: runs[l]["counts"] for l in labels},
                                      "rubric": {l: runs[l]["rubric"] for l in labels}, "agreement": out,
                                      "coverage": {l: {k: runs[l]["coverage"].get(k) for k in ("methods", "total")}
                                                   for l in labels},
                                      "uncited_methods_in_all_runs": len(common)},
                                     indent=1, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
