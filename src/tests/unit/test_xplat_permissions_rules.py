"""Cross-platform permission rule matching, editing, export and inventory tests."""

from __future__ import annotations

import argparse
import json
import logging
import sys
import types
from pathlib import Path

import pytest
import yaml

from cyt.permissions import match
from cyt.permissions.cli import run_permissions_export
from cyt.permissions.compile_claude import (
    compile_claude_permissions,
    compile_gateway_mcp_deny_entries,
)
from cyt.permissions.editor import disable_skill, enable_skill, parse_server_tool_arg
from cyt.permissions.inventory import mcp as inventory_mcp
from cyt.permissions.match import (
    catalog_tool_identity,
    is_catalog_tool_denied,
    skill_path_matches_rule,
    split_catalog_tool_name,
)
from cyt.permissions.runtime import filter_catalog_tool_dicts
from cyt.permissions.schema import EffectivePermissions, McpPermissions, SkillsPermissions

# --------------------------------------------------------------------------- F27


@pytest.mark.parametrize(
    "deny",
    [("brave_search/web",), ("brave_search/*",), ("brave_search",)],
)
def test_catalog_deny_matches_server_key_with_underscore(deny: tuple[str, ...]) -> None:
    assert is_catalog_tool_denied("brave_search_web", deny)
    assert is_catalog_tool_denied("brave_search_web", deny, server_keys=["brave_search"])


def test_catalog_tool_deny_for_underscore_server_keeps_sibling_tools() -> None:
    deny = ("brave_search/web",)
    assert not is_catalog_tool_denied("brave_search_news", deny)
    assert not is_catalog_tool_denied("brave_other", deny)
    assert not is_catalog_tool_denied("other_search_web", deny)


def test_catalog_deny_uses_longest_known_server_key() -> None:
    keys = ["brave", "brave_search"]
    # ``brave/*`` must not swallow the separate ``brave_search`` backend once keys are known.
    assert not is_catalog_tool_denied("brave_search_web", ("brave/*",), server_keys=keys)
    assert is_catalog_tool_denied("brave_lookup", ("brave/*",), server_keys=keys)
    assert is_catalog_tool_denied("brave_search_web", ("brave_search/web",), server_keys=keys)


def test_catalog_deny_single_underscore_alias_still_matches() -> None:
    assert is_catalog_tool_denied("hedl_batch", ("hedl/hedl_batch",))
    assert is_catalog_tool_denied("hedl_hedl_batch", ("hedl/hedl_batch",))


def test_filter_catalog_tool_dicts_drops_underscore_server_tool() -> None:
    tools = [{"name": "brave_search_web"}, {"name": "brave_search_news"}, {"name": "fs_read"}]
    kept = filter_catalog_tool_dicts(tools, ("brave_search/web",))
    assert [tool["name"] for tool in kept] == ["brave_search_news", "fs_read"]


def test_split_catalog_tool_name_prefers_known_server_keys() -> None:
    assert split_catalog_tool_name("brave_search_web") == ("brave", "search_web")
    assert split_catalog_tool_name("brave_search_web", ["brave_search", "brave"]) == (
        "brave_search",
        "web",
    )
    # Unknown keys fall back to the first underscore.
    assert split_catalog_tool_name("brave_search_web", ["other"]) == ("brave", "search_web")


def test_catalog_tool_identity_prefers_explicit_fields() -> None:
    record = {"name": "brave_search_web", "server_key": "brave_search", "tool_name": "web"}
    assert catalog_tool_identity(record) == ("brave_search", "web")
    assert catalog_tool_identity({"name": "brave_search_web"}) == ("brave", "search_web")
    assert catalog_tool_identity({"name": "brave_search_web"}, ["brave_search"]) == (
        "brave_search",
        "web",
    )


def test_parse_server_tool_arg_keeps_underscore_server_from_mcp_id() -> None:
    assert parse_server_tool_arg("mcp__brave_search__web") == ("brave_search", "web")
    assert parse_server_tool_arg("mcp__hedl__hedl_batch") == ("hedl", "hedl_batch")


def test_parse_server_tool_arg_resolves_gateway_and_catalog_names(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        "cyt.permissions.editor._known_mcp_server_keys",
        lambda _agent: ["brave_search", "brave"],
    )
    assert parse_server_tool_arg("brave_search_web") == ("brave_search", "web")
    assert parse_server_tool_arg("mcp__cyt-mcp__brave_search_web") == ("brave_search", "web")
    assert parse_server_tool_arg("mcp__cyt-mcp-ws__brave_lookup") == ("brave", "lookup")


def test_parse_server_tool_arg_without_known_keys_splits_first_underscore(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("cyt.permissions.editor._known_mcp_server_keys", lambda _agent: [])
    assert parse_server_tool_arg("hedl_batch") == ("hedl", "batch")
    assert parse_server_tool_arg("hedl_hedl_batch") == ("hedl", "hedl_batch")


def _patch_inventory_policy(
    monkeypatch: pytest.MonkeyPatch,
    *,
    deny: tuple[str, ...],
    servers: list[str],
) -> None:
    effective = EffectivePermissions(
        mcp=McpPermissions(deny=deny, allow=()),
        skills=SkillsPermissions(deny=(), allow=()),
    )
    monkeypatch.setattr(inventory_mcp, "effective_permissions", lambda **_kwargs: effective)
    monkeypatch.setattr(inventory_mcp, "load_mcp_server_names", lambda **_kwargs: servers)


def test_inventory_lists_tools_of_underscore_server(monkeypatch: pytest.MonkeyPatch) -> None:
    _patch_inventory_policy(
        monkeypatch,
        deny=("brave_search/web",),
        servers=["brave", "brave_search"],
    )
    catalog = [
        {"name": "brave_search_web"},
        {"name": "brave_search_news"},
        {"name": "brave_lookup"},
    ]
    enabled, disabled = inventory_mcp.list_mcp_tools_for_server(
        "brave_search",
        agent="cursor",
        catalog_tools=catalog,
    )
    assert [item.tool for item in enabled] == ["news"]
    assert [(item.tool, item.catalog_name) for item in disabled] == [("web", "brave_search_web")]

    enabled, disabled = inventory_mcp.list_mcp_tools_for_server(
        "brave",
        agent="cursor",
        catalog_tools=catalog,
    )
    assert [item.tool for item in enabled] == ["lookup"]
    assert disabled == []


# --------------------------------------------------------------------------- F93


def test_fetch_catalog_tools_sync_logs_backend_failure(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    async def _boom(**_kwargs: object) -> list[dict[str, object]]:
        raise OSError(32, "The process cannot access the file because it is being used")

    monkeypatch.setattr(inventory_mcp, "_fetch_catalog_tools", _boom)
    with caplog.at_level(logging.WARNING, logger=inventory_mcp.__name__):
        result = inventory_mcp.fetch_catalog_tools_sync(agent="cursor", scope="user")

    assert result == []
    records = [record for record in caplog.records if record.name == inventory_mcp.__name__]
    assert len(records) == 1
    assert "MCP catalog fetch failed" in records[0].getMessage()
    assert "agent=cursor" in records[0].getMessage()
    exc_info = records[0].exc_info
    # LogRecord.exc_info is a sys.exc_info() tuple, or None/False when no exception was logged.
    assert isinstance(exc_info, tuple)
    assert isinstance(exc_info[1], OSError)


# --------------------------------------------------------------------------- F197


def _skill_deny_list(config_path: Path) -> list[str]:
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    return list(raw["agents"]["cursor"]["skills"]["permissions"]["deny"])


def test_enable_skill_removes_name_rule_in_any_case(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("agents: {}\n", encoding="utf-8")

    def _disable(name: str) -> None:
        disable_skill(
            name,
            scope="user",
            agent_target="cursor",
            agent="cursor",
            global_config_path=config_path,
        )

    _disable("foo")
    _disable("Foo")
    assert _skill_deny_list(config_path) == ["foo"]

    enable_skill(
        "FOO",
        scope="user",
        agent_target="cursor",
        agent="cursor",
        global_config_path=config_path,
    )
    assert _skill_deny_list(config_path) == []


def test_enable_skill_by_name_keeps_path_rules(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text(
        yaml.safe_dump(
            {
                "agents": {
                    "cursor": {
                        "skills": {"permissions": {"deny": ["Foo", "path:skills/foo/"]}},
                    },
                },
            },
        ),
        encoding="utf-8",
    )
    enable_skill(
        "foo",
        scope="user",
        agent_target="cursor",
        agent="cursor",
        global_config_path=config_path,
    )
    assert _skill_deny_list(config_path) == ["path:skills/foo/"]


# --------------------------------------------------------------------------- F196


@pytest.mark.parametrize(
    ("platform", "expected"),
    [("win32", True), ("darwin", True), ("linux", False)],
)
def test_case_insensitive_paths_follows_platform(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    expected: bool,
) -> None:
    monkeypatch.setattr(match, "sys", types.SimpleNamespace(platform=platform))
    assert match._case_insensitive_paths() is expected


@pytest.mark.parametrize("rule", ["skills/Foo/", "skills\\Foo\\", "./Skills/FOO"])
def test_relative_skill_path_rule_ignores_case_on_case_insensitive_platforms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rule: str,
) -> None:
    skill = tmp_path / "skills" / "foo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# foo\n", encoding="utf-8")

    monkeypatch.setattr(match, "_case_insensitive_paths", lambda: True)
    assert skill_path_matches_rule(skill, rule, base=None)
    assert match.is_skill_path_denied(skill, [f"path:{rule}"], base=None)


def test_relative_skill_path_rule_stays_case_sensitive_on_posix(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    skill = tmp_path / "skills" / "foo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# foo\n", encoding="utf-8")

    monkeypatch.setattr(match, "_case_insensitive_paths", lambda: False)
    assert (
        match._find_matching_rule_segment_index(("a", "skills", "foo"), ("skills", "Foo")) is None
    )
    assert match._find_matching_rule_segment_index(("a", "skills", "foo"), ("skills", "foo")) == 1
    if sys.platform not in ("win32", "darwin"):
        assert not skill_path_matches_rule(skill, "skills/Foo/", base=None)
    assert skill_path_matches_rule(skill, "skills/foo/", base=None)


def test_absolute_rule_differing_only_by_case_matches_when_case_insensitive(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Neither path exists, so the decision is the casefolded comparison alone.
    skill = tmp_path / "missing" / "skills" / "foo"
    rule = tmp_path / "missing" / "Skills" / "FOO"
    other = tmp_path / "missing" / "skills" / "bar"

    monkeypatch.setattr(match, "_case_insensitive_paths", lambda: True)
    assert match._is_same_or_inside_ignoring_case(skill, rule)
    assert match._is_same_or_inside_ignoring_case(skill / "nested", rule)
    assert not match._is_same_or_inside_ignoring_case(other, rule)
    assert not match._is_same_or_inside_ignoring_case(skill, Path("Skills/FOO"))

    monkeypatch.setattr(match, "_case_insensitive_paths", lambda: False)
    assert not match._is_same_or_inside_ignoring_case(skill, rule)


@pytest.mark.skipif(sys.platform != "linux", reason="needs a case-sensitive filesystem")
def test_absolute_rule_case_match_defers_to_filesystem_identity(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lower = tmp_path / "skills" / "foo"
    upper = tmp_path / "skills" / "Foo"
    lower.mkdir(parents=True)
    upper.mkdir(parents=True)
    # A case-sensitive volume on macOS: two real directories must not be confused.
    monkeypatch.setattr(match, "_case_insensitive_paths", lambda: True)
    assert not match._is_same_or_inside_ignoring_case(lower, upper)


@pytest.mark.skipif(sys.platform == "linux", reason="needs a case-insensitive filesystem")
def test_absolute_mixed_case_rule_matches_on_case_insensitive_filesystem(tmp_path: Path) -> None:
    skill = tmp_path / "skills" / "foo" / "SKILL.md"
    skill.parent.mkdir(parents=True)
    skill.write_text("# foo\n", encoding="utf-8")
    probe = tmp_path / "SKILLS"
    if not probe.exists():
        pytest.skip("temporary directory is on a case-sensitive volume")
    rule = f"{tmp_path.as_posix()}/SKILLS/Foo/"
    assert skill_path_matches_rule(skill, rule)
    assert match.is_skill_permission_denied(
        skill_name="unrelated",
        skill_path=skill,
        deny_entries=[f"path:{rule}"],
    )
    assert match._paths_equivalent_for_permission(skill.parent, tmp_path / "SKILLS" / "Foo")


# --------------------------------------------------------------------------- F108


def _export_args(output: Path) -> argparse.Namespace:
    return argparse.Namespace(
        scope="effective",
        agent="cursor",
        json=False,
        config=None,
        workspace=None,
        format="claude",
        output=output,
    )


def _patch_export_policy(monkeypatch: pytest.MonkeyPatch, deny: tuple[str, ...]) -> None:
    effective = EffectivePermissions(
        mcp=McpPermissions(deny=deny, allow=()),
        skills=SkillsPermissions(deny=("noisy-skill",), allow=()),
    )
    monkeypatch.setattr("cyt.permissions.merge.effective_permissions", lambda **_kwargs: effective)


def test_compile_gateway_forms_cover_tools_proxied_through_cyt_mcp() -> None:
    tool_forms = compile_gateway_mcp_deny_entries("fff/find_files")
    assert "mcp__cyt-mcp__fff_find_files" in tool_forms
    assert "mcp__cyt-mcp-usr__fff_find_files" in tool_forms
    assert "mcp__cyt-mcp-ws__fff_find_files" in tool_forms
    assert "mcp__cyt-mcp__ctx_*" in compile_gateway_mcp_deny_entries("ctx/*")
    assert "mcp__cyt-mcp__jcodemunch_*" in compile_gateway_mcp_deny_entries("jcodemunch")
    assert compile_gateway_mcp_deny_entries("   ") == []

    effective = EffectivePermissions(
        mcp=McpPermissions(deny=("fff/find_files",), allow=("fff/grep",)),
        skills=SkillsPermissions(deny=(), allow=()),
    )
    compiled = compile_claude_permissions(effective)
    assert compiled["deny"][0] == "mcp__fff__find_files"
    assert "mcp__cyt-mcp__fff_find_files" in compiled["deny"]
    # Allow rules are not widened to the gateway.
    assert compiled["allow"] == ["mcp__fff__grep"]


def test_export_merges_into_existing_claude_permissions(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_export_policy(monkeypatch, ("fff/find_files",))
    output = tmp_path / "claude" / "settings.json"
    output.parent.mkdir()
    output.write_text(
        json.dumps(
            {
                "model": "opus",
                "hooks": {"PreToolUse": []},
                "permissions": {
                    "deny": ["Bash(rm:*)", "mcp__fff__find_files"],
                    "ask": ["Bash(git push:*)"],
                    "allow": ["Read(./docs/**)"],
                    "defaultMode": "acceptEdits",
                    "additionalDirectories": ["../shared"],
                },
            },
        ),
        encoding="utf-8",
    )

    run_permissions_export(_export_args(output))
    first = output.read_text(encoding="utf-8")
    payload = json.loads(first)

    assert payload["model"] == "opus"
    assert payload["hooks"] == {"PreToolUse": []}
    permissions = payload["permissions"]
    assert permissions["deny"][:2] == ["Bash(rm:*)", "mcp__fff__find_files"]
    assert permissions["deny"].count("mcp__fff__find_files") == 1
    assert "mcp__cyt-mcp__fff_find_files" in permissions["deny"]
    assert "Skill(noisy-skill)" in permissions["deny"]
    assert permissions["ask"] == ["Bash(git push:*)"]
    assert permissions["allow"] == ["Read(./docs/**)"]
    assert permissions["defaultMode"] == "acceptEdits"
    assert permissions["additionalDirectories"] == ["../shared"]

    # A second export adds nothing and leaves no temp file behind.
    run_permissions_export(_export_args(output))
    assert output.read_text(encoding="utf-8") == first
    assert [path.name for path in output.parent.iterdir()] == ["settings.json"]


def test_export_creates_missing_settings_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_export_policy(monkeypatch, ("ctx/*",))
    output = tmp_path / "nested" / "settings.json"
    run_permissions_export(_export_args(output))
    raw = output.read_bytes()
    assert b"\r\n" not in raw
    permissions = json.loads(raw)["permissions"]
    assert permissions["deny"][0] == "mcp__ctx__*"
    assert permissions["allow"] == []


def test_export_reads_settings_saved_with_utf8_bom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_export_policy(monkeypatch, ("ctx/*",))
    output = tmp_path / "settings.json"
    output.write_bytes(b"\xef\xbb\xbf" + b'{"env": {"A": "1"}}')
    run_permissions_export(_export_args(output))
    payload = json.loads(output.read_text(encoding="utf-8"))
    assert payload["env"] == {"A": "1"}
    assert "mcp__ctx__*" in payload["permissions"]["deny"]


@pytest.mark.parametrize(
    "content",
    [
        '{"hooks": {"PreToolUse": []}, "permissions": {"deny": ["Bash(rm:*)"]},}',
        "[1, 2, 3]",
        '{"permissions": ["not", "an", "object"]}',
        '{"permissions": {"deny": "Bash(rm:*)"}}',
    ],
)
def test_export_refuses_to_overwrite_unusable_settings(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    content: str,
) -> None:
    _patch_export_policy(monkeypatch, ("fff/find_files",))
    output = tmp_path / "claude" / "settings.json"
    output.parent.mkdir()
    output.write_text(content, encoding="utf-8")

    with pytest.raises(SystemExit) as exc_info:
        run_permissions_export(_export_args(output))

    assert "Refusing to overwrite" in str(exc_info.value)
    assert output.read_text(encoding="utf-8") == content
    assert [path.name for path in output.parent.iterdir()] == ["settings.json"]


def test_parse_server_tool_arg_resolves_gateway_meta_tool() -> None:
    from cyt.permissions.editor import parse_server_tool_arg

    assert parse_server_tool_arg("mcp__cyt-mcp__get-tool-definitions") == (
        "cyt-mcp",
        "get-tool-definitions",
    )
    assert parse_server_tool_arg("mcp__brave_search__web") == ("brave_search", "web")
