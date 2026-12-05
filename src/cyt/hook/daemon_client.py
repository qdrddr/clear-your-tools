"""Shared localhost hook daemon URL discovery (stdlib only)."""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any
from urllib.error import URLError
from urllib.parse import urlsplit
from urllib.request import Request

from cyt_client.listener_owner import OWNER_CHECK_ENV
from cyt_client.transport import is_loopback_url
from cyt_client.transport import loopback_urlopen as urlopen

LOCAL_HOST = "127.0.0.1"
DEFAULT_HOOK_PORT = 8834
HEALTH_TIMEOUT_SECONDS = 1.5
HOOK_DAEMON_PIDFILE = os.path.expanduser("~/.config/cyt/pid.json")
LEGACY_HOOK_DAEMON_PIDFILE = os.path.expanduser("~/.config/cyt/hook-daemon.json")
OWNER_HOOK_DAEMON = "cyt-hook-daemon"
CYT_HOOK_URL_ENV = "CYT_HOOK_URL"
HOOK_SHUTDOWN_PATH = "/hook/shutdown"
HOOK_CONNECT_PATH = "/hook/connect"
HOOK_SHUTDOWN_TOKEN_HEADER = "X-CYT-Shutdown-Token"
# Hands a spawned daemon its shutdown token; the daemon drops it from its environment.
HOOK_SHUTDOWN_TOKEN_ENV = "CYT_HOOK_SHUTDOWN_TOKEN"
OWNER_CACHE_TTL_SECONDS = 30.0

logger = logging.getLogger(__name__)
_owner_verdicts: dict[int, tuple[bool | None, float]] = {}
_owner_notices: set[tuple[int, bool | None]] = set()


def read_hook_daemon_entries() -> list[dict[str, Any]]:
    for path in (HOOK_DAEMON_PIDFILE, LEGACY_HOOK_DAEMON_PIDFILE):
        if not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                payload = json.load(handle)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        if isinstance(payload, list):
            entries = [entry for entry in payload if isinstance(entry, dict)]
        elif isinstance(payload, dict):
            entries = [payload]
        else:
            entries = []
        hook_entries = [
            entry
            for entry in entries
            if entry.get("owner") == OWNER_HOOK_DAEMON or entry.get("hook_url") is not None
        ]
        if hook_entries:
            return hook_entries
    return []


def fetch_cyt_health(
    port: int,
    *,
    timeout: float = HEALTH_TIMEOUT_SECONDS,
) -> dict[str, Any] | None:
    url = f"http://{LOCAL_HOST}:{port}/health"
    try:
        with urlopen(url, timeout=timeout) as response:
            code = response.status
            if not isinstance(code, int) or code != 200:
                return None
            payload = json.loads(response.read())
            return payload if isinstance(payload, dict) else None
    except (URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def is_hook_server(health: dict[str, Any] | None) -> bool:
    return (
        isinstance(health, dict)
        and health.get("name") == "cyt"
        and health.get("status") == "ok"
        and health.get("hook") is True
    )


def _listener_owned(port: int) -> bool | None:
    now = time.monotonic()
    cached = _owner_verdicts.get(port)
    if cached is not None and now - cached[1] < OWNER_CACHE_TTL_SECONDS:
        return cached[0]
    from cyt.proxy.listener_owner import listener_owned_by_current_user

    owned = listener_owned_by_current_user(port)
    _owner_verdicts[port] = (owned, now)
    return owned


def listener_is_trusted(port: int) -> bool:
    """False when the listener on ``127.0.0.1:port`` runs as another OS user.

    An unknown owner (no lookup tool, unsupported platform) is trusted so single-user setups
    keep working; each verdict other than "ours" is logged once per port.
    """
    owned = _listener_owned(port)
    if owned is True:
        return True
    notice = (port, owned)
    if notice not in _owner_notices:
        _owner_notices.add(notice)
        if owned is False:
            logger.warning(
                "port %s answers as a cyt hook server but belongs to another user; ignoring it "
                "(set %s=0 if that is expected)",
                port,
                OWNER_CHECK_ENV,
            )
        else:
            logger.debug("could not determine who owns port %s; trusting it", port)
    return owned is None


def normalize_hook_base_url(env_url: str) -> str:
    base = env_url.strip().rstrip("/")
    for suffix in (
        "/hook/connect",
        "/hook/inject",
        "/hook/catalog/register",
        "/hook/catalog/deregister",
        "/hook/tier/feedback",
        "/hook/tool-examples/record",
        "/hook/permissions/changed",
    ):
        if base.endswith(suffix):
            return base[: -len(suffix)]
    return base


def resolve_hook_base_url() -> str | None:
    env_url = os.environ.get(CYT_HOOK_URL_ENV, "").strip()
    if env_url:
        base = normalize_hook_base_url(env_url)
        env_port = urlsplit(base).port if is_loopback_url(base) else None
        if env_port is not None and not listener_is_trusted(env_port):
            return None
        return base

    entries = read_hook_daemon_entries()
    ports: list[int] = []
    for entry in entries:
        port_raw = entry.get("port")
        if port_raw is None:
            continue
        try:
            port = int(port_raw)
        except (TypeError, ValueError):
            continue
        if port > 0:
            ports.append(port)
    if not ports:
        ports = [DEFAULT_HOOK_PORT]

    for port in sorted(set(ports)):
        if is_hook_server(fetch_cyt_health(port)) and listener_is_trusted(port):
            return f"http://{LOCAL_HOST}:{port}"
    return None


def resolve_hook_path(path: str) -> str | None:
    base = resolve_hook_base_url()
    if base is None:
        return None
    suffix = path if path.startswith("/") else f"/{path}"
    return f"{base}{suffix}"


SHUTDOWN_ACCEPTED_STATUS = "shutting_down"


def post_hook_shutdown(port: int, token: str, *, timeout: float = 1.0) -> bool:
    """Ask the hook server on *port* to shut down gracefully; True when it accepted.

    The server only honours the request with the random token recorded in its ``pid.json``
    entry (a per-user file), so other local users cannot stop it. The token header goes to
    ``/hook/connect``, which every daemon routes locally: the reverse proxy app forwards
    unknown paths such as ``/hook/shutdown`` to the upstream API, which would leak the token.
    The body stays empty: a daemon from before this change treats an empty ``/hook/connect``
    body as a no-op, and only a real shutdown handler answers ``shutting_down``.
    """
    url = f"http://{LOCAL_HOST}:{port}{HOOK_CONNECT_PATH}"
    request = Request(url, data=b"", headers={HOOK_SHUTDOWN_TOKEN_HEADER: token}, method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read() or b"null")
    except (URLError, TimeoutError, OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return False
    return isinstance(payload, dict) and payload.get("status") == SHUTDOWN_ACCEPTED_STATUS
