"""Match cyt-native permission rules against MCP servers/tools and skills."""

from __future__ import annotations

import os
import sys
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

McpRuleKind = Literal["server", "server_wildcard", "tool"]
SkillRuleKind = Literal["name", "path"]

SKILL_PATH_PREFIX = "path:"


@dataclass(frozen=True)
class ParsedSkillPermissionRule:
    raw: str
    kind: SkillRuleKind
    value: str


@dataclass(frozen=True)
class ParsedMcpDenyRule:
    raw: str
    kind: McpRuleKind
    server: str
    tool: str | None = None


def parse_mcp_deny_entry(entry: str) -> ParsedMcpDenyRule | None:
    text = str(entry or "").strip()
    if not text:
        return None
    if text.endswith("/*"):
        server = text[:-2].strip()
        if not server:
            return None
        return ParsedMcpDenyRule(raw=text, kind="server_wildcard", server=server)
    if "/" in text:
        server, tool = text.split("/", 1)
        server = server.strip()
        tool = tool.strip()
        if not server or not tool:
            return None
        return ParsedMcpDenyRule(raw=text, kind="tool", server=server, tool=tool)
    return ParsedMcpDenyRule(raw=text, kind="server", server=text)


def parse_mcp_deny_rules(entries: tuple[str, ...] | list[str]) -> list[ParsedMcpDenyRule]:
    parsed: list[ParsedMcpDenyRule] = []
    for entry in entries:
        rule = parse_mcp_deny_entry(entry)
        if rule is not None:
            parsed.append(rule)
    return parsed


def is_mcp_server_denied(server: str, deny_entries: tuple[str, ...] | list[str]) -> bool:
    name = str(server or "").strip()
    if not name:
        return False
    for rule in parse_mcp_deny_rules(deny_entries):
        if rule.kind in {"server", "server_wildcard"} and rule.server == name:
            return True
    return False


def normalize_permission_tool_input(value: str, *, agent: str = "cursor") -> str:
    """Normalize agent-visible MCP tool ids for permissions CLI matching."""
    text = str(value or "").strip()
    if not text:
        return text
    if text.startswith(("mcp__", "user-cyt-mcp-", "user_cyt_mcp_")) or text.upper().startswith(
        "MCP:",
    ):
        from cyt_client.tool_gate import normalize_mcp_tool_name

        normalized = normalize_mcp_tool_name(text, agent=agent)
        if normalized:
            return normalized
    return text


def equivalent_mcp_tool_deny_entries(server: str, tool: str) -> frozenset[str]:
    """Return ``server/tool`` deny keys that refer to the same catalog tool."""
    server_name = str(server or "").strip()
    tool_name = str(tool or "").strip()
    if not server_name or not tool_name:
        return frozenset()
    entries = {f"{server_name}/{tool_name}"}
    catalog_name = f"{server_name}_{tool_name}"
    if split_catalog_tool_name(catalog_name) == (server_name, tool_name):
        # Single-underscore catalog names (e.g. hedl_batch) are also reachable as
        # hedl/hedl_batch because sibling tools use hedl/hedl_read style paths.
        if catalog_name.count("_") == 1:
            entries.add(f"{server_name}/{catalog_name}")
    # Reverse alias: agent-visible hedl/hedl_batch for catalog hedl_batch (hedl/batch).
    prefix = f"{server_name}_"
    if tool_name.startswith(prefix):
        bare = tool_name[len(prefix) :]
        short_catalog = f"{server_name}_{bare}"
        if (
            bare
            and short_catalog.count("_") == 1
            and split_catalog_tool_name(short_catalog) == (server_name, bare)
            and bare != tool_name
        ):
            entries.add(f"{server_name}/{bare}")
            entries.add(f"{server_name}/{tool_name}")
    return frozenset(entries)


def _mcp_tool_deny_rule_matches(
    server_name: str,
    tool_name: str,
    rule_tool: str,
) -> bool:
    rule = str(rule_tool or "").strip()
    if not rule:
        return False
    if rule == tool_name:
        return True
    catalog_name = f"{server_name}_{tool_name}"
    if rule == catalog_name and split_catalog_tool_name(catalog_name) == (server_name, tool_name):
        return True
    return rule in equivalent_mcp_tool_deny_entries(server_name, tool_name)


def is_mcp_tool_denied(
    server: str,
    tool: str,
    deny_entries: tuple[str, ...] | list[str],
) -> bool:
    server_name = str(server or "").strip()
    tool_name = str(tool or "").strip()
    if not server_name or not tool_name:
        return False
    if is_mcp_server_denied(server_name, deny_entries):
        return True
    for rule in parse_mcp_deny_rules(deny_entries):
        if rule.kind == "tool" and rule.server == server_name:
            if rule.tool is not None and _mcp_tool_deny_rule_matches(
                server_name,
                tool_name,
                rule.tool,
            ):
                return True
    return False


def explicit_denied_servers(deny_entries: tuple[str, ...] | list[str]) -> list[str]:
    """Return server names with explicit server-level deny rules."""
    servers: list[str] = []
    seen: set[str] = set()
    for rule in parse_mcp_deny_rules(deny_entries):
        if rule.kind not in {"server", "server_wildcard"} or not rule.server:
            continue
        if rule.server in seen:
            continue
        seen.add(rule.server)
        servers.append(rule.server)
    return servers


def explicit_denied_tools_for_server(
    server: str,
    deny_entries: tuple[str, ...] | list[str],
) -> list[str]:
    """Return tool names with explicit ``server/tool`` deny rules."""
    server_name = str(server or "").strip()
    if not server_name:
        return []
    tools: list[str] = []
    seen: set[str] = set()
    for rule in parse_mcp_deny_rules(deny_entries):
        if rule.kind != "tool" or rule.server != server_name or not rule.tool:
            continue
        if rule.tool in seen:
            continue
        seen.add(rule.tool)
        tools.append(rule.tool)
    return tools


def _split_catalog_tool_name_by_server_keys(
    name: str,
    server_keys: Iterable[str],
) -> tuple[str, str] | None:
    """Resolve ``server_tool`` against known server keys (longest prefix wins)."""
    keys = {str(key).strip() for key in server_keys if str(key).strip()}
    for key in sorted(keys, key=len, reverse=True):
        prefix = f"{key}_"
        if name.startswith(prefix) and name[len(prefix) :]:
            return key, name[len(prefix) :]
    return None


def split_catalog_tool_name(
    catalog_name: str,
    server_keys: Iterable[str] | None = None,
) -> tuple[str, str] | None:
    """Split cyt-mcp catalog name ``server_tool`` into backend server + tool.

    Server keys may contain ``_`` (``brave_search``), so pass *server_keys* when they are
    known: the longest matching key wins. Without a matching key the name is split on the
    first underscore.
    """
    name = str(catalog_name or "").strip()
    if not name or "_" not in name:
        return None
    if server_keys is not None:
        resolved = _split_catalog_tool_name_by_server_keys(name, server_keys)
        if resolved is not None:
            return resolved
    server, _, tool = name.partition("_")
    if not server or not tool:
        return None
    return server, tool


def resolve_gateway_wrapped_tool(
    gateway: str,
    wire_name: str,
    server_keys: Iterable[str] | None = None,
) -> tuple[str, str] | None:
    """Resolve the tool part of ``mcp__<gateway>__<wire_name>``.

    A proxied backend tool is ``<server>_<tool>`` and resolves like a catalog name. A name
    without ``_`` is the gateway's own meta tool (``get-tool-definitions``), so it resolves
    to ``(gateway, wire_name)``.
    """
    gateway_name = str(gateway or "").strip()
    name = str(wire_name or "").strip()
    if not gateway_name or not name:
        return None
    parts = split_catalog_tool_name(name, server_keys)
    if parts is not None:
        return parts
    if "_" in name:
        return None
    return gateway_name, name


def catalog_tool_identity(
    tool: Mapping[str, object],
    server_keys: Iterable[str] | None = None,
) -> tuple[str, str] | None:
    """Return ``(server, tool)`` for a catalog record.

    Explicit ``server_key`` / ``tool_name`` fields win over splitting the wire name.
    """
    server = str(tool.get("server_key") or tool.get("mcp_server") or "").strip()
    bare = str(tool.get("tool_name") or "").strip()
    if server and bare:
        return server, bare
    return split_catalog_tool_name(str(tool.get("name") or ""), server_keys)


def _catalog_identity_candidates(
    name: str,
    deny_entries: tuple[str, ...] | list[str],
    server_keys: Iterable[str] | None,
) -> list[tuple[str, str]]:
    """Return ``(server, tool)`` readings of *name* to test against the deny rules.

    Known server keys give one authoritative reading. Otherwise every deny rule whose
    server is a ``server_`` prefix of the name is a candidate, so rules for servers with
    underscores in their key (``brave_search/web``) still match ``brave_search_web``.
    """
    if server_keys is not None:
        resolved = _split_catalog_tool_name_by_server_keys(name, server_keys)
        if resolved is not None:
            return [resolved]
    candidates: list[tuple[str, str]] = []
    first = split_catalog_tool_name(name)
    if first is not None:
        candidates.append(first)
    for rule in parse_mcp_deny_rules(deny_entries):
        prefix = f"{rule.server}_"
        if not name.startswith(prefix) or not name[len(prefix) :]:
            continue
        candidate = (rule.server, name[len(prefix) :])
        if candidate not in candidates:
            candidates.append(candidate)
    return candidates


def is_catalog_tool_denied(
    catalog_name: str,
    deny_entries: tuple[str, ...] | list[str],
    *,
    server_keys: Iterable[str] | None = None,
) -> bool:
    name = str(catalog_name or "").strip()
    if not name:
        return False
    for server, tool in _catalog_identity_candidates(name, deny_entries, server_keys):
        if is_mcp_tool_denied(server, tool, deny_entries):
            return True
        # Single-underscore catalog names (hedl_batch) are also exposed as hedl_hedl_batch.
        if name.count("_") == 1 and is_mcp_tool_denied(server, name, deny_entries):
            return True
    return False


def normalize_skill_name(name: str) -> str:
    return str(name or "").strip().casefold()


def parse_skill_permission_entry(entry: str) -> ParsedSkillPermissionRule | None:
    text = str(entry or "").strip()
    if not text:
        return None
    if text.startswith(SKILL_PATH_PREFIX):
        path_value = text.removeprefix(SKILL_PATH_PREFIX).strip()
        if not path_value:
            return None
        return ParsedSkillPermissionRule(raw=text, kind="path", value=path_value)
    return ParsedSkillPermissionRule(raw=text, kind="name", value=text)


def _skill_permission_dir(path: str | Path) -> Path:
    """Normalize a skill path rule to the skill directory (never SKILL.md)."""
    candidate = Path(path).expanduser()
    if candidate.name.lower() in {"skill.md", "skills.md"}:
        return candidate.parent
    if candidate.exists() and candidate.is_file():
        return candidate.parent
    return candidate


def format_skill_path_permission_entry(
    path: str | Path,
    *,
    workspace_root: Path | None = None,
) -> str:
    text = str(path or "").strip()
    if not text:
        raise ValueError("Skill path must not be empty")
    candidate = _skill_permission_dir(Path(text))
    if workspace_root is not None:
        base = workspace_root.expanduser().resolve()
        try:
            resolved = candidate.resolve()
        except OSError:
            resolved = candidate
        if not candidate.is_absolute():
            resolved = (base / candidate).resolve()
        try:
            relative = resolved.relative_to(base)
            text = relative.as_posix()
        except ValueError:
            text = resolved.as_posix()
    else:
        try:
            text = candidate.resolve().as_posix()
        except OSError:
            text = candidate.as_posix()
    if not text.endswith("/"):
        text = f"{text}/"
    return f"{SKILL_PATH_PREFIX}{text}"


def _resolve_permission_path(path: str | Path, *, base: Path | None = None) -> Path:
    candidate = Path(path).expanduser()
    if not candidate.is_absolute() and base is not None:
        candidate = base / candidate
    if not candidate.is_absolute():
        return candidate
    try:
        return candidate.resolve()
    except OSError:
        return candidate


def _skill_path_rule_kind(rule_path: Path) -> Literal["file", "dir"]:
    if rule_path.suffix.lower() == ".md":
        return "file"
    if rule_path.exists() and rule_path.is_file():
        return "file"
    return "dir"


def _normalize_rule_path_parts(rule_path: str | Path) -> tuple[str, ...]:
    text = str(rule_path).replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return tuple(part for part in Path(text).parts if part and part != ".")


def _case_insensitive_paths() -> bool:
    """Windows and macOS volumes are case-insensitive by default."""
    return sys.platform in ("win32", "darwin")


def _casefold_parts(parts: tuple[str, ...]) -> tuple[str, ...]:
    if _case_insensitive_paths():
        return tuple(part.casefold() for part in parts)
    return parts


def _find_matching_rule_segment_index(
    skill_parts: tuple[str, ...],
    rule_parts: tuple[str, ...],
) -> int | None:
    if not rule_parts or len(rule_parts) > len(skill_parts):
        return None
    skill_parts = _casefold_parts(skill_parts)
    rule_parts = _casefold_parts(rule_parts)
    for start in range(len(skill_parts) - len(rule_parts) + 1):
        end = start + len(rule_parts)
        if skill_parts[start:end] == rule_parts:
            return start
    return None


def _skill_path_matches_rule_segments(skill: Path, rule_path: str | Path) -> bool:
    skill_parts = skill.parts
    rule_parts = _normalize_rule_path_parts(rule_path)
    start = _find_matching_rule_segment_index(skill_parts, rule_parts)
    if start is None:
        return False
    matched_dir = Path(*skill_parts[: start + len(rule_parts)])
    if _skill_path_rule_kind(Path(rule_path)) == "file":
        return skill == matched_dir
    if skill == matched_dir or skill.parent == matched_dir:
        return True
    try:
        skill.relative_to(matched_dir)
    except ValueError:
        return False
    return True


def skill_path_matches_rule(
    skill_path: str | Path,
    rule_path: str | Path,
    *,
    base: Path | None = None,
) -> bool:
    skill = _skill_permission_dir(_resolve_permission_path(skill_path, base=base))
    rule = _skill_permission_dir(_resolve_permission_path(rule_path, base=base))
    if skill == rule:
        return True
    if skill.parent == rule:
        return True
    try:
        skill.relative_to(rule)
        return True
    except ValueError:
        pass
    if _is_same_or_inside_ignoring_case(skill, rule):
        return True
    return _skill_path_matches_rule_segments(skill, rule_path)


def _same_existing_file(left: Path, right: Path) -> bool:
    try:
        return os.path.samefile(left, right)
    except (OSError, ValueError):
        return False


def _is_same_or_inside_ignoring_case(skill: Path, rule: Path) -> bool:
    """Match an absolute rule that differs from *skill* only by letter case.

    ``PosixPath`` comparison is case-sensitive and ``resolve()`` keeps the case the caller
    typed, so on macOS ``.../skills/Foo`` and ``.../skills/foo`` compare unequal although
    they are one directory on a case-insensitive volume. The filesystem decides
    (``samefile``) whenever both paths exist, which keeps case-sensitive volumes exact.
    """
    if not _case_insensitive_paths() or not rule.is_absolute() or not skill.is_absolute():
        return False
    rule_parts = _casefold_parts(rule.parts)
    skill_parts = _casefold_parts(skill.parts)
    if len(rule_parts) > len(skill_parts) or skill_parts[: len(rule_parts)] != rule_parts:
        return False
    ancestor = Path(*skill.parts[: len(rule.parts)])
    if ancestor.exists() and rule.exists():
        return _same_existing_file(ancestor, rule)
    return True


def _paths_equivalent_for_permission(
    left: str | Path,
    right: str | Path,
    *,
    base: Path | None = None,
) -> bool:
    left_path = _resolve_permission_path(left, base=base)
    right_path = _resolve_permission_path(right, base=base)
    if left_path == right_path:
        return True
    return len(left_path.parts) == len(right_path.parts) and _is_same_or_inside_ignoring_case(
        left_path,
        right_path,
    )


def split_skill_permission_entries(
    entries: tuple[str, ...] | list[str],
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    names: list[str] = []
    paths: list[str] = []
    for entry in entries:
        rule = parse_skill_permission_entry(entry)
        if rule is None:
            continue
        if rule.kind == "path":
            paths.append(rule.value)
        else:
            names.append(rule.value)
    return tuple(names), tuple(paths)


def is_skill_name_denied(skill_name: str, deny_entries: tuple[str, ...] | list[str]) -> bool:
    target = normalize_skill_name(skill_name)
    if not target:
        return False
    name_entries, _ = split_skill_permission_entries(deny_entries)
    for entry in name_entries:
        if normalize_skill_name(entry) == target:
            return True
    return False


def is_skill_path_denied(
    skill_path: str | Path,
    deny_entries: tuple[str, ...] | list[str],
    *,
    base: Path | None = None,
) -> bool:
    path_text = str(skill_path or "").strip()
    if not path_text:
        return False
    _, path_entries = split_skill_permission_entries(deny_entries)
    for entry in path_entries:
        if skill_path_matches_rule(path_text, entry, base=base):
            return True
    return False


def is_skill_permission_denied(
    *,
    skill_name: str,
    skill_path: str | Path | None = None,
    deny_entries: tuple[str, ...] | list[str],
    base: Path | None = None,
) -> bool:
    if is_skill_name_denied(skill_name, deny_entries):
        return True
    if skill_path is not None:
        return is_skill_path_denied(skill_path, deny_entries, base=base)
    return False


def is_skill_denied(skill_name: str, deny_entries: tuple[str, ...] | list[str]) -> bool:
    """Return whether a skill policy *name* is denied (ignores path-only rules)."""
    return is_skill_name_denied(skill_name, deny_entries)
