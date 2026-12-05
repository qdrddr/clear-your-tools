"""Host / Origin guard for the loopback proxy and hook server.

The server listens on ``127.0.0.1`` and adds the user's upstream API key to requests, so a
web page must never be able to talk to it. Two browser attacks are closed here:

* DNS rebinding: an attacker domain re-resolves to ``127.0.0.1``. The browser still sends the
  attacker's name in ``Host``, so any DNS name outside the allow list is refused.
* Cross-site requests: browsers attach ``Origin`` (and ``Sec-Fetch-Site``) to them, so a
  non-loopback web origin is refused.

Agents (Cursor, Claude Code, Codex, ``cyt-client``, ``cyt-mcp``) are plain HTTP clients: they
send ``Host: 127.0.0.1:<port>`` or ``localhost:<port>`` and no ``Origin``, and pass untouched.
"""

from __future__ import annotations

import ipaddress
import os
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

if TYPE_CHECKING:
    from starlette.types import ASGIApp, Receive, Scope, Send

__all__ = [
    "ALLOWED_HOSTS_ENV",
    "DEFAULT_ALLOWED_HOSTNAMES",
    "LocalRequestGuard",
    "allowed_hostnames",
    "host_without_port",
    "is_allowed_host",
    "is_trusted_origin",
    "request_rejection",
]

ALLOWED_HOSTS_ENV = "CYT_PROXY_ALLOWED_HOSTS"

# Fixed names that always mean "this machine": none of them can be pointed at 127.0.0.1 by a
# remote DNS server, so they are safe to accept. The container aliases keep agents running in
# Docker / Podman working when they reach the proxy on the host.
DEFAULT_ALLOWED_HOSTNAMES = frozenset(
    {
        "localhost",
        "host.docker.internal",
        "gateway.docker.internal",
        "host.containers.internal",
    },
)

_WEB_SCHEMES = frozenset({"http", "https"})
_STATUS_TEXT = {403: b"Forbidden", 421: b"Misdirected Request"}


def host_without_port(value: str) -> str:
    """Return the lower-cased host part of a ``Host`` header value."""
    host = value.strip().lower()
    if host.startswith("["):
        end = host.find("]")
        return host[1:end] if end != -1 else host
    if host.count(":") == 1:
        host = host.rsplit(":", 1)[0]
    return host.rstrip(".")


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def allowed_hostnames(extra: Iterable[str] = ()) -> frozenset[str]:
    """Default names plus *extra* and the comma-separated ``CYT_PROXY_ALLOWED_HOSTS``."""
    names = set(DEFAULT_ALLOWED_HOSTNAMES)
    candidates = [*extra, *os.environ.get(ALLOWED_HOSTS_ENV, "").split(",")]
    for candidate in candidates:
        name = host_without_port(candidate)
        if name:
            names.add(name)
    return frozenset(names)


def is_allowed_host(value: str, names: frozenset[str]) -> bool:
    """True for an IP literal or an allow-listed name.

    An IP literal cannot be rebound: the page that sent it was served from that very address.
    """
    host = host_without_port(value)
    return bool(host) and (_is_ip_literal(host) or host in names)


def is_trusted_origin(value: str, names: frozenset[str]) -> bool:
    """True unless *value* is a web origin (http/https or ``null``) from another host."""
    origin = value.strip().lower()
    if not origin:
        return True
    if origin == "null":
        return False
    parts = urlsplit(origin)
    if parts.scheme not in _WEB_SCHEMES:
        # Not a web page: desktop shells (vscode-webview://, app://) and browser extensions.
        return True
    host = (parts.hostname or "").rstrip(".")
    return bool(host) and (_is_ip_loopback(host) or host in names)


def _is_ip_loopback(host: str) -> bool:
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def request_rejection(
    headers: Mapping[str, str],
    *,
    names: frozenset[str],
    check_host: bool,
) -> int | None:
    """Return the HTTP status to answer with, or ``None`` when the request may proceed."""
    host = headers.get("host", "")
    if check_host and host.strip() and not is_allowed_host(host, names):
        return 421
    origin = headers.get("origin", "")
    if not is_trusted_origin(origin, names):
        return 403
    if _is_web_or_missing_origin(origin) and (
        headers.get("sec-fetch-site", "").strip().lower() == "cross-site"
    ):
        # A browser page (no Origin on simple GETs). Desktop shells that send their own
        # non-web Origin (vscode-webview://, app://) were accepted above and stay accepted.
        return 403
    return None


def _is_web_or_missing_origin(value: str) -> bool:
    origin = value.strip().lower()
    return not origin or origin == "null" or urlsplit(origin).scheme in _WEB_SCHEMES


class LocalRequestGuard:
    """ASGI middleware that refuses browser-driven requests to the local server.

    ``allowed_hosts=None`` skips the ``Host`` check (in-process ASGI test clients use made-up
    host names); the ``Origin`` / ``Sec-Fetch-Site`` checks always run.
    """

    def __init__(self, app: ASGIApp, *, allowed_hosts: Iterable[str] | None = None) -> None:
        self.app = app
        self._check_host = allowed_hosts is not None
        self._extra_hosts = tuple(allowed_hosts or ())

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        headers: dict[str, str] = {}
        for raw_name, raw_value in scope.get("headers") or ():
            headers.setdefault(raw_name.decode("latin-1").lower(), raw_value.decode("latin-1"))
        status = request_rejection(
            headers,
            names=allowed_hostnames(self._extra_hosts),
            check_host=self._check_host,
        )
        if status is None:
            await self.app(scope, receive, send)
            return
        body = _STATUS_TEXT[status]
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                ],
            },
        )
        await send({"type": "http.response.body", "body": body})
