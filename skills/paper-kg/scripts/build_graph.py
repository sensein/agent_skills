#!/usr/bin/env python3
"""Assemble a PaperKG JSON (local ids) into RDF: Turtle + JSON-LD, deterministic IRIs.

Input is the merged, verified JSON (extractions/verified.json, plus checks/*.json
and the rubric). Every record with a local `id` gets a kb:<uuid5> IRI minted from
'<class>|<paper>|paper-kg|<local id>'; inlined objects without an id get one
derived from their parent. Reference slots are resolved by local id. Enum values
become SKOS concept IRIs (schema/generated/paper_kg_skos.ttl). The PaperKG
envelope is not emitted.

The model never writes Turtle: this script is the only writer, so every node is
structurally right. Problems (dangling references, unknown enum values, unknown
slots, duplicate ids) are fatal unless --allow-dangling.

    python scripts/build_graph.py WORK/PAPER [--in extra.json ...] [--out-stem graph/PAPER]
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import GEN_DIR, SKILL_VERSION, mint_iri, read_json, say, shape_modules, write_json, now_iso  # noqa: E402
from merge import load_kg_inputs  # noqa: E402

try:
    from rdflib import RDF, XSD, Dataset, Graph, Literal, Namespace, URIRef
except ImportError:  # pragma: no cover
    sys.exit("rdflib is required: pip install 'rdflib>=7,<8'")

RDFMAP = read_json(GEN_DIR / "rdf_map.json")


class BuildError(Exception):
    pass


# An address slot (ADDRESS_SLOTS only: never ontology terms, SKOS matches, ORCID, ROR or funder ids, which must be
# known CURIEs) that holds a bare registry accession or a scheme-less address: each form has exactly one canonical
# address, so it is expanded (and the expansion recorded as a warning) instead of failing I12.
ADDRESS_SLOTS = {"source_url"}
BARE_ADDRESSES = [
    (re.compile(r"^NCT\d{8}$"), "https://clinicaltrials.gov/study/{0}"),
    (re.compile(r"^10\.\d{4,9}/[^\s<>\"#?]+$"), "https://doi.org/{0}"),
    (re.compile(r"^GSE\d{3,}$"), "https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={0}"),
    (re.compile(r"^phs\d{6}(\.v\d+(\.p\d+)?)?$"), "https://www.ncbi.nlm.nih.gov/projects/gap/cgi-bin/study.cgi?study_id={0}"),
    (re.compile(r"^PRJNA\d{3,}$"), "https://www.ncbi.nlm.nih.gov/bioproject/{0}"),
    (re.compile(r"^(SRP|SRR)\d{3,}$"), "https://www.ncbi.nlm.nih.gov/sra?term={0}"),
    (re.compile(r"^ds\d{6}$"), "https://openneuro.org/datasets/{0}"),
    (re.compile(r"^www\.[\w-]+(\.[\w-]+)+(/\S*)?$"), "https://{0}"),
]


def bare_address(v: str) -> str | None:
    v = v.strip()
    for pat, tpl in BARE_ADDRESSES:
        if pat.match(v):
            return tpl.format(v)
    return None


class Builder:
    def __init__(self, paper_key: str, rdf_map: dict = RDFMAP):
        self.paper = paper_key
        self.m = rdf_map
        self.g = Graph()
        for p, ns in self.m["prefixes"].items():
            if p not in ("linkml",):
                self.g.bind(p, Namespace(ns))
        self.ids: dict[str, str] = {}
        self.top_ids: set[str] = set()
        self.problems: list[str] = []
        self.warnings: list[str] = []

    # ---------------- pass 1: mint
    def _mint(self, rec: dict, cls: str, parent_local: str | None, slot: str | None, idx: int) -> None:
        local = rec.get("id")
        if local and parent_local is not None and "/" in local and not local.startswith("http") \
                and not local.startswith(f"{parent_local}/"):
            # a path id minted under another record (an evidence item copied from a record into
            # a finding or link): re-mint it under its new owner
            local = None
        if local and parent_local is not None and "/" not in local and not local.startswith("http") \
                and (local in self.top_ids or local in self.ids):
            # a nested record given the id of another record (a group count carrying its group's
            # id): keep the reference slot, re-mint this record under its owner
            self.warnings.append(f"{cls} under {parent_local!r} reused id {local!r}; re-minted")
            local = None
        if not local:
            if parent_local is None:
                self.problems.append(f"{cls} record without id: {json.dumps(rec)[:120]}")
                return
            local = f"{parent_local}/{slot}/{idx}"
            rec["id"] = local
        if local.startswith("http"):
            iri = local
        else:
            if local in self.ids:
                self.problems.append(f"duplicate local id {local!r}")
            iri = mint_iri(cls.lower(), self.paper, local)
        self.ids[local] = iri
        for sname, val in rec.items():
            meta = self.m["slots"].get(cls, {}).get(sname)
            if not meta or meta["kind"] != "inlined":
                continue
            vals = val if isinstance(val, list) else [val]
            for i, v in enumerate(vals):
                if isinstance(v, dict):
                    self._mint(v, meta["range"], local, sname, i)

    # ---------------- pass 2: emit
    def _ref(self, v: str, ctx: str) -> URIRef | None:
        if not isinstance(v, str):
            self.problems.append(f"{ctx}: reference must be a string id, got {v!r}")
            return None
        if v in self.ids:
            return URIRef(self.ids[v])
        if v.startswith("http://") or v.startswith("https://"):
            return URIRef(v)
        self.problems.append(f"{ctx}: dangling reference {v!r}")
        return None

    def _emit(self, rec: dict, cls: str) -> URIRef:
        subj = URIRef(self.ids[rec["id"]])
        cmeta = self.m["classes"][cls]
        self.g.add((subj, RDF.type, URIRef(cmeta["uri"])))
        smeta = self.m["slots"].get(cls, {})
        for sname, val in rec.items():
            if sname == "id" or val is None or val == [] or val == "":
                continue
            meta = smeta.get(sname)
            if meta is None:
                self.problems.append(f"{cls}.{sname}: not a slot of {cls}")
                continue
            pred = URIRef(meta["uri"])
            vals = val if isinstance(val, list) else [val]
            if len(vals) > 1 and not meta["multivalued"]:
                self.problems.append(f"{cls}.{sname}: single-valued slot got a list")
            for v in vals:
                ctx = f"{rec['id']}.{sname}"
                if meta["kind"] == "inlined":
                    if not isinstance(v, dict):
                        self.problems.append(f"{ctx}: expected an object")
                        continue
                    self.g.add((subj, pred, self._emit(v, meta["range"])))
                elif meta["kind"] == "ref":
                    o = self._ref(v, ctx)
                    if o is not None:
                        self.g.add((subj, pred, o))
                elif meta["kind"] == "enum":
                    iri = self.m["enums"][meta["range"]].get(str(v))
                    if iri is None:
                        self.problems.append(f"{ctx}: {v!r} is not in enum {meta['range']}")
                        continue
                    self.g.add((subj, pred, URIRef(iri)))
                else:
                    o = self._literal(v, meta, ctx)
                    if o is not None:
                        self.g.add((subj, pred, o))
        return subj

    def _literal(self, v, meta: dict, ctx: str) -> Literal | URIRef | None:
        xsd = meta.get("xsd")
        rng = meta["range"]
        if rng in ("uri", "uriorcurie"):
            iri = self._expand(str(v))
            address = ctx.rsplit(".", 1)[-1] in ADDRESS_SLOTS
            if iri is None and address and (iri := bare_address(str(v))):
                self.warnings.append(f"{ctx}: bare accession or address expanded to {iri}")
            if iri is None and address:
                # not an address at all (a local file path, a phrase): leave the slot out, recorded, rather than
                # fail the whole build; ontology terms and identifiers below still fail I12
                self.warnings.append(f"{ctx}: not an address, left out of the graph: {str(v)[:80]!r}")
                return None
            if iri is None:
                self.problems.append(f"{ctx}: I12: {v!r} is neither an IRI nor a CURIE with a known prefix")
                return Literal(str(v))
            return URIRef(iri)
        if rng == "boolean":
            if not isinstance(v, bool):
                self.problems.append(f"{ctx}: expected boolean, got {v!r}")
            return Literal(bool(v), datatype=XSD.boolean)
        if rng == "integer":
            if isinstance(v, bool) or not isinstance(v, int):
                self.problems.append(f"{ctx}: expected integer, got {v!r}")
                return Literal(str(v))
            return Literal(int(v), datatype=XSD.integer)
        if rng in ("float", "double", "decimal"):
            if isinstance(v, bool) or not isinstance(v, (int, float)):
                self.problems.append(f"{ctx}: expected number, got {v!r}")
                return Literal(str(v))
            return Literal(float(v), datatype=XSD.double if rng == "double" else XSD.float)
        if rng == "datetime":
            return Literal(str(v), datatype=XSD.dateTime)
        if xsd and xsd != str(XSD.string):
            return Literal(v, datatype=URIRef(xsd))
        return Literal(str(v))

    def _expand(self, v: str) -> str | None:
        if re.match(r"^https?://\S+$", v):
            return v
        m = re.match(r"^([A-Za-z][A-Za-z0-9_.-]*):([A-Za-z0-9_.-]+)$", v)
        if not m:
            return None
        pfx, local = m.groups()
        if pfx in self.m["prefixes"]:
            return self.m["prefixes"][pfx] + local
        if re.match(r"^[A-Z][A-Za-z]+$", pfx) and re.match(r"^\d+$", local):
            return f"http://purl.obolibrary.org/obo/{pfx}_{local}"   # OBO Foundry convention
        return None

    def build(self, kg: dict) -> Graph:
        top = self.m["slots"]["PaperKG"]
        items = []
        for key, val in kg.items():
            meta = top.get(key)
            if meta is None:
                if key not in ("schema_version", "paper_id", "$schema"):
                    self.problems.append(f"PaperKG.{key}: unknown container key")
                continue
            if meta["kind"] != "inlined":
                continue
            for v in (val if isinstance(val, list) else [val]):
                if isinstance(v, dict):
                    items.append((v, meta["range"]))
        self.top_ids = {rec["id"] for rec, _ in items if isinstance(rec.get("id"), str)}
        for rec, cls in items:
            self._mint(rec, cls, None, None, 0)
        for rec, cls in items:
            if rec.get("id") in self.ids:
                self._emit(rec, cls)
        return self.g


def out_path(stem: Path, suffix: str) -> Path:
    """<stem><suffix>, appended (never Path.with_suffix): paper ids such as arXiv_2401.12345 contain dots."""
    return stem.with_name(stem.name + suffix)


def link_reference_list(kg: dict) -> None:
    """The publication lists every Reference in its reference list (pkg:referenceListEntry), so a reference
    no located sentence cites is still connected to the paper. Replaces any value: the list is derived."""
    pub = kg.get("publication")
    refs = [r["id"] for r in kg.get("references") or [] if isinstance(r, dict) and isinstance(r.get("id"), str)]
    if isinstance(pub, dict) and pub.get("id"):
        if refs:
            pub["reference_list"] = refs
        else:
            pub.pop("reference_list", None)


def build(kg: dict, out_stem: Path, allow_dangling: bool = False) -> dict:
    link_reference_list(kg)
    paper_key = (kg.get("publication") or {}).get("doi") or kg["paper_id"]
    b = Builder(paper_key)
    g = b.build(kg)
    fatal = [p for p in b.problems if not (allow_dangling and "dangling" in p)]
    report = {"paper_key": paper_key, "triples": len(g), "nodes": len(b.ids),
              "problems": b.problems, "warnings": b.warnings, "built_at": now_iso()}
    out_stem.parent.mkdir(parents=True, exist_ok=True)
    write_json(out_path(out_stem, ".build.json"), report)
    write_json(out_path(out_stem, ".idmap.json"), b.ids)
    if fatal:
        raise BuildError("\n".join(fatal[:50]) + (f"\n... {len(fatal)} problems" if len(fatal) > 50 else ""))
    graph_iri = describe_graph(g, kg, paper_key, b.ids)
    report["graph_iri"] = graph_iri
    report["conforms_to"] = [m["version_iri"] for m in shape_modules()]
    report["triples"] = len(g)  # counted again: the graph description is added after the first count
    write_json(out_path(out_stem, ".build.json"), report)
    g.serialize(out_path(out_stem, ".ttl"), format="turtle")
    g.serialize(out_path(out_stem, ".jsonld"), format="json-ld", indent=1)
    write_shapes(g, graph_iri, out_stem)
    return report


DCT = Namespace("http://purl.org/dc/terms/")
PROV = Namespace("http://www.w3.org/ns/prov#")
DCMITYPE = Namespace("http://purl.org/dc/dcmitype/")


def graph_node_iri(paper_key: str) -> str:
    return mint_iri("Graph", paper_key, "graph")


def describe_graph(g: Graph, kg: dict, paper_key: str, ids: dict) -> str:
    """Add the node that describes the graph: what it is about and which shapes it conforms to."""
    node = URIRef(graph_node_iri(paper_key))
    g.bind("dcterms", DCT)
    g.add((node, RDF.type, PROV.Entity))
    g.add((node, RDF.type, DCMITYPE.Dataset))
    g.add((node, DCT.hasVersion, Literal(f"paper-kg {SKILL_VERSION}")))
    pub = (kg.get("publication") or {}).get("id")
    if pub and pub in ids:
        g.add((node, DCT.subject, URIRef(ids[pub])))
    for m in shape_modules():
        g.add((node, DCT.conformsTo, URIRef(m["version_iri"])))
    return str(node)


def write_shapes(data: Graph, graph_iri: str, out_stem: Path) -> None:
    """<stem>.shapes.ttl: every shape module plus the class hierarchy; <stem>.trig: data + modules as named graphs."""
    union = Graph()
    ds = Dataset()
    for p, ns in data.namespaces():
        union.bind(p, ns)
        ds.bind(p, ns)
    dg = ds.graph(URIRef(graph_iri))
    for t in data:
        dg.add(t)
    for m in shape_modules():
        mg = Graph().parse(m["path"], format="turtle")
        named = ds.graph(URIRef(m["version_iri"]))
        for t in mg:
            union.add(t)
            named.add(t)
    hier = Graph().parse(GEN_DIR / "class_hierarchy.ttl", format="turtle")
    hg = ds.graph(URIRef("https://brainkb.org/paper-kg/shapes/paper_kg/class_hierarchy"))
    for t in hier:
        union.add(t)
        hg.add(t)
    union.serialize(out_path(out_stem, ".shapes.ttl"), format="turtle")
    ds.serialize(out_path(out_stem, ".trig"), format="trig")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path, help="paper work directory")
    ap.add_argument("--in", dest="inputs", type=Path, nargs="*", help="explicit PaperKG JSON inputs (default: verified + checks + rubric)")
    ap.add_argument("--out-stem", type=Path)
    ap.add_argument("--allow-dangling", action="store_true")
    a = ap.parse_args()
    kg = load_kg_inputs(a.work, a.inputs, time_notes=True)  # start-time notes once per audit, here
    stem = a.out_stem or (a.work / "graph" / kg["paper_id"])
    link_reference_list(kg)
    write_json(a.work / "graph" / f"{kg['paper_id']}.paperkg.json", kg)
    try:
        rep = build(kg, stem, a.allow_dangling)
    except BuildError as e:
        say(f"BUILD FAILED\n{e}", quiet=f"BUILD FAILED ({len(str(e).splitlines())} problem line(s); text withheld: "
            "confidential mode)", file=sys.stderr)
        return 1
    print(f"built {out_path(stem, '.ttl')}: {rep['triples']} triples, {rep['nodes']} nodes")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
