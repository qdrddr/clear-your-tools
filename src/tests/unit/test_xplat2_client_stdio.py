"""Cross-platform: client home resolution, UTF-8 stdio, CRLF skill hashes, hook debug alias."""

from __future__ import annotations

import io
import json
import os
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import pytest

import cyt.platform.compat as platform_compat
import cyt_client.cli as client_cli
import cyt_client.compat as client_compat
import cyt_client.paths as client_paths
from cyt.cyt_mcp.cli import run_cyt_mcp_catalog_json
from cyt.permissions.cli import _print_json
from cyt.proxy.stats import format_events
from cyt.skills.catalog import skill_content_sha256
from cyt_client.agent_interceptor import content_sha256_for_file

_EVENT = {
    "id": "e1",
    "prune_status": "ok",
    "tool_count_in": 9,
    "tool_count_out": 3,
    "tools_in": 900,
    "tools_out": 300,
    "tools_pruned": 600,
    "tool_properties_count_in": 20,
    "tool_properties_count_out": 5,
}


def _cp1252_stream() -> io.TextIOWrapper[io.BytesIO]:
    return io.TextIOWrapper(io.BytesIO(), encoding="cp1252", errors="strict")


# --- F99 / F135 / F177: cyt_client.paths.user_home ------------------------------------


def test_client_user_home_uses_userprofile_on_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(client_paths, "is_windows", lambda: True)
    monkeypatch.setenv("HOME", str(tmp_path / "msys-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))

    assert client_paths.user_home() == tmp_path / "profile"
    assert client_paths.expand_home_path("~/.config/cyt/sessions") == (
        tmp_path / "profile" / ".config" / "cyt" / "sessions"
    )


def test_client_user_home_prefers_home_on_posix(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(client_paths, "is_windows", lambda: False)
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))

    assert client_paths.user_home() == tmp_path / "home"


def test_client_and_server_user_home_agree(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    from cyt.common import paths as server_paths

    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))

    assert client_paths.user_home() == server_paths.user_home()


@pytest.mark.skipif(sys.platform != "win32", reason="ntpath.expanduser ignores HOME on Windows")
def test_client_home_matches_expanduser_on_windows(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "msys-home"))
    monkeypatch.setenv("USERPROFILE", str(tmp_path / "profile"))

    assert client_paths.expand_home_path("~/.config/cyt") == Path("~/.config/cyt").expanduser()


# --- F57 / F91: ensure_utf8_stdio ------------------------------------------------------


@pytest.mark.parametrize("compat", [platform_compat, client_compat])
def test_ensure_utf8_stdio_reconfigures_legacy_streams(
    monkeypatch: pytest.MonkeyPatch,
    compat: ModuleType,
) -> None:
    out, err = _cp1252_stream(), _cp1252_stream()
    monkeypatch.setattr(sys, "stdout", out)
    monkeypatch.setattr(sys, "stderr", err)

    compat.ensure_utf8_stdio()

    assert out.encoding == "utf-8"
    assert err.encoding == "utf-8"
    assert out.errors == "replace"
    out.write("→")
    out.flush()
    assert out.buffer.getvalue() == "→".encode()


@pytest.mark.parametrize("compat", [platform_compat, client_compat])
def test_ensure_utf8_stdio_leaves_utf8_and_plain_streams(
    monkeypatch: pytest.MonkeyPatch,
    compat: ModuleType,
) -> None:
    utf8 = io.TextIOWrapper(io.BytesIO(), encoding="utf-8", errors="strict")
    plain = io.StringIO()
    monkeypatch.setattr(sys, "stdout", utf8)
    monkeypatch.setattr(sys, "stderr", plain)

    compat.ensure_utf8_stdio()

    assert utf8.errors == "strict"
    assert sys.stderr is plain


@pytest.mark.parametrize("module", ["cyt.platform.compat", "cyt_client.compat"])
def test_ensure_utf8_stdio_on_real_pipe(module: str) -> None:
    env = {k: v for k, v in os.environ.items() if k not in {"PYTHONIOENCODING", "PYTHONUTF8"}}
    env["PYTHONUTF8"] = "0"
    code = f"from {module} import ensure_utf8_stdio; ensure_utf8_stdio(); print('\\u2192 ok')"
    proc = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        env=env,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.decode("utf-8").strip() == "→ ok"


def test_cli_router_main_enables_utf8_stdio(monkeypatch: pytest.MonkeyPatch) -> None:
    import cyt.cli.router as router
    from cyt.proxy import cli_router

    calls: list[str] = []
    monkeypatch.setenv("CYT_NO_AUTO_BOOTSTRAP", "1")
    monkeypatch.setattr(platform_compat, "ensure_utf8_stdio", lambda: calls.append("utf8"))
    monkeypatch.setattr(router, "main", lambda _argv=None: calls.append("router"))

    cli_router.main([])

    assert calls == ["utf8", "router"]


def test_print_json_survives_cp1252_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _cp1252_stream()
    monkeypatch.setattr(sys, "stdout", out)
    payload = {"enabled": ["→ tool \U0001f50d", "café"]}

    _print_json(payload)

    out.flush()
    assert json.loads(out.buffer.getvalue().decode("cp1252")) == payload


def test_print_json_keeps_unicode_on_utf8_stdout(monkeypatch: pytest.MonkeyPatch) -> None:
    out = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", out)

    _print_json({"name": "→"})

    out.flush()
    assert "→" in out.buffer.getvalue().decode("utf-8")


def test_format_events_arrow_follows_stdout_encoding(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sys, "stdout", _cp1252_stream())
    legacy = format_events([_EVENT])
    assert "tools 9->3" in legacy
    legacy.encode("cp1252")

    monkeypatch.setattr(sys, "stdout", io.TextIOWrapper(io.BytesIO(), encoding="utf-8"))
    assert "tools 9→3" in format_events([_EVENT])


# --- F66: cyt-mcp catalog child process decoding --------------------------------------


def test_cyt_mcp_catalog_child_is_decoded_as_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: dict[str, object] = {}

    def _run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        raw = json.dumps({"tools": [{"description": "find \U0001f50d"}]}, ensure_ascii=False)
        stdout = raw.encode("utf-8").decode(str(kwargs["encoding"]), str(kwargs["errors"]))
        return subprocess.CompletedProcess(cmd, 0, stdout=stdout, stderr="")

    monkeypatch.setattr(subprocess, "run", _run)

    payload = run_cyt_mcp_catalog_json("cyt-mcp", agent="cursor")

    assert seen["encoding"] == "utf-8"
    assert seen["errors"] == "replace"
    assert "text" not in seen
    env = seen["env"]
    assert isinstance(env, dict)
    assert env["PYTHONIOENCODING"] == "utf-8"
    assert payload == {"tools": [{"description": "find \U0001f50d"}]}


# --- F186: CYT_HOOK_DEBUG alias ---------------------------------------------------------


@pytest.mark.parametrize(("value", "expected"), [("1", True), ("true", True), ("0", False)])
def test_cyt_hook_debug_env_enables_debug(
    monkeypatch: pytest.MonkeyPatch,
    value: str,
    expected: bool,
) -> None:
    monkeypatch.setenv("CYT_HOOK_DEBUG", value)
    _verbose, debug, _fresh, _rule = client_cli._parse_client_flags([])
    assert debug is expected


def test_debug_flag_still_works_without_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CYT_HOOK_DEBUG", raising=False)
    assert client_cli._parse_client_flags([])[1] is False
    assert client_cli._parse_client_flags(["--debug"])[1] is True


# --- F195: deny reason on a cp1252 stderr -----------------------------------------------


def test_deny_reason_reaches_cp1252_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    err = _cp1252_stream()
    out = io.StringIO()
    monkeypatch.setenv("CYT_LAUNCH_AGENT", "claude")
    monkeypatch.setattr("cyt_client.cli.sys.stderr", err)
    monkeypatch.setattr("cyt_client.cli.sys.stdout", out)

    with pytest.raises(SystemExit) as exc_info:
        client_cli._emit_pre_tool_deny(
            {"hook_event_name": "PreToolUse", "tool_name": "x"},
            "use → tool \U0001f50d instead",
            cursor_output=False,
        )

    assert exc_info.value.code == 2
    err.flush()
    text = err.buffer.getvalue().decode("cp1252")
    assert "use \\u2192 tool \\U0001f50d instead" in text
    reason = json.loads(out.getvalue())["hookSpecificOutput"]["permissionDecisionReason"]
    assert reason == "use → tool \U0001f50d instead"


def test_deny_reason_keeps_unicode_on_utf8_stderr(monkeypatch: pytest.MonkeyPatch) -> None:
    err = io.TextIOWrapper(io.BytesIO(), encoding="utf-8")
    monkeypatch.setenv("CYT_LAUNCH_AGENT", "codex")
    monkeypatch.setattr("cyt_client.cli.sys.stderr", err)
    monkeypatch.setattr("cyt_client.cli.sys.stdout", io.StringIO())

    with pytest.raises(SystemExit):
        client_cli._emit_pre_tool_deny(
            {"hook_event_name": "PreToolUse", "tool_name": "x"},
            "use →",
            cursor_output=False,
        )

    err.flush()
    assert "use →" in err.buffer.getvalue().decode("utf-8")


# --- F178: CRLF skills hash like the server --------------------------------------------


def test_interceptor_hash_ignores_crlf(tmp_path: Path) -> None:
    text = "---\nname: demo\n---\n\nBody → line\n"
    lf = tmp_path / "lf.md"
    crlf = tmp_path / "crlf.md"
    lf.write_bytes(text.encode("utf-8"))
    crlf.write_bytes(text.replace("\n", "\r\n").encode("utf-8"))

    assert content_sha256_for_file(crlf) == content_sha256_for_file(lf)
    assert content_sha256_for_file(crlf) == skill_content_sha256(text)
    assert content_sha256_for_file(crlf) == skill_content_sha256(crlf.read_bytes())
