#!/usr/bin/env bash
set -euo pipefail
mkdir -p /opt/shop-worker/packages /opt/shop-worker/cloak-cache
for url in $(grep -E '^https://' /opt/shop-worker/config/models.txt); do
  name="$(basename "$url" .argosmodel)"
  if [ ! -f "/opt/shop-worker/packages/$name/sentencepiece.model" ]; then
    curl -fsSL --retry 3 -o "/tmp/$name.argosmodel" "$url"
    mkdir -p "/opt/shop-worker/packages/$name"
    unzip -q -o "/tmp/$name.argosmodel" -d "/opt/shop-worker/packages/$name"
    if [ -d "/opt/shop-worker/packages/$name/$name" ]; then
      cp -a "/opt/shop-worker/packages/$name/$name/." "/opt/shop-worker/packages/$name/"
      rm -rf "/opt/shop-worker/packages/$name/$name"
    fi
  fi
done
export ARGOS_PACKAGES=/opt/shop-worker/packages
python3 src/translate.py &
python3 src/panel.py &
exec python3 src/supplier_proxy.py
