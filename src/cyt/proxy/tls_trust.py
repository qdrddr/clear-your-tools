"""TLS trust for outbound HTTPS: honour the operating-system certificate store.

httpx verifies against the bundled certifi list only, so a corporate TLS-inspecting proxy
whose root CA lives in the Windows certificate store, the macOS Keychain or the Linux system
bundle breaks every upstream call with ``CERTIFICATE_VERIFY_FAILED``.

* ``SSL_CERT_FILE`` / ``SSL_CERT_DIR`` set: left to httpx, the explicit bundle wins.
* ``CYT_USE_SYSTEM_TRUST=0``: opt out, certifi only.
* ``truststore`` installed: native OS verification on Windows, macOS and Linux.
* otherwise: Python's default context (Windows store, Linux system bundle) plus certifi.
  The macOS Keychain needs ``truststore``.
"""

from __future__ import annotations

import importlib
import logging
import os
import ssl
from functools import lru_cache

__all__ = ["SYSTEM_TRUST_ENV", "httpx_verify", "inject_system_trust", "system_trust_enabled"]

logger = logging.getLogger(__name__)

SYSTEM_TRUST_ENV = "CYT_USE_SYSTEM_TRUST"
_OFF_VALUES = frozenset({"0", "false", "no", "off"})


def system_trust_enabled() -> bool:
    """False when the user opted out or supplied an explicit CA bundle."""
    if os.environ.get(SYSTEM_TRUST_ENV, "").strip().lower() in _OFF_VALUES:
        return False
    return not (os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"))


def _truststore_context() -> ssl.SSLContext | None:
    try:
        truststore = importlib.import_module("truststore")
    except ImportError:
        return None
    context: ssl.SSLContext = truststore.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    return context


def _default_store_context() -> ssl.SSLContext:
    context = ssl.create_default_context()
    try:
        certifi = importlib.import_module("certifi")
        context.load_verify_locations(cafile=certifi.where())
    except (ImportError, OSError, ssl.SSLError):
        logger.debug("certifi bundle unavailable; using the system trust store only")
    return context


@lru_cache(maxsize=4)
def _system_context(http2: bool) -> ssl.SSLContext:
    # One context per ALPN profile: httpcore sets the ALPN list on the context it is given.
    del http2
    return _truststore_context() or _default_store_context()


def httpx_verify(*, http2: bool = False) -> ssl.SSLContext | bool:
    """Value for the ``verify=`` argument of an outbound httpx client."""
    if not system_trust_enabled():
        return True
    return _system_context(http2)


def inject_system_trust() -> bool:
    """Make every ``ssl`` user in this process (litellm included) use the OS trust store.

    Needs the optional ``truststore`` package; returns whether it was applied.
    """
    if not system_trust_enabled():
        return False
    try:
        truststore = importlib.import_module("truststore")
    except ImportError:
        return False
    truststore.inject_into_ssl()
    return True
