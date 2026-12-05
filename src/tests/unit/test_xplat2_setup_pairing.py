"""Cross-platform regressions: pairing repair, MCP setup writes, hook wrappers and agent dirs."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

import cyt.hook.setup_wizard as hook_setup
import cyt.proxy.setup_wizard as proxy_wizard
import cyt.tools.cyt_mcp_setup as cyt_mcp_setup
import cyt_client.hook_invocation as hook_invocation
import cyt_client.pairing as pairing
from cyt.agents._types import AgentName
from cyt.hook import workspace_resolution
from cyt.hook.cli_invocation import HookCliInvocation, is_hook_shell_wrapper_command
from cyt.hook.install_scope import CytInstallScope
from cyt_client.agent_home import expand_agent_home_path, relocate_agent_home_path
from cyt_client.mcp_entry import (
    CYT_MCP_USER_SERVER_KEY,
    CYT_MCP_WORKSPACE_SERVER_KEY,
    workspace_aggregator_config_ref,
)
from cyt_client.sessions import read_session_log_file, sessions_dir_for_agent

_GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
_INSTALLED = HookCliInvocation(mode="installed")


def _write_workspace_http_aggregator(workspace: Path, port: int) -> None:
    agg = workspace / ".agents" / "cyt" / "config" / "mcp-config.yaml"
    agg.parent.mkdir(parents=True, exist_ok=True)
    agg.write_text(
        f"transport: http\nhttp:\n  host: 127.0.0.1\n  port: {port}\n  mcp_path: /mcp\n",
        encoding="utf-8",
    )


# --- F41: the workspace HTTP entry keeps the workspace port ----------------------------------


def test_canonical_workspace_entry_reads_workspace_aggregator(tmp_path: Path) -> None:
    _write_workspace_http_aggregator(tmp_path, 8766)
    entry = pairing._canonical_cyt_mcp_entry(
        "cursor",
        aggregator_config=workspace_aggregator_config_ref("cursor", tmp_path),
        workspace_root=tmp_path,
    )
    assert entry == {"url": "http://127.0.0.1:8766/mcp"}


def test_workspace_http_entry_is_not_repaired_back_to_user_port(tmp_path: Path) -> None:
    _write_workspace_http_aggregator(tmp_path, 8766)
    mcp_path = tmp_path / ".cursor" / "mcp.json"
    mcp_path.parent.mkdir(parents=True)
    servers = {CYT_MCP_WORKSPACE_SERVER_KEY: {"url": "http://127.0.0.1:8766/mcp"}}
    original = json.dumps({"mcpServers": servers}, indent=2) + "\n"
    mcp_path.write_text(original, encoding="utf-8")

    changed = pairing._ensure_json_mcp_server(
        mcp_path,
        "cursor",
        verbose=False,
        server_key=CYT_MCP_WORKSPACE_SERVER_KEY,
        aggregator_config=workspace_aggregator_config_ref("cursor", tmp_path),
        workspace_root=tmp_path,
    )
    assert changed is False
    assert mcp_path.read_text(encoding="utf-8") == original


# --- F120: the gateway runtime never rewrites user-global agent configs ----------------------


def _drifted_claude_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    claude_json = tmp_path / "home" / ".claude.json"
    claude_json.parent.mkdir(parents=True)
    claude_json.write_text(
        json.dumps({"oauthAccount": {"id": 1}, "mcpServers": {CYT_MCP_USER_SERVER_KEY: {}}}),
        encoding="utf-8",
    )
    monkeypatch.setitem(pairing._AGENT_MCP_PATHS, "claude", claude_json)
    monkeypatch.setattr("cyt_client.config.tools_from_includes_cyt_mcp", lambda: True)
    monkeypatch.setattr(pairing, "runtime_dev_repo_from_mcp", lambda: None)
    monkeypatch.setattr(
        "cyt.tools.cyt_mcp_setup.has_migratable_mcp_backends",
        lambda _agent, _scope: True,
    )
    return claude_json


def test_runtime_repair_only_hints_at_user_global_drift(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    claude_json = _drifted_claude_json(tmp_path, monkeypatch)
    before = claude_json.read_bytes()
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.chdir(workspace)

    pairing.repair_pairing_from_mcp_runtime(agent="claude", catalog_scope="user")

    assert claude_json.read_bytes() == before
    err = capsys.readouterr().err
    assert "out of date" in err
    assert "cyt hook claude" in err


def test_session_repair_still_writes_user_global_entry(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude_json = _drifted_claude_json(tmp_path, monkeypatch)
    workspace = tmp_path / "project"
    workspace.mkdir()
    monkeypatch.setenv("CYT_LAUNCH_AGENT", "cursor")

    # cyt-mcp passes its own --agent as cyt_agent; it must win over the launch agent.
    pairing.repair_pairing(
        {"session_id": "s1", "cyt_agent": "claude", "cwd": str(workspace)},
        session_start=False,
        repair_workspace=False,
    )

    raw = json.loads(claude_json.read_text(encoding="utf-8"))
    assert raw["oauthAccount"] == {"id": 1}
    assert raw["mcpServers"][CYT_MCP_USER_SERVER_KEY]["command"]


def test_dev_wrapper_drift_check_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    dev_repo = tmp_path / "repo"
    legacy = tmp_path / "hooks" / "cyt-mcp-dev.cmd"
    mcp_path = tmp_path / "mcp.json"
    mcp_path.write_text(
        json.dumps({"mcpServers": {CYT_MCP_USER_SERVER_KEY: {"command": str(legacy)}}}),
        encoding="utf-8",
    )
    cyt_dir = tmp_path / "agent" / "hooks" / "cyt"
    monkeypatch.setattr(
        pairing,
        "_resolve_dev_context",
        lambda _a, runtime_repo=None: (True, dev_repo),
    )
    monkeypatch.setattr(hook_invocation, "agent_hooks_cyt_dir", lambda _agent: cyt_dir)
    before = mcp_path.read_bytes()

    assert pairing._repair_cyt_mcp_dev_wrapper_command(
        mcp_path,
        CYT_MCP_USER_SERVER_KEY,
        "cursor",
        dry_run=True,
    )
    assert mcp_path.read_bytes() == before
    assert not cyt_dir.exists()


# --- F32 / F111 / F52 / F128: cyt_mcp_setup refuses unparsable configs ----------------------


def test_restore_backends_leaves_invalid_json_alone(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    target = tmp_path / "mcp.json"
    target.write_text('{"mcpServers": {"keep": {}},}\n', encoding="utf-8")
    before = target.read_bytes()

    assert cyt_mcp_setup._restore_json_mcp_backends({"b": {"command": "x"}}, target) is False
    assert target.read_bytes() == before
    assert "leaving file unchanged" in capsys.readouterr().err


def test_write_cyt_mcp_entry_leaves_invalid_json_alone(tmp_path: Path) -> None:
    target = tmp_path / ".claude.json"
    target.write_text("{not json", encoding="utf-8")
    cyt_mcp_setup._write_json_cyt_mcp_entry(
        target,
        {"command": "cyt-mcp"},
        agent="claude",
        transport="stdio",
        frontend_only=True,
    )
    assert target.read_text(encoding="utf-8") == "{not json"


def test_bom_config_keeps_backends_and_other_state(tmp_path: Path) -> None:
    target = tmp_path / ".claude.json"
    payload = {"projects": {"a": 1}, "mcpServers": {"other": {"command": "o"}}}
    target.write_bytes(b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8"))

    assert cyt_mcp_setup._extract_mcp_servers_from_json(target) == payload["mcpServers"]
    assert cyt_mcp_setup._restore_json_mcp_backends({"b": {"command": "x"}}, target)
    raw = json.loads(target.read_text(encoding="utf-8"))
    assert raw["projects"] == {"a": 1}
    assert set(raw["mcpServers"]) == {"other", "b"}


def test_cyt_mcp_setup_uses_shared_atomic_writer() -> None:
    assert not hasattr(cyt_mcp_setup, "_atomic_write_text")
    assert vars(cyt_mcp_setup)["atomic_write_config_text"] is pairing.atomic_write_config_text


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX symlink and mode semantics")
def test_restore_backends_keeps_symlink_and_mode(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "mcp.json"
    real.parent.mkdir()
    real.write_text('{"mcpServers": {}}\n', encoding="utf-8")
    real.chmod(0o600)
    link = tmp_path / "mcp.json"
    link.symlink_to(real)

    assert cyt_mcp_setup._restore_json_mcp_backends({"b": {"command": "x"}}, link)
    assert link.is_symlink()
    assert "b" in json.loads(real.read_text(encoding="utf-8"))["mcpServers"]
    assert real.stat().st_mode & 0o777 == 0o600


# --- F59: quoted wrapper paths are checked unquoted ------------------------------------------


def test_quoted_wrapper_with_space_does_not_force_refresh(tmp_path: Path) -> None:
    hooks_dir = tmp_path / "John Smith" / ".cursor" / "hooks"
    hooks_dir.mkdir(parents=True)
    name = "cyt-client.cmd" if sys.platform == "win32" else "cyt-client.sh"
    wrapper = hooks_dir / name
    wrapper.write_text("x", encoding="utf-8")
    command = f'"{wrapper}"'
    assert is_hook_shell_wrapper_command(command)
    assert hook_setup._cursor_hooks_need_wrapper_refresh([command], [command]) is False
    wrapper.unlink()
    assert hook_setup._cursor_hooks_need_wrapper_refresh([command], [command]) is True


# --- F10: Claude / Codex hooks on Windows use a .cmd wrapper ---------------------------------


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        (
            Path("C:/Users/x/.claude/hooks/cyt/cyt-client.cmd"),
            "C:/Users/x/.claude/hooks/cyt/cyt-client.cmd",
        ),
        (
            Path("C:/Users/John Smith/.claude/hooks/cyt/cyt-client.cmd"),
            '"C:/Users/John Smith/.claude/hooks/cyt/cyt-client.cmd"',
        ),
        (Path("C:/Users/a&b/.codex/hooks/cyt/x.cmd"), '"C:/Users/a&b/.codex/hooks/cyt/x.cmd"'),
    ],
)
def test_bash_and_cmd_script_path(path: Path, expected: str) -> None:
    assert hook_setup._bash_and_cmd_script_path(path) == expected


def _stub_agent_wrapper(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    agent: AgentName,
) -> tuple[str, Path, Path]:
    cyt_dir = tmp_path / "John Smith" / f".{agent}" / "hooks" / "cyt"
    marker = tmp_path / "ran.txt"
    stub = tmp_path / "stub dir" / "cyt.cmd"
    stub.parent.mkdir(parents=True)
    stub.write_text(
        f'@echo off\r\n>"{marker}" echo agent=%CYT_LAUNCH_AGENT% args=%*\r\nexit /b 0\r\n',
        encoding="utf-8",
    )
    monkeypatch.setattr(hook_setup, "is_windows", lambda: True)
    monkeypatch.setattr(hook_invocation, "agent_hooks_cyt_dir", lambda _agent: cyt_dir)
    monkeypatch.setattr(
        hook_setup,
        "cyt_daemon_start_command",
        lambda **_kw: f'"{stub}" hook daemon start --unattended',
    )
    entry = hook_setup.cyt_daemon_start_entry(
        agent=agent,
        set_launch_agent=True,
        invocation=_INSTALLED,
    )
    return str(entry["command"]), cyt_dir, marker


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_windows_agent_hook_entry_is_wrapper_path(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: AgentName,
) -> None:
    command, cyt_dir, _marker = _stub_agent_wrapper(tmp_path, monkeypatch, agent=agent)
    wrapper = cyt_dir / "cyt-hook-daemon-start.cmd"
    assert command == f'"{wrapper.as_posix()}"'
    assert "cmd /c" not in command
    text = wrapper.read_text(encoding="utf-8")
    assert f'set "CYT_LAUNCH_AGENT={agent}"' in text
    assert b"\r\n" in wrapper.read_bytes()
    assert hook_setup._is_cyt_hook_command(command)
    assert hook_setup._remove_windows_agent_hook_wrappers(agent) == [wrapper]


def test_cursor_and_posix_agent_hooks_keep_their_form(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cyt_dir = tmp_path / "claude-hooks"
    monkeypatch.setattr(hook_invocation, "agent_hooks_cyt_dir", lambda _agent: cyt_dir)
    monkeypatch.setattr(hook_setup, "is_windows", lambda: False)
    entry = hook_setup.cyt_client_entry(agent="claude", invocation=_INSTALLED)
    assert not str(entry["command"]).endswith(".cmd")
    assert not cyt_dir.exists()


@pytest.mark.skipif(sys.platform != "win32", reason="runs the generated .cmd wrapper")
@pytest.mark.parametrize("shell", ["bash", "cmd"])
def test_windows_agent_hook_command_runs_from_bash_and_cmd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell: str,
) -> None:
    command, _cyt_dir, marker = _stub_agent_wrapper(tmp_path, monkeypatch, agent="claude")
    env = {**os.environ, "CLAUDE_PROJECT_DIR": str(tmp_path)}
    env.pop("CYT_LAUNCH_AGENT", None)
    if shell == "bash":
        if not _GIT_BASH.is_file():
            pytest.skip("Git Bash is not installed")
        argv: list[str] | str = [str(_GIT_BASH), "-c", command]
    else:
        argv = f'cmd.exe /d /s /c "{command}"'
    result = subprocess.run(argv, env=env, capture_output=True, text=True, timeout=60, check=False)
    assert result.returncode == 0, result.stderr
    assert marker.read_text(encoding="utf-8").strip() == (
        "agent=claude args=hook daemon start --unattended"
    )


# --- F60 / F202: CODEX_HOME and CLAUDE_CONFIG_DIR -------------------------------------------


def test_relocate_agent_home_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CODEX_HOME", raising=False)
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    assert relocate_agent_home_path("~/.codex/hooks.json") is None
    assert expand_agent_home_path("~/.codex/hooks.json") == Path("~/.codex/hooks.json").expanduser()

    monkeypatch.setenv("CODEX_HOME", str(tmp_path / "cx"))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path / "cl"))
    # Windows spells Path("~/.codex/x") with backslashes; both forms relocate.
    assert relocate_agent_home_path(Path("~/.codex/hooks.json")) == tmp_path / "cx" / "hooks.json"
    assert relocate_agent_home_path("~\\.codex\\skills") == tmp_path / "cx" / "skills"
    assert relocate_agent_home_path("~/.codex") == tmp_path / "cx"
    assert relocate_agent_home_path("~/.claude.json") == tmp_path / "cl" / ".claude.json"
    assert relocate_agent_home_path("~/.claude/settings.json") == tmp_path / "cl" / "settings.json"
    assert relocate_agent_home_path("~/.cursor/hooks.json") is None
    assert relocate_agent_home_path("~/.codexfoo/x") is None
    assert relocate_agent_home_path(tmp_path / "x.json") is None


def test_agent_paths_follow_codex_home_and_claude_config_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cyt.hook.install_scope as install_scope
    from cyt.agents.claude import skills_hook as claude_skills
    from cyt.agents.codex import skills_hook as codex_skills
    from cyt.skills.directories import resolve_skill_directories

    codex = tmp_path / "codex home"
    claude = tmp_path / "claude cfg"
    monkeypatch.setenv("CODEX_HOME", str(codex))
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(claude))
    monkeypatch.setitem(install_scope.GLOBAL_HOOKS_PATHS, "codex", Path("~/.codex/hooks.json"))
    monkeypatch.setitem(install_scope.GLOBAL_AGENT_MCP_PATHS, "claude", Path("~/.claude.json"))
    monkeypatch.setitem(pairing._AGENT_MCP_PATHS, "codex", Path("~/.codex/config.toml"))
    monkeypatch.setitem(pairing._AGENT_HOOK_PATHS, "codex", Path("~/.codex/hooks.json"))
    monkeypatch.setattr(hook_setup, "CODEX_HOOKS_PATH", Path("~/.codex/hooks.json"))
    monkeypatch.setitem(workspace_resolution._AGENT_HOOKS_HOME, "codex", "~/.codex")

    scope = CytInstallScope(workspace_root=None)
    assert scope.user_hooks_path("codex") == codex / "hooks.json"
    assert scope.user_agent_mcp_path("claude") == claude / ".claude.json"
    assert pairing._agent_mcp_path("codex") == codex / "config.toml"
    assert pairing._agent_hook_path("codex") == codex / "hooks.json"
    assert hook_setup._codex_hooks_path() == codex / "hooks.json"
    assert hook_setup._codex_skills_dir() == codex / "skills"
    assert codex_skills.CODEX_SKILLS_DIR == codex / "skills"
    assert claude_skills.CLAUDE_SKILLS_DIR == claude / "skills"
    assert workspace_resolution.agent_cyt_uv_dir("codex") == codex / "hooks" / "cyt"
    assert sessions_dir_for_agent("claude") == claude / "cyt" / "sessions"
    assert sessions_dir_for_agent("codex") == codex / "cyt" / "sessions"
    dirs = resolve_skill_directories(
        {},
        agent="codex",
        workspace_root=None,
        include_platform_defaults=True,
    )
    assert (codex / "skills").resolve() in dirs

    monkeypatch.delenv("CODEX_HOME")
    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert codex_skills.CODEX_SKILLS_DIR == Path("~/.codex/skills")
    assert hook_setup._codex_hooks_path() == Path("~/.codex/hooks.json").expanduser()


# --- F147: PowerShell hint and BOM session logs ----------------------------------------------


def test_workspace_required_message_quotes_wrappers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cyt_dir = tmp_path / "John Smith" / ".claude" / "hooks" / "cyt"
    monkeypatch.setattr(workspace_resolution, "agent_cyt_uv_dir", lambda _agent: cyt_dir)
    message = workspace_resolution.hook_setup_workspace_required_message(agent="claude")
    ps1 = cyt_dir / "uv.ps1"
    sh = cyt_dir / "uv.sh"
    assert f'powershell -NoProfile -ExecutionPolicy Bypass -File "{ps1}" hook claude' in message
    assert f'"{sh}" hook claude' in message


def test_session_log_with_bom_keeps_agent(tmp_path: Path) -> None:
    log = tmp_path / "s.jsonl"
    log.write_bytes(
        b'\xef\xbb\xbf{"type":"meta","agent":"cursor"}\n{"kind":"tool","key":"k"}\n',
    )
    agent, items = read_session_log_file(log)
    assert agent == "cursor"
    assert items == [{"kind": "tool", "key": "k"}]


# --- F112: --yes and prompts on closed / non-TTY stdin ---------------------------------------


@pytest.mark.parametrize(
    ("argv", "expected"),
    [
        (["hook", "claude", "--yes"], True),
        (["hook", "--yes", "claude"], True),
        (["hook", "codex", "-y"], True),
        (["hook", "cursor"], False),
    ],
)
def test_hook_parser_yes_reaches_run_hook_setup(
    monkeypatch: pytest.MonkeyPatch,
    argv: list[str],
    expected: bool,
) -> None:
    from cyt.proxy import cli_impl

    calls: list[bool] = []
    monkeypatch.setattr(
        "cyt.hook.setup_wizard.run_hook_setup",
        lambda **kwargs: calls.append(kwargs["assume_yes"]),
    )
    args = cli_impl._build_parser().parse_args(argv)
    cli_impl._run_hook_setup_command(args)
    assert calls == [expected]


def test_prompt_eof_returns_default(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert proxy_wizard._prompt("Port", "8080") == "8080"
    assert proxy_wizard._prompt_yes_no("Continue?", default_yes=False) is False
    assert "no input available on stdin" in capsys.readouterr().err


def test_prompt_eof_without_default_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit, match="interactive terminal"):
        proxy_wizard._prompt("Model name")


def test_required_prompt_eof_does_not_spin(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    with pytest.raises(SystemExit):
        proxy_wizard._prompt_required("API base", "")


@pytest.fixture
def fresh_prompt_eof_state(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        proxy_wizard,
        "_PROMPT_EOF_STATE",
        {"closed": False, "last_text": None, "repeats": 0},
    )
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))


@pytest.mark.usefixtures("fresh_prompt_eof_state")
def test_same_prompt_for_several_models_uses_default_each_time() -> None:
    # e.g. ``cyt add-costs < /dev/null`` asks the same domain_match prompt per model.
    answers = [
        proxy_wizard._prompt_domain_match("openai", None, base_url="https://x.test", required=True)
        for _model in range(3)
    ]
    assert answers[0]
    assert answers == [answers[0]] * 3


@pytest.mark.usefixtures("fresh_prompt_eof_state")
def test_validation_loop_rejecting_its_default_stops_at_once(
    capsys: pytest.CaptureFixture[str],
) -> None:
    with pytest.raises(SystemExit, match="interactive terminal"):
        proxy_wizard._prompt_pruner_input_cost(1e-3, max_input_cost_per_token=1e-9)
    assert capsys.readouterr().err.count("using the default") == 1


@pytest.mark.usefixtures("fresh_prompt_eof_state")
def test_stale_eof_does_not_stop_an_unrelated_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    assert proxy_wizard._prompt("Port", "8080") == "8080"
    answers = iter(["", "value"])
    monkeypatch.setattr(proxy_wizard, "_prompt", lambda _text, _default=None: next(answers))
    assert proxy_wizard._prompt_required("API base") == "value"


def test_prompt_reads_piped_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO("9000\n"))
    assert proxy_wizard._prompt("Port", "8080") == "9000"


def test_env_secret_prompt_eof_writes_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _eof(_prompt: str = "") -> str:
        raise EOFError

    monkeypatch.setattr("cyt.proxy.setup_wizard.getpass.getpass", _eof)
    monkeypatch.setattr(proxy_wizard, "collect_key_var_names", lambda _m, config=None: ["K"])
    env_path = tmp_path / ".env"
    proxy_wizard._prompt_env_secrets({}, env_path)
    assert not env_path.exists()


# --- F142: --debug stays outside the quoted executable ---------------------------------------


def test_powershell_snippet_appends_debug_after_quoted_wrapper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wrapper = r"C:\Users\John Smith\.cursor\hooks\cyt-client.cmd"
    monkeypatch.setattr(hook_setup, "is_windows", lambda: True)
    monkeypatch.setattr(hook_setup, "cyt_client_command", lambda **_kw: wrapper)
    snippet = hook_setup.format_hook_stdin_test_command(debug=True)
    assert snippet.splitlines()[-1] == f'\'@ | & "{wrapper}" --debug'


def test_posix_snippet_appends_debug(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_setup, "is_windows", lambda: False)
    monkeypatch.setattr(hook_setup, "cyt_client_command", lambda **_kw: "cyt-client")
    snippet = hook_setup.format_hook_stdin_test_command(debug=True)
    assert snippet.splitlines()[0] == "cat <<'EOF' | cyt-client --debug"
