"""Hook wrapper scripts and inline hook commands on Windows and POSIX."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest

from cyt.hook import cli_invocation
from cyt.hook.cli_invocation import (
    HookCliInvocation,
    cursor_hook_client_command,
    cursor_hook_daemon_start_command,
    ensure_hook_wrapper_scripts_for_hooks_file,
    infer_hook_wrapper_mode_from_command,
    is_hook_shell_wrapper_command,
    prefix_agent_hook_command,
    prefix_command_env,
)
from cyt_client import hook_executable, hook_invocation
from cyt_client.hook_executable import (
    quote_for_cmd_exe,
    quote_hook_script_path,
    unquote_hook_command,
)
from cyt_client.hook_invocation import (
    _write_windows_wrapper,
    install_windows_cyt_mcp_dev_wrapper,
    windows_inline_env_command,
    windows_wrapper_text,
)
from cyt_client.mcp_entry import (
    _inner_command_from_windows_wrapper,
    _strip_env_prefix,
    build_cyt_mcp_mcp_server_entry,
    is_cyt_dev_hook_command,
)

windows_only = pytest.mark.skipif(sys.platform != "win32", reason="runs cmd.exe")
posix_only = pytest.mark.skipif(sys.platform == "win32", reason="runs a POSIX shell")

# Characters cmd.exe treats specially: a space, a lone percent sign, delayed-expansion marks,
# a command separator and a non-ASCII letter.
_AWKWARD_DIR = "sp ace 50% !bang! a&b é"

_ECHO_SCRIPT = """\
import json, os, sys
names = ("CYT_WORKSPACE", "CYT_LAUNCH_AGENT", "CYT_VALUE")
payload = {"argv": sys.argv[1:], "env": {k: os.environ[k] for k in names if k in os.environ}}
with open(os.environ["FH_OUT"], "w", encoding="utf-8") as handle:
    json.dump(payload, handle)
sys.exit(int(os.environ.get("FH_EXIT", "0")))
"""


def _echo_command(directory: Path, *args: str) -> str:
    """A cmd.exe command line that runs the echo script stored in *directory*."""
    directory.mkdir(parents=True, exist_ok=True)
    script = directory / "echo.py"
    script.write_text(_ECHO_SCRIPT, encoding="utf-8")
    tail = subprocess.list2cmdline(list(args))
    command = f'{quote_for_cmd_exe(sys.executable)} "{script}"'
    return f"{command} {tail}" if tail else command


def _run_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, **extra: str) -> Path:
    out = tmp_path / "out.json"
    monkeypatch.setenv("FH_OUT", str(out))
    for name in (
        "CYT_WORKSPACE",
        "CYT_LAUNCH_AGENT",
        "CYT_VALUE",
        "CURSOR_PROJECT_DIR",
        "CURSOR_WORKSPACE_FOLDER",
        "CLAUDE_PROJECT_DIR",
        "CODEX_PROJECT_DIR",
    ):
        monkeypatch.delenv(name, raising=False)
    for key, value in extra.items():
        monkeypatch.setenv(key, value)
    return out


def _read(out: Path) -> dict[str, object]:
    loaded: dict[str, object] = json.loads(out.read_text(encoding="utf-8"))
    return loaded


# --- .cmd wrapper text -----------------------------------------------------------------


def test_windows_wrapper_text_has_single_crlf_and_no_delayed_expansion() -> None:
    text = windows_wrapper_text(
        r'"C:\tools\uv.exe" run',
        env={"CYT_WORKSPACE": "${workspaceFolder}", "CYT_LAUNCH_AGENT": "cursor"},
    )
    assert "\r\r\n" not in text
    assert text.endswith("\r\n")
    assert text.replace("\r\n", "").count("\n") == 0
    lines = text.split("\r\n")
    assert lines[0] == "@echo off"
    assert lines[1] == "setlocal DisableDelayedExpansion"
    assert "EnableDelayedExpansion" not in text
    assert "!" not in text
    assert (
        'if not defined CYT_WORKSPACE if defined CURSOR_PROJECT_DIR set "CYT_WORKSPACE='
        '%CURSOR_PROJECT_DIR%"'
    ) in lines
    assert 'set "CYT_LAUNCH_AGENT=cursor"' in lines
    assert "chcp" not in text


def test_windows_wrapper_text_doubles_percent_and_switches_code_page_for_non_ascii() -> None:
    text = windows_wrapper_text(
        r'"C:\Users\José\50% off\uv.exe" run',
        env={"CYT_X": "100%"},
        forward_args=True,
    )
    lines = text.split("\r\n")
    assert lines[:2] == ["@echo off", "chcp 65001 >nul"]
    assert 'set "CYT_X=100%%"' in lines
    assert r'"C:\Users\José\50%% off\uv.exe" run %*' in lines


def test_write_windows_wrapper_bytes_have_no_doubled_carriage_return(tmp_path: Path) -> None:
    wrapper = tmp_path / "hooks" / "cyt-client.cmd"
    _write_windows_wrapper(wrapper, "cyt-client", env={"CYT_LAUNCH_AGENT": "cursor"})
    data = wrapper.read_bytes()
    assert b"\r\r\n" not in data
    assert data.count(b"\r\n") == data.count(b"\n") == 4
    assert not list(wrapper.parent.glob("*.tmp"))


def test_inner_command_parser_reads_new_wrapper_format(tmp_path: Path) -> None:
    repo = tmp_path / "50% repo"
    inner = f'"C:\\tools\\uv.exe" run --directory "{repo}" src/cyt_client/cli.py'
    wrapper = tmp_path / "cyt-client-dev.cmd"
    _write_windows_wrapper(wrapper, inner, env={"CYT_WORKSPACE": "${workspaceFolder}"})
    assert _inner_command_from_windows_wrapper(str(wrapper)) == inner
    forwarding = tmp_path / "mcp-dev.cmd"
    _write_windows_wrapper(forwarding, inner + " é", forward_args=True)
    assert _inner_command_from_windows_wrapper(str(forwarding)) == inner + " é"


# --- .cmd wrappers really executed by cmd.exe ------------------------------------------


@windows_only
def test_cmd_wrapper_runs_command_in_awkward_directory(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    awkward = tmp_path / _AWKWARD_DIR
    out = _run_env(tmp_path, monkeypatch, CURSOR_PROJECT_DIR=str(awkward))
    wrapper = tmp_path / "hooks dir" / "cyt-client.cmd"
    _write_windows_wrapper(
        wrapper,
        _echo_command(awkward, "hook", "daemon", "start"),
        env={"CYT_WORKSPACE": "${workspaceFolder}", "CYT_VALUE": "100% !sure! a&b é"},
    )
    result = subprocess.run(f'cmd.exe /d /c ""{wrapper}""', check=False)
    assert result.returncode == 0
    payload = _read(out)
    assert payload["argv"] == ["hook", "daemon", "start"]
    assert payload["env"] == {"CYT_WORKSPACE": str(awkward), "CYT_VALUE": "100% !sure! a&b é"}


@windows_only
def test_cmd_wrapper_keeps_existing_workspace_and_returns_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _run_env(
        tmp_path,
        monkeypatch,
        CYT_WORKSPACE=r"C:\already set",
        CURSOR_PROJECT_DIR=r"C:\ignored",
        FH_EXIT="3",
    )
    wrapper = tmp_path / "cyt-client.cmd"
    _write_windows_wrapper(
        wrapper,
        _echo_command(tmp_path / "plain"),
        env={"CYT_WORKSPACE": "${workspaceFolder}"},
    )
    result = subprocess.run(f'cmd.exe /d /c ""{wrapper}""', check=False)
    assert result.returncode == 3
    assert _read(out)["env"] == {"CYT_WORKSPACE": r"C:\already set"}


@windows_only
def test_mcp_dev_cmd_wrapper_forwards_arguments_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _run_env(tmp_path, monkeypatch)
    wrapper = tmp_path / "mcp-dev.cmd"
    _write_windows_wrapper(wrapper, _echo_command(tmp_path / _AWKWARD_DIR), forward_args=True)
    forwarded = ["--workspace", r"C:\work !now! 50% a&b", "--agent", "cursor"]
    result = subprocess.run([str(wrapper), *forwarded], check=False)
    assert result.returncode == 0
    assert _read(out)["argv"] == forwarded


@windows_only
def test_install_windows_cyt_mcp_dev_wrapper_uses_agent_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("HOME", str(tmp_path))
    wrapper = install_windows_cyt_mcp_dev_wrapper(dev_repo_root=tmp_path / "repo", agent="claude")
    text = wrapper.read_text(encoding="utf-8")
    assert wrapper == hook_invocation.cyt_mcp_dev_wrapper_path("claude")
    assert wrapper != hook_invocation.cyt_mcp_dev_wrapper_path("cursor")
    assert "DisableDelayedExpansion" in text
    assert text.rstrip().endswith("src/cyt_mcp/cli.py %*")


# --- inline `cmd /c` env prefix ---------------------------------------------------------


def test_windows_inline_env_command_never_requotes_the_command() -> None:
    env = {"CYT_WORKSPACE": "${workspaceFolder}", "CYT_LAUNCH_AGENT": "claude"}
    daemon = r'"C:\U\x\cyt.exe" hook daemon start --unattended'
    assert windows_inline_env_command(env, daemon) == (
        'cmd /c "set "CYT_WORKSPACE=${workspaceFolder}" && set "CYT_LAUNCH_AGENT=claude" && '
        + daemon
        + '"'
    )
    assert (
        windows_inline_env_command({"A": "1"}, "cyt-client") == 'cmd /c "set "A=1" && cyt-client"'
    )
    assert windows_inline_env_command({"A": "1"}, r"C:\h\other.cmd") == (
        r'cmd /c "set "A=1" && call "C:\h\other.cmd""'
    )
    assert windows_inline_env_command({"A": "1"}, r'"C:\h h\other.cmd"') == (
        r'cmd /c "set "A=1" && call "C:\h h\other.cmd""'
    )


def test_prefix_command_env_windows_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_invocation, "is_windows", lambda: True)
    monkeypatch.setattr(hook_invocation, "is_windows", lambda: True)
    daemon = "cyt hook daemon start --unattended"
    expected = 'cmd /c "set "CYT_HOOK_DEBUG=1" && cyt hook daemon start --unattended"'
    assert prefix_command_env({"CYT_HOOK_DEBUG": "1"}, daemon) == expected
    assert hook_invocation.prefix_command_env({"CYT_HOOK_DEBUG": "1"}, daemon) == expected
    wrapper = r"C:\Users\me\.cursor\hooks\cyt-client.cmd"
    assert prefix_command_env({"A": "1"}, wrapper) == wrapper
    assert prefix_command_env({"A": "1"}, f'"{wrapper}"') == f'"{wrapper}"'
    assert prefix_command_env({}, daemon) == daemon


def test_prefix_command_env_posix_branch(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli_invocation, "is_windows", lambda: False)
    monkeypatch.setattr(hook_invocation, "is_windows", lambda: False)
    assert prefix_command_env({"A": "1", "B": "2"}, "cyt-client") == "A=1 B=2 cyt-client"
    assert hook_invocation.prefix_command_env({"A": "1"}, "cyt-client") == "A=1 cyt-client"
    wrapper = "/home/me/.cursor/hooks/cyt-client.sh"
    assert prefix_command_env({"A": "1"}, wrapper) == wrapper


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ('cmd /c "set "A=1" && cyt-client"', "cyt-client"),
        ('cmd /c "set "A=1" && set "B=2" && call "C:\\h\\x.cmd""', "C:\\h\\x.cmd"),
        ("cmd /c set A=1 && cyt-client", "cyt-client"),
        ('cmd /d /s /c "set "A=1" && cyt-client"', "cyt-client"),
        ("A=1 B=2 cyt-client", "B=2 cyt-client"),
    ],
)
def test_strip_env_prefix_understands_inline_cmd_forms(command: str, expected: str) -> None:
    assert _strip_env_prefix(command) == expected


def test_dev_hook_command_is_recognised_through_cmd_prefix() -> None:
    inner = r'"C:\tools\uv.exe" run --directory "C:\repo" src/cyt_client/cli.py'
    command = windows_inline_env_command({"CYT_LAUNCH_AGENT": "claude"}, inner)
    assert is_cyt_dev_hook_command(command)
    assert hook_invocation.is_cyt_hook_command(command)
    assert hook_invocation._command_uses_launch_agent_prefix(command)


@windows_only
@pytest.mark.parametrize("shell", [False, True], ids=["create-process", "parent-cmd"])
def test_inline_env_command_runs_daemon_style_command(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    shell: bool,
) -> None:
    out = _run_env(tmp_path, monkeypatch)
    # A parent cmd.exe re-parses the line, so `&` and `%` in a path are left to the
    # CreateProcess case, which is how agents normally start hook commands.
    directory = tmp_path / ("with space !x!" if shell else "with space !x! 50% a&b é")
    inner = _echo_command(directory, "hook", "daemon", "start", "--unattended")
    command = prefix_agent_hook_command(inner, agent="claude")
    assert command.startswith('cmd /c "set "CYT_WORKSPACE=${workspaceFolder}" && ')
    result = subprocess.run(command, shell=shell, check=False)
    assert result.returncode == 0
    payload = _read(out)
    assert payload["argv"] == ["hook", "daemon", "start", "--unattended"]
    # No trailing space: `set K=V && ...` would have stored "claude ".
    assert payload["env"] == {
        "CYT_WORKSPACE": "${workspaceFolder}",
        "CYT_LAUNCH_AGENT": "claude",
    }


@windows_only
def test_inline_env_command_runs_bare_and_batch_commands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _run_env(tmp_path, monkeypatch, FH_EXIT="5")
    batch = tmp_path / "bat dir" / "other.cmd"
    _write_windows_wrapper(batch, _echo_command(tmp_path / "plain", "from-batch"))
    command = windows_inline_env_command({"CYT_LAUNCH_AGENT": "codex"}, f'"{batch}"')
    result = subprocess.run(command, check=False)
    assert result.returncode == 5
    payload = _read(out)
    assert payload["argv"] == ["from-batch"]
    assert payload["env"] == {"CYT_LAUNCH_AGENT": "codex"}
    bare = windows_inline_env_command({"CYT_LAUNCH_AGENT": "codex"}, "hostname")
    assert subprocess.run(bare, check=False, capture_output=True).returncode == 0


# --- wrapper paths written to hooks.json ------------------------------------------------


def test_quote_hook_script_path_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_executable, "is_windows", lambda: True)
    plain = r"C:\Users\me\.cursor\hooks\cyt-client.cmd"
    spaced = r"C:\Users\John Smith\.cursor\hooks\cyt-client.cmd"
    assert quote_hook_script_path(plain) == plain
    assert quote_hook_script_path(spaced) == f'"{spaced}"'
    assert quote_hook_script_path(r"C:\R&D\cyt-client.cmd") == r'"C:\R&D\cyt-client.cmd"'
    assert unquote_hook_command(f'  "{spaced}" ') == spaced


def test_quote_hook_script_path_posix(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_executable, "is_windows", lambda: False)
    plain = "/home/me/.cursor/hooks/cyt-client.sh"
    spaced = "/home/john smith/.cursor/hooks/cyt-client.sh"
    assert quote_hook_script_path(plain) == plain
    assert quote_hook_script_path(spaced) == f'"{spaced}"'
    dollar = "/home/a $b/cyt-client.sh"
    assert quote_hook_script_path(dollar) == f"'{dollar}'"
    assert unquote_hook_command(f"'{dollar}'") == dollar
    assert unquote_hook_command(f'"{spaced}"') == spaced


@pytest.mark.parametrize(
    "command",
    [
        '"C:\\Users\\John Smith\\.cursor\\hooks\\cyt-client-dev.cmd"',
        '"/home/john smith/.cursor/hooks/cyt-client-dev.sh"',
        "'/home/a $b/.cursor/hooks/cyt-hook-daemon-start-dev.sh'",
    ],
)
def test_quoted_wrapper_commands_are_still_recognised(command: str) -> None:
    assert is_hook_shell_wrapper_command(command)
    assert infer_hook_wrapper_mode_from_command(command) == "dev"
    assert cli_invocation.is_dev_cyt_hook_command(command)
    assert hook_invocation.is_cyt_hook_command(command)


def test_cursor_hook_commands_are_quoted_and_repairable_when_home_has_a_space(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "John Smith"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    invocation = HookCliInvocation(mode="installed")

    client = cursor_hook_client_command(invocation=invocation)
    daemon = cursor_hook_daemon_start_command(invocation=invocation)
    assert client == cursor_hook_client_command(invocation=invocation, install_wrappers=False)
    for command in (client, daemon):
        assert command.startswith('"') and command.endswith('"')
        assert is_hook_shell_wrapper_command(command)
        assert prefix_agent_hook_command(command, agent="cursor") == command
        assert Path(unquote_hook_command(command)).is_file()

    hooks_json = home / ".cursor" / "hooks.json"
    hooks_json.write_text(
        json.dumps({"hooks": {"sessionStart": [{"command": daemon}, {"command": client}]}}),
        encoding="utf-8",
    )
    assert ensure_hook_wrapper_scripts_for_hooks_file(hooks_json) == []
    client_path = Path(unquote_hook_command(client))
    client_path.unlink()
    repaired = ensure_hook_wrapper_scripts_for_hooks_file(hooks_json)
    assert client_path in repaired
    assert client_path.is_file()


@windows_only
def test_quoted_cmd_wrapper_path_with_space_runs_through_cmd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    out = _run_env(tmp_path, monkeypatch)
    wrapper = tmp_path / "John Smith" / ".cursor" / "hooks" / "cyt-client.cmd"
    _write_windows_wrapper(wrapper, _echo_command(tmp_path / "plain", "ran"))
    command = quote_hook_script_path(wrapper)
    assert subprocess.run(command, shell=True, check=False).returncode == 0
    assert _read(out)["argv"] == ["ran"]


@posix_only
def test_quoted_sh_wrapper_path_with_space_runs_through_sh(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "john smith"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    marker = tmp_path / "ran"
    monkeypatch.setattr(
        cli_invocation,
        "_inline_cyt_client_command",
        lambda **_kwargs: f"touch '{marker}'",
    )
    command = cursor_hook_client_command(invocation=HookCliInvocation(mode="installed"))
    assert subprocess.run(command, shell=True, check=False).returncode == 0
    assert marker.is_file()


# --- MCP dev entry ----------------------------------------------------------------------


@pytest.mark.parametrize("windows", [True, False])
@pytest.mark.parametrize("agent", ["cursor", "claude", "codex"])
def test_dev_mcp_entry_runs_uv_directly_on_every_os(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    windows: bool,
    agent: str,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setattr(hook_executable, "is_windows", lambda: windows)
    monkeypatch.setattr(hook_invocation, "is_windows", lambda: windows)
    repo = tmp_path / "repo !x!"
    entry = build_cyt_mcp_mcp_server_entry(
        agent,
        dev_repo_root=repo,
        dev_script_rel="src/cyt_mcp/cli.py",
    )
    assert hook_executable.is_uv_hook_command(entry["command"])
    assert entry["args"][:6] == [
        "run",
        "--directory",
        str(repo),
        "src/cyt_mcp/cli.py",
        "--agent",
        agent,
    ]
    # No wrapper script is written, so nothing lands in another agent's directory.
    assert not list(tmp_path.rglob("*.cmd"))
    assert not hook_invocation.cyt_mcp_dev_wrapper_path("cursor").exists()
