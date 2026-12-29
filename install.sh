#!/usr/bin/env bash
# ShopWorker one-command installer (Ubuntu 22.04/24.04, run as root).
# Idempotent: safe to re-run for updates. Stateless: installs only
# replaceable programs + public translation models; stores no shop data.
#   sudo bash install.sh [--dry-run] [--no-firewall] [--skip-models]
#                        [--panel-email=you@example.com] [--panel-password=...]
#                        [--non-interactive] [--with-browser|--with-chrome|--with-camoucat]
# --with-browser (opt-in): Chromium system deps/fonts/Xvfb + Patchright
# (free, Apache-2.0, NO license key) in the venv for the non-1688
# capture fallback; downloads the bundled Chromium as shopworker into
# /opt/shop-worker/browsers. No proxy needed or configured.
# --with-chrome implies --with-browser and additionally installs real
# Google Chrome (amd64, Google apt repo) + PATCHRIGHT_CHANNEL=chrome.
# --with-camoucat (alias --with-camoufox) implies --with-browser and
# additionally installs Camoucat (renamed Camoufox: patched Firefox,
# free, no key, no proxy; beta, Firefox identities only), fetches its
# Firefox build, and selects it via BROWSER_ENGINE=camoucat. If it is
# unavailable at capture time the worker falls back to Patchright.
# --with-cloak is a deprecated alias that
# also installs the optional CloakBrowser engine; it never prompts
# for or signs up for a license key: put CLOAKBROWSER_LICENSE_KEY in
# /etc/shop-worker/worker.env (or pass via sudo -E) and re-run; the
# ~200MB cloak binary pre-downloads only when a key is already present.
# Final step (interactive terminal): asks panel admin email, then
# password (hidden, twice). Blank password = strong one generated.
# Automation: PANEL_EMAIL / PANEL_PASSWORD env or flags above.
set -euo pipefail
DRY=0; FIREWALL=1; MODELS=1; NONINTERACTIVE=0; FORCE_PROMPT=0; LOGIN_ONLY=0; BROWSER=0; CLOAK=0; CHROME=0; CAMOUCAT=0
FLAG_EMAIL=""; FLAG_PASSWORD=""
for a in "$@"; do case "$a" in
  --dry-run) DRY=1;; --no-firewall) FIREWALL=0;; --skip-models) MODELS=0;;
  --non-interactive) NONINTERACTIVE=1;;
  --with-browser) BROWSER=1;;
  --with-chrome) BROWSER=1; CHROME=1;;
  --with-camoucat|--with-camoufox) BROWSER=1; CAMOUCAT=1;;
  --with-cloak) BROWSER=1; CLOAK=1;;  # deprecated alias: both engines
  --prompt-panel-login) FORCE_PROMPT=1;;
  --setup-panel-login-only) LOGIN_ONLY=1;;
  --panel-email=*) FLAG_EMAIL="${a#*=}";;
  --panel-password=*) FLAG_PASSWORD="${a#*=}";;
  *) echo "unknown option: $a" >&2; exit 2;; esac; done
SRC_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP="${SHOPWORKER_APP_DIR:-/opt/shop-worker}"; ETC="${SHOPWORKER_ETC_DIR:-/etc/shop-worker}"
ENV_FILE="$ETC/worker.env"
GENERATED_PANEL_PASSWORD=""; PANEL_LOGIN_EMAIL=""

get_env(){ [ -f "$ENV_FILE" ] && sed -n "s|^$1=||p" "$ENV_FILE" | head -1 || true; }
set_env(){ # key value -- safe replace/append, file stays mode 600
  KEY="$1" VAL="$2" ENV_FILE="$ENV_FILE" python3 - <<'PYEOF'
import os, pathlib
p = pathlib.Path(os.environ["ENV_FILE"]); p.parent.mkdir(parents=True, exist_ok=True)
lines = p.read_text().splitlines() if p.exists() else []
k, v, seen, out = os.environ["KEY"], os.environ["VAL"], False, []
for line in lines:
    if line.startswith(k + "="):
        out.append(f"{k}={v}"); seen = True
    else:
        out.append(line)
if not seen: out.append(f"{k}={v}")
tmp = str(p) + ".tmp"
pathlib.Path(tmp).write_text("\n".join(out) + "\n"); os.chmod(tmp, 0o660)
os.replace(tmp, p)
PYEOF
}
valid_email(){ printf '%s' "$1" | grep -qE '^[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}$'; }
gen_password(){ openssl rand -base64 24 2>/dev/null | tr -d '/+=' | cut -c1-24 || head -c 18 /dev/urandom | od -An -tx1 | tr -d ' \n'; }

setup_panel_login(){
  local email pw pw2 existing_email existing_pw interactive=0
  existing_email="$(get_env PANEL_EMAIL)"; existing_pw="$(get_env PANEL_PASSWORD)"
  email="${FLAG_EMAIL:-${PANEL_EMAIL:-$existing_email}}"
  pw="${FLAG_PASSWORD:-${PANEL_PASSWORD:-}}"
  if [ "$NONINTERACTIVE" = 0 ] && { [ "$FORCE_PROMPT" = 1 ] || [ -t 0 ]; }; then interactive=1; fi
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] final step: ask panel admin email, then password (blank = auto-generate); save PANEL_EMAIL/PANEL_PASSWORD mode 600"
    PANEL_LOGIN_EMAIL="${email:-admin@example.com}"; return 0
  fi
  mkdir -p "$ETC"; [ -f "$ENV_FILE" ] || : > "$ENV_FILE"; chgrp shopworker "$ETC" "$ENV_FILE" 2>/dev/null || true; chmod 770 "$ETC"; chmod 660 "$ENV_FILE"
  if [ "$interactive" = 1 ]; then
    echo ""
    echo "== Final step: worker panel login =="
    while :; do
      if [ -n "$email" ]; then printf 'Panel admin email [%s]: ' "$email";
      else printf 'Panel admin email: '; fi
      if [ "$FORCE_PROMPT" = 1 ] && [ ! -t 0 ]; then IFS= read -r input || input="";
      else IFS= read -r input </dev/tty || input=""; fi
      [ -n "$input" ] && email="$input"
      if valid_email "$email"; then break; fi
      echo "Please enter a valid email address." >&2; email=""
    done
    if [ -z "$pw" ]; then
      while :; do
        if [ -n "$existing_pw" ]; then printf 'Panel password (hidden, blank = keep existing): ';
        else printf 'Panel password (hidden, blank = auto-generate): '; fi
        if [ "$FORCE_PROMPT" = 1 ] && [ ! -t 0 ]; then IFS= read -r pw || pw="";
        else IFS= read -rs pw </dev/tty || pw=""; echo ""; fi
        if [ -z "$pw" ]; then
          if [ -n "$existing_pw" ]; then pw="$existing_pw";
          else pw="$(gen_password)"; GENERATED_PANEL_PASSWORD="$pw"; fi
          break
        fi
        if [ "${#pw}" -lt 8 ]; then echo "Password must be at least 8 characters." >&2; pw=""; continue; fi
        printf 'Repeat panel password: '
        if [ "$FORCE_PROMPT" = 1 ] && [ ! -t 0 ]; then IFS= read -r pw2 || pw2="";
        else IFS= read -rs pw2 </dev/tty || pw2=""; echo ""; fi
        if [ "$pw" = "$pw2" ]; then break; fi
        echo "Passwords do not match, try again." >&2; pw=""
      done
    fi
  else
    if [ -n "$email" ] && ! valid_email "$email"; then
      echo "Invalid PANEL_EMAIL: $email" >&2; exit 2
    fi
    if [ -z "$pw" ]; then
      if [ -n "$existing_pw" ]; then pw="$existing_pw";
      else pw="$(gen_password)"; GENERATED_PANEL_PASSWORD="$pw"; fi
    fi
  fi
  PANEL_LOGIN_EMAIL="$email"
  set_env PANEL_EMAIL "$email"
  set_env PANEL_PASSWORD "$pw"
  set_env PANEL_BIND "0.0.0.0"
  set_env PANEL_PORT "8790"
  chgrp shopworker "$ETC" "$ENV_FILE" 2>/dev/null || true; chmod 770 "$ETC"; chmod 660 "$ENV_FILE"
}
print_panel_login(){
  local ip; ip="$(hostname -I 2>/dev/null | awk '{print $1}')"; [ -n "$ip" ] || ip="<vps-ip>"
  echo ""
  echo "=================================================="
  echo " Worker panel ready"
  echo " URL:      http://$ip:8790"
  [ -n "$PANEL_LOGIN_EMAIL" ] && echo " Email:    $PANEL_LOGIN_EMAIL"
  if [ -n "$GENERATED_PANEL_PASSWORD" ]; then
    echo " Password: $GENERATED_PANEL_PASSWORD   (auto-generated, save it now)"
  else
    echo " Password: (the password you entered / existing password)"
  fi
  echo "=================================================="
  echo "Note: direct IP panel is HTTP (password not encrypted). Use a"
  echo "trusted network / HTTPS proxy for production."
}
if [ "$LOGIN_ONLY" = 1 ]; then setup_panel_login; print_panel_login; exit 0; fi
run(){ if [ "$DRY" = 1 ]; then echo "[dry-run] $*"; else "$@"; fi; }
if [ "$DRY" = 0 ] && [ "$(id -u)" != 0 ]; then echo "Run as root: sudo bash install.sh" >&2; exit 1; fi
echo "== ShopWorker install (dry-run=$DRY) =="
export DEBIAN_FRONTEND=noninteractive
run apt-get update -qq
run apt-get install -y -qq python3 python3-venv python3-pip curl unzip ufw fail2ban
if [ "$BROWSER" = 1 ]; then
  # Chromium runtime deps + fonts (CJK for product pages) + Xvfb so
  # headed capture (Patchright best practice) runs on a display-less
  # VPS: the API unit wraps the service in xvfb-run when available.
  # Ubuntu 24.04+/Debian trixie renamed several libs with a t64 suffix
  # (libasound2 -> libasound2t64 etc.); pick whichever name has an apt
  # candidate on this release, warn+skip any with none instead of
  # aborting the whole install. NOTE: no grep -q here -- under
  # pipefail, grep -q closing the pipe early SIGPIPEs apt-cache and
  # the check spuriously fails, silently skipping real packages.
  BROWSER_PKG_SPECS="gnupg fonts-noto fonts-noto-cjk fonts-liberation xvfb libnss3 libnspr4 libdbus-1-3 libatk1.0-0|libatk1.0-0t64 libatk-bridge2.0-0|libatk-bridge2.0-0t64 libcups2|libcups2t64 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 libcairo2 libasound2|libasound2t64 libatspi2.0-0|libatspi2.0-0t64 libglib2.0-0|libglib2.0-0t64 libgtk-3-0|libgtk-3-0t64 libx11-6 libxcb1 libxext6 libxi6 libxtst6 libdbus-glib-1-2 libxt6 libx11-xcb1"
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] apt-get install browser deps (t64-aware): $BROWSER_PKG_SPECS"
  else
    BROWSER_PKGS=""
    for spec in $BROWSER_PKG_SPECS; do
      picked=""
      for alt in $(echo "$spec" | tr '|' ' '); do
        if apt-cache policy "$alt" 2>/dev/null | grep 'Candidate: [^(]' >/dev/null; then picked="$alt"; break; fi
      done
      if [ -n "$picked" ]; then BROWSER_PKGS="$BROWSER_PKGS $picked";
      else echo "WARNING: no apt candidate for $spec on this release; skipping (browser may still run)" >&2; fi
    done
    # shellcheck disable=SC2086
    apt-get install -y -qq --no-install-recommends $BROWSER_PKGS
  fi
fi
install_google_chrome(){
  # Real Google Chrome (Patchright best practice) from Google's apt
  # repo. amd64 only; idempotent; warn+skip instead of aborting.
  local arch; arch="$(dpkg --print-architecture 2>/dev/null || echo unknown)"
  if [ "$arch" != "amd64" ]; then
    echo "WARNING: Google Chrome is amd64-only (this host: $arch); skipping --with-chrome, bundled Chromium stays default." >&2
    return 0
  fi
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] install google-chrome-stable from Google apt repo (keyring /etc/apt/keyrings/google-chrome.gpg, source /etc/apt/sources.list.d/google-chrome.list); set PATCHRIGHT_CHANNEL=chrome if unset"
    return 0
  fi
  if command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1; then
    echo "Google Chrome already installed: $(google-chrome --version 2>/dev/null || google-chrome-stable --version 2>/dev/null || echo present)"
    return 0
  fi
  echo "Installing Google Chrome (google-chrome-stable)..."
  install -d -m 755 /etc/apt/keyrings
  if ! curl -fsSL https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor --yes -o /etc/apt/keyrings/google-chrome.gpg; then
    echo "WARNING: could not fetch Google signing key; skipping Chrome (bundled Chromium stays default)." >&2
    return 0
  fi
  chmod 644 /etc/apt/keyrings/google-chrome.gpg
  echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list
  if ! apt-get update -qq || ! apt-get install -y -qq google-chrome-stable; then
    echo "WARNING: google-chrome-stable install failed; bundled Chromium stays default. Re-run: sudo bash install.sh --with-chrome" >&2
    return 0
  fi
  echo "Google Chrome ready: $(google-chrome --version 2>/dev/null || echo installed)"
}
if ! id shopworker >/dev/null 2>&1; then run useradd --system --no-create-home --shell /usr/sbin/nologin shopworker; fi
if [ "$CHROME" = 1 ]; then install_google_chrome; fi
run mkdir -p "$APP/src" "$APP/packages" "$APP/browsers" "$APP/browser-profile" "$APP/camoucat-profile" "$APP/browser-cache" "$APP/cloak-cache" "$ETC"
run cp -a "$SRC_DIR/src/." "$APP/src/"
run cp -a "$SRC_DIR/config" "$APP/"
run cp -a "$SRC_DIR/VERSION" "$APP/VERSION"
if [ ! -x "$APP/venv/bin/python" ]; then run python3 -m venv "$APP/venv"; fi
run "$APP/venv/bin/pip" install -q --upgrade pip
run "$APP/venv/bin/pip" install -q -r "$SRC_DIR/requirements.txt"
if [ "$BROWSER" = 1 ]; then
  run "$APP/venv/bin/pip" install -q -r "$SRC_DIR/requirements-browser.txt"
fi
if [ "$CLOAK" = 1 ]; then
  run "$APP/venv/bin/pip" install -q -r "$SRC_DIR/requirements-cloak.txt"
fi
if [ "$CAMOUCAT" = 1 ]; then
  run "$APP/venv/bin/pip" install -q -r "$SRC_DIR/requirements-camoucat.txt"
fi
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
run chown -R shopworker:shopworker "$APP"
run chgrp shopworker "$ETC" "$ETC/worker.env"; run chmod 770 "$ETC"; run chmod 660 "$ETC/worker.env"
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
setup_panel_login
if [ "$BROWSER" = 1 ]; then
  if [ "$DRY" = 1 ]; then
    echo "[dry-run] browser: Patchright (free, no key, no proxy); download Chromium into $APP/browsers as shopworker; profile $APP/browser-profile"
    if [ "$CHROME" = 1 ]; then echo "[dry-run] chrome: real Google Chrome channel (PATCHRIGHT_CHANNEL=chrome if unset)"; fi
    if [ "$CAMOUCAT" = 1 ]; then echo "[dry-run] camoucat: patched Firefox (free, no key, no proxy); camoucat fetch as shopworker (HOME=$APP/browser-cache); profile $APP/camoucat-profile; BROWSER_ENGINE=camoucat (Patchright fallback if unavailable)"; fi
    if [ "$CLOAK" = 1 ]; then
      echo "[dry-run] cloak: cache dir $APP/cloak-cache; pre-download binary only if CLOAKBROWSER_LICENSE_KEY already in env/worker.env (never prompt/signup)"
    fi
  else
    mkdir -p "$APP/browsers" "$APP/browser-profile" "$APP/camoucat-profile" "$APP/browser-cache" "$APP/cloak-cache"
    chown -R shopworker:shopworker "$APP/browsers" "$APP/browser-profile" "$APP/camoucat-profile" "$APP/browser-cache" "$APP/cloak-cache"
    chmod 700 "$APP/browser-profile" "$APP/camoucat-profile"
    # Default engine Patchright unless the operator already chose
    # one; --with-camoucat explicitly selects Camoucat instead.
    if [ "$CAMOUCAT" = 1 ]; then
      set_env BROWSER_ENGINE "camoucat"
    elif [ -z "$(get_env BROWSER_ENGINE)" ]; then
      set_env BROWSER_ENGINE "patchright"
    fi
    set_env PLAYWRIGHT_BROWSERS_PATH "$APP/browsers"
    set_env PATCHRIGHT_PROFILE_DIR "$APP/browser-profile"
    set_env CAMOUCAT_PROFILE_DIR "$APP/camoucat-profile"
    # Locale/timezone stay opt-in env (BROWSER_LOCALE/BROWSER_TIMEZONE):
    # forcing BD values while the egress IP is elsewhere would create
    # a coherence mismatch. No proxy is required or configured.
    if [ "$CHROME" = 1 ] && [ -z "$(get_env PATCHRIGHT_CHANNEL)" ]; then
      if command -v google-chrome >/dev/null 2>&1 || command -v google-chrome-stable >/dev/null 2>&1; then
        set_env PATCHRIGHT_CHANNEL "chrome"
        echo "PATCHRIGHT_CHANNEL=chrome (real Google Chrome for capture)."
      else
        echo "WARNING: Chrome not present; PATCHRIGHT_CHANNEL left unset (bundled Chromium)." >&2
      fi
    fi
    # Operator-supplied cloak key via environment (sudo -E): persist to
    # the mode-660 env file so the service can use it. Never printed.
    if [ -n "${CLOAKBROWSER_LICENSE_KEY:-}" ] && [ -z "$(get_env CLOAKBROWSER_LICENSE_KEY)" ]; then
      set_env CLOAKBROWSER_LICENSE_KEY "$CLOAKBROWSER_LICENSE_KEY"
      echo "Saved CLOAKBROWSER_LICENSE_KEY to $ENV_FILE (masked)."
    fi
    if [ "$CLOAK" = 1 ]; then set_env CLOAKBROWSER_CACHE_DIR "$APP/cloak-cache"; fi
    chgrp shopworker "$ETC" "$ENV_FILE" 2>/dev/null || true; chmod 770 "$ETC"; chmod 660 "$ENV_FILE"
    echo "Patchright: downloading bundled Chromium into $APP/browsers (free, no license key)..."
    if ! runuser -u shopworker -- env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$APP/browser-cache" PLAYWRIGHT_BROWSERS_PATH="$APP/browsers" "$APP/venv/bin/patchright" install chromium; then
      echo "WARNING: Patchright Chromium download failed; capture stays unavailable until it succeeds. Re-run: sudo bash install.sh --with-browser" >&2
    else
      echo "Patchright Chromium ready. Capture auto-on for non-1688 links (BROWSER_ENGINE=$(get_env BROWSER_ENGINE))."
    fi
    if [ "$CAMOUCAT" = 1 ]; then
      echo "Camoucat: fetching paired Firefox build (free, no license key)..."
      # HOME must match the API unit's HOME so the fetched build is
      # found at capture time; failure only disables this engine
      # (Patchright fallback), never the install.
      if ! runuser -u shopworker -- env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$APP/browser-cache" "$APP/venv/bin/camoucat" fetch; then
        echo "WARNING: camoucat fetch failed; Camoucat capture unavailable (Patchright fallback stays on). Re-run: sudo bash install.sh --with-camoucat" >&2
      else
        echo "Camoucat Firefox ready. Capture engine: $(get_env BROWSER_ENGINE) (Patchright fallback if unavailable)."
      fi
    fi
    if [ "$CLOAK" = 1 ]; then
      if [ -n "$(get_env CLOAKBROWSER_LICENSE_KEY)" ]; then
        echo "CloakBrowser: pre-downloading binary into $APP/cloak-cache (first launch)..."
        # Runs as shopworker with a clean env; snippet reads the key from
        # worker.env itself so it never appears in argv/process lists.
        if ! runuser -u shopworker -- env -i PATH=/usr/local/bin:/usr/bin:/bin HOME="$APP/cloak-cache" CLOAKBROWSER_CACHE_DIR="$APP/cloak-cache" SHOPWORKER_ENV_FILE="$ENV_FILE" "$APP/venv/bin/python" - <<'PYEOF'
import os, pathlib
key = ""
for line in pathlib.Path(os.environ["SHOPWORKER_ENV_FILE"]).read_text().splitlines():
    if line.startswith("CLOAKBROWSER_LICENSE_KEY="):
        key = line.split("=", 1)[1].strip()
if not key:
    raise SystemExit("no license key configured")
os.environ["CLOAKBROWSER_LICENSE_KEY"] = key
from cloakbrowser import launch
browser = launch(headless=True)
browser.close()
print("CloakBrowser binary ready.")
PYEOF
        then
          echo "WARNING: CloakBrowser pre-download failed; binary will download on first capture, or check the license key/deps." >&2
        fi
      else
        echo "CloakBrowser package installed but no CLOAKBROWSER_LICENSE_KEY in $ENV_FILE: cloak engine stays OFF (Patchright default needs no key)."
        echo "To use cloak instead: get a free key from cloakbrowser.dev, add it + BROWSER_ENGINE=cloak to $ENV_FILE, then re-run: sudo bash install.sh --with-cloak"
      fi
    fi
  fi
fi
run chown -R shopworker:shopworker "$APP" 2>/dev/null || true
for u in "$SRC_DIR"/systemd/*; do run install -m 644 "$u" /etc/systemd/system/; done
run chgrp shopworker "$ETC" "$ETC/worker.env"; run chmod 770 "$ETC"; run chmod 660 "$ETC/worker.env"
run systemctl daemon-reload
run systemctl enable --now shop-worker-translate shop-worker-api shop-worker-panel shop-worker-queue.timer
run systemctl restart shop-worker-translate shop-worker-api shop-worker-panel
if [ "$FIREWALL" = 1 ]; then
  run ufw allow 22/tcp
  run ufw allow 8790/tcp
  if [ "$DRY" = 0 ]; then ufw --force enable >/dev/null; systemctl enable --now fail2ban >/dev/null 2>&1 || true; fi
fi
if [ "$DRY" = 0 ]; then bash "$SRC_DIR/scripts/healthcheck.sh" || true; fi
print_panel_login
echo "SHOP_WORKER_INSTALL_OK"
