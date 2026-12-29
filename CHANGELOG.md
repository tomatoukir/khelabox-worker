# Changelog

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
