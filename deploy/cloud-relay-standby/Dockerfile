FROM python:3.11-slim

ARG PIP_INDEX_URL=https://pypi.org/simple
ARG NPM_REGISTRY=https://registry.npmjs.org
ARG INSTALL_DSH=1

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    AGY_GO_HOME=/data \
    PIP_INDEX_URL=${PIP_INDEX_URL}

RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates curl git nodejs npm \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY bridge /app/bridge

RUN pip install --no-cache-dir -i "${PIP_INDEX_URL}" /app/bridge

# Optionally install DeepSeek Harness (`dsh`) so Beijing/Mainland China servers work out-of-the-box
RUN if [ "${INSTALL_DSH}" = "1" ]; then \
        npm config set registry "${NPM_REGISTRY}" && \
        (npm install -g @deepseek-ai/dsh || echo "[WARN] Skipping optional @deepseek-ai/dsh install"); \
    fi

COPY deploy/cloud-relay-standby/entrypoint.sh /app/entrypoint.sh
RUN chmod +x /app/entrypoint.sh && mkdir -p /data /srv/agy-workspaces/default

EXPOSE 18791

ENTRYPOINT ["/app/entrypoint.sh"]
