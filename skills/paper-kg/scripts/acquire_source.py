#!/usr/bin/env python3
"""S1: acquire the best available sources for a paper and its supplements.

Precedence for the text source: JATS XML (PMC via NCBI E-utilities, then
Europe PMC) -> open-access PDF (OpenAlex locations, Unpaywall) -> arXiv ->
institutional proxy (only with --proxy) -> the user's PDF. The user's PDF, when
given, stays the authority for pages and figure regions.

Supplements are discovered from JATS <supplementary-material> and Crossref
`has-part` / `is-supplemented-by` relations, then fetched open access first,
then through the proxy if --proxy. Anything not retrieved becomes a
DeferredItem with a category and an inbox path; a bot challenge or refusal by
this environment is `network_artifact`, never "unavailable".

Writes source/manifest.json and the fragment extractions/01_sources.json.

    python scripts/acquire_source.py WORK/PAPER [--proxy] [--no-supplements]
"""
from __future__ import annotations

import argparse
import re
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import mark_stage, now_iso, read_json, sha256_file, write_json  # noqa: E402
from proxy_fetch import Fetcher, citation_pdf_url, env  # noqa: E402

EXT_TYPES = {".pdf": "application/pdf", ".docx": "docx", ".xlsx": "xlsx", ".zip": "application/zip",
             ".mp4": "video/mp4"}


def fetch_jats(f: Fetcher, meta: dict, src: Path) -> dict | None:
    pmcid = meta.get("pmcid")
    if not pmcid:
        return None
    num = pmcid.upper().replace("PMC", "")
    tries = [("pmc_jats", f"https://eutils.ncbi.nlm.nih.gov/entrez/eutils/efetch.fcgi?db=pmc&id={num}&rettype=xml"),
             ("europepmc_jats", f"https://www.ebi.ac.uk/europepmc/webservices/rest/{pmcid}/fullTextXML")]
    for route, url in tries:
        dest = src / f"{route}.xml"
        r = f.get(url, dest=dest)
        if r.ok:
            txt = dest.read_text(errors="replace")
            if "<body" in txt and "<article" in txt:
                vt = "accepted_manuscript" if re.search(r'pub-id-type="manuscript"|nihms|NIHMS', txt) else "version_of_record"
                return {"route": route, "url": url, "path": str(dest.relative_to(src.parent)), "version_type": vt,
                        "sha256": sha256_file(dest)}
            dest.unlink(missing_ok=True)
    return None


def oa_pdf_candidates(meta: dict) -> list[tuple[str, str]]:
    out = []
    for loc in meta.get("oa_locations", []):
        if loc.get("pdf_url"):
            out.append(("openalex", loc["pdf_url"]))
    email = env("PAPERKG_EMAIL", "SYNTHSCHOLAR_EMAIL")
    if email and meta.get("doi"):
        out.append(("unpaywall_api", f"https://api.unpaywall.org/v2/{meta['doi']}?email={quote(email)}"))
    if meta.get("arxiv_id"):
        out.append(("arxiv", f"https://arxiv.org/pdf/{meta['arxiv_id']}"))
    return out


def fetch_pdf(f: Fetcher, meta: dict, src: Path, use_proxy: bool, attempts: list) -> dict | None:
    for route, url in oa_pdf_candidates(meta):
        if route == "unpaywall_api":
            r = f.s.get(url, timeout=30)
            if r.status_code != 200:
                continue
            best = (r.json().get("best_oa_location") or {}).get("url_for_pdf")
            if not best:
                continue
            route, url = "unpaywall", best
        dest = src / f"oa_{route}.pdf"
        res = f.get(url, dest=dest, expected="application/pdf")
        attempts.append({"what": "pdf", "route": route, **res.to_dict()})
        if res.ok:
            return {"route": route, "url": url, "path": str(dest.relative_to(src.parent)), "sha256": sha256_file(dest)}
    if use_proxy and meta.get("doi"):
        landing = f.get(f"https://doi.org/{meta['doi']}", via_proxy=True)
        attempts.append({"what": "landing", "route": "institutional_proxy", **landing.to_dict()})
        if landing.ok and landing.final_url:
            html = f._proxy_session().get(landing.final_url, timeout=60).text
            pdf_url = citation_pdf_url(html)
            if pdf_url:
                dest = src / "proxy_publisher.pdf"
                res = f.get(pdf_url, dest=dest, expected="application/pdf", via_proxy=True)
                attempts.append({"what": "pdf", "route": "institutional_proxy", **res.to_dict()})
                if res.ok:
                    return {"route": "institutional_proxy", "url": pdf_url, "path": str(dest.relative_to(src.parent)),
                            "sha256": sha256_file(dest)}
    return None


def jats_supplements(jats_path: Path, pmcid: str) -> list[dict]:
    from lxml import etree

    tree = etree.parse(str(jats_path))
    out = []
    for i, sm in enumerate(tree.iter("supplementary-material")):
        label = (sm.findtext("label") or sm.findtext("caption/title") or f"supplement {i + 1}").strip()
        for media in sm.iter("media", "inline-supplementary-material"):
            href = media.get("{http://www.w3.org/1999/xlink}href")
            if not href:
                continue
            num = pmcid.upper().replace("PMC", "")
            out.append({"label": label, "href": href,
                        "urls": [f"https://pmc.ncbi.nlm.nih.gov/articles/instance/{num}/bin/{href}",
                                 f"https://www.ncbi.nlm.nih.gov/pmc/articles/{pmcid}/bin/{href}",
                                 f"https://europepmc.org/articles/{pmcid}/bin/{href}"],
                        "source": "jats"})
    return out


def resolve_doi_target(f: Fetcher, doi: str) -> str | None:
    """Read the DOI's registered target without following publisher redirects."""
    try:
        r = f.s.get(f"https://doi.org/{doi}", allow_redirects=False, timeout=30)
    except Exception:
        return None
    return r.headers.get("location") if r.status_code in (301, 302, 303, 307, 308) else None


def crossref_supplements(meta: dict) -> list[dict]:
    out = []
    for rel in meta.get("crossref_relations", []):
        rtype, _, ident = rel.partition("|")
        if rtype in ("has-part", "is-supplemented-by", "has-related-material"):
            doi = re.sub(r"^https?://(dx\.)?doi\.org/", "", ident)
            out.append({"label": f"{rtype} {doi}", "doi": doi, "urls": [f"https://doi.org/{doi}"], "source": "crossref"})
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("work", type=Path)
    ap.add_argument("--proxy", action="store_true", help="allow the institutional EZproxy route (see proxy_fetch.py)")
    ap.add_argument("--no-supplements", action="store_true")
    ap.add_argument("--fetch-oa-pdf", action="store_true", help="fetch an OA PDF even when a user PDF exists")
    a = ap.parse_args()
    w = a.work
    meta = read_json(w / "source" / "metadata.json")
    if not meta:
        sys.exit("run resolve_ids.py first")
    src = w / "source"
    f = Fetcher(proxy=a.proxy)
    attempts: list[dict] = []
    manifest = {"at": now_iso(), "proxy_enabled": f.proxy_enabled, "versions": [], "supplements": [], "attempts": attempts}
    frag = {"extraction_runs": [{"id": "run:acquire", "label": "acquire sources", "stage": "acquire",
                                 "started_at": now_iso(), "associated_agent": ["agent:paper-kg"],
                                 "run_parameters": [f"proxy={f.proxy_enabled}"]}],
            "document_versions": [], "supplements": [], "deferred_items": []}

    jats = fetch_jats(f, meta, src)
    if jats:
        manifest["versions"].append({"kind": "jats", **jats})
        frag["document_versions"].append({
            "id": "dv:jats", "label": f"JATS ({jats['route']})", "version_of": "pub",
            "version_type": jats["version_type"], "media_type": "application/xml", "source_url": jats["url"],
            "retrieval_route": jats["route"], "sha256": jats["sha256"], "local_path": jats["path"],
            "retrieved_at": now_iso(), "generated_by": "run:acquire"})
    has_user_pdf = bool(meta.get("user_pdf"))
    if not has_user_pdf or a.fetch_oa_pdf or not jats:
        pdf = fetch_pdf(f, meta, src, a.proxy, attempts)
        if pdf:
            manifest["versions"].append({"kind": "pdf", **pdf})
            rr = {"openalex": "openalex", "unpaywall": "unpaywall", "arxiv": "arxiv"}.get(pdf["route"], pdf["route"])
            frag["document_versions"].append({
                "id": "dv:oa_pdf", "label": f"PDF ({pdf['route']})", "version_of": "pub", "version_type": "accepted_manuscript"
                if "nihms" in pdf["url"].lower() or "manuscript" in pdf["url"].lower() else "version_of_record",
                "media_type": "application/pdf", "source_url": pdf["url"], "retrieval_route": rr,
                "sha256": pdf["sha256"], "local_path": pdf["path"], "retrieved_at": now_iso(), "generated_by": "run:acquire"})
        elif not has_user_pdf and not jats:
            frag["deferred_items"].append({"id": "deferred:fulltext", "label": "full text not retrieved",
                                           "deferral_category": "no_oa_location", "about": "pub",
                                           "reason": "no JATS and no reachable open-access PDF; supply the PDF in inbox/",
                                           "reprocess_path": "inbox/", "generated_by": "run:acquire"})

    if not a.no_supplements:
        cands = (jats_supplements(w / jats["path"], meta["pmcid"]) if jats else []) + crossref_supplements(meta)
        (w / "source" / "supplements").mkdir(exist_ok=True)
        for i, c in enumerate(cands, 1):
            sid = f"supp:{i}"
            if c.get("doi") and not c.get("href"):
                target = resolve_doi_target(f, c["doi"])
                if target:
                    c["urls"] = [target] + c["urls"]
                    c["href"] = Path(target.split("?")[0]).name
            ext = Path(c.get("href", "")).suffix.lower()
            expected = EXT_TYPES.get(ext)
            got = None
            tried = []
            for url in c["urls"]:
                dest = w / "source" / "supplements" / (Path(c["href"]).name if c.get("href") else f"supp_{i}{ext or '.bin'}")
                res = f.get(url, dest=dest, expected=expected)
                tried.append(res.to_dict())
                if res.ok:
                    got = res
                    break
            if got is None and a.proxy and f.proxy_enabled:
                url = c["urls"][-1] if c.get("source") == "crossref" else c["urls"][0]
                dest = w / "source" / "supplements" / (Path(c["href"]).name if c.get("href") else f"supp_{i}.bin")
                res = f.get(url, dest=dest, expected=expected, via_proxy=True)
                tried.append(res.to_dict())
                got = res if res.ok else None
            final = tried[-1] if tried else {}
            # a Crossref DOI that redirects to a file name tells us the media type
            final_url = final.get("final_url") or ""
            m = re.search(r"\.(mp4|docx|pdf|xlsx|zip|csv|txt|mov|avi)(\?|$)", final_url)
            media = m.group(1) if m else (ext.lstrip(".") or None)
            manifest["supplements"].append({"id": sid, **c, "attempts": tried, "retrieved": bool(got)})
            rec = {"id": sid, "label": c["label"][:60], "supplement_label": c["label"], "retrieved": bool(got),
                   "generated_by": "run:acquire",
                   "source_url": final_url or c["urls"][0]}
            if c.get("doi"):
                rec["doi"] = c["doi"]
            if media:
                rec["media_type"] = media
            if got:
                rec["local_path"] = str(Path(got.path).relative_to(w))
                rec["access_class"] = "open"
            else:
                cat = final.get("failure") or "fetch_failed"
                rec["access_class"] = "unknown" if cat == "network_artifact" else ("paywalled" if cat == "paywalled" else "unknown")
                frag["deferred_items"].append({
                    "id": f"deferred:{sid}", "label": f"supplement {i} not retrieved", "about": sid,
                    "target_url": final_url or c["urls"][0], "deferral_category": cat,
                    "reason": final.get("detail") or "not retrieved",
                    "reprocess_path": f"inbox/supplements/{Path(c['href']).name if c.get('href') else f'supp_{i}'}",
                    "generated_by": "run:acquire"})
            frag["supplements"].append(rec)

    write_json(src / "manifest.json", manifest)
    write_json(w / "extractions" / "01_sources.json", frag)
    n_sup = len(frag["supplements"])
    n_got = sum(1 for s in frag["supplements"] if s["retrieved"])
    mark_stage(w, "acquire", "done", jats=bool(jats), supplements=f"{n_got}/{n_sup}")
    print(f"jats={'yes (' + jats['route'] + ', ' + jats['version_type'] + ')' if jats else 'no'}; "
          f"pdf versions={sum(1 for v in manifest['versions'] if v['kind'] == 'pdf')} (+user PDF: {has_user_pdf}); "
          f"supplements retrieved {n_got}/{n_sup}; deferred={len(frag['deferred_items'])}")
    for d in frag["deferred_items"]:
        print(f"  deferred {d['about']}: {d['deferral_category']} - {d['reason'][:110]}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
