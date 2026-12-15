"""Open-access-first HTTP fetching with an optional institutional EZproxy route.

Standalone (no other skill required). The proxy is used only when the caller
asks for it (--proxy) and only for what open access did not provide. Configure
through the environment; nothing is written to outputs except the route label
`institutional_proxy`:

  PAPERKG_EZPROXY_HOST         e.g. libproxy.example.edu   (EZPROXY_HOST also accepted)
  PAPERKG_EZPROXY_MODE         prefix (default: https://HOST/login?url=URL) | suffix (host rewriting)
  PAPERKG_EZPROXY_COOKIE_FILE  Netscape cookies.txt exported from a logged-in browser session
  PAPERKG_EZPROXY_COOKIE       or a raw Cookie header value
  PAPERKG_EMAIL                contact email for Unpaywall (their terms require one)

Lawful access only: the proxy uses the user's own entitlement, paced by
PAPERKG_EZPROXY_DELAY seconds (default 5) and capped by
PAPERKG_EZPROXY_MAX_REQUESTS per run (default 20). Never used to bypass a
paywall the user is not entitled to.
"""
from __future__ import annotations

import http.cookiejar
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import quote, urlparse

from pkglib import http_session

MAGIC = {
    "application/pdf": [b"%PDF"],
    "application/zip": [b"PK\x03\x04"],
    "docx": [b"PK\x03\x04"],
    "xlsx": [b"PK\x03\x04"],
    "video/mp4": [b"ftyp"],
}


def env(*names: str, default: str | None = None) -> str | None:
    for n in names:
        if os.environ.get(n):
            return os.environ[n]
    return default


@dataclass
class FetchResult:
    url: str
    final_url: str | None = None
    status: int | None = None
    ok: bool = False
    content_type: str | None = None
    path: str | None = None
    route: str = "direct"
    failure: str | None = None       # DeferralCategory value
    detail: str = ""
    bytes: int = 0
    history: list[str] = field(default_factory=list)

    def to_dict(self) -> dict:
        return dict(self.__dict__)


def classify_block(status: int | None, body_head: bytes, ctype: str | None) -> tuple[str, str]:
    head = body_head[:4000].lower()
    if status in (401, 402, 403) and (b"subscribe" in head or b"purchase" in head or b"sign in" in head):
        return "paywalled", f"HTTP {status}: access page"
    if b"recaptcha" in head or b"captcha" in head or b"cf-chl" in head or b"are you a robot" in head or status in (418, 429):
        return "network_artifact", f"HTTP {status}: bot challenge or rate limit from this environment, not a statement about availability"
    if status == 404 or status == 410:
        return "not_found", f"HTTP {status}"
    if status in (502, 503, 504):
        return "network_artifact", f"HTTP {status}: gateway error between this environment and the server; retry from a browser or later"
    if status and status >= 500:
        return "fetch_failed", f"HTTP {status}"
    if status in (401, 403):
        return "network_artifact", f"HTTP {status}: refused for this client; may be available in a browser"
    if ctype and "html" in ctype:
        return "fetch_failed", "got an HTML page where a file was expected"
    return "fetch_failed", f"HTTP {status}"


def looks_like(expected: str | None, data: bytes) -> bool:
    if not expected:
        return True
    sigs = MAGIC.get(expected)
    if not sigs:
        return True
    return any(sig in data[:64] for sig in sigs)


class Fetcher:
    def __init__(self, proxy: bool = False):
        self.s = http_session()
        self.proxy_enabled = proxy and bool(env("PAPERKG_EZPROXY_HOST", "EZPROXY_HOST"))
        self.proxy_requests = 0
        self.max_proxy = int(env("PAPERKG_EZPROXY_MAX_REQUESTS", "EZPROXY_MAX_REQUESTS", default="20"))
        self.delay = float(env("PAPERKG_EZPROXY_DELAY", "EZPROXY_DELAY", default="5"))
        self._ps = None

    # ---------------- proxy session
    def _proxy_session(self):
        if self._ps is not None:
            return self._ps
        ps = http_session()
        cf = env("PAPERKG_EZPROXY_COOKIE_FILE", "EZPROXY_COOKIE_FILE")
        if cf and Path(cf).exists():
            jar = http.cookiejar.MozillaCookieJar(cf)
            jar.load(ignore_discard=True, ignore_expires=True)
            ps.cookies = jar  # type: ignore[assignment]
        raw = env("PAPERKG_EZPROXY_COOKIE", "EZPROXY_COOKIE")
        if raw:
            ps.headers["Cookie"] = raw
        self._ps = ps
        return ps

    def proxied_url(self, url: str) -> str:
        host = env("PAPERKG_EZPROXY_HOST", "EZPROXY_HOST")
        mode = env("PAPERKG_EZPROXY_MODE", "EZPROXY_MODE", default="prefix")
        if mode == "suffix":
            u = urlparse(url)
            return u._replace(netloc=u.netloc.replace(".", "-") + "." + host).geturl()
        return f"https://{host}/login?url={quote(url, safe=':/?&=')}"

    # ---------------- fetch
    def get(self, url: str, dest: Path | None = None, expected: str | None = None,
            via_proxy: bool = False, timeout: int = 60) -> FetchResult:
        res = FetchResult(url=url, route="institutional_proxy" if via_proxy else "direct")
        if via_proxy:
            if not self.proxy_enabled:
                res.failure, res.detail = "fetch_failed", "proxy not configured"
                return res
            if self.proxy_requests >= self.max_proxy:
                res.failure, res.detail = "fetch_failed", "proxy request cap reached for this run"
                return res
            if self.proxy_requests:
                time.sleep(self.delay)
            self.proxy_requests += 1
            sess, target = self._proxy_session(), self.proxied_url(url)
        else:
            sess, target = self.s, url
        try:
            r = sess.get(target, timeout=timeout, allow_redirects=True)
        except Exception as e:  # network refusal by this environment, DNS, TLS
            res.failure, res.detail = "network_artifact", f"{type(e).__name__}: {str(e)[:200]}"
            return res
        res.status, res.final_url = r.status_code, r.url
        res.history = [h.url for h in r.history]
        res.content_type = r.headers.get("content-type")
        data = r.content
        res.bytes = len(data)
        is_html = "html" in (res.content_type or "") or data[:200].lstrip().lower().startswith((b"<!doctype html", b"<html"))
        if r.status_code == 200 and is_html and expected != "text/html":
            res.failure, res.detail = classify_block(r.status_code, data, res.content_type)
            if res.failure == "fetch_failed":
                res.detail = (f"the file request was redirected to an HTML page ({r.url[:100]}); "
                              "access may need a browser session or subscription (try --proxy or drop the file in inbox/)")
            return res
        if r.status_code == 200 and looks_like(expected, data):
            res.ok = True
            if dest is not None:
                dest.parent.mkdir(parents=True, exist_ok=True)
                dest.write_bytes(data)
                res.path = str(dest)
            return res
        res.failure, res.detail = classify_block(r.status_code, data, res.content_type)
        return res

    def text(self, url: str, via_proxy: bool = False) -> tuple[int | None, str]:
        r = self.get(url, via_proxy=via_proxy)
        if r.ok:
            return r.status, ""
        return r.status, r.detail


def citation_pdf_url(html: str) -> str | None:
    m = re.search(r'<meta[^>]+name=["\']citation_pdf_url["\'][^>]+content=["\']([^"\']+)', html, re.I)
    if not m:
        m = re.search(r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+name=["\']citation_pdf_url', html, re.I)
    return m.group(1) if m else None
