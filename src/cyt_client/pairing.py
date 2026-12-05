"""Bidirectional cyt-mcp / cyt-client config pairing (stdlib only, session lifecycle)."""

from __future__ import annotations

import json
import os
import shutil
import sys
import uuid
from pathlib import Path
from typing import Any

import cyt_client.config as cyt_client_config
from cyt_client.agent import infer_harness_agent
from cyt_client.agent_home import relocate_agent_home_path
from cyt_client.compat import is_windows
from cyt_client.config import resolve_config_path
from cyt_client.hook_invocation import (
    cursor_pairing_hooks,
    hooks_use_launch_agent_prefix,
    resolve_pairing_dev_context,
    runtime_dev_repo_from_client,
    runtime_dev_repo_from_mcp,
    strip_cyt_hook_entries,
)
from cyt_client.mcp_entry import (
    CYT_MCP_FRONTEND_SERVER_KEYS,
    CYT_MCP_USER_SERVER_KEY,
    CYT_MCP_WORKSPACE_SERVER_KEY,
    build_cyt_mcp_mcp_server_entry,
    codex_cyt_mcp_toml_block,
    load_aggregator_transport_settings,
    mcp_entries_equivalent,
    remove_codex_mcp_server_section,
    upsert_codex_mcp_server_block,
    user_aggregator_config_ref,
)
from cyt_client.rules_file import workspace_root_from_payload
from cyt_client.skip import hook_skip_enabled

_WORKSPACE_AGENT_MCP_PATHS: dict[str, str] = {
    "cursor": ".cursor/mcp.json",
    "claude": ".mcp.json",
    "codex": ".codex/config.toml",
}

_AGENT_MCP_PATHS: dict[str, Path] = {
    "cursor": Path("~/.cursor/mcp.json"),
    "claude": Path("~/.claude.json"),
    "codex": Path("~/.codex/config.toml"),
}

_AGENT_HOOK_PATHS: dict[str, Path] = {
    "cursor": Path("~/.cursor/hooks.json"),
    "claude": Path("~/.claude/settings.json"),
    "codex": Path("~/.codex/hooks.json"),
}

_REPAIRED_SESSIONS: set[tuple[str, str]] = set()
_DEFAULT_CLAUDE_HOOKS_PATH = _AGENT_HOOK_PATHS["claude"]
_DEFAULT_CLAUDE_MCP_PATH = _AGENT_MCP_PATHS["claude"]


def _expand_agent_user_path(path: Path | None) -> Path | None:
    """Expand a user config path; ``CLAUDE_CONFIG_DIR`` / ``CODEX_HOME`` relocate the defaults."""
    if path is None:
        return None
    return relocate_agent_home_path(path) or path.expanduser()


def _agent_hook_path(agent: str) -> Path | None:
    """User hook config path for *agent*, honoring ``CLAUDE_CONFIG_DIR`` and ``CODEX_HOME``."""
    return _expand_agent_user_path(_AGENT_HOOK_PATHS.get(agent))


def _agent_mcp_path(agent: str) -> Path | None:
    """User MCP config path for *agent*; Claude Code keeps ``.claude.json`` in ``CLAUDE_CONFIG_DIR``."""
    return _expand_agent_user_path(_AGENT_MCP_PATHS.get(agent))


class ConfigFileError(ValueError):
    """A user config file exists but cannot be read as a JSON object."""


def read_json_config_object(path: Path) -> dict[str, Any]:
    """Return the JSON object stored in *path* (``{}`` when missing or empty).

    Raises :class:`ConfigFileError` when the file cannot be read or parsed. Callers must
    then leave the file alone: treating it as empty would overwrite the user's config.
    A UTF-8 BOM (PowerShell 5.1 ``Set-Content -Encoding UTF8``) is accepted.
    """
    try:
        text = path.read_text(encoding="utf-8-sig")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        raise ConfigFileError(f"{path} cannot be read ({exc})") from exc
    if not text.strip():
        return {}
    try:
        raw = json.loads(text)
    except ValueError as exc:
        raise ConfigFileError(f"{path} is not valid JSON ({exc})") from exc
    if not isinstance(raw, dict):
        raise ConfigFileError(f"{path} must contain a JSON object")
    return raw


def load_json_config_object(path: Path) -> dict[str, Any] | None:
    """Like :func:`read_json_config_object`, but warn on stderr and return ``None`` on failure."""
    try:
        return read_json_config_object(path)
    except ConfigFileError as exc:
        print(f"cyt: leaving file unchanged: {exc}; fix or remove it", file=sys.stderr)
        return None


def atomic_write_config_text(path: Path, text: str) -> None:
    """Atomically replace a user config file without changing what kind of file it is.

    A symlinked config (dotfiles managers) keeps its link: the link target is rewritten.
    On POSIX the existing permission bits are kept, so a ``0600`` file holding API keys
    does not become world-readable. The rename retries Windows sharing violations.
    """
    from cyt.platform.atomic import replace_with_retry

    target = Path(os.path.realpath(path)) if path.is_symlink() else path
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_name(f"{target.name}.{uuid.uuid4().hex}.tmp")
    try:
        # newline="" keeps the text byte-for-byte: no LF -> CRLF translation on Windows.
        with open(tmp, "w", encoding="utf-8", newline="") as handle:
            handle.write(text)
        if not is_windows() and target.exists():
            shutil.copymode(target, tmp)
        replace_with_retry(tmp, target)
    finally:
        tmp.unlink(missing_ok=True)


_atomic_write_text = atomic_write_config_text


def _resolve_dev_context(
    agent: str,
    *,
    runtime_repo: Path | None = None,
) -> tuple[bool, Path | None]:
    return resolve_pairing_dev_context(
        agent,
        hooks_path=_agent_hook_path(agent),
        mcp_path=_agent_mcp_path(agent),
        runtime_repo=runtime_repo,
    )


def _canonical_cyt_mcp_entry(
    agent: str,
    *,
    runtime_repo: Path | None = None,
    aggregator_config: Path | str | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    from cyt.tools.cyt_mcp_setup import _aggregator_settings_path

    # A workspace --config reference is a relative string: read the HTTP port from the
    # workspace aggregator, not the user one, or cyt-mcp-ws is "repaired" back to 8765.
    agg_path = _aggregator_settings_path(aggregator_config, workspace_root)
    transport, host, port, mcp_path, _catalog_path = load_aggregator_transport_settings(agg_path)
    use_dev, dev_repo_root = _resolve_dev_context(agent, runtime_repo=runtime_repo)
    dev_script_rel: str | None = None
    if use_dev and dev_repo_root is not None:
        dev_script_rel = "src/cyt_mcp/cli.py"
    return build_cyt_mcp_mcp_server_entry(
        agent,
        transport=transport,
        dev_repo_root=dev_repo_root,
        dev_script_rel=dev_script_rel,
        http_host=host,
        http_port=port,
        http_mcp_path=mcp_path,
        aggregator_config=aggregator_config,
    )


def _workspace_agent_mcp_path(workspace_root: Path, agent: str) -> Path:
    rel = _WORKSPACE_AGENT_MCP_PATHS.get(agent, ".cursor/mcp.json")
    return workspace_root / rel


def _resolve_workspace_server_defs_path(workspace_root: Path, agent: str) -> Path | None:
    from cyt_mcp.workspace_catalog import workspace_server_defs_path

    return workspace_server_defs_path(workspace_root, agent)


def _strip_frontend_keys_from_json_mcp(path: Path, *, verbose: bool) -> bool:
    if not path.is_file():
        return False
    raw = load_json_config_object(path)
    if raw is None:
        return False
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    removed = [key for key in servers if key in CYT_MCP_FRONTEND_SERVER_KEYS]
    if not removed:
        return False
    raw["mcpServers"] = {
        key: spec for key, spec in servers.items() if key not in CYT_MCP_FRONTEND_SERVER_KEYS
    }
    _atomic_write_text(path, json.dumps(raw, indent=2) + "\n")
    if verbose:
        print(
            f"cyt-client pairing: removed {', '.join(removed)} from {path}",
            flush=True,
        )
    return True


def _strip_frontend_keys_from_codex_mcp(path: Path, *, verbose: bool) -> bool:
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    changed = False
    for key in CYT_MCP_FRONTEND_SERVER_KEYS:
        text, removed = remove_codex_mcp_server_section(text, key)
        changed = changed or removed
    if not changed:
        return False
    _atomic_write_text(path, text)
    if verbose:
        print(f"cyt-client pairing: removed cyt-mcp frontend from {path}", flush=True)
    return True


def _ensure_json_mcp_server(
    path: Path,
    agent: str,
    *,
    verbose: bool,
    runtime_repo: Path | None = None,
    server_key: str = CYT_MCP_USER_SERVER_KEY,
    aggregator_config: Path | str | None = None,
    workspace_root: Path | None = None,
    dry_run: bool = False,
) -> bool:
    """Write *server_key* into a JSON MCP config; return True when it changed (or would)."""
    if not path.parent.exists():
        return False
    # Never treat an unparsable file as empty: ~/.claude.json holds all of Claude Code's state.
    raw = load_json_config_object(path)
    if raw is None:
        return False
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        servers = {}
    desired = _canonical_cyt_mcp_entry(
        agent,
        runtime_repo=runtime_repo,
        aggregator_config=aggregator_config,
        workspace_root=workspace_root,
    )
    existing = servers.get(server_key)
    if mcp_entries_equivalent(existing, desired):
        return False
    if dry_run:
        return True
    merged = dict(existing) if isinstance(existing, dict) else {}
    merged.update(desired)
    servers = {
        key: spec
        for key, spec in servers.items()
        if key not in CYT_MCP_FRONTEND_SERVER_KEYS or key == server_key
    }
    for legacy_key in CYT_MCP_FRONTEND_SERVER_KEYS:
        if legacy_key != server_key:
            servers.pop(legacy_key, None)
    servers[server_key] = merged
    raw["mcpServers"] = servers
    _atomic_write_text(path, json.dumps(raw, indent=2) + "\n")
    if verbose:
        print(f"cyt-client pairing: updated {server_key} in {path}", flush=True)
    return True


def _ensure_codex_mcp_server(
    path: Path,
    agent: str,
    *,
    verbose: bool,
    runtime_repo: Path | None = None,
    server_key: str = CYT_MCP_USER_SERVER_KEY,
    aggregator_config: Path | str | None = None,
    workspace_root: Path | None = None,
    dry_run: bool = False,
) -> bool:
    """Write *server_key* into a Codex ``config.toml``; return True when it changed (or would)."""
    if not path.parent.exists():
        return False
    original = path.read_text(encoding="utf-8") if path.is_file() else ""
    text = original
    desired = _canonical_cyt_mcp_entry(
        agent,
        runtime_repo=runtime_repo,
        aggregator_config=aggregator_config,
        workspace_root=workspace_root,
    )
    block = codex_cyt_mcp_toml_block(agent, desired, server_key=server_key)
    for legacy_key in CYT_MCP_FRONTEND_SERVER_KEYS:
        if legacy_key != server_key:
            text, _removed = remove_codex_mcp_server_section(text, legacy_key)
    updated = upsert_codex_mcp_server_block(text, server_key, block)
    if updated == original:
        return False
    if dry_run:
        return True
    _atomic_write_text(path, updated)
    if verbose:
        print(f"cyt-client pairing: added {server_key} to {path}", flush=True)
    return True


_LEGACY_CURSOR_TOOL_HOOK_EVENTS = ("beforeMCPExecution", "afterMCPExecution")


def _strip_legacy_cursor_tool_hook_events(
    merged_hooks: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    changed = False
    for event_name in _LEGACY_CURSOR_TOOL_HOOK_EVENTS:
        current = merged_hooks.get(event_name)
        if not isinstance(current, list):
            continue
        stripped = strip_cyt_hook_entries(current)
        if stripped == current:
            continue
        if stripped:
            merged_hooks[event_name] = stripped
        else:
            del merged_hooks[event_name]
        changed = True
    return merged_hooks, changed


def _upsert_pairing_hooks(
    existing: dict[str, Any],
    required_events: dict[str, list[dict[str, Any]]],
) -> tuple[dict[str, Any], bool]:
    hooks = existing.get("hooks")
    if not isinstance(hooks, dict):
        hooks = {}
    changed = False
    merged_hooks = dict(hooks)
    for event_name, required_entries in required_events.items():
        current = merged_hooks.get(event_name)
        if not isinstance(current, list):
            current = []
        stripped = strip_cyt_hook_entries(current)
        next_entries = stripped + [dict(entry) for entry in required_entries]
        if next_entries != current:
            merged_hooks[event_name] = next_entries
            changed = True
    merged_hooks, legacy_changed = _strip_legacy_cursor_tool_hook_events(merged_hooks)
    changed = changed or legacy_changed
    if changed:
        existing["hooks"] = merged_hooks
        if "version" not in existing:
            existing["version"] = 1
    return existing, changed


def _ensure_hooks_file(
    path: Path,
    agent: str,
    *,
    verbose: bool,
    runtime_repo: Path | None = None,
) -> bool:
    if not path.parent.exists():
        return False
    use_dev, dev_repo_root = _resolve_dev_context(agent, runtime_repo=runtime_repo)
    set_launch_agent = hooks_use_launch_agent_prefix(path)
    required_events = cursor_pairing_hooks(
        agent,
        use_dev=use_dev,
        dev_repo_root=dev_repo_root,
        set_launch_agent=set_launch_agent,
    )
    existing = load_json_config_object(path)
    if existing is None:
        return False
    merged, changed = _upsert_pairing_hooks(existing, required_events)
    if not changed:
        return False
    _atomic_write_text(path, json.dumps(merged, indent=2) + "\n")
    if verbose:
        print(f"cyt-client pairing: updated hooks in {path}", flush=True)
    return True


def _session_id_from_payload(payload: dict[str, Any]) -> str:
    for layer in (
        payload,
        payload.get("payload") if isinstance(payload.get("payload"), dict) else {},
    ):
        if not isinstance(layer, dict):
            continue
        for key in ("session_id", "sessionId", "conversation_id"):
            raw = layer.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return ""


def _repair_user_mcp_pairing(
    agent: str,
    workspace_root: Path | None,
    *,
    verbose: bool,
    runtime_repo: Path | None,
    dry_run: bool = False,
) -> bool:
    """Pair the user-global ``cyt-mcp-usr`` entry; return True when it changed (or would)."""
    from cyt.hook.install_scope import CytInstallScope
    from cyt.tools.cyt_mcp_setup import has_migratable_mcp_backends

    use_dev, _ = _resolve_dev_context(agent, runtime_repo=runtime_repo)
    scope = CytInstallScope(workspace_root=workspace_root)
    if not use_dev and not has_migratable_mcp_backends(agent, scope):
        return False

    expanded = _agent_mcp_path(agent)
    if expanded is None:
        return False
    ensure = _ensure_codex_mcp_server if agent == "codex" else _ensure_json_mcp_server
    return ensure(
        expanded,
        agent,
        verbose=verbose,
        runtime_repo=runtime_repo,
        server_key=CYT_MCP_USER_SERVER_KEY,
        aggregator_config=user_aggregator_config_ref(),
        workspace_root=workspace_root,
        dry_run=dry_run,
    )


def _cyt_mcp_dev_wrapper_needs_repair(command: str) -> bool:
    from cyt_client.hook_invocation import (
        LEGACY_WINDOWS_CYT_MCP_DEV_WRAPPER,
        is_cyt_mcp_dev_wrapper_command,
    )

    normalized = command.strip().casefold().replace("\\", "/")
    if normalized.endswith(LEGACY_WINDOWS_CYT_MCP_DEV_WRAPPER.casefold()):
        return True
    if is_cyt_mcp_dev_wrapper_command(command):
        return not Path(command).expanduser().is_file()
    return False


def _load_mcp_server_entry(
    mcp_path: Path,
    server_key: str,
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]] | None:
    if not mcp_path.is_file():
        return None
    try:
        raw = read_json_config_object(mcp_path)
    except ConfigFileError:
        return None
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        return None
    existing = servers.get(server_key)
    if not isinstance(existing, dict):
        return None
    return raw, servers, existing


def _repair_cyt_mcp_dev_wrapper_command(
    mcp_path: Path,
    server_key: str,
    agent: str,
    *,
    runtime_repo: Path | None = None,
    verbose: bool = False,
    dry_run: bool = False,
) -> bool:
    """Upgrade legacy ``cyt-mcp-dev.cmd`` to ``hooks/cyt/mcp-dev.cmd`` without full reinstall.

    With *dry_run* nothing is written (not even the wrapper); the result says whether the
    entry needs the upgrade.
    """
    loaded = _load_mcp_server_entry(mcp_path, server_key)
    if loaded is None:
        return False
    raw, servers, existing = loaded
    command = existing.get("command")
    if not isinstance(command, str) or not command.strip():
        return False
    if not _cyt_mcp_dev_wrapper_needs_repair(command):
        return False
    use_dev, dev_repo_root = _resolve_dev_context(agent, runtime_repo=runtime_repo)
    if not use_dev or dev_repo_root is None:
        return False
    if dry_run:
        return True
    from cyt_client.hook_invocation import install_windows_cyt_mcp_dev_wrapper

    wrapper_path = install_windows_cyt_mcp_dev_wrapper(
        dev_repo_root=dev_repo_root,
        agent=agent,
    )
    if command == str(wrapper_path):
        return False
    merged = dict(existing)
    merged["command"] = str(wrapper_path)
    servers = dict(servers)
    servers[server_key] = merged
    raw["mcpServers"] = servers
    _atomic_write_text(mcp_path, json.dumps(raw, indent=2) + "\n")
    if verbose:
        print(
            f"cyt-client pairing: upgraded {server_key} dev wrapper command in {mcp_path}",
            flush=True,
        )
    return True


def _workspace_cyt_mcp_install_complete(agent: str, workspace_root: Path) -> bool:
    """Return True when project cyt-mcp-ws install artifacts are already present."""
    from cyt.hook.install_scope import CytInstallScope

    scope = CytInstallScope(workspace_root=workspace_root)
    if not scope.has_workspace:
        return False
    agg_path = scope.workspace_aggregator_path(agent)
    defs_path = scope.workspace_server_defs_path(agent)
    mcp_path = scope.workspace_agent_mcp_path(agent)
    if agg_path is None or defs_path is None or mcp_path is None:
        return False
    if not (agg_path.is_file() and defs_path.is_file() and mcp_path.is_file()):
        return False
    try:
        raw = read_json_config_object(mcp_path)
    except ConfigFileError:
        return False
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    return CYT_MCP_WORKSPACE_SERVER_KEY in servers


def _workspace_mcp_collides_with_user_global(agent: str, workspace_root: Path) -> bool:
    user_mcp = _agent_mcp_path(agent)
    if user_mcp is None:
        return False
    ws_mcp = _workspace_agent_mcp_path(workspace_root, agent)
    try:
        return ws_mcp.resolve() == user_mcp.resolve()
    except OSError:
        return False


def _repair_workspace_mcp_pairing(
    agent: str,
    workspace_root: Path,
    *,
    verbose: bool,
) -> None:
    from cyt.hook.install_scope import CytInstallScope
    from cyt.tools.cyt_mcp_setup import setup_cyt_mcp_workspace_for_agent

    ws_mcp = _workspace_agent_mcp_path(workspace_root, agent)
    if _workspace_mcp_collides_with_user_global(agent, workspace_root):
        if verbose:
            print(
                "cyt-client pairing: skipping workspace MCP repair "
                f"(workspace path equals user global MCP: {ws_mcp})",
                flush=True,
            )
        return

    scope = CytInstallScope(workspace_root=workspace_root)
    setup_cyt_mcp_workspace_for_agent(
        agent,
        scope=scope,
        migrate_backends=False,
    )


def repair_pairing(
    payload: dict[str, Any],
    *,
    verbose: bool = False,
    session_start: bool = True,
    runtime_repo: Path | None = None,
    repair_user: bool = True,
    repair_workspace: bool = True,
) -> None:
    if hook_skip_enabled(payload):
        if verbose:
            print("cyt-client: skip.txt present; pairing disabled", file=sys.stderr)
        return
    if not cyt_client_config.tools_from_includes_cyt_mcp():
        return
    # cyt-mcp passes its own --agent as cyt_agent; harness inference cannot see it.
    explicit_agent = payload.get("cyt_agent")
    agent = (
        (explicit_agent.strip() if isinstance(explicit_agent, str) else "")
        or infer_harness_agent(payload)
        or os.environ.get("CYT_LAUNCH_AGENT", "").strip()
        or "cursor"
    )
    session_id = _session_id_from_payload(payload)
    if session_start and session_id:
        key = (agent, session_id)
        if key in _REPAIRED_SESSIONS:
            return
        _REPAIRED_SESSIONS.add(key)

    resolved_runtime = runtime_repo or runtime_dev_repo_from_client()
    workspace_root = workspace_root_from_payload(payload)

    if repair_user:
        _repair_user_mcp_pairing(
            agent,
            workspace_root,
            verbose=verbose,
            runtime_repo=resolved_runtime,
        )

    if repair_workspace and workspace_root is not None:
        _repair_workspace_mcp_pairing(
            agent,
            workspace_root,
            verbose=verbose,
        )

    _ = resolve_config_path()


def _user_mcp_pairing_drifted(
    agent: str,
    workspace_root: Path,
    *,
    runtime_repo: Path | None,
) -> Path | None:
    """Return the user-global MCP config path when its cyt-mcp entry is stale (no writes)."""
    user_mcp = _agent_mcp_path(agent)
    if user_mcp is None:
        return None
    stale_wrapper = _repair_cyt_mcp_dev_wrapper_command(
        user_mcp,
        CYT_MCP_USER_SERVER_KEY,
        agent,
        runtime_repo=runtime_repo,
        dry_run=True,
    )
    if stale_wrapper or _repair_user_mcp_pairing(
        agent,
        workspace_root,
        verbose=False,
        runtime_repo=runtime_repo,
        dry_run=True,
    ):
        return user_mcp
    return None


def _report_user_mcp_pairing_drift(
    agent: str,
    workspace_root: Path,
    *,
    runtime_repo: Path | None,
) -> None:
    """Hint at a stale user-global entry instead of rewriting it from the gateway.

    The user-global files (``~/.claude.json`` above all) belong to the running agent, which
    rewrites them constantly; an unlocked read-modify-write from here could lose its updates.
    ``cyt hook`` and the cyt-client session hooks own those writes.
    """
    payload = {"cyt_agent": agent, "cwd": str(workspace_root)}
    if hook_skip_enabled(payload) or not cyt_client_config.tools_from_includes_cyt_mcp():
        return
    stale = _user_mcp_pairing_drifted(agent, workspace_root, runtime_repo=runtime_repo)
    if stale is None:
        return
    print(
        f"cyt-mcp: the {CYT_MCP_USER_SERVER_KEY} entry in {stale} is out of date; "
        f"run `cyt hook {agent}` (or start a new {agent} session) to update it",
        file=sys.stderr,
        flush=True,
    )


def repair_pairing_from_mcp_runtime(
    *,
    agent: str | None = None,
    catalog_scope: str = "user",
    verbose: bool = False,
) -> None:
    """Repair MCP pairing when cyt-mcp starts (dev or prod runtime).

    Only the project's workspace MCP config is repaired here. User-global agent configs are
    checked and a drift hint is logged, never rewritten (see
    :func:`_report_user_mcp_pairing_drift`).
    """
    resolved_agent = (agent or "cursor").strip() or "cursor"
    resolved_scope = (catalog_scope or "user").strip() or "user"
    runtime_repo = runtime_dev_repo_from_mcp()
    workspace_root = Path.cwd()
    if resolved_scope == "user":
        _report_user_mcp_pairing_drift(resolved_agent, workspace_root, runtime_repo=runtime_repo)
        return
    if resolved_scope != "workspace":
        return
    if _workspace_mcp_collides_with_user_global(resolved_agent, workspace_root):
        return
    ws_mcp = _workspace_agent_mcp_path(workspace_root, resolved_agent)
    _repair_cyt_mcp_dev_wrapper_command(
        ws_mcp,
        CYT_MCP_WORKSPACE_SERVER_KEY,
        resolved_agent,
        runtime_repo=runtime_repo,
        verbose=verbose,
    )
    if _workspace_cyt_mcp_install_complete(resolved_agent, workspace_root):
        return
    repair_pairing(
        {
            "hook_event_name": "sessionStart",
            "session_id": "cyt-mcp-startup",
            "cyt_agent": resolved_agent,
            "cwd": str(workspace_root),
        },
        verbose=verbose,
        session_start=False,
        runtime_repo=runtime_repo,
        repair_user=False,
        repair_workspace=True,
    )
