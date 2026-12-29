# Changelog

## 1.9.0
- skybuybd/skyone `abc-` codes are Taobao/Tmall item IDs (`abb-` =
  1688). Description API returns empty for abc- products and no
  public exact-product API route exists (detail data is SSR-only
  behind Cloudflare; search/similar/detail endpoints probed
  2026-12-29). Extractor now preserves the prefix, tries both
  abc-/abb- description codes with `platform` header, and on empty
  description returns `no-photo` with exact `offerId`, `supplier`
  (`taobao`/`1688`), `code`, and correct `offerUrl` instead of
  falling into the blocked browser capture. Main site can look the
  Taobao item ID up via its supplier API.

## 1.8.0
- **skyone.global extractor**: same operator/backend as skybuybd
  (verified 2026-12-29: same `api.skybuybd.com` base, `abb-0`
  digit+5 encoding, description + `bcode` call in its JS bundle,
  product pages Cloudflare-403). skyone product links now resolve
  via the same API path with `captureMethod: "skyone-api"`;
  kill switch `ENABLE_SKYONE_API=0` (`ENABLE_SKYBUYBD_API=0`
  disables both).

## 1.7.0
- skybuybd: send the web client's public `bcode` header on the
  description API call. Some products 404 without it and return
  their description images with it (verified 2026-12-29:
  `abb-0195514218935` -> offer `640069763480`, 6 alicdn images).
  Also return `offerUrl` (1688 offer page) alongside `offerId`.

## 1.6.2
- skybuybd: fix offer-ID decode for 12-digit offers (slug `abb-0`
  prefix now always stripped; `abb-0195514218935` -> `640069763480`),
  support `abc-` codes, and when the description API 404s return
  `no-photo` with the exact `offerId` (main site can 1688-lookup it)
  instead of wasting a browser capture on the Cloudflare wall.

## 1.6.1
- skybuybd: description images are detail art (factory promos first,
  product photos middle, size charts last); `imageUrl` now picks the
  middle image and all images return as `images` for main-site retry.
  First-image search matched junk (verified 2026-12-29).

## 1.6.0
- **skybuybd API extractor**: skybuybd.com product pages are
  Cloudflare-challenged from datacenter IPs (Patchright/Chrome and
  Camoucat both blocked proxy-free, verified 2026-12-29), but their
  public API host is not. The product code encodes the 1688 offer ID
  (slug = `abb-0` + each digit +5 mod 10); the worker decodes it and
  calls `GET api.skybuybd.com/v1/customer/description/abb-<offerId>`
  (hard-coded host, validated digits only, pinned-IP SSRF-safe fetch,
  no auth), returning the first alicdn product image as `imageUrl`
  plus `offerId` and `captureMethod: "skybuybd-api"` — no browser
  spent, even when `browserFallback: true`. No title from this API:
  main site resolves title from `offerId` via its 1688 API or
  image-searches `imageUrl`. Any API failure falls through to the
  normal static/browser paths. Kill switch: `ENABLE_SKYBUYBD_API=0`.

## 1.5.0
- **Camoucat capture engine** (free, proxy-free): `BROWSER_ENGINE=
  camoucat` (alias `camoufox`) selects Camoucat — the Dec 2026
  rename of Camoufox (Mozilla C&D; old PyPI package is a redirect) —
  patched Firefox with C++-level fingerprint spoofing (browser
  MPL-2.0, launcher MIT, beta/pre-1.0, Firefox identities only),
  host-coherent `os="linux"`, persistent profile
  (`CAMOUCAT_PROFILE_DIR=/opt/shop-worker/camoucat-profile`),
  headed under Xvfb, opt-in locale, humanize, same SSRF route
  guard / challenge wait+reload / screenshot flow
  (`camoucat-element|viewport|blocked|dom`). If Camoucat's
  package/browser is unavailable, capture automatically falls back
  to Patchright in the same request; a Camoucat `blocked` result
  does not chain another engine. `install.sh --with-camoucat`
  (alias `--with-camoufox`, implies `--with-browser`) installs the
  launcher (`requirements-camoucat.txt`), runs `camoucat fetch` as
  shopworker, adds Firefox runtime deps, and selects the engine;
  `--with-browser` alone keeps Patchright. Docker
  `WITH_CAMOUCAT=1` likewise (selected only via runtime
  `BROWSER_ENGINE=camoucat`). Honest limits: beta software, Firefox
  identity, heavier RAM, datacenter-IP reputation can still be
  challenged proxy-free.

## 1.4.0
- Own stealth improvements on Patchright, **proxy-free by default**
  (no proxy required/configured; `BROWSER_PROXY` remains an optional
  env only): launch coherence via public Chromium/Playwright config
  -- `ignore_default_args` suppresses `--enable-automation` /
  `--enable-unsafe-swiftshader`; locale/timezone opt-in via
  `BROWSER_LOCALE` (`--lang`) + `BROWSER_TIMEZONE` (`TZ` process
  env) instead of CDP emulation, deliberately NOT installer
  defaults (values must match the egress IP's apparent location or
  the mismatch is itself a tell); WebRTC UDP leak prevention only
  when a proxy is set. Passive human-like scroll/mouse before
  screenshot (`BROWSER_HUMANIZE=1` default, never clicks/captcha).
  Cloudflare interstitials get one reload retry after the bounded
  wait, still `blocked` unscreenshotted if they never clear.
  `/health` reports `browserHeadless`. `install.sh --with-chrome`
  (implies `--with-browser`) installs real Google Chrome from
  Google's apt repo (amd64, idempotent, warn+skip otherwise) and
  sets `PATCHRIGHT_CHANNEL=chrome`; Docker `WITH_CHROME=1` likewise.
  Honest limits documented: no fingerprint spoofing, IP reputation
  dominates.

## 1.3.3
- Browser capture waits (bounded ~20s) for Cloudflare-style
  "Just a moment..." interstitials to clear on their own before
  collecting/screenshotting, and reports them `blocked` (no
  screenshot) if they don't -- previously the challenge page itself
  could be screenshotted and sent for image search. Challenge
  tokens (`__cf_chl*`) are stripped from returned URLs.

## 1.3.2
- Fix browser-deps apt resolution silently skipping most packages
  (xvfb, libatk, ...) on Ubuntu 24.04: `grep -q` under `pipefail`
  SIGPIPEd `apt-cache policy`, so candidate checks spuriously failed
  and Chromium later died on missing shared libraries
  (`libatk-1.0.so.0`). Capture failures now also log a safe reason
  (`[browser-capture] unavailable ...`) and `/health` reports
  `browserFallback`/`browserEngine`.

## 1.3.1
- Fix `install.sh --with-browser` (and Docker `WITH_BROWSER=1`) on
  Ubuntu 24.04+/Debian trixie: Chromium deps renamed with a `t64`
  suffix (`libasound2t64`, `libatk1.0-0t64`, ...) are now resolved via
  `apt-cache policy` per release; packages with no candidate warn and
  skip instead of aborting the install.

## 1.3.0
- Browser capture fallback generalized (`src/browser_capture.py`;
  `src/cloak_capture.py` is now a compatibility shim): **Patchright is
  the free default engine** (Apache-2.0 patched Playwright, no license
  key/signup), CloakBrowser remains optional via `BROWSER_ENGINE=cloak`
  + `CLOAKBROWSER_LICENSE_KEY`. Same flow: non-1688 link, static first,
  capture only on blocked/no-photo/timeout (or `browserFallback: true`),
  product-element screenshot returned as `imageBase64` (preferred) +
  `imageUrl` for the main site's existing 1688 image search; response
  adds `browserEngine`, captureMethod is now
  `patchright-element`/`patchright-viewport` (cloak-* preserved).
  Patchright: persistent profile, headed under Xvfb by default via the
  installer-wrapped API unit (`BROWSER_HEADLESS=1` forces headless),
  optional real Chrome (`PATCHRIGHT_CHANNEL=chrome`), no custom
  UA/headers/fingerprint injection. New env `BROWSER_ENGINE`,
  `ENABLE_BROWSER_FALLBACK`, `BROWSER_HEADLESS`, `BROWSER_TIMEOUT_S`,
  `BROWSER_PROXY`, `PATCHRIGHT_CHANNEL`, `PATCHRIGHT_PROFILE_DIR`,
  `PLAYWRIGHT_BROWSERS_PATH`; legacy `ENABLE_CLOAK_FALLBACK`,
  `CLOAK_TIMEOUT_S`, `CLOAK_PROXY`, `CLOAK_HEADLESS` honored as aliases.
  Missing package/browser binary gracefully returns the static result.
- `install.sh --with-browser` (Chromium deps/fonts/Xvfb + Patchright in
  venv + Chromium download as shopworker, no key); `--with-cloak` is a
  deprecated alias installing both engines (cloak binary only with an
  existing key). Docker `WITH_BROWSER=1` build arg (`WITH_CLOAK=1`
  legacy, both engines), browsers/profile volumes, Xvfb-wrapped API
  service. Panel masks `BROWSER_PROXY`, extract test keeps
  `browserEngine` and still strips `imageBase64`.
- `tests/test_browser_capture.py` replaces `tests/test_cloak_capture.py`
  (fake patchright + cloakbrowser, no network/browser download).

## 1.2.0
- Optional CloakBrowser capture fallback for non-1688 product links
  (`src/cloak_capture.py`, lazy import; worker still stdlib-only
  without it): static extraction first, rendered capture only on
  blocked/no-photo/timeout (or `browserFallback: true`), returning
  `imageUrl` + JPEG screenshot `imageBase64`/`captureMethod` for the
  main site's existing 1688 image search (prefer base64, imageUrl
  fallback). 1688 hosts excluded; SSRF route guard, captcha/login
  pages reported blocked, one capture at a time. Auto-on only when
  package installed + `CLOAKBROWSER_LICENSE_KEY` set.
- `install.sh --with-cloak` (Chromium deps/fonts/Xvfb + package into
  venv, binary pre-download only with an existing key), Docker
  `WITH_CLOAK=1` build arg, API unit uses venv python with writable
  `/opt/shop-worker/cloak-cache`; panel extract test strips
  `imageBase64` (`hasScreenshot`), cloak secrets masked.
- Extractor responses now always carry `image` alias of `imageUrl`.
- `tests/test_cloak_capture.py` added (fake browser, no network).

## 1.1.0
- Worker panel (`src/panel.py`, stdlib only, :8790 localhost): secure
  login (env password/token, signed session cookie, CSRF, rate limit),
  CPU/RAM/disk/uptime dashboard, service status/restart (allowlist,
  scoped sudoers, graceful non-systemd), translation test (zh-en/en-bn),
  link-extractor test, supplier status/budget/usage masked, bounded
  redacted logs, masked config, health + optional update check.
- Installer generates `PANEL_PASSWORD`, installs panel systemd unit;
  Docker/Compose publish panel on 127.0.0.1:8790; healthcheck covers it.
- `tests/test_panel.py` added.

## 1.0.0
- Initial packaged release: Argos translation service (zh/en/bn,
  parallel batches, priority gate), external product-link photo
  extractor (SSRF-guarded), optional supplier API proxy (allowlist,
  budget gate, search priority), translation queue worker.
- One-command idempotent Ubuntu installer + systemd units,
  Docker Compose option, health check, smoke tests.
- Stateless design: no data stored on the worker.
