"""``cyt hook --uninstall`` reverts user and workspace MCP configs for every agent."""

from __future__ import annotations

import json
import tomllib
from pathlib import Path
from typing import Any

import pytest

from cyt.hook import setup_wizard as hook_setup
from cyt.hook.install_scope import CytInstallScope
from cyt_client.mcp_entry import (
    CYT_MCP_FRONTEND_SERVER_KEYS,
    CYT_MCP_USER_SERVER_KEY,
    CYT_MCP_WORKSPACE_SERVER_KEY,
)

AGENTS = ("cursor", "claude", "codex")

_FRONTEND_SPEC: dict[str, Any] = {
    "command": "uv",
    "args": ["run", "--directory", "/opt/cyt", "src/cyt_mcp/cli.py", "--agent", "cursor"],
}


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")


def _write_defs(path: Path, backend: str) -> None:
    _write_json(path, {"mcpServers": {backend: {"command": "echo", "args": [backend]}}})


def _servers(path: Path, agent: str) -> dict[str, Any]:
    text = path.read_text(encoding="utf-8")
    if agent == "codex":
        servers = tomllib.loads(text).get("mcp_servers", {})
    else:
        servers = json.loads(text).get("mcpServers", {})
    assert isinstance(servers, dict)
    return servers


def _install_user_frontends(scope: CytInstallScope) -> None:
    """User agent configs as ``cyt hook`` leaves them: only ``cyt-mcp-usr`` plus user data."""
    _write_json(
        scope.user_agent_mcp_path("cursor"),
        {"mcpServers": {CYT_MCP_USER_SERVER_KEY: _FRONTEND_SPEC}},
    )
    _write_json(
        scope.user_agent_mcp_path("claude"),
        {"numStartups": 7, "mcpServers": {CYT_MCP_USER_SERVER_KEY: _FRONTEND_SPEC}},
    )
    codex = scope.user_agent_mcp_path("codex")
    codex.parent.mkdir(parents=True, exist_ok=True)
    codex.write_text(
        'model = "gpt-5"\n\n[mcp_servers.cyt-mcp-usr]\ncommand = "cyt-mcp"\nargs = ["--agent", "codex"]\n',
        encoding="utf-8",
    )
    for agent in AGENTS:
        _write_defs(scope.user_server_defs_path(agent), f"user-{agent}")


def _install_workspace_frontends(scope: CytInstallScope) -> None:
    """Project agent configs with ``cyt-mcp-ws`` (and a renamed HTTP gateway entry)."""
    _write_json(
        scope.workspace_agent_mcp_path("cursor") or Path(),
        {
            "mcpServers": {
                CYT_MCP_WORKSPACE_SERVER_KEY: _FRONTEND_SPEC,
                "my-gateway": {"url": "http://127.0.0.1:8766/mcp"},
            },
        },
    )
    _write_json(
        scope.workspace_agent_mcp_path("claude") or Path(),
        {"mcpServers": {CYT_MCP_WORKSPACE_SERVER_KEY: _FRONTEND_SPEC}},
    )
    codex = scope.workspace_agent_mcp_path("codex") or Path()
    codex.parent.mkdir(parents=True, exist_ok=True)
    codex.write_text(
        "[mcp_servers.cyt-mcp-ws]\n"
        'command = "cyt-mcp"\n\n'
        "[mcp_servers.gateway]\n"
        'command = "cyt-mcp"\n',
        encoding="utf-8",
    )
    for agent in AGENTS:
        defs = scope.workspace_server_defs_path(agent)
        assert defs is not None
        _write_defs(defs, f"ws-{agent}")


def _consumer_workspace(tmp_path: Path) -> CytInstallScope:
    root = tmp_path / "consumer"
    (root / ".git").mkdir(parents=True)
    return CytInstallScope(workspace_root=root.resolve())


def _assert_restored(path: Path, agent: str, backend: str) -> None:
    servers = _servers(path, agent)
    assert not set(servers) & CYT_MCP_FRONTEND_SERVER_KEYS, path
    assert backend in servers, path
    assert "my-gateway" not in servers
    assert "gateway" not in servers


def test_uninstall_reverts_user_and_workspace_mcp_for_every_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The consumer project comes from CYT_WORKSPACE, as under the ``uv --directory`` wrapper."""
    workspace = _consumer_workspace(tmp_path)
    user = CytInstallScope(workspace_root=None)
    _install_user_frontends(user)
    _install_workspace_frontends(workspace)
    monkeypatch.setenv("CYT_WORKSPACE", str(workspace.workspace_root))

    hook_setup.run_hook_uninstall()

    for agent in AGENTS:
        _assert_restored(user.user_agent_mcp_path(agent), agent, f"user-{agent}")
        _assert_restored(
            workspace.workspace_agent_mcp_path(agent) or Path(),
            agent,
            f"ws-{agent}",
        )
    claude = json.loads(user.user_agent_mcp_path("claude").read_text(encoding="utf-8"))
    assert claude["numStartups"] == 7
    codex = tomllib.loads(user.user_agent_mcp_path("codex").read_text(encoding="utf-8"))
    assert codex["model"] == "gpt-5"


def test_uninstall_workspace_option_selects_the_project(tmp_path: Path) -> None:
    workspace = _consumer_workspace(tmp_path)
    _install_workspace_frontends(workspace)
    assert workspace.workspace_root is not None

    hook_setup.run_hook_uninstall_workspace(
        agents=["cursor"],
        workspace=workspace.workspace_root,
    )

    _assert_restored(workspace.workspace_agent_mcp_path("cursor") or Path(), "cursor", "ws-cursor")
    claude_servers = _servers(workspace.workspace_agent_mcp_path("claude") or Path(), "claude")
    assert CYT_MCP_WORKSPACE_SERVER_KEY in claude_servers, "only the selected agent changes"


def test_uninstall_without_workspace_leaves_projects_alone(tmp_path: Path) -> None:
    """No --workspace, shell env or CYT_WORKSPACE, and cwd is not a project: user scope only."""
    workspace = _consumer_workspace(tmp_path)
    user = CytInstallScope(workspace_root=None)
    _install_user_frontends(user)
    _install_workspace_frontends(workspace)

    hook_setup.run_hook_uninstall(agents=["cursor"])

    _assert_restored(user.user_agent_mcp_path("cursor"), "cursor", "user-cursor")
    servers = _servers(workspace.workspace_agent_mcp_path("cursor") or Path(), "cursor")
    assert CYT_MCP_WORKSPACE_SERVER_KEY in servers


@pytest.mark.parametrize(
    "argv",
    [
        ["hook", "--uninstall", "cursor"],
        ["hook", "cursor", "--uninstall"],
        ["hook", "--workspace", "{ws}", "--uninstall", "cursor"],
        ["hook", "cursor", "--uninstall", "--workspace", "{ws}"],
    ],
)
def test_hook_parser_keeps_uninstall_and_workspace_around_the_agent(
    tmp_path: Path,
    argv: list[str],
) -> None:
    """Flags before the agent subcommand must survive the subparser's defaults."""
    from cyt.proxy.cli_impl import _build_parser

    workspace = tmp_path / "consumer"
    workspace.mkdir()
    args = _build_parser().parse_args([arg.format(ws=workspace) for arg in argv])

    assert args.hook_command == "cursor"
    assert getattr(args, "uninstall", False) is True
    expected = workspace.resolve() if "{ws}" in argv else None
    assert getattr(args, "workspace", None) == expected


def test_hook_parser_without_flags_reads_defaults() -> None:
    from cyt.proxy.cli_impl import _build_parser

    args = _build_parser().parse_args(["hook", "claude"])

    assert getattr(args, "uninstall", False) is False
    assert getattr(args, "uninstall_workspace", False) is False
    assert getattr(args, "workspace", None) is None


def test_uninstall_does_not_leak_shell_workspace_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``cyt launch`` runs uninstall in-process; PWD must not be copied into the env."""
    import os

    workspace = _consumer_workspace(tmp_path)
    monkeypatch.setenv("PWD", str(workspace.workspace_root))

    scope = hook_setup._hook_uninstall_scope()

    assert scope.workspace_root == workspace.workspace_root
    assert "CYT_SHELL_WORKSPACE" not in os.environ


def test_uninstall_tries_cyt_workspace_when_shell_dir_is_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    workspace = _consumer_workspace(tmp_path)
    monkeypatch.setenv("PWD", str(Path.home()))
    monkeypatch.setenv("CYT_WORKSPACE", str(workspace.workspace_root))

    assert hook_setup._hook_uninstall_scope().workspace_root == workspace.workspace_root


def test_uninstall_never_uses_the_cyt_checkout_from_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Under ``uv --directory`` the cwd is the cyt checkout, not the user's project."""
    import cyt.hook.workspace_resolution as workspace_resolution

    checkout = _consumer_workspace(tmp_path).workspace_root
    assert checkout is not None
    monkeypatch.chdir(checkout)
    monkeypatch.setattr(workspace_resolution, "cyt_package_git_root", lambda: checkout)

    assert hook_setup._hook_uninstall_scope().workspace_root is None


def test_uninstall_uses_a_project_cwd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    workspace = _consumer_workspace(tmp_path)
    assert workspace.workspace_root is not None
    monkeypatch.chdir(workspace.workspace_root)

    assert hook_setup._hook_uninstall_scope().workspace_root == workspace.workspace_root


def test_uninstall_skips_an_invalid_workspace_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """A relative CYT_WORKSPACE is reported and skipped; uninstall goes on."""
    workspace = _consumer_workspace(tmp_path)
    monkeypatch.setenv("CYT_SHELL_WORKSPACE", "./relative")
    monkeypatch.setenv("CYT_WORKSPACE", str(workspace.workspace_root))

    assert hook_setup._hook_uninstall_scope().workspace_root == workspace.workspace_root
    assert "ignoring $CYT_SHELL_WORKSPACE" in capsys.readouterr().err


def test_uninstall_rejects_an_invalid_workspace_option(tmp_path: Path) -> None:
    with pytest.raises(SystemExit):
        hook_setup._hook_uninstall_scope(workspace=tmp_path / "missing")
