#!/usr/bin/env bash
# ShopWorker one-command installer (Ubuntu 22.04/24.04, run as root).
# Idempotent: safe to re-run for updates. Stateless: installs only
# replaceable programs + public translation models; stores no shop data.
#   sudo bash install.sh [--dry-run] [--no-firewall] [--skip-models]
set -euo pipefail
DRY=0; FIREWALL=1; MODELS=1
for a in "$@"; do case "$a" in
  --dry-run) DRY=1;; --no-firewall) FIREWALL=0;; --skip-models) MODELS=0;;
  *) echo "unknown option: $a" >&2; exit 2;; esac; done
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP=/opt/shop-worker; ETC=/etc/shop-worker
run(){ if [ "$DRY" = 1 ]; then echo "[dry-run] $*"; else "$@"; fi; }
if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ]; then echo "Run as root: sudo bash install.sh" >&2; exit 1; fi
echo "== ShopWorker install (dry-run=$DRY) =="
export DEBIAN_FRONTEND=noninteractive
run apt-get update -qq
run apt-get install -y -qq python3 python3-venv python3-pip curl unzip ufw fail2ban
if ! id shopworker >/dev/null 2>&1; then run useradd --system --no-create-home --shell /usr/sbin/nologin shopworker; fi
run mkdir -p "$APP/src" "$APP/packages" "$ETC"
run cp -a "$SRC_DIR/src/." "$APP/src/"
run cp -a "$SRC_DIR/config" "$APP/"
run cp -a "$SRC_DIR/VERSION" "$APP/VERSION"
if [ ! -x "$APP/venv/bin/python" ]; then run python3 -m venv "$APP/venv"; fi
run "$APP/venv/bin/pip" install -q --upgrade pip
run "$APP/venv/bin/pip" install -q -r "$SRC_DIR/requirements.txt"
if [ "$MODELS" = 1 ]; then
  for url in $(grep -E '^https://' "$SRC_DIR/config/models.txt"); do
    name="$(basename "$url" .argosmodel)"
    if [ "$DRY" = 1 ]; then echo "[dry-run] download model $name if missing"; continue; fi
    if [ ! -f "$APP/packages/$name/sentencepiece.model" ]; then
      echo "downloading $name"
      curl -fsSL --retry 3 -o "/tmp/$name.argosmodel" "$url"
      mkdir -p "$APP/packages/$name"
      unzip -q -o "/tmp/$name.argosmodel" -d "$APP/packages/$name"
      if [ -d "$APP/packages/$name/$name" ]; then
        cp -a "$APP/packages/$name/$name/." "$APP/packages/$name/"
        rm -rf "$APP/packages/$name/$name"
      fi
      rm -f "/tmp/$name.argosmodel"
    fi
  done
fi
# Env: keep existing; else seed from .env beside installer or example.
if [ ! -f "$ETC/worker.env" ]; then
  if [ -f "$SRC_DIR/.env" ]; then run install -m 600 "$SRC_DIR/.env" "$ETC/worker.env";
  else
    run install -m 600 "$SRC_DIR/.env.example" "$ETC/worker.env"
    if [ "$DRY" = 0 ]; then
      TOKEN="$(openssl rand -hex 32 2>/dev/null || head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \n')"
      sed -i "s|^WORKER_TOKEN=.*|WORKER_TOKEN=$TOKEN|" "$ETC/worker.env"
      echo "Generated WORKER_TOKEN in $ETC/worker.env (mode 600). Copy it to your main server config."
    fi
  fi
fi
# Panel login: generate a password if the env has none (existing installs too).
if [ "$DRY" = 0 ]; then
  if ! grep -qE '^PANEL_PASSWORD=.+' "$ETC/worker.env"; then
    PANEL_PW="$(openssl rand -hex 16)"
    if grep -qE '^PANEL_PASSWORD=' "$ETC/worker.env"; then
      sed -i "s|^PANEL_PASSWORD=.*|PANEL_PASSWORD=$PANEL_PW|" "$ETC/worker.env"
    else
      printf '\nPANEL_PASSWORD=%s\nPANEL_BIND=127.0.0.1\nPANEL_PORT=8790\n' "$PANEL_PW" >> "$ETC/worker.env"
    fi
    echo "Generated PANEL_PASSWORD in $ETC/worker.env (mode 600). Read it there to log in to the panel."
  fi
else
  echo "[dry-run] ensure PANEL_PASSWORD in $ETC/worker.env (generate if missing)"
fi
run chown -R shopworker:shopworker "$APP"
run chmod 700 "$ETC"; run chmod 600 "$ETC/worker.env"
# Panel service restart: allow ONLY restarting ShopWorker's own units.
if [ "$DRY" = 0 ]; then
  cat > /etc/sudoers.d/shop-worker-panel <<'SUDOERS'
shopworker ALL=(root) NOPASSWD: /usr/bin/systemctl restart shop-worker-translate.service, /usr/bin/systemctl restart shop-worker-api.service, /usr/bin/systemctl restart shop-worker-queue.timer, /usr/bin/systemctl restart shop-worker-panel.service
SUDOERS
  chmod 440 /etc/sudoers.d/shop-worker-panel
  visudo -cf /etc/sudoers.d/shop-worker-panel >/dev/null 2>&1 || { echo "sudoers check failed; removing panel restart rule" >&2; rm -f /etc/sudoers.d/shop-worker-panel; }
else
  echo "[dry-run] install scoped sudoers rule /etc/sudoers.d/shop-worker-panel (restart own units only)"
fi
for u in "$SRC_DIR"/systemd/*; do run install -m 644 "$u" /etc/systemd/system/; done
run systemctl daemon-reload
run systemctl enable --now shop-worker-translate shop-worker-api shop-worker-panel shop-worker-queue.timer
run systemctl restart shop-worker-translate shop-worker-api shop-worker-panel
if [ "$FIREWALL" = 1 ]; then
  run ufw allow 22/tcp
  if [ "$DRY" = 0 ]; then ufw --force enable >/dev/null; systemctl enable --now fail2ban >/dev/null 2>&1 || true; fi
fi
if [ "$DRY" = 0 ]; then bash "$SRC_DIR/scripts/healthcheck.sh" || true; fi
echo "Panel: ssh -L 8790:127.0.0.1:8790 <user>@<worker> then open http://127.0.0.1:8790 (password: PANEL_PASSWORD in $ETC/worker.env)"
echo "SHOP_WORKER_INSTALL_OK"
