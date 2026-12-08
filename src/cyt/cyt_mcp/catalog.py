"""Load tool catalogs from cyt-mcp push registry (hook daemon)."""

from __future__ import annotations

import copy
import json
import logging
import os
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from cyt.config import (
    load_config,
    tools_hook_cyt_mcp_agent,
    tools_hook_cyt_mcp_cache_settings,
    uses_cyt_mcp_tool_catalog,
)
from cyt.cyt_mcp.catalog_disk import (
    merged_hook_catalog_slug,
    raw_catalog_content_hash,
    read_disk_catalog,
    scope_config_fingerprint,
    write_disk_catalog,
)
from cyt.hook.workspace_config import hook_workspace_from_config, hook_workspace_roots_from_config

logger = logging.getLogger(__name__)

STEADY_STATE_REGISTRY_WAIT_SECONDS = 0.5
DEFAULT_COLD_START_REGISTRY_WAIT_SECONDS = 30.0
BLOCKING_REGISTRY_POLL_SECONDS = 0.05


@dataclass(frozen=True)
class _CytMcpCacheKey:
    agent: str
    slug: str
    workspace: str = ""
    # Every hook workspace root (primary first) when the request spans several roots.
    roots: tuple[str, ...] = ()


@dataclass
class _CytMcpCatalogState:
    tools: list[dict[str, Any]] = field(default_factory=list)
    updated_at: float = 0.0
    catalog_content_hash: str = ""


_catalog_lock = threading.Lock()
_catalog_states: dict[_CytMcpCacheKey, _CytMcpCatalogState] = {}


def clear_cyt_mcp_catalog_cache() -> None:
    with _catalog_lock:
        _catalog_states.clear()
    from cyt.cyt_mcp.cache_scheduler import clear_cyt_mcp_cache_schedulers
    from cyt.cyt_mcp.catalog_disk import clear_cyt_mcp_disk_catalog_cache
    from cyt.hook.catalog_registry import clear_catalog_registry

    clear_cyt_mcp_cache_schedulers()
    clear_catalog_registry()
    clear_cyt_mcp_disk_catalog_cache()


def _comparable_workspace_text(workspace: str | Path) -> str:
    path = Path(workspace).expanduser()
    try:
        text = str(path.resolve())
    except OSError:
        text = str(path)
    return os.path.normcase(text)


def _drop_catalog_states_for_workspace(
    agent: str,
    workspace_root: str | Path,
    *,
    multi_root_only: bool,
) -> int:
    """Drop in-memory catalog states for *workspace_root* (no refresh scheduling).

    ``multi_root_only``: keep the single-root state of *workspace_root* and drop only
    multi-root states whose roots include it. Returns the number of states dropped.
    """
    normalized_agent = (agent or "cursor").strip().lower() or "cursor"
    target = _comparable_workspace_text(workspace_root)

    def _matches(key: _CytMcpCacheKey) -> bool:
        if key.agent != normalized_agent:
            return False
        in_roots = any(os.path.normcase(root) == target for root in key.roots)
        if multi_root_only:
            return len(key.roots) > 1 and in_roots
        return os.path.normcase(key.workspace) == target or in_roots

    with _catalog_lock:
        keys_to_drop = [key for key in _catalog_states if _matches(key)]
        for key in keys_to_drop:
            _catalog_states.pop(key, None)
    return len(keys_to_drop)


def drop_multi_root_catalog_states_for_workspace(agent: str, workspace_root: str | Path) -> int:
    """Forget cached multi-root catalogs that include *workspace_root* (after a push).

    The next multi-root request rebuilds its union from the (now fresh) registry;
    no refresh is scheduled here (the caller already hydrates the pushed workspace).
    """
    return _drop_catalog_states_for_workspace(agent, workspace_root, multi_root_only=True)


def invalidate_cyt_mcp_catalog_for_workspace(
    agent: str,
    workspace_root: str | Path,
) -> None:
    """Drop in-memory cyt-mcp catalog for one workspace and schedule refresh."""
    normalized_agent = (agent or "cursor").strip().lower() or "cursor"
    workspace = Path(workspace_root).expanduser()
    _drop_catalog_states_for_workspace(normalized_agent, workspace, multi_root_only=False)

    from cyt.hook.workspace_config import set_hook_workspace_in_config
    from cyt.permissions.merge import merged_hook_config

    config = set_hook_workspace_in_config(
        merged_hook_config(normalized_agent, workspace_root=workspace),
        workspace,
    )
    if _runtime_active(config):
        from cyt.cyt_mcp.cache_scheduler import schedule_cyt_mcp_catalog_refresh

        schedule_cyt_mcp_catalog_refresh(config, force=True)
    from cyt.tools.master_cache_scheduler import schedule_master_catalog_refresh

    schedule_master_catalog_refresh(config)


def _runtime_active(config: dict[str, Any]) -> bool:
    return uses_cyt_mcp_tool_catalog(config)


def _workspace_from_config(config: dict[str, Any]) -> str:
    workspace = hook_workspace_from_config(config)
    return str(workspace) if workspace is not None else ""


def _global_scope_paths(agent: str) -> tuple[Path, Path]:
    agg = Path("~/.config/cyt/mcp-aggregator.yaml").expanduser()
    defs = Path(f"~/.config/cyt/mcp/{agent.strip() or 'cursor'}.json").expanduser()
    return agg, defs


def _workspace_scope_paths(agent: str, workspace_root: str) -> tuple[Path, Path] | None:
    from cyt_mcp.workspace_catalog import workspace_aggregator_path, workspace_server_defs_path

    root = Path(workspace_root).expanduser()
    defs = workspace_server_defs_path(root, agent)
    if defs is None:
        return None
    return workspace_aggregator_path(root, agent), defs


def _workspace_scope_fingerprint(agent: str, workspace: str) -> str | None:
    ws_paths = _workspace_scope_paths(agent, workspace)
    return scope_config_fingerprint(*ws_paths) if ws_paths is not None else None


def _hook_root_texts(config: dict[str, Any]) -> tuple[str, ...]:
    return tuple(str(root) for root in hook_workspace_roots_from_config(config))


def _cache_key_for_config(config: dict[str, Any]) -> _CytMcpCacheKey:
    agent = tools_hook_cyt_mcp_agent(config)
    workspace = _workspace_from_config(config)

    global_agg, global_defs = _global_scope_paths(agent)
    global_fp = scope_config_fingerprint(global_agg, global_defs)

    ws_fp = _workspace_scope_fingerprint(agent, workspace) if workspace else None
    roots = _hook_root_texts(config) if workspace else ()
    if len(roots) > 1:
        # Multi-root: fold every root (and its scope fingerprint) into the slug so a
        # multi-root request never reuses a single-root cached catalog, or vice versa.
        parts = [f"{root}={_workspace_scope_fingerprint(agent, root) or ''}" for root in roots]
        ws_fp = "multi-root:" + "|".join(parts)
    else:
        roots = ()
    slug = merged_hook_catalog_slug(global_fp, ws_fp) if ws_fp else global_fp

    return _CytMcpCacheKey(agent=agent, slug=slug, workspace=workspace, roots=roots)


def cyt_mcp_catalog_slug(config: dict[str, Any] | None = None) -> str:
    return _cache_key_for_config(config or load_config()).slug


def _get_state(cache_key: _CytMcpCacheKey) -> _CytMcpCatalogState:
    with _catalog_lock:
        state = _catalog_states.get(cache_key)
        if state is None:
            state = _CytMcpCatalogState()
            _catalog_states[cache_key] = state
        return state


def _snapshot_tools(state: _CytMcpCatalogState) -> list[dict[str, Any]]:
    with _catalog_lock:
        return copy.deepcopy(state.tools)


def _apply_catalog_to_state(
    state: _CytMcpCatalogState,
    tools: list[dict[str, Any]],
    *,
    content_hash: str,
    config: dict[str, Any] | None = None,
) -> None:
    tools = _drop_cyt_mcp_tools_missing_identity(tools)
    with _catalog_lock:
        state.tools = tools
        state.updated_at = time.monotonic()
        state.catalog_content_hash = content_hash
    if config is not None:
        from cyt.tools.master_cache_scheduler import schedule_master_catalog_refresh

        schedule_master_catalog_refresh(config)


# Multi-root only: roots whose ``cyt-mcp-ws`` exposes a workspace-scope tool.
CYT_WORKSPACE_ROOTS_KEY = "cyt_workspace_roots"


def _normalize_catalog_scope(raw: object) -> str | None:
    if not isinstance(raw, str):
        return None
    scope = raw.strip().lower()
    if scope in {"user", "global"}:
        return "user"
    if scope == "workspace":
        return "workspace"
    return None


def _fullest_schemas_from_disk_by_hash() -> dict[str, dict[str, Any]]:
    """Scan cyt-mcp by-hash disk envelopes and return the fullest schema per tool name."""
    from cyt.cyt_mcp.catalog_disk import cyt_mcp_catalog_cache_dir
    from cyt.tools.injection_schema import pick_fullest_input_schema

    cache_dir = cyt_mcp_catalog_cache_dir() / "by-hash"
    if not cache_dir.is_dir():
        return {}
    best: dict[str, dict[str, Any]] = {}
    for path in cache_dir.glob("*.json"):
        if path.suffix != ".json" or ".tmp" in path.name:
            continue
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
            continue
        tools_raw = payload.get("tools")
        if not isinstance(tools_raw, list):
            continue
        for item in tools_raw:
            if not isinstance(item, dict):
                continue
            name = str(item.get("name") or "").strip()
            if not name:
                continue
            schema = pick_fullest_input_schema(item, {"input_schema": best.get(name, {})})
            if schema:
                best[name] = schema
    return best


def _enrich_tools_with_fullest_schemas(
    tools: list[dict[str, Any]],
    *,
    disk_schemas: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Merge registry/disk tool rows with the fullest known input_schema per name."""
    from cyt.tools.injection_schema import pick_fullest_input_schema

    disk = disk_schemas if disk_schemas is not None else _fullest_schemas_from_disk_by_hash()
    if not disk:
        return tools
    enriched: list[dict[str, Any]] = []
    for tool in tools:
        name = str(tool.get("name") or "").strip()
        fuller = disk.get(name)
        if not name or not fuller:
            enriched.append(tool)
            continue
        merged = copy.deepcopy(tool)
        merged["input_schema"] = pick_fullest_input_schema(tool, {"input_schema": fuller})
        enriched.append(merged)
    return enriched


def _normalize_tool(tool: dict[str, Any]) -> dict[str, Any] | None:
    from cyt_mcp.search import is_meta_tool

    name = str(tool.get("name") or "").strip()
    if not name:
        return None
    if is_meta_tool(name):
        return None
    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        schema = tool.get("inputSchema")
    if not isinstance(schema, dict):
        schema = {}
    normalized: dict[str, Any] = {
        "name": name,
        "input_schema": schema,
        "cyt_catalog_source": "cyt_mcp",
    }
    cyt_scope = _normalize_catalog_scope(tool.get("cyt_catalog_scope"))
    if cyt_scope is not None:
        normalized["cyt_catalog_scope"] = cyt_scope
    if tool.get("description") is not None:
        normalized["description"] = str(tool["description"])
    server_key = tool.get("server_key")
    tool_name = tool.get("tool_name")
    if isinstance(server_key, str) and server_key.strip():
        normalized["server_key"] = server_key.strip()
    if isinstance(tool_name, str) and tool_name.strip():
        normalized["tool_name"] = tool_name.strip()
    owners = _owner_roots(tool)
    if owners:
        normalized[CYT_WORKSPACE_ROOTS_KEY] = owners
    return normalized


def _owner_roots(tool: dict[str, Any]) -> list[str]:
    owners = tool.get(CYT_WORKSPACE_ROOTS_KEY)
    if not isinstance(owners, list):
        return []
    return [str(item) for item in owners if isinstance(item, str) and item.strip()]


def _cyt_mcp_tool_has_required_identity(tool: dict[str, Any]) -> bool:
    server_key = str(tool.get("server_key") or tool.get("mcp_server") or "").strip()
    tool_name = str(tool.get("tool_name") or "").strip()
    return bool(server_key and tool_name)


def _drop_cyt_mcp_tools_missing_identity(tools: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    kept: list[dict[str, Any]] = []
    dropped: list[str] = []
    for tool in tools:
        if _cyt_mcp_tool_has_required_identity(tool):
            kept.append(tool)
            continue
        name = str(tool.get("name") or "").strip()
        if name:
            dropped.append(name)
    if dropped:
        logger.warning(
            "cyt-mcp catalog dropped %d tools missing server_key/tool_name: %s",
            len(dropped),
            ", ".join(sorted(set(dropped))[:10]),
        )
    return kept


def _normalize_tools_list(tools: Sequence[Any]) -> list[dict[str, Any]]:
    from cyt_mcp.tool_identity import enrich_tool_identity, server_keys_for_enrichment

    normalized: list[dict[str, Any]] = []
    for item in tools:
        if not isinstance(item, dict):
            continue
        tool = _normalize_tool(item)
        if tool is not None:
            normalized.append(tool)
    if not normalized:
        return []
    server_keys = server_keys_for_enrichment(normalized)
    enriched = [enrich_tool_identity(tool, server_keys) for tool in normalized]
    return _drop_cyt_mcp_tools_missing_identity(enriched)


def _filter_tools_by_permissions(
    config: dict[str, Any],
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    from cyt.permissions.runtime import filter_catalog_tool_dicts, resolve_effective_permissions

    effective = resolve_effective_permissions(config=config)
    return filter_catalog_tool_dicts(tools, effective.mcp.deny)


def _ready_catalog_tools(
    config: dict[str, Any],
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    filtered = _drop_cyt_mcp_tools_missing_identity(tools)
    return _filter_tools_by_permissions(config, filtered)


def _normalize_catalog_payload(payload: dict[str, Any]) -> list[dict[str, Any]]:
    tools_raw = payload.get("tools")
    if not isinstance(tools_raw, list):
        return []
    return _normalize_tools_list(tools_raw)


def _tool_server_key(tool: dict[str, Any]) -> str:
    server_key = tool.get("server_key")
    if isinstance(server_key, str) and server_key.strip():
        return server_key.strip()
    return ""


def tool_server_key(tool: dict[str, Any]) -> str:
    """Public alias for catalog tool server grouping."""
    return _tool_server_key(tool)


def group_tools_by_mcp_server(tools: Sequence[Any]) -> dict[str, list[dict[str, Any]]]:
    """Group normalized catalog tools by MCP server key."""
    grouped: dict[str, list[dict[str, Any]]] = {}
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        key = _tool_server_key(tool) or "(unknown)"
        grouped.setdefault(key, []).append(tool)
    return grouped


def _disk_catalog_tools(cache_key: _CytMcpCacheKey) -> list[dict[str, Any]]:
    envelope = read_disk_catalog(cache_key.slug)
    if envelope is None:
        return []
    tools = envelope.get("tools")
    if not isinstance(tools, list):
        return []
    return _normalize_tools_list(tools)


def _cache_key_roots(cache_key: _CytMcpCacheKey) -> tuple[str, ...]:
    """Every workspace root of *cache_key* (primary first); ``()`` for user scope."""
    if cache_key.roots:
        return cache_key.roots
    return (cache_key.workspace,) if cache_key.workspace else ()


def _workspace_scope_disk_tools(cache_key: _CytMcpCacheKey) -> list[dict[str, Any]]:
    """Ws-scoped disk catalogs of every root (primary first wins on name conflicts)."""
    merged: list[dict[str, Any]] = []
    seen: set[str] = set()
    for root in _cache_key_roots(cache_key):
        for tool in _workspace_scope_disk_tools_for_root(cache_key.agent, root):
            name = str(tool.get("name") or "").strip()
            if name and name in seen:
                continue
            if name:
                seen.add(name)
            merged.append(tool)
    return merged


def _workspace_scope_disk_tools_for_root(agent: str, workspace: str) -> list[dict[str, Any]]:
    """Load one root's ws-scoped disk catalog (separate slug from merged hook cache)."""
    if not workspace:
        return []
    ws = Path(workspace).expanduser()
    from cyt_mcp.workspace_catalog import workspace_aggregator_path, workspace_server_defs_path

    agg_path = workspace_aggregator_path(ws, agent)
    defs_path = workspace_server_defs_path(ws, agent)
    if not agg_path.is_file() or defs_path is None or not defs_path.is_file():
        return []
    try:
        from cyt_mcp.config import _infer_catalog_scope

        raw = yaml.safe_load(agg_path.read_text(encoding="utf-8"))
        if not isinstance(raw, dict):
            return []
        if _infer_catalog_scope(raw, agg_path) != "workspace":
            return []
        try:
            workspace_key = str(ws.resolve())
        except OSError:
            workspace_key = str(ws)
        slug = scope_config_fingerprint(
            agg_path,
            defs_path,
            version=workspace_key,
        )
    except (ValueError, OSError, yaml.YAMLError):
        return []
    envelope = read_disk_catalog(slug)
    if envelope is None:
        return []
    tools = envelope.get("tools")
    if not isinstance(tools, list):
        return []
    return _normalize_tools_list(tools)


def _server_keys_for_tools(tools: Sequence[dict[str, Any]]) -> set[str]:
    return {key for key in (_tool_server_key(tool) for tool in tools) if key}


def _preserve_tools_for_servers(
    new_tools: list[dict[str, Any]],
    fallback_sources: Sequence[Sequence[dict[str, Any]]],
    server_keys: set[str],
) -> list[dict[str, Any]]:
    if not server_keys:
        return new_tools
    new_names = {str(tool.get("name", "")) for tool in new_tools if str(tool.get("name", ""))}
    preserved: list[dict[str, Any]] = []
    seen: set[str] = set()
    for source in fallback_sources:
        for tool in source:
            name = str(tool.get("name", ""))
            if not name or name in new_names or name in seen:
                continue
            if _tool_server_key(tool) not in server_keys:
                continue
            preserved.append(copy.deepcopy(tool))
            seen.add(name)
    if not preserved:
        return new_tools
    return [*new_tools, *preserved]


def _merge_degraded_backend_tools(
    new_tools: list[dict[str, Any]],
    existing_tools: list[dict[str, Any]],
    degraded_servers: Sequence[str],
    *,
    disk_tools: Sequence[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Keep prior tools for backends that failed to mount on this live fetch."""
    degraded = {
        server.strip() for server in degraded_servers if isinstance(server, str) and server.strip()
    }
    fallback_sources: list[list[dict[str, Any]]] = []
    if existing_tools:
        fallback_sources.append(list(existing_tools))
    if disk_tools:
        fallback_sources.append(list(disk_tools))

    servers_to_preserve = set(degraded)
    if disk_tools:
        disk_servers = _server_keys_for_tools(disk_tools)
        live_servers = _server_keys_for_tools(new_tools)
        servers_to_preserve |= disk_servers - live_servers

    if not servers_to_preserve or not fallback_sources:
        return new_tools

    merged = _preserve_tools_for_servers(new_tools, fallback_sources, servers_to_preserve)
    preserved_count = len(merged) - len(new_tools)
    if preserved_count:
        logger.info(
            "cyt-mcp catalog preserved %d tools for backends: %s",
            preserved_count,
            ", ".join(sorted(servers_to_preserve)),
        )
    return merged


def _usr_scope_disk_catalog(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Load user-scoped cyt-mcp tools from the global install-scope disk cache."""
    agent = tools_hook_cyt_mcp_agent(config)
    global_agg, global_defs = _global_scope_paths(agent)
    global_fp = scope_config_fingerprint(global_agg, global_defs)
    cache_key = _CytMcpCacheKey(agent=agent, slug=global_fp, workspace="")
    return _disk_catalog_tools(cache_key)


def _user_scoped_tools_from_merged_disk(config: dict[str, Any]) -> list[dict[str, Any]]:
    """Return user-origin tools stored in the workspace-merged disk envelope."""
    cache_key = _cache_key_for_config(config)
    return [
        tool
        for tool in _disk_catalog_tools(cache_key)
        if _normalize_catalog_scope(tool.get("cyt_catalog_scope")) == "user"
    ]


def _merge_missing_user_scope_catalog_tools(
    config: dict[str, Any],
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Union user-scoped tools when the hook registry only has the workspace layer."""
    existing_names = {str(tool.get("name") or "") for tool in tools if str(tool.get("name") or "")}
    if any(_normalize_catalog_scope(tool.get("cyt_catalog_scope")) == "user" for tool in tools):
        return tools

    candidates: list[dict[str, Any]] = []
    candidates.extend(_usr_scope_disk_catalog(config))
    candidates.extend(_user_scoped_tools_from_merged_disk(config))
    if not candidates:
        return tools

    merged = list(tools)
    for tool in candidates:
        name = str(tool.get("name") or "").strip()
        if not name or name in existing_names:
            continue
        stamped = copy.deepcopy(tool)
        if _normalize_catalog_scope(stamped.get("cyt_catalog_scope")) is None:
            stamped["cyt_catalog_scope"] = "user"
        merged.append(stamped)
        existing_names.add(name)
    if len(merged) > len(tools):
        logger.info(
            "cyt-mcp catalog merged %d user-scoped tools from disk",
            len(merged) - len(tools),
        )
    return merged


def _configured_server_keys_for_hydration(cache_key: _CytMcpCacheKey) -> set[str]:
    """MCP backends still declared in aggregator/server-def configs for every root."""
    from cyt_mcp.config import load_known_mcp_server_keys

    project_roots: tuple[str | None, ...] = tuple(
        root for root in (str(item or "").strip() for item in _cache_key_roots(cache_key)) if root
    ) or (None,)
    keys: set[str] = set()
    for project_root in project_roots:
        keys.update(
            str(key).strip()
            for key in load_known_mcp_server_keys(
                agent=cache_key.agent,
                project_root=project_root,
            )
            if str(key).strip()
        )
    return keys


def _hydrate_missing_servers_from_disk(
    cache_key: _CytMcpCacheKey,
    tools: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    merged_disk_tools = _disk_catalog_tools(cache_key)
    ws_disk_tools = _workspace_scope_disk_tools(cache_key)
    disk_sources: list[list[dict[str, Any]]] = []
    if merged_disk_tools:
        disk_sources.append(merged_disk_tools)
    if ws_disk_tools:
        disk_sources.append(ws_disk_tools)
    if not disk_sources:
        return tools
    all_disk_tools = [tool for source in disk_sources for tool in source]
    missing_servers = _server_keys_for_tools(all_disk_tools) - _server_keys_for_tools(tools)
    configured_servers = _configured_server_keys_for_hydration(cache_key)
    if configured_servers:
        missing_servers = missing_servers & configured_servers
    if not missing_servers:
        return tools
    merged = _preserve_tools_for_servers(tools, disk_sources, missing_servers)
    if len(merged) > len(tools):
        logger.info(
            "cyt-mcp catalog hydrated %d tools from disk for backends: %s",
            len(merged) - len(tools),
            ", ".join(sorted(missing_servers)),
        )
    return merged


def _registry_has_push(config: dict[str, Any], *, allow_stale: bool = True) -> bool:
    """True when the hook registry holds at least one tool (before identity filtering)."""
    from cyt.hook.catalog_registry import hydrate_catalog_registry_for_read

    hydrate_catalog_registry_for_read()
    return bool(_registry_tools_for_all_roots(config, allow_stale=allow_stale))


def _registry_tools_for_all_roots(
    config: dict[str, Any],
    *,
    allow_stale: bool = True,
) -> list[dict[str, Any]]:
    """Union of ``catalog_for_hook`` over every hook root; primary wins on name conflicts.

    In multi-root sessions each workspace-scope tool records the roots that expose it
    (``cyt_workspace_roots``, primary first) so injection and the tool gate can tell
    which per-root ``cyt-mcp-ws`` server serves it. Names stay unique.
    """
    from cyt.hook.catalog_registry import catalog_for_hook

    agent = tools_hook_cyt_mcp_agent(config)
    roots = hook_workspace_roots_from_config(config)
    if len(roots) <= 1:
        workspace = roots[0] if roots else hook_workspace_from_config(config)
        return catalog_for_hook(agent, workspace, allow_stale=allow_stale)
    merged: list[dict[str, Any]] = []
    by_name: dict[str, dict[str, Any]] = {}
    for root in roots:
        root_text = str(root)
        for tool in catalog_for_hook(agent, root, allow_stale=allow_stale):
            name = str(tool.get("name") or "").strip()
            is_ws = _normalize_catalog_scope(tool.get("cyt_catalog_scope")) == "workspace"
            kept = by_name.get(name) if name else None
            if kept is not None:
                owners = kept.get(CYT_WORKSPACE_ROOTS_KEY)
                if is_ws and isinstance(owners, list) and root_text not in owners:
                    owners.append(root_text)
                continue
            if is_ws:
                tool = {**tool, CYT_WORKSPACE_ROOTS_KEY: [root_text]}
            if name:
                by_name[name] = tool
            merged.append(tool)
    return merged


def _fetch_catalog_from_registry(
    config: dict[str, Any],
    *,
    allow_stale: bool = True,
) -> list[dict[str, Any]]:
    from cyt.hook.catalog_registry import hydrate_catalog_registry_for_read

    hydrate_catalog_registry_for_read()
    tools = _registry_tools_for_all_roots(config, allow_stale=allow_stale)
    tools = _merge_missing_user_scope_catalog_tools(config, tools)
    tools = _enrich_tools_with_fullest_schemas(tools)
    return _normalize_tools_list(tools)


def _registry_wait_seconds(cfg: dict[str, Any], *, cold_start: bool) -> float:
    if not cold_start:
        return STEADY_STATE_REGISTRY_WAIT_SECONDS
    cache_settings = tools_hook_cyt_mcp_cache_settings(cfg)
    raw = cache_settings.get("registry_wait_seconds", DEFAULT_COLD_START_REGISTRY_WAIT_SECONDS)
    try:
        return max(0.0, float(raw))
    except (TypeError, ValueError):
        return DEFAULT_COLD_START_REGISTRY_WAIT_SECONDS


def _wait_for_registry_catalog(
    config: dict[str, Any],
    *,
    cache_key: _CytMcpCacheKey | None = None,
    cold_start: bool = False,
) -> list[dict[str, Any]]:
    cfg = config
    wait_seconds = _registry_wait_seconds(cfg, cold_start=cold_start)
    deadline = time.monotonic() + wait_seconds
    while time.monotonic() < deadline:
        if _registry_has_push(cfg, allow_stale=True):
            return _fetch_catalog_from_registry(cfg, allow_stale=True)
        time.sleep(BLOCKING_REGISTRY_POLL_SECONDS)
    return _fetch_catalog_from_registry(cfg, allow_stale=True)


def _write_catalog_disk(cache_key: _CytMcpCacheKey, tools: list[dict[str, Any]]) -> None:
    content_hash = raw_catalog_content_hash(tools)
    write_disk_catalog(
        cache_key.slug,
        agent=cache_key.agent,
        tools=tools,
        content_hash=content_hash,
    )


def _load_catalog_from_disk(
    cache_key: _CytMcpCacheKey,
    *,
    config: dict[str, Any] | None = None,
) -> bool:
    envelope = read_disk_catalog(cache_key.slug)
    if envelope is None:
        return False
    tools = envelope.get("tools")
    if not isinstance(tools, list):
        return False
    normalized = _normalize_tools_list(tools)
    content_hash = str(envelope.get("catalog_content_hash") or raw_catalog_content_hash(normalized))
    state = _get_state(cache_key)
    _apply_catalog_to_state(
        state,
        copy.deepcopy(normalized),
        content_hash=content_hash,
        config=config,
    )
    logger.debug(
        "cyt-mcp catalog disk_hit slug=%s catalog_content_hash=%s tool_count=%d",
        cache_key.slug,
        content_hash[:12],
        len(normalized),
    )
    return True


def load_cyt_mcp_catalog_from_disk(config: dict[str, Any] | None = None) -> bool:
    cfg = config or load_config()
    if not _runtime_active(cfg):
        return False
    cache_key = _cache_key_for_config(cfg)
    state = _get_state(cache_key)
    with _catalog_lock:
        if state.tools:
            return True
    return _load_catalog_from_disk(cache_key, config=cfg)


def _ensure_scheduler_started(cfg: dict[str, Any]) -> None:
    from cyt.cyt_mcp.cache_scheduler import start_cyt_mcp_cache_scheduler

    start_cyt_mcp_cache_scheduler(cfg)


def _refresh_from_registry(
    cfg: dict[str, Any],
    cache_key: _CytMcpCacheKey,
    *,
    blocking: bool,
    cold_start: bool = False,
) -> list[dict[str, Any]]:
    state = _get_state(cache_key)
    if blocking:
        tools = _wait_for_registry_catalog(cfg, cache_key=cache_key, cold_start=cold_start)
    else:
        tools = _fetch_catalog_from_registry(cfg, allow_stale=True)

    if not tools:
        snapshot = _snapshot_tools(state)
        if snapshot:
            return _ready_catalog_tools(cfg, snapshot)
        disk_tools = _disk_catalog_tools(cache_key)
        if disk_tools:
            filtered = _ready_catalog_tools(cfg, disk_tools)
            content_hash = raw_catalog_content_hash(filtered)
            _apply_catalog_to_state(state, filtered, content_hash=content_hash, config=cfg)
            return copy.deepcopy(filtered)
        return []

    hydrated = _hydrate_missing_servers_from_disk(cache_key, tools)
    filtered = _ready_catalog_tools(cfg, hydrated)
    content_hash = raw_catalog_content_hash(filtered)
    _apply_catalog_to_state(state, filtered, content_hash=content_hash, config=cfg)
    _write_catalog_disk(cache_key, filtered)
    _ensure_scheduler_started(cfg)
    return copy.deepcopy(filtered)


def _get_cyt_mcp_catalog_impl(
    cfg: dict[str, Any],
    *,
    blocking: bool,
    force: bool,
    cold_start: bool = False,
) -> list[dict[str, Any]] | None:
    cache_key = _cache_key_for_config(cfg)
    state = _get_state(cache_key)

    with _catalog_lock:
        has_memory = bool(state.tools)

    if not has_memory:
        _load_catalog_from_disk(cache_key, config=cfg)
        with _catalog_lock:
            has_memory = bool(state.tools)

    if force or blocking or not has_memory:
        tools = _refresh_from_registry(
            cfg,
            cache_key,
            blocking=blocking or not has_memory,
            cold_start=cold_start,
        )
        if tools:
            return _ready_catalog_tools(cfg, tools)
        if has_memory:
            return _ready_catalog_tools(cfg, _snapshot_tools(state))
        if not blocking:
            _ensure_scheduler_started(cfg)
            from cyt.cyt_mcp.cache_scheduler import schedule_cyt_mcp_catalog_refresh

            schedule_cyt_mcp_catalog_refresh(cfg, force=True)
        return None

    _ensure_scheduler_started(cfg)
    from cyt.cyt_mcp.cache_scheduler import schedule_cyt_mcp_catalog_refresh

    schedule_cyt_mcp_catalog_refresh(cfg)
    snapshot = _snapshot_tools(state)
    hydrated = _hydrate_missing_servers_from_disk(cache_key, snapshot)
    if len(hydrated) != len(snapshot):
        content_hash = raw_catalog_content_hash(hydrated)
        filtered = _ready_catalog_tools(cfg, hydrated)
        _apply_catalog_to_state(state, filtered, content_hash=content_hash, config=cfg)
        return copy.deepcopy(filtered)
    return _ready_catalog_tools(cfg, snapshot)


def get_cyt_mcp_catalog(
    config: dict[str, Any] | None = None,
    *,
    blocking: bool = False,
    force: bool = False,
    cold_start: bool = False,
) -> list[dict[str, Any]] | None:
    cfg = config or load_config()
    if not _runtime_active(cfg):
        return None
    return _get_cyt_mcp_catalog_impl(
        cfg,
        blocking=blocking,
        force=force,
        cold_start=cold_start,
    )


def cyt_mcp_catalog_fingerprint(config: dict[str, Any] | None = None) -> str:
    cfg = config or load_config()
    if not _runtime_active(cfg):
        return ""
    cache_key = _cache_key_for_config(cfg)
    state = _get_state(cache_key)
    with _catalog_lock:
        if state.catalog_content_hash:
            return state.catalog_content_hash
    envelope = read_disk_catalog(cache_key.slug)
    if envelope is None:
        return ""
    return str(envelope.get("catalog_content_hash") or "")


def apply_fetched_catalog(
    config: dict[str, Any],
    tools: list[dict[str, Any]],
    *,
    degraded_servers: Sequence[str] | None = None,
) -> None:
    cache_key = _cache_key_for_config(config)
    state = _get_state(cache_key)
    existing = _snapshot_tools(state)
    disk_tools = _disk_catalog_tools(cache_key)
    normalized = _normalize_tools_list(tools)
    merged = _merge_degraded_backend_tools(
        normalized,
        existing,
        degraded_servers or (),
        disk_tools=disk_tools,
    )
    hydrated = _hydrate_missing_servers_from_disk(cache_key, merged)
    filtered = _ready_catalog_tools(config, hydrated)
    content_hash = raw_catalog_content_hash(filtered)
    _apply_catalog_to_state(state, filtered, content_hash=content_hash, config=config)
    _write_catalog_disk(cache_key, filtered)
