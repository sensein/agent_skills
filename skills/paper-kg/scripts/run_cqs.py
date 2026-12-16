#!/usr/bin/env python3
"""Run the competency questions in cqs/*.rq against a paper graph -> graph/<id>.cqs.json.

Each question is a SPARQL SELECT over the built Turtle. The answers show whether the graph
can answer what the skill promises (flow links, unsupported claims, open findings, missing
parameters, artifact access, provenance, figure-derived results, rubric basis).
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import SKILL_DIR, mark_stage, say, write_json  # noqa: E402


def main() -> int:
    from rdflib import Graph

    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("--show", type=int, default=3, help="rows to print per question")
    a = ap.parse_args()
    ttl = sorted((a.work / "graph").glob("*.ttl"))
    ttl = [t for t in ttl if not t.name.endswith((".shapes.ttl",))]
    if not ttl:
        sys.exit("no graph/*.ttl; run build_graph.py first")
    g = Graph().parse(ttl[0])
    out = {}
    for q in sorted((SKILL_DIR / "cqs").glob("*.rq")):
        text = q.read_text()
        title = text.splitlines()[0].lstrip("# ").strip()
        rows = [{str(k): (str(v) if v is not None else None) for k, v in r.asdict().items()} for r in g.query(text)]
        out[q.stem] = {"question": title, "n": len(rows), "rows": rows}
        print(f"{q.stem}: {len(rows)} row(s) — {title}")
        for r in rows[: a.show]:
            say("   ", {k: (v[:70] if isinstance(v, str) else v) for k, v in r.items()})  # rows carry labels and quotes
    write_json(ttl[0].with_name(ttl[0].name[: -len(ttl[0].suffix)] + ".cqs.json"), out)
    mark_stage(a.work, "cqs", "done", questions=len(out), empty=[k for k, v in out.items() if not v["n"]])
    return 0


if __name__ == "__main__":
    sys.exit(main())
