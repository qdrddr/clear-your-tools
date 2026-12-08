"""Multi-root hook workspaces: git-root canonical roots, config merge, catalog and skills."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cyt.hook.workspace_config import (
    HOOK_WORKSPACE_CONFIG_KEY,
    HOOK_WORKSPACE_ROOTS_CONFIG_KEY,
    apply_hook_workspace,
    hook_workspace_roots_from_config,
    merge_multi_root_config,
    resolve_hook_request_config,
    set_hook_workspace_in_config,
)
from cyt_client.rules_file import (
    canonical_workspace_root,
    ensure_gitignore_entry,
    reset_cursor_rules_file_to_placeholder,
    workspace_path_string,
    workspace_root_from_payload,
    workspace_roots_from_payload,
)


def _git_repo(path: Path, *, as_file: bool = False) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if as_file:
        (path / ".git").write_text("gitdir: /elsewhere/.git/worktrees/x\n", encoding="utf-8")
    else:
        (path / ".git").mkdir()
    return path.resolve()


def _write_ws_config(root: Path, text: str) -> None:
    cfg = root / ".agents" / "cyt" / "config" / "config.yaml"
    cfg.parent.mkdir(parents=True, exist_ok=True)
    cfg.write_text(text, encoding="utf-8")


# --- canonical roots ---------------------------------------------------------


def test_canonical_workspace_root_walks_to_git_dir(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    sub = repo / "pkg" / "src"
    sub.mkdir(parents=True)
    assert canonical_workspace_root(sub) == repo


def test_canonical_workspace_root_git_file_is_own_root(tmp_path: Path) -> None:
    outer = _git_repo(tmp_path / "outer")
    worktree = _git_repo(outer / "vendor" / "sub", as_file=True)
    assert canonical_workspace_root(worktree / "deep") == worktree
    assert canonical_workspace_root(worktree) == worktree


def test_canonical_workspace_root_without_repo_is_unchanged(tmp_path: Path) -> None:
    plain = tmp_path / "plain" / "dir"
    plain.mkdir(parents=True)
    assert canonical_workspace_root(plain) == plain.resolve()


def test_canonical_workspace_root_ignores_repo_at_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = _git_repo(tmp_path / "home")
    project = home / "code" / "project"
    project.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert canonical_workspace_root(project) == project.resolve()


def test_workspace_roots_prefer_roots_then_cwd_canonical_and_deduped(tmp_path: Path) -> None:
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    (repo_a / "sub").mkdir()
    payload = {
        "cwd": str(repo_b / "."),
        "workspace_roots": [
            str(repo_a / "sub"),
            str(tmp_path / "missing"),
            str(repo_a),
            str(repo_b),
        ],
    }
    assert workspace_roots_from_payload(payload) == [repo_a, repo_b]
    assert workspace_root_from_payload(payload) == repo_a
    assert workspace_path_string(payload) == str(repo_a)


def test_workspace_roots_cwd_only_moves_to_git_root(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    sub = repo / "nested"
    sub.mkdir()
    assert workspace_root_from_payload({"cwd": str(sub)}) == repo


def test_workspace_roots_drop_user_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    home = tmp_path / "home"
    home.mkdir()
    repo = _git_repo(tmp_path / "repo")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home.resolve()))
    payload = {"workspace_roots": [str(home), str(repo)]}
    assert workspace_roots_from_payload(payload) == [repo]


def test_workspace_roots_env_fallback_when_payload_names_none(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _git_repo(tmp_path / "repo")
    (repo / "x").mkdir()
    monkeypatch.setenv("CYT_WORKSPACE", str(repo / "x"))
    assert workspace_roots_from_payload({}) == [repo]


def test_workspace_root_keeps_invalid_explicit_path_without_env_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    other = _git_repo(tmp_path / "other")
    monkeypatch.setenv("CYT_WORKSPACE", str(other))
    missing = tmp_path / "missing"
    payload = {"cwd": str(missing)}
    assert workspace_roots_from_payload(payload) == []
    assert workspace_root_from_payload(payload) == missing


# --- config merge ------------------------------------------------------------


def test_merge_multi_root_config_primary_wins_and_deny_is_union() -> None:
    global_cfg: dict[str, Any] = {
        "skills": {"permissions": {"deny": ["g-skill"], "allow": ["g-allow"]}},
        "tools": {"enabled": True},
    }
    primary = {
        "tools": {"threshold": 1},
        "skills": {"permissions": {"deny": ["p-skill"], "allow": ["p-allow"]}},
    }
    secondary = {
        "tools": {"threshold": 2, "only_secondary": "s"},
        "skills": {"permissions": {"deny": ["s-skill", "p-skill"], "allow": ["s-allow"]}},
        "mcp": {"permissions": {"deny": ["server-x"]}},
    }
    merged = merge_multi_root_config(global_cfg, [primary, secondary])
    assert merged["tools"] == {"enabled": True, "threshold": 1, "only_secondary": "s"}
    assert merged["skills"]["permissions"]["deny"] == ["g-skill", "p-skill", "s-skill"]
    assert merged["skills"]["permissions"]["allow"] == ["p-allow"]
    assert merged["mcp"]["permissions"]["deny"] == ["server-x"]
    assert global_cfg["skills"]["permissions"]["deny"] == ["g-skill"]


def test_merge_multi_root_config_without_overlays_returns_global() -> None:
    global_cfg = {"a": 1}
    assert merge_multi_root_config(global_cfg, [{}, {}]) is global_cfg


def test_resolve_hook_request_config_merges_every_root(tmp_path: Path) -> None:
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    _write_ws_config(
        repo_a,
        "skills:\n  enabled: true\n  permissions:\n    deny: [from-a]\n",
    )
    _write_ws_config(
        repo_b,
        "skills:\n  enabled: false\n  hook:\n    min_items: 7\n  permissions:\n    deny: [from-b]\n",
    )
    payload = {"workspace_roots": [str(repo_a), str(repo_b)]}
    config, workspace = resolve_hook_request_config(payload, "cursor", base_config={})
    assert workspace == repo_a
    assert config["skills"]["enabled"] is True
    assert config["skills"]["hook"]["min_items"] == 7
    assert config["skills"]["permissions"]["deny"] == ["from-a", "from-b"]


def test_apply_hook_workspace_stores_primary_and_roots(tmp_path: Path) -> None:
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    payload = {"cwd": str(repo_b), "workspace_roots": [str(repo_a), str(repo_b)]}
    config, workspace = apply_hook_workspace(payload, "cursor", base_config={"x": 1})
    assert workspace == repo_a
    assert config[HOOK_WORKSPACE_CONFIG_KEY] == str(repo_a)
    assert config[HOOK_WORKSPACE_ROOTS_CONFIG_KEY] == [str(repo_a), str(repo_b)]
    assert hook_workspace_roots_from_config(config) == [repo_a, repo_b]


def test_apply_hook_workspace_without_workspace_clears_keys(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "cyt.hook.workspace_config.workspace_roots_from_payload",
        lambda _payload: [],
    )
    monkeypatch.setattr(
        "cyt.hook.workspace_config.workspace_root_from_payload",
        lambda _payload: None,
    )
    base = {HOOK_WORKSPACE_CONFIG_KEY: "x", HOOK_WORKSPACE_ROOTS_CONFIG_KEY: ["x"]}
    config, workspace = apply_hook_workspace({}, "cursor", base_config=base)
    assert workspace is None
    assert HOOK_WORKSPACE_CONFIG_KEY not in config
    assert HOOK_WORKSPACE_ROOTS_CONFIG_KEY not in config


def test_set_hook_workspace_defaults_roots_to_primary(tmp_path: Path) -> None:
    config = set_hook_workspace_in_config({}, tmp_path)
    assert config[HOOK_WORKSPACE_ROOTS_CONFIG_KEY] == [str(tmp_path.resolve())]
    assert hook_workspace_roots_from_config(config) == [tmp_path.resolve()]
    assert hook_workspace_roots_from_config({}) == []


# --- catalog registry --------------------------------------------------------


def test_normalize_registry_workspace_path_uses_git_root(tmp_path: Path) -> None:
    from cyt.hook.catalog_registry import normalize_registry_workspace_path

    repo = _git_repo(tmp_path / "repo")
    sub = repo / "sub"
    sub.mkdir()
    assert normalize_registry_workspace_path(str(sub)) == str(repo)
    assert normalize_registry_workspace_path(str(repo)) == str(repo)


def test_registry_snapshot_entry_with_subfolder_key_loads(tmp_path: Path) -> None:
    from cyt.hook.catalog_registry import _entry_from_dict

    repo = _git_repo(tmp_path / "repo")
    sub = repo / "sub"
    sub.mkdir()
    entry = _entry_from_dict(
        {
            "agent": "cursor",
            "scope": "workspace",
            "workspace_root": str(sub),
            "catalog_layer": "ws",
            "tools": [{"name": "srv__tool"}],
        },
    )
    assert entry is not None
    assert entry.workspace_root == str(repo)


def test_catalog_lookup_from_subfolder_matches_root_registration(tmp_path: Path) -> None:
    from cyt.hook.catalog_registry import (
        _CatalogRegistration,
        _upsert_entry,
        catalog_for_hook,
    )

    repo = _git_repo(tmp_path / "repo")
    sub = repo / "sub"
    sub.mkdir()
    _upsert_entry(
        _CatalogRegistration(
            agent="cursor",
            scope="workspace",
            workspace_root=str(repo),
            catalog_layer="ws",
            tools=[{"name": "srv__tool", "input_schema": {"type": "object"}}],
            content_hash="h",
        ),
    )
    names = [tool["name"] for tool in catalog_for_hook("cursor", sub)]
    assert names == ["srv__tool"]


# --- cyt-mcp catalog (hook side) -----------------------------------------------


def test_registry_tools_union_over_roots_primary_wins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.cyt_mcp import catalog as catalog_mod

    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    by_root = {
        str(repo_a): [{"name": "shared", "from": "a"}, {"name": "only_a"}],
        str(repo_b): [{"name": "shared", "from": "b"}, {"name": "only_b"}],
    }

    def fake_catalog_for_hook(
        _agent: str,
        workspace: Path | str | None,
        *,
        allow_stale: bool = True,
    ) -> list[dict[str, Any]]:
        return [dict(tool) for tool in by_root.get(str(workspace), [])]

    monkeypatch.setattr(
        "cyt.hook.catalog_registry.catalog_for_hook",
        fake_catalog_for_hook,
    )
    config = set_hook_workspace_in_config({}, repo_a, roots=[repo_a, repo_b])
    tools = catalog_mod._registry_tools_for_all_roots(config)
    assert [tool["name"] for tool in tools] == ["shared", "only_a", "only_b"]
    assert tools[0]["from"] == "a"


def test_cache_key_differs_between_single_and_multi_root(tmp_path: Path) -> None:
    from cyt.cyt_mcp.catalog import _cache_key_for_config

    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    single = _cache_key_for_config(set_hook_workspace_in_config({}, repo_a))
    multi = _cache_key_for_config(
        set_hook_workspace_in_config({}, repo_a, roots=[repo_a, repo_b]),
    )
    assert single.workspace == multi.workspace == str(repo_a)
    assert single != multi
    assert single.slug != multi.slug
    assert multi.roots == (str(repo_a), str(repo_b))
    assert single.roots == ()


# --- skills ------------------------------------------------------------------


def test_client_skill_directories_cover_every_root(tmp_path: Path) -> None:
    from cyt_client.skills import skill_directories_for_payload

    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    for repo in (repo_a, repo_b):
        (repo / ".cursor" / "skills").mkdir(parents=True)
    payload = {
        "cursor_version": "1.0",
        "workspace_roots": [str(repo_a), str(repo_b)],
    }
    dirs = skill_directories_for_payload(payload)
    index_a = dirs.index((repo_a / ".cursor" / "skills").resolve())
    index_b = dirs.index((repo_b / ".cursor" / "skills").resolve())
    assert index_a < index_b


def test_workspace_config_skill_directories_from_every_root(tmp_path: Path) -> None:
    from cyt_client.skills import workspace_config_skill_directories

    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    _write_ws_config(repo_a, "skills:\n  directories: [skills-a]\n")
    _write_ws_config(repo_b, "skills:\n  directories: [skills-b]\n")
    dirs = workspace_config_skill_directories(
        {"workspace_roots": [str(repo_a), str(repo_b)]},
    )
    assert dirs == [(repo_a / "skills-a").resolve(), (repo_b / "skills-b").resolve()]


def test_daemon_interceptor_skill_directories_cover_every_root(tmp_path: Path) -> None:
    from cyt.skills.agent_interceptor import _resolve_skill_directories

    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    config = set_hook_workspace_in_config({}, repo_a, roots=[repo_a, repo_b])
    dirs = _resolve_skill_directories(config, {"cursor_version": "1.0"})
    resolved = [str(path) for path in dirs]
    assert any(text.startswith(str(repo_a)) for text in resolved)
    assert any(text.startswith(str(repo_b)) for text in resolved)
    assert len(resolved) == len(set(resolved))


# --- rules file --------------------------------------------------------------


def test_rules_gitignore_entry_uses_posix_separators(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CYT_CURSOR_RULES_FILE", "1")
    repo = _git_repo(tmp_path / "repo")
    assert reset_cursor_rules_file_to_placeholder(repo)
    lines = (repo / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert lines == [".cursor/rules/cyt-injection.mdc"]


def test_ensure_gitignore_entry_accepts_git_file(tmp_path: Path) -> None:
    worktree = _git_repo(tmp_path / "wt", as_file=True)
    ensure_gitignore_entry(worktree)
    assert (worktree / ".gitignore").read_text(encoding="utf-8") == (
        ".cursor/rules/cyt-injection.mdc\n"
    )


def test_ensure_gitignore_entry_replaces_legacy_backslash_entry(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    gitignore = repo / ".gitignore"
    gitignore.write_text(
        "node_modules\n.cursor\\rules\\cyt-injection.mdc\n.cursor\\rules\\cyt-injection.mdc\n",
        encoding="utf-8",
    )
    ensure_gitignore_entry(repo, ".cursor\\rules\\cyt-injection.mdc")
    assert gitignore.read_text(encoding="utf-8") == (
        "node_modules\n.cursor/rules/cyt-injection.mdc\n"
    )
    ensure_gitignore_entry(repo)
    assert gitignore.read_text(encoding="utf-8").count("cyt-injection.mdc") == 1


def test_ensure_gitignore_entry_skips_non_git_dir(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    ensure_gitignore_entry(plain)
    assert not (plain / ".gitignore").exists()


@pytest.mark.parametrize(
    "event",
    ["SessionStart", "SessionEnd", "PreCompact"],
)
def test_claude_lifecycle_events_do_not_touch_rules_or_gitignore(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    event: str,
) -> None:
    monkeypatch.setenv("CYT_CURSOR_RULES_FILE", "1")
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path))
    repo = _git_repo(tmp_path / "repo")
    payload = json.dumps(
        {"hook_event_name": event, "session_id": "claude-sess", "cwd": str(repo)},
    ).encode()

    with (
        patch("cyt_client.cli.repair_pairing"),
        patch("cyt_client.cli.persist_compaction_to_session_log"),
        patch("sys.stdin.buffer.read", return_value=payload),
    ):
        from cyt_client.cli import main

        main()

    assert not (repo / ".cursor").exists()
    assert not (repo / ".gitignore").exists()


def test_cursor_session_start_writes_single_rules_file_at_primary(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CYT_CURSOR_RULES_FILE", "1")
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    payload = json.dumps(
        {
            "hook_event_name": "sessionStart",
            "cursor_version": "1.0",
            "session_id": "cursor-sess",
            "workspace_roots": [str(repo_a), str(repo_b)],
        },
    ).encode()

    with (
        patch("cyt_client.cli.repair_pairing"),
        patch("sys.stdin.buffer.read", return_value=payload),
    ):
        from cyt_client.cli import main

        main()

    assert (repo_a / ".cursor" / "rules" / "cyt-injection.mdc").is_file()
    assert not (repo_b / ".cursor").exists()
