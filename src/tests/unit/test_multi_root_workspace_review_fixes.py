"""Multi-root workspace review fixes: primary selection, Claude project dir, rules placement,
secondary-root permissions/read-only config, candidate caps, caches and catalog freshness."""

from __future__ import annotations

import json
import os
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from cyt.hook.workspace_config import (
    apply_hook_workspace,
    merge_multi_root_config,
    set_hook_workspace_in_config,
)
from cyt_client import rules_file
from cyt_client.rules_file import (
    canonical_workspace_root,
    clear_workspace_root_caches,
    ensure_gitignore_entry,
    rules_workspace_from_payload,
    workspace_path_string,
    workspace_root_from_payload,
    workspace_roots_from_payload,
)


@pytest.fixture(autouse=True)
def _fresh_root_caches() -> Iterator[None]:
    clear_workspace_root_caches()
    yield
    clear_workspace_root_caches()


def _git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".git").mkdir()
    return path.resolve()


def _cyt_setup(root: Path, text: str = "") -> None:
    cfg_dir = root / ".agents" / "cyt" / "config"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    if text:
        (cfg_dir / "config.yaml").write_text(text, encoding="utf-8")


# --- X1 primary selection ------------------------------------------------------


def test_primary_is_first_root_with_cyt_setup(tmp_path: Path) -> None:
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    repo_c = _git_repo(tmp_path / "c")
    _cyt_setup(repo_c)
    _cyt_setup(repo_b)
    payload = {"workspace_roots": [str(repo_a), str(repo_b), str(repo_c)]}
    assert workspace_roots_from_payload(payload) == [repo_b, repo_a, repo_c]
    assert workspace_root_from_payload(payload) == repo_b
    assert workspace_path_string(payload) == str(repo_b)


def test_primary_falls_back_to_first_root_without_setup(tmp_path: Path) -> None:
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    payload = {"workspace_roots": [str(repo_a)], "cwd": str(repo_b)}
    assert workspace_roots_from_payload(payload) == [repo_a, repo_b]


def test_primary_selection_never_promotes_cwd_root(tmp_path: Path) -> None:
    """``cwd`` follows the agent's ``cd``; promoting it would move the session primary."""
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    _cyt_setup(repo_b)
    payload = {"workspace_roots": [str(repo_a)], "cwd": str(repo_b)}
    assert workspace_roots_from_payload(payload) == [repo_a, repo_b]


def test_cwd_only_payload_uses_cwd_git_root(tmp_path: Path) -> None:
    repo_b = _git_repo(tmp_path / "b")
    (repo_b / "sub").mkdir()
    assert workspace_roots_from_payload({"cwd": str(repo_b / "sub")}) == [repo_b]


def test_pinned_primary_skips_setup_preference(tmp_path: Path) -> None:
    """Claude project dir / proxy launch header pin ``workspace_roots[0]`` as primary."""
    project = _git_repo(tmp_path / "project")
    other = _git_repo(tmp_path / "other")
    _cyt_setup(other)
    payload = {
        "workspace_roots": [str(project), str(other)],
        rules_file.PRIMARY_PINNED_KEY: True,
    }
    assert workspace_roots_from_payload(payload) == [project, other]
    unpinned = {"workspace_roots": [str(project), str(other)]}
    assert workspace_roots_from_payload(unpinned) == [other, project]


def test_candidate_cap_keeps_cwd(tmp_path: Path) -> None:
    roots = [_git_repo(tmp_path / f"r{index}") for index in range(20)]
    cwd_repo = _git_repo(tmp_path / "cwd")
    payload = {"workspace_roots": [str(root) for root in roots], "cwd": str(cwd_repo)}
    resolved = workspace_roots_from_payload(payload)
    assert len(resolved) == rules_file._MAX_WORKSPACE_CANDIDATES
    assert resolved[-1] == cwd_repo
    assert resolved[0] == roots[0]


# --- X2 Claude project dir -------------------------------------------------------


def _claude_env(monkeypatch: pytest.MonkeyPatch, project: Path | str) -> None:
    for key in ("CURSOR_VERSION", "CYT_LAUNCH_AGENT"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(project))


def test_claude_project_dir_becomes_primary_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt_client.cli import _apply_claude_project_dir

    project = _git_repo(tmp_path / "project")
    other = _git_repo(tmp_path / "other")
    _claude_env(monkeypatch, project)
    payload: dict[str, Any] = {"hook_event_name": "UserPromptSubmit", "cwd": str(other)}
    raw = json.dumps(payload).encode()
    out = _apply_claude_project_dir(raw, payload)
    assert payload["workspace_roots"] == [str(project)]
    assert json.loads(out)["workspace_roots"] == [str(project)]
    assert workspace_roots_from_payload(payload) == [project, other]


@pytest.mark.parametrize("case", ["cursor", "roots", "template", "relative", "missing"])
def test_claude_project_dir_not_applied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    case: str,
) -> None:
    from cyt_client.cli import _apply_claude_project_dir

    project = _git_repo(tmp_path / "project")
    _claude_env(monkeypatch, project)
    payload: dict[str, Any] = {"hook_event_name": "UserPromptSubmit", "cwd": str(project)}
    if case == "cursor":
        payload["cursor_version"] = "1.0"
    elif case == "roots":
        payload["workspace_roots"] = [str(tmp_path)]
    elif case == "template":
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "${CLAUDE_PROJECT_DIR}")
    elif case == "relative":
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", "project")
    else:
        monkeypatch.setenv("CLAUDE_PROJECT_DIR", str(tmp_path / "missing"))
    before = dict(payload)
    raw = json.dumps(payload).encode()
    assert _apply_claude_project_dir(raw, payload) is raw
    assert payload == before


def test_claude_main_forwards_project_dir_roots(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    project = _git_repo(tmp_path / "project")
    sub = project / "pkg"
    sub.mkdir()
    _claude_env(monkeypatch, project)
    payload = json.dumps(
        {"hook_event_name": "UserPromptSubmit", "session_id": "s", "cwd": str(sub)},
    ).encode()
    seen: list[bytes] = []

    def fake_run_hook(raw: bytes, parsed: dict | None, *, cursor_output: bool) -> None:
        seen.append(raw)

    with (
        patch("sys.stdin.buffer.read", return_value=payload),
        patch("cyt_client.cli._run_hook", side_effect=fake_run_hook),
    ):
        from cyt_client.cli import main

        main([])
    assert json.loads(seen[0])["workspace_roots"] == [str(project)]


# --- X3 rules placement ---------------------------------------------------------


def test_rules_workspace_uses_raw_workspace_root_entry(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    sub = repo / "frontend"
    sub.mkdir()
    payload = {"workspace_roots": [str(sub)], "cwd": str(repo)}
    assert workspace_root_from_payload(payload) == repo
    assert rules_workspace_from_payload(payload) == sub


def test_rules_workspace_prefers_first_raw_root_mapping_to_primary(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    (repo / "one").mkdir()
    (repo / "two").mkdir()
    payload = {"workspace_roots": [str(repo / "one"), str(repo / "two")]}
    assert rules_workspace_from_payload(payload) == repo / "one"


def test_rules_workspace_from_cwd_only_is_raw_cwd(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    sub = repo / "nested"
    sub.mkdir()
    assert rules_workspace_from_payload({"cwd": str(sub)}) == sub


def test_gitignore_entry_in_git_subfolder_is_nested(tmp_path: Path) -> None:
    repo = _git_repo(tmp_path / "repo")
    sub = repo / "frontend"
    sub.mkdir()
    ensure_gitignore_entry(sub)
    assert (sub / ".gitignore").read_text(encoding="utf-8") == ".cursor/rules/cyt-injection.mdc\n"
    assert not (repo / ".gitignore").exists()


def test_gitignore_entry_skips_folder_outside_git(tmp_path: Path) -> None:
    plain = tmp_path / "plain" / "sub"
    plain.mkdir(parents=True)
    ensure_gitignore_entry(plain)
    assert not (plain / ".gitignore").exists()


def test_cursor_session_start_writes_rules_in_opened_subfolder(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("CYT_CURSOR_RULES_FILE", "1")
    repo = _git_repo(tmp_path / "repo")
    sub = repo / "frontend"
    sub.mkdir()
    payload = json.dumps(
        {
            "hook_event_name": "sessionStart",
            "cursor_version": "1.0",
            "session_id": "cursor-sess",
            "workspace_roots": [str(sub)],
        },
    ).encode()
    with (
        patch("cyt_client.cli.repair_pairing"),
        patch("sys.stdin.buffer.read", return_value=payload),
    ):
        from cyt_client.cli import main

        main([])
    assert (sub / ".cursor" / "rules" / "cyt-injection.mdc").is_file()
    assert not (repo / ".cursor").exists()
    assert (sub / ".gitignore").read_text(encoding="utf-8") == ".cursor/rules/cyt-injection.mdc\n"


def test_transcript_reads_rules_from_raw_folder(tmp_path: Path) -> None:
    from cyt_client.transcript import _attach_cyt_rules_injection

    repo = _git_repo(tmp_path / "repo")
    sub = repo / "frontend"
    rules = sub / ".cursor" / "rules" / "cyt-injection.mdc"
    rules.parent.mkdir(parents=True)
    rules.write_text(
        "---\ndescription: x\nalwaysApply: true\n---\n\n<agent-skills>s</agent-skills>\n",
        encoding="utf-8",
    )
    data: dict[str, Any] = {"workspace_roots": [str(sub)]}
    assert _attach_cyt_rules_injection(data)
    assert "<agent-skills>" in data["cyt_rules_injection"]


# --- X4 permissions from secondary roots --------------------------------------------


def _isolate_disk_global(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        "cyt.permissions.runtime._load_global_config_for_permissions",
        lambda *a, **k: {},
    )


def test_secondary_root_tools_and_skills_deny_reach_effective_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.permissions.runtime import resolve_effective_permissions

    _isolate_disk_global(monkeypatch)
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    _cyt_setup(repo_b, "tools:\n  permissions:\n    deny: [secret-server]\n")
    (repo_b / ".agents" / "cyt" / "config" / "config.yaml").write_text(
        "tools:\n  permissions:\n    deny: [secret-server]\n    allow: [wide-server]\n"
        "skills:\n  permissions:\n    deny: [secret-skill]\n    allow: [wide-skill]\n"
        "agents:\n  cursor:\n    tools:\n      permissions:\n        deny: [agent-server]\n",
        encoding="utf-8",
    )
    _cyt_setup(repo_a, "tools:\n  enabled: true\n")
    payload = {"workspace_roots": [str(repo_a), str(repo_b)]}
    base: dict[str, Any] = {"tools": {"permissions": {"deny": [], "allow": []}}}
    config, primary = apply_hook_workspace(payload, "cursor", base_config=base)
    assert primary == repo_a
    effective = resolve_effective_permissions(agent="cursor", config=config)
    assert "secret-server" in effective.mcp.deny
    assert "agent-server" in effective.mcp.deny
    assert "secret-skill" in effective.skills.deny
    assert "wide-server" not in effective.mcp.allow
    assert "wide-skill" not in effective.skills.allow


def test_secondary_root_tools_only_deny_reaches_effective_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.permissions.runtime import resolve_effective_permissions

    _isolate_disk_global(monkeypatch)
    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    _cyt_setup(repo_a, "tools:\n  enabled: true\n")
    _cyt_setup(repo_b, "tools:\n  permissions:\n    deny: [secret-server/tool]\n")
    payload = {"workspace_roots": [str(repo_a), str(repo_b)]}
    base: dict[str, Any] = {"tools": {"permissions": {"deny": [], "allow": []}}}
    config, _primary = apply_hook_workspace(payload, "cursor", base_config=base)
    effective = resolve_effective_permissions(agent="cursor", config=config)
    assert effective.mcp.deny == ("secret-server/tool",)


def test_tools_only_deny_in_merged_config_is_detected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.permissions.runtime import (
        _config_has_permissions_overlay,
        resolve_effective_permissions,
    )

    _isolate_disk_global(monkeypatch)
    assert not _config_has_permissions_overlay({"tools": {"permissions": {"deny": []}}})
    config = {"tools": {"permissions": {"deny": ["srv"]}}}
    assert _config_has_permissions_overlay(config)
    assert _config_has_permissions_overlay(
        {"agents": {"claude": {"mcp": {"permissions": {"deny": ["x"]}}}}},
    )
    effective = resolve_effective_permissions(agent="cursor", config=config)
    assert effective.mcp.deny == ("srv",)


def test_disk_global_deny_still_applies_with_overlay_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.permissions.runtime import resolve_effective_permissions

    monkeypatch.setattr(
        "cyt.permissions.runtime._load_global_config_for_permissions",
        lambda *a, **k: {"tools": {"permissions": {"deny": ["fresh-disk"]}}},
    )
    config = {"tools": {"permissions": {"deny": ["snapshot"]}}}
    effective = resolve_effective_permissions(agent="cursor", config=config)
    assert effective.mcp.deny == ("snapshot", "fresh-disk")


def test_merge_multi_root_allow_comes_from_primary_or_global_only() -> None:
    global_cfg = {"skills": {"permissions": {"allow": ["g"]}}}
    secondary = {
        "skills": {"permissions": {"allow": ["s"]}},
        "tools": {"permissions": {"allow": ["s-tool"], "deny": ["s-deny"]}},
    }
    merged = merge_multi_root_config(global_cfg, [{}, secondary])
    assert merged["skills"]["permissions"]["allow"] == ["g"]
    assert "allow" not in merged["tools"]["permissions"]
    assert merged["tools"]["permissions"]["deny"] == ["s-deny"]
    primary = {"skills": {"permissions": {"allow": ["p"]}}}
    merged = merge_multi_root_config(global_cfg, [primary, secondary])
    assert merged["skills"]["permissions"]["allow"] == ["p"]


# --- X5 secondary roots are read-only ----------------------------------------------


def test_secondary_root_legacy_config_is_read_without_migration(tmp_path: Path) -> None:
    from cyt.hook.workspace_config import resolve_hook_request_config

    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    legacy_a = repo_a / ".cursor" / "cyt" / "config.yaml"
    legacy_b = repo_b / ".cursor" / "cyt" / "config.yaml"
    for legacy, value in ((legacy_a, "from-a"), (legacy_b, "from-b")):
        legacy.parent.mkdir(parents=True)
        legacy.write_text(f"skills:\n  permissions:\n    deny: [{value}]\n", encoding="utf-8")
    payload = {"workspace_roots": [str(repo_a), str(repo_b)]}
    config, primary = resolve_hook_request_config(payload, "cursor", base_config={})
    assert primary == repo_a
    assert config["skills"]["permissions"]["deny"] == ["from-a", "from-b"]
    # Primary migrated to the canonical path; the secondary is untouched.
    assert (repo_a / ".agents" / "cyt" / "config" / "config.yaml").is_file()
    assert legacy_b.is_file()
    assert not (repo_b / ".agents").exists()


# --- X6 caps -------------------------------------------------------------------------


def test_candidates_capped_at_sixteen(tmp_path: Path) -> None:
    repos = [_git_repo(tmp_path / f"r{index:02d}") for index in range(20)]
    payload = {"workspace_roots": [str(repo) for repo in repos]}
    assert workspace_roots_from_payload(payload) == repos[:16]


def test_candidates_normpath_before_dedupe(tmp_path: Path) -> None:
    plain = tmp_path / "plain"
    (plain / "x").mkdir(parents=True)
    payload = {"workspace_roots": [str(plain / "x" / ".."), str(plain)]}
    roots = workspace_roots_from_payload(payload)
    assert roots == [plain.resolve()]
    assert rules_workspace_from_payload(payload) == Path(os.path.normpath(plain / "x" / ".."))


@pytest.mark.skipif(os.name != "nt", reason="UNC paths are Windows-only")
@pytest.mark.parametrize("unc", [r"\\host\share\repo", r"\\?\C:\repo", "//host/share/repo"])
def test_unc_paths_are_never_probed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    unc: str,
) -> None:
    repo = _git_repo(tmp_path / "repo")
    probed: list[str] = []
    real = rules_file.is_valid_workspace_root

    def recording(path: Path) -> bool:
        probed.append(str(path))
        return real(path)

    monkeypatch.setattr(rules_file, "is_valid_workspace_root", recording)
    assert workspace_roots_from_payload({"workspace_roots": [unc, str(repo)]}) == [repo]
    assert not any(text.startswith(("\\\\", "//")) for text in probed)


# --- X7 caches ---------------------------------------------------------------------------


def test_canonical_workspace_root_is_cached_with_ttl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _git_repo(tmp_path / "repo")
    sub = repo / "sub"
    sub.mkdir()
    calls: list[Path] = []
    real_walk = rules_file._walk_canonical_workspace_root

    def counting(path: Path) -> Path:
        calls.append(path)
        return real_walk(path)

    monkeypatch.setattr(rules_file, "_walk_canonical_workspace_root", counting)
    now = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: now[0])
    assert canonical_workspace_root(sub) == repo
    assert canonical_workspace_root(sub) == repo
    assert len(calls) == 1
    now[0] += 31.0
    assert canonical_workspace_root(sub) == repo
    assert len(calls) == 2
    clear_workspace_root_caches()
    canonical_workspace_root(sub)
    assert len(calls) == 3


def test_canonical_cache_is_bounded(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setattr(rules_file, "_CANONICAL_CACHE_MAX_ENTRIES", 4)
    for index in range(10):
        canonical_workspace_root(tmp_path / f"d{index}")
    assert len(rules_file._canonical_cache) <= 4


def test_payload_roots_resolved_once_per_payload(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _git_repo(tmp_path / "repo")
    calls: list[int] = []
    real = rules_file._resolve_candidates

    def counting(candidates: list[Any], *, pinned: bool = False) -> object:
        calls.append(len(candidates))
        return real(candidates, pinned=pinned)

    monkeypatch.setattr(rules_file, "_resolve_candidates", counting)
    payload = {"cwd": str(repo)}
    workspace_root_from_payload(payload)
    workspace_path_string(payload)
    workspace_roots_from_payload(payload)
    rules_workspace_from_payload(payload)
    assert len(calls) == 1


# --- X8 catalog multi-root freshness ------------------------------------------------------


def test_workspace_scope_disk_tools_cover_every_root(monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.cyt_mcp import catalog as catalog_mod

    by_root = {
        "A": [{"name": "shared", "from": "A"}, {"name": "only_a"}],
        "B": [{"name": "shared", "from": "B"}, {"name": "only_b"}],
    }
    monkeypatch.setattr(
        catalog_mod,
        "_workspace_scope_disk_tools_for_root",
        lambda _agent, root: [dict(tool) for tool in by_root.get(root, [])],
    )
    key = catalog_mod._CytMcpCacheKey(agent="cursor", slug="s", workspace="A", roots=("A", "B"))
    tools = catalog_mod._workspace_scope_disk_tools(key)
    assert [tool["name"] for tool in tools] == ["shared", "only_a", "only_b"]
    assert tools[0]["from"] == "A"
    single = catalog_mod._CytMcpCacheKey(agent="cursor", slug="s", workspace="B")
    assert [tool["name"] for tool in catalog_mod._workspace_scope_disk_tools(single)] == [
        "shared",
        "only_b",
    ]


def test_configured_server_keys_union_over_roots(monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.cyt_mcp import catalog as catalog_mod

    seen: list[str | None] = []

    def fake_keys(*, agent: str, project_root: str | None) -> list[str]:
        seen.append(project_root)
        return {"A": ["srv_a"], "B": ["srv_b"]}.get(project_root or "", ["user_srv"])

    monkeypatch.setattr("cyt_mcp.config.load_known_mcp_server_keys", fake_keys)
    key = catalog_mod._CytMcpCacheKey(agent="cursor", slug="s", workspace="A", roots=("A", "B"))
    assert catalog_mod._configured_server_keys_for_hydration(key) == {"srv_a", "srv_b"}
    assert seen == ["A", "B"]
    seen.clear()
    user = catalog_mod._CytMcpCacheKey(agent="cursor", slug="s")
    assert catalog_mod._configured_server_keys_for_hydration(user) == {"user_srv"}
    assert seen == [None]


def test_drop_multi_root_states_for_pushed_workspace(tmp_path: Path) -> None:
    from cyt.cyt_mcp import catalog as catalog_mod

    repo_a = str(_git_repo(tmp_path / "a"))
    repo_b = str(_git_repo(tmp_path / "b"))
    repo_c = str(_git_repo(tmp_path / "c"))
    single_b = catalog_mod._CytMcpCacheKey(agent="cursor", slug="1", workspace=repo_b)
    multi_ab = catalog_mod._CytMcpCacheKey(
        agent="cursor",
        slug="2",
        workspace=repo_a,
        roots=(repo_a, repo_b),
    )
    multi_ac = catalog_mod._CytMcpCacheKey(
        agent="cursor",
        slug="3",
        workspace=repo_a,
        roots=(repo_a, repo_c),
    )
    other_agent = catalog_mod._CytMcpCacheKey(
        agent="claude",
        slug="4",
        workspace=repo_a,
        roots=(repo_a, repo_b),
    )
    keys = (single_b, multi_ab, multi_ac, other_agent)
    try:
        with catalog_mod._catalog_lock:
            for key in keys:
                catalog_mod._catalog_states[key] = catalog_mod._CytMcpCatalogState()
        assert catalog_mod.drop_multi_root_catalog_states_for_workspace("cursor", repo_b) == 1
        remaining = set(catalog_mod._catalog_states)
        assert multi_ab not in remaining
        assert {single_b, multi_ac, other_agent} <= remaining
    finally:
        with catalog_mod._catalog_lock:
            for key in keys:
                catalog_mod._catalog_states.pop(key, None)


def test_registration_hydration_drops_multi_root_states(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.cyt_mcp import catalog as catalog_mod
    from cyt.hook import catalog_registry

    repo = str(_git_repo(tmp_path / "a"))
    dropped: list[tuple[str, str]] = []

    def _record_drop(agent: str, ws: object) -> int:
        dropped.append((agent, str(ws)))
        return 0

    monkeypatch.setattr("cyt.config.uses_cyt_mcp_tool_catalog", lambda _cfg: True)
    monkeypatch.setattr(
        catalog_mod,
        "drop_multi_root_catalog_states_for_workspace",
        _record_drop,
    )
    monkeypatch.setattr(catalog_mod, "apply_fetched_catalog", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "cyt.tools.master_catalog.rebuild_master_catalog",
        lambda *_a, **_k: None,
    )
    monkeypatch.setattr(catalog_registry, "catalog_for_hook", lambda *_a, **_k: [])
    catalog_registry._hydrate_hook_caches_from_registration(
        [{"name": "t"}],
        agent="cursor",
        workspace_root=repo,
    )
    assert dropped == [("cursor", repo)]


def test_set_hook_workspace_roots_roundtrip_for_cache_key(tmp_path: Path) -> None:
    from cyt.cyt_mcp.catalog import _cache_key_for_config, _cache_key_roots

    repo_a = _git_repo(tmp_path / "a")
    repo_b = _git_repo(tmp_path / "b")
    multi = _cache_key_for_config(set_hook_workspace_in_config({}, repo_a, roots=[repo_a, repo_b]))
    single = _cache_key_for_config(set_hook_workspace_in_config({}, repo_a))
    assert _cache_key_roots(multi) == (str(repo_a), str(repo_b))
    assert _cache_key_roots(single) == (str(repo_a),)


# --- Round 3: proxy UNC bypass, pinned proxy primary, permissions cache ----------


@pytest.mark.skipif(os.name != "nt", reason="UNC paths are a Windows concern")
@pytest.mark.parametrize(
    "raw",
    ["%5C%5Chost%2Fshare", "%2F%2Fhost%2Fshare", "%5C%2Fhost%2Fshare", "%2F%5Chost%5Cshare"],
)
def test_proxy_header_rejects_unc_without_probing(raw: str) -> None:
    from cyt.proxy import workspace_headers

    with (
        patch.object(Path, "is_dir", side_effect=AssertionError("probed")),
        patch.object(
            workspace_headers,
            "is_user_profile_root",
            side_effect=AssertionError("probed"),
        ),
    ):
        assert workspace_headers._decode_dir(raw) is None


@pytest.mark.skipif(os.name != "nt", reason="UNC paths are a Windows concern")
def test_hook_roots_reject_normalized_unc(tmp_path: Path) -> None:
    with patch.object(Path, "is_dir", side_effect=AssertionError("probed")):
        assert workspace_roots_from_payload({"workspace_roots": [r"\/host/share"]}) == []


def test_proxy_header_primary_is_pinned(tmp_path: Path) -> None:
    from cyt.proxy import workspace_headers

    project = _git_repo(tmp_path / "project")
    added = _git_repo(tmp_path / "added")
    _cyt_setup(added)
    captured: dict[str, Any] = {}

    def _fake_apply(
        payload: dict[str, Any],
        agent: str,
        *,
        base_config: dict[str, Any],
    ) -> tuple[dict[str, Any], Path]:
        captured["roots"] = workspace_roots_from_payload(payload)
        return {}, captured["roots"][0]

    with patch("cyt.hook.workspace_config.apply_hook_workspace", _fake_apply):
        workspace_headers._resolve_uncached([project, added], "claude", {})
    assert captured["roots"] == [project, added]


def test_global_permissions_config_cached_until_file_changes(tmp_path: Path) -> None:
    from cyt.permissions import merge

    config_path = tmp_path / "config.yaml"
    config_path.write_text("tools:\n  permissions:\n    deny: [a]\n", encoding="utf-8")
    merge._global_permissions_cache.clear()
    with (
        patch("cyt.migrations.migrate.maybe_migrate_config_file") as migrate,
        patch.object(merge, "resolve_config_path", lambda path: config_path),
    ):
        first = merge._load_global_config_for_permissions(config_path)
        first["tools"]["permissions"]["deny"].append("mutated")
        second = merge._load_global_config_for_permissions(config_path)
        assert migrate.call_count == 1
        assert second["tools"]["permissions"]["deny"] == ["a"]
        config_path.write_text("tools:\n  permissions:\n    deny: [a, b]\n", encoding="utf-8")
        os.utime(config_path, ns=(1, 1))
        third = merge._load_global_config_for_permissions(config_path)
    assert third["tools"]["permissions"]["deny"] == ["a", "b"]
    merge._global_permissions_cache.clear()
