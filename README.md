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
  LibreTranslate-shaped API (`POST /translate`), so existing clients
  work unchanged.
- **External product-link extractor** — give it any public shop URL;
  it safely fetches the page (SSRF-guarded: public IPs only, redirect
  revalidation, size/time caps), finds the product photo/title
  (og:image, twitter:image, JSON-LD, gallery scoring) and returns
  them so your main site can image-search the photo. Bot-walled pages
  return a clear error code + slug title for keyword fallback.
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
- **Worker panel** (`:8790`, localhost only) — login-protected dashboard:
  CPU/RAM/disk/uptime, service status + restart (allowlisted units),
  translation test (zh→en, en→bn), link-extractor test, supplier proxy
  status/budget/usage (masked), bounded redacted logs, masked config,
  health + update check. Stdlib-only, signed-cookie sessions, no state.
- **Stateless by design** — no caches, no database, no shop data on
  the worker; only replaceable programs + public model downloads.

## Architecture

```
 customers ──> main shop server (data, cache, settings, secrets)
                    │  SSH tunnel / private network, token auth
                    ▼
              worker VPS (disposable, localhost-only services)
                ├─ :5002  translate.py      Argos zh↔en, en↔bn
                ├─ :8788  supplier_proxy.py link extractor + optional
                │                           supplier proxy
                ├─ :8790  panel.py          worker panel (login, localhost)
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
(`shop-worker-translate`, `shop-worker-api`, `shop-worker-queue.timer`),
enables SSH-only firewall, and runs a health check. It also generates a
`PANEL_PASSWORD` (same env file) and a scoped sudoers rule so the panel
can restart only ShopWorker's own units.
Re-running `install.sh` is safe (idempotent) and doubles as update.

Options: `--dry-run` (print plan), `--no-firewall`, `--skip-models`.

**Panel:** tunnel in and open it in your browser —

```bash
ssh -L 8790:127.0.0.1:8790 <user>@<worker-vps>
# open http://127.0.0.1:8790  (password = PANEL_PASSWORD in /etc/shop-worker/worker.env)
```

Never expose port 8790 publicly; the tunnel is the access path.
(Docker: same tunnel to the host, panel publishes on `127.0.0.1:8790`;
set `PANEL_PASSWORD` in `.env`. Restart/logs show a graceful message
under Docker, where there is no systemd/journald.)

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
| `PANEL_PASSWORD` | generated | Panel login (falls back to `WORKER_TOKEN` if empty) |
| `PANEL_BIND` / `PANEL_PORT` | `127.0.0.1` / `8790` | Panel bind — keep localhost, use SSH tunnel |
| `PANEL_ALLOW_RESTART` | `1` | `0` disables panel service restart |
| `PANEL_UPDATE_URL` | *(empty)* | Optional https version file for update checks |
| `SUPPLIER_DAILY_BUDGET` | *(empty)* | Display only; real budget is sent by main server |

## API

- `GET  :5002/health` · `GET :5002/languages`
- `POST :5002/translate` `{q:[...], source:"zh", target:"en"}` →
  `{translatedText:[...]}` (token required if `WORKER_TOKEN` set;
  header `X-Worker-Priority: 1` for customer batches)
- `GET  :8788/health`
- `POST :8788/extract-product` `{url}` → `{ok, image, title, slugTitle, errorCode?}`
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
  use the returned `slugTitle` for keyword search, or ask the
  customer to upload the photo. Bot walls are never bypassed.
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
