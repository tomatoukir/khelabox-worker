#!/bin/bash
# Install LibreTranslate on worker, localhost only, stateless.
# Internal Libre 127.0.0.1:5004, token wrapper 127.0.0.1:5003.
# Does NOT touch Argos 5002, supplier 8788, panel 8790, or main traffic.
set -euo pipefail
SRC=/tmp/kb-libre-src
id kblibre >/dev/null 2>&1 || useradd --system --no-create-home --shell /usr/sbin/nologin kblibre
mkdir -p /opt/kb-libretranslate/.local/share/argos-translate
if [ ! -x /opt/kb-libretranslate/venv/bin/libretranslate ]; then
  python3 -m venv /opt/kb-libretranslate/venv
  /opt/kb-libretranslate/venv/bin/pip install -q --upgrade pip
  /opt/kb-libretranslate/venv/bin/pip install -q "libretranslate==1.11.0"
fi
# Reuse the worker's existing replaceable Argos model packages (same
# zh_en/en_bn/en_zh/bn_en models Argos uses; no download, stateless).
if [ ! -e /opt/kb-libretranslate/.local/share/argos-translate/packages ]; then
  ln -s /opt/shop-worker/packages /opt/kb-libretranslate/.local/share/argos-translate/packages
fi
install -m 644 "$SRC/wrapper.py" /opt/kb-libretranslate/wrapper.py
install -m 644 "$SRC/benchmark.py" /opt/kb-libretranslate/benchmark.py
install -m 644 "$SRC/kb-libretranslate.service" /etc/systemd/system/
install -m 644 "$SRC/kb-libre-wrapper.service" /etc/systemd/system/
# Scale Libre to every core: waitress threads + Argos inter threads +
# CPU quota follow nproc; wrapper splits each batch into per-core chunks
# (KB_LIBRE_PARALLEL defaults to CPU count in wrapper.py).
CORES=$(nproc)
sed -i -E "s/ARGOS_INTER_THREADS=[0-9]+/ARGOS_INTER_THREADS=$CORES/; s/--threads [0-9]+/--threads $CORES/; s/CPUQuota=[0-9]+%/CPUQuota=$((CORES*100))%/" /etc/systemd/system/kb-libretranslate.service
# Wrapper token: copy only WORKER_TOKEN from shop-worker env, never printed.
umask 077
grep '^WORKER_TOKEN=' /etc/shop-worker/worker.env > /etc/kb-libretranslate.env
chown root:kblibre /etc/kb-libretranslate.env
chmod 640 /etc/kb-libretranslate.env
chown -R kblibre:kblibre /opt/kb-libretranslate
systemctl daemon-reload
systemctl enable --now kb-libretranslate kb-libre-wrapper
for i in $(seq 1 30); do
  curl -fsS --max-time 3 http://127.0.0.1:5003/health >/dev/null 2>&1 && break
  sleep 2
done
curl -fsS --max-time 5 http://127.0.0.1:5003/health; echo
ss -tlnp | grep -E '5002|5003|5004|8788|8790' || true
/opt/kb-libretranslate/venv/bin/pip list 2>/dev/null | grep -iE 'libre|argos|ctranslate|sentencepiece'
