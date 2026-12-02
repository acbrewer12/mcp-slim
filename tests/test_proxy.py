"""End-to-end tests: a real MCP client talks to mcp-slim over stdio.

In proxy mode mcp-slim wraps ``fake_server.py``; in standalone mode it serves only
its built-in tools.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("mcp")

import mcp.types as types  # noqa: E402
from mcp import ClientSession, StdioServerParameters  # noqa: E402
from mcp.client.stdio import stdio_client  # noqa: E402

from mcp_slim.server import (  # noqa: E402
    TERSE_INSTRUCTIONS,
    UNCHANGED_NOTE,
    ResultCompressor,
    parse_args,
)

FAKE_SERVER = str(Path(__file__).with_name("fake_server.py"))


def proxy_params(*flags: str, standalone: bool = False, env: dict[str, str] | None = None) -> StdioServerParameters:
    args = ["-m", "mcp_slim.server", *flags]
    if not standalone:
        args += ["--", sys.executable, FAKE_SERVER]
    return StdioServerParameters(command=sys.executable, args=args, env={**os.environ, **(env or {})})


def config_flags(tmp_path: Path, **config) -> tuple[str, str]:
    path = tmp_path / "mcpslim.json"
    path.write_text(json.dumps(config))
    return "--config", str(path)


def texts(result) -> list[str]:
    return [block.text for block in result.content if isinstance(block, types.TextContent)]


def is_error(result) -> bool:
    return bool(getattr(result, "is_error", None) or getattr(result, "isError", None))


def input_schema(tool) -> dict:
    return getattr(tool, "input_schema", None) or tool.inputSchema


async def run_session(params, fn):
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            return init, await fn(session)


async def list_all_tools(session) -> list:
    tools, cursor = [], None
    while True:
        page = await session.send_request(*_list_tools_request(cursor))
        tools += page.tools
        cursor = getattr(page, "next_cursor", None) or getattr(page, "nextCursor", None)
        if not cursor:
            return tools


def _list_tools_request(cursor):
    """Build a raw tools/list request that works on both SDK generations."""
    params = types.PaginatedRequestParams(cursor=cursor) if cursor else None
    request = types.ListToolsRequest(method="tools/list", params=params)
    if not hasattr(types.ListToolsRequest, "name_param") and hasattr(types, "ClientRequest"):
        request = types.ClientRequest(request)  # SDK 1.x
    return request, types.ListToolsResult


async def noop(session):
    return None


# --------------------------------------------------------------------------- #
# Proxy basics
# --------------------------------------------------------------------------- #


async def test_proxy_mirrors_upstream_identity_and_capabilities():
    init, _ = await run_session(proxy_params(), noop)
    info = getattr(init, "server_info", None) or init.serverInfo
    assert info.name == "fake-github"
    assert info.version == "9.9.9"
    assert init.instructions.startswith("Fake GitHub server for tests.")
    assert init.capabilities.tools is not None
    assert init.capabilities.resources is not None
    assert init.capabilities.prompts is not None


async def test_call_tool_is_compressed_with_footer():
    _, result = await run_session(proxy_params(), lambda s: s.call_tool("list_issues", {"count": 3}))
    body, footer = texts(result)
    issues = json.loads(body)
    assert len(issues) == 3
    assert "node_id" not in body and "avatar_url" not in body and "followers_url" not in body
    assert issues[0]["html_url"] == "https://github.com/acme/rocket/issues/1"
    assert "\n" not in body  # minified
    assert footer.startswith("[mcp-slim: saved ~") and "session total" in footer


async def test_footer_reports_cumulative_session_savings():
    async def go(session):
        first = await session.call_tool("list_issues", {"count": 2})
        second = await session.call_tool("list_issues", {"count": 3})
        return texts(first)[-1], texts(second)[-1]

    _, (first, second) = await run_session(proxy_params(), go)
    saved_1 = int(first.split("saved ~")[1].split()[0].replace(",", ""))
    saved_2 = int(second.split("saved ~")[1].split()[0].replace(",", ""))
    total = int(second.split("session total ~")[1].rstrip("]").replace(",", ""))
    assert total == saved_1 + saved_2


async def test_quiet_flag_disables_footer():
    _, result = await run_session(proxy_params("--quiet"), lambda s: s.call_tool("list_issues", {"count": 3}))
    assert len(texts(result)) == 1
    assert "mcp-slim" not in texts(result)[0]


async def test_incompressible_output_passes_through_without_footer():
    _, result = await run_session(proxy_params(), lambda s: s.call_tool("echo", {"text": "hi"}))
    assert texts(result) == ["hi"]


async def test_tool_error_flag_is_preserved():
    _, result = await run_session(proxy_params(), lambda s: s.call_tool("boom", {}))
    assert is_error(result)
    assert texts(result) == ["it broke"]


async def test_upstream_jsonrpc_errors_are_forwarded():
    async def go(session):
        try:
            await session.call_tool("does-not-exist", {})
        except Exception as exc:  # McpError (1.x) / MCPError (2.x)
            return exc
        return None

    _, exc = await run_session(proxy_params(), go)
    assert exc is not None and "does-not-exist" in str(exc)


async def test_list_tools_forwards_pagination_cursor():
    async def go(session):
        first = await session.send_request(*_list_tools_request(None))
        second = await session.send_request(*_list_tools_request("page2"))
        return first, second

    _, (first, second) = await run_session(proxy_params(), go)
    # Built-in tools are appended to the first page only.
    assert [t.name for t in first.tools] == ["list_issues", "echo", "slim_fetch", "slim_extract"]
    assert (getattr(first, "next_cursor", None) or first.nextCursor) == "page2"
    assert [t.name for t in second.tools] == ["search_code", "leak", "boom"]


async def test_stdout_carries_only_jsonrpc():
    """Everything mcp-slim prints to stdout must be a JSON-RPC message."""
    requests = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}},
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
        {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "list_issues", "arguments": {"count": 2}}},
    ]
    proc = subprocess.Popen(
        [sys.executable, "-m", "mcp_slim.server", "--verbose", "--", sys.executable, FAKE_SERVER],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
    )
    lines = []
    for req in requests:
        proc.stdin.write(json.dumps(req) + "\n")
        proc.stdin.flush()
        if "id" in req:
            lines.append(proc.stdout.readline())
    rest, stderr = proc.communicate(timeout=20)  # closes stdin -> proxy shuts down
    lines += [line for line in rest.splitlines() if line.strip()]

    assert proc.returncode == 0, stderr
    for line in lines:
        assert json.loads(line)["jsonrpc"] == "2.0"
    assert json.loads(lines[1])["id"] == 2
    assert "[mcp-slim]" in stderr  # logs went to stderr


# --------------------------------------------------------------------------- #
# New features in proxy mode
# --------------------------------------------------------------------------- #


async def test_tool_schemas_and_descriptions_are_slimmed():
    _, tools = await run_session(proxy_params(), list_all_tools)
    tool = next(t for t in tools if t.name == "search_code")
    schema = input_schema(tool)
    assert len(tool.description) <= 120 and tool.description.endswith("…")
    assert "$schema" not in schema and "title" not in schema
    assert schema["properties"]["q"] == {"type": "string", "description": "Search query"}
    assert schema["properties"]["title"] == {"type": "string"}  # a property *named* title survives
    assert schema["properties"]["per_page"] == {"type": "integer", "minimum": 1, "maximum": 100}
    assert schema["required"] == ["q"]


async def test_slim_schemas_can_be_disabled(tmp_path):
    _, tools = await run_session(proxy_params(*config_flags(tmp_path, slim_schemas=False)), list_all_tools)
    schema = input_schema(next(t for t in tools if t.name == "search_code"))
    assert schema["$schema"].startswith("http://json-schema.org")
    assert schema["properties"]["per_page"]["default"] == 30


async def test_resource_descriptions_and_contents_are_slimmed():
    async def go(session):
        return await session.list_resources(), await session.read_resource("file:///readme.md")

    _, (resources, content) = await run_session(proxy_params(), go)
    assert len(resources.resources[0].description) <= 120
    assert content.contents[0].text == "# Readme\n\nhello"


async def test_prompts_are_forwarded_and_compressed():
    async def go(session):
        return await session.list_prompts(), await session.get_prompt("triage", {"n": "7"})

    _, (prompts, prompt) = await run_session(proxy_params(), go)
    assert [p.name for p in prompts.prompts] == ["triage"]
    assert prompt.messages[0].content.text == "Triage issue 7\n\nBe thorough."


async def test_secrets_are_redacted_from_tool_results():
    _, result = await run_session(proxy_params(), lambda s: s.call_tool("leak", {}))
    assert texts(result)[0] == "config:\n  token: [REDACTED:github_token]\n  user: octocat"


async def test_secret_redaction_can_be_disabled(tmp_path):
    _, result = await run_session(proxy_params(*config_flags(tmp_path, redact_secrets=False)), lambda s: s.call_tool("leak", {}))
    assert "ghp_A1b2C3d4E5" in texts(result)[0]


async def test_identical_repeat_call_is_deduplicated():
    async def go(session):
        first = await session.call_tool("list_issues", {"count": 3})
        second = await session.call_tool("list_issues", {"count": 3})
        different_args = await session.call_tool("list_issues", {"count": 2})
        return first, second, different_args

    _, (first, second, different_args) = await run_session(proxy_params("--quiet"), go)
    assert len(json.loads(texts(first)[0])) == 3
    assert texts(second) == [UNCHANGED_NOTE]
    assert len(json.loads(texts(different_args)[0])) == 2


async def test_dedupe_can_be_disabled(tmp_path):
    async def go(session):
        await session.call_tool("list_issues", {"count": 3})
        return await session.call_tool("list_issues", {"count": 3})

    _, second = await run_session(proxy_params("--quiet", *config_flags(tmp_path, dedupe_calls=False)), go)
    assert len(json.loads(texts(second)[0])) == 3


async def test_terse_mode_appends_instructions():
    init, _ = await run_session(proxy_params(), noop)
    assert init.instructions == f"Fake GitHub server for tests.\n\n{TERSE_INSTRUCTIONS}"


async def test_terse_mode_can_be_disabled(tmp_path):
    init, _ = await run_session(proxy_params(*config_flags(tmp_path, terse_mode=False)), noop)
    assert init.instructions == "Fake GitHub server for tests."


async def test_builtin_tools_can_be_disabled(tmp_path):
    _, tools = await run_session(proxy_params(*config_flags(tmp_path, builtin_tools=False)), list_all_tools)
    assert not {t.name for t in tools} & {"slim_fetch", "slim_extract"}


async def test_builtin_fetch_through_proxy(http_server):
    env = {"MCPSLIM_ALLOW_PRIVATE_URLS": "1"}
    _, result = await run_session(
        proxy_params("--quiet", env=env), lambda s: s.call_tool("slim_fetch", {"url": f"{http_server}/article.html"})
    )
    assert not is_error(result)
    assert "Rockets need fuel." in texts(result)[0]


# --------------------------------------------------------------------------- #
# Standalone mode
# --------------------------------------------------------------------------- #


async def test_standalone_mode_serves_builtin_tools(http_server):
    env = {"MCPSLIM_ALLOW_PRIVATE_URLS": "1"}

    async def go(session):
        tools = await session.list_tools()
        fetched = await session.call_tool("slim_fetch", {"url": f"{http_server}/article.html"})
        extracted = await session.call_tool("slim_extract", {"url": f"{http_server}/article.html", "query": "launch window"})
        unknown = await session.call_tool("nope", {})
        return tools, fetched, extracted, unknown

    init, (tools, fetched, extracted, unknown) = await run_session(proxy_params(standalone=True, env=env), go)
    info = getattr(init, "server_info", None) or init.serverInfo
    assert info.name == "mcp-slim"
    assert init.capabilities.tools is not None
    assert init.capabilities.resources is None
    assert [t.name for t in tools.tools] == ["slim_fetch", "slim_extract"]

    page = texts(fetched)[0]
    assert "Rockets need fuel." in page and "<p>" not in page and "trackEvent" not in page and "color:" not in page

    passage = texts(extracted)[0]
    assert "launch window" in passage.lower()
    assert "Rockets need fuel." not in passage

    assert is_error(unknown) and "Unknown tool" in texts(unknown)[0]


async def test_standalone_fetch_refuses_private_addresses_by_default(http_server):
    env = {"MCPSLIM_ALLOW_PRIVATE_URLS": ""}
    _, result = await run_session(
        proxy_params(standalone=True, env=env), lambda s: s.call_tool("slim_fetch", {"url": f"{http_server}/article.html"})
    )
    assert is_error(result)
    assert "non-public address" in texts(result)[0]


def test_standalone_without_builtins_exits_with_error(tmp_path):
    proc = subprocess.run(
        [sys.executable, "-m", "mcp_slim.server", *config_flags(tmp_path, builtin_tools=False)],
        capture_output=True, text=True, timeout=20,
    )
    assert proc.returncode == 2
    assert proc.stdout == ""
    assert "nothing to serve" in proc.stderr


# --------------------------------------------------------------------------- #
# CLI and unit-level checks
# --------------------------------------------------------------------------- #


class TestCli:
    def test_parse_args_with_separator(self):
        ns, target = parse_args(["--quiet", "--config", "x.json", "--", "npx", "-y", "server", "--quiet"])
        assert ns.quiet and ns.config == "x.json"
        assert target == ["npx", "-y", "server", "--quiet"]

    def test_parse_args_without_separator(self):
        ns, target = parse_args(["--quiet", "uvx", "mcp-server-git", "--repository", "."])
        assert ns.quiet
        assert target == ["uvx", "mcp-server-git", "--repository", "."]

    def test_no_command_means_standalone(self):
        ns, target = parse_args(["--quiet"])
        assert ns.quiet and target == []
        assert parse_args([])[1] == []
        assert parse_args(["--"])[1] == []

    def test_unknown_option_is_rejected(self):
        with pytest.raises(SystemExit):
            parse_args(["--bogus"])


class TestResultCompressor:
    @staticmethod
    def result(text: str, is_error: bool = False):
        return types.CallToolResult.model_validate({"content": [{"type": "text", "text": text}], "isError": is_error})

    def test_footer_only_when_savings_exceed_its_own_cost(self):
        out = ResultCompressor().apply("t", self.result("a\n\n\n\nb   "))
        assert [b.text for b in out.content] == ["a\n\nb"]

    def test_skip_tools_bypasses_compression(self):
        result = self.result(json.dumps({"a": None, "b": 1}, indent=2))
        out = ResultCompressor(config={"skip_tools": ["raw_*"]}).apply("raw_dump", result)
        assert out is result
        out = ResultCompressor(config={"skip_tools": ["raw_*"]}).apply("list", result)
        assert out.content[0].text == '{"b":1}'

    def test_dedupe_requires_same_arguments_and_same_output(self):
        rc = ResultCompressor(quiet=True)
        payload = json.dumps([{"id": i, "node_id": "x"} for i in range(50)], indent=2)
        assert rc.apply("t", self.result(payload), {"a": 1}).content[0].text != UNCHANGED_NOTE
        assert rc.apply("t", self.result(payload), {"a": 1}).content[0].text == UNCHANGED_NOTE
        # Whitespace-only differences compress to the same output, so still deduped.
        assert rc.apply("t", self.result(payload + "  "), {"a": 1}).content[0].text == UNCHANGED_NOTE
        # Same arguments, different output: sent in full, and becomes the new baseline.
        changed = payload.replace('"id": 0', '"id": 999')
        assert rc.apply("t", self.result(changed), {"a": 1}).content[0].text != UNCHANGED_NOTE
        assert rc.apply("t", self.result(payload), {"a": 1}).content[0].text != UNCHANGED_NOTE
        # Argument order doesn't matter.
        rc.apply("u", self.result(payload), {"x": 1, "y": 2})
        assert rc.apply("u", self.result(payload), {"y": 2, "x": 1}).content[0].text == UNCHANGED_NOTE

    def test_dedupe_counts_savings_and_skips_errors(self):
        rc = ResultCompressor(quiet=True)
        payload = "x" * 4000
        rc.apply("t", self.result(payload), {})
        before = rc.stats.total_saved
        rc.apply("t", self.result(payload), {})
        assert rc.stats.total_saved - before > 900
        rc.apply("e", self.result("failed", is_error=True), {})
        assert rc.apply("e", self.result("failed", is_error=True), {}).content[0].text == "failed"
