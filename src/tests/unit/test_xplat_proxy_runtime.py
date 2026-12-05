"""Proxy runtime robustness: stats locking/backup, timeouts, port ownership, catalog writes."""

from __future__ import annotations

import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from cyt.common.token_usage import StageTokenUsage
from cyt.proxy import listener_owner
from cyt.proxy.stats import ProxyRequestRecord, StatsDB


def _record(endpoint: str = "anthropic") -> ProxyRequestRecord:
    return ProxyRequestRecord(
        endpoint=endpoint,
        tools_in=10,
        tool_count_in=2,
        tool_properties_count_in=3,
        tools_out=5,
        tool_count_out=1,
        tool_properties_count_out=1,
        prune_status="applied",
        pipeline=["llm"],
        upstream_model_name="m",
        upstream_provider_dns="api.example.com",
        upstream_provider="example",
    )


# --- StatsDB ------------------------------------------------------------------------------------


def test_concurrent_records_commit_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    db = StatsDB.init(str(tmp_path / "stats.db"))
    original = db._insert_pruning_stage_requests

    def maybe_fail(proxy_id: str, pruning_stages: dict[str, StageTokenUsage]) -> None:
        if threading.current_thread().name == "fail":
            raise RuntimeError("mid-insert failure")
        original(proxy_id, pruning_stages)

    monkeypatch.setattr(db, "_insert_pruning_stage_requests", maybe_fail)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            for _ in range(5):
                db.record_proxy_request(_record())
        except RuntimeError as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, name=f"w{i}") for i in range(7)]
    threads.append(threading.Thread(target=worker, name="fail"))
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert len(errors) == 1
    assert not db._conn.in_transaction
    proxies = db._conn.execute("SELECT COUNT(*) FROM proxy_request").fetchone()[0]
    orphans = db._conn.execute(
        "SELECT COUNT(*) FROM model_request m "
        "WHERE NOT EXISTS (SELECT 1 FROM proxy_request p WHERE p.id = m.proxy_request_id)",
    ).fetchone()[0]
    db.close()
    assert proxies == 35
    assert orphans == 0


def test_backup_database_uses_online_backup(tmp_path: Path) -> None:
    db_path = tmp_path / "stats.db"
    db = StatsDB.init(str(db_path))
    db.record_proxy_request(_record())
    backup = Path(StatsDB.backup_database(str(db_path)))
    db.close()
    with sqlite3.connect(str(backup)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT COUNT(*) FROM proxy_request").fetchone()[0] == 1
    conn.close()
    assert not list(tmp_path.glob("*.tmp"))


def test_backup_database_missing_source(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        StatsDB.backup_database(str(tmp_path / "missing.db"))


# --- upstream timeouts --------------------------------------------------------------------------


def test_upstream_timeout_bounds_connect_and_pool() -> None:
    from cyt.proxy.reverse import upstream_timeout

    timeout = upstream_timeout()
    assert timeout.connect is not None
    assert timeout.pool is not None
    assert timeout.write is not None
    assert timeout.read is None


async def test_upstream_reachable_false_on_connect_timeout() -> None:
    from cyt.proxy.reverse import STARTUP_PROBE_TIMEOUT_SECONDS, upstream_reachable

    seen: list[Any] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.extensions.get("timeout"))
        raise httpx.ConnectTimeout("black hole")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await upstream_reachable(client, "https://api.example.com", {}) is False
    assert seen[0]["connect"] == STARTUP_PROBE_TIMEOUT_SECONDS


# --- listener ownership -------------------------------------------------------------------------


def test_owner_check_can_be_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(listener_owner.OWNER_CHECK_ENV, "0")
    assert listener_owner.listener_owned_by_current_user(8834) is None


def test_posix_proc_uids_decide(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(listener_owner.OWNER_CHECK_ENV, raising=False)
    monkeypatch.setattr(listener_owner, "is_windows", lambda: False)
    monkeypatch.setattr(listener_owner, "_current_uid", lambda: 1000)
    monkeypatch.setattr(listener_owner, "_proc_listener_uids", lambda _port: {1001})
    assert listener_owner.listener_owned_by_current_user(8834) is False
    monkeypatch.setattr(listener_owner, "_proc_listener_uids", lambda _port: {1000})
    assert listener_owner.listener_owned_by_current_user(8834) is True


def test_posix_lsof_hides_foreign_listener(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(listener_owner.OWNER_CHECK_ENV, raising=False)
    monkeypatch.setattr(listener_owner, "is_windows", lambda: False)
    monkeypatch.setattr(listener_owner, "_current_uid", lambda: 501)
    monkeypatch.setattr(listener_owner, "_proc_listener_uids", lambda _port: None)
    monkeypatch.setattr("cyt.proxy.listener_owner.shutil.which", lambda _name: "/usr/sbin/lsof")
    monkeypatch.setattr(listener_owner, "_lsof_listen_pids", lambda _port: [])
    monkeypatch.setattr(listener_owner, "_accepts_connections", lambda _port: True)
    assert listener_owner.listener_owned_by_current_user(8834) is False
    monkeypatch.setattr(listener_owner, "_lsof_listen_pids", lambda _port: [42])
    monkeypatch.setattr(listener_owner, "_ps_process_uid", lambda _pid: 501)
    assert listener_owner.listener_owned_by_current_user(8834) is True


def test_lsof_lookup_only_counts_listeners(monkeypatch: pytest.MonkeyPatch) -> None:
    calls: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[str]:
        calls.append(cmd)
        # lsof exits 1 when nothing it can see listens (a foreign user's socket is hidden).
        return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="")

    monkeypatch.setattr("cyt.proxy.listener_owner.subprocess.run", fake_run)
    assert listener_owner._lsof_listen_pids(8834) == []
    # A single LISTEN-only query: a looser "lsof -i :port" would also list our own processes
    # that are merely connected to the foreign listener and make it look like ours.
    assert calls == [["lsof", "-nP", "-iTCP:8834", "-sTCP:LISTEN", "-t"]]


def test_proc_net_tcp_parsing(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    tcp = tmp_path / "tcp"
    header = "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid\n"
    tcp.write_text(
        header
        + "   0: 0100007F:2282 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1001 0\n"
        + "   1: 0100007F:2282 0100007F:D000 01 00000000:00000000 00:00000000 00000000  1000 0\n",
        encoding="ascii",
    )
    monkeypatch.setattr(listener_owner, "_PROC_NET_TCP_FILES", (tcp,))
    assert listener_owner._proc_listener_uids(0x2282) == {1001}
    assert listener_owner._proc_listener_uids(0x2283) == set()


def test_windows_foreign_sid_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(listener_owner.OWNER_CHECK_ENV, raising=False)
    monkeypatch.setattr(listener_owner, "is_windows", lambda: True)
    monkeypatch.setattr(listener_owner, "find_listen_pids", lambda _port: [7])

    def sid(pid: int | None) -> str:
        if pid is None:
            return "S-1-5-21-me"
        raise PermissionError(5, "denied")

    monkeypatch.setattr(listener_owner, "_windows_process_user_sid", sid)
    assert listener_owner.listener_owned_by_current_user(8834) is False
    monkeypatch.setattr(listener_owner, "_windows_process_user_sid", lambda _pid: "S-1-5-21-me")
    assert listener_owner.listener_owned_by_current_user(8834) is True


@pytest.mark.skipif(sys.platform != "win32", reason="Windows token query")
def test_windows_own_listener_detected_live() -> None:
    import socket

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        sock.listen()
        assert listener_owner.listener_owned_by_current_user(sock.getsockname()[1]) is True


def test_launch_does_not_reuse_foreign_proxy(monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.launch import proxy_guard

    health = {"name": "cyt", "status": "ok", "hook": True, "endpoints": ["anthropic"]}
    monkeypatch.setattr(proxy_guard, "is_port_in_use", lambda _port: True)
    monkeypatch.setattr(proxy_guard, "_proxy_health", lambda _port: health)
    monkeypatch.setattr(
        "cyt.proxy.listener_owner.listener_owned_by_current_user",
        lambda _port: False,
    )
    action = proxy_guard._evaluate_launch_port(
        8834,
        base_port=8834,
        required_endpoint="anthropic",
        debug=False,
        debug_dry_run=False,
    )
    assert action == "skip"
    monkeypatch.setattr(
        "cyt.proxy.listener_owner.listener_owned_by_current_user",
        lambda _port: None,
    )
    assert (
        proxy_guard._evaluate_launch_port(
            8834,
            base_port=8834,
            required_endpoint="anthropic",
            debug=False,
            debug_dry_run=False,
        )
        == "reuse"
    )


# --- foreground `cyt proxy` port check ----------------------------------------------------------


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_busy_port_exits_before_registry(monkeypatch: pytest.MonkeyPatch, platform: str) -> None:
    from cyt.launch import proxy_guard
    from cyt.proxy import cli_impl

    monkeypatch.setattr(proxy_guard, "is_port_in_use", lambda port: port == 8834)
    monkeypatch.setattr(proxy_guard, "_proxy_health", lambda _port: None)
    monkeypatch.setattr("cyt.proxy.cli_impl.sys.platform", platform)
    with pytest.raises(SystemExit) as excinfo:
        cli_impl._require_free_proxy_port(8834)
    message = str(excinfo.value)
    assert "--port 8835" in message
    assert ("excludedportrange" in message) is (platform == "win32")


def test_running_cyt_proxy_is_named(monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.launch import proxy_guard
    from cyt.proxy import cli_impl

    monkeypatch.setattr(proxy_guard, "is_port_in_use", lambda port: port == 8834)
    monkeypatch.setattr(proxy_guard, "_proxy_health", lambda _p: {"name": "cyt", "status": "ok"})
    with pytest.raises(SystemExit, match="already running"):
        cli_impl._require_free_proxy_port(8834)


def test_free_port_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.launch import proxy_guard
    from cyt.proxy import cli_impl

    monkeypatch.setattr(proxy_guard, "is_port_in_use", lambda _port: False)
    cli_impl._require_free_proxy_port(8834)


def test_cli_impl_imports_without_proxy_extras() -> None:
    code = (
        "import sys\n"
        "for name in ('httpx', 'uvicorn', 'starlette'):\n"
        "    sys.modules[name] = None\n"
        "import cyt.proxy.cli_impl\n"
    )
    result = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONUTF8": "1"},
    )
    assert result.returncode == 0, result.stderr


# --- hook handlers stay off the event loop ------------------------------------------------------


async def test_verify_session_log_runs_in_worker_thread() -> None:
    from cyt.hook import http_server

    loop_thread = threading.get_ident()
    seen: list[int] = []

    def fake_sync(_payload: object, _config: object, *, agent: str) -> list[dict[str, Any]]:
        seen.append(threading.get_ident())
        return []

    with patch.object(http_server, "_verify_session_log_sync", fake_sync):
        await http_server._run_verify_session_log({}, {}, agent="cursor")
    assert seen
    assert seen[0] != loop_thread


# --- executor -----------------------------------------------------------------------------------


def test_executor_catalog_survives_failed_replace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.executor import catalog_disk

    monkeypatch.setattr(catalog_disk, "executor_catalog_cache_dir", lambda: tmp_path)
    tools = [{"name": "a", "inputSchema": {}}]
    catalog_disk.write_disk_catalog("slug", executor_url="http://x", tools=tools, content_hash="1")
    before = catalog_disk.read_disk_catalog("slug")
    assert before is not None

    def boom(_src: Path, _dst: Path) -> None:
        raise PermissionError(32, "in use")

    monkeypatch.setattr(catalog_disk, "replace_with_retry", boom)
    with pytest.raises(PermissionError):
        catalog_disk.write_disk_catalog(
            "slug",
            executor_url="http://x",
            tools=[{"name": "b", "inputSchema": {}}],
            content_hash="2",
        )
    assert catalog_disk.read_disk_catalog("slug") == before
    assert not list(tmp_path.glob("*.tmp"))


async def test_health_refresh_uses_one_client() -> None:
    from cyt.executor import connection_health

    clients: list[httpx.AsyncClient | None] = []

    async def fake_fetch(**kwargs: object) -> list[dict[str, Any]]:
        client = kwargs.get("client")
        clients.append(client if isinstance(client, httpx.AsyncClient) else None)
        return []

    with patch.object(connection_health, "fetch_connections_async", side_effect=fake_fetch):
        await connection_health.refresh_connection_health_async(
            base_url="http://localhost:4789",
            token=None,
            slug="one-client",
            config={},
        )
    assert len(clients) == 2
    assert clients[0] is not None
    assert clients[0] is clients[1]
