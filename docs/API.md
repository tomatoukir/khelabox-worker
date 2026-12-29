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
→ 200 `{"ok": true, "image": "...", "title": "...", "slugTitle": "..."}`
or `{"ok": false, "errorCode": "blocked|invalid|no-photo|rate-limited|timeout", "slugTitle": "..."}`.
Use `image` for image search on your main server; on error, fall back
to keyword search with `slugTitle`.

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
- `POST /api/test/extract` `{url}` → extractor result (photo/title/errorCode)
- `GET /api/logs?service=api&lines=100` (max 200 lines, secrets redacted)
- `POST /api/update/check` → compares `VERSION` with `PANEL_UPDATE_URL`
  if set; never applies updates automatically
Secrets are never returned: config is whitelisted + masked, supplier
hosts/credential show as counts/•••• only.
