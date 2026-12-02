"""Shared fixtures: a throwaway local HTTP server for the built-in fetch tools."""

from __future__ import annotations

import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Iterator

import pytest

ARTICLE = """<!doctype html>
<html><head><title>Rocket blog</title>
<style>body { color: red; }</style>
<script>window.trackEvent('view');</script></head>
<body>
<nav><a href="/">Home</a> | <a href="/about">About</a></nav>
<article>
<h1>Building rockets</h1>
<p>Rockets need fuel.</p>
<p>The launch window for the next mission opens in March, weather permitting.</p>
<!-- a comment that should vanish -->
<p>Engines are tested on the ground first &amp; then in flight.</p>
<script type="module">alert('x')</script>
</article>
</body></html>
"""


class _Handler(BaseHTTPRequestHandler):
    routes = {
        "/article.html": (200, "text/html; charset=utf-8", ARTICLE.encode()),
        "/data.json": (200, "application/json", b'{"a": 1, "b": null}'),
        "/big.txt": (200, "text/plain", b"x" * 50_000),
        "/image.png": (200, "image/png", b"\x89PNG\r\n"),
    }

    def do_GET(self) -> None:  # noqa: N802 (http.server API)
        if self.path.startswith("/redirect"):
            target = self.path.split("to=", 1)[1]
            self.send_response(302)
            self.send_header("Location", target)
            self.end_headers()
            return
        status, content_type, body = self.routes.get(self.path, (404, "text/plain", b"not found"))
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args: object) -> None:  # keep test output quiet
        pass


@pytest.fixture(scope="session")
def http_server() -> Iterator[str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()
