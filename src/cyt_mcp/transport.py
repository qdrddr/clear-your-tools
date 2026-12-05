"""stdio and streamable HTTP runners."""

from __future__ import annotations

import ipaddress
import logging

from fastmcp import FastMCP

from cyt_mcp.catalog_build import refresh_catalog_cache
from cyt_mcp.config import AggregatorConfig
from cyt_mcp.runtime_cache import RuntimeToolCache

logger = logging.getLogger(__name__)


async def refresh_runtime_cache(
    server: FastMCP,
    cache: RuntimeToolCache,
    config: AggregatorConfig,
) -> None:
    # Single backend fetch via _list_tools(); do not also call list_tools() —
    # that repeats every stdio handshake and applies StubListTransform to a
    # result we discard anyway.
    await refresh_catalog_cache(server, cache, config)


_LOOPBACK_HOSTS = ("127.0.0.1", "localhost", "[::1]")


def _is_loopback_bind(host: str) -> bool:
    name = host.strip().strip("[]").lower()
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def http_allowed_hosts(host: str) -> list[str]:
    """Host header values the HTTP frontend accepts (blocks DNS-rebinding requests)."""
    hosts = [host]
    if _is_loopback_bind(host):
        hosts.extend(name for name in _LOOPBACK_HOSTS if name != host)
    return hosts


async def run_http(
    server: FastMCP,
    cache: RuntimeToolCache,
    config: AggregatorConfig,
) -> None:
    host = config.http.host
    if not _is_loopback_bind(host):
        logger.warning(
            "cyt-mcp: HTTP frontend bound to %s is reachable from other machines and has no "
            "authentication; anyone who can connect can call your MCP backends with your "
            "credentials. Bind to 127.0.0.1 unless you front it with an authenticating proxy.",
            host,
        )
    # Validate Host/Origin: without it any web page can reach the gateway through DNS
    # rebinding and call backend tools with the user's stored tokens.
    await server.run_http_async(
        host=host,
        port=config.http.port,
        path=config.http.mcp_path,
        host_origin_protection=True,
        allowed_hosts=http_allowed_hosts(host),
    )


def run_stdio(server: FastMCP) -> None:
    """Run stdio transport synchronously (standalone CLI only, not inside asyncio.run)."""
    server.run("stdio")
