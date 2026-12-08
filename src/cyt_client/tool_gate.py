"""Rewrite tool_gate.py with Type-2 catalog validation."""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from cyt_client.agent import infer_harness_agent
from cyt_client.mcpc_shell import parse_mcpc_shell_command
from cyt_client.schema_validate import validate_json_schema
from cyt_client.session_pre_tool_exposure import (
    PreToolDenyExposure,
    is_tool_definition_pre_exposed_for_deny,
)
from cyt_client.sessions import (
    read_hallucination_gate_enabled,
    read_latest_tool_catalogs,
    read_tools_inject_enabled,
    session_log_path,
)
from cyt_client.tool_root import (
    CYT_MCP_TOOL_PREFIX_RE,
    ToolCallRoot,
    is_cyt_mcp_namespace,
    root_for_tool_call,
)

_GATED_CATALOGS = frozenset({"mcpc", "cyt_mcp", "definitions"})
_PRE_TOOL_EVENTS = frozenset({"preToolUse", "PreToolUse"})
_BEFORE_READ_FILE_EVENTS = frozenset({"beforeReadFile", "BeforeReadFile"})
_CYT_MCP_GET_TOOL_DEFINITIONS_TOOL = "cyt-mcp_get-tool-definitions"
_CYT_MCP_SERVER_NAMES = frozenset(
    {"cyt-mcp", "cyt-mcp-usr", "cyt-mcp-ws", "cyt-mcp-workspace", "cyt_mcp"},
)
CYT_MCP_SERVER_NAMES = _CYT_MCP_SERVER_NAMES
_SHELL_TOOL_NAMES = frozenset({"Shell", "shell", "Bash", "bash"})


@dataclass(frozen=True)
class PreToolValidation:
    allowed: bool
    reason: str
    exposure: PreToolDenyExposure | None = None

    def __iter__(self) -> Iterator[bool | str]:
        yield self.allowed
        yield self.reason


def _allow(reason: str = "") -> PreToolValidation:
    return PreToolValidation(allowed=True, reason=reason)


def _deny(
    reason: str,
    *,
    exposure: PreToolDenyExposure | None = None,
) -> PreToolValidation:
    return PreToolValidation(allowed=False, reason=reason, exposure=exposure)


def _unknown_cyt_mcp_exposure(tool_name: str) -> PreToolDenyExposure:
    return PreToolDenyExposure(
        persist="get_tool_definitions",
        catalog="cyt_mcp",
        tool_name=tool_name,
    )


def _schema_mismatch_exposure(
    catalog: str,
    tool_name: str,
    tool: dict[str, Any],
    *,
    mcpc_session: str | None = None,
) -> PreToolDenyExposure:
    return PreToolDenyExposure(
        persist="catalog_tool",
        catalog=catalog,
        tool_name=tool_name,
        tool_record=dict(tool),
        mcpc_session=mcpc_session,
    )


def is_pre_tool_event(payload: dict[str, Any]) -> bool:
    for layer in (
        payload,
        payload.get("payload") if isinstance(payload.get("payload"), dict) else {},
    ):
        if not isinstance(layer, dict):
            continue
        event = layer.get("hook_event_name") or layer.get("hookEventName")
        if isinstance(event, str) and event.strip() in _PRE_TOOL_EVENTS:
            return True
    return False


def _looks_like_before_read_file_shape(layer: dict[str, Any]) -> bool:
    file_path = layer.get("file_path") or layer.get("filePath")
    if not isinstance(file_path, str) or not file_path.strip():
        return False
    if "content" not in layer and not layer.get("attachments"):
        return False
    tool_name = layer.get("tool_name") or layer.get("toolName")
    return not isinstance(tool_name, str) or not tool_name.strip()


def is_before_read_file_event(payload: dict[str, Any]) -> bool:
    for layer in _payload_layers(payload):
        event = layer.get("hook_event_name") or layer.get("hookEventName")
        if isinstance(event, str) and event.strip() in _BEFORE_READ_FILE_EVENTS:
            return True
    if is_pre_tool_event(payload):
        return False
    return any(_looks_like_before_read_file_shape(layer) for layer in _payload_layers(payload))


def _payload_layers(data: dict[str, Any]) -> list[dict[str, Any]]:
    layers = [data]
    nested = data.get("payload")
    if isinstance(nested, dict):
        layers.append(nested)
    return layers


def _first_str(data: dict[str, Any], *keys: str) -> str | None:
    for layer in _payload_layers(data):
        for key in keys:
            raw = layer.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def _normalize_mcp_double_underscore_name(name: str) -> str | None:
    parts = [part for part in name.split("__") if part]
    if len(parts) >= 3 and parts[0] == "mcp":
        return f"{parts[1]}_{'__'.join(parts[2:])}"
    if len(parts) == 2 and parts[0] == "mcp":
        return parts[1]
    return None


def _strip_cyt_mcp_user_prefix(name: str) -> str:
    """Drop a harness server prefix (``user-cyt-mcp-``, ``project-1-repo-cyt-mcp-ws-``)."""
    match = CYT_MCP_TOOL_PREFIX_RE.match(name)
    return name[match.end() :] if match else name


def _normalize_mcp_underscore_tool_name(name: str, *, agent: str | None) -> str | None:
    if not name.startswith("mcp__"):
        return None
    normalized = _normalize_mcp_double_underscore_name(name)
    if normalized is not None:
        for server_name in _CYT_MCP_SERVER_NAMES:
            prefix = f"{server_name}_"
            if normalized.startswith(prefix) and normalized.endswith("_get-tool-definitions"):
                return _CYT_MCP_GET_TOOL_DEFINITIONS_TOOL
        return normalized
    if agent == "codex" and name.count("__") >= 2:
        _, server, tool = name.split("__", 2)
        if server and tool:
            return f"{server}_{tool}"
    return None


def normalize_mcp_tool_name(raw_name: str, *, agent: str | None) -> str:
    name = str(raw_name or "").strip()
    if not name:
        return ""
    name = _strip_cyt_mcp_user_prefix(name)
    if name.upper().startswith("MCP:"):
        name = name[4:].strip()
    underscore_name = _normalize_mcp_underscore_tool_name(name, agent=agent)
    if underscore_name is not None:
        return underscore_name
    if name == "get-tool-definitions":
        return _CYT_MCP_GET_TOOL_DEFINITIONS_TOOL
    return name


def _parse_tool_args_from_layer(layer: dict[str, Any]) -> dict[str, Any] | None:
    for key in ("tool_input", "toolInput", "arguments", "args", "input"):
        raw = layer.get(key)
        if isinstance(raw, dict):
            return raw
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(parsed, dict):
                return parsed
    return None


def _extract_tool_args(payload: dict[str, Any]) -> dict[str, Any] | None:
    for layer in _payload_layers(payload):
        args = _parse_tool_args_from_layer(layer)
        if args is not None:
            return args
    return None


def _extract_shell_command(payload: dict[str, Any]) -> str | None:
    args = _extract_tool_args(payload)
    if args is not None:
        for key in ("command", "cmd"):
            raw = args.get(key)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return _first_str(payload, "command", "cmd")


def _extract_dynamic_mcp_tool_call(
    tool_name: str | None,
    args: dict[str, Any] | None,
    *,
    agent: str | None,
) -> tuple[str | None, dict[str, Any] | None]:
    if not tool_name or not isinstance(args, dict):
        return None, None
    lowered = tool_name.strip().lower().replace("-", "")
    if lowered not in {"calldynamictool", "mcpcalldynamictool"}:
        return None, None
    namespace = str(args.get("namespace") or "").strip()
    inner_name = args.get("toolName") or args.get("tool_name")
    if not is_cyt_mcp_namespace(namespace):
        return None, None
    if not isinstance(inner_name, str) or not inner_name.strip():
        return None, None
    inner_args = args.get("arguments") or args.get("args")
    normalized = normalize_mcp_tool_name(inner_name.strip(), agent=agent)
    if not normalized:
        return None, None
    return normalized, inner_args if isinstance(inner_args, dict) else args


def _extract_tool_call(payload: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    agent = infer_harness_agent(payload)
    tool_name = _first_str(payload, "tool_name", "toolName", "tool", "name")
    if tool_name is None:
        tool_input = payload.get("tool_input")
        if isinstance(tool_input, dict):
            nested_name = tool_input.get("name") or tool_input.get("tool_name")
            if isinstance(nested_name, str):
                tool_name = nested_name
    if tool_name is None:
        return None, None
    args = _extract_tool_args(payload)
    dynamic = _extract_dynamic_mcp_tool_call(tool_name, args, agent=agent)
    if dynamic[0] is not None:
        return dynamic
    normalized = normalize_mcp_tool_name(tool_name, agent=agent)
    return normalized or None, args


def is_cyt_mcp_get_tool_definitions_tool(tool_name: str, *, agent: str | None = None) -> bool:
    return normalize_mcp_tool_name(tool_name, agent=agent) == _CYT_MCP_GET_TOOL_DEFINITIONS_TOOL


def is_cyt_mcp_search_tool(tool_name: str, *, agent: str | None = None) -> bool:
    return is_cyt_mcp_get_tool_definitions_tool(tool_name, agent=agent)


def _cyt_mcp_tool_names_from_catalog(catalogs: dict[str, dict[str, Any]]) -> set[str]:
    entry = catalogs.get("tool_catalog:cyt_mcp")
    if entry is None:
        return set()
    tools = entry.get("tools")
    if not isinstance(tools, list):
        return set()
    names: set[str] = set()
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if name:
            names.add(name)
    return names


def _cyt_mcp_tool_names_from_session(path: Path) -> set[str]:
    return _cyt_mcp_tool_names_from_catalog(read_latest_tool_catalogs(path))


def is_cyt_mcp_gated_tool(
    tool_name: str,
    payload: dict[str, Any],
    *,
    agent: str | None = None,
) -> bool:
    """Return True when the tool name appears in the Type-2 cyt_mcp catalog."""
    if is_cyt_mcp_get_tool_definitions_tool(tool_name, agent=agent):
        return True
    normalized = normalize_mcp_tool_name(tool_name, agent=agent)
    path = session_log_path(payload)
    if path is not None and path.is_file():
        names = _cyt_mcp_tool_names_from_session(path)
        if normalized in names:
            return True
    return False


def _validate_get_tool_definitions_args(args: dict[str, Any] | None) -> str | None:
    if args is None:
        return "tool_name is required"
    nested = args.get("tool_name") or args.get("toolName")
    if not isinstance(nested, str) or not nested.strip():
        return "tool_name is required"
    return None


def _raw_routes_through_cyt_mcp_server(raw_name: str) -> bool:
    name = raw_name.strip()
    if not name:
        return False
    if CYT_MCP_TOOL_PREFIX_RE.match(name):
        return True
    if name.startswith("mcp__"):
        parts = [part for part in name.split("__") if part]
        if len(parts) >= 2 and parts[1] in _CYT_MCP_SERVER_NAMES:
            return True
    if name.upper().startswith("MCP:"):
        rest = name[4:].strip()
        server_part = rest.split("_", 1)[0]
        if server_part in _CYT_MCP_SERVER_NAMES or rest.startswith("cyt-mcp"):
            return True
    return False


def _minimized_json(value: object) -> str:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False)


def _is_unknown_tool_reason(reason: str) -> bool:
    return "not in" in reason and "Type-2 catalog" in reason


def _catalog_tool_names(
    catalogs: dict[str, dict[str, Any]],
    catalog: str,
    *,
    mcpc_session: str | None = None,
) -> list[str]:
    entry = catalogs.get(f"tool_catalog:{catalog}")
    if entry is None:
        return []
    tools = entry.get("tools")
    if not isinstance(tools, list):
        return []
    names: list[str] = []
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if not name:
            continue
        if catalog == "mcpc" and mcpc_session:
            session = str(tool.get("mcpc_session") or "").strip()
            if session and session != mcpc_session:
                continue
        names.append(name)
    return sorted(set(names))


def _tool_definition_record(
    tool: dict[str, Any],
    *,
    catalog: str,
    mcpc_session: str | None = None,
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "name": tool.get("name"),
        "input_schema": tool.get("input_schema") or {},
    }
    description = tool.get("description")
    if description is not None and str(description).strip():
        record["description"] = str(description).strip()
    if catalog == "mcpc":
        session = mcpc_session or tool.get("mcpc_session")
        if session:
            record["mcpc_session"] = session
    return record


def _get_tool_definitions_payload(tool_name: str) -> str:
    return _minimized_json({"tool_name": tool_name})


def _format_available_tools(names: list[str]) -> str:
    if not names:
        return "Available tools:\n(none)"
    return "Available tools:\n" + "\n".join(f"- {name}" for name in names)


def _deny_unknown_cyt_mcp(
    tool_name: str,
    reason: str,
    *,
    catalogs: dict[str, dict[str, Any]],
    omit_get_tool_definitions_hint: bool = False,
) -> str:
    available = _catalog_tool_names(catalogs, "cyt_mcp")
    base = (
        f"Hallucinated cyt-mcp tool call for {tool_name!r}: {reason}\n\n"
        f"{_format_available_tools(available)}"
    )
    if omit_get_tool_definitions_hint:
        return base
    return (
        f"{base}\n\n"
        "Use MCP tool `get-tool-definitions` with arguments:\n"
        f"{_get_tool_definitions_payload(tool_name)}"
    )


def _tool_deny_header(
    tool_name: str,
    *,
    requested_tool_name: str | None = None,
) -> str:
    requested = str(requested_tool_name or "").strip() or tool_name
    if requested != tool_name:
        return f"Tool {requested!r} (catalog name {tool_name!r})"
    return f"Tool {tool_name!r}"


def _omit_deny_tool_definition(
    payload: dict[str, Any] | None,
    *,
    catalog: str,
    tool: dict[str, Any],
    mcpc_session: str | None = None,
) -> bool:
    if payload is None:
        return False
    return is_tool_definition_pre_exposed_for_deny(
        payload,
        catalog=catalog,
        tool_record=tool,
        mcpc_session=mcpc_session,
    )


def _deny_schema_cyt_mcp(
    tool_name: str,
    tool: dict[str, Any],
    reason: str,
    *,
    requested_tool_name: str | None = None,
    omit_definition: bool = False,
) -> str:
    header = _tool_deny_header(tool_name, requested_tool_name=requested_tool_name)
    base = f"{header}: invalid cyt-mcp tool arguments: {reason}"
    if omit_definition:
        return base
    definition = _tool_definition_record(tool, catalog="cyt_mcp")
    if not definition.get("name"):
        definition["name"] = tool_name
    return f"{base}\n\nCorrect tool definition: {_minimized_json(definition)}"


def _deny_message_cyt_mcp(
    tool_name: str,
    tool: dict[str, Any],
    schema_error: str,
    *,
    catalogs: dict[str, dict[str, Any]] | None = None,
    requested_tool_name: str | None = None,
    omit_get_tool_definitions_hint: bool = False,
    omit_definition: bool = False,
) -> str:
    if _is_unknown_tool_reason(schema_error):
        header = _tool_deny_header(tool_name, requested_tool_name=requested_tool_name)
        body = _deny_unknown_cyt_mcp(
            tool_name,
            schema_error,
            catalogs=catalogs or {},
            omit_get_tool_definitions_hint=omit_get_tool_definitions_hint,
        )
        if requested_tool_name and requested_tool_name != tool_name:
            return body.replace(
                f"Hallucinated cyt-mcp tool call for {tool_name!r}:",
                f"{header}: hallucinated cyt-mcp tool call for {tool_name!r}:",
                1,
            )
        return body.replace(
            f"Hallucinated cyt-mcp tool call for {tool_name!r}:",
            f"{header}: hallucinated cyt-mcp tool call:",
            1,
        )
    return _deny_schema_cyt_mcp(
        tool_name,
        tool,
        schema_error,
        requested_tool_name=requested_tool_name,
        omit_definition=omit_definition,
    )


def _deny_unknown_mcpc(
    session: str,
    tool_name: str,
    reason: str,
    *,
    catalogs: dict[str, dict[str, Any]],
) -> str:
    available = _catalog_tool_names(catalogs, "mcpc", mcpc_session=session)
    return (
        f"Hallucinated mcpc Shell call for {session} tools-call {tool_name!r}: {reason}\n\n"
        f"{_format_available_tools(available)}\n\n"
        "Fix the Shell command to use a tool from the mcpc Type-2 catalog for this session."
    )


def _deny_schema_mcpc(
    session: str,
    tool_name: str,
    tool: dict[str, Any],
    reason: str,
    *,
    omit_definition: bool = False,
) -> str:
    base = f"Invalid mcpc Shell arguments for {session} tools-call {tool_name!r}: {reason}"
    if omit_definition:
        return base
    definition = _tool_definition_record(tool, catalog="mcpc", mcpc_session=session)
    if not definition.get("name"):
        definition["name"] = tool_name
    return f"{base}\n\nCorrect tool definition: {_minimized_json(definition)}"


def _deny_message_mcpc(
    session: str,
    tool_name: str,
    tool: dict[str, Any],
    schema_error: str,
    *,
    catalogs: dict[str, dict[str, Any]] | None = None,
    omit_definition: bool = False,
) -> str:
    if _is_unknown_tool_reason(schema_error):
        return _deny_unknown_mcpc(
            session,
            tool_name,
            schema_error,
            catalogs=catalogs or {},
        )
    return _deny_schema_mcpc(
        session,
        tool_name,
        tool,
        schema_error,
        omit_definition=omit_definition,
    )


def _deny_unknown_definitions(
    tool_name: str,
    reason: str,
    *,
    catalogs: dict[str, dict[str, Any]],
) -> str:
    available = _catalog_tool_names(catalogs, "definitions")
    return (
        f"Hallucinated definitions tool call for {tool_name!r}: {reason}\n\n"
        f"{_format_available_tools(available)}\n\n"
        "Use a tool name from the definitions Type-2 catalog."
    )


def _deny_schema_definitions(
    tool_name: str,
    tool: dict[str, Any],
    reason: str,
    *,
    omit_definition: bool = False,
) -> str:
    base = f"Invalid definitions tool arguments for {tool_name!r}: {reason}"
    if omit_definition:
        return base
    definition = _tool_definition_record(tool, catalog="definitions")
    if not definition.get("name"):
        definition["name"] = tool_name
    return f"{base}\n\nCorrect tool definition: {_minimized_json(definition)}"


def _deny_message_definitions(
    tool_name: str,
    tool: dict[str, Any],
    schema_error: str,
    *,
    catalogs: dict[str, dict[str, Any]] | None = None,
    omit_definition: bool = False,
) -> str:
    if _is_unknown_tool_reason(schema_error):
        return _deny_unknown_definitions(
            tool_name,
            schema_error,
            catalogs=catalogs or {},
        )
    return _deny_schema_definitions(
        tool_name,
        tool,
        schema_error,
        omit_definition=omit_definition,
    )


def _workspace_roots_from_payload(payload: dict[str, Any]) -> list[str]:
    roots: list[str] = []
    for layer in _payload_layers(payload):
        raw = layer.get("workspace_roots")
        if not isinstance(raw, list):
            continue
        for item in raw:
            if isinstance(item, str) and item.strip():
                roots.append(item.strip())
    return roots


def _schema_fixup_hint(
    args: dict[str, Any],
    schema: dict[str, Any],
    payload: dict[str, Any] | None,
) -> str:
    """Actionable hint when required catalog properties are missing from raw args."""
    properties = schema.get("properties")
    if not isinstance(properties, dict):
        return ""
    hints: list[str] = []

    required = schema.get("required")
    if isinstance(required, list) and payload is not None:
        roots = _workspace_roots_from_payload(payload)
        if roots:
            primary_root = roots[0]
            project_default = Path(primary_root).name or primary_root
            missing: list[str] = []
            for key, value in (("repo", primary_root), ("project", project_default)):
                if key in required and key not in args:
                    missing.append(f"{key}={value!r}")
            if missing:
                hints.append("Missing required: " + ", ".join(missing))

    unknown = [
        key
        for key in args
        if key not in properties and schema.get("additionalProperties", False) is False
    ]
    if unknown:
        allowed = sorted(properties)
        hints.append(
            "Use backend property names exactly as listed in input_schema "
            f"(unknown: {unknown!r}; allowed: {allowed})",
        )

    return "\n".join(hints)


def _find_tool_in_catalog(
    catalogs: dict[str, dict[str, Any]],
    catalog: str,
    tool_name: str,
    *,
    mcpc_session: str | None = None,
) -> dict[str, Any] | None:
    entry = catalogs.get(f"tool_catalog:{catalog}")
    if entry is None:
        return None
    tools = entry.get("tools")
    if not isinstance(tools, list):
        return None
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if name != tool_name:
            continue
        if catalog == "mcpc" and mcpc_session:
            session = str(tool.get("mcpc_session") or "").strip()
            if session and session != mcpc_session:
                continue
        return tool
    return None


def _resolve_catalog_for_mcp_tool(
    tool_name: str,
    catalogs: dict[str, dict[str, Any]],
) -> str | None:
    for catalog in ("cyt_mcp", "definitions"):
        lookup_name = tool_name
        if _find_tool_in_catalog(catalogs, catalog, lookup_name) is not None:
            return catalog
    return None


def _shares_cyt_mcp_proxy_prefix(tool_name: str, catalogs: dict[str, dict[str, Any]]) -> bool:
    entry = catalogs.get("tool_catalog:cyt_mcp")
    if entry is None:
        return False
    tools = entry.get("tools")
    if not isinstance(tools, list):
        return False
    requested = str(tool_name or "").strip()
    if not requested:
        return False
    for tool in tools:
        if not isinstance(tool, dict):
            continue
        name = str(tool.get("name") or "").strip()
        if name == requested:
            return True
        server_key = str(tool.get("server_key") or "").strip()
        if server_key and requested.startswith(f"{server_key}_"):
            return True
    return False


def _load_gate_context(
    payload: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], bool | None, bool, bool]:
    path = session_log_path(payload)
    catalogs: dict[str, dict[str, Any]] = {}
    inject_enabled: bool | None = None
    hallucination_on = False
    if path is not None and path.is_file():
        catalogs = read_latest_tool_catalogs(path)
        inject_enabled = read_tools_inject_enabled(path)
        session_hallucination = read_hallucination_gate_enabled(path)
        if session_hallucination is not None:
            hallucination_on = session_hallucination
    if not hallucination_on:
        from cyt_client.config import (
            hallucination_gate_enabled as config_hallucination_gate,
        )
        from cyt_client.config import (
            verify_only_mode as config_verify_only_mode,
        )

        hallucination_on = config_hallucination_gate() or config_verify_only_mode()
    gate_active = bool(catalogs) and (inject_enabled is not False or hallucination_on)
    return catalogs, inject_enabled, gate_active, hallucination_on


def _validate_mcpc_shell_pre_tool_call(
    payload: dict[str, Any],
    *,
    catalogs: dict[str, dict[str, Any]],
    gate_active: bool,
    shell_command: str,
) -> PreToolValidation | None:
    mcpc_call = parse_mcpc_shell_command(shell_command)
    if mcpc_call is None:
        return None
    mcpc_catalog = catalogs.get("tool_catalog:mcpc")
    if not gate_active or mcpc_catalog is None:
        return _allow()
    tool = _find_tool_in_catalog(
        catalogs,
        "mcpc",
        mcpc_call.tool_name,
        mcpc_session=mcpc_call.session,
    )
    if tool is None:
        return _deny(
            _deny_message_mcpc(
                mcpc_call.session,
                mcpc_call.tool_name,
                {"name": mcpc_call.tool_name, "input_schema": {}},
                "tool not in mcpc Type-2 catalog for this session",
                catalogs=catalogs,
            ),
        )
    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        schema = {}
    ok, reason = validate_json_schema(mcpc_call.args, schema)
    if not ok:
        omit_definition = _omit_deny_tool_definition(
            payload,
            catalog="mcpc",
            tool=tool,
            mcpc_session=mcpc_call.session,
        )
        return _deny(
            _deny_message_mcpc(
                mcpc_call.session,
                mcpc_call.tool_name,
                tool,
                reason,
                omit_definition=omit_definition,
            ),
            exposure=_schema_mismatch_exposure(
                "mcpc",
                mcpc_call.tool_name,
                tool,
                mcpc_session=mcpc_call.session,
            ),
        )
    return _allow()


def _validate_catalog_tool_pre_tool_call(
    payload: dict[str, Any],
    *,
    catalogs: dict[str, dict[str, Any]],
    gate_active: bool,
    tool_name: str,
    args: dict[str, Any] | None,
    hallucination_on: bool = False,
) -> PreToolValidation:
    if not gate_active:
        return _allow()

    catalog = _resolve_catalog_for_mcp_tool(tool_name, catalogs)
    if catalog is None:
        return _validate_unlisted_mcp_tool(
            payload,
            tool_name,
            catalogs=catalogs,
            gate_active=gate_active,
            hallucination_on=hallucination_on,
        )

    if catalog not in _GATED_CATALOGS:
        return _allow()

    catalog_tool_name = tool_name
    if catalog == "cyt_mcp":
        wrong_root = _deny_tool_from_other_root(payload, catalogs, tool_name)
        if wrong_root is not None:
            return wrong_root
    return _validate_gated_catalog_tool(
        catalog,
        catalog_tool_name,
        args,
        catalogs=catalogs,
        payload=payload,
        requested_tool_name=tool_name,
        hallucination_on=hallucination_on,
    )


def tool_call_root(payload: dict[str, Any]) -> ToolCallRoot | None:
    """Workspace root of this hook's tool call (see :mod:`cyt_client.tool_root`)."""
    raw_name = _first_str(payload, "tool_name", "toolName", "tool", "name")
    return root_for_tool_call(payload, tool_name=raw_name, args=_extract_tool_args(payload))


def _same_root(left: str, right: Path) -> bool:
    import os

    return os.path.normcase(os.path.normpath(left)) == os.path.normcase(
        os.path.normpath(str(right)),
    )


def _deny_tool_from_other_root(
    payload: dict[str, Any],
    catalogs: dict[str, dict[str, Any]],
    tool_name: str,
) -> PreToolValidation | None:
    """Deny a workspace tool called through a root's ``cyt-mcp-ws`` that does not serve it."""
    tool = _find_tool_in_catalog(catalogs, "cyt_mcp", tool_name)
    owners = tool.get("cyt_workspace_roots") if tool is not None else None
    if not isinstance(owners, list) or not owners:
        return None
    call = tool_call_root(payload)
    if call is None or call.source != "mcp_namespace":
        return None
    if any(isinstance(owner, str) and _same_root(owner, call.root) for owner in owners):
        return None
    available = ", ".join(str(owner) for owner in owners)
    return _deny(
        f"Tool {tool_name!r} is not served by the cyt-mcp-ws server of workspace root "
        f"{str(call.root)!r}. It is available from the cyt-mcp-ws server of: {available}. "
        "Call it through that root's cyt-mcp-ws server.",
    )


def _validate_unlisted_mcp_tool(
    payload: dict[str, Any],
    tool_name: str,
    *,
    catalogs: dict[str, dict[str, Any]],
    gate_active: bool,
    hallucination_on: bool = False,
) -> PreToolValidation:
    if not gate_active:
        return _allow()
    raw_name = _first_str(payload, "tool_name", "toolName", "tool", "name") or tool_name
    cyt_mcp_catalog = catalogs.get("tool_catalog:cyt_mcp")
    if cyt_mcp_catalog is None:
        return _allow()
    if _raw_routes_through_cyt_mcp_server(raw_name) or _shares_cyt_mcp_proxy_prefix(
        tool_name,
        catalogs,
    ):
        return _deny(
            _deny_message_cyt_mcp(
                tool_name,
                {"name": tool_name, "input_schema": {}},
                "tool not in cyt_mcp Type-2 catalog",
                catalogs=catalogs,
                omit_get_tool_definitions_hint=hallucination_on,
            ),
            exposure=_unknown_cyt_mcp_exposure(tool_name),
        )
    return _allow()


def _validate_gated_catalog_tool(
    catalog: str,
    tool_name: str,
    args: dict[str, Any] | None,
    *,
    catalogs: dict[str, dict[str, Any]],
    payload: dict[str, Any] | None = None,
    requested_tool_name: str | None = None,
    hallucination_on: bool = False,
) -> PreToolValidation:
    tool = _find_tool_in_catalog(catalogs, catalog, tool_name)
    if tool is None:
        return _deny_missing_catalog_tool(
            catalog,
            tool_name,
            catalogs=catalogs,
            hallucination_on=hallucination_on,
        )

    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        schema = {}
    raw_args = args if args is not None else {}
    ok, reason = validate_json_schema(raw_args, schema)
    if not ok:
        fixup = _schema_fixup_hint(raw_args, schema, payload)
        if fixup:
            reason = f"{reason}\n\n{fixup}"
        mcpc_session = None
        if catalog == "mcpc":
            session = str(tool.get("mcpc_session") or "").strip()
            mcpc_session = session or None
        return _deny_catalog_schema_mismatch(
            catalog,
            tool_name,
            tool,
            reason,
            payload=payload,
            requested_tool_name=requested_tool_name,
            hallucination_on=hallucination_on,
            mcpc_session=mcpc_session,
        )
    return _allow()


def _deny_missing_catalog_tool(
    catalog: str,
    tool_name: str,
    *,
    catalogs: dict[str, dict[str, Any]],
    hallucination_on: bool = False,
) -> PreToolValidation:
    if catalog == "cyt_mcp":
        return _deny(
            _deny_message_cyt_mcp(
                tool_name,
                {"name": tool_name, "input_schema": {}},
                "tool not in cyt_mcp Type-2 catalog",
                catalogs=catalogs,
                omit_get_tool_definitions_hint=hallucination_on,
            ),
            exposure=_unknown_cyt_mcp_exposure(tool_name),
        )
    if catalog == "definitions":
        return _deny(
            _deny_message_definitions(
                tool_name,
                {"name": tool_name, "input_schema": {}},
                "tool not in definitions Type-2 catalog",
                catalogs=catalogs,
            ),
        )
    return _deny(f"tool {tool_name!r} not in gated catalog")


def _deny_catalog_schema_mismatch(
    catalog: str,
    tool_name: str,
    tool: dict[str, Any],
    reason: str,
    *,
    payload: dict[str, Any] | None = None,
    requested_tool_name: str | None = None,
    hallucination_on: bool = False,
    mcpc_session: str | None = None,
) -> PreToolValidation:
    exposure = _schema_mismatch_exposure(
        catalog,
        tool_name,
        tool,
        mcpc_session=mcpc_session,
    )
    omit_definition = _omit_deny_tool_definition(
        payload,
        catalog=catalog,
        tool=tool,
        mcpc_session=mcpc_session,
    )
    if catalog == "cyt_mcp":
        return _deny(
            _deny_message_cyt_mcp(
                tool_name,
                tool,
                reason,
                requested_tool_name=requested_tool_name,
                omit_get_tool_definitions_hint=hallucination_on,
                omit_definition=omit_definition,
            ),
            exposure=exposure,
        )
    if catalog == "definitions":
        return _deny(
            _deny_message_definitions(
                tool_name,
                tool,
                reason,
                omit_definition=omit_definition,
            ),
            exposure=exposure,
        )
    if catalog == "mcpc":
        session = str(mcpc_session or tool.get("mcpc_session") or "").strip()
        return _deny(
            _deny_message_mcpc(
                session,
                tool_name,
                tool,
                reason,
                omit_definition=omit_definition,
            ),
            exposure=exposure,
        )
    return _deny(reason, exposure=exposure)


def validate_pre_tool_call(payload: dict[str, Any]) -> PreToolValidation:
    """Return validation outcome. Type-2 catalog is the only authority for gating."""
    catalogs, inject_enabled, gate_active, hallucination_on = _load_gate_context(payload)

    if inject_enabled is False and not hallucination_on:
        return _allow()

    agent = infer_harness_agent(payload)
    tool_name, args = _extract_tool_call(payload)
    shell_command = _extract_shell_command(payload)

    if tool_name and tool_name in _SHELL_TOOL_NAMES and shell_command:
        shell_result = _validate_mcpc_shell_pre_tool_call(
            payload,
            catalogs=catalogs,
            gate_active=gate_active,
            shell_command=shell_command,
        )
        if shell_result is not None:
            return shell_result

    if not tool_name:
        return _allow()

    if not hallucination_on and is_cyt_mcp_get_tool_definitions_tool(tool_name, agent=agent):
        error = _validate_get_tool_definitions_args(args)
        if error:
            return _deny(error)
        return _allow()

    if not gate_active:
        return _allow()

    return _validate_catalog_tool_pre_tool_call(
        payload,
        catalogs=catalogs,
        gate_active=gate_active,
        tool_name=tool_name,
        args=args,
        hallucination_on=hallucination_on,
    )


# Claude Code and Codex share the ``hookSpecificOutput`` PreToolUse schema; Cursor has its own.
_HOOK_SPECIFIC_OUTPUT_AGENTS = frozenset({"claude", "codex"})
_PRE_TOOL_USE_EVENT = "PreToolUse"


def format_pre_tool_deny_output(agent: str | None, reason: str) -> str:
    """PreToolUse deny stdout in the schema of *agent* (unknown agents get Cursor's).

    Claude Code / Codex: ``hookSpecificOutput`` needs ``hookEventName``, and the model is
    shown ``permissionDecisionReason``. Cursor shows ``user_message`` to the user and feeds
    ``agent_message`` back to the model.
    """
    if agent in _HOOK_SPECIFIC_OUTPUT_AGENTS:
        return json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": _PRE_TOOL_USE_EVENT,
                    "permissionDecision": "deny",
                    "permissionDecisionReason": reason,
                },
            },
        )
    return json.dumps({"permission": "deny", "user_message": reason, "agent_message": reason})


def format_pre_tool_allow_output(
    agent: str | None,
    updated_input: dict[str, Any] | None = None,
) -> str:
    """PreToolUse "no objection" stdout in the schema of *agent*.

    For Claude Code and Codex this is the empty string unless the input is rewritten:
    ``permissionDecision: "allow"`` would skip the user's own permission prompt in Claude
    Code, and Codex only accepts ``allow`` together with ``updatedInput``. Silence (exit 0,
    no output) leaves the normal permission flow in charge. Cursor expects an explicit allow.
    """
    if agent in _HOOK_SPECIFIC_OUTPUT_AGENTS:
        if not updated_input:
            return ""
        return json.dumps(
            {
                "hookSpecificOutput": {
                    "hookEventName": _PRE_TOOL_USE_EVENT,
                    "permissionDecision": "allow",
                    "updatedInput": updated_input,
                },
            },
        )
    if updated_input:
        return json.dumps({"permission": "allow", "updated_input": updated_input})
    return json.dumps({"permission": "allow"})


def format_cursor_deny(reason: str) -> str:
    return format_pre_tool_deny_output("cursor", reason)


def format_codex_deny(reason: str) -> str:
    return format_pre_tool_deny_output("codex", reason)


def format_codex_pre_tool_allow() -> str:
    return format_pre_tool_allow_output("codex")


def format_claude_deny(reason: str) -> str:
    return format_pre_tool_deny_output("claude", reason)


def extract_gated_tool_use_feedback(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return gated catalog tool fields when preToolUse validation would allow the call."""
    catalogs, inject_enabled, gate_active, hallucination_on = _load_gate_context(payload)
    if inject_enabled is False and not hallucination_on:
        return None
    tool_name, args = _extract_tool_call(payload)
    if not tool_name or not gate_active:
        return None
    catalog = _resolve_catalog_for_mcp_tool(tool_name, catalogs)
    if catalog is None or catalog not in _GATED_CATALOGS:
        return None
    catalog_tool_name = tool_name
    tool = _find_tool_in_catalog(catalogs, catalog, catalog_tool_name)
    if tool is None:
        return None
    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        schema = {}
    raw_args = args if args is not None else {}
    ok, _reason = validate_json_schema(raw_args, schema)
    if not ok:
        return None
    return {
        "tool_name": tool_name,
        "catalog": catalog,
        "args": raw_args,
    }


def _parse_json_object(raw: object) -> dict[str, Any] | None:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
        except json.JSONDecodeError:
            return None
        return parsed if isinstance(parsed, dict) else None
    if isinstance(raw, list) and raw:
        first = raw[0]
        if isinstance(first, dict):
            text = first.get("text") or first.get("json")
            if text is not None:
                return _parse_json_object(text)
    return None


def _tool_output_from_payload(payload: dict[str, Any]) -> object | None:
    for layer in _payload_layers(payload):
        for key in ("tool_output", "toolOutput", "result", "output"):
            if key in layer:
                value = layer[key]
                return cast(object | None, value)
    return None


def _post_tool_call_succeeded(payload: dict[str, Any]) -> bool:
    raw = _tool_output_from_payload(payload)
    if raw is None:
        return False
    parsed = _parse_json_object(raw)
    if parsed is not None:
        if parsed.get("isError") is True:
            return False
        if parsed.get("error") not in (None, "", {}, []):
            return False
        return True
    if isinstance(raw, str):
        lowered = raw.strip().lower()
        if not lowered:
            return False
        if '"iserror":true' in lowered.replace(" ", ""):
            return False
        if lowered.startswith(("error:", "error ")):
            return False
        return True
    return False


def _server_keys_from_catalogs(catalogs: dict[str, dict[str, Any]]) -> list[str]:
    keys: set[str] = set()
    for entry in catalogs.values():
        tools = entry.get("tools")
        if not isinstance(tools, list):
            continue
        for item in tools:
            if not isinstance(item, dict):
                continue
            server_key = str(item.get("server_key") or "").strip()
            if server_key:
                keys.add(server_key)
    return sorted(keys, key=len, reverse=True)


def _resolve_mcp_server_and_tool_name(
    tool: dict[str, Any],
    catalog_tool_name: str,
    *,
    server_keys: list[str] | None = None,
    project_root: str | None = None,
) -> tuple[str, str]:
    from cyt_mcp.config import load_known_mcp_server_keys
    from cyt_mcp.tool_identity import canonical_backend_identity, resolve_backend_identity

    merged = dict(tool)
    if not str(merged.get("name") or "").strip():
        merged["name"] = catalog_tool_name

    explicit_server = str(merged.get("server_key") or merged.get("mcp_server") or "").strip()
    explicit_bare = str(merged.get("tool_name") or "").strip()
    if explicit_server and explicit_bare:
        return explicit_server, explicit_bare

    keys = list(server_keys or [])
    config_keys = load_known_mcp_server_keys(project_root=project_root)
    if config_keys:
        keys = sorted(set(keys) | set(config_keys), key=len, reverse=True)
    if keys:
        return canonical_backend_identity(merged, keys)
    return resolve_backend_identity(merged)


def _matched_gated_tool_from_post_tool_payload(
    payload: dict[str, Any],
) -> tuple[dict[str, dict[str, Any]], dict[str, Any], str, str, str, Any] | None:
    """Return catalogs, tool dict, catalog, tool name, catalog tool name, and args."""
    if not _post_tool_call_succeeded(payload):
        return None
    catalogs, inject_enabled, gate_active, hallucination_on = _load_gate_context(payload)
    if inject_enabled is False and not hallucination_on:
        return None
    tool_name, args = _extract_tool_call(payload)
    if not tool_name or not gate_active:
        return None
    if is_cyt_mcp_get_tool_definitions_tool(tool_name, agent=infer_harness_agent(payload)):
        return None
    catalog = _resolve_catalog_for_mcp_tool(tool_name, catalogs)
    if catalog is None or catalog not in _GATED_CATALOGS:
        return None
    catalog_tool_name = tool_name
    tool = _find_tool_in_catalog(catalogs, catalog, catalog_tool_name)
    if tool is None:
        return None
    return catalogs, tool, catalog, tool_name, catalog_tool_name, args


def _bare_tool_name_for_example_capture(
    *,
    catalog: str,
    tool: dict[str, Any],
    catalog_tool_name: str,
) -> str | None:
    bare_tool = str(tool.get("tool_name") or "").strip()
    if catalog != "cyt_mcp":
        return bare_tool or catalog_tool_name
    server_key = str(tool.get("server_key") or "").strip()
    if not server_key or not bare_tool:
        return None
    return bare_tool


def extract_post_tool_tier_feedback(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return tier feedback when postToolUse reflects a successful gated MCP tool call."""
    matched = _matched_gated_tool_from_post_tool_payload(payload)
    if matched is None:
        return None
    _catalogs, _tool, catalog, tool_name, _catalog_tool_name, args = matched
    return {
        "tool_name": tool_name,
        "catalog": catalog,
        "args": args if isinstance(args, dict) else {},
    }


def extract_post_tool_example_capture(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Return capture payload when postToolUse reflects a successful gated MCP tool call."""
    matched = _matched_gated_tool_from_post_tool_payload(payload)
    if matched is None:
        return None
    catalogs, tool, catalog, _tool_name, catalog_tool_name, args = matched
    if (
        _bare_tool_name_for_example_capture(
            catalog=catalog,
            tool=tool,
            catalog_tool_name=catalog_tool_name,
        )
        is None
    ):
        return None
    schema = tool.get("input_schema")
    if not isinstance(schema, dict):
        schema = {}
    raw_args = args if args is not None else {}
    ok, _reason = validate_json_schema(raw_args, schema)
    if not ok:
        return None
    server_keys = _server_keys_from_catalogs(catalogs)
    call = tool_call_root(payload)
    workspace = call.root if call is not None else None
    mcp_server, bare_tool_name = _resolve_mcp_server_and_tool_name(
        tool,
        catalog_tool_name,
        server_keys=server_keys,
        project_root=str(workspace) if workspace is not None else None,
    )
    from cyt.tool_examples.identity import is_valid_tool_example_identity

    if not is_valid_tool_example_identity(mcp_server, bare_tool_name):
        return None
    return {
        "mcp_server": mcp_server,
        "tool_name": bare_tool_name,
        "args": raw_args,
        "input_schema": schema,
    }
