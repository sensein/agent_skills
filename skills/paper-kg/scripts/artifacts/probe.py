#!/usr/bin/env python3
"""S10: probe the artifacts a reader would need to reproduce the work.

Targets, gathered without a model:
  - supplements in source/manifest.json (state taken from acquisition, not re-fetched)
  - repository / dataset / registry links in parsed/links.json (GitHub, GitLab, Zenodo, OSF,
    Figshare, Dryad, Hugging Face, OpenNeuro, DANDI, GEO, SRA, dbGaP, NDA, protocols.io,
    ClinicalTrials.gov, PROSPERO, plain URLs)
  - source_url of Dataset / Software / Material records in the verified KG

Each target becomes an ArtifactProbe (http status, access class, license, last activity,
repository features). GitHub and GitLab repositories are audited through the public API (license,
release/tag, dependency files, container, tests, last push). A repository URL goes through the repository
probe whatever pattern found it: a plain `url` link to github.com/OWNER/REPO (or gitlab.com, bitbucket.org,
codeberg.org) is the same target as the `github` link for the same repository, keyed by its canonical URL.

Negative facts are written when, after searching every section, the paper has no data
availability statement, no code availability statement, no repository link, no software
versions (only when software is named at all), or no registration. A phrase that looks like an availability statement but was not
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
KIND = {"github": "code_repository", "gitlab": "code_repository", "bitbucket": "code_repository",
        "codeberg": "code_repository", "gist": "code_repository", "huggingface": "model_weights",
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


# code hosts whose URLs name a repository: (kind, regex on the URL without scheme). The first path segments that
# are site pages rather than owners are not repositories.
REPO_HOSTS = [
    # a gist (one snippet with its own history) is probed as code: gist.github.com/USER/ID or gist.github.com/ID
    ("gist", re.compile(r"^gist\.github\.com/(?:([\w-]+)/)?([0-9a-f]{5,})\b", re.I)),
    ("github", re.compile(r"^(?:www\.)?github\.com/([\w.-]+)/([\w.-]+)", re.I)),
    ("gitlab", re.compile(r"^(?:www\.)?gitlab\.com/([^?#]+)", re.I)),
    ("bitbucket", re.compile(r"^(?:www\.)?bitbucket\.org/([\w.-]+)/([\w.-]+)", re.I)),
    ("codeberg", re.compile(r"^(?:www\.)?codeberg\.org/([\w.-]+)/([\w.-]+)", re.I)),
]
# the one set of code hosts: a link to any of them is a code link (nf:no-code-statement), and its URL is a repository
CODE_HOSTS = {k for k, _ in REPO_HOSTS}
HOST_NAME = {"github": "github.com", "bitbucket": "bitbucket.org", "codeberg": "codeberg.org", "gitlab": "gitlab.com",
             "gist": "gist.github.com"}
# whose owner/repository names are case-insensitive, so the dedupe key is lowercased. GitLab paths are kept as written.
CASE_INSENSITIVE = {"github", "gist", "bitbucket", "codeberg"}
SITE_PAGES = {"orgs", "sponsors", "features", "topics", "marketplace", "settings", "about", "apps", "explore",
              "users", "help", "search", "login", "signup", "pricing", "collections", "trending", "site", "groups",
              "dashboard", "enterprise", "customer-stories", "readme", "security"}
# a GitLab project path (which may hold subgroups) ends where the project's pages begin: "/-/" in current URLs, or one
# of these segments in old-style URLs (gitlab.com/grp/proj/tree/main, .../blob/main/x.py)
GITLAB_STOP = {"-", "tree", "blob", "raw", "commits", "commit", "tags", "releases", "issues", "merge_requests", "wikis",
               "pipelines", "jobs", "archive", "compare", "branches", "graphs", "network", "snippets", "blame",
               "activity", "milestones", "labels", "boards", "edit", "forks", "environments"}
SSH_RE = re.compile(r"^(?:ssh://)?git@([\w.-]+)[:/]", re.I)


def repo_target(value: str) -> tuple[str, str, str] | None:
    """(kind, canonical URL, API path) when `value` names a repository on a known code host, else None.
    github.com/o/r, https://github.com/o/r.git, git@github.com:o/r.git and https://github.com/o/r/tree/main/x are one
    target."""
    v = re.sub(r"^https?://", "", value.strip().rstrip(".,;)"), flags=re.I)
    v = SSH_RE.sub(r"\1/", v)
    for kind, rx in REPO_HOSTS:
        m = rx.match(v)
        if not m:
            continue
        if kind == "gist":
            user, gid = m.group(1), m.group(2)
            return kind, f"https://gist.github.com/{user + '/' if user else ''}{gid}", gid
        if kind == "gitlab":
            segs = []
            for seg in m.group(1).split("/"):
                if not seg or seg.lower() in GITLAB_STOP:
                    break
                segs.append(seg)
            if segs:
                segs[-1] = re.sub(r"\.git$", "", segs[-1])
            if len(segs) < 2 or segs[0].lower() in SITE_PAGES or not all(re.fullmatch(r"[\w.-]+", x) for x in segs):
                return None
            path = "/".join(segs)
            return kind, f"https://gitlab.com/{path}", path
        owner, repo = m.group(1), re.sub(r"\.git$", "", m.group(2))
        if owner.lower() in SITE_PAGES or not repo:
            return None
        return kind, f"https://{HOST_NAME[kind]}/{owner}/{repo}", f"{owner}/{repo}"
    return None


def repo_key(repo: tuple[str, str, str]) -> str:
    """Dedupe key of a repository target: hosts with case-insensitive names compare lowercased."""
    return repo[1].lower() if repo[0] in CASE_INSENSITIVE else repo[1]


def github_headers() -> dict:
    """GitHub API headers; with GITHUB_TOKEN (or GH_TOKEN) in the environment, its Authorization (never logged)."""
    import os
    h = {"Accept": "application/vnd.github+json"}
    tok = os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    if tok:
        h["Authorization"] = f"Bearer {tok}"
    return h


def repo_features(names: set[str]) -> dict:
    return {"files": sorted(names)[:80], "has_readme": any(n.lower().startswith("readme") for n in names),
            "has_dependency_file": sorted(names & DEP_FILES), "has_container": sorted(names & CONTAINER_FILES),
            "has_workflow": sorted(names & WORKFLOW_FILES), "has_tests": any(n.lower() in ("tests", "test") for n in names)}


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


# evidence verification states that locate a quote in the text (VerificationStatus)
VERIFIED = {"verified_exact", "verified_normalized", "verified_ocr", "judge_confirmed"}
# host API answers that mean "rate limited / refused for now", not "no license" or "no release"
RATE_LIMITED = {403, 429}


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
        h = github_headers()
        try:
            r = self.s.get(base, timeout=20, headers=h)
            out["status"] = r.status_code
            if r.status_code in RATE_LIMITED:
                out["api_status"] = "rate_limited"
                return out
            if r.status_code != 200:
                return out
            j = r.json()
            out.update({"license": (j.get("license") or {}).get("spdx_id"), "pushed_at": j.get("pushed_at"),
                        "archived": j.get("archived"), "default_branch": j.get("default_branch"),
                        "stars": j.get("stargazers_count")})
            c = self.s.get(base + "/contents/", timeout=20, headers=h)
            rel = self.s.get(base + "/releases?per_page=1", timeout=20, headers=h)
            tags = self.s.get(base + "/tags?per_page=1", timeout=20, headers=h)
            if any(x.status_code in RATE_LIMITED for x in (c, rel, tags)):  # part of the audit is unchecked
                out["api_status"] = "rate_limited"
                return out
            names = {x["name"] for x in c.json()} if c.status_code == 200 and isinstance(c.json(), list) else set()
            out.update(repo_features(names))
            out["has_release"] = rel.status_code == 200 and bool(rel.json())
            out["has_tag"] = tags.status_code == 200 and bool(tags.json())
        except Exception as ex:  # noqa: BLE001
            out["error"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        return out

    def gist(self, gid: str) -> dict:
        """A gist through the GitHub API: open when it answers; its files are the features."""
        if self.offline:
            return {"error": "offline mode"}
        out: dict = {}
        try:
            r = self.s.get(f"https://api.github.com/gists/{gid}", timeout=20, headers=github_headers())
            out["status"] = r.status_code
            if r.status_code in RATE_LIMITED:
                out["api_status"] = "rate_limited"
            elif r.status_code == 200:
                j = r.json() or {}
                out.update({"pushed_at": j.get("updated_at"), **repo_features(set((j.get("files") or {}).keys()))})
        except Exception as ex:  # noqa: BLE001
            out["error"] = f"{type(ex).__name__}: {str(ex)[:160]}"
        return out

    def gitlab(self, path: str) -> dict:
        """gitlab.com projects through the public v4 API (same keys as github())."""
        if self.offline:
            return {"error": "offline mode"}
        from urllib.parse import quote
        out: dict = {}
        base = f"https://gitlab.com/api/v4/projects/{quote(path, safe='')}"
        try:
            r = self.s.get(base + "?license=true", timeout=20)
            out["status"] = r.status_code
            if r.status_code in RATE_LIMITED:
                out["api_status"] = "rate_limited"
                return out
            if r.status_code != 200:
                return out
            j = r.json()
            out.update({"license": (j.get("license") or {}).get("key"), "pushed_at": j.get("last_activity_at"),
                        "archived": j.get("archived"), "default_branch": j.get("default_branch"),
                        "stars": j.get("star_count")})
            c = self.s.get(base + "/repository/tree?per_page=100", timeout=20)
            rel = self.s.get(base + "/releases?per_page=1", timeout=20)
            tags = self.s.get(base + "/repository/tags?per_page=1", timeout=20)
            if any(x.status_code in RATE_LIMITED for x in (c, rel, tags)):
                out["api_status"] = "rate_limited"
                return out
            names = {x["name"] for x in c.json()} if c.status_code == 200 and isinstance(c.json(), list) else set()
            out.update(repo_features(names))
            out["has_release"] = rel.status_code == 200 and bool(rel.json())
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

    def probe_target(url, kind, repo):
        """HEAD the URL; a GitHub, GitLab or gist repository is also read through the host's API. Returns the
        probe's artifact kind too: a GitLab group (API 404, page live) is a webpage, not a repository."""
        res = pr.head(url)
        access, reason = access_from(kind, res)
        features, lic, last, akind = None, None, None, None
        if repo and repo[0] in ("github", "gitlab", "gist"):
            host = {"github": "GitHub", "gitlab": "GitLab", "gist": "GitHub gist"}[repo[0]]
            gh = pr.github(*repo[2].split("/", 1)) if repo[0] == "github" else \
                pr.gitlab(repo[2]) if repo[0] == "gitlab" else pr.gist(repo[2])
            page_live = res.get("status") is not None and 200 <= int(res["status"]) < 400 and not res.get("blocked")
            if gh.get("api_status") == "rate_limited":
                # the API's license/release/feature audit did not run: not "no license", "no release"
                reason = f"network_artifact: {host} API rate limited (HTTP {gh.get('status')}); rescore after the " \
                    f"probe" + (f"; page: {reason}" if reason else "")
                if access == "dead":  # a 404 page with an unanswered API is not known dead
                    access = "unknown"
            elif gh.get("status") == 404:
                if page_live:  # e.g. a GitLab group page: a live page, but not a project
                    akind, reason = "webpage", f"{host} API 404 but the page is live: not a repository"
                else:  # dead only when the API says 404 AND the page did not answer
                    access, reason = "dead", f"{host} API 404 and the page " + \
                        (f"HTTP {res['status']}" if res.get("status") is not None else "did not answer")
            elif gh.get("status") == 200 and access == "unknown":  # the page refused a HEAD; the API answered
                access, reason = "open", None
            lic, last = gh.get("license"), gh.get("pushed_at")
            features = [f"{k}={json.dumps(v) if isinstance(v, list) else v}" for k, v in gh.items()
                        if k in ("archived", "has_readme", "has_dependency_file", "has_container", "has_workflow",
                                 "has_tests", "has_release", "has_tag", "default_branch", "api_status")]
        return res, access, reason, features, lic, last, akind

    # 2. links found in the text
    seen = set()
    blocks = {b["block_id"]: b for b in doc.get("blocks", []) if b.get("block_id")}
    for i, ln in enumerate(links):
        kind = ln["kind"]
        if kind not in KIND:
            continue
        # a repository is probed as a repository whichever pattern found it (a plain URL or the host pattern),
        # and both links to it are one target, keyed by the canonical repository URL
        repo = repo_target(ln["value"]) if kind in CODE_HOSTS | {"url"} else None
        if repo:
            kind = repo[0]
        url = repo[1] if repo else url_for(kind, ln["value"])
        key = repo_key(repo) if repo else url
        if not url or key in seen:
            continue
        seen.add(key)
        ev = None
        b = blocks.get(ln.get("block_id"))
        if b and ln["value"] in b["text"]:
            j = b["text"].index(ln["value"])
            ev = [{"quote": b["text"][max(0, j - 80): j + len(ln["value"]) + 40].strip(), "block_id": b["block_id"],
                   "source_version": b.get("version"), "verification": "verified_exact"}]
        res, access, reason, features, lic, last, akind = probe_target(url, kind, repo)
        add_probe(f"probe:link{i}", f"{kind} {ln['value']}", url, akind or KIND[kind], "pub", res, access, reason,
                  features, ev, lic, last)

    # 3. source_url of datasets / software / materials. On a code host each is read through the repository API, but
    # only Software becomes a code repository: a Dataset (or Material) kept in a repository is still a dataset (D1),
    # not code (D2).
    for slot, kind in (("datasets", "dataset"), ("software", "software_package"), ("materials", "materials")):
        for rec in kg.get(slot, []) or []:
            url = rec.get("source_url")
            repo = repo_target(url) if url else None
            url = repo[1] if repo else url
            key = repo_key(repo) if repo else url
            if not url or key in seen:
                continue
            seen.add(key)
            res, access, reason, features, lic, last, akind = probe_target(url, kind, repo)
            pkind = akind or (KIND[repo[0]] if repo and slot == "software" else kind)
            add_probe(f"probe:{rec['id']}", f"{kind} {rec.get('label', rec['id'])}", url,
                      pkind, rec["id"], res, access, reason, features, None, lic, last)

    # 4. negative facts
    stmts = (kg.get("statements") or []) + (comps.get("statements") or [])
    types = {s.get("statement_type") for s in stmts}
    all_secs = list(dict.fromkeys(sec_ids.values()))
    sources = sorted({b.get("version") for b in blocks.values() if b.get("version")})
    body = [b for b in blocks.values() if b.get("kind") != "reference"]
    hits = [b for b in body if AVAIL_RE.search(b["text"])]
    # a phrase already held by a Statement is not "unextracted": the Statement cites this block, or the window around
    # the phrase is inside one of its texts, or one of its evidence quotes (never the statement_text, which may be a
    # paraphrase) is a passage of this block on whole words (the PDF copy of a statement the JATS front matter
    # already gave, or the statement after its "Data availability:" heading). A quote the verifier marked
    # `unverified` does not count; one with no verification yet (a components declaration, which is the block text
    # itself) is verified by that whole-word match.
    st_blocks = {e.get("block_id") for s_ in stmts for e in (s_.get("evidence") or []) if isinstance(e, dict)}
    st_texts = [t for t in (normalize_text(x) for s_ in stmts for x in [s_.get("statement_text") or ""] +
                            [e.get("quote") or "" for e in (s_.get("evidence") or []) if isinstance(e, dict)] if x) if t]
    st_quotes = [re.compile(r"(?<!\w)" + re.escape(t) + r"(?!\w)") for t in dict.fromkeys(
        normalize_text(e.get("quote") or "") for s_ in stmts for e in (s_.get("evidence") or [])
        if isinstance(e, dict) and e.get("verification", "unchecked") in VERIFIED | {"unchecked"}) if t]
    report["already_extracted_statements"] = 0
    for b in hits:
        m = AVAIL_RE.search(b["text"])
        window = normalize_text(b["text"][max(0, m.start() - 30): m.end() + 30])
        btext = normalize_text(b["text"])
        if b["block_id"] in st_blocks or any(window in t for t in st_texts) or any(q.search(btext) for q in st_quotes):
            report["already_extracted_statements"] += 1
            continue
        report["unextracted_statements"].append({"block_id": b["block_id"], "match": m.group(0),
                                                 "context": b["text"][max(0, m.start() - 100): m.end() + 100]})
    # a plain URL to a code host counts as that host's link (a repository linked only as a URL is still linked)
    kinds_linked = {(repo_target(ln["value"]) or (ln["kind"],))[0] if ln["kind"] in CODE_HOSTS | {"url"} else ln["kind"]
                    for ln in links}
    sw = kg.get("software") or []

    def neg(nid, label, text, why):
        negs.append({"id": nid, "label": label[:60], "statement_text": text, "searched_sections": all_secs or ["full text"],
                     "searched_sources": sources or ["full text"], "extraction_method": "computed", "generated_by": RUN,
                     "rationale": why})

    if "data_availability" not in types and not any(re.search(r"data", h["match"], re.I) for h in report["unextracted_statements"]):
        neg("nf:no-data-statement", "no data availability statement",
            "The article has no data availability statement.",
            "No Statement of type data_availability, and no availability phrase in any section.")
    if "code_availability" not in types and not ((CODE_HOSTS | {"zenodo", "huggingface"}) & kinds_linked) \
            and not any(re.search(r"code|github", h["match"], re.I) for h in report["unextracted_statements"]):
        neg("nf:no-code-statement", "no code availability statement",
            "The article states neither where analysis code is available nor that it is unavailable.",
            "No Statement of type code_availability and no code repository link in any section.")
    if not ((CODE_HOSTS | {"zenodo", "osf", "figshare", "dryad", "huggingface", "openneuro", "dandi", "geo", "sra",
                           "dbgap", "nda", "protocols_io"}) & kinds_linked) and not any(p["artifact_kind"] != "supplement" for p in probes):
        neg("nf:no-repository-link", "no repository or archive link",
            "No link to a code, data or protocol repository appears in the article.",
            "No repository, archive or accession pattern matched any block.")
    # only when software is named: with no software at all there is nothing to be unversioned (the rubric's D3
    # then rests on the checklist or is not applicable)
    named_sw = bool(sw) or "python_package" in kinds_linked
    if named_sw and "software_version" not in kinds_linked and not any(s.get("version") for s in sw):
        neg("nf:no-software-versions", "no software versions",
            "Software and packages are named without version numbers.",
            "Software is named (a Software record or a package name in the text), but no 'name version x.y' "
            "pattern matched and no Software record has a version.")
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
