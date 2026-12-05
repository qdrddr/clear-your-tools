"""Read/write cyt-native permission overlays in config.yaml."""

from __future__ import annotations

import hashlib
import logging
import os
import threading
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Literal

from cyt.config import save_user_config
from cyt.permissions.match import (
    format_skill_path_permission_entry,
    normalize_permission_tool_input,
    normalize_skill_name,
    parse_mcp_deny_entry,
    parse_skill_permission_entry,
    resolve_gateway_wrapped_tool,
    skill_path_matches_rule,
    split_catalog_tool_name,
)
from cyt.permissions.paths import (
    PermissionAgentTarget,
    PermissionScope,
    permissions_config_path,
)

logger = logging.getLogger(__name__)

PermissionKind = Literal["mcp", "skills"]

# Lock files live under the user config dir (never next to a workspace config.yaml,
# where they could end up committed).
_LOCK_DIR = Path("~/.config/cyt/locks")
_LOCK_TIMEOUT_SECONDS = 10.0
_held_locks = threading.local()


def _lock_path_for(path: Path) -> Path:
    try:
        resolved = path.expanduser().resolve()
    except OSError:
        resolved = path.expanduser().absolute()
    digest = hashlib.sha256(os.path.normcase(str(resolved)).encode("utf-8")).hexdigest()
    return _LOCK_DIR.expanduser() / f"permissions-{digest[:16]}.lock"


@contextmanager
def permissions_file_lock(path: Path) -> Generator[None]:
    """Serialize read-modify-write of a permissions ``config.yaml`` across processes.

    Re-entrant within a thread. If the lock cannot be taken (read-only config dir,
    or another writer holds it past the timeout) the update proceeds unlocked with a
    warning rather than failing the command.
    """
    lock_path = _lock_path_for(path)
    held: set[str] = getattr(_held_locks, "paths", set())
    _held_locks.paths = held
    key = str(lock_path)
    if key in held:
        yield
        return
    from cyt.platform.filelock import acquire_exclusive_file_lock, release_exclusive_file_lock

    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = lock_path.open("a+", encoding="utf-8")
    except OSError as exc:
        logger.warning("could not open permissions lock %s: %s", lock_path, exc)
        yield
        return
    with handle:
        try:
            acquire_exclusive_file_lock(handle.fileno(), timeout=_LOCK_TIMEOUT_SECONDS)
            locked = True
        except (TimeoutError, OSError) as exc:
            logger.warning("permissions lock %s not acquired (%s); writing unlocked", key, exc)
            locked = False
        held.add(key)
        try:
            yield
        finally:
            held.discard(key)
            if locked:
                try:
                    release_exclusive_file_lock(handle.fileno())
                except OSError:
                    pass  # closing the handle drops the lock anyway


def _overlay_path(
    kind: PermissionKind,
    agent_target: PermissionAgentTarget,
) -> tuple[str, ...]:
    if kind == "mcp":
        if agent_target == "all":
            return ("tools", "permissions")
        return ("agents", agent_target, "tools", "permissions")
    if agent_target == "all":
        return (kind, "permissions")
    return ("agents", agent_target, kind, "permissions")


def _legacy_overlay_path(
    kind: PermissionKind,
    agent_target: PermissionAgentTarget,
) -> tuple[str, ...] | None:
    if kind != "mcp":
        return None
    if agent_target == "all":
        return ("mcp", "permissions")
    return ("agents", agent_target, "mcp", "permissions")


def _get_nested(config: dict[str, Any], keys: tuple[str, ...]) -> dict[str, Any]:
    current: dict[str, Any] = config
    for key in keys[:-1]:
        block = current.get(key)
        if not isinstance(block, dict):
            block = {}
            current[key] = block
        current = block
    return current


def _permissions_lists(
    config: dict[str, Any],
    keys: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    current = config
    for key in keys:
        block = current.get(key)
        if not isinstance(block, dict):
            return [], []
        current = block
    deny_raw = current.get("deny")
    allow_raw = current.get("allow")
    deny = (
        [str(x).strip() for x in deny_raw if str(x).strip()] if isinstance(deny_raw, list) else []
    )
    allow = (
        [str(x).strip() for x in allow_raw if str(x).strip()] if isinstance(allow_raw, list) else []
    )
    return deny, allow


def load_permissions_lists(
    config: dict[str, Any],
    *,
    kind: PermissionKind,
    agent_target: PermissionAgentTarget,
) -> tuple[list[str], list[str]]:
    deny, allow = _permissions_lists(config, _overlay_path(kind, agent_target))
    if deny or allow:
        return deny, allow
    legacy = _legacy_overlay_path(kind, agent_target)
    if legacy is not None:
        return _permissions_lists(config, legacy)
    return deny, allow


def _build_overlay(
    kind: PermissionKind,
    agent_target: PermissionAgentTarget,
    deny: list[str],
    allow: list[str] | None = None,
) -> dict[str, Any]:
    keys = _overlay_path(kind, agent_target)
    permissions: dict[str, Any] = {"deny": deny}
    if allow is not None:
        permissions["allow"] = allow
    overlay: dict[str, Any] = {}
    current: dict[str, Any] = overlay
    for key in keys[:-1]:
        nested: dict[str, Any] = {}
        current[key] = nested
        current = nested
    current[keys[-1]] = permissions
    return overlay


def _load_config_dict(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    import yaml

    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    return raw if isinstance(raw, dict) else {}


def _save_lists(
    *,
    scope: PermissionScope,
    kind: PermissionKind,
    agent_target: PermissionAgentTarget,
    deny: list[str],
    allow: list[str] | None,
    agent: str,
    global_config_path: Path | None,
    workspace_root: Path | None,
) -> Path:
    path = permissions_config_path(
        scope,
        agent=agent,
        global_config_path=global_config_path,
        workspace_root=workspace_root,
    )
    with permissions_file_lock(path):
        existing = _load_config_dict(path)
        _current_deny, current_allow = load_permissions_lists(
            existing,
            kind=kind,
            agent_target=agent_target,
        )
        merged_allow = allow if allow is not None else current_allow
        overlay = _build_overlay(kind, agent_target, deny, merged_allow)
        # save_user_config writes through a temp file + replace (atomic).
        save_user_config(path, overlay)
    return path


def _remove_server_deny_entries(deny: list[str], server: str) -> list[str]:
    server = server.strip()
    kept: list[str] = []
    for entry in deny:
        rule = parse_mcp_deny_entry(entry)
        if rule is None:
            kept.append(entry)
            continue
        if rule.server == server:
            continue
        kept.append(entry)
    return kept


def _remove_tool_deny_entry(deny: list[str], server: str, tool: str) -> list[str]:
    from cyt.permissions.match import equivalent_mcp_tool_deny_entries

    targets = equivalent_mcp_tool_deny_entries(server, tool)
    return [entry for entry in deny if entry.strip() not in targets]


def disable_mcp_server(
    server: str,
    *,
    scope: PermissionScope,
    agent_target: PermissionAgentTarget,
    agent: str = "cursor",
    global_config_path: Path | None = None,
    workspace_root: Path | None = None,
) -> Path:
    path = permissions_config_path(
        scope,
        agent=agent,
        global_config_path=global_config_path,
        workspace_root=workspace_root,
    )
    with permissions_file_lock(path):
        existing = _load_config_dict(path)
        deny, allow = load_permissions_lists(existing, kind="mcp", agent_target=agent_target)
        name = server.strip()
        if name not in deny:
            deny.append(name)
        config_path = _save_lists(
            scope=scope,
            kind="mcp",
            agent_target=agent_target,
            deny=deny,
            allow=allow,
            agent=agent,
            global_config_path=global_config_path,
            workspace_root=workspace_root,
        )
    from cyt.permissions.mcp_defs import set_mcp_server_enabled_flag

    set_mcp_server_enabled_flag(
        name,
        False,
        agent=agent,
        scope=scope,
        workspace_root=workspace_root,
    )
    return config_path


def enable_mcp_server(
    server: str,
    *,
    scope: PermissionScope,
    agent_target: PermissionAgentTarget,
    agent: str = "cursor",
    global_config_path: Path | None = None,
    workspace_root: Path | None = None,
) -> Path:
    path = permissions_config_path(
        scope,
        agent=agent,
        global_config_path=global_config_path,
        workspace_root=workspace_root,
    )
    with permissions_file_lock(path):
        existing = _load_config_dict(path)
        deny, allow = load_permissions_lists(existing, kind="mcp", agent_target=agent_target)
        deny = _remove_server_deny_entries(deny, server)
        config_path = _save_lists(
            scope=scope,
            kind="mcp",
            agent_target=agent_target,
            deny=deny,
            allow=allow,
            agent=agent,
            global_config_path=global_config_path,
            workspace_root=workspace_root,
        )
    from cyt.permissions.mcp_defs import set_mcp_server_enabled_flag

    set_mcp_server_enabled_flag(
        server.strip(),
        True,
        agent=agent,
        scope=scope,
        workspace_root=workspace_root,
    )
    return config_path


def disable_mcp_tool(
    server: str,
    tool: str,
    *,
    scope: PermissionScope,
    agent_target: PermissionAgentTarget,
    agent: str = "cursor",
    global_config_path: Path | None = None,
    workspace_root: Path | None = None,
) -> Path:
    path = permissions_config_path(
        scope,
        agent=agent,
        global_config_path=global_config_path,
        workspace_root=workspace_root,
    )
    with permissions_file_lock(path):
        existing = _load_config_dict(path)
        deny, allow = load_permissions_lists(existing, kind="mcp", agent_target=agent_target)
        entry = f"{server.strip()}/{tool.strip()}"
        if entry not in deny:
            deny.append(entry)
        return _save_lists(
            scope=scope,
            kind="mcp",
            agent_target=agent_target,
            deny=deny,
            allow=allow,
            agent=agent,
            global_config_path=global_config_path,
            workspace_root=workspace_root,
        )


def enable_mcp_tool(
    server: str,
    tool: str,
    *,
    scope: PermissionScope,
    agent_target: PermissionAgentTarget,
    agent: str = "cursor",
    global_config_path: Path | None = None,
    workspace_root: Path | None = None,
) -> Path:
    path = permissions_config_path(
        scope,
        agent=agent,
        global_config_path=global_config_path,
        workspace_root=workspace_root,
    )
    with permissions_file_lock(path):
        existing = _load_config_dict(path)
        deny, allow = load_permissions_lists(existing, kind="mcp", agent_target=agent_target)
        deny = _remove_tool_deny_entry(deny, server, tool)
        return _save_lists(
            scope=scope,
            kind="mcp",
            agent_target=agent_target,
            deny=deny,
            allow=allow,
            agent=agent,
            global_config_path=global_config_path,
            workspace_root=workspace_root,
        )


def _is_skill_name_deny_entry(entry: str, normalized_name: str) -> bool:
    rule = parse_skill_permission_entry(entry)
    return (
        rule is not None
        and rule.kind == "name"
        and normalize_skill_name(rule.value) == normalized_name
    )


def _remove_skill_name_deny_entry(deny: list[str], skill_name: str) -> list[str]:
    # Matching casefolds skill names (is_skill_name_denied), so removal must too.
    target = normalize_skill_name(skill_name)
    return [entry for entry in deny if not _is_skill_name_deny_entry(entry, target)]


def _remove_skill_path_deny_entry(
    deny: list[str],
    skill_path: str | Path,
    *,
    workspace_root: Path | None = None,
) -> list[str]:
    kept: list[str] = []
    for entry in deny:
        rule = parse_skill_permission_entry(entry)
        if rule is None or rule.kind != "path":
            kept.append(entry)
            continue
        if skill_path_matches_rule(skill_path, rule.value, base=workspace_root):
            continue
        kept.append(entry)
    return kept


def disable_skill(
    skill_name: str,
    *,
    scope: PermissionScope,
    agent_target: PermissionAgentTarget,
    agent: str = "cursor",
    global_config_path: Path | None = None,
    workspace_root: Path | None = None,
    skill_path: str | Path | None = None,
) -> Path:
    path = permissions_config_path(
        scope,
        agent=agent,
        global_config_path=global_config_path,
        workspace_root=workspace_root,
    )
    with permissions_file_lock(path):
        existing = _load_config_dict(path)
        deny, allow = load_permissions_lists(existing, kind="skills", agent_target=agent_target)
        if skill_path is not None:
            entry = format_skill_path_permission_entry(skill_path, workspace_root=workspace_root)
            already_denied = entry in deny
        else:
            entry = skill_name.strip()
            target = normalize_skill_name(entry)
            already_denied = any(_is_skill_name_deny_entry(item, target) for item in deny)
        if not already_denied:
            deny.append(entry)
        return _save_lists(
            scope=scope,
            kind="skills",
            agent_target=agent_target,
            deny=deny,
            allow=allow,
            agent=agent,
            global_config_path=global_config_path,
            workspace_root=workspace_root,
        )


def enable_skill(
    skill_name: str,
    *,
    scope: PermissionScope,
    agent_target: PermissionAgentTarget,
    agent: str = "cursor",
    global_config_path: Path | None = None,
    workspace_root: Path | None = None,
    skill_path: str | Path | None = None,
) -> Path:
    path = permissions_config_path(
        scope,
        agent=agent,
        global_config_path=global_config_path,
        workspace_root=workspace_root,
    )
    with permissions_file_lock(path):
        existing = _load_config_dict(path)
        deny, allow = load_permissions_lists(existing, kind="skills", agent_target=agent_target)
        if skill_path is not None:
            deny = _remove_skill_path_deny_entry(
                deny,
                skill_path,
                workspace_root=workspace_root,
            )
        else:
            deny = _remove_skill_name_deny_entry(deny, skill_name)
        return _save_lists(
            scope=scope,
            kind="skills",
            agent_target=agent_target,
            deny=deny,
            allow=allow,
            agent=agent,
            global_config_path=global_config_path,
            workspace_root=workspace_root,
        )


def _known_mcp_server_keys(agent: str) -> list[str]:
    """Configured backend server keys (may contain ``_``); empty when unavailable."""
    try:
        from cyt_mcp.config import load_known_mcp_server_keys

        return load_known_mcp_server_keys(agent=agent)
    except Exception:
        logger.debug("Could not load MCP server keys for tool name parsing", exc_info=True)
        return []


def _split_mcp_double_underscore_id(value: str) -> tuple[str, str] | None:
    """Split ``mcp__<server>__<tool>`` on its double underscores.

    That is the only unambiguous server/tool boundary when the server key itself
    contains ``_`` (``mcp__brave_search__web``).
    """
    text = str(value or "").strip()
    if not text.startswith("mcp__"):
        return None
    server, sep, tool = text.removeprefix("mcp__").partition("__")
    server = server.strip()
    tool = tool.strip()
    if not sep or not server or not tool:
        return None
    return server, tool


def parse_server_tool_arg(value: str, *, agent: str = "cursor") -> tuple[str, str]:
    direct = _split_mcp_double_underscore_id(value)
    if direct is not None:
        from cyt_client.tool_gate import CYT_MCP_SERVER_NAMES

        if direct[0] not in CYT_MCP_SERVER_NAMES:
            return direct
        # Routed through the cyt-mcp gateway: the tool part is the ``<server>_<tool>`` name,
        # or the gateway's own meta tool (``get-tool-definitions``) when it has no ``_``.
        resolved = resolve_gateway_wrapped_tool(direct[0], direct[1], _known_mcp_server_keys(agent))
        if resolved is not None:
            return resolved
        text = direct[1]
    else:
        text = normalize_permission_tool_input(value, agent=agent)
    if "/" in text:
        server, tool = text.split("/", 1)
        server = server.strip()
        tool = tool.strip()
        if not server or not tool:
            raise ValueError(f"Expected SERVER/TOOL, got {value!r}")
        return server, tool
    parts = split_catalog_tool_name(text, _known_mcp_server_keys(agent))
    if parts is not None:
        return parts
    raise ValueError(
        f"Expected SERVER/TOOL or catalog tool name (e.g. hedl/batch, hedl_batch, "
        f"hedl_hedl_batch, mcp__hedl__hedl_batch), got {value!r}",
    )
