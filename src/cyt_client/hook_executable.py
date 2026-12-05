"""Resolve hook executables for Cursor's stripped PATH (stdlib only)."""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from cyt_client.compat import is_windows

CYT_CLIENT_SCRIPT_REL = "src/cyt_client/cli.py"
CYT_CLI_APP_SCRIPT_REL = "src/cyt/cli/app.py"
CYT_PROXY_SCRIPT_REL = "src/cyt/proxy/cli.py"


def _env_dir(name: str) -> Path | None:
    """Directory named by environment variable *name*, or None when unset or blank."""
    raw = os.environ.get(name, "").strip()
    return Path(raw).expanduser() if raw else None


def _uv_tool_bin_dirs(home: Path) -> list[Path]:
    """Directories where ``uv tool install`` links executables, most specific first."""
    dirs = [_env_dir("UV_TOOL_BIN_DIR"), _env_dir("XDG_BIN_HOME")]
    data_home = _env_dir("XDG_DATA_HOME")
    if data_home is not None:
        dirs.append(data_home.parent / "bin")
    dirs.append(home / ".local" / "bin")
    return [path for path in dirs if path is not None]


def _uv_tools_dir(home: Path) -> Path | None:
    """Directory holding uv tool environments (``uv tool dir``)."""
    tool_dir = _env_dir("UV_TOOL_DIR")
    if tool_dir is not None:
        return tool_dir
    if is_windows():
        # uv keeps tools under %APPDATA% (AppData\Roaming), not %LOCALAPPDATA%, and ignores
        # XDG_DATA_HOME for the tool dir on Windows (it only uses it for the bin dir).
        app_data = _env_dir("APPDATA")
        return app_data / "uv" / "tools" if app_data is not None else None
    data_home = _env_dir("XDG_DATA_HOME")
    if data_home is not None:
        return data_home / "uv" / "tools"
    return home / ".local" / "share" / "uv" / "tools"


def _uv_tool_executable_candidates(name: str) -> tuple[Path, ...]:
    """Return stable uv-tool install locations before PATH (e.g. an activated dev venv)."""
    home = Path.home()
    windows = is_windows()
    candidates: list[Path] = []
    for bin_dir in _uv_tool_bin_dirs(home):
        if windows:
            candidates.append(bin_dir / f"{name}.exe")
        candidates.append(bin_dir / name)
    tools_dir = _uv_tools_dir(home)
    if tools_dir is not None:
        tool_env = tools_dir / "clear-your-tools"
        candidates.append(
            tool_env / "Scripts" / f"{name}.exe" if windows else tool_env / "bin" / name,
        )
    return tuple(dict.fromkeys(candidates))


def resolve_hook_executable(name: str) -> str:
    """Return an absolute path for *name* when discoverable, else the bare name.

    Symlinks are kept as they are: package managers (Homebrew, nix, mise) expose a stable
    link that points into a versioned directory, and the versioned target disappears on
    upgrade. Hook and MCP configs must store the stable link.
    """
    stripped = str(name or "").strip()
    if not stripped:
        return name
    for candidate in _uv_tool_executable_candidates(stripped):
        if candidate.is_file():
            return os.path.abspath(candidate)
    found = shutil.which(stripped)
    if found:
        return os.path.abspath(found)
    return stripped


def quote_for_cmd_exe(token: str) -> str:
    """Quote *token* for cmd.exe when it is an absolute/relative path or contains spaces."""
    if not token:
        return token
    if " " in token or "\t" in token:
        return f'"{token.replace(chr(34), chr(34) * 2)}"'
    if is_windows() and ((len(token) > 1 and token[1] == ":") or token.startswith("\\")):
        return f'"{token.replace(chr(34), chr(34) * 2)}"'
    return token


def quote_hook_script_path(path: Path | str) -> str:
    """Quote a hook wrapper script path for the shell that runs agent hook commands.

    Paths without whitespace or shell metacharacters are returned unchanged.
    """
    text = str(path)
    if is_windows():
        if any(char in text for char in " \t&()^,;="):
            return f'"{text}"'
        return text
    if shlex.quote(text) == text:
        return text
    if not any(char in text for char in '"$`\\!'):
        return f'"{text}"'
    return shlex.quote(text)


def unquote_hook_command(command: str) -> str:
    """Strip surrounding whitespace and one pair of matching quotes from *command*."""
    text = command.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in "\"'":
        return text[1:-1]
    return text.strip('"')


_CMD_SHIM_SUFFIXES = (".cmd", ".bat")
_CMD_OPERATOR_CHARS = frozenset("&|<>^")
# ``%NAME%`` (also ``%NAME:~0,5%`` / ``%NAME:a=b%``), found with overlap: ``%a%b%`` has two.
_CMD_PERCENT_VAR_RE = re.compile(r"(?=%([^%\r\n]+)%)")
# Variables cmd.exe supplies itself when they are not in the environment.
_CMD_DYNAMIC_VARS = frozenset(
    {
        "cd",
        "date",
        "time",
        "random",
        "errorlevel",
        "cmdextversion",
        "cmdcmdline",
        "highestnumanodenumber",
        "__cd__",
        "__appdir__",
    },
)


def is_cmd_shim(executable: str) -> bool:
    """Return True when *executable* is a batch file that Windows runs through cmd.exe."""
    return is_windows() and executable.strip().strip('"').casefold().endswith(_CMD_SHIM_SUFFIXES)


def _expands_cmd_variable(arg: str, env: Mapping[str, str]) -> bool:
    """Return True when cmd.exe would substitute a ``%NAME%`` reference in *arg*.

    cmd expands these inside and outside quotes. At the command line an undefined name is
    left as it is, so percent-encoded text such as ``a%20b%2F`` only counts when the name
    between the percent signs is defined in *env* (the shim's environment) or dynamic.
    """
    if "%" not in arg:
        return False
    defined = {name.casefold() for name in env} | _CMD_DYNAMIC_VARS
    for match in _CMD_PERCENT_VAR_RE.finditer(arg):
        name = match.group(1).split(":", 1)[0].casefold()
        if name in defined:
            return True
    return False


def cmd_shim_unsafe_args(
    executable: str,
    args: Sequence[str],
    *,
    env: Mapping[str, str] | None = None,
) -> list[str]:
    """Return the *args* that cmd.exe would misread when *executable* is a ``.cmd`` shim.

    ``subprocess`` quotes arguments for the C runtime, not for cmd.exe: an operator character
    (``& | < > ^``) that lands outside cmd's quote state splits or rewrites the command line,
    a line break ends it, and a ``%NAME%`` reference is replaced by the variable's value
    (inside quotes too). Other executables are started directly and are not affected.
    Pass the *env* the shim will run with (default: ``os.environ``).
    """
    if not is_cmd_shim(executable):
        return []
    shim_env = os.environ if env is None else env
    unsafe: list[str] = []
    in_quotes = False
    for arg in args:
        bad = "\r" in arg or "\n" in arg or _expands_cmd_variable(arg, shim_env)
        for char in subprocess.list2cmdline([arg]):
            if char == '"':
                in_quotes = not in_quotes
            elif not in_quotes and char in _CMD_OPERATOR_CHARS:
                bad = True
        if bad:
            unsafe.append(arg)
    return unsafe


def reject_cmd_shim_unsafe_args(
    executable: str,
    args: Sequence[str],
    *,
    label: str,
    env: Mapping[str, str] | None = None,
) -> None:
    """Exit with a clear message when *args* cannot be passed safely to a ``.cmd`` shim."""
    unsafe = cmd_shim_unsafe_args(executable, args, env=env)
    if not unsafe:
        return
    shown = ", ".join(repr(arg) for arg in unsafe)
    raise SystemExit(
        f"{label} resolves to a batch file ({executable}), which Windows runs through cmd.exe. "
        f"These arguments contain characters cmd.exe would interpret (& | < > ^, %NAME% "
        f"or a line break): {shown}. Install the native {label} executable or remove those characters.",
    )


def find_executable_in_dirs(name: str, directories: Sequence[Path]) -> str | None:
    """Find *name* in *directories*, honouring ``PATHEXT`` (``.exe``/``.cmd``) on Windows."""
    existing = [str(directory) for directory in directories if directory.is_dir()]
    if not existing:
        return None
    return shutil.which(name, path=os.pathsep.join(existing))


def build_uv_run_dev_command(repo_root: Path, script_rel: str, *args: str) -> str:
    """Build a dev ``uv run --directory …`` hook command with an absolute ``uv`` path on Windows."""
    uv = quote_for_cmd_exe(resolve_hook_executable("uv"))
    if is_windows():
        directory = str(repo_root).replace('"', '""')
        tail = subprocess.list2cmdline([script_rel, *args])
        return f'{uv} run --directory "{directory}" {tail}'
    parts = [uv, "run", "--directory", str(repo_root), script_rel, *args]
    return shlex.join(parts)


def build_installed_cyt_client_command() -> str:
    return quote_for_cmd_exe(resolve_hook_executable("cyt-client"))


def build_installed_cyt_daemon_start_command(*, unattended: bool = True) -> str:
    cyt = quote_for_cmd_exe(resolve_hook_executable("cyt"))
    tail = "hook daemon start --unattended" if unattended else "hook daemon start"
    return f"{cyt} {tail}"


def build_installed_cyt_daemon_restart_command() -> str:
    cyt = quote_for_cmd_exe(resolve_hook_executable("cyt"))
    return f"{cyt} hook daemon restart"


def repo_root_from_uv_run_hook_command(command: str) -> Path | None:
    """Parse ``--directory`` from a ``uv run`` hook command (bare or absolute ``uv`` path)."""
    quoted = re.search(r'run --directory "((?:[^"]|"")*)"', command)
    if quoted:
        return Path(quoted.group(1).replace('""', '"'))
    try:
        parts = shlex.split(command, posix=(sys.platform != "win32"))
    except ValueError:
        return None
    for index, part in enumerate(parts):
        if part == "run" and index + 2 < len(parts) and parts[index + 1] == "--directory":
            return Path(parts[index + 2])
    return None


def is_uv_hook_command(command: object) -> bool:
    """Return True when *command* names ``uv`` (bare or absolute path)."""
    if not isinstance(command, str) or not command.strip():
        return False
    name = Path(command.strip().strip('"')).name.casefold()
    return name in {"uv", "uv.exe"}


def is_uv_run_dev_hook_command(command: str) -> bool:
    """Return True when *command* is a repo-local ``uv run --directory …`` CYT hook."""
    normalized = command.strip()
    if " run --directory " not in normalized:
        return False
    if CYT_CLIENT_SCRIPT_REL in normalized or "cyt_client/cli.py" in normalized:
        return True
    cyt_dev_scripts = (
        CYT_CLI_APP_SCRIPT_REL,
        CYT_PROXY_SCRIPT_REL,
        "cyt/cli/app.py",
        "cyt/proxy/cli.py",
    )
    if any(marker in normalized for marker in cyt_dev_scripts) and (
        " hook daemon start" in normalized or " hook daemon restart" in normalized
    ):
        return True
    return False
