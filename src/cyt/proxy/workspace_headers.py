"""Per-request workspace from ``X-Cyt-Workspace`` headers (proxy side lookups only).

Launchers add ``X-Cyt-Workspace`` (primary git root) and, for multi-root sessions,
``X-Cyt-Workspace-Roots`` (comma-separated, primary first). Values are
percent-encoded paths. The proxy resolves a per-request config copy from them for
tier feedback, skill-permission paths and the repo's ``.agents/cyt/config``
overlay; tool pruning stays payload-only. ``x-cyt-*`` headers are never forwarded
upstream (see :func:`strip_cyt_headers`).
"""

from __future__ import annotations

import logging
import os
import threading
import time
from collections import OrderedDict
from collections.abc import Mapping
from pathlib import Path
from typing import Any
from urllib.parse import quote, unquote

from cyt.hook.install_scope import is_user_profile_root

logger = logging.getLogger(__name__)

WORKSPACE_HEADER = "X-Cyt-Workspace"
WORKSPACE_ROOTS_HEADER = "X-Cyt-Workspace-Roots"
CYT_HEADER_PREFIX = "x-cyt-"

# Hardening against hostile/garbled headers: each header value, and the root count.
MAX_WORKSPACE_HEADER_CHARS = 8 * 1024
MAX_WORKSPACE_ROOTS = 16

_CACHE_TTL_SECONDS = 5.0
_CACHE_MAX_ENTRIES = 32

_CacheKey = tuple[str, str, str, int]
_cache: OrderedDict[_CacheKey, tuple[float, dict[str, Any], dict[str, Any]]] = OrderedDict()
_cache_lock = threading.Lock()


def encode_header_path(path: Path | str) -> str:
    """Percent-encode a path so it is HTTP-header safe (``/`` and ``:`` kept)."""
    return quote(str(path), safe="/:")


def strip_cyt_headers(headers: dict[str, str]) -> dict[str, str]:
    """Drop every ``x-cyt-*`` header (local routing hints, never sent upstream)."""
    return {k: v for k, v in headers.items() if not k.lower().startswith(CYT_HEADER_PREFIX)}


def _header(headers: Mapping[str, str], name: str) -> str:
    value = headers.get(name)
    if value is None:
        value = headers.get(name.lower())
    if value is None:
        lowered = name.lower()
        for key, candidate in headers.items():
            if key.lower() == lowered:
                value = candidate
                break
    return value.strip() if isinstance(value, str) else ""


def _is_windows() -> bool:
    from cyt.platform.compat import is_windows

    return is_windows()


def _is_network_or_device_path(text: str) -> bool:
    r"""UNC (``\\host\share``, ``//host/share``) or device (``\\?\``, ``\\.\``) path.

    Checked before any filesystem call: on Windows even ``is_dir`` on a UNC path opens an
    SMB connection (and may send NTLM credentials) to a host the header names.
    """
    return text.startswith(("\\\\", "//", "\\/", "/\\")) if _is_windows() else False


def _decode_dir(raw: str) -> Path | None:
    text = unquote(raw.strip())
    if not text or "\x00" in text:
        return None
    # Check both forms: normpath turns ``\/host/share`` into ``\\host\share``.
    normalized = os.path.normpath(text)
    if _is_network_or_device_path(text) or _is_network_or_device_path(normalized):
        logger.debug("ignoring network/device cyt workspace header path: %r", text)
        return None
    try:
        path = Path(normalized)
        if path.is_absolute() and not is_user_profile_root(path) and path.is_dir():
            return path
    except (OSError, ValueError):
        pass
    logger.debug("ignoring invalid cyt workspace header path: %r", text)
    return None


def _dedupe_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _header_within_cap(value: str, name: str) -> bool:
    if len(value) <= MAX_WORKSPACE_HEADER_CHARS:
        return True
    logger.debug("ignoring oversized %s header (%d chars)", name, len(value))
    return False


def workspace_roots_from_headers(headers: Mapping[str, str]) -> list[Path]:
    """Primary (``X-Cyt-Workspace``) then extra roots; ``[]`` without a valid primary.

    Each header is capped at :data:`MAX_WORKSPACE_HEADER_CHARS` (an oversized primary
    disables header resolution, an oversized roots header drops only the extras), the
    result at :data:`MAX_WORKSPACE_ROOTS` roots. Paths are ``normpath``-ed and deduped
    case-insensitively where the OS is; the user home and (on Windows) UNC/device paths
    are rejected.
    """
    primary_raw = _header(headers, WORKSPACE_HEADER)
    if not primary_raw or not _header_within_cap(primary_raw, WORKSPACE_HEADER):
        return []
    primary = _decode_dir(primary_raw)
    if primary is None:
        return []
    roots = [primary]
    seen = {_dedupe_key(primary)}
    roots_raw = _header(headers, WORKSPACE_ROOTS_HEADER)
    if not _header_within_cap(roots_raw, WORKSPACE_ROOTS_HEADER):
        return roots
    for part in roots_raw.split(","):
        if len(roots) >= MAX_WORKSPACE_ROOTS:
            break
        if not part.strip():
            continue
        root = _decode_dir(part)
        if root is None:
            continue
        key = _dedupe_key(root)
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots


def _resolve_uncached(
    roots: list[Path],
    agent: str,
    base_config: dict[str, Any],
) -> dict[str, Any] | None:
    from cyt.hook.workspace_config import apply_hook_workspace
    from cyt_client.rules_file import PRIMARY_PINNED_KEY

    primary = str(roots[0])
    # The launcher chose roots[0]; pin it so an ``--add-dir`` root with cyt setup
    # does not take over as primary.
    payload = {
        "cwd": primary,
        "workspace_roots": [str(root) for root in roots],
        PRIMARY_PINNED_KEY: True,
    }
    try:
        config, resolved = apply_hook_workspace(payload, agent, base_config=base_config)
    except Exception as exc:  # side lookups must never fail the request
        logger.debug("cyt workspace header resolution failed for %s: %s", primary, exc)
        return None
    return config if resolved is not None else None


def request_workspace_config(
    headers: Mapping[str, str],
    agent: str | None,
    base_config: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Per-request config for the header workspace, or ``None`` (use *base_config*).

    Never mutates *base_config*. Results are cached a few seconds per header value
    and base-config identity, since resolution reads workspace YAML.
    """
    if base_config is None or not agent:
        return None
    primary_raw = _header(headers, WORKSPACE_HEADER)
    if not primary_raw or len(primary_raw) > MAX_WORKSPACE_HEADER_CHARS:
        return None
    roots_raw = _header(headers, WORKSPACE_ROOTS_HEADER)
    if len(roots_raw) > MAX_WORKSPACE_HEADER_CHARS:
        roots_raw = "<oversized>"  # ignored by workspace_roots_from_headers; bound the key
    key: _CacheKey = (primary_raw, roots_raw, agent, id(base_config))
    now = time.monotonic()
    with _cache_lock:
        entry = _cache.get(key)
        if entry is not None and entry[0] > now and entry[1] is base_config:
            _cache.move_to_end(key)
            return entry[2]
    roots = workspace_roots_from_headers(headers)
    if not roots:
        return None
    config = _resolve_uncached(roots, agent, base_config)
    if config is None:
        return None
    with _cache_lock:
        _cache[key] = (now + _CACHE_TTL_SECONDS, base_config, config)
        _cache.move_to_end(key)
        while len(_cache) > _CACHE_MAX_ENTRIES:
            _cache.popitem(last=False)
    return config


def clear_workspace_config_cache() -> None:
    with _cache_lock:
        _cache.clear()


def launch_workspace_root(config: dict[str, Any], agent: str) -> Path | None:
    """Git root of the workspace a launched agent runs in (launch-time resolution)."""
    from cyt.hook.workspace_resolution import resolve_consumer_project_root

    try:
        return resolve_consumer_project_root(config=config, agent=agent)
    except (OSError, RuntimeError, ValueError, SystemExit) as exc:
        logger.debug("launch workspace resolution failed: %s", exc)
        return None
