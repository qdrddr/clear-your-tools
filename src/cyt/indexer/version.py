"""cyt-indexer native library version."""

from __future__ import annotations

import logging
from importlib.metadata import PackageNotFoundError
from importlib.metadata import version as _distribution_version

from cyt_indexer import get_version as _get_version

__all__ = ["get_indexer_version", "indexer_version_mismatch"]

logger = logging.getLogger(__name__)

_SDK_DISTRIBUTION = "cyt-indexer-sdk"
_mismatch_reported = False


def indexer_version_mismatch() -> tuple[str, str] | None:
    """Return ``(native, python_sdk)`` when the ``_native`` binary is not the SDK's version.

    An editable SDK install keeps whatever ``_native`` extension was last built there, so a
    stale binary can sit under newer Python wrappers; released wheels always match.
    """
    native = str(_get_version())
    try:
        packaged = _distribution_version(_SDK_DISTRIBUTION)
    except PackageNotFoundError:
        return None
    return None if native == packaged else (native, packaged)


def _warn_once_on_version_mismatch() -> None:
    """Log one warning per process when the native core and the SDK disagree.

    Called from ``cyt_core.bootstrap.bootstrap`` right after the native core is first
    loaded. It only warns: a failed check never stops startup.
    """
    global _mismatch_reported
    if _mismatch_reported:
        return
    _mismatch_reported = True
    try:
        mismatch = indexer_version_mismatch()
    except Exception:  # a diagnostic must never break startup
        logger.debug("cyt-indexer version check failed", exc_info=True)
        return
    if mismatch is None:
        return
    logger.warning(
        "cyt-indexer native core is %s but %s %s is installed; "
        "reinstall the SDK, or rebuild the native extension in a source checkout (see DEV.md)",
        mismatch[0],
        _SDK_DISTRIBUTION,
        mismatch[1],
    )


def get_indexer_version() -> str:
    """Return the cyt-indexer-sdk (Rust core) version string."""
    _warn_once_on_version_mismatch()
    return str(_get_version())
