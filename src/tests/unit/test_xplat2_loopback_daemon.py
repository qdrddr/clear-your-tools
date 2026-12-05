"""Loopback transport, listener ownership, PID-reuse guards and graceful Windows daemon stop."""

from __future__ import annotations

import http.server
import json
import os
import socket
import subprocess
import sys
import textwrap
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, ClassVar

import httpx
import pytest
from starlette.applications import Starlette
from starlette.routing import Route

import cyt.hook.daemon as hook_daemon
import cyt.hook.daemon_client as daemon_client
import cyt.hook.http_server as http_server
import cyt.stop as cyt_stop
import cyt_client.listener_owner as client_owner
import cyt_client.port as client_port
from cyt_client.transport import loopback_urlopen

# --- shared helpers ---------------------------------------------------------------------------


class _StubHandler(http.server.BaseHTTPRequestHandler):
    routes: ClassVar[dict[tuple[str, str], tuple[int, bytes]]] = {}
    seen: ClassVar[list[tuple[str, str, dict[str, str]]]] = []

    def _answer(self, method: str) -> None:
        length = int(self.headers.get("Content-Length") or 0)
        if length:
            self.rfile.read(length)
        type(self).seen.append((method, self.path, dict(self.headers.items())))
        code, body = type(self).routes.get((method, self.path), (404, b"Not Found"))
        self.send_response(code)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._answer("GET")

    def do_POST(self) -> None:
        self._answer("POST")

    def log_message(self, format: str, *args: object) -> None:  # noqa: A002
        return


@pytest.fixture
def stub_server() -> Iterator[tuple[int, type[_StubHandler]]]:
    handler = type("Handler", (_StubHandler,), {"routes": {}, "seen": []})
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield server.server_address[1], handler
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture(autouse=True)
def _fresh_owner_caches() -> Iterator[None]:
    client_owner.clear_owner_cache()
    client_port._owner_notices.clear()
    daemon_client._owner_verdicts.clear()
    daemon_client._owner_notices.clear()
    yield
    client_owner.clear_owner_cache()
    daemon_client._owner_verdicts.clear()


_HEALTH = json.dumps({"name": "cyt", "status": "ok", "hook": True}).encode()


# --- F45/F71: every loopback call site bypasses HTTP proxies ----------------------------------


@pytest.mark.parametrize(
    "module_name",
    [
        "cyt_client.port",
        "cyt_client.tier_feedback",
        "cyt_client.tool_examples_capture",
        "cyt.hook.port",
        "cyt.hook.daemon_client",
        "cyt.launch.proxy_guard",
        "cyt.permissions.notify",
    ],
)
def test_loopback_call_sites_use_proxy_free_opener(module_name: str) -> None:
    import importlib

    module = importlib.import_module(module_name)
    assert module.urlopen is loopback_urlopen


def test_loopback_calls_ignore_http_proxy_env(
    monkeypatch: pytest.MonkeyPatch,
    stub_server: tuple[int, type[_StubHandler]],
) -> None:
    port, handler = stub_server
    handler.routes[("GET", "/health")] = (200, _HEALTH)
    handler.routes[("POST", "/hook/permissions/changed")] = (200, b"{}")
    handler.routes[("GET", "/hook/catalog/status")] = (200, b'{"registrations": []}')
    # A dead proxy without NO_PROXY: the default opener would send 127.0.0.1 there.
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9")
    monkeypatch.setenv("http_proxy", "http://127.0.0.1:9")
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    from cyt.hook.port import fetch_cyt_health
    from cyt.launch.proxy_guard import _proxy_health
    from cyt.permissions.notify import notify_permissions_changed

    assert fetch_cyt_health(port) == json.loads(_HEALTH)
    assert _proxy_health(port) == json.loads(_HEALTH)
    assert daemon_client.fetch_cyt_health(port) == json.loads(_HEALTH)

    monkeypatch.setattr(
        "cyt.permissions.notify.resolve_hook_path",
        lambda path: f"http://127.0.0.1:{port}{path}",
    )
    workspace = Path.cwd()
    assert notify_permissions_changed(workspace_root=workspace) is True

    from cyt.hook import catalog_registry

    monkeypatch.setattr(
        "cyt.hook.daemon_client.resolve_hook_path",
        lambda path: f"http://127.0.0.1:{port}{path}",
    )
    assert catalog_registry._sync_live_registrations_from_daemon() == 0
    assert ("GET", "/hook/catalog/status") in [(m, p) for m, p, _ in handler.seen]


# --- F65: listener ownership (stdlib helper in cyt_client) ------------------------------------


def test_owner_check_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(client_owner.OWNER_CHECK_ENV, "off")
    assert client_owner.listener_owned_by_current_user(8834) is None


def test_netstat_row_parsing_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    output = textwrap.dedent(
        """
        Active Connections

          Proto  Local Address          Foreign Address        State           PID
          TCP    0.0.0.0:445            0.0.0.0:0              LISTENING       4
          TCP    127.0.0.1:8834         0.0.0.0:0              ABHOEREN        4242
          TCP    127.0.0.1:8834         127.0.0.1:50000        ESTABLISHED     777
          TCP    10.0.0.5:8834          0.0.0.0:0              LISTENING       555
          TCP    127.0.0.1:18834        0.0.0.0:0              LISTENING       999
        """,
    )

    def fake_run(*_args: object, **_kwargs: object) -> SimpleNamespace:
        return SimpleNamespace(returncode=0, stdout=output)

    monkeypatch.setattr("cyt_client.listener_owner.subprocess.run", fake_run)
    assert client_owner._windows_listen_pids(8834) == [4242]
    assert client_owner._windows_listen_pids(445) == [4]


def test_windows_owner_verdicts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(client_owner.OWNER_CHECK_ENV, raising=False)
    monkeypatch.setattr(client_owner, "is_windows", lambda: True)
    monkeypatch.setattr(client_owner, "_windows_listen_pids", lambda _port: [7])

    def foreign(pid: int | None) -> str:
        if pid is None:
            return "S-1-5-21-me"
        raise PermissionError(5, "denied")

    monkeypatch.setattr(client_owner, "_windows_process_user_sid", foreign)
    assert client_owner.listener_owned_by_current_user(8834) is False
    monkeypatch.setattr(client_owner, "_windows_process_user_sid", lambda _pid: "S-1-5-21-me")
    assert client_owner.listener_owned_by_current_user(8834) is True
    monkeypatch.setattr(client_owner, "_windows_listen_pids", lambda _port: [])
    assert client_owner.listener_owned_by_current_user(8834) is None


def test_posix_owner_verdicts(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv(client_owner.OWNER_CHECK_ENV, raising=False)
    monkeypatch.setattr(client_owner, "is_windows", lambda: False)
    monkeypatch.setattr(client_owner, "_current_uid", lambda: 1000)
    tcp = tmp_path / "tcp"
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"
    row = "   0: 0100007F:2282 00000000:0000 0A 00000000:00000000 00:00000000 00000000  {uid}\n"
    monkeypatch.setattr(client_owner, "_PROC_NET_TCP_FILES", (tcp,))
    tcp.write_text(header + row.format(uid=1001), encoding="ascii")
    assert client_owner.listener_owned_by_current_user(0x2282) is False
    tcp.write_text(header + row.format(uid=1000), encoding="ascii")
    assert client_owner.listener_owned_by_current_user(0x2282) is True
    assert client_owner.listener_owned_by_current_user(0x2283) is None


def test_owner_cache_reuses_verdict(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[int] = []

    def verdict(port: int) -> bool:
        calls.append(port)
        return True

    monkeypatch.setattr(client_owner, "listener_owned_by_current_user", verdict)
    assert client_owner.listener_owned_by_current_user_cached(9000) is True
    assert client_owner.listener_owned_by_current_user_cached(9000) is True
    assert calls == [9000]


@pytest.mark.skipif(sys.platform == "darwin", reason="lsof visibility varies on macOS runners")
def test_own_listener_is_owned_live() -> None:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen(1)
        verdict = client_owner.listener_owned_by_current_user(sock.getsockname()[1])
    assert verdict is True


def test_cyt_client_skips_foreign_hook_server(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(client_port, "fetch_cyt_health", lambda _port: json.loads(_HEALTH))
    monkeypatch.setattr(client_port, "listener_owned_by_current_user_cached", lambda _port: False)
    with caplog.at_level("WARNING", logger="cyt_client.port"):
        assert client_port._is_hook_server_on_port(8834) is False
        assert client_port._hook_url_is_live("http://127.0.0.1:8834/hook/connect") is False
    assert sum("another user" in record.message for record in caplog.records) == 1


def test_cyt_client_trusts_unknown_owner(monkeypatch: pytest.MonkeyPatch) -> None:
    client_port.clear_hook_url_cache()
    monkeypatch.setattr(client_port, "fetch_cyt_health", lambda _port: json.loads(_HEALTH))
    monkeypatch.setattr(client_port, "listener_owned_by_current_user_cached", lambda _port: None)
    assert client_port._is_hook_server_on_port(8834) is True
    assert client_port._hook_url_is_live("http://127.0.0.1:8834/hook/connect") is True
    client_port.clear_hook_url_cache()


def test_daemon_client_skips_foreign_hook_server(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(daemon_client.CYT_HOOK_URL_ENV, raising=False)
    monkeypatch.setattr(daemon_client, "read_hook_daemon_entries", lambda: [{"port": 8834}])
    monkeypatch.setattr(daemon_client, "fetch_cyt_health", lambda _port: json.loads(_HEALTH))
    monkeypatch.setattr(
        "cyt.proxy.listener_owner.listener_owned_by_current_user",
        lambda _port: False,
    )
    assert daemon_client.resolve_hook_base_url() is None
    daemon_client._owner_verdicts.clear()
    monkeypatch.setattr(
        "cyt.proxy.listener_owner.listener_owned_by_current_user",
        lambda _port: None,
    )
    assert daemon_client.resolve_hook_base_url() == "http://127.0.0.1:8834"


def test_daemon_client_env_url_owner_check(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cyt.proxy.listener_owner.listener_owned_by_current_user",
        lambda _port: False,
    )
    monkeypatch.setenv(daemon_client.CYT_HOOK_URL_ENV, "http://127.0.0.1:8834/hook/connect")
    assert daemon_client.resolve_hook_base_url() is None
    # Remote hook URLs are configured explicitly and are not a local-port question.
    monkeypatch.setenv(daemon_client.CYT_HOOK_URL_ENV, "http://hooks.example:8834/hook/connect")
    assert daemon_client.resolve_hook_base_url() == "http://hooks.example:8834"


# --- F47: PID-reuse guard in cyt stop ---------------------------------------------------------


def test_collect_registry_proxy_pids_skips_reused_pid(monkeypatch: pytest.MonkeyPatch) -> None:
    entry = {"pid": 4242, "port": 8834, "owner": "cyt-proxy", "started_at": "2020-01-01T00:00:00"}
    monkeypatch.setattr("cyt.runtime_registry.read_proxy_entries", lambda: [entry])
    monkeypatch.setattr(cyt_stop, "_proxy_listener_pid", lambda _port: None)
    monkeypatch.setattr(hook_daemon, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(hook_daemon, "_process_matches_cyt_proxy", lambda _pid: False)
    monkeypatch.setattr(hook_daemon, "_pid_predates_entry", lambda _entry, _pid: False)
    ordered: list[int] = []
    cyt_stop._collect_registry_proxy_pids(
        exclude_ports=set(),
        exclude_pids=set(),
        seen=set(),
        ordered=ordered,
    )
    assert ordered == []
    monkeypatch.setattr(hook_daemon, "_pid_predates_entry", lambda _entry, _pid: True)
    cyt_stop._collect_registry_proxy_pids(
        exclude_ports=set(),
        exclude_pids=set(),
        seen=set(),
        ordered=ordered,
    )
    assert ordered == [4242]
    # A dead recorded PID is skipped before the (slow) identity lookups run.
    monkeypatch.setattr(hook_daemon, "_pid_alive", lambda _pid: False)

    def no_lookup(_entry: object, _pid: int) -> bool:
        raise AssertionError("identity lookup for a dead pid")

    monkeypatch.setattr(hook_daemon, "registry_pid_is_ours", no_lookup)
    cyt_stop._collect_registry_proxy_pids(
        exclude_ports=set(),
        exclude_pids=set(),
        seen=set(),
        ordered=ordered,
    )


def test_stop_proxy_registry_entry_leaves_reused_pid_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entry = {"pid": 4242, "port": 8834, "owner": "cyt-proxy"}
    killed: list[int] = []

    def record_kill(pid: int) -> bool:
        killed.append(pid)
        return True

    monkeypatch.setattr(cyt_stop, "_proxy_listener_pid", lambda _port: None)
    monkeypatch.setattr(hook_daemon, "_pid_alive", lambda _pid: True)
    monkeypatch.setattr(hook_daemon, "registry_pid_is_ours", lambda _entry, _pid: False)
    monkeypatch.setattr(hook_daemon, "_terminate_pid", record_kill)
    monkeypatch.setattr("cyt.runtime_registry.remove_proxy_entries", lambda **_kw: None)
    assert cyt_stop._stop_proxy_registry_entry(entry, verbose=False, exclude_pids=set()) is False
    assert killed == []
    monkeypatch.setattr(hook_daemon, "registry_pid_is_ours", lambda _entry, _pid: True)
    assert cyt_stop._stop_proxy_registry_entry(entry, verbose=False, exclude_pids=set()) is True
    assert killed == [4242]


def test_private_helper_aliases_still_exported() -> None:
    from cyt.launch import proxy_guard

    assert proxy_guard._is_cyt_health is proxy_guard.is_cyt_health
    assert hook_daemon._registry_pid_is_ours is hook_daemon.registry_pid_is_ours


# --- F49: graceful shutdown route ---------------------------------------------------------------


async def _post(
    app: Starlette,
    path: str,
    *,
    headers: dict[str, str] | None = None,
    client: tuple[str, int] = ("127.0.0.1", 4242),
) -> httpx.Response:
    transport = httpx.ASGITransport(app=app, client=client)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1") as http:
        return await http.post(path, headers=headers or {}, content=b"")


def _shutdown_app() -> tuple[Starlette, list[str]]:
    calls: list[str] = []
    app = Starlette(
        routes=[
            Route("/hook/shutdown", http_server.hook_shutdown, methods=["POST"]),
            Route("/hook/connect", http_server.hook_connect, methods=["POST"]),
        ],
    )
    app.state.request_shutdown = lambda: calls.append("exit")
    return app, calls


@pytest.fixture
def shutdown_token() -> Iterator[str]:
    http_server.set_shutdown_token("s3cret-token")
    yield "s3cret-token"
    http_server.set_shutdown_token(None)


async def test_shutdown_route_requires_token(shutdown_token: str) -> None:
    app, calls = _shutdown_app()
    header = daemon_client.HOOK_SHUTDOWN_TOKEN_HEADER
    assert (await _post(app, "/hook/shutdown")).status_code == 403
    assert (await _post(app, "/hook/shutdown", headers={header: "wrong"})).status_code == 403
    remote = await _post(
        app,
        "/hook/shutdown",
        headers={header: shutdown_token},
        client=("10.0.0.5", 4242),
    )
    assert remote.status_code == 403
    assert calls == []
    accepted = await _post(app, "/hook/shutdown", headers={header: shutdown_token})
    assert accepted.status_code == 200
    assert accepted.json() == {"status": daemon_client.SHUTDOWN_ACCEPTED_STATUS}
    assert calls == ["exit"]


async def test_shutdown_route_disabled_without_token(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(daemon_client.HOOK_SHUTDOWN_TOKEN_ENV, raising=False)
    http_server.set_shutdown_token(None)
    app, calls = _shutdown_app()
    header = daemon_client.HOOK_SHUTDOWN_TOKEN_HEADER
    assert (await _post(app, "/hook/shutdown", headers={header: ""})).status_code == 403
    assert calls == []


async def test_hook_connect_accepts_shutdown_header(shutdown_token: str) -> None:
    app, calls = _shutdown_app()
    header = daemon_client.HOOK_SHUTDOWN_TOKEN_HEADER
    response = await _post(app, "/hook/connect", headers={header: shutdown_token})
    assert response.json() == {"status": daemon_client.SHUTDOWN_ACCEPTED_STATUS}
    assert calls == ["exit"]


async def test_hook_connect_requires_localhost() -> None:
    app, _calls = _shutdown_app()
    response = await _post(app, "/hook/connect", client=("10.0.0.5", 4242))
    assert response.status_code == 403


def test_shutdown_token_is_taken_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(daemon_client.HOOK_SHUTDOWN_TOKEN_ENV, "from-env")
    http_server.set_shutdown_token(None)
    try:
        assert http_server._expected_shutdown_token() == "from-env"
        assert daemon_client.HOOK_SHUTDOWN_TOKEN_ENV not in os.environ
    finally:
        http_server.set_shutdown_token(None)


def test_post_hook_shutdown_uses_connect_route_only(
    stub_server: tuple[int, type[_StubHandler]],
) -> None:
    port, handler = stub_server
    accepted = json.dumps({"status": daemon_client.SHUTDOWN_ACCEPTED_STATUS}).encode()
    handler.routes[("POST", "/hook/connect")] = (200, accepted)
    # A shutdown answer on /hook/shutdown must not matter: the real proxy app forwards that
    # unrouted path (and the token header) to the upstream API.
    handler.routes[("POST", "/hook/shutdown")] = (200, accepted)
    assert daemon_client.post_hook_shutdown(port, "tok") is True
    paths = [path for _method, path, _headers in handler.seen]
    assert paths == ["/hook/connect"]
    sent = {name.lower(): value for name, value in handler.seen[-1][2].items()}
    assert sent.get(daemon_client.HOOK_SHUTDOWN_TOKEN_HEADER.lower()) == "tok"


def test_post_hook_shutdown_rejects_old_daemon(
    stub_server: tuple[int, type[_StubHandler]],
) -> None:
    port, handler = stub_server
    # A daemon without the handler answers an empty /hook/connect body with an empty 200.
    handler.routes[("POST", "/hook/connect")] = (200, b"")
    assert daemon_client.post_hook_shutdown(port, "tok") is False
    handler.routes[("POST", "/hook/connect")] = (403, b'{"error": "forbidden"}')
    assert daemon_client.post_hook_shutdown(port, "tok") is False


def test_registry_keeps_token_on_reuse() -> None:
    from cyt.runtime_registry import (
        SHUTDOWN_TOKEN_KEY,
        find_hook_daemon_entry_for_port,
        upsert_hook_daemon_entry,
    )

    common: dict[str, Any] = {"port": 18999, "hook_url": "http://127.0.0.1:18999/hook/connect"}
    upsert_hook_daemon_entry(**common, pid=1, reused=False, mode="hooks_only", shutdown_token="t")
    upsert_hook_daemon_entry(**common, pid=None, reused=True, mode="hooks_only")
    entry = find_hook_daemon_entry_for_port(18999)
    assert entry is not None
    assert entry[SHUTDOWN_TOKEN_KEY] == "t"
    upsert_hook_daemon_entry(**common, pid=2, reused=False, mode="hooks_only")
    entry = find_hook_daemon_entry_for_port(18999)
    assert entry is not None
    assert SHUTDOWN_TOKEN_KEY not in entry


def test_new_shutdown_token_is_windows_only(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_daemon, "is_windows", lambda: False)
    assert hook_daemon._new_shutdown_token() is None
    monkeypatch.setattr(hook_daemon, "is_windows", lambda: True)
    token = hook_daemon._new_shutdown_token()
    assert token is not None
    assert len(token) >= 32


def _token_entry(port: int = 8834) -> dict[str, Any]:
    return {"pid": 4242, "port": port, "owner": "cyt-hook-daemon", "shutdown_token": "tok"}


def test_graceful_shutdown_is_skipped_on_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_daemon, "is_windows", lambda: False)
    posted: list[int] = []
    monkeypatch.setattr(
        daemon_client,
        "post_hook_shutdown",
        lambda port, *_a, **_k: posted.append(port),
    )
    assert hook_daemon.try_graceful_shutdown(_token_entry(), verbose=False, label="t") is False
    assert posted == []


def test_stop_registry_entry_prefers_graceful_shutdown(monkeypatch: pytest.MonkeyPatch) -> None:
    alive = {"pid": True, "port": True}

    def post(port: int, token: str, *, timeout: float) -> bool:
        assert (port, token) == (8834, "tok")
        alive.update(pid=False, port=False)
        return True

    monkeypatch.setattr(hook_daemon, "is_windows", lambda: True)
    monkeypatch.setattr(hook_daemon, "is_port_in_use", lambda _port: alive["port"])
    monkeypatch.setattr(hook_daemon, "_pid_alive", lambda _pid: alive["pid"])
    monkeypatch.setattr(daemon_client, "listener_is_trusted", lambda _port: True)
    monkeypatch.setattr(daemon_client, "post_hook_shutdown", post)
    killed: list[int] = []

    def record_kill(pid: int) -> bool:
        killed.append(pid)
        return True

    monkeypatch.setattr(hook_daemon, "_fast_terminate_pid", record_kill)
    assert hook_daemon._stop_registry_entry(_token_entry(), verbose=False, label="t") is True
    assert killed == []


def test_graceful_shutdown_falls_back_when_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_daemon, "is_windows", lambda: True)
    monkeypatch.setattr(hook_daemon, "is_port_in_use", lambda _port: True)
    monkeypatch.setattr(daemon_client, "listener_is_trusted", lambda _port: True)
    monkeypatch.setattr(daemon_client, "post_hook_shutdown", lambda *_a, **_k: False)
    assert hook_daemon.try_graceful_shutdown(_token_entry(), verbose=False, label="t") is False
    # Never hand the token to a listener that belongs to another user.
    posted: list[int] = []
    monkeypatch.setattr(daemon_client, "listener_is_trusted", lambda _port: False)
    monkeypatch.setattr(
        daemon_client,
        "post_hook_shutdown",
        lambda port, *_a, **_k: posted.append(port),
    )
    assert hook_daemon.try_graceful_shutdown(_token_entry(), verbose=False, label="t") is False
    assert posted == []


def test_graceful_shutdown_times_out(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_daemon, "is_windows", lambda: True)
    monkeypatch.setattr(hook_daemon, "is_port_in_use", lambda _port: True)
    monkeypatch.setattr(hook_daemon, "STARTUP_POLL_SECONDS", 0.01)
    monkeypatch.setattr(daemon_client, "listener_is_trusted", lambda _port: True)
    monkeypatch.setattr(daemon_client, "post_hook_shutdown", lambda *_a, **_k: True)
    entry = _token_entry()
    assert hook_daemon.try_graceful_shutdown(entry, verbose=False, label="t", timeout=0.05) is False


_DAEMON_SCRIPT = textwrap.dedent(
    """
    import atexit, sys
    from pathlib import Path

    import uvicorn
    from starlette.applications import Starlette
    from starlette.routing import Route

    from cyt.hook.http_server import hook_connect

    marker = Path(sys.argv[2])
    atexit.register(lambda: marker.write_text("flushed", encoding="utf-8"))
    # Like the real proxy app today: /hook/shutdown is not routed, /hook/connect is.
    app = Starlette(routes=[Route("/hook/connect", hook_connect, methods=["POST"])])
    try:
        uvicorn.run(app, host="127.0.0.1", port=int(sys.argv[1]), log_level="warning")
    except KeyboardInterrupt:
        raise SystemExit(130)
    """,
)


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.skipif(sys.platform != "win32", reason="graceful HTTP stop is the Windows path")
def test_windowless_daemon_stops_gracefully_windows(tmp_path: Path) -> None:
    from cyt.launch.proxy_guard import is_port_in_use

    port = _free_port()
    marker = tmp_path / "atexit.txt"
    script = tmp_path / "daemon.py"
    script.write_text(_DAEMON_SCRIPT, encoding="utf-8")
    token = "real-subprocess-token"
    env = dict(os.environ, CYT_NO_AUTO_BOOTSTRAP="1")
    env[daemon_client.HOOK_SHUTDOWN_TOKEN_ENV] = token
    process = subprocess.Popen(
        [sys.executable, str(script), str(port), str(marker)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        **hook_daemon._hook_daemon_spawn_kwargs(),
    )
    try:
        deadline = time.monotonic() + 60
        while not is_port_in_use(port):
            assert process.poll() is None, "daemon exited before listening"
            assert time.monotonic() < deadline, "daemon did not start"
            time.sleep(0.2)
        entry = {"pid": process.pid, "port": port, "shutdown_token": token}
        assert hook_daemon.try_graceful_shutdown(entry, verbose=False, label="t", timeout=20)
        assert process.wait(timeout=10) is not None
        assert marker.read_text(encoding="utf-8") == "flushed"
    finally:
        if process.poll() is None:
            process.kill()
            process.wait(timeout=10)
