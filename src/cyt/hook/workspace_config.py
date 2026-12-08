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
from cyt_client.rules_file import workspace_root_from_payload, workspace_roots_from_payload

logger = logging.getLogger(__name__)

HOOK_WORKSPACE_CONFIG_KEY = "_cyt_hook_workspace_root"
HOOK_WORKSPACE_ROOTS_CONFIG_KEY = "_cyt_hook_workspace_roots"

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


def _hook_agent_name(agent: str) -> HookAgentName:
    normalized = (agent or "cursor").strip().lower()
    if normalized not in {"cursor", "claude", "codex"}:
        normalized = "cursor"
    return normalized  # type: ignore[return-value]


def _workspace_overlay_for_root(
    workspace: Path,
    agent_name: HookAgentName,
    global_config: dict[str, Any],
    *,
    primary: bool = True,
) -> dict[str, Any]:
    """Filtered ``.agents/cyt/config/config.yaml`` overlay for one workspace root.

    Only the *primary* root's config is migrated in place (legacy path promotion and
    schema migration). Secondary roots are read-only: their config file (canonical,
    else a legacy path as-is) is loaded without touching disk.
    """
    scope = CytInstallScope(workspace_root=workspace)
    workspace_config_path = scope.resolve_workspace_cyt_config_path(agent_name)
    if workspace_config_path is None or not workspace_config_path.is_file():
        return {}

    if primary:
        from cyt.migrations.migrate import maybe_migrate_config_file
        from cyt.migrations.workspace_paths import ensure_canonical_workspace_config

        ensure_canonical_workspace_config(scope)
        resolved_path = scope.resolve_workspace_cyt_config_path(agent_name)
        if resolved_path is None or not resolved_path.is_file():
            return {}
        maybe_migrate_config_file(resolved_path, scope="workspace")
    else:
        resolved_path = workspace_config_path
    return filter_workspace_overlay(
        _load_yaml_dict(resolved_path),
        global_config,
        workspace=workspace,
    )


def _collect_permission_deny_lists(
    node: object,
    path: tuple[str, ...],
    out: dict[tuple[str, ...], list[Any]],
) -> None:
    """Record every ``…permissions.deny`` list in *node*, keyed by its key path."""
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        child = (*path, str(key))
        if key == "permissions" and isinstance(value, dict):
            deny = value.get("deny")
            if isinstance(deny, list):
                out.setdefault((*child, "deny"), []).extend(deny)
        _collect_permission_deny_lists(value, child, out)


def _dedupe_deny_entries(entries: list[Any]) -> list[Any]:
    merged: list[Any] = []
    seen: set[str] = set()
    for item in entries:
        key = repr(item) if isinstance(item, (dict, list)) else str(item).strip()
        if not key or key in seen:
            continue
        seen.add(key)
        merged.append(item)
    return merged


def _set_at_path(config: dict[str, Any], path: tuple[str, ...], value: list[Any]) -> None:
    node: object = config
    for key in path[:-1]:
        if not isinstance(node, dict):
            return
        child = node.get(key)
        if child is None:
            child = {}
            node[key] = child
        node = child
    if isinstance(node, dict):
        node[path[-1]] = value


def _collect_permission_allow_paths(
    node: object,
    path: tuple[str, ...],
    out: set[tuple[str, ...]],
) -> None:
    if not isinstance(node, dict):
        return
    for key, value in node.items():
        child = (*path, str(key))
        if key == "permissions" and isinstance(value, dict) and "allow" in value:
            out.add((*child, "allow"))
        _collect_permission_allow_paths(value, child, out)


def _value_at_path(config: object, path: tuple[str, ...]) -> tuple[bool, Any]:
    node = config
    for key in path:
        if not isinstance(node, dict) or key not in node:
            return False, None
        node = node[key]
    return True, node


def _restrict_allow_lists_to_primary(
    merged: dict[str, Any],
    global_config: dict[str, Any],
    primary_overlay: dict[str, Any],
) -> None:
    """``permissions.allow`` comes from the primary root, else global; never a secondary."""
    import copy

    paths: set[tuple[str, ...]] = set()
    _collect_permission_allow_paths(merged, (), paths)
    for path in paths:
        for source in (primary_overlay, global_config):
            found, value = _value_at_path(source, path)
            if found:
                _set_at_path(merged, path, copy.deepcopy(value))
                break
        else:
            found, parent = _value_at_path(merged, path[:-1])
            if found and isinstance(parent, dict):
                parent.pop(path[-1], None)


def merge_multi_root_config(
    global_config: dict[str, Any],
    overlays: list[dict[str, Any]],
) -> dict[str, Any]:
    """Merge per-root overlays (primary first) over *global_config*.

    Earlier roots win conflicting keys (the primary is applied last). Every
    ``permissions.deny`` list, at any depth, is the union across global + all
    roots so no root can drop another root's denial; ``permissions.allow`` lists
    come only from the primary root (else global), so a secondary root can never
    widen access.
    """
    present = [overlay for overlay in overlays if overlay]
    if not present:
        return global_config
    merged = global_config
    for overlay in reversed(present):
        merged = deep_merge(merged, overlay)
    deny_lists: dict[tuple[str, ...], list[Any]] = {}
    for layer in (global_config, *present):
        _collect_permission_deny_lists(layer, (), deny_lists)
    for path, entries in deny_lists.items():
        _set_at_path(merged, path, _dedupe_deny_entries(entries))
    _restrict_allow_lists_to_primary(merged, global_config, overlays[0] if overlays else {})
    return merged


def resolve_hook_request_config(
    payload: dict[str, Any],
    agent: str,
    *,
    base_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Deep-merge global CYT config + each root's ``.agents/cyt/config/config.yaml``.

    Roots come from :func:`workspace_roots_from_payload` (primary first). Each
    overlay is passed through :func:`filter_workspace_overlay` with its own trust,
    then merged by :func:`merge_multi_root_config`. Returns the primary root.
    """
    config, roots = resolve_hook_request_config_roots(
        payload,
        agent,
        base_config=base_config,
    )
    return config, roots[0] if roots else None


def resolve_hook_request_config_roots(
    payload: dict[str, Any],
    agent: str,
    *,
    base_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], list[Path]]:
    """Like :func:`resolve_hook_request_config` but returns every workspace root."""
    roots = workspace_roots_from_payload(payload)
    if not roots:
        primary = workspace_root_from_payload(payload)
        roots = [primary] if primary is not None else []
    global_config = (
        base_config if base_config is not None else load_config(DEFAULT_USER_CONFIG_PATH)
    )
    if not roots:
        return global_config, []

    agent_name = _hook_agent_name(agent)
    overlays = [
        _workspace_overlay_for_root(root, agent_name, global_config, primary=index == 0)
        for index, root in enumerate(roots)
    ]
    return merge_multi_root_config(global_config, overlays), roots


def apply_hook_workspace(
    payload: dict[str, Any],
    agent: str,
    *,
    base_config: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], Path | None]:
    """Resolve the merged multi-root config and attach primary + roots to it.

    *payload* only needs ``cwd`` and/or ``workspace_roots`` (proxy callers pass a
    synthetic ``{"cwd": ..., "workspace_roots": [...]}``).
    """
    config, roots = resolve_hook_request_config_roots(payload, agent, base_config=base_config)
    primary = roots[0] if roots else None
    return set_hook_workspace_in_config(config, primary, roots=roots), primary


def _absolute_root_text(root: Path) -> str | None:
    from cyt.hook.workspace_resolution import (
        WorkspacePathNotAbsoluteError,
        resolve_absolute_workspace_path,
    )

    try:
        return str(resolve_absolute_workspace_path(root, label="hook workspace"))
    except WorkspacePathNotAbsoluteError:
        return None


def set_hook_workspace_in_config(
    config: dict[str, Any],
    workspace: Path | None,
    roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Attach hook workspace root (and all roots, primary first) to a config copy."""
    import copy

    merged = copy.deepcopy(config)
    if workspace is None:
        merged.pop(HOOK_WORKSPACE_CONFIG_KEY, None)
        merged.pop(HOOK_WORKSPACE_ROOTS_CONFIG_KEY, None)
        return merged
    from cyt.hook.workspace_resolution import resolve_absolute_workspace_path

    primary = str(resolve_absolute_workspace_path(workspace, label="hook workspace"))
    merged[HOOK_WORKSPACE_CONFIG_KEY] = primary
    texts = [primary]
    seen = {os.path.normcase(primary)}
    for root in roots or []:
        text = _absolute_root_text(root)
        if text is None or os.path.normcase(text) in seen:
            continue
        seen.add(os.path.normcase(text))
        texts.append(text)
    merged[HOOK_WORKSPACE_ROOTS_CONFIG_KEY] = texts
    return merged


def hook_workspace_roots_from_config(config: dict[str, Any] | None) -> list[Path]:
    """All hook workspace roots (primary first); ``[primary]`` or ``[]`` when unset."""
    primary = hook_workspace_from_config(config)
    if primary is None:
        return []
    roots = [primary]
    raw = config.get(HOOK_WORKSPACE_ROOTS_CONFIG_KEY) if config else None
    if not isinstance(raw, list):
        return roots
    from cyt.hook.workspace_resolution import (
        WorkspacePathNotAbsoluteError,
        require_absolute_workspace_dir,
    )

    seen = {os.path.normcase(str(primary))}
    for item in raw:
        if not isinstance(item, str) or not item.strip():
            continue
        try:
            path = require_absolute_workspace_dir(item.strip(), label="hook workspace")
        except (WorkspacePathNotAbsoluteError, ValueError, OSError):
            continue
        key = os.path.normcase(str(path))
        if key in seen:
            continue
        seen.add(key)
        roots.append(path)
    return roots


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
