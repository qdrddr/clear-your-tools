"""Concurrency and atomicity of the ``pid.json`` runtime registry on every platform."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from cyt import runtime_registry
from cyt.platform.atomic import atomic_write_text

_SRC_DIR = Path(__file__).resolve().parents[2]

# Upserts distinct ports into a shared registry once the "go" file appears.
_WRITER_SCRIPT = """
import sys
import time
from pathlib import Path

from cyt import runtime_registry

tmp = Path(sys.argv[1])
runtime_registry.PID_REGISTRY = tmp / "pid.json"
runtime_registry.LEGACY_HOOK_DAEMON_REGISTRY = tmp / "hook-daemon.json"
runtime_registry.LEGACY_PROXY_REGISTRY = tmp / "proxy.json"
base = int(sys.argv[2])
count = int(sys.argv[3])
print("ready", flush=True)
deadline = time.monotonic() + 60
while not (tmp / "go").exists() and time.monotonic() < deadline:
    time.sleep(0.005)
for offset in range(count):
    runtime_registry.upsert_proxy_entry(port=base + offset, pid=base + offset, owner="cyt-proxy")
"""


@pytest.fixture
def registry_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    pid_path = tmp_path / "pid.json"
    monkeypatch.setattr(runtime_registry, "PID_REGISTRY", pid_path)
    monkeypatch.setattr(runtime_registry, "HOOK_DAEMON_REGISTRY", pid_path)
    monkeypatch.setattr(runtime_registry, "PROXY_REGISTRY", pid_path)
    monkeypatch.setattr(runtime_registry, "HOOK_DAEMON_PIDFILE", pid_path)
    monkeypatch.setattr(
        runtime_registry,
        "LEGACY_HOOK_DAEMON_REGISTRY",
        tmp_path / "hook-daemon.json",
    )
    monkeypatch.setattr(runtime_registry, "LEGACY_PROXY_REGISTRY", tmp_path / "proxy.json")
    return pid_path


def test_concurrent_processes_do_not_lose_registry_entries(registry_path: Path) -> None:
    tmp = registry_path.parent
    writers = 4
    per_writer = 8
    env = os.environ.copy()
    env["PYTHONPATH"] = str(_SRC_DIR)
    env["PYTHONUTF8"] = "1"
    children = [
        subprocess.Popen(
            [
                sys.executable,
                "-c",
                _WRITER_SCRIPT,
                str(tmp),
                str(20000 + index * 100),
                str(per_writer),
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            env=env,
        )
        for index in range(writers)
    ]
    try:
        for child in children:
            assert child.stdout is not None
            assert child.stdout.readline().strip() == "ready"
        (tmp / "go").write_text("go", encoding="utf-8")
        for child in children:
            _, stderr = child.communicate(timeout=120)
            assert child.returncode == 0, stderr
    finally:
        for child in children:
            if child.poll() is None:
                child.kill()
                child.communicate()

    ports = sorted(entry["port"] for entry in runtime_registry.read_runtime_entries())
    expected = sorted(
        20000 + index * 100 + offset for index in range(writers) for offset in range(per_writer)
    )
    assert ports == expected
    # Temp files of the atomic write never linger.
    assert not list(tmp.glob("pid.json.*.tmp"))


def test_concurrent_threads_do_not_lose_registry_entries(registry_path: Path) -> None:
    errors: list[BaseException] = []
    barrier = threading.Barrier(6)

    def writer(base: int) -> None:
        try:
            barrier.wait(timeout=30)
            for offset in range(10):
                runtime_registry.upsert_proxy_entry(
                    port=base + offset,
                    pid=base + offset,
                    owner="cyt-proxy",
                )
        except BaseException as exc:  # surfaced through ``errors``
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(30000 + i * 100,)) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=120)

    assert not errors
    assert len(runtime_registry.read_runtime_entries()) == 60


def test_reader_never_sees_partially_written_registry(registry_path: Path) -> None:
    """Writes go through a temp file + replace, so every read parses as a full list."""
    runtime_registry.upsert_proxy_entry(port=8834, pid=1, owner="cyt-proxy")
    stop = threading.Event()
    torn: list[str] = []

    def reader() -> None:
        while not stop.is_set():
            # Paced like real readers: a reader that never lets go of the file would
            # starve ``os.replace`` on Windows, which is not what this test is about.
            time.sleep(0.001)
            try:
                text = registry_path.read_text(encoding="utf-8")
            except OSError:
                continue  # Windows: the file is being replaced right now
            try:
                payload = json.loads(text)
            except ValueError:
                torn.append(text)
                return
            if not isinstance(payload, list) or not payload:
                torn.append(text)
                return

    thread = threading.Thread(target=reader)
    thread.start()
    try:
        for index in range(150):
            runtime_registry.upsert_proxy_entry(
                port=8900 + index % 40,
                pid=index,
                owner="cyt-proxy",
            )
    finally:
        stop.set()
        thread.join(timeout=30)

    assert torn == []


def test_write_registry_replaces_atomically(
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[Path, str]] = []
    real = atomic_write_text

    def recording(path: Path, text: str, *, encoding: str = "utf-8") -> None:
        calls.append((path, text))
        real(path, text, encoding=encoding)

    monkeypatch.setattr(runtime_registry, "atomic_write_text", recording)
    runtime_registry.upsert_proxy_entry(port=8834, pid=1, owner="cyt-proxy")

    assert [path for path, _ in calls] == [registry_path]
    # Byte-for-byte LF on every platform (no CRLF translation on Windows).
    assert registry_path.read_bytes() == calls[0][1].encode("utf-8")
    assert b"\r\n" not in registry_path.read_bytes()


def test_registry_lock_is_reentrant_and_uses_sibling_lock_file(registry_path: Path) -> None:
    with runtime_registry._registry_lock():
        with runtime_registry._registry_lock():
            runtime_registry.upsert_proxy_entry(port=8834, pid=1, owner="cyt-proxy")
        assert runtime_registry._registry_lock_state.depth == 1
    assert runtime_registry._registry_lock_state.depth == 0
    assert (registry_path.parent / "pid.json.lock").is_file()
    assert not (registry_path.parent / "daemon.lock").exists()


def test_registry_lock_excludes_other_threads(registry_path: Path) -> None:
    order: list[str] = []
    inside = threading.Event()

    def contender() -> None:
        inside.wait(timeout=30)
        with runtime_registry._registry_lock():
            order.append("contender")

    thread = threading.Thread(target=contender)
    thread.start()
    with runtime_registry._registry_lock():
        inside.set()
        time.sleep(0.3)
        order.append("holder")
    thread.join(timeout=30)

    assert order == ["holder", "contender"]


def test_registry_update_proceeds_when_lock_times_out(
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never_acquire(fd: int, *, timeout: float | None = None) -> None:
        raise TimeoutError("stuck holder")

    released: list[int] = []
    monkeypatch.setattr(runtime_registry, "acquire_exclusive_file_lock", never_acquire)
    monkeypatch.setattr(runtime_registry, "release_exclusive_file_lock", released.append)

    runtime_registry.upsert_proxy_entry(port=8834, pid=1, owner="cyt-proxy")

    assert [entry["port"] for entry in runtime_registry.read_runtime_entries()] == [8834]
    assert released == []


def test_read_does_not_create_lock_file(registry_path: Path) -> None:
    assert runtime_registry.read_runtime_entries() == []
    assert runtime_registry.read_hook_daemon_entries() == []
    assert not (registry_path.parent / "pid.json.lock").exists()
    assert not registry_path.exists()


def test_prune_keeps_entries_written_while_probing(
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Liveness probes run unlocked; an entry added meanwhile must survive the prune write."""
    dead = {"pid": 111, "port": 8834, "owner": "cyt-proxy"}
    live = {"pid": 222, "port": 8835, "owner": "cyt-proxy"}
    registry_path.write_text(json.dumps([dead, live]), encoding="utf-8")

    def refresh(entry: dict[str, Any]) -> dict[str, Any] | None:
        if entry["port"] == 8834:
            # Another process registers a proxy while this one is still probing.
            runtime_registry.upsert_proxy_entry(port=8840, pid=333, owner="cyt-launch")
            return None
        return {**entry, "pid": 999}

    monkeypatch.setattr(runtime_registry, "_refresh_runtime_entry", refresh)

    pruned = runtime_registry.prune_stale_runtime_entries()

    assert pruned == [{"pid": 999, "port": 8835, "owner": "cyt-proxy"}]
    on_disk = json.loads(registry_path.read_text(encoding="utf-8"))
    assert [(entry["port"], entry["pid"]) for entry in on_disk] == [(8835, 999), (8840, 333)]


def test_prune_does_not_resurrect_or_clobber_changed_entry(
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    stale = {"pid": 111, "port": 8834, "owner": "cyt-proxy"}
    registry_path.write_text(json.dumps([stale]), encoding="utf-8")

    def refresh(entry: dict[str, Any]) -> dict[str, Any] | None:
        # The port is re-registered by a new proxy during the probe.
        runtime_registry.upsert_proxy_entry(port=8834, pid=555, owner="cyt-proxy")
        return None

    monkeypatch.setattr(runtime_registry, "_refresh_runtime_entry", refresh)

    assert runtime_registry.prune_stale_runtime_entries() == []
    on_disk = json.loads(registry_path.read_text(encoding="utf-8"))
    assert [(entry["port"], entry["pid"]) for entry in on_disk] == [(8834, 555)]


def test_read_registry_retries_windows_sharing_violation(
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    registry_path.write_text(json.dumps([{"pid": 1, "port": 8834}]), encoding="utf-8")
    real_read_text = Path.read_text
    failures = [2]

    def flaky_read_text(self: Path, encoding: str | None = None) -> str:
        if self == registry_path and failures[0] > 0:
            failures[0] -= 1
            raise PermissionError(13, "sharing violation")
        return real_read_text(self, encoding=encoding)

    monkeypatch.setattr(Path, "read_text", flaky_read_text)
    monkeypatch.setattr("cyt.runtime_registry.time.sleep", lambda _seconds: None)

    assert runtime_registry._read_registry(registry_path) == [{"pid": 1, "port": 8834}]
    assert failures == [0]


def test_removing_last_entry_deletes_registry_with_retry(
    registry_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    runtime_registry.upsert_proxy_entry(port=8834, pid=1, owner="cyt-proxy")
    real_unlink = Path.unlink
    failures = [2]

    def flaky_unlink(self: Path, missing_ok: bool = False) -> None:
        if self == registry_path and failures[0] > 0:
            failures[0] -= 1
            raise PermissionError(13, "sharing violation")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", flaky_unlink)
    monkeypatch.setattr("cyt.platform.atomic.time.sleep", lambda _seconds: None)

    runtime_registry.remove_proxy_entries()

    assert not registry_path.exists()
    assert failures == [0]
