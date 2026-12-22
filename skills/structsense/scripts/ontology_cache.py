"""Download-on-demand cache for the trusted ontologies, fetched from their upstream sources (stdlib only).

No ontology file is stored in git or as a GitHub release asset. `ontologies.json` lists, per file, where its
publisher serves it (OBO PURLs, the publisher's own GitHub releases, keyless mirrors such as AberOWL, and
BioPortal, which needs a key) and, when the file is pinned, the sha256 its bytes must have. Files are fetched
lazily into a local cache that is shared across runs and projects:

    ${STRUCTSENSE_ONTOLOGY_CACHE:-${XDG_CACHE_HOME:-~/.cache}/structsense/ontologies}

What was actually fetched is recorded in the cache's lockfile, `ontologies.lock.json`: per file the resolved
URL (never a key), sha256, size, version IRI, conversion tool and time. Copy that lockfile next to a result to
say exactly which ontology bytes it used; `prefetch --lock FILE` refuses anything else.

Sources are tried in order. A pinned file (`sha256` in the manifest) is installed only when a source yields
those bytes; a source serving another version is reported and skipped unless STRUCTSENSE_ONTOLOGY_ACCEPT_NEW=1
(or `--accept-new`), in which case it is installed and the lockfile says it differs from the pin. An unpinned
file (`"pin": "none"`, e.g. an OBO ontology tracked at its latest release) takes whatever its first working
source serves. BioPortal sources are used only when BIOPORTAL_API_KEY is set; the key is sent as a header and
never written anywhere. Some sources need a conversion step (ROBOT for OWL/XML or OBO uploads, LinkML gen-owl
for the BICAN model); it runs only if the tool is installed (`robot` or ROBOT_JAR; `gen-owl`).

Downloads go to a temp file in the cache directory, are hashed, and are moved into place with an atomic
`os.replace`. A per-file lock makes concurrent runs safe (one downloads, the others wait and reuse).

    python -m scripts.ontology_cache path cl.owl          # resolve (downloads if needed)
    python -m scripts.ontology_cache prefetch --all       # or: prefetch cl.owl hp-base.owl; --lock FILE
    python -m scripts.ontology_cache import-local DIR     # seed from a directory of ontology files
    python -m scripts.ontology_cache verify [names]       # re-hash cached files against the lockfile
    python -m scripts.ontology_cache list                 # manifest, sources and cache state
    python -m scripts.ontology_cache lock                 # print the lockfile path and content
    python -m scripts.ontology_cache discover [--add ID]  # maintainer: OBO Foundry / OLS ontologies not listed
    python -m scripts.ontology_cache pin NAME             # maintainer: pin a file at the bytes in the lockfile
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import http.client
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from contextlib import contextmanager
from pathlib import Path
from typing import Callable, Iterator, Optional

try:  # POSIX; on Windows the lock degrades to a no-op (atomic replace still holds)
    import fcntl
except ImportError:  # pragma: no cover
    fcntl = None  # type: ignore

SKILL_DIR = Path(__file__).resolve().parent.parent
MANIFEST_PATH = SKILL_DIR / "ontologies.json"
MANIFEST_FORMAT = 2
LOCK_NAME = "ontologies.lock.json"
ENV_CACHE = "STRUCTSENSE_ONTOLOGY_CACHE"
ENV_ACCEPT_NEW = "STRUCTSENSE_ONTOLOGY_ACCEPT_NEW"
ENV_BIOPORTAL_KEY = "BIOPORTAL_API_KEY"
BIOPORTAL_API = "https://data.bioontology.org"
OBO_REGISTRY = "https://obofoundry.org/registry/ontologies.jsonld"
OLS_ONTOLOGIES = "https://www.ebi.ac.uk/ols4/api/v2/ontologies"
ONTOLOGY_EXTS = (".owl", ".rdf", ".xml", ".ttl", ".nt", ".jsonld")
_CHUNK = 1 << 20
_VERSION_IRI = (re.compile(rb'owl:versionIRI\s+rdf:resource="([^"]+)"'),
                re.compile(rb'owl:versionIRI\s*<([^>]+)>'),
                re.compile(rb'<VersionIRI[^>]*>([^<]+)<'))


class OntologyError(RuntimeError):
    """Base class for every error raised here."""


class OntologyUnavailable(OntologyError):
    """The file is not cached and no source could provide it (offline, HTTP error, no key, no tool)."""

    def __init__(self, msg: str, network: bool = False):
        super().__init__(msg)
        self.network = network


class ChecksumMismatch(OntologyError):
    """Every reachable source served bytes other than the pinned ones."""


def cache_dir() -> Path:
    env = os.environ.get(ENV_CACHE)
    if env:
        return Path(os.path.expanduser(env))
    xdg = os.environ.get("XDG_CACHE_HOME")
    base = Path(os.path.expanduser(xdg)) if xdg else Path.home() / ".cache"
    return base / "structsense" / "ontologies"


def load_manifest(path: Optional[Path] = None) -> dict[str, dict]:
    """name -> entry. Missing manifest => empty (callers then fall back to local files)."""
    p = Path(path) if path else MANIFEST_PATH
    if not p.is_file():
        return {}
    data = json.loads(p.read_text())
    return {e["file"]: e for e in data.get("ontologies", [])}


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(_CHUNK), b""):
            h.update(chunk)
    return h.hexdigest()


def pinned(e: dict) -> bool:
    """A pinned entry must be served with its manifest sha256; `"pin": "none"` tracks the source instead."""
    return bool(e.get("sha256")) and e.get("pin", "sha256") == "sha256"


def sources_of(e: dict) -> list[dict]:
    """The entry's sources, in order. A format-1 entry (`url`, optional `upstream`) reads as plain URLs."""
    if e.get("sources") is not None:
        return list(e["sources"])
    return [{"kind": "url", "url": u} for u in (e.get("url"), e.get("upstream"))
            if isinstance(u, str) and u.startswith(("http://", "https://", "file://"))]


def _entry(name: str, manifest: Optional[dict]) -> dict:
    manifest = load_manifest() if manifest is None else manifest
    if name not in manifest:
        raise OntologyError(f"{name!r} is not listed in the ontology manifest ({MANIFEST_PATH.name})")
    return manifest[name]


# ---------------------------------------------------------------- lockfile

def lock_path(cache: Optional[Path] = None) -> Path:
    return (cache or cache_dir()) / LOCK_NAME


def read_lock(cache: Optional[Path] = None, path: Optional[Path] = None) -> dict[str, dict]:
    p = Path(path) if path else lock_path(cache)
    try:
        data = json.loads(p.read_text())
    except (OSError, ValueError):
        return {}
    return data.get("files", {}) if isinstance(data, dict) else {}


def _record(cache: Path, name: str, rec: Optional[dict]) -> None:
    """Set (or with None, drop) one file's lockfile record; a lock serializes writers. A lockfile that does
    not parse is moved aside (never silently replaced by a one-record file)."""
    with _lock(cache, LOCK_NAME):
        lp = lock_path(cache)
        if lp.is_file():
            try:
                json.loads(lp.read_text())
            except ValueError:
                os.replace(lp, lp.with_name(f"{LOCK_NAME}.corrupt-{int(_dt.datetime.now().timestamp())}"))
        files = read_lock(cache)
        if rec is None:
            files.pop(name, None)
        else:
            files[name] = rec
        fd, tmp = tempfile.mkstemp(prefix=f".{LOCK_NAME}.", suffix=".part", dir=str(cache))
        with os.fdopen(fd, "w") as fh:
            json.dump({"format": 1, "files": dict(sorted(files.items()))}, fh, indent=1)
            fh.write("\n")
        _install(tmp, lock_path(cache))


def _now() -> str:
    return _dt.datetime.now(_dt.timezone.utc).replace(microsecond=0).isoformat()


def version_iri(path: Path) -> Optional[str]:
    """The owl:versionIRI near the top of the file (RDF/XML, Turtle or OWL/XML), if any."""
    try:
        with open(path, "rb") as f:
            head = f.read(256 * 1024)
    except OSError:
        return None
    for rx in _VERSION_IRI:
        m = rx.search(head)
        if m:
            return m.group(1).decode("utf-8", "replace").strip()
    return None


# ---------------------------------------------------------------- cache state

def cached_path(name: str, manifest: Optional[dict] = None, cache: Optional[Path] = None,
                accept_new: Optional[bool] = None) -> Optional[Path]:
    """The cached file if present and of the recorded size; never downloads, never hashes. The lockfile's
    record decides; without one, a pinned entry's manifest size does (e.g. a cache filled by hand). A pinned
    file whose record names other bytes than the pin (the pin was bumped, or another version was taken with
    ACCEPT_NEW) counts as not cached, so a strict run fetches the pinned bytes again."""
    manifest = load_manifest() if manifest is None else manifest
    e = manifest.get(name)
    cache = cache or cache_dir()
    p = cache / name
    if e is None or not p.is_file():
        return None
    size = p.stat().st_size
    rec = read_lock(cache).get(name)
    if rec:
        if pinned(e) and rec.get("sha256") != e["sha256"] and \
                not (accept_new_default() if accept_new is None else accept_new):
            return None
        return p if rec.get("size") == size else None
    return p if pinned(e) and size == e.get("size") else None


@contextmanager
def _lock(cache: Path, name: str) -> Iterator[None]:
    cache.mkdir(parents=True, exist_ok=True)
    # network filesystems emulate flock with POSIX locks, which need a writable descriptor; in a shared
    # (group-writable) cache a new lock file is made group-writable so every member can take it
    path = cache / f".{name}.lock"
    fd = -1
    for attempt in range(20):  # a member who just created it may not have made it group-writable yet
        try:
            fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o664)
            break
        except PermissionError:
            if not path.exists():
                raise OntologyError(f"cannot create the lock file {path}: the cache directory is not writable "
                                    "for you") from None
            if attempt == 19:
                raise OntologyError(f"cannot open the lock file {path}: another user created it without "
                                    "group write; make it group-writable (chmod g+w) or remove it") from None
            time.sleep(0.25)
    try:
        if hasattr(os, "fchmod") and fcntl is not None and cache.stat().st_mode & 0o020:
            try:
                os.fchmod(fd, 0o664)
            except PermissionError:
                pass  # another member's file: already usable, since we could open it for writing
        if fcntl is not None:
            fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


class _SameHostAuth(urllib.request.HTTPRedirectHandler):
    """Carry credential headers (kept unredirected on the request) across a redirect only when it stays on
    the same scheme and host, so a BioPortal key never reaches another server."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        new = super().redirect_request(req, fp, code, msg, headers, newurl)
        if new is not None:
            a, b = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
            if (a.scheme, a.netloc) == (b.scheme, b.netloc):
                for k, v in req.unredirected_hdrs.items():
                    if k != "Host":
                        new.add_unredirected_header(k, v)
        return new


def _open_url(url: str, timeout: float = 120.0, headers: Optional[dict] = None):
    req = urllib.request.Request(url, headers={"User-Agent": "structsense-ontology-cache"})
    if not headers:
        return urllib.request.urlopen(req, timeout=timeout)
    for k, v in headers.items():  # credentials: urllib copies ordinary headers onto any redirect
        req.add_unredirected_header(k, v)
    return urllib.request.build_opener(_SameHostAuth).open(req, timeout=timeout)


def _fetch_to(url: str, tmp_fh, opener: Callable = _open_url, headers: Optional[dict] = None) -> tuple[str, int]:
    h, n = hashlib.sha256(), 0
    with (opener(url, headers=headers) if headers else opener(url)) as r:
        for chunk in iter(lambda: r.read(_CHUNK), b""):
            h.update(chunk)
            tmp_fh.write(chunk)
            n += len(chunk)
        declared = (getattr(r, "headers", None) or {}).get("Content-Length")
        enc = (getattr(r, "headers", None) or {}).get("Content-Encoding")
    if declared and not enc and declared.isdigit() and int(declared) != n:
        raise OSError(f"truncated download: {n} of {declared} bytes")
    return h.hexdigest(), n


def _install(src_tmp: str, dest: Path) -> None:
    # a group-writable cache (setgid, so files keep the group) gets group-writable files
    os.chmod(src_tmp, 0o664 if fcntl is not None and dest.parent.stat().st_mode & 0o020 else 0o644)
    os.replace(src_tmp, dest)


# ---------------------------------------------------------------- sources and conversion

class SourceSkipped(Exception):
    """This source cannot be tried here (no key, no tool); the reason goes into the error message."""


def _bioportal(src: dict) -> tuple[str, dict, str]:
    key = os.environ.get(ENV_BIOPORTAL_KEY, "").strip()
    sub = src.get("submission")
    acr = urllib.parse.quote(str(src["acronym"]), safe="")
    path = f"/ontologies/{acr}/" + (f"submissions/{int(sub)}/download" if sub else "download")
    shown = BIOPORTAL_API + path
    if not key:
        raise SourceSkipped(f"BioPortal {src['acronym']}: set {ENV_BIOPORTAL_KEY} to use it")
    return shown, {"Authorization": f"apikey token={key}"}, shown


def _robot_cmd() -> list[str]:
    exe = shutil.which("robot")
    if exe:
        return [exe]
    jar = os.environ.get("ROBOT_JAR")
    if jar and Path(jar).is_file() and shutil.which("java"):
        return [shutil.which("java"), "-jar", jar]
    raise SourceSkipped("needs ROBOT to convert (install `robot`, or set ROBOT_JAR)")


def _tool_version(cmd: list[str]) -> str:
    try:
        r = subprocess.run(cmd + ["--version"], capture_output=True, text=True, timeout=120)
        return (r.stdout or r.stderr).strip().splitlines()[-1][:120]
    except (OSError, subprocess.SubprocessError, IndexError):
        return "unknown"


_IMPORTS = re.compile(r"<(?:owl:imports\b[^>]*/>|Import>[^<]*</Import>)")


def _robot_convert(raw: str, out: str, src: dict) -> str:
    cmd = _robot_cmd()
    inp = raw
    if src.get("strip_imports"):
        text = Path(raw).read_text(encoding="utf-8", errors="surrogateescape")
        inp = raw + ".noimports" + (Path(src.get("url", "")).suffix or ".owl")
        Path(inp).write_text(_IMPORTS.sub("", text), encoding="utf-8", errors="surrogateescape")
    try:
        r = subprocess.run(cmd + ["convert", "--input", inp, "--format", src.get("format", "owl"),
                                  "--output", out], capture_output=True, text=True, timeout=3600)
    finally:
        if inp != raw and os.path.exists(inp):
            os.unlink(inp)
    if r.returncode != 0:
        raise OSError(f"ROBOT convert failed: {(r.stderr or r.stdout).strip()[-300:]}")
    return _tool_version(cmd)  # e.g. "ROBOT version 1.9.10"


def _linkml_owl(src: dict, out: str, opener: Callable, workdir: str) -> str:
    """Generate OWL (Turtle) from a LinkML schema whose files sit under one pinned base URL."""
    exe = shutil.which("gen-owl")
    if not exe:
        raise SourceSkipped("needs LinkML `gen-owl` to generate the OWL (pip install linkml)")
    base = src["base"].rstrip("/") + "/"
    for f in [src["schema"], *src.get("imports", [])]:
        if not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]*\.ya?ml", f):
            raise SourceSkipped(f"bad LinkML file name {f!r} in the manifest")
        with open(os.path.join(workdir, f), "wb") as fh:
            _fetch_to(base + f, fh, opener)
    with open(out, "wb") as fh:
        r = subprocess.run([exe, "--format", "ttl", src["schema"]], cwd=workdir, stdout=fh,
                           stderr=subprocess.PIPE, text=False, timeout=1800)
    if r.returncode != 0:
        raise OSError(f"gen-owl failed: {r.stderr.decode('utf-8', 'replace').strip()[-300:]}")
    return "LinkML " + _tool_version([exe])  # e.g. "LinkML gen-owl, version 1.12.1"


def _obtain(src: dict, tmp: str, opener: Callable, workdir: str) -> tuple[str, Optional[str]]:
    """Put the source's file at `tmp`; returns (URL to record, conversion tool or None)."""
    kind = src.get("kind", "url")
    if kind == "linkml":
        return src["base"].rstrip("/") + "/" + src["schema"], _linkml_owl(src, tmp, opener, workdir)
    headers: Optional[dict] = None
    if kind == "bioportal":
        url, headers, shown = _bioportal(src)
    else:
        url = shown = src["url"]
    convert = src.get("convert")
    if convert == "robot":
        _robot_cmd()  # fail fast (no download) when ROBOT is missing
    raw = os.path.join(workdir, "download" + (Path(urllib.parse.urlparse(url).path).suffix or ".owl"))
    with open(raw if convert else tmp, "wb") as fh:
        _fetch_to(url, fh, opener, headers)
    if convert == "robot":
        return shown, _robot_convert(raw, tmp, src)
    if convert:
        raise SourceSkipped(f"unknown conversion {convert!r}")
    return shown, None


def accept_new_default() -> bool:
    return os.environ.get(ENV_ACCEPT_NEW, "").strip().lower() in ("1", "true", "yes")


def resolve(name: str, *, manifest: Optional[dict] = None, cache: Optional[Path] = None,
            opener: Callable = _open_url, log: Callable[[str], None] = lambda m: None,
            accept_new: Optional[bool] = None, expect_sha256: Optional[str] = None) -> Path:
    """Local path of ontology `name`, fetching it from its sources on first use. `expect_sha256` (from a
    lockfile) overrides the manifest pin; `accept_new` installs a pinned file's other version."""
    manifest = load_manifest() if manifest is None else manifest
    e = _entry(name, manifest)
    cache = cache or cache_dir()
    accept_new = accept_new_default() if accept_new is None else accept_new
    want = expect_sha256 or (e["sha256"] if pinned(e) else None)

    def hit() -> Optional[Path]:
        p = cached_path(name, manifest, cache, accept_new=accept_new and not expect_sha256)
        if p and expect_sha256:
            rec = read_lock(cache).get(name)
            if (rec.get("sha256") if rec else sha256_file(p)) != expect_sha256:
                return None
        return p

    found = hit()
    if found:
        return found
    dest = cache / name
    with _lock(cache, name):
        found = hit()  # another process may have finished meanwhile
        if found:
            return found
        for stale in list(cache.glob(f".{name}.*.part")) + list(cache.glob(f".{name}.*.work")):
            # left by a killed run: nothing else can be fetching `name` while we hold its lock
            shutil.rmtree(stale, ignore_errors=True) if stale.is_dir() else stale.unlink(missing_ok=True)
        problems: list[str] = []
        network = mismatch = False
        for src in sources_of(e):
            fd, tmp = tempfile.mkstemp(prefix=f".{name}.", suffix=".part", dir=str(cache))
            os.close(fd)
            work = tempfile.mkdtemp(prefix=f".{name}.", suffix=".work", dir=str(cache))
            label = src.get("url") or src.get("acronym") or src.get("base") or src.get("kind")
            try:
                log(f"fetching {name} from {label}")
                url, tool = _obtain(src, tmp, opener, work)
                digest, n = sha256_file(Path(tmp)), os.path.getsize(tmp)
                differs = bool(want) and digest != want
                if differs and not (accept_new and not expect_sha256):
                    mismatch = True
                    hint = ""
                    if tool and src.get("robot_version") and src["robot_version"] not in tool:
                        hint = f"; converted with {tool}, the pin was made with ROBOT {src['robot_version']}"
                    problems.append(f"{label}: serves another version (sha256 {digest[:12]}..., {n} bytes; "
                                    f"pinned {want[:12]}...{hint})")
                    continue
                _install(tmp, dest)
                tmp = ""
                rec = {"sha256": digest, "size": n, "url": url, "kind": src.get("kind", "url"),
                       "version_iri": version_iri(dest), "fetched": _now()}
                if tool:
                    rec["converted_with"] = tool
                if pinned(e):
                    rec["matches_pin"] = digest == e["sha256"]
                if differs:
                    log(f"warning: {name} installed at another version than its pin ({ENV_ACCEPT_NEW})")
                _record(cache, name, rec)
                return dest
            except SourceSkipped as ex:
                problems.append(f"{label}: skipped, {ex}")
            except urllib.error.HTTPError as ex:  # the server answered: not a network outage
                problems.append(f"{label}: HTTP {ex.code}")
            except (urllib.error.URLError, OSError, TimeoutError, subprocess.SubprocessError,
                    http.client.HTTPException, ValueError, KeyError) as ex:
                network = network or (isinstance(ex, (urllib.error.URLError, TimeoutError, ConnectionError))
                                      and not isinstance(ex, urllib.error.HTTPError))
                problems.append(f"{label}: {getattr(ex, 'reason', ex)!s}"[:400])
            finally:
                if tmp and os.path.exists(tmp):
                    os.unlink(tmp)
                shutil.rmtree(work, ignore_errors=True)
    if not sources_of(e):
        problems.append("no public source is known for this file")
    msg = (f"cannot obtain ontology {name} (cache: {cache}):\n  " + "\n  ".join(problems or ["no sources"]) +
           ("\nA source serves another version than the pinned one: set "
            f"{ENV_ACCEPT_NEW}=1 to take it (the lockfile records the difference)." if mismatch else "") +
           "\nIf offline, fill the cache from a machine or directory that has the files: "
           "`python -m scripts.ontology_cache import-local <dir with the ontology files>`, "
           f"or point ${ENV_CACHE} at an existing cache.")
    if mismatch and not network:
        raise ChecksumMismatch(msg)
    raise OntologyUnavailable(msg, network=network)


def import_local(src: Path, names: Optional[list[str]] = None, *, manifest: Optional[dict] = None,
                 cache: Optional[Path] = None, log: Callable[[str], None] = lambda m: None) -> dict:
    """Seed the cache from `src` (an old checkout, a backup, another machine's cache). A pinned file is
    imported only when its sha256 matches; an unpinned one is imported as is. Each import is recorded in
    the lockfile with its source "import-local"."""
    manifest = load_manifest() if manifest is None else manifest
    cache = cache or cache_dir()
    src = Path(src)
    if not src.is_dir():
        raise OntologyError(f"{src} is not a directory")
    out = {"imported": [], "already_cached": [], "mismatch": [], "absent": []}
    for name in (names or sorted(manifest)):
        e = _entry(name, manifest)
        f = src / name
        if not f.is_file():
            out["absent"].append(name)
            continue
        if cached_path(name, manifest, cache):
            out["already_cached"].append(name)
            continue
        digest = sha256_file(f)
        if pinned(e) and (f.stat().st_size != e["size"] or digest != e["sha256"]):
            out["mismatch"].append(name)
            continue
        with _lock(cache, name):
            fd, tmp = tempfile.mkstemp(prefix=f".{name}.", suffix=".part", dir=str(cache))
            try:
                with os.fdopen(fd, "wb") as fh, open(f, "rb") as sf:
                    shutil.copyfileobj(sf, fh, _CHUNK)
                _install(tmp, cache / name)
                tmp = ""
            finally:
                if tmp and os.path.exists(tmp):
                    os.unlink(tmp)
            rec = {"sha256": digest, "size": f.stat().st_size, "url": None, "kind": "import-local",
                   "version_iri": version_iri(cache / name), "fetched": _now()}
            if pinned(e):
                rec["matches_pin"] = True
            _record(cache, name, rec)
        out["imported"].append(name)
        log(f"imported {name}")
    return out


def prefetch(names: Optional[list[str]] = None, lock: Optional[dict] = None, **kw) -> dict:
    """Fetch `names` (default: every manifest entry). With `lock` (a lockfile's files), only those files,
    each required at its recorded sha256."""
    manifest = kw.pop("manifest", None)
    manifest = load_manifest() if manifest is None else manifest
    out = {"ok": [], "failed": {}}
    todo = names or (sorted(lock) if lock else sorted(manifest))
    for name in todo:
        try:
            resolve(name, manifest=manifest, expect_sha256=(lock or {}).get(name, {}).get("sha256"), **kw)
            out["ok"].append(name)
        except OntologyError as ex:
            out["failed"][name] = str(ex)
    return out


def verify(names: Optional[list[str]] = None, *, manifest: Optional[dict] = None,
           cache: Optional[Path] = None) -> dict:
    """Re-hash cached files against the lockfile (or, without a record, the manifest pin)."""
    manifest = load_manifest() if manifest is None else manifest
    cache = cache or cache_dir()
    lock = read_lock(cache)
    out = {"ok": [], "bad": [], "not_cached": [], "unrecorded": [], "not_the_pin": []}
    for name in (names or sorted(manifest)):
        p = cache / name
        e = _entry(name, manifest)
        recorded = (lock.get(name) or {}).get("sha256")
        want = recorded or (e["sha256"] if pinned(e) else None)
        if not p.is_file():
            out["not_cached"].append(name)
        elif want is None:
            out["unrecorded"].append(name)
        elif sha256_file(p) != want:
            out["bad"].append(name)  # the bytes are not what the lockfile says: corrupt or edited
        elif pinned(e) and want != e["sha256"]:
            out["not_the_pin"].append(name)  # another version (ACCEPT_NEW) or a bumped pin: refetched strictly
        else:
            out["ok"].append(name)
    return out


# ---------------------------------------------------------------- maintainer: discovery and pinning

def _get_json(url: str, opener: Callable = _open_url):
    with opener(url) as r:
        return json.loads(r.read().decode("utf-8"))


def discover_obo(manifest: dict, opener: Callable = _open_url) -> list[dict]:
    """Active OBO Foundry ontologies whose main OWL file is not in the manifest."""
    have = set(manifest)
    out = []
    for o in _get_json(OBO_REGISTRY, opener).get("ontologies", []):
        if o.get("activity_status") != "active" or o.get("is_obsolete"):
            continue
        products = [p for p in o.get("products") or [] if str(p.get("id", "")).endswith(".owl")]
        if not products:
            continue
        files = {Path(p["id"]).name for p in products}
        if files & have:
            continue
        out.append({"id": o["id"], "title": o.get("title"), "license": (o.get("license") or {}).get("label"),
                    "products": [{"file": Path(p["id"]).name, "url": p.get("ontology_purl")} for p in products]})
    return out


def discover_ols(manifest: dict, opener: Callable = _open_url, page_size: int = 50) -> list[dict]:
    """OLS4 ontologies (OBO and others) whose loaded file is not in the manifest, with version and license."""
    have = {Path(urllib.parse.urlparse(s.get("url", "")).path).name for e in manifest.values()
            for s in sources_of(e)} | set(manifest)
    out, page = [], 0
    while True:
        data = _get_json(f"{OLS_ONTOLOGIES}?size={page_size}&page={page}", opener)
        elems = data.get("elements") or []
        for o in elems:
            loc = o.get("fileLocation") or ""
            if not loc or Path(urllib.parse.urlparse(loc).path).name in have:
                continue
            lic = o.get("license")
            out.append({"id": o.get("ontologyId"), "title": o.get("title"), "url": loc,
                        "version_iri": o.get("http://www.w3.org/2002/07/owl#versionIRI") or o.get("versionIri"),
                        "license": lic.get("label") if isinstance(lic, dict) else lic})
        page += 1
        if not elems or page >= int(data.get("totalPages") or 0):
            return out


def add_entry(path: Path, entry: dict) -> None:
    data = json.loads(path.read_text())
    if any(e["file"] == entry["file"] for e in data["ontologies"]):
        raise OntologyError(f"{entry['file']} is already in {path.name}")
    data["ontologies"].append(entry)
    data["ontologies"].sort(key=lambda e: e["file"])
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")


def pin_from_lock(path: Path, name: str, cache: Optional[Path] = None) -> dict:
    """Pin `name` in the manifest at the bytes its lockfile record names (sha256, size, version IRI). The
    sources are left as they are: point the first one at a versioned URL by hand if the source moves."""
    rec = read_lock(cache).get(name)
    if not rec:
        raise OntologyError(f"{name} has no lockfile record: fetch it first")
    data = json.loads(path.read_text())
    for e in data["ontologies"]:
        if e["file"] == name:
            e.update({"sha256": rec["sha256"], "size": rec["size"], "pin": "sha256"})
            if rec.get("version_iri"):
                e["version_iri"] = rec["version_iri"]
            path.write_text(json.dumps(data, indent=2, ensure_ascii=False) + "\n")
            return e
    raise OntologyError(f"{name} is not in {path.name}")


# ---------------------------------------------------------------- CLI

def _main(argv: Optional[list[str]] = None) -> int:
    ap = argparse.ArgumentParser(prog="ontology_cache", description=__doc__.split("\n\n")[0])
    ap.add_argument("--manifest", type=Path, help="alternative ontologies.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("path", help="print the local path of one ontology (downloads if needed)")
    p.add_argument("name")
    p.add_argument("--accept-new", action="store_true", help="take another version than the pinned one")
    p = sub.add_parser("prefetch", help="download ontologies into the cache")
    p.add_argument("names", nargs="*")
    p.add_argument("--all", action="store_true")
    p.add_argument("--lock", type=Path, help="a lockfile: fetch its files at exactly its sha256s (this "
                   "replaces those files in the cache; give a project its own STRUCTSENSE_ONTOLOGY_CACHE)")
    p.add_argument("--accept-new", action="store_true", help="take another version than the pinned one")
    p = sub.add_parser("import-local", help="seed the cache from a directory of ontology files")
    p.add_argument("dir", type=Path)
    p = sub.add_parser("verify", help="re-hash cached files against the lockfile")
    p.add_argument("names", nargs="*")
    sub.add_parser("list", help="manifest entries, sources and whether each is cached")
    sub.add_parser("dir", help="print the cache directory")
    sub.add_parser("lock", help="print the lockfile path and its records")
    p = sub.add_parser("discover", help="maintainer: ontologies in OBO Foundry or OLS4 not in the manifest")
    p.add_argument("--ols", action="store_true", help="search OLS4 (also non-OBO) instead of OBO Foundry")
    p.add_argument("--add", metavar="ID", help="add this OBO ontology (its main OWL product, unpinned)")
    p.add_argument("--product", help="with --add: the product file to take, e.g. mondo-simple.owl")
    p = sub.add_parser("pin", help="maintainer: pin a file in the manifest at its lockfile sha256")
    p.add_argument("name")
    a = ap.parse_args(argv)
    say = lambda m: print(m, file=sys.stderr, flush=True)  # noqa: E731
    mpath = a.manifest or MANIFEST_PATH

    if a.cmd == "dir":
        print(cache_dir())
        return 0
    manifest = load_manifest(a.manifest)
    try:
        if a.cmd == "path":
            print(resolve(a.name, manifest=manifest, log=say, accept_new=a.accept_new or None))
        elif a.cmd == "prefetch":
            if not a.names and not a.all and not a.lock:
                ap.error("give ontology file names, --all or --lock FILE")
            lock = read_lock(path=a.lock) if a.lock else None
            if a.lock and not lock:
                ap.error(f"{a.lock} holds no lockfile records")
            r = prefetch(a.names or None, lock=lock, manifest=manifest, log=say, accept_new=a.accept_new or None)
            say(f"cached {len(r['ok'])}; failed {len(r['failed'])}; cache {cache_dir()}")
            for n, why in r["failed"].items():
                say(f"FAILED {n}: {why}")
            return 1 if r["failed"] else 0
        elif a.cmd == "import-local":
            r = import_local(a.dir, manifest=manifest, log=say)
            say(f"imported {len(r['imported'])}, already cached {len(r['already_cached'])}, "
                f"checksum mismatch {len(r['mismatch'])}, absent in dir {len(r['absent'])}; cache {cache_dir()}")
            for n in r["mismatch"]:
                say(f"MISMATCH (not imported) {n}")
            return 1 if r["mismatch"] else 0
        elif a.cmd == "verify":
            r = verify(a.names or None, manifest=manifest)
            say(f"ok {len(r['ok'])}, bad {len(r['bad'])}, not cached {len(r['not_cached'])}, "
                f"cached without a record {len(r['unrecorded'])}, another version than the pin "
                f"{len(r['not_the_pin'])}")
            for n in r["not_the_pin"]:
                say(f"NOT THE PIN {n} (a strict run fetches the pinned bytes again)")
            for n in r["bad"]:
                say(f"BAD {n}")
            return 1 if r["bad"] else 0
        elif a.cmd == "list":
            lock = read_lock()
            for name, e in sorted(manifest.items()):
                state = "cached" if cached_path(name, manifest) else "not cached"
                kinds = ",".join(dict.fromkeys(s.get("kind", "url") for s in sources_of(e))) or "none"
                rec = lock.get(name) or {}
                print(f"{name:<34} {'pinned' if pinned(e) else 'latest':<6} {kinds:<28} {state:<10} "
                      f"{rec.get('version_iri') or ''}")
        elif a.cmd == "lock":
            print(lock_path())
            print(json.dumps(read_lock(), indent=1))
        elif a.cmd == "discover":
            if a.add:
                found = {o["id"]: o for o in discover_obo(manifest)}
                if a.add not in found:
                    raise OntologyError(f"{a.add} is not an active OBO ontology missing from the manifest")
                o = found[a.add]
                prods = [p for p in o["products"] if not a.product or p["file"] == a.product]
                if not prods:
                    raise OntologyError(f"{a.add} has no product {a.product}")
                entry = {"file": prods[0]["file"], "pin": "none", "license": o["license"],
                         "sources": [{"kind": "obo_purl", "url": prods[0]["url"]}]}
                add_entry(mpath, entry)
                say(f"added {entry['file']} ({prods[0]['url']}), unpinned; add a priority.md row to use it")
            else:
                rows = discover_ols(manifest) if a.ols else discover_obo(manifest)
                print(json.dumps(rows, indent=1, ensure_ascii=False))
        elif a.cmd == "pin":
            e = pin_from_lock(mpath, a.name)
            say(f"pinned {a.name} at {e['sha256'][:12]}... ({e.get('version_iri') or 'no version IRI'})")
    except OntologyError as ex:
        say(f"error: {ex}")
        return 2
    except (urllib.error.URLError, OSError, ValueError) as ex:
        say(f"error: {getattr(ex, 'reason', ex)}")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(_main())
