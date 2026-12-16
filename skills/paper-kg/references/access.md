# Retrieval policy and institutional proxy

paper-kg retrieves only what the user may lawfully read, in this order:

1. **The user's file.** A PDF passed with `--pdf` is copied to `source/user_supplied.pdf`.
2. **Open access full text.** PMC JATS (NCBI E-utilities), then Europe PMC JATS; the JATS
   is labeled `accepted_manuscript` when it is an author manuscript. An open-access PDF
   (Unpaywall/OpenAlex locations) is fetched only when there is no user PDF, or with
   `--fetch-oa-pdf`.
3. **Institutional proxy (opt-in, `--proxy`).** The publisher PDF and supplements through the
   user's own EZproxy session, when the user has access through their institution.
   The publisher-PDF route through the proxy does not work yet (the landing page is never read, so
   the PDF is always deferred); supplements through the proxy do work.
4. **Otherwise, defer.** The item becomes a `DeferredItem` with a category (`paywalled`,
   `no_oa_location`, `fetch_failed`, `network_artifact`, `not_found`, ...), the reason, and a
   `reprocess_path` under `inbox/`. When the user supplies the file, run
   `scripts/reprocess_inbox.py WORK`.

Never bypass a paywall, solve a CAPTCHA, rotate identities or retry past a refusal. A 403,
418, 429 or CAPTCHA page is recorded as `network_artifact` (the block may be this
environment's, not the publisher's), so the report does not claim the item is closed.

## Proxy configuration (environment variables only)

| variable | meaning |
|---|---|
| `PAPERKG_EZPROXY_HOST` | proxy host, e.g. `libproxy.example.edu` (`EZPROXY_HOST` also accepted) |
| `PAPERKG_EZPROXY_MODE` | `prefix` (default: `https://HOST/login?url=URL`) or `suffix` (host rewriting) |
| `PAPERKG_EZPROXY_COOKIE_FILE` | Netscape `cookies.txt` exported from a logged-in browser session |
| `PAPERKG_EZPROXY_COOKIE` | or a raw `Cookie` header value |
| `PAPERKG_EZPROXY_DELAY` | seconds between proxied requests (default 5) |
| `PAPERKG_EZPROXY_MAX_REQUESTS` | cap per run (default 20) |
| `PAPERKG_EMAIL` | contact address for Unpaywall, whose terms require one |

Credentials and cookies are read from the environment at run time and are never written to
any output, log or graph. The HTTP User-Agent is a generic client name; no personal details
are sent unless the user sets `PAPERKG_EMAIL`.
