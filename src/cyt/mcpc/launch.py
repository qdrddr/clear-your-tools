"""Resolve and launch the ``mcpc`` executable on Windows and POSIX.

``npm install -g`` creates ``mcpc.cmd`` on Windows.  ``CreateProcess`` only appends
``.exe`` to a bare name, and it runs a ``.cmd`` through ``cmd.exe``, which re-parses the
argument text (``&``, ``|``, ``%VAR%`` ...).  So the shim is resolved to ``node`` plus its
script and started without ``cmd.exe``; when that is not possible the arguments are
checked against a strict allowlist first.
"""

from __future__ import annotations

import functools
import logging
import os
import re
import shutil
import signal
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from cyt.platform.compat import is_windows

logger = logging.getLogger(__name__)

_DEFAULT_EXECUTABLE = "mcpc"
_CMD_SHIM_SUFFIXES = (".cmd", ".bat")
# npm (cmd-shim) writes "%dp0%\node_modules\...\cli.js"; older npm and pnpm use "%~dp0\...".
_SHIM_SCRIPT_RE = re.compile(r'"%(?:~dp0|dp0%)\\?([^"%]+?\.(?:cjs|mjs|js))"', re.IGNORECASE)
_SHIM_NODE_PREFIXES = ('"%_prog%"', "node", 'node.exe"')
# Characters cmd.exe passes through unchanged, quoted or not.
_CMD_SAFE_ARG_RE = re.compile(r"[A-Za-z0-9 @._:/\\=+,~#?-]*")
_KILL_DRAIN_SECONDS = 5.0
_TASKKILL_TIMEOUT_SECONDS = 10.0

EXIT_TIMEOUT = 124
EXIT_CANNOT_EXECUTE = 126
EXIT_NOT_FOUND = 127
EXIT_UNSAFE_ARGUMENT = 2


@dataclass(frozen=True)
class McpcLaunch:
    """Command prefix for one ``mcpc`` invocation."""

    argv: tuple[str, ...]
    via_cmd_shim: bool = False


def normalize_mcpc_executable(executable: str | None) -> str:
    """Return the configured executable with ``~`` expanded (default ``mcpc``)."""
    text = str(executable or "").strip() or _DEFAULT_EXECUTABLE
    return os.path.expanduser(text) if text.startswith("~") else text


def resolve_mcpc_executable(executable: str | None) -> str | None:
    """Return the absolute path of the mcpc executable (PATH and PATHEXT aware)."""
    return shutil.which(normalize_mcpc_executable(executable))


def _shim_script_path(shim: Path, text: str) -> Path | None:
    for line in text.splitlines():
        match = _SHIM_SCRIPT_RE.search(line)
        if match is None:
            continue
        # Only a plain ``node <script> %*`` line is safe to replay without the shim.
        prefix = line[: match.start()].rstrip().lower()
        if not prefix.endswith(_SHIM_NODE_PREFIXES):
            return None
        script = (shim.parent / match.group(1).replace("\\", "/")).resolve()
        return script if script.is_file() else None
    return None


@functools.lru_cache(maxsize=16)
def _node_command_for_shim(shim_path: str, _mtime_ns: int) -> tuple[str, ...] | None:
    shim = Path(shim_path)
    try:
        text = shim.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    script = _shim_script_path(shim, text)
    if script is None:
        return None
    local_node = shim.parent / "node.exe"
    node = str(local_node) if local_node.is_file() else shutil.which("node")
    if not node:
        return None
    return (node, str(script))


def clear_mcpc_launch_cache() -> None:
    _node_command_for_shim.cache_clear()


def resolve_mcpc_launch(executable: str | None) -> McpcLaunch | None:
    """Return how to start mcpc, or ``None`` when the executable is not found."""
    resolved = resolve_mcpc_executable(executable)
    if resolved is None:
        return None
    if not (is_windows() and resolved.lower().endswith(_CMD_SHIM_SUFFIXES)):
        return McpcLaunch(argv=(resolved,))
    try:
        mtime_ns = os.stat(resolved).st_mtime_ns
    except OSError:
        mtime_ns = 0
    node_command = _node_command_for_shim(resolved, mtime_ns)
    if node_command is not None:
        return McpcLaunch(argv=node_command)
    return McpcLaunch(argv=(resolved,), via_cmd_shim=True)


def unsafe_cmd_shim_args(args: Sequence[str]) -> list[str]:
    """Return the arguments that must not be passed through a ``cmd.exe`` batch shim."""
    return [arg for arg in args if _CMD_SAFE_ARG_RE.fullmatch(arg) is None]


def _kill_process_tree(proc: subprocess.Popen[str], *, via_cmd_shim: bool) -> None:
    if is_windows():
        if via_cmd_shim:
            # The direct child is cmd.exe; node.exe is a grandchild holding the pipes.
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(proc.pid)],
                    capture_output=True,
                    check=False,
                    timeout=_TASKKILL_TIMEOUT_SECONDS,
                )
            except (OSError, subprocess.SubprocessError):
                logger.debug("taskkill failed for mcpc pid=%d", proc.pid)
    else:
        killpg: Callable[[int, int], None] | None = getattr(os, "killpg", None)
        sigkill: int | None = getattr(signal, "SIGKILL", None)
        if killpg is not None and sigkill is not None:
            try:
                killpg(proc.pid, sigkill)
            except OSError:
                logger.debug("killpg failed for mcpc pid=%d", proc.pid)
    try:
        proc.kill()
    except OSError:
        logger.debug("kill failed for mcpc pid=%d", proc.pid)


def _kill_and_drain(proc: subprocess.Popen[str], *, via_cmd_shim: bool) -> tuple[str, str]:
    """Kill the process (tree) and collect output without waiting forever on the pipes."""
    _kill_process_tree(proc, via_cmd_shim=via_cmd_shim)
    try:
        stdout, stderr = proc.communicate(timeout=_KILL_DRAIN_SECONDS)
    except subprocess.TimeoutExpired:
        # A surviving descendant still holds the pipes: give up on the output.
        return "", ""
    except (OSError, ValueError):
        return "", ""
    return stdout or "", stderr or ""


def run_launch(
    launch: McpcLaunch,
    args: Sequence[str],
    *,
    timeout: float,
    cwd: str | None = None,
) -> tuple[int, str, str]:
    """Run mcpc and return ``(exit_code, stdout, stderr)``; output is decoded as UTF-8."""
    cmd = [*launch.argv, *args]
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            encoding="utf-8",
            errors="replace",
            cwd=cwd,
            # POSIX: own session so a timed-out wrapper script and its children die
            # together (the flag is ignored on Windows).
            start_new_session=not is_windows(),
        )
    except FileNotFoundError:
        return EXIT_NOT_FOUND, "", f"executable not found: {cmd[0]}"
    except OSError as exc:
        return EXIT_CANNOT_EXECUTE, "", f"cannot execute {cmd[0]}: {exc}"
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        stdout, stderr = _kill_and_drain(proc, via_cmd_shim=launch.via_cmd_shim)
        return EXIT_TIMEOUT, stdout, stderr or "timeout"
    except BaseException:
        _kill_and_drain(proc, via_cmd_shim=launch.via_cmd_shim)
        raise
    return proc.returncode, stdout or "", stderr or ""
