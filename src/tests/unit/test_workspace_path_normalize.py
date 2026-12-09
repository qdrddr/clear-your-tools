"""Tests for Cursor workspace path normalization on Windows."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from cyt_client.rules_file import (
    is_valid_workspace_root,
    normalize_workspace_path_string,
    workspace_path_string,
    workspace_root_from_payload,
)


def _git_bash_style_path(path: Path) -> str:
    """Build a Cursor/Git-Bash style path such as ``/c:/Users/me/project``."""
    resolved = path.resolve()
    drive = resolved.drive.rstrip(":").lower()
    if not drive:
        raise ValueError(f"expected a Windows drive letter path, got {resolved!r}")
    tail = resolved.as_posix()[2:]  # drop "C:" prefix
    return f"/{drive}:{tail}"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drive-letter paths")
def test_normalize_cursor_git_bash_workspace_path(tmp_path: Path) -> None:
    workspace = tmp_path / "clear-your-tools"
    workspace.mkdir()
    raw = _git_bash_style_path(workspace)
    normalized = normalize_workspace_path_string(raw)
    path = Path(normalized)
    assert path == workspace
    assert path.is_dir()
    assert is_valid_workspace_root(path)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows drive-letter paths")
def test_workspace_root_from_payload_accepts_git_bash_roots(tmp_path: Path) -> None:
    workspace = tmp_path / "clear-your-tools"
    workspace.mkdir()
    payload = {
        "workspace_roots": [_git_bash_style_path(workspace)],
        "conversation_id": "test-session",
    }
    resolved = workspace_root_from_payload(payload)
    assert resolved is not None
    assert resolved == workspace
    assert resolved.is_dir()


def test_workspace_path_string_skips_unexpanded_cyt_workspace_template(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setenv("CYT_WORKSPACE", "${workspaceFolder}")
    monkeypatch.setenv("CURSOR_PROJECT_DIR", str(tmp_path))
    assert workspace_path_string({"hook_event_name": "sessionStart"}) == str(tmp_path)


def test_workspace_path_string_falls_back_to_cyt_workspace_env(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CYT_WORKSPACE", str(tmp_path))
    assert workspace_path_string({"hook_event_name": "sessionStart"}) == str(tmp_path)
    assert workspace_root_from_payload({"hook_event_name": "sessionStart"}) == tmp_path


def test_workspace_root_from_payload_rejects_user_home(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setattr("cyt.hook.install_scope.Path.home", lambda: home)
    payload = {"cwd": str(home), "conversation_id": "test-session"}
    assert workspace_root_from_payload(payload) is None
    assert is_valid_workspace_root(home) is False
