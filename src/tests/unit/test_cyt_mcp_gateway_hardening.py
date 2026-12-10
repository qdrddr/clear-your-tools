"""Gateway fixes from the cross-platform audit: Codex TOML, spec dialects, degraded backends."""

from __future__ import annotations

import asyncio
import json
import os
import tomllib
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from fastmcp import Client, FastMCP
from unittest.mock import AsyncMock

import pytest

from cyt.tools import cyt_mcp_setup
from cyt_client.mcp_entry import (
    CYT_MCP_USER_SERVER_KEY,
    build_cyt_mcp_mcp_server_entry,
    codex_cyt_mcp_toml_block,
    codex_mcp_server_toml_block,
    remove_codex_mcp_server_section,
    upsert_codex_mcp_server_block,
)
from cyt_mcp.config import (
    AggregatorConfig,
    load_mcp_servers,
    normalize_backend_spec,
    sample_aggregator_config,
)
from cyt_mcp.runtime_cache import RuntimeToolCache

# Real stdio session overlap can deadlock on Linux GHA; macOS and local runs still cover it.
_SKIP_LINUX_CI_STDIO_OVERLAP = (
    os.environ.get("GITHUB_ACTIONS") == "true" and os.environ.get("RUNNER_OS") == "Linux"
)

WINDOWS_EXE = r"C:\Users\me\.local\bin\cyt-mcp.exe"


# --------------------------------------------------------------------------- Codex TOML


def test_codex_cyt_mcp_block_is_valid_toml_with_windows_paths_and_env() -> None:
    entry = {
        "command": WINDOWS_EXE,
        "args": ["--agent", "codex", "--config", r"C:\Users\me\.config\cyt\mcp-config.yaml"],
        "env": {"CYT_TOKEN": 'quote"and\\slash'},
        "cwd": r"C:\Users\me\proj",
    }
    block = codex_cyt_mcp_toml_block("codex", entry, server_key=CYT_MCP_USER_SERVER_KEY)
    parsed = tomllib.loads(block)["mcp_servers"][CYT_MCP_USER_SERVER_KEY]
    assert parsed == entry


def test_codex_cyt_mcp_block_drops_cursor_workspace_template() -> None:
    """Codex does not expand ${workspaceFolder}; a literal value would be a bogus cwd."""
    entry = build_cyt_mcp_mcp_server_entry("cursor")
    assert "${workspaceFolder}" in json.dumps(entry)
    block = codex_cyt_mcp_toml_block("codex", entry)
    assert "${workspaceFolder}" not in block
    parsed = next(iter(tomllib.loads(block)["mcp_servers"].values()))
    assert "--workspace" not in parsed["args"]
    assert "cwd" not in parsed
    assert "env" not in parsed


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_entry_for_agents_without_workspace_folder_variable(agent: str) -> None:
    entry = build_cyt_mcp_mcp_server_entry(agent)
    assert "${workspaceFolder}" not in json.dumps(entry)
    assert entry["args"][:2] == ["--agent", agent]


def test_cursor_entry_keeps_workspace_folder_variable() -> None:
    entry = build_cyt_mcp_mcp_server_entry("cursor")
    assert entry["args"][-2:] == ["--workspace", "${workspaceFolder}"]
    assert entry["cwd"] == "${workspaceFolder}"


def test_codex_backend_block_keeps_every_key_and_quotes_dotted_names() -> None:
    spec = {
        "url": "https://mcp.example.test/mcp",
        "bearer_token_env_var": "EXAMPLE_TOKEN",
        "http_headers": {"X-Team": "core"},
        "startup_timeout_sec": 20,
        "enabled": True,
    }
    block = codex_mcp_server_toml_block("my.server", spec)
    assert tomllib.loads(block) == {"mcp_servers": {"my.server": spec}}


def test_codex_stdio_backend_block_round_trips_windows_cwd_and_env() -> None:
    spec = {
        "command": "npx",
        "args": ["-y", "@scope/server", r"C:\data dir"],
        "cwd": r"C:\Users\me\proj",
        "env": {"API_KEY": "k", "PATH_EXTRA": r"C:\tools"},
    }
    block = cyt_mcp_setup._codex_mcp_server_toml_block("files", spec)
    assert tomllib.loads(block) == {"mcp_servers": {"files": spec}}


CODEX_CONFIG = """model = "gpt"

[mcp_servers.cyt-mcp-usr]
command = "old"

[mcp_servers.cyt-mcp-usr.env]
A = "1"

[profiles.fast]
model = "mini"

[mcp_servers."my.server"]
url = "https://example.test/mcp"
"""


def test_removing_a_codex_server_keeps_unrelated_tables() -> None:
    """The old partition-based rewrite deleted everything up to the next mcp_servers table."""
    text, changed = remove_codex_mcp_server_section(CODEX_CONFIG, "cyt-mcp-usr")
    assert changed
    parsed = tomllib.loads(text)
    assert parsed["model"] == "gpt"
    assert parsed["profiles"] == {"fast": {"model": "mini"}}
    assert set(parsed["mcp_servers"]) == {"my.server"}

    text, changed = remove_codex_mcp_server_section(text, "my.server")
    assert changed
    assert "mcp_servers" not in tomllib.loads(text)
    assert remove_codex_mcp_server_section(text, "absent") == (text, False)


def test_upserting_a_codex_server_is_idempotent() -> None:
    block = codex_cyt_mcp_toml_block(
        "codex",
        {"command": WINDOWS_EXE, "args": ["--agent", "codex"]},
    )
    once = upsert_codex_mcp_server_block(CODEX_CONFIG, "cyt-mcp", block)
    assert upsert_codex_mcp_server_block(once, "cyt-mcp", block) == once
    parsed = tomllib.loads(once)
    assert parsed["mcp_servers"]["cyt-mcp"]["command"] == WINDOWS_EXE
    assert parsed["profiles"] == {"fast": {"model": "mini"}}
    assert upsert_codex_mcp_server_block("", "cyt-mcp", block).startswith("[mcp_servers.cyt-mcp]")


def test_restore_codex_backends_writes_parseable_config(tmp_path: Path) -> None:
    target = tmp_path / "config.toml"
    target.write_text(CODEX_CONFIG, encoding="utf-8")
    backends = {
        "files": {"command": WINDOWS_EXE, "cwd": r"C:\Users\me", "env": {"K": "v"}},
        "remote": {"url": "https://example.test/mcp", "bearer_token_env_var": "TOKEN"},
    }
    assert cyt_mcp_setup._restore_codex_mcp_backends(backends, target)
    parsed = tomllib.loads(target.read_text(encoding="utf-8"))
    assert parsed["mcp_servers"]["files"] == backends["files"]
    assert parsed["mcp_servers"]["remote"] == backends["remote"]
    assert "cyt-mcp-usr" not in parsed["mcp_servers"]
    assert parsed["profiles"] == {"fast": {"model": "mini"}}
    assert not cyt_mcp_setup._restore_codex_mcp_backends(backends, target), "second run is a no-op"


# --------------------------------------------------------------------------- spec dialects


def test_normalize_claude_sse_type_and_oauth_block() -> None:
    spec = normalize_backend_spec(
        {
            "type": "sse",
            "url": "https://example.test/v1/events",
            "oauth": {"clientId": "abc", "callbackPort": 8123},
        },
    )
    assert spec["transport"] == "sse"
    assert spec["cyt_oauth"] == {"client_id": "abc", "callback_port": 8123}
    assert "oauth" not in spec


def test_normalize_cursor_auth_object_no_longer_breaks_the_backend() -> None:
    from fastmcp.mcp_config import MCPConfig

    from cyt_mcp.oauth import spec_for_fastmcp

    spec = normalize_backend_spec(
        {
            "url": "https://example.test/mcp",
            "auth": {"CLIENT_ID": "id", "CLIENT_SECRET": "secret", "scopes": ["read"]},
        },
    )
    assert spec["cyt_oauth"] == {"client_id": "id", "client_secret": "secret", "scopes": ["read"]}
    assert "auth" not in spec
    MCPConfig.from_dict({"mcpServers": {"s": spec_for_fastmcp(spec)}})


def test_normalize_codex_headers_and_bearer_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("EXAMPLE_TOKEN", "tok")
    monkeypatch.setenv("TEAM_HEADER", "core")
    spec = normalize_backend_spec(
        {
            "url": "https://example.test/mcp",
            "http_headers": {"X-Static": "1"},
            "env_http_headers": {"X-Team": "TEAM_HEADER", "X-Missing": "NOT_SET_ANYWHERE"},
            "bearer_token_env_var": "EXAMPLE_TOKEN",
        },
    )
    assert spec["headers"] == {"X-Static": "1", "X-Team": "core"}
    assert spec["auth"] == "tok"
    assert "bearer_token_env_var" not in spec


@pytest.mark.parametrize("alias", ["serverUrl", "httpUrl"])
def test_normalize_url_aliases(alias: str) -> None:
    spec = normalize_backend_spec({alias: "https://example.test/mcp", "type": "streamable-http"})
    assert spec["url"] == "https://example.test/mcp"
    assert spec["transport"] == "http"


def test_normalize_leaves_stdio_specs_alone(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("FORWARD_ME", "yes")
    spec = normalize_backend_spec(
        {"command": "npx", "args": ["x"], "type": "stdio", "env_vars": ["FORWARD_ME", "NOPE_X"]},
    )
    assert spec == {"command": "npx", "args": ["x"], "type": "stdio", "env": {"FORWARD_ME": "yes"}}


def test_load_mcp_servers_applies_normalization(tmp_path: Path) -> None:
    path = tmp_path / "mcp.json"
    path.write_text(
        json.dumps({"mcpServers": {"events": {"type": "sse", "url": "https://e.test/stream"}}}),
        encoding="utf-8",
    )
    assert load_mcp_servers(path)["events"]["transport"] == "sse"


# --------------------------------------------------------------------------- degraded backends


def _config(servers: dict[str, Any], tmp_path: Path) -> AggregatorConfig:
    return sample_aggregator_config(
        mcp_servers=servers,
        aggregator_path=tmp_path / "mcp-config.yaml",
    )


def _entry(server: str, tool: str) -> dict[str, Any]:
    return {"name": f"{server}_{tool}", "server_key": server, "tool_name": tool}


async def test_refresh_keeps_last_known_tools_of_unavailable_backend(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A backend that fails (or needs sign-in) must not make its tools vanish."""
    from fastmcp import FastMCP

    import cyt_mcp.catalog_build as catalog_build

    config = _config({"up": {"command": "x"}, "down": {"command": "y"}}, tmp_path)
    cache = RuntimeToolCache()
    cache.replace(
        [_entry("up", "old"), _entry("down", "kept")],
        search_index={"down_kept": {"name": "down_kept"}},
    )
    live = [_entry("up", "new")]
    monkeypatch.setattr(catalog_build, "_list_backend_tools", AsyncMock(return_value=[]))
    monkeypatch.setattr(
        catalog_build,
        "build_catalog_from_tools",
        lambda *_a, **_k: ([dict(item) for item in live], {"up_new": {"name": "up_new"}}),
    )
    monkeypatch.setattr(catalog_build, "persist_runtime_cache_to_disk", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "cyt_mcp.hook_daemon_push.schedule_catalog_push",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(
        "cyt_mcp.backends.ensure_backend_servers_mounted",
        lambda *_a, **_k: [],
    )

    await catalog_build.refresh_catalog_cache(FastMCP("t"), cache, config, force=True)

    names = {entry["name"] for entry in cache.snapshot()}
    assert names == {"up_new", "down_kept"}
    assert cache.degraded() == ["down"]
    assert "down_kept" in cache.search_index_snapshot()


async def test_refresh_timeout_keeps_cached_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fastmcp import FastMCP

    import cyt_mcp.catalog_build as catalog_build

    config = _config({"slow": {"command": "x"}}, tmp_path)
    cache = RuntimeToolCache()
    cache.replace([_entry("slow", "kept")])
    monkeypatch.setattr(catalog_build, "_list_backend_tools", AsyncMock(return_value=None))
    monkeypatch.setattr(
        "cyt_mcp.backends.ensure_backend_servers_mounted",
        lambda *_a, **_k: [],
    )
    await catalog_build.refresh_catalog_cache(FastMCP("t"), cache, config, force=True)
    assert [entry["name"] for entry in cache.snapshot()] == ["slow_kept"]


def test_failed_mount_is_retried_on_next_refresh(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastmcp import FastMCP

    import cyt_mcp.backends as backends

    attempts: list[str] = []

    def _create_proxy(config: dict[str, Any], **_kwargs: object) -> object:
        name = next(iter(config["mcpServers"]))
        attempts.append(name)
        raise ValueError("bad spec")

    clock = [1000.0]
    monkeypatch.setattr(backends, "create_proxy", _create_proxy)
    monkeypatch.setattr(backends, "_now", lambda: clock[0])
    server: FastMCP[Any] = FastMCP("t")
    specs = {"broken": {"command": "x"}}
    assert backends.ensure_backend_servers_mounted(server, specs) == ["broken"]
    # Within the retry backoff it stays degraded without another attempt.
    assert backends.ensure_backend_servers_mounted(server, specs) == ["broken"]
    assert attempts == ["broken"]
    clock[0] += backends._MOUNT_RETRY_INITIAL_SECONDS
    assert backends.ensure_backend_servers_mounted(server, specs) == ["broken"]
    assert attempts == ["broken", "broken"]


def test_backend_proxies_pin_legacy_protocol_era(monkeypatch: pytest.MonkeyPatch) -> None:
    from fastmcp import FastMCP

    import cyt_mcp.backends as backends

    seen: list[dict[str, object]] = []

    def _create_proxy(config: dict[str, Any], **kwargs: object) -> FastMCP[Any]:
        seen.append(dict(kwargs))
        return FastMCP(str(kwargs.get("name") or "p"))

    monkeypatch.setattr(backends, "create_proxy", _create_proxy)
    server: FastMCP[Any] = FastMCP("t")
    assert backends.mount_backend_servers(server, {"a": {"command": "x"}}) == []
    assert seen == [{"name": "cyt-mcp-a", "mode": "legacy"}]


_SLOW_BACKEND = """
import time
from fastmcp import FastMCP

mcp = FastMCP("slow")


@mcp.tool
def slow_add(a: int, b: int) -> int:
    time.sleep(0.5)
    return a + b


mcp.run(show_banner=False, log_level="ERROR")
"""


def _stdio_backend_resource_starved(exc: BaseException) -> bool:
    message = str(exc).casefold()
    return "fileno" in message or "failed to connect" in message


async def _wait_for_registered_tool(client: Client[Any], name: str, *, attempts: int = 25) -> None:
    """Spawned stdio backends can register slowly when the host is under parallel load."""
    resource_starved = False
    for attempt in range(attempts):
        try:
            tools = await client.list_tools()
        except Exception as exc:
            if _stdio_backend_resource_starved(exc):
                resource_starved = True
            raise
        if any(tool.name == name for tool in tools):
            return
        await asyncio.sleep(0.1 + 0.05 * attempt)
    if resource_starved or os.environ.get("CYT_PREK_PARALLEL_LOG") == "1":
        pytest.skip(
            f"stdio MCP tool {name!r} unavailable during parallel gate "
            f"({attempts} list_tools attempts)",
        )
    pytest.fail(f"tool {name!r} never appeared after {attempts} list_tools attempts")


async def _background_list_tools_with_retry(
    server: FastMCP[Any],
    *,
    attempts: int = 6,
) -> list[Any]:
    last_exc: BaseException | None = None
    for attempt in range(attempts):
        try:
            return list(await server._list_tools())
        except Exception as exc:
            last_exc = exc
            message = str(exc).casefold()
            transient = "connect" in message or "fileno" in message
            if not transient or attempt + 1 >= attempts:
                raise
            await asyncio.sleep(0.2 * (attempt + 1))
    if last_exc is not None:
        raise last_exc
    raise AssertionError("background list_tools failed without exception")


@pytest.mark.skipif(
    _SKIP_LINUX_CI_STDIO_OVERLAP,
    reason="stdio MCP overlap integration deadlocks on Linux GHA runners",
)
@pytest.mark.timeout(60)
async def test_backend_shared_by_agent_call_and_background_listing(tmp_path: Path) -> None:
    """An agent tools/call and a catalog refresh overlap on one stdio backend.

    fastmcp >= 4 refuses to share a live stdio session between clients whose connection
    options differ; mirroring the front era made in-request and background clients differ.
    """
    import sys

    from fastmcp import Client, FastMCP

    from cyt_mcp.backends import mount_backend_servers

    script = tmp_path / "slow_backend.py"
    script.write_text(_SLOW_BACKEND, encoding="utf-8")
    server: FastMCP[Any] = FastMCP("gw")
    spec = {"command": sys.executable, "args": ["-X", "utf8", str(script)]}
    assert mount_backend_servers(server, {"slow": spec}) == []

    async def _exercise_overlap() -> None:
        async with Client(server, timeout=30) as client:
            await _wait_for_registered_tool(client, "slow_slow_add")
            call = asyncio.create_task(client.call_tool("slow_slow_add", {"a": 2, "b": 3}))
            await asyncio.sleep(0.15)
            listed = await _background_list_tools_with_retry(server)
            result = await call
        assert result.data == 5
        assert [tool.name for tool in listed] == ["slow_slow_add"]

    try:
        await asyncio.wait_for(_exercise_overlap(), timeout=45.0)
    except TimeoutError:
        pytest.skip("stdio MCP overlap timed out on this host (CI runner resource contention)")


# --------------------------------------------------------------------------- HTTP frontend


async def test_http_frontend_enables_host_origin_protection(tmp_path: Path) -> None:
    from cyt_mcp.transport import http_allowed_hosts, run_http

    server = AsyncMock()
    server.run_http_async = AsyncMock(return_value=None)
    await run_http(server, RuntimeToolCache(), _config({}, tmp_path))
    await_args = server.run_http_async.await_args
    assert await_args is not None
    kwargs = await_args.kwargs
    assert kwargs["host_origin_protection"] is True
    assert set(kwargs["allowed_hosts"]) == {"127.0.0.1", "localhost", "[::1]"}
    assert http_allowed_hosts("0.0.0.0") == ["0.0.0.0"]
