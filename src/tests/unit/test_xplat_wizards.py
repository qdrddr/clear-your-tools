"""Cross-platform regressions for hook setup, pairing config writes, secrets and recipes."""

from __future__ import annotations

import io
import json
import os
import stat
import sys
from collections.abc import Generator
from pathlib import Path
from typing import Any

import pytest

import cyt.hook.setup_wizard as hook_setup
import cyt.launch.env_report as env_report
import cyt.launch.secrets as secrets
import cyt_client.pairing as pairing
from cyt.hook import workspace_resolution
from cyt.hook.install_scope import CytInstallScope

_WIN_CLIENT = (
    r'cmd /c "set "CYT_WORKSPACE=${workspaceFolder}" && '
    r'"C:\Users\x y\.local\bin\cyt-client.exe""'
)
_WIN_DAEMON = (
    r'cmd /c "set "CYT_WORKSPACE=${workspaceFolder}" && set "CYT_LAUNCH_AGENT=claude" && '
    r'"C:\Users\x y\.local\bin\cyt.EXE" hook daemon start --unattended"'
)
_POSIX_CLIENT_WITH_SPACE = '"/Users/John Doe/.local/bin/cyt-client"'
_POSIX_DAEMON_WITH_SPACE = (
    'CYT_WORKSPACE=${workspaceFolder} "/Users/John Doe/.local/bin/cyt" hook daemon start'
)


def _entry(command: str) -> dict[str, Any]:
    return {"type": "command", "command": command, "timeout": 10}


def _upsert(hooks: dict[str, Any], client: str, daemon: str) -> tuple[dict[str, Any], bool]:
    return hook_setup.upsert_cyt_hooks(
        hooks,
        user_prompt_entry=_entry(client),
        session_start_entry=_entry(daemon),
        session_end_entry=_entry(client),
        pre_tool_use_entry=_entry(client),
        post_tool_use_entry=_entry(client),
        pre_compact_entry=_entry(client),
    )


# --- F31: installed-mode commands are recognised -------------------------------------------


@pytest.mark.parametrize(
    "command",
    [_WIN_CLIENT, _WIN_DAEMON, _POSIX_CLIENT_WITH_SPACE, _POSIX_DAEMON_WITH_SPACE],
)
def test_installed_hook_commands_are_recognised(command: str) -> None:
    assert hook_setup._is_cyt_hook_command(command)


@pytest.mark.parametrize(
    "command",
    ['"C:\\tools\\other-client.exe"', "/opt/cyt-client-old/run.sh", "echo hello"],
)
def test_unrelated_commands_are_not_recognised(command: str) -> None:
    assert not hook_setup._is_cyt_hook_command(command)


@pytest.mark.parametrize(
    ("client", "daemon"),
    [(_WIN_CLIENT, _WIN_DAEMON), (_POSIX_CLIENT_WITH_SPACE, _POSIX_DAEMON_WITH_SPACE)],
)
def test_installed_hooks_upsert_is_idempotent_and_uninstall_removes_them(
    tmp_path: Path,
    client: str,
    daemon: str,
) -> None:
    user_hook = {"type": "command", "command": "echo user"}
    hooks: dict[str, Any] = {"SessionStart": [{"hooks": [user_hook]}]}
    merged, changed = _upsert(hooks, client, daemon)
    assert changed
    again, changed_again = _upsert(merged, client, daemon)
    assert not changed_again
    assert again == merged

    path = tmp_path / "settings.json"
    path.write_text(json.dumps({"hooks": merged}), encoding="utf-8")
    assert hook_setup.uninstall_hooks_from_file(path)
    remaining = json.loads(path.read_text(encoding="utf-8"))["hooks"]
    assert not hook_setup.cyt_hook_command_exists(remaining)
    assert remaining["SessionStart"] == [{"hooks": [user_hook]}]


def test_generated_installed_entries_round_trip() -> None:
    from cyt.hook.cli_invocation import HookCliInvocation

    invocation = HookCliInvocation(mode="installed", repo_root=None)
    client = hook_setup.cyt_client_entry(agent="claude", invocation=invocation)["command"]
    daemon = hook_setup.cyt_daemon_start_entry(
        agent="claude",
        set_launch_agent=True,
        invocation=invocation,
    )["command"]
    assert hook_setup._is_cyt_hook_command(client)
    assert hook_setup._is_cyt_hook_command(daemon)
    # The executable must not be wrapped in a second pair of quotes (cmd cannot run that).
    assert '&& ""' not in daemon


# --- F110 / F201: matcher-scoped wrappers and idempotence -----------------------------------


def test_cyt_hook_never_joins_matcher_scoped_wrapper() -> None:
    user_wrapper = {"matcher": "compact", "hooks": [{"type": "command", "command": "echo u"}]}
    hooks = {"SessionStart": [json.loads(json.dumps(user_wrapper))]}
    merged, changed = hook_setup.upsert_cyt_hook(
        hooks,
        _entry("cyt hook daemon start --unattended"),
        event_name="SessionStart",
    )
    assert changed
    assert merged["SessionStart"][0] == user_wrapper
    cyt_wrapper = merged["SessionStart"][1]
    assert "matcher" not in cyt_wrapper
    assert cyt_wrapper["hooks"][0]["command"] == "cyt hook daemon start --unattended"


def test_bare_upsert_twice_reports_no_change() -> None:
    merged, _ = _upsert({}, "cyt-client", "cyt hook daemon start --unattended")
    _again, changed = _upsert(merged, "cyt-client", "cyt hook daemon start --unattended")
    assert not changed


# --- F200: unreadable hook configs ----------------------------------------------------------


def test_bom_settings_are_parsed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "settings.json"
    merged, _ = _upsert({}, "cyt-client", "cyt hook daemon start --unattended")
    path.write_text("\ufeff" + json.dumps({"hooks": merged}), encoding="utf-8")
    monkeypatch.setattr(hook_setup, "CLAUDE_SETTINGS_PATH", path)
    assert hook_setup.pre_tool_use_hooks_installed("claude")


def test_invalid_settings_probe_warns_and_write_path_refuses(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / "settings.json"
    original = '{\n  // comment\n  "hooks": {},\n}\n'
    path.write_text(original, encoding="utf-8")
    monkeypatch.setattr(hook_setup, "CLAUDE_SETTINGS_PATH", path)
    assert not hook_setup.pre_tool_use_hooks_installed("claude")
    assert str(path) in capsys.readouterr().err
    with pytest.raises(SystemExit):
        hook_setup._load_json_object(path)
    assert path.read_text(encoding="utf-8") == original


# --- F111 / F52 / F128: atomic config writes ------------------------------------------------


def test_config_write_retries_sharing_violation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    config_dir = tmp_path / "agent"
    config_dir.mkdir()
    path = config_dir / "settings.json"
    path.write_text("{}", encoding="utf-8")
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        calls["n"] += 1
        if calls["n"] == 1:
            raise PermissionError(32, "in use")
        real_replace(src, dst)

    monkeypatch.setattr("cyt.platform.atomic.os.replace", flaky_replace)
    monkeypatch.setattr("cyt.platform.atomic.time.sleep", lambda _s: None)
    hook_setup._write_json_object(path, {"a": 1})
    assert json.loads(path.read_text(encoding="utf-8")) == {"a": 1}
    assert calls["n"] == 2
    assert [p.name for p in config_dir.iterdir()] == ["settings.json"]


def test_config_write_keeps_symlink(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "settings.json"
    real.parent.mkdir()
    real.write_text("{}", encoding="utf-8")
    link = tmp_path / "settings.json"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks are not available (Windows without developer mode)")
    pairing.atomic_write_config_text(link, '{"a": 1}\n')
    assert link.is_symlink()
    assert real.read_text(encoding="utf-8") == '{"a": 1}\n'


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_config_write_keeps_private_mode(tmp_path: Path) -> None:
    path = tmp_path / ".claude.json"
    path.write_text("{}", encoding="utf-8")
    path.chmod(0o600)
    pairing.atomic_write_config_text(path, '{"a": 1}\n')
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


# --- F32: pairing never overwrites an unparsable user config -------------------------------


@pytest.mark.parametrize(
    "content",
    ['{"oauthAccount": {"x": 1}, // c\n}', "\ufeff{not json", "[1, 2]"],
)
def test_pairing_leaves_unparsable_mcp_config_alone(
    tmp_path: Path,
    content: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = tmp_path / ".claude.json"
    path.write_text(content, encoding="utf-8")
    assert not pairing._ensure_json_mcp_server(path, "claude", verbose=False)
    assert path.read_text(encoding="utf-8") == content
    assert "leaving file unchanged" in capsys.readouterr().err


def test_read_json_config_object_accepts_bom(tmp_path: Path) -> None:
    path = tmp_path / "mcp.json"
    path.write_text('\ufeff{"mcpServers": {}}', encoding="utf-8")
    assert pairing.read_json_config_object(path) == {"mcpServers": {}}
    assert pairing.read_json_config_object(tmp_path / "missing.json") == {}


# --- F33: .vscode/settings.json is JSONC ----------------------------------------------------


def _vscode_settings(root: Path) -> Path:
    path = root / ".vscode" / "settings.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


def test_vscode_settings_with_comments_are_not_rewritten(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    path = _vscode_settings(tmp_path)
    original = '{\n  // keep me\n  "editor.tabSize": 2, /* "x": "//" */\n}\n'
    path.write_text(original, encoding="utf-8")
    assert not workspace_resolution.ensure_vscode_terminal_workspace_env(tmp_path)
    assert path.read_text(encoding="utf-8") == original
    assert "terminal.integrated.env" in capsys.readouterr().err


def test_vscode_settings_trailing_comma_and_bom_keep_other_keys(tmp_path: Path) -> None:
    path = _vscode_settings(tmp_path)
    path.write_text('\ufeff{"editor.tabSize": 2, "url": "http://a//b",}', encoding="utf-8")
    assert workspace_resolution.ensure_vscode_terminal_workspace_env(tmp_path)
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["editor.tabSize"] == 2
    assert data["url"] == "http://a//b"
    assert data["terminal.integrated.env.windows"]["CYT_WORKSPACE"] == "${workspaceFolder}"
    assert workspace_resolution.remove_vscode_terminal_workspace_env(tmp_path)
    assert json.loads(path.read_text(encoding="utf-8")) == {
        "editor.tabSize": 2,
        "url": "http://a//b",
    }


def test_invalid_vscode_settings_are_not_rewritten(tmp_path: Path) -> None:
    path = _vscode_settings(tmp_path)
    path.write_text("{ broken", encoding="utf-8")
    assert not workspace_resolution.ensure_vscode_terminal_workspace_env(tmp_path)
    assert path.read_text(encoding="utf-8") == "{ broken"


# --- F112: non-interactive prompts ----------------------------------------------------------


def test_non_tty_mcp_migration_requires_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    monkeypatch.delenv(hook_setup.CYT_HOOK_ASSUME_YES_ENV, raising=False)
    scope = CytInstallScope(workspace_root=tmp_path)
    assert hook_setup._prompt_prevent_hallucinations_mcp_migration(
        "claude",
        install_scope=scope,
    ) == (False, False)
    assert hook_setup.CYT_HOOK_ASSUME_YES_ENV in capsys.readouterr().err
    migrate_user, _ = hook_setup._prompt_prevent_hallucinations_mcp_migration(
        "claude",
        install_scope=scope,
        assume_yes=True,
    )
    assert migrate_user
    monkeypatch.setenv(hook_setup.CYT_HOOK_ASSUME_YES_ENV, "1")
    migrate_user, _ = hook_setup._prompt_prevent_hallucinations_mcp_migration(
        "claude",
        install_scope=scope,
    )
    assert migrate_user


def test_prompts_use_default_when_stdin_is_closed(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    assert hook_setup._prompt("Name", "dflt") == "dflt"
    assert hook_setup._prompt_yes_no("Ok?", default_yes=False) is False
    assert hook_setup._prompt_choice("Pick", ["a", "b"], 1) == "b"


# --- F142 / F186: copy-paste hook test snippet ----------------------------------------------


def test_windows_stdin_snippet_uses_call_operator_and_debug_flag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(hook_setup, "is_windows", lambda: True)
    monkeypatch.setattr(
        hook_setup,
        "cyt_client_command",
        lambda **_kw: r'"C:\Users\x y\.local\bin\cyt-client.exe"',
    )
    snippet = hook_setup.format_hook_stdin_test_command(debug=True)
    last = snippet.splitlines()[-1]
    assert last == r"""'@ | & "C:\Users\x y\.local\bin\cyt-client.exe" --debug"""
    assert "CYT_HOOK_DEBUG" not in snippet


def test_posix_stdin_snippet_appends_debug_flag(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(hook_setup, "is_windows", lambda: False)
    monkeypatch.setattr(hook_setup, "cyt_client_command", lambda **_kw: "cyt-client")
    snippet = hook_setup.format_hook_stdin_test_command(debug=True)
    assert "cyt-client --debug" in snippet
    assert "& " not in snippet


# --- F202: CLAUDE_CONFIG_DIR ----------------------------------------------------------------


def test_claude_config_dir_is_honored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CLAUDE_CONFIG_DIR", str(tmp_path))
    monkeypatch.setattr(
        pairing,
        "_AGENT_HOOK_PATHS",
        {**pairing._AGENT_HOOK_PATHS, "claude": pairing._DEFAULT_CLAUDE_HOOKS_PATH},
    )
    monkeypatch.setattr(
        pairing,
        "_AGENT_MCP_PATHS",
        {**pairing._AGENT_MCP_PATHS, "claude": pairing._DEFAULT_CLAUDE_MCP_PATH},
    )
    monkeypatch.setattr(
        hook_setup,
        "CLAUDE_SETTINGS_PATH",
        hook_setup._DEFAULT_CLAUDE_SETTINGS_PATH,
    )
    monkeypatch.setattr(hook_setup, "CLAUDE_SKILLS_DIR", hook_setup._DEFAULT_CLAUDE_SKILLS_DIR)
    monkeypatch.setitem(
        workspace_resolution._AGENT_HOOKS_HOME,
        "claude",
        workspace_resolution._DEFAULT_CLAUDE_HOOKS_HOME,
    )
    assert hook_setup._claude_settings_path() == tmp_path / "settings.json"
    assert hook_setup._claude_skills_dir() == tmp_path / "skills"
    assert pairing._agent_hook_path("claude") == tmp_path / "settings.json"
    assert pairing._agent_mcp_path("claude") == tmp_path / ".claude.json"
    assert workspace_resolution.agent_cyt_uv_dir("claude") == tmp_path / "hooks" / "cyt"

    monkeypatch.delenv("CLAUDE_CONFIG_DIR")
    assert pairing._agent_mcp_path("claude") == Path("~/.claude.json").expanduser()
    assert hook_setup._claude_skills_dir() == Path("~/.claude/skills")


# --- F67 / F97 / F131 / F141 / F148: Windows Credential Manager size limit ------------------


@pytest.fixture
def small_keyring(monkeypatch: pytest.MonkeyPatch) -> Generator[dict[tuple[str, str], str]]:
    store: dict[tuple[str, str], str] = {}

    class UsableBackend:
        __module__ = "keyring.backends.Windows"

    class FakeKeyring:
        @staticmethod
        def get_keyring() -> UsableBackend:
            return UsableBackend()

        @staticmethod
        def get_password(service: str, account: str) -> str | None:
            return store.get((service, account))

        @staticmethod
        def set_password(service: str, account: str, password: str) -> None:
            if len(password) > 1280:
                raise OSError("CredWrite: blob too large")
            store[(service, account)] = password

    monkeypatch.setitem(sys.modules, "keyring", FakeKeyring)
    monkeypatch.delenv(secrets.CYT_SKIP_KEYRING_ENV, raising=False)
    secrets.clear_keyring_cache()
    yield store
    secrets.clear_keyring_cache()


@pytest.mark.parametrize("windows", [True, False])
def test_oversized_blob_falls_back_to_per_name_entries(
    small_keyring: dict[tuple[str, str], str],
    monkeypatch: pytest.MonkeyPatch,
    windows: bool,
) -> None:
    monkeypatch.setattr(secrets, "is_windows", lambda: windows)
    names = [f"KEY_{index}" for index in range(12)]
    for name in names:
        assert secrets._write_keyring(name, "s" * 150)
    blob = secrets._ensure_keyring_blob_loaded()
    assert len(secrets._encode_keyring_blob(blob)) <= 1280
    assert set(blob) < set(names)
    secrets.clear_keyring_cache()
    for name in names:
        assert secrets._read_keyring(name) == "s" * 150


def test_failed_keyring_save_warns_and_keeps_cache_clean(
    small_keyring: dict[tuple[str, str], str],
    capsys: pytest.CaptureFixture[str],
) -> None:
    assert not secrets._write_keyring("HUGE_KEY", "x" * 2000)
    assert "HUGE_KEY" not in secrets._ensure_keyring_blob_loaded()
    err = capsys.readouterr().err
    assert "HUGE_KEY" in err
    assert "x" * 20 not in err


def test_blob_save_updates_stale_per_name_entry(
    small_keyring: dict[tuple[str, str], str],
) -> None:
    # A per-name entry left by an earlier fallback save wins over the blob on read, so a
    # later successful blob save must not leave the old value behind there.
    small_keyring[(secrets.KEYRING_SERVICE, "KEY_A")] = "old"
    assert secrets._write_keyring("KEY_A", "new")
    secrets.clear_keyring_cache()
    assert secrets._read_keyring("KEY_A") == "new"


# --- F184: manual launch recipes ------------------------------------------------------------


def test_windows_recipes_use_powershell(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env_report, "is_windows", lambda: True)
    claude = env_report._claude_recipe_lines(port=8834, endpoint="anthropic", key_var_name="K")
    assert "$env:ANTHROPIC_AUTH_TOKEN = $env:K" in claude
    assert not any(line.startswith("export ") for line in claude)
    codex = env_report._codex_recipe_lines(port=8834, endpoint="openai", env_key="OPENAI_KEY")
    assert codex[2].endswith(" `")
    assert "  -c \"model_provider='cyt'\" `" in codex
    assert not any(line.endswith("\\") for line in codex)


def test_posix_recipes_use_shell_syntax(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(env_report, "is_windows", lambda: False)
    claude = env_report._claude_recipe_lines(port=8834, endpoint="anthropic", key_var_name="K")
    assert 'export ANTHROPIC_AUTH_TOKEN="$K"' in claude
    codex = env_report._codex_recipe_lines(port=8834, endpoint="openai", env_key="OPENAI_KEY")
    assert "  -c 'model_provider=\"cyt\"' \\" in codex
