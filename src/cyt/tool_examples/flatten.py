"""Flatten populated tool args into json_path → value pairs."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass
from itertools import pairwise
from typing import Any


@dataclass(frozen=True)
class FlattenedExample:
    json_path: str
    value: str
    value_type: str


_PATH_PREFIX = "inputSchema.properties"

REDACTED_VALUE = "<redacted>"

# Known credential shapes, matched anywhere inside a string value (a token may sit in a
# curl command, a header map, a connection string, ...).
_SECRET_VALUE_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bsk-[A-Za-z0-9_-]{16,}"),  # OpenAI / Anthropic / OpenRouter style
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}"),  # GitHub tokens
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{20,}"),
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),  # Slack
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),  # AWS access key id
    # Real bearer tokens carry digits; this keeps prose ("bearer instrument") out.
    re.compile(r"(?i)\bbearer\s+(?=[A-Za-z._~+/=-]*[0-9])[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\beyJ[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}\.[A-Za-z0-9_-]{5,}"),  # JWT
)
# Runs of base64/url-safe characters long enough to be a key (found inside URLs,
# connection strings, JSON, ...).
_CANDIDATE_TOKEN = re.compile(r"[A-Za-z0-9+/_=-]{32,}")
_HEX_TOKEN = re.compile(r"^[0-9a-fA-F]{32,}$")
_DIGIT_RUN = re.compile(r"[0-9]+")
_MIN_TOKEN_ENTROPY_BITS = 4.0
# Random base64 switches between lower/upper/digit on ~60% of adjacent characters;
# paths and identifiers (``/Users/Me/Projects2024/app/v2``) stay well below this.
_MIN_CLASS_SWITCH_RATIO = 0.4


def _shannon_entropy(text: str) -> float:
    counts = Counter(text)
    total = len(text)
    return -sum((n / total) * math.log2(n / total) for n in counts.values())


def _class_switch_ratio(token: str) -> float:
    classes = [0 if c.islower() else 1 if c.isupper() else 2 for c in token if c.isalnum()]
    switches = sum(a != b for a, b in pairwise(classes))
    return switches / max(1, len(classes) - 1)


def _token_looks_random(token: str) -> bool:
    """Long hex, or long base64-like text mixing cases and digits with high entropy."""
    if _HEX_TOKEN.match(token):
        return True
    # Digits scattered in 2+ runs: identifiers like ``fetchItemsByAccountId2024`` keep
    # their digits together, random tokens rarely do.
    has_classes = (
        any(c.islower() for c in token)
        and any(c.isupper() for c in token)
        and len(_DIGIT_RUN.findall(token)) >= 2
    )
    return (
        has_classes
        and _shannon_entropy(token) >= _MIN_TOKEN_ENTROPY_BITS
        and _class_switch_ratio(token) >= _MIN_CLASS_SWITCH_RATIO
    )


def value_looks_secret(text: str) -> bool:
    """True when *text* contains a credential-shaped token (value-based redaction)."""
    if any(pattern.search(text) for pattern in _SECRET_VALUE_PATTERNS):
        return True
    return any(_token_looks_random(token) for token in _CANDIDATE_TOKEN.findall(text))


def _value_type(value: object) -> str:
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "boolean"
    if isinstance(value, int) and not isinstance(value, bool):
        return "integer"
    if isinstance(value, float):
        return "number"
    if isinstance(value, str):
        return "string"
    return type(value).__name__


def _serialize_value(value: object) -> str | None:
    if value is None:
        return "null"
    if isinstance(value, (bool, int, float, str)):
        return json.dumps(value, ensure_ascii=False)
    return None


def _should_skip_value(value: object) -> bool:
    if value is None:
        return False
    if isinstance(value, str) and not value.strip():
        return True
    if isinstance(value, (list, dict)) and not value:
        return True
    return False


def _key_redacted(key: str, patterns: tuple[re.Pattern[str], ...]) -> bool:
    for pattern in patterns:
        if pattern.search(key):
            return True
    return False


def flatten_args(
    args: dict[str, Any],
    *,
    redact_key_patterns: tuple[re.Pattern[str], ...] = (),
) -> list[FlattenedExample]:
    """Flatten top-level tool args into json_path rows."""
    out: list[FlattenedExample] = []
    _walk_object(args, _PATH_PREFIX, out, redact_key_patterns)
    return out


def _walk_object(
    obj: dict[str, Any],
    prefix: str,
    out: list[FlattenedExample],
    redact_patterns: tuple[re.Pattern[str], ...],
) -> None:
    for key, value in obj.items():
        if _key_redacted(str(key), redact_patterns):
            continue
        path = f"{prefix}.{key}"
        _walk_value(value, path, out, redact_patterns)


def _walk_value(
    value: object,
    path: str,
    out: list[FlattenedExample],
    redact_patterns: tuple[re.Pattern[str], ...],
) -> None:
    if isinstance(value, dict):
        if _should_skip_value(value):
            return
        _walk_object(value, path, out, redact_patterns)
        return
    if isinstance(value, list):
        if _should_skip_value(value):
            return
        array_path = f"{path}.items[]"
        for item in value:
            if isinstance(item, dict):
                _walk_object(item, f"{path}.items[].properties", out, redact_patterns)
            else:
                _walk_scalar(item, array_path, out)
        return
    _walk_scalar(value, path, out)


def _walk_scalar(value: object, path: str, out: list[FlattenedExample]) -> None:
    if _should_skip_value(value):
        return
    if isinstance(value, str) and value_looks_secret(value):
        return
    serialized = _serialize_value(value)
    if serialized is None:
        return
    out.append(
        FlattenedExample(
            json_path=path,
            value=serialized,
            value_type=_value_type(value),
        ),
    )


def redact_args(
    args: dict[str, Any],
    *,
    redact_key_patterns: tuple[re.Pattern[str], ...] = (),
) -> dict[str, Any]:
    """Copy of *args* for storage: secret-named keys and secret-shaped strings masked.

    The structure (keys, list lengths) is kept so stored call examples stay valid
    against the tool schema; only the sensitive values become :data:`REDACTED_VALUE`.
    """
    result = _redact_node(args, redact_key_patterns)
    return result if isinstance(result, dict) else {}


def _redact_node(node: object, patterns: tuple[re.Pattern[str], ...]) -> object:
    if isinstance(node, dict):
        return {
            key: REDACTED_VALUE
            if _key_redacted(str(key), patterns)
            else _redact_node(value, patterns)
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_redact_node(item, patterns) for item in node]
    if isinstance(node, str) and value_looks_secret(node):
        return REDACTED_VALUE
    return node
