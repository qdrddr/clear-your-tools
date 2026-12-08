"""``cyt-mcp`` CLI entry point."""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
from collections.abc import Callable, Coroutine
from dataclasses import replace
from pathlib import Path
from typing import Any, cast

from fastmcp import FastMCP

from cyt.pruners.token_stats import format_catalog_token_line
from cyt_mcp.aggregator import build_aggregator
from cyt_mcp.catalog_export import (
    backend_full_catalog,
    backend_hook_catalog,
    catalog_token_stats,
    frontend_stubs,
    tool_dicts_from_backend_payload,
    tool_dicts_from_frontend_payload,
)
from cyt_mcp.config import AggregatorConfig, load_aggregator_config
from cyt_mcp.config_holder import ConfigHolder
from cyt_mcp.runtime_cache import RuntimeToolCache
from cyt_mcp.search import lookup_tool_definition
from cyt_mcp.tool_list_notify import ToolListChangedMiddleware
from cyt_mcp.transport import refresh_runtime_cache

logger = logging.getLogger(__name__)

CatalogSource = str
BackgroundCatalogRefreshFn = Callable[..., Coroutine[Any, Any, None]]


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="cyt-mcp")
    parser.add_argument("--agent", help="Agent harness (cursor, claude, codex)")
    parser.add_argument(
        "--transport",
        choices=("stdio", "http"),
        help="Frontend MCP transport (default from mcp-aggregator.yaml)",
    )
    parser.add_argument(
        "--config",
        type=Path,
        default=None,
        help="Path to mcp-aggregator.yaml",
    )
    parser.add_argument(
        "--workspace",
        type=str,
        default=None,
        metavar="PATH",
        help=(
            "Full absolute consumer workspace path, or ${workspaceFolder} from agent MCP config. "
            "Defaults to CYT_WORKSPACE / CYT_SHELL_WORKSPACE when unset."
        ),
    )
    sub = parser.add_subparsers(dest="command")

    permissions = sub.add_parser(
        "permissions",
        help="Manage MCP permissions (alias for cyt permissions)",
    )
    from cyt.permissions.cli import _configure_permissions_parser

    _configure_permissions_parser(permissions)

    catalog = sub.add_parser("catalog", help="Export full tool catalog JSON")
    catalog.add_argument("--agent", help="Agent harness")
    catalog.add_argument("--json", action="store_true", help="Print JSON to stdout")
    catalog.add_argument("--config", type=Path, default=None)
    catalog.add_argument(
        "--source",
        choices=("backend", "frontend", "both"),
        default="backend",
        help="Export backend hook catalog, frontend stubs, or both (default: backend)",
    )
    catalog.add_argument(
        "--full",
        action="store_true",
        help="Backend export uses full search_index definitions (outputSchema, meta, etc.)",
    )
    catalog.add_argument(
        "--tokens",
        action="store_true",
        help="Print compact-JSON token summary to stderr",
    )

    search = sub.add_parser("search", help="Look up a full backend tool definition")
    search.add_argument("tool_name", help="Backend cyt-mcp tool name")
    search.add_argument("--agent", help="Agent harness")
    search.add_argument("--json", action="store_true", help="Print JSON to stdout")
    search.add_argument("--config", type=Path, default=None)

    auth = sub.add_parser(
        "auth",
        help="Sign in to remote MCP servers that need OAuth (browser login)",
    )
    auth_sub = auth.add_subparsers(dest="auth_command", required=True)
    login = auth_sub.add_parser("login", help="Open a browser and sign in to a server")
    login.add_argument("server", nargs="?", help="Server name (default: every server needing it)")
    login.add_argument("--agent", help="Agent harness")
    login.add_argument("--config", type=Path, default=None)
    login.add_argument("--timeout", type=float, default=300.0, help="Seconds to wait for login")
    login.add_argument("--auto", action="store_true", help=argparse.SUPPRESS)
    status = auth_sub.add_parser("status", help="Show sign-in state of remote servers")
    status.add_argument("--agent", help="Agent harness")
    status.add_argument("--config", type=Path, default=None)
    status.add_argument("--json", action="store_true", help="Print JSON to stdout")
    logout = auth_sub.add_parser("logout", help="Forget stored tokens for a server")
    logout.add_argument("server", help="Server name")
    logout.add_argument("--agent", help="Agent harness")
    logout.add_argument("--config", type=Path, default=None)

    trust = sub.add_parser(
        "trust",
        help="Approve this workspace's MCP server definitions (see CYT_MCP_WORKSPACE_TRUST)",
    )
    trust.add_argument("--agent", help="Agent harness")
    trust.add_argument("--config", type=Path, default=None)
    trust.add_argument("--status", action="store_true", help="Only report whether it is approved")
    return parser


def _describe_backend(spec: object) -> str:
    if not isinstance(spec, dict):
        return "(invalid entry)"
    url = spec.get("url") or spec.get("serverUrl") or spec.get("httpUrl")
    if url:
        return str(url)
    args = spec.get("args")
    parts = [str(spec.get("command") or "")]
    if isinstance(args, list):
        parts.extend(str(item) for item in args)
    return " ".join(part for part in parts if part)


def _run_trust(config: AggregatorConfig, *, status_only: bool) -> int:
    from cyt_mcp.config import (
        _load_mcp_server_defs_payload,
        _resolve_workspace_server_defs_path,
        is_workspace_defs_trusted,
        trust_workspace_defs,
    )

    defs_path = _resolve_workspace_server_defs_path(config.agent, config.workspace_root)
    if defs_path is None:
        print("No workspace MCP server definitions found.", file=sys.stderr)
        return 1
    if status_only:
        trusted = is_workspace_defs_trusted(defs_path)
        print(f"{defs_path}: {'approved' if trusted else 'not approved'}", file=sys.stderr)
        return 0 if trusted else 1
    try:
        servers = _load_mcp_server_defs_payload(defs_path).get("mcpServers")
    except (OSError, ValueError) as exc:
        print(f"Cannot read {defs_path}: {exc}", file=sys.stderr)
        return 1
    for name, spec in (servers if isinstance(servers, dict) else {}).items():
        print(f"  {name}: {_describe_backend(spec)}", file=sys.stderr)
    if not trust_workspace_defs(defs_path):
        print(f"Cannot read {defs_path}", file=sys.stderr)
        return 1
    print(f"Approved {defs_path}", file=sys.stderr)
    return 0


async def _run_auth_status(config: AggregatorConfig, *, as_json: bool) -> int:
    from cyt_mcp import oauth

    rows = await oauth.run_status(config.mcp_servers)
    if as_json:
        print(json.dumps(rows, indent=2))
        return 0
    if not rows:
        print("No remote MCP servers configured.", file=sys.stderr)
    for row in rows:
        if not row["oauth"]:
            state = "static credentials"
        elif row["signed_in"]:
            state = "signed in"
        else:
            state = "not signed in"
        print(f"{row['server']}: {state}  ({row['url']})")
    return 0


async def _run_auth(config: AggregatorConfig, args: argparse.Namespace) -> int:
    from cyt_mcp import oauth

    command = str(args.auth_command)
    if command == "status":
        return await _run_auth_status(config, as_json=bool(getattr(args, "json", False)))

    remote = oauth.remote_specs(config.mcp_servers)
    raw_name = getattr(args, "server", None)
    name: str | None = str(raw_name) if raw_name else None
    if name is not None and name not in remote:
        known = ", ".join(sorted(remote)) or "none"
        print(f"Unknown remote MCP server '{name}'. Remote servers: {known}", file=sys.stderr)
        return 1
    if command == "logout" and name is not None:
        await oauth.run_logout(name, remote[name])
        print(f"Signed out of '{name}'.", file=sys.stderr)
        return 0

    targets = (
        [name]
        if name is not None
        else [key for key, spec in remote.items() if oauth.spec_wants_oauth(spec)]
    )
    if not targets:
        print("No remote MCP servers need sign-in.", file=sys.stderr)
        return 0
    codes = [
        await oauth.run_login(
            target,
            remote[target],
            auto=bool(getattr(args, "auto", False)),
            timeout_seconds=float(getattr(args, "timeout", 300.0)),
        )
        for target in targets
    ]
    return max(codes)


async def _run_search(config: AggregatorConfig, tool_name: str) -> int:
    cache = RuntimeToolCache()
    config_holder = ConfigHolder(config)
    server, _middleware, _coordinator = build_aggregator(config_holder, cache)
    await refresh_runtime_cache(server, cache, config)
    try:
        definition = lookup_tool_definition(cache, tool_name)
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1
    print(json.dumps(definition, ensure_ascii=False, indent=2))
    return 0


def _print_catalog_token_lines(
    *,
    source: CatalogSource,
    backend_payload: dict[str, Any] | None,
    frontend_payload: dict[str, Any] | None,
) -> None:
    lines: list[str] = []
    if source in {"backend", "both"} and backend_payload is not None:
        backend_stats = catalog_token_stats(tool_dicts_from_backend_payload(backend_payload))
        lines.append(
            format_catalog_token_line(
                "backend",
                backend_stats["tool_count"],
                backend_stats["tokens_compact_json"],
            ),
        )
    if source in {"frontend", "both"} and frontend_payload is not None:
        frontend_stats = catalog_token_stats(tool_dicts_from_frontend_payload(frontend_payload))
        lines.append(
            format_catalog_token_line(
                "frontend",
                frontend_stats["tool_count"],
                frontend_stats["tokens_compact_json"],
            ),
        )
    if not lines:
        return
    print("", file=sys.stderr, flush=True)
    for line in lines:
        print(line, file=sys.stderr, flush=True)
    print("", file=sys.stderr, flush=True)


def _catalog_export_payload(
    *,
    source: CatalogSource,
    backend_full: bool,
    cache: RuntimeToolCache,
    config: AggregatorConfig,
    frontend_payload: dict[str, Any],
) -> dict[str, Any]:
    backend_payload = (
        backend_full_catalog(cache, config) if backend_full else backend_hook_catalog(cache, config)
    )
    if source == "backend":
        return backend_payload
    if source == "frontend":
        return frontend_payload
    return {
        "agent": config.agent,
        "backend": backend_payload,
        "frontend": frontend_payload,
        "degraded_servers": cache.degraded(),
    }


async def _run_catalog(config: AggregatorConfig, args: argparse.Namespace) -> int:
    cache = RuntimeToolCache()
    config_holder = ConfigHolder(config)
    server, _middleware, _coordinator = build_aggregator(config_holder, cache)
    await refresh_runtime_cache(server, cache, config)

    source = str(getattr(args, "source", "backend") or "backend")
    backend_full = bool(getattr(args, "full", False))
    show_tokens = bool(getattr(args, "tokens", False)) or source == "both"

    backend_payload = (
        backend_full_catalog(cache, config) if backend_full else backend_hook_catalog(cache, config)
    )
    frontend_payload = await frontend_stubs(server, cache, config)
    payload = _catalog_export_payload(
        source=source,
        backend_full=backend_full,
        cache=cache,
        config=config,
        frontend_payload=frontend_payload,
    )

    if show_tokens:
        if source == "both":
            _print_catalog_token_lines(
                source=source,
                backend_payload=backend_payload,
                frontend_payload=frontend_payload,
            )
        elif source == "backend":
            _print_catalog_token_lines(
                source=source,
                backend_payload=payload,
                frontend_payload=None,
            )
        else:
            _print_catalog_token_lines(
                source=source,
                backend_payload=None,
                frontend_payload=payload,
            )

    use_json = bool(getattr(args, "json", False)) or not sys.stdout.isatty()
    indent = 2 if use_json or sys.stdout.isatty() else None
    print(json.dumps(payload, ensure_ascii=False, indent=indent))
    return 0


def _start_pairing_repair_thread(config: AggregatorConfig) -> None:
    import threading

    from cyt_client.pairing import repair_pairing_from_mcp_runtime
    from cyt_client.skip import hook_skip_enabled

    startup_payload = {
        "hook_event_name": "sessionStart",
        "session_id": "cyt-mcp-startup",
        "cyt_agent": config.agent,
        "cwd": str(Path.cwd()),
    }
    if hook_skip_enabled(startup_payload):
        return

    def _repair() -> None:
        # Agent configs are rewritten while the agent itself may hold them open (Windows
        # refuses the replace); a failed repair must not surface as a thread traceback.
        try:
            repair_pairing_from_mcp_runtime(
                agent=config.agent,
                catalog_scope=config.catalog_scope,
                verbose=False,
            )
        except Exception as exc:
            logger.warning("cyt-mcp: pairing repair skipped: %s", exc)

    threading.Thread(target=_repair, name="cyt-mcp-pairing-repair", daemon=True).start()


def _hydrate_server_runtime_caches(
    cache: RuntimeToolCache,
    config: AggregatorConfig,
) -> bool:
    from cyt_mcp.catalog_build import hydrate_runtime_cache

    return hydrate_runtime_cache(cache, config)


def _make_background_catalog_refresh(
    *,
    cache: RuntimeToolCache,
    config: AggregatorConfig,
    server: FastMCP[Any],
    list_changed_middleware: ToolListChangedMiddleware | None,
) -> BackgroundCatalogRefreshFn:
    from cyt_mcp.catalog_build import refresh_catalog_cache

    async def _background_catalog_refresh(*, force: bool = False) -> None:
        try:
            before_count = len(cache.snapshot())
            await refresh_catalog_cache(server, cache, config, force=force)
            after_count = len(cache.snapshot())
            if (
                list_changed_middleware is not None
                and after_count > 0
                and after_count >= before_count
            ):
                from cyt_mcp.tool_list_notify import notify_all_sessions_list_changed

                await notify_all_sessions_list_changed(list_changed_middleware)
        except Exception as exc:
            logger.warning("cyt-mcp background catalog refresh failed: %s", exc)

    return _background_catalog_refresh


def _schedule_initial_cache_refresh(
    *,
    cache: RuntimeToolCache,
    background_catalog_refresh: BackgroundCatalogRefreshFn,
) -> asyncio.Task[None] | None:
    # A cache hydrated from disk still needs one live refresh: otherwise a backend that was
    # down or not signed in when the catalog was written never comes back.
    return asyncio.create_task(
        background_catalog_refresh(force=bool(cache.snapshot())),
        name="cyt-mcp-catalog-refresh",
    )


async def _run_server_transport(
    server: FastMCP[Any],
    cache: RuntimeToolCache,
    config: AggregatorConfig,
) -> None:
    if config.transport == "http":
        from cyt_mcp.transport import run_http

        await run_http(server, cache, config)
        return
    await cast(Any, server).run_async("stdio", show_banner=False)


DEREGISTER_WAIT_SECONDS = 3.0


async def _deregister_on_shutdown(config: AggregatorConfig) -> None:
    """Tell the hook daemon this gateway is gone, without holding up process exit.

    The request probes the daemon over HTTP. It runs on a daemon thread (not the default
    executor, which ``asyncio.run`` joins) so a busy daemon cannot keep the process alive.
    """
    import threading

    from cyt_mcp.hook_daemon_push import clear_catalog_push_state, deregister_catalog_push

    clear_catalog_push_state(config)
    loop = asyncio.get_running_loop()
    done = asyncio.Event()

    def _deregister() -> None:
        try:
            deregister_catalog_push(config)
        except Exception as exc:
            logger.debug("cyt-mcp catalog deregister failed: %s", exc)
        finally:
            try:
                loop.call_soon_threadsafe(done.set)
            except RuntimeError:
                pass  # loop already closed after the wait timed out

    threading.Thread(target=_deregister, name="cyt-mcp-deregister", daemon=True).start()
    try:
        await asyncio.wait_for(done.wait(), timeout=DEREGISTER_WAIT_SECONDS)
    except TimeoutError:
        logger.debug("cyt-mcp catalog deregister still pending at shutdown")


async def _run_server(config: AggregatorConfig, *, aggregator_path: Path | None = None) -> int:
    from cyt_mcp.hook_daemon_push import PushContext, register_push_context

    _start_pairing_repair_thread(config)
    cache = RuntimeToolCache()
    config_holder = ConfigHolder(config)
    server, list_changed_middleware, _coordinator = build_aggregator(
        config_holder,
        cache,
        aggregator_path=aggregator_path,
    )
    register_push_context(
        PushContext(
            config_holder=config_holder,
            cache=cache,
            server=server,
            list_changed_middleware=list_changed_middleware,
        ),
    )
    if config.workspace_root is not None:
        from cyt.hook.active_workspace import touch_active_workspace

        touch_active_workspace(config.agent, config.workspace_root)
    _hydrate_server_runtime_caches(cache, config)
    if bool(cache.snapshot()):
        # Disk/registry hydrate can warm the cache before stdio starts; still push so
        # hook inject/tiers see ws tools without waiting for a full backend refresh.
        from cyt_mcp.hook_daemon_push import schedule_catalog_push

        schedule_catalog_push(cache, config)
    background_catalog_refresh = _make_background_catalog_refresh(
        cache=cache,
        config=config,
        server=server,
        list_changed_middleware=list_changed_middleware,
    )
    from cyt_mcp import oauth
    from cyt_mcp.backends import set_auto_login_context

    async def _refresh_after_login(server_key: str) -> None:
        logger.warning("cyt-mcp: signed in to '%s'; refreshing its tools", server_key)
        await background_catalog_refresh(force=True)

    set_auto_login_context(
        oauth.AutoLoginContext(
            agent=config.agent,
            config_path=aggregator_path,
            workspace=config.workspace_root,
            # Only servers from the user's own config may open a browser unprompted; a
            # repository's workspace config must not be able to.
            allowed_servers=frozenset(
                str(name)
                for name in config.mcp_servers
                if config.server_origins.get(name, "user") == "user"
            ),
        ),
    )
    oauth.register_login_complete_callback(_refresh_after_login)
    refresh_task = _schedule_initial_cache_refresh(
        cache=cache,
        background_catalog_refresh=background_catalog_refresh,
    )
    try:
        await _run_server_transport(server, cache, config)
    finally:
        oauth.unregister_login_complete_callback(_refresh_after_login)
        set_auto_login_context(None)
        if refresh_task is not None:
            refresh_task.cancel()
            try:
                await refresh_task
            except asyncio.CancelledError:
                pass
        await _deregister_on_shutdown(config)
    return 0


def _resolve_cyt_mcp_workspace_folder(raw: str | None, *, agent: str | None = None) -> Path | None:
    """Workspace for this gateway, canonicalized to its git root.

    An explicit absolute ``--workspace`` wins. Otherwise Claude Code's
    ``CLAUDE_PROJECT_DIR`` (for ``--agent claude``), then the consumer resolver
    (``CYT_WORKSPACE``, shell env, cwd, active-workspace registry).
    """
    from cyt.hook.workspace_resolution import (
        WorkspacePathNotAbsoluteError,
        _is_template_workspace_value,
        require_absolute_workspace_dir,
        resolve_consumer_project_root,
    )
    from cyt_mcp.workspace_root import canonical_workspace_root, claude_project_dir_workspace

    text = str(raw).strip() if raw is not None else ""
    if text and not _is_template_workspace_value(text):
        try:
            explicit = require_absolute_workspace_dir(text, label="--workspace")
        except WorkspacePathNotAbsoluteError:
            pass
        else:
            canonical = canonical_workspace_root(explicit)
            # None only for the user home (never a workspace): fall through to the
            # remaining sources instead of scoping the gateway to ``~``.
            if canonical is not None:
                return canonical
    claude_root = claude_project_dir_workspace(agent)
    if claude_root is not None:
        return claude_root
    root = resolve_consumer_project_root(agent=agent)
    if root is None:
        return None
    return canonical_workspace_root(root) or root


def _run_subcommand(args: argparse.Namespace, workspace_folder: Path | None) -> int:
    # Subcommands print human/JSON output; the MCP stdio transport never reaches here.
    from cyt.platform.compat import ensure_utf8_stdio

    ensure_utf8_stdio()
    if args.command == "permissions":
        from cyt.permissions.cli import run_permissions

        run_permissions(args)
        return 0
    if args.command == "search" and not args.json:
        print("cyt-mcp search requires --json", file=sys.stderr)
        return 1
    config = load_aggregator_config(
        agent=args.agent,
        aggregator_path=args.config,
        workspace_folder=workspace_folder,
    )
    if args.command == "catalog":
        return asyncio.run(_run_catalog(config, args))
    if args.command == "trust":
        return _run_trust(config, status_only=bool(args.status))
    if args.command == "auth":
        return asyncio.run(_run_auth(config, args))
    return asyncio.run(_run_search(config, args.tool_name))


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    try:
        # Inside the try: a bad ``--workspace`` (missing dir, ``~``) or a workspace env
        # conflict is one clean error line, not a traceback in the agent's MCP log.
        workspace_folder = _resolve_cyt_mcp_workspace_folder(
            getattr(args, "workspace", None),
            agent=getattr(args, "agent", None),
        )
        if args.command is not None:
            return _run_subcommand(args, workspace_folder)
        config = load_aggregator_config(
            agent=args.agent,
            aggregator_path=args.config,
            workspace_folder=workspace_folder,
        )
    except ValueError as exc:
        print(str(exc), file=sys.stderr)
        return 1

    if args.transport:
        config = replace(config, transport=args.transport)
    try:
        return asyncio.run(_run_server(config, aggregator_path=args.config))
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        logger.error("cyt-mcp failed: %s", exc)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
