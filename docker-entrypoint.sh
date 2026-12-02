#!/bin/sh
# Start mcp-slim behind supergateway.
#
#   TARGET_MCP_CMD  optional stdio MCP server to wrap, e.g. "npx -y @modelcontextprotocol/server-github".
#                   When unset, mcp-slim runs standalone with its built-in tools.
#   MCPSLIM_ARGS    optional extra mcp-slim flags, e.g. "--quiet --config /config/.mcpslim.json".
#   PORT            listen port (default 8000).
set -eu

if [ -n "${TARGET_MCP_CMD:-}" ]; then
    inner="mcp-slim${MCPSLIM_ARGS:+ ${MCPSLIM_ARGS}} -- ${TARGET_MCP_CMD}"
else
    inner="mcp-slim${MCPSLIM_ARGS:+ ${MCPSLIM_ARGS}}"
fi

echo "[entrypoint] serving: ${inner} on :${PORT:-8000} (/sse, /message)" >&2
exec supergateway \
    --stdio "${inner}" \
    --port "${PORT:-8000}" \
    --ssePath /sse \
    --messagePath /message \
    --healthEndpoint /healthz
