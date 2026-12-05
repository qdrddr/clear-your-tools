"""Clear Your Tools (CYT) — dynamic tool gating for LLM agents."""

from __future__ import annotations

import os
import warnings
from importlib.metadata import PackageNotFoundError, version
from typing import TYPE_CHECKING

try:
    __version__ = version("clear-your-tools")
except PackageNotFoundError:
    __version__ = "0.0.0"

if TYPE_CHECKING:
    from cyt_core.bootstrap import AppContext, bootstrap

__all__ = ["AppContext", "__version__", "bootstrap"]

_cyt_bootstrapped = False


def __getattr__(name: str) -> object:
    if name == "AppContext":
        from cyt_core.bootstrap import AppContext

        return AppContext
    if name == "bootstrap":
        from cyt_core.bootstrap import bootstrap

        return bootstrap
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def _compat_bootstrap() -> None:
    global _cyt_bootstrapped
    if _cyt_bootstrapped:
        return
    if os.environ.get("CYT_NO_AUTO_BOOTSTRAP") == "1":
        return
    _cyt_bootstrapped = True
    warnings.warn(
        "Importing cyt runs bootstrap side effects on import; prefer "
        "`from cyt_core import bootstrap; bootstrap()` for explicit initialization.",
        DeprecationWarning,
        stacklevel=2,
    )
    try:
        from cyt_core.bootstrap import bootstrap as _bootstrap

        config = _load_bootstrap_config()
        try:
            _bootstrap(config=config)
        except ImportError:
            raise
        except Exception:
            if config is None:
                raise
            # A config value bootstrap rejects must not make ``import cyt`` fail.
            _warn_startup_config("cyt: config rejected during startup; using built-in defaults")
            _bootstrap()
    except ImportError as exc:
        if not _is_native_extension_error(exc):
            raise
        raise ImportError(_native_extension_help(exc), name=exc.name, path=exc.path) from exc


def _warn_startup_config(message: str) -> None:
    import logging

    logging.getLogger(__name__).warning(message, exc_info=True)


def _load_bootstrap_config() -> dict[str, object] | None:
    """Load config for bootstrap; a broken config is reported instead of hidden."""
    try:
        from cyt.config import load_config

        return load_config()
    except ImportError:
        raise
    except Exception:
        _warn_startup_config(
            "cyt: could not load config during startup; continuing with built-in defaults",
        )
        return None


def _is_native_extension_error(exc: ImportError) -> bool:
    return "cyt_indexer" in (exc.name or "") or "cyt_indexer" in str(exc)


def _native_extension_help(exc: ImportError) -> str:
    import platform
    import sys

    return (
        f"cyt could not load its native extension (cyt_indexer): {exc}\n"
        f"  platform: {platform.platform()} ({platform.machine()})\n"
        f"  python:   {sys.version.split()[0]} at {sys.executable}\n"
        "Prebuilt cyt-indexer-sdk wheels cover Windows, macOS and glibc-based Linux on "
        "x86-64 and ARM64. Reinstall with `pip install --force-reinstall cyt-indexer-sdk`; "
        "on other systems (musl, old glibc) the source build needs a Rust toolchain (maturin)."
    )


_compat_bootstrap()
