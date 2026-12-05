"""HTTP transport for cyt-client (stdlib only)."""

from __future__ import annotations

import json
import os
import urllib.request
from http.client import HTTPResponse
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import Request

# Stay below agent hook timeout (see USER_PROMPT_TIMEOUT_SECONDS in hook setup).
DEFAULT_POST_TIMEOUT_SECONDS = 55.0
POST_TIMEOUT_ENV = "CYT_HOOK_POST_TIMEOUT_SECONDS"
HOOK_DEBUG_HEADER = "X-CYT-Hook-Debug"

_LOOPBACK_HOSTS = frozenset({"localhost", "::1"})
# An empty ProxyHandler disables env (HTTP_PROXY) and system (Windows registry, macOS
# SystemConfiguration) proxies, which do not bypass 127.0.0.1 on their own.
_LOOPBACK_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def is_loopback_url(url: str) -> bool:
    """Return True when *url* targets this machine (``127.0.0.0/8``, ``::1``, ``localhost``)."""
    host = (urlsplit(url).hostname or "").casefold()
    return host in _LOOPBACK_HOSTS or host.startswith("127.")


def loopback_urlopen(request: Request | str, *, timeout: float) -> HTTPResponse:
    """``urlopen`` that never sends a loopback request through an HTTP proxy.

    The hook daemon listens on 127.0.0.1; routing those calls to a corporate proxy makes
    the daemon look dead and ships hook payloads off the machine. Other hosts keep the
    default proxy handling.
    """
    url = request if isinstance(request, str) else request.full_url
    if is_loopback_url(url):
        response: HTTPResponse = _LOOPBACK_OPENER.open(request, timeout=timeout)
        return response
    default_response: HTTPResponse = urllib.request.urlopen(request, timeout=timeout)
    return default_response


# Module-level name kept so callers and tests can keep patching ``<module>.urlopen``.
urlopen = loopback_urlopen


def post_timeout_seconds() -> float:
    raw = os.environ.get(POST_TIMEOUT_ENV, "").strip()
    if raw:
        try:
            return max(1.0, float(raw))
        except ValueError:
            pass
    return DEFAULT_POST_TIMEOUT_SECONDS


def post_hook_inject(url: str, payload_bytes: bytes, *, debug: bool = False) -> tuple[int, bytes]:
    headers = {"Content-Type": "application/json"}
    if debug:
        headers[HOOK_DEBUG_HEADER] = "1"
    request = Request(
        url,
        data=payload_bytes,
        headers=headers,
        method="POST",
    )
    timeout = post_timeout_seconds()
    try:
        with urlopen(request, timeout=timeout) as response:
            code = response.status
            body = response.read()
            return (int(code) if isinstance(code, int) else 200, body)
    except HTTPError as exc:
        body = exc.read()
        return exc.code, body
    except TimeoutError as exc:
        raise ConnectionError(f"timed out after {timeout:g}s") from exc
    except URLError as exc:
        reason = exc.reason
        if isinstance(reason, TimeoutError):
            raise ConnectionError(f"timed out after {timeout:g}s") from exc
        raise ConnectionError(str(reason)) from exc


def parse_error_body(body: bytes) -> str:
    if not body.strip():
        return "hook server error"
    try:
        payload = json.loads(body)
    except json.JSONDecodeError:
        return body.decode("utf-8", errors="replace")
    if isinstance(payload, dict):
        error = payload.get("error")
        if isinstance(error, str):
            return error
    return body.decode("utf-8", errors="replace")
