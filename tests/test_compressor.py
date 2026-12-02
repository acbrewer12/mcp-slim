"""Unit tests for mcp_slim.compressor."""

from __future__ import annotations

import json

import pytest

from mcp_slim.compressor import (
    BOOL_FLAGS,
    DEFAULT_CONFIG,
    ConfigError,
    compress_payload,
    compress_schema,
    estimate_tokens,
    load_config,
    redact_secrets,
    truncate_description,
)


def slim(data, config=None):
    """Compress a Python object (as pretty JSON) and decode the result."""
    text, _ = compress_payload(json.dumps(data, indent=2), config or {})
    return json.loads(text)


# --------------------------------------------------------------------------- #
# JSON pruning
# --------------------------------------------------------------------------- #


class TestJsonPruning:
    def test_strips_empty_values_recursively(self):
        data = {"a": None, "b": "", "c": [], "d": {}, "e": {"f": None, "g": {"h": ""}}, "keep": 1}
        assert slim(data) == {"keep": 1}

    def test_preserves_falsy_but_meaningful_values(self):
        data = {"zero": 0, "false": False, "float": 0.0, "space": " "}
        assert slim(data) == data

    def test_empty_items_inside_lists_are_kept_for_positional_safety(self):
        data = {"row": [1, None, "", 3], "nested": [{"a": None, "b": 2}]}
        assert slim(data) == {"row": [1, None, "", 3], "nested": [{"b": 2}]}

    def test_strips_default_noisy_github_keys(self):
        user = {
            "login": "octocat",
            "id": 1,
            "node_id": "MDQ6VXNlcjE=",
            "avatar_url": "https://avatars.githubusercontent.com/u/1",
            "gravatar_id": "",
            "followers_url": "https://api.github.com/users/octocat/followers",
            "events_url": "https://api.github.com/users/octocat/events{/privacy}",
            "html_url": "https://github.com/octocat",
            "_links": {"self": {"href": "https://api.github.com/..."}},
            "etag": 'W/"abc"',
            "__typename": "User",
        }
        assert slim(user) == {"login": "octocat", "id": 1, "html_url": "https://github.com/octocat"}

    def test_default_keep_keys_survive_the_url_glob(self):
        data = {"download_url": "https://x/file.zip", "image_url": "https://x/a.png", "repos_url": "https://x"}
        assert slim(data) == {"download_url": "https://x/file.zip", "image_url": "https://x/a.png"}

    def test_minifies_separators(self):
        text, saved = compress_payload(json.dumps({"a": 1, "b": [1, 2]}, indent=4), {})
        assert text == '{"a":1,"b":[1,2]}'
        assert saved > 0

    def test_keeps_unicode_readable(self):
        text, _ = compress_payload(json.dumps({"msg": "héllo 🚀"}, indent=2), {})
        assert "héllo 🚀" in text

    def test_caps_long_arrays_with_note(self):
        result = slim({"items": list(range(120))})
        items = result["items"]
        assert items[:50] == list(range(50))
        assert len(items) == 51
        assert "70 more items" in items[-1]

    def test_truncates_giant_strings_with_note(self):
        result = slim({"body": "x" * 5000})
        assert result["body"].startswith("x" * 1500)
        assert "3500 chars truncated" in result["body"]
        assert len(result["body"]) < 1600

    def test_top_level_array(self):
        data = [{"id": 1, "node_id": "x", "title": "t", "labels": []}] * 2
        assert slim(data) == [{"id": 1, "title": "t"}] * 2

    def test_dict_emptied_by_pruning_is_removed(self):
        assert slim({"meta": {"etag": "x", "node_id": "y"}, "id": 1}) == {"id": 1}

    def test_whole_payload_pruned_to_empty_object(self):
        text, _ = compress_payload(json.dumps({"a": None, "etag": "x"}, indent=2), {})
        assert text == "{}"


# --------------------------------------------------------------------------- #
# Config overrides
# --------------------------------------------------------------------------- #


class TestConfigOverrides:
    def test_custom_ignore_keys_extend_defaults(self):
        data = {"id": 1, "internal": "x", "node_id": "y", "debug_trace": "z"}
        assert slim(data, {"ignore_keys": ["internal", "debug_*"]}) == {"id": 1}

    def test_keep_keys_override_ignore_rules(self):
        data = {"node_id": "abc", "avatar_url": "https://a", "repos_url": "https://r"}
        assert slim(data, {"keep_keys": ["node_id", "avatar_url"]}) == {"node_id": "abc", "avatar_url": "https://a"}

    def test_use_default_keys_false_disables_builtin_rules(self):
        data = {"node_id": "abc", "html_url": "h", "secret": "s"}
        assert slim(data, {"use_default_keys": False, "ignore_keys": ["secret"]}) == {"node_id": "abc", "html_url": "h"}

    def test_custom_limits(self):
        result = slim({"items": list(range(10)), "s": "abcdefghij"}, {"max_list_len": 3, "max_str_len": 4})
        assert result["items"][:3] == [0, 1, 2] and "7 more items" in result["items"][3]
        assert result["s"].startswith("abcd") and "6 chars truncated" in result["s"]

    def test_zero_disables_limits(self):
        result = slim({"items": list(range(500)), "s": "y" * 10_000}, {"max_list_len": 0, "max_str_len": 0})
        assert result["items"] == list(range(500))
        assert result["s"] == "y" * 10_000

    def test_default_config_dict_is_accepted(self):
        assert slim({"id": 1, "node_id": "x"}, DEFAULT_CONFIG) == {"id": 1}

    def test_load_config_from_explicit_path(self, tmp_path):
        path = tmp_path / "custom.json"
        path.write_text(json.dumps({"ignore_keys": ["internal"], "max_list_len": 5}))
        config = load_config(path)
        assert config == {"ignore_keys": ["internal"], "max_list_len": 5}
        assert slim({"internal": 1, "id": 2}, config) == {"id": 2}

    def test_load_config_discovers_file_in_cwd(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("MCPSLIM_CONFIG", raising=False)
        (tmp_path / ".mcpslim.json").write_text(json.dumps({"keep_keys": ["node_id"]}))
        assert load_config() == {"keep_keys": ["node_id"]}

    def test_load_config_from_env_var(self, tmp_path, monkeypatch):
        path = tmp_path / "env.json"
        path.write_text(json.dumps({"max_str_len": 10}))
        monkeypatch.setenv("MCPSLIM_CONFIG", str(path))
        assert load_config() == {"max_str_len": 10}

    def test_load_config_missing_implicit_file_returns_defaults(self, tmp_path, monkeypatch):
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("HOME", str(tmp_path))
        monkeypatch.delenv("MCPSLIM_CONFIG", raising=False)
        assert load_config() == {}

    def test_load_config_missing_explicit_file_raises(self, tmp_path):
        with pytest.raises(ConfigError, match="not found"):
            load_config(tmp_path / "nope.json")

    @pytest.mark.parametrize(
        "content",
        [
            "not json",
            "[1, 2]",
            '{"ignore_keys": "node_id"}',
            '{"keep_keys": [1]}',
            '{"max_str_len": -1}',
            '{"max_list_len": "50"}',
            '{"max_list_len": true}',
            '{"use_default_keys": "no"}',
            '{"redact_secrets": 1}',
            '{"slim_schemas": "true"}',
            '{"dedupe_calls": null}',
            '{"terse_mode": "off"}',
            '{"builtin_tools": []}',
            '{"max_desc_len": -5}',
        ],
    )
    def test_load_config_rejects_invalid_files(self, tmp_path, content):
        path = tmp_path / ".mcpslim.json"
        path.write_text(content)
        with pytest.raises(ConfigError):
            load_config(path)

    def test_feature_flags_load_and_default_to_true(self, tmp_path):
        assert set(BOOL_FLAGS) >= {"redact_secrets", "slim_schemas", "dedupe_calls", "terse_mode", "builtin_tools"}
        assert all(DEFAULT_CONFIG[name] is True for name in BOOL_FLAGS)
        path = tmp_path / ".mcpslim.json"
        path.write_text(json.dumps({name: False for name in BOOL_FLAGS} | {"max_desc_len": 80}))
        config = load_config(path)
        assert config == {name: False for name in BOOL_FLAGS} | {"max_desc_len": 80}

    def test_unknown_keys_warn_but_load(self, tmp_path, caplog):
        path = tmp_path / ".mcpslim.json"
        path.write_text(json.dumps({"max_str_len": 9, "colour": "blue"}))
        assert load_config(path) == {"max_str_len": 9}
        assert "colour" in caplog.text


# --------------------------------------------------------------------------- #
# Plain text / Markdown
# --------------------------------------------------------------------------- #


class TestPlainText:
    def test_collapses_blank_lines_and_trailing_whitespace(self):
        text, saved = compress_payload("Hello   \t\n\n\n\n\nWorld \n\n\n", {})
        assert text == "Hello\n\nWorld"
        assert saved >= 0

    def test_code_blocks_are_preserved_verbatim(self):
        block = "```python\ndef f():   \n\n\n\n    return 1  \n```"
        raw = f"Intro\n\n\n\n{block}\n\n\n\nOutro   "
        text, _ = compress_payload(raw, {})
        assert block in text
        assert text == f"Intro\n\n{block}\n\nOutro"

    def test_tilde_fences_and_longer_fences(self):
        raw = "~~~\na   \n\n\n~~~\n\n\n````md\n```\nnot a close   \n```\n\n\n````"
        text, _ = compress_payload(raw, {})
        assert "~~~\na   \n\n\n~~~" in text
        assert "````md\n```\nnot a close   \n```\n\n\n````" in text

    def test_unterminated_code_block_is_left_alone(self):
        raw = "Text\n\n\n```\ncode   \n\n\n\n"
        text, _ = compress_payload(raw, {})
        assert text.endswith("```\ncode   \n\n\n\n")

    def test_markdown_hard_line_break_is_kept(self):
        text, _ = compress_payload("line one    \nline two\n\n\n", {})
        assert text == "line one  \nline two"

    def test_windows_line_endings(self):
        text, _ = compress_payload("a  \r\n\r\n\r\n\r\nb\r\n", {})
        assert text == "a\n\nb"

    def test_text_that_merely_looks_like_json_is_handled_as_text(self):
        raw = "{not: valid json}\n\n\n\nmore"
        text, _ = compress_payload(raw, {})
        assert text == "{not: valid json}\n\nmore"


# --------------------------------------------------------------------------- #
# Edge cases
# --------------------------------------------------------------------------- #


class TestEdgeCases:
    def test_empty_string(self):
        assert compress_payload("", {}) == ("", 0)

    def test_already_minimal_payload_is_returned_unchanged(self):
        assert compress_payload('{"a":1}', {}) == ('{"a":1}', 0)
        assert compress_payload("short text", {}) == ("short text", 0)

    def test_json_scalars_are_treated_as_text(self):
        assert compress_payload("42", {}) == ("42", 0)
        assert compress_payload('"hi"', {}) == ('"hi"', 0)

    def test_none_config_uses_defaults(self):
        text, _ = compress_payload(json.dumps({"node_id": "x", "id": 1}, indent=2), None)
        assert text == '{"id":1}'

    def test_deeply_nested_json_does_not_crash(self):
        raw = "[" * 5000 + "]" * 5000
        text, saved = compress_payload(raw, {})
        assert isinstance(text, str) and saved >= 0

    def test_tokens_saved_matches_estimate(self):
        raw = json.dumps({"items": [{"id": i, "node_id": "x" * 20} for i in range(20)]}, indent=2)
        text, saved = compress_payload(raw, {})
        assert saved == estimate_tokens(raw) - estimate_tokens(text)
        assert saved > 0

    def test_estimate_tokens(self):
        assert estimate_tokens("") == 0
        assert estimate_tokens("a") == 1
        assert estimate_tokens("abcd") == 1
        assert estimate_tokens("abcde") == 2

    def test_output_is_valid_json_with_key_order_preserved(self):
        data = {"z": 1, "a": {"y": 2, "b": 3}}
        text, _ = compress_payload(json.dumps(data, indent=2), {})
        assert list(json.loads(text)) == ["z", "a"]


# --------------------------------------------------------------------------- #
# Secret redaction
# --------------------------------------------------------------------------- #

GH_TOKEN = "ghp_" + "Zx9" * 12
PEM = "-----BEGIN RSA PRIVATE KEY-----\nMIIEowIBAAKCAQEA0abc\nQ29mZmVl\n-----END RSA PRIVATE KEY-----"


class TestRedactSecrets:
    @pytest.mark.parametrize(
        "secret,marker",
        [
            (GH_TOKEN, "[REDACTED:github_token]"),
            ("gho_" + "a" * 36, "[REDACTED:github_token]"),
            ("ghs_" + "B" * 36, "[REDACTED:github_token]"),
            ("ghu_" + "c1" * 18, "[REDACTED:github_token]"),
            ("ghr_" + "D2" * 18, "[REDACTED:github_token]"),
            ("github_pat_11ABCDEFG0" + "x" * 60, "[REDACTED:github_token]"),
            ("sk-proj-" + "Ab1_" * 10, "[REDACTED:api_key]"),
            ("sk-ant-api03-" + "Zz9-" * 20, "[REDACTED:api_key]"),
            ("sk-" + "a" * 48, "[REDACTED:api_key]"),
            ("AKIAIOSFODNN7EXAMPLE", "[REDACTED:aws_access_key]"),
            ("ASIAIOSFODNN7EXAMPLE", "[REDACTED:aws_access_key]"),
            (PEM, "[REDACTED:private_key]"),
            ("-----BEGIN OPENSSH PRIVATE KEY-----\nb3Blbn\n-----END OPENSSH PRIVATE KEY-----", "[REDACTED:private_key]"),
            ("-----BEGIN PRIVATE KEY-----\nMIIE\n-----END PRIVATE KEY-----", "[REDACTED:private_key]"),
        ],
    )
    def test_known_secret_shapes(self, secret, marker):
        out = redact_secrets(f"before {secret} after")
        assert out == f"before {marker} after"

    def test_bearer_header_keeps_scheme(self):
        assert redact_secrets("Authorization: Bearer eyJhbGciOi.J9eyJzdWIi.Oi_xyz") == "Authorization: Bearer [REDACTED]"
        assert redact_secrets("authorization: bearer abcdefgh12345678==") == "authorization: bearer [REDACTED]"

    @pytest.mark.parametrize(
        "text",
        [
            "a task-oriented risk-assessment framework",
            "ghp_short",
            "sk-short",
            "AKIA1234",
            "Bearer token",  # too short to be a credential
            "-----BEGIN PUBLIC KEY-----\nMIIB\n-----END PUBLIC KEY-----",
            "commit 3f2a9c8 by octocat",
        ],
    )
    def test_ordinary_text_is_untouched(self, text):
        assert redact_secrets(text) == text

    def test_redacted_inside_json_strings(self):
        raw = json.dumps({"env": {"GITHUB_TOKEN": GH_TOKEN, "KEY": PEM}, "n": None}, indent=2)
        text, _ = compress_payload(raw, {})
        assert json.loads(text) == {"env": {"GITHUB_TOKEN": "[REDACTED:github_token]", "KEY": "[REDACTED:private_key]"}}

    def test_redacted_even_when_compression_saves_nothing(self):
        text, saved = compress_payload(f"token={GH_TOKEN}", {})
        assert text == "token=[REDACTED:github_token]"
        assert saved >= 0

    def test_redaction_can_be_disabled(self):
        text, _ = compress_payload(f"token={GH_TOKEN}", {"redact_secrets": False})
        assert text == f"token={GH_TOKEN}"

    def test_deeply_nested_json_still_redacted(self):
        raw = "[" * 5000 + json.dumps(GH_TOKEN) + "]" * 5000
        text, _ = compress_payload(raw, {})
        assert GH_TOKEN not in text


# --------------------------------------------------------------------------- #
# Schema minification
# --------------------------------------------------------------------------- #


class TestCompressSchema:
    SCHEMA = {
        "$schema": "http://json-schema.org/draft-07/schema#",
        "title": "Args",
        "type": "object",
        "description": "Arguments. " * 30,
        "properties": {
            "title": {"type": "string", "title": "Title", "default": "x"},
            "default": {"type": "boolean"},
            "tags": {"type": "array", "items": {"type": "string", "examples": ["a"], "title": "Tag"}},
            "mode": {"enum": ["title", "default"], "default": "title"},
            "nested": {
                "anyOf": [{"$ref": "#/$defs/Thing"}, {"type": "null", "title": "None"}],
            },
        },
        "required": ["title", "default"],
        "$defs": {"Thing": {"title": "Thing", "type": "object", "properties": {"examples": {"type": "string"}}}},
    }

    def test_strips_annotations_but_keeps_property_names(self):
        out = compress_schema(self.SCHEMA)
        assert set(out) == {"type", "description", "properties", "required", "$defs"}
        assert out["properties"]["title"] == {"type": "string"}
        assert out["properties"]["default"] == {"type": "boolean"}
        assert out["properties"]["tags"] == {"type": "array", "items": {"type": "string"}}
        assert out["properties"]["mode"] == {"enum": ["title", "default"]}
        assert out["properties"]["nested"] == {"anyOf": [{"$ref": "#/$defs/Thing"}, {"type": "null"}]}
        assert out["required"] == ["title", "default"]
        assert out["$defs"]["Thing"] == {"type": "object", "properties": {"examples": {"type": "string"}}}

    def test_truncates_long_descriptions(self):
        out = compress_schema(self.SCHEMA, max_desc_len=50)
        assert len(out["description"]) <= 50 and out["description"].endswith("…")

    def test_zero_disables_description_truncation(self):
        assert compress_schema(self.SCHEMA, max_desc_len=0)["description"] == self.SCHEMA["description"]

    def test_does_not_mutate_input(self):
        snapshot = json.dumps(self.SCHEMA, sort_keys=True)
        compress_schema(self.SCHEMA)
        assert json.dumps(self.SCHEMA, sort_keys=True) == snapshot

    def test_non_dict_inputs_pass_through(self):
        assert compress_schema(None) is None
        assert compress_schema(True) is True
        assert compress_schema([{"title": "x", "type": "string"}]) == [{"type": "string"}]

    def test_truncate_description_prefers_word_boundaries(self):
        text = "Search issues and pull requests across every repository you have access to on GitHub"
        out = truncate_description(text, 40)
        assert len(out) <= 40 and out.endswith("…") and not out[:-1].endswith(" ")
        assert truncate_description("short", 40) == "short"
