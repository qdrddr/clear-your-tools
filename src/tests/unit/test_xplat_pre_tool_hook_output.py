"""PreToolUse hook output schemas, read-time skill denies and skinny path safety."""

from __future__ import annotations

import io
import json
import types
from pathlib import Path
from typing import Any

import pytest

from cyt_client import agent_interceptor as client_interceptor
from cyt_client import cli as client_cli
from cyt_client.agent_interceptor import (
    format_pre_tool_response,
    handle_before_read_file_intercept,
    handle_read_intercept,
    safe_skinny_session_dirname,
    skinny_output_path,
)
from cyt_client.tool_gate import (
    PreToolValidation,
    format_claude_deny,
    format_codex_deny,
    format_codex_pre_tool_allow,
    format_cursor_deny,
    format_pre_tool_allow_output,
    format_pre_tool_deny_output,
)

_REASON = "Tool 'x' is not in the catalog.\nAvailable tools: a, b\nCorrect tool definition: {}"

# --------------------------------------------------------------------------- F28 / F105


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_deny_output_matches_hook_specific_output_schema(agent: str) -> None:
    assert json.loads(format_pre_tool_deny_output(agent, _REASON)) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": _REASON,
        },
    }


@pytest.mark.parametrize("agent", ["cursor", "", None, "other"])
def test_deny_output_for_cursor_carries_user_and_agent_message(agent: str | None) -> None:
    assert json.loads(format_pre_tool_deny_output(agent, _REASON)) == {
        "permission": "deny",
        "user_message": _REASON,
        "agent_message": _REASON,
    }


def test_legacy_deny_formatters_share_the_per_agent_schema() -> None:
    assert format_claude_deny(_REASON) == format_pre_tool_deny_output("claude", _REASON)
    assert format_codex_deny(_REASON) == format_pre_tool_deny_output("codex", _REASON)
    assert format_cursor_deny(_REASON) == format_pre_tool_deny_output("cursor", _REASON)


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_allow_without_rewrite_is_silent_for_claude_and_codex(agent: str) -> None:
    # An explicit "allow" would skip Claude's permission prompt and Codex rejects it.
    assert format_pre_tool_allow_output(agent) == ""
    assert format_pre_tool_allow_output(agent, {}) == ""
    assert format_pre_tool_response(agent=agent, permission="allow") == ""
    assert format_codex_pre_tool_allow() == ""


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_allow_with_rewrite_matches_hook_specific_output_schema(agent: str) -> None:
    updated = {"file_path": "/tmp/skinny.md"}
    assert json.loads(format_pre_tool_allow_output(agent, updated)) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "allow",
            "updatedInput": updated,
        },
    }


def test_cursor_allow_output_is_explicit() -> None:
    assert json.loads(format_pre_tool_allow_output("cursor")) == {"permission": "allow"}
    assert json.loads(format_pre_tool_allow_output("cursor", {"path": "p"})) == {
        "permission": "allow",
        "updated_input": {"path": "p"},
    }
    assert json.loads(format_pre_tool_response(agent="cursor", permission="allow")) == {
        "permission": "allow",
    }


@pytest.mark.parametrize(
    ("agent", "expected"),
    [
        (
            "claude",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "nope",
                },
            },
        ),
        (
            "codex",
            {
                "hookSpecificOutput": {
                    "hookEventName": "PreToolUse",
                    "permissionDecision": "deny",
                    "permissionDecisionReason": "nope",
                },
            },
        ),
        ("cursor", {"permission": "deny", "user_message": "nope", "agent_message": "nope"}),
    ],
)
def test_read_intercept_deny_response_uses_agent_schema(
    agent: str,
    expected: dict[str, Any],
) -> None:
    stdout = format_pre_tool_response(agent=agent, permission="deny", user_message="nope")
    assert json.loads(stdout) == expected


def test_redirected_read_input_keeps_claude_arguments() -> None:
    payload = {
        "hook_event_name": "PreToolUse",
        "tool_name": "Read",
        "tool_input": {"file_path": "/skills/demo/SKILL.md", "limit": 50},
    }
    assert client_interceptor._redirected_read_input(payload, "/skinny.md", agent="claude") == {
        "file_path": "/skinny.md",
        "limit": 50,
    }
    assert client_interceptor._redirected_read_input(payload, "/skinny.md", agent="cursor") == {
        "path": "/skinny.md",
    }
    assert client_interceptor._redirected_read_input({}, "/skinny.md", agent="claude") == {
        "path": "/skinny.md",
    }


# --------------------------------------------------------------------------- F106


def _skill_workspace(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, agent: str) -> Path:
    monkeypatch.setattr(
        "cyt_client.agent_interceptor.skills_hook_agent_interceptor_enabled",
        lambda: True,
    )
    monkeypatch.setenv("CYT_LAUNCH_AGENT", agent)
    skill_path = tmp_path / f".{agent}" / "skills" / "blocked-skill" / "SKILL.md"
    skill_path.parent.mkdir(parents=True)
    skill_path.write_text(
        "---\nname: blocked-skill\ndescription: x\n---\n# Body\n",
        encoding="utf-8",
    )
    sessions_dir = tmp_path / f".{agent}" / "cyt" / "sessions"
    sessions_dir.mkdir(parents=True)
    (sessions_dir / "sess-1.jsonl").write_text(
        json.dumps({"type": "meta", "agent": agent})
        + "\n"
        + json.dumps(
            {
                "kind": "skill_directories",
                "key": "skill_directories",
                "directories": [str(skill_path.parent.parent)],
            },
        )
        + "\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        client_interceptor,
        "skill_directories_from_session_or_payload",
        lambda _payload: [skill_path.parent.parent.resolve()],
    )
    return skill_path


def _set_policy(monkeypatch: pytest.MonkeyPatch, deny: tuple[str, ...]) -> None:
    monkeypatch.setattr(
        client_interceptor,
        "_load_skill_deny_policy",
        lambda _payload, *, agent: ({}, deny),
    )


def _read_payload(tmp_path: Path, skill_path: Path, **tool_input: object) -> dict[str, Any]:
    return {
        "hook_event_name": "preToolUse",
        "conversation_id": "sess-1",
        "session_id": "sess-1",
        "workspace_roots": [str(tmp_path)],
        "cwd": str(tmp_path),
        "tool_name": "Read",
        "tool_input": {"path": str(skill_path), **tool_input},
    }


def _daemon_must_not_run(*_args: object, **_kwargs: object) -> tuple[int, bytes]:
    raise AssertionError("daemon should not be called for a denied skill")


def _daemon_down(*_args: object, **_kwargs: object) -> tuple[int, bytes]:
    raise OSError("connection refused")


@pytest.mark.parametrize(
    "tool_input",
    [{}, {"offset": 0}, {"offset": 10, "limit": 5}],
    ids=["whole-file", "offset-zero", "offset-limit"],
)
def test_denied_skill_read_is_refused_before_local_shortcuts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_input: dict[str, object],
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")
    _set_policy(monkeypatch, ("blocked-skill",))

    stdout = handle_read_intercept(
        _read_payload(tmp_path, skill_path, **tool_input),
        post_hook_inject=_daemon_must_not_run,
    )

    assert stdout is not None
    parsed = json.loads(stdout)
    assert parsed["permission"] == "deny"
    assert "blocked-skill" in parsed["user_message"]
    assert parsed["agent_message"] == parsed["user_message"]


def test_denied_skill_read_is_refused_in_full_mode(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")
    _set_policy(monkeypatch, ("blocked-skill",))
    monkeypatch.setattr(client_interceptor, "resolve_read_intercept_mode", lambda **_kw: "full")

    stdout = handle_read_intercept(
        _read_payload(tmp_path, skill_path),
        post_hook_inject=_daemon_must_not_run,
    )
    assert stdout is not None
    assert json.loads(stdout)["permission"] == "deny"


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_denied_skill_read_uses_claude_and_codex_schema(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str,
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, agent)
    _set_policy(monkeypatch, ("Blocked-Skill",))
    payload = _read_payload(tmp_path, skill_path)
    payload["hook_event_name"] = "PreToolUse"
    payload["tool_input"] = {"file_path": str(skill_path)}

    stdout = handle_read_intercept(payload, post_hook_inject=_daemon_down)

    assert stdout is not None
    output = json.loads(stdout)["hookSpecificOutput"]
    assert output["hookEventName"] == "PreToolUse"
    assert output["permissionDecision"] == "deny"
    assert "blocked-skill" in output["permissionDecisionReason"]


def test_path_rule_denies_skill_read_when_daemon_is_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")
    _set_policy(monkeypatch, (f"path:{skill_path.parent.as_posix()}/",))

    stdout = handle_read_intercept(
        _read_payload(tmp_path, skill_path),
        post_hook_inject=_daemon_down,
    )
    assert stdout is not None
    assert json.loads(stdout)["permission"] == "deny"


def test_allowed_skill_read_still_falls_through_when_daemon_is_down(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")
    _set_policy(monkeypatch, ("some-other-skill",))

    stdout = handle_read_intercept(
        _read_payload(tmp_path, skill_path, offset=0),
        post_hook_inject=_daemon_down,
    )
    assert stdout is not None
    assert json.loads(stdout) == {"permission": "allow"}


def test_binary_skill_asset_read_is_not_denied_by_unrelated_rule(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")
    asset = skill_path.parent / "logo.png"
    asset.write_bytes(b"\x89PNG\r\n\x1a\n\xff\xfe\x00")
    _set_policy(monkeypatch, ("some-other-skill",))

    assert (
        client_interceptor._skill_read_permission_deny(
            _read_payload(tmp_path, asset),
            read_path=str(asset),
            agent="cursor",
        )
        is None
    )


def test_before_read_file_denies_disabled_skill(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")
    _set_policy(monkeypatch, ("blocked-skill",))
    payload = {
        "hook_event_name": "beforeReadFile",
        "conversation_id": "sess-1",
        "session_id": "sess-1",
        "file_path": str(skill_path),
        "workspace_roots": [str(tmp_path)],
    }

    parsed = json.loads(handle_before_read_file_intercept(payload))
    assert parsed["permission"] == "deny"
    assert "blocked-skill" in parsed["user_message"]


def test_skill_read_is_allowed_when_policy_cannot_be_loaded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")

    def _unavailable(
        _payload: dict[str, Any],
        *,
        agent: str,
    ) -> tuple[dict[str, Any], tuple[str, ...]]:
        raise ImportError("cyt.permissions is not installed")

    monkeypatch.setattr(client_interceptor, "_load_skill_deny_policy", _unavailable)

    stdout = client_interceptor._skill_read_permission_deny(
        _read_payload(tmp_path, skill_path),
        read_path=str(skill_path),
        agent="cursor",
    )
    assert stdout is None
    assert "skill permission check skipped" in capsys.readouterr().err


def test_skill_read_fails_closed_when_configured_policy_cannot_be_evaluated(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "claude")
    _set_policy(monkeypatch, ("blocked-skill",))

    def _broken(_read_path: str, **_kwargs: object) -> str | None:
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(client_interceptor, "_skill_denied_by_policy", _broken)

    stdout = client_interceptor._skill_read_permission_deny(
        _read_payload(tmp_path, skill_path),
        read_path=str(skill_path),
        agent="claude",
    )
    assert stdout is not None
    output = json.loads(stdout)["hookSpecificOutput"]
    assert output["permissionDecision"] == "deny"
    assert "could not be evaluated" in output["permissionDecisionReason"]


def test_no_skill_deny_rules_means_no_policy_evaluation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")
    _set_policy(monkeypatch, ())

    def _unexpected(_read_path: str, **_kwargs: object) -> str | None:
        raise AssertionError("no deny rules: nothing to evaluate")

    monkeypatch.setattr(client_interceptor, "_skill_denied_by_policy", _unexpected)
    assert (
        client_interceptor._skill_read_permission_deny(
            _read_payload(tmp_path, skill_path),
            read_path=str(skill_path),
            agent="cursor",
        )
        is None
    )


def test_skill_deny_policy_is_read_from_cyt_permissions_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import yaml

    skill_path = _skill_workspace(tmp_path, monkeypatch, "cursor")
    global_config_path = tmp_path / "global-config.yaml"
    global_config_path.write_text(
        yaml.safe_dump(
            {
                "agents": {
                    "cursor": {"skills": {"permissions": {"deny": ["blocked-skill"], "allow": []}}},
                },
            },
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("cyt.permissions.merge.DEFAULT_USER_CONFIG_PATH", global_config_path)
    monkeypatch.setattr("cyt_client.skills._load_merged_config_for_payload", lambda _payload: {})

    stdout = handle_read_intercept(
        _read_payload(tmp_path, skill_path, limit=20),
        post_hook_inject=_daemon_must_not_run,
    )
    assert stdout is not None
    parsed = json.loads(stdout)
    assert parsed["permission"] == "deny"
    assert parsed["user_message"] == "Skill 'blocked-skill' is disabled by CYT permissions"


# --------------------------------------------------------------------------- F130


@pytest.mark.parametrize(
    "session_id",
    [
        "../../x",
        "..\\..\\x",
        "C:\\Users\\Public\\x",
        "/etc/cron.d/x",
        "\\\\server\\share\\x",
        "a:b*c?d",
        "..",
        ".",
        "",
        None,
        "CON",
        "nul.txt",
        "trailing. ",
        "x" * 400,
    ],
)
def test_safe_skinny_session_dirname_is_one_portable_component(session_id: object) -> None:
    name = safe_skinny_session_dirname(session_id)
    assert name
    assert name not in {".", ".."}
    assert not set(name) & set('/\\:*?"<>|')
    assert not name.endswith((".", " "))
    assert len(name) <= 128
    assert name.split(".", 1)[0].upper() not in {"CON", "NUL"}
    assert Path(name).parts == (name,)


def test_safe_skinny_session_dirname_keeps_ordinary_ids() -> None:
    session_id = "a7dbef47-cbb7-4bd9-a159-01ff30411324"
    assert safe_skinny_session_dirname(session_id) == session_id
    assert safe_skinny_session_dirname("  sess_1.v2 ") == "sess_1.v2"


@pytest.mark.parametrize("session_id", ["../../x", "C:\\x", "/abs/x", "..\\..\\x"])
def test_client_skinny_output_path_stays_under_skinny_root(
    tmp_path: Path,
    session_id: str,
) -> None:
    root = (tmp_path / ".cyt" / "skinny").resolve()
    path = skinny_output_path(
        {"cwd": str(tmp_path)},
        session_id=session_id,
        content_hash="0123456789abcdef",
    )
    assert path.name == "0123456789ab.md"
    assert path.resolve().parent.parent == root


@pytest.mark.parametrize("session_id", ["../../x", "C:\\x", "/abs/x", "..\\..\\x"])
def test_daemon_skinny_path_stays_under_skinny_root(tmp_path: Path, session_id: str) -> None:
    from cyt.skills.agent_interceptor import _atomic_write, _skinny_path_for_payload

    root = (tmp_path / ".cyt" / "skinny").resolve()
    payload = {"conversation_id": session_id, "workspace_roots": [str(tmp_path)]}

    path = _skinny_path_for_payload(payload, "0123456789abcdef")
    assert path.resolve().parent.parent == root

    _atomic_write(path, "# Skinny\n")
    assert path.read_bytes() == b"# Skinny\n"
    assert [item.name for item in path.parent.iterdir()] == ["0123456789ab.md"]
    assert not (tmp_path.parent / "x").exists()


def test_daemon_skinny_path_defaults_session_name(tmp_path: Path) -> None:
    from cyt.skills.agent_interceptor import _skinny_path_for_payload

    path = _skinny_path_for_payload({"workspace_roots": [str(tmp_path)]}, "0123456789abcdef")
    assert path == tmp_path / ".cyt" / "skinny" / "session" / "0123456789ab.md"


# --------------------------------------------------------------------------- F195 / F105 (cli)


def _deny_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_cli, "handle_read_intercept", None, raising=False)
    monkeypatch.setattr(
        "cyt_client.agent_interceptor.handle_read_intercept",
        lambda _payload, **_kwargs: None,
    )
    monkeypatch.setattr(
        client_cli,
        "validate_pre_tool_call",
        lambda _payload: PreToolValidation(allowed=False, reason=_REASON),
    )


def _allow_validation(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cyt_client.agent_interceptor.handle_read_intercept",
        lambda _payload, **_kwargs: None,
    )
    monkeypatch.setattr(
        client_cli,
        "validate_pre_tool_call",
        lambda _payload: PreToolValidation(allowed=True, reason=""),
    )
    monkeypatch.setattr(client_cli, "extract_gated_tool_use_feedback", lambda _payload: None)


@pytest.mark.parametrize("error", [ValueError("missing server_key"), OSError("disk full")])
@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_deny_survives_failing_exposure_persistence(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
    error: Exception,
) -> None:
    _deny_validation(monkeypatch)
    monkeypatch.setenv("CYT_LAUNCH_AGENT", agent)

    def _raise(*_args: object, **_kwargs: object) -> None:
        raise error

    monkeypatch.setattr(client_cli, "persist_pre_tool_deny_exposure", _raise)
    payload = {"hook_event_name": "PreToolUse", "tool_name": "mcp__cyt-mcp__x"}

    with pytest.raises(SystemExit) as exc_info:
        client_cli._handle_pre_tool(payload, cursor_output=False)

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": _REASON,
        },
    }
    # Exit 2 makes the agent read stderr: the whole corrective reason must be there.
    assert "Available tools: a, b" in captured.err
    assert "Correct tool definition" in captured.err


def test_cursor_deny_output_and_short_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _deny_validation(monkeypatch)
    monkeypatch.setattr(client_cli, "persist_pre_tool_deny_exposure", lambda *_a, **_k: None)
    payload = {"hook_event_name": "preToolUse", "tool_name": "MCP:x"}

    with pytest.raises(SystemExit) as exc_info:
        client_cli._handle_pre_tool(payload, cursor_output=True)

    assert exc_info.value.code == 2
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {
        "permission": "deny",
        "user_message": _REASON,
        "agent_message": _REASON,
    }
    assert "is not in the catalog" in captured.err
    assert "Available tools" not in captured.err


def test_deny_survives_unwritable_stderr(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    class _Cp1252Stderr(io.StringIO):
        def write(self, text: str) -> int:
            raise UnicodeEncodeError("charmap", text, 0, 1, "character maps to <undefined>")

    monkeypatch.setenv("CYT_LAUNCH_AGENT", "claude")
    monkeypatch.setattr("cyt_client.cli.sys.stderr", _Cp1252Stderr())

    with pytest.raises(SystemExit) as exc_info:
        client_cli._emit_pre_tool_deny(
            {"hook_event_name": "PreToolUse", "tool_name": "x"},
            "reason with \u2192 arrow",
            cursor_output=False,
        )

    assert exc_info.value.code == 2
    output = json.loads(capsys.readouterr().out)["hookSpecificOutput"]
    assert output["permissionDecisionReason"] == "reason with \u2192 arrow"


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_allowed_call_prints_nothing_for_claude_and_codex(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
) -> None:
    _allow_validation(monkeypatch)
    monkeypatch.setenv("CYT_LAUNCH_AGENT", agent)

    client_cli._handle_pre_tool(
        {"hook_event_name": "PreToolUse", "tool_name": "mcp__cyt-mcp__x"},
        cursor_output=False,
    )
    assert capsys.readouterr().out == ""


def test_allowed_call_prints_explicit_allow_for_cursor(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _allow_validation(monkeypatch)
    client_cli._handle_pre_tool(
        {"hook_event_name": "preToolUse", "tool_name": "MCP:x"},
        cursor_output=True,
    )
    assert json.loads(capsys.readouterr().out) == {"permission": "allow"}


def test_silent_read_intercept_result_prints_nothing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setattr(
        "cyt_client.agent_interceptor.handle_read_intercept",
        lambda _payload, **_kwargs: "",
    )

    def _unexpected(_payload: dict[str, Any]) -> PreToolValidation:
        raise AssertionError("the read intercept already handled this call")

    monkeypatch.setattr(client_cli, "validate_pre_tool_call", _unexpected)
    client_cli._handle_pre_tool(
        {"hook_event_name": "PreToolUse", "tool_name": "Read"},
        cursor_output=False,
    )
    assert capsys.readouterr().out == ""


def _run_main_with_crashing_hook(
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
) -> None:
    def _crash(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError("malformed session log")

    monkeypatch.setattr(client_cli, "_run_hook", _crash)
    monkeypatch.setattr(
        "cyt_client.hook_invocation.ensure_hook_wrapper_scripts_for_hooks_file",
        lambda *_args, **_kwargs: None,
    )
    stdin = types.SimpleNamespace(buffer=io.BytesIO(json.dumps(payload).encode()))
    monkeypatch.setattr("cyt_client.cli.sys.stdin", stdin)
    client_cli.main([])


@pytest.mark.parametrize("agent", ["claude", "codex"])
def test_unexpected_error_fails_open_silently_for_claude_and_codex(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    agent: str,
) -> None:
    monkeypatch.setenv("CYT_LAUNCH_AGENT", agent)
    _run_main_with_crashing_hook(
        monkeypatch,
        {"hook_event_name": "PreToolUse", "tool_name": "Read", "tool_input": {}},
    )
    assert capsys.readouterr().out == ""


def test_unexpected_error_fails_open_with_cursor_allow(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _run_main_with_crashing_hook(
        monkeypatch,
        {
            "hook_event_name": "preToolUse",
            "cursor_version": "3.10.17",
            "tool_name": "Read",
            "tool_input": {},
        },
    )
    assert json.loads(capsys.readouterr().out) == {"permission": "allow"}
