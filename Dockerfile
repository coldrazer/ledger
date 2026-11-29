# syntax=docker/dockerfile:1.7
# Receipt Ledger, hosted. One image, three roles (see deploy/terraform/ecs.tf):
#   web:     rl serve --host 0.0.0.0 --port 8080      (RL_NO_WORKERS=1)
#   worker:  rl worker
#   once:    rl migrate --app-role rl_app   /   python deploy/scripts/monthly_restore_drill.py

FROM node:22-bookworm-slim AS web
WORKDIR /src/web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM python:3.13-slim-bookworm AS app
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    RL_HOSTED=1 RL_STORAGE=s3 RL_HOME=/data RL_SANDBOX=1 RL_LOG_LEVEL=INFO
RUN apt-get update \
 && apt-get install -y --no-install-recommends fonts-dejavu-core \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --system --uid 10001 --create-home --home-dir /data rl
WORKDIR /app
COPY requirements-hosted.lock ./
# exact versions, each checked against its recorded hash; nothing unlisted can be pulled in
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements-hosted.lock
COPY receipt_ledger/ receipt_ledger/
COPY --from=web /src/receipt_ledger/static/app/ receipt_ledger/static/app/
COPY rl.py ./
COPY deploy/scripts/ deploy/scripts/
USER rl
EXPOSE 8080
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import sys,urllib.request; sys.exit(urllib.request.urlopen('http://127.0.0.1:8080/healthz', timeout=4).status != 200)"
CMD ["python", "-m", "receipt_ledger", "serve", "--host", "0.0.0.0", "--port", "8080"]
