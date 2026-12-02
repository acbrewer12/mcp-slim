"""mcp-slim: a stdio MCP proxy that compresses tool responses before they reach the model."""

from mcp_slim.compressor import (
    DEFAULT_CONFIG,
    compress_payload,
    compress_schema,
    estimate_tokens,
    load_config,
    redact_secrets,
)

__version__ = "0.2.0"

__all__ = [
    "DEFAULT_CONFIG",
    "__version__",
    "compress_payload",
    "compress_schema",
    "estimate_tokens",
    "load_config",
    "redact_secrets",
]
