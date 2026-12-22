"""Grounders for the entity step: tools that turn an entity into candidate terms or registry records.

Nothing here guesses. Each grounder returns candidates exactly as a tool returned them, each marked
`tool_accepted` only when the tool's own deterministic rule accepts it:

  structsense    structsense's trusted ontologies (skills/structsense; the cached ontology files and
                 its lexicon index). Its exact, unambiguous label/synonym lookup is tool-accepted with
                 the SKOS tier structsense assigns to the match type (concept_mapping.json
                 match_type_tiers); ambiguous ties, weak synonyms and lexical/semantic index
                 candidates are not, and go to a decider. Only sources whose index matches the
                 cached file are queried; stale or missing ones are reported, never rebuilt or
                 downloaded here (structsense `concept_mapping index` does that).
  huggingface    Hub repositories (models or datasets). A repository id printed in the paper (a verified
                 mention text or identifier, never a model-written name) that the API resolves is
                 tool-accepted and pinned to its commit sha; search hits are candidates.
  doi, arxiv,    an identifier the mention itself carries (its verified identifier, or inside the
  rrid           parenthetical right after it), resolved by its registry, is tool-accepted; an id
                 found only nearby is a candidate for the decider (it may name a paper about the
                 entity: relatedMatch). Offline, a carried identifier is kept on the entity
                 (`identifiers`) but not grounded.
  wikidata       entity search; candidates only.

Network grounders take an `http_get(url) -> (status, text)` so tests run offline. A failed request
(no connection, timeout, 5xx) is counted; after a few in a row the registries are treated as down for
the rest of the run, and the entities they would have grounded are reported as `grounder_unavailable`.
"""
from __future__ import annotations

import json
import os
import re
import sys
import urllib.parse
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
SKILL_DIR = HERE.parent
USER_AGENT = "paper-kg entity grounding (scholarly metadata client)"

DOI_RE = re.compile(r"\b10\.\d{4,9}/[^\s\"<>]+[^\s\"<>.,;)]")
ARXIV_RE = re.compile(r"(?:arXiv:\s?)(\d{4}\.\d{4,5}(?:v\d+)?)", re.I)
RRID_RE = re.compile(r"RRID:\s?([A-Za-z]+_[A-Za-z0-9_:-]+[A-Za-z0-9])")
HF_ID_RE = re.compile(r"^[A-Za-z0-9][\w.-]*/[\w.-]*[A-Za-z0-9]$")


def default_http_get(url: str, timeout: float = 10.0) -> tuple[int, str]:
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, ""
    except OSError:
        return 0, ""


def candidate(term: str, label: str | None, source: str, match_type: str, *, curie: str | None = None,
              relation: str | None = None, tool_accepted: bool = False, version: str | None = None,
              sha256: str | None = None, definition: str | None = None, query: str | None = None) -> dict:
    return {"term": term, "curie": curie, "label": label, "source": source, "match_type": match_type,
            "relation": relation, "tool_accepted": tool_accepted, "version": version, "sha256": sha256,
            "definition": definition, "query": query}


# ---------------------------------------------------------------- structsense


class StructsenseGrounder:
    """structsense's trusted ontologies, read-only: no download, no indexing, no remote mapper."""

    def __init__(self, structsense_dir: Path | None = None, lexicon_dir: Path | None = None, k: int = 5,
                 config: Path | None = None):
        self.k = k
        self.available = False
        self.reason = ""
        self.fresh: list[str] = []
        self.stale: list[str] = []
        self.missing: list[str] = []
        self.versions: dict[str, dict] = {}
        self.prefixes: set[str] = set()
        d = structsense_dir or Path(os.environ.get("PAPERKG_STRUCTSENSE_DIR") or SKILL_DIR.parent / "structsense")
        self.dir = Path(d)
        if not (self.dir / "scripts" / "concept_mapping.py").exists():
            self.reason = f"structsense not found at {self.dir} (set PAPERKG_STRUCTSENSE_DIR)"
            return
        if str(self.dir / "scripts") not in sys.path:
            sys.path.append(str(self.dir / "scripts"))  # after paper-kg's own scripts
        try:
            import concept_mapping as cm  # structsense
            import ontology_cache
        except Exception as e:  # noqa: BLE001  a missing dependency makes the grounder unavailable, said so
            self.reason = f"structsense import failed: {type(e).__name__}: {e}"
            return
        self.cm = cm
        cfg = cm.load_config(config or os.environ.get("PAPERKG_STRUCTSENSE_CONFIG") or None)
        lex = lexicon_dir or os.environ.get("PAPERKG_LEXICON_DIR")
        if lex:
            cfg["trusted_ontologies"]["lexicon_dir"] = str(Path(lex).expanduser().resolve())
        self.cfg = cfg
        self.tiers = cm._clean(cfg.get("match_type_tiers"))
        self.routes = {k for k in cm._clean(cfg.get("label_routing")) if k != "always_allowed_prefixes"}
        self.curated = {k.lower(): v for k, v in cm._clean(cfg.get("curated_mappings")).items()}
        tm = cm.TrustedMapper(cfg)
        lexicon = tm.lexicon
        if not lexicon.db_path.exists():
            self.reason = (f"structsense lexicon not built at {lexicon.dir} (run `python -m scripts.concept_mapping "
                           "index` in skills/structsense, or set PAPERKG_LEXICON_DIR)")
            return
        status = lexicon.status()
        fresh = []
        for s in lexicon.sources:
            if not s.path.is_file():
                self.missing.append(s.name)
            elif status.get(s.name, {}).get("signature") != s.signature():
                self.stale.append(s.name)
            else:
                fresh.append(s)
        if not fresh:
            self.reason = (f"no structsense ontology has a current index ({len(self.stale)} stale, "
                           f"{len(self.missing)} missing files)")
            return
        # query only what is indexed and current; never fetch or index from here
        lexicon.sources = fresh
        tm.by_name = {s.name: s for s in fresh}
        tm._ready = True
        self.tm = tm
        self.fresh = [s.name for s in fresh]
        lock = ontology_cache.read_lock()
        for s in fresh:
            rec = lock.get(s.spec["file"]) or {}
            if not rec.get("sha256"):  # a file of one's own (not from the cache): hash what was indexed
                rec = {**rec, "sha256": ontology_cache.sha256_file(s.path),
                       "version_iri": rec.get("version_iri") or ontology_cache.version_iri(s.path)}
            self.versions[s.name] = {"file": s.spec["file"], "version_iri": rec.get("version_iri"),
                                     "sha256": rec.get("sha256"), "fetched": rec.get("fetched"), "url": rec.get("url")}
        names = [s.name for s in fresh]
        rows = lexicon.db().execute("SELECT DISTINCT upper(prefix) FROM namespaces WHERE prefix IS NOT NULL AND source IN "
                                    f"({','.join('?' * len(names))})", names).fetchall()
        self.prefixes = {r[0] for r in rows} | {(s.curie_prefix or "").upper() for s in fresh if s.curie_prefix}
        try:
            from semantic_index import SemanticIndex
            self.sem = SemanticIndex(cfg, embedder=None, trusted=tm)
            self.sem.embedder = None  # lexical candidates only; dense needs a configured embedding server
        except Exception:  # noqa: BLE001
            self.sem = None
        self.available = True

    def knows_label(self, label: str) -> bool:
        return label in self.routes

    def route_served(self, label: str) -> bool:
        """True when some indexed ontology holds terms under a prefix the label's route admits."""
        route = self.tm.route(label) if self.available else None
        return route is None or bool(set(route) & self.prefixes)

    def _version(self, source_name: str) -> tuple[str | None, str | None, str]:
        v = self.versions.get(source_name) or {}
        return v.get("version_iri") or (f"fetched {v['fetched']}" if v.get("fetched") else None), v.get("sha256"), source_name

    def _own_prefix(self, source: str) -> str | None:
        """The CURIE prefix of a lexicon's own terms (structsense's priority table), to tell its terms from the
        ones its file imports."""
        name = source.split(":", 1)[-1]
        for s in getattr(getattr(self.tm, "lexicon", None), "sources", None) or []:
            if getattr(s, "name", None) == name:
                return getattr(s, "own_prefix", None)
        return None

    def _curie(self, iri: str) -> str | None:
        try:
            c = self.cm._registry().compact(iri)
        except Exception:  # noqa: BLE001
            return None
        return c[0] if isinstance(c, tuple) else c  # PrefixRegistry.compact -> (curie, prefix)

    def candidates(self, query: str, label: str, context: str | None = None) -> list[dict]:
        if not self.available:
            return []
        out: list[dict] = []
        hit = self.curated.get(f"{query.strip().lower()}|{label.lower()}") or self.curated.get(query.strip().lower())
        if isinstance(hit, dict) and hit.get("ontology_id"):
            iri = self.cm._registry().canonical_iri(hit["ontology_id"])
            out.append(candidate(iri, hit.get("ontology_label"), "structsense:curated", "curated",
                                 curie=self._curie(iri), relation=hit.get("match_tier", "exactMatch"),
                                 tool_accepted=True, query=query))
            return out
        m = self.tm.lookup(query, label)
        if m.get("concept_mapping_provenance") == "tool":
            src = m["mapping_source"].split(":", 1)[-1]
            ver, sha, _ = self._version(src)
            iri = self.cm._registry().canonical_iri(m["ontology_id"])
            out.append(candidate(iri, m.get("ontology_label"), f"structsense:{m['mapping_source']}",
                                 m.get("ontology_match_type") or "label", curie=self._curie(iri),
                                 relation=m.get("match_tier"), tool_accepted=True, version=ver, sha256=sha, query=query))
            out[-1]["source_prefix"] = self._own_prefix(m["mapping_source"])
            return out
        seen = set()
        for a in m.get("trusted_ambiguous") or []:
            src = a["source"].split(":", 1)[-1]
            ver, sha, _ = self._version(src)
            seen.add(a["ontology_id"])
            out.append(candidate(a["ontology_id"], a.get("ontology_label"), f"structsense:{a['source']}",
                                 f"ambiguous_{a.get('match_type')}", curie=self._curie(a["ontology_id"]),
                                 relation=self.tiers.get(a.get("match_type")), version=ver, sha256=sha, query=query))
            out[-1]["source_prefix"] = self._own_prefix(a["source"])
        if self.sem is not None:
            try:
                hits = self.sem.search_many([(query, label, context)], k=self.k)[0]
            except Exception:  # noqa: BLE001
                hits = []
            for h in hits:
                if h["ontology_id"] in seen:
                    continue
                seen.add(h["ontology_id"])
                ver, sha, _ = self._version(h["source"])
                out.append(candidate(h["ontology_id"], h.get("ontology_label"), f"structsense:trusted:{h['source']}",
                                     "index_candidate:" + "+".join(sorted(h.get("signals") or {})),
                                     curie=self._curie(h["ontology_id"]), version=ver, sha256=sha,
                                     definition=h.get("definition"), query=query))
                out[-1]["source_prefix"] = self._own_prefix(h["source"])
        return out[: self.k]

    def summary(self) -> dict:
        return {"available": self.available, "reason": self.reason, "structsense_dir": str(self.dir),
                "lexicon_dir": str(self.tm.lexicon.dir) if self.available else None,
                "fresh": self.fresh, "stale": self.stale, "missing": self.missing, "versions": self.versions}


def abbreviation_detector(structsense_dir: Path | None = None):
    """structsense's abbreviation-definition detector (concept_mapping.abbreviation_table), importable without a
    lexicon, so every paper gets its own abbreviation expansions; None when structsense is not importable."""
    d = Path(structsense_dir or os.environ.get("PAPERKG_STRUCTSENSE_DIR") or SKILL_DIR.parent / "structsense")
    if not (d / "scripts" / "concept_mapping.py").exists():
        return None
    if str(d / "scripts") not in sys.path:
        sys.path.append(str(d / "scripts"))
    try:
        import concept_mapping as cm
    except Exception:  # noqa: BLE001
        return None
    return getattr(cm, "abbreviation_table", None)


# ---------------------------------------------------------------- registries


class RegistryGrounder:
    """Hugging Face, DOI, arXiv, RRID and Wikidata lookups through one injectable HTTP getter."""

    MAX_FAILURES = 3  # consecutive network failures before the registries count as down for this run

    def __init__(self, http_get=None, offline: bool = False, k: int = 5):
        self._http = http_get or default_http_get
        self.offline = offline
        self.k = k
        self.failures = 0  # all network failures this run
        self._streak = 0
        self.down = False

    def get(self, url: str) -> tuple[int, str]:
        if self.down:
            return 0, ""
        status, text = self._http(url)
        if status == 0 or status >= 500:
            self.failures += 1
            self._streak += 1
            if self._streak >= self.MAX_FAILURES:
                self.down = True
        else:
            self._streak = 0
        return status, text

    def _json(self, url: str):
        status, text = self.get(url)
        if status != 200 or not text:
            return None
        try:
            return json.loads(text)
        except json.JSONDecodeError:
            return None

    def huggingface(self, kind: str, printed: list[str], name: str) -> list[dict]:
        """`printed`: strings verified in the paper (mention texts, verified identifiers) only; `name` is used
        for search alone, so a model-written name never becomes a tool-accepted id."""
        if self.offline:
            return []
        api, web = ("models", "") if kind == "huggingface_model" else ("datasets", "datasets/")
        out = []
        for rid in [p for p in printed if HF_ID_RE.match(p)]:
            d = self._json(f"https://huggingface.co/api/{api}/{urllib.parse.quote(rid, safe='/')}")
            if d and d.get("id"):
                out.append(candidate(f"https://huggingface.co/{web}{d['id']}", d["id"], kind, "printed_identifier",
                                     relation="exactMatch", tool_accepted=True, version=d.get("sha"), query=rid))
        if out:
            return out
        hits = self._json(f"https://huggingface.co/api/{api}?search={urllib.parse.quote(name)}&limit={self.k}") or []
        for h in hits[: self.k]:
            if not isinstance(h, dict) or not h.get("id"):
                continue
            d = self._json(f"https://huggingface.co/api/{api}/{urllib.parse.quote(h['id'], safe='/')}") or {}
            out.append(candidate(f"https://huggingface.co/{web}{h['id']}", h["id"], kind, "search_candidate",
                                 version=d.get("sha") or h.get("sha"), query=name))
        return out

    @staticmethod
    def find_ids(kind: str, texts: list[str]) -> list[str]:
        ids = []
        for t in texts:
            if kind == "doi":
                ids += [m.group(0) for m in DOI_RE.finditer(t)]
            elif kind == "arxiv":
                ids += [m.group(1) for m in ARXIV_RE.finditer(t)]
            elif kind == "rrid":
                ids += [m.group(1) for m in RRID_RE.finditer(t)]
        return list(dict.fromkeys(ids))

    def printed(self, kind: str, carried: list[str], nearby: list[str] = ()) -> tuple[list[dict], list[str]]:
        """(registry-resolved candidates, identifiers the entity carries) for doi / arxiv / rrid.

        `carried`: texts that are the mention's own id (its verified identifier, the parenthetical right after
        it); an id there that resolves is tool-accepted as exactMatch. `nearby`: the surrounding text; an id
        found only there is a candidate without a relation, for the decider (it may be the paper describing
        the entity rather than the entity)."""
        own = self.find_ids(kind, carried)
        near = [i for i in self.find_ids(kind, nearby) if i not in own]
        tag = {"doi": "doi:", "arxiv": "arXiv:", "rrid": "RRID:"}[kind]
        printed = [tag + i for i in own]
        if self.offline:
            return [], printed
        out = []
        for i, is_own in [(i, True) for i in own] + [(i, False) for i in near]:
            kw = {"relation": "exactMatch", "tool_accepted": True} if is_own else {}
            mt = "printed_identifier" if is_own else "nearby_identifier"
            if kind == "doi":
                d = self._json(f"https://doi.org/api/handles/{urllib.parse.quote(i, safe='/')}")
                if d and d.get("responseCode") == 1:
                    out.append(candidate(f"https://doi.org/{i}", i, "doi", mt, query=i, **kw))
            elif kind == "arxiv":
                status, text = self.get(f"https://export.arxiv.org/api/query?id_list={i}")
                if status == 200 and f"arxiv.org/abs/{i.split('v')[0]}" in text:
                    m = re.search(r"<updated>([^<]+)</updated>", text)
                    out.append(candidate(f"https://arxiv.org/abs/{i}", i, "arxiv", mt,
                                         version=f"updated {m.group(1)}" if m else None, query=i, **kw))
            elif kind == "rrid":
                d = self._json(f"https://scicrunch.org/resolver/RRID:{urllib.parse.quote(i)}.json")
                if d:
                    out.append(candidate(f"https://identifiers.org/RRID:{i}", f"RRID:{i}", "rrid", mt, query=i, **kw))
        return out, printed

    def wikidata(self, name: str) -> list[dict]:
        if self.offline:
            return []
        d = self._json("https://www.wikidata.org/w/api.php?action=wbsearchentities&format=json&language=en"
                       f"&type=item&limit={self.k}&search={urllib.parse.quote(name)}") or {}
        out = []
        for h in d.get("search", [])[: self.k]:
            qid = h.get("id")
            if not qid:
                continue
            info = self._json(f"https://www.wikidata.org/w/api.php?action=wbgetentities&format=json&props=info&ids={qid}") or {}
            rev = ((info.get("entities") or {}).get(qid) or {}).get("lastrevid")
            out.append(candidate(f"http://www.wikidata.org/entity/{qid}", h.get("label"), "wikidata", "search_candidate",
                                 curie=f"wikidata:{qid}", version=f"revision {rev}" if rev else None,
                                 definition=h.get("description"), query=name))
        return out
