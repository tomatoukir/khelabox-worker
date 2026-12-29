# API reference

Auth: header `X-Worker-Token: <WORKER_TOKEN>` on all POSTs.

## Translation (:5002)
`POST /translate` body `{"q": ["...","..."], "source": "zh", "target": "en"}`
→ `{"translatedText": ["...","..."]}`. Source/target: zh, en, bn
(zh↔bn pivots through English). Max 100 texts, 2000 chars each.
Header `X-Worker-Priority: 1` = customer batch, jumps background work.
`GET /health`, `GET /languages`.

## Link extractor (:8788)
`POST /extract-product` body `{"url": "https://shop.example/product/1"}`
→ 200 `{"ok": true, "image": "...", "imageUrl": "...", "title": "...",
"slugTitle": "...", "finalUrl": "...", "host": "...", "cached": false}`
(`image` is an alias of `imageUrl`)
or `{"ok": false, "errorCode": "blocked|invalid|no-photo|rate-limited|timeout", "slugTitle": "..."}`.
On error, fall back to keyword search with `slugTitle`.

### Browser capture fallback (optional, non-1688 only)
1688 links keep using the main site's existing 1688 API path and never
touch the browser. For other shops, static extraction runs first; if
it fails with `blocked`/`no-photo`/`timeout` (JS shells, bot walls)
and the operator enabled capture (`install.sh --with-browser`, see
README), the worker renders the page in a real browser — Patchright
by default (free, Apache-2.0, no license key;
`BROWSER_ENGINE=camoucat` (alias `camoufox`) selects the free
Camoucat patched-Firefox engine, and `BROWSER_ENGINE=cloak` the
optional CloakBrowser engine, which needs a key) —
screenshots the product image element (or viewport), and adds to the
response: `imageBase64` (JPEG screenshot, ≤ ~1.5 MB raw),
`imageContentType: "image/jpeg"`, `browserEngine:
"patchright"|"camoucat"|"cloak"`, `captureMethod:
"<engine>-element"|"<engine>-viewport"|"<engine>-blocked"|"<engine>-dom"`,
plus the rendered-DOM `imageUrl` when found. Optional request field
`browserFallback`: `true` forces capture for a non-1688 link, `false`
disables it for that request; omitted = automatic as above.

Flow: main → worker capture → main 1688 search. The worker never
calls 1688 and holds no supplier credential/budget. Main-website
change: when `imageBase64` is present, prefer it — decode/upload it
directly to your existing 1688 image-search call (it supports
uploaded/base64 images, so no temporary hosting is needed); use
`imageUrl` only as fallback. Cache/budget decisions stay on main.
Capture takes up to ~`BROWSER_TIMEOUT_S` (default 35 s) on top of the
static attempt, one at a time; set client timeouts accordingly.
No proxy is required for any engine. Camoucat (renamed Camoufox,
Dec 2026; beta, Firefox identities only) spoofs fingerprints at the
Firefox C++ level with a host-coherent Linux identity; if its
package/browser is unavailable the worker falls back to Patchright
in the same request, while a Camoucat `blocked` result does not
chain another engine. Patchright capture is headed under Xvfb with a
warm persistent profile, real Chrome when installed
(`install.sh --with-chrome`), automation-flag suppression, passive
human-like scroll/mouse (`BROWSER_HUMANIZE`), and a bounded wait +
one reload retry for Cloudflare-style interstitials (never clicked/
solved; still `blocked` unscreenshotted if they never clear). It
does not spoof fingerprints, and datacenter-IP reputation can still
get challenged. `GET :8788/health` reports `browserFallback`,
`browserEngine`, and `browserHeadless` (false = headed, preferred).

## Supplier proxy (:8788, optional)
`POST /supplier` body:
```json
{"url": "https://api.example-supplier.com/search?...",
 "reason": "keyword-search", "dailyBudget": 300,
 "usageTotal": 12, "usageCalls": {"keyword-search": 12},
 "nonSearchCapPct": 50, "searchOverflowEnabled": true,
 "searchOverflowDaily": 100, "backgroundRefresh": false}
```
→ `{"text": "<supplier response>", "called": true, "cached": false}`.
Errors: 401 auth, 400 host not allowed, 403 reason/background/not
configured, 429 budget reached (`called:false` — safe to fall back),
502 supplier error (`called:true` — count it, do not retry).
Reasons: keyword-search, image-search, link-search, product-open,
product-detail, store-view, checkout-fee, admin-search, admin-test,
background-refresh. Search/product-open/checkout are priority;
others share a sub-cap so they cannot starve search.

## Queue worker (timer, optional)
Pulls `GET {MAIN_SITE_URL}/api/worker/queue` → `{"items":[{offerId,
titleCn, titleEn, needEn, needBn}]}` and posts back
`{"results":[{offerId, titleCn, en?, bn?}]}` → `{"applied": n}`.
Your main server owns the queue, cache and quality decisions.

## Worker panel (:8790, browser)
Localhost only — reach via SSH tunnel (`ssh -L 8790:127.0.0.1:8790 ...`).
Login with `PANEL_PASSWORD` (falls back to `WORKER_TOKEN`); session is a
signed, expiring, HttpOnly cookie; POSTs need the page's CSRF token.
- `GET /` dashboard (CPU/RAM/disk/uptime, services, supplier, config)
- `GET /health` → `{ok, service:"panel", version, stateless, configured}`
- `GET /api/status` → system + services + supplier (masked) + masked config
- `POST /api/services/restart` `{service:"translate|api|queue|panel"}`
  (allowlist only; graceful 503 without systemd, 403 if disabled)
- `POST /api/test/translate` `{text, source, target}` (zh-en / en-bn pairs)
- `POST /api/test/extract` `{url}` → extractor result (photo/title/errorCode;
  `imageBase64` is stripped, replaced by `hasScreenshot` boolean)
- `GET /api/logs?service=api&lines=100` (max 200 lines, secrets redacted)
- `POST /api/update/check` → compares `VERSION` with `PANEL_UPDATE_URL`
  if set; never applies updates automatically
Secrets are never returned: config is whitelisted + masked, supplier
hosts/credential show as counts/•••• only.
