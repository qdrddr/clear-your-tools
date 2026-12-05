"""Workspace-aware CYT config resolution for hook daemon requests."""

from __future__ import annotations

import logging
import os
import re
from pathlib import Path
from typing import Any, cast

from cyt.config import (
    DEFAULT_USER_CONFIG_PATH,
    deep_merge,
    load_config,
    pruning_pipeline_from_config,
    skills_pipeline,
    tools_hook_sources,
)
from cyt.hook.install_scope import CytInstallScope, HookAgentName
from cyt_client.rules_file import workspace_root_from_payload

logger = logging.getLogger(__name__)

HOOK_WORKSPACE_CONFIG_KEY = "_cyt_hook_workspace_root"

# ``.agents/cyt/config/config.yaml`` ships with the repository, so by default it may
# tune behaviour but must not choose hosts, executables, credential variables or
# models. Set this to ``1`` (every workspace) or to an ``os.pathsep``-separated list
# of workspace roots to merge their config unfiltered.
WORKSPACE_TRUST_ENV = "CYT_TRUST_WORKSPACE_CONFIG"

_GLOBAL_ONLY_SECTIONS = frozenset({"models", "network", "launch"})
_GLOBAL_ONLY_KEY = re.compile(
    r"^(url|executable|env_key|key_var_name|cloudflare_cache|path"
    r"|.*_url|.*_var|.*_var_name|.*model_nick|.*_path|.*_dir|.*_file)$",
    re.IGNORECASE,
)
_TRUST_ALL_VALUES = frozenset({"1", "true", "yes", "on", "*"})

_reported_drops: set[tuple[str, tuple[str, ...]]] = set()


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    import yaml

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _comparable_path(path: Path) -> str:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path.expanduser()
    return os.path.normcase(str(resolved))


def workspace_config_trusted(workspace: Path | None) -> bool:
    """True when the user opted in to this workspace's config (``CYT_TRUST_WORKSPACE_CONFIG``)."""
    raw = os.environ.get(WORKSPACE_TRUST_ENV, "").strip()
    if not raw:
        return False
    if raw.lower() in _TRUST_ALL_VALUES:
        return True
    if workspace is None:
        return False
    target = _comparable_path(workspace)
    return any(
        _comparable_path(Path(entry.strip())) == target
        for entry in raw.split(os.pathsep)
        if entry.strip()
    )


def _strip_global_only_keys(node: object, path: str, dropped: list[str]) -> object:
    """Return *node* without credential/host/executable/model keys at any depth."""
    if isinstance(node, list):
        return [_strip_global_only_keys(item, path, dropped) for item in node]
    if not isinstance(node, dict):
        return node
    kept: dict[str, Any] = {}
    for key, value in node.items():
        child_path = f"{path}.{key}" if path else str(key)
        if _GLOBAL_ONLY_KEY.match(str(key)):
            dropped.append(child_path)
            continue
        kept[key] = _strip_global_only_keys(value, child_path, dropped)
    return kept


def _narrow_sources(value: object, global_config: dict[str, Any]) -> list[str] | None:
    """Allowed subset of a workspace ``tools_from``; ``None`` when nothing was removed."""
    try:
        requested = list(tools_hook_sources({"tools": {"hook": {"tools_from": value}}}))
    except ValueError:
        return []
    allowed = set(tools_hook_sources(global_config))
    kept: list[str] = [source for source in requested if source in allowed]
    return None if kept and kept == requested else kept


def _narrow_sequence(value: object, global_config: dict[str, Any]) -> list[str] | None:
    """Allowed subset of a workspace ``sequence``; ``None`` when nothing was removed."""
    if not isinstance(value, list):
        return []
    allowed = set(pruning_pipeline_from_config(global_config))
    kept = [stage for stage in value if isinstance(stage, str) and stage in allowed]
    return None if kept == value else kept


def _replace_narrowed(
    section: dict[str, Any],
    key: str,
    kept: list[str] | None,
    path: str,
    dropped: list[str],
) -> None:
    if kept is None:
        return
    dropped.append(path)
    section.pop(key)
    if kept:
        section[key] = kept


def _narrow_tools_section(
    tools: dict[str, Any],
    path: str,
    global_config: dict[str, Any],
    dropped: list[str],
) -> None:
    """Let a workspace remove tool sources / pruning stages but never add them."""
    if "sequence" in tools:
        kept = _narrow_sequence(tools["sequence"], global_config)
        _replace_narrowed(tools, "sequence", kept, f"{path}.sequence", dropped)
    hook = tools.get("hook")
    if isinstance(hook, dict) and "tools_from" in hook:
        kept = _narrow_sources(hook["tools_from"], global_config)
        _replace_narrowed(hook, "tools_from", kept, f"{path}.hook.tools_from", dropped)


def _narrow_skills_pipeline(
    skills: dict[str, Any],
    global_config: dict[str, Any],
    dropped: list[str],
) -> None:
    """A workspace may switch skills to local ``bm25`` but not to a remote stage."""
    requested = str(skills["pipeline"]).strip().lower()
    if requested in {"bm25", skills_pipeline(global_config).strip().lower()}:
        return
    dropped.append("skills.pipeline")
    skills.pop("pipeline")


def _report_dropped(workspace: Path | None, dropped: list[str]) -> None:
    key = (str(workspace), tuple(sorted(dropped)))
    if key in _reported_drops:
        return
    _reported_drops.add(key)
    logger.warning(
        "Ignoring workspace config keys from %s: %s. These are global-only "
        "(set them in %s, or trust this workspace with %s).",
        workspace if workspace is not None else "workspace config",
        ", ".join(sorted(dropped)),
        DEFAULT_USER_CONFIG_PATH,
        WORKSPACE_TRUST_ENV,
    )


def filter_workspace_overlay(
    overlay: dict[str, Any],
    global_config: dict[str, Any],
    *,
    workspace: Path | None = None,
) -> dict[str, Any]:
    """Drop keys a repository-controlled workspace config must not set.

    Removed: the ``models``, ``network`` and ``launch`` sections; any URL, executable,
    credential-variable, model-nick or file-location key; ``cloudflare_cache``.
    ``tools.sequence`` and ``tools.hook.tools_from`` may only narrow what the global
    config already enables, and ``skills.pipeline`` may only be ``bm25`` or the global value.
    Trusted workspaces (:data:`WORKSPACE_TRUST_ENV`) are returned unchanged.
    """
    if workspace_config_trusted(workspace):
        return overlay
    dropped: list[str] = [key for key in overlay if key in _GLOBAL_ONLY_SECTIONS]
    remaining = {key: value for key, value in overlay.items() if key not in _GLOBAL_ONLY_SECTIONS}
    filtered = cast(dict[str, Any], _strip_global_only_keys(remaining, "", dropped))
    tools = filtered.get("tools")
    if isinstance(tools, dict):
        _narrow_tools_section(tools, "tools", global_config, dropped)
    pruning = filtered.get("pruning")
    legacy_tools = pruning.get("tools") if isinstance(pruning, dict) else None
    if isinstance(legacy_tools, dict):
        _narrow_tools_section(legacy_tools, "pruning.tools", global_config, dropped)
    skills = filtered.get("skills")
    if isinstance(skills, dict) and "pipeline" in skills:
        _narrow_skills_pipeline(skills, global_config, dropped)
    if dropped:
        _report_dropped(workspace, dropped)
    return filtered


def resolve_hook_request_config(
    payload: dict[str, Any],
    agent: str,
    *,
    base_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Deep-merge global CYT config + ``.agents/cyt/config/config.yaml`` when workspace present.

    The workspace overlay is passed through :func:`filter_workspace_overlay` first.
    """
    workspace = workspace_root_from_payload(payload)
    global_config = (
        base_config if base_config is not None else load_config(DEFAULT_USER_CONFIG_PATH)
    )
    if workspace is None:
        return global_config, None

    scope = CytInstallScope(workspace_root=workspace)
    agent_name: HookAgentName
    normalized = (agent or "cursor").strip().lower()
    if normalized not in {"cursor", "claude", "codex"}:
        normalized = "cursor"
    agent_name = normalized  # type: ignore[assignment]

    workspace_config_path = scope.resolve_workspace_cyt_config_path(agent_name)
    if workspace_config_path is None or not workspace_config_path.is_file():
        return global_config, workspace

    from cyt.migrations.migrate import maybe_migrate_config_file
    from cyt.migrations.workspace_paths import ensure_canonical_workspace_config

    ensure_canonical_workspace_config(scope)
    resolved_path = scope.resolve_workspace_cyt_config_path(agent_name)
    if resolved_path is None or not resolved_path.is_file():
        return global_config, workspace
    maybe_migrate_config_file(resolved_path, scope="workspace")
    workspace_overlay = filter_workspace_overlay(
        _load_yaml_dict(resolved_path),
        global_config,
        workspace=workspace,
    )
    if not workspace_overlay:
        return global_config, workspace

    merged = deep_merge(global_config, workspace_overlay)
    return merged, workspace


def set_hook_workspace_in_config(
    config: dict[str, Any],
    workspace: Path | None,
) -> dict[str, Any]:
    """Attach hook workspace root for cyt-mcp registry merge lookups."""
    import copy

    merged = copy.deepcopy(config)
    if workspace is None:
        merged.pop(HOOK_WORKSPACE_CONFIG_KEY, None)
        return merged
    from cyt.hook.workspace_resolution import resolve_absolute_workspace_path

    merged[HOOK_WORKSPACE_CONFIG_KEY] = str(
        resolve_absolute_workspace_path(workspace, label="hook workspace"),
    )
    return merged


def hook_workspace_from_config(config: dict[str, Any] | None) -> Path | None:
    if not config:
        return None
    raw = config.get(HOOK_WORKSPACE_CONFIG_KEY)
    if not isinstance(raw, str) or not raw.strip():
        return None
    from cyt.hook.workspace_resolution import (
        WorkspacePathNotAbsoluteError,
        require_absolute_workspace_dir,
    )

    try:
        return require_absolute_workspace_dir(raw.strip(), label="hook workspace")
    except (WorkspacePathNotAbsoluteError, ValueError, OSError):
        return None
