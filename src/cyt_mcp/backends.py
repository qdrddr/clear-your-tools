"""Per-server FastMCP proxy mounts with fault isolation."""

from __future__ import annotations

import json
import logging
import threading
import time
import weakref
from dataclasses import dataclass
from typing import Any

from fastmcp import FastMCP
from fastmcp.server import create_proxy

from cyt_mcp.oauth import (
    AutoLoginContext,
    build_oauth_for_spec,
    oauth_enabled,
    spec_for_fastmcp,
    spec_wants_oauth,
)

logger = logging.getLogger(__name__)

_MOUNTED_BACKEND_SERVERS: weakref.WeakKeyDictionary[FastMCP[Any], set[str]] = (
    weakref.WeakKeyDictionary()
)
# Mounting runs on the event loop (middleware) and on worker threads (catalog refresh).
_MOUNT_LOCK = threading.Lock()

# A backend whose mount keeps failing is retried with exponential backoff, not on every
# tools/list and tools/call. Changing its spec (a config fix) retries it at once.
_MOUNT_RETRY_INITIAL_SECONDS = 5.0
_MOUNT_RETRY_MAX_SECONDS = 300.0


@dataclass
class _MountFailure:
    failures: int
    retry_at: float
    fingerprint: str


_MOUNT_FAILURES: weakref.WeakKeyDictionary[FastMCP[Any], dict[str, _MountFailure]] = (
    weakref.WeakKeyDictionary()
)


def _now() -> float:
    return time.monotonic()


def _spec_fingerprint(spec: object) -> str:
    try:
        return json.dumps(spec, sort_keys=True, default=str)
    except (TypeError, ValueError):
        return repr(spec)


_auto_login_context: AutoLoginContext | None = None

# Backend protocol era, pinned. With no mode, fastmcp >= 4 mirrors the era of the front
# request per backend client: calls made inside an agent request get "legacy" while
# calls made outside one (catalog refresh, hook-daemon push) get the default. Both share
# one kept-alive stdio subprocess per backend, and fastmcp refuses to share a live
# session across clients with different connection options ("This stdio transport has a
# live session built for different connection options"), so overlapping calls failed.
# "legacy" is the classic initialize handshake, byte-identical to fastmcp 3 / mcp 1, and
# keeps sampling/elicitation/roots forwarding working for every agent's MCP client.
BACKEND_CONNECT_MODE = "legacy"


def set_auto_login_context(context: AutoLoginContext | None) -> None:
    """Tell mounts how to start ``cyt-mcp auth login`` when a backend needs sign-in."""
    global _auto_login_context
    _auto_login_context = context


def backend_proxy_spec(server_key: str, spec: dict[str, Any]) -> dict[str, Any]:
    """Spec handed to fastmcp: remote backends without a static credential get OAuth.

    fastmcp only starts OAuth for an explicit ``auth``; agents store OAuth servers url-only
    because they sign in themselves, so without this every such backend just answers 401.
    The provider is inert for servers that never ask for authentication.
    """
    if not oauth_enabled() or not spec_wants_oauth(spec):
        return spec_for_fastmcp(spec)
    context = _auto_login_context
    oauth = build_oauth_for_spec(
        server_key,
        spec,
        on_login_required=context.trigger if context is not None else None,
    )
    return spec_for_fastmcp(spec, oauth)


def mount_backend_servers(
    server: FastMCP,
    mcp_servers: dict[str, Any],
) -> list[str]:
    """Mount each configured backend; return names of degraded (failed) servers."""
    degraded: list[str] = []
    for name, spec in mcp_servers.items():
        server_key = str(name).strip()
        if not server_key or not isinstance(spec, dict):
            continue
        try:
            proxy = create_proxy(
                {"mcpServers": {server_key: backend_proxy_spec(server_key, spec)}},
                name=f"cyt-mcp-{server_key}",
                mode=BACKEND_CONNECT_MODE,
            )
            server.mount(proxy, namespace=server_key)
        except Exception as exc:
            logger.warning("cyt-mcp: backend %s unavailable: %s", server_key, exc)
            degraded.append(server_key)
    return degraded


def mounted_backend_server_names(server: FastMCP[Any]) -> set[str]:
    """Return backend server keys already mounted on *server*."""
    return _MOUNTED_BACKEND_SERVERS.get(server, set())


def _in_mount_backoff(failures: dict[str, _MountFailure], key: str, spec: object) -> bool:
    failure = failures.get(key)
    if failure is None:
        return False
    if failure.fingerprint != _spec_fingerprint(spec):
        del failures[key]
        return False
    return _now() < failure.retry_at


def _record_mount_failure(failures: dict[str, _MountFailure], key: str, spec: object) -> None:
    previous = failures.get(key)
    count = (previous.failures if previous is not None else 0) + 1
    delay = min(_MOUNT_RETRY_INITIAL_SECONDS * 2 ** (count - 1), _MOUNT_RETRY_MAX_SECONDS)
    failures[key] = _MountFailure(count, _now() + delay, _spec_fingerprint(spec))
    logger.warning(
        "cyt-mcp: backend %s failed to mount (%d attempt(s)); next retry in %.0fs",
        key,
        count,
        delay,
    )


def ensure_backend_servers_mounted(
    server: FastMCP,
    mcp_servers: dict[str, Any],
) -> list[str]:
    """Mount any not-yet-mounted backend proxies (lazy mount for stdio startup).

    Returns the degraded servers: those that failed now and those still waiting out a
    retry backoff from an earlier failure.
    """
    with _MOUNT_LOCK:
        mounted = _MOUNTED_BACKEND_SERVERS.setdefault(server, set())
        failures = _MOUNT_FAILURES.setdefault(server, {})
        pending = {
            str(name).strip(): spec
            for name, spec in mcp_servers.items()
            if str(name).strip() and str(name).strip() not in mounted
        }
        waiting = [key for key, spec in pending.items() if _in_mount_backoff(failures, key, spec)]
        new_servers = {key: spec for key, spec in pending.items() if key not in waiting}
        if not new_servers:
            return waiting
        degraded = mount_backend_servers(server, new_servers)
        for key, spec in new_servers.items():
            if key in degraded:
                # A failed mount stays unmounted so a later attempt retries it.
                _record_mount_failure(failures, key, spec)
            else:
                failures.pop(key, None)
                mounted.add(key)
        return [*degraded, *waiting]
