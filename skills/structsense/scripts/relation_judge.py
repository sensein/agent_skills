"""Decide the SKOS relation between a term and its candidate classes, and measure the judge.

`run` takes the candidates the semantic index attached to unmapped items
(`semantic_candidates`, scripts/semantic_index.py) and asks a decision model ONE question per
(term, candidate) pair, choosing among fixed options; the model never writes an IRI:

    exact    the class means what the term means                       -> skos:exactMatch
    close    nearly the same, interchangeable in this text             -> skos:closeMatch
    broader  the class is more general (the term is one kind of it)    -> skos:broadMatch
    narrower the class is more specific than the term                  -> skos:narrowMatch
    related  associated, but neither the same nor a kind of the other  -> skos:relatedMatch
    none     unrelated

The default backend is orcd-llm `batch` on a decision model (Clef) with option-order
averaging and neutral keys (`--permute 3 --neutral-keys`), so each answer comes with
probabilities, the number of orders it was asked in, the spread and whether the top option
flipped. A flipped answer is undecided. Among candidates judged exact or close, the most
probable wins; only when there is none, the most probable broader or narrower one. It is
written with alignment_method `semantic_judged` and its relation as match_tier, the
probabilities kept on every candidate. A `related` judgment is recorded, never mapped. Nothing is accepted on probability alone unless the user sets
`semantic.judge.min_probability` (fitted out of sample, never on the items being judged).

`calibrate` measures the judge on cases whose answer is known from the ontology itself:
for sampled classes C that have an exact synonym, the term is that synonym and the candidate
is C (truth exact: exact or close is correct), a parent (broader), a child when C has one
(narrower) or a sibling (planted wrong: related or none is correct). The term's own text is
removed from what the judge is shown (the candidate's synonyms and parent labels), so no case
answers itself. It reports, per truth class, recall and precision, balanced accuracy and
macro-F1, the catch rate (siblings NOT judged exact/close), the false-rejection rate (true
matches judged neither exact nor close), how often a parent or child is accepted as a match,
the flip rate and the case counts. This is synthetic truth from ontology
structure; it says nothing about meaning-in-context errors, which need cases from papers.

    python -m scripts.relation_judge run work/result.json [--top 5]
    python -m scripts.relation_judge calibrate --sources cl uberon --n 200 --seed 0 -o calib.json
"""
from __future__ import annotations

import argparse
import json
import random
import subprocess
import sys
import tempfile
from collections import Counter, defaultdict
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import concept_mapping as cm  # noqa: E402

RELATIONS = {
    "exact": "The class means exactly what the term means here.",
    "close": "The class means nearly the same as the term; the two are interchangeable in this text.",
    "broader": "The class is more general than the term: what the term names is one kind or part of the class.",
    "narrower": "The class is more specific than the term: the class is one kind or part of what the term names.",
    "related": "The class is associated with the term but is neither the same thing nor a kind of it.",
    "none": "The class is unrelated to what the term means.",
}
SKOS = {"exact": "exactMatch", "close": "closeMatch", "broader": "broadMatch", "narrower": "narrowMatch",
        "related": "relatedMatch"}
# exact and close compete on probability; a broader/narrower mapping only when no candidate is
# exact or close; related is recorded on the candidate but never written as a mapping
GROUP = {"exact": 0, "close": 0, "broader": 1, "narrower": 1}
QUESTIONS = {"relation": {"type": "choice", "instructions": "How does the CANDIDATE CLASS relate to what the "
                          "TERM means in its CONTEXT? Read the class's definition and parents.",
                          "criteria": RELATIONS}}
DEFAULT_COMMAND = ["orcd-llm", "batch", "-m", "{model}", "-Q", "{questions}", "-i", "{input}", "-o", "{output}",
                   "--permute", "3", "--neutral-keys"]


def state(term: str, context: Optional[str], c: dict) -> str:
    lines = [f"TERM: {term}"]
    if context:
        lines.append(f"CONTEXT: {context}")
    lines.append(f"CANDIDATE CLASS: {c.get('ontology_label')} ({c.get('ontology')})")
    if c.get("synonyms"):
        lines.append("SYNONYMS: " + "; ".join(c["synonyms"]))
    if c.get("definition"):
        lines.append(f"DEFINITION: {c['definition']}")
    if c.get("parent_labels"):
        lines.append("PARENTS: " + "; ".join(c["parent_labels"]))
    return "\n".join(lines)


# ---------------------------------------------------------------- backends

def command_backend(cfg: dict) -> Callable[[list[dict]], dict[str, dict]]:
    """orcd-llm batch (or any command with the same JSONL contract): records in, answers out."""
    j = ((cfg.get("semantic") or {}).get("judge")) or {}
    command = j.get("command") or DEFAULT_COMMAND
    model = j.get("model", "clef")

    def run(records: list[dict]) -> dict[str, dict]:
        with tempfile.TemporaryDirectory() as t:
            q, i, o = Path(t) / "q.json", Path(t) / "in.jsonl", Path(t) / "out.jsonl"
            q.write_text(json.dumps(QUESTIONS))
            with open(i, "w") as fh:
                for r in records:
                    fh.write(json.dumps(r) + "\n")
            cmd = [c.replace("{questions}", str(q)).replace("{input}", str(i)).replace("{output}", str(o))
                   .replace("{model}", model) for c in command]
            subprocess.run(cmd, check=True)
            out = {}
            for line in o.read_text().splitlines():
                if line.strip():
                    d = json.loads(line)
                    out[str(d["id"])] = d  # the last line per id wins (orcd-llm appends on retry)
            return out
    return run


def relation_of(answer: dict) -> tuple[Optional[str], dict]:
    """(top relation or None when undecided, the relation answer)."""
    if not answer or answer.get("status") not in (None, "ok"):
        return None, {}
    a = (answer.get("answers") or {}).get("relation") or {}
    probs = a.get("probabilities") or {}
    if not probs or a.get("flipped"):
        return None, a
    return max(probs, key=probs.get), a


# ---------------------------------------------------------------- run on a result

def judge_items(items: list[dict], backend: Callable, top: int = 5, min_probability: Optional[float] = None,
                surface_key: str = "text") -> Counter:
    records, where = [], {}
    for i, it in enumerate(items):
        for j, c in enumerate((it.get("semantic_candidates") or [])[:top]):
            rid = f"i{i}c{j}"
            records.append({"id": rid, "state": state(cm._q(it, surface_key), it.get("sentence"), c)})
            where[rid] = (i, j)
    answers = backend(records) if records else {}
    counts = Counter()
    for i, it in enumerate(items):
        best = None
        judged = []
        for j, c in enumerate((it.get("semantic_candidates") or [])[:top]):
            rel, a = relation_of(answers.get(f"i{i}c{j}"))
            c["judge"] = {"relation": rel, **{k: a.get(k) for k in ("probabilities", "spread", "flipped", "orders")
                                              if k in a}}
            judged.append(c)
            if rel in GROUP:
                p = a["probabilities"][rel]
                if min_probability is not None and p < min_probability:
                    continue
                key = (GROUP[rel], -p)
                if best is None or key < best[0]:
                    best = (key, c, rel, p)
        if best:
            _, c, rel, p = best
            cm.ConceptMapper._apply(it, {
                "ontology_id": c["ontology_id"], "ontology_label": c.get("ontology_label"),
                "ontology": c.get("ontology"), "concept_mapping_provenance": "tool",
                "alignment_method": "semantic_judged", "mapping_source": f"trusted:{c['source']}",
                "ontology_match_type": "semantic", "match_tier": SKOS[rel], "score": round(p, 4)})
            counts[SKOS[rel]] += 1
        elif judged:
            counts["undecided_or_none"] += 1
    return counts


# ---------------------------------------------------------------- calibration

def calibration_cases(lex: "cm.Lexicon", sources: list[str], n: int, seed: int = 0) -> list[dict]:
    """Cases with known answers from ontology structure (see module doc)."""
    rng = random.Random(seed)
    db = lex.db()
    cases = []
    for src in sources:
        rows = db.execute("SELECT iri, prefix, label, definition, parents FROM classes WHERE source = ? "
                          "AND prefix IS NOT NULL AND label IS NOT NULL", (src,)).fetchall()
        info = {r[0]: r for r in rows}
        parents = {r[0]: [p for p in json.loads(r[4] or "[]") if p in info] for r in rows}
        children = defaultdict(list)
        for c, ps in parents.items():
            for p in ps:
                children[p].append(c)
        syn = defaultdict(list)
        for iri, key in db.execute("SELECT iri, key FROM terms WHERE source = ? AND match_type = 'exact_synonym'",
                                   (src,)):
            syn[iri].append(key)
        # leaves included; the term must differ from the label, so a synonym is required
        pool = [c for c in info if parents[c] and [x for x in syn[c] if x != cm.norm(info[c][2])]]
        rng.shuffle(pool)
        for c in pool[:n]:
            term = rng.choice([x for x in syn[c] if x != cm.norm(info[c][2])])
            p = rng.choice(parents[c])
            sibs = [s for s in children[p] if s != c]
            picks = [("exact", c), ("broader", p)]
            if children[c]:
                picks.append(("narrower", rng.choice(children[c])))
            if sibs:
                picks.append(("sibling", rng.choice(sibs)))
            hide = cm.norm(term)
            for truth, cand in picks:
                r = info[cand]
                cases.append({"truth": truth, "term": term, "class": c, "source": src,
                              "candidate": {"ontology_id": cand, "source": src, "ontology": r[1],
                                            "ontology_label": r[2], "definition": r[3],
                                            "parent_labels": [info[x][2] for x in parents[cand]
                                                              if cm.norm(info[x][2]) != hide][:5],
                                            "synonyms": [x for x in syn[cand] if x != hide]}})
    return cases


CORRECT = {"exact": {"exact", "close"}, "broader": {"broader"}, "narrower": {"narrower"},
           "sibling": {"related", "none"}}
ACCEPTED = {"exact", "close"}


def calibrate(cases: list[dict], backend: Callable) -> dict:
    records = [{"id": f"k{i}", "state": state(c["term"], None, c["candidate"])} for i, c in enumerate(cases)]
    answers = backend(records)
    conf: dict[str, Counter] = defaultdict(Counter)
    flips = 0
    for i, c in enumerate(cases):
        rel, a = relation_of(answers.get(f"k{i}"))
        flips += bool(a.get("flipped"))
        conf[c["truth"]][rel or "undecided"] += 1
        c["judged"] = rel
    per = {}
    for t, ok in CORRECT.items():
        tot = sum(conf[t].values())
        tp = sum(conf[t][x] for x in ok)
        pred = sum(conf[u][x] for u in CORRECT for x in ok)  # every case judged into t's correct set
        prec = tp / pred if pred else None
        rec = tp / tot if tot else None
        f1 = (2 * prec * rec / (prec + rec)) if prec and rec else (0.0 if tot else None)
        per[t] = {"n": tot, "recall": rec, "precision": prec, "f1": f1}
    recs = [v["recall"] for v in per.values() if v["recall"] is not None]
    f1s = [v["f1"] for v in per.values() if v["f1"] is not None]

    def rate(truths, judged_in):
        sel = [c for c in cases if c["truth"] in truths]
        return (sum(1 for c in sel if c["judged"] in judged_in) / len(sel)) if sel else None
    sib = rate({"sibling"}, ACCEPTED)
    exact_ok = rate({"exact"}, ACCEPTED)
    return {"n_cases": len(cases), "prevalence": {t: v["n"] / len(cases) for t, v in per.items()} if cases else {},
            "per_truth": per, "balanced_accuracy": sum(recs) / len(recs) if recs else None,
            "macro_f1": sum(f1s) / len(f1s) if f1s else None,
            "catch_rate": None if sib is None else 1 - sib, "n_planted_wrong": per["sibling"]["n"],
            "false_rejection_rate": None if exact_ok is None else 1 - exact_ok,
            "parent_or_child_accepted_rate": rate({"broader", "narrower"}, ACCEPTED),
            "flip_rate": flips / len(cases) if cases else None,
            "confusion": {t: dict(v) for t, v in conf.items()}}


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="relation_judge", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("run", help="judge the semantic candidates of a result's unmapped items")
    p.add_argument("result", type=Path)
    p.add_argument("-o", "--out", type=Path)
    p.add_argument("--top", type=int, default=5, help="candidates judged per item")
    p = sub.add_parser("calibrate", help="measure the judge on cases with known answers")
    p.add_argument("--sources", nargs="+", required=True, help="trusted ontology names (priority.md)")
    p.add_argument("--n", type=int, default=100, help="sampled classes per ontology (4 cases each)")
    p.add_argument("--seed", type=int, default=0)
    p.add_argument("-o", "--out", type=Path, required=True)
    a = ap.parse_args(argv)
    cfg = cm.load_config()
    backend = command_backend(cfg)
    if a.cmd == "run":
        res = json.loads(a.result.read_text())
        mp = ((cfg.get("semantic") or {}).get("judge") or {}).get("min_probability")
        total = Counter()
        for key, surf in (("entities", "entity"), ("key_terms", "term")):
            items = [it for it in res.get(key) or [] if it.get("semantic_candidates")
                     and it.get("concept_mapping_provenance") != "tool"]
            total += judge_items(items, backend, a.top, mp, surf)
        print(dict(total))
        (a.out or a.result).write_text(json.dumps(res, indent=1, ensure_ascii=False))
    else:
        lex = cm.Lexicon(cfg)
        cases = calibration_cases(lex, a.sources, a.n, a.seed)
        rep = calibrate(cases, backend)
        rep.update({"sources": a.sources, "n_per_source": a.n, "seed": a.seed,
                    "judge": (cfg.get("semantic") or {}).get("judge") or {"command": DEFAULT_COMMAND}})
        a.out.write_text(json.dumps({"report": rep, "cases": cases}, indent=1, ensure_ascii=False))
        print(json.dumps({k: rep[k] for k in ("n_cases", "balanced_accuracy", "macro_f1", "catch_rate",
                                              "false_rejection_rate", "flip_rate")}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
