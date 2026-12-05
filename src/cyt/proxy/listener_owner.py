"""Who owns the process listening on a loopback port?

``/health`` is easy to imitate: on a shared machine another user can bind the well-known proxy
port first and answer ``{"name": "cyt"}``. Before an existing listener is reused (and handed
the agent's credentials and prompts), check that it runs as the current OS user.

The answer is three-valued: ``True`` (ours), ``False`` (somebody else's) and ``None`` when the
platform gives no answer (tool missing, process gone); callers treat ``None`` as "no objection".
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from cyt.platform.compat import is_windows
from cyt.platform.process import find_listen_pids
from cyt_client.listener_owner import (
    OWNER_CHECK_ENV,
    _accepts_connections,
    _current_uid,
    _ps_process_uid,
    _windows_process_user_sid,
    owner_check_disabled,
)

__all__ = ["OWNER_CHECK_ENV", "listener_owned_by_current_user"]

# The stdlib-only helpers (process owner lookups) live in ``cyt_client.listener_owner`` so the
# hook client can run the same check without importing ``cyt``.

_LOCAL_HOST = "127.0.0.1"
_PROC_NET_TCP_FILES = (Path("/proc/net/tcp"), Path("/proc/net/tcp6"))
_TCP_LISTEN_STATE = "0A"
# /proc/net/tcp prints IPv4 addresses as little-endian hex.
_IPV4_LOCAL_BINDS = frozenset({"0100007F", "00000000"})
_UID_FIELD = 7


def listener_owned_by_current_user(port: int) -> bool | None:
    """Whether the listener on ``127.0.0.1:port`` runs as the current OS user."""
    if owner_check_disabled():
        return None
    if is_windows():
        return _windows_listener_owned(port)
    return _posix_listener_owned(port)


# --- POSIX -----------------------------------------------------------------------------------


def _proc_listener_uids(port: int) -> set[int] | None:
    """UIDs of sockets listening on *port* per ``/proc/net/tcp*`` (Linux); None if unreadable."""
    port_hex = f"{port:04X}"
    uids: set[int] = set()
    readable = False
    for path in _PROC_NET_TCP_FILES:
        try:
            lines = path.read_text(encoding="ascii", errors="replace").splitlines()[1:]
        except OSError:
            continue
        readable = True
        for line in lines:
            fields = line.split()
            if len(fields) <= _UID_FIELD or fields[3] != _TCP_LISTEN_STATE:
                continue
            address, _, local_port = fields[1].rpartition(":")
            if local_port.upper() != port_hex:
                continue
            if len(address) == 8 and address.upper() not in _IPV4_LOCAL_BINDS:
                continue
            if fields[_UID_FIELD].isdigit():
                uids.add(int(fields[_UID_FIELD]))
    return uids if readable else None


def _lsof_listen_pids(port: int) -> list[int]:
    """PIDs with a TCP socket in LISTEN state on *port*, as far as ``lsof`` lets us see.

    Only the LISTEN form is used: a looser ``lsof -i :port`` also lists our own processes that
    are merely *connected* to the port (an agent talking to a foreign listener), which would
    make that listener look like ours.
    """
    try:
        result = subprocess.run(
            ["lsof", "-nP", f"-iTCP:{port}", "-sTCP:LISTEN", "-t"],
            capture_output=True,
            text=True,
            check=False,
        )
    except OSError:
        return []
    pids = [int(line) for line in result.stdout.split() if line.strip().isdigit()]
    return list(dict.fromkeys(pids))


def _posix_listener_owned(port: int) -> bool | None:
    uid = _current_uid()
    if uid is None:
        return None
    proc_uids = _proc_listener_uids(port)
    if proc_uids:
        return proc_uids == {uid}
    if proc_uids is not None:
        return None  # Linux, and nothing listens there.
    # macOS / BSD: an unprivileged lsof lists only the caller's own sockets.
    if shutil.which("lsof") is None:
        return None
    pids = _lsof_listen_pids(port)
    if not pids:
        # Something answers on the port but it is not visible to us: another user's process.
        return False if _accepts_connections(port) else None
    owners = {_ps_process_uid(pid) for pid in pids}
    if owners == {uid}:
        return True
    return None if None in owners and owners <= {uid, None} else False


# --- Windows ---------------------------------------------------------------------------------


def _windows_pid_owned(pid: int, current_sid: str) -> bool | None:
    try:
        sid = _windows_process_user_sid(pid)
    except PermissionError:
        return False
    return None if sid is None else sid == current_sid


def _windows_listener_owned(port: int) -> bool | None:
    pids = find_listen_pids(port)
    if not pids:
        return None
    try:
        current_sid = _windows_process_user_sid(None)
    except PermissionError:
        return None
    if current_sid is None:
        return None
    verdicts = {_windows_pid_owned(pid, current_sid) for pid in pids}
    if False in verdicts:
        return False
    return True if verdicts == {True} else None
