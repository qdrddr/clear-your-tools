"""Round-2 gateway permission fixes: offering denies, mount backoff, Claude export tracking."""

from __future__ import annotations

import argparse
import json
from dataclasses import replace
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import NotFoundError

from cyt.permissions import cli as permissions_cli
from cyt.permissions.compile_claude import (
    compile_claude_permissions,
    compile_gateway_mcp_deny_entries,
    gateway_glob_collisions,
)
from cyt.permissions.schema import EffectivePermissions, McpPermissions, SkillsPermissions
from cyt_mcp.config import sample_aggregator_config
from cyt_mcp.config_holder import ConfigHolder
from cyt_mcp.runtime_cache import RuntimeToolCache
from cyt_mcp.session_runtime import WorkspaceSessionRuntime
from cyt_mcp.session_workspace_middleware import (
    SessionWorkspaceMiddleware,
    _owner_of_prompt,
    _owner_of_uri,
)

# --------------------------------------------------------------------------- F26 offerings


def _backend(key: str) -> FastMCP[Any]:
    backend: FastMCP[Any] = FastMCP(key)

    @backend.resource("data://info")
    def info() -> str:
        return f"{key}-info"

    @backend.resource("data://items/{item}")
    def item(item: str) -> str:
        return f"{key}-{item}"

    @backend.prompt
    def greet() -> str:
        return f"hello from {key}"

    return backend


def _gateway(keys: tuple[str, ...]) -> tuple[FastMCP[Any], ConfigHolder]:
    server: FastMCP[Any] = FastMCP("cyt-mcp-usr")
    for key in keys:
        server.mount(_backend(key), namespace=key)
    holder = ConfigHolder(
        sample_aggregator_config(mcp_servers={key: {"command": "x"} for key in keys}),
    )
    runtime = WorkspaceSessionRuntime(
        workspace_root=Path.cwd(),
        config=holder.config,
        cache=RuntimeToolCache(),
        config_holder=holder,
    )
    coordinator = MagicMock()
    coordinator.bootstrap = runtime
    coordinator.ensure_backends_mounted.return_value = []
    server.add_middleware(SessionWorkspaceMiddleware(coordinator))
    return server, holder


async def test_runtime_server_deny_blocks_resources_and_prompts() -> None:
    server, holder = _gateway(("srv", "srv_two"))
    assert len(await server.list_prompts()) == 2
    await server.read_resource("data://srv/info")

    # A permissions reload swaps only the deny list; both backends stay mounted.
    holder.config = replace(holder.config, mcp_deny=("srv",))

    assert {p.name for p in await server.list_prompts()} == {"srv_two_greet"}
    assert {str(r.uri) for r in await server.list_resources()} == {"data://srv_two/info"}
    templates = await server.list_resource_templates()
    assert {t.uri_template for t in templates} == {"data://srv_two/items/{item}"}

    with pytest.raises(NotFoundError):
        await server.read_resource("data://srv/info")
    with pytest.raises(NotFoundError):
        await server.read_resource("data://srv/items/a")
    with pytest.raises(NotFoundError):
        await server.render_prompt("srv_greet")

    # The server whose key merely starts with "srv_" is untouched.
    await server.read_resource("data://srv_two/info")
    await server.read_resource("data://srv_two/items/a")
    await server.render_prompt("srv_two_greet")


async def test_tool_level_deny_leaves_resources_and_prompts_alone() -> None:
    server, holder = _gateway(("srv",))
    holder.config = replace(holder.config, mcp_deny=("srv/greet",))
    assert {p.name for p in await server.list_prompts()} == {"srv_greet"}
    await server.read_resource("data://srv/info")


def test_offering_owner_resolution_prefers_longest_key() -> None:
    keys = ["brave_search", "brave"]
    assert _owner_of_prompt("brave_search_p", keys) == "brave_search"
    assert _owner_of_prompt("brave_p", keys) == "brave"
    assert _owner_of_prompt("other_p", keys) is None
    assert _owner_of_uri("data://brave_search/x", keys) == "brave_search"
    assert _owner_of_uri("file://brave/C:/x", keys) == "brave"
    assert _owner_of_uri("not-a-uri", keys) is None


# --------------------------------------------------------------------------- F203 backoff


def test_failing_mount_backs_off_exponentially_and_retries_after_spec_change(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cyt_mcp.backends as backends

    attempts: list[str] = []
    fail = [True]

    def _create_proxy(config: dict[str, Any], **_kwargs: object) -> FastMCP[Any]:
        name = next(iter(config["mcpServers"]))
        attempts.append(name)
        if fail[0]:
            raise ValueError("bad spec")
        return FastMCP(name)

    clock = [0.0]
    monkeypatch.setattr(backends, "create_proxy", _create_proxy)
    monkeypatch.setattr(backends, "_now", lambda: clock[0])
    server: FastMCP[Any] = FastMCP("t")
    specs: dict[str, Any] = {"broken": {"command": "x"}}

    delays: list[float] = []
    for _ in range(9):
        assert backends.ensure_backend_servers_mounted(server, specs) == ["broken"]
        retry_at = backends._MOUNT_FAILURES[server]["broken"].retry_at
        delays.append(retry_at - clock[0])
        clock[0] = retry_at - 0.001
        backends.ensure_backend_servers_mounted(server, specs)  # still waiting
        clock[0] = retry_at
    assert len(attempts) == 9
    assert delays[:4] == [5.0, 10.0, 20.0, 40.0]
    assert max(delays) == backends._MOUNT_RETRY_MAX_SECONDS

    # A config fix (new spec) is retried at once, and success clears the failure state.
    fail[0] = False
    clock[0] += 1
    assert backends.ensure_backend_servers_mounted(server, {"broken": {"command": "y"}}) == []
    assert "broken" in backends.mounted_backend_server_names(server)
    assert "broken" not in backends._MOUNT_FAILURES[server]


# --------------------------------------------------------------------------- F108 export


def _effective(deny: tuple[str, ...], skills: tuple[str, ...] = ()) -> EffectivePermissions:
    return EffectivePermissions(
        mcp=McpPermissions(deny=deny, allow=()),
        skills=SkillsPermissions(deny=skills, allow=()),
    )


def _export(
    monkeypatch: pytest.MonkeyPatch,
    output: Path,
    deny: tuple[str, ...],
    skills: tuple[str, ...] = (),
) -> dict[str, Any]:
    effective = _effective(deny, skills)
    monkeypatch.setattr("cyt.permissions.merge.effective_permissions", lambda **_k: effective)
    args = argparse.Namespace(agent="claude", workspace=None, format="claude", output=output)
    permissions_cli.run_permissions_export(args)
    return dict(json.loads(output.read_text(encoding="utf-8"))["permissions"])


@pytest.fixture
def export_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    state = tmp_path / "cyt-config" / "claude-permissions-export.json"
    monkeypatch.setattr(permissions_cli, "_claude_export_state_path", lambda: state)
    monkeypatch.setattr(
        "cyt.permissions.inventory.mcp.load_mcp_server_names",
        lambda **_k: ["fff", "ctx"],
    )
    return state


def test_export_removes_stale_cyt_rules_but_keeps_user_rules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    export_env: Path,
) -> None:
    output = tmp_path / "settings.json"
    output.write_text(
        json.dumps({"permissions": {"deny": ["Bash(rm:*)", "mcp__ctx__*"], "allow": []}}),
        encoding="utf-8",
    )
    first = _export(monkeypatch, output, ("fff/find_files", "ctx/*"), ("noisy",))
    assert "mcp__fff__find_files" in first["deny"]
    assert "mcp__cyt-mcp__fff_find_files" in first["deny"]
    assert "Skill(noisy)" in first["deny"]
    assert export_env.is_file()

    # The user re-enables everything in CYT: CYT's own entries go away on the next export.
    second = _export(monkeypatch, output, ())
    # mcp__ctx__* was authored by the user before CYT ever exported it: it stays.
    assert second["deny"] == ["Bash(rm:*)", "mcp__ctx__*"]
    assert second["allow"] == []


def test_export_state_survives_user_edits_between_exports(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    export_env: Path,
) -> None:
    output = tmp_path / "settings.json"
    _export(monkeypatch, output, ("fff/find_files",))
    payload = json.loads(output.read_text(encoding="utf-8"))
    payload["permissions"]["deny"].append("Bash(curl:*)")
    output.write_text(json.dumps(payload), encoding="utf-8")

    result = _export(monkeypatch, output, ("fff/grep",))
    assert "Bash(curl:*)" in result["deny"]
    assert "mcp__fff__grep" in result["deny"]
    assert not any("find_files" in entry for entry in result["deny"])


def test_export_tolerates_unreadable_state_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    export_env: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    export_env.parent.mkdir(parents=True)
    export_env.write_text("{broken", encoding="utf-8")
    output = tmp_path / "settings.json"
    result = _export(monkeypatch, output, ("fff/find_files",))
    assert "mcp__fff__find_files" in result["deny"]
    assert "ignoring unreadable export state" in capsys.readouterr().err
    assert json.loads(export_env.read_text(encoding="utf-8"))["version"] == 1


@pytest.mark.parametrize("platform", ["win32", "linux"])
def test_export_state_key_is_stable_per_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
) -> None:
    import os

    if platform == "win32" and os.name != "nt":
        pytest.skip("Windows path case folding only applies on Windows")
    if platform == "linux" and os.name == "nt":
        pytest.skip("POSIX case sensitivity only applies on POSIX")
    output = tmp_path / "Claude" / "settings.json"
    key = permissions_cli._claude_export_state_key(output)
    upper = permissions_cli._claude_export_state_key(Path(str(output).upper()))
    if platform == "win32":
        assert key == upper
    else:
        assert key != upper


# --------------------------------------------------------------------------- F108 glob collision


def test_gateway_server_glob_without_collision() -> None:
    assert "mcp__cyt-mcp__ctx_*" in compile_gateway_mcp_deny_entries(
        "ctx",
        server_keys=["ctx", "fff"],
    )


def test_gateway_server_glob_replaced_by_per_tool_entries_on_prefix_collision() -> None:
    keys = ["brave", "brave_search"]
    catalog = [
        {"name": "brave_news"},
        {"name": "brave_images"},
        {"name": "brave_search_web"},
        {"name": "other_tool"},
    ]
    assert gateway_glob_collisions(["brave", "brave_search/*", "x/y"], keys) == ["brave"]
    entries = compile_gateway_mcp_deny_entries("brave", server_keys=keys, catalog_tools=catalog)
    assert "mcp__cyt-mcp__brave_*" not in entries
    assert "mcp__cyt-mcp__brave_images" in entries
    assert "mcp__cyt-mcp__brave_news" in entries
    assert not any("search" in entry for entry in entries)
    # Without a catalog no over-matching glob is emitted.
    assert compile_gateway_mcp_deny_entries("brave/*", server_keys=keys) == []
    # The longer key keeps its glob: nothing else starts with "brave_search_".
    assert "mcp__cyt-mcp__brave_search_*" in compile_gateway_mcp_deny_entries(
        "brave_search",
        server_keys=keys,
    )
    compiled = compile_claude_permissions(
        _effective(("brave",)),
        server_keys=keys,
        catalog_tools=catalog,
    )
    assert compiled["deny"][0] == "mcp__brave"
    assert "mcp__cyt-mcp-ws__brave_news" in compiled["deny"]


def test_export_fetches_catalog_only_on_collision(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    export_env: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    fetches: list[str] = []

    def _fetch(**_kwargs: object) -> list[dict[str, Any]]:
        fetches.append("x")
        return []

    monkeypatch.setattr("cyt.permissions.inventory.mcp.fetch_catalog_tools_sync", _fetch)
    output = tmp_path / "settings.json"
    _export(monkeypatch, output, ("fff",))
    assert fetches == []

    monkeypatch.setattr(
        "cyt.permissions.inventory.mcp.load_mcp_server_names",
        lambda **_k: ["fff", "fff_extra"],
    )
    result = _export(monkeypatch, output, ("fff",))
    assert fetches == ["x"]
    assert "mcp__fff" in result["deny"]
    assert not any(entry.startswith("mcp__cyt-mcp") for entry in result["deny"])
    assert "skipped gateway deny rules for fff" in capsys.readouterr().err


def test_export_warns_when_colliding_server_is_missing_from_catalog(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    export_env: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A backend that failed to start is absent from an otherwise non-empty catalog."""
    monkeypatch.setattr(
        "cyt.permissions.inventory.mcp.load_mcp_server_names",
        lambda **_k: ["fff", "fff_extra"],
    )
    monkeypatch.setattr(
        "cyt.permissions.inventory.mcp.fetch_catalog_tools_sync",
        lambda **_k: [{"name": "fff_extra_tool"}],
    )
    result = _export(monkeypatch, tmp_path / "settings.json", ("fff",))
    assert not any(entry.startswith("mcp__cyt-mcp") for entry in result["deny"])
    assert "skipped gateway deny rules for fff" in capsys.readouterr().err


def test_export_keeps_symlinked_settings_file_a_link(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    export_env: Path,
) -> None:
    """Dotfile managers symlink settings.json; the atomic replace must write the target."""
    target = tmp_path / "dotfiles" / "settings.json"
    target.parent.mkdir()
    target.write_text(json.dumps({"model": "x"}), encoding="utf-8")
    link = tmp_path / "claude" / "settings.json"
    link.parent.mkdir()
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("symlinks need Developer Mode or admin rights on Windows")
    _export(monkeypatch, link, ("fff/find_files",))
    assert link.is_symlink()
    written = json.loads(target.read_text(encoding="utf-8"))
    assert written["model"] == "x"
    assert "mcp__fff__find_files" in written["permissions"]["deny"]


def test_export_write_target_follows_symlink_without_os_support(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Same check where real symlinks are unavailable (Windows without Developer Mode)."""
    link = tmp_path / "claude" / "settings.json"
    target = tmp_path / "dotfiles" / "settings.json"
    real_resolve = Path.resolve
    monkeypatch.setattr(Path, "is_symlink", lambda self: self == link)
    monkeypatch.setattr(
        Path,
        "resolve",
        lambda self, strict=False: target if self == link else real_resolve(self, strict),
    )
    assert permissions_cli._export_write_target(link) == target
    plain = tmp_path / "plain.json"
    assert permissions_cli._export_write_target(plain) == plain


# --------------------------------------------------------------------------- F27 gateway ids


def test_gateway_wrapped_meta_tool_resolves_to_gateway() -> None:
    from cyt.permissions.match import resolve_gateway_wrapped_tool

    assert resolve_gateway_wrapped_tool("cyt-mcp", "get-tool-definitions") == (
        "cyt-mcp",
        "get-tool-definitions",
    )
    assert resolve_gateway_wrapped_tool("cyt-mcp-ws", "get-tool-definitions", ["fff"]) == (
        "cyt-mcp-ws",
        "get-tool-definitions",
    )


def test_gateway_wrapped_backend_tool_keeps_underscore_server_split() -> None:
    from cyt.permissions.match import resolve_gateway_wrapped_tool

    keys = ["brave", "brave_search"]
    assert resolve_gateway_wrapped_tool("cyt-mcp", "brave_search_web", keys) == (
        "brave_search",
        "web",
    )
    assert resolve_gateway_wrapped_tool("cyt-mcp", "brave_news", keys) == ("brave", "news")
    assert resolve_gateway_wrapped_tool("cyt-mcp", "fff_find_files") == ("fff", "find_files")
    assert resolve_gateway_wrapped_tool("cyt-mcp", "_bad") is None
    assert resolve_gateway_wrapped_tool("cyt-mcp", "  ") is None
