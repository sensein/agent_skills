"""Shared helpers for the paper-kg scripts: paths, IRIs, text normalization, JSON IO.

Nothing here is specific to a paper or a domain.
"""
from __future__ import annotations

import datetime as _dt
import hashlib
import math
import json
import os
import re
import sys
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


def paper_id_from(meta: dict, pdf_sha256: str | None = None) -> str:
    """Work-directory name: the first identifier the paper has (PMID, PMCID, DOI, arXiv id); without one, the
    first 12 hex digits of the supplied PDF's sha256, so two unidentified PDFs never share a directory."""
    if meta.get("pmid"):
        return f"PMID{meta['pmid']}"
    if meta.get("pmcid"):
        return meta["pmcid"].upper()
    if meta.get("doi"):
        return "DOI_" + re.sub(r"[^A-Za-z0-9]+", "_", meta["doi"]).strip("_")
    if meta.get("arxiv_id"):
        return "arXiv_" + re.sub(r"[^A-Za-z0-9.]+", "_", meta["arxiv_id"])
    if pdf_sha256:
        return f"pdf-{pdf_sha256[:12].lower()}"
    raise ValueError("no identifier and no PDF: cannot name a work directory")


# ---------------------------------------------------------------- confidential console mode
CONFIDENTIAL_ENV = "PAPERKG_CONFIDENTIAL"
QUIET_TEXT_FLAG = "--quiet-text"


def confidential() -> bool:
    """True when the console must carry no paper text (PAPERKG_CONFIDENTIAL=1, or --quiet-text on any script)."""
    return os.environ.get(CONFIDENTIAL_ENV, "").strip().lower() not in ("", "0", "false", "no", "off")


# ---------------------------------------------------------------- per-document privacy
# Every document says whether it is private or public (WORK/privacy.json, written at ingest from --privacy). A
# private document is processed by local models only (the orcd backend, or a local server): remote APIs are refused
# unless the data owner approved one (recorded), and a host agent does not read its text (SKILL.md, "Privacy").
# Any script given a private document's work directory (or a file inside it) runs in confidential console mode.
PRIVACY_FILE = "privacy.json"
PRIVACY_VALUES = ("private", "public")
# set (with PAPERKG_CONFIDENTIAL=0) only by a parent that captures a child's output for itself (local_llm.py's
# validator call): the child may then print full messages even on a private work dir. A plain
# PAPERKG_CONFIDENTIAL=0 does not override a private declaration.
CAPTURED_CHILD_ENV = "PAPERKG_CAPTURED_CHILD"


def read_privacy(work) -> str | None:
    """'private', 'public', or None when the document has no declaration. Fails closed: a privacy.json that exists
    but cannot be read or holds an unknown value is 'private'. A work dir from before declarations existed that
    was run in confidential mode (runner.json) is 'private' too."""
    p = Path(work) / PRIVACY_FILE
    if p.exists():
        try:
            v = json.loads(p.read_text()).get("privacy")
        except (OSError, ValueError, AttributeError):
            return "private"
        return v if v in PRIVACY_VALUES else "private"
    try:
        st = json.loads((Path(work) / "runner.json").read_text())
    except (OSError, ValueError):
        return None
    return "private" if isinstance(st, dict) and (st.get("confidential") or st.get("remote_override")) else None


def write_privacy(work: Path, value: str, source: str, first: bool = False) -> None:
    """Record the declaration atomically, keeping every earlier one (a change of mind stays visible). first=True
    creates the first declaration only: FileExistsError when another process declared the document meanwhile."""
    if value not in PRIVACY_VALUES:
        raise ValueError(f"privacy must be one of {PRIVACY_VALUES}, not {value!r}")
    p = Path(work) / PRIVACY_FILE
    rec = {"privacy": value, "declared_at": now_iso(), "source": source, "history": []}
    if first:  # written whole, then linked in: a reader never sees a half-written first declaration
        tmp = p.with_name(f"{p.name}.{os.getpid()}.tmp")
        tmp.write_text(json.dumps(rec, indent=2) + "\n")
        try:
            os.link(tmp, p)  # FileExistsError when another process declared it first
        finally:
            tmp.unlink(missing_ok=True)
        return
    try:
        old = json.loads(p.read_text())
        if not isinstance(old, dict):
            raise ValueError
    except FileNotFoundError:
        old = {}
    except (OSError, ValueError):
        old = {"history": [], "unreadable_at": now_iso()}
    prev = [{k: old[k] for k in ("privacy", "declared_at", "source") if k in old}] if old.get("privacy") else []
    if old.get("unreadable_at"):
        prev = [{"privacy": "unreadable (treated as private)", "declared_at": old["unreadable_at"]}]
    rec["history"] = list(old.get("history") or []) + prev
    tmp = p.with_name(p.name + ".tmp")
    tmp.write_text(json.dumps(rec, indent=2) + "\n")
    tmp.replace(p)


def _argv_paths() -> list[str]:
    out = []
    for arg in sys.argv[1:]:
        if arg.startswith("-"):
            if "=" not in arg:
                continue
            arg = arg.split("=", 1)[1]  # --opt=PATH
        if arg and len(arg) <= 4096:
            out.append(arg)
    return out


def _private_work_in_argv() -> bool:
    """True when a command-line argument is a private document's work directory, or a path anywhere inside one.
    Fails closed: any enclosing directory declared private makes the path private, whatever a nearer
    declaration says (a privacy.json inside a private work dir, say from an unpacked archive, unlocks nothing)."""
    for arg in _argv_paths():
        try:
            p = Path(arg).expanduser().resolve()
        except (OSError, RuntimeError, ValueError):
            continue
        for cand in [p, *p.parents]:
            try:
                if ((cand / PRIVACY_FILE).exists() or (cand / "runner.json").is_file()) and \
                        read_privacy(cand) == "private":
                    return True
            except OSError:
                continue
    return False


def _init_console() -> None:
    """Every script imports this module, so the switch is read here, once: `--quiet-text` anywhere on the
    command line is removed before argparse sees it and sets PAPERKG_CONFIDENTIAL=1, which child processes
    (run.py stages, local_llm.py's verify calls) inherit. A private document's work directory on the command line
    sets it too."""
    if QUIET_TEXT_FLAG in sys.argv[1:]:
        sys.argv[1:] = [x for x in sys.argv[1:] if x != QUIET_TEXT_FLAG]
        os.environ[CONFIDENTIAL_ENV] = "1"
    captured = os.environ.get(CONFIDENTIAL_ENV) == "0" and os.environ.get(CAPTURED_CHILD_ENV) == "1"
    if not confidential() and not captured and _private_work_in_argv():
        os.environ[CONFIDENTIAL_ENV] = "1"
    if confidential():
        sys.excepthook = _quiet_excepthook


def _quiet_excepthook(etype, value, tb) -> None:
    """In confidential mode an unexpected crash prints where it happened (files, lines, functions) and the
    exception type, never the exception message or source lines, which can carry paper text."""
    import traceback
    frames = [f"  {Path(f.filename).name}:{f.lineno} in {f.name}" for f in traceback.extract_tb(tb)]
    print("Traceback (confidential mode: messages withheld):\n" + "\n".join(frames) +
          f"\n{etype.__module__}.{etype.__qualname__}", file=sys.stderr)


_init_console()


def say(*text: Any, quiet: str | None = None, file=None) -> None:
    """Print a console line that may carry paper text (quotes, titles, labels, running heads, values, error
    messages that embed them). In confidential mode print `quiet` instead (ids, counts and classes only),
    or nothing. The full text always stays in the report files under the work directory."""
    out = file or sys.stdout
    if confidential():
        if quiet is not None:
            print(quiet, file=out)
        return
    print(*text, file=out)


def redact(x: Any) -> str:
    """str(x) normally; in confidential mode only an exception's class name (its message may quote the paper)."""
    if not confidential():
        return str(x)
    if isinstance(x, BaseException):  # a fixed category (LLMError.kind) is safe to show; the message is not
        kind = getattr(x, "kind", "")
        return f"{type(x).__name__}[{kind}]" if isinstance(kind, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,40}", kind) \
            else type(x).__name__
    return "[text withheld: confidential mode]"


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


FLOAT_NUMBER = re.compile(r"^\s*(?:supplementary\s+)?(?:fig(?:ure)?(?:s(?=[\s.]))?|tab(?:le)?(?:s(?=[\s.]))?)\.?\s*([A-Z]?\d+|[IVX]+\b)", re.I)


def float_key(label: str, kind: str | None = None) -> str:
    """Record id for a figure or table label: "FIG. 2" -> fig2, "Figure S1" -> figS1, "TABLE II" -> tableII,
    "Table 1" -> table1. The number is read after the label word (a search over the whole label matched the "I"
    of "FIG"). kind forces fig/table when the label is a bare number."""
    s = label or ""
    k = kind or ("table" if re.match(r"\s*(supplementary\s+)?tab", s, re.I) else "fig")
    m = FLOAT_NUMBER.match(s) or re.search(r"([A-Z]?\d+)", s)
    return f"{k}{m.group(1) if m else s}"


def load_structure(work: Path, pdf_blocks: dict | None) -> dict:
    """parsed/pdf_structure.json when it belongs to the current parsed PDF (same source and version) and is well
    formed, else {} with a warning: a file left from an earlier PDF, or of another shape, is never used."""
    p = Path(work) / "parsed" / "pdf_structure.json"
    if not p.exists() or not pdf_blocks:
        return {}
    try:
        st = json.loads(p.read_text())
        ok = (isinstance(st, dict) and st.get("source") == pdf_blocks.get("source")
              and st.get("version") == pdf_blocks.get("version")
              and all(isinstance(st.get(k, []), list) for k in ("tables", "figures", "formulas")))
        for t in st.get("tables", []) if ok else []:
            ok = ok and all(k in t for k in ("page", "bbox", "n_rows", "n_cols", "cells")) and all(
                all(k in c for k in ("row", "col", "text")) for c in t["cells"])
    except (OSError, ValueError, TypeError, AttributeError):
        ok = False
    if not ok:
        print("warning: parsed/pdf_structure.json does not match the parsed PDF or is malformed; layout layer not used",
              file=sys.stderr)
        return {}
    return st


def normalize_loose(s: str) -> str:
    """Looser key used only to *locate* candidates (drops all non-alphanumerics).

    A match found only this way is NOT a verified quote; it is reported for review.
    """
    return re.sub(r"[^0-9a-z]+", "", normalize_text(s))


# Printed numbers. Rules (deliberate, documented in references/graph_model.md "Numbers in quotes"):
#  - a comma or a thin/no-break space is a thousands separator only when groups of exactly three digits follow
#    ("1,234", "1 234" with U+2009/U+202F/U+00A0); otherwise it separates numbers: "F(2,57)" is 2 and 57,
#    "[80.1,90.3]" is 80.1 and 90.3, "groups 1,2,3" is 1, 2 and 3 (never 123);
#  - right after "(" or "[" a comma never groups thousands: "F(1,234)" is 1 and 234 (a df pair), never 1234;
#  - a decimal comma ("1,5") is read as two numbers (1 and 5) and never as 1.5: "F(2,57)", "[80,90]" and
#    "conditions 1,5" look the same, and a false match is worse than a false miss (a requote fixes a miss);
#  - a middle dot between digits is a decimal point ("2·5" = 2.5, the Lancet style);
#  - scientific forms: "1.2e-5", "1.2 × 10−5", "1.2x10^-5", "1.2 × 10⁻⁵" are 1.2e-5;
#  - number words ("seventeen", "twenty-five", "two hundred") are numbers too, flagged as words, but only as a
#    whole numeric phrase: "two thousand", "twenty-five hundred", "one-sided", "two-way" and the pronoun "one"
#    ("one of the mice", "no one") are not numbers.
_SUP = str.maketrans("⁰¹²³⁴⁵⁶⁷⁸⁹⁻⁺", "0123456789-+")
_THOU_SEP = ",   "
NUM_RE = re.compile(
    r"(?<![\w.·])(?P<sign>[-+])?"
    r"(?:(?P<thou>\d{1,3}(?:[" + _THOU_SEP + r"]\d{3})+)(?![\d])(?:\.(?P<tfrac>\d+))?"
    r"|(?P<int>\d+)(?:[.·](?P<frac>\d+))?"
    r"|\.(?P<lead>\d+))"
    r"(?:[eE](?P<e>[-+]?\d+)"
    r"|\s*[x×]\s*10\s*(?:\^\s*(?P<e2>[-+]?\d+)|(?P<e3>[-+]\d+)|(?P<e4>[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+)))?"
    r"(?![\d])")
_UNITS = {w: i for i, w in enumerate("zero one two three four five six seven eight nine ten eleven twelve thirteen "
                                     "fourteen fifteen sixteen seventeen eighteen nineteen".split())}
_TENS = {w: 10 * i for i, w in enumerate("_ _ twenty thirty forty fifty sixty seventy eighty ninety".split()) if w != "_"}
_W = "|".join(sorted(list(_UNITS) + list(_TENS), key=len, reverse=True))
WORD_NUM_RE = re.compile(rf"\b(?:(?P<h>{_W})[\s-]+hundred(?:[\s-]+(?:and[\s-]+)?(?=(?:{_W})\b))?)?"
                         rf"(?:(?P<t>{'|'.join(_TENS)})(?:[\s-]+(?P<u1>{'|'.join(k for k in _UNITS if _UNITS[k] < 10 and k != 'zero')}))?"
                         rf"|(?P<u>{'|'.join(sorted(_UNITS, key=len, reverse=True))}))?\b", re.I)


class NumTok(tuple):
    """One printed number: value, the matched text, span, percent sign after it, the unit of its last printed digit,
    alternative readings accepted only for matching (decimal comma), and whether it was written as words."""
    __slots__ = ()
    _fields = ("value", "text", "start", "end", "pct", "unit", "alts", "word")

    def __new__(cls, *a):
        return tuple.__new__(cls, a)

    value = property(lambda s: s[0]); text = property(lambda s: s[1]); start = property(lambda s: s[2])  # noqa: E702
    end = property(lambda s: s[3]); pct = property(lambda s: s[4]); unit = property(lambda s: s[5])  # noqa: E702
    alts = property(lambda s: s[6]); word = property(lambda s: s[7])  # noqa: E702


def _pct_after(t: str, end: int) -> bool:
    tail = t[end:end + 9].lstrip().lower()
    return tail.startswith("%") or tail.startswith("percent")


_SCALE_AFTER = re.compile(r"[\s-]*(?:hundred|thousand|million|billion|trillion|dozen)\b", re.I)
_HYPHEN_WORD = re.compile(r"-[a-z]", re.I)
_PRONOUN_BEFORE = re.compile(r"\b(?:no|each|any|every|this|that|which|the|someone|anyone|everyone)\s+$", re.I)


def whole_number_phrase(t: str, m) -> bool:
    """A number-word match counts only as a complete numeric phrase: not followed by a scale word it did not take
    ("two thousand", "twenty-five hundred"), not a hyphenated compound ("one-sided", "two-way"), and "one" not
    used as a pronoun ("one of", "no one", "one." at a clause end)."""
    tail = t[m.end():]
    if _SCALE_AFTER.match(tail) or _HYPHEN_WORD.match(tail):
        return False
    if m.group(0).strip().lower() == "one":
        if re.match(r"\s+of\b", tail, re.I) or re.match(r"\s*(?:[.,;:)]|$)", tail) or _PRONOUN_BEFORE.search(t[:m.start()]):
            return False
    return True


def number_tokens(text: str, words: bool = True) -> list[NumTok]:
    """Every printed number of `text` (dashes folded to '-'), in order. See the rules above NUM_RE."""
    t = (text or "").translate(_DASHES)
    out: list[NumTok] = []
    for m in NUM_RE.finditer(t):
        if m["thou"] and "," in m["thou"] and re.search(r"[(\[]\s*$", t[:m.start()]):
            # "(1,234" / "[80,900": a df pair or an interval, not a thousands group: emit each part on its own
            pos = m.start() + (1 if m["sign"] else 0)
            parts = m["thou"].split(",")
            for k, part in enumerate(parts):
                frac = (m["tfrac"] or "") if k == len(parts) - 1 else ""
                end = pos + len(part) + (len(frac) + 1 if frac else 0)
                sg = -1.0 if (k == 0 and m["sign"] == "-") else 1.0
                out.append(NumTok(sg * float(f"{part}.{frac or 0}"), t[pos:end], pos, end, _pct_after(t, end),
                                  10.0 ** -len(frac), (), False))
                pos += len(part) + 1
            continue
        if m["thou"]:
            ip, frac = re.sub("[" + _THOU_SEP + "]", "", m["thou"]), m["tfrac"] or ""
        elif m["int"]:
            ip, frac = m["int"], m["frac"] or ""
        else:
            ip, frac = "0", m["lead"]
        es = m["e"] or m["e2"] or m["e3"] or (m["e4"].translate(_SUP) if m["e4"] else None)
        exp = int(es) if es else 0
        sign = -1.0 if m["sign"] == "-" else 1.0
        end = m.end()
        sup = re.match(r"[⁻⁺]?[⁰¹²³⁴⁵⁶⁷⁸⁹]+", t[end:])
        if ip == "10" and not frac and not es and sup:  # "10⁻⁵"
            ip, exp, end = "1", int(sup.group(0).translate(_SUP)), end + sup.end()
        val = sign * float(f"{ip}.{frac or 0}e{exp}")
        unit = 10.0 ** (exp - len(frac))
        alts: tuple = ()  # kept for callers; no alternative readings are offered (see the rules above)
        out.append(NumTok(val, t[m.start():end], m.start(), end, _pct_after(t, end), unit, alts, False))
    if words:
        for m in WORD_NUM_RE.finditer(t):
            if not m.group(0).strip():
                continue
            v = 0
            if m["h"]:
                v += 100 * _UNITS.get(m["h"].lower(), 0) if m["h"].lower() in _UNITS else 0
            if m["t"]:
                v += _TENS[m["t"].lower()] + (_UNITS[m["u1"].lower()] if m["u1"] else 0)
            elif m["u"]:
                v += _UNITS[m["u"].lower()]
            if not (m["h"] or m["t"] or m["u"]) or not whole_number_phrase(t, m):
                continue
            out.append(NumTok(float(v), m.group(0), m.start(), m.end(), _pct_after(t, m.end()), 1.0, (), True))
        out.sort(key=lambda n: n.start)
    return out


def _num_str(n: NumTok) -> str:
    if "e" in n.text.lower() or "10" in n.text and any(c in n.text for c in "x×^⁻⁺⁰¹²³⁴⁵⁶⁷⁸⁹"):
        return f"{n.value:.6g}" if abs(n.value) >= 1e-300 else "0"
    dec = max(0, -int(round(math.log10(n.unit)))) if n.unit < 1 else 0
    return f"{n.value:.{dec}f}" if dec else str(int(round(n.value)))


def numbers_in(s: str) -> list[str]:
    """Printed numbers of `s` as plain numeric strings ("1,234" -> "1234", "2·5" -> "2.5", "1.2 × 10−5" ->
    "1.2e-05"); number words are not included."""
    return [_num_str(n) for n in number_tokens(s, words=False)]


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


FLOW_PASS_STEMS = {"A": "10_design", "B": "20_methods", "C": "30_analyses", "D": "40_results", "E": "50_argument"}


def mark_pass(w: Path, p: str, status: str, **info: Any) -> None:
    """Record one flow pass's outcome under stages.flow.passes (done, failed or blocked), keeping the others, so a
    rerun of one pass updates only its entry. The flow stage is done only when every recorded pass is done."""
    st = load_state(w)
    flow = st.setdefault("stages", {}).setdefault("flow", {})
    passes = flow.setdefault("passes", {})
    passes[p] = {"status": status, "at": now_iso(), **info}
    bad = sorted(k for k, v in passes.items() if v.get("status") != "done")
    flow.update(status="failed" if bad else "done", at=now_iso())
    if bad:
        flow["incomplete_passes"] = bad
    else:
        flow.pop("incomplete_passes", None)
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
def shacl_rule_of(r: dict) -> str:
    """Group key for one SHACL result: the invariant's id ("I3") when the message starts with one, else the
    constraint component and the property path's local name (closed-shape and cardinality violations from the
    generated shapes). Never a literal value, so it is safe on the console."""
    m = re.match(r"\s*([A-Z]{1,3}\d+[a-z]?):", r.get("message") or "")
    if m:
        return m.group(1)
    path = (r.get("path") or "").rsplit("/", 1)[-1].rsplit("#", 1)[-1]
    return f"{r.get('component') or 'constraint'}{' on ' + path if path else ''}"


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
