"""Cross-platform hook daemon process handling: detach, identity checks, loopback HTTP, bootstrap."""

from __future__ import annotations

import http.server
import json
import os
import subprocess
import sys
import threading
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import cyt.proxy.cli  # noqa: F401 — preload runtime imports used by the daemon module
from cyt.cli import bootstrap
from cyt.hook import daemon as hook_daemon
from cyt_client import transport
from cyt_client.port import fetch_cyt_health

_REAL_SPAWN_HOOK_SERVER = hook_daemon._spawn_hook_server


@pytest.fixture
def pidfile_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    path = tmp_path / "pid.json"
    monkeypatch.setattr("cyt.runtime_registry.PID_REGISTRY", path)
    monkeypatch.setattr("cyt.runtime_registry.HOOK_DAEMON_REGISTRY", path)
    monkeypatch.setattr("cyt.runtime_registry.PROXY_REGISTRY", path)
    monkeypatch.setattr("cyt.runtime_registry.HOOK_DAEMON_PIDFILE", path)
    monkeypatch.setattr("cyt.runtime_registry.LEGACY_HOOK_DAEMON_REGISTRY", tmp_path / "h.json")
    monkeypatch.setattr("cyt.runtime_registry.LEGACY_PROXY_REGISTRY", tmp_path / "p.json")
    return path


# --- F123: detached spawn -------------------------------------------------------------


def test_spawn_kwargs_posix_start_new_session(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_daemon, "is_windows", lambda: False)
    assert hook_daemon._hook_daemon_spawn_kwargs() == {"start_new_session": True}


def test_spawn_kwargs_windows_new_process_group(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_daemon, "is_windows", lambda: True)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0x200, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NO_WINDOW", 0x08000000, raising=False)
    kwargs = hook_daemon._hook_daemon_spawn_kwargs()
    assert "start_new_session" not in kwargs
    assert kwargs["creationflags"] == 0x200 | 0x08000000


@pytest.mark.parametrize("windows", [True, False])
def test_spawn_hook_server_never_inherits_stdin(
    monkeypatch: pytest.MonkeyPatch,
    windows: bool,
) -> None:
    monkeypatch.setattr(hook_daemon, "is_windows", lambda: windows)
    monkeypatch.setattr(hook_daemon, "_spawn_hook_server", _REAL_SPAWN_HOOK_SERVER)
    popen = MagicMock()
    with (
        patch("cyt.hook.cli_invocation.build_hook_spawn_command", return_value=["cyt"]),
        patch("cyt.hook.cli_invocation.detect_hook_cli_invocation", return_value=None),
        patch("cyt.hook.daemon.subprocess.Popen", popen),
    ):
        hook_daemon._spawn_hook_server(port=8834, config_path=None, verbose=False)
    kwargs = popen.call_args.kwargs
    assert kwargs["stdin"] is subprocess.DEVNULL
    assert ("start_new_session" in kwargs) is (not windows)


# --- F46: never kill a foreign listener -----------------------------------------------


def _patch_port(
    monkeypatch: pytest.MonkeyPatch,
    *,
    listeners: list[int],
    cyt_pids: set[int],
) -> list[int]:
    killed: list[int] = []
    alive = set(listeners)
    monkeypatch.setattr(hook_daemon, "is_port_in_use", lambda _port: bool(alive))
    monkeypatch.setattr(hook_daemon, "_find_listen_pids", lambda _port: sorted(alive))
    monkeypatch.setattr(hook_daemon, "_port_serves_cyt", lambda _port: False)
    monkeypatch.setattr(hook_daemon, "_listener_is_cyt", lambda _port, pid: pid in cyt_pids)
    monkeypatch.setattr(hook_daemon, "STARTUP_POLL_SECONDS", 0.0)

    def fake_terminate(pid: int) -> bool:
        killed.append(pid)
        alive.discard(pid)
        return True

    monkeypatch.setattr(hook_daemon, "_fast_terminate_pid", fake_terminate)
    return killed


def test_fast_kill_leaves_non_cyt_listener_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = _patch_port(monkeypatch, listeners=[4242], cyt_pids=set())
    assert hook_daemon._fast_kill_port_listeners(8834, verbose=False) is False
    assert killed == []


def test_fast_kill_stops_cyt_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = _patch_port(monkeypatch, listeners=[4242], cyt_pids={4242})
    assert hook_daemon._fast_kill_port_listeners(8834, verbose=False) is True
    assert killed == [4242]


def test_stop_hook_port_does_not_kill_foreign_app(monkeypatch: pytest.MonkeyPatch) -> None:
    killed = _patch_port(monkeypatch, listeners=[4242], cyt_pids=set())
    monkeypatch.setattr(hook_daemon, "hook_port_is_live", lambda _port: False)
    assert hook_daemon._stop_hook_port(8834, verbose=False) is False
    assert killed == []


def test_forced_stop_requires_identity_when_health_unverified(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hook_daemon, "is_port_in_use", lambda _port: True)
    monkeypatch.setattr(hook_daemon, "hook_port_is_live", lambda _port: False)
    monkeypatch.setattr(hook_daemon, "_find_listen_pid", lambda _port: 4242)
    monkeypatch.setattr(hook_daemon, "_process_matches_cyt_proxy", lambda _pid: False)
    terminate = MagicMock(return_value=True)
    monkeypatch.setattr(hook_daemon, "_terminate_pid", terminate)
    assert hook_daemon._stop_hook_server_on_port(8834, verbose=False, force=True) is False
    terminate.assert_not_called()


# --- F47: PID reuse -------------------------------------------------------------------


def _entry(started_at: datetime) -> dict[str, Any]:
    return {"pid": 4242, "port": 8834, "started_at": started_at.isoformat()}


def test_pid_predates_entry_accepts_original_process(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "cyt.platform.process.process_start_time",
        lambda _pid: recorded - timedelta(seconds=1),
    )
    assert hook_daemon._pid_predates_entry(_entry(recorded), 4242) is True


def test_pid_predates_entry_rejects_reused_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    recorded = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(
        "cyt.platform.process.process_start_time",
        lambda _pid: recorded + timedelta(hours=3),
    )
    assert hook_daemon._pid_predates_entry(_entry(recorded), 4242) is False


@pytest.mark.parametrize("started_at", [None, "", "not a date"])
def test_pid_predates_entry_without_valid_timestamp(started_at: str | None) -> None:
    assert hook_daemon._pid_predates_entry({"started_at": started_at}, 4242) is False


def test_stop_registry_entry_skips_reused_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_daemon, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(hook_daemon, "_process_matches_cyt_proxy", lambda _pid: False)
    monkeypatch.setattr(hook_daemon, "_pid_predates_entry", lambda _entry, _pid: False)
    monkeypatch.setattr(hook_daemon, "_fast_kill_port_listeners", lambda *_a, **_k: False)
    monkeypatch.setattr(hook_daemon, "is_port_in_use", lambda _port: True)
    terminate = MagicMock(return_value=True)
    monkeypatch.setattr(hook_daemon, "_fast_terminate_pid", terminate)
    entry = {"pid": 4242, "port": 8834, "started_at": "2026-01-01T00:00:00+00:00"}
    assert hook_daemon._stop_registry_entry(entry, verbose=False, label="t") is False
    terminate.assert_not_called()


def test_stop_registry_entry_stops_verified_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_daemon, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(hook_daemon, "_process_matches_cyt_proxy", lambda _pid: True)
    monkeypatch.setattr(hook_daemon, "_fast_kill_port_listeners", lambda *_a, **_k: False)
    monkeypatch.setattr(hook_daemon, "is_port_in_use", lambda _port: False)
    terminate = MagicMock(return_value=True)
    monkeypatch.setattr(hook_daemon, "_fast_terminate_pid", terminate)
    entry = {"pid": 4242, "port": 8834}
    assert hook_daemon._stop_registry_entry(entry, verbose=False, label="t") is True
    terminate.assert_called_once_with(4242)


@pytest.mark.parametrize(("entry_pid", "expected"), [(4242, True), (1111, False), (None, False)])
def test_listener_start_time_fallback_requires_recorded_pid(
    monkeypatch: pytest.MonkeyPatch,
    entry_pid: int | None,
    expected: bool,
) -> None:
    recorded = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    monkeypatch.setattr(hook_daemon, "_process_matches_cyt_proxy", lambda _pid: False)
    monkeypatch.setattr(
        hook_daemon,
        "find_runtime_entry_for_port",
        lambda _port: {"pid": entry_pid, "port": 8834, "started_at": recorded.isoformat()},
    )
    # The listener is older than the entry, like a long-running app that bound the port late.
    monkeypatch.setattr(
        "cyt.platform.process.process_start_time",
        lambda _pid: recorded - timedelta(hours=1),
    )
    assert hook_daemon._listener_is_cyt(8834, 4242) is expected


def test_process_start_time_unix_uses_offset_of_that_date(monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.platform import process as platform_process

    monkeypatch.setattr(platform_process, "is_windows", lambda: False)
    monkeypatch.setattr(
        platform_process.subprocess,
        "run",
        lambda *_a, **_k: subprocess.CompletedProcess([], 0, stdout="Mon Jan  5 12:00:00 2026\n"),
    )
    started = platform_process.process_start_time(4242)
    # Local wall time resolved with the UTC offset in force on that date (DST-safe).
    assert started == datetime(2026, 1, 5, 12, 0).astimezone()
    assert started is not None and started.tzinfo is not None


@pytest.mark.skipif(sys.platform != "win32", reason="real Windows process start time")
def test_pid_predates_entry_real_child_windows() -> None:
    child = subprocess.Popen(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        stdin=subprocess.DEVNULL,
    )
    try:
        before = datetime.now(tz=UTC) - timedelta(minutes=10)
        after = datetime.now(tz=UTC) + timedelta(seconds=1)
        assert hook_daemon._pid_predates_entry({"started_at": after.isoformat()}, child.pid)
        assert not hook_daemon._pid_predates_entry({"started_at": before.isoformat()}, child.pid)
    finally:
        child.kill()
        child.wait(timeout=10)


# --- F45 / F71: loopback HTTP bypasses proxies ----------------------------------------


class _HealthHandler(http.server.BaseHTTPRequestHandler):
    def do_GET(self) -> None:
        body = b'{"status": "ok", "name": "cyt"}'
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


@pytest.fixture
def health_server() -> Iterator[int]:
    server = http.server.HTTPServer(("127.0.0.1", 0), _HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


def test_loopback_health_ignores_http_proxy(
    monkeypatch: pytest.MonkeyPatch,
    health_server: int,
) -> None:
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    # Port 9 (discard) is never a working proxy: a proxied request would fail.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    health = fetch_cyt_health(health_server)
    assert health == {"status": "ok", "name": "cyt"}


@pytest.mark.parametrize(
    ("url", "loopback"),
    [
        ("http://127.0.0.1:8834/health", True),
        ("http://127.1.2.3:1/", True),
        ("http://localhost:8834/", True),
        ("http://[::1]:8834/", True),
        ("http://example.com/", False),
        ("http://127example.com/", False),
    ],
)
def test_is_loopback_url(url: str, loopback: bool) -> None:
    assert transport.is_loopback_url(url) is loopback


def test_non_loopback_keeps_default_proxy_handling(monkeypatch: pytest.MonkeyPatch) -> None:
    sentinel = object()
    default = MagicMock(return_value=sentinel)
    monkeypatch.setattr("cyt_client.transport.urllib.request.urlopen", default)
    assert transport.loopback_urlopen("http://example.com/", timeout=1.0) is sentinel
    default.assert_called_once()


_LOOPBACK_OPENER_CHILD = """
import json, sys, urllib.request
from cyt_client import transport
url = sys.argv[1]
with transport._LOOPBACK_OPENER.open(url, timeout=5.0) as response:
    body = json.loads(response.read())
    print(json.dumps({"env_proxy": urllib.request.getproxies().get("http"),
                      "status": response.status, "body": body}))
"""


def test_loopback_opener_has_no_proxy(health_server: int) -> None:
    # The opener is built at import time, so the proxy must already be in the environment
    # when cyt_client.transport is imported: run the import in a child process.
    env = {k: v for k, v in os.environ.items() if k.lower() not in ("no_proxy", "http_proxy")}
    # Port 9 (discard) is never a working proxy: a proxied request would fail.
    env["HTTP_PROXY"] = "http://127.0.0.1:9"
    env["http_proxy"] = "http://127.0.0.1:9"
    url = f"http://127.0.0.1:{health_server}/health"
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-c", _LOOPBACK_OPENER_CHILD, url],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    report = json.loads(result.stdout)
    # A default opener in this environment would route through the dead proxy.
    assert report["env_proxy"] == "http://127.0.0.1:9"
    assert report["status"] == 200
    assert report["body"] == {"status": "ok", "name": "cyt"}


# --- F92 / F127: dev bootstrap re-exec ------------------------------------------------


def _patch_bootstrap(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, platform: str) -> Path:
    (tmp_path / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    script = tmp_path / "src" / "app.py"
    script.parent.mkdir()
    script.write_text("", encoding="utf-8")
    monkeypatch.setattr("cyt.cli.bootstrap.importlib.util.find_spec", lambda _name: None)
    monkeypatch.setattr("cyt.cli.bootstrap.shutil.which", lambda _name: "C:/tools/uv.exe")
    monkeypatch.setattr("cyt.cli.bootstrap.sys.platform", platform)
    monkeypatch.setattr("cyt.cli.bootstrap.sys.argv", ["app.py", "arg with space"])
    monkeypatch.setattr("cyt.cli.bootstrap.sys.path", list(sys.path))
    return script


def test_bootstrap_windows_runs_and_propagates_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    script = _patch_bootstrap(monkeypatch, tmp_path, "win32")
    run = MagicMock(return_value=subprocess.CompletedProcess([], 3))
    execv = MagicMock()
    monkeypatch.setattr("cyt.cli.bootstrap.subprocess.run", run)
    monkeypatch.setattr("cyt.cli.bootstrap.os.execv", execv)
    with pytest.raises(SystemExit) as exc_info:
        bootstrap.bootstrap_script_path(script)
    assert exc_info.value.code == 3
    execv.assert_not_called()
    argv = run.call_args.args[0]
    assert argv[0] == "C:/tools/uv.exe"
    assert argv[-1] == "arg with space"


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_bootstrap_posix_execs(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    platform: str,
) -> None:
    script = _patch_bootstrap(monkeypatch, tmp_path, platform)
    run = MagicMock()
    execv = MagicMock()
    monkeypatch.setattr("cyt.cli.bootstrap.subprocess.run", run)
    monkeypatch.setattr("cyt.cli.bootstrap.os.execv", execv)
    bootstrap.bootstrap_script_path(script)
    run.assert_not_called()
    execv.assert_called_once()
    assert execv.call_args.args[1][-1] == "arg with space"
