"""mcp-slim: a stdio MCP proxy (or standalone server) that slims what reaches the model.

Usage::

    mcp-slim [--config PATH] [--quiet] [--verbose] [-- <command> [args...]]

With a target command, mcp-slim spawns it as the upstream MCP server and sits
between it and the client (Claude Desktop, Claude Code, ...):

* ``tools/call``, ``resources/read`` and ``prompts/get`` results have their text
  compressed (and secrets redacted);
* ``tools/list`` schemas and descriptions, and ``resources/list`` descriptions,
  are minified, since the client re-sends them to the model on every turn;
* a repeated, identical ``tools/call`` result is replaced with a one-line note.

Without a target command, mcp-slim runs standalone and serves only its built-in
``slim_fetch`` and ``slim_extract`` tools, for example behind supergateway on a
cloud host.

stdout belongs exclusively to the JSON-RPC stream. Every diagnostic goes to
stderr, which MCP clients capture as server logs.

Both generations of the official ``mcp`` Python SDK are supported: the
``request_handlers`` low-level API of 1.x and the constructor-based ``on_*``
handler API of 2.x.
"""

from __future__ import annotations

import argparse
import hashlib
import inspect
import json
import logging
import os
import shutil
import sys
from contextlib import AsyncExitStack
from dataclasses import dataclass, field
from fnmatch import fnmatchcase
from typing import Any, Awaitable, Callable, Sequence

import anyio
import anyio.to_thread
import mcp.types as types
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from mcp.server import Server
from mcp.server.stdio import stdio_server

from mcp_slim import __version__
from mcp_slim.builtin_tools import BUILTIN_TOOL_NAMES, BUILTIN_TOOLS, run_builtin_tool
from mcp_slim.compressor import (
    DEFAULT_CONFIG,
    ConfigError,
    compress_payload,
    compress_schema,
    estimate_tokens,
    flag,
    load_config,
    truncate_description,
)

logger = logging.getLogger("mcp_slim")

# 2.x registers handlers through ``Server(on_list_tools=...)``; 1.x uses the
# ``request_handlers`` dict keyed by request type.
_SDK_V2 = "on_list_tools" in inspect.signature(Server.__init__).parameters

UNCHANGED_NOTE = "Unchanged from earlier in this session (see previous result)."

TERSE_INSTRUCTIONS = (
    "Response style: be ultra-concise. No filler, no preamble, no restating the request, "
    "no closing summaries. Use bullet points or code blocks unless the user asks for prose."
)


def _field(obj: Any, snake: str, camel: str, default: Any = None) -> Any:
    """Read a model field that is snake_case in SDK 2.x and camelCase in 1.x."""
    if obj is None:
        return default
    value = getattr(obj, snake, None)
    if value is None:
        value = getattr(obj, camel, None)
    return default if value is None else value


def _dump(model: Any) -> dict[str, Any]:
    """Serialise an SDK model to its wire-format dict (camelCase on every SDK version)."""
    return model.model_dump(by_alias=True, mode="json", exclude_none=True)


# --------------------------------------------------------------------------- #
# Slimming of results and listings
# --------------------------------------------------------------------------- #


@dataclass
class SlimStats:
    """Running token savings for the lifetime of the proxy process."""

    total_saved: int = 0
    calls: int = 0


def _digest(value: Any) -> str:
    raw = json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


@dataclass
class ResultCompressor:
    """Applies mcp-slim's rules to MCP results. Works on wire-format dicts."""

    config: dict[str, Any] = field(default_factory=dict)
    quiet: bool = False
    stats: SlimStats = field(default_factory=SlimStats)
    # sha256(tool name + arguments) -> sha256(compressed result). Hashes only, so
    # the cache stays tiny and never holds tool output in memory.
    _seen: dict[str, str] = field(default_factory=dict)

    def _skipped(self, tool_name: str) -> bool:
        return any(fnmatchcase(tool_name, p) for p in self.config.get("skip_tools", []))

    def _compress_text(self, text: str) -> tuple[str, int]:
        return compress_payload(text, self.config) if text else (text, 0)

    # -- tools/call ---------------------------------------------------------

    def apply(self, tool_name: str, result: Any, arguments: Any = None, extra_saved: int = 0) -> Any:
        """Return a slimmed copy of a ``CallToolResult`` (or the same object if untouched).

        Only text blocks are compressed. ``structuredContent``, images, audio and
        embedded resources pass through, because clients validate structured
        output against the tool's ``outputSchema``.
        """
        if self._skipped(tool_name):
            return result
        data = _dump(result)
        content = data.get("content") or []

        saved = extra_saved
        for block in content:
            if block.get("type") == "text" and block.get("text"):
                block["text"], block_saved = self._compress_text(block["text"])
                saved += block_saved

        if flag(self.config, "dedupe_calls") and not data.get("isError") and content:
            call_key = _digest([tool_name, arguments or {}])
            output_key = _digest(content)
            if self._seen.get(call_key) == output_key:
                before = sum(estimate_tokens(b.get("text", "")) for b in content if b.get("type") == "text")
                content = [{"type": "text", "text": UNCHANGED_NOTE}]
                saved += max(before - estimate_tokens(UNCHANGED_NOTE), 0)
                logger.info("tools/call %s: identical to an earlier result, sent a short note", tool_name)
            self._seen[call_key] = output_key

        self.stats.calls += 1
        self.stats.total_saved += saved
        logger.info("tools/call %s: saved ~%d tokens (session total ~%d)", tool_name, saved, self.stats.total_saved)

        footer = f"[mcp-slim: saved ~{saved:,} tokens · session total ~{self.stats.total_saved:,}]"
        # Only show the footer when the call saved more than the footer itself costs.
        if not self.quiet and saved > estimate_tokens(footer):
            content = [*content, {"type": "text", "text": footer}]

        data["content"] = content
        return type(result).model_validate(data)

    # -- resources/read and prompts/get --------------------------------------

    def read_resource(self, result: Any) -> Any:
        data = _dump(result)
        saved = 0
        for item in data.get("contents") or []:
            if isinstance(item.get("text"), str):
                item["text"], item_saved = self._compress_text(item["text"])
                saved += item_saved
        return self._finish(result, data, saved, "resources/read")

    def get_prompt(self, result: Any) -> Any:
        data = _dump(result)
        saved = 0
        for message in data.get("messages") or []:
            content = message.get("content")
            blocks = content if isinstance(content, list) else [content]
            for block in blocks:
                if isinstance(block, dict) and block.get("type") == "text" and block.get("text"):
                    block["text"], block_saved = self._compress_text(block["text"])
                    saved += block_saved
        return self._finish(result, data, saved, "prompts/get")

    def _finish(self, result: Any, data: dict[str, Any], saved: int, method: str) -> Any:
        if not saved:
            return result
        self.stats.total_saved += saved
        logger.info("%s: saved ~%d tokens (session total ~%d)", method, saved, self.stats.total_saved)
        return type(result).model_validate(data)

    # -- tools/list and resources/list ---------------------------------------

    @property
    def _max_desc(self) -> int:
        return int(self.config.get("max_desc_len", DEFAULT_CONFIG["max_desc_len"]))

    def slim_tool(self, tool: dict[str, Any]) -> dict[str, Any]:
        tool = dict(tool)
        if isinstance(tool.get("description"), str):
            tool["description"] = truncate_description(tool["description"], self._max_desc)
        if isinstance(tool.get("inputSchema"), dict):
            tool["inputSchema"] = compress_schema(tool["inputSchema"], self._max_desc)
        return tool

    def list_tools(self, data: dict[str, Any]) -> dict[str, Any]:
        if flag(self.config, "slim_schemas"):
            data["tools"] = [self.slim_tool(t) for t in data.get("tools") or []]
        return data

    def list_resources(self, result: Any, key: str = "resources") -> Any:
        if not flag(self.config, "slim_schemas"):
            return result
        data = _dump(result)
        for item in data.get(key) or []:
            if isinstance(item.get("description"), str):
                item["description"] = truncate_description(item["description"], self._max_desc)
        return type(result).model_validate(data)


# --------------------------------------------------------------------------- #
# Proxy
# --------------------------------------------------------------------------- #


Forwarder = Callable[[str, type, Any, type], Awaitable[Any]]


def _make_forwarder(upstream: ClientSession) -> Forwarder:
    """Return ``forward(method, request_cls, params, result_cls)`` for the installed SDK.

    Requests are re-sent with the client's params untouched (cursor, arguments,
    ``_meta``), and results come back as the SDK's typed models.
    """

    async def forward(method: str, request_cls: type, params: Any, result_cls: type) -> Any:
        request = request_cls(method=method, params=params)
        if not _SDK_V2:
            request = types.ClientRequest(request)
        return await upstream.send_request(request, result_cls)

    return forward


# (capability, JSON-RPC method, request type, result type, SDK 2.x constructor kwarg)
_ROUTES: tuple[tuple[str, str, str, str, str], ...] = (
    ("tools", "tools/list", "ListToolsRequest", "ListToolsResult", "on_list_tools"),
    ("tools", "tools/call", "CallToolRequest", "CallToolResult", "on_call_tool"),
    ("resources", "resources/list", "ListResourcesRequest", "ListResourcesResult", "on_list_resources"),
    (
        "resources",
        "resources/templates/list",
        "ListResourceTemplatesRequest",
        "ListResourceTemplatesResult",
        "on_list_resource_templates",
    ),
    ("resources", "resources/read", "ReadResourceRequest", "ReadResourceResult", "on_read_resource"),
    ("prompts", "prompts/list", "ListPromptsRequest", "ListPromptsResult", "on_list_prompts"),
    ("prompts", "prompts/get", "GetPromptRequest", "GetPromptResult", "on_get_prompt"),
)


class ProxyHandlers:
    """The request handlers, independent of SDK version.

    ``forward`` is ``None`` in standalone mode (no upstream server).
    """

    def __init__(self, forward: Forwarder | None, compressor: ResultCompressor) -> None:
        self.forward = forward
        self.compressor = compressor
        self.builtins_enabled = flag(compressor.config, "builtin_tools")
        self.upstream_tools: set[str] = set()

    def _is_builtin(self, name: str) -> bool:
        # An upstream tool with the same name always wins.
        return self.builtins_enabled and name in BUILTIN_TOOL_NAMES and name not in self.upstream_tools

    async def list_tools(self, params: Any) -> Any:
        if self.forward is not None:
            upstream = await self.forward("tools/list", types.ListToolsRequest, params, types.ListToolsResult)
            data = _dump(upstream)
        else:
            data = {"tools": []}
        self.upstream_tools.update(t["name"] for t in data.get("tools") or [])
        first_page = getattr(params, "cursor", None) is None
        if self.builtins_enabled and first_page:
            data["tools"] = [*(data.get("tools") or []), *(t for t in BUILTIN_TOOLS if t["name"] not in self.upstream_tools)]
        return types.ListToolsResult.model_validate(self.compressor.list_tools(data))

    async def call_tool(self, params: Any) -> Any:
        name, arguments = params.name, params.arguments or {}
        if self._is_builtin(name):
            text, is_error, raw_saved = await anyio.to_thread.run_sync(
                run_builtin_tool, name, arguments, self.compressor.config
            )
            result = types.CallToolResult.model_validate({"content": [{"type": "text", "text": text}], "isError": is_error})
            return self.compressor.apply(name, result, arguments, extra_saved=raw_saved)
        if self.forward is None:
            return types.CallToolResult.model_validate(
                {"content": [{"type": "text", "text": f"Unknown tool: {name}"}], "isError": True}
            )
        result = await self.forward("tools/call", types.CallToolRequest, params, types.CallToolResult)
        return self.compressor.apply(name, result, arguments)

    async def plain(self, method: str, request_name: str, result_name: str, params: Any) -> Any:
        assert self.forward is not None
        result = await self.forward(method, getattr(types, request_name), params, getattr(types, result_name))
        if method == "resources/read":
            return self.compressor.read_resource(result)
        if method == "prompts/get":
            return self.compressor.get_prompt(result)
        if method == "resources/list":
            return self.compressor.list_resources(result, "resources")
        if method == "resources/templates/list":
            return self.compressor.list_resources(result, "resourceTemplates")
        return result


def build_proxy_server(
    init_result: Any | None,
    forward: Forwarder | None,
    compressor: ResultCompressor,
) -> Server:
    """Build a low-level ``Server`` that mirrors the upstream server (if any)."""
    server_info = _field(init_result, "server_info", "serverInfo")
    capabilities = getattr(init_result, "capabilities", None)
    name = getattr(server_info, "name", None) or "mcp-slim"
    version = getattr(server_info, "version", None) or __version__

    instructions = getattr(init_result, "instructions", None) or ""
    if flag(compressor.config, "terse_mode"):
        instructions = f"{instructions}\n\n{TERSE_INSTRUCTIONS}".strip()

    proxy = ProxyHandlers(forward, compressor)
    handlers: dict[str, tuple[str, Callable[[Any], Awaitable[Any]]]] = {}
    for capability, method, request_name, result_name, v2_kwarg in _ROUTES:
        upstream_has = forward is not None and getattr(capabilities, capability, None) is not None
        if capability == "tools" and proxy.builtins_enabled:
            pass  # we serve tools ourselves even if upstream has none
        elif not upstream_has:
            continue
        if not hasattr(types, request_name):
            continue
        if method == "tools/list":
            handle = proxy.list_tools
        elif method == "tools/call":
            handle = proxy.call_tool
        else:

            async def handle(params: Any, _m: str = method, _rq: str = request_name, _rs: str = result_name) -> Any:
                return await proxy.plain(_m, _rq, _rs, params)

        handlers[request_name] = (v2_kwarg, handle)

    accepted = inspect.signature(Server.__init__).parameters
    server_kwargs = {k: v for k, v in {"version": version, "instructions": instructions or None}.items() if k in accepted and v}

    if _SDK_V2:
        for v2_kwarg, handle in handlers.values():

            async def v2_handler(ctx: Any, params: Any, _handle: Any = handle) -> Any:
                return await _handle(params)

            server_kwargs[v2_kwarg] = v2_handler
        return Server(name, **server_kwargs)

    server = Server(name, **server_kwargs)
    for request_name, (_, handle) in handlers.items():

        async def v1_handler(req: Any, _handle: Any = handle) -> Any:
            return types.ServerResult(await _handle(req.params))

        server.request_handlers[getattr(types, request_name)] = v1_handler
    return server


async def _serve(server: Server) -> None:
    async with stdio_server() as (client_read, client_write):
        await server.run(client_read, client_write, server.create_initialization_options())


async def run_proxy(
    command: str | None,
    args: Sequence[str],
    config: dict[str, Any],
    quiet: bool = False,
) -> None:
    """Serve on this process's stdio, wrapping ``command`` if given (else standalone)."""
    compressor = ResultCompressor(config=config, quiet=quiet)

    if command is None:
        logger.info("running standalone with built-in tools: %s", ", ".join(sorted(BUILTIN_TOOL_NAMES)))
        await _serve(build_proxy_server(None, None, compressor))
    else:
        params = StdioServerParameters(
            command=command,
            args=list(args),
            # Pass our whole environment through: MCP clients put API tokens in the
            # env of the configured command (us), and the upstream server needs them.
            env=dict(os.environ),
        )
        async with AsyncExitStack() as stack:
            read, write = await stack.enter_async_context(stdio_client(params))
            upstream = await stack.enter_async_context(ClientSession(read, write))
            init_result = await upstream.initialize()
            server_info = _field(init_result, "server_info", "serverInfo")
            logger.info(
                "connected to upstream server %r (%s)",
                getattr(server_info, "name", "?"),
                " ".join([command, *args]),
            )
            await _serve(build_proxy_server(init_result, _make_forwarder(upstream), compressor))

    logger.info(
        "session ended: %d tool calls, ~%d tokens saved",
        compressor.stats.calls,
        compressor.stats.total_saved,
    )


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="mcp-slim",
        description=(
            "Wrap a stdio MCP server and compress what it sends to the model. "
            "Without a command, run standalone with the built-in slim_fetch/slim_extract tools."
        ),
        usage="mcp-slim [--config PATH] [--quiet] [--verbose] [-- <command> [args...]]",
        epilog="Example: mcp-slim -- npx -y @modelcontextprotocol/server-github",
    )
    parser.add_argument("--config", metavar="PATH", help="path to a .mcpslim.json file")
    parser.add_argument("-q", "--quiet", action="store_true", help="don't append the tokens-saved footer")
    parser.add_argument("-v", "--verbose", action="store_true", help="log debug output to stderr")
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def parse_args(argv: Sequence[str]) -> tuple[argparse.Namespace, list[str]]:
    """Split ``argv`` at the first ``--`` into mcp-slim options and the target command.

    An empty target means standalone mode.
    """
    argv = list(argv)
    if "--" in argv:
        split = argv.index("--")
        own, target = argv[:split], argv[split + 1 :]
    else:
        own, target = argv, []
    parser = _build_parser()
    ns, extra = parser.parse_known_args(own)
    if extra and not target:
        # Allow `mcp-slim my-server --flag` without `--` as long as the command
        # comes after mcp-slim's own options.
        first = next((i for i, a in enumerate(own) if a == extra[0]), 0)
        if own[first].startswith("-"):
            parser.error(f"unrecognized arguments: {' '.join(extra)}")
        ns = parser.parse_args(own[:first])
        target = own[first:]
    elif extra:
        parser.error(f"unrecognized arguments: {' '.join(extra)}")
    return ns, target


def main(argv: Sequence[str] | None = None) -> None:
    ns, target = parse_args(sys.argv[1:] if argv is None else argv)

    # Logging must never touch stdout: it carries the JSON-RPC stream.
    logging.basicConfig(
        stream=sys.stderr,
        level=logging.DEBUG if ns.verbose else logging.INFO,
        format="[mcp-slim] %(levelname)s %(message)s",
        force=True,  # some SDK versions install their own root handler on import
    )
    if not ns.verbose:
        # Keep the SDK's own per-request chatter out of the client's log panel.
        logging.getLogger("mcp").setLevel(logging.WARNING)

    try:
        config = load_config(ns.config)
    except ConfigError as exc:
        print(f"mcp-slim: {exc}", file=sys.stderr)
        sys.exit(2)

    command: str | None = None
    args: list[str] = []
    if target:
        command, args = target[0], target[1:]
        if shutil.which(command) is None and not os.path.exists(command):
            print(f"mcp-slim: command not found: {command}", file=sys.stderr)
            sys.exit(127)
    elif not flag(config, "builtin_tools"):
        print(
            "mcp-slim: nothing to serve: give a command to wrap (mcp-slim -- <command>) "
            "or enable builtin_tools",
            file=sys.stderr,
        )
        sys.exit(2)

    try:
        anyio.run(run_proxy, command, args, config, ns.quiet)
    except KeyboardInterrupt:
        pass
    except Exception as exc:  # surface a readable error instead of a traceback on stdout
        logger.debug("fatal error", exc_info=True)
        print(f"mcp-slim: {type(exc).__name__}: {exc}", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()
