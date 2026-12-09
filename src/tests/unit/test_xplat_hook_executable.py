"""Executable discovery for hooks and agent CLIs on Windows, macOS and Linux."""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from cyt.agents.claude import launch as claude_launch
from cyt.agents.codex import launch as codex_launch
from cyt.agents.cursor import launch as cursor_launch
from cyt_client import agent as agent_mod
from cyt_client import hook_executable
from cyt_client.agent import codex_home, infer_harness_agent
from cyt_client.hook_executable import (
    _uv_tool_executable_candidates,
    cmd_shim_unsafe_args,
    find_executable_in_dirs,
    reject_cmd_shim_unsafe_args,
    resolve_hook_executable,
)

_UV_ENV_VARS = (
    "UV_TOOL_BIN_DIR",
    "UV_TOOL_DIR",
    "XDG_BIN_HOME",
    "XDG_DATA_HOME",
    "APPDATA",
    "LOCALAPPDATA",
)
_HARNESS_ENV_VARS = (
    "CODEX_HOME",
    "CURSOR_VERSION",
    "CLAUDE_PROJECT_DIR",
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "CYT_LAUNCH_AGENT",
)


@pytest.fixture
def uv_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Fake home with every uv location variable cleared."""
    for name in _UV_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("cyt_client.hook_executable.Path.home", lambda: home)
    return home


def _set_platform(monkeypatch: pytest.MonkeyPatch, *, windows: bool) -> None:
    monkeypatch.setattr(hook_executable, "is_windows", lambda: windows)


def _make_executable(path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("", encoding="utf-8")
    path.chmod(0o755)
    return path


# --- uv tool locations ------------------------------------------------------------------


def test_windows_candidates_use_roaming_appdata(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_platform(monkeypatch, windows=True)
    roaming = tmp_path / "AppData" / "Roaming"
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "AppData" / "Local"))
    assert _uv_tool_executable_candidates("cyt") == (
        uv_env / ".local" / "bin" / "cyt.exe",
        uv_env / ".local" / "bin" / "cyt",
        roaming / "uv" / "tools" / "clear-your-tools" / "Scripts" / "cyt.exe",
    )


def test_posix_candidates_default_layout(uv_env: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _set_platform(monkeypatch, windows=False)
    assert _uv_tool_executable_candidates("cyt") == (
        uv_env / ".local" / "bin" / "cyt",
        uv_env / ".local" / "share" / "uv" / "tools" / "clear-your-tools" / "bin" / "cyt",
    )


@pytest.mark.parametrize("windows", [True, False])
def test_candidates_honour_uv_and_xdg_overrides(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    windows: bool,
) -> None:
    _set_platform(monkeypatch, windows=windows)
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(tmp_path / "toolbin"))
    monkeypatch.setenv("XDG_BIN_HOME", str(tmp_path / "xdgbin"))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "xdg" / "data"))
    monkeypatch.setenv("UV_TOOL_DIR", str(tmp_path / "tools"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "ignored"))
    name = "cyt-client.exe" if windows else "cyt-client"
    candidates = _uv_tool_executable_candidates("cyt-client")
    bin_dirs = [path.parent for path in candidates if path.name == name]
    assert bin_dirs[:4] == [
        tmp_path / "toolbin",
        tmp_path / "xdgbin",
        tmp_path / "xdg" / "bin",
        uv_env / ".local" / "bin",
    ]
    env_dir = "Scripts" if windows else "bin"
    assert candidates[-1] == tmp_path / "tools" / "clear-your-tools" / env_dir / name


def test_xdg_data_home_moves_the_tool_dir(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_platform(monkeypatch, windows=False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    candidates = _uv_tool_executable_candidates("cyt")
    assert candidates[-1] == tmp_path / "data" / "uv" / "tools" / "clear-your-tools" / "bin" / "cyt"


def test_xdg_data_home_does_not_move_the_windows_tool_dir(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # On Windows uv uses XDG_DATA_HOME only for the bin dir; tools stay under %APPDATA%.
    _set_platform(monkeypatch, windows=True)
    roaming = tmp_path / "AppData" / "Roaming"
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    candidates = _uv_tool_executable_candidates("cyt")
    assert tmp_path / "bin" / "cyt.exe" in candidates
    assert candidates[-1] == roaming / "uv" / "tools" / "clear-your-tools" / "Scripts" / "cyt.exe"


@pytest.mark.parametrize("windows", [True, False])
def test_resolve_prefers_custom_tool_bin_dir_over_path(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    windows: bool,
) -> None:
    _set_platform(monkeypatch, windows=windows)
    monkeypatch.setenv("UV_TOOL_BIN_DIR", str(tmp_path / "toolbin"))
    name = "cyt.exe" if windows else "cyt"
    installed = _make_executable(tmp_path / "toolbin" / name)
    dev_venv = _make_executable(tmp_path / "repo" / ".venv" / "bin" / name)
    monkeypatch.setattr("cyt_client.hook_executable.shutil.which", lambda _name: str(dev_venv))
    assert resolve_hook_executable("cyt") == os.path.abspath(installed)


def test_resolve_falls_back_to_roaming_tool_dir_on_windows(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_platform(monkeypatch, windows=True)
    roaming = tmp_path / "AppData" / "Roaming"
    monkeypatch.setenv("APPDATA", str(roaming))
    script = _make_executable(
        roaming / "uv" / "tools" / "clear-your-tools" / "Scripts" / "cyt-client.exe",
    )
    monkeypatch.setattr("cyt_client.hook_executable.shutil.which", lambda _name: None)
    assert resolve_hook_executable("cyt-client") == os.path.abspath(script)


def test_resolve_returns_bare_name_when_nothing_is_found(
    uv_env: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("cyt_client.hook_executable.shutil.which", lambda _name: None)
    assert resolve_hook_executable("uv") == "uv"


# --- symlinks are kept (Homebrew, nix, mise) ---------------------------------------------


def _symlink_or_skip(link: Path, target: Path) -> None:
    link.parent.mkdir(parents=True, exist_ok=True)
    try:
        link.symlink_to(target)
    except OSError as exc:  # Windows without the symlink privilege
        pytest.skip(f"cannot create symlinks here: {exc}")


def test_resolve_keeps_symlink_found_on_path(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cellar = _make_executable(tmp_path / "Cellar" / "uv" / "1.0" / "bin" / "uv")
    link = tmp_path / "brew" / "bin" / "uv"
    _symlink_or_skip(link, cellar)
    monkeypatch.setattr("cyt_client.hook_executable.shutil.which", lambda _name: str(link))
    resolved = resolve_hook_executable("uv")
    assert resolved == os.path.abspath(link)
    assert "Cellar" not in resolved


def test_resolve_keeps_symlinked_uv_tool_candidate(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_platform(monkeypatch, windows=False)
    target = _make_executable(tmp_path / "store" / "v2" / "cyt")
    link = uv_env / ".local" / "bin" / "cyt"
    _symlink_or_skip(link, target)
    monkeypatch.setattr("cyt_client.hook_executable.shutil.which", lambda _name: None)
    assert resolve_hook_executable("cyt") == os.path.abspath(link)


def test_resolve_makes_relative_path_hits_absolute(
    uv_env: Path,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _make_executable(tmp_path / "bin" / "uv")
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(
        "cyt_client.hook_executable.shutil.which",
        lambda _name: os.path.join("bin", "uv"),
    )
    assert resolve_hook_executable("uv") == os.path.abspath(tmp_path / "bin" / "uv")


# --- .cmd shims and cmd.exe argument parsing ---------------------------------------------


def test_cmd_shim_unsafe_args_flags_operator_characters(monkeypatch: pytest.MonkeyPatch) -> None:
    _set_platform(monkeypatch, windows=True)
    shim = r"C:\Users\me\AppData\Roaming\npm\codex.cmd"
    safe = [
        "--model",
        "gpt-5",
        "a prompt with spaces & an ampersand",
        'model_providers.cyt.base_url="http://127.0.0.1:8080/v1?a=1&b=2"',
        "50%",
    ]
    assert cmd_shim_unsafe_args(shim, safe) == []
    unsafe = ["a&b", "x|y", "in<out", "caret^", 'say "hi & bye"', "two\nlines"]
    assert cmd_shim_unsafe_args(shim, unsafe) == unsafe
    assert cmd_shim_unsafe_args(shim, ["ok", "a&b", "ok"]) == ["a&b"]
    with pytest.raises(SystemExit, match=r"cmd\.exe"):
        reject_cmd_shim_unsafe_args(shim, ["a&b"], label="codex")
    reject_cmd_shim_unsafe_args(shim, safe, label="codex")


def test_cmd_shim_check_only_applies_to_batch_files_on_windows(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_platform(monkeypatch, windows=True)
    assert cmd_shim_unsafe_args(r"C:\Users\me\.local\bin\claude.exe", ["a&b"]) == []
    assert cmd_shim_unsafe_args(r"C:\tools\CODEX.BAT", ["a&b"]) == ["a&b"]
    _set_platform(monkeypatch, windows=False)
    assert cmd_shim_unsafe_args("/usr/local/bin/codex.cmd", ["a&b"]) == []
    reject_cmd_shim_unsafe_args("/usr/local/bin/codex", ["a&b", "x|y"], label="codex")


@pytest.mark.skipif(sys.platform != "win32", reason="runs a .cmd shim through cmd.exe")
def test_args_reported_safe_reach_a_real_cmd_shim_unchanged(tmp_path: Path) -> None:
    import json
    import subprocess

    out = tmp_path / "argv.json"
    echo = tmp_path / "echo.py"
    echo.write_text(
        "import json, sys\njson.dump(sys.argv[2:], open(sys.argv[1], 'w', encoding='utf-8'))\n",
        encoding="utf-8",
    )
    shim = tmp_path / "npm dir" / "codex.cmd"
    shim.parent.mkdir()
    shim.write_text(f'@echo off\r\n"{sys.executable}" "{echo}" "{out}" %*\r\n', encoding="utf-8")
    args = [
        "-c",
        'model_providers.cyt.base_url="http://127.0.0.1:8080/v1?a=1&b=2"',
        "a prompt with spaces & an ampersand",
    ]
    assert cmd_shim_unsafe_args(str(shim), args) == []
    assert subprocess.run([str(shim), *args], check=False).returncode == 0
    assert json.loads(out.read_text(encoding="utf-8")) == args


# --- agent CLI fallback locations --------------------------------------------------------


def _empty_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    empty = tmp_path / "empty-path"
    empty.mkdir()
    monkeypatch.setenv("PATH", str(empty))
    monkeypatch.chdir(empty)


def _native_name(name: str, windows_suffix: str) -> str:
    return f"{name}{windows_suffix}" if sys.platform == "win32" else name


def test_find_executable_in_dirs_skips_missing_dirs(tmp_path: Path) -> None:
    assert find_executable_in_dirs("claude", [tmp_path / "missing"]) is None
    exe = _make_executable(tmp_path / "bin" / _native_name("claude", ".exe"))
    found = find_executable_in_dirs("claude", [tmp_path / "missing", tmp_path / "bin"])
    assert found is not None
    assert Path(found) == exe


@pytest.mark.parametrize("subdir", [(".local", "bin"), (".claude", "local")])
def test_find_claude_falls_back_to_install_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    subdir: tuple[str, str],
) -> None:
    _empty_path(tmp_path, monkeypatch)
    home = tmp_path / "home"
    monkeypatch.setattr("cyt.agents.claude.launch.Path.home", lambda: home)
    with pytest.raises(SystemExit, match="Claude Code CLI not found"):
        claude_launch.find_claude()
    # The native Windows installer ships claude.exe; POSIX installs have no suffix.
    exe = _make_executable(home.joinpath(*subdir) / _native_name("claude", ".exe"))
    assert Path(claude_launch.find_claude()) == exe


def test_cursor_candidate_dirs_per_platform(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setattr("cyt.agents.cursor.launch.Path.home", lambda: home)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.setenv("ProgramFiles", str(tmp_path / "Program Files"))

    monkeypatch.setattr(cursor_launch, "is_windows", lambda: True)
    monkeypatch.setattr(cursor_launch, "is_macos", lambda: False)
    assert cursor_launch._cursor_candidate_dirs() == (
        tmp_path / "Local" / "Programs" / "cursor" / "resources" / "app" / "bin",
        tmp_path / "Program Files" / "cursor" / "resources" / "app" / "bin",
    )
    monkeypatch.delenv("LOCALAPPDATA")
    monkeypatch.delenv("ProgramFiles")
    assert cursor_launch._cursor_candidate_dirs() == ()

    monkeypatch.setattr(cursor_launch, "is_windows", lambda: False)
    monkeypatch.setattr(cursor_launch, "is_macos", lambda: True)
    app_bin = Path("Cursor.app") / "Contents" / "Resources" / "app" / "bin"
    assert cursor_launch._cursor_candidate_dirs() == (
        Path("/Applications") / app_bin,
        home / "Applications" / app_bin,
    )

    monkeypatch.setattr(cursor_launch, "is_macos", lambda: False)
    linux_dirs = cursor_launch._cursor_candidate_dirs()
    assert Path("/usr/share/cursor/bin") in linux_dirs
    assert Path("/opt/Cursor/resources/app/bin") in linux_dirs
    assert home / ".local" / "bin" in linux_dirs


@pytest.mark.skipif(sys.platform != "win32", reason="cursor.cmd is found through PATHEXT")
def test_find_cursor_falls_back_to_windows_install_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _empty_path(tmp_path, monkeypatch)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    monkeypatch.delenv("ProgramFiles", raising=False)
    with pytest.raises(SystemExit, match="Cursor CLI not found"):
        cursor_launch.find_cursor()
    shim = _make_executable(
        tmp_path / "Local" / "Programs" / "cursor" / "resources" / "app" / "bin" / "cursor.cmd",
    )
    assert Path(cursor_launch.find_cursor()) == shim


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX install layouts")
@pytest.mark.parametrize("macos", [True, False])
def test_find_cursor_falls_back_to_posix_install_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    macos: bool,
) -> None:
    _empty_path(tmp_path, monkeypatch)
    home = tmp_path / "home"
    monkeypatch.setattr("cyt.agents.cursor.launch.Path.home", lambda: home)
    monkeypatch.setattr(cursor_launch, "is_windows", lambda: False)
    monkeypatch.setattr(cursor_launch, "is_macos", lambda: macos)
    bin_dir = (
        home / "Applications" / "Cursor.app" / "Contents" / "Resources" / "app" / "bin"
        if macos
        else home / ".local" / "bin"
    )
    if macos:
        system_bin = Path("/Applications") / bin_dir.relative_to(home / "Applications")
        real_candidate_dirs = cursor_launch._cursor_candidate_dirs

        def _candidate_dirs_without_system() -> tuple[Path, ...]:
            return tuple(
                directory for directory in real_candidate_dirs() if directory != system_bin
            )

        monkeypatch.setattr(
            cursor_launch,
            "_cursor_candidate_dirs",
            _candidate_dirs_without_system,
        )
    exe = _make_executable(bin_dir / "cursor")
    assert Path(cursor_launch.find_cursor()) == exe


def test_cursor_run_rejects_cmd_metacharacters_for_cmd_shim(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _set_platform(monkeypatch, windows=True)
    monkeypatch.setattr(cursor_launch, "find_cursor", lambda: r"C:\cursor\bin\cursor.cmd")
    calls: list[list[str]] = []

    class _Done:
        returncode = 0

    def fake_run(argv: list[str], **_kwargs: object) -> _Done:
        calls.append(argv)
        return _Done()

    monkeypatch.setattr("cyt.agents.cursor.launch.subprocess.run", fake_run)
    with pytest.raises(SystemExit, match="cursor resolves to a batch file"):
        cursor_launch.run(agent_args=["C:\\work\\a&b"])
    assert calls == []
    assert cursor_launch.run(agent_args=[r"C:\work\my project"]) == 0
    assert calls == [[r"C:\cursor\bin\cursor.cmd", r"C:\work\my project"]]
    assert cursor_launch.run.__doc__ is not None


# --- CODEX_HOME ---------------------------------------------------------------------------


@pytest.fixture
def harness_env(monkeypatch: pytest.MonkeyPatch) -> pytest.MonkeyPatch:
    for name in _HARNESS_ENV_VARS:
        monkeypatch.delenv(name, raising=False)
    return monkeypatch


def test_codex_home_default_and_override(
    harness_env: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    harness_env.setattr("cyt_client.agent.Path.home", lambda: tmp_path)
    assert codex_home() == tmp_path / ".codex"
    harness_env.setenv("CODEX_HOME", str(tmp_path / "relocated"))
    assert codex_home() == tmp_path / "relocated"
    harness_env.setenv("CODEX_HOME", "   ")
    assert codex_home() == tmp_path / ".codex"


def test_codex_launch_paths_follow_codex_home(
    harness_env: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import importlib

    harness_env.setenv("CODEX_HOME", str(tmp_path / "relocated"))
    try:
        reloaded = importlib.reload(codex_launch)
        assert reloaded.CODEX_CONFIG_PATH == tmp_path / "relocated" / "config.toml"
        assert reloaded.CODEX_AUTH_PATH == tmp_path / "relocated" / "auth.json"
    finally:
        harness_env.delenv("CODEX_HOME")
        restored = importlib.reload(codex_launch)
    assert restored.CODEX_CONFIG_PATH.parent.name == ".codex"


@pytest.mark.parametrize(
    ("env", "payload", "expected"),
    [
        ({"CLAUDE_PROJECT_DIR": "/work"}, {}, "claude"),
        ({"CLAUDECODE": "1"}, {}, "claude"),
        ({"CLAUDE_CODE_ENTRYPOINT": "cli"}, {}, "claude"),
        ({}, {"cursor_version": "3.10.17"}, "cursor"),
        ({"CURSOR_VERSION": "3.10.17"}, {}, "cursor"),
        ({}, {"hook_event_name": "beforeSubmitPrompt"}, "cursor"),
        ({}, {"transcript_path": "/Users/me/.claude/projects/x/t.jsonl"}, "claude"),
        ({"CYT_LAUNCH_AGENT": "claude"}, {}, "claude"),
        ({}, {"transcript_path": "/Users/me/.codex/sessions/t.jsonl"}, "codex"),
        ({}, {"transcript_path": "/data/codex-home/sessions/t.jsonl"}, "codex"),
        ({}, {"transcript_path": "D:\\Data\\Codex-Home\\sessions\\t.jsonl"}, "codex"),
        ({"CYT_LAUNCH_AGENT": "codex"}, {}, "codex"),
        ({}, {}, "codex"),
    ],
)
def test_global_codex_home_does_not_override_other_harness_signals(
    harness_env: pytest.MonkeyPatch,
    env: dict[str, str],
    payload: dict[str, object],
    expected: str,
) -> None:
    transcript = str(payload.get("transcript_path", ""))
    harness_env.setenv(
        "CODEX_HOME",
        "D:\\Data\\codex-home" if "\\" in transcript else "/data/codex-home",
    )
    for name, value in env.items():
        harness_env.setenv(name, value)
    assert infer_harness_agent(payload) == expected


def test_relocated_codex_transcript_needs_codex_home(harness_env: pytest.MonkeyPatch) -> None:
    payload = {"transcript_path": "/data/codex-home/sessions/t.jsonl"}
    assert infer_harness_agent(payload) is None
    harness_env.setenv("CODEX_HOME", "/data/codex")
    # Only a real path prefix counts: /data/codex-home is not inside /data/codex.
    assert agent_mod._agent_from_transcript_path(payload["transcript_path"]) is None


def test_broad_codex_home_does_not_claim_claude_transcripts(
    harness_env: pytest.MonkeyPatch,
) -> None:
    harness_env.setenv("CODEX_HOME", "/Users/me")
    assert agent_mod._agent_from_transcript_path("/Users/me/.claude/projects/x/t.jsonl") == (
        "claude"
    )
    assert agent_mod._agent_from_transcript_path("/Users/me/sessions/t.jsonl") == "codex"
