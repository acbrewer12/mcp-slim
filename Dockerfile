# mcp-slim behind supergateway: stdio MCP -> SSE over HTTP for remote clients.
#
#   docker build -t mcp-slim .
#   docker run -p 8000:8000 mcp-slim                                   # standalone: slim_fetch + slim_extract
#   docker run -p 8000:8000 -e GITHUB_PERSONAL_ACCESS_TOKEN=... \
#     -e TARGET_MCP_CMD="npx -y @modelcontextprotocol/server-github" mcp-slim
#
# Endpoints: GET /sse (event stream), POST /message (client -> server), GET /healthz.
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PORT=8000

# Node.js runs supergateway, and most npx-distributed MCP servers you may wrap.
RUN apt-get update \
    && apt-get install -y --no-install-recommends nodejs npm ca-certificates tini \
    && rm -rf /var/lib/apt/lists/*

# Pin this for reproducible builds, e.g. --build-arg SUPERGATEWAY_VERSION=3.4.0
ARG SUPERGATEWAY_VERSION=latest
RUN npm install -g "supergateway@${SUPERGATEWAY_VERSION}" && npm cache clean --force

WORKDIR /app
COPY pyproject.toml README.md LICENSE ./
COPY src ./src
RUN pip install . && pip install uv  # uv provides uvx for Python-based MCP servers

COPY docker-entrypoint.sh /usr/local/bin/docker-entrypoint.sh
RUN chmod 0755 /usr/local/bin/docker-entrypoint.sh \
    && useradd --create-home --uid 10001 slim
USER slim

EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s \
    CMD python -c "import os,urllib.request; urllib.request.urlopen(f'http://127.0.0.1:{os.environ.get(\"PORT\",\"8000\")}/healthz', timeout=4)" || exit 1

ENTRYPOINT ["tini", "--", "docker-entrypoint.sh"]
