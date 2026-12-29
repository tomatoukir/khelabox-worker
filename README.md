# ShopWorker — stateless translation & link-search worker

A disposable compute worker for cross-border shops. Run it on a cheap
(or free-trial) VPS next to your main shop server: it translates
product titles in realtime, extracts product photos from other shops'
links, and optionally proxies supplier API calls — while storing
**nothing important**. If the worker dies, delete it and reinstall in
one command; all shop data, caches and settings live on your main
server.

## Features

- **Realtime translation** — Argos/CTranslate2 (Marian) models,
  Chinese↔English and English↔Bangla (zh→bn pivots via English).
  True batching, 2 batches × 2 threads = all 4 cores of a small VPS,
  customer batches jump the queue (`X-Worker-Priority: 1`).
  Measured on 4 CPU/8 GB: 10 titles ≈ 0.8–1.3 s, 60 titles ≈ 5 s.
  LibreTranslate engine (`TRANSLATION_ENGINE=libre`, wrapper `POST :5003/translate`, batch10 split parallel, token auth; Argos `:5002` retained as fallback option), so existing clients
  work unchanged.
- **External product-link extractor** — give it any public shop URL;
  it safely fetches the page (SSRF-guarded: public IPs only, redirect
  revalidation, size/time caps), finds the product photo/title
  (og:image, twitter:image, JSON-LD, gallery scoring) and returns
  them so your main site can image-search the photo. Bot-walled pages
  return a clear error code + slug title for keyword fallback.
- **Optional browser capture fallback** — for **non-1688** links
  only (1688 links keep using your main site's 1688 API directly):
  when static extraction is blocked / finds no photo / times out, the
  worker can render the page in a real browser, screenshot the
  product image, and return `imageBase64` (JPEG) + rendered
  `imageUrl` to the main site, which prefers the base64 image in its
  existing 1688 image search (no temporary hosting needed). Default
  engine is **Patchright** (free, Apache-2.0 patched Playwright, **no
  license key**); **Camoucat** (renamed Camoufox, free patched
  Firefox) and CloakBrowser (stealth Chromium, key required) are
  optional alternative engines. Off unless installed (`--with-browser`);
  the worker never calls 1688 or holds supplier credentials/budget.
- **skybuybd links via public API** — skybuybd product pages are
  Cloudflare-challenged from datacenter IPs, but the product code
  encodes the 1688 offer ID and their API host serves the product
  description images unauthenticated. The worker decodes the ID,
  returns the first alicdn image as `imageUrl` plus `offerId`
  (`captureMethod: "skybuybd-api"`, no browser spent); the main site
  resolves the title from `offerId` via its 1688 API or image-searches
  the photo. `ENABLE_SKYBUYBD_API=0` disables. **skyone.global** (same
  operator/backend) works identically with
  `captureMethod: "skyone-api"`; `ENABLE_SKYONE_API=0` disables it.
  `abc-` codes are Taobao/Tmall item IDs (no description images
  available); those return `no-photo` with `supplier: "taobao"`,
  exact `offerId`/`code`/`offerUrl` for main-site supplier lookup.
- **Optional supplier API proxy** (separate module, fail-closed) —
  forwards allowlisted supplier API calls with *your own* credential
  appended server-side, explicit reason-per-host rules, daily budget
  cap with search-priority reserve and overflow, background calls
  blocked unless enabled. Usage counts are seeded by the main server,
  so a rebuilt worker can never reset the budget. Disabled until you
  configure hosts/credential.
- **Translation queue worker** (optional timer) — pulls untranslated
  titles from your main server, translates, quality-gates (garble /
  generic-title rejection, spam-word cleanup), posts results back.
  The queue itself never lives on the worker.
- **Worker panel** (`http://<vps-ip>:8790`) — email + password login dashboard:
  CPU/RAM/disk/uptime, service status + restart (allowlisted units),
  translation test (zh→en, en→bn), link-extractor test, supplier proxy
  status/budget/usage (masked), bounded redacted logs, masked config,
  health + update check. Stdlib-only, signed-cookie sessions, no state.
- **Stateless by design** — no caches, no database, no shop data on
  the worker; only replaceable programs + public model downloads.
  (Optional browser capture keeps a replaceable browser profile/
  binaries under `/opt/shop-worker/` — no logins expected, safe to
  delete; losing it loses nothing important.)

## Architecture

```
 customers ──> main shop server (data, cache, settings, secrets)
                    │  SSH tunnel / private network, token auth
                    ▼
              worker VPS (disposable, localhost-only services)
                ├─ :5002  translate.py      Argos zh↔en, en↔bn
                ├─ :8788  supplier_proxy.py link extractor + optional
                │                           supplier proxy
                ├─ :8790  panel.py          worker panel (email + password login)
                └─ timer  queue_worker.py   background title queue
```

Services bind `127.0.0.1` only. Reach them through an SSH tunnel or
private network — never expose the ports publicly.

## Requirements

- Ubuntu 22.04 or 24.04 VPS, root/sudo. Recommended 4 CPU / 8 GB RAM /
  20 GB disk (models ≈ 350 MB). 2 CPU works, slower.
- Outbound HTTPS (model download + link extraction + supplier API).
- Your main server able to open an SSH tunnel or private link to it.

## One-command install

```bash
git clone https://github.com/tomatoukir/khelabox-worker.git && cd khelabox-worker
sudo bash install.sh
```

That installs packages, creates the `shopworker` system user,
downloads the four Argos models, generates a `WORKER_TOKEN` into
`/etc/shop-worker/worker.env` (mode 600), installs systemd units
(`shop-worker-translate`, `shop-worker-api`, `shop-worker-queue.timer`,
`shop-worker-panel`), opens firewall ports 22 + 8790, and runs a
health check.

**Final step — panel login setup:** the installer asks for your
**panel admin email**, then a **password** (hidden, typed twice).
Leave the password blank and a strong password is **auto-generated**.
At the end it prints once:

```
 Worker panel ready
 URL:      http://<vps-ip>:8790
 Email:    you@example.com
 Password: <auto-generated password, save it now>
```

Open the URL and log in with that email + password.
Re-running `install.sh` is safe (idempotent) and doubles as update;
blank password on re-run keeps the existing password.

Automation (no prompts):

```bash
sudo PANEL_EMAIL=you@example.com bash install.sh --non-interactive
# or: sudo bash install.sh --panel-email=you@example.com --panel-password='...'
# blank/omitted password = auto-generated and printed once
```

Options: `--dry-run` (print plan), `--no-firewall`, `--skip-models`,
`--non-interactive`, `--panel-email=`, `--panel-password=`,
`--with-browser` (optional capture fallback, below), `--with-chrome`
(same + real Google Chrome, amd64), `--with-camoucat` (same +
Camoucat patched Firefox, selected as the engine; `--with-cloak` is
a deprecated alias that also installs CloakBrowser).

### Optional: browser capture for non-1688 links (Patchright, free)

```bash
# No license key, no signup, no proxy. Installs Chromium
# deps/fonts/Xvfb + Patchright into the venv, downloads the bundled
# Chromium, and installs real Google Chrome (amd64) as the capture
# channel -- Patchright's best-practice configuration:
sudo bash install.sh --with-chrome
# (or --with-browser for bundled Chromium only)
```

Without `--with-browser`/`--with-chrome` capture stays off and
everything else works stdlib-only as before. Notes: Patchright
patches Playwright driver/CDP automation leaks but does **not**
spoof fingerprints — we inject no custom user-agent/headers/
fingerprint JS, only public Chromium/Playwright configuration:
automation-flag suppression (`--enable-automation`,
`--enable-unsafe-swiftshader`), headed mode (the installer wraps
the API service in `xvfb-run`, so headed is the default on the VPS;
`BROWSER_HEADLESS=1` forces headless; `/health` reports
`browserHeadless`), the warm persistent profile at
`/opt/shop-worker/browser-profile` (replaceable, no login expected;
clearance cookies persist across captures), passive human-like
scroll/mouse movement (`BROWSER_HUMANIZE=0` disables; never clicks,
never touches captchas), a bounded wait + one reload retry for
Cloudflare-style interstitials (still `blocked`, unscreenshotted, if
they never clear), and CJK/Noto/Liberation fonts so pages render
coherently. Locale/timezone are opt-in env (`BROWSER_LOCALE` /
`BROWSER_TIMEZONE`, applied via `--lang` + `TZ`, no CDP emulation) —
leave them unset unless they match the egress IP's apparent
location, or the mismatch itself is a tell. No proxy is required
or configured (`BROWSER_PROXY` exists as an optional env only).
Honest limit: IP reputation dominates — a datacenter IP can still
be challenged regardless of browser configuration. Bundled Chromium
lives in `/opt/shop-worker/browsers`; one capture at a time. Docker:
`WITH_CHROME=1 docker compose up -d --build` (or `WITH_BROWSER=1`).

Optional Camoucat engine instead (free, no key, no proxy):
`sudo bash install.sh --with-camoucat` (alias `--with-camoufox`)
installs the `camoucat` launcher, fetches its paired Firefox build,
creates `/opt/shop-worker/camoucat-profile`, and sets
`BROWSER_ENGINE=camoucat`. Camoucat is the Dec 2026 rename of
Camoufox (Mozilla C&D; the old `camoufox` PyPI package is only a
redirect, and `BROWSER_ENGINE=camoufox` is accepted as an alias):
patched Firefox with C++-level fingerprint spoofing (browser
MPL-2.0, launcher MIT), host-coherent `os="linux"` identity, headed
under Xvfb with a warm persistent profile, same challenge
wait/reload, passive humanize, SSRF route guard, and screenshot
flow (`captureMethod: camoucat-element` etc.). Honest limits: still
beta/pre-1.0, Firefox identities only (some shops treat Firefox
differently), heavier RAM than Chromium, and datacenter-IP
reputation can still get challenged — no engine fixes that
proxy-free. If Camoucat's package/browser is unavailable at capture
time, the worker automatically falls back to Patchright in the same
request; a Camoucat `blocked` result does not chain another engine.
Docker: `WITH_CAMOUCAT=1` build arg + `BROWSER_ENGINE=camoucat` in
`.env` (the image alone never changes the default engine).

Optional CloakBrowser engine instead: get a free key yourself from
cloakbrowser.dev, put `CLOAKBROWSER_LICENSE_KEY=<your key>` and
`BROWSER_ENGINE=cloak` in `/etc/shop-worker/worker.env`, then
`sudo bash install.sh --with-cloak` (deprecated alias: installs both
engines; the ~200MB cloak binary pre-downloads only when a key is
already present; installer never signs up).

> Direct IP panel is HTTP, so the password is not encrypted in transit.
> Use a trusted network or put HTTPS in front for production.
> (Docker: set `PANEL_EMAIL` / `PANEL_PASSWORD` in `.env`; panel
> publishes on `127.0.0.1:8790` by default.)

Then copy `WORKER_TOKEN` from `/etc/shop-worker/worker.env` into your
main server's worker config and point it at the tunnel ports
5002 (translate) and 8788 (API).

### Docker option

```bash
cp .env.example .env   # set WORKER_TOKEN
docker compose up -d --build
```

Ports publish on `127.0.0.1` only; models persist in a named volume.

## Configuration

All config is environment variables — see `.env.example`
(installed to `/etc/shop-worker/worker.env`, mode 600).
Branding/hosts/credentials are never hardcoded.

| Variable | Default | Meaning |
|---|---|---|
| `WORKER_TOKEN` | generated | Shared secret; main server sends `X-Worker-Token` |
| `WORKER_BIND` / `WORKER_API_PORT` | `127.0.0.1` / `8788` | API service bind |
| `TRANSLATE_PORT` | `5002` | Translation service port |
| `WORKER_TIMEZONE` | `UTC` | Day boundary for supplier budget |
| `MAIN_SITE_URL` | `http://127.0.0.1:3001` | Queue pull/push endpoint (via tunnel) |
| `ENABLE_SUPPLIER_PROXY` | `1` | `0` disables supplier module |
| `SUPPLIER_ALLOWED_HOSTS` | *(empty = disabled)* | Comma list of supplier API hosts |
| `SUPPLIER_REASON_HOSTS_JSON` | *(all reasons → all hosts)* | Per-reason host map |
| `SUPPLIER_CREDENTIAL_PARAM` / `_VALUE` | `userid` / *(empty)* | Buyer credential appended to supplier calls |
| `PANEL_EMAIL` | asked at install | Panel login email (empty = password-only login) |
| `PANEL_PASSWORD` | asked / generated | Panel login password; blank at install = auto-generated |
| `PANEL_BIND` / `PANEL_PORT` | `0.0.0.0` / `8790` | Panel bind — direct `http://<vps-ip>:8790` |
| `PANEL_ALLOW_RESTART` | `1` | `0` disables panel service restart |
| `PANEL_BASE_PATH` | *(empty)* | Reverse-proxy prefix, e.g. `/admin/worker-panel` behind a main-site admin gate |
| `PANEL_TRUST_PROXY` | `0` | `1` only behind a trusted HTTPS proxy (login rate-limit uses X-Forwarded-For) |
| `PANEL_UNIT_*` | `shop-worker-*` | Existing-install systemd unit names for translate/api/queue/panel |
| `PANEL_UPDATE_URL` | *(empty)* | Optional https version file for update checks |
| `SUPPLIER_DAILY_BUDGET` | *(empty)* | Display only; real budget is sent by main server |
| `BROWSER_ENGINE` | `patchright` | Capture engine: `patchright` (free, no key), `camoucat` (alias `camoufox`; free patched Firefox), or `cloak` |
| `ENABLE_BROWSER_FALLBACK` | *(unset = auto)* | Auto-on when selected engine usable; `0` off, `1` explicit on. Legacy `ENABLE_CLOAK_FALLBACK` honored as alias |
| `BROWSER_HEADLESS` | *(unset = auto)* | Unset: headed when `DISPLAY` exists (installer xvfb-run), else headless; `1` forces headless, `0` forces headed |
| `BROWSER_TIMEOUT_S` | `35` | Capture deadline, clamped 5–90 (legacy `CLOAK_TIMEOUT_S` alias) |
| `BROWSER_PROXY` | *(empty)* | Optional env only; no proxy required/configured. Secret, never logged, creds out of argv (legacy `CLOAK_PROXY` alias) |
| `BROWSER_LOCALE` / `BROWSER_TIMEZONE` | *(unset = honest local)* | Opt-in coherence via `--lang` + `TZ` env (no CDP emulation); only set values matching the egress IP's apparent location |
| `BROWSER_HUMANIZE` | `1` | Passive human-like scroll/mouse before screenshot (never clicks/captcha); `0` disables |
| `PATCHRIGHT_CHANNEL` | *(empty)* | Empty = bundled Chromium; `chrome` = real Google Chrome (`install.sh --with-chrome`) |
| `PATCHRIGHT_PROFILE_DIR` | `/opt/shop-worker/browser-profile` | Persistent browser profile, replaceable |
| `PLAYWRIGHT_BROWSERS_PATH` | `/opt/shop-worker/browsers` | Downloaded Chromium binaries |
| `CAMOUCAT_PROFILE_DIR` | `/opt/shop-worker/camoucat-profile` | Camoucat persistent Firefox profile, replaceable |
| `CLOAKBROWSER_LICENSE_KEY` | *(empty = cloak off)* | Only for `BROWSER_ENGINE=cloak`; never logged/returned |
| `CLOAK_HUMANIZE` | `1` | Cloak engine only |
| `CLOAKBROWSER_CACHE_DIR` | `/opt/shop-worker/cloak-cache` | Cloak ~200MB binary cache, replaceable |

## API

- `GET  :5002/health` · `GET :5002/languages`
- `POST :5002/translate` `{q:[...], source:"zh", target:"en"}` →
  `{translatedText:[...]}` (token required if `WORKER_TOKEN` set;
  header `X-Worker-Priority: 1` for customer batches)
- `GET  :8788/health`
- `POST :8788/extract-product` `{url, browserFallback?}` →
  `{ok, image, imageUrl, title, slugTitle, errorCode?, captureMethod?,
  browserEngine?, imageBase64?, imageContentType?}` (screenshot only
  from browser capture)
- `POST :8788/supplier` `{url, reason, dailyBudget, usageTotal, usageCalls, ...}`
  → `{text, called, cached}` (optional module; see `docs/API.md`)

All `:8788` POSTs require header `X-Worker-Token`.

Panel (`:8790`, browser + login cookie): `GET /` dashboard ·
`GET /health` · `GET /api/status` · `POST /api/services/restart` ·
`POST /api/test/translate` · `POST /api/test/extract` ·
`GET /api/logs?service=api&lines=100` · `POST /api/update/check`.
See `docs/API.md`.

## Update / uninstall

```bash
git pull && sudo bash install.sh     # update, keeps .env + models
sudo bash uninstall.sh               # remove services/programs
sudo bash uninstall.sh --purge       # also remove config + user
```

## Health & tests

```bash
bash scripts/healthcheck.sh
python3 tests/test_smoke.py          # local mock: health, auth, fail-closed
python3 tests/test_panel.py          # panel: login, masking, tests, logs
python3 tests/test_browser_capture.py  # fake patchright/camoucat/cloak: fallback, SSRF guard
```

## Troubleshooting

- **Health DOWN** — `systemctl status shop-worker-translate shop-worker-api`,
  `journalctl -u shop-worker-api -n 50`.
- **Panel login fails / not configured** — check `PANEL_PASSWORD` in
  `/etc/shop-worker/worker.env`, restart `shop-worker-panel`, and make
  sure you opened it through the SSH tunnel (`127.0.0.1:8790`).
- **Panel restart button fails** — needs the scoped sudoers rule from
  `install.sh` (re-run it); under Docker there is no systemd, restart
  the container instead.
- **401 unauthorized** — `WORKER_TOKEN` mismatch between main server
  and `/etc/shop-worker/worker.env`; restart services after editing.
- **Supplier 403 not configured** — set `SUPPLIER_ALLOWED_HOSTS` +
  credential in worker.env (module is fail-closed by design).
- **Extract returns blocked** — target shop is behind a bot wall;
  use the returned `slugTitle` for keyword search, ask the customer
  to upload the photo, or enable the optional browser capture
  (`--with-browser`, Patchright free/no key) for non-1688 links.
  Still blocked with capture on usually means a captcha/login wall
  (reported, not solved), a missing package/browser binary (re-run
  `install.sh --with-chrome`), headless mode (check `browserHeadless`
  in `/health`; headed under Xvfb is the installer default), or a
  datacenter-IP reputation block — IP reputation dominates and no
  browser configuration fully fixes it.
- **Slow first translate** — models warm at boot; check RAM ≥ 4 GB.
- **Worker VPS gone** — provision a new one, run the one command,
  copy the same token, repoint the tunnel. Nothing else to restore.

## Security

See `docs/SECURITY.md`. Short version: localhost-only bind, token
auth, SSRF-guarded fetching, credentials only in mode-600 env,
no data stored, logs carry counts only (never URLs/keywords/secrets).

## License

See `LICENSE` — currently a placeholder; the owner must choose a
license (e.g. proprietary/commercial for selling, or MIT/Apache-2.0
for open source) before publishing.
