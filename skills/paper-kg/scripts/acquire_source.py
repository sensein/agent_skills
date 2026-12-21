#!/usr/bin/env python3
"""S1: acquire the best available sources for a paper and its supplements.

Precedence for the text source: JATS XML (PMC via NCBI E-utilities, then
Europe PMC) -> open-access PDF (OpenAlex locations, Unpaywall) -> arXiv ->
institutional proxy (only with --proxy) -> the user's PDF. The user's PDF, when
given, stays the authority for pages and figure regions.

Supplements are discovered from JATS <supplementary-material> and Crossref
`has-part` / `is-supplemented-by` relations, then fetched open access first,
then through the proxy if --proxy. Open-access routes, in order: the PMC
Article Datasets package (pmc-oa-opendata, md5-checked), the publisher's file
URL (PLOS), the PMC / Europe PMC bin/ URLs, the DOI target. The same PMC
package gives the publisher's figure, table and equation graphics, saved to
source/graphics/ so figures are read from the image as published rather than
from a PDF render. The route that worked is recorded per file. Anything not retrieved becomes a
DeferredItem with a category and an inbox path; a bot challenge or refusal by
this environment is `network_artifact`, never "unavailable".

Writes source/manifest.json and the fragment extractions/01_sources.json.

    python scripts/acquire_source.py WORK/PAPER [--proxy] [--no-supplements]
"""
from __future__ import annotations

import argparse
import hashlib
import re
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(0, str(Path(__file__).resolve().parent))
from pkglib import mark_stage, now_iso, read_json, say, sha256_file, write_json  # noqa: E402
from proxy_fetch import Fetcher, citation_pdf_url, env  # noqa: E402

EXT_TYPES = {".pdf": "application/pdf", ".docx": "docx", ".xlsx": "xlsx", ".zip": "application/zip",
             ".mp4": "video/mp4"}
PMC_CLOUD = "https://pmc-oa-opendata.s3.amazonaws.com"
# PLOS DOI journal code -> journals.plos.org path
PLOS_JOURNALS = {"pone": "plosone", "pbio": "plosbiology", "pmed": "plosmedicine", "pcbi": "ploscompbiol",
                 "pgen": "plosgenetics", "ppat": "plospathogens", "pntd": "plosntds", "pdig": "digitalhealth",
                 "pgph": "globalpublichealth", "pclm": "climate", "pwat": "water", "pstr": "sustainabilitytransformation",
                 "pmen": "mentalhealth", "pcsy": "complexsystems"}
# PLOS-style graphic names; used only when there is no JATS to say which files are graphics
GRAPHIC = re.compile(r"\.(g|t|e|i)\d+[a-z]?\.(jpe?g|png|gif|tiff?)$", re.I)


def jats_graphic_hrefs(jats_path: Path | None) -> set[str]:
    """The files JATS shows as figures, tables, formulas and inline graphics (<graphic>, <inline-graphic>)."""
    if not jats_path or not jats_path.exists():
        return set()
    from lxml import etree

    tree = etree.parse(str(jats_path))
    x = "{http://www.w3.org/1999/xlink}href"
    return {g.get(x) for g in tree.iter("graphic", "inline-graphic") if g.get(x)}


def is_graphic(name: str, hrefs: set[str]) -> bool:
    """Publishers name graphics differently (pone.0001.g001.jpg, gr1.jpg, fphys-12-1-g001.jpg, 41_Fig1_HTML.jpg):
    a package file is a graphic when JATS cites it, with or without its extension."""
    if hrefs:
        return name in hrefs or name.rsplit(".", 1)[0] in hrefs
    return bool(GRAPHIC.search(name))


def pmc_cloud_package(f: Fetcher, pmcid: str | None) -> dict:
    """File name -> {url, md5} for the latest version of the PMC open-access package, or {}.

    PMC publishes open-access articles as versioned packages (PMCID.N/) with a
    JSON index listing every media file and its md5.
    """
    if not pmcid:
        return {}
    pmcid = pmcid.upper()
    try:
        r = f.s.get(f"{PMC_CLOUD}/?list-type=2&prefix={pmcid}.&delimiter=/", timeout=30)
        versions = sorted({int(m) for m in re.findall(rf"<Prefix>{pmcid}\.(\d+)/</Prefix>", r.text)})
        if not versions:
            return {}
        pre = f"{pmcid}.{versions[-1]}"
        idx = f.s.get(f"{PMC_CLOUD}/{pre}/{pre}.json", timeout=30).json()
    except Exception:
        return {}
    out = {}
    for s3 in idx.get("media_urls", []) + [idx.get(k) for k in ("pdf_url", "xml_url")]:
        if not s3:
            continue
        path, _, q = s3.removeprefix("s3://pmc-oa-opendata/").partition("?")
        md5 = q.removeprefix("md5=") if q.startswith("md5=") else None
        out[Path(path).name] = {"url": f"{PMC_CLOUD}/{path}", "md5": md5, "package": pre,
                                "license": idx.get("license_code")}
    return out


def get_checked(f: Fetcher, url: str, dest: Path, expected: str | None, md5: str | None):
    """Fetch, then check the md5 the package index states; a mismatch is a failed fetch."""
    res = f.get(url, dest=dest, expected=expected)
    if res.ok and md5:
        got = hashlib.md5(dest.read_bytes()).hexdigest()
        if got != md5:
            dest.unlink(missing_ok=True)
            res.ok, res.path, res.failure = False, None, "fetch_failed"
            res.detail = f"md5 mismatch (index {md5}, got {got})"
    return res


def plos_file_url(doi: str | None, href: str) -> str | None:
    """PLOS serves supplement N of DOI d at article/file?id=d.sNNN&type=supplementary."""
    m = re.match(r"10\.1371/journal\.([a-z]+)\.\d+$", doi or "")
    s = re.search(r"\.(s\d{3})\.[A-Za-z0-9]+$", href)
    if not (m and s and m.group(1) in PLOS_JOURNALS):
        return None
    return f"https://journals.plos.org/{PLOS_JOURNALS[m.group(1)]}/article/file?id={doi}.{s.group(1)}&type=supplementary"


def retrieved_access_class(route: str) -> str:
    """A file fetched through the institutional proxy is subscription content (`paywalled`, retrieved with the
    user's own access), never `open`; every other route this script takes is open access."""
    return "paywalled" if route == "institutional_proxy" else "open"


def route_of(url: str) -> str:
    if url.startswith(PMC_CLOUD):
        return "pmc_cloud"
    if "journals.plos.org" in url:
        return "publisher_file"
    if "/bin/" in url:
        return "pmc_bin"
    if "doi.org/" in url:
        return "doi_target"
    return "publisher_oa"


JATS_MANUSCRIPT = re.compile(r'pub-id-type="manuscript"|nihms|NIHMS')


def jats_is_manuscript(txt: str) -> bool:
    """An author manuscript (NIHMS / PMC manuscript id) by its JATS text; one rule for the JATS and its PDF."""
    return bool(JATS_MANUSCRIPT.search(txt or ""))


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
                vt = "accepted_manuscript" if jats_is_manuscript(txt) else "version_of_record"
                return {"route": route, "url": url, "path": str(dest.relative_to(src.parent)), "version_type": vt,
                        "sha256": sha256_file(dest)}
            dest.unlink(missing_ok=True)
    return None


def oa_pdf_candidates(meta: dict, pkg: dict | None = None) -> list[tuple[str, str]]:
    out = [("pmc_cloud", e["url"]) for n, e in (pkg or {}).items() if n == f"{e['package']}.pdf"]
    for loc in meta.get("oa_locations", []):
        if loc.get("pdf_url"):
            out.append(("openalex", loc["pdf_url"]))
    email = env("PAPERKG_EMAIL", "SYNTHSCHOLAR_EMAIL")
    if email and meta.get("doi"):
        out.append(("unpaywall_api", f"https://api.unpaywall.org/v2/{meta['doi']}?email={quote(email)}"))
    if meta.get("arxiv_id"):
        out.append(("arxiv", f"https://arxiv.org/pdf/{meta['arxiv_id']}"))
    return out


# preprint servers, by host: a PDF from one of them is a preprint whatever route found it
PREPRINT_HOSTS = re.compile(r"(?:^|\.)(?:arxiv\.org|biorxiv\.org|medrxiv\.org|osf\.io|psyarxiv\.com|socarxiv\.org|"
                            r"chemrxiv\.org|eartharxiv\.org|engrxiv\.org|ssrn\.com|researchsquare\.com|preprints\.org|"
                            r"authorea\.com|sportrxiv\.org|edarxiv\.org|advance\.sagepub\.com)$", re.I)
# OpenAlex location versions -> VersionType
OA_VERSION = {"submittedVersion": "preprint", "acceptedVersion": "accepted_manuscript", "publishedVersion": "version_of_record"}


# Europe PMC preprint ids (source PPR): PPR123456
PPR_ID = re.compile(r"(?<![A-Za-z0-9])PPR\d+(?!\d)")


def pdf_version_type(route: str, url: str, meta: dict | None = None, final_url: str | None = None,
                     oa_version: str | None = None, jats_version: str | None = None) -> str:
    """VersionType of a fetched PDF, from where it came, in this order: a preprint server (route, or the host of the
    URL or the URL after redirects) or a Europe PMC preprint id (PPR); the version the Unpaywall route itself gave
    (`oa_version`); the version OpenAlex gives for the location (matched by the URL or the URL after redirects); for
    the PDF of the same PMC package as the JATS, the JATS manuscript detection (`jats_version`); an author manuscript
    (NIHMS) by its URL; else the version of record."""
    from urllib.parse import urlparse
    urls = [u for u in (url, final_url) if u]
    for u in urls:
        host = (urlparse(u).hostname or "").lower()
        path = (urlparse(u).path or "").lower()
        if PREPRINT_HOSTS.search(host) and (host != "osf.io" or "preprint" in path):
            return "preprint"
    if route in ("arxiv", "biorxiv") or any(PPR_ID.search(x) for x in urls + [str((meta or {}).get("pmcid") or ""),
                                                                            str((meta or {}).get("europepmc_id") or "")]):
        return "preprint"
    if oa_version in OA_VERSION:
        return OA_VERSION[oa_version]
    for loc in (meta or {}).get("oa_locations", []) or []:
        if loc.get("pdf_url") and loc["pdf_url"] in urls and loc.get("version") in OA_VERSION:
            return OA_VERSION[loc["version"]]
    if route == "pmc_cloud" and jats_version:
        return jats_version
    if any(jats_is_manuscript(u) or "manuscript" in u.lower() for u in urls):
        return "accepted_manuscript"
    return "version_of_record"


def fetch_pdf(f: Fetcher, meta: dict, src: Path, use_proxy: bool, attempts: list, pkg: dict | None = None) -> dict | None:
    for route, url in oa_pdf_candidates(meta, pkg):
        oa_version = None
        if route == "unpaywall_api":
            # a DNS failure, timeout or non-JSON reply is this environment's problem, not the paper's: log it and go on
            try:
                r = f.s.get(url, timeout=30)
                if r.status_code != 200:
                    attempts.append({"what": "pdf", "route": route, "ok": False, "status": r.status_code,
                                     "failure": "network_artifact" if r.status_code >= 429 else "fetch_failed",
                                     "detail": f"HTTP {r.status_code} from the Unpaywall API"})
                    continue
                loc = r.json().get("best_oa_location") or {}
                best, oa_version = loc.get("url_for_pdf"), loc.get("version")
            except (OSError, ValueError, AttributeError) as e:  # requests' errors are OSErrors; bad JSON a ValueError
                attempts.append({"what": "pdf", "route": route, "ok": False, "failure": "network_artifact",
                                 "detail": f"Unpaywall API: {type(e).__name__}"})
                continue
            if not best:
                continue
            route, url = "unpaywall", best
        dest = src / f"oa_{route}.pdf"
        res = f.get(url, dest=dest, expected="application/pdf")
        attempts.append({"what": "pdf", "route": route, **res.to_dict()})
        if res.ok:
            return {"route": route, "url": url, "path": str(dest.relative_to(src.parent)), "sha256": sha256_file(dest),
                    **({"final_url": res.final_url} if res.final_url and res.final_url != url else {}),
                    **({"oa_version": oa_version} if route == "unpaywall" and oa_version else {})}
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

    # a PDF the user supplied through inbox/ on an earlier run stays this run's PDF (a re-ingest must not lose it)
    old = read_json(w / "extractions" / "01_sources.json", {}) or {}
    for v in old.get("document_versions", []):
        if v.get("id") == "dv:inbox_pdf" and v.get("local_path") and (w / v["local_path"]).exists():
            frag["document_versions"].append(v)
            meta["user_pdf"] = meta.get("user_pdf") or v["local_path"]

    jats = fetch_jats(f, meta, src)
    if jats:
        manifest["versions"].append({"kind": "jats", **jats})
        frag["document_versions"].append({
            "id": "dv:jats", "label": f"JATS ({jats['route']})", "version_of": "pub",
            "version_type": jats["version_type"], "media_type": "application/xml", "source_url": jats["url"],
            "retrieval_route": jats["route"], "sha256": jats["sha256"], "local_path": jats["path"],
            "retrieved_at": now_iso(), "generated_by": "run:acquire"})
    pkg = pmc_cloud_package(f, meta.get("pmcid"))
    ghrefs: set[str] = set()
    if pkg:
        manifest["pmc_package"] = next(iter(pkg.values()))["package"]
        manifest["graphics"] = []
        ghrefs = jats_graphic_hrefs(w / jats["path"] if jats else None)
        for name, e in pkg.items():
            if is_graphic(name, ghrefs):
                res = get_checked(f, e["url"], src / "graphics" / name, None, e["md5"])
                manifest["graphics"].append({"file": name, "url": e["url"], "md5": e["md5"], "route": "pmc_cloud",
                                             "path": str(Path(res.path).relative_to(w)) if res.ok else None,
                                             "ok": res.ok, **({} if res.ok else {"detail": res.detail})})
    has_user_pdf = bool(meta.get("user_pdf"))
    if not has_user_pdf or a.fetch_oa_pdf or not jats:
        pdf = fetch_pdf(f, meta, src, a.proxy, attempts, pkg)
        if pdf:
            manifest["versions"].append({"kind": "pdf", **pdf})
            rr = pdf["route"]
            frag["document_versions"].append({
                "id": "dv:oa_pdf", "label": f"PDF ({pdf['route']})", "version_of": "pub",
                "version_type": pdf_version_type(rr, pdf["url"], meta, pdf.get("final_url"), pdf.get("oa_version"),
                                                 jats["version_type"] if jats else None),
                "media_type": "application/pdf", "source_url": pdf["url"], "retrieval_route": rr,
                "sha256": pdf["sha256"], "local_path": pdf["path"], "retrieved_at": now_iso(), "generated_by": "run:acquire"})
        elif not has_user_pdf and not jats:
            frag["deferred_items"].append({"id": "deferred:fulltext", "label": "full text not retrieved",
                                           "deferral_category": "no_oa_location", "about": "pub",
                                           "reason": "no JATS and no reachable open-access PDF; supply the PDF in inbox/",
                                           "reprocess_path": "inbox/", "generated_by": "run:acquire"})
        elif not has_user_pdf:
            # JATS without a PDF (the fetch failed, e.g. a page served instead of the file): no page numbers, and
            # figures without a publisher graphic have no image to read. Say so, and where the PDF can go.
            frag["deferred_items"].append({"id": "deferred:pdf", "label": "PDF not retrieved",
                                           "deferral_category": "no_oa_location", "about": "pub",
                                           "reason": "JATS only: no page numbers, and figures without a publisher "
                                                     "graphic have no image to read; supply the PDF in inbox/",
                                           "reprocess_path": "inbox/", "generated_by": "run:acquire"})

    if not a.no_supplements:
        cands = (jats_supplements(w / jats["path"], meta["pmcid"]) if jats else []) + crossref_supplements(meta)
        named = {Path(c["href"]).name for c in cands if c.get("href")}
        # package files that JATS does not cite as supplementary material are still part of the article
        for name, e in pkg.items():
            if (name not in named and not is_graphic(name, ghrefs)
                    and not name.startswith(manifest.get("pmc_package", ""))):
                cands.append({"label": f"package file {name}", "href": name, "urls": [], "source": "pmc_cloud"})
        for c in cands:
            name = Path(c.get("href") or "").name
            front = []
            if name in pkg:
                front.append(pkg[name]["url"])
                c["md5"] = pkg[name]["md5"]
            plos = plos_file_url(meta.get("doi"), name) if name else None
            if plos:
                front.append(plos)
            c["urls"] = front + [u for u in c["urls"] if u not in front]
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
                md5 = c.get("md5") if url.startswith(PMC_CLOUD) else None
                res = get_checked(f, url, dest, expected, md5)
                tried.append({**res.to_dict(), "route": route_of(url)})
                if res.ok:
                    got = res
                    break
            if got is None and a.proxy and f.proxy_enabled:
                # the publisher-side URL: never the public package bucket, which needs no proxy
                pub = [u for u in c["urls"] if not u.startswith(PMC_CLOUD)] or c["urls"]
                url = pub[-1] if c.get("source") == "crossref" else pub[0]
                dest = w / "source" / "supplements" / (Path(c["href"]).name if c.get("href") else f"supp_{i}.bin")
                res = f.get(url, dest=dest, expected=expected, via_proxy=True)
                tried.append({**res.to_dict(), "route": "institutional_proxy"})
                got = res if res.ok else None
            final = tried[-1] if tried else {}
            # a Crossref DOI that redirects to a file name tells us the media type
            final_url = final.get("final_url") or ""
            m = re.search(r"\.(mp4|docx|pdf|xlsx|zip|csv|txt|mov|avi|tiff?|jpe?g|png|gif)(\?|$)", final_url)
            media = m.group(1) if m else (ext.lstrip(".") or None)
            manifest["supplements"].append({"id": sid, **c, "attempts": tried, "retrieved": bool(got)})
            rec = {"id": sid, "label": c["label"][:60], "supplement_label": c["label"], "retrieved": bool(got),
                   "generated_by": "run:acquire",
                   "source_url": (got.url if got else final_url) or (c["urls"][0] if c["urls"] else "")}
            if c.get("doi"):
                rec["doi"] = c["doi"]
            if media:
                rec["media_type"] = media
            if got:
                rec["local_path"] = str(Path(got.path).relative_to(w))
                rec["access_class"] = retrieved_access_class(tried[-1]["route"])
                rec["retrieval_route"] = tried[-1]["route"]
                rec["sha256"] = sha256_file(Path(got.path))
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
        say(f"  deferred {d['about']}: {d['deferral_category']} - {d['reason'][:110]}",
            quiet=f"  deferred {d['about']}: {d['deferral_category']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
