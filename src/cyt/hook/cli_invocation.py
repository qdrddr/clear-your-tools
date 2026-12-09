"""Detect how ``cyt hook`` was invoked and build matching agent hook commands."""

from __future__ import annotations

import os
import shlex
import shutil
import stat
import sys
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from typing import Any, Literal

from cyt.platform.compat import is_windows
from cyt_client.hook_executable import (
    build_installed_cyt_client_command,
    build_installed_cyt_daemon_restart_command,
    build_installed_cyt_daemon_start_command,
    build_uv_run_dev_command,
    is_uv_run_dev_hook_command,
    quote_hook_script_path,
    resolve_hook_executable,
    unquote_hook_command,
)
from cyt_client.hook_invocation import _write_windows_wrapper, windows_inline_env_command

CYT_DAEMON_START_ARGS = ("hook", "daemon", "start", "--unattended")
CYT_DAEMON_RESTART_ARGS = ("hook", "daemon", "restart")
INSTALLED_CYT_CLIENT_COMMAND = "cyt-client"
INSTALLED_CYT_DAEMON_START_COMMAND = "cyt hook daemon start --unattended"
INSTALLED_CYT_DAEMON_START_COMMAND_BASE = "cyt hook daemon start"
INSTALLED_CYT_DAEMON_RESTART_COMMAND = "cyt hook daemon restart"
INSTALLED_CYT_MCP_COMMAND = "cyt-mcp"
CYT_CLIENT_CLI_SCRIPT_REL = "src/cyt_client/cli.py"
CYT_CLI_APP_SCRIPT_REL = "src/cyt/cli/app.py"
CYT_PROXY_CLI_SCRIPT_REL = "src/cyt/proxy/cli.py"  # backward-compat shim
CYT_MCP_CLI_SCRIPT_REL = "src/cyt_mcp/cli.py"
WINDOWS_CLIENT_WRAPPER = "cyt-client.cmd"
WINDOWS_CLIENT_DEV_WRAPPER = "cyt-client-dev.cmd"
WINDOWS_DAEMON_START_WRAPPER = "cyt-hook-daemon-start.cmd"
WINDOWS_DAEMON_START_DEV_WRAPPER = "cyt-hook-daemon-start-dev.cmd"
_WINDOWS_WRAPPER_NAMES = (
    WINDOWS_CLIENT_WRAPPER,
    WINDOWS_CLIENT_DEV_WRAPPER,
    WINDOWS_DAEMON_START_WRAPPER,
    WINDOWS_DAEMON_START_DEV_WRAPPER,
)
UNIX_CLIENT_WRAPPER = "cyt-client.sh"
UNIX_CLIENT_DEV_WRAPPER = "cyt-client-dev.sh"
UNIX_DAEMON_START_WRAPPER = "cyt-hook-daemon-start.sh"
UNIX_DAEMON_START_DEV_WRAPPER = "cyt-hook-daemon-start-dev.sh"
_UNIX_WRAPPER_NAMES = (
    UNIX_CLIENT_WRAPPER,
    UNIX_CLIENT_DEV_WRAPPER,
    UNIX_DAEMON_START_WRAPPER,
    UNIX_DAEMON_START_DEV_WRAPPER,
)

__all__ = [
    "CYT_CLIENT_CLI_SCRIPT_REL",
    "CYT_CLI_APP_SCRIPT_REL",
    "CYT_DAEMON_RESTART_ARGS",
    "CYT_DAEMON_START_ARGS",
    "CYT_MCP_CLI_SCRIPT_REL",
    "CYT_PROXY_CLI_SCRIPT_REL",
    "INSTALLED_CYT_CLIENT_COMMAND",
    "INSTALLED_CYT_DAEMON_RESTART_COMMAND",
    "INSTALLED_CYT_DAEMON_START_COMMAND",
    "INSTALLED_CYT_DAEMON_START_COMMAND_BASE",
    "INSTALLED_CYT_MCP_COMMAND",
    "HookCliInvocation",
    "agent_hook_command_env",
    "build_installed_cyt_client_command",
    "build_installed_cyt_daemon_restart_command",
    "build_installed_cyt_daemon_start_command",
    "build_uv_run_dev_command",
    "cursor_hooks_dir",
    "cyt_cli_script_path",
    "cyt_cli_script_relpath",
    "cyt_client_cli_script_relpath",
    "cyt_client_command",
    "cyt_daemon_restart_command",
    "cyt_daemon_start_command",
    "cyt_mcp_cli_script_relpath",
    "cyt_mcp_mcp_server_entry",
    "detect_cyt_mcp_cli_invocation",
    "detect_hook_cli_invocation",
    "ensure_hook_wrapper_scripts_for_hooks_file",
    "hook_shell_wrapper_paths",
    "infer_hook_wrapper_mode_from_command",
    "install_hook_shell_wrappers",
    "invoked_via_cyt_cli_script",
    "is_hook_shell_wrapper_command",
    "is_uv_run_dev_hook_command",
    "prefix_agent_hook_command",
    "proxy_cli_script_path",
    "remove_hook_shell_wrappers",
    "remove_unix_hook_wrappers",
    "remove_windows_hook_wrappers",
    "repo_root_from_cyt_cli_script",
    "repo_root_from_proxy_cli_script",
    "resolve_hook_executable",
    "use_hook_shell_wrappers",
    "use_windows_hook_wrappers",
]


@dataclass(frozen=True, slots=True)
class HookCliInvocation:
    mode: Literal["installed", "dev"]
    repo_root: Path | None = None

    @property
    def is_dev(self) -> bool:
        return self.mode == "dev"


def use_hook_shell_wrappers(*, invocation: HookCliInvocation | None = None) -> bool:
    """Use shell wrapper scripts so Cursor hooks work under fish and resolve workspace env."""
    _ = invocation
    return True


def use_windows_hook_wrappers(*, invocation: HookCliInvocation | None = None) -> bool:
    """Backward-compatible alias for :func:`use_hook_shell_wrappers`."""
    return use_hook_shell_wrappers(invocation=invocation)


def cursor_hooks_dir() -> Path:
    return Path("~/.cursor/hooks").expanduser()


def cursor_hooks_json_path() -> Path:
    return Path("~/.cursor/hooks.json").expanduser()


def cyt_cli_script_path() -> Path:
    from cyt.cli import app as app_mod

    return Path(app_mod.__file__).resolve()


def proxy_cli_script_path() -> Path:
    from cyt.proxy import cli as cli_mod

    return Path(cli_mod.__file__).resolve()


def cyt_client_cli_script_path() -> Path:
    from cyt_client import cli as cli_mod

    return Path(cli_mod.__file__).resolve()


def cyt_mcp_cli_script_path() -> Path:
    from cyt_mcp import cli as cli_mod

    return Path(cli_mod.__file__).resolve()


def repo_root_from_cyt_cli_script() -> Path | None:
    from cyt.cli.bootstrap import repo_root_from_script

    for script in (cyt_cli_script_path(), proxy_cli_script_path()):
        if not script.is_file():
            continue
        repo_root = repo_root_from_script(script)
        if repo_root is not None:
            return repo_root
    return None


def repo_root_from_proxy_cli_script() -> Path | None:
    return repo_root_from_cyt_cli_script()


def _canonical_repo_root() -> Path:
    repo_root = repo_root_from_cyt_cli_script()
    if repo_root is None:
        msg = "Could not resolve CYT repo root from dev CLI script path"
        raise RuntimeError(msg)
    return repo_root


def script_relpath_from_repo(script: Path, repo_root: Path) -> str:
    return script.relative_to(repo_root.resolve()).as_posix()


def cyt_client_cli_script_relpath() -> str:
    return script_relpath_from_repo(cyt_client_cli_script_path(), _canonical_repo_root())


def cyt_cli_script_relpath() -> str:
    return script_relpath_from_repo(cyt_cli_script_path(), _canonical_repo_root())


def proxy_cli_script_relpath() -> str:
    return cyt_cli_script_relpath()


def cyt_mcp_cli_script_relpath() -> str:
    return script_relpath_from_repo(cyt_mcp_cli_script_path(), _canonical_repo_root())


def proxy_cli_impl_script_path() -> Path:
    return proxy_cli_script_path().with_name("cli_impl.py")


_CYT_CONSOLE_SCRIPT_NAMES = frozenset({"cyt", "cyt-mcp", "cyt-client"})


def _same_path(left: Path, right: Path) -> bool:
    return os.path.normcase(str(left)) == os.path.normcase(str(right))


def _invoked_via_repo_venv_console_script(invoked: Path) -> bool:
    """True for ``uv run --directory <repo> cyt ...``.

    That runs the repo venv's console script (``.venv/Scripts/cyt.exe`` or ``.venv/bin/cyt``)
    rather than ``app.py``, so it must count as dev too. Otherwise setup writes the packaged
    ``~/.local/bin`` executables into ``mcp.json`` and hook wrappers.
    """
    name = invoked.name.casefold()
    for suffix in (".exe", "-script.py"):
        name = name.removesuffix(suffix)
    if name not in _CYT_CONSOLE_SCRIPT_NAMES:
        return False
    repo_root = repo_root_from_cyt_cli_script()
    if repo_root is None:
        return False
    try:
        venv_root = Path(sys.prefix).resolve()
    except (OSError, ValueError):
        return False
    # The script must live in this interpreter's venv, and that venv inside the repo that
    # provides the imported ``cyt`` package (editable install), not a ``uv tool`` install.
    if not _same_path(invoked.parent.parent, venv_root):
        return False
    return os.path.normcase(str(venv_root)).startswith(
        os.path.normcase(str(repo_root.resolve())) + os.sep,
    )


def invoked_via_cyt_cli_script() -> bool:
    """Return True when the process was started via a repo dev CLI script."""
    if not sys.argv:
        return False
    try:
        invoked = Path(sys.argv[0]).resolve()
    except (OSError, ValueError):
        return False
    if invoked in {
        cyt_cli_script_path(),
        proxy_cli_script_path(),
        proxy_cli_impl_script_path(),
    }:
        return True
    return _invoked_via_repo_venv_console_script(invoked)


def invoked_via_proxy_cli_script() -> bool:
    return invoked_via_cyt_cli_script()


def detect_hook_cli_invocation() -> HookCliInvocation:
    repo_root = repo_root_from_cyt_cli_script()
    if repo_root is not None and invoked_via_cyt_cli_script():
        return HookCliInvocation(mode="dev", repo_root=repo_root)
    return HookCliInvocation(mode="installed", repo_root=None)


def detect_cyt_mcp_cli_invocation() -> HookCliInvocation:
    """Detect dev vs installed when building or repairing cyt-mcp MCP entries."""
    from cyt_client.hook_invocation import runtime_dev_repo_from_mcp

    repo_root = runtime_dev_repo_from_mcp()
    if repo_root is not None:
        return HookCliInvocation(mode="dev", repo_root=repo_root)
    return detect_hook_cli_invocation()


def _inline_cyt_client_command(*, invocation: HookCliInvocation | None = None) -> str:
    invocation = invocation or detect_hook_cli_invocation()
    if invocation.is_dev and invocation.repo_root is not None:
        return build_uv_run_dev_command(
            invocation.repo_root,
            cyt_client_cli_script_relpath(),
        )
    return build_installed_cyt_client_command()


def _inline_cyt_daemon_start_command(*, invocation: HookCliInvocation | None = None) -> str:
    invocation = invocation or detect_hook_cli_invocation()
    if invocation.is_dev and invocation.repo_root is not None:
        return build_uv_run_dev_command(
            invocation.repo_root,
            cyt_cli_script_relpath(),
            *CYT_DAEMON_START_ARGS,
        )
    return build_installed_cyt_daemon_start_command(unattended=True)


def prefix_command_env(env: dict[str, str], command: str) -> str:
    if not env:
        return command
    if is_windows():
        if is_windows_hook_wrapper_command(command):
            return command
        return windows_inline_env_command(env, command)
    if is_hook_shell_wrapper_command(command):
        return command
    prefix = " ".join(f"{key}={value}" for key, value in env.items())
    return f"{prefix} {command}"


def agent_hook_command_env(*, agent: str | None = None) -> dict[str, str]:
    """Env vars prefixed onto agent hook commands so ``uv --directory`` still scopes workspace."""
    from cyt.agents._types import CYT_LAUNCH_AGENT_ENV
    from cyt.hook.workspace_resolution import CYT_WORKSPACE_ENV

    env: dict[str, str] = {CYT_WORKSPACE_ENV: "${workspaceFolder}"}
    if agent:
        env[CYT_LAUNCH_AGENT_ENV] = agent
    return env


def prefix_agent_hook_command(command: str, *, agent: str | None = None) -> str:
    """Prefix ``CYT_WORKSPACE=${workspaceFolder}`` (and optional launch agent) onto a hook command."""
    return prefix_command_env(agent_hook_command_env(agent=agent), command)


_WORKSPACE_FOLDER_TEMPLATE = "${workspaceFolder}"
_AGENT_WORKSPACE_ENV_VARS: tuple[str, ...] = (
    "CURSOR_PROJECT_DIR",
    "CURSOR_WORKSPACE_FOLDER",
    "CLAUDE_PROJECT_DIR",
    "CODEX_PROJECT_DIR",
)


def _unix_wrapper_env_lines(env: dict[str, str]) -> list[str]:
    """Emit bash export lines for Unix hook wrapper scripts."""
    from cyt.hook.workspace_resolution import CYT_WORKSPACE_ENV

    lines: list[str] = []
    for key, value in env.items():
        if value == _WORKSPACE_FOLDER_TEMPLATE and key == CYT_WORKSPACE_ENV:
            continue
        lines.append(f"export {key}={shlex.quote(value)}")
    return lines


def _write_unix_wrapper(
    path: Path,
    inner_command: str,
    *,
    env: dict[str, str] | None = None,
) -> None:
    """Write a bash wrapper so Cursor hooks avoid fish-incompatible inline env prefixes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    agent_vars = " ".join(_AGENT_WORKSPACE_ENV_VARS)
    lines = [
        "#!/usr/bin/env bash",
        "set -euo pipefail",
        "# CYT Cursor hook wrapper (fish-safe; workspace resolved inside bash)",
        "_resolve_cyt_workspace() {",
        '  if [[ -n "${CYT_WORKSPACE:-}" && "${CYT_WORKSPACE}" != \'${workspaceFolder}\' ]]; then',
        "    return 0",
        "  fi",
        "  local var",
        f"  for var in {agent_vars}; do",
        '    if [[ -n "${!var:-}" ]]; then',
        '      export CYT_WORKSPACE="${!var}"',
        "      return 0",
        "    fi",
        "  done",
        "}",
        "_resolve_cyt_workspace",
    ]
    if env:
        lines.extend(_unix_wrapper_env_lines(env))
    lines.append(inner_command)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    path.chmod(path.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def hook_shell_wrapper_paths(
    *,
    invocation: HookCliInvocation | None = None,
) -> dict[str, Path]:
    """Resolve Cursor hook wrapper paths without writing files."""
    invocation = invocation or detect_hook_cli_invocation()
    hooks_dir = cursor_hooks_dir()
    if is_windows():
        client_name = WINDOWS_CLIENT_DEV_WRAPPER if invocation.is_dev else WINDOWS_CLIENT_WRAPPER
        daemon_name = (
            WINDOWS_DAEMON_START_DEV_WRAPPER if invocation.is_dev else WINDOWS_DAEMON_START_WRAPPER
        )
    else:
        client_name = UNIX_CLIENT_DEV_WRAPPER if invocation.is_dev else UNIX_CLIENT_WRAPPER
        daemon_name = (
            UNIX_DAEMON_START_DEV_WRAPPER if invocation.is_dev else UNIX_DAEMON_START_WRAPPER
        )
    return {
        "client": hooks_dir / client_name,
        "daemon_start": hooks_dir / daemon_name,
    }


def install_unix_hook_wrappers(
    *,
    invocation: HookCliInvocation | None = None,
    hook_env: dict[str, str] | None = None,
) -> dict[str, Path]:
    """Write Cursor hook wrapper ``.sh`` scripts and return name → path mapping."""
    invocation = invocation or detect_hook_cli_invocation()
    hooks_dir = cursor_hooks_dir()
    hooks_dir.mkdir(parents=True, exist_ok=True)

    client_inner = _inline_cyt_client_command(invocation=invocation)
    daemon_inner = _inline_cyt_daemon_start_command(invocation=invocation)
    wrapper_env = dict(hook_env or agent_hook_command_env())

    client_name = UNIX_CLIENT_DEV_WRAPPER if invocation.is_dev else UNIX_CLIENT_WRAPPER
    daemon_name = UNIX_DAEMON_START_DEV_WRAPPER if invocation.is_dev else UNIX_DAEMON_START_WRAPPER

    client_path = hooks_dir / client_name
    daemon_path = hooks_dir / daemon_name
    _write_unix_wrapper(client_path, client_inner, env=wrapper_env)
    _write_unix_wrapper(daemon_path, daemon_inner, env=wrapper_env)

    for stale_name in _UNIX_WRAPPER_NAMES:
        if stale_name in {client_name, daemon_name}:
            continue
        stale_path = hooks_dir / stale_name
        if stale_path.is_file():
            stale_path.unlink()

    return {
        "client": client_path,
        "daemon_start": daemon_path,
    }


def install_hook_shell_wrappers(
    *,
    invocation: HookCliInvocation | None = None,
    hook_env: dict[str, str] | None = None,
) -> dict[str, Path]:
    """Write platform-specific Cursor hook wrapper scripts."""
    invocation = invocation or detect_hook_cli_invocation()
    if is_windows():
        result = install_windows_hook_wrappers(invocation=invocation, hook_env=hook_env)
    else:
        result = install_unix_hook_wrappers(invocation=invocation, hook_env=hook_env)
    return result


def install_windows_hook_wrappers(
    *,
    invocation: HookCliInvocation | None = None,
    hook_env: dict[str, str] | None = None,
) -> dict[str, Path]:
    """Write Cursor hook wrapper ``.cmd`` scripts and return name → path mapping."""
    invocation = invocation or detect_hook_cli_invocation()
    hooks_dir = cursor_hooks_dir()
    hooks_dir.mkdir(parents=True, exist_ok=True)

    client_inner = _inline_cyt_client_command(invocation=invocation)
    daemon_inner = _inline_cyt_daemon_start_command(invocation=invocation)
    wrapper_env = dict(hook_env or agent_hook_command_env())

    client_name = WINDOWS_CLIENT_DEV_WRAPPER if invocation.is_dev else WINDOWS_CLIENT_WRAPPER
    daemon_name = (
        WINDOWS_DAEMON_START_DEV_WRAPPER if invocation.is_dev else WINDOWS_DAEMON_START_WRAPPER
    )

    client_path = hooks_dir / client_name
    daemon_path = hooks_dir / daemon_name
    _write_windows_wrapper(client_path, client_inner, env=wrapper_env)
    _write_windows_wrapper(daemon_path, daemon_inner, env=wrapper_env)

    for stale_name in _WINDOWS_WRAPPER_NAMES:
        if stale_name in {client_name, daemon_name}:
            continue
        stale_path = hooks_dir / stale_name
        if stale_path.is_file():
            stale_path.unlink()

    return {
        "client": client_path,
        "daemon_start": daemon_path,
    }


def remove_windows_hook_wrappers() -> list[Path]:
    removed: list[Path] = []
    hooks_dir = cursor_hooks_dir()
    for name in _WINDOWS_WRAPPER_NAMES:
        path = hooks_dir / name
        if path.is_file():
            path.unlink()
            removed.append(path)
    return removed


def remove_unix_hook_wrappers() -> list[Path]:
    removed: list[Path] = []
    hooks_dir = cursor_hooks_dir()
    for name in _UNIX_WRAPPER_NAMES:
        path = hooks_dir / name
        if path.is_file():
            path.unlink()
            removed.append(path)
    return removed


def remove_hook_shell_wrappers() -> list[Path]:
    """Remove all Cursor hook wrapper scripts for the active platform."""
    if is_windows():
        return remove_windows_hook_wrappers()
    return remove_unix_hook_wrappers()


def _windows_cmd_basename(command: str) -> str:
    """Return the final ``.cmd`` filename from a Windows hook command path."""
    return PureWindowsPath(unquote_hook_command(command)).name.casefold()


def is_windows_hook_wrapper_command(command: str) -> bool:
    normalized = unquote_hook_command(command).casefold()
    if not normalized.endswith(".cmd"):
        return False
    name = _windows_cmd_basename(normalized)
    return name in {wrapper.casefold() for wrapper in _WINDOWS_WRAPPER_NAMES}


def is_unix_hook_wrapper_command(command: str) -> bool:
    normalized = unquote_hook_command(command).casefold()
    if not normalized.endswith(".sh"):
        return False
    name = Path(normalized).name
    return name in {wrapper.casefold() for wrapper in _UNIX_WRAPPER_NAMES}


def is_hook_shell_wrapper_command(command: str) -> bool:
    return is_windows_hook_wrapper_command(command) or is_unix_hook_wrapper_command(command)


def infer_hook_wrapper_mode_from_command(command: str) -> Literal["dev", "installed"] | None:
    """Return wrapper mode inferred from a hook shell wrapper command path."""
    raw = unquote_hook_command(command)
    if raw.casefold().endswith(".cmd"):
        name = _windows_cmd_basename(raw)
    else:
        name = Path(raw).name.casefold()
    dev_names = {
        UNIX_CLIENT_DEV_WRAPPER.casefold(),
        UNIX_DAEMON_START_DEV_WRAPPER.casefold(),
        WINDOWS_CLIENT_DEV_WRAPPER.casefold(),
        WINDOWS_DAEMON_START_DEV_WRAPPER.casefold(),
    }
    prod_names = {
        UNIX_CLIENT_WRAPPER.casefold(),
        UNIX_DAEMON_START_WRAPPER.casefold(),
        WINDOWS_CLIENT_WRAPPER.casefold(),
        WINDOWS_DAEMON_START_WRAPPER.casefold(),
    }
    if name in dev_names:
        return "dev"
    if name in prod_names:
        return "installed"
    return None


def _collect_hook_wrapper_commands_from_hooks_json(hooks_path: Path) -> list[str]:
    import json as json_mod

    if not hooks_path.is_file():
        return []
    try:
        payload = json_mod.loads(hooks_path.read_text(encoding="utf-8"))
    except (OSError, json_mod.JSONDecodeError):
        return []
    hooks = payload.get("hooks")
    if not isinstance(hooks, dict):
        return []
    commands: list[str] = []
    for event_entries in hooks.values():
        if not isinstance(event_entries, list):
            continue
        for entry in event_entries:
            if not isinstance(entry, dict):
                continue
            command = entry.get("command")
            if isinstance(command, str) and is_hook_shell_wrapper_command(command):
                commands.append(command)
    return list(dict.fromkeys(commands))


def ensure_hook_wrapper_scripts_for_hooks_file(
    hooks_path: Path | None = None,
    *,
    dev_repo_root: Path | None = None,
) -> list[Path]:
    """Recreate missing hook wrapper scripts referenced by ``hooks.json``."""
    resolved_hooks_path = (hooks_path or cursor_hooks_json_path()).expanduser()
    wrapper_commands = _collect_hook_wrapper_commands_from_hooks_json(resolved_hooks_path)
    missing = [
        command
        for command in wrapper_commands
        if not Path(unquote_hook_command(command)).expanduser().is_file()
    ]
    if not missing:
        return []

    modes = {
        mode
        for command in missing
        if (mode := infer_hook_wrapper_mode_from_command(command)) is not None
    }
    if len(modes) != 1:
        return []

    resolved_mode = next(iter(modes))
    wrapper_mode: Literal["installed", "dev"] = "dev" if resolved_mode == "dev" else "installed"
    repo_root = dev_repo_root or repo_root_from_cyt_cli_script()
    if wrapper_mode == "dev" and repo_root is None:
        return []

    invocation = HookCliInvocation(
        mode=wrapper_mode,
        repo_root=repo_root if wrapper_mode == "dev" else None,
    )
    installed = install_hook_shell_wrappers(invocation=invocation)
    repaired = [
        path
        for command in missing
        if (path := Path(unquote_hook_command(command)).expanduser()).is_file()
    ]
    if not repaired:
        repaired = [installed["client"], installed["daemon_start"]]
    return repaired


def cyt_client_command(*, invocation: HookCliInvocation | None = None) -> str:
    return _inline_cyt_client_command(invocation=invocation)


def cyt_daemon_start_command(*, invocation: HookCliInvocation | None = None) -> str:
    return _inline_cyt_daemon_start_command(invocation=invocation)


def cursor_hook_client_command(
    *,
    invocation: HookCliInvocation | None = None,
    hook_env: dict[str, str] | None = None,
    install_wrappers: bool = True,
) -> str:
    """Return the command string written into Cursor ``hooks.json``."""
    invocation = invocation or detect_hook_cli_invocation()
    if use_hook_shell_wrappers(invocation=invocation):
        if install_wrappers:
            wrappers = install_hook_shell_wrappers(
                invocation=invocation,
                hook_env=hook_env,
            )
            return quote_hook_script_path(wrappers["client"])
        return quote_hook_script_path(
            hook_shell_wrapper_paths(invocation=invocation)["client"],
        )
    return _inline_cyt_client_command(invocation=invocation)


def cursor_hook_daemon_start_command(
    *,
    invocation: HookCliInvocation | None = None,
    hook_env: dict[str, str] | None = None,
    install_wrappers: bool = True,
) -> str:
    """Return the daemon start command written into Cursor ``hooks.json``."""
    invocation = invocation or detect_hook_cli_invocation()
    if use_hook_shell_wrappers(invocation=invocation):
        if install_wrappers:
            wrappers = install_hook_shell_wrappers(
                invocation=invocation,
                hook_env=hook_env,
            )
            return quote_hook_script_path(wrappers["daemon_start"])
        return quote_hook_script_path(
            hook_shell_wrapper_paths(invocation=invocation)["daemon_start"],
        )
    return _inline_cyt_daemon_start_command(invocation=invocation)


def cyt_daemon_restart_command(*, invocation: HookCliInvocation | None = None) -> str:
    invocation = invocation or detect_hook_cli_invocation()
    if invocation.is_dev and invocation.repo_root is not None:
        return build_uv_run_dev_command(
            invocation.repo_root,
            cyt_cli_script_relpath(),
            *CYT_DAEMON_RESTART_ARGS,
        )
    return build_installed_cyt_daemon_restart_command()


def build_hook_spawn_command(
    *,
    port: int,
    config_path: Path | None,
    invocation: HookCliInvocation | None = None,
) -> list[str]:
    """Build argv for spawning a hook-capable CYT proxy server."""
    invocation = invocation or detect_hook_cli_invocation()
    args_tail = [
        "proxy",
        "--port",
        str(port),
        "--quiet",
        "--no-resolve-credentials",
    ]
    if config_path is not None:
        args_tail.extend(["--config", str(config_path)])

    if invocation.is_dev and invocation.repo_root is not None:
        script_rel = cyt_cli_script_relpath()
        script = invocation.repo_root / script_rel
        # Parent is already running inside uv's venv — avoid a nested ``uv run`` (~15-20s).
        if invoked_via_cyt_cli_script():
            return [sys.executable, str(script), *args_tail]
        uv = resolve_hook_executable("uv")
        if uv == "uv":
            uv = shutil.which("uv") or ""
        if uv:
            return [
                uv,
                "run",
                "--directory",
                str(invocation.repo_root),
                script_rel,
                *args_tail,
            ]
        return [sys.executable, str(script), *args_tail]

    return [sys.executable, "-m", "cyt.proxy.cli", *args_tail]


def cyt_mcp_mcp_server_entry(
    agent: str,
    *,
    invocation: HookCliInvocation | None = None,
    transport: str = "stdio",
    http_host: str = "127.0.0.1",
    http_port: int = 8765,
    http_mcp_path: str = "/mcp",
    aggregator_config: Path | str | None = None,
    workspace_cwd: str | None = None,
) -> dict[str, Any]:
    from cyt_client.mcp_entry import build_cyt_mcp_mcp_server_entry, normalize_cyt_mcp_transport

    resolved_transport = normalize_cyt_mcp_transport(transport)
    invocation = invocation or detect_hook_cli_invocation()
    if invocation.is_dev and invocation.repo_root is not None:
        return build_cyt_mcp_mcp_server_entry(
            agent,
            transport=resolved_transport,
            dev_repo_root=invocation.repo_root,
            dev_script_rel=cyt_mcp_cli_script_relpath(),
            http_host=http_host,
            http_port=http_port,
            http_mcp_path=http_mcp_path,
            aggregator_config=aggregator_config,
            workspace_cwd=workspace_cwd,
        )
    return build_cyt_mcp_mcp_server_entry(
        agent,
        transport=resolved_transport,
        http_host=http_host,
        http_port=http_port,
        http_mcp_path=http_mcp_path,
        aggregator_config=aggregator_config,
        workspace_cwd=workspace_cwd,
    )


def is_dev_cyt_hook_command(command: str) -> bool:
    normalized = unquote_hook_command(command)
    if is_hook_shell_wrapper_command(normalized):
        lowered = normalized.casefold()
        return lowered.endswith(
            (
                WINDOWS_CLIENT_DEV_WRAPPER.casefold(),
                UNIX_CLIENT_DEV_WRAPPER.casefold(),
            ),
        ) or (
            WINDOWS_DAEMON_START_DEV_WRAPPER.casefold() in lowered
            or UNIX_DAEMON_START_DEV_WRAPPER.casefold() in lowered
        )
    return is_uv_run_dev_hook_command(normalized)
