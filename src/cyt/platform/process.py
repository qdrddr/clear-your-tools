"""Cross-platform process and port discovery (stdlib only)."""

from __future__ import annotations

import ctypes
import os
import re
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from datetime import datetime

from cyt.platform.compat import is_windows

__all__ = [
    "find_listen_pid",
    "list_process_command_lines",
    "pid_alive",
    "process_command_line",
    "process_start_time",
    "subprocess",
    "terminate_process",
]

_LOCAL_HOST = "127.0.0.1"


_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_SYNCHRONIZE = 0x00100000
_ERROR_ACCESS_DENIED = 5
_WAIT_OBJECT_0 = 0
_WAIT_TIMEOUT = 0x102
_STILL_ACTIVE = 259


def pid_alive(pid: int) -> bool:
    """Return True when a process with *pid* exists (never signals or kills it)."""
    if pid <= 0:
        return False
    if is_windows():
        # ``os.kill(pid, 0)`` is CTRL_C_EVENT on Windows, not a liveness probe.
        return _pid_alive_windows(pid)
    try:
        os.kill(pid, 0)
    except PermissionError:
        # The process exists but belongs to another user.
        return True
    except OSError:
        return False
    return True


def _windows_kernel32() -> tuple[ctypes.CDLL, Callable[[], int]] | None:
    """Return ``(kernel32, get_last_error)``, or ``None`` when ctypes has no Win32 API."""
    win_dll: Callable[..., ctypes.CDLL] | None = getattr(ctypes, "WinDLL", None)
    get_last_error: Callable[[], int] | None = getattr(ctypes, "get_last_error", None)
    if win_dll is None or get_last_error is None:
        return None
    kernel32 = win_dll("kernel32", use_last_error=True)
    # HANDLE is pointer-sized: declare it explicitly (matters on x64 and ARM64).
    kernel32.OpenProcess.argtypes = [ctypes.c_ulong, ctypes.c_int, ctypes.c_ulong]
    kernel32.OpenProcess.restype = ctypes.c_void_p
    kernel32.WaitForSingleObject.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    kernel32.WaitForSingleObject.restype = ctypes.c_ulong
    kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
    kernel32.GetExitCodeProcess.restype = ctypes.c_int
    kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
    kernel32.CloseHandle.restype = ctypes.c_int
    return kernel32, get_last_error


def _pid_alive_windows(pid: int) -> bool:
    api = _windows_kernel32()
    if api is None:
        return False
    kernel32, get_last_error = api
    handle = kernel32.OpenProcess(
        _PROCESS_QUERY_LIMITED_INFORMATION | _SYNCHRONIZE,
        0,
        pid,
    )
    if not handle:
        # Access denied means the process exists (e.g. a protected or elevated one).
        return get_last_error() == _ERROR_ACCESS_DENIED
    try:
        # A process object outlives its process while any handle to it stays open,
        # so opening it is not enough: ask whether it has exited.
        waited = kernel32.WaitForSingleObject(handle, 0)
        if waited == _WAIT_TIMEOUT:
            return True
        if waited == _WAIT_OBJECT_0:
            return False
        exit_code = ctypes.c_ulong(0)
        if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
            return False
        return exit_code.value == _STILL_ACTIVE
    finally:
        kernel32.CloseHandle(handle)


def find_listen_pids(port: int, *, host: str = _LOCAL_HOST) -> list[int]:
    """Return PIDs listening on *host*:*port*."""
    if is_windows():
        return _find_listen_pids_windows(port, host=host)
    pid = _find_listen_pid_unix(port)
    return [pid] if pid is not None else []


def find_listen_pid(port: int, *, host: str = _LOCAL_HOST) -> int | None:
    """Return PID listening on *host*:*port*, or ``None``."""
    pids = find_listen_pids(port, host=host)
    return pids[0] if pids else None


def process_start_time(pid: int) -> datetime | None:
    """Return the process start time for *pid*, or ``None`` when unavailable."""
    if is_windows():
        return _process_start_time_windows(pid)
    return _process_start_time_unix(pid)


def process_command_line(pid: int) -> str | None:
    """Return the command line for *pid*, or ``None`` when unavailable."""
    if is_windows():
        return _process_command_line_windows(pid)
    return _process_command_line_unix(pid)


def list_process_command_lines() -> list[tuple[int, str]]:
    """Return ``(pid, command_line)`` pairs for running processes."""
    if is_windows():
        return _list_process_command_lines_windows()
    return _list_process_command_lines_unix()


def terminate_process(pid: int, *, grace_seconds: float = 5.0) -> None:
    """Terminate *pid*, escalating when it does not exit gracefully."""
    if is_windows():
        _terminate_process_windows(pid, grace_seconds=grace_seconds)
        return
    _terminate_process_unix(pid, grace_seconds=grace_seconds)


def _find_listen_pid_unix(port: int) -> int | None:
    commands = (
        ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
        ["lsof", "-t", "-i", f":{port}"],
    )
    for cmd in commands:
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, check=False)
        except OSError:
            continue
        if result.returncode != 0:
            continue
        for line in result.stdout.strip().splitlines():
            candidate = line.strip()
            if candidate.isdigit():
                return int(candidate)
    return None


_WINDOWS_WILDCARD_HOSTS = frozenset({"0.0.0.0", "*", "::", "[::]"})
# ``netstat`` prints this remote address for listening sockets in every display language;
# the state column ("LISTENING", "ABHÖREN", "ÉCOUTE", ...) is localized and cannot be matched.
_NETSTAT_LISTEN_REMOTE_ADDRS = frozenset({"0.0.0.0:0", "[::]:0", "*:*"})


def _windows_listen_addr_matches(host_lower: str, addr_lower: str, port_token: str) -> bool:
    addr_host, sep, addr_port = addr_lower.rpartition(":")
    if not sep or f":{addr_port}" != port_token:
        return False
    if host_lower in _WINDOWS_WILDCARD_HOSTS:
        return True
    if addr_host in (host_lower, f"[{host_lower}]"):
        return True
    host_is_ipv6 = ":" in host_lower
    if addr_host == "0.0.0.0":
        # An IPv4 wildcard listener serves every IPv4 address, loopback included.
        return not host_is_ipv6
    if addr_host == "[::]":
        return host_is_ipv6 or host_lower == "localhost"
    if addr_host in ("127.0.0.1", "[::1]"):
        return host_lower == "localhost"
    return False


def _netstat_listen_row(line: str) -> tuple[str, int] | None:
    """Return ``(local_addr, pid)`` for a listening TCP row of ``netstat -ano``."""
    parts = line.split()
    if len(parts) < 5 or parts[0].upper() != "TCP":
        return None
    if parts[2] not in _NETSTAT_LISTEN_REMOTE_ADDRS:
        return None
    pid_str = parts[-1]
    if not pid_str.isdigit():
        return None
    return parts[1], int(pid_str)


def _find_listen_pids_windows(port: int, *, host: str = _LOCAL_HOST) -> list[int]:
    try:
        result = subprocess.run(
            ["netstat", "-ano", "-p", "tcp"],
            capture_output=True,
            text=True,
            errors="replace",
            check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []

    host_lower = host.casefold()
    port_token = f":{port}"
    pids: list[int] = []
    for line in result.stdout.splitlines():
        row = _netstat_listen_row(line)
        if row is None:
            continue
        local_addr, pid = row
        if not _windows_listen_addr_matches(host_lower, local_addr.casefold(), port_token):
            continue
        pids.append(pid)
    return list(dict.fromkeys(pids))


def _find_listen_pid_windows(port: int, *, host: str = _LOCAL_HOST) -> int | None:
    pids = _find_listen_pids_windows(port, host=host)
    return pids[0] if pids else None


def _process_start_time_unix(pid: int) -> datetime | None:
    cmd = ["ps", "-p", str(pid), "-o", "lstart="]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    text = result.stdout.strip()
    if not text:
        return None
    try:
        started = datetime.strptime(text, "%a %b %d %H:%M:%S %Y")
    except ValueError:
        return None
    # ``lstart`` is local wall time: resolve the UTC offset for that date (DST), not today's.
    return started.astimezone()


def _process_start_time_windows(pid: int) -> datetime | None:
    ps_cmd = (
        f'(Get-CimInstance Win32_Process -Filter "ProcessId={pid}").CreationDate'
        ".ToUniversalTime().ToString('o')"
    )
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    text = result.stdout.strip()
    if not text:
        return None
    try:
        return datetime.fromisoformat(text)
    except ValueError:
        return None


def _process_command_line_unix(pid: int) -> str | None:
    if sys.platform == "darwin":
        cmd = ["ps", "-p", str(pid), "-o", "command="]
    else:
        cmd = ["ps", "-p", str(pid), "-o", "args="]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError:
        return None
    if result.returncode != 0:
        return None
    text = result.stdout.strip()
    return text or None


def _process_command_line_windows(pid: int) -> str | None:
    ps_cmd = f'(Get-CimInstance Win32_Process -Filter "ProcessId={pid}").CommandLine'
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        result = None
    if result is not None and result.returncode == 0:
        text = result.stdout.strip()
        if text:
            return text

    try:
        result = subprocess.run(
            [
                "wmic",
                "process",
                "where",
                f"ProcessId={pid}",
                "get",
                "CommandLine",
                "/format:list",
            ],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return None
    if result.returncode == 0:
        for line in result.stdout.splitlines():
            if line.startswith("CommandLine="):
                return line.removeprefix("CommandLine=").strip() or None
    return None


def _list_process_command_lines_unix() -> list[tuple[int, str]]:
    if sys.platform == "darwin":
        cmd = ["ps", "-ax", "-o", "pid=,command="]
    else:
        cmd = ["ps", "-ax", "-o", "pid=,args="]
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, check=False)
    except OSError:
        return []
    if result.returncode != 0:
        return []
    pairs: list[tuple[int, str]] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        pid_str, command = parts
        if pid_str.isdigit():
            pairs.append((int(pid_str), command))
    return pairs


def _parse_powershell_process_csv(stdout: str) -> list[tuple[int, str]]:
    pairs: list[tuple[int, str]] = []
    for line in stdout.splitlines()[1:]:
        parts = line.split(",", 2)
        if len(parts) < 3:
            continue
        pid_str = parts[1].strip('"')
        command = parts[2].strip('"')
        if pid_str.isdigit():
            pairs.append((int(pid_str), command))
    return pairs


def _parse_wmic_process_csv(stdout: str) -> list[tuple[int, str]]:
    pairs: list[tuple[int, str]] = []
    for line in stdout.splitlines():
        if not line.strip() or line.startswith("Node,"):
            continue
        match = re.search(r',"?(.*?)"?,(\d+)\s*$', line)
        if match is None:
            continue
        command, pid_str = match.group(1), match.group(2)
        if pid_str.isdigit():
            pairs.append((int(pid_str), command))
    return pairs


def _list_process_command_lines_windows() -> list[tuple[int, str]]:
    ps_cmd = "Get-CimInstance Win32_Process | Select-Object ProcessId,CommandLine | ConvertTo-Csv -NoTypeInformation"
    try:
        result = subprocess.run(
            ["powershell", "-NoProfile", "-Command", ps_cmd],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        result = None
    if result is not None and result.returncode == 0:
        pairs = _parse_powershell_process_csv(result.stdout)
        if pairs:
            return pairs

    try:
        result = subprocess.run(
            ["wmic", "process", "get", "ProcessId,CommandLine", "/format:csv"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    if result.returncode != 0:
        return []
    return _parse_wmic_process_csv(result.stdout)


def _terminate_process_unix(pid: int, *, grace_seconds: float) -> None:
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(0.1)
    if hasattr(signal, "SIGKILL"):
        try:
            os.kill(pid, signal.SIGKILL)
        except ProcessLookupError:
            return


def _terminate_process_windows(pid: int, *, grace_seconds: float) -> None:
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return
    deadline = time.monotonic() + grace_seconds
    while time.monotonic() < deadline:
        if not pid_alive(pid):
            return
        time.sleep(0.1)
    try:
        subprocess.run(
            ["taskkill", "/PID", str(pid), "/T", "/F"],
            capture_output=True,
            check=False,
        )
    except OSError:
        return
