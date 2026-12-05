"""Wizard helpers for cyt-mcp aggregator setup and agent MCP migration."""

from __future__ import annotations

import json
import logging
import sys
import tomllib
from pathlib import Path
from typing import Any

from cyt.hook.cli_invocation import (
    HookCliInvocation,
    cyt_mcp_cli_script_relpath,
    detect_hook_cli_invocation,
)
from cyt.hook.install_scope import (
    GLOBAL_AGENT_MCP_PATHS,
    CytInstallScope,
)
from cyt.permissions.paths import PermissionScope
from cyt.proxy.setup_wizard import _prompt
from cyt_client.mcp_entry import (
    CYT_MCP_FRONTEND_SERVER_KEYS,
    CYT_MCP_SERVER_KEY,
    CYT_MCP_USER_SERVER_KEY,
    CYT_MCP_WORKSPACE_SERVER_KEY,
    DEFAULT_WORKSPACE_HTTP_PORT,
    LEGACY_CYT_MCP_SERVER_KEY,
    LEGACY_CYT_MCP_WORKSPACE_SERVER_KEY,
    CytMcpTransport,
    backend_mcp_servers,
    build_cyt_mcp_mcp_server_entry,
    codex_cyt_mcp_toml_block,
    codex_mcp_server_toml_block,
    is_cyt_mcp_frontend_server,
    load_aggregator_transport_settings,
    normalize_cyt_mcp_transport,
    remove_codex_mcp_server_section,
    upsert_codex_mcp_server_block,
    user_aggregator_config_ref,
    workspace_aggregator_config_ref,
)
from cyt_client.pairing import (
    ConfigFileError,
    atomic_write_config_text,
    load_json_config_object,
    read_json_config_object,
)

logger = logging.getLogger(__name__)

DEFAULT_MCP_CONFIG_PATH = Path("~/.config/cyt/mcp-config.yaml")
DEFAULT_AGGREGATOR_PATH = DEFAULT_MCP_CONFIG_PATH  # deprecated alias
DEFAULT_MCP_DIR = Path("~/.config/cyt/mcp")
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_MCP_PATH = "/mcp"
DEFAULT_CATALOG_PATH = "/catalog"

_AGENT_SOURCE_PATHS: dict[str, Path] = GLOBAL_AGENT_MCP_PATHS


def _remove_cyt_mcp_frontend_keys(servers: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    """Drop every cyt-mcp frontend entry (by key, or by a command/URL that runs cyt-mcp).

    The same test decides what migration treats as a backend, so an entry that is never
    migrated out is never left behind by a restore either.
    """
    removed = [key for key, spec in servers.items() if is_cyt_mcp_frontend_server(key, spec)]
    if not removed:
        return servers, []
    cleaned = {key: spec for key, spec in servers.items() if key not in removed}
    return cleaned, removed


def prompt_cyt_mcp_transport(*, default: CytMcpTransport = "stdio") -> CytMcpTransport:
    while True:
        raw = _prompt("cyt-mcp frontend transport (stdio, http)", default).strip().lower()
        if raw in {"stdio", "http"}:
            return normalize_cyt_mcp_transport(raw)
        print("Enter stdio or http.", file=sys.stderr)


def _extract_mcp_servers_from_json(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        # utf-8-sig: a BOM must not hide the backends (the frontend-only write that
        # follows a migration would then drop them).
        payload = read_json_config_object(path)
    except ConfigFileError:
        return {}
    servers = payload.get("mcpServers")
    return servers if isinstance(servers, dict) else {}


def _extract_mcp_servers_from_codex_toml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        raw_payload: object = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError):
        return {}
    if not isinstance(raw_payload, dict):
        return {}
    payload = raw_payload
    servers = payload.get("mcp_servers")
    return servers if isinstance(servers, dict) else {}


def _extract_mcp_servers_from_agent_path(path: Path, agent: str) -> dict[str, Any]:
    if (agent or "cursor").strip() == "codex":
        return _extract_mcp_servers_from_codex_toml(path)
    return _extract_mcp_servers_from_json(path)


def _backend_servers_from_agent_path(path: Path, agent: str) -> dict[str, Any]:
    return backend_mcp_servers(_extract_mcp_servers_from_agent_path(path, agent))


def has_migratable_user_mcp_backends(agent: str, scope: CytInstallScope) -> bool:
    """Return True when user-global cyt storage or agent MCP has non-frontend backends."""
    agent = agent.strip() or "cursor"
    user_defs = scope.user_server_defs_path(agent)
    if backend_mcp_servers(_extract_mcp_servers_from_json(user_defs)):
        return True
    return bool(_backend_servers_from_agent_path(scope.global_agent_mcp_path(agent), agent))


def has_migratable_workspace_mcp_backends(agent: str, scope: CytInstallScope) -> bool:
    """Return True when project cyt storage or agent MCP has non-frontend backends."""
    if not scope.has_workspace:
        return False
    agent = agent.strip() or "cursor"
    workspace_defs = scope.resolve_workspace_server_defs_path(agent)
    if workspace_defs is not None and backend_mcp_servers(
        _extract_mcp_servers_from_json(workspace_defs),
    ):
        return True
    workspace_mcp = scope.workspace_agent_mcp_path(agent)
    if workspace_mcp is not None:
        return bool(_backend_servers_from_agent_path(workspace_mcp, agent))
    return False


def has_migratable_mcp_backends(agent: str, scope: CytInstallScope) -> bool:
    """Return True when at least one non-cyt-mcp backend exists in cyt storage or agent MCP."""
    return has_migratable_user_mcp_backends(agent, scope) or has_migratable_workspace_mcp_backends(
        agent,
        scope,
    )


def _strip_codex_mcp_server_sections(text: str, server_keys: frozenset[str]) -> tuple[str, bool]:
    changed = False
    for key in server_keys:
        text, removed = remove_codex_mcp_server_section(text, key)
        changed = changed or removed
    return text, changed


def _codex_frontend_server_keys(text: str) -> frozenset[str]:
    """cyt-mcp frontend server names in Codex TOML: the known keys plus any entry whose
    command or URL runs cyt-mcp (the JSON agents use the same test)."""
    try:
        payload: object = tomllib.loads(text)
    except tomllib.TOMLDecodeError:
        return CYT_MCP_FRONTEND_SERVER_KEYS
    servers = payload.get("mcp_servers") if isinstance(payload, dict) else None
    if not isinstance(servers, dict):
        return CYT_MCP_FRONTEND_SERVER_KEYS
    detected = {
        str(name) for name, spec in servers.items() if is_cyt_mcp_frontend_server(str(name), spec)
    }
    return CYT_MCP_FRONTEND_SERVER_KEYS | detected


_CYT_ONLY_SPEC_KEYS = frozenset({"cyt_oauth"})


def _codex_mcp_server_toml_block(server_key: str, spec: dict[str, Any]) -> str:
    """Codex TOML for a backend, keeping every original key (headers, timeouts, ...)."""
    return codex_mcp_server_toml_block(
        server_key,
        {key: value for key, value in spec.items() if key not in _CYT_ONLY_SPEC_KEYS},
    )


def _restore_json_mcp_backends(backends: dict[str, Any], target_path: Path) -> bool:
    # An unparsable config is reported and left alone, never replaced by just the backends.
    raw = load_json_config_object(target_path)
    if raw is None:
        return False
    existing = raw.get("mcpServers")
    if not isinstance(existing, dict):
        existing = {}
    cleaned, removed = _remove_cyt_mcp_frontend_keys(dict(existing))
    merged = dict(cleaned)
    changed = bool(removed)
    for name, spec in backends.items():
        if merged.get(name) != spec:
            changed = True
        merged[name] = spec
    if not changed:
        return False
    raw["mcpServers"] = merged
    atomic_write_config_text(target_path, json.dumps(raw, indent=2) + "\n")
    print(f"Restored MCP backends to {target_path}", file=sys.stderr)
    return True


def _restore_codex_mcp_backends(backends: dict[str, Any], target_path: Path) -> bool:
    original = target_path.read_text(encoding="utf-8") if target_path.is_file() else ""
    text, _stripped = _strip_codex_mcp_server_sections(
        original,
        _codex_frontend_server_keys(original),
    )
    for name, spec in backends.items():
        if not isinstance(spec, dict):
            continue
        text = upsert_codex_mcp_server_block(
            text,
            str(name),
            _codex_mcp_server_toml_block(str(name), spec),
        )
    if text == original:
        return False
    atomic_write_config_text(target_path, text)
    print(f"Restored MCP backends to {target_path}", file=sys.stderr)
    return True


def restore_agent_mcp_backends_from(
    defs_path: Path,
    target_path: Path,
    *,
    agent: str = "cursor",
) -> bool:
    """Merge backends from cyt defs into agent MCP config; strip cyt-mcp frontend keys."""
    agent = agent.strip() or "cursor"
    backends = backend_mcp_servers(_extract_mcp_servers_from_json(defs_path))
    if agent == "codex":
        return _restore_codex_mcp_backends(backends, target_path)
    return _restore_json_mcp_backends(backends, target_path)


def restore_user_cyt_mcp_for_agent(agent: str, scope: CytInstallScope) -> bool:
    """Restore user-scoped agent MCP from cyt backend defs and remove cyt-mcp frontend."""
    agent = agent.strip() or "cursor"
    defs_path = scope.user_server_defs_path(agent)
    target_path = scope.global_agent_mcp_path(agent)
    if defs_path.is_file():
        return restore_agent_mcp_backends_from(defs_path, target_path, agent=agent)
    if agent == "codex":
        return _restore_codex_mcp_backends({}, target_path)
    return _restore_json_mcp_backends({}, target_path)


def restore_workspace_cyt_mcp_for_agent(agent: str, scope: CytInstallScope) -> bool:
    """Restore workspace agent MCP from cyt backend defs and remove cyt-mcp frontend."""
    if not scope.has_workspace:
        return False
    agent = agent.strip() or "cursor"
    target_path = scope.workspace_agent_mcp_path(agent)
    if target_path is None:
        return False
    defs_path = scope.resolve_workspace_server_defs_path(agent)
    if defs_path is not None and defs_path.is_file():
        return restore_agent_mcp_backends_from(defs_path, target_path, agent=agent)
    if agent == "codex":
        return _restore_codex_mcp_backends({}, target_path)
    return _restore_json_mcp_backends({}, target_path)


def migrate_agent_backends_from(
    source_path: Path,
    target_path: Path,
    *,
    agent: str = "cursor",
    permission_scope: PermissionScope = "user",
    workspace_root: Path | None = None,
) -> Path:
    """Merge backend MCP servers from *source_path* into *target_path*."""
    from cyt.permissions.mcp_defs import disabled_server_names, import_disabled_servers_to_deny

    servers = _backend_servers_from_agent_path(source_path, agent)
    target_path.parent.mkdir(parents=True, exist_ok=True)
    if not servers:
        if not target_path.is_file():
            atomic_write_config_text(target_path, json.dumps({"mcpServers": {}}, indent=2) + "\n")
        return target_path
    if (agent or "cursor").strip() == "codex" and target_path.suffix == ".toml":
        _restore_codex_mcp_backends(servers, target_path)
    else:
        _restore_json_mcp_backends(servers, target_path)
    print(f"Migrated backend MCP servers to {target_path}", file=sys.stderr)

    disabled = disabled_server_names(servers)
    if disabled:
        config_path = import_disabled_servers_to_deny(
            disabled,
            scope="workspace" if permission_scope == "workspace" else "user",
            agent=agent,
            workspace_root=workspace_root,
        )
        if config_path is not None:
            print(
                f"Synced disabled MCP servers to permissions deny in {config_path}: "
                + ", ".join(disabled),
                file=sys.stderr,
            )
    return target_path


def migrate_agent_backends(agent: str) -> Path:
    """Copy existing Global User agent MCP servers into ~/.config/cyt/mcp/<agent>.json."""
    agent = agent.strip() or "cursor"
    scope = CytInstallScope.from_cwd()
    target = DEFAULT_MCP_DIR.expanduser() / f"{agent}.json"
    source_path = scope.global_agent_mcp_path(agent)
    return migrate_agent_backends_from(
        source_path,
        target,
        agent=agent,
        permission_scope="user",
    )


def write_mcp_config_yaml(
    agent: str,
    *,
    backends_path: Path | None = None,
    transport: CytMcpTransport = "stdio",
    verify_only: bool = False,
    aggregator_path: Path | None = None,
    http_port: int | None = None,
) -> Path:
    return write_mcp_config_yaml_at(
        aggregator_path or DEFAULT_MCP_CONFIG_PATH.expanduser(),
        agent,
        backends_path=backends_path,
        transport=transport,
        verify_only=verify_only,
        http_port=http_port or DEFAULT_HTTP_PORT,
    )


def write_mcp_aggregator_yaml(
    agent: str,
    *,
    backends_path: Path | None = None,
    transport: CytMcpTransport = "stdio",
    verify_only: bool = False,
    aggregator_path: Path | None = None,
    http_port: int | None = None,
) -> Path:
    """Deprecated alias for :func:`write_mcp_config_yaml`."""
    return write_mcp_config_yaml(
        agent,
        backends_path=backends_path,
        transport=transport,
        verify_only=verify_only,
        aggregator_path=aggregator_path,
        http_port=http_port,
    )


def _workspace_agent_mcp_yaml_ref(aggregator_path: Path, backends_path: Path) -> str:
    """Return a portable agents.* path relative to the workspace aggregator directory."""
    agg_dir = aggregator_path.expanduser().resolve().parent
    backend_resolved = backends_path.expanduser().resolve()
    try:
        return backend_resolved.relative_to(agg_dir).as_posix()
    except ValueError:
        return backend_resolved.as_posix()


def write_mcp_config_yaml_at(
    path: Path,
    agent: str,
    *,
    backends_path: Path | None = None,
    transport: CytMcpTransport = "stdio",
    verify_only: bool = False,
    http_port: int = DEFAULT_HTTP_PORT,
    workspace_scoped: bool = False,
) -> Path:
    agent = agent.strip() or "cursor"
    backends = backends_path or (DEFAULT_MCP_DIR.expanduser() / f"{agent}.json")
    lines = [
        f"default_agent: {agent}",
        "agents:",
    ]
    if workspace_scoped:
        backends_ref = _workspace_agent_mcp_yaml_ref(path, backends)
        lines.append(f"  {agent}: {backends_ref}")
        lines.append("catalog_scope: workspace")
    else:
        from cyt.migrations.mcp_config import DEFAULT_MCP_AGENT_CONFIG_REFS

        lines.extend(
            f"  {agent_name}: {DEFAULT_MCP_AGENT_CONFIG_REFS[agent_name]}"
            for agent_name in ("cursor", "claude", "codex")
        )
    lines.extend(
        [
            f"transport: {transport}",
            f"verify_only: {'true' if verify_only else 'false'}",
            "http:",
            f"  host: {DEFAULT_HTTP_HOST}",
            f"  port: {http_port}",
            f"  mcp_path: {DEFAULT_MCP_PATH}",
            f"  catalog_path: {DEFAULT_CATALOG_PATH}",
            "pruning:",
            "  tools:",
            "    stub: basic",
            "    stub_by_agent:",
            "      codex: codex",
            "      cursor: basic",
            "      claude: basic",
            "    stubs:",
            "      - name: basic",
            "        always:",
            "          tool: [name]",
            "          required_properties: [name]",
            "          optional_properties: []",
            "      - name: codex",
            "        always:",
            "          tool: [name, description]",
            "          required_properties: [name]",
            "          optional_properties: []",
            "",
        ],
    )
    atomic_write_config_text(path, "\n".join(lines))
    print(f"\nWrote {path} (agent mapping includes {backends})", file=sys.stderr)
    return path


def write_mcp_aggregator_yaml_at(
    path: Path,
    agent: str,
    *,
    backends_path: Path | None = None,
    transport: CytMcpTransport = "stdio",
    verify_only: bool = False,
    http_port: int = DEFAULT_HTTP_PORT,
    workspace_scoped: bool = False,
) -> Path:
    """Deprecated alias for :func:`write_mcp_config_yaml_at`."""
    return write_mcp_config_yaml_at(
        path,
        agent,
        backends_path=backends_path,
        transport=transport,
        verify_only=verify_only,
        http_port=http_port,
        workspace_scoped=workspace_scoped,
    )


def clear_stale_verify_only_in_aggregator(
    agent: str,
    *,
    aggregator_path: Path | None = None,
) -> bool:
    """Flip ``verify_only: true`` to false in an existing aggregator when leaving verify-only mode."""
    del agent
    path = (aggregator_path or DEFAULT_MCP_CONFIG_PATH).expanduser()
    if not path.is_file():
        return False
    text = path.read_text(encoding="utf-8")
    if "verify_only: true" not in text:
        return False
    updated = text.replace("verify_only: true", "verify_only: false")
    if updated == text:
        return False
    atomic_write_config_text(path, updated)
    print(f"Cleared stale verify_only flag in {path}", file=sys.stderr)
    return True


def cyt_mcp_hook_settings_overlay(
    *,
    transport: CytMcpTransport,
    agent: str,
) -> dict[str, Any]:
    del transport
    return {"agent": agent.strip() or "cursor"}


def _aggregator_settings_path(
    aggregator_config: Path | str | None,
    workspace_root: Path | None,
) -> Path | None:
    """File to read the gateway's HTTP host/port from for a ``--config`` reference.

    The workspace reference is a relative string (kept relative in the agent entry); it must
    be read from the workspace, or ``cyt-mcp-ws`` gets the user gateway's URL and port.
    """
    if aggregator_config is None or isinstance(aggregator_config, Path):
        return aggregator_config
    text = aggregator_config.strip()
    if not text or text.startswith("~"):
        return None  # the user-global reference: the default aggregator path
    ref = Path(text)
    if ref.is_absolute():
        return ref
    return workspace_root / ref if workspace_root is not None else None


def _build_cyt_mcp_entry(
    agent: str,
    *,
    invocation: HookCliInvocation | None,
    transport: CytMcpTransport,
    aggregator_config: Path | str | None,
    workspace_cwd: str | None = None,
    workspace_root: Path | None = None,
) -> dict[str, Any]:
    from cyt.hook.cli_invocation import detect_cyt_mcp_cli_invocation

    invocation = invocation or detect_cyt_mcp_cli_invocation()
    agg_path = _aggregator_settings_path(aggregator_config, workspace_root)
    _, host, port, mcp_path, _catalog_path = load_aggregator_transport_settings(agg_path)
    if invocation.is_dev and invocation.repo_root is not None:
        return build_cyt_mcp_mcp_server_entry(
            agent,
            transport=transport,
            dev_repo_root=invocation.repo_root,
            dev_script_rel=cyt_mcp_cli_script_relpath(),
            http_host=host,
            http_port=port,
            http_mcp_path=mcp_path,
            aggregator_config=aggregator_config,
            workspace_cwd=workspace_cwd,
        )
    return build_cyt_mcp_mcp_server_entry(
        agent,
        transport=transport,
        http_host=host,
        http_port=port,
        http_mcp_path=mcp_path,
        aggregator_config=aggregator_config,
        workspace_cwd=workspace_cwd,
    )


def _write_codex_cyt_mcp_entry(
    path: Path,
    agent: str,
    entry: dict[str, Any],
    *,
    server_key: str = CYT_MCP_SERVER_KEY,
) -> None:
    if path.is_file():
        text = path.read_text(encoding="utf-8")
    else:
        text = ""
    original = text
    block = codex_cyt_mcp_toml_block(agent, entry, server_key=server_key)
    if server_key in {CYT_MCP_WORKSPACE_SERVER_KEY, LEGACY_CYT_MCP_WORKSPACE_SERVER_KEY}:
        text, _removed = remove_codex_mcp_server_section(
            text,
            LEGACY_CYT_MCP_WORKSPACE_SERVER_KEY,
        )
    if server_key in {CYT_MCP_SERVER_KEY, CYT_MCP_USER_SERVER_KEY}:
        text, _removed = remove_codex_mcp_server_section(text, LEGACY_CYT_MCP_SERVER_KEY)
    updated = upsert_codex_mcp_server_block(text, server_key, block)
    if updated == original:
        return
    atomic_write_config_text(path, updated)
    print(f"Wrote {server_key} entry to {path}", file=sys.stderr)


def _load_json_mcp_config(path: Path) -> dict[str, Any] | None:
    """Agent MCP config as a dict; ``None`` (reported on stderr) when it cannot be parsed."""
    return load_json_config_object(path)


def _merge_cyt_mcp_json_servers(
    raw: dict[str, Any],
    entry: dict[str, Any],
    *,
    server_key: str,
    frontend_only: bool,
) -> dict[str, Any] | None:
    from cyt_client.mcp_entry import mcp_entries_equivalent

    if frontend_only:
        existing = raw.get("mcpServers")
        if not isinstance(existing, dict):
            existing = {}
        equivalent = mcp_entries_equivalent(existing.get(server_key), entry)
        extra_backend_keys = [key for key in existing if key not in CYT_MCP_FRONTEND_SERVER_KEYS]
        already_frontend_only = not extra_backend_keys and set(existing.keys()) <= {
            server_key,
            *CYT_MCP_FRONTEND_SERVER_KEYS,
        }
        if equivalent and already_frontend_only:
            return None
        return {server_key: entry}

    existing = raw.get("mcpServers")
    if not isinstance(existing, dict):
        existing = {}
    current = existing.get(server_key)
    if mcp_entries_equivalent(current, entry):
        return None
    servers = dict(existing)
    for legacy_key in CYT_MCP_FRONTEND_SERVER_KEYS:
        if legacy_key != server_key:
            servers.pop(legacy_key, None)
    servers[server_key] = entry
    return servers


def _write_json_cyt_mcp_entry(
    path: Path,
    entry: dict[str, Any],
    *,
    agent: str,
    transport: CytMcpTransport,
    server_key: str = CYT_MCP_SERVER_KEY,
    frontend_only: bool = False,
) -> None:
    raw = _load_json_mcp_config(path)
    if raw is None:
        return
    servers = _merge_cyt_mcp_json_servers(
        raw,
        entry,
        server_key=server_key,
        frontend_only=frontend_only,
    )
    if servers is None:
        return
    raw["mcpServers"] = servers
    atomic_write_config_text(path, json.dumps(raw, indent=2) + "\n")
    print(f"Wrote {server_key} entry to {path}", file=sys.stderr)
    if transport == "http":
        print(
            "Start cyt-mcp in HTTP mode separately, for example: "
            "cyt-mcp --agent "
            f"{agent} --transport http",
            file=sys.stderr,
        )


def write_agent_cyt_mcp_entry_at(
    path: Path,
    agent: str,
    *,
    invocation: HookCliInvocation | None = None,
    transport: CytMcpTransport = "stdio",
    server_key: str = CYT_MCP_SERVER_KEY,
    aggregator_config: Path | str | None = None,
    workspace_cwd: str | None = None,
    frontend_only: bool = False,
    workspace_root: Path | None = None,
) -> None:
    agent = agent.strip() or "cursor"
    entry = _build_cyt_mcp_entry(
        agent,
        invocation=invocation,
        transport=transport,
        aggregator_config=aggregator_config,
        workspace_cwd=workspace_cwd,
        workspace_root=workspace_root,
    )
    if agent == "codex":
        _write_codex_cyt_mcp_entry(path, agent, entry, server_key=server_key)
        return
    _write_json_cyt_mcp_entry(
        path,
        entry,
        agent=agent,
        transport=transport,
        server_key=server_key,
        frontend_only=frontend_only,
    )


def write_agent_cyt_mcp_entry(
    agent: str,
    *,
    invocation: HookCliInvocation | None = None,
    transport: CytMcpTransport = "stdio",
    frontend_only: bool = False,
    workspace_root: Path | None = None,
) -> None:
    _ = workspace_root
    scope = CytInstallScope.from_cwd()
    write_agent_cyt_mcp_entry_at(
        scope.global_agent_mcp_path(agent),
        agent,
        invocation=invocation,
        transport=transport,
        server_key=CYT_MCP_USER_SERVER_KEY,
        aggregator_config=user_aggregator_config_ref(),
        frontend_only=frontend_only,
    )


def write_workspace_cyt_mcp_entry(
    agent: str,
    scope: CytInstallScope,
    *,
    invocation: HookCliInvocation | None = None,
    transport: CytMcpTransport = "stdio",
    frontend_only: bool = False,
) -> None:
    """Write ``cyt-mcp-ws`` to project agent MCP config."""
    if not scope.has_workspace:
        return
    mcp_path = scope.workspace_agent_mcp_path(agent)
    if mcp_path is None:
        return
    user_mcp = scope.user_agent_mcp_path(agent)
    try:
        if mcp_path.resolve() == user_mcp.resolve():
            logger.debug(
                "Skipping cyt-mcp-ws write: workspace MCP path equals user global MCP (%s)",
                mcp_path,
            )
            return
    except OSError:
        pass
    write_agent_cyt_mcp_entry_at(
        mcp_path,
        agent,
        invocation=invocation,
        transport=transport,
        server_key=CYT_MCP_WORKSPACE_SERVER_KEY,
        aggregator_config=workspace_aggregator_config_ref(agent, scope.workspace_root),
        frontend_only=frontend_only,
        workspace_root=scope.workspace_root,
    )


def _workspace_aggregator_config_path(scope: CytInstallScope, agent: str) -> str:
    return workspace_aggregator_config_ref(agent, scope.workspace_root)


def _ensure_shared_workspace_config(
    shared_config: Path,
    *,
    legacy_agent_config: Path,
    legacy_root_config: Path,
) -> None:
    shared_config.parent.mkdir(parents=True, exist_ok=True)
    if shared_config.is_file():
        return
    for legacy in (legacy_agent_config, legacy_root_config):
        if legacy.is_file():
            legacy.rename(shared_config)
            return
    atomic_write_config_text(shared_config, "{}\n")


def _migrate_workspace_legacy_files(
    cyt_dir: Path,
    config_dir: Path,
    agent: str,
    *,
    shared_config: Path | None,
) -> None:
    if shared_config is not None:
        _ensure_shared_workspace_config(
            shared_config,
            legacy_agent_config=config_dir / "config.yaml",
            legacy_root_config=cyt_dir / "config.yaml",
        )


def setup_cyt_mcp_workspace_for_agent(
    agent: str,
    scope: CytInstallScope,
    *,
    invocation: HookCliInvocation | None = None,
    transport: CytMcpTransport = "stdio",
    migrate_backends: bool = True,
    verify_only: bool = False,
    require_backends: bool = True,
) -> None:
    if not scope.has_workspace:
        return
    agent = agent.strip() or "cursor"
    _ = require_backends
    if not has_migratable_workspace_mcp_backends(agent, scope):
        return

    cyt_dir = scope.workspace_cyt_dir(agent)
    mcp_path = scope.workspace_agent_mcp_path(agent)
    defs_path = scope.workspace_server_defs_path(agent)
    agg_path = scope.workspace_aggregator_path(agent)
    if cyt_dir is None or mcp_path is None or defs_path is None or agg_path is None:
        return

    from cyt.migrations.workspace_paths import (
        ensure_canonical_workspace_aggregator,
        ensure_canonical_workspace_config,
        ensure_canonical_workspace_server_defs,
    )

    ensure_canonical_workspace_config(scope)
    ensure_canonical_workspace_aggregator(scope)
    ensure_canonical_workspace_server_defs(scope, agent)

    _migrate_workspace_legacy_files(
        cyt_dir,
        cyt_dir / "config",
        agent,
        shared_config=scope.workspace_all_agents_cyt_config_path(),
    )

    if migrate_backends:
        migrate_agent_backends_from(
            mcp_path,
            defs_path,
            agent=agent,
            permission_scope="workspace",
            workspace_root=scope.workspace_root,
        )
        write_mcp_aggregator_yaml_at(
            agg_path,
            agent,
            backends_path=defs_path,
            transport=transport,
            verify_only=verify_only,
            http_port=DEFAULT_WORKSPACE_HTTP_PORT,
            workspace_scoped=True,
        )
    elif verify_only:
        write_mcp_aggregator_yaml_at(
            agg_path,
            agent,
            backends_path=defs_path,
            transport=transport,
            verify_only=verify_only,
            http_port=DEFAULT_WORKSPACE_HTTP_PORT,
            workspace_scoped=True,
        )

    write_workspace_cyt_mcp_entry(
        agent,
        scope,
        invocation=invocation,
        transport=transport,
        frontend_only=migrate_backends,
    )


def _project_cyt_mcp_removal_skipped(mcp_path: Path | None, user_mcp: Path) -> bool:
    if mcp_path is None:
        return True
    try:
        if mcp_path.resolve() == user_mcp.resolve():
            logger.debug(
                "Skipping cyt-mcp removal: workspace MCP path equals user global MCP (%s)",
                mcp_path,
            )
            return True
    except OSError:
        pass
    return not mcp_path.is_file()


def _remove_codex_project_cyt_mcp(mcp_path: Path) -> bool:
    text = mcp_path.read_text(encoding="utf-8")
    text, changed = _strip_codex_mcp_server_sections(text, _codex_frontend_server_keys(text))
    if not changed:
        return False
    atomic_write_config_text(mcp_path, text)
    print(f"Removed cyt-mcp frontend from {mcp_path}", file=sys.stderr)
    return True


def _remove_json_project_cyt_mcp(mcp_path: Path) -> bool:
    raw = load_json_config_object(mcp_path)
    if raw is None:
        return False
    servers = raw.get("mcpServers")
    if not isinstance(servers, dict):
        return False
    cleaned, removed = _remove_cyt_mcp_frontend_keys(dict(servers))
    if not removed:
        return False
    raw["mcpServers"] = cleaned
    atomic_write_config_text(mcp_path, json.dumps(raw, indent=2) + "\n")
    print(f"Removed {', '.join(removed)} from {mcp_path}", file=sys.stderr)
    return True


def remove_project_cyt_mcp_for_agent(agent: str, scope: CytInstallScope) -> bool:
    """Remove cyt-mcp frontend entries from project agent MCP config."""
    if not scope.has_workspace:
        return False
    mcp_path = scope.workspace_agent_mcp_path(agent)
    user_mcp = scope.user_agent_mcp_path(agent)
    if _project_cyt_mcp_removal_skipped(mcp_path, user_mcp):
        return False
    assert mcp_path is not None
    agent = agent.strip() or "cursor"
    if agent == "codex":
        return _remove_codex_project_cyt_mcp(mcp_path)
    return _remove_json_project_cyt_mcp(mcp_path)


def setup_cyt_mcp_user_for_agent(
    agent: str,
    *,
    invocation: HookCliInvocation | None = None,
    transport: CytMcpTransport = "stdio",
    migrate_backends: bool = True,
    verify_only: bool = False,
    scope: CytInstallScope | None = None,
    require_backends: bool = True,
) -> None:
    """Install cyt-mcp-usr (user-global frontend + user backend defs)."""
    resolved = invocation or detect_hook_cli_invocation()
    install_scope = scope or CytInstallScope.from_cwd()
    _ = require_backends
    if not has_migratable_user_mcp_backends(agent, install_scope):
        return

    if migrate_backends:
        backends = migrate_agent_backends(agent)
        write_mcp_aggregator_yaml(
            agent,
            backends_path=backends,
            transport=transport,
            verify_only=verify_only,
        )
    elif verify_only:
        write_mcp_aggregator_yaml(agent, transport=transport, verify_only=verify_only)
    write_agent_cyt_mcp_entry(
        agent,
        invocation=resolved,
        transport=transport,
        frontend_only=migrate_backends,
        workspace_root=install_scope.workspace_root,
    )


def setup_cyt_mcp_for_agent(
    agent: str,
    *,
    invocation: HookCliInvocation | None = None,
    transport: CytMcpTransport = "stdio",
    migrate_backends: bool = True,
    verify_only: bool = False,
    scope: CytInstallScope | None = None,
    configure_user: bool = True,
    configure_workspace: bool | None = None,
    migrate_user_backends: bool | None = None,
    migrate_workspace_backends: bool | None = None,
    require_user_backends: bool = True,
    require_workspace_backends: bool = True,
) -> None:
    resolved = invocation or detect_hook_cli_invocation()
    install_scope = scope or CytInstallScope.from_cwd()
    migrate_user = migrate_backends if migrate_user_backends is None else migrate_user_backends
    migrate_workspace = (
        migrate_backends if migrate_workspace_backends is None else migrate_workspace_backends
    )
    configure_workspace = configure_workspace if configure_workspace is not None else True

    if configure_user:
        setup_cyt_mcp_user_for_agent(
            agent,
            invocation=resolved,
            transport=transport,
            migrate_backends=migrate_user,
            verify_only=verify_only,
            scope=install_scope,
            require_backends=require_user_backends,
        )

    if configure_workspace and install_scope.has_workspace:
        setup_cyt_mcp_workspace_for_agent(
            agent,
            install_scope,
            invocation=resolved,
            transport=transport,
            migrate_backends=migrate_workspace,
            verify_only=verify_only,
            require_backends=require_workspace_backends,
        )


def remove_workspace_cyt_mcp_for_agent(agent: str, scope: CytInstallScope) -> bool:
    """Restore workspace agent MCP from cyt backend defs; return True when anything changed."""
    return restore_workspace_cyt_mcp_for_agent(agent, scope)
