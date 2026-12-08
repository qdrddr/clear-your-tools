"""Per-tool-call workspace root in multi-root sessions (stdlib only).

Cursor starts one ``cyt-mcp-ws`` per workspace root and names it
``project-<rootIndex>-<folder>-cyt-mcp-ws``. A hook call is attributed to a root by,
in order: that MCP namespace (index into the payload's ``workspace_roots``, checked
against the folder name), the longest root containing the call's file path, the
root containing a shell call's ``cwd``, and finally the primary root. The session
log always stays in the primary root; the per-call root scopes catalog checks, tier
feedback and tool examples.
"""

from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from cyt_client.rules_file import (
    canonical_workspace_root,
    normalize_workspace_path_string,
    workspace_root_from_payload,
    workspace_roots_from_payload,
)

RootSource = Literal["mcp_namespace", "file_path", "shell_cwd", "primary"]

# ``cyt-mcp``, ``cyt-mcp-ws``, ``user-cyt-mcp``, ``user_cyt_mcp``, ``project-0-repo-cyt-mcp-ws`` …
CYT_MCP_NAMESPACE_RE = re.compile(
    r"^(?:user[-_]|project-(?P<index>\d+)-(?P<folder>.+)-)?"
    r"cyt[-_]mcp(?:[-_](?:workspace|usr|ws))?$",
    re.IGNORECASE,
)
# Same server prefix glued to a tool name (``project-1-tra-cyt-mcp-ws-<tool>``).
CYT_MCP_TOOL_PREFIX_RE = re.compile(
    r"^(?:mcp:\s*)?(?:user[-_]|project-(?P<index>\d+)-(?P<folder>.+?)-)"
    r"cyt[-_]mcp(?:[-_](?:workspace|usr|ws))?[-_](?=.)",
    re.IGNORECASE,
)

_FILE_ARG_KEYS = ("file_path", "filePath", "target_file", "targetFile", "notebook_path", "path")
_CWD_ARG_KEYS = ("working_directory", "workingDirectory", "cwd")
_SHELL_TOOL_NAMES = frozenset({"shell", "bash", "run_terminal_cmd", "runterminalcmd"})


@dataclass(frozen=True)
class ToolCallRoot:
    root: Path
    source: RootSource


def is_cyt_mcp_namespace(namespace: str) -> bool:
    return bool(CYT_MCP_NAMESPACE_RE.match(namespace.strip()))


def _namespace_index(text: str, pattern: re.Pattern[str]) -> tuple[int, str] | None:
    match = pattern.match(text.strip())
    if match is None or match.group("index") is None:
        return None
    return int(match.group("index")), match.group("folder")


def _layers(payload: dict[str, Any]) -> list[dict[str, Any]]:
    layers = [payload]
    nested = payload.get("payload")
    if isinstance(nested, dict):
        layers.append(nested)
    return layers


def _raw_workspace_roots(payload: dict[str, Any]) -> list[str]:
    """The harness's own ``workspace_roots`` order (Cursor's ``rootIndex``)."""
    for layer in _layers(payload):
        raw = layer.get("workspace_roots")
        if isinstance(raw, list):
            return [str(item) for item in raw if isinstance(item, str) and item.strip()]
    return []


def _dedupe_key(path: Path) -> str:
    return os.path.normcase(os.path.normpath(str(path)))


def _known_root(candidate: Path, roots: list[Path]) -> Path | None:
    key = _dedupe_key(canonical_workspace_root(candidate))
    for root in roots:
        if _dedupe_key(root) == key:
            return root
    return None


def _folder_matches(raw_root: str, folder: str) -> bool:
    name = Path(normalize_workspace_path_string(raw_root)).name
    return name.lower() == folder.lower()


def _root_from_namespace(
    index: int,
    folder: str,
    payload: dict[str, Any],
    roots: list[Path],
) -> Path | None:
    raw_roots = _raw_workspace_roots(payload)
    chosen: str | None = None
    if 0 <= index < len(raw_roots) and _folder_matches(raw_roots[index], folder):
        chosen = raw_roots[index]
    else:
        # Index and folder disagree: trust the folder name only when it is unambiguous.
        named = [raw for raw in raw_roots if _folder_matches(raw, folder)]
        if len(named) == 1:
            chosen = named[0]
    if chosen is None:
        return None
    return _known_root(Path(normalize_workspace_path_string(chosen)), roots)


def _longest_containing_root(path: Path, roots: list[Path]) -> Path | None:
    target = _dedupe_key(path)
    best: Path | None = None
    best_len = -1
    for root in roots:
        key = _dedupe_key(root)
        if (target == key or target.startswith(key.rstrip("\\/") + os.sep)) and len(key) > best_len:
            best, best_len = root, len(key)
    return best


def _first_arg_str(args: dict[str, Any] | None, keys: tuple[str, ...]) -> str | None:
    if not isinstance(args, dict):
        return None
    for key in keys:
        value = args.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    return None


def _payload_str(payload: dict[str, Any], keys: tuple[str, ...]) -> str | None:
    for layer in _layers(payload):
        value = _first_arg_str(layer, keys)
        if value is not None:
            return value
    return None


def _absolute(raw: str, payload: dict[str, Any]) -> Path | None:
    text = normalize_workspace_path_string(raw)
    if not text:
        return None
    path = Path(text)
    if path.is_absolute():
        return path
    base = _payload_str(payload, ("cwd",))
    return Path(normalize_workspace_path_string(base)) / path if base else None


def _namespace_of_call(
    tool_name: str | None,
    args: dict[str, Any] | None,
) -> tuple[int, str] | None:
    if isinstance(args, dict):
        namespace = args.get("namespace")
        if isinstance(namespace, str):
            hit = _namespace_index(namespace, CYT_MCP_NAMESPACE_RE)
            if hit is not None:
                return hit
    if tool_name:
        return _namespace_index(tool_name, CYT_MCP_TOOL_PREFIX_RE)
    return None


def root_for_tool_call(
    payload: dict[str, Any],
    *,
    tool_name: str | None = None,
    args: dict[str, Any] | None = None,
) -> ToolCallRoot | None:
    """Workspace root a hook tool call belongs to; ``None`` without any workspace.

    *tool_name* is the raw harness tool name and *args* the parsed tool input.
    Only validated workspace roots of the payload are ever returned.
    """
    primary = workspace_root_from_payload(payload)
    if primary is None:
        return None
    roots = workspace_roots_from_payload(payload)
    if len(roots) <= 1:
        return ToolCallRoot(primary, "primary")

    namespace = _namespace_of_call(tool_name, args)
    if namespace is not None:
        root = _root_from_namespace(namespace[0], namespace[1], payload, roots)
        if root is not None:
            return ToolCallRoot(root, "mcp_namespace")

    raw_file = _first_arg_str(args, _FILE_ARG_KEYS) or _payload_str(
        payload,
        ("file_path", "filePath"),
    )
    if raw_file is not None:
        path = _absolute(raw_file, payload)
        root = _longest_containing_root(path, roots) if path is not None else None
        if root is not None:
            return ToolCallRoot(root, "file_path")

    if (tool_name or "").strip().lower() in _SHELL_TOOL_NAMES:
        raw_cwd = _first_arg_str(args, _CWD_ARG_KEYS) or _payload_str(payload, ("cwd",))
        if raw_cwd is not None:
            path = _absolute(raw_cwd, payload)
            root = _longest_containing_root(path, roots) if path is not None else None
            if root is not None:
                return ToolCallRoot(root, "shell_cwd")

    return ToolCallRoot(primary, "primary")
