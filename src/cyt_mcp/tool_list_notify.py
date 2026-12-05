"""Send MCP ``notifications/tools/list_changed`` after session (re)start.

Cursor reload spawns a new cyt-mcp process and may call ``tools/list`` before
backend proxy subprocesses are ready. FastMCP already advertises
``tools.listChanged``; this middleware refreshes the runtime catalog once the
session is live and notifies the client to re-fetch the tool list.
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import anyio
from fastmcp import FastMCP
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from mcp.server.session import ServerSession
from mcp.types import InitializeRequest, InitializeResult

from cyt_mcp.config_holder import ConfigHolder
from cyt_mcp.runtime_cache import RuntimeToolCache
from cyt_mcp.session_runtime import MultiWorkspaceCoordinator

logger = logging.getLogger(__name__)

DEFAULT_NOTIFY_ATTEMPTS = 12
DEFAULT_NOTIFY_DELAY_S = 0.25


class ToolListChangedMiddleware(Middleware):
    """Refresh backend catalog after initialize and notify clients to re-list tools."""

    def __init__(
        self,
        server: FastMCP,
        cache: RuntimeToolCache,
        config_holder: ConfigHolder,
        *,
        coordinator: MultiWorkspaceCoordinator | None = None,
        notify_attempts: int = DEFAULT_NOTIFY_ATTEMPTS,
        notify_delay_s: float = DEFAULT_NOTIFY_DELAY_S,
    ) -> None:
        self._server = server
        self._cache = cache
        self._config_holder = config_holder
        self._coordinator = coordinator
        self._notify_attempts = max(1, notify_attempts)
        self._notify_delay_s = max(0.0, notify_delay_s)
        self._pending: set[str] = set()
        self._notify_tasks: set[asyncio.Task[None]] = set()
        self._sessions: dict[str, ServerSession] = {}

    async def on_initialize(
        self,
        context: MiddlewareContext[InitializeRequest],
        call_next: CallNext[InitializeRequest, InitializeResult | None],
    ) -> InitializeResult | None:
        result = await call_next(context)
        self._schedule_notify(context)
        return result

    def _schedule_notify(self, context: MiddlewareContext[Any]) -> None:
        fastmcp_ctx = context.fastmcp_context
        if fastmcp_ctx is None or fastmcp_ctx.session is None:
            return
        session_key = fastmcp_ctx.session_id or str(id(fastmcp_ctx.session))
        if session_key in self._pending:
            return
        self._pending.add(session_key)
        task = asyncio.create_task(
            self._notify_when_ready(fastmcp_ctx.session, session_key=session_key),
            name="cyt-mcp-tool-list-changed",
        )
        self._notify_tasks.add(task)
        task.add_done_callback(self._notify_tasks.discard)

    async def _notify_when_ready(self, session: ServerSession, *, session_key: str) -> None:
        try:
            self._sessions[session_key] = session
            bootstrap_count = len(self._cache.snapshot())
            if bootstrap_count > 0:
                await session.send_tool_list_changed()
                logger.info(
                    "cyt-mcp: sent notifications/tools/list_changed tool_count=%d (cached bootstrap)",
                    bootstrap_count,
                )
                return
            if self._coordinator is not None:
                runtime = await self._coordinator.bind_session(session, session_key=session_key)
            else:
                runtime = None
            active_cache = runtime.cache if runtime is not None else self._cache
            from cyt_mcp.catalog_build import wait_for_catalog_cache_ready

            previous_count = -1
            for attempt in range(self._notify_attempts):
                tool_count = len(active_cache.snapshot())
                if tool_count == 0:
                    tool_count = await wait_for_catalog_cache_ready(
                        active_cache,
                        max_wait_seconds=None,
                    )
                stable = tool_count > 0 and tool_count == previous_count
                previous_count = tool_count
                if stable or attempt == self._notify_attempts - 1:
                    if tool_count > 0:
                        await session.send_tool_list_changed()
                        logger.info(
                            "cyt-mcp: sent notifications/tools/list_changed tool_count=%d attempt=%d",
                            tool_count,
                            attempt + 1,
                        )
                    return
                if self._notify_delay_s:
                    await asyncio.sleep(self._notify_delay_s)
        except Exception as exc:
            logger.warning("cyt-mcp: failed to send tools/list_changed: %s", exc)
        finally:
            self._pending.discard(session_key)

    async def _refresh_and_notify(self, session: ServerSession, *, session_key: str) -> None:
        """Background catalog refresh after an immediate bootstrap list_changed."""
        try:
            if self._coordinator is not None:
                runtime = await self._coordinator.bind_session(session, session_key=session_key)
            else:
                runtime = None
            active_cache = runtime.cache if runtime is not None else self._cache
            from cyt_mcp.catalog_build import wait_for_catalog_cache_ready

            previous_count = len(active_cache.snapshot())
            for attempt in range(self._notify_attempts):
                tool_count = len(active_cache.snapshot())
                if tool_count == 0:
                    tool_count = await wait_for_catalog_cache_ready(
                        active_cache,
                        max_wait_seconds=None,
                    )
                stable = tool_count > 0 and tool_count == previous_count
                previous_count = tool_count
                if stable or attempt == self._notify_attempts - 1:
                    if tool_count > 0:
                        await session.send_tool_list_changed()
                    return
                if self._notify_delay_s:
                    await asyncio.sleep(self._notify_delay_s)
        except Exception as exc:
            logger.warning("cyt-mcp: background tools/list_changed failed: %s", exc)

    async def notify_all_sessions(self, *, cache: RuntimeToolCache | None = None) -> None:
        """Notify every live MCP session that the tool list changed.

        *cache* is the catalog that changed (a workspace runtime's, or the bootstrap one when
        omitted); nothing is sent while it is still empty.
        """
        changed = cache if cache is not None else self._cache
        if len(changed.snapshot()) == 0:
            return
        for session_key, session in list(self._sessions.items()):
            try:
                await session.send_tool_list_changed()
                logger.info("cyt-mcp: sent notifications/tools/list_changed (permissions reload)")
            except (anyio.ClosedResourceError, anyio.BrokenResourceError):
                # The client went away (HTTP reconnect): forget it instead of retrying forever.
                self._sessions.pop(session_key, None)
            except Exception as exc:
                logger.warning("cyt-mcp: failed to send tools/list_changed: %s", exc)


async def notify_all_sessions_list_changed(
    middleware: ToolListChangedMiddleware,
    *,
    cache: RuntimeToolCache | None = None,
) -> None:
    """Notify every live MCP session that the tool list changed."""
    await middleware.notify_all_sessions(cache=cache)


def register_tool_list_changed_middleware(
    server: FastMCP,
    cache: RuntimeToolCache,
    config_holder: ConfigHolder,
    *,
    coordinator: MultiWorkspaceCoordinator | None = None,
) -> ToolListChangedMiddleware:
    middleware = ToolListChangedMiddleware(
        server,
        cache,
        config_holder,
        coordinator=coordinator,
    )
    server.add_middleware(middleware)
    return middleware
