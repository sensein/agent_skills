"""Artifact probing and reproducibility scoring (#191): a repository linked as a plain URL goes through the
repository probe, no "unversioned software" fact without software, D1-D3 not applicable by an explicit rule,
D3 never based on the publication record, D4 counting parameter/method findings by type and severity, the PDF
VersionType from its source, and ML-REPRO only when machine learning is involved.

Synthetic inputs only: the HTTP layer is a fake session, so no test touches the network.
Run: python -m unittest tests.test_artifact_scoring   (from the skill directory)
"""
from __future__ import annotations

import io
import json
import os
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest import mock

SKILL = Path(__file__).resolve().parents[1]
SCRIPTS = SKILL / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS / "artifacts"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
from test_pipeline_scripts import make_work, run, write  # noqa: E402

import probe  # noqa: E402
import score_rubric  # noqa: E402

REPO_SENTENCE = "The analysis code is openly available at https://github.com/example-lab/rapid-tool."


class FakeResponse:
    def __init__(self, status=200, payload=None, url="", headers=None):
        self.status_code = status
        self._payload = payload
        self.url = url
        self.headers = headers or {"content-type": "text/html"}

    def json(self):
        return self._payload

    def close(self):
        pass


class FakeSession:
    """Answers the GitHub and GitLab APIs for one repository each; records every URL asked for."""

    def __init__(self):
        self.calls = []

    def head(self, url, **_):
        self.calls.append(("HEAD", url))
        return FakeResponse(200, url=url)

    def get(self, url, **_):
        self.calls.append(("GET", url))
        if url == "https://api.github.com/repos/example-lab/rapid-tool":
            return FakeResponse(200, {"license": {"spdx_id": "MIT"}, "pushed_at": "2026-01-02T00:00:00Z",
                                      "archived": False, "default_branch": "main", "stargazers_count": 3}, url)
        if url.endswith("/contents/"):
            return FakeResponse(200, [{"name": "README.md"}, {"name": "pyproject.toml"}, {"name": "tests"}], url)
        if url.endswith("/releases?per_page=1"):
            return FakeResponse(200, [{"tag_name": "v1.0"}], url)
        if url.endswith("/tags?per_page=1"):
            return FakeResponse(200, [{"name": "v1.0"}], url)
        if url.startswith("https://gitlab.com/api/v4/projects/grp%2Fsub%2Fproj"):
            if "?license=true" in url:
                return FakeResponse(200, {"license": {"key": "apache-2.0"}, "last_activity_at": "2026-02-01",
                                          "archived": False, "default_branch": "main", "star_count": 1}, url)
            if "/repository/tree" in url:
                return FakeResponse(200, [{"name": "Dockerfile"}, {"name": "README"}], url)
            return FakeResponse(200, [], url)
        return FakeResponse(404, None, url)


def repo_work(root: Path, links: list[dict], statement_quote: str | None = REPO_SENTENCE) -> Path:
    w = make_work(root)
    doc = json.loads((w / "parsed" / "document.json").read_text())
    text = "Data and Code Availability. " + REPO_SENTENCE + " All other data are in the paper."
    doc["blocks"].append({"block_id": "jats:b9", "version": "dv:jats", "kind": "declaration",
                          "section_path": "Code availability", "text": text, "text_norm": text.lower()})
    write(w / "parsed" / "document.json", doc)
    write(w / "parsed" / "links.json", {"links": [{**ln, "block_id": "jats:b9"} for ln in links]})
    if statement_quote:
        kg = json.loads((w / "extractions" / "verified.json").read_text())
        # the statement quotes only the repository sentence, from another version of the text
        kg["statements"] = [{"id": "stmt:code", "label": "code availability", "statement_type": "code_availability",
                             "statement_text": statement_quote, "extraction_method": "text_stated",
                             "evidence": [{"quote": statement_quote, "block_id": "pdf:p9b2"}]}]
        write(w / "extractions" / "verified.json", kg)
    return w


def run_probe(w: Path, offline: bool = False) -> tuple[dict, dict, FakeSession]:
    fake = FakeSession()
    argv = ["probe.py", str(w)] + (["--offline"] if offline else [])
    env = {k: v for k, v in os.environ.items() if k != "PAPERKG_CONFIDENTIAL"}
    with mock.patch.object(probe, "http_session", return_value=fake), mock.patch.object(probe.time, "sleep"), \
            mock.patch.object(sys, "argv", argv), mock.patch.dict(os.environ, env, clear=True), \
            redirect_stdout(io.StringIO()):
        probe.main()
    frag = json.loads((w / "checks" / "artifacts.json").read_text())
    rep = json.loads((w / "checks" / "artifacts_report.json").read_text())
    return frag, rep, fake


# --------------------------------------------------------------------------- item 1: repository probe
class RepoTargetTest(unittest.TestCase):
    def test_forms_of_one_repository_are_one_target(self):
        want = ("github", "https://github.com/o/r", "o/r")
        for v in ("github.com/o/r", "https://github.com/o/r", "https://github.com/o/r.git", "http://www.github.com/o/r/",
                  "https://github.com/o/r/tree/main/src", "https://github.com/o/r)."):
            self.assertEqual(probe.repo_target(v), want, v)

    def test_gitlab_subgroups_and_other_hosts(self):
        self.assertEqual(probe.repo_target("https://gitlab.com/grp/sub/proj/-/tree/main"),
                         ("gitlab", "https://gitlab.com/grp/sub/proj", "grp/sub/proj"))
        self.assertEqual(probe.repo_target("https://gitlab.com/grp/proj.git")[1], "https://gitlab.com/grp/proj")
        self.assertEqual(probe.repo_target("https://codeberg.org/a/b")[0], "codeberg")
        self.assertEqual(probe.repo_target("bitbucket.org/a/b")[0], "bitbucket")

    def test_site_pages_and_non_repositories_are_not_repositories(self):
        for v in ("https://github.com/orgs/example", "https://github.com/example", "https://example.org/a/b",
                  "https://gitlab.com/explore/projects"):
            self.assertIsNone(probe.repo_target(v), v)


class RepositoryProbeTest(unittest.TestCase):
    def test_url_and_github_links_are_one_repository_probe_through_the_api(self):
        links = [{"kind": "url", "value": "https://github.com/example-lab/rapid-tool"},
                 {"kind": "github", "value": "github.com/example-lab/rapid-tool"}]
        with tempfile.TemporaryDirectory() as d:
            w = repo_work(Path(d), links)
            frag, rep, fake = run_probe(w)
        repos = [p for p in frag["artifact_probes"] if p["artifact_kind"] == "code_repository"]
        self.assertEqual(len(repos), 1)
        self.assertEqual(repos[0]["target_url"], "https://github.com/example-lab/rapid-tool")
        self.assertEqual(repos[0]["access_class"], "open")
        self.assertEqual(repos[0]["license"], "MIT")
        self.assertIn("has_release=True", repos[0]["repo_features"])
        self.assertIn('has_dependency_file=["pyproject.toml"]', repos[0]["repo_features"])
        self.assertIn(("GET", "https://api.github.com/repos/example-lab/rapid-tool"), fake.calls)
        self.assertFalse(any(p["artifact_kind"] == "webpage" for p in frag["artifact_probes"]))
        self.assertNotIn("nf:no-code-statement", rep["negative_facts"])
        self.assertNotIn("nf:no-repository-link", rep["negative_facts"])
        # the statement quotes the repository sentence: it is not reported as unextracted
        self.assertEqual(rep["unextracted_statements"], [])
        # and the rubric now scores the open repository (D2 3: release and license; D3 3: dependency file)
        sc = score_rubric.suggest({"artifact_probes": frag["artifact_probes"]}, topics={})
        self.assertEqual(sc["D2_code_availability"]["score"], 3)
        self.assertEqual(sc["D3_computational_environment"]["score"], 3)

    def test_url_only_repository_counts_as_a_code_link(self):
        with tempfile.TemporaryDirectory() as d:
            w = repo_work(Path(d), [{"kind": "url", "value": "https://github.com/example-lab/rapid-tool/tree/main"}],
                          statement_quote=None)
            frag, rep, _ = run_probe(w, offline=True)
        repos = [p for p in frag["artifact_probes"] if p["artifact_kind"] == "code_repository"]
        self.assertEqual([p["access_class"] for p in repos], ["unknown"])
        self.assertNotIn("nf:no-code-statement", rep["negative_facts"])
        sc = score_rubric.suggest({"artifact_probes": frag["artifact_probes"]}, topics={})
        self.assertEqual(sc["D2_code_availability"]["score"], 1)
        self.assertIn("could not be checked", sc["D2_code_availability"]["rationale"])
        self.assertEqual(sc["D2_code_availability"]["based_on"], [repos[0]["id"]])

    def test_gitlab_repository_through_the_api(self):
        with tempfile.TemporaryDirectory() as d:
            w = repo_work(Path(d), [{"kind": "url", "value": "https://gitlab.com/grp/sub/proj/-/tree/main"}],
                          statement_quote=None)
            frag, _, fake = run_probe(w)
        repos = [p for p in frag["artifact_probes"] if p["artifact_kind"] == "code_repository"]
        self.assertEqual(len(repos), 1)
        self.assertEqual(repos[0]["license"], "apache-2.0")
        self.assertIn('has_container=["Dockerfile"]', repos[0]["repo_features"])
        self.assertTrue(any(u.startswith("https://gitlab.com/api/v4/projects/grp%2Fsub%2Fproj") for _, u in fake.calls))

    def test_software_source_url_on_a_code_host_is_a_repository(self):
        with tempfile.TemporaryDirectory() as d:
            w = repo_work(Path(d), [], statement_quote=None)
            kg = json.loads((w / "extractions" / "verified.json").read_text())
            kg["software"] = [{"id": "sw:tool", "label": "tool", "name": "tool",
                               "source_url": "https://github.com/example-lab/rapid-tool.git"}]
            write(w / "extractions" / "verified.json", kg)
            frag, _, fake = run_probe(w)
        p = next(p for p in frag["artifact_probes"] if p["about"] == "sw:tool")
        self.assertEqual(p["artifact_kind"], "code_repository")
        self.assertEqual(p["license"], "MIT")
        self.assertIn(("GET", "https://api.github.com/repos/example-lab/rapid-tool"), fake.calls)


class UnextractedStatementTest(unittest.TestCase):
    def test_statement_after_a_heading_in_another_version_is_extracted(self):
        sentence = "All data files are available on OSF."
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            doc = json.loads((w / "parsed" / "document.json").read_text())
            text = "Data availability statement: " + sentence
            doc["blocks"].append({"block_id": "pdf:p1b27", "version": "dv:pdf", "kind": "paragraph", "section_path": "",
                                  "text": text, "text_norm": text.lower()})
            write(w / "parsed" / "document.json", doc)
            kg = json.loads((w / "extractions" / "verified.json").read_text())
            kg["statements"] = [{"id": "stmt:data", "label": "data", "statement_type": "data_availability",
                                 "statement_text": sentence, "evidence": [{"quote": sentence, "block_id": "jats:b15"}]}]
            write(w / "extractions" / "verified.json", kg)
            _, rep, _ = run_probe(w, offline=True)
        self.assertEqual(rep["unextracted_statements"], [])
        self.assertEqual(rep["already_extracted_statements"], 1)


# --------------------------------------------------------------------------- item 2: unversioned software
class SoftwareVersionFactTest(unittest.TestCase):
    def test_no_fact_when_no_software_is_named(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            _, rep, _ = run_probe(w, offline=True)
        self.assertNotIn("nf:no-software-versions", rep["negative_facts"])

    def test_fact_when_software_is_named_without_a_version(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            kg = json.loads((w / "extractions" / "verified.json").read_text())
            kg["software"] = [{"id": "sw:spss", "label": "SPSS", "name": "SPSS"}]
            write(w / "extractions" / "verified.json", kg)
            _, rep, _ = run_probe(w, offline=True)
        self.assertIn("nf:no-software-versions", rep["negative_facts"])


# --------------------------------------------------------------------------- items 3, 4, 5: rubric
def ca(item, verdict, checklist="core"):
    return {"id": f"ca:{checklist}:{item}", "checklist": checklist, "item_id": item, "verdict": verdict}


TOPICS = {"core:data-availability": "data_availability", "core:code-availability": "code_availability",
          "core:software-versions": "software"}


class RubricNotApplicableTest(unittest.TestCase):
    def test_checklist_not_applicable_makes_d1_d2_d3_not_applicable(self):
        kg = {"analyses": [{"id": "an:1"}], "results": [{"id": "res:1"}],
              "checklist_assessments": [ca("data-availability", "not_applicable"),
                                        ca("code-availability", "not_applicable"),
                                        ca("software-versions", "not_applicable")]}
        sc = score_rubric.suggest(kg, topics=TOPICS)
        for d, cid in (("D1_data_availability", "ca:core:data-availability"),
                       ("D2_code_availability", "ca:core:code-availability"),
                       ("D3_computational_environment", "ca:core:software-versions")):
            self.assertTrue(sc[d].get("not_applicable"), d)
            self.assertNotIn("score", sc[d])
            self.assertEqual(sc[d]["based_on"], [cid], d)

    def test_checklist_not_applicable_does_not_override_a_present_artifact(self):
        kg = {"statements": [{"id": "stmt:d", "statement_type": "data_availability", "text": "on request"}],
              "checklist_assessments": [ca("data-availability", "not_applicable")]}
        sc = score_rubric.suggest(kg, topics=TOPICS)
        self.assertEqual(sc["D1_data_availability"]["score"], 1)

    def test_no_records_at_all_is_not_applicable(self):
        sc = score_rubric.suggest({}, topics={})
        for d in ("D1_data_availability", "D2_code_availability", "D3_computational_environment"):
            self.assertTrue(sc[d].get("not_applicable"), d)

    def test_d3_zero_rests_on_records_never_the_publication(self):
        # analyses run, nothing about software: D2 0 and D3 0, D3 based on the checklist answer or the analyses
        sc = score_rubric.suggest({"analyses": [{"id": "an:1"}]}, topics=TOPICS)
        self.assertEqual(sc["D3_computational_environment"]["score"], 0)
        self.assertEqual(sc["D3_computational_environment"]["based_on"], ["an:1"])
        sc = score_rubric.suggest({"analyses": [{"id": "an:1"}],
                                   "checklist_assessments": [ca("software-versions", "not_reported")]}, topics=TOPICS)
        self.assertEqual(sc["D3_computational_environment"]["based_on"], ["ca:core:software-versions"])
        self.assertIn("not_reported", sc["D3_computational_environment"]["rationale"])

    def test_written_record_has_no_publication_basis_for_d3(self):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            kg = json.loads((w / "extractions" / "verified.json").read_text())
            kg["publication"] = {"id": "pub", "label": "a paper", "title": "a paper"}
            write(w / "extractions" / "verified.json", kg)
            r = run("score_rubric.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            scores = {s["dimension"]: s for s in
                      json.loads((w / "checks" / "reproducibility.json").read_text())["rubric_scores"]}
        d3 = scores["D3_computational_environment"]
        self.assertTrue(d3.get("not_applicable"))
        self.assertNotIn("pub", d3.get("based_on", []))

    def test_rubric_items_are_loaded_from_the_guideline_files(self):
        t = score_rubric.item_topics()
        self.assertEqual(t.get("core:data-availability"), "data_availability")
        self.assertEqual(t.get("core:software-versions"), "software")


class RubricD4Test(unittest.TestCase):
    def kg(self, findings):
        return {"parameters": [{"id": f"par:{i}", "parameter_status": "stated", "value_text": "1"} for i in range(10)],
                "findings": findings}

    def test_major_barrier_on_a_parameter_lowers_d4(self):
        f = {"id": "fd:1", "finding_type": "reproducibility_barrier", "severity": "major", "finding_status": "candidate",
             "concerns": ["par:3"]}
        sc = score_rubric.suggest(self.kg([f]), topics={})["D4_method_parameter_completeness"]
        self.assertEqual(sc["score"], 2)
        self.assertIn("fd:1", sc["based_on"])
        self.assertIn("reproducibility_barrier/major 1", sc["rationale"])

    def test_other_types_count_only_when_they_concern_a_parameter(self):
        on_par = {"id": "fd:2", "finding_type": "statistical_concern", "severity": "critical", "finding_status": "confirmed",
                  "concerns": ["par:1"]}
        elsewhere = {"id": "fd:3", "finding_type": "statistical_concern", "severity": "major",
                     "finding_status": "confirmed", "concerns": ["res:1"]}
        refuted = {"id": "fd:4", "finding_type": "reporting_omission", "severity": "major", "finding_status": "refuted"}
        minor = {"id": "fd:5", "finding_type": "reporting_omission", "severity": "minor", "finding_status": "confirmed"}
        self.assertEqual(score_rubric.suggest(self.kg([elsewhere, refuted, minor]), topics={})
                         ["D4_method_parameter_completeness"]["score"], 3)
        sc = score_rubric.suggest(self.kg([on_par]), topics={})["D4_method_parameter_completeness"]
        self.assertEqual(sc["score"], 2)
        self.assertIn("statistical_concern/critical 1", sc["rationale"])


# --------------------------------------------------------------------------- item 6: PDF version type
class PdfVersionTypeTest(unittest.TestCase):
    def test_source_decides_the_version_type(self):
        import acquire_source as A
        self.assertEqual(A.pdf_version_type("arxiv", "https://arxiv.org/pdf/2501.00001"), "preprint")
        self.assertEqual(A.pdf_version_type("openalex", "https://www.biorxiv.org/content/10.1101/x.full.pdf"), "preprint")
        self.assertEqual(A.pdf_version_type("unpaywall", "https://www.medrxiv.org/content/10.1101/y.full.pdf"), "preprint")
        self.assertEqual(A.pdf_version_type("openalex", "https://osf.io/preprints/psyarxiv/abcd/download"), "preprint")
        self.assertEqual(A.pdf_version_type("openalex", "https://osf.io/abcd/download"), "version_of_record")
        meta = {"oa_locations": [{"pdf_url": "https://repo.example.edu/a.pdf", "version": "acceptedVersion"},
                                 {"pdf_url": "https://repo.example.edu/b.pdf", "version": "submittedVersion"}]}
        self.assertEqual(A.pdf_version_type("openalex", "https://repo.example.edu/a.pdf", meta), "accepted_manuscript")
        self.assertEqual(A.pdf_version_type("openalex", "https://repo.example.edu/b.pdf", meta), "preprint")
        self.assertEqual(A.pdf_version_type("pmc_cloud", "https://x/nihms12345.pdf"), "accepted_manuscript")
        self.assertEqual(A.pdf_version_type("pmc_cloud", "https://x/PMC1.pdf"), "version_of_record")

    def test_values_are_in_the_enum(self):
        import yaml
        enum = set(yaml.safe_load((SKILL / "schema" / "paper_kg.yaml").read_text())["enums"]["VersionType"]
                   ["permissible_values"])
        self.assertTrue({"preprint", "accepted_manuscript", "version_of_record", "user_supplied"} <= enum)


# --------------------------------------------------------------------------- item 7: ML-REPRO selection
class MlReproSelectionTest(unittest.TestCase):
    def select(self, profiles, design_types, analyses=None, mentions=None):
        import select_checklists as S
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "P"
            write(w / "extractions" / "profile.json", {"status": "confirmed", "profiles": profiles,
                                                       "design_types": design_types})
            if analyses is not None:
                write(w / "extractions" / "verified.json", {"analyses": analyses})
            if mentions is not None:
                write(w / "entities" / "mentions.json", {"mentions": mentions})
            return S.select(w)

    def test_simulation_without_ml_does_not_select_ml_repro(self):
        out = self.select(["physics_engineering"], ["simulation"])
        self.assertNotIn("ML-REPRO", out["guidelines"])
        self.assertIn("no machine learning is involved", out["selection_reasons"]["ML-REPRO"])
        out = self.select(["generic"], ["simulation"])
        self.assertNotIn("ML-REPRO", out["guidelines"])

    def test_ml_evidence_selects_it(self):
        out = self.select(["computational_ml"], ["simulation"])
        self.assertIn("ML-REPRO", out["guidelines"])
        self.assertIn("profile computational_ml confirmed", out["selection_reasons"]["ML-REPRO"])
        out = self.select(["physics_engineering"], ["simulation"],
                          analyses=[{"id": "an:1", "analysis_type": "classification"}])
        self.assertIn("ML-REPRO", out["guidelines"])
        out = self.select(["physics_engineering"], ["simulation"],
                          mentions=[{"text": "a CNN", "type": "model_or_architecture"}])
        self.assertIn("ML-REPRO", out["guidelines"])


if __name__ == "__main__":
    unittest.main()
