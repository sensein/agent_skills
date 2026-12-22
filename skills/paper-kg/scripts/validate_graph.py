#!/usr/bin/env python3
"""Gate a paper-kg Turtle file: LinkML-generated SHACL + invariant SHACL + graph checks.

Layers (all on by default):
  1. SHACL generated from the LinkML schema (closed shapes, cardinality, datatypes,
     enum membership as SKOS concept IRIs), with the class hierarchy as the
     ontology graph and RDFS inference.
  2. Invariant SHACL modules (schema/shapes/, listed in manifest.json): the reusable
     core (evidence locates something and is verified; provenance; rationales; short
     labels; ontology-term syntax) and paper-kg's flow, audit and binding modules.
  3. Graph checks: no blank nodes; every SKOS concept used exists in the
     generated vocabulary; one connected component (warning).
  4. Optional --check-ols: every pkg:ontologyTerm CURIE resolves in EBI OLS4.

Exit 0 = conforms, 1 = violations, 2 = usage error. Writes <stem>.validation.json.

    python scripts/validate_graph.py graph/PAPER.ttl [--check-ols] [--shapes FILE]

--shapes validates against a shapes file instead of this skill's modules, e.g. the
graph/PAPER.shapes.ttl written next to a graph (what a consumer without the skill uses).
A shapes file runs SPARQL over the data: treat one from elsewhere like code.
"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import GEN_DIR, confidential, mark_stage, now_iso, shacl_rule_of as rule_of, shape_modules, write_json  # noqa: E402

try:
    import pyshacl
    from rdflib import RDF, BNode, Graph, Literal, URIRef
except ImportError:  # pragma: no cover
    sys.exit("rdflib and pyshacl are required: pip install 'rdflib>=7,<8' pyshacl")

PKGV = "https://brainkb.org/paper-kg/vocab/"


def load_shapes(path: Path | None = None) -> Graph:
    g = Graph()
    if path is not None:
        return g.parse(path)
    for m in shape_modules():
        g.parse(m["path"], format="turtle")
    return g


def ontology_graph() -> Graph:
    g = Graph()
    g.parse(GEN_DIR / "class_hierarchy.ttl")
    return g


def shacl(data: Graph, shapes: Path | None = None) -> tuple[bool, list[dict]]:
    sg = load_shapes(shapes)
    # a shipped shapes file carries the class hierarchy itself; use it as the ontology graph too
    conforms, rg, _ = pyshacl.validate(data, shacl_graph=sg, ont_graph=sg if shapes else ontology_graph(),
                                       inference="rdfs", advanced=True, allow_warnings=True)
    SH = "http://www.w3.org/ns/shacl#"
    out = []
    for r in rg.subjects(RDF.type, URIRef(SH + "ValidationResult")):
        def one(p):
            v = rg.value(r, URIRef(SH + p))
            return None if v is None else str(v)
        out.append({"focus": one("focusNode"), "path": one("resultPath"), "value": one("value"),
                    "message": one("resultMessage"), "severity": (one("resultSeverity") or "").rsplit("#", 1)[-1],
                    "component": (one("sourceConstraintComponent") or "").rsplit("#", 1)[-1]})
    violations = [o for o in out if o["severity"] == "Violation"]
    return (len(violations) == 0), out


def graph_checks(data: Graph) -> tuple[list[str], list[str]]:
    errors, warnings = [], []
    bn = {n for t in data for n in (t[0], t[2]) if isinstance(n, BNode)}
    if bn:
        errors.append(f"{len(bn)} blank node(s): every node must have a kb: IRI")
    vocab = Graph().parse(GEN_DIR / "paper_kg_skos.ttl")
    known = {str(s) for s in vocab.subjects()}
    used = {str(o) for o in data.objects() if isinstance(o, URIRef) and str(o).startswith(PKGV)}
    for u in sorted(used - known):
        errors.append(f"SKOS concept not in vocabulary: {u}")
    # connectivity (ignore rdf:type and literals)
    adj = defaultdict(set)
    nodes = set()
    for s, p, o in data:
        if p == RDF.type or isinstance(o, Literal) or str(o).startswith(PKGV):
            nodes.add(s)
            continue
        adj[s].add(o)
        adj[o].add(s)
        nodes.update((s, o))
    seen, comps = set(), 0
    for n in nodes:
        if n in seen:
            continue
        comps += 1
        stack = [n]
        while stack:
            x = stack.pop()
            if x in seen:
                continue
            seen.add(x)
            stack.extend(adj[x] - seen)
    if comps > 1:
        warnings.append(f"graph has {comps} connected components (expected 1): some records lost their provenance links")
    return errors, warnings


def check_ols(data: Graph, warnings: list[str] | None = None) -> list[str]:
    """Terms OLS4 does not know are errors. A network failure (timeout, DNS, non-JSON reply) is not a statement
    about the term: it is logged as a warning and validation goes on."""
    import requests

    out = []
    for o in set(data.objects(None, URIRef("https://brainkb.org/paper-kg/ontologyTerm"))):
        iri = str(o)
        try:
            r = requests.get("https://www.ebi.ac.uk/ols4/api/terms", params={"iri": iri}, timeout=30)
            found = r.status_code == 200 and bool(r.json().get("_embedded"))
            unreachable = r.status_code >= 429
        except (requests.RequestException, ValueError, AttributeError) as e:
            found, unreachable = False, type(e).__name__
        if unreachable:
            if warnings is not None:
                warnings.append(f"ontologyTerm {iri} not checked: OLS4 unreachable "
                                f"({unreachable if isinstance(unreachable, str) else f'HTTP {r.status_code}'})")
        elif not found:
            out.append(f"ontologyTerm {iri} not found in OLS4")
    return out


def validate(ttl: Path, ols: bool = False, shapes: Path | None = None) -> dict:
    data = Graph().parse(ttl)
    conforms, results = shacl(data, shapes)
    errors, warnings = graph_checks(data)
    if ols:
        errors += check_ols(data, warnings)
    by_msg = defaultdict(int)
    by_rule = defaultdict(int)
    for r in results:
        if r["severity"] == "Violation":
            by_msg[(r["message"] or r["component"])[:160]] += 1
            by_rule[rule_of(r)] += 1
    rep = {"file": str(ttl), "triples": len(data), "shacl_conforms": conforms,
           "violations": sum(1 for r in results if r["severity"] == "Violation"),
           "violation_summary": dict(sorted(by_msg.items(), key=lambda kv: -kv[1])),
           "violations_by_rule": dict(sorted(by_rule.items(), key=lambda kv: -kv[1])),
           "results": results[:500], "graph_errors": errors, "graph_warnings": warnings,
           "conforms": conforms and not errors, "validated_at": now_iso(),
           "shapes": str(shapes) if shapes else [m["version_iri"] for m in shape_modules()]}
    return rep


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("ttl", type=Path, help="graph .ttl file or a paper work directory")
    ap.add_argument("--check-ols", action="store_true")
    ap.add_argument("--quiet", action="store_true")
    ap.add_argument("--shapes", type=Path, help="validate against this shapes file instead of the skill's modules")
    a = ap.parse_args()
    work = a.ttl if a.ttl.is_dir() else None
    if a.ttl.is_dir():  # a paper work directory: validate its graph
        cands = [t for t in sorted((a.ttl / "graph").glob("*.ttl")) if not t.name.endswith(".shapes.ttl")]
        if not cands:
            print(f"no graph/*.ttl under {a.ttl}", file=sys.stderr)
            return 2
        a.ttl = cands[0]
    if not a.ttl.exists():
        print(f"no such file: {a.ttl}", file=sys.stderr)
        return 2
    rep = validate(a.ttl, a.check_ols, a.shapes)
    write_json(a.ttl.with_name(a.ttl.name[: -len(a.ttl.suffix)] + ".validation.json"), rep)
    if work is not None and not a.shapes:
        mark_stage(work, "validate", "done" if rep["conforms"] else "failed", conforms=rep["conforms"],
                   violations=rep["violations"], graph_errors=len(rep["graph_errors"]),
                   by_rule=rep["violations_by_rule"])
    print(f"{a.ttl}: {rep['triples']} triples; SHACL conforms={rep['shacl_conforms']} "
          f"({rep['violations']} violations); graph errors={len(rep['graph_errors'])}")
    if not a.quiet and not confidential():  # SHACL messages can embed literal values
        for msg, n in list(rep["violation_summary"].items())[:30]:
            print(f"  {n:4d} x {msg}")
        for e in rep["graph_errors"] + rep["graph_warnings"]:
            print("  -", e)
    return 0 if rep["conforms"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
