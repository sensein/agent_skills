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

# DesignType values of deterministic analytic work (derivations and the numerical checks of them): no sampled units,
# so randomization, blinding and preregistration do not apply, and a derived result is supported by its derivation.
ANALYTIC_DESIGN_TYPES = frozenset({"theoretical_derivation", "numerical_verification"})
# DesignType values of work with no data of its own: the analytic designs plus reviews of prior work without data
# extraction and commentaries. The one place this set is defined (score_rubric's D1-D4 not-applicable rules use it;
# references/rubric.md documents it). numerical_verification uses no data but runs code: whether code was run is
# decided by the records (software, analyses), never by the design type. Systematic reviews and meta-analyses extract
# data, and `other` / `method_development` are not known to be data-free, so they are not in the set.
NON_EMPIRICAL_DESIGN_TYPES = ANALYTIC_DESIGN_TYPES | frozenset({"narrative_review", "commentary"})


def analytic_designs(design_types) -> bool:
    """True when there is at least one design type and every one is analytic (a mixed study is not)."""
    dts = {t for t in (design_types or []) if isinstance(t, str)}
    return bool(dts) and dts <= ANALYTIC_DESIGN_TYPES


# Records a study with no data of its own does not have: their presence contradicts an analytic or non-empirical
# design classification. Every StatisticValue counts except the kinds of a deterministic numerical check (an error
# norm, a convergence order, an asymptotic value) without a confidence interval: a reported mean, AUC, accuracy,
# correlation or test statistic comes from data, so an n/a never hides it. Statements of ethics approval or consent
# (human or animal subjects) count too.
NUMERICAL_CHECK_STAT_KINDS = frozenset({"error_norm", "convergence_order", "asymptotic_value"})
EMPIRICAL_STATEMENT_TYPES = frozenset({"ethics_approval", "consent"})


def _refs(v) -> list[str]:
    return [v] if isinstance(v, str) else [x for x in (v or []) if isinstance(x, str)]


# DesignType values renamed: graphs and profiles written before the rename are read with the current value
LEGACY_DESIGN_TYPES = {"theoretical": "theoretical_derivation"}


def normalize_design_types(doc, where: str = "") -> int:
    """Rename LEGACY_DESIGN_TYPES in place in a profile (`design_types`) or a graph/fragment (`study_designs[*].
    design_types`); prints one note (file name and values only) and returns how many values were renamed."""
    if not isinstance(doc, dict):
        return 0
    n = 0

    def fix(lst):
        nonlocal n
        if not isinstance(lst, list):
            return lst
        out = []
        for t in lst:
            if t in LEGACY_DESIGN_TYPES:
                n += 1
                t = LEGACY_DESIGN_TYPES[t]
            if t not in out:
                out.append(t)
        return out
    if "design_types" in doc:
        doc["design_types"] = fix(doc["design_types"])
    for d in doc.get("study_designs") or []:
        if isinstance(d, dict) and "design_types" in d:
            d["design_types"] = fix(d["design_types"])
    if n:
        print(f"note: {where or 'input'}: {n} design type value(s) renamed ("
              + ", ".join(f"{k} -> {v}" for k, v in LEGACY_DESIGN_TYPES.items()) + ")", file=sys.stderr)
    return n


def load_profile(w: Path) -> dict:
    """extractions/profile.json ({} when absent), legacy design types renamed (normalize_design_types)."""
    prof = read_json(Path(w) / "extractions" / "profile.json", {}) or {}
    normalize_design_types(prof, "extractions/profile.json")
    return prof


def extracted_kg(w: Path) -> dict:
    """The work directory's extracted graph: extractions/verified.json, else merged.json, else {} (legacy design types
    renamed)."""
    ex = Path(w) / "extractions"
    for name in ("verified.json", "merged.json"):
        kg = read_json(ex / name)
        if kg:
            normalize_design_types(kg, f"extractions/{name}")
            return kg
    return {}


def study_design_types(w: Path | None = None, kg: dict | None = None) -> tuple[list[str], str]:
    """The ONE source of a study's design types, and its name: the confirmed extractions/profile.json (the classify
    step's decision, which selects the checklists), else, only when there is no confirmed profile, the union of the
    graph's study_designs (`kg`, or the work directory's extracted graph). Returns ([], "none") when neither has any."""
    if w is not None:
        prof = load_profile(w)
        if prof.get("status") == "confirmed":
            return [t for t in (prof.get("design_types") or []) if isinstance(t, str)], "profile"
    if kg is None and w is not None:
        kg = extracted_kg(w)
    dts = list(dict.fromkeys(t for d in (kg or {}).get("study_designs") or [] if isinstance(d, dict)
                             for t in _refs(d.get("design_types"))))
    return (dts, "study_designs") if dts else ([], "none")


def empirical_evidence(kg: dict) -> list[dict]:
    """Records in the graph that a study with no data of its own does not have, each {"id", "kind", "why"}:
    populations, sample sets, groups, ethics or consent statements, analyses (any, except a numerical_verification
    analysis that names no statistical test), and every StatisticValue except one of NUMERICAL_CHECK_STAT_KINDS
    without a confidence interval. Every such record is listed. The one test of "something empirical was extracted": the analytic
    consistency guard (select_checklists, run_checks, analytic_study) and score_rubric's not-applicable rules use it."""
    out: list[dict] = []
    for key, why in (("populations", "a population"), ("sample_sets", "a sample set"), ("groups", "a group")):
        out += [{"id": r["id"], "kind": key, "why": why} for r in kg.get(key) or [] if isinstance(r, dict) and r.get("id")]
    out += [{"id": s["id"], "kind": "statements", "why": f"a {s['statement_type']} statement"}
            for s in kg.get("statements") or [] if isinstance(s, dict) and s.get("id")
            and s.get("statement_type") in EMPIRICAL_STATEMENT_TYPES]
    out += [{"id": a["id"], "kind": "analyses",
             "why": "an analysis naming a statistical test" if a.get("test_name") else
                    f"an analysis of type {a.get('analysis_type') or 'unstated'}"}
            for a in kg.get("analyses") or [] if isinstance(a, dict) and a.get("id")
            and (a.get("test_name") or a.get("analysis_type") != "numerical_verification")]
    seen = {o["id"] for o in out}

    def walk(x, owner: str | None):
        if isinstance(x, dict):
            own = x.get("id") if isinstance(x.get("id"), str) else owner
            if "statistic_kind" in x:
                ci = x.get("ci_low") is not None or x.get("ci_high") is not None
                kind = x.get("statistic_kind")
                if (kind not in NUMERICAL_CHECK_STAT_KINDS or ci) and own and own not in seen:
                    seen.add(own)
                    out.append({"id": own, "kind": "statistic_values",
                                "why": f"a {kind} value" + (" with a confidence interval" if ci else "")})
            for k, v in x.items():
                if k != "evidence":
                    walk(v, own)
        elif isinstance(x, list):
            for v in x:
                walk(v, owner)
    for key in ("results", "analyses", "statistic_values"):
        walk(kg.get(key) or [], None)
    return out


def analytic_study(w: Path | None = None, kg: dict | None = None) -> bool:
    """The one decision "this study is analytic" (score_rubric, claim_evidence, select_checklists, local_llm's
    required record types): every design type from study_design_types() is analytic, and, when a graph `kg` is
    given, the graph holds no empirical_evidence() contradicting that (a contradicted classification is treated
    as not analytic: the empirical rules apply, and run_checks raises design_classification_consistent)."""
    dts, _ = study_design_types(w, kg)
    if not analytic_designs(dts):
        return False
    return not (kg is not None and empirical_evidence(kg))


def derivation_steps(kg: dict) -> tuple[list[dict], list[dict]]:
    """(derivation steps, those that name their equations: implements_equations or an Equation in inputs/outputs).
    A derivation step outside the second list is what SHACL rule I25 flags (unless it carries a rationale)."""
    eqs = {e.get("id") for e in kg.get("equations") or [] if isinstance(e, dict)}
    steps = [s for s in kg.get("process_steps") or [] if isinstance(s, dict) and s.get("step_type") == "derivation"]
    with_eq = [s for s in steps if _refs(s.get("implements_equations"))
               or eqs & set(_refs(s.get("inputs")) + _refs(s.get("outputs")))]
    return steps, with_eq


def derivation_supported(results: list[dict], kg: dict, analytic: bool) -> list[dict]:
    """Results supported through `derived_by` (score_rubric D7, claim_evidence): only in an analytic study, and only
    when a deriving step names its equations (derivation_steps' second list). In an empirical study a derivation
    step does not stand in for statistics."""
    if not analytic:
        return []
    eq_steps = {s.get("id") for s in derivation_steps(kg)[1]}
    return [r for r in results if isinstance(r, dict) and eq_steps & set(_refs(r.get("derived_by")))]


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


FLOAT_NUMBER = re.compile(r"^\s*(?:supplementary\s+)?(?:fig(?:ure)?(?:s(?=[\s.]))?|tab(?:le)?(?:s(?=[\s.]))?)\.?\s*([A-Z]?\d+(?:\.\d+)*|[IVX]+\b)", re.I)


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


# Printed numbers: one reader, in numread.py (the rules are documented there)
from numread import NUM_RE, WORD_NUM_RE, NumTok, number_tokens, numbers_in, whole_number_phrase  # noqa: E402,F401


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
