#!/usr/bin/env python3
"""S0: identify a paper and resolve its open metadata. Creates the work directory.

Input: a PDF (DOI read from its text/XMP), and/or --doi / --pmid / --pmcid / --arxiv.
Queries Crossref (bibliographic record, references, relations such as
supplements/preprints/errata, license, update notices), OpenAlex (PMID, PMCID,
open-access status and locations) and the NCBI ID converter. Nothing is
invented: a field no source returns stays absent.

The work directory is named from the first identifier found (PMID, PMCID, DOI, arXiv id), or for a PDF
without one from its sha256 (`pdf-<first 12 hex>`). A directory that already holds a different PDF is never
reused: the run stops instead.

Writes WORK/<paper_id>/source/metadata.json and the fragment
extractions/00_metadata.json (publication, user-supplied document version, run).

    python scripts/resolve_ids.py --pdf paper.pdf --out work/
    python scripts/resolve_ids.py --doi 10.1234/abcd --out work/
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import (SKILL_VERSION, http_session, now_iso, paper_id_from, read_json,  # noqa: E402
                    sha256_file, workdir, write_json, mark_stage)

DOI_RE = re.compile(r"\b(10\.\d{4,9}/[^\s\"<>]+)", re.I)


def clean_doi(d: str) -> str:
    d = d.strip().rstrip(".,;)]}")
    d = re.sub(r"^(https?://(dx\.)?doi\.org/|doi:\s*)", "", d, flags=re.I)
    return d


def doi_from_pdf(pdf: Path) -> str | None:
    try:
        txt = subprocess.run(["pdftotext", "-l", "2", str(pdf), "-"], capture_output=True, text=True, timeout=60).stdout
    except Exception:
        txt = ""
    # "Digital Object Identifier no. 10.1109/..." or "doi: 10..." or doi.org links
    cands = [clean_doi(m.group(1)) for m in DOI_RE.finditer(txt)]
    if not cands:
        try:
            from pypdf import PdfReader

            md = PdfReader(str(pdf)).metadata or {}
            for v in md.values():
                m = DOI_RE.search(str(v))
                if m:
                    cands.append(clean_doi(m.group(1)))
        except Exception:
            pass
    if not cands:
        return None
    # most frequent candidate wins (citations in the reference list are on later pages)
    return max(set(cands), key=cands.count)


def crossref(s, doi: str) -> dict:
    r = s.get(f"https://api.crossref.org/works/{doi}", timeout=30)
    if r.status_code != 200:
        return {}
    return r.json().get("message", {})


def openalex(s, doi: str) -> dict:
    r = s.get(f"https://api.openalex.org/works/doi:{doi}", timeout=30)
    return r.json() if r.status_code == 200 else {}


def idconv(s, ident: str) -> dict:
    r = s.get("https://www.ncbi.nlm.nih.gov/pmc/utils/idconv/v1.0/", params={"ids": ident, "format": "json"}, timeout=30)
    if r.status_code != 200:
        return {}
    recs = r.json().get("records") or [{}]
    return recs[0] if "errmsg" not in recs[0] else {}


def summarize(doi: str | None, cr: dict, oa: dict, ic: dict, given: dict) -> dict:
    meta: dict = {"doi": doi}
    if cr:
        meta["title"] = (cr.get("title") or [None])[0]
        meta["journal"] = (cr.get("container-title") or [None])[0]
        meta["publisher"] = cr.get("publisher")
        meta["volume"], meta["issue"], meta["pages"] = cr.get("volume"), cr.get("issue"), cr.get("page")
        dp = (cr.get("published-print") or cr.get("published-online") or cr.get("issued") or {}).get("date-parts")
        meta["year"] = dp[0][0] if dp and dp[0] else None
        meta["authors"] = [" ".join(x for x in (a.get("given"), a.get("family")) if x) or a.get("name", "")
                           for a in cr.get("author", [])]
        meta["license"] = [l.get("URL") for l in cr.get("license", [])]
        rel = []
        for rtype, items in (cr.get("relation") or {}).items():
            for it in items:
                rel.append(f"{rtype}|{it.get('id')}")
        meta["crossref_relations"] = rel
        meta["update_notices"] = [f"{u.get('type')}|{u.get('DOI')}" for u in cr.get("update-to", [])] + \
                                 [f"updated-by:{u.get('type')}|{u.get('DOI')}" for u in cr.get("updated-by", [])]
        meta["crossref_reference_count"] = cr.get("reference-count")
        meta["crossref_references"] = cr.get("reference", [])
    if oa:
        ids = oa.get("ids", {})
        if ids.get("pmid"):
            meta["pmid"] = ids["pmid"].rsplit("/", 1)[-1]
        if ids.get("pmcid"):
            meta["pmcid"] = ids["pmcid"].rsplit("/", 1)[-1].upper()
        meta["oa_status"] = (oa.get("open_access") or {}).get("oa_status")
        meta["oa_locations"] = [{"url": l.get("pdf_url") or l.get("landing_page_url"), "pdf_url": l.get("pdf_url"),
                                 "version": l.get("version"), "license": l.get("license"),
                                 "source": ((l.get("source") or {}).get("display_name"))}
                                for l in oa.get("locations", [])]
        meta["is_retracted"] = oa.get("is_retracted")
        meta["openalex_id"] = oa.get("id")
        meta.setdefault("title", oa.get("title"))
    if ic:
        meta.setdefault("pmid", ic.get("pmid"))
        if ic.get("pmcid"):
            meta.setdefault("pmcid", ic["pmcid"].upper())
    for k, v in given.items():
        if v:
            meta[k] = v
    if meta.get("pmcid") and not str(meta["pmcid"]).upper().startswith("PMC"):
        meta["pmcid"] = "PMC" + str(meta["pmcid"])
    return {k: v for k, v in meta.items() if v not in (None, [], "")}


def fragment(meta: dict, pdf_rec: dict | None) -> dict:
    pub = {"id": "pub", "label": (meta.get("title") or "publication")[:60]}
    for k in ("title", "doi", "pmid", "pmcid", "arxiv_id", "journal", "year", "volume", "issue", "pages",
              "authors", "oa_status", "publisher", "crossref_relations", "update_notices"):
        if meta.get(k):
            pub[k] = meta[k]
    if meta.get("license"):
        pub["license"] = "; ".join(meta["license"])
    pub["generated_by"] = "run:resolve"
    frag = {
        "publication": pub,
        "agents": [{"id": "agent:paper-kg", "label": "paper-kg scripts", "agent_kind": "software",
                    "name": "paper-kg", "version": SKILL_VERSION}],
        "extraction_runs": [{"id": "run:resolve", "label": "resolve identifiers", "stage": "resolve",
                             "started_at": now_iso(), "associated_agent": ["agent:paper-kg"],
                             "run_parameters": ["sources=crossref,openalex,ncbi-idconv"]}],
    }
    if pdf_rec:
        frag["document_versions"] = [pdf_rec]
    return frag


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--pdf", type=Path)
    ap.add_argument("--doi")
    ap.add_argument("--pmid")
    ap.add_argument("--pmcid")
    ap.add_argument("--arxiv")
    ap.add_argument("--out", type=Path, required=True, help="root directory for paper work directories")
    ap.add_argument("--offline", action="store_true", help="skip network lookups")
    ap.add_argument("--title", help="the paper's title, when no lookup gives it (a manuscript, an offline run); "
                    "it replaces a looked-up title")
    a = ap.parse_args()
    if not (a.pdf or a.doi or a.pmid or a.pmcid or a.arxiv):
        ap.error("give --pdf or an identifier")
    doi = clean_doi(a.doi) if a.doi else (doi_from_pdf(a.pdf) if a.pdf else None)
    s = http_session()
    cr = oa = ic = {}
    if not a.offline:
        if not doi and (a.pmid or a.pmcid):
            ic = idconv(s, a.pmid or a.pmcid)
            doi = ic.get("doi")
        if doi:
            cr, oa = crossref(s, doi), openalex(s, doi)
            ic = ic or idconv(s, doi)
    given = {"pmid": a.pmid, "pmcid": a.pmcid.upper() if a.pmcid else None, "arxiv_id": a.arxiv}
    meta = summarize(doi, cr, oa, ic, given)
    if a.title and a.title.strip():
        meta["title"], meta["title_source"] = a.title.strip(), "user"
    pdf_sha = sha256_file(a.pdf) if a.pdf else None
    meta["paper_id"] = paper_id_from(meta, pdf_sha)
    meta["resolved_at"] = now_iso()
    meta["sources_queried"] = [] if a.offline else ["crossref", "openalex", "ncbi_idconv"]
    # a work directory belongs to one paper: never overwrite another PDF's source, fragments or state
    prev = (read_json(a.out / meta["paper_id"] / "source" / "metadata.json", {}) or {}).get("user_pdf") or {}
    if pdf_sha and prev.get("sha256") and prev["sha256"] != pdf_sha:
        print(f"error: {a.out / meta['paper_id']} already holds a different PDF (sha256 {prev['sha256'][:12]}, "
              f"this one {pdf_sha[:12]}); use another --out, or move that directory away first", file=sys.stderr)
        return 3
    old = read_json(a.out / meta["paper_id"] / "source" / "metadata.json", {}) or {}
    if not (a.title and a.title.strip()) and old.get("title_source") == "user" and old.get("title"):
        meta["title"], meta["title_source"] = old["title"], "user"  # a rerun keeps a title the user gave
    w = workdir(a.out, meta["paper_id"])
    pdf_rec = None
    if a.pdf:
        dst = w / "source" / "user_supplied.pdf"
        if not dst.exists() or sha256_file(dst) != pdf_sha:
            shutil.copyfile(a.pdf, dst)
        meta["user_pdf"] = {"path": "source/user_supplied.pdf", "sha256": sha256_file(dst), "original_name": a.pdf.name}
        pdf_rec = {"id": "dv:user_pdf", "label": "user-supplied PDF", "version_of": "pub",
                   "version_type": "user_supplied", "media_type": "application/pdf",
                   "retrieval_route": "user_supplied", "sha256": meta["user_pdf"]["sha256"],
                   "local_path": "source/user_supplied.pdf", "retrieved_at": now_iso(), "generated_by": "run:resolve"}
    write_json(w / "source" / "metadata.json", meta)
    write_json(w / "extractions" / "00_metadata.json", fragment(meta, pdf_rec))
    mark_stage(w, "resolve", "done", doi=meta.get("doi"))
    print(f"paper_id={meta['paper_id']} doi={meta.get('doi')} pmid={meta.get('pmid')} pmcid={meta.get('pmcid')} "
          f"oa={meta.get('oa_status')} refs(crossref)={meta.get('crossref_reference_count')} "
          f"relations={len(meta.get('crossref_relations', []))}")
    print(f"work={w}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
