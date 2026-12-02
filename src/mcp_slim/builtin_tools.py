"""Built-in ``slim_fetch`` and ``slim_extract`` tools (standard library only).

Both tools fetch an http(s) URL, turn HTML into readable text and run it through
:func:`mcp_slim.compressor.compress_payload`. ``slim_extract`` also keeps only the
paragraphs that match the caller's keywords.

Because mcp-slim can be deployed on a public host, fetching is treated as
untrusted input:

* only ``http`` and ``https`` URLs are accepted;
* the host must resolve exclusively to public addresses. Loopback, private
  (RFC 1918 / ULA), link-local (including the 169.254.169.254 cloud metadata
  endpoint), multicast, reserved and unspecified addresses are refused. Every
  redirect hop is checked again;
* responses are capped at :data:`MAX_RESPONSE_BYTES` and requests time out.

Set ``MCPSLIM_ALLOW_PRIVATE_URLS=1`` to lift the address check, for example to
fetch from a local dev server. Never set it on a public deployment.
"""

from __future__ import annotations

import html
import ipaddress
import os
import re
import socket
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping

from mcp_slim import __version__
from mcp_slim.compressor import compress_payload, estimate_tokens

__all__ = [
    "BUILTIN_TOOL_NAMES",
    "BUILTIN_TOOLS",
    "FetchError",
    "check_url",
    "fetch_text",
    "html_to_text",
    "run_builtin_tool",
    "select_passages",
]

MAX_RESPONSE_BYTES = 2_000_000
TIMEOUT_SECONDS = 15
MAX_REDIRECTS = 5
EXTRACT_BUDGET_CHARS = 3000
ALLOW_PRIVATE_ENV = "MCPSLIM_ALLOW_PRIVATE_URLS"

_USER_AGENT = f"mcp-slim/{__version__} (+https://github.com/your-org/mcp-slim)"
_TEXT_TYPES = ("text/", "application/json", "application/xml", "application/xhtml+xml", "+json", "+xml")

BUILTIN_TOOLS: list[dict[str, Any]] = [
    {
        "name": "slim_fetch",
        "description": "Fetch a public http(s) URL and return its readable text, compressed (HTML tags, scripts and styles removed).",
        "inputSchema": {
            "type": "object",
            "properties": {"url": {"type": "string", "description": "http:// or https:// URL"}},
            "required": ["url"],
        },
    },
    {
        "name": "slim_extract",
        "description": "Fetch a public http(s) URL and return only the paragraphs matching the query keywords (max ~3000 chars).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "url": {"type": "string", "description": "http:// or https:// URL"},
                "query": {"type": "string", "description": "Keywords to look for"},
            },
            "required": ["url", "query"],
        },
    },
]
BUILTIN_TOOL_NAMES = frozenset(tool["name"] for tool in BUILTIN_TOOLS)


class FetchError(Exception):
    """A fetch was refused or failed; the message is safe to show the model."""


# --------------------------------------------------------------------------- #
# URL safety
# --------------------------------------------------------------------------- #

Resolver = Callable[[str, int], list[str]]


def _resolve(host: str, port: int) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except socket.gaierror as exc:
        raise FetchError(f"could not resolve host {host!r}") from exc
    return [str(info[4][0]) for info in infos]


def _is_public(address: str) -> bool:
    ip = ipaddress.ip_address(address.split("%", 1)[0])  # drop IPv6 zone ids
    if isinstance(ip, ipaddress.IPv6Address):
        mapped = ip.ipv4_mapped or ip.sixtofour
        if mapped is not None:
            ip = mapped
    return ip.is_global and not ip.is_multicast


def _private_allowed() -> bool:
    return os.environ.get(ALLOW_PRIVATE_ENV, "").strip().lower() in ("1", "true", "yes")


def check_url(url: str, resolver: Resolver = _resolve) -> str:
    """Validate ``url`` for fetching and return it, or raise :class:`FetchError`."""
    try:
        parts = urllib.parse.urlsplit(url.strip())
        port = parts.port or (443 if parts.scheme == "https" else 80)
    except ValueError as exc:
        raise FetchError(f"invalid URL: {exc}") from exc
    if parts.scheme not in ("http", "https"):
        raise FetchError("only http:// and https:// URLs are allowed")
    if not parts.hostname:
        raise FetchError("URL has no host")
    if parts.username or parts.password:
        raise FetchError("URLs with embedded credentials are not allowed")
    if _private_allowed():
        return url.strip()
    addresses = resolver(parts.hostname, port)
    if not addresses:
        raise FetchError(f"could not resolve host {parts.hostname!r}")
    for address in addresses:
        if not _is_public(address):
            raise FetchError(f"refusing to fetch {parts.hostname!r}: it resolves to a non-public address")
    return url.strip()


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    max_redirections = MAX_REDIRECTS

    def __init__(self, resolver: Resolver) -> None:
        super().__init__()
        self._resolver = resolver

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        check_url(urllib.parse.urljoin(req.full_url, newurl), self._resolver)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


# --------------------------------------------------------------------------- #
# Fetching and cleaning
# --------------------------------------------------------------------------- #


@dataclass
class FetchedPage:
    url: str
    content_type: str
    text: str
    truncated: bool


def fetch_text(
    url: str,
    *,
    max_bytes: int = MAX_RESPONSE_BYTES,
    timeout: float = TIMEOUT_SECONDS,
    resolver: Resolver = _resolve,
) -> FetchedPage:
    """Fetch ``url`` safely and return its decoded text (HTML converted to text)."""
    url = check_url(url, resolver)
    opener = urllib.request.build_opener(_SafeRedirectHandler(resolver))
    request = urllib.request.Request(url, headers={"User-Agent": _USER_AGENT, "Accept": "text/html,text/*,application/json;q=0.9,*/*;q=0.1"})
    try:
        with opener.open(request, timeout=timeout) as response:
            content_type = response.headers.get("Content-Type", "")
            media_type = content_type.split(";", 1)[0].strip().lower()
            if media_type and not any(t in media_type for t in _TEXT_TYPES):
                raise FetchError(f"unsupported content type {media_type!r} (only text, HTML, JSON and XML)")
            body = response.read(max_bytes + 1)
            charset = response.headers.get_content_charset() or "utf-8"
            final_url = response.geturl()
    except FetchError:
        raise
    except urllib.error.HTTPError as exc:
        raise FetchError(f"HTTP {exc.code} {exc.reason} from {url}") from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        if isinstance(reason, FetchError):  # raised by the redirect check
            raise reason from exc
        raise FetchError(f"could not fetch {url}: {reason}") from exc
    except (TimeoutError, socket.timeout) as exc:
        raise FetchError(f"timed out fetching {url}") from exc

    truncated = len(body) > max_bytes
    try:
        text = body[:max_bytes].decode(charset, errors="replace")
    except LookupError:  # unknown charset name
        text = body[:max_bytes].decode("utf-8", errors="replace")

    if "html" in media_type or (not media_type and re.match(r"\s*<(!doctype|html)", text, re.I)):
        text = html_to_text(text)
    return FetchedPage(url=final_url, content_type=media_type, text=text, truncated=truncated)


_DROP_BLOCKS = re.compile(r"<(script|style|noscript|template|svg|head)\b[^>]*>.*?</\1\s*>", re.I | re.S)
_COMMENTS = re.compile(r"<!--.*?-->", re.S)
_BREAKS = re.compile(
    r"<(?:br|hr)\b[^>]*>|</?(?:p|div|section|article|main|header|footer|nav|aside|li|ul|ol|tr|table|"
    r"h[1-6]|blockquote|pre|figure|figcaption|dd|dt|dl)\b[^>]*>",
    re.I,
)
_TAGS = re.compile(r"<[^>]+>")


def html_to_text(markup: str) -> str:
    """Strip scripts, styles and tags from HTML, keeping paragraph breaks."""
    text = _COMMENTS.sub(" ", markup)
    text = _DROP_BLOCKS.sub(" ", text)
    text = _BREAKS.sub("\n\n", text)
    text = _TAGS.sub(" ", text)
    text = html.unescape(text)
    lines = (re.sub(r"[ \t\r\f\v\xa0]+", " ", line).strip() for line in text.split("\n"))
    return re.sub(r"\n{3,}", "\n\n", "\n".join(lines)).strip()


# --------------------------------------------------------------------------- #
# Passage selection
# --------------------------------------------------------------------------- #

_STOPWORDS = frozenset(
    "a an and are as at be by for from how in is it of on or the to what when where which who why with "
    "does do did can about into this that these those".split()
)


def _keywords(query: str) -> list[str]:
    words = re.findall(r"[\w][\w.+#-]*", query.lower())
    return list(dict.fromkeys(w for w in words if w not in _STOPWORDS and len(w) > 1))


def select_passages(text: str, query: str, budget: int = EXTRACT_BUDGET_CHARS) -> str:
    """Return the paragraphs of ``text`` that best match ``query``, within ``budget`` chars.

    Paragraphs are ranked by how many distinct keywords they contain (then by
    total hits) and returned in their original document order.
    """
    keywords = _keywords(query)
    if not keywords:
        return ""
    paragraphs = [p.strip() for p in re.split(r"\n\s*\n", text) if p.strip()]
    scored = []
    for index, para in enumerate(paragraphs):
        lower = para.lower()
        distinct = sum(1 for k in keywords if k in lower)
        if distinct:
            hits = sum(lower.count(k) for k in keywords)
            scored.append((distinct, hits, index, para))

    chosen: list[tuple[int, str]] = []
    used = 0
    for _, _, index, para in sorted(scored, key=lambda s: (-s[0], -s[1], s[2])):
        room = budget - used
        if room <= 0:
            break
        if len(para) > room:
            if chosen:  # skip big paragraphs once something is selected; smaller ones may fit
                continue
            para = para[: room - 1].rstrip() + "…"
        chosen.append((index, para))
        used += len(para) + 2
    return "\n\n".join(para for _, para in sorted(chosen))


# --------------------------------------------------------------------------- #
# Tool entry point
# --------------------------------------------------------------------------- #


def run_builtin_tool(
    name: str, arguments: Mapping[str, Any] | None, config: Mapping[str, Any]
) -> tuple[str, bool, int]:
    """Run a built-in tool synchronously.

    Returns ``(text, is_error, estimated_tokens_saved)``, where the savings are
    measured against the raw page text. This blocks on network I/O; call it
    from a worker thread.
    """
    arguments = arguments or {}
    url = arguments.get("url")
    if not isinstance(url, str) or not url.strip():
        return "Missing required argument 'url'.", True, 0
    if name == "slim_extract":
        query = arguments.get("query")
        if not isinstance(query, str) or not query.strip():
            return "Missing required argument 'query'.", True, 0
    elif name != "slim_fetch":
        return f"Unknown built-in tool {name!r}.", True, 0

    try:
        page = fetch_text(url)
    except FetchError as exc:
        return f"{name} error: {exc}", True, 0

    if name == "slim_fetch":
        selected = page.text
        if page.truncated:
            selected += f"\n\n[response truncated at {MAX_RESPONSE_BYTES:,} bytes]"
    else:
        selected = select_passages(page.text, arguments["query"])
        if not selected:
            return f"No passages on {page.url} matched: {arguments['query']}", False, 0

    text, _ = compress_payload(selected, config)
    if not text.strip():
        text = f"{page.url} returned no readable text."
    return text, False, max(estimate_tokens(page.text) - estimate_tokens(text), 0)
