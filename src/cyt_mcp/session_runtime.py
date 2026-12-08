"""Per-session / per-workspace cyt-mcp runtime state for multi-window Cursor."""

from __future__ import annotations

import asyncio
import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import unquote, urlparse

from fastmcp import FastMCP
from mcp.server.session import ServerSession

from cyt_client.agent import CLAUDE_PROJECT_DIR_ENV
from cyt_mcp.backends import ensure_backend_servers_mounted, mounted_backend_server_names
from cyt_mcp.catalog_build import hydrate_runtime_cache, refresh_catalog_cache
from cyt_mcp.config import AggregatorConfig, load_aggregator_config
from cyt_mcp.config_holder import ConfigHolder
from cyt_mcp.runtime_cache import RuntimeToolCache
from cyt_mcp.tool_identity import tool_name_allowed_for_servers
from cyt_mcp.workspace_root import uses_claude_project_dir

if TYPE_CHECKING:
    from cyt_mcp.tool_list_notify import ToolListChangedMiddleware

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class WorkspaceSessionRuntime:
    workspace_root: Path
    config: AggregatorConfig
    cache: RuntimeToolCache
    config_holder: ConfigHolder


def root_uri_to_path(uri: str) -> Path | None:
    text = str(uri or "").strip()
    if not text:
        return None
    if len(text) >= 2 and text[1] == ":":
        try:
            return Path(unquote(text))
        except OSError:
            return None
    parsed = urlparse(text)
    if parsed.scheme in ("", "file"):
        raw_path = unquote(parsed.path if parsed.scheme == "file" else text)
        if not raw_path:
            return None
        if len(raw_path) >= 3 and raw_path[0] == "/" and raw_path[2] == ":":
            raw_path = raw_path[1:]
        try:
            return Path(raw_path)
        except OSError:
            return None
    return None


# Canonical workspace per input path. Resolving one walks the filesystem for ``.git``, and
# every tools/list and tools/call asks several times.
_canonical_cache: dict[str, Path] = {}
_canonical_cache_lock = threading.Lock()


def reset_canonical_workspace_cache() -> None:
    with _canonical_cache_lock:
        _canonical_cache.clear()


def _canonical_workspace(path: Path) -> Path | None:
    # Same canonicalizer as the bootstrap ``--workspace`` path (cli / config), so a
    # subfolder resolves to the same git root whichever way it arrives.
    from cyt_mcp.workspace_root import canonical_workspace_root

    cache_key = str(path)
    with _canonical_cache_lock:
        cached = _canonical_cache.get(cache_key)
    if cached is not None:
        return cached
    canonical = canonical_workspace_root(path)
    if canonical is None:
        return None
    with _canonical_cache_lock:
        _canonical_cache[cache_key] = canonical
        # The result is its own canonical form; callers pass it straight back in.
        _canonical_cache.setdefault(str(canonical), canonical)
    return canonical


async def _canonical_workspace_async(path: Path) -> Path | None:
    """Like :func:`_canonical_workspace`, with the first (git) resolution off the event loop."""
    with _canonical_cache_lock:
        cached = _canonical_cache.get(str(path))
    if cached is not None:
        return cached
    return await asyncio.to_thread(_canonical_workspace, path)


def _resolve_fallback_workspace(fallback: Path) -> Path | None:
    return _canonical_workspace(fallback)


async def resolve_session_workspace_root(
    session: ServerSession,
    *,
    fallback: Path | None,
    agent: str | None = None,
) -> Path | None:
    # Do NOT call session.list_roots() here. Cursor's shared MCP host returns roots
    # asynchronously and may include multiple workspaces in one response; late or
    # orphaned JSON-RPC replies corrupt the stdio stream (unknown request ID /
    # Connection closed). Per-window workspace comes from CYT_WORKSPACE / bootstrap.
    # Claude Code: CLAUDE_PROJECT_DIR first (same order as the bootstrap resolver), since
    # an inherited CYT_WORKSPACE is often stale.
    _ = session
    env_keys = ["CYT_WORKSPACE"]
    if uses_claude_project_dir(agent):
        env_keys.insert(0, CLAUDE_PROJECT_DIR_ENV)
    for key in env_keys:
        env_ws = str(os.environ.get(key) or "").strip()
        if not env_ws:
            continue
        canonical = await _canonical_workspace_async(Path(env_ws))
        if canonical is not None:
            return canonical
    if fallback is not None:
        return await asyncio.to_thread(_resolve_fallback_workspace, fallback)
    return None


def tool_belongs_to_runtime(tool_name: str, runtime: WorkspaceSessionRuntime) -> bool:
    return tool_name_allowed_for_servers(tool_name, list(runtime.config.mcp_servers.keys()))


class MultiWorkspaceCoordinator:
    """Bind MCP sessions to workspace-specific catalogs within one cyt-mcp process."""

    def __init__(
        self,
        server: FastMCP,
        bootstrap: WorkspaceSessionRuntime,
        *,
        agent: str,
        aggregator_path: Path | None,
    ) -> None:
        self._server = server
        self._bootstrap = bootstrap
        self._agent = agent
        self._aggregator_path = aggregator_path
        self._lock = threading.Lock()
        self._async_lock = asyncio.Lock()
        self._runtimes: dict[str, WorkspaceSessionRuntime] = {}
        self._session_bindings: dict[str, str] = {}
        self._mounted_servers: set[str] = set()
        self._background_tasks: set[asyncio.Task[None]] = set()
        # Set by build_aggregator; workspace runtimes notify their sessions through it.
        self.list_changed_middleware: ToolListChangedMiddleware | None = None
        self._bootstrap_key = self._runtime_key(bootstrap.workspace_root)
        if self._bootstrap_key is not None:
            self._runtimes[self._bootstrap_key] = bootstrap

    @property
    def bootstrap(self) -> WorkspaceSessionRuntime:
        return self._bootstrap

    @property
    def server(self) -> FastMCP:
        return self._server

    @staticmethod
    def _runtime_key(workspace_root: Path | None) -> str | None:
        if workspace_root is None:
            return None
        canonical = _canonical_workspace(workspace_root) or workspace_root
        try:
            return str(canonical.expanduser().resolve())
        except OSError:
            return str(workspace_root)

    def ensure_backends_mounted(self, mcp_servers: dict[str, Any]) -> list[str]:
        """Mount backend MCP proxies on first tools/call or catalog refresh."""
        degraded = ensure_backend_servers_mounted(self._server, mcp_servers)
        self._mounted_servers = mounted_backend_server_names(self._server)
        return degraded

    def _bootstrap_covers(self, workspace_root: Path) -> bool:
        session_key = self._runtime_key(workspace_root)
        return session_key is not None and self._bootstrap_key == session_key

    def runtime_for_session_key(self, session_key: str) -> WorkspaceSessionRuntime:
        ws_key = self._session_bindings.get(session_key)
        if ws_key is not None:
            runtime = self._runtimes.get(ws_key)
            if runtime is not None:
                return runtime
        return self._bootstrap

    async def bind_session(
        self,
        session: ServerSession,
        *,
        session_key: str,
    ) -> WorkspaceSessionRuntime:
        if self._bootstrap.config.catalog_scope == "user":
            self._session_bindings[session_key] = "user"
            return self._bootstrap
        fallback = self._bootstrap.config.workspace_root
        workspace_root = await resolve_session_workspace_root(
            session,
            fallback=fallback,
            agent=self._agent,
        )
        if workspace_root is None or self._bootstrap_covers(workspace_root):
            runtime = self._bootstrap
            binding_key = self._bootstrap_key or "bootstrap"
            self._session_bindings[session_key] = binding_key
            return runtime
        runtime = await self.ensure_runtime(workspace_root)
        binding_key = self._runtime_key(runtime.workspace_root) or str(runtime.workspace_root)
        self._session_bindings[session_key] = binding_key
        return runtime

    def _load_workspace_runtime(self, workspace_root: Path) -> WorkspaceSessionRuntime:
        """Read config and the disk catalog for a workspace (blocking file I/O)."""
        config = load_aggregator_config(
            agent=self._agent,
            aggregator_path=self._aggregator_path,
            workspace_folder=workspace_root,
        )
        cache = RuntimeToolCache()
        hydrate_runtime_cache(cache, config)
        return WorkspaceSessionRuntime(
            workspace_root=workspace_root,
            config=config,
            cache=cache,
            config_holder=ConfigHolder(config),
        )

    def _activate_workspace_runtime(
        self,
        runtime: WorkspaceSessionRuntime,
        key: str,
    ) -> WorkspaceSessionRuntime:
        self.ensure_backends_mounted(runtime.config.mcp_servers)
        self._register_push_context(runtime)
        with self._lock:
            self._runtimes[key] = runtime
        self._schedule_runtime_background_refresh(runtime.cache, runtime.config, key)
        return runtime

    def _create_workspace_runtime(
        self,
        workspace_root: Path,
        key: str,
    ) -> WorkspaceSessionRuntime:
        return self._activate_workspace_runtime(self._load_workspace_runtime(workspace_root), key)

    def _schedule_runtime_background_refresh(
        self,
        cache: RuntimeToolCache,
        config: AggregatorConfig,
        key: str,
    ) -> None:
        async def _background_runtime_refresh() -> None:
            try:
                await refresh_catalog_cache(self._server, cache, config, force=True)
                from cyt_mcp.hook_daemon_push import _instance_key, _push_contexts
                from cyt_mcp.tool_list_notify import notify_all_sessions_list_changed

                ctx_key = _instance_key(config)
                ctx = _push_contexts.get(ctx_key)
                middleware = (
                    ctx.list_changed_middleware if ctx is not None else None
                ) or self.list_changed_middleware
                if middleware is not None:
                    await notify_all_sessions_list_changed(middleware, cache=cache)
            except Exception as exc:
                logger.warning("cyt-mcp workspace runtime refresh failed: %s", exc)

        task = asyncio.create_task(
            _background_runtime_refresh(),
            name=f"cyt-mcp-runtime-refresh-{key}",
        )
        self._background_tasks.add(task)
        task.add_done_callback(self._background_tasks.discard)

    async def ensure_runtime(self, workspace_root: Path) -> WorkspaceSessionRuntime:
        if self._bootstrap_covers(workspace_root):
            return self._bootstrap
        key = self._runtime_key(workspace_root)
        if key is None:
            return self._bootstrap
        existing = self._runtimes.get(key)
        if existing is not None:
            return existing
        async with self._async_lock:
            existing = self._runtimes.get(key)
            if existing is not None:
                return existing
            runtime = await asyncio.to_thread(self._load_workspace_runtime, workspace_root)
            return self._activate_workspace_runtime(runtime, key)

    def _register_push_context(self, runtime: WorkspaceSessionRuntime) -> None:
        from cyt_mcp.hook_daemon_push import (
            PushContext,
            _instance_key,
            _push_contexts,
            register_push_context,
        )

        key = _instance_key(runtime.config_holder.config)
        existing = _push_contexts.get(key)
        register_push_context(
            PushContext(
                config_holder=runtime.config_holder,
                cache=runtime.cache,
                server=self._server,
                list_changed_middleware=(
                    existing.list_changed_middleware
                    if existing is not None and existing.list_changed_middleware is not None
                    else self.list_changed_middleware
                ),
            ),
        )

    async def refresh_runtime_catalog(self, runtime: WorkspaceSessionRuntime) -> None:
        await refresh_catalog_cache(self._server, runtime.cache, runtime.config)

    def session_keys_for_workspace(self, workspace_root: Path) -> list[str]:
        target = str(workspace_root.expanduser().resolve())
        return [key for key, ws in self._session_bindings.items() if ws == target]
