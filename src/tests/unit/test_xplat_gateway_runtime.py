"""Gateway runtime hardening: deny enforcement, mounting, loop blocking, notifications."""

from __future__ import annotations

import asyncio
import logging
import threading
import time
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import anyio
import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError
from fastmcp.tools.base import ToolResult
from mcp.types import CallToolRequestParams, TextContent

from cyt_mcp.config import AggregatorConfig, sample_aggregator_config
from cyt_mcp.config_holder import ConfigHolder
from cyt_mcp.runtime_cache import RuntimeToolCache
from cyt_mcp.session_runtime import MultiWorkspaceCoordinator, WorkspaceSessionRuntime
from cyt_mcp.stubs import StubListTransform, is_wire_tool_denied
from cyt_mcp.tool_list_notify import ToolListChangedMiddleware

# --------------------------------------------------------------------------- deny on tools/call


def _gateway_with_backend(
    server_key: str,
    deny: tuple[str, ...],
) -> tuple[FastMCP[Any], ConfigHolder, list[str]]:
    calls: list[str] = []
    backend: FastMCP[Any] = FastMCP(server_key)

    @backend.tool
    def delete_repo() -> str:
        calls.append("delete_repo")
        return "deleted"

    @backend.tool
    def read_file() -> str:
        calls.append("read_file")
        return "content"

    server: FastMCP[Any] = FastMCP("cyt-mcp-usr")
    server.mount(backend, namespace=server_key)
    holder = ConfigHolder(
        sample_aggregator_config(mcp_servers={server_key: {"command": "x"}}, mcp_deny=deny),
    )
    server.add_transform(StubListTransform(RuntimeToolCache(), config_holder=holder))
    return server, holder, calls


async def test_denied_tool_is_hidden_and_not_callable() -> None:
    server, _holder, calls = _gateway_with_backend("srv", ("srv/delete_repo",))

    names = {tool.name for tool in await server.list_tools()}
    assert names == {"srv_read_file"}

    with pytest.raises(NotFoundError):
        await server.call_tool("srv_delete_repo", {})
    assert calls == []

    await server.call_tool("srv_read_file", {})
    assert calls == ["read_file"]


async def test_deny_added_at_runtime_blocks_already_mounted_backend() -> None:
    server, holder, calls = _gateway_with_backend("srv", ())
    await server.call_tool("srv_delete_repo", {})
    assert calls == ["delete_repo"]

    # A permissions reload only swaps the deny list; the backend proxy stays mounted.
    holder.config = replace(holder.config, mcp_deny=("srv",))
    with pytest.raises(NotFoundError):
        await server.call_tool("srv_delete_repo", {})
    with pytest.raises(NotFoundError):
        await server.call_tool("srv_read_file", {})
    assert calls == ["delete_repo"]


async def test_deny_matches_server_key_containing_underscore() -> None:
    server, _holder, calls = _gateway_with_backend("my_srv", ("my_srv/delete_repo",))

    names = {tool.name for tool in await server.list_tools()}
    assert names == {"my_srv_read_file"}
    with pytest.raises(NotFoundError):
        await server.call_tool("my_srv_delete_repo", {})
    assert calls == []


def test_is_wire_tool_denied_never_blocks_the_search_tool() -> None:
    assert is_wire_tool_denied("get-tool-definitions", ("get-tool-definitions", "srv")) is False
    assert is_wire_tool_denied("srv_tool", ()) is False
    assert is_wire_tool_denied("srv_tool", ("other",), ["srv"]) is False
    assert is_wire_tool_denied("srv_tool", ("srv/*",), ["srv"]) is True


def test_server_deny_does_not_cover_a_longer_server_key() -> None:
    # Denying server "a" must not block server "a_b" (its wire names also start with "a_").
    keys = ["a", "a_b"]
    assert is_wire_tool_denied("a_b_tool", ("a",), keys) is False
    assert is_wire_tool_denied("a_tool", ("a",), keys) is True
    assert is_wire_tool_denied("a_b_tool", ("a_b",), keys) is True
    # A name outside the configured keys still matches rules by their server prefix.
    assert is_wire_tool_denied("gone_srv_tool", ("gone_srv",), keys) is True


# --------------------------------------------------------------------------- backend mounting


def test_concurrent_mount_calls_mount_each_backend_once(monkeypatch: pytest.MonkeyPatch) -> None:
    import cyt_mcp.backends as backends

    created: list[str] = []
    barrier = threading.Barrier(2)

    def _create_proxy(config: dict[str, Any], **_kwargs: object) -> FastMCP[Any]:
        name = next(iter(config["mcpServers"]))
        created.append(name)
        time.sleep(0.05)  # hold the window open for the other thread
        return FastMCP(name)

    monkeypatch.setattr(backends, "create_proxy", _create_proxy)
    server: FastMCP[Any] = FastMCP("t")
    specs = {"alpha": {"command": "x"}, "beta": {"command": "y"}}

    def _mount() -> None:
        barrier.wait(timeout=5)
        backends.ensure_backend_servers_mounted(server, specs)

    threads = [threading.Thread(target=_mount) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)

    assert sorted(created) == ["alpha", "beta"]
    assert backends.mounted_backend_server_names(server) == {"alpha", "beta"}


# --------------------------------------------------------------------------- disk I/O off the loop


def test_hydrate_only_if_empty_keeps_fresher_live_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cyt_mcp.catalog_build as catalog_build

    config = sample_aggregator_config(mcp_servers={"srv": {"command": "x"}})
    monkeypatch.setattr(
        catalog_build,
        "_catalog_tools_from_disk",
        lambda _config: [{"name": "srv_stale", "inputSchema": {"type": "object"}}],
    )
    monkeypatch.setattr(catalog_build, "_catalog_tools_from_registry", lambda _config: [])

    live = RuntimeToolCache()
    live.replace([{"name": "srv_live"}], search_index={"srv_live": {"name": "srv_live"}})
    assert catalog_build.hydrate_runtime_cache(live, config, only_if_empty=True) is True
    assert [entry["name"] for entry in live.snapshot()] == ["srv_live"]

    empty = RuntimeToolCache()
    assert catalog_build.hydrate_runtime_cache(empty, config, only_if_empty=True) is True
    assert [entry["name"] for entry in empty.snapshot()] == ["srv_stale"]

    assert catalog_build.hydrate_runtime_cache(live, config) is True
    assert [entry["name"] for entry in live.snapshot()] == ["srv_stale"]


async def test_refresh_persists_catalog_off_the_event_loop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cyt_mcp.catalog_build as catalog_build

    config = sample_aggregator_config(mcp_servers={"srv": {"command": "x"}})
    cache = RuntimeToolCache()
    loop_thread = threading.get_ident()
    persisted_on: list[int] = []
    ticks = 0

    def _slow_persist(*_args: object, **_kwargs: object) -> bool:
        persisted_on.append(threading.get_ident())
        time.sleep(0.2)
        return True

    async def _ticker() -> None:
        nonlocal ticks
        while True:
            await asyncio.sleep(0.01)
            ticks += 1

    monkeypatch.setattr(catalog_build, "_list_backend_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        catalog_build,
        "build_catalog_from_tools",
        lambda *_a, **_k: ([{"name": "srv_tool", "server_key": "srv"}], {}),
    )
    monkeypatch.setattr(catalog_build, "persist_runtime_cache_to_disk", _slow_persist)
    monkeypatch.setattr("cyt_mcp.hook_daemon_push.schedule_catalog_push", lambda *_a, **_k: None)
    monkeypatch.setattr("cyt_mcp.backends.ensure_backend_servers_mounted", lambda *_a, **_k: [])

    server: FastMCP[Any] = FastMCP("t")
    ticker = asyncio.create_task(_ticker())
    try:
        await catalog_build.refresh_catalog_cache(server, cache, config, force=True)
    finally:
        ticker.cancel()

    assert persisted_on and persisted_on[0] != loop_thread
    assert ticks >= 5  # the loop kept running during the slow write


# --------------------------------------------------------------------------- workspace canonicalisation


def _coordinator(
    config: AggregatorConfig,
    workspace_root: Path,
) -> tuple[MultiWorkspaceCoordinator, WorkspaceSessionRuntime]:
    bootstrap = WorkspaceSessionRuntime(
        workspace_root=workspace_root,
        config=config,
        cache=RuntimeToolCache(),
        config_holder=ConfigHolder(config),
    )
    coordinator = MultiWorkspaceCoordinator(
        MagicMock(),
        bootstrap,
        agent=config.agent,
        aggregator_path=None,
    )
    return coordinator, bootstrap


async def test_bind_session_resolves_git_root_once_per_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt_mcp.session_runtime import reset_canonical_workspace_cache

    reset_canonical_workspace_cache()
    workspace = tmp_path / "repo"
    nested = workspace / "pkg"
    nested.mkdir(parents=True)
    git_calls: list[Path] = []

    def _git_toplevel(path: Path) -> Path | None:
        git_calls.append(path)
        return workspace.resolve()

    # cyt-mcp canonicalizes via the hook-side ``.git`` walk (cyt_client.rules_file).
    monkeypatch.setattr("cyt_client.rules_file.canonical_workspace_root", _git_toplevel)
    monkeypatch.setenv("CYT_WORKSPACE", str(nested))
    config = sample_aggregator_config(workspace_root=workspace)
    coordinator, bootstrap = _coordinator(config, workspace)
    startup_calls = len(git_calls)

    for index in range(5):
        runtime = await coordinator.bind_session(MagicMock(), session_key=f"s{index}")
        assert runtime is bootstrap

    # One spawn for the CYT_WORKSPACE path; every later bind is served from the cache.
    assert len(git_calls) - startup_calls <= 1
    reset_canonical_workspace_cache()


# --------------------------------------------------------------------------- tools/list_changed


async def test_workspace_runtime_push_context_carries_list_changed_middleware(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cyt_mcp.hook_daemon_push as push_mod
    from cyt_mcp.session_runtime import reset_canonical_workspace_cache

    reset_canonical_workspace_cache()
    bootstrap_root = tmp_path / "bootstrap"
    other_root = tmp_path / "other"
    bootstrap_root.mkdir()
    other_root.mkdir()
    monkeypatch.setattr("cyt.tiers.config.resolve_git_toplevel", lambda path: path)
    monkeypatch.setattr(push_mod, "_push_contexts", {})
    other_config = sample_aggregator_config(workspace_root=other_root)
    monkeypatch.setattr(
        "cyt_mcp.session_runtime.load_aggregator_config",
        lambda **_kwargs: other_config,
    )
    monkeypatch.setattr("cyt_mcp.session_runtime.hydrate_runtime_cache", lambda *_a, **_k: False)
    monkeypatch.setattr(
        "cyt_mcp.session_runtime.ensure_backend_servers_mounted",
        lambda *_a, **_k: [],
    )

    async def _refresh(_server: object, cache: RuntimeToolCache, *_a: object, **_k: object) -> None:
        cache.replace([{"name": "srv_tool"}])

    monkeypatch.setattr("cyt_mcp.session_runtime.refresh_catalog_cache", _refresh)

    config = sample_aggregator_config(workspace_root=bootstrap_root)
    coordinator, bootstrap = _coordinator(config, bootstrap_root)
    middleware = ToolListChangedMiddleware(MagicMock(), bootstrap.cache, bootstrap.config_holder)
    session = MagicMock()
    session.send_tool_list_changed = AsyncMock()
    middleware._sessions["sess"] = session
    coordinator.list_changed_middleware = middleware

    runtime = await coordinator.ensure_runtime(other_root)
    assert runtime is not bootstrap
    context = push_mod._push_contexts[push_mod._instance_key(other_config)]
    assert context.list_changed_middleware is middleware

    await asyncio.gather(*coordinator._background_tasks)
    # The bootstrap cache is still empty; the refreshed workspace cache is what counts.
    assert bootstrap.cache.snapshot() == []
    session.send_tool_list_changed.assert_awaited_once()
    reset_canonical_workspace_cache()


def _notify_middleware(cache: RuntimeToolCache) -> ToolListChangedMiddleware:
    holder = ConfigHolder(sample_aggregator_config())
    return ToolListChangedMiddleware(MagicMock(), cache, holder)


@pytest.mark.parametrize("error", [anyio.ClosedResourceError, anyio.BrokenResourceError])
async def test_notify_all_sessions_prunes_closed_sessions(
    error: type[Exception],
    caplog: pytest.LogCaptureFixture,
) -> None:
    cache = RuntimeToolCache()
    cache.replace([{"name": "srv_tool"}])
    middleware = _notify_middleware(cache)
    dead = MagicMock()
    dead.send_tool_list_changed = AsyncMock(side_effect=error())
    alive = MagicMock()
    alive.send_tool_list_changed = AsyncMock()
    middleware._sessions.update({"dead": dead, "alive": alive})

    with caplog.at_level(logging.WARNING, logger="cyt_mcp.tool_list_notify"):
        await middleware.notify_all_sessions()
        await middleware.notify_all_sessions()

    assert list(middleware._sessions) == ["alive"]
    assert dead.send_tool_list_changed.await_count == 1
    assert alive.send_tool_list_changed.await_count == 2
    assert caplog.records == []


async def test_notify_all_sessions_gates_on_the_changed_cache() -> None:
    middleware = _notify_middleware(RuntimeToolCache())  # empty bootstrap cache
    session = MagicMock()
    session.send_tool_list_changed = AsyncMock()
    middleware._sessions["sess"] = session

    await middleware.notify_all_sessions()
    session.send_tool_list_changed.assert_not_awaited()

    runtime_cache = RuntimeToolCache()
    runtime_cache.replace([{"name": "srv_tool"}])
    await middleware.notify_all_sessions(cache=runtime_cache)
    session.send_tool_list_changed.assert_awaited_once()


# --------------------------------------------------------------------------- tool-use feedback


async def test_tool_use_feedback_uses_active_config_server_keys() -> None:
    from cyt_mcp.tool_use_feedback_middleware import ToolUseFeedbackMiddleware

    config = sample_aggregator_config(agent="claude", mcp_servers={"my_srv": {"command": "x"}})
    cache = RuntimeToolCache()
    cache.replace([{"name": "my_srv_do_it", "inputSchema": {"type": "object"}}])
    middleware = ToolUseFeedbackMiddleware(MagicMock(), cache, ConfigHolder(config), config=config)
    context = MagicMock()
    context.message = CallToolRequestParams(name="my_srv_do_it", arguments={})
    call_next = AsyncMock(return_value=ToolResult(content=[TextContent(type="text", text="ok")]))
    scheduled: list[dict[str, Any]] = []

    with (
        patch(
            "cyt_mcp.tool_use_feedback_middleware.schedule_tool_use_feedback",
            side_effect=lambda **kwargs: scheduled.append(kwargs),
        ),
        patch("cyt_mcp.config.load_known_mcp_server_keys") as load_keys,
        patch("cyt_mcp.config._load_unified_mcp_servers") as load_servers,
    ):
        await middleware.on_call_tool(context, call_next)

    load_keys.assert_not_called()
    load_servers.assert_not_called()
    assert scheduled[0]["mcp_server"] == "my_srv"
    assert scheduled[0]["bare_tool_name"] == "do_it"
