"""Agent config directories that honor ``CLAUDE_CONFIG_DIR`` and ``CODEX_HOME`` (stdlib only).

Claude Code reads ``settings.json``, ``.claude.json`` and ``skills/`` from
``$CLAUDE_CONFIG_DIR`` when it is set, and Codex reads everything from ``$CODEX_HOME``.
Paths are resolved when called (never at import) so tests can monkeypatch the environment.
"""

from __future__ import annotations

import os
from pathlib import Path

CLAUDE_CONFIG_DIR_ENV = "CLAUDE_CONFIG_DIR"
CODEX_HOME_ENV = "CODEX_HOME"

# Home-relative spellings used for the defaults, mapped to the env var that relocates them.
_RELOCATABLE_PREFIXES: tuple[tuple[str, str], ...] = (
    ("~/.claude/", CLAUDE_CONFIG_DIR_ENV),
    ("~/.codex/", CODEX_HOME_ENV),
)
_CLAUDE_USER_JSON = "~/.claude.json"


def _env_dir(name: str) -> Path | None:
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else None


def claude_config_dir_override() -> Path | None:
    """Return ``$CLAUDE_CONFIG_DIR`` when Claude Code is pointed at a non-default config dir."""
    return _env_dir(CLAUDE_CONFIG_DIR_ENV)


def codex_home_override() -> Path | None:
    """Return ``$CODEX_HOME`` when Codex is pointed at a non-default config dir."""
    return _env_dir(CODEX_HOME_ENV)


def relocate_agent_home_path(path: Path | str) -> Path | None:
    """Return where a default ``~/.claude/...``, ``~/.claude.json`` or ``~/.codex/...`` path lives.

    Returns ``None`` when *path* is not one of those defaults or the matching env var is
    unset, so callers keep their own home expansion for the default case.
    """
    text = str(path).strip().replace("\\", "/")
    if text == _CLAUDE_USER_JSON:
        override = claude_config_dir_override()
        return override / ".claude.json" if override is not None else None
    for prefix, env_name in _RELOCATABLE_PREFIXES:
        bare = prefix.rstrip("/")
        if text != bare and not text.startswith(prefix):
            continue
        override = _env_dir(env_name)
        if override is None:
            return None
        rest = text[len(prefix) :] if text.startswith(prefix) else ""
        return override / rest if rest else override
    return None


def expand_agent_home_path(path: Path | str) -> Path:
    """Expand *path* with ``~`` like :meth:`Path.expanduser`, honoring agent env overrides."""
    relocated = relocate_agent_home_path(path)
    if relocated is not None:
        return relocated
    return Path(path).expanduser()


def expand_agent_home_rel(home_rel: str) -> Path:
    """Like :func:`expand_agent_home_path`, but ``~`` follows ``HOME`` then ``USERPROFILE``."""
    from cyt_client.paths import expand_home_path

    return relocate_agent_home_path(home_rel) or expand_home_path(home_rel)
