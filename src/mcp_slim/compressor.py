"""Payload compression for MCP tool responses.

The public entry point is :func:`compress_payload`, which takes the raw text of a
tool result and returns a smaller, semantically equivalent version plus an
estimate of the tokens saved.

* JSON payloads are parsed, pruned (empty values and noisy metadata keys),
  capped (huge arrays, giant strings) and re-serialised with minimal separators.
* Anything else is treated as plain text / Markdown: runs of blank lines are
  collapsed and trailing whitespace is removed, while fenced code blocks are left
  byte-for-byte intact.
* Leaked credentials (GitHub tokens, ``sk-`` API keys, AWS access keys, Bearer
  headers, PEM private keys) are redacted first, so they never reach the model.

:func:`compress_schema` separately slims the JSON Schemas and descriptions that
``tools/list`` sends on every turn.

The module has no third-party dependencies, so it can be imported and tested
without the MCP SDK.
"""

from __future__ import annotations

import json
import logging
import os
import re
from dataclasses import dataclass
from fnmatch import fnmatchcase
from pathlib import Path
from typing import Any, Mapping

__all__ = [
    "CONFIG_FILENAME",
    "DEFAULT_CONFIG",
    "ConfigError",
    "compress_payload",
    "compress_schema",
    "estimate_tokens",
    "load_config",
    "redact_secrets",
]

logger = logging.getLogger(__name__)

CONFIG_FILENAME = ".mcpslim.json"
CONFIG_ENV_VAR = "MCPSLIM_CONFIG"

#: Keys that carry no information for an LLM in typical GitHub / Linear / REST
#: payloads. Entries are matched against dict keys with shell-style globs.
DEFAULT_IGNORE_KEYS: tuple[str, ...] = (
    "avatar_url",
    "gravatar_id",
    "node_id",
    "*_url",  # GitHub hypermedia: followers_url, events_url, comments_url, ...
    "_links",
    "etag",
    "__typename",
)

#: Keys that are never removed by the ignore rules above. ``html_url`` is the
#: human-facing link that is usually worth keeping; the rest are ``*_url`` keys
#: that tend to be the actual payload rather than API hypermedia.
DEFAULT_KEEP_KEYS: tuple[str, ...] = (
    "html_url",
    "web_url",
    "download_url",
    "image_url",
)

#: Feature switches. All default to on; set any of them to ``false`` in
#: ``.mcpslim.json`` to turn that feature off.
BOOL_FLAGS: tuple[str, ...] = (
    "redact_secrets",  # scrub credentials from every compressed payload
    "slim_schemas",  # minify tool schemas/descriptions in tools/list and resources/list
    "dedupe_calls",  # replace repeated identical tool results with a short note
    "terse_mode",  # ask the model for ultra-concise replies via server instructions
    "builtin_tools",  # expose slim_fetch / slim_extract
    "use_default_keys",  # start from DEFAULT_IGNORE_KEYS / DEFAULT_KEEP_KEYS
)

DEFAULT_CONFIG: dict[str, Any] = {
    "ignore_keys": list(DEFAULT_IGNORE_KEYS),
    "keep_keys": list(DEFAULT_KEEP_KEYS),
    "max_str_len": 1500,
    "max_list_len": 50,
    "max_desc_len": 120,
    **{flag: True for flag in BOOL_FLAGS},
}

_KNOWN_KEYS = frozenset(
    {"ignore_keys", "keep_keys", "max_str_len", "max_list_len", "max_desc_len", "skip_tools", *BOOL_FLAGS}
)


def flag(config: Mapping[str, Any] | None, name: str) -> bool:
    """Return a feature switch from ``config``, falling back to its default (on)."""
    return bool((config or {}).get(name, DEFAULT_CONFIG[name]))

_CHARS_PER_TOKEN = 4

_TRUNCATED_STR = "…[+{n} chars truncated by mcp-slim]"
_TRUNCATED_LIST = "…[+{n} more items truncated by mcp-slim]"

_FENCE_RE = re.compile(r"^ {0,3}(`{3,}|~{3,})")


class ConfigError(ValueError):
    """Raised when a ``.mcpslim.json`` file is malformed."""


# --------------------------------------------------------------------------- #
# Configuration
# --------------------------------------------------------------------------- #


@dataclass(frozen=True)
class _Rules:
    ignore_keys: tuple[str, ...]
    keep_keys: tuple[str, ...]
    max_str_len: int
    max_list_len: int
    redact: bool = True

    def drops(self, key: str) -> bool:
        if any(fnmatchcase(key, pattern) for pattern in self.keep_keys):
            return False
        return any(fnmatchcase(key, pattern) for pattern in self.ignore_keys)


def _str_list(value: Any, name: str) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ConfigError(f"{name!r} must be a list of strings")
    return value


def _non_negative_int(value: Any, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise ConfigError(f"{name!r} must be a non-negative integer (0 disables the limit)")
    return value


def _rules_from(config: Mapping[str, Any] | None) -> _Rules:
    """Merge a (possibly partial) user config over the defaults."""
    config = config or {}
    use_defaults = config.get("use_default_keys", True)
    ignore = list(DEFAULT_IGNORE_KEYS) if use_defaults else []
    keep = list(DEFAULT_KEEP_KEYS) if use_defaults else []
    # When a caller passes a full config (e.g. DEFAULT_CONFIG) the lists may
    # repeat the defaults; dict.fromkeys de-duplicates while keeping order.
    ignore += config.get("ignore_keys", [])
    keep += config.get("keep_keys", [])
    return _Rules(
        ignore_keys=tuple(dict.fromkeys(ignore)),
        keep_keys=tuple(dict.fromkeys(keep)),
        max_str_len=int(config.get("max_str_len", DEFAULT_CONFIG["max_str_len"])),
        max_list_len=int(config.get("max_list_len", DEFAULT_CONFIG["max_list_len"])),
        redact=flag(config, "redact_secrets"),
    )


def validate_config(raw: Any) -> dict[str, Any]:
    """Validate a decoded ``.mcpslim.json`` object and return it as a dict."""
    if not isinstance(raw, dict):
        raise ConfigError("the config file must contain a JSON object")
    for key in raw:
        if key not in _KNOWN_KEYS:
            logger.warning("mcp-slim: ignoring unknown config key %r", key)
    config: dict[str, Any] = {}
    for key in ("ignore_keys", "keep_keys", "skip_tools"):
        if key in raw:
            config[key] = _str_list(raw[key], key)
    for key in ("max_str_len", "max_list_len", "max_desc_len"):
        if key in raw:
            config[key] = _non_negative_int(raw[key], key)
    for key in BOOL_FLAGS:
        if key in raw:
            if not isinstance(raw[key], bool):
                raise ConfigError(f"{key!r} must be true or false")
            config[key] = raw[key]
    return config


def load_config(path: str | os.PathLike[str] | None = None) -> dict[str, Any]:
    """Load compression rules.

    Resolution order: the explicit ``path``; the ``MCPSLIM_CONFIG`` environment
    variable; ``./.mcpslim.json``; ``~/.mcpslim.json``. An explicit path that does
    not exist is an error; missing implicit files are silently skipped and an
    empty config (all defaults) is returned.
    """
    if path is not None:
        candidates = [Path(path).expanduser()]
        required = True
    elif os.environ.get(CONFIG_ENV_VAR):
        candidates = [Path(os.environ[CONFIG_ENV_VAR]).expanduser()]
        required = True
    else:
        candidates = [Path.cwd() / CONFIG_FILENAME, Path.home() / CONFIG_FILENAME]
        required = False

    for candidate in candidates:
        if not candidate.is_file():
            continue
        try:
            raw = json.loads(candidate.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise ConfigError(f"could not read {candidate}: {exc}") from exc
        logger.debug("mcp-slim: loaded config from %s", candidate)
        return validate_config(raw)

    if required:
        raise ConfigError(f"config file not found: {candidates[0]}")
    return {}


# --------------------------------------------------------------------------- #
# Token estimation
# --------------------------------------------------------------------------- #


def estimate_tokens(text: str) -> int:
    """Cheap, dependency-free token estimate (≈4 characters per token).

    This tracks real BPE tokenizers closely enough for reporting savings; it is
    not meant for billing.
    """
    if not text:
        return 0
    return max(1, (len(text) + _CHARS_PER_TOKEN - 1) // _CHARS_PER_TOKEN)


# --------------------------------------------------------------------------- #
# Secret redaction
# --------------------------------------------------------------------------- #

# (pattern, replacement). Patterns are deliberately specific to keep false
# positives low: each needs a known prefix plus a realistic amount of entropy.
_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(
            r"-----BEGIN (?:[A-Z0-9]+ )*PRIVATE KEY-----.*?-----END (?:[A-Z0-9]+ )*PRIVATE KEY-----",
            re.DOTALL,
        ),
        "[REDACTED:private_key]",
    ),
    (re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,255}\b"), "[REDACTED:github_token]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,255}\b"), "[REDACTED:github_token]"),
    (re.compile(r"\bsk-[A-Za-z0-9][A-Za-z0-9_-]{19,}"), "[REDACTED:api_key]"),
    (re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED:aws_access_key]"),
    (re.compile(r"\b(Bearer)\s+[A-Za-z0-9._~+/-]{8,}=*", re.IGNORECASE), r"\1 [REDACTED]"),
)


def redact_secrets(text: str) -> str:
    """Replace common credentials in ``text`` with ``[REDACTED:<kind>]`` markers.

    Covers GitHub tokens (``ghp_``, ``gho_``, ``ghu_``, ``ghs_``, ``ghr_``,
    ``github_pat_``), OpenAI/Anthropic-style ``sk-`` keys, AWS access key IDs
    (``AKIA``/``ASIA``), ``Bearer <token>`` values and PEM private key blocks.
    """
    if not text:
        return text
    for pattern, replacement in _SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


# --------------------------------------------------------------------------- #
# JSON compression
# --------------------------------------------------------------------------- #


def _is_empty(value: Any) -> bool:
    # Note: False and 0 are meaningful and are never treated as empty.
    return value is None or (isinstance(value, (str, list, dict)) and len(value) == 0)


def _prune(value: Any, rules: _Rules) -> Any:
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for key, child in value.items():
            if rules.drops(key):
                continue
            child = _prune(child, rules)
            if _is_empty(child):
                continue
            out[key] = child
        return out

    if isinstance(value, list):
        # Items inside lists are recursed into but never dropped for being empty:
        # positional data (table rows, coordinates, ...) must keep its shape.
        items = value
        overflow = 0
        if rules.max_list_len and len(items) > rules.max_list_len:
            overflow = len(items) - rules.max_list_len
            items = items[: rules.max_list_len]
        pruned = [_prune(item, rules) for item in items]
        if overflow:
            pruned.append(_TRUNCATED_LIST.format(n=overflow))
        return pruned

    if isinstance(value, str):
        if rules.redact:
            value = redact_secrets(value)
        if rules.max_str_len and len(value) > rules.max_str_len:
            return value[: rules.max_str_len] + _TRUNCATED_STR.format(n=len(value) - rules.max_str_len)

    return value


def _try_parse_json(text: str) -> tuple[bool, Any]:
    stripped = text.strip()
    if not stripped or stripped[0] not in "[{":
        return False, None
    try:
        return True, json.loads(stripped)
    except (json.JSONDecodeError, RecursionError):
        return False, None


def _compress_json(data: Any, rules: _Rules) -> str:
    pruned = _prune(data, rules)
    return json.dumps(pruned, separators=(",", ":"), ensure_ascii=False)


# --------------------------------------------------------------------------- #
# Plain text / Markdown compression
# --------------------------------------------------------------------------- #


def _compress_text(text: str) -> str:
    """Collapse blank-line runs and trailing whitespace outside fenced code blocks."""
    lines = text.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    out: list[str] = []
    fence: str | None = None  # the opening fence marker while inside a code block
    blank_run = 0

    for line in lines:
        match = _FENCE_RE.match(line)
        if fence is not None:
            out.append(line)  # inside a code block: keep verbatim
            if match and match.group(1)[0] == fence[0] and len(match.group(1)) >= len(fence):
                if not line.strip()[len(match.group(1)) :].strip():
                    fence = None
            continue

        if match:
            fence = match.group(1)
            blank_run = 0
            out.append(line.rstrip())
            continue

        stripped = line.rstrip()
        if not stripped:
            blank_run += 1
            if blank_run > 1:
                continue
            # A hard line break right before a blank line does nothing; drop it.
            if out and out[-1].endswith("  ") and out[-1].strip():
                out[-1] = out[-1].rstrip()
            out.append("")
            continue

        blank_run = 0
        # Two or more trailing spaces are a Markdown hard line break; keep exactly two.
        trailing = line[len(stripped) :]
        if trailing.startswith("  ") and "\t" not in trailing:
            stripped += "  "
        out.append(stripped)

    # Drop leading/trailing blank lines (but never touch an unterminated code block).
    while out and out[0] == "":
        out.pop(0)
    if fence is None:
        while out and out[-1] == "":
            out.pop()
        if out:
            out[-1] = out[-1].rstrip()
    return "\n".join(out)


# --------------------------------------------------------------------------- #
# JSON Schema minification
# --------------------------------------------------------------------------- #

#: Annotation keywords that help humans and doc generators but not tool calling.
_SCHEMA_DROP = frozenset({"$schema", "title", "examples", "default"})

#: Keywords whose value is a map of *names* to sub-schemas. The names are user
#: data (a property may well be called "title" or "default") and must survive.
_SCHEMA_MAPS = frozenset({"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"})


def truncate_description(text: str, max_len: int) -> str:
    """Shorten ``text`` to at most ``max_len`` characters, ending in an ellipsis."""
    if not max_len or len(text) <= max_len:
        return text
    cut = text[: max_len - 1].rstrip()
    # Prefer breaking on a word boundary when one is reasonably close.
    space = cut.rfind(" ")
    if space >= max_len * 0.6:
        cut = cut[:space].rstrip(" ,;:-")
    return cut + "…"


def compress_schema(schema: Any, max_desc_len: int = 120) -> Any:
    """Return a slimmer copy of a JSON Schema for tool definitions.

    Recursively removes ``$schema``, ``title``, ``examples`` and ``default``,
    and truncates ``description`` strings longer than ``max_desc_len``
    characters (``0`` disables truncation). Property names are never touched,
    even when a property is called ``title`` or ``default``. The input is not
    modified.
    """
    if isinstance(schema, list):
        return [compress_schema(item, max_desc_len) for item in schema]
    if not isinstance(schema, dict):
        return schema

    out: dict[str, Any] = {}
    for key, value in schema.items():
        if key in _SCHEMA_DROP:
            continue
        if key in _SCHEMA_MAPS and isinstance(value, dict):
            out[key] = {name: compress_schema(sub, max_desc_len) for name, sub in value.items()}
        elif key == "description" and isinstance(value, str):
            out[key] = truncate_description(value, max_desc_len)
        elif key in ("enum", "const", "required"):
            out[key] = value  # literal data, not sub-schemas
        else:
            out[key] = compress_schema(value, max_desc_len)
    return out


# --------------------------------------------------------------------------- #
# Public API
# --------------------------------------------------------------------------- #


def compress_payload(raw_text: str, config: Mapping[str, Any] | None = None) -> tuple[str, int]:
    """Compress a tool response.

    Args:
        raw_text: The text content returned by an MCP tool.
        config: Optional rules, typically from :func:`load_config`. Missing keys
            fall back to :data:`DEFAULT_CONFIG`.

    Returns:
        ``(compressed_text, estimated_tokens_saved)``. If compression would not
        make the payload smaller, the original text (still secret-redacted when
        ``redact_secrets`` is on) is returned.
    """
    if not raw_text:
        return raw_text, 0

    rules = _rules_from(config)
    # Redaction is never optional once enabled: even when compression doesn't
    # pay off, the text we hand back must be the redacted one.
    baseline = redact_secrets(raw_text) if rules.redact else raw_text

    is_json, data = _try_parse_json(raw_text)
    try:
        compressed = _compress_json(data, rules) if is_json else _compress_text(baseline)
    except RecursionError:  # pathologically deep JSON: skip structural compression
        logger.warning("mcp-slim: payload too deeply nested to compress; passing through")
        compressed = baseline

    result = compressed if len(compressed) < len(baseline) else baseline
    return result, max(estimate_tokens(raw_text) - estimate_tokens(result), 0)
