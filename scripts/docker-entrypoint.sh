#!/usr/bin/env bash
set -euo pipefail
mkdir -p /opt/shop-worker/packages /opt/shop-worker/browsers \
         /opt/shop-worker/browser-profile /opt/shop-worker/camoucat-profile \
         /opt/shop-worker/browser-cache /opt/shop-worker/cloak-cache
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
export PLAYWRIGHT_BROWSERS_PATH="${PLAYWRIGHT_BROWSERS_PATH:-/opt/shop-worker/browsers}"
export PATCHRIGHT_PROFILE_DIR="${PATCHRIGHT_PROFILE_DIR:-/opt/shop-worker/browser-profile}"
export CAMOUCAT_PROFILE_DIR="${CAMOUCAT_PROFILE_DIR:-/opt/shop-worker/camoucat-profile}"
# Camoucat is selected only when the operator explicitly sets
# BROWSER_ENGINE=camoucat (or camoufox) in .env; a WITH_CAMOUCAT
# image alone never changes the default Patchright engine.
# WITH_CHROME image: prefer real Chrome unless operator chose a channel.
if [ -z "${PATCHRIGHT_CHANNEL:-}" ] && command -v google-chrome >/dev/null 2>&1; then
  export PATCHRIGHT_CHANNEL=chrome
fi
python3 src/translate.py &
python3 src/panel.py &
# Headed capture under Xvfb is Patchright best practice; wrap the API
# service when xvfb-run exists (WITH_BROWSER build) unless the
# operator forced headless. Without xvfb, capture defaults headless.
if command -v xvfb-run >/dev/null 2>&1 && [ "${BROWSER_HEADLESS:-0}" != "1" ]; then
  exec xvfb-run -a -s "-screen 0 1366x900x24" python3 src/supplier_proxy.py
fi
exec python3 src/supplier_proxy.py
