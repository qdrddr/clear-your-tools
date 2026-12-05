"""Build cyt-mcp MCP server entries (stdlib only)."""

from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path
from typing import Any, Literal, cast

from cyt_client.hook_executable import (
    is_uv_hook_command,
    is_uv_run_dev_hook_command,
    repo_root_from_uv_run_hook_command,
    resolve_hook_executable,
)

INSTALLED_CYT_MCP_COMMAND = "cyt-mcp"
CYT_MCP_USER_SERVER_KEY = "cyt-mcp-usr"
CYT_MCP_WORKSPACE_SERVER_KEY = "cyt-mcp-ws"
CYT_MCP_SERVER_KEY = "cyt-mcp"  # legacy single-frontend key
CYT_WORKSPACE_ENV = "CYT_WORKSPACE"
LEGACY_CYT_MCP_USER_SERVER_KEY = CYT_MCP_USER_SERVER_KEY
LEGACY_CYT_MCP_SERVER_KEY = CYT_MCP_SERVER_KEY
LEGACY_CYT_MCP_WORKSPACE_SERVER_KEY = "cyt-mcp-workspace"
CYT_MCP_FRONTEND_SERVER_KEYS = frozenset(
    {
        CYT_MCP_USER_SERVER_KEY,
        CYT_MCP_WORKSPACE_SERVER_KEY,
        CYT_MCP_SERVER_KEY,
        LEGACY_CYT_MCP_WORKSPACE_SERVER_KEY,
        "cyt_mcp",
    },
)
USER_CONFIG_REL = "~/.config/cyt/mcp-config.yaml"
WORKSPACE_CONFIG_REL = ".agents/cyt/config/mcp-config.yaml"
CURSOR_WORKSPACE_FOLDER = "${workspaceFolder}"
CYT_MCP_SCRIPT_REL = "src/cyt_mcp/cli.py"
DEFAULT_AGGREGATOR_PATH = Path("~/.config/cyt/mcp-config.yaml")
CytMcpTransport = Literal["stdio", "http"]
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_HTTP_PORT = 8765
DEFAULT_WORKSPACE_HTTP_PORT = 8766
DEFAULT_MCP_PATH = "/mcp"
DEFAULT_CATALOG_PATH = "/catalog"


def normalize_cyt_mcp_transport(value: str | None) -> CytMcpTransport:
    transport = str(value or "stdio").strip().lower()
    return "http" if transport == "http" else "stdio"


def cyt_mcp_http_mcp_url(
    *,
    host: str = DEFAULT_HTTP_HOST,
    port: int = DEFAULT_HTTP_PORT,
    mcp_path: str = DEFAULT_MCP_PATH,
) -> str:
    path = mcp_path if mcp_path.startswith("/") else f"/{mcp_path}"
    return f"http://{host}:{port}{path}"


def _cyt_mcp_frontend_from_command(command: object, args: object) -> bool:
    if isinstance(command, str):
        normalized_command = command.strip().casefold()
        if normalized_command == INSTALLED_CYT_MCP_COMMAND or normalized_command.endswith(
            "cyt-mcp.exe",
        ):
            return True
        if normalized_command.replace("\\", "/").endswith("cyt/mcp-dev.cmd"):
            return True
        if normalized_command.endswith("cyt-mcp-dev.cmd"):
            return True
    if is_uv_hook_command(command) and isinstance(args, list):
        joined = " ".join(str(arg) for arg in args)
        if CYT_MCP_SCRIPT_REL in joined or "cyt_mcp/cli.py" in joined:
            return True
    return False


def _cyt_mcp_frontend_from_url(url: object) -> bool:
    """The default user (``cyt-mcp-usr``) or workspace (``cyt-mcp-ws``) gateway URL."""
    if not isinstance(url, str):
        return False
    normalized = url.strip().rstrip("/")
    return normalized in {
        cyt_mcp_http_mcp_url(port=port).rstrip("/")
        for port in (DEFAULT_HTTP_PORT, DEFAULT_WORKSPACE_HTTP_PORT)
    }


def is_cyt_mcp_frontend_server(name: str, spec: object) -> bool:
    """Return True when an agent MCP server entry is the cyt-mcp frontend (not a backend)."""
    if str(name).strip() in CYT_MCP_FRONTEND_SERVER_KEYS:
        return True
    if not isinstance(spec, dict):
        return False
    spec_dict: dict[str, Any] = cast(dict[str, Any], spec)
    if _cyt_mcp_frontend_from_command(spec_dict.get("command"), spec_dict.get("args")):
        return True
    return _cyt_mcp_frontend_from_url(spec_dict.get("url"))


def backend_mcp_servers(servers: dict[str, Any]) -> dict[str, Any]:
    """Drop cyt-mcp frontend entries; keep real backend MCP servers for migration."""
    return {
        name: spec for name, spec in servers.items() if not is_cyt_mcp_frontend_server(name, spec)
    }


def cyt_mcp_http_catalog_url(
    *,
    host: str = DEFAULT_HTTP_HOST,
    port: int = DEFAULT_HTTP_PORT,
    catalog_path: str = DEFAULT_CATALOG_PATH,
    workspace_root: str | Path | None = None,
) -> str:
    from urllib.parse import urlencode

    path = catalog_path if catalog_path.startswith("/") else f"/{catalog_path}"
    base = f"http://{host}:{port}{path}"
    if workspace_root is None:
        return base
    ws = str(workspace_root).strip()
    if not ws:
        return base
    return f"{base}?{urlencode({'workspace': ws})}"


def _parse_aggregator_scalar(raw: dict[str, str], key: str, default: str) -> str:
    value = raw.get(key, default).strip()
    return value or default


def load_aggregator_transport_settings(
    path: Path | None = None,
) -> tuple[CytMcpTransport, str, int, str, str]:
    resolved = (path or DEFAULT_AGGREGATOR_PATH).expanduser()
    scalars: dict[str, str] = {"transport": "stdio"}
    http_scalars: dict[str, str] = {}
    section: str | None = None
    if resolved.is_file():
        for line in resolved.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            if stripped == "http:":
                section = "http"
                continue
            if section != "http" and stripped.endswith(":") and not stripped.startswith("-"):
                section = None
            match = re.match(r"^([A-Za-z0-9_]+):\s*(.+)$", stripped)
            if not match:
                continue
            key, value = match.group(1), match.group(2).strip().strip("'\"")
            if section == "http":
                http_scalars[key] = value
            else:
                scalars[key] = value
    transport = normalize_cyt_mcp_transport(scalars.get("transport"))
    host = _parse_aggregator_scalar(http_scalars, "host", DEFAULT_HTTP_HOST)
    port_raw = http_scalars.get("port", str(DEFAULT_HTTP_PORT))
    try:
        port = int(port_raw)
    except (TypeError, ValueError):
        port = DEFAULT_HTTP_PORT
    mcp_path = _parse_aggregator_scalar(http_scalars, "mcp_path", DEFAULT_MCP_PATH)
    catalog_path = _parse_aggregator_scalar(http_scalars, "catalog_path", DEFAULT_CATALOG_PATH)
    return transport, host, port, mcp_path, catalog_path


def _append_config_arg(args: list[str], aggregator_config: Path | str | None) -> list[str]:
    if aggregator_config is None:
        return args
    config_text = str(aggregator_config).strip()
    if not config_text:
        return args
    return [*args, "--config", config_text]


def _append_workspace_arg(args: list[str]) -> list[str]:
    return [*args, "--workspace", CURSOR_WORKSPACE_FOLDER]


def _agent_mcp_env() -> dict[str, str]:
    return {CYT_WORKSPACE_ENV: CURSOR_WORKSPACE_FOLDER}


_AGENTS_WITHOUT_WORKSPACE_FOLDER = frozenset({"claude", "codex"})


def build_cyt_mcp_mcp_server_entry(
    agent: str,
    *,
    transport: CytMcpTransport = "stdio",
    dev_repo_root: Path | str | None = None,
    dev_script_rel: str | None = None,
    http_host: str = DEFAULT_HTTP_HOST,
    http_port: int = DEFAULT_HTTP_PORT,
    http_mcp_path: str = DEFAULT_MCP_PATH,
    aggregator_config: Path | str | None = None,
    workspace_cwd: str | None = None,
) -> dict[str, Any]:
    agent_name = agent.strip() or "cursor"
    if transport == "http":
        return {"url": cyt_mcp_http_mcp_url(host=http_host, port=http_port, mcp_path=http_mcp_path)}
    mcp_args = _append_workspace_arg(
        _append_config_arg(["--agent", agent_name], aggregator_config),
    )
    if dev_repo_root is not None and dev_script_rel:
        # Agents spawn MCP servers from an argv list, so uv runs directly on every OS. A
        # .cmd wrapper would re-parse the forwarded arguments in cmd.exe and leave an extra
        # process between the agent and the gateway.
        entry: dict[str, Any] = {
            "command": resolve_hook_executable("uv"),
            "args": [
                "run",
                "--directory",
                str(dev_repo_root),
                dev_script_rel,
                *mcp_args,
            ],
            "env": _agent_mcp_env(),
            "cwd": workspace_cwd or CURSOR_WORKSPACE_FOLDER,
        }
    else:
        entry = {
            "command": resolve_hook_executable(INSTALLED_CYT_MCP_COMMAND),
            "args": mcp_args,
            "env": _agent_mcp_env(),
            "cwd": workspace_cwd or CURSOR_WORKSPACE_FOLDER,
        }
    if agent_name in _AGENTS_WITHOUT_WORKSPACE_FOLDER:
        # Claude Code reads ${workspaceFolder} as a (missing) environment variable and Codex
        # passes it through literally. The gateway finds the workspace from its cwd instead.
        entry = _without_workspace_template(entry)
    return entry


_CMD_C_PREFIX_RE = re.compile(r"cmd(?:\.exe)?(?:\s+/[ds])*\s+/c", re.IGNORECASE)


def _strip_env_prefix(command: str) -> str:
    text = command.strip()
    if not text:
        return text
    cmd_prefix = _CMD_C_PREFIX_RE.match(text)
    if cmd_prefix is not None:
        inner = text[cmd_prefix.end() :].strip()
        if inner.startswith('"') and inner.endswith('"'):
            inner = inner[1:-1]
        resolved: str | None = None
        for part in inner.split("&&"):
            stripped = part.strip()
            if stripped.lower().startswith("set "):
                continue
            if stripped.lower().startswith("call "):
                return stripped[5:].strip().strip('"')
            resolved = stripped.strip('"')
        return resolved or inner.strip('"')
    if text.startswith("uv "):
        return text
    space = text.find(" ")
    if space <= 0 or "=" not in text[:space]:
        return text
    offset = space + 1
    return text[offset:].strip()


_WINDOWS_DEV_WRAPPER_SUFFIXES = (
    "cyt-client-dev.cmd",
    "cyt-hook-daemon-start-dev.cmd",
)


def _inner_command_from_windows_wrapper(command: str) -> str | None:
    normalized = command.strip().strip('"')
    if not normalized.casefold().endswith(".cmd"):
        return None
    path = Path(normalized)
    if not path.is_file():
        return None
    fallback: str | None = None
    for line in path.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if not stripped or stripped.casefold() == "@echo off":
            continue
        # ``%`` is doubled inside batch files; the hook command itself has single ``%``.
        stripped = stripped.replace("%%", "%").removesuffix(" %*")
        if " run --directory " in stripped:
            return stripped
        if stripped.casefold().startswith(
            ("set ", "setlocal", "if ", "else ", "call ", "chcp ", "@chcp "),
        ):
            continue
        fallback = stripped
    return fallback


def is_cyt_dev_hook_command(command: str) -> bool:
    normalized = _strip_env_prefix(command)
    if normalized.casefold().endswith(".cmd"):
        name = Path(normalized).name.casefold()
        if any(name.endswith(suffix) for suffix in _WINDOWS_DEV_WRAPPER_SUFFIXES):
            return True
        inner = _inner_command_from_windows_wrapper(normalized)
        if inner is not None:
            normalized = inner
    return is_uv_run_dev_hook_command(normalized)


def _iter_hook_commands(hooks_payload: dict[str, Any]) -> list[str]:
    hooks = hooks_payload.get("hooks")
    if not isinstance(hooks, dict):
        return []
    commands: list[str] = []
    for event_commands in hooks.values():
        if not isinstance(event_commands, list):
            continue
        for item in event_commands:
            if isinstance(item, dict):
                cmd = item.get("command")
                if isinstance(cmd, str):
                    commands.append(cmd)
    return commands


def dev_invocation_from_hooks_file(hooks_path: Path) -> tuple[Path, str] | None:
    if not hooks_path.is_file():
        return None
    try:
        payload = json.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    for command in _iter_hook_commands(payload):
        resolved = _inner_command_from_windows_wrapper(command) or command
        if not is_cyt_dev_hook_command(resolved):
            continue
        repo = repo_root_from_uv_run_hook_command(_strip_env_prefix(resolved))
        if repo is None:
            continue
        if (repo / CYT_MCP_SCRIPT_REL).is_file():
            return repo, CYT_MCP_SCRIPT_REL
    return None


def user_aggregator_config_ref() -> str:
    """Return user-global aggregator ``--config`` path."""
    return USER_CONFIG_REL


def workspace_aggregator_config_ref(agent: str, workspace_root: Path | None = None) -> str:
    """Return a workspace-relative ``--config`` path (resolved via ``cwd`` or ``CYT_WORKSPACE``)."""
    _ = agent, workspace_root
    return WORKSPACE_CONFIG_REL


def _cyt_mcp_spec_from_servers(servers: dict[str, Any]) -> dict[str, Any] | None:
    for key in (
        CYT_MCP_USER_SERVER_KEY,
        CYT_MCP_WORKSPACE_SERVER_KEY,
        CYT_MCP_SERVER_KEY,
        LEGACY_CYT_MCP_WORKSPACE_SERVER_KEY,
    ):
        candidate = servers.get(key)
        if isinstance(candidate, dict):
            return cast(dict[str, Any], candidate)
    return None


def _dev_repo_from_uv_args(args: list[Any]) -> tuple[Path, str] | None:
    if len(args) >= 4 and args[0] == "run" and args[1] == "--directory":
        repo = Path(str(args[2]))
        if (repo / CYT_MCP_SCRIPT_REL).is_file():
            return repo, CYT_MCP_SCRIPT_REL
    return None


def _dev_invocation_from_wrapper_command(command: str) -> tuple[Path, str] | None:
    from cyt_client.hook_invocation import is_cyt_mcp_dev_wrapper_command

    if not is_cyt_mcp_dev_wrapper_command(command):
        return None
    inner = _inner_command_from_windows_wrapper(command)
    if inner is None:
        return None
    repo = repo_root_from_uv_run_hook_command(_strip_env_prefix(inner))
    if repo is not None and (repo / CYT_MCP_SCRIPT_REL).is_file():
        return repo, CYT_MCP_SCRIPT_REL
    return None


def _dev_invocation_from_uv_spec(spec: dict[str, Any]) -> tuple[Path, str] | None:
    command = spec.get("command")
    args = spec.get("args")
    if not is_uv_hook_command(command) or not isinstance(args, list):
        return None
    joined = " ".join(str(arg) for arg in args)
    if CYT_MCP_SCRIPT_REL not in joined and "cyt_mcp/cli.py" not in joined:
        return None
    return _dev_repo_from_uv_args(args)


def dev_invocation_from_mcp_file(mcp_path: Path) -> tuple[Path, str] | None:
    if not mcp_path.is_file():
        return None
    try:
        payload = json.loads(mcp_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    servers = payload.get("mcpServers")
    if not isinstance(servers, dict):
        return None
    spec = _cyt_mcp_spec_from_servers(servers)
    if spec is None:
        return None
    command = spec.get("command")
    if isinstance(command, str):
        wrapper_invocation = _dev_invocation_from_wrapper_command(command)
        if wrapper_invocation is not None:
            return wrapper_invocation
    return _dev_invocation_from_uv_spec(spec)


def mcp_entries_equivalent(existing: object, desired: dict[str, Any]) -> bool:
    """Compare MCP entries ignoring extra agent keys such as ``enabled``."""
    if not isinstance(existing, dict):
        return False
    existing_dict: dict[str, Any] = cast(dict[str, Any], existing)
    return all(existing_dict.get(key) == value for key, value in desired.items())


_TOML_BARE_KEY_RE = re.compile(r"^[A-Za-z0-9_-]+$")


def toml_key(key: str) -> str:
    """One TOML key part: bare when allowed, otherwise a quoted basic string."""
    return key if _TOML_BARE_KEY_RE.match(key) else toml_string(key)


def toml_string(value: str) -> str:
    """TOML basic string. JSON escaping is a subset of TOML's, except for DEL."""
    return json.dumps(value).replace("\x7f", "\\u007f")


def toml_value(value: object) -> str | None:
    """Single-line TOML value, or None when *value* has no TOML form (e.g. null)."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int | float):
        return repr(value)
    if isinstance(value, str):
        return toml_string(value)
    if isinstance(value, list | tuple):
        items = [toml_value(item) for item in value]
        return "[" + ", ".join(item for item in items if item is not None) + "]"
    if isinstance(value, dict):
        pairs = []
        for key, item in value.items():
            rendered = toml_value(item)
            if rendered is not None:
                pairs.append(f"{toml_key(str(key))} = {rendered}")
        # Inline tables must stay on one line in TOML 1.0.
        return "{ " + ", ".join(pairs) + " }" if pairs else "{}"
    return None


def codex_mcp_server_section(server_key: str) -> str:
    return f"[mcp_servers.{toml_key(server_key)}]"


def codex_mcp_server_toml_block(server_key: str, spec: dict[str, Any]) -> str:
    """``[mcp_servers.<key>]`` block holding every key of *spec*, as valid TOML.

    Strings are escaped (Windows paths contain backslashes, which are escape characters in
    TOML basic strings) and nested dicts become one-line inline tables.
    """
    lines = [f"\n{codex_mcp_server_section(server_key)}"]
    for key, value in spec.items():
        rendered = toml_value(value)
        if rendered is not None:
            lines.append(f"{toml_key(str(key))} = {rendered}")
    return "\n".join(lines) + "\n"


def _toml_header_key_parts(line: str) -> list[str] | None:
    """Dotted key of a ``[table]`` / ``[[array]]`` header line, or None for other lines."""
    text = line.strip()
    if not text.startswith("["):
        return None
    try:
        current: dict[str, Any] = tomllib.loads(text + "\n")
    except tomllib.TOMLDecodeError:
        return None
    parts: list[str] = []
    while len(current) == 1:
        key, value = next(iter(current.items()))
        parts.append(str(key))
        # ``[[a.b]]`` parses to {"a": {"b": [{}]}}: unwrap a one-element array of tables.
        if isinstance(value, list) and len(value) == 1:
            value = value[0]
        if not isinstance(value, dict):
            break
        current = value
    return parts or None


def remove_codex_mcp_server_section(text: str, server_key: str) -> tuple[str, bool]:
    """Drop ``[mcp_servers.<key>]`` and its sub-tables; keep every other table intact."""
    kept: list[str] = []
    skipping = False
    changed = False
    for line in text.splitlines(keepends=True):
        header = _toml_header_key_parts(line)
        if header is not None:
            skipping = len(header) >= 2 and header[0] == "mcp_servers" and header[1] == server_key
            if skipping:
                changed = True
                while kept and not kept[-1].strip():
                    kept.pop()
                continue
            if changed and kept and kept[-1].strip():
                kept.append("\n")
        if not skipping:
            kept.append(line)
    if not changed:
        return text, False
    result = "".join(kept)
    if result and not result.endswith("\n"):
        result += "\n"
    return result, True


def upsert_codex_mcp_server_block(text: str, server_key: str, block: str) -> str:
    """Replace the server's section with *block* (appended at the end of the file)."""
    stripped, _removed = remove_codex_mcp_server_section(text, server_key)
    if not stripped.strip():
        return block.lstrip("\n")
    return stripped.rstrip() + "\n" + block


def _without_workspace_template(entry: dict[str, Any]) -> dict[str, Any]:
    """Drop ``${workspaceFolder}`` values: only Cursor expands that token."""
    cleaned = dict(entry)
    args = cleaned.get("args")
    if isinstance(args, list):
        kept: list[Any] = []
        skip_next = False
        for index, arg in enumerate(args):
            if skip_next:
                skip_next = False
                continue
            following = args[index + 1] if index + 1 < len(args) else None
            if arg == "--workspace" and following == CURSOR_WORKSPACE_FOLDER:
                skip_next = True
                continue
            kept.append(arg)
        cleaned["args"] = kept
    cwd = cleaned.get("cwd")
    if isinstance(cwd, str) and CURSOR_WORKSPACE_FOLDER in cwd:
        cleaned.pop("cwd")
    env = cleaned.get("env")
    if isinstance(env, dict):
        env = {k: v for k, v in env.items() if CURSOR_WORKSPACE_FOLDER not in str(v)}
        if env:
            cleaned["env"] = env
        else:
            cleaned.pop("env")
    return cleaned


def codex_cyt_mcp_toml_block(
    agent: str,
    entry: dict[str, Any],
    *,
    server_key: str = CYT_MCP_SERVER_KEY,
) -> str:
    url = entry.get("url")
    if isinstance(url, str) and url.strip():
        return codex_mcp_server_toml_block(server_key, {"url": url.strip()})
    spec: dict[str, Any] = {"command": str(entry.get("command", INSTALLED_CYT_MCP_COMMAND))}
    args = entry.get("args")
    spec["args"] = list(args) if isinstance(args, list) else ["--agent", agent]
    cwd = entry.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        spec["cwd"] = cwd.strip()
    env = entry.get("env")
    if isinstance(env, dict) and env:
        spec["env"] = {str(key): str(value) for key, value in env.items()}
    # Codex does not expand ${workspaceFolder}; the gateway resolves the workspace itself.
    return codex_mcp_server_toml_block(server_key, _without_workspace_template(spec))
