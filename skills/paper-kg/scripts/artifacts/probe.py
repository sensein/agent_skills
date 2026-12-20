#!/usr/bin/env python3
"""S10: probe the artifacts a reader would need to reproduce the work.

Targets, gathered without a model:
  - supplements in source/manifest.json (state taken from acquisition, not re-fetched)
  - repository / dataset / registry links in parsed/links.json (GitHub, GitLab, Zenodo, OSF,
    Figshare, Dryad, Hugging Face, OpenNeuro, DANDI, GEO, SRA, dbGaP, NDA, protocols.io,
    ClinicalTrials.gov, PROSPERO, plain URLs)
  - source_url of Dataset / Software / Material records in the verified KG

Each target becomes an ArtifactProbe (http status, access class, license, last activity,
repository features). GitHub repositories are audited through the public API (license,
release/tag, dependency files, container, tests, last push).

Negative facts are written when, after searching every section, the paper has no data
availability statement, no code availability statement, no repository link, no software
versions, or no registration. A phrase that looks like an availability statement but was not
extracted as a Statement is reported in checks/artifacts_report.json for the model to extract.

The probe date is an observation made today, not a claim of the paper.
Writes checks/artifacts.json (fragment) and checks/artifacts_report.json.
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from pkglib import confidential, http_session, mark_stage, normalize_text, now_iso, read_json, say, write_json  # noqa: E402

RUN = "run:artifacts"
KIND = {"github": "code_repository", "gitlab": "code_repository", "huggingface": "model_weights",
        "zenodo": "dataset", "osf": "dataset", "figshare": "dataset", "dryad": "dataset", "openneuro": "dataset",
        "dandi": "dataset", "geo": "dataset", "sra": "dataset", "dbgap": "dataset", "nda": "dataset", "pdb": "dataset",
        "protocols_io": "protocol", "clinicaltrials": "registration", "prospero": "registration", "url": "webpage"}
CONTROLLED = {"dbgap", "nda"}
DEP_FILES = {"requirements.txt", "environment.yml", "environment.yaml", "pyproject.toml", "setup.py", "setup.cfg",
             "Pipfile", "poetry.lock", "renv.lock", "DESCRIPTION", "package.json", "Cargo.toml", "conda-lock.yml"}
CONTAINER_FILES = {"Dockerfile", "Singularity", "apptainer.def", ".devcontainer", "docker-compose.yml"}
WORKFLOW_FILES = {"Snakefile", "Makefile", "nextflow.config", "main.nf", "dvc.yaml", "workflow"}
AVAIL_RE = re.compile(r"(data (?:are|is) (?:publicly )?available|available (?:up)?on (?:reasonable )?request|"
                      r"data availability|not publicly available|code (?:is )?(?:publicly )?available|deposited (?:in|at)|"
                      r"github\.com|zenodo|figshare|osf\.io)", re.I)
REG_RE = re.compile(r"(pre-?regist|(?:study|trial|protocol|analysis plan) (?:was |were )?registered|trial registration|"
                    r"clinicaltrials\.gov|NCT\d{8}|CRD\d{8}|osf\.io/\w+/?\s*\(?pre)", re.I)


def url_for(kind: str, value: str) -> str | None:
    v = value.strip().rstrip(".,;)")
    if v.startswith("http"):
        return v
    if kind in ("github", "gitlab", "huggingface", "osf", "figshare", "protocols_io") and "/" in v or kind == "osf":
        return "https://" + v if not v.startswith("10.") else "https://doi.org/" + v
    if kind in ("zenodo", "dryad") or v.startswith("10."):
        return "https://doi.org/" + v if v.startswith("10.") else "https://" + v
    if kind == "clinicaltrials":
        return f"https://clinicaltrials.gov/study/{v}"
    if kind == "geo":
        return f"https://www.ncbi.nlm.nih.gov/geo/query/acc.cgi?acc={v}"
    if kind == "openneuro":
        m = re.search(r"ds\d{6}", v)
        return f"https://openneuro.org/datasets/{m.group(0)}" if m else None
    if kind == "dandi":
        m = re.search(r"\d{6}", v)
        return f"https://dandiarchive.org/dandiset/{m.group(0)}" if m else None
    if kind == "dbgap":
        return f"https://www.ncbi.nlm.nih.gov/projects/gap/cgi-bin/study.cgi?study_id={v}"
    return None


class Prober:
    def __init__(self, offline: bool, delay: float = 1.0):
        self.offline = offline
        self.s = None if offline else http_session()
        self.delay = delay

    def head(self, url: str) -> dict:
        if self.offline:
            return {"status": None, "error": "offline mode"}
        try:
            time.sleep(self.delay)
            r = self.s.head(url, allow_redirects=True, timeout=20)
            if r.status_code in (403, 405, 501) or r.status_code >= 500:
                r = self.s.get(url, allow_redirects=True, timeout=20, stream=True)
                r.close()
            body_hint = ""
            if "text/html" in r.headers.get("content-type", "") and r.status_code == 200:
                body_hint = "html"
            return {"status": r.status_code, "final_url": r.url, "hint": body_hint,
                    "blocked": r.headers.get("x-deny-reason") or ("captcha" if "captcha" in r.url.lower() else "")}
        except Exception as ex:  # noqa: BLE001
            return {"status": None, "error": f"{type(ex).__name__}: {str(ex)[:160]}"}

    def github(self, owner: str, repo: str) -> dict:
        if self.offline:
            return {"error": "offline mode"}
        out: dict = {}
        base = f"https://api.github.com/repos/{owner}/{repo}"
        try:
            r = self.s.get(base, timeout=20, headers={"Accept": "application/vnd.github+json"})
            out["status"] = r.status_code
            if r.status_code != 200:
                return out
            j = r.json()
            out.update({"license": (j.get("license") or {}).get("spdx_id"), "pushed_at": j.get("pushed_at"),
                        "archived": j.get("archived"), "default_branch": j.get("default_branch"),
                        "stars": j.get("stargazers_count")})
            c = self.s.get(base + "/contents/", timeout=20)
            names = {x["name"] for x in c.json()} if c.status_code == 200 and isinstance(c.json(), list) else set()
            out["files"] = sorted(names)[:80]
            out["has_readme"] = any(n.lower().startswith("readme") for n in names)
            out["has_dependency_file"] = sorted(names & DEP_FILES)
            out["has_container"] = sorted(names & CONTAINER_FILES)
            out["has_workflow"] = sorted(names & WORKFLOW_FILES)
            out["has_tests"] = any(n.lower() in ("tests", "test") for n in names)
            rel = self.s.get(base + "/releases?per_page=1", timeout=20)
            out["has_release"] = rel.status_code == 200 and bool(rel.json())
            tags = self.s.get(base + "/tags?per_page=1", timeout=20)
            out["has_tag"] = tags.status_code == 200 and bool(tags.json())
        except Exception as ex:  # noqa: BLE001
            out["error"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        return out


def access_from(kind: str, res: dict) -> tuple[str, str | None]:
    st = res.get("status")
    if res.get("error"):
        return "unknown", res["error"]
    if res.get("blocked"):
        return "unknown", f"network_artifact: {res['blocked']}"
    if st is None:
        return "unknown", "no response"
    if st in (404, 410):
        return "dead", f"HTTP {st}"
    if st in (401, 403):
        return ("controlled_access" if kind in CONTROLLED else "unknown"), f"HTTP {st}"
    if st == 418 or st == 429:
        return "unknown", f"network_artifact: HTTP {st}"
    if 200 <= st < 400:
        return ("controlled_access" if kind in CONTROLLED else "open"), None
    return "unknown", f"HTTP {st}"


CATEGORIES = ("paywalled", "no_oa_location", "fetch_failed", "network_artifact", "not_machine_readable",
              "licence_restricted", "controlled_access", "not_found", "out_of_scope")


def reason_category(reason: str, access: str) -> str:
    """Map a free-text failure to the DeferralCategory enum (detail goes to notes)."""
    head = reason.split(":", 1)[0].strip()
    if head in CATEGORIES:
        return head
    if access == "dead" or "404" in reason or "410" in reason:
        return "not_found"
    if access == "controlled_access":
        return "controlled_access"
    if access == "paywalled":
        return "paywalled"
    if any(k in reason for k in ("network_artifact", "captcha", "418", "429", "ProxyError", "offline")):
        return "network_artifact"
    return "fetch_failed"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("work", type=Path)
    ap.add_argument("--offline", action="store_true", help="no network: supplements state + negative facts only")
    a = ap.parse_args()
    w = a.work
    if confidential() and not a.offline:  # run directly on a private work dir: its URLs are not probed either
        print("artifacts: private document, so its URLs are not probed (offline)")
        a.offline = True
    kg = read_json(w / "extractions" / "verified.json") or read_json(w / "extractions" / "merged.json", {})
    comps = read_json(w / "extractions" / "02_components.json", {})
    links = (read_json(w / "parsed" / "links.json", {}) or {}).get("links", [])
    manifest = read_json(w / "source" / "manifest.json", {}) or {}
    doc = read_json(w / "parsed" / "document.json", {}) or {}
    sec_ids = read_json(w / "parsed" / "section_ids.json", {}) or {}
    pr = Prober(a.offline)
    checked = now_iso()
    probes, negs, report = [], [], {"generated_at": checked, "offline": a.offline, "targets": [], "unextracted_statements": []}

    def add_probe(pid, label, url, kind, about, res, access, reason, features=None, ev=None, license_=None, last=None):
        rec = {"id": pid, "label": label[:60], "target_url": url, "artifact_kind": kind, "access_class": access,
               "checked_at": checked, "about": about, "extraction_method": "external_metadata", "generated_by": RUN,
               "rationale": "Observed by probing the target on the check date; not a statement of the paper."}
        if res.get("status") is not None:
            rec["http_status"] = int(res["status"])
        if reason:
            rec["failure_reason"] = reason_category(reason, access)
            rec["notes"] = reason[:300]
        if features:
            rec["repo_features"] = features
        if license_:
            rec["license"] = license_
        if last:
            rec["last_activity"] = last
        if ev:
            rec["evidence"] = ev
        probes.append(rec)
        report["targets"].append({"id": pid, "url": url, "kind": kind, "access": access, "reason": reason})

    # 1. supplements: state from acquisition (deferral reasons from extractions/01_sources.json)
    deferred = {d.get("about"): d for d in (read_json(w / "extractions" / "01_sources.json", {}) or {}).get("deferred_items", [])}
    for s in manifest.get("supplements", []):
        if s["id"] in deferred:
            s = {**s, "deferral_category": deferred[s["id"]].get("deferral_category"),
                 "deferral_reason": deferred[s["id"]].get("reason")}
        ok = bool(s.get("path")) and s.get("ok", True) is not False and s.get("retrieved", bool(s.get("path")))
        last_attempt = (s.get("attempts") or [{}])[-1]
        reason = None if ok else (s.get("deferral_reason") or s.get("reason") or
                                  f"not retrieved (last attempt HTTP {last_attempt.get('status')})")
        cat = s.get("deferral_category") or ""
        access = "open" if ok else ("unknown" if cat in ("network_artifact", "fetch_failed", "") else
                                     "paywalled" if cat == "paywalled" else "unknown")
        add_probe(f"probe:{s['id']}", f"supplement {s.get('label') or s['id']}", (s.get("urls") or [None])[0] or s.get("href"),
                  "supplement", s["id"], {"status": last_attempt.get("status")}, access,
                  (f"{cat}: {reason}" if cat else reason) if reason else None)

    # 2. links found in the text
    seen = set()
    blocks = {b["block_id"]: b for b in doc.get("blocks", []) if b.get("block_id")}
    for i, ln in enumerate(links):
        kind = ln["kind"]
        if kind not in KIND:
            continue
        url = url_for(kind, ln["value"])
        if not url or url in seen:
            continue
        seen.add(url)
        ev = None
        b = blocks.get(ln.get("block_id"))
        if b and ln["value"] in b["text"]:
            j = b["text"].index(ln["value"])
            ev = [{"quote": b["text"][max(0, j - 80): j + len(ln["value"]) + 40].strip(), "block_id": b["block_id"],
                   "source_version": b.get("version"), "verification": "verified_exact"}]
        res = pr.head(url)
        access, reason = access_from(kind, res)
        features, lic, last = None, None, None
        m = re.match(r"https://github\.com/([\w.-]+)/([\w.-]+?)(?:\.git)?/?$", url)
        if m:
            gh = pr.github(m.group(1), m.group(2))
            if gh.get("status") == 404:
                access, reason = "dead", "GitHub API 404"
            lic, last = gh.get("license"), gh.get("pushed_at")
            features = [f"{k}={json.dumps(v) if isinstance(v, list) else v}" for k, v in gh.items()
                        if k in ("archived", "has_readme", "has_dependency_file", "has_container", "has_workflow",
                                 "has_tests", "has_release", "has_tag", "default_branch")]
        add_probe(f"probe:link{i}", f"{kind} {ln['value']}", url, KIND[kind], "pub", res, access, reason, features, ev, lic, last)

    # 3. source_url of datasets / software / materials
    for slot, kind in (("datasets", "dataset"), ("software", "software_package"), ("materials", "materials")):
        for rec in kg.get(slot, []) or []:
            url = rec.get("source_url")
            if not url or url in seen:
                continue
            seen.add(url)
            res = pr.head(url)
            access, reason = access_from(kind, res)
            add_probe(f"probe:{rec['id']}", f"{kind} {rec.get('label', rec['id'])}", url, kind, rec["id"], res, access, reason)

    # 4. negative facts
    stmts = (kg.get("statements") or []) + (comps.get("statements") or [])
    types = {s.get("statement_type") for s in stmts}
    all_secs = list(dict.fromkeys(sec_ids.values()))
    sources = sorted({b.get("version") for b in blocks.values() if b.get("version")})
    body = [b for b in blocks.values() if b.get("kind") != "reference"]
    hits = [b for b in body if AVAIL_RE.search(b["text"])]
    # a phrase already held by a Statement is not "unextracted": the same block, or the same words in another
    # version (the PDF copy of a statement the JATS front matter already gave)
    st_blocks = {e.get("block_id") for s_ in stmts for e in (s_.get("evidence") or []) if isinstance(e, dict)}
    st_texts = [normalize_text(x) for s_ in stmts for x in [s_.get("statement_text") or ""] +
                [e.get("quote") or "" for e in (s_.get("evidence") or []) if isinstance(e, dict)] if x]
    report["already_extracted_statements"] = 0
    for b in hits:
        m = AVAIL_RE.search(b["text"])
        window = normalize_text(b["text"][max(0, m.start() - 30): m.end() + 30])
        btext = normalize_text(b["text"])
        if b["block_id"] in st_blocks or any(window in t or (len(t) > 40 and t[:60] in btext) for t in st_texts):
            report["already_extracted_statements"] += 1
            continue
        report["unextracted_statements"].append({"block_id": b["block_id"], "match": m.group(0),
                                                 "context": b["text"][max(0, m.start() - 100): m.end() + 100]})
    kinds_linked = {ln["kind"] for ln in links}
    sw = kg.get("software") or []

    def neg(nid, label, text, why):
        negs.append({"id": nid, "label": label[:60], "statement_text": text, "searched_sections": all_secs or ["full text"],
                     "searched_sources": sources or ["full text"], "extraction_method": "computed", "generated_by": RUN,
                     "rationale": why})

    if "data_availability" not in types and not any(re.search(r"data", h["match"], re.I) for h in report["unextracted_statements"]):
        neg("nf:no-data-statement", "no data availability statement",
            "The article has no data availability statement.",
            "No Statement of type data_availability, and no availability phrase in any section.")
    if "code_availability" not in types and not ({"github", "gitlab", "zenodo", "huggingface"} & kinds_linked) \
            and not any(re.search(r"code|github", h["match"], re.I) for h in report["unextracted_statements"]):
        neg("nf:no-code-statement", "no code availability statement",
            "The article states neither where analysis code is available nor that it is unavailable.",
            "No Statement of type code_availability and no code repository link in any section.")
    if not ({"github", "gitlab", "zenodo", "osf", "figshare", "dryad", "huggingface", "openneuro", "dandi", "geo", "sra",
             "dbgap", "nda", "protocols_io"} & kinds_linked) and not any(p["artifact_kind"] != "supplement" for p in probes):
        neg("nf:no-repository-link", "no repository or archive link",
            "No link to a code, data or protocol repository appears in the article.",
            "No repository, archive or accession pattern matched any block.")
    if "software_version" not in kinds_linked and not any(s.get("version") for s in sw):
        neg("nf:no-software-versions", "no software versions",
            "Software and packages are named without version numbers.",
            "No 'name version x.y' pattern in the text and no Software record with a version.")
    if "preregistration" not in types and not ({"clinicaltrials", "prospero"} & kinds_linked) \
            and not any(REG_RE.search(b["text"]) for b in body):
        neg("nf:no-registration", "no registration or analysis plan",
            "The article reports no study registration or preregistered analysis plan.",
            "No registry identifier and no registration phrase in any section.")

    frag = {"extraction_runs": [{"id": RUN, "label": "artifact probe", "stage": "artifacts", "started_at": checked,
                                 "associated_agent": ["agent:paper-kg"]}],
            "artifact_probes": probes, "negative_facts": negs}
    write_json(w / "checks" / "artifacts.json", frag)
    report["negative_facts"] = [n["id"] for n in negs]
    write_json(w / "checks" / "artifacts_report.json", report)
    mark_stage(w, "artifacts", "done", probes=len(probes), negative_facts=len(negs))
    for t in report["targets"]:
        say(f"  {t['kind']:16s} {t['access']:18s} {t['url']}  {t['reason'] or ''}", quiet=f"  {t['kind']:16s} {t['access']:18s}")
    print("negative facts:", report["negative_facts"])
    if report["unextracted_statements"]:
        print(f"{len(report['unextracted_statements'])} availability-like phrase(s) not extracted as Statements; see artifacts_report.json")
    return 0


if __name__ == "__main__":
    sys.exit(main())
