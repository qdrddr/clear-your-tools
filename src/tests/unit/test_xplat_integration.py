"""Cross-platform path display and skill doc-id resolution (integration fixes)."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from cyt.permissions.proposals import _format_wizard_path
from cyt.tiers.adapters.skills import resolve_skill_doc_id
from cyt.tiers.status_overview import _path_display, _short_path


def test_workspace_relative_display_uses_forward_slashes(tmp_path: Path) -> None:
    target = tmp_path / ".agents" / "cyt" / "config" / "config.yaml"
    target.parent.mkdir(parents=True)
    target.touch()

    expected = ".agents/cyt/config/config.yaml"
    assert _path_display(target, scope="workspace", workspace_root=tmp_path) == expected
    assert _format_wizard_path(target, workspace_root=tmp_path) == expected


def test_home_relative_display_uses_forward_slashes() -> None:
    target = Path.home() / ".cursor" / "skills-cursor"
    assert _short_path(target) == "~/.cursor/skills-cursor"


def test_resolve_skill_doc_id_accepts_native_absolute_path(tmp_path: Path) -> None:
    skill = tmp_path / "repo" / ".cursor" / "skills" / "create-hook" / "SKILL.md"
    assert resolve_skill_doc_id(str(skill)) == "create-hook"


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX treats a drive path as relative")
def test_resolve_skill_doc_id_ignores_drive_text_on_posix() -> None:
    assert resolve_skill_doc_id(r"C:\repo\.cursor\skills\create-hook\SKILL.md") is None


@pytest.mark.skipif(sys.platform != "win32", reason="drive-qualified paths are Windows-only")
def test_resolve_skill_doc_id_accepts_drive_path_on_windows() -> None:
    assert resolve_skill_doc_id(r"D:\repo\.cursor\skills\create-hook\SKILL.md") == "create-hook"
