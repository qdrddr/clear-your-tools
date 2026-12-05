"""Cross-platform launch of the ``mcpc`` CLI: resolution, shim handling, decoding, timeouts."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import ClassVar

import pytest

from cyt.mcpc import launch
from cyt.mcpc.cli import mcpc_available, run_mcpc, run_mcpc_json
from cyt.mcpc.launch import (
    McpcLaunch,
    clear_mcpc_launch_cache,
    normalize_mcpc_executable,
    resolve_mcpc_launch,
    run_launch,
    unsafe_cmd_shim_args,
)

_NPM_SHIM = r"""@ECHO off
GOTO start
:find_dp0
SET dp0=%~dp0
EXIT /b
:start
SETLOCAL
CALL :find_dp0

IF EXIST "%dp0%\node.exe" (
  SET "_prog=%dp0%\node.exe"
) ELSE (
  SET "_prog=node"
  SET PATHEXT=%PATHEXT:;.JS;=;%
)

endLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & "%_prog%"  "%dp0%\node_modules\@apify\mcpc\dist\cli.js" %*
"""

_OLD_NPM_SHIM = r"""@IF EXIST "%~dp0\node.exe" (
  "%~dp0\node.exe"  "%~dp0\node_modules\@apify\mcpc\dist\cli.js" %*
) ELSE (
  @SETLOCAL
  @SET PATHEXT=%PATHEXT:;.JS;=;%
  node  "%~dp0\node_modules\@apify\mcpc\dist\cli.js" %*
)
"""

# Not a plain ``node <script> %*`` line: must fall back to the guarded cmd.exe route.
_CUSTOM_SHIM = '@echo off\r\nset S=%~dp0sleep.js\r\nnode "%S%" %*\r\n'

_ECHO_ARGV_JS = "process.stdout.write(JSON.stringify({argv: process.argv.slice(2), text: '\\u{1F50D} Z\\u00fcrich'}));\n"
_SLEEP_JS = "setTimeout(() => {}, 60000);\n"

_real_windows = pytest.mark.skipif(sys.platform != "win32", reason="needs cmd.exe")
_real_posix = pytest.mark.skipif(sys.platform == "win32", reason="needs a POSIX shell")
_needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="node is not installed")


@pytest.fixture(autouse=True)
def _clear_launch_cache() -> None:
    clear_mcpc_launch_cache()


def _write_shim(directory: Path, text: str, *, script: str = _ECHO_ARGV_JS) -> Path:
    script_path = directory / "node_modules" / "@apify" / "mcpc" / "dist" / "cli.js"
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(script, encoding="utf-8")
    shim = directory / "mcpc.cmd"
    shim.write_text(text, encoding="utf-8", newline="\r\n")
    return shim


class _FakePopen:
    """Records the launch; ``outcomes`` drives successive ``communicate`` calls."""

    instances: ClassVar[list[_FakePopen]] = []
    outcomes: ClassVar[list[object]] = []

    def __init__(self, cmd: list[str], **kwargs: object) -> None:
        self.cmd = cmd
        self.kwargs = kwargs
        self.pid = 4242
        self.returncode = 0
        self.killed = False
        self.timeouts: list[float | None] = []
        _FakePopen.instances.append(self)

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        self.timeouts.append(timeout)
        outcome = _FakePopen.outcomes.pop(0) if _FakePopen.outcomes else ("{}", "")
        if isinstance(outcome, BaseException):
            raise outcome
        assert isinstance(outcome, tuple)
        return outcome

    def kill(self) -> None:
        self.killed = True


@pytest.fixture
def fake_popen(monkeypatch: pytest.MonkeyPatch) -> type[_FakePopen]:
    _FakePopen.instances = []
    _FakePopen.outcomes = []
    monkeypatch.setattr("cyt.mcpc.launch.subprocess.Popen", _FakePopen)
    return _FakePopen


def _timeout() -> subprocess.TimeoutExpired:
    return subprocess.TimeoutExpired(cmd="mcpc", timeout=1.0)


# --- resolution (F11, F15, F48, F153) ---------------------------------------------------


def test_normalize_expands_tilde_but_keeps_bare_names() -> None:
    assert normalize_mcpc_executable("~/x/mcpc") == os.path.expanduser("~/x/mcpc")
    assert normalize_mcpc_executable("  mcpc ") == "mcpc"
    assert normalize_mcpc_executable("") == "mcpc"
    assert normalize_mcpc_executable(None) == "mcpc"


def test_tilde_path_is_expanded_before_lookup(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def fake_which(name: str) -> str | None:
        seen.append(name)
        return None

    monkeypatch.setattr("cyt.mcpc.launch.shutil.which", fake_which)
    assert mcpc_available("~/.nvm/bin/mcpc") is False
    assert seen == [os.path.expanduser("~/.nvm/bin/mcpc")]
    assert "~" not in seen[0]


def test_session_capabilities_uses_normalized_executable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.mcpc import cli

    cli.clear_session_capabilities_cache()
    seen: list[str] = []

    def fake_run_mcpc_json(executable: str, args: list[str], **_kwargs: object) -> object:
        seen.append(executable)
        return {"capabilities": {"tools": {}}}

    monkeypatch.setattr(cli, "run_mcpc_json", fake_run_mcpc_json)
    try:
        assert cli.session_capabilities("~/bin/mcpc", "@s") == {"tools": {}}
        assert cli.session_capabilities(os.path.expanduser("~/bin/mcpc"), "@s") == {"tools": {}}
    finally:
        cli.clear_session_capabilities_cache()
    # Both spellings share one cache entry and the child gets the expanded path.
    assert seen == [os.path.expanduser("~/bin/mcpc")]


@pytest.mark.parametrize("windows", [True, False])
def test_run_mcpc_uses_resolved_path_and_utf8(
    monkeypatch: pytest.MonkeyPatch,
    fake_popen: type[_FakePopen],
    windows: bool,
) -> None:
    resolved = "C:/x/mcpc.exe" if windows else "/usr/local/bin/mcpc"
    monkeypatch.setattr(launch, "is_windows", lambda: windows)
    monkeypatch.setattr("cyt.mcpc.launch.shutil.which", lambda _name: resolved)
    fake_popen.outcomes = [('{"ok": true}', "")]

    assert run_mcpc("mcpc", ["--json"]) == (0, '{"ok": true}', "")

    proc = fake_popen.instances[0]
    assert proc.cmd == [resolved, "--json"]
    assert proc.kwargs["encoding"] == "utf-8"
    assert proc.kwargs["errors"] == "replace"
    assert "shell" not in proc.kwargs
    assert proc.kwargs["start_new_session"] is (not windows)


def test_run_mcpc_returns_127_without_spawning_when_unresolved(
    monkeypatch: pytest.MonkeyPatch,
    fake_popen: type[_FakePopen],
) -> None:
    monkeypatch.setattr("cyt.mcpc.launch.shutil.which", lambda _name: None)
    code, stdout, stderr = run_mcpc("missing-mcpc", ["--json"])
    assert (code, stdout) == (127, "")
    assert "not found" in stderr
    assert fake_popen.instances == []
    assert mcpc_available("missing-mcpc") is False


def test_run_launch_maps_spawn_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    def raise_missing(*_args: object, **_kwargs: object) -> None:
        raise FileNotFoundError

    monkeypatch.setattr("cyt.mcpc.launch.subprocess.Popen", raise_missing)
    code, _stdout, stderr = run_launch(McpcLaunch(argv=("gone",)), [], timeout=1.0)
    assert code == 127
    assert "not found" in stderr

    def raise_denied(*_args: object, **_kwargs: object) -> None:
        raise PermissionError("denied")

    monkeypatch.setattr("cyt.mcpc.launch.subprocess.Popen", raise_denied)
    code, _stdout, stderr = run_launch(McpcLaunch(argv=("locked",)), [], timeout=1.0)
    assert code == 126
    assert "denied" in stderr


# --- npm .cmd shim (F34) ----------------------------------------------------------------


@pytest.mark.parametrize("shim_text", [_NPM_SHIM, _OLD_NPM_SHIM])
def test_windows_npm_shim_resolves_to_node_and_script(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    shim_text: str,
) -> None:
    shim = _write_shim(tmp_path, shim_text)
    (tmp_path / "node.exe").write_bytes(b"")
    monkeypatch.setattr(launch, "is_windows", lambda: True)
    monkeypatch.setattr("cyt.mcpc.launch.shutil.which", lambda _name: str(shim))

    resolved = resolve_mcpc_launch("mcpc")

    assert resolved is not None
    assert resolved.via_cmd_shim is False
    node, script = resolved.argv
    assert Path(node) == tmp_path / "node.exe"
    assert Path(script) == (tmp_path / "node_modules/@apify/mcpc/dist/cli.js").resolve()


def test_windows_shim_uses_node_from_path_when_not_beside_shim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    shim = _write_shim(tmp_path, _NPM_SHIM)
    monkeypatch.setattr(launch, "is_windows", lambda: True)
    monkeypatch.setattr(
        "cyt.mcpc.launch.shutil.which",
        lambda name: "C:/node/node.exe" if name == "node" else str(shim),
    )
    resolved = resolve_mcpc_launch("mcpc")
    assert resolved is not None
    assert resolved.argv[0] == "C:/node/node.exe"
    assert resolved.via_cmd_shim is False


def test_cmd_shim_is_not_unwrapped_on_posix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    shim = _write_shim(tmp_path, _NPM_SHIM)
    monkeypatch.setattr(launch, "is_windows", lambda: False)
    monkeypatch.setattr("cyt.mcpc.launch.shutil.which", lambda _name: str(shim))
    assert resolve_mcpc_launch("mcpc") == McpcLaunch(argv=(str(shim),))


@pytest.mark.parametrize(
    "shim_text",
    [
        _CUSTOM_SHIM,
        # Extra node flags: replaying only ``node <script>`` would change behaviour.
        '@"%_prog%" --inspect "%dp0%\\node_modules\\@apify\\mcpc\\dist\\cli.js" %*\r\n',
        # Script that does not exist.
        '@"%_prog%"  "%dp0%\\missing\\cli.js" %*\r\n',
    ],
)
def test_unparsable_shim_falls_back_to_guarded_cmd_route(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_popen: type[_FakePopen],
    shim_text: str,
) -> None:
    shim = _write_shim(tmp_path, shim_text)
    monkeypatch.setattr(launch, "is_windows", lambda: True)
    monkeypatch.setattr(
        "cyt.mcpc.launch.shutil.which",
        lambda name: "C:/node/node.exe" if name == "node" else str(shim),
    )

    resolved = resolve_mcpc_launch("mcpc")
    assert resolved == McpcLaunch(argv=(str(shim),), via_cmd_shim=True)

    # Metacharacters never reach cmd.exe ...
    code, stdout, stderr = run_mcpc("mcpc", ["--json", "@s", "resources-read", "a&calc"])
    assert (code, stdout) == (2, "")
    assert "rejected" in stderr
    assert fake_popen.instances == []

    # ... while plain arguments still run through the shim.
    assert run_mcpc("mcpc", ["--json", "@s", "tools-list"])[0] == 0
    assert fake_popen.instances[0].cmd == [str(shim), "--json", "@s", "tools-list"]


@pytest.mark.parametrize(
    "arg",
    ["a&calc", "a|b", "a<b", "a>b", "a^b", "%PATH%", "a!b", 'a"b', "a\nb", "a\rb", "(x)", "a;b"],
)
def test_unsafe_cmd_shim_args_rejects_metacharacters(arg: str) -> None:
    assert unsafe_cmd_shim_args(["--json", arg]) == [arg]


def test_unsafe_cmd_shim_args_accepts_plain_arguments() -> None:
    safe = ["--json", "@ctx7", "tools-list", "file:///C:/docs/a b.md", "https://x.dev/p?q=1", ""]
    assert unsafe_cmd_shim_args(safe) == []


def test_rejected_argument_does_not_trigger_session_restart(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    fake_popen: type[_FakePopen],
) -> None:
    shim = _write_shim(tmp_path, _CUSTOM_SHIM)
    monkeypatch.setattr(launch, "is_windows", lambda: True)
    monkeypatch.setattr(
        "cyt.mcpc.launch.shutil.which",
        lambda name: None if name == "node" else str(shim),
    )
    assert run_mcpc_json("mcpc", ["@s", "resources-read", "a&calc"], quiet=True) is None
    assert fake_popen.instances == []


@_real_windows
@_needs_node
def test_real_npm_shim_passes_metacharacters_verbatim(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """A bare ``mcpc`` resolves to mcpc.cmd, runs via node, and nothing is re-parsed."""
    bin_dir = tmp_path / "npm"
    bin_dir.mkdir()
    _write_shim(bin_dir, _NPM_SHIM)
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PATH", str(bin_dir) + os.pathsep + os.environ.get("PATH", ""))
    hostile = ["a&echo INJECTED>marker.txt", 'q"uote', "%PATH%", "a|b", "x^y", "sp ace"]

    assert mcpc_available("mcpc") is True
    code, stdout, stderr = run_mcpc("mcpc", ["--json", *hostile], cwd=str(work))

    assert code == 0, stderr
    payload = json.loads(stdout)
    assert payload["argv"] == ["--json", *hostile]
    # UTF-8 output is decoded as UTF-8, not with the ANSI code page (F66).
    assert payload["text"] == "\U0001f50d Z\u00fcrich"
    assert list(work.iterdir()) == []


@_real_windows
def test_real_cmd_shim_fallback_runs_safe_args_and_rejects_unsafe(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    shim = tmp_path / "mcpc.cmd"
    shim.write_text("@echo off\r\necho ARGS:%*\r\n", encoding="utf-8", newline="")
    work = tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))

    code, stdout, _stderr = run_mcpc("mcpc", ["--json", "@s", "tools-list"], cwd=str(work))
    assert code == 0
    assert "ARGS:--json @s tools-list" in stdout

    code, _stdout, stderr = run_mcpc(
        "mcpc",
        ["--json", "@s", "resources-read", "a&echo INJECTED>marker.txt"],
        cwd=str(work),
    )
    assert code == 2
    assert "rejected" in stderr
    assert list(work.iterdir()) == []


# --- decoding (F66) ---------------------------------------------------------------------


@_needs_node
def test_real_utf8_output_is_decoded_with_replacement(tmp_path: Path) -> None:
    script = tmp_path / "out.js"
    script.write_text(
        "process.stdout.write(Buffer.from([0xf0, 0x9f, 0x94, 0x8d, 0x20, 0xff]));\n",
        encoding="utf-8",
    )
    node = shutil.which("node")
    assert node is not None
    code, stdout, _stderr = run_launch(McpcLaunch(argv=(node, str(script))), [], timeout=30.0)
    assert code == 0
    assert stdout == "\U0001f50d \ufffd"


# --- timeouts (F115) --------------------------------------------------------------------


def test_timeout_kills_tree_with_taskkill_for_cmd_shim(
    monkeypatch: pytest.MonkeyPatch,
    fake_popen: type[_FakePopen],
) -> None:
    taskkill: list[list[str]] = []

    def fake_run(cmd: list[str], **_kwargs: object) -> subprocess.CompletedProcess[bytes]:
        taskkill.append(cmd)
        return subprocess.CompletedProcess(cmd, 0, b"", b"")

    monkeypatch.setattr(launch, "is_windows", lambda: True)
    monkeypatch.setattr("cyt.mcpc.launch.subprocess.run", fake_run)
    fake_popen.outcomes = [_timeout(), ("partial", "")]

    result = run_launch(McpcLaunch(argv=("C:/x/mcpc.cmd",), via_cmd_shim=True), [], timeout=1.0)

    assert result == (124, "partial", "timeout")
    assert taskkill == [["taskkill", "/T", "/F", "/PID", "4242"]]
    proc = fake_popen.instances[0]
    assert proc.killed is True
    assert proc.timeouts == [1.0, launch._KILL_DRAIN_SECONDS]


def test_timeout_kills_only_node_when_launched_directly_on_windows(
    monkeypatch: pytest.MonkeyPatch,
    fake_popen: type[_FakePopen],
) -> None:
    def fail_run(*_args: object, **_kwargs: object) -> None:
        raise AssertionError("taskkill must not run for a direct node child")

    monkeypatch.setattr(launch, "is_windows", lambda: True)
    monkeypatch.setattr("cyt.mcpc.launch.subprocess.run", fail_run)
    fake_popen.outcomes = [_timeout(), ("", "boom")]

    result = run_launch(McpcLaunch(argv=("node.exe", "cli.js")), [], timeout=1.0)

    assert result == (124, "", "boom")
    assert fake_popen.instances[0].killed is True


def test_timeout_kills_process_group_on_posix(
    monkeypatch: pytest.MonkeyPatch,
    fake_popen: type[_FakePopen],
) -> None:
    killed: list[tuple[int, int]] = []
    monkeypatch.setattr(launch, "is_windows", lambda: False)
    monkeypatch.setattr(
        "cyt.mcpc.launch.os.killpg",
        lambda pid, sig: killed.append((pid, sig)),
        raising=False,
    )
    monkeypatch.setattr("cyt.mcpc.launch.signal.SIGKILL", 9, raising=False)
    fake_popen.outcomes = [_timeout(), ("", "")]

    result = run_launch(McpcLaunch(argv=("/usr/bin/mcpc",)), [], timeout=1.0)

    assert result == (124, "", "timeout")
    assert killed == [(4242, 9)]
    assert fake_popen.instances[0].killed is True


@pytest.mark.parametrize("windows", [True, False])
def test_timeout_does_not_wait_forever_when_pipes_stay_open(
    monkeypatch: pytest.MonkeyPatch,
    fake_popen: type[_FakePopen],
    windows: bool,
) -> None:
    monkeypatch.setattr(launch, "is_windows", lambda: windows)
    monkeypatch.setattr("cyt.mcpc.launch.os.killpg", lambda _pid, _sig: None, raising=False)
    monkeypatch.setattr("cyt.mcpc.launch.signal.SIGKILL", 9, raising=False)
    fake_popen.outcomes = [_timeout(), _timeout()]

    assert run_launch(McpcLaunch(argv=("mcpc",)), [], timeout=1.0) == (124, "", "timeout")
    # The second wait is bounded, never ``communicate()`` without a timeout.
    assert fake_popen.instances[0].timeouts == [1.0, launch._KILL_DRAIN_SECONDS]


def test_run_mcpc_reports_timeout_exit_code(
    monkeypatch: pytest.MonkeyPatch,
    fake_popen: type[_FakePopen],
) -> None:
    monkeypatch.setattr(launch, "is_windows", lambda: False)
    monkeypatch.setattr("cyt.mcpc.launch.shutil.which", lambda _name: "/usr/bin/mcpc")
    monkeypatch.setattr("cyt.mcpc.launch.os.killpg", lambda _pid, _sig: None, raising=False)
    monkeypatch.setattr("cyt.mcpc.launch.signal.SIGKILL", 9, raising=False)
    fake_popen.outcomes = [_timeout(), ("", "")]
    assert run_mcpc("mcpc", ["--json"], timeout=1.0, quiet=True) == (124, "", "timeout")


@_real_windows
@_needs_node
@pytest.mark.parametrize("shim_text", [_NPM_SHIM, _CUSTOM_SHIM])
def test_real_windows_timeout_returns_promptly(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    shim_text: str,
) -> None:
    """Both routes (node directly, and cmd.exe -> node) come back soon after the timeout."""
    _write_shim(tmp_path, shim_text, script=_SLEEP_JS)
    (tmp_path / "sleep.js").write_text(_SLEEP_JS, encoding="utf-8")
    monkeypatch.setenv("PATH", str(tmp_path) + os.pathsep + os.environ.get("PATH", ""))

    started = time.monotonic()
    code, _stdout, stderr = run_mcpc("mcpc", ["--json"], timeout=2.0, quiet=True)
    elapsed = time.monotonic() - started

    assert code == 124
    assert stderr == "timeout"
    assert elapsed < 20.0


@_real_posix
def test_real_posix_timeout_kills_wrapper_children(tmp_path: Path) -> None:
    script = tmp_path / "mcpc"
    script.write_text("#!/bin/sh\nsleep 60\n", encoding="utf-8")
    script.chmod(0o755)

    started = time.monotonic()
    code, _stdout, stderr = run_mcpc(str(script), ["--json"], timeout=1.0, quiet=True)
    elapsed = time.monotonic() - started

    assert code == 124
    assert stderr == "timeout"
    assert elapsed < 15.0
