FROM python:3.12-slim
# Optional CloakBrowser capture fallback: --build-arg WITH_CLOAK=1
# (default off; worker runs stdlib-only without it). License key is
# runtime env only (CLOAKBROWSER_LICENSE_KEY), never baked in.
ARG WITH_CLOAK=0
RUN apt-get update -qq && apt-get install -y -qq curl unzip \
 && if [ "$WITH_CLOAK" = "1" ]; then \
      apt-get install -y -qq --no-install-recommends \
        fonts-noto fonts-noto-cjk fonts-liberation xvfb \
        libnss3 libnspr4 libdbus-1-3 libatk1.0-0 libatk-bridge2.0-0 \
        libcups2 libdrm2 libxkbcommon0 libxcomposite1 libxdamage1 \
        libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 libcairo2 \
        libasound2 libatspi2.0-0; \
    fi \
 && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/shop-worker
COPY requirements.txt requirements-cloak.txt ./
RUN pip install -q -r requirements.txt \
 && if [ "$WITH_CLOAK" = "1" ]; then pip install -q -r requirements-cloak.txt; fi
COPY src ./src
COPY config ./config
COPY VERSION ./VERSION
ENV CLOAKBROWSER_CACHE_DIR=/opt/shop-worker/cloak-cache
RUN mkdir -p /opt/shop-worker/cloak-cache
# Models download at first start into the packages volume (replaceable).
# Cloak binary (~200MB) likewise downloads on first capture into the
# cloak-cache volume when a license key is configured.
COPY scripts/docker-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 5002 8788 8790
ENTRYPOINT ["/entrypoint.sh"]
