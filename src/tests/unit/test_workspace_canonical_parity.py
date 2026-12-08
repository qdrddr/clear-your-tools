"""One workspace canonicalizer: hook key, cyt-mcp, tiers and consumer resolution agree.

Rule set (owned by :func:`cyt_client.rules_file.canonical_workspace_root`): nearest
ancestor holding ``.git`` (dir or worktree file), else the path itself; a repository at or
above the user home is ignored; the home directory itself is never a workspace.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from cyt.hook.catalog_registry import normalize_registry_workspace_path
from cyt.hook.workspace_resolution import resolve_consumer_project_root
from cyt.tiers import config as tiers_config
from cyt.tiers.config import resolve_git_toplevel, resolve_tier_project
from cyt_client.rules_file import workspace_roots_from_payload
from cyt_mcp.session_runtime import reset_canonical_workspace_cache
from cyt_mcp.workspace_root import canonical_workspace_root as mcp_canonical_root


@pytest.fixture
def fake_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    # pytest tmp dirs count as ephemeral (no tier scoping); the rule under test is the root.
    monkeypatch.setattr("cyt.common.paths.is_ephemeral_workspace_path", lambda _p: False)
    for name in ("CYT_WORKSPACE", "CYT_SHELL_WORKSPACE", "CLAUDE_PROJECT_DIR"):
        monkeypatch.delenv(name, raising=False)
    reset_canonical_workspace_cache()
    return home


def _repo(path: Path, *, git_file: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if git_file:
        (path / ".git").write_text("gitdir: /elsewhere/.git/worktrees/wt\n", encoding="utf-8")
    else:
        (path / ".git").mkdir()
    return path.resolve()


def _all_views(directory: Path) -> dict[str, Path | None]:
    hook_key = normalize_registry_workspace_path(str(directory))
    payload_roots = workspace_roots_from_payload({"cwd": str(directory)})
    return {
        "hook_registry_key": Path(hook_key) if hook_key else None,
        "hook_payload_primary": payload_roots[0] if payload_roots else None,
        "cyt_mcp": mcp_canonical_root(directory),
        "resolve_git_toplevel": resolve_git_toplevel(directory),
        "resolve_tier_project": resolve_tier_project(workspace=directory),
        "consumer_project_root": resolve_consumer_project_root(workspace=directory),
    }


def _case_plain_repo(home: Path) -> tuple[Path, Path]:
    repo = _repo(home / "code" / "plain")
    return repo, repo


def _case_subfolder(home: Path) -> tuple[Path, Path]:
    repo = _repo(home / "code" / "mono")
    sub = repo / "pkg" / "deep"
    sub.mkdir(parents=True)
    return sub, repo


def _case_worktree(home: Path) -> tuple[Path, Path]:
    _repo(home / "code" / "main")
    worktree = _repo(home / "code" / "main" / "wt", git_file=True)
    sub = worktree / "src"
    sub.mkdir()
    return sub, worktree


def _case_dotfiles_project(home: Path) -> tuple[Path, Path]:
    (home / ".git").mkdir()
    project = home / "projects" / "app"
    project.mkdir(parents=True)
    return project, project.resolve()


def _case_dotfiles_subfolder(home: Path) -> tuple[Path, Path]:
    (home / ".git").mkdir()
    sub = home / "projects" / "app" / "lib"
    sub.mkdir(parents=True)
    return sub, sub.resolve()


@pytest.mark.parametrize(
    "case",
    [
        _case_plain_repo,
        _case_subfolder,
        _case_worktree,
        _case_dotfiles_project,
        _case_dotfiles_subfolder,
    ],
)
def test_every_resolver_agrees_on_the_workspace_root(
    fake_home: Path,
    case: Callable[[Path], tuple[Path, Path]],
) -> None:
    directory, expected = case(fake_home)
    views = _all_views(directory)
    assert views == dict.fromkeys(views, expected)


def test_home_itself_is_never_a_workspace(fake_home: Path) -> None:
    (fake_home / ".git").mkdir()
    assert workspace_roots_from_payload({"cwd": str(fake_home)}) == []
    assert mcp_canonical_root(fake_home) is None
    assert resolve_tier_project(workspace=fake_home) is None
    assert resolve_consumer_project_root(workspace=fake_home) is None
    # No climbing and no repo: the path itself, never "a repo rooted at home".
    assert resolve_git_toplevel(fake_home) == fake_home
    assert tiers_config._resolve_git_repo_root(fake_home) is None


def test_git_cli_fallback_never_returns_a_repo_at_or_above_home(
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = fake_home / "projects" / "app"
    project.mkdir(parents=True)
    calls: list[Path] = []

    def _cli(start: Path) -> Path:
        calls.append(start)
        return fake_home  # what ``git rev-parse --show-toplevel`` says for a dotfiles repo

    monkeypatch.setattr(tiers_config, "_git_cli_toplevel", _cli)
    assert resolve_git_toplevel(project) == project.resolve()
    assert tiers_config._resolve_git_repo_root(project) is None
    # At or above home the CLI is not even asked.
    calls.clear()
    assert tiers_config._resolve_git_repo_root(fake_home) is None
    assert tiers_config._resolve_git_repo_root(fake_home.parent) is None
    assert calls == []


def test_git_cli_fallback_still_used_below_home(
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = (fake_home / "code" / "bare-ish").resolve()
    sub = repo / "pkg"
    sub.mkdir(parents=True)
    monkeypatch.setattr(tiers_config, "_git_cli_toplevel", lambda _start: repo)
    assert resolve_git_toplevel(sub) == repo


def test_cyt_mcp_explicit_home_workspace_falls_through(
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt_mcp.cli import _resolve_cyt_mcp_workspace_folder

    fallback = _repo(fake_home / "code" / "fallback")
    monkeypatch.setattr(
        "cyt.hook.workspace_resolution.resolve_consumer_project_root",
        lambda **_kw: fallback,
    )
    assert _resolve_cyt_mcp_workspace_folder(str(fake_home), agent="cursor") == fallback


def test_cyt_mcp_claude_project_dir_at_home_falls_through(
    fake_home: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt_mcp.workspace_root import claude_project_dir_workspace

    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(fake_home))
    assert claude_project_dir_workspace("claude") is None
