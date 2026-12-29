FROM python:3.12-slim
RUN apt-get update -qq && apt-get install -y -qq curl unzip && rm -rf /var/lib/apt/lists/*
WORKDIR /opt/shop-worker
COPY requirements.txt .
RUN pip install -q -r requirements.txt
COPY src ./src
COPY config ./config
COPY VERSION ./VERSION
# Models download at first start into the packages volume (replaceable).
COPY scripts/docker-entrypoint.sh /entrypoint.sh
RUN chmod +x /entrypoint.sh
EXPOSE 5002 8788 8790
ENTRYPOINT ["/entrypoint.sh"]
