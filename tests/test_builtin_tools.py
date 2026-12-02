"""Unit tests for the built-in slim_fetch / slim_extract tools."""

from __future__ import annotations

import pytest

from mcp_slim.builtin_tools import (
    EXTRACT_BUDGET_CHARS,
    FetchError,
    check_url,
    fetch_text,
    html_to_text,
    run_builtin_tool,
    select_passages,
)

PUBLIC = "93.184.216.34"


def resolver_for(mapping: dict[str, str]):
    def resolve(host: str, port: int) -> list[str]:
        return [mapping.get(host, PUBLIC)]

    return resolve


@pytest.fixture
def allow_private(monkeypatch):
    monkeypatch.setenv("MCPSLIM_ALLOW_PRIVATE_URLS", "1")


@pytest.fixture(autouse=True)
def _no_private_by_default(monkeypatch):
    monkeypatch.delenv("MCPSLIM_ALLOW_PRIVATE_URLS", raising=False)


# --------------------------------------------------------------------------- #
# URL safety (SSRF guard)
# --------------------------------------------------------------------------- #


class TestCheckUrl:
    def test_public_http_and_https_are_allowed(self):
        resolve = resolver_for({})
        assert check_url("https://example.com/a?b=1", resolve) == "https://example.com/a?b=1"
        assert check_url("http://example.com", resolve) == "http://example.com"

    @pytest.mark.parametrize("url", ["file:///etc/passwd", "ftp://example.com/x", "gopher://x", "javascript:alert(1)", "example.com"])
    def test_non_http_schemes_are_refused(self, url):
        with pytest.raises(FetchError, match="only http"):
            check_url(url, resolver_for({}))

    @pytest.mark.parametrize(
        "address",
        [
            "127.0.0.1",  # loopback
            "10.0.0.5",  # RFC 1918
            "172.16.3.4",
            "192.168.1.1",
            "169.254.169.254",  # cloud metadata (link-local)
            "100.64.0.1",  # carrier-grade NAT
            "0.0.0.0",
            "224.0.0.1",  # multicast
            "::1",
            "fd00::1",  # unique local
            "fe80::1",  # link-local
            "::ffff:127.0.0.1",  # IPv4-mapped loopback
            "2002:7f00:1::",  # 6to4 wrapping 127.0.0.1
        ],
    )
    def test_non_public_addresses_are_refused(self, address):
        with pytest.raises(FetchError, match="non-public"):
            check_url("http://internal.example/", resolver_for({"internal.example": address}))

    def test_any_private_answer_is_enough_to_refuse(self):
        def resolve(host, port):
            return [PUBLIC, "10.0.0.1"]

        with pytest.raises(FetchError, match="non-public"):
            check_url("http://mixed.example/", resolve)

    def test_ip_literals_are_checked(self):
        def resolve(host, port):
            return [host]

        with pytest.raises(FetchError):
            check_url("http://169.254.169.254/latest/meta-data/", resolve)
        with pytest.raises(FetchError):
            check_url("http://[::1]:8080/", resolve)

    def test_embedded_credentials_are_refused(self):
        with pytest.raises(FetchError, match="credentials"):
            check_url("https://user:pass@example.com/", resolver_for({}))

    def test_allow_private_env_var_lifts_the_address_check(self, allow_private):
        assert check_url("http://127.0.0.1:9/x", resolver_for({}))

    def test_allow_private_env_var_still_enforces_scheme(self, allow_private):
        with pytest.raises(FetchError):
            check_url("file:///etc/passwd", resolver_for({}))


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #


class TestFetch:
    def test_local_server_is_refused_without_opt_in(self, http_server):
        with pytest.raises(FetchError, match="non-public"):
            fetch_text(f"{http_server}/article.html")

    def test_html_is_cleaned(self, http_server, allow_private):
        page = fetch_text(f"{http_server}/article.html")
        assert page.content_type == "text/html"
        assert "Rockets need fuel." in page.text
        assert "Engines are tested on the ground first & then in flight." in page.text
        for junk in ("<p>", "trackEvent", "color: red", "alert(", "a comment that should vanish", "Rocket blog"):
            assert junk not in page.text

    def test_json_is_returned_as_text(self, http_server, allow_private):
        assert fetch_text(f"{http_server}/data.json").text == '{"a": 1, "b": null}'

    def test_response_size_is_capped(self, http_server, allow_private):
        page = fetch_text(f"{http_server}/big.txt", max_bytes=1000)
        assert page.truncated and len(page.text) == 1000

    def test_binary_content_is_refused(self, http_server, allow_private):
        with pytest.raises(FetchError, match="unsupported content type"):
            fetch_text(f"{http_server}/image.png")

    def test_http_errors_are_reported(self, http_server, allow_private):
        with pytest.raises(FetchError, match="HTTP 404"):
            fetch_text(f"{http_server}/missing")

    def test_redirect_to_private_address_is_refused(self, http_server):
        # The resolver vouches for the test server's host, so the first hop is
        # allowed; the redirect to the metadata endpoint must still be blocked.
        resolve = resolver_for({"127.0.0.1": PUBLIC, "169.254.169.254": "169.254.169.254"})
        with pytest.raises(FetchError, match="non-public"):
            fetch_text(f"{http_server}/redirect?to=http://169.254.169.254/latest/meta-data/", resolver=resolve)

    def test_redirect_to_public_address_is_followed(self, http_server):
        resolve = resolver_for({"127.0.0.1": PUBLIC})
        page = fetch_text(f"{http_server}/redirect?to={http_server}/data.json", resolver=resolve)
        assert page.text.startswith('{"a"')


# --------------------------------------------------------------------------- #
# HTML cleaning and passage selection
# --------------------------------------------------------------------------- #


def test_html_to_text_keeps_paragraph_breaks():
    text = html_to_text("<div>One</div><p>Two &lt;3</p><ul><li>a</li><li>b</li></ul><br>end")
    assert text == "One\n\nTwo <3\n\na\n\nb\n\nend"


class TestSelectPassages:
    TEXT = "Intro about nothing.\n\nThe launch window opens in March.\n\nFuel is expensive.\n\nLaunch delays are common in winter."

    def test_matches_in_document_order_best_first(self):
        assert select_passages(self.TEXT, "launch window") == (
            "The launch window opens in March.\n\nLaunch delays are common in winter."
        )

    def test_stopwords_only_query_matches_nothing(self):
        assert select_passages(self.TEXT, "the and of") == ""

    def test_no_match(self):
        assert select_passages(self.TEXT, "submarine") == ""

    def test_budget_is_respected(self):
        text = "\n\n".join(f"rocket paragraph {i} " + "x" * 400 for i in range(30))
        result = select_passages(text, "rocket")
        assert 0 < len(result) <= EXTRACT_BUDGET_CHARS

    def test_single_huge_paragraph_is_truncated_to_budget(self):
        result = select_passages("rocket " * 2000, "rocket")
        assert len(result) <= EXTRACT_BUDGET_CHARS and result.endswith("…")


# --------------------------------------------------------------------------- #
# Tool entry point
# --------------------------------------------------------------------------- #


class TestRunBuiltinTool:
    def test_fetch(self, http_server, allow_private):
        text, is_error, saved = run_builtin_tool("slim_fetch", {"url": f"{http_server}/data.json"}, {})
        assert (text, is_error) == ('{"a":1}', False)

    def test_extract(self, http_server, allow_private):
        text, is_error, _ = run_builtin_tool(
            "slim_extract", {"url": f"{http_server}/article.html", "query": "engines tested"}, {}
        )
        assert not is_error
        assert text == "Engines are tested on the ground first & then in flight."

    def test_extract_without_match(self, http_server, allow_private):
        text, is_error, _ = run_builtin_tool("slim_extract", {"url": f"{http_server}/article.html", "query": "submarine"}, {})
        assert not is_error and text.startswith("No passages")

    @pytest.mark.parametrize(
        "name,args,message",
        [
            ("slim_fetch", {}, "Missing required argument 'url'"),
            ("slim_fetch", {"url": 42}, "Missing required argument 'url'"),
            ("slim_extract", {"url": "https://example.com"}, "Missing required argument 'query'"),
            ("slim_other", {"url": "https://example.com"}, "Unknown built-in tool"),
            ("slim_fetch", {"url": "file:///etc/passwd"}, "only http"),
        ],
    )
    def test_errors(self, name, args, message):
        text, is_error, saved = run_builtin_tool(name, args, {})
        assert is_error and message in text and saved == 0
