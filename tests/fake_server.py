"""A tiny, dependency-free MCP server used as the upstream in end-to-end tests.

It speaks raw newline-delimited JSON-RPC over stdio, so it behaves the same no
matter which version of the ``mcp`` SDK is installed, and it returns the kind of
bloated, pretty-printed GitHub-style JSON that mcp-slim is built to shrink.
"""

from __future__ import annotations

import json
import sys
from typing import Any

PROTOCOL_VERSION = "2025-06-18"


def _user(login: str) -> dict[str, Any]:
    base = f"https://api.github.com/users/{login}"
    return {
        "login": login,
        "id": 1,
        "node_id": "MDQ6VXNlcjE=",
        "avatar_url": f"https://avatars.githubusercontent.com/{login}",
        "gravatar_id": "",
        "url": base,
        "html_url": f"https://github.com/{login}",
        "followers_url": f"{base}/followers",
        "following_url": f"{base}/following{{/other_user}}",
        "repos_url": f"{base}/repos",
        "site_admin": False,
    }


def _issue(n: int) -> dict[str, Any]:
    return {
        "number": n,
        "title": f"Issue {n}",
        "node_id": f"I_{n}",
        "html_url": f"https://github.com/acme/rocket/issues/{n}",
        "comments_url": f"https://api.github.com/repos/acme/rocket/issues/{n}/comments",
        "user": _user("octocat"),
        "labels": [],
        "assignee": None,
        "milestone": None,
        "body": "",
        "comments": 0,
        "locked": False,
    }


TOOLS = [
    {
        "name": "list_issues",
        "description": "List issues",
        "inputSchema": {"type": "object", "properties": {"count": {"type": "integer"}}},
    },
    {
        "name": "echo",
        "description": "Echo text back",
        "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
    },
    {
        "name": "search_code",
        "title": "Search code",
        "description": "Search for code across all repositories you can access. " * 6,
        "inputSchema": {
            "$schema": "http://json-schema.org/draft-07/schema#",
            "title": "SearchCodeArgs",
            "type": "object",
            "properties": {
                "q": {"type": "string", "title": "Query", "description": "Search query", "examples": ["foo"]},
                "title": {"type": "string", "default": "untitled"},
                "per_page": {"type": "integer", "default": 30, "minimum": 1, "maximum": 100},
            },
            "required": ["q"],
        },
    },
    {
        "name": "leak",
        "description": "Returns text containing a credential",
        "inputSchema": {"type": "object", "properties": {}},
    },
    {
        "name": "boom",
        "description": "Always fails",
        "inputSchema": {"type": "object", "properties": {}},
    },
]


def call_tool(name: str, args: dict[str, Any]) -> dict[str, Any]:
    if name == "list_issues":
        issues = [_issue(n) for n in range(1, int(args.get("count", 3)) + 1)]
        return {"content": [{"type": "text", "text": json.dumps(issues, indent=2)}]}
    if name == "echo":
        return {"content": [{"type": "text", "text": args["text"]}]}
    if name == "search_code":
        return {"content": [{"type": "text", "text": f"results for {args.get('q')}"}]}
    if name == "leak":
        token = "ghp_" + "A1b2C3d4E5" * 4
        return {"content": [{"type": "text", "text": f"config:\n  token: {token}\n  user: octocat"}]}
    if name == "boom":
        return {"content": [{"type": "text", "text": "it broke"}], "isError": True}
    raise KeyError(name)


def handle(method: str, params: dict[str, Any]) -> dict[str, Any]:
    if method == "initialize":
        return {
            "protocolVersion": params.get("protocolVersion", PROTOCOL_VERSION),
            "capabilities": {"tools": {}, "resources": {}, "prompts": {}},
            "serverInfo": {"name": "fake-github", "version": "9.9.9"},
            "instructions": "Fake GitHub server for tests.",
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        # Two pages, to prove cursors are forwarded untouched.
        if params.get("cursor") == "page2":
            return {"tools": TOOLS[2:]}
        return {"tools": TOOLS[:2], "nextCursor": "page2"}
    if method == "tools/call":
        return call_tool(params["name"], params.get("arguments") or {})
    if method == "resources/list":
        return {
            "resources": [
                {
                    "uri": "file:///readme.md",
                    "name": "readme",
                    "mimeType": "text/markdown",
                    "description": "The project readme, which explains everything in great detail. " * 5,
                }
            ]
        }
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        text = "# Readme\n\n\n\nhello   \n"
        return {"contents": [{"uri": params["uri"], "mimeType": "text/markdown", "text": text}]}
    if method == "prompts/list":
        return {"prompts": [{"name": "triage", "description": "Triage an issue", "arguments": [{"name": "n"}]}]}
    if method == "prompts/get":
        n = (params.get("arguments") or {}).get("n", "?")
        text = f"Triage issue {n}\n\n\n\n\nBe thorough.   "
        return {"messages": [{"role": "user", "content": {"type": "text", "text": text}}]}
    raise LookupError(method)


def main() -> None:
    for line in sys.stdin:
        if not line.strip():
            continue
        msg = json.loads(line)
        if "id" not in msg or "method" not in msg:
            continue  # notifications and responses need no reply
        try:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "result": handle(msg["method"], msg.get("params") or {})}
        except LookupError as exc:
            reply = {"jsonrpc": "2.0", "id": msg["id"], "error": {"code": -32601, "message": f"unknown: {exc}"}}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
