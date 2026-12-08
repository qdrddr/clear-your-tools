"""Per-source hook tool injection sections inside one ``<agent-tools>`` block."""

from __future__ import annotations

from typing import Any

from cyt.injection.header_pre_exposed import (
    agent_tools_intro_pre_exposed,
    cyt_mcp_note_pre_exposed,
    tool_tier_legend_pre_exposed,
)
from cyt.injection.tier_legend import TOOL_TIER_LEGEND
from cyt.tools.inject import (
    _AGENT_TOOLS_DESCRIPTION_BASE,
    _EXECUTOR_WORKSPACE_NOTE,
    _agent_tools_open_tag,
    _format_workspace_roots_block,
    _xml_single_quoted_attr,
    format_tools_grouped_by_tier,
)
from cyt.tools.mcpc_inject import (
    _MCPC_WORKSPACE_NOTE,
    _format_mcpc_section,
    _format_server_block,
    _group_tools_by_session,
    compute_mcpc_pre_exposure_flags,
)

_CLOUDFLARE_WORKSPACE_NOTE = (
    "Listed below are pre-filtered upstream MCP tools and their relevant definitions, previously retrieved via `portal_list_servers`. "
    "Use this information to skip any additional `portal_list_servers` call and jump to using the listed tools directly or with code_mode. "
    "Do not use `portal_list_servers` unless one of the following is true:\n"
    "1. The task explicitly requires the full list of **all available** MCP servers.\n"
    "2. The task requires tool definitions not included in the pre-filtered tool definitions listed below.\n"
)

_CYT_MCP_WORKSPACE_NOTE = (
    "Listed below are the pre-filtered tool definitions and relevant optional properties for this request. "
    "Use the listed definitions directly. Do not guess or invent argument property names — use only keys "
    "that appear in each tool's input_schema or in its <examples> block. "
    "When a tool's input_schema is omitted (tier t1) or lacks the properties you need, call "
    "`get-tool-definitions(tool-name)` for the full backend input_schema before invoking the tool. "
    "Do not use `get-tool-definitions` when the listed input_schema and examples already contain "
    "the properties you need. Also call it when:\n"
    "1. The task requires a tool that is not included in the pre-filtered definitions below.\n"
    "2. The task requires optional properties or complete tool definitions that were omitted by the pruning pipeline.\n"
)


def _normalize_tool_scope(tool: dict[str, Any]) -> str:
    raw = tool.get("cyt_catalog_scope")
    if isinstance(raw, str) and raw.strip().lower() == "workspace":
        return "workspace"
    return "user"


def _partition_cyt_mcp_tools_by_scope(
    tools: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    workspace_tools = [tool for tool in tools if _normalize_tool_scope(tool) == "workspace"]
    ws_names = {
        str(tool.get("name") or "") for tool in workspace_tools if str(tool.get("name") or "")
    }
    user_tools = [
        tool
        for tool in tools
        if _normalize_tool_scope(tool) != "workspace"
        and str(tool.get("name") or "") not in ws_names
    ]
    return workspace_tools, user_tools


def _format_scope_tool_block(
    tag: str,
    tools: list[dict[str, Any]],
    *,
    include_tool_description: bool = True,
) -> str:
    if not tools:
        return ""
    body = format_tools_grouped_by_tier(
        tools,
        include_tool_description=include_tool_description,
    )
    if not body.strip():
        return ""
    return f"<{tag}>\n{body}\n</{tag}>"


_CYT_MCP_WS_ROOTS_KEY = "cyt_workspace_roots"
_CYT_MCP_WS_MULTI_ROOT_NOTE = (
    "Each workspace root runs its own cyt-mcp-ws server. Call a tool listed in a "
    "<cyt-mcp-ws root='...'> block through the cyt-mcp-ws server of that root; a tool "
    "listed with roots='a;b' is available from each of those roots' servers."
)


def _tool_owner_roots(tool: dict[str, Any]) -> tuple[str, ...]:
    raw = tool.get(_CYT_MCP_WS_ROOTS_KEY)
    if not isinstance(raw, list):
        return ()
    return tuple(str(item).strip() for item in raw if isinstance(item, str) and item.strip())


def _group_workspace_tools_by_roots(
    tools: list[dict[str, Any]],
) -> list[tuple[tuple[str, ...], list[dict[str, Any]]]]:
    """Group ws tools by owning root-set, in first-seen order (catalog keeps primary first)."""
    groups: dict[tuple[str, ...], list[dict[str, Any]]] = {}
    for tool in tools:
        groups.setdefault(_tool_owner_roots(tool), []).append(tool)
    return list(groups.items())


def _format_workspace_scope_blocks(
    tools: list[dict[str, Any]],
    *,
    include_tool_description: bool = True,
) -> tuple[str, bool]:
    """``<cyt-mcp-ws>`` block(s); per root-set blocks when tools carry owner roots.

    Returns the rendered text and whether per-root blocks were used. Without owner
    roots (single-root sessions) the output is the plain single block.
    """
    if not any(_tool_owner_roots(tool) for tool in tools):
        block = _format_scope_tool_block(
            "cyt-mcp-ws",
            tools,
            include_tool_description=include_tool_description,
        )
        return block, False
    blocks: list[str] = []
    for roots, group in _group_workspace_tools_by_roots(tools):
        body = format_tools_grouped_by_tier(
            group,
            include_tool_description=include_tool_description,
        )
        if not body.strip():
            continue
        if not roots:
            open_tag = "<cyt-mcp-ws>"
        elif len(roots) == 1:
            open_tag = f"<cyt-mcp-ws root='{_xml_single_quoted_attr(roots[0])}'>"
        else:
            joined = _xml_single_quoted_attr(";".join(roots))
            open_tag = f"<cyt-mcp-ws roots='{joined}'>"
        blocks.append(f"{open_tag}\n{body}\n</cyt-mcp-ws>")
    return "\n".join(blocks), bool(blocks)


def format_cloudflare_source_section(
    tools: list[dict[str, Any]],
    *,
    workspace_paths: list[str] | None = None,
    include_tool_description: bool = True,
) -> str:
    if not tools:
        return ""
    body = format_tools_grouped_by_tier(
        tools,
        include_tool_description=include_tool_description,
    )
    if not body.strip():
        return ""
    prompt = _CLOUDFLARE_WORKSPACE_NOTE
    paths = [path.strip() for path in (workspace_paths or []) if path.strip()]
    if len(paths) > 1:
        roots = _format_workspace_roots_block(paths)
        if roots:
            prompt = f"{prompt}\n{roots}"
    return _join_section(prompt, "cloudflare", body)


_DEFINITIONS_WORKSPACE_NOTE = (
    "These tools come from the static definitions file configured for hook injection. "
    "Use the current project's workspace_roots as the working directory when relevant."
)


def _join_section(prompt: str, inner_tag: str, body: str) -> str:
    body = body.strip()
    if not body:
        return ""
    prompt = prompt.strip()
    inner = f"{prompt}\n{body}" if prompt else body
    return f"<{inner_tag}>\n{inner}\n</{inner_tag}>"


def format_mcp_source_section(
    tools: list[dict[str, Any]],
    *,
    workspace_paths: list[str] | None = None,
    session_text: str = "",
    surviving_instruction_sessions: set[str] | None = None,
) -> str:
    """Return ``<mcpc>…</mcpc>`` body with MCPC CLI note, or empty string."""
    if not tools:
        return ""
    pre_exposure = compute_mcpc_pre_exposure_flags(tools, session_text)
    grouped = _group_tools_by_session(tools)
    server_blocks = [
        _format_server_block(
            session,
            session_tools,
            surviving_instruction_sessions=surviving_instruction_sessions,
            pre_exposure=pre_exposure,
        )
        for session, session_tools in grouped.items()
    ]
    body = "\n".join(block for block in server_blocks if block)
    if not body.strip():
        return ""
    prompt = "" if _MCPC_WORKSPACE_NOTE.strip() in session_text else _MCPC_WORKSPACE_NOTE
    if prompt and workspace_paths:
        paths = [path.strip() for path in workspace_paths if path.strip()]
        if len(paths) > 1:
            roots = _format_workspace_roots_block(paths)
            if roots:
                prompt = f"{prompt}\n{roots}"
    return _format_mcpc_section(prompt=prompt, body=body)


def format_executor_source_section(
    tools: list[dict[str, Any]],
    *,
    workspace_paths: list[str] | None = None,
    include_tool_description: bool = True,
) -> str:
    """Return executor prompt + ``<executor>…</executor>`` body."""
    if not tools:
        return ""
    body = format_tools_grouped_by_tier(
        tools,
        include_tool_description=include_tool_description,
    )
    if not body.strip():
        return ""
    prompt = _EXECUTOR_WORKSPACE_NOTE
    paths = [path.strip() for path in (workspace_paths or []) if path.strip()]
    if len(paths) > 1:
        roots = _format_workspace_roots_block(paths)
        if roots:
            prompt = f"{prompt}\n{roots}"
    return _join_section(prompt, "executor", body)


def format_definitions_source_section(
    tools: list[dict[str, Any]],
    *,
    workspace_paths: list[str] | None = None,
    include_tool_description: bool = True,
) -> str:
    """Return definitions prompt + ``<definitions>…</definitions>`` body."""
    if not tools:
        return ""
    body = format_tools_grouped_by_tier(
        tools,
        include_tool_description=include_tool_description,
    )
    if not body.strip():
        return ""
    prompt = _DEFINITIONS_WORKSPACE_NOTE
    paths = [path.strip() for path in (workspace_paths or []) if path.strip()]
    if len(paths) > 1:
        roots = _format_workspace_roots_block(paths)
        if roots:
            prompt = f"{prompt}\n{roots}"
    return _join_section(prompt, "definitions", body)


def _cyt_mcp_prompt_parts(
    *,
    session_text: str,
    workspace_paths: list[str] | None,
    include_workspace_note: bool,
) -> list[str]:
    parts: list[str] = []
    if not tool_tier_legend_pre_exposed(session_text, TOOL_TIER_LEGEND):
        parts.append(TOOL_TIER_LEGEND)
    if include_workspace_note and not cyt_mcp_note_pre_exposed(
        session_text,
        _CYT_MCP_WORKSPACE_NOTE,
    ):
        parts.append(_CYT_MCP_WORKSPACE_NOTE)
    paths = [path.strip() for path in (workspace_paths or []) if path.strip()]
    if len(paths) > 1:
        roots = _format_workspace_roots_block(paths)
        if roots:
            parts.append(roots)
    return parts


def format_cyt_mcp_source_section(
    tools: list[dict[str, Any]],
    *,
    workspace_paths: list[str] | None = None,
    include_tool_description: bool = True,
    session_text: str = "",
) -> str:
    if not tools:
        return ""

    workspace_tools, user_tools = _partition_cyt_mcp_tools_by_scope(tools)
    ws_block, per_root = _format_workspace_scope_blocks(
        workspace_tools,
        include_tool_description=include_tool_description,
    )
    usr_block = _format_scope_tool_block(
        "cyt-mcp-usr",
        user_tools,
        include_tool_description=include_tool_description,
    )
    if not ws_block and not usr_block:
        return ""

    prompt_parts = _cyt_mcp_prompt_parts(
        session_text=session_text,
        workspace_paths=workspace_paths,
        include_workspace_note=True,
    )
    if per_root and _CYT_MCP_WS_MULTI_ROOT_NOTE not in session_text:
        prompt_parts.append(_CYT_MCP_WS_MULTI_ROOT_NOTE)

    inner_parts = [part for part in (*prompt_parts, ws_block, usr_block) if part]
    if not inner_parts:
        return ""
    inner = "\n".join(inner_parts)
    return f"<cyt-mcp>\n{inner}\n</cyt-mcp>"


def _multi_source_agent_tools_description() -> str:
    return (
        f"{_AGENT_TOOLS_DESCRIPTION_BASE} Multiple tool sources are grouped in "
        "<mcpc>, <cyt-mcp>, <cloudflare>, <executor>, and <definitions> sections."
    )


def format_multi_source_agent_tools(
    sections: dict[str, str],
    *,
    workspace_paths: list[str] | None = None,
    session_text: str = "",
) -> str:
    """Join non-empty source sections inside one ``<agent-tools>`` wrapper."""
    ordered = [
        sections.get("cyt_mcp", "").strip(),
        sections.get("mcpc", "").strip(),
        sections.get("cloudflare", "").strip(),
        sections.get("executor", "").strip(),
        sections.get("definitions", "").strip(),
    ]
    inner = "\n".join(part for part in ordered if part)
    if not inner.strip():
        return ""
    paths = [path.strip() for path in (workspace_paths or []) if path.strip()]
    from cyt.tools.inject import _finalize_agent_tools_block

    lines = [_agent_tools_open_tag(workspace_paths=paths, session_text=session_text)]
    description = _multi_source_agent_tools_description()
    if not agent_tools_intro_pre_exposed(session_text, description):
        lines.append(description)
    lines.append(inner)
    lines.append("</agent-tools>")
    return _finalize_agent_tools_block(lines)
