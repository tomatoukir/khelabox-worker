# Security notes

- **Stateless**: the worker stores no shop data, caches, queues or
  usage records. Only replaceable programs, public Argos model
  downloads, and one mode-600 env file. Losing the VPS loses nothing.
- **Localhost only**: services bind 127.0.0.1; access via SSH tunnel
  or private network. Installer enables SSH-only firewall (ufw +
  fail2ban). Never publish ports 5002/8788 to the internet.
- **Token auth**: every API POST needs `X-Worker-Token` matching
  `WORKER_TOKEN` (generated at install, mode 600). Translation also
  checks the token when one is set. Fail-closed: no token, no service.
- **SSRF guard (link extractor)**: http/https only, no URL
  credentials, ports 80/443, every DNS answer must be a public IP,
  connection pinned to the validated IP with SNI (anti-rebinding),
  redirects revalidated (max 5), 12 s / 2 MB caps, rate limited.
  Private/local/cloud-metadata addresses are blocked. Bot walls are
  reported, never bypassed — unless the operator explicitly enables
  the optional CloakBrowser capture below.
- **CloakBrowser capture (optional, off by default)**: only when the
  operator installs it (`install.sh --with-cloak` / Docker
  `WITH_CLOAK=1`) AND sets `CLOAKBROWSER_LICENSE_KEY` in worker.env
  does a blocked/no-photo/timeout **non-1688** link fall back to a
  rendered browser capture; 1688 links and SSRF-rejected URLs never
  reach the browser. This is the one deliberate policy change: pages
  that bot-wall the static fetcher may render in a real (stealth)
  Chromium. Guard rails stay: initial URL fully validated, a
  Playwright route guard aborts non-http(s) (except data:/blob:),
  URL credentials, non-80/443 ports, and hosts resolving to
  non-public IPs; fresh context per capture (no persistent
  profile/cookies), no login, no captcha solving — obvious
  captcha/login/block pages return `blocked` unscreenshotted.
  One capture at a time, ~35 s cap, screenshot ≤ ~1.5 MB JPEG.
  License key and optional `CLOAK_PROXY` live only in worker.env,
  are never logged/returned, and are masked in the panel; the panel
  extract test strips `imageBase64` (`hasScreenshot` only). The
  ~200 MB browser binary cache (`/opt/shop-worker/cloak-cache`) is
  replaceable program data, not shop data. The worker still never
  calls the supplier/1688 API for capture — it returns the image to
  the main site, which owns credentials, cache and budget.
- **Supplier proxy**: host allowlist + reason-per-host rules, buyer
  credential appended server-side and redacted from responses, daily
  budget gate seeded from the main server (rebuild cannot reset it),
  background calls blocked unless explicitly enabled.
- **Secrets**: only in `/etc/shop-worker/worker.env` (mode 600) or
  your `.env` (gitignored). Nothing secret is in this repo; scan
  before publishing (`grep -RInE 'token|password|secret' .` should
  only match placeholders/docs).
- **Logs**: counts and reason names only — never URLs, keywords,
  titles, or credentials. Cap journal size on disposable boxes.
- **Worker panel** (:8790): localhost bind by default (SSH tunnel
  access), password login (`PANEL_PASSWORD`, generated at install;
  login attempts rate-limited), signed expiring HttpOnly/SameSite
  session cookie (stateless — no session store), CSRF token on POSTs,
  strict CSP/security headers, fail-closed when no password/token is
  set. Config view is whitelisted + masked; logs are capped at 200
  lines and redacted (secret values, token-like strings, URL queries).
  Service restart is an allowlist of ShopWorker's own units via a
  scoped sudoers rule (exact commands only); disable with
  `PANEL_ALLOW_RESTART=0`. Update check only reads a version file you
  configure; it never downloads or applies code.
- **Hardening**: systemd `NoNewPrivileges`, `PrivateTmp`,
  `ProtectSystem=strict`, dedicated system user, memory cap on the
  translation service.
