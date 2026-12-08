"""Workspace root resolution shared by cyt-mcp bootstrap and per-session runtimes."""

from __future__ import annotations

import os
from pathlib import Path

from cyt_client.agent import CLAUDE_PROJECT_DIR_ENV

# Agents whose harness sets ``CLAUDE_PROJECT_DIR`` for stdio MCP servers.
_CLAUDE_PROJECT_DIR_AGENTS = frozenset({"claude"})


def canonical_workspace_root(path: Path) -> Path | None:
    """Nearest ancestor of *path* holding ``.git`` (dir or file), else *path* itself.

    Setup, hooks and tiers key a project by its git root, so cyt-mcp must too: this
    delegates to the hook-side :func:`cyt_client.rules_file.canonical_workspace_root`
    (filesystem walk only, a repo at or above the user home is ignored). Returns None when
    *path* is not a directory or the result is the user home (never a workspace), so
    callers move on to their next fallback.
    """
    from cyt_client.rules_file import canonical_workspace_root as _client_canonical_root
    from cyt_client.rules_file import is_valid_workspace_root

    try:
        resolved = path.expanduser().resolve()
    except OSError:
        return None
    try:
        if not resolved.is_dir():
            return None
    except OSError:
        return None
    root = _client_canonical_root(resolved)
    if not is_valid_workspace_root(root):
        return None
    return root


def uses_claude_project_dir(agent: str | None) -> bool:
    return str(agent or "").strip().lower() in _CLAUDE_PROJECT_DIR_AGENTS


def claude_project_dir_workspace(agent: str | None) -> Path | None:
    """Canonical workspace from ``CLAUDE_PROJECT_DIR`` when *agent* is Claude Code.

    Claude Code fixes this at session start (it does not follow ``cd``), so it is a better
    signal than ``CYT_WORKSPACE``, which is often inherited stale from a terminal.
    """
    if not uses_claude_project_dir(agent):
        return None
    raw = os.environ.get(CLAUDE_PROJECT_DIR_ENV, "").strip()
    if not raw or (raw.startswith("${") and raw.endswith("}")):
        return None
    path = Path(raw)
    if not path.is_absolute():
        return None
    return canonical_workspace_root(path)
