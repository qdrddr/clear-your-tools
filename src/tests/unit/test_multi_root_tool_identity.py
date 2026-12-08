"""Multi-root: per-root cyt-mcp-ws tool identity, rendering, namespaces and call roots."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from cyt.cyt_mcp import catalog as catalog_mod
from cyt.injection.session_log_build import build_tool_catalog_log_entry
from cyt.tools.source_inject import format_cyt_mcp_source_section
from cyt_client import tool_gate
from cyt_client.rules_file import clear_workspace_root_caches
from cyt_client.tool_root import is_cyt_mcp_namespace, root_for_tool_call


def _tool(name: str, *, scope: str = "workspace", roots: list[str] | None = None) -> dict:
    tool: dict[str, Any] = {
        "name": name,
        "description": f"Tool {name}",
        "input_schema": {"type": "object", "properties": {"q": {"type": "string"}}},
        "cyt_injection_tier": "t3",
        "cyt_catalog_scope": scope,
        "server_key": name.split("_", 1)[0],
        "tool_name": name.split("_", 1)[-1],
    }
    if roots is not None:
        tool["cyt_workspace_roots"] = roots
    return tool


# --- catalog union ---------------------------------------------------------------


def _patch_registry(
    monkeypatch: pytest.MonkeyPatch,
    roots: list[Path],
    per_root: dict[str, list[dict]],
) -> None:
    import cyt.hook.catalog_registry as registry

    monkeypatch.setattr(catalog_mod, "tools_hook_cyt_mcp_agent", lambda _cfg: "cursor")
    monkeypatch.setattr(catalog_mod, "hook_workspace_roots_from_config", lambda _cfg: roots)
    monkeypatch.setattr(catalog_mod, "hook_workspace_from_config", lambda _cfg: roots[0])
    monkeypatch.setattr(
        registry,
        "catalog_for_hook",
        lambda _agent, root, allow_stale=True: [dict(t) for t in per_root[str(root)]],
    )


def test_union_stamps_owning_roots_primary_first(monkeypatch: pytest.MonkeyPatch) -> None:
    a, b = Path("/ws/a"), Path("/ws/b")
    _patch_registry(
        monkeypatch,
        [a, b],
        {
            str(a): [_tool("gitnexus_query"), _tool("fs_read", scope="user")],
            str(b): [_tool("gitnexus_query"), _tool("tra_only"), _tool("fs_read", scope="user")],
        },
    )
    tools = catalog_mod._registry_tools_for_all_roots({})
    by_name = {t["name"]: t for t in tools}
    assert len(tools) == 3
    assert by_name["gitnexus_query"]["cyt_workspace_roots"] == [str(a), str(b)]
    assert by_name["tra_only"]["cyt_workspace_roots"] == [str(b)]
    assert "cyt_workspace_roots" not in by_name["fs_read"]


def test_single_root_union_has_no_owner_field(monkeypatch: pytest.MonkeyPatch) -> None:
    a = Path("/ws/a")
    _patch_registry(monkeypatch, [a], {str(a): [_tool("gitnexus_query")]})
    tools = catalog_mod._registry_tools_for_all_roots({})
    assert "cyt_workspace_roots" not in tools[0]


def test_normalize_tool_keeps_owner_roots() -> None:
    normalized = catalog_mod._normalize_tool(_tool("gitnexus_query", roots=["/ws/a"]))
    assert normalized is not None
    assert normalized["cyt_workspace_roots"] == ["/ws/a"]
    assert "cyt_workspace_roots" not in (catalog_mod._normalize_tool(_tool("x_y")) or {})


def test_session_catalog_record_carries_owner_roots() -> None:
    entry = build_tool_catalog_log_entry("cyt_mcp", [_tool("gitnexus_query", roots=["/ws/b"])])
    assert entry["tools"][0]["cyt_workspace_roots"] == ["/ws/b"]
    plain = build_tool_catalog_log_entry("cyt_mcp", [_tool("gitnexus_query")])
    assert "cyt_workspace_roots" not in plain["tools"][0]


# --- rendering -------------------------------------------------------------------


def test_single_root_rendering_unchanged() -> None:
    section = format_cyt_mcp_source_section([_tool("gitnexus_query")])
    assert "<cyt-mcp-ws>\n" in section
    assert "root=" not in section
    assert "own cyt-mcp-ws server" not in section


def test_multi_root_rendering_groups_by_root_set() -> None:
    tools = [
        _tool("shared_query", roots=["/ws/a", "/ws/b"]),
        _tool("a_only", roots=["/ws/a"]),
        _tool("b_only", roots=["/ws/b"]),
        _tool("fs_read", scope="user"),
    ]
    section = format_cyt_mcp_source_section(tools)
    assert "<cyt-mcp-ws roots='/ws/a;/ws/b'>" in section
    assert "<cyt-mcp-ws root='/ws/a'>" in section
    assert "<cyt-mcp-ws root='/ws/b'>" in section
    assert "<cyt-mcp-usr>" in section
    assert "own cyt-mcp-ws server" in section
    b_block = section.split("<cyt-mcp-ws root='/ws/b'>", 1)[1].split("</cyt-mcp-ws>", 1)[0]
    assert "b_only" in b_block
    assert "a_only" not in b_block


def test_multi_root_note_not_repeated_when_pre_exposed() -> None:
    tools = [_tool("a_only", roots=["/ws/a"])]
    prior = format_cyt_mcp_source_section(tools)
    again = format_cyt_mcp_source_section(tools, session_text=prior)
    assert "own cyt-mcp-ws server" not in again


# --- namespaces ------------------------------------------------------------------


@pytest.mark.parametrize(
    "namespace",
    [
        "cyt-mcp",
        "cyt-mcp-ws",
        "cyt-mcp-usr",
        "user-cyt-mcp",
        "user_cyt_mcp",
        "user-cyt-mcp-usr",
        "project-0-clear-your-tools-cyt-mcp-ws",
        "project-12-tra-cyt-mcp-ws",
        "PROJECT-1-Tra-CYT-MCP-WS",
    ],
)
def test_cyt_mcp_namespace_accepted(namespace: str) -> None:
    assert is_cyt_mcp_namespace(namespace)


@pytest.mark.parametrize(
    "namespace",
    ["", "cyt", "gitnexus", "project-0-tra-gitnexus", "project-x-tra-cyt-mcp-ws"],
)
def test_other_namespaces_rejected(namespace: str) -> None:
    assert not is_cyt_mcp_namespace(namespace)


def test_dynamic_call_through_project_namespace_is_extracted() -> None:
    payload = {
        "hook_event_name": "preToolUse",
        "tool_name": "CallDynamicTool",
        "tool_input": {
            "namespace": "project-1-tra-cyt-mcp-ws",
            "toolName": "gitnexus_query",
            "arguments": {"q": "x"},
        },
    }
    assert tool_gate._extract_tool_call(payload) == ("gitnexus_query", {"q": "x"})


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("project-1-tra-cyt-mcp-ws-gitnexus_query", "gitnexus_query"),
        ("user-cyt-mcp-codebase-memory_search_graph", "codebase-memory_search_graph"),
        ("user-cyt-mcp-usr-fs_read", "fs_read"),
        ("gitnexus_query", "gitnexus_query"),
    ],
)
def test_prefixed_tool_names_are_stripped(raw: str, expected: str) -> None:
    assert tool_gate.normalize_mcp_tool_name(raw, agent="cursor") == expected


# --- per-call root ---------------------------------------------------------------


@pytest.fixture
def two_roots(tmp_path: Path) -> Iterator[tuple[Path, Path]]:
    clear_workspace_root_caches()
    a = tmp_path / "clear-your-tools"
    b = tmp_path / "tra"
    for root in (a, b):
        (root / ".git").mkdir(parents=True)
        (root / "src").mkdir()
    yield a, b
    clear_workspace_root_caches()


def _payload(a: Path, b: Path, **extra: object) -> dict[str, Any]:
    return {"workspace_roots": [str(a), str(b)], "cwd": str(a), **extra}


def _same(left: Path, right: Path) -> bool:
    return left.resolve() == right.resolve()


def test_root_from_project_namespace(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    call = root_for_tool_call(
        _payload(a, b),
        tool_name="CallDynamicTool",
        args={"namespace": "project-1-tra-cyt-mcp-ws", "toolName": "x"},
    )
    assert call is not None
    assert call.source == "mcp_namespace"
    assert _same(call.root, b)


def test_namespace_index_mismatch_falls_back_to_folder(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    call = root_for_tool_call(
        _payload(a, b),
        tool_name="CallDynamicTool",
        args={"namespace": "project-0-tra-cyt-mcp-ws"},
    )
    assert call is not None
    assert _same(call.root, b)


def test_unknown_namespace_folder_falls_back_to_primary(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    call = root_for_tool_call(
        _payload(a, b),
        tool_name="CallDynamicTool",
        args={"namespace": "project-5-other-cyt-mcp-ws"},
    )
    assert call is not None
    assert call.source == "primary"
    assert _same(call.root, a)


def test_root_from_file_path(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    call = root_for_tool_call(
        _payload(a, b),
        tool_name="Read",
        args={"file_path": str(b / "src" / "main.py")},
    )
    assert call is not None
    assert call.source == "file_path"
    assert _same(call.root, b)


def test_root_from_shell_cwd(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    call = root_for_tool_call(
        _payload(a, b),
        tool_name="Shell",
        args={"command": "ls", "working_directory": str(b / "src")},
    )
    assert call is not None
    assert call.source == "shell_cwd"
    assert _same(call.root, b)


def test_single_root_is_always_primary(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    call = root_for_tool_call(
        {"workspace_roots": [str(a)], "cwd": str(a)},
        tool_name="Read",
        args={"file_path": str(b / "x.py")},
    )
    assert call is not None
    assert call.source == "primary"
    assert _same(call.root, a)


# --- gate ------------------------------------------------------------------------


def _catalogs(owner: Path) -> dict[str, dict[str, Any]]:
    return {
        "tool_catalog:cyt_mcp": {
            "tools": [_tool("gitnexus_query", roots=[str(owner)])],
        },
    }


def _dynamic_payload(a: Path, b: Path, namespace: str) -> dict[str, Any]:
    return _payload(
        a,
        b,
        hook_event_name="preToolUse",
        tool_name="CallDynamicTool",
        tool_input={"namespace": namespace, "toolName": "gitnexus_query", "arguments": {}},
    )


def test_gate_denies_tool_called_through_other_root(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    payload = _dynamic_payload(a, b, "project-1-tra-cyt-mcp-ws")
    denied = tool_gate._deny_tool_from_other_root(payload, _catalogs(a), "gitnexus_query")
    assert denied is not None
    assert not denied.allowed
    assert str(a) in denied.reason


def test_gate_allows_tool_from_owning_root(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    payload = _dynamic_payload(a, b, "project-0-clear-your-tools-cyt-mcp-ws")
    owner = root_for_tool_call(payload, tool_name="CallDynamicTool", args=payload["tool_input"])
    assert owner is not None
    catalogs = _catalogs(owner.root)
    assert tool_gate._deny_tool_from_other_root(payload, catalogs, "gitnexus_query") is None


def test_gate_ignores_calls_without_root_namespace(two_roots: tuple[Path, Path]) -> None:
    a, b = two_roots
    payload = _dynamic_payload(a, b, "cyt-mcp-ws")
    assert tool_gate._deny_tool_from_other_root(payload, _catalogs(a), "gitnexus_query") is None
