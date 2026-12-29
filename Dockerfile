FROM python:3.12-slim
# Optional browser capture fallback: --build-arg WITH_BROWSER=1
# installs Patchright (free, Apache-2.0, NO license key) + Chromium.
# WITH_CHROME=1 implies WITH_BROWSER and adds real Google Chrome
# (amd64 only; entrypoint selects PATCHRIGHT_CHANNEL=chrome when the
# binary is present). No proxy required or configured.
# WITH_CAMOUCAT=1 implies WITH_BROWSER and additionally installs
# Camoucat (renamed Camoufox: patched Firefox, free, no key, no
# proxy; beta). It is only SELECTED when BROWSER_ENGINE=camoucat is
# set at runtime; otherwise Patchright stays default, and Camoucat
# unavailability falls back to Patchright at capture time.
# WITH_CLOAK=1 (legacy) additionally installs the optional
# CloakBrowser engine; its license key is runtime env only
# (CLOAKBROWSER_LICENSE_KEY), never baked in. Default off: the
# worker runs stdlib-only without either.
ARG WITH_BROWSER=0
ARG WITH_CHROME=0
ARG WITH_CAMOUCAT=0
ARG WITH_CLOAK=0
RUN apt-get update -qq && apt-get install -y -qq curl unzip \
 && if [ "$WITH_BROWSER" = "1" ] || [ "$WITH_CHROME" = "1" ] || [ "$WITH_CAMOUCAT" = "1" ] || [ "$WITH_CLOAK" = "1" ]; then \
      pkgs=""; \
      for spec in gnupg fonts-noto fonts-noto-cjk fonts-liberation xvfb \
        libnss3 libnspr4 libdbus-1-3 'libatk1.0-0|libatk1.0-0t64' \
        'libatk-bridge2.0-0|libatk-bridge2.0-0t64' 'libcups2|libcups2t64' \
        libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
        libxrandr2 libgbm1 libpango-1.0-0 libcairo2 \
        'libasound2|libasound2t64' 'libatspi2.0-0|libatspi2.0-0t64' \
        'libglib2.0-0|libglib2.0-0t64' 'libgtk-3-0|libgtk-3-0t64' \
        libx11-6 libxcb1 libxext6 libxi6 libxtst6 libdbus-glib-1-2 libxt6 libx11-xcb1; do \
        picked=""; \
        for alt in $(echo "$spec" | tr '|' ' '); do \
          if apt-cache policy "$alt" 2>/dev/null | grep 'Candidate: [^(]' >/dev/null; then picked="$alt"; break; fi; \
        done; \
        if [ -n "$picked" ]; then pkgs="$pkgs $picked"; else echo "WARNING: no apt candidate for $spec; skipping" >&2; fi; \
      done; \
      apt-get install -y -qq --no-install-recommends $pkgs; \
    fi \
 && if [ "$WITH_CHROME" = "1" ]; then \
      if [ "$(dpkg --print-architecture)" = "amd64" ]; then \
        install -d -m 755 /etc/apt/keyrings \
        && curl -fsSL https://dl.google.com/linux/linux_signing_key.pub | gpg --dearmor --yes -o /etc/apt/keyrings/google-chrome.gpg \
        && echo "deb [arch=amd64 signed-by=/etc/apt/keyrings/google-chrome.gpg] https://dl.google.com/linux/chrome/deb/ stable main" > /etc/apt/sources.list.d/google-chrome.list \
        && apt-get update -qq && apt-get install -y -qq google-chrome-stable; \
      else echo "WARNING: Google Chrome is amd64-only; skipping WITH_CHROME" >&2; fi; \
    fi \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/shop-worker
COPY requirements.txt requirements-browser.txt requirements-camoucat.txt requirements-cloak.txt ./
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/shop-worker/browsers \
    PATCHRIGHT_PROFILE_DIR=/opt/shop-worker/browser-profile \
    CAMOUCAT_PROFILE_DIR=/opt/shop-worker/camoucat-profile \
    CLOAKBROWSER_CACHE_DIR=/opt/shop-worker/cloak-cache \
    HOME=/opt/shop-worker/browser-cache
RUN pip install -q -r requirements.txt \
 && if [ "$WITH_BROWSER" = "1" ] || [ "$WITH_CHROME" = "1" ] || [ "$WITH_CAMOUCAT" = "1" ] || [ "$WITH_CLOAK" = "1" ]; then \
      pip install -q -r requirements-browser.txt \
      && mkdir -p /opt/shop-worker/browsers \
      && patchright install chromium; \
    fi \
 && if [ "$WITH_CAMOUCAT" = "1" ]; then \
      pip install -q -r requirements-camoucat.txt \
      && mkdir -p /opt/shop-worker/browser-cache \
      && HOME=/opt/shop-worker/browser-cache camoucat fetch; \
    fi \
 && if [ "$WITH_CLOAK" = "1" ]; then pip install -q -r requirements-cloak.txt; fi
COPY src ./src
COPY config ./config
COPY VERSION ./VERSION
RUN mkdir -p /opt/shop-worker/browsers /opt/shop-worker/browser-profile \
             /opt/shop-worker/camoucat-profile \
             /opt/shop-worker/browser-cache /opt/shop-worker/cloak-cache
# Models download at first start into the packages volume (replaceable).
# Patchright Chromium is baked in above (browsers volume can override);
# the Camoucat Firefox build is fetched into browser-cache at build
# time when WITH_CAMOUCAT=1 (profile volume: camoucat-profile);
# the cloak binary (~200MB) downloads on first capture into the
# cloak-cache volume when a license key is configured.
COPY scripts/docker-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 5002 8788 8790
ENTRYPOINT ["/entrypoint.sh"]
