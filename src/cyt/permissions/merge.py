"""Resolve effective MCP/skills permissions with union deny merge."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

from cyt.config import DEFAULT_USER_CONFIG_PATH, deep_merge, load_config, resolve_config_path
from cyt.hook.install_scope import CytInstallScope
from cyt.permissions.schema import (
    EffectivePermissions,
    McpPermissions,
    PermissionLists,
    SkillsPermissions,
)


def _permissions_block(raw: object) -> PermissionLists:
    return PermissionLists.from_raw(raw)


def _mcp_permissions_from_config(config: dict[str, Any]) -> PermissionLists:
    from cyt.config.sections import global_mcp_permissions_raw

    permissions = global_mcp_permissions_raw(config)
    if isinstance(permissions, dict):
        return _permissions_block(permissions)
    return PermissionLists()


def _skills_permissions_from_config(config: dict[str, Any]) -> PermissionLists:
    skills = config.get("skills")
    if not isinstance(skills, dict):
        return PermissionLists()
    return _permissions_block(skills.get("permissions"))


def _agent_mcp_permissions(config: dict[str, Any], agent: str) -> PermissionLists:
    from cyt.config.sections import agent_tools_permissions_raw

    permissions = agent_tools_permissions_raw(config, agent)
    if isinstance(permissions, dict):
        return _permissions_block(permissions)
    return PermissionLists()


def _agent_skills_permissions(config: dict[str, Any], agent: str) -> PermissionLists:
    agents = config.get("agents")
    if not isinstance(agents, dict):
        return PermissionLists()
    agent_block = agents.get(agent)
    if not isinstance(agent_block, dict):
        return PermissionLists()
    skills = agent_block.get("skills")
    if not isinstance(skills, dict):
        return PermissionLists()
    return _permissions_block(skills.get("permissions"))


def _union_string_lists(*layers: tuple[str, ...]) -> tuple[str, ...]:
    seen: set[str] = set()
    merged: list[str] = []
    for layer in layers:
        for item in layer:
            text = str(item).strip()
            if not text or text in seen:
                continue
            seen.add(text)
            merged.append(text)
    return tuple(merged)


def _load_yaml_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    import yaml

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _load_global_config_for_permissions(
    path: Path | None = None,
) -> dict[str, Any]:
    """Load on-disk user config for permissions (not bundled runtime defaults)."""
    from cyt.migrations.migrate import maybe_migrate_config_file

    config_path = resolve_config_path(path or DEFAULT_USER_CONFIG_PATH)
    signature = _file_signature(config_path)
    cached = _global_permissions_cache.get(str(config_path))
    if signature is not None and cached is not None and cached[0] == signature:
        # Hot path (per hook / proxy request): unchanged file, skip migrate + YAML parse.
        return copy.deepcopy(cached[1])
    if not config_path.is_file():
        load_config(config_path)
    elif config_path.is_file():
        maybe_migrate_config_file(config_path, scope="user")
    loaded = _load_yaml_dict(config_path)
    # Re-stat after a possible migration rewrite so the cache matches the parsed bytes.
    signature = _file_signature(config_path)
    if signature is not None:
        _global_permissions_cache[str(config_path)] = (signature, copy.deepcopy(loaded))
    return loaded


_global_permissions_cache: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def _file_signature(path: Path) -> tuple[int, int] | None:
    try:
        stat = path.stat()
    except OSError:
        return None
    return (stat.st_mtime_ns, stat.st_size)


def load_workspace_all_agents_config_overlay(
    *,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    from cyt.migrations.migrate import maybe_migrate_workspace_config

    path = maybe_migrate_workspace_config(workspace_root=workspace_root)
    if path is None or not path.is_file():
        return {}
    return _load_yaml_dict(path)


def load_workspace_config_overlay(
    agent: str,
    *,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    from cyt.permissions.paths import is_all_agents

    if is_all_agents(agent):
        return load_workspace_all_agents_config_overlay(workspace_root=workspace_root)
    scope = CytInstallScope(
        workspace_root=workspace_root or CytInstallScope.from_cwd().workspace_root,
    )
    path = scope.legacy_workspace_cyt_config_path(agent)
    if path is None:
        return {}
    from cyt.migrations.migrate import maybe_migrate_config_file

    maybe_migrate_config_file(path, scope="workspace")
    return _load_yaml_dict(path)


def _effective_permissions_all_agents(
    global_cfg: dict[str, Any],
    ws_cfg: dict[str, Any],
) -> EffectivePermissions:
    mcp_layers = (
        _mcp_permissions_from_config(global_cfg).deny,
        _mcp_permissions_from_config(ws_cfg).deny,
    )
    skills_layers = (
        _skills_permissions_from_config(global_cfg).deny,
        _skills_permissions_from_config(ws_cfg).deny,
    )
    mcp_allow = _union_string_lists(
        _mcp_permissions_from_config(global_cfg).allow,
        _mcp_permissions_from_config(ws_cfg).allow,
    )
    skills_allow = _union_string_lists(
        _skills_permissions_from_config(global_cfg).allow,
        _skills_permissions_from_config(ws_cfg).allow,
    )
    return EffectivePermissions(
        mcp=McpPermissions(deny=_union_string_lists(*mcp_layers), allow=mcp_allow),
        skills=SkillsPermissions(
            deny=_union_string_lists(*skills_layers),
            allow=skills_allow,
        ),
    )


def _resolve_workspace_all_agents_config(
    workspace_config: dict[str, Any] | None,
    workspace_root: Path | None,
) -> dict[str, Any]:
    if workspace_config is not None:
        return workspace_config
    if workspace_root is not None:
        return load_workspace_all_agents_config_overlay(workspace_root=workspace_root)
    scope = CytInstallScope.from_cwd()
    if scope.has_workspace:
        return load_workspace_all_agents_config_overlay(workspace_root=scope.workspace_root)
    return {}


def _resolve_workspace_agent_config(
    resolved_agent: str,
    workspace_config: dict[str, Any] | None,
    workspace_root: Path | None,
) -> dict[str, Any]:
    if workspace_config is not None:
        return workspace_config
    if workspace_root is not None:
        return load_workspace_config_overlay(resolved_agent, workspace_root=workspace_root)
    scope = CytInstallScope.from_cwd()
    if scope.has_workspace:
        return load_workspace_config_overlay(
            resolved_agent,
            workspace_root=scope.workspace_root,
        )
    return {}


def _effective_permissions_for_agent(
    resolved_agent: str,
    global_cfg: dict[str, Any],
    *,
    workspace_config: dict[str, Any] | None,
    workspace_root: Path | None,
) -> EffectivePermissions:
    shared_ws_cfg = load_workspace_all_agents_config_overlay(workspace_root=workspace_root)
    if not shared_ws_cfg and workspace_root is None:
        scope = CytInstallScope.from_cwd()
        if scope.has_workspace:
            shared_ws_cfg = load_workspace_all_agents_config_overlay(
                workspace_root=scope.workspace_root,
            )

    agent_ws_cfg = _resolve_workspace_agent_config(
        resolved_agent,
        workspace_config,
        workspace_root,
    )

    mcp_layers = (
        _mcp_permissions_from_config(global_cfg).deny,
        _agent_mcp_permissions(global_cfg, resolved_agent).deny,
        _mcp_permissions_from_config(shared_ws_cfg).deny,
        _mcp_permissions_from_config(agent_ws_cfg).deny,
        _agent_mcp_permissions(agent_ws_cfg, resolved_agent).deny,
    )
    skills_layers = (
        _skills_permissions_from_config(global_cfg).deny,
        _agent_skills_permissions(global_cfg, resolved_agent).deny,
        _skills_permissions_from_config(shared_ws_cfg).deny,
        _skills_permissions_from_config(agent_ws_cfg).deny,
        _agent_skills_permissions(agent_ws_cfg, resolved_agent).deny,
    )

    mcp_allow = _union_string_lists(
        _mcp_permissions_from_config(global_cfg).allow,
        _agent_mcp_permissions(global_cfg, resolved_agent).allow,
        _mcp_permissions_from_config(shared_ws_cfg).allow,
        _mcp_permissions_from_config(agent_ws_cfg).allow,
        _agent_mcp_permissions(agent_ws_cfg, resolved_agent).allow,
    )
    skills_allow = _union_string_lists(
        _skills_permissions_from_config(global_cfg).allow,
        _agent_skills_permissions(global_cfg, resolved_agent).allow,
        _skills_permissions_from_config(shared_ws_cfg).allow,
        _skills_permissions_from_config(agent_ws_cfg).allow,
        _agent_skills_permissions(agent_ws_cfg, resolved_agent).allow,
    )

    return EffectivePermissions(
        mcp=McpPermissions(deny=_union_string_lists(*mcp_layers), allow=mcp_allow),
        skills=SkillsPermissions(deny=_union_string_lists(*skills_layers), allow=skills_allow),
    )


def effective_mcp_permissions_global_only(
    *,
    agent: str,
    global_config: dict[str, Any] | None = None,
) -> McpPermissions:
    """MCP permissions for user/global cyt-mcp — global config only, no workspace overlay."""
    from cyt.permissions.paths import normalize_agent

    global_cfg = (
        global_config
        if global_config is not None
        else _load_global_config_for_permissions(DEFAULT_USER_CONFIG_PATH)
    )
    resolved_agent = normalize_agent(agent)
    deny = _union_string_lists(
        _mcp_permissions_from_config(global_cfg).deny,
        _agent_mcp_permissions(global_cfg, resolved_agent).deny,
    )
    allow = _union_string_lists(
        _mcp_permissions_from_config(global_cfg).allow,
        _agent_mcp_permissions(global_cfg, resolved_agent).allow,
    )
    return McpPermissions(deny=deny, allow=allow)


def global_layer_deny_lists(
    global_cfg: dict[str, Any],
    agent: str,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """``(mcp_deny, skills_deny)`` from the global (+ per-agent) layers only, no workspace."""
    from cyt.permissions.paths import is_all_agents, normalize_agent

    raw_agent = (agent or "all").strip().lower() or "all"
    mcp_layers = [_mcp_permissions_from_config(global_cfg).deny]
    skills_layers = [_skills_permissions_from_config(global_cfg).deny]
    if not is_all_agents(raw_agent):
        resolved_agent = normalize_agent(raw_agent)
        mcp_layers.append(_agent_mcp_permissions(global_cfg, resolved_agent).deny)
        skills_layers.append(_agent_skills_permissions(global_cfg, resolved_agent).deny)
    return _union_string_lists(*mcp_layers), _union_string_lists(*skills_layers)


def effective_permissions(
    *,
    agent: str,
    global_config: dict[str, Any] | None = None,
    workspace_config: dict[str, Any] | None = None,
    workspace_root: Path | None = None,
) -> EffectivePermissions:
    """Union deny lists from global, agent-specific, and workspace layers."""
    from cyt.permissions.paths import is_all_agents, normalize_agent

    raw_agent = (agent or "all").strip().lower() or "all"
    global_cfg = (
        global_config
        if global_config is not None
        else _load_global_config_for_permissions(DEFAULT_USER_CONFIG_PATH)
    )

    if is_all_agents(raw_agent):
        ws_cfg = _resolve_workspace_all_agents_config(workspace_config, workspace_root)
        return _effective_permissions_all_agents(global_cfg, ws_cfg)

    resolved_agent = normalize_agent(raw_agent)
    return _effective_permissions_for_agent(
        resolved_agent,
        global_cfg,
        workspace_config=workspace_config,
        workspace_root=workspace_root,
    )


def effective_mcp_permissions(
    *,
    agent: str,
    global_config: dict[str, Any] | None = None,
    workspace_config: dict[str, Any] | None = None,
    workspace_root: Path | None = None,
) -> McpPermissions:
    """Return merged MCP deny/allow lists for *agent*."""
    return effective_permissions(
        agent=agent,
        global_config=global_config,
        workspace_config=workspace_config,
        workspace_root=workspace_root,
    ).mcp


def effective_skills_permissions(
    *,
    agent: str,
    global_config: dict[str, Any] | None = None,
    workspace_config: dict[str, Any] | None = None,
    workspace_root: Path | None = None,
) -> SkillsPermissions:
    """Return merged skills deny/allow lists for *agent*."""
    return effective_permissions(
        agent=agent,
        global_config=global_config,
        workspace_config=workspace_config,
        workspace_root=workspace_root,
    ).skills


def merged_hook_config(
    agent: str,
    *,
    global_config: dict[str, Any] | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    """Deep-merge global + workspace config (for non-permission settings)."""
    global_cfg = (
        global_config if global_config is not None else load_config(DEFAULT_USER_CONFIG_PATH)
    )
    ws_cfg = load_workspace_config_overlay(agent, workspace_root=workspace_root)
    if not ws_cfg:
        return global_cfg
    return deep_merge(global_cfg, ws_cfg)
