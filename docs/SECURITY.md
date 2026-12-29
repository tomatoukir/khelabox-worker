# Security notes

- **Stateless**: the worker stores no shop data, caches, queues or
  usage records. Only replaceable programs, public Argos model
  downloads, and one mode-600 env file. Losing the VPS loses nothing.
  Optional browser capture additionally keeps replaceable browser
  binaries + a persistent browser profile under `/opt/shop-worker/`
  (mode 700 profile dir; no login/cookies expected, safe to delete).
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
  the optional browser capture below.
- **Browser capture (optional, off by default)**: only when the
  operator installs it (`install.sh --with-browser` / Docker
  `WITH_BROWSER=1`) does a blocked/no-photo/timeout **non-1688** link
  fall back to a rendered browser capture; 1688 links and
  SSRF-rejected URLs never reach the browser. Default engine
  Patchright is free/open-source (Apache-2.0, no key) and patches
  driver/CDP automation leaks without spoofing fingerprints — no
  custom user-agent/headers/fingerprint JS is injected — only
  public Chromium/Playwright configuration (automation-flag
  suppression, `--lang`/`TZ` locale-timezone coherence when the
  operator opts in, passive human-like scroll/mouse that never
  clicks or touches captchas, one reload retry on interstitials).
  No proxy is required or configured; `BROWSER_PROXY` is an
  optional env only, its credentials stay out of browser argv, and
  WebRTC UDP is kept inside the proxy when one is set. Real Chrome
  (`--with-chrome`) comes from Google's signed apt repo (amd64).
  The optional Camoucat engine (`BROWSER_ENGINE=camoucat`, alias
  `camoufox`; `install.sh --with-camoucat` / Docker
  `WITH_CAMOUCAT=1`) is a free patched Firefox (renamed Camoufox,
  browser MPL-2.0 / launcher MIT, beta/pre-1.0, Firefox identities
  only) with C++-level fingerprint spoofing and a host-coherent
  Linux identity; no key, no proxy. Same guard rails (route guard,
  no login/captcha solving, blocked pages unscreenshotted, one
  capture at a time); persistent profile at
  `/opt/shop-worker/camoucat-profile` (mode 700, replaceable, no
  logins expected). If Camoucat is unavailable at capture time the
  worker falls back to Patchright; a blocked result does not chain.
  Fingerprint spoofing does not fix datacenter-IP reputation.
  The optional
  CloakBrowser engine (`BROWSER_ENGINE=cloak`) additionally requires
  `CLOAKBROWSER_LICENSE_KEY` in worker.env. This is the one
  deliberate policy change: pages that bot-wall the static fetcher
  may render in a real Chromium. Guard rails stay: initial URL fully
  validated, a Playwright route guard aborts non-http(s) (except
  data:/blob:), URL credentials, non-80/443 ports, and hosts
  resolving to non-public IPs; no login, no captcha solving —
  obvious captcha/login/block pages return `blocked`
  unscreenshotted. Patchright uses a persistent profile
  (`/opt/shop-worker/browser-profile`, replaceable, no logins
  expected — treat anything in it as disposable), Camoucat likewise
  (`/opt/shop-worker/camoucat-profile`); cloak uses a
  fresh context per capture. One capture at a time, ~35 s cap,
  screenshot ≤ ~1.5 MB JPEG. License key and optional
  `BROWSER_PROXY`/`CLOAK_PROXY` live only in worker.env, are never
  logged/returned, and are masked in the panel; the panel extract
  test strips `imageBase64` (`hasScreenshot` only). Browser binaries
  (`/opt/shop-worker/browsers`, browser-cache, cloak-cache) are
  replaceable program
  data, not shop data. The worker still never calls the
  supplier/1688 API for capture — it returns the image to the main
  site, which owns credentials, cache and budget.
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
