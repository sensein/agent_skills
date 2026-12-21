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
        self.headers = []

    def head(self, url, **_):
        self.calls.append(("HEAD", url))
        return FakeResponse(200, url=url)

    def get(self, url, headers=None, **_):
        self.calls.append(("GET", url))
        self.headers.append((url, dict(headers or {})))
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
                             "evidence": [{"quote": statement_quote, "block_id": "pdf:p9b2",
                                           "verification": "verified_exact"}]}]
        write(w / "extractions" / "verified.json", kg)
    return w


def run_probe(w: Path, offline: bool = False, fake=None, env_extra: dict | None = None) -> tuple[dict, dict, FakeSession]:
    fake = fake or FakeSession()
    argv = ["probe.py", str(w)] + (["--offline"] if offline else [])
    env = {k: v for k, v in os.environ.items() if k not in ("PAPERKG_CONFIDENTIAL", "GITHUB_TOKEN", "GH_TOKEN")}
    env.update(env_extra or {})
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
                                 "statement_text": sentence, "evidence": [{"quote": sentence, "block_id": "jats:b15",
                                                                           "verification": "verified_exact"}]}]
            write(w / "extractions" / "verified.json", kg)
            _, rep, _ = run_probe(w, offline=True)
        self.assertEqual(rep["unextracted_statements"], [])
        self.assertEqual(rep["already_extracted_statements"], 1)

    def run_with(self, block_text, statement):
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            doc = json.loads((w / "parsed" / "document.json").read_text())
            doc["blocks"].append({"block_id": "pdf:p1b27", "version": "dv:pdf", "kind": "paragraph", "section_path": "",
                                  "text": block_text, "text_norm": block_text.lower()})
            write(w / "parsed" / "document.json", doc)
            kg = json.loads((w / "extractions" / "verified.json").read_text())
            kg["statements"] = [{"id": "stmt:data", "label": "data", "statement_type": "data_availability", **statement}]
            write(w / "extractions" / "verified.json", kg)
            _, rep, _ = run_probe(w, offline=True)
        return rep

    def test_a_paraphrase_or_unverified_quote_does_not_hold_the_block(self):
        block = "Data availability statement: All data files are available on OSF."
        para = "All data files are available on OSF."
        # the same words as statement_text only (no verified evidence quote): not held
        rep = self.run_with(block, {"statement_text": para, "evidence": [{"quote": para, "block_id": "jats:b15",
                                                                         "verification": "unverified"}]})
        self.assertEqual(len(rep["unextracted_statements"]), 1)
        # statement_text matches the block, but the evidence quote is other text: the paraphrase does not count
        rep = self.run_with(block, {"statement_text": para, "evidence": [{"quote": "Supplementary data are online",
                                                                         "block_id": "jats:b15",
                                                                         "verification": "verified_exact"}]})
        self.assertEqual(len(rep["unextracted_statements"]), 1)

    def test_a_quote_must_match_on_whole_words(self):
        # "data files are available on OS" is inside the block only as a part of a word ("OSF")
        q = "data files are available on OS"
        rep = self.run_with("Data availability statement: All data files are available on OSF.",
                            {"statement_text": q, "evidence": [{"quote": q, "block_id": "jats:b15",
                                                                "verification": "verified_exact"}]})
        self.assertEqual(len(rep["unextracted_statements"]), 1)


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


COMPLETE = {"flow_complete": True, "flow_detail": "flow passes A-E done", "design_types": ["theoretical_derivation"]}


class RubricNotApplicableTest(unittest.TestCase):
    def test_checklist_not_applicable_makes_d1_d2_d3_not_applicable(self):
        # nothing in the graph contradicts the checklist's n/a answers
        kg = {"checklist_assessments": [ca("data-availability", "not_applicable"),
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
        nas = [ca("data-availability", "not_applicable"), ca("code-availability", "not_applicable"),
               ca("software-versions", "not_applicable")]
        cases = {
            "data statement": {"statements": [{"id": "stmt:d", "statement_type": "data_availability", "text": "on request"}]},
            "withheld dataset": {"datasets": [{"id": "ds:1", "access_class": "not_stated"}]},
            "result": {"results": [{"id": "res:1"}]},
            "analysis": {"analyses": [{"id": "an:1"}]},
            "software": {"software": [{"id": "sw:1", "name": "SPSS"}]},
            "negative fact": {"negative_facts": [{"id": "nf:no-code-statement"}]},
        }
        all3 = ("D1_data_availability", "D2_code_availability", "D3_computational_environment")
        for what, kg in cases.items():
            sc = score_rubric.suggest({**kg, "checklist_assessments": nas}, topics=TOPICS)
            # a data statement contradicts only the data answer; the other records contradict all three
            for d in (all3[:1] if what == "data statement" else all3):
                self.assertIn("score", sc[d], f"{what}: {d}")
                self.assertFalse(sc[d].get("not_applicable"), f"{what}: {d}")
                self.assertIn("graph contradicts it", sc[d]["rationale"], f"{what}: {d}")
        sc = score_rubric.suggest({**cases["data statement"], "checklist_assessments": nas}, topics=TOPICS)
        self.assertEqual(sc["D1_data_availability"]["score"], 1)
        self.assertIn("stmt:d", sc["D1_data_availability"]["rationale"])

    def test_no_records_is_not_applicable_only_for_a_completed_non_empirical_flow(self):
        # a completed flow, a theoretical paper, nothing extracted: D1-D3 not applicable
        sc = score_rubric.suggest({}, topics={}, ctx=COMPLETE)
        for d in ("D1_data_availability", "D2_code_availability", "D3_computational_environment"):
            self.assertTrue(sc[d].get("not_applicable"), d)
        # no flow status (unrecorded = not completed): scored 0, with the reason n/a was refused
        sc = score_rubric.suggest({}, topics={})
        for d in ("D1_data_availability", "D2_code_availability", "D3_computational_environment"):
            self.assertEqual(sc[d].get("score"), 0, d)
        self.assertIn("Not applicable was not allowed", sc["D1_data_availability"]["rationale"])
        self.assertIn("flow pass status not recorded", sc["D1_data_availability"]["rationale"])
        # an empirical (or undeclared) design type: scored 0
        for dts in (["cross_sectional"], ["theoretical_derivation", "other"], []):
            sc = score_rubric.suggest({}, topics={}, ctx={**COMPLETE, "design_types": dts})
            self.assertEqual(sc["D1_data_availability"].get("score"), 0, dts)
            self.assertEqual(sc["D2_code_availability"].get("score"), 0, dts)
        # design types from the StudyDesign records count too
        sc = score_rubric.suggest({"study_designs": [{"id": "sd:1", "design_types": ["cohort"]}]}, topics={}, ctx=COMPLETE)
        self.assertIn("cohort are empirical", sc["D1_data_availability"]["rationale"])
        # a no-data / no-code negative fact, a sample, a result with statistics, an analysis: scored
        for kg in ({"negative_facts": [{"id": "nf:no-data-statement"}, {"id": "nf:no-code-statement"}]},
                   {"sample_sets": [{"id": "ss:1"}]}, {"results": [{"id": "res:1", "values": [{"statistic_kind": "n"}]}]},
                   {"analyses": [{"id": "an:1"}]}):
            sc = score_rubric.suggest(kg, topics={}, ctx=COMPLETE)
            self.assertEqual(sc["D1_data_availability"].get("score"), 0, kg)
            self.assertEqual(sc["D2_code_availability"].get("score"), 0, kg)

    def test_failed_results_pass_with_extracted_records_scores_zero_not_na(self):
        # the reviewer's scenario: pass D (results) failed, but samples, steps, claims and both negative facts exist
        with tempfile.TemporaryDirectory() as d:
            w = make_work(Path(d))
            from pkglib import mark_pass
            for p in "ABCE":
                mark_pass(w, p, "done")
            mark_pass(w, "D", "failed", reason="LLMError")
            kg = json.loads((w / "extractions" / "verified.json").read_text())
            kg.update(publication={"id": "pub", "label": "a paper", "title": "a paper"},
                      sample_sets=[{"id": "ss:1", "label": "sample"}],
                      process_steps=[{"id": "step:1", "label": "step"}], claims=[{"id": "cl:1", "label": "claim"}])
            write(w / "extractions" / "verified.json", kg)
            write(w / "checks" / "artifacts.json", {"negative_facts": [
                {"id": "nf:no-data-statement", "label": "no data", "statement_text": "x", "searched_sections": ["sec:1"]},
                {"id": "nf:no-code-statement", "label": "no code", "statement_text": "x", "searched_sections": ["sec:1"]}]})
            write(w / "extractions" / "profile.json", {"status": "confirmed", "design_types": ["theoretical_derivation"]})
            r = run("score_rubric.py", str(w))
            self.assertEqual(r.returncode, 0, r.stderr)
            scores = {s["dimension"]: s for s in
                      json.loads((w / "checks" / "reproducibility.json").read_text())["rubric_scores"]}
        for dim in ("D1_data_availability", "D2_code_availability", "D3_computational_environment"):
            self.assertFalse(scores[dim].get("not_applicable"), dim)
            self.assertEqual(scores[dim]["score"], 0, dim)
            self.assertTrue(scores[dim].get("based_on"), dim)
        self.assertIn("D failed", scores["D1_data_availability"]["rationale"])
        self.assertIn("nf:no-data-statement records a missing availability statement",
                      scores["D1_data_availability"]["rationale"])
        self.assertIn("nf:no-data-statement", scores["D1_data_availability"]["based_on"])
        self.assertIn("nf:no-code-statement", scores["D2_code_availability"]["based_on"])

    def test_flow_status_needs_every_pass_done_and_its_fragment(self):
        from pkglib import FLOW_PASS_STEMS, mark_pass
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "P"
            self.assertFalse(score_rubric.flow_status(w)[0])
            for p, stem in FLOW_PASS_STEMS.items():
                mark_pass(w, p, "done")
            self.assertFalse(score_rubric.flow_status(w)[0])  # fragments missing
            for stem in FLOW_PASS_STEMS.values():
                write(w / "extractions" / f"{stem}.json", {})
            self.assertEqual(score_rubric.flow_status(w), (True, "flow passes A-E done"))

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
            from pkglib import FLOW_PASS_STEMS, mark_pass
            for p, stem in FLOW_PASS_STEMS.items():
                mark_pass(w, p, "done")
                write(w / "extractions" / f"{stem}.json", {})
            write(w / "extractions" / "profile.json", {"status": "confirmed", "design_types": ["theoretical_derivation"]})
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


# --------------------------------------------------------------------------- review fixes (#196)
class StatusSession(FakeSession):
    """HEAD and API answers set per test: page status, and the API status for every api.github.com/gitlab call."""

    def __init__(self, page=200, api=None, gist=None):
        super().__init__()
        self.page, self.api, self.gist_payload = page, api, gist

    def head(self, url, **_):
        self.calls.append(("HEAD", url))
        return FakeResponse(self.page, url=url)

    def get(self, url, headers=None, **kw):
        if "api.github.com/gists/" in url:
            self.calls.append(("GET", url))
            self.headers.append((url, dict(headers or {})))
            return FakeResponse(200, self.gist_payload, url) if self.gist_payload is not None else FakeResponse(404, None, url)
        if self.api is not None and ("api.github.com" in url or "gitlab.com/api" in url):
            self.calls.append(("GET", url))
            self.headers.append((url, dict(headers or {})))
            return FakeResponse(self.api, {"message": "rate limit"}, url)
        return super().get(url, headers=headers, **kw)


def one_link_probe(value, kind="url", **sess):
    with tempfile.TemporaryDirectory() as d:
        w = repo_work(Path(d), [{"kind": kind, "value": value}], statement_quote=None)
        frag, rep, fake = run_probe(w, fake=StatusSession(**sess))
    return [p for p in frag["artifact_probes"] if p["about"] == "pub"], rep, fake


class RateLimitAndTokenTest(unittest.TestCase):
    def test_rate_limited_api_is_recorded_and_scored_as_unchecked(self):
        for code in (403, 429):
            probes, _, _ = one_link_probe("https://github.com/example-lab/rapid-tool", api=code)
            p = probes[0]
            self.assertEqual(p["artifact_kind"], "code_repository")
            self.assertIn("api_status=rate_limited", p["repo_features"])
            self.assertIn("rate limited", p["notes"])
            self.assertEqual(p["failure_reason"], "network_artifact")
            self.assertNotEqual(p["access_class"], "dead")
            sc = score_rubric.suggest({"artifact_probes": probes}, topics={})["D2_code_availability"]
            self.assertEqual(sc["score"], 1, code)  # not 2 "no release/tag or no license"
            self.assertIn("rate limited", sc["rationale"])
            self.assertIn("rescore after an online probe", sc["rationale"])
            self.assertNotIn("D3_computational_environment", [k for k, v in score_rubric.suggest(
                {"artifact_probes": probes}, topics={}).items() if v.get("score") == 3])

    def test_github_token_is_sent_but_never_logged(self):
        with tempfile.TemporaryDirectory() as d:
            w = repo_work(Path(d), [{"kind": "url", "value": "https://github.com/example-lab/rapid-tool"}],
                          statement_quote=None)
            buf = io.StringIO()
            fake = FakeSession()
            with redirect_stdout(buf):
                frag, rep, fake = run_probe(w, fake=fake, env_extra={"GH_TOKEN": "tok-SECRET-123"})
            written = (w / "checks" / "artifacts.json").read_text() + (w / "checks" / "artifacts_report.json").read_text()
        api = [h for u, h in fake.headers if u.startswith("https://api.github.com/")]
        self.assertTrue(api)
        self.assertTrue(all(h.get("Authorization") == "Bearer tok-SECRET-123" for h in api))
        self.assertNotIn("tok-SECRET-123", written + buf.getvalue())
        # GITHUB_TOKEN wins over GH_TOKEN; without either there is no Authorization header
        with mock.patch.dict(os.environ, {"GITHUB_TOKEN": "a", "GH_TOKEN": "b"}):
            self.assertEqual(probe.github_headers()["Authorization"], "Bearer a")
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertNotIn("Authorization", probe.github_headers())


class DeadAndWebpageTest(unittest.TestCase):
    def test_dead_only_when_api_404_and_page_fails(self):
        probes, _, _ = one_link_probe("https://github.com/nobody/gone", page=404)
        self.assertEqual(probes[0]["access_class"], "dead")
        self.assertIn("API 404 and the page HTTP 404", probes[0]["notes"])

    def test_api_404_with_a_live_page_is_a_webpage(self):
        # a GitLab group page (gitlab.com/grp/sub looks like a project path): the API 404s, the page is live
        probes, _, _ = one_link_probe("https://gitlab.com/some-group/sub-group", page=200)
        self.assertEqual(probes[0]["artifact_kind"], "webpage")
        self.assertNotEqual(probes[0]["access_class"], "dead")
        sc = score_rubric.suggest({"artifact_probes": probes, "analyses": [{"id": "an:1"}]}, topics={})
        self.assertEqual(sc["D2_code_availability"]["score"], 0)  # a webpage is not code

    def test_old_style_gitlab_urls_and_site_pages(self):
        for v in ("https://gitlab.com/grp/proj/tree/master/src", "https://gitlab.com/grp/proj/blob/main/a.py",
                  "gitlab.com/grp/proj/issues/3", "https://gitlab.com/grp/proj.git"):
            self.assertEqual(probe.repo_target(v), ("gitlab", "https://gitlab.com/grp/proj", "grp/proj"), v)
        self.assertEqual(probe.repo_target("https://gitlab.com/grp/sub/proj/-/blob/main/x")[2], "grp/sub/proj")
        for page in ("groups", "dashboard", "enterprise", "customer-stories", "readme", "security", "features",
                     "marketplace", "sponsors", "topics", "collections", "explore"):
            self.assertIn(page, probe.SITE_PAGES)
            self.assertIsNone(probe.repo_target(f"https://github.com/{page}/thing"), page)
        self.assertIsNone(probe.repo_target("https://gitlab.com/groups/some-group"))
        self.assertIsNone(probe.repo_target("https://gitlab.com/dashboard/projects"))


class DatasetOnCodeHostTest(unittest.TestCase):
    def test_dataset_source_url_on_github_stays_a_dataset(self):
        with tempfile.TemporaryDirectory() as d:
            w = repo_work(Path(d), [], statement_quote=None)
            kg = json.loads((w / "extractions" / "verified.json").read_text())
            kg["datasets"] = [{"id": "ds:1", "label": "data", "source_url": "https://github.com/example-lab/rapid-tool"}]
            write(w / "extractions" / "verified.json", kg)
            frag, _, fake = run_probe(w)
        p = next(p for p in frag["artifact_probes"] if p["about"] == "ds:1")
        self.assertEqual(p["artifact_kind"], "dataset")
        self.assertEqual(p["access_class"], "open")
        self.assertIn(("GET", "https://api.github.com/repos/example-lab/rapid-tool"), fake.calls)  # probed via the API
        sc = score_rubric.suggest({"artifact_probes": [p], "datasets": [{"id": "ds:1"}], "analyses": [{"id": "an:1"}]},
                                  topics={})
        self.assertEqual(sc["D1_data_availability"]["score"], 3)
        self.assertEqual(sc["D2_code_availability"]["score"], 0)


class CodeHostsTest(unittest.TestCase):
    def test_bitbucket_and_codeberg_links_count_as_code_links(self):
        for v in ("https://bitbucket.org/lab/tool", "https://codeberg.org/lab/tool"):
            with tempfile.TemporaryDirectory() as d:
                w = repo_work(Path(d), [{"kind": "url", "value": v}], statement_quote=None)
                frag, rep, _ = run_probe(w, offline=True)
            self.assertNotIn("nf:no-code-statement", rep["negative_facts"], v)
            self.assertNotIn("nf:no-repository-link", rep["negative_facts"], v)
            self.assertEqual([p["artifact_kind"] for p in frag["artifact_probes"]], ["code_repository"], v)
        self.assertEqual(probe.CODE_HOSTS, {"github", "gist", "gitlab", "bitbucket", "codeberg"})


class UrlFormsTest(unittest.TestCase):
    def test_case_insensitive_hosts_dedupe_lowercased_gitlab_does_not(self):
        links = [{"kind": "url", "value": "https://github.com/Example-Lab/Rapid-Tool"},
                 {"kind": "github", "value": "github.com/example-lab/rapid-tool"}]
        with tempfile.TemporaryDirectory() as d:
            w = repo_work(Path(d), links, statement_quote=None)
            frag, _, _ = run_probe(w, offline=True)
        self.assertEqual(len([p for p in frag["artifact_probes"] if p["artifact_kind"] == "code_repository"]), 1)
        self.assertEqual(probe.repo_key(probe.repo_target("https://codeberg.org/A/B")), "https://codeberg.org/a/b")
        self.assertNotEqual(probe.repo_key(probe.repo_target("https://gitlab.com/Grp/Proj")),
                            probe.repo_key(probe.repo_target("https://gitlab.com/grp/proj")))

    def test_ssh_form(self):
        self.assertEqual(probe.repo_target("git@github.com:o/r.git"), ("github", "https://github.com/o/r", "o/r"))
        self.assertEqual(probe.repo_target("ssh://git@gitlab.com/grp/proj.git")[1], "https://gitlab.com/grp/proj")
        from extract_components import PATTERNS
        self.assertEqual(PATTERNS["github"].search("clone git@github.com:o/r.git first").group(0), "git@github.com:o/r.git")

    def test_gist_is_probed_as_code(self):
        self.assertEqual(probe.repo_target("https://gist.github.com/someone/0123456789abcdef"),
                         ("gist", "https://gist.github.com/someone/0123456789abcdef", "0123456789abcdef"))
        from extract_components import PATTERNS
        self.assertEqual(PATTERNS["github"].search("at https://gist.github.com/someone/0123abcd.").group(0),
                         "gist.github.com/someone/0123abcd")
        probes, rep, fake = one_link_probe("https://gist.github.com/someone/0123456789abcdef",
                                           gist={"updated_at": "2026-03-01", "files": {"run.py": {}}})
        self.assertEqual(probes[0]["artifact_kind"], "code_repository")
        self.assertEqual(probes[0]["access_class"], "open")
        self.assertIn(("GET", "https://api.github.com/gists/0123456789abcdef"), fake.calls)
        self.assertNotIn("nf:no-code-statement", rep["negative_facts"])


class RubricD4StepsTest(unittest.TestCase):
    def test_steps_only_lists_findings(self):
        f = {"id": "fd:1", "finding_type": "reporting_omission", "severity": "major", "finding_status": "not_checkable"}
        sc = score_rubric.suggest({"process_steps": [{"id": "step:1"}], "findings": [f]}, topics={})
        d4 = sc["D4_method_parameter_completeness"]
        self.assertEqual(d4["score"], 1)
        self.assertIn("fd:1", d4["based_on"])
        self.assertIn("reporting_omission/major 1", d4["rationale"])


class PdfVersionTypeReviewTest(unittest.TestCase):
    def test_unpaywall_version_redirects_ppr_and_jats(self):
        import acquire_source as A
        self.assertEqual(A.pdf_version_type("unpaywall", "https://repo.example.edu/x.pdf", {},
                                            oa_version="acceptedVersion"), "accepted_manuscript")
        self.assertEqual(A.pdf_version_type("unpaywall", "https://repo.example.edu/x.pdf", {},
                                            oa_version="submittedVersion"), "preprint")
        meta = {"oa_locations": [{"pdf_url": "https://repo.example.edu/final.pdf", "version": "acceptedVersion"}]}
        self.assertEqual(A.pdf_version_type("openalex", "https://doi.example/abc", meta,
                                            final_url="https://repo.example.edu/final.pdf"), "accepted_manuscript")
        self.assertEqual(A.pdf_version_type("openalex", "https://doi.example/abc", {},
                                            final_url="https://www.biorxiv.org/content/10.1101/z.full.pdf"), "preprint")
        self.assertEqual(A.pdf_version_type("openalex", "https://europepmc.org/api/fulltextRepo?pprId=PPR123456&type=FILE"),
                         "preprint")
        self.assertEqual(A.pdf_version_type("openalex", "https://x/a.pdf", {"pmcid": "PPR98765"}), "preprint")
        self.assertEqual(A.pdf_version_type("pmc_cloud", "https://x/PMC1.pdf", jats_version="accepted_manuscript"),
                         "accepted_manuscript")
        self.assertTrue(A.jats_is_manuscript('<article-id pub-id-type="manuscript">NIHMS1</article-id>'))
        self.assertFalse(A.jats_is_manuscript("<article-id pub-id-type=\"pmc\">PMC1</article-id>"))


class MlReproTimingTest(unittest.TestCase):
    def run_select(self, w):
        import select_checklists as S
        out = S.select(w)
        write(w / "checks" / "_checklist_todo.json", out)
        return out

    def test_decision_is_frozen_and_contradiction_is_flagged(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "P"
            write(w / "extractions" / "profile.json", {"status": "confirmed", "profiles": ["physics_engineering"],
                                                       "design_types": ["simulation"]})
            first = self.run_select(w)
            self.assertNotIn("ML-REPRO", first["guidelines"])
            self.assertFalse(first["ml_decision"]["machine_learning"])
            # the analyses arrive later and show a classifier: the decision is contradicted
            write(w / "extractions" / "verified.json", {"analyses": [{"id": "an:1", "analysis_type": "classification"}]})
            second = self.run_select(w)
            self.assertIn("ML-REPRO", second["guidelines"])
            self.assertIn("FLAG: added at re-selection", second["selection_reasons"]["ML-REPRO"])
            self.assertEqual(second["ml_decision"], first["ml_decision"])  # frozen
            self.assertTrue(any("ML-REPRO" in n for n in second["notes"]))
            ml_items = [i for i in second["items"] if i["checklist"] == "ML-REPRO"]
            self.assertTrue(ml_items)
            self.assertTrue(all(i.get("added_on_reselect") for i in ml_items))

    def test_positive_decision_is_kept_when_evidence_disappears(self):
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "P"
            write(w / "extractions" / "profile.json", {"status": "confirmed", "profiles": ["computational_ml"],
                                                       "design_types": ["simulation"]})
            self.assertIn("ML-REPRO", self.run_select(w)["guidelines"])
            write(w / "extractions" / "profile.json", {"status": "confirmed", "profiles": ["physics_engineering"],
                                                       "design_types": ["simulation"]})
            out = self.run_select(w)
            self.assertIn("ML-REPRO", out["guidelines"])
            self.assertIn("frozen decision is kept", out["selection_reasons"]["ML-REPRO"])

    def test_regression_with_a_prediction_metric_is_ml_evidence(self):
        import select_checklists as S
        with tempfile.TemporaryDirectory() as d:
            w = Path(d) / "P"
            write(w / "extractions" / "verified.json", {
                "analyses": [{"id": "an:reg", "analysis_type": "regression"}],
                "results": [{"id": "res:1", "produced_by": ["an:reg"], "values": [{"statistic_kind": "rmse"}]}]})
            why = S.ml_evidence(w, {"profiles": ["physics_engineering"], "design_types": ["simulation"]})
            self.assertTrue(any("regression" in x and "rmse" in x for x in why), why)
            write(w / "extractions" / "verified.json", {
                "analyses": [{"id": "an:reg", "analysis_type": "regression"}],
                "results": [{"id": "res:1", "produced_by": ["an:reg"], "values": [{"statistic_kind": "r_squared"}]}]})
            self.assertEqual(S.ml_evidence(w, {"profiles": [], "design_types": []}), [])


if __name__ == "__main__":
    unittest.main()
