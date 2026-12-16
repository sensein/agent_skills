"""Tests for structsense's download-on-demand ontology cache (scripts/ontology_cache.py).

Nothing large is downloaded: the "release" is a temp directory of tiny fixtures served
through file:// URLs, or a mocked opener. Standard library only.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parents[1]
SKILL = REPO_ROOT / "skills" / "structsense"
sys.path.insert(0, str(SKILL / "scripts"))

import ontology_cache as oc  # noqa: E402

TINY_OWL = b"""<?xml version="1.0"?>
<rdf:RDF xmlns:rdf="http://www.w3.org/1999/02/22-rdf-syntax-ns#"
         xmlns:owl="http://www.w3.org/2002/07/owl#"
         xmlns:rdfs="http://www.w3.org/2000/01/rdf-schema#">
  <owl:Class rdf:about="http://example.org/onto/T_1"><rdfs:label>zebrafish widget</rdfs:label></owl:Class>
</rdf:RDF>
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(self.tmp, ignore_errors=True))
        self.release = self.tmp / "release"
        self.release.mkdir()
        self.cache = self.tmp / "cache"
        self.files = {"tiny.owl": TINY_OWL, "other.ttl": b"@prefix ex: <http://example.org/> .\nex:a a ex:B .\n"}
        entries = []
        for name, data in self.files.items():
            (self.release / name).write_bytes(data)
            entries.append({"file": name, "url": (self.release / name).as_uri(),
                            "sha256": __import__("hashlib").sha256(data).hexdigest(), "size": len(data)})
        self.manifest = {e["file"]: e for e in entries}
        self.manifest_path = self.tmp / "ontologies.json"
        self.manifest_path.write_text(json.dumps({"ontologies": entries}))


class ResolveTests(Base):
    def test_download_verify_and_install(self):
        p = oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache)
        self.assertEqual(p, self.cache / "tiny.owl")
        self.assertEqual(p.read_bytes(), TINY_OWL)
        self.assertEqual([f.name for f in self.cache.iterdir() if f.suffix == ".part"], [])

    def test_cache_reuse_does_not_touch_network(self):
        oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache)
        boom = mock.Mock(side_effect=AssertionError("network used"))
        p = oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache, opener=boom)
        boom.assert_not_called()
        self.assertTrue(p.is_file())

    def test_checksum_mismatch_rejected_and_nothing_cached(self):
        (self.release / "tiny.owl").write_bytes(TINY_OWL + b"<!-- tampered -->")
        with self.assertRaises(oc.ChecksumMismatch):
            oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache)
        self.assertFalse((self.cache / "tiny.owl").exists())
        self.assertEqual([f for f in self.cache.iterdir() if f.suffix == ".part"], [])

    def test_upstream_fallback_used_when_primary_is_bad(self):
        good = self.tmp / "upstream.owl"
        good.write_bytes(TINY_OWL)
        m = {"tiny.owl": dict(self.manifest["tiny.owl"], url=(self.tmp / "nope.owl").as_uri(),
                              upstream="https://example.org/tiny.owl")}
        opener = lambda url: io.BytesIO(TINY_OWL) if url.startswith("https://") else oc._open_url(url)  # noqa: E731
        p = oc.resolve("tiny.owl", manifest=m, cache=self.cache, opener=opener)
        self.assertEqual(p.read_bytes(), TINY_OWL)

    def test_offline_cold_cache_gives_clear_error(self):
        def offline(url):
            raise urllib.error.URLError("Network is unreachable")
        with self.assertRaises(oc.OntologyUnavailable) as cm:
            oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache, opener=offline)
        msg = str(cm.exception)
        self.assertTrue(cm.exception.network)
        for needle in ("tiny.owl", "Network is unreachable", "import-local", oc.ENV_CACHE):
            self.assertIn(needle, msg)

    def test_unknown_name(self):
        with self.assertRaises(oc.OntologyError):
            oc.resolve("nope.owl", manifest=self.manifest, cache=self.cache)

    def test_wrong_size_cached_file_is_redownloaded(self):
        self.cache.mkdir()
        (self.cache / "tiny.owl").write_bytes(b"truncated")
        p = oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache)
        self.assertEqual(p.read_bytes(), TINY_OWL)

    def test_concurrent_resolves_download_once(self):
        calls = []

        def opener(url):
            calls.append(url)
            return oc._open_url(url)
        results = []
        ts = [threading.Thread(target=lambda: results.append(
            oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache, opener=opener))) for _ in range(6)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        self.assertEqual(len(results), 6)
        self.assertEqual(len(calls), 1)


class CacheDirTests(unittest.TestCase):
    def _env(self, **kw):
        keep = {k: v for k, v in os.environ.items() if k not in (oc.ENV_CACHE, "XDG_CACHE_HOME")}
        keep.update(kw)
        return mock.patch.dict(os.environ, keep, clear=True)

    def test_env_override_wins(self):
        with self._env(**{oc.ENV_CACHE: "/x/y", "XDG_CACHE_HOME": "/z"}):
            self.assertEqual(oc.cache_dir(), Path("/x/y"))

    def test_xdg(self):
        with self._env(XDG_CACHE_HOME="/z"):
            self.assertEqual(oc.cache_dir(), Path("/z/structsense/ontologies"))

    def test_default_home(self):
        with self._env(HOME="/home/u"):
            self.assertEqual(oc.cache_dir(), Path.home() / ".cache" / "structsense" / "ontologies")

    def test_env_var_used_by_resolve(self):
        base = Base("run")  # reuse fixture builder without running a test
        base.setUp()
        try:
            with self._env(**{oc.ENV_CACHE: str(base.tmp / "envcache")}):
                p = oc.resolve("tiny.owl", manifest=base.manifest)
            self.assertEqual(p.parent, base.tmp / "envcache")
        finally:
            base.tearDown()

    def test_no_cache_override_in_cli_dir(self):
        with self._env(**{oc.ENV_CACHE: "/q"}):
            r = subprocess.run([sys.executable, str(SKILL / "scripts" / "ontology_cache.py"), "dir"],
                               capture_output=True, text=True, env=os.environ)
        self.assertEqual(r.stdout.strip(), "/q")


class ImportLocalTests(Base):
    def test_imports_matching_skips_mismatch(self):
        src = self.tmp / "checkout"
        src.mkdir()
        (src / "tiny.owl").write_bytes(TINY_OWL)
        (src / "other.ttl").write_bytes(b"corrupt")
        r = oc.import_local(src, manifest=self.manifest, cache=self.cache)
        self.assertEqual(r["imported"], ["tiny.owl"])
        self.assertEqual(r["mismatch"], ["other.ttl"])
        self.assertTrue((self.cache / "tiny.owl").is_file())
        self.assertFalse((self.cache / "other.ttl").exists())

    def test_idempotent_and_absent(self):
        src = self.tmp / "checkout"
        src.mkdir()
        (src / "tiny.owl").write_bytes(TINY_OWL)
        oc.import_local(src, manifest=self.manifest, cache=self.cache)
        r = oc.import_local(src, manifest=self.manifest, cache=self.cache)
        self.assertEqual(r["already_cached"], ["tiny.owl"])
        self.assertEqual(r["absent"], ["other.ttl"])

    def test_imported_file_resolves_offline(self):
        src = self.tmp / "checkout"
        src.mkdir()
        (src / "tiny.owl").write_bytes(TINY_OWL)
        oc.import_local(src, manifest=self.manifest, cache=self.cache)
        boom = mock.Mock(side_effect=AssertionError("network used"))
        oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache, opener=boom)

    def test_not_a_directory(self):
        with self.assertRaises(oc.OntologyError):
            oc.import_local(self.tmp / "missing", manifest=self.manifest, cache=self.cache)


class PrefetchVerifyCliTests(Base):
    def _cli(self, *args):
        env = dict(os.environ, **{oc.ENV_CACHE: str(self.cache)})
        return subprocess.run([sys.executable, str(SKILL / "scripts" / "ontology_cache.py"),
                               "--manifest", str(self.manifest_path), *args],
                              capture_output=True, text=True, env=env)

    def test_prefetch_all_then_verify(self):
        r = self._cli("prefetch", "--all")
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(sorted(p.name for p in self.cache.glob("*") if not p.name.startswith(".")),
                         [oc.LOCK_NAME, "other.ttl", "tiny.owl"])
        self.assertEqual(self._cli("verify").returncode, 0)
        (self.cache / "tiny.owl").write_bytes(b"x" * len(TINY_OWL))
        self.assertEqual(self._cli("verify").returncode, 1)

    def test_prefetch_names_only(self):
        self.assertEqual(self._cli("prefetch", "tiny.owl").returncode, 0)
        self.assertFalse((self.cache / "other.ttl").exists())

    def test_prefetch_requires_selection(self):
        self.assertNotEqual(self._cli("prefetch").returncode, 0)

    def test_prefetch_failure_exit_code(self):
        (self.release / "tiny.owl").unlink()
        r = self._cli("prefetch", "tiny.owl")
        self.assertEqual(r.returncode, 1)
        self.assertIn("FAILED tiny.owl", r.stderr)

    def test_cli_import_local(self):
        src = self.tmp / "checkout"
        src.mkdir()
        (src / "tiny.owl").write_bytes(TINY_OWL)
        r = self._cli("import-local", str(src))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertTrue((self.cache / "tiny.owl").is_file())

    def test_path_cold_cache_offline_error_exit(self):
        (self.release / "tiny.owl").unlink()
        r = self._cli("path", "tiny.owl")
        self.assertEqual(r.returncode, 2)
        self.assertIn("import-local", r.stderr)


class ManifestTests(unittest.TestCase):
    def test_shipped_manifest_is_well_formed_and_never_points_at_github_assets(self):
        data = json.loads((SKILL / "ontologies.json").read_text())
        self.assertEqual(data["format"], oc.MANIFEST_FORMAT)
        names = [e["file"] for e in data["ontologies"]]
        self.assertEqual(len(names), len(set(names)))
        self.assertGreater(len(names), 100)
        kinds = {"obo_purl", "github_release", "github_raw", "aberowl", "url", "bioportal", "linkml"}
        for e in data["ontologies"]:
            self.assertNotIn("url", e)  # format 1's single asset URL is gone
            if oc.pinned(e):
                self.assertRegex(e["sha256"], r"^[0-9a-f]{64}$")
                self.assertGreater(e["size"], 0)
            else:
                self.assertEqual(e.get("pin"), "none")
            for src in e["sources"]:
                self.assertIn(src["kind"], kinds)
                url = src.get("url") or src.get("base") or ""
                self.assertNotIn("sensein/agent_skills", url)
                self.assertNotIn("/releases/download/structsense-ontologies", url)
                if src["kind"] == "bioportal":
                    self.assertTrue(src["acronym"])
                    self.assertNotIn("apikey", json.dumps(src).lower())
                if src["kind"] == "github_raw":  # a commit, never a moving branch
                    self.assertRegex(url, r"githubusercontent\.com/[^/]+/[^/]+/([0-9a-f]{40}|v[0-9][^/]*)/")  # a commit or a release tag

    def test_every_enabled_priority_file_has_a_source(self):
        import concept_mapping as cm
        manifest = oc.load_manifest()
        rows = cm.read_priority_table(SKILL / "trusted_ontologes" / "priority.md")
        enabled = [r for r in rows if str(r.get("priority")).isdigit()]
        self.assertGreater(len(enabled), 20)
        for r in enabled:
            self.assertIn(r["file"], manifest, r["file"])
            self.assertTrue(oc.sources_of(manifest[r["file"]]), r["file"])


class UpstreamSourceTests(Base):
    """Format 2: several sources per file, pins, the lockfile, BioPortal keys and conversion tools."""

    def _entry(self, name="tiny.owl", **kw):
        e = {"file": name, "sha256": self.manifest[name]["sha256"], "size": self.manifest[name]["size"],
             "sources": [{"kind": "obo_purl", "url": (self.release / name).as_uri()}]}
        e.update(kw)
        return {name: e}

    def test_lockfile_records_what_was_fetched(self):
        m = self._entry()
        oc.resolve("tiny.owl", manifest=m, cache=self.cache)
        rec = oc.read_lock(self.cache)["tiny.owl"]
        self.assertEqual(rec["sha256"], self.manifest["tiny.owl"]["sha256"])
        self.assertEqual(rec["url"], (self.release / "tiny.owl").as_uri())
        self.assertTrue(rec["matches_pin"])
        self.assertIn("fetched", rec)

    def test_other_version_skipped_then_next_source_used(self):
        newer = self.tmp / "newer.owl"
        newer.write_bytes(TINY_OWL + b"<!-- next release -->")
        m = self._entry(sources=[{"kind": "aberowl", "url": newer.as_uri()},
                                 {"kind": "obo_purl", "url": (self.release / "tiny.owl").as_uri()}])
        p = oc.resolve("tiny.owl", manifest=m, cache=self.cache, accept_new=False)
        self.assertEqual(p.read_bytes(), TINY_OWL)

    def test_other_version_refused_unless_accepted(self):
        newer = self.tmp / "newer.owl"
        newer.write_bytes(TINY_OWL + b"<!-- next release -->")
        m = self._entry(sources=[{"kind": "aberowl", "url": newer.as_uri()}])
        with self.assertRaises(oc.ChecksumMismatch) as cm:
            oc.resolve("tiny.owl", manifest=m, cache=self.cache, accept_new=False)
        self.assertIn(oc.ENV_ACCEPT_NEW, str(cm.exception))
        with mock.patch.dict(os.environ, {oc.ENV_ACCEPT_NEW: "1"}):
            p = oc.resolve("tiny.owl", manifest=m, cache=self.cache)
        self.assertEqual(p.read_bytes(), newer.read_bytes())
        rec = oc.read_lock(self.cache)["tiny.owl"]
        self.assertFalse(rec["matches_pin"])
        boom = mock.Mock(side_effect=AssertionError("network used"))
        with mock.patch.dict(os.environ, {oc.ENV_ACCEPT_NEW: "1"}):  # reused while ACCEPT_NEW holds
            self.assertEqual(oc.resolve("tiny.owl", manifest=m, cache=self.cache, opener=boom), p)

    def test_unpinned_takes_the_source_and_records_version_iri(self):
        data = TINY_OWL.replace(b"<owl:Class", b'<owl:Ontology><owl:versionIRI rdf:resource='
                                b'"http://example.org/onto/releases/2026-12-01/tiny.owl"/></owl:Ontology><owl:Class', 1)
        f = self.tmp / "latest.owl"
        f.write_bytes(data)
        m = {"tiny.owl": {"file": "tiny.owl", "pin": "none", "sources": [{"kind": "obo_purl", "url": f.as_uri()}]}}
        oc.resolve("tiny.owl", manifest=m, cache=self.cache)
        rec = oc.read_lock(self.cache)["tiny.owl"]
        self.assertEqual(rec["version_iri"], "http://example.org/onto/releases/2026-12-01/tiny.owl")
        self.assertNotIn("matches_pin", rec)

    def test_lockfile_reproduction_requires_its_bytes(self):
        m = self._entry()
        oc.resolve("tiny.owl", manifest=m, cache=self.cache)
        lock = oc.read_lock(self.cache)
        r = oc.prefetch(lock=lock, manifest=m, cache=self.cache)
        self.assertEqual(r["ok"], ["tiny.owl"])
        bad = {"tiny.owl": dict(lock["tiny.owl"], sha256="0" * 64)}
        r = oc.prefetch(lock=bad, manifest=m, cache=self.cache, accept_new=True)
        self.assertIn("tiny.owl", r["failed"])  # accept-new never overrides a lockfile

    def test_bioportal_needs_a_key_and_never_records_it(self):
        m = self._entry(sources=[{"kind": "bioportal", "acronym": "TINY", "submission": 3}])
        seen = {}

        def opener(url, headers=None):
            seen.update(url=url, headers=headers)
            return io.BytesIO(TINY_OWL)
        with mock.patch.dict(os.environ, {oc.ENV_BIOPORTAL_KEY: ""}):
            with self.assertRaises(oc.OntologyUnavailable) as cm:
                oc.resolve("tiny.owl", manifest=m, cache=self.cache, opener=opener)
        self.assertIn(oc.ENV_BIOPORTAL_KEY, str(cm.exception))
        self.assertEqual(seen, {})
        with mock.patch.dict(os.environ, {oc.ENV_BIOPORTAL_KEY: "secret-key-123"}):
            oc.resolve("tiny.owl", manifest=m, cache=self.cache, opener=opener)
        self.assertEqual(seen["url"], "https://data.bioontology.org/ontologies/TINY/submissions/3/download")
        self.assertEqual(seen["headers"], {"Authorization": "apikey token=secret-key-123"})
        self.assertNotIn("secret-key-123", oc.lock_path(self.cache).read_text())

    def test_missing_robot_skips_without_downloading(self):
        m = self._entry(sources=[{"kind": "aberowl", "url": "https://example.org/x.owl", "convert": "robot"}])
        boom = mock.Mock(side_effect=AssertionError("downloaded although ROBOT is missing"))
        with mock.patch.object(oc.shutil, "which", return_value=None), mock.patch.dict(os.environ, {"ROBOT_JAR": ""}):
            with self.assertRaises(oc.OntologyUnavailable) as cm:
                oc.resolve("tiny.owl", manifest=m, cache=self.cache, opener=boom)
        self.assertIn("ROBOT", str(cm.exception))

    def test_robot_conversion_strips_imports_when_asked(self):
        robot = self.tmp / "robot"
        robot.write_text("#!/bin/sh\n[ \"$1\" = --version ] && { echo 'ROBOT version 9.9'; exit 0; }\n"
                         "grep -q Import \"$3\" && exit 3\ncp \"$3\" \"$7\"\n")
        robot.chmod(0o755)
        src_file = self.tmp / "up.owl"
        src_file.write_bytes(TINY_OWL.replace(b"<owl:Class", b"<Import>http://x.org/y.owl</Import><owl:Class", 1))
        m = {"tiny.owl": {"file": "tiny.owl", "pin": "none", "sources": [
            {"kind": "aberowl", "url": src_file.as_uri(), "convert": "robot", "strip_imports": True}]}}
        with mock.patch.dict(os.environ, {"PATH": f"{self.tmp}:{os.environ['PATH']}"}):
            p = oc.resolve("tiny.owl", manifest=m, cache=self.cache)
        self.assertNotIn(b"Import", p.read_bytes())
        self.assertEqual(oc.read_lock(self.cache)["tiny.owl"]["converted_with"], "ROBOT version 9.9")

    def test_no_sources_says_so(self):
        m = self._entry(sources=[])
        with self.assertRaises(oc.OntologyUnavailable) as cm:
            oc.resolve("tiny.owl", manifest=m, cache=self.cache)
        self.assertIn("no public source", str(cm.exception))

    def test_import_local_unpinned_is_recorded(self):
        src = self.tmp / "backup"
        src.mkdir()
        (src / "tiny.owl").write_bytes(b"anything")
        m = {"tiny.owl": {"file": "tiny.owl", "pin": "none", "sources": []}}
        r = oc.import_local(src, manifest=m, cache=self.cache)
        self.assertEqual(r["imported"], ["tiny.owl"])
        self.assertEqual(oc.read_lock(self.cache)["tiny.owl"]["kind"], "import-local")
        self.assertEqual(oc.verify(manifest=m, cache=self.cache)["ok"], ["tiny.owl"])

    def test_discover_and_pin(self):
        registry = {"ontologies": [
            {"id": "zzz", "title": "Z", "activity_status": "active", "license": {"label": "CC BY 4.0"},
             "products": [{"id": "zzz.owl", "ontology_purl": "http://purl.obolibrary.org/obo/zzz.owl"}]},
            {"id": "old", "activity_status": "inactive", "products": [{"id": "old.owl"}]},
            {"id": "tiny", "activity_status": "active", "products": [{"id": "tiny.owl"}]}]}
        opener = lambda url: io.BytesIO(json.dumps(registry).encode())  # noqa: E731
        rows = oc.discover_obo(self.manifest, opener)
        self.assertEqual([r["id"] for r in rows], ["zzz"])
        mpath = self.tmp / "m.json"
        mpath.write_text(json.dumps({"format": 2, "ontologies": [{"file": "tiny.owl", "pin": "none", "sources": [
            {"kind": "obo_purl", "url": (self.release / "tiny.owl").as_uri()}]}]}))
        oc.add_entry(mpath, {"file": "zzz.owl", "pin": "none", "sources": [{"kind": "obo_purl", "url": "u"}]})
        with self.assertRaises(oc.OntologyError):
            oc.add_entry(mpath, {"file": "zzz.owl", "sources": []})
        oc.resolve("tiny.owl", manifest=oc.load_manifest(mpath), cache=self.cache)
        e = oc.pin_from_lock(mpath, "tiny.owl", cache=self.cache)
        self.assertTrue(oc.pinned(e))
        self.assertEqual(e["sha256"], self.manifest["tiny.owl"]["sha256"])


class ReviewFixTests(Base):
    """Regression tests for the PR #138 review (pins on warm caches, HTTP errors, keys on redirects,
    truncation, cold-cache readme, lockfile corruption, stale temp files)."""

    def _entry(self, **kw):
        e = {"file": "tiny.owl", "sha256": self.manifest["tiny.owl"]["sha256"], "size": len(TINY_OWL),
             "sources": [{"kind": "obo_purl", "url": (self.release / "tiny.owl").as_uri()}]}
        e.update(kw)
        return {"tiny.owl": e}

    def test_pin_bump_reaches_a_warm_cache(self):
        old = self.tmp / "old.owl"
        old.write_bytes(TINY_OWL + b"<!-- old -->")
        m_old = {"tiny.owl": {"file": "tiny.owl", "sha256": __import__("hashlib").sha256(old.read_bytes()).hexdigest(),
                              "size": old.stat().st_size, "sources": [{"kind": "url", "url": old.as_uri()}]}}
        oc.resolve("tiny.owl", manifest=m_old, cache=self.cache)
        p = oc.resolve("tiny.owl", manifest=self._entry(), cache=self.cache, accept_new=False)  # pin bumped
        self.assertEqual(p.read_bytes(), TINY_OWL)
        self.assertEqual(oc.verify(manifest=self._entry(), cache=self.cache)["ok"], ["tiny.owl"])

    def test_accept_new_does_not_stick_for_strict_runs(self):
        newer = self.tmp / "newer.owl"
        newer.write_bytes(TINY_OWL + b"<!-- next -->")
        m = self._entry(sources=[{"kind": "aberowl", "url": newer.as_uri()},
                                 {"kind": "obo_purl", "url": (self.release / "tiny.owl").as_uri()}])
        m_new_first = self._entry(sources=[{"kind": "aberowl", "url": newer.as_uri()}])
        oc.resolve("tiny.owl", manifest=m_new_first, cache=self.cache, accept_new=True)
        self.assertEqual(oc.verify(manifest=m, cache=self.cache)["not_the_pin"], ["tiny.owl"])
        self.assertIsNone(oc.cached_path("tiny.owl", m, self.cache, accept_new=False))
        p = oc.resolve("tiny.owl", manifest=m, cache=self.cache, accept_new=False)
        self.assertEqual(p.read_bytes(), TINY_OWL)

    def test_http_error_is_not_a_network_outage(self):
        def opener(url):
            raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
        with self.assertRaises(oc.OntologyUnavailable) as cm:
            oc.resolve("tiny.owl", manifest=self._entry(), cache=self.cache, opener=opener)
        self.assertFalse(cm.exception.network)
        self.assertIn("HTTP 404", str(cm.exception))

    def test_mismatch_plus_404_is_a_checksum_mismatch(self):
        newer = self.tmp / "newer.owl"
        newer.write_bytes(TINY_OWL + b"<!-- next -->")
        m = self._entry(sources=[{"kind": "aberowl", "url": newer.as_uri()},
                                 {"kind": "url", "url": "https://example.org/gone.owl"}])

        def opener(url):
            if url.startswith("https://"):
                raise urllib.error.HTTPError(url, 404, "Not Found", {}, None)
            return oc._open_url(url)
        with self.assertRaises(oc.ChecksumMismatch):
            oc.resolve("tiny.owl", manifest=m, cache=self.cache, accept_new=False, opener=opener)

    def test_malformed_source_is_reported_not_raised(self):
        m = self._entry(sources=[{"kind": "url"}, {"kind": "obo_purl", "url": (self.release / "tiny.owl").as_uri()}])
        self.assertTrue(oc.resolve("tiny.owl", manifest=m, cache=self.cache).is_file())

    def test_truncated_download_is_refused(self):
        class Short(io.BytesIO):
            headers = {"Content-Length": "100000"}
        with self.assertRaises(oc.OntologyUnavailable) as cm:
            oc.resolve("tiny.owl", manifest={"tiny.owl": {"file": "tiny.owl", "pin": "none", "sources": [
                {"kind": "url", "url": "https://example.org/t.owl"}]}}, cache=self.cache,
                opener=lambda url: Short(TINY_OWL[:12]))
        self.assertIn("truncated", str(cm.exception))
        self.assertFalse((self.cache / "tiny.owl").exists())

    def test_key_kept_on_same_host_redirect_dropped_on_other_host(self):
        import http.server
        got = {}

        class H(http.server.BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_GET(self):
                got[(self.server.server_port, self.path)] = self.headers.get("Authorization")
                if self.path == "/start":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/same")
                elif self.path == "/same":
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{other.server_port}/other")
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                self.end_headers()
                if self.path == "/other":
                    self.wfile.write(b"ok")
        a = http.server.HTTPServer(("127.0.0.1", 0), H)
        other = http.server.HTTPServer(("127.0.0.1", 0), H)
        for srv in (a, other):
            threading.Thread(target=srv.serve_forever, daemon=True).start()
            self.addCleanup(srv.server_close)
            self.addCleanup(srv.shutdown)
        with oc._open_url(f"http://127.0.0.1:{a.server_port}/start", headers={"Authorization": "apikey token=K"}) as r:
            self.assertEqual(r.read(), b"ok")
        self.assertEqual(got[(a.server_port, "/start")], "apikey token=K")
        self.assertEqual(got[(a.server_port, "/same")], "apikey token=K")
        self.assertIsNone(got[(other.server_port, "/other")])

    def test_bioportal_acronym_is_escaped(self):
        url, _, _ = (lambda: (mock.patch.dict(os.environ, {oc.ENV_BIOPORTAL_KEY: "k"}).start(),
                              oc._bioportal({"acronym": "A/../B?x", "submission": 2}))[1])()
        mock.patch.stopall()
        self.assertEqual(url, "https://data.bioontology.org/ontologies/A%2F..%2FB%3Fx/submissions/2/download")

    def test_linkml_file_names_are_checked(self):
        with mock.patch.object(oc.shutil, "which", return_value="/bin/true"):
            with self.assertRaises(oc.SourceSkipped):
                oc._linkml_owl({"base": "https://x/", "schema": "../evil.yaml"}, str(self.tmp / "o"),
                               oc._open_url, str(self.tmp))
            with self.assertRaises(oc.SourceSkipped):
                oc._linkml_owl({"base": "https://x/", "schema": "-o.yaml"}, str(self.tmp / "o"),
                               oc._open_url, str(self.tmp))

    def test_corrupt_lockfile_is_moved_aside(self):
        self.cache.mkdir()
        oc.lock_path(self.cache).write_text("{not json")
        oc.resolve("tiny.owl", manifest=self._entry(), cache=self.cache)
        self.assertEqual(len(list(self.cache.glob(oc.LOCK_NAME + ".corrupt-*"))), 1)
        self.assertIn("tiny.owl", oc.read_lock(self.cache))

    def test_stale_temp_files_are_cleaned(self):
        self.cache.mkdir()
        (self.cache / ".tiny.owl.abc.part").write_bytes(b"x")
        (self.cache / ".tiny.owl.def.work").mkdir()
        oc.resolve("tiny.owl", manifest=self._entry(), cache=self.cache)
        self.assertEqual(sorted(f.name for f in self.cache.glob(".tiny.owl.*")), [".tiny.owl.lock"])

    def test_readme_on_a_cold_cache_with_unpinned_entries(self):
        import concept_mapping as cm
        mpath = self.tmp / "m.json"
        mpath.write_text(json.dumps({"format": 2, "ontologies": [
            {"file": "tiny.owl", "pin": "none", "sources": [{"kind": "obo_purl", "url": "https://x/tiny.owl"}]}]}))
        prio = self.tmp / "priority.md"
        prio.write_text("| Priority | Name | File | CURIE prefix | Namespace | Labels | Notes |\n"
                        "|---:|---|---|---|---|---|---|\n| 1 | tiny | tiny.owl | TINY | - | * | fixture |\n")
        empty = self.tmp / "no_files"
        empty.mkdir()
        cfg = {"trusted_ontologies": {"directory": str(empty), "priority_file": str(prio),
                                      "lexicon_dir": str(self.tmp / "lex")}}
        with mock.patch.dict(os.environ, {oc.ENV_CACHE: str(self.cache)}), \
                mock.patch.object(oc, "MANIFEST_PATH", mpath):
            n = cm.write_readme(cm.Lexicon(cfg), self.tmp / "README.md")
        self.assertEqual(n, 1)
        self.assertIn("| not cached |", (self.tmp / "README.md").read_text())


class SharedCacheTests(Base):
    def test_unwritable_lock_file_gives_a_clear_error(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores file modes")
        self.cache.mkdir()
        lk = self.cache / ".tiny.owl.lock"
        lk.write_text("")
        lk.chmod(0o444)  # as if another member created it without group write
        with mock.patch.object(oc.time, "sleep"), self.assertRaises(oc.OntologyError) as cm:
            oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache)
        self.assertIn("chmod g+w", str(cm.exception))

    def test_group_writable_cache_gets_group_writable_files(self):
        self.cache.mkdir()
        self.cache.chmod(0o2775)
        old = os.umask(0o077)  # a restrictive umask must not leave files private
        try:
            p = oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache)
        finally:
            os.umask(old)
        self.assertEqual(p.stat().st_mode & 0o777, 0o664)
        self.assertEqual(oc.lock_path(self.cache).stat().st_mode & 0o777, 0o664)
        self.assertEqual((self.cache / ".tiny.owl.lock").stat().st_mode & 0o777, 0o664)


class SharedCacheMoreTests(Base):
    def test_private_cache_keeps_owner_only_write(self):
        self.cache.mkdir()
        self.cache.chmod(0o755)
        p = oc.resolve("tiny.owl", manifest=self.manifest, cache=self.cache)
        self.assertEqual(p.stat().st_mode & 0o777, 0o644)

    def test_fd_closed_when_fchmod_fails(self):
        self.cache.mkdir()
        self.cache.chmod(0o2775)
        closed = []
        real_close = os.close
        with mock.patch.object(oc.os, "fchmod", side_effect=OSError(30, "Read-only file system")), \
                mock.patch.object(oc.os, "close", side_effect=lambda fd: (closed.append(fd), real_close(fd))):
            with self.assertRaises(OSError):
                with oc._lock(self.cache, "tiny.owl"):
                    pass
        self.assertEqual(len(closed), 1)

    def test_unwritable_cache_dir_says_so(self):
        if os.geteuid() == 0:
            self.skipTest("root ignores file modes")
        self.cache.mkdir()
        self.cache.chmod(0o555)
        self.addCleanup(self.cache.chmod, 0o755)
        with self.assertRaises(oc.OntologyError) as cm:
            with oc._lock(self.cache, "tiny.owl"):
                pass
        self.assertIn("not writable", str(cm.exception))


class SkillSizeTests(unittest.TestCase):
    @staticmethod
    def _size(skip: tuple = ()) -> int:
        total = 0
        for p in SKILL.rglob("*"):
            rel = p.relative_to(SKILL).parts
            if p.is_file() and "__pycache__" not in rel and "lexicon" not in rel \
                    and not any(rel[:len(s)] == s for s in skip):
                total += p.stat().st_size
        return total

    def test_skill_folder_well_under_plugin_limit(self):
        # claude.ai caps a plugin at 200 MB. The folder is ~16 MB without the ontologies:
        # the bundled ABCD/HBCD dictionaries (~9 MB) and examples (~3 MB) are intentional,
        # so 5 MB is not reachable here; guard against a regression with a 20 MB ceiling.
        n = self._size()
        self.assertLess(n, 20 * 1024 * 1024, f"skills/structsense is {n / 1e6:.1f} MB")

    def test_no_bundled_ontology_files(self):
        left = [p.name for p in (SKILL / "trusted_ontologes").iterdir()
                if p.suffix.lower() in oc.ONTOLOGY_EXTS]
        self.assertEqual(left, [])


class ConceptMappingIntegrationTests(Base):
    """The lexicon reads ontologies through the cache; names and behaviour are unchanged."""

    def _cfg(self, empty_dir: Path) -> dict:
        prio = self.tmp / "priority.md"
        prio.write_text("| Priority | Name | File | CURIE prefix | Namespace | Labels | Notes |\n"
                        "|---:|---|---|---|---|---|---|\n"
                        "| 1 | tiny | tiny.owl | TINY | http://example.org/onto/ | * | fixture |\n")
        return {"trusted_ontologies": {"directory": str(empty_dir), "priority_file": str(prio),
                                       "lexicon_dir": str(self.tmp / "lex"),
                                       "match_properties": {"exact": ["http://www.w3.org/2000/01/rdf-schema#label"]}}}

    def test_lexicon_downloads_lazily_then_indexes_from_cache(self):
        import concept_mapping as cm
        empty = self.tmp / "no_files"
        empty.mkdir()
        with mock.patch.dict(os.environ, {oc.ENV_CACHE: str(self.cache)}), \
                mock.patch.object(oc, "MANIFEST_PATH", self.manifest_path):
            lex = cm.Lexicon(self._cfg(empty))
            src = lex.sources[0]
            self.assertFalse(src.path.is_file())          # cold: nothing downloaded by merely looking
            self.assertFalse(self.cache.exists())
            lex.ensure_built()                             # first use downloads, then indexes
            self.assertEqual(src.path, self.cache / "tiny.owl")
            self.assertEqual(lex.status()["tiny"]["classes"], 1)
            hits = lex.query(["zebrafish widget"])
            self.assertEqual([h[2] for h in hits], ["http://example.org/onto/T_1"])

    def test_directory_file_takes_precedence_over_cache(self):
        import concept_mapping as cm
        d = self.tmp / "dir"
        d.mkdir()
        (d / "tiny.owl").write_bytes(TINY_OWL)
        with mock.patch.dict(os.environ, {oc.ENV_CACHE: str(self.cache)}), \
                mock.patch.object(oc, "MANIFEST_PATH", self.manifest_path):
            lex = cm.Lexicon(self._cfg(d))
            lex.ensure_built()
            self.assertEqual(lex.sources[0].path, d / "tiny.owl")
            self.assertFalse(self.cache.exists())

    def test_offline_cold_cache_skips_with_warning(self):
        import concept_mapping as cm
        (self.release / "tiny.owl").unlink()
        empty = self.tmp / "no_files"
        empty.mkdir()
        with mock.patch.dict(os.environ, {oc.ENV_CACHE: str(self.cache)}), \
                mock.patch.object(oc, "MANIFEST_PATH", self.manifest_path):
            lex = cm.Lexicon(self._cfg(empty))
            with self.assertLogs("concept_mapping", level="WARNING") as logs:
                lex.ensure_built()
            self.assertTrue(any("unavailable" in m for m in logs.output))
            self.assertEqual([s.name for s in lex.missing_files()], ["tiny"])


if __name__ == "__main__":
    unittest.main()
