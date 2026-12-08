"""cyt-mcp workspace resolution: CLAUDE_PROJECT_DIR priority and git-root canonicalization."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, NoReturn
from unittest.mock import MagicMock

import pytest

from cyt_mcp.cli import _resolve_cyt_mcp_workspace_folder
from cyt_mcp.config import load_aggregator_config
from cyt_mcp.session_runtime import (
    reset_canonical_workspace_cache,
    resolve_session_workspace_root,
)
from cyt_mcp.workspace_root import canonical_workspace_root, claude_project_dir_workspace


@pytest.fixture(autouse=True)
def _fresh_canonical_cache() -> None:
    reset_canonical_workspace_cache()


def _repo(root: Path, *, git_file: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if git_file:
        (root / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n", encoding="utf-8")
    else:
        (root / ".git").mkdir()
    return root.resolve()


def _consumer_resolver_spy(
    monkeypatch: pytest.MonkeyPatch,
    result: Path | None,
) -> list[str | None]:
    calls: list[str | None] = []

    def _resolve(
        *,
        workspace: Path | None = None,
        config: dict[str, Any] | None = None,
        agent: str | None = None,
    ) -> Path | None:
        calls.append(agent)
        return result

    monkeypatch.setattr(
        "cyt.hook.workspace_resolution.resolve_consumer_project_root",
        _resolve,
    )
    return calls


# --------------------------------------------------------------------------- (b) canonical root


def test_canonical_workspace_root_walks_up_to_git_dir(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    sub = repo / "pkg" / "deep"
    sub.mkdir(parents=True)
    assert canonical_workspace_root(sub) == repo


def test_canonical_workspace_root_accepts_git_file_worktree(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "wt", git_file=True)
    sub = repo / "src"
    sub.mkdir()
    assert canonical_workspace_root(sub) == repo


def test_canonical_workspace_root_without_git_returns_path(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    assert canonical_workspace_root(plain) == plain.resolve()


def test_canonical_workspace_root_missing_dir_is_none(tmp_path: Path) -> None:
    assert canonical_workspace_root(tmp_path / "missing") is None


def test_canonical_workspace_root_never_spawns_git(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _boom(*_args: object, **_kwargs: object) -> NoReturn:
        raise AssertionError("git subprocess on the hot path")

    monkeypatch.setattr("cyt.tiers.config._git_cli_toplevel", _boom)
    plain = tmp_path / "plain"
    plain.mkdir()
    assert canonical_workspace_root(plain) == plain.resolve()


def test_explicit_workspace_subfolder_canonicalizes_to_git_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    sub = repo / "pkg"
    sub.mkdir()
    calls = _consumer_resolver_spy(monkeypatch, None)
    assert _resolve_cyt_mcp_workspace_folder(str(sub), agent="cursor") == repo
    assert calls == []


def test_resolver_result_is_canonicalized(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    sub = repo / "pkg"
    sub.mkdir()
    _consumer_resolver_spy(monkeypatch, sub)
    assert _resolve_cyt_mcp_workspace_folder(None, agent="cursor") == repo


# --------------------------------------------------------------------------- (a) CLAUDE_PROJECT_DIR


@pytest.mark.parametrize("raw", [None, "", "${workspaceFolder}", "relative/dir"])
def test_claude_prefers_claude_project_dir_over_cyt_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    raw: str | None,
) -> None:
    claude_repo = _repo(tmp_path / "claude-repo")
    sub = claude_repo / "app"
    sub.mkdir()
    stale = _repo(tmp_path / "stale")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(sub))
    monkeypatch.setenv("CYT_WORKSPACE", str(stale))
    calls = _consumer_resolver_spy(monkeypatch, stale)

    assert _resolve_cyt_mcp_workspace_folder(raw, agent="claude") == claude_repo
    assert calls == []


def test_claude_without_claude_project_dir_falls_back_with_agent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fallback = _repo(tmp_path / "fallback")
    calls = _consumer_resolver_spy(monkeypatch, fallback)
    assert _resolve_cyt_mcp_workspace_folder(None, agent="claude") == fallback
    # The active-workspace registry is looked up under the real agent, not "cursor".
    assert calls == ["claude"]


def test_claude_ignores_unusable_claude_project_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fallback = _repo(tmp_path / "fallback")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "missing"))
    _consumer_resolver_spy(monkeypatch, fallback)
    assert _resolve_cyt_mcp_workspace_folder(None, agent="claude") == fallback


def test_claude_explicit_workspace_beats_claude_project_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    explicit = _repo(tmp_path / "explicit")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(_repo(tmp_path / "other")))
    assert _resolve_cyt_mcp_workspace_folder(str(explicit), agent="claude") == explicit


@pytest.mark.parametrize("agent", ["cursor", "codex", None])
def test_other_agents_ignore_claude_project_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    agent: str | None,
) -> None:
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(_repo(tmp_path / "claude-repo")))
    resolved = _repo(tmp_path / "cyt-ws")
    calls = _consumer_resolver_spy(monkeypatch, resolved)
    assert _resolve_cyt_mcp_workspace_folder("${workspaceFolder}", agent=agent) == resolved
    assert calls == [agent]
    assert claude_project_dir_workspace(agent) is None


def test_main_passes_agent_to_workspace_resolution(monkeypatch: pytest.MonkeyPatch) -> None:
    import cyt_mcp.cli as cli_mod

    seen: dict[str, object] = {}

    def _resolve(raw: str | None, *, agent: str | None = None) -> NoReturn:
        seen["raw"] = raw
        seen["agent"] = agent
        raise SystemExit(0)

    monkeypatch.setattr(cli_mod, "_resolve_cyt_mcp_workspace_folder", _resolve)
    with pytest.raises(SystemExit):
        cli_mod.main(["--agent", "claude"])
    assert seen == {"raw": None, "agent": "claude"}


# --------------------------------------------------------------------------- (c) session runtime


async def test_session_env_and_bootstrap_agree_for_subfolder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _repo(tmp_path / "repo")
    sub = repo / "pkg"
    sub.mkdir()
    monkeypatch.setenv("CYT_WORKSPACE", str(sub))
    session_root = await resolve_session_workspace_root(MagicMock(), fallback=None)
    bootstrap_root = _resolve_cyt_mcp_workspace_folder(str(sub), agent="cursor")
    assert session_root == bootstrap_root == repo


async def test_session_claude_prefers_claude_project_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    claude_repo = _repo(tmp_path / "claude-repo")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(claude_repo / "."))
    monkeypatch.setenv("CYT_WORKSPACE", str(_repo(tmp_path / "stale")))
    root = await resolve_session_workspace_root(MagicMock(), fallback=None, agent="claude")
    assert root == claude_repo


async def test_session_cursor_keeps_cyt_workspace_first(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cyt_ws = _repo(tmp_path / "cyt-ws")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(_repo(tmp_path / "claude-repo")))
    monkeypatch.setenv("CYT_WORKSPACE", str(cyt_ws))
    root = await resolve_session_workspace_root(MagicMock(), fallback=None, agent="cursor")
    assert root == cyt_ws


async def test_session_fallback_is_canonicalized(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    sub = repo / "pkg"
    sub.mkdir()
    assert await resolve_session_workspace_root(MagicMock(), fallback=sub) == repo


# --------------------------------------------------------------------------- (d) relative --config


def _workspace_scoped_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path]:
    user_mcp_dir = tmp_path / "user-mcp"
    user_mcp_dir.mkdir()
    (user_mcp_dir / "cursor.json").write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
    monkeypatch.setattr("cyt_mcp.config.DEFAULT_MCP_DIR", user_mcp_dir)
    repo = _repo(tmp_path / "repo")
    ws_defs = repo / ".agents" / "cyt" / "config" / "mcp" / "cursor.json"
    ws_defs.parent.mkdir(parents=True)
    ws_defs.write_text(
        json.dumps({"mcpServers": {"context7": {"url": "https://example.com/mcp"}}}),
        encoding="utf-8",
    )
    agg = repo / ".agents" / "cyt" / "config" / "mcp-config.yaml"
    agg.write_text(
        "default_agent: cursor\ncatalog_scope: workspace\nagents:\n  cursor: mcp/cursor.json\n",
        encoding="utf-8",
    )
    return repo, agg


def test_relative_config_resolves_against_git_root_of_subfolder_workspace(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, agg = _workspace_scoped_repo(tmp_path, monkeypatch)
    sub = repo / "pkg"
    sub.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)

    config = load_aggregator_config(
        agent="cursor",
        aggregator_path=Path(".agents/cyt/config/mcp-config.yaml"),
        workspace_folder=sub,
    )

    assert config.aggregator_path == agg
    assert config.workspace_root == repo
    assert set(config.mcp_servers) == {"context7"}


def test_relative_config_with_claude_project_dir_from_other_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo, agg = _workspace_scoped_repo(tmp_path, monkeypatch)
    sub = repo / "pkg"
    sub.mkdir()
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(sub))

    workspace = _resolve_cyt_mcp_workspace_folder(None, agent="claude")
    config = load_aggregator_config(
        agent="cursor",
        aggregator_path=Path(".agents/cyt/config/mcp-config.yaml"),
        workspace_folder=workspace,
    )

    assert workspace == repo
    assert config.aggregator_path == agg
    assert config.workspace_root == repo


# --------------------------------------------------------------------------- (e) main() errors


@pytest.mark.parametrize("bad", ["MISSING", "FILE"])
def test_main_bad_workspace_is_one_clean_error_line(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    bad: str,
) -> None:
    import cyt_mcp.cli as cli_mod

    def _no_server(*_a: object, **_k: object) -> NoReturn:
        raise AssertionError("server must not start with a bad --workspace")

    monkeypatch.setattr(cli_mod, "load_aggregator_config", _no_server)
    (tmp_path / "file.txt").write_text("x", encoding="utf-8")
    raw = str(tmp_path / ("missing" if bad == "MISSING" else "file.txt"))
    assert cli_mod.main(["--agent", "cursor", "--workspace", raw]) == 1
    err = capsys.readouterr().err.strip()
    assert err
    assert len(err.splitlines()) == 1
    assert "Traceback" not in err


def test_main_workspace_conflict_is_clean_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import cyt_mcp.cli as cli_mod

    def _conflict(*_a: object, **_k: object) -> NoReturn:
        raise ValueError("CYT_WORKSPACE and CYT_SHELL_WORKSPACE disagree")

    monkeypatch.setattr(cli_mod, "_resolve_cyt_mcp_workspace_folder", _conflict)
    assert cli_mod.main(["--agent", "cursor"]) == 1
    assert capsys.readouterr().err.strip() == "CYT_WORKSPACE and CYT_SHELL_WORKSPACE disagree"
