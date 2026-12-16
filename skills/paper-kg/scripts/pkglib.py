"""Shared helpers for the paper-kg scripts: paths, IRIs, text normalization, JSON IO.

Nothing here is specific to a paper or a domain.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import json
import re
import unicodedata
import uuid
from pathlib import Path
from typing import Any, Iterable

SKILL_DIR = Path(__file__).resolve().parents[1]
SCHEMA_DIR = SKILL_DIR / "schema"
GEN_DIR = SCHEMA_DIR / "generated"
SKILL_VERSION = "0.1.0"
NORMALIZATION = "pkg-norm-v1"

SHAPES_DIR = SCHEMA_DIR / "shapes"

KB_BASE = "https://brainkb.org/kb/"
_KB_NS = uuid.uuid5(uuid.NAMESPACE_URL, KB_BASE)

# Work-directory layout (one per paper)
STAGE_DIRS = ("source", "parsed", "extractions", "checks", "graph", "report", "inbox")


def now_iso() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def mint_iri(kind: str, paper: str, local: str, variant: str = "paper-kg") -> str:
    """Deterministic instance IRI, structsense convention: kb:<uuid5(name)>.

    name = '<kind>|<paper DOI or id>|<variant>|<local id>'.
    """
    name = f"{kind}|{paper}|{variant}|{local}"
    return KB_BASE + str(uuid.uuid5(_KB_NS, name))


def mint_shared_iri(kind: str, key: str) -> str:
    """Cross-paper IRI (agents, software by name+version): kb:<uuid5('<kind>|<key>')>."""
    return KB_BASE + str(uuid.uuid5(_KB_NS, f"{kind}|{key}"))


def paper_id_from(meta: dict) -> str:
    if meta.get("pmid"):
        return f"PMID{meta['pmid']}"
    if meta.get("pmcid"):
        return meta["pmcid"].upper()
    if meta.get("doi"):
        return "DOI_" + re.sub(r"[^A-Za-z0-9]+", "_", meta["doi"]).strip("_")
    if meta.get("arxiv_id"):
        return "arXiv_" + re.sub(r"[^A-Za-z0-9.]+", "_", meta["arxiv_id"])
    return re.sub(r"[^A-Za-z0-9]+", "_", (meta.get("title") or "paper")[:60]).strip("_")


# ---------------------------------------------------------------- text
_LIGATURES = {
    "ﬀ": "ff", "ﬁ": "fi", "ﬂ": "fl", "ﬃ": "ffi", "ﬄ": "ffl",
    "ﬅ": "st", "ﬆ": "st",
}
_DASHES = dict.fromkeys(map(ord, "‐‑‒–—―−"), "-")
_QUOTES = {ord("‘"): "'", ord("’"): "'", ord("“"): '"', ord("”"): '"',
           ord("′"): "'", ord("″"): '"'}


def normalize_text(s: str) -> str:
    """pkg-norm-v1: the ONLY transformation allowed between a quote and its source.

    NFKC, ligature expansion, dash/quote folding, soft-hyphen removal,
    end-of-line hyphenation joins ("quanti-\\nfication" -> "quantification"),
    whitespace collapse, lowercase. Plus/minus and other symbols are kept.
    """
    if not s:
        return ""
    for k, v in _LIGATURES.items():
        s = s.replace(k, v)
    s = unicodedata.normalize("NFKC", s)
    s = s.translate(_DASHES).translate(_QUOTES)
    s = s.replace("­", "")
    s = re.sub(r"(\w)-\s*\n\s*(\w)", r"\1\2", s)
    s = re.sub(r"\s+", " ", s)
    return s.strip().lower()


def normalize_loose(s: str) -> str:
    """Looser key used only to *locate* candidates (drops all non-alphanumerics).

    A match found only this way is NOT a verified quote; it is reported for review.
    """
    return re.sub(r"[^0-9a-z]+", "", normalize_text(s))


NUM_RE = re.compile(r"(?<![\w.])[-+]?(?:\d+(?:[.,]\d+)*|\.\d+)(?:[eE][-+]?\d+)?")


def numbers_in(s: str) -> list[str]:
    return [m.group(0).replace(",", "") for m in NUM_RE.finditer(s or "")]


# ---------------------------------------------------------------- IO
def read_json(path: Path, default: Any = None) -> Any:
    path = Path(path)
    if not path.exists():
        return default
    return json.loads(path.read_text())


def write_json(path: Path, data: Any) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=1, ensure_ascii=False, sort_keys=False))
    tmp.replace(path)


def workdir(root: Path, paper_id: str) -> Path:
    w = Path(root) / paper_id
    for d in STAGE_DIRS:
        (w / d).mkdir(parents=True, exist_ok=True)
    return w


def load_state(w: Path) -> dict:
    return read_json(w / "state.json", {"stages": {}})


def mark_stage(w: Path, stage: str, status: str, **info: Any) -> None:
    st = load_state(w)
    st.setdefault("stages", {})[stage] = {"status": status, "at": now_iso(), **info}
    write_json(w / "state.json", st)


def iter_records(kg: dict) -> Iterable[tuple[str, dict]]:
    """Yield (container_key, record) for every top-level list in a PaperKG dict."""
    for key, val in kg.items():
        if isinstance(val, list):
            for rec in val:
                if isinstance(rec, dict):
                    yield key, rec
        elif isinstance(val, dict) and key in ("publication", "reproducibility"):
            yield key, val


def http_session():
    import requests

    s = requests.Session()
    s.headers["User-Agent"] = f"paper-kg/{SKILL_VERSION} (scholarly metadata client)"
    return s


# ---------------------------------------------------------------- SHACL shape modules
def shape_modules(reusable_only: bool = False) -> list[dict]:
    """The shape modules from schema/shapes/manifest.json, in load order, each with its
    absolute `path` and `version_iri` (module IRI + '/' + manifest version)."""
    man = json.loads((SHAPES_DIR / "manifest.json").read_text(encoding="utf-8"))
    out = []
    for m in man["modules"]:
        if reusable_only and not m.get("reusable"):
            continue
        out.append({**m, "path": (SHAPES_DIR / m["file"]).resolve(),
                    "version_iri": f"{m['iri']}/{man['version']}"})
    return out


_ORG_STOP = {"de", "du", "des", "la", "le", "les", "pour", "of", "the", "for", "and", "et", "d", "l"}


def org_tokens(name: str) -> frozenset:
    """Accent- and function-word-free name tokens: two spellings of one organization compare equal.
    Any script is kept (a CJK or Cyrillic name has tokens); an empty set never matches anything."""
    t = "".join(ch for ch in unicodedata.normalize("NFKD", name or "") if not unicodedata.combining(ch)).casefold()
    return frozenset(x for x in re.findall(r"\w+", t) if x not in _ORG_STOP)
