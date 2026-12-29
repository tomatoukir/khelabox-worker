FROM python:3.12-slim
# Optional browser capture fallback: --build-arg WITH_BROWSER=1
# installs Patchright (free, Apache-2.0, NO license key) + Chromium.
# WITH_CLOAK=1 (legacy) additionally installs the optional
# CloakBrowser engine; its license key is runtime env only
# (CLOAKBROWSER_LICENSE_KEY), never baked in. Default off: the
# worker runs stdlib-only without either.
ARG WITH_BROWSER=0
ARG WITH_CLOAK=0
RUN apt-get update -qq && apt-get install -y -qq curl unzip \
 && if [ "$WITH_BROWSER" = "1" ] || [ "$WITH_CLOAK" = "1" ]; then \
      pkgs=""; \
      for spec in fonts-noto fonts-noto-cjk fonts-liberation xvfb \
        libnss3 libnspr4 libdbus-1-3 'libatk1.0-0|libatk1.0-0t64' \
        'libatk-bridge2.0-0|libatk-bridge2.0-0t64' 'libcups2|libcups2t64' \
        libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 libxfixes3 \
        libxrandr2 libgbm1 libpango-1.0-0 libcairo2 \
        'libasound2|libasound2t64' 'libatspi2.0-0|libatspi2.0-0t64' \
        'libglib2.0-0|libglib2.0-0t64' 'libgtk-3-0|libgtk-3-0t64' \
        libx11-6 libxcb1 libxext6 libxi6 libxtst6; do \
        picked=""; \
        for alt in $(echo "$spec" | tr '|' ' '); do \
          if apt-cache policy "$alt" 2>/dev/null | grep 'Candidate: [^(]' >/dev/null; then picked="$alt"; break; fi; \
        done; \
        if [ -n "$picked" ]; then pkgs="$pkgs $picked"; else echo "WARNING: no apt candidate for $spec; skipping" >&2; fi; \
      done; \
      apt-get install -y -qq --no-install-recommends $pkgs; \
    fi \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/shop-worker
COPY requirements.txt requirements-browser.txt requirements-cloak.txt ./
ENV PLAYWRIGHT_BROWSERS_PATH=/opt/shop-worker/browsers \
    PATCHRIGHT_PROFILE_DIR=/opt/shop-worker/browser-profile \
    CLOAKBROWSER_CACHE_DIR=/opt/shop-worker/cloak-cache \
    HOME=/opt/shop-worker/browser-cache
RUN pip install -q -r requirements.txt \
 && if [ "$WITH_BROWSER" = "1" ] || [ "$WITH_CLOAK" = "1" ]; then \
      pip install -q -r requirements-browser.txt \
      && mkdir -p /opt/shop-worker/browsers \
      && patchright install chromium; \
    fi \
 && if [ "$WITH_CLOAK" = "1" ]; then pip install -q -r requirements-cloak.txt; fi
COPY src ./src
COPY config ./config
COPY VERSION ./VERSION
RUN mkdir -p /opt/shop-worker/browsers /opt/shop-worker/browser-profile \
             /opt/shop-worker/browser-cache /opt/shop-worker/cloak-cache
# Models download at first start into the packages volume (replaceable).
# Patchright Chromium is baked in above (browsers volume can override);
# the cloak binary (~200MB) downloads on first capture into the
# cloak-cache volume when a license key is configured.
COPY scripts/docker-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 5002 8788 8790
ENTRYPOINT ["/entrypoint.sh"]
