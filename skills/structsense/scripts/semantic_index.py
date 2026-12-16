"""Semantic candidate retrieval over the trusted ontologies: exact keys, BM25 and embeddings, fused.

The trusted lexicon (scripts/concept_mapping.py `index`) holds every class of every
enabled ontology with its label, match keys, definition and named parents. This module adds
two searches over the SAME classes, so nothing per term goes to a remote API:

  bm25    SQLite FTS5 over label + every match key + definition (built by `index`)
  dense   embeddings of "label; synonyms; definition", one vector per class, computed once
          per ontology file and embedding model and cached next to the lexicon
          (lexicon/emb/<source>__<model>.npy, float16, L2-normalized)

and fuses them with the exact-key lookup by reciprocal-rank fusion (score = sum 1/(k + rank)).
Label routing and each ontology's label scope filter candidates BEFORE ranking, as for the
exact lookup. A fused candidate is never accepted on its own: candidates go to the relation
judge (scripts/relation_judge.py), which decides the SKOS relation, or stay unmapped.

Embeddings come from any OpenAI-compatible /v1/embeddings server (vLLM, orcd-llm's served
model, ...) or from a command that reads JSONL {id, text} and writes JSONL {id, embedding};
both are set in concept_mapping.json `semantic.embedding`. Without an embedding backend the
dense signal is skipped and said so; exact + bm25 still run.

    python -m scripts.semantic_index build [--only cl uberon]      # embed stale ontologies
    python -m scripts.semantic_index search "Ammon's horn" --label BrainRegion
    python -m scripts.semantic_index status
"""
from __future__ import annotations

import argparse
import json
import logging
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Callable, Optional

sys.path.insert(0, str(Path(__file__).resolve().parent))
import concept_mapping as cm  # noqa: E402

logger = logging.getLogger("semantic_index")

DOC_FORMAT = 1  # what a class's embedded text is made of; bump when doc_text changes


def doc_text(label: str, keys: list[str], definition: Optional[str]) -> str:
    syn = [k for k in dict.fromkeys(keys) if k and k != cm.norm(label or "")]
    parts = [label or ""] + ([", ".join(syn)] if syn else []) + ([definition] if definition else [])
    return "; ".join(p for p in parts if p)


def _slug(s: str) -> str:
    return re.sub(r"[^A-Za-z0-9.-]+", "-", s).strip("-")[:80]


# ---------------------------------------------------------------- embedders

class Embedder:
    name = "none"

    def embed(self, texts: list[str], kind: str = "doc"):  # -> np.ndarray (n, d), L2-normalized
        raise NotImplementedError


class OpenAIEmbedder(Embedder):
    """POST {base_url}/embeddings — vLLM, TEI and others speak this."""

    def __init__(self, base_url: str, model: str, api_key: Optional[str] = None, batch_size: int = 256,
                 query_prefix: str = "", doc_prefix: str = "", timeout: int = 300):
        self.base_url, self.model, self.api_key = base_url.rstrip("/"), model, api_key
        self.batch_size, self.query_prefix, self.doc_prefix, self.timeout = batch_size, query_prefix, doc_prefix, timeout
        self.name = model

    def embed(self, texts, kind="doc"):
        import numpy as np
        import requests

        pre = self.query_prefix if kind == "query" else self.doc_prefix
        out = []
        for i in range(0, len(texts), self.batch_size):
            chunk = [pre + t for t in texts[i:i + self.batch_size]]
            h = {"Authorization": f"Bearer {self.api_key}"} if self.api_key else {}
            r = requests.post(f"{self.base_url}/embeddings", json={"model": self.model, "input": chunk},
                              headers=h, timeout=self.timeout)
            r.raise_for_status()
            data = sorted(r.json()["data"], key=lambda d: d["index"])
            out.append(np.asarray([d["embedding"] for d in data], dtype="float32"))
        return _normalize(np.concatenate(out) if out else np.zeros((0, 1), dtype="float32"))


class CommandEmbedder(Embedder):
    """A command that reads JSONL {id, text} and writes JSONL {id, embedding}.
    `{input}`, `{output}` and `{model}` in the command are replaced."""

    def __init__(self, command: list[str], model: str = "", query_prefix: str = "", doc_prefix: str = "",
                 query_command: Optional[list[str]] = None):
        self.command, self.model, self.query_prefix, self.doc_prefix = command, model, query_prefix, doc_prefix
        self.query_command = query_command  # e.g. orcd-llm embed ... --prompt query
        self.name = model or Path(command[0]).name

    def embed(self, texts, kind="doc"):
        import numpy as np

        pre = self.query_prefix if kind == "query" else self.doc_prefix
        with tempfile.TemporaryDirectory() as t:
            inp, outp = Path(t) / "in.jsonl", Path(t) / "out.jsonl"
            with open(inp, "w") as fh:
                for i, x in enumerate(texts):
                    fh.write(json.dumps({"id": str(i), "text": pre + x}) + "\n")
            base = self.query_command if kind == "query" and self.query_command else self.command
            cmd = [c.replace("{input}", str(inp)).replace("{output}", str(outp)).replace("{model}", self.model)
                   for c in base]
            subprocess.run(cmd, check=True)
            vec = {}
            with open(outp) as fh:
                for line in fh:
                    if line.strip():
                        d = json.loads(line)
                        vec[str(d["id"])] = d["embedding"]
            missing = [i for i in range(len(texts)) if str(i) not in vec]
            if missing:
                raise RuntimeError(f"embedding command returned no vector for {len(missing)} of {len(texts)} texts")
            return _normalize(np.asarray([vec[str(i)] for i in range(len(texts))], dtype="float32"))


def _normalize(m):
    import numpy as np

    n = np.linalg.norm(m, axis=1, keepdims=True)
    n[n == 0] = 1.0
    return m / n


def make_embedder(cfg: dict) -> Optional[Embedder]:
    e = ((cfg.get("semantic") or {}).get("embedding")) or {}
    kind = e.get("backend")
    if kind == "openai":
        url = os.environ.get(e.get("base_url_env") or "STRUCTSENSE_EMBED_URL") or e.get("base_url")
        if not url:
            return None
        return OpenAIEmbedder(url, e.get("model", ""), os.environ.get(e.get("api_key_env") or "STRUCTSENSE_EMBED_KEY"),
                              int(e.get("batch_size", 256)), e.get("query_prefix", ""), e.get("doc_prefix", ""))
    if kind == "command" and e.get("command"):
        return CommandEmbedder(list(e["command"]), e.get("model", ""), e.get("query_prefix", ""), e.get("doc_prefix", ""),
                               list(e["query_command"]) if e.get("query_command") else None)
    return None


# ---------------------------------------------------------------- index

class SemanticIndex:
    def __init__(self, cfg: Optional[dict] = None, embedder: Optional[Embedder] = None,
                 trusted: Optional["cm.TrustedMapper"] = None):
        self.cfg = cfg or cm.load_config()
        self.scfg = self.cfg.get("semantic") or {}
        self.trusted = trusted or cm.TrustedMapper(self.cfg)
        self.lex = self.trusted.lexicon
        self.embedder = embedder if embedder is not None else make_embedder(self.cfg)
        self.emb_dir = self.lex.dir / "emb"
        self._mats: dict[str, Optional[tuple]] = {}

    # -- storage
    def _paths(self, source: str) -> tuple[Path, Path]:
        base = self.emb_dir / f"{source}__{_slug(self.embedder.name)}"
        return base.with_suffix(".npy"), base.with_suffix(".json")

    def _wanted_sig(self, source: str) -> Optional[str]:
        st = self.lex.status().get(source)
        e = self.embedder
        cmd = getattr(e, "command", None)
        return json.dumps([DOC_FORMAT, st["signature"], e.name, getattr(e, "doc_prefix", ""), cmd]) if st else None

    def stale(self) -> list[str]:
        if self.embedder is None:
            return []
        out = []
        for s in self.trusted.available():
            npy, meta = self._paths(s.name)
            m = json.loads(meta.read_text()) if meta.exists() else {}
            if not npy.exists() or m.get("signature") != self._wanted_sig(s.name):
                out.append(s.name)
        return out

    def class_docs(self, source: str) -> tuple[list[str], list[str], list[str]]:
        """(iris, prefixes, texts) for every mappable class of one ontology."""
        db = self.lex.db()
        keys: dict[str, list[str]] = {}
        for iri, key in db.execute("SELECT iri, key FROM terms WHERE source = ? AND prefix IS NOT NULL "
                                   "ORDER BY iri", (source,)):
            keys.setdefault(iri, []).append(key)
        iris, prefixes, texts = [], [], []
        for iri, prefix, label, definition in db.execute(
                "SELECT iri, prefix, label, definition FROM classes WHERE source = ? AND prefix IS NOT NULL "
                "ORDER BY iri", (source,)):
            iris.append(iri)
            prefixes.append(prefix)
            texts.append(doc_text(label, keys.get(iri, []), definition))
        return iris, prefixes, texts

    def build(self, only: Optional[list[str]] = None, progress: Callable[[str], None] = print,
              chunk: int = 20000) -> dict:
        import numpy as np

        if self.embedder is None:
            raise SystemExit("no embedding backend: set semantic.embedding in concept_mapping.json "
                             "(backend openai + base_url / STRUCTSENSE_EMBED_URL, or backend command)")
        self.trusted.available()
        self.emb_dir.mkdir(parents=True, exist_ok=True)
        done = {}
        for name in self.stale():
            if only and name not in only:
                continue
            iris, prefixes, texts = self.class_docs(name)
            progress(f"embedding {name}: {len(texts)} classes with {self.embedder.name}")
            parts = []  # float16 per chunk: a large ontology is never held as one float32 matrix
            for i in range(0, len(texts), chunk):
                parts.append(self.embedder.embed(texts[i:i + chunk], "doc").astype("float16"))
            mat = np.concatenate(parts) if parts else np.zeros((0, 1), "float16")
            npy, meta = self._paths(name)
            np.save(npy, mat)
            meta.write_text(json.dumps({"signature": self._wanted_sig(name), "model": self.embedder.name,
                                        "doc_format": DOC_FORMAT, "dim": int(mat.shape[1]) if len(mat) else 0,
                                        "iris": iris, "prefixes": prefixes}))
            self._mats.pop(name, None)
            done[name] = len(iris)
        return done

    def _matrix(self, source: str):
        """(float32 matrix, iris, prefixes), loaded once per run."""
        import numpy as np

        if source not in self._mats:
            npy, meta = self._paths(source)
            self._mats[source] = None
            if npy.exists() and meta.exists():
                m = json.loads(meta.read_text())
                if m.get("signature") != self._wanted_sig(source):
                    logger.warning("embeddings of %s are stale (ontology, model or doc format changed); "
                                   "run `python -m scripts.semantic_index build`", source)
                else:
                    self._mats[source] = (np.load(npy).astype("float32"), m["iris"], m["prefixes"])
        return self._mats[source]

    # -- filters shared by every signal
    def _admitted(self, label: Optional[str]):
        route = self.trusted.route(label)
        srcs = [s for s in self.trusted.available() if s.admits(label)]

        def ok(prefix: Optional[str]) -> bool:
            p = (prefix or "").upper()
            return bool(p) and (route is None or p in route or p in self.trusted.always)
        return srcs, ok, route

    def _excluded(self, iri: str) -> bool:
        return any(x.search(iri) for x in self.trusted.exclude)

    def _guarded(self, term: str, label: Optional[str]) -> bool:
        """The abbreviation guard of the exact lookup: a bare short token needs a label route."""
        t = self.trusted
        return bool(t.abbrev_len and t.abbrev_needs_route and t.route(label) is None
                    and len(re.sub(r"[^A-Za-z0-9]", "", term)) <= t.abbrev_len)

    def exact(self, term: str, label: Optional[str]) -> list[tuple[str, str]]:
        found = self.trusted.candidates(term, label) or self.trusted.candidates(term, label, weak=True)
        return list(dict.fromkeys((f[1], f[3].name) for f in found))

    def bm25(self, term: str, label: Optional[str], k: int) -> list[tuple[str, str]]:
        toks = [t for t in re.findall(r"\w+", cm.norm(term)) if t]
        if not toks:
            return []
        srcs, ok, route = self._admitted(label)
        if not srcs:
            return []
        q = " OR ".join('"' + t.replace('"', '""') + '"' for t in toks)
        sql = ("SELECT ct.iri, ct.source, c.prefix FROM class_text ct JOIN classes c "
               "ON c.iri = ct.iri AND c.source = ct.source WHERE class_text MATCH ? AND ct.source IN (%s)"
               % ",".join("?" * len(srcs)))
        args: list = [q] + [s.name for s in srcs]
        if route is not None:  # the route filters inside the query, before ranking and LIMIT
            allowed = sorted(set(route) | set(self.trusted.always))
            sql += " AND upper(c.prefix) IN (%s)" % ",".join("?" * len(allowed))
            args += allowed
        sql += " ORDER BY bm25(class_text) LIMIT ?"
        rows = self.lex.db().execute(sql, args + [k * 3]).fetchall()
        out = [(iri, src) for iri, src, prefix in rows if ok(prefix) and not self._excluded(iri)]
        return list(dict.fromkeys(out))[:k]

    def dense(self, texts: list[str], label: Optional[str], k: int, qchunk: int = 256) -> list[list[tuple[str, str]]]:
        import numpy as np

        if self.embedder is None or not texts:
            return [[] for _ in texts]
        srcs, ok, _ = self._admitted(label)
        q = self.embedder.embed(texts, "query").astype("float32")
        hits: list[list[tuple[float, str, str]]] = [[] for _ in texts]
        for s in srcs:
            m = self._matrix(s.name)
            if m is None or not len(m[1]):
                continue
            mat, iris, prefixes = m
            keep = np.fromiter((ok(p) and not self._excluded(i) for p, i in zip(prefixes, iris)),
                               dtype=bool, count=len(prefixes))
            if not keep.any():
                continue
            sub, idx = mat[keep], np.nonzero(keep)[0]
            kk = min(k, len(idx))
            for a in range(0, len(texts), qchunk):  # bounded (qchunk x classes) similarity blocks
                sims = q[a:a + qchunk] @ sub.T
                top = np.argpartition(-sims, kk - 1, axis=1)[:, :kk]
                for r in range(sims.shape[0]):
                    hits[a + r] += [(float(sims[r, j]), iris[idx[j]], s.name) for j in top[r]]
        return [[(iri, src) for _, iri, src in sorted(h, key=lambda x: -x[0])[:k]] for h in hits]

    def search(self, term: str, label: Optional[str] = None, context: Optional[str] = None,
               k: Optional[int] = None) -> list[dict]:
        """Fused candidates, best first; each carries its rank per signal (exact, bm25, dense,
        dense_context) and its reciprocal-rank-fusion score."""
        return self.search_many([(term, label, context)], k)[0]

    def search_many(self, queries: list[tuple[str, Optional[str], Optional[str]]],
                    k: Optional[int] = None) -> list[list[dict]]:
        """search() for many (term, label, context) at once: one embedding call and one matrix
        product per ontology for each label group, instead of one per term."""
        k = int(k or self.scfg.get("k", 20))
        rrf_k = float(self.scfg.get("rrf_k", 60))
        groups: dict[Optional[str], list[int]] = {}
        for i, (term, label, _) in enumerate(queries):
            if not self._guarded(term, label):
                groups.setdefault(label, []).append(i)
        out: list[list[dict]] = [[] for _ in queries]
        use_ctx = self.scfg.get("context_query", True)
        for label, idxs in groups.items():
            texts, owner = [], []
            for i in idxs:
                term, _, ctx = queries[i]
                texts.append(term)
                owner.append((i, "dense"))
                if ctx and use_ctx:
                    texts.append(f"{term} ({ctx})")
                    owner.append((i, "dense_context"))
            dense = self.dense(texts, label, k)
            per: dict[int, dict[str, list]] = {i: {} for i in idxs}
            for (i, sig), hits in zip(owner, dense):
                per[i][sig] = hits
            for i in idxs:
                term = queries[i][0]
                lists = {"exact": self.exact(term, label), "bm25": self.bm25(term, label, k), **per[i]}
                fused: dict[tuple[str, str], dict] = {}
                for signal, hits in lists.items():
                    for rank, key in enumerate(hits, 1):
                        if self._excluded(key[0]):
                            continue
                        c = fused.setdefault(key, {"ontology_id": key[0], "source": key[1], "signals": {}, "rrf": 0.0})
                        c["signals"][signal] = rank
                        c["rrf"] += 1.0 / (rrf_k + rank)
                out[i] = [self.describe(c) for c in sorted(fused.values(), key=lambda c: -c["rrf"])[:k]]
        return out

    def describe(self, c: dict) -> dict:
        """Add label, prefix, definition, synonyms and parent labels (for the judge)."""
        db = self.lex.db()
        row = db.execute("SELECT prefix, label, definition, parents FROM classes WHERE iri = ? AND source = ?",
                         (c["ontology_id"], c["source"])).fetchone()
        if row:
            prefix, label, definition, parents = row
            pl = []
            for p in json.loads(parents or "[]"):
                r = db.execute("SELECT label FROM classes WHERE iri = ? LIMIT 1", (p,)).fetchone()
                if r and r[0]:
                    pl.append(r[0])
            syn = [k for (k,) in db.execute("SELECT DISTINCT key FROM terms WHERE iri = ? AND source = ? AND "
                                            "match_type != 'label'", (c["ontology_id"], c["source"]))]
            c.update({"ontology": prefix, "ontology_label": label, "definition": definition,
                      "parent_labels": pl, "synonyms": syn})
        return c


def _main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="semantic_index", description=__doc__.split("\n\n")[0])
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("build", help="embed every stale ontology (needs semantic.embedding)")
    p.add_argument("--only", nargs="*")
    p = sub.add_parser("search", help="fused candidates for one term")
    p.add_argument("term")
    p.add_argument("--label")
    p.add_argument("--context")
    p.add_argument("-k", type=int)
    sub.add_parser("status", help="which ontologies have current embeddings")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    idx = SemanticIndex()
    if a.cmd == "build":
        print(json.dumps(idx.build(a.only), indent=1))
    elif a.cmd == "search":
        for c in idx.search(a.term, a.label, a.context, a.k):
            print(json.dumps({k: c.get(k) for k in ("ontology_id", "ontology_label", "source", "signals", "rrf")}))
    else:
        print(json.dumps({"embedder": idx.embedder.name if idx.embedder else None, "stale": idx.stale()}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
