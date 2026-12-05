"""Compile cyt-native permissions to Claude Code settings.json format."""

from __future__ import annotations

from collections.abc import Iterable, Mapping

from cyt.permissions.match import (
    catalog_tool_identity,
    parse_mcp_deny_entry,
    parse_skill_permission_entry,
)
from cyt.permissions.schema import EffectivePermissions


def compile_mcp_deny_entry(entry: str) -> str:
    rule = parse_mcp_deny_entry(entry)
    if rule is None:
        return f"mcp__{entry}"
    if rule.kind == "tool" and rule.tool is not None:
        return f"mcp__{rule.server}__{rule.tool}"
    if rule.kind == "server_wildcard":
        return f"mcp__{rule.server}__*"
    return f"mcp__{rule.server}"


def _gateway_server_names() -> list[str]:
    from cyt_client.tool_gate import CYT_MCP_SERVER_NAMES

    return sorted(CYT_MCP_SERVER_NAMES)


def _has_longer_server_key(server: str, server_keys: Iterable[str]) -> bool:
    """True when another configured key starts with ``<server>_`` (``brave`` vs ``brave_search``)."""
    prefix = f"{server}_"
    return any(str(key).strip().startswith(prefix) for key in server_keys)


def gateway_glob_collisions(
    deny_entries: Iterable[str],
    server_keys: Iterable[str],
) -> list[str]:
    """Servers whose gateway glob ``<server>_*`` would also cover another configured server."""
    keys = [str(key).strip() for key in server_keys if str(key).strip()]
    servers: list[str] = []
    for entry in deny_entries:
        rule = parse_mcp_deny_entry(entry)
        if rule is None or (rule.kind == "tool" and rule.tool is not None):
            continue
        if rule.server not in servers and _has_longer_server_key(rule.server, keys):
            servers.append(rule.server)
    return servers


def catalog_tools_for_server(
    server: str,
    server_keys: Iterable[str],
    catalog_tools: Iterable[Mapping[str, object]],
) -> list[str]:
    keys = sorted({server, *(str(key).strip() for key in server_keys)}, key=len, reverse=True)
    tools: list[str] = []
    for tool in catalog_tools:
        identity = catalog_tool_identity(tool, keys)
        if identity is not None and identity[0] == server and identity[1] not in tools:
            tools.append(identity[1])
    return sorted(tools)


def compile_gateway_mcp_deny_entries(
    entry: str,
    *,
    server_keys: Iterable[str] | None = None,
    catalog_tools: Iterable[Mapping[str, object]] | None = None,
) -> list[str]:
    """Return *entry* as Claude sees the tool once the backend sits behind cyt-mcp.

    A proxied backend tool is named ``mcp__<gateway>__<server>_<tool>``, so the direct
    ``mcp__<server>__<tool>`` rule alone never matches it. Claude accepts a tool-name glob
    after the literal ``mcp__<gateway>__`` prefix, which covers server-level rules.

    When another configured server key starts with ``<server>_`` the glob would also deny
    that server, so the server's tools from *catalog_tools* are listed one by one instead.
    Without a catalog no gateway rule is emitted for it; the gateway itself still hides and
    blocks the denied server's tools.
    """
    rule = parse_mcp_deny_entry(entry)
    if rule is None:
        return []
    if rule.kind == "tool" and rule.tool is not None:
        tools = [rule.tool]
    elif server_keys is not None and _has_longer_server_key(rule.server, server_keys):
        tools = catalog_tools_for_server(rule.server, server_keys, catalog_tools or ())
    else:
        tools = ["*"]
    return [
        f"mcp__{gateway}__{rule.server}_{tool}"
        for gateway in _gateway_server_names()
        for tool in tools
    ]


def compile_mcp_allow_entry(entry: str) -> str:
    return compile_mcp_deny_entry(entry)


def compile_skill_deny_entry(entry: str) -> str | None:
    rule = parse_skill_permission_entry(entry)
    if rule is None or rule.kind == "path":
        return None
    text = rule.value
    if text.startswith("Skill(") and text.endswith(")"):
        return text
    return f"Skill({text})"


def compile_skill_allow_entry(entry: str) -> str | None:
    return compile_skill_deny_entry(entry)


def compile_claude_permissions(
    effective: EffectivePermissions,
    *,
    server_keys: Iterable[str] | None = None,
    catalog_tools: Iterable[Mapping[str, object]] | None = None,
) -> dict[str, list[str]]:
    """Compile CYT rules; pass *server_keys* (and *catalog_tools*) to avoid gateway glob clashes."""
    keys = None if server_keys is None else list(server_keys)
    tools = None if catalog_tools is None else list(catalog_tools)
    deny: list[str] = []
    allow: list[str] = []
    for entry in effective.mcp.deny:
        deny.append(compile_mcp_deny_entry(entry))
        for gateway_entry in compile_gateway_mcp_deny_entries(
            entry,
            server_keys=keys,
            catalog_tools=tools,
        ):
            if gateway_entry not in deny:
                deny.append(gateway_entry)
    for entry in effective.mcp.allow:
        allow.append(compile_mcp_allow_entry(entry))
    for entry in effective.skills.deny:
        compiled = compile_skill_deny_entry(entry)
        if compiled is not None:
            deny.append(compiled)
    for entry in effective.skills.allow:
        compiled = compile_skill_allow_entry(entry)
        if compiled is not None:
            allow.append(compiled)
    return {"deny": deny, "allow": allow}
