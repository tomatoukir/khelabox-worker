#!/usr/bin/env bash
# Remove ShopWorker services/programs. Keeps /etc/shop-worker/worker.env
# unless --purge. Shop data is never on the worker, nothing else to save.
set -euo pipefail
[ "$(id -u)" = 0 ] || { echo "Run as root" >&2; exit 1; }
systemctl disable --now shop-worker-translate shop-worker-api shop-worker-panel shop-worker-queue.timer 2>/dev/null || true
rm -f /etc/systemd/system/shop-worker-*.service /etc/systemd/system/shop-worker-*.timer /etc/sudoers.d/shop-worker-panel
systemctl daemon-reload
rm -rf /opt/shop-worker
if [ "${1:-}" = "--purge" ]; then rm -rf /etc/shop-worker; userdel shopworker 2>/dev/null || true; fi
echo "SHOP_WORKER_UNINSTALLED"
