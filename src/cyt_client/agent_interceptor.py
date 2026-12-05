"""Agent skill read interceptor helpers for cyt-client (stdlib only)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import sys
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from cyt_client.agent import infer_harness_agent
from cyt_client.config import skills_hook_agent_interceptor_enabled
from cyt_client.port import resolve_hook_url
from cyt_client.sessions import (
    append_session_log,
    append_skill_entries,
    entries_after_latest_compaction,
    read_session_log_file,
    session_log_path,
)
from cyt_client.skills import _payload_cwd, infer_launch_agent, skill_directories_for_payload

FULL_PROMOTION_THRESHOLD = 3
_READ_TOOL_NAMES = frozenset({"Read", "ReadFile", "read", "readFile"})
_SYSTEM_SKILLS_DIR = ".system"
_HOME_PREFIX_RE = re.compile(r"^/Users/[^/]+")


InjectionMode = Literal["skip", "skinny", "full", "deny_full_reread"]
PostHookInject = Callable[[str, bytes], tuple[int, bytes]]
_USER_QUERY_RE = re.compile(r"<user_query>\s*(.*?)\s*</user_query>", re.DOTALL | re.IGNORECASE)
_TIMESTAMP_RE = re.compile(r"<timestamp>.*?</timestamp>\s*", re.DOTALL | re.IGNORECASE)


def extract_read_tool_call(payload: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None]:
    """Extract native Read tool name and args from preToolUse payload layers."""
    from cyt_client.tool_gate import _extract_tool_call

    tool_name, tool_args = _extract_tool_call(payload)
    if tool_name not in _READ_TOOL_NAMES or tool_args is None:
        return None, None
    return tool_name, tool_args


def read_path_from_payload(payload: dict[str, Any]) -> str | None:
    """Resolve read target path from preToolUse or beforeReadFile payloads."""
    from cyt_client.tool_gate import _payload_layers

    for layer in _payload_layers(payload):
        for field in ("file_path", "filePath", "path"):
            raw = layer.get(field)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    _tool_name, tool_input = extract_read_tool_call(payload)
    if tool_input is not None:
        return read_path_from_tool_input(tool_input)
    return None


def shorten_home_path(path: str | Path) -> str:
    text = str(path).strip()
    home = Path.home()
    try:
        resolved = Path(text).expanduser().resolve()
    except OSError:
        return text
    try:
        rel = resolved.relative_to(home)
    except ValueError:
        return text
    return f"~/{rel.as_posix()}"


def skill_item_key_for_path(path: str | Path) -> str:
    return f"skill:{shorten_home_path(path)}"


def resolve_skill_path(path: str | Path) -> Path | None:
    try:
        return Path(path).expanduser().resolve()
    except OSError:
        return None


def _skill_entry_path_candidates(entry: dict[str, Any]) -> list[Path]:
    paths: list[Path] = []
    seen: set[Path] = set()
    for raw in (entry.get("key"), entry.get("path")):
        if not isinstance(raw, str) or not raw.strip():
            continue
        text = raw.strip()
        if text.startswith("skill:"):
            text = text.removeprefix("skill:").strip()
        resolved = resolve_skill_path(text)
        if resolved is None or resolved in seen:
            continue
        seen.add(resolved)
        paths.append(resolved)
    return paths


def skill_entry_matches_read_path(entry: dict[str, Any], read_path: str | Path) -> bool:
    if entry.get("kind") != "skill":
        return False
    resolved_read = resolve_skill_path(read_path)
    if resolved_read is None:
        return False
    return any(path == resolved_read for path in _skill_entry_path_candidates(entry))


def matching_skill_entry_after_latest_turn(
    read_path: str | Path,
    index: SessionLogIndex,
) -> dict[str, Any] | None:
    latest_turn_idx: int | None = None
    for index_pos, entry in enumerate(index.entries):
        if entry.get("kind") == "turn":
            latest_turn_idx = index_pos
    if latest_turn_idx is None:
        return None
    after_turn = latest_turn_idx + 1
    for entry in index.entries[after_turn:]:
        if skill_entry_matches_read_path(entry, read_path):
            return entry
    return None


def session_skill_key_for_read_path(read_path: str | Path, index: SessionLogIndex) -> str | None:
    for entry in reversed(index.entries):
        if not skill_entry_matches_read_path(entry, read_path):
            continue
        key = str(entry.get("key") or "").strip()
        if key:
            return key
    return None


def content_sha256_for_file(path: Path) -> str:
    """SHA-256 of the skill file with newlines normalized to LF.

    Must match ``cyt.skills.catalog.skill_content_sha256`` so CRLF checkouts on Windows hash
    the same as the server-side catalog entry.
    """
    raw = path.read_bytes()
    return hashlib.sha256(raw.replace(b"\r\n", b"\n").replace(b"\r", b"\n")).hexdigest()


def format_search_query(user_query: str, assistant_message: str | None = None) -> str:
    base = f"User_Asks: {user_query}"
    if assistant_message:
        return f"{base}; Assistant_Says: {assistant_message}"
    return base


@dataclass(frozen=True)
class SessionLogIndex:
    entries: tuple[dict[str, Any], ...]

    @classmethod
    def from_entries(cls, entries: list[dict[str, Any]]) -> SessionLogIndex:
        sliced = entries_after_latest_compaction(entries)
        return cls(entries=tuple(sliced))

    def count_key(self, key: str) -> int:
        return sum(1 for entry in self.entries if str(entry.get("key") or "") == key)

    def latest_hash(self, key: str) -> str | None:
        for entry in reversed(self.entries):
            if str(entry.get("key") or "") != key:
                continue
            raw = entry.get("hash")
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
        return None

    def has_satisfied_full(self, key: str, current_hash: str) -> bool:
        for entry in reversed(self.entries):
            if str(entry.get("key") or "") != key:
                continue
            if not entry.get("full"):
                continue
            logged_hash = entry.get("hash")
            if isinstance(logged_hash, str) and logged_hash.strip() == current_hash:
                return True
        return False

    def has_skill_entry(self, key: str) -> bool:
        return any(
            entry.get("kind") == "skill" and str(entry.get("key") or "") == key
            for entry in self.entries
        )

    def has_prompt_injected_skill(self, key: str) -> bool:
        """True when a turn exists and a skill entry follows prompt-time injection."""
        saw_turn = False
        for entry in self.entries:
            if entry.get("kind") == "turn":
                saw_turn = True
                continue
            if entry.get("kind") == "skill" and str(entry.get("key") or "") == key:
                return saw_turn
        return False


def resolve_read_intercept_mode(
    *,
    key: str,
    current_hash: str,
    index: SessionLogIndex,
) -> InjectionMode:
    if index.has_satisfied_full(key, current_hash):
        return "deny_full_reread"
    latest = index.latest_hash(key)
    if latest is not None and latest != current_hash:
        return "full"
    if index.count_key(key) >= FULL_PROMOTION_THRESHOLD:
        return "full"
    return "skinny"


def normalize_turn_prompt(text: str) -> str:
    """Normalize Cursor transcript/session prompts for same-turn comparison."""
    stripped = text.strip()
    if not stripped:
        return ""
    match = _USER_QUERY_RE.search(stripped)
    if match:
        return match.group(1).strip()
    return _TIMESTAMP_RE.sub("", stripped).strip()


def read_path_from_tool_input(tool_input: dict[str, Any]) -> str | None:
    for field in ("path", "file_path", "filePath"):
        raw = tool_input.get(field)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    nested = tool_input.get("input")
    if isinstance(nested, dict):
        for field in ("path", "file_path", "filePath"):
            raw = nested.get(field)
            if isinstance(raw, str) and raw.strip():
                return raw.strip()
    return None


def is_native_read_tool(tool_name: str) -> bool:
    return tool_name.strip() in _READ_TOOL_NAMES


def has_partial_read_params(tool_input: dict[str, Any]) -> bool:
    for field in ("offset", "limit"):
        if field not in tool_input:
            continue
        value = tool_input.get(field)
        if value is not None:
            return True
    return False


def is_excluded_system_skill(path: Path, *, agent: str | None) -> bool:
    if agent is None:
        return False
    resolved = path.expanduser().resolve()
    parts = resolved.parts
    for index, part in enumerate(parts):
        if part != _SYSTEM_SKILLS_DIR:
            continue
        if index < 2 or parts[index - 1] != "skills":
            continue
        owner = parts[index - 2].removeprefix(".")
        if owner in {"claude", "codex", "cursor"} and owner != agent:
            return True
    return False


def _resolve_directory(path: Path) -> Path | None:
    try:
        return path.expanduser().resolve()
    except OSError:
        return None


def _skill_directories_from_session_log(log_path: Path) -> list[Path] | None:
    if not log_path.is_file():
        return None
    _agent, entries = read_session_log_file(log_path)
    for entry in reversed(entries_after_latest_compaction(entries)):
        if entry.get("kind") != "skill_directories":
            continue
        raw = entry.get("directories")
        if not isinstance(raw, list):
            continue
        dirs: list[Path] = []
        for item in raw:
            if not isinstance(item, str) or not item.strip():
                continue
            resolved = _resolve_directory(Path(item))
            if resolved is not None:
                dirs.append(resolved)
        if dirs:
            return dirs
    return None


def _skill_directories_from_payload(payload: dict[str, Any]) -> list[Path]:
    directories: list[Path] = []
    seen: set[Path] = set()
    for candidate in skill_directories_for_payload(payload):
        resolved = _resolve_directory(candidate)
        if resolved is None or resolved in seen:
            continue
        seen.add(resolved)
        directories.append(resolved)
    return directories


def skill_directories_from_session_or_payload(payload: dict[str, Any]) -> list[Path]:
    path = session_log_path(payload)
    if path is not None:
        session_dirs = _skill_directories_from_session_log(path)
        if session_dirs:
            return session_dirs
    return _skill_directories_from_payload(payload)


def is_skill_md_under_directories(path_str: str, directories: list[Path]) -> bool:
    if not path_str.lower().endswith(".md"):
        return False
    try:
        resolved = Path(path_str).expanduser().resolve()
    except OSError:
        return False
    for skill_dir in directories:
        base = _resolve_directory(skill_dir)
        if base is None:
            continue
        if resolved == base or base in resolved.parents:
            return True
    return False


def latest_turn_prompt_from_session(entries: list[dict[str, Any]]) -> str:
    sliced = entries_after_latest_compaction(entries)
    for entry in reversed(sliced):
        if entry.get("kind") != "turn":
            continue
        prompt = str(entry.get("prompt") or "").strip()
        if prompt:
            return prompt
    return ""


def intercept_query_for_payload(payload: dict[str, Any], entries: list[dict[str, Any]]) -> str:
    from cyt_client.transcript import last_assistant_from_payload, last_user_from_payload

    user = last_user_from_payload(payload)
    if user:
        normalized_user = normalize_turn_prompt(user)
        assistant = last_assistant_from_payload(payload)
        normalized_assistant = normalize_turn_prompt(assistant) if assistant else None
        return format_search_query(normalized_user, normalized_assistant or None)
    return latest_turn_query_from_session(entries)


def skill_injected_after_latest_turn(key: str, index: SessionLogIndex) -> bool:
    """True when *key* was logged as a skill after the latest turn marker."""
    latest_turn_idx: int | None = None
    for index_pos, entry in enumerate(index.entries):
        if entry.get("kind") == "turn":
            latest_turn_idx = index_pos
    if latest_turn_idx is None:
        return False
    after_turn = latest_turn_idx + 1
    for entry in index.entries[after_turn:]:
        if entry.get("kind") != "skill":
            continue
        entry_key = str(entry.get("key") or "")
        if entry_key == key:
            return True
    return False


def should_deny_same_turn_preinjected_skill(
    key: str,
    index: SessionLogIndex,
    *,
    session_prompt: str,
    transcript_prompt: str,
    content_hash: str | None = None,
    read_path: str | None = None,
) -> bool:
    matched_entry: dict[str, Any] | None = None
    if read_path:
        matched_entry = matching_skill_entry_after_latest_turn(read_path, index)
    elif skill_injected_after_latest_turn(key, index):
        for entry in reversed(index.entries):
            if entry.get("kind") == "skill" and str(entry.get("key") or "") == key:
                matched_entry = entry
                break
    if matched_entry is None:
        return False
    if content_hash is not None:
        logged_hash = matched_entry.get("hash")
        if not isinstance(logged_hash, str) or logged_hash.strip() != content_hash:
            return False
    normalized_session = normalize_turn_prompt(session_prompt)
    if not normalized_session:
        return False
    normalized_transcript = normalize_turn_prompt(transcript_prompt)
    if normalized_transcript:
        return normalized_session == normalized_transcript
    return True


def _append_full_skill_log_entry(
    payload: dict[str, Any],
    *,
    skill_file: Path,
    content_hash: str,
    key: str,
    agent: str,
) -> None:
    log_path = session_log_path(payload)
    if log_path is None:
        return
    try:
        body = skill_file.read_text(encoding="utf-8")
    except OSError:
        body = ""
    skill_name = (
        skill_file.parent.name if skill_file.name.upper() == "SKILL.MD" else skill_file.stem
    )
    append_skill_entries(
        log_path,
        [
            {
                "kind": "skill",
                "key": key,
                "hash": content_hash,
                "full": True,
                "source": "file",
                "body": body,
                "name": skill_name,
                "path": shorten_home_path(skill_file),
            },
        ],
        agent=agent,
    )


def latest_turn_query_from_session(entries: list[dict[str, Any]]) -> str:
    sliced = entries_after_latest_compaction(entries)
    for entry in reversed(sliced):
        if entry.get("kind") != "turn":
            continue
        prompt = str(entry.get("prompt") or "").strip()
        assistant = str(entry.get("assistant") or "").strip()
        if prompt:
            return format_search_query(prompt, assistant or None)
    return ""


def load_session_entries(payload: dict[str, Any]) -> list[dict[str, Any]]:
    path = session_log_path(payload)
    if path is None or not path.is_file():
        return []
    _agent, entries = read_session_log_file(path)
    return entries


def build_intercept_request_payload(
    payload: dict[str, Any],
    *,
    read_path: str,
    query: str,
) -> dict[str, Any]:
    enriched = dict(payload)
    enriched["cyt_intercept_read_path"] = read_path
    enriched["cyt_intercept_query"] = query
    enriched["cyt_agent_interceptor"] = True
    return enriched


def parse_agent_interceptor_response(body: bytes) -> dict[str, Any] | None:
    if not body.strip():
        return None
    try:
        parsed = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(parsed, dict):
        return None
    if parsed.get("agent_interceptor") or parsed.get("cyt_agent_interceptor"):
        return parsed
    hook_output = parsed.get("hookSpecificOutput")
    if isinstance(hook_output, dict) and hook_output.get("agent_interceptor"):
        return hook_output
    return None


def format_pre_tool_allow() -> str:
    return _format_pre_tool_allow_output("cursor")


def format_pre_tool_allow_updated_input(updated_input: dict[str, Any]) -> str:
    return _format_pre_tool_allow_output("cursor", updated_input)


def format_pre_tool_deny(user_message: str) -> str:
    return _format_pre_tool_deny_output("cursor", user_message)


def format_claude_pre_tool_allow_updated_input(updated_input: dict[str, Any]) -> str:
    return _format_pre_tool_allow_output("claude", updated_input)


def format_codex_pre_tool_allow_updated_input(updated_input: dict[str, Any]) -> str:
    return _format_pre_tool_allow_output("codex", updated_input)


def format_codex_pre_tool_allow() -> str:
    return _format_pre_tool_allow_output("codex")


def _format_pre_tool_allow_output(
    agent: str,
    updated_input: dict[str, Any] | None = None,
) -> str:
    from cyt_client.tool_gate import format_pre_tool_allow_output

    return format_pre_tool_allow_output(agent, updated_input)


def _format_pre_tool_deny_output(agent: str, reason: str) -> str:
    from cyt_client.tool_gate import format_pre_tool_deny_output

    return format_pre_tool_deny_output(agent, reason)


def format_pre_tool_response(
    *,
    agent: str,
    permission: Literal["allow", "deny"],
    updated_input: dict[str, Any] | None = None,
    user_message: str | None = None,
) -> str:
    """Return preToolUse stdout in the schema of *agent*.

    May be the empty string: Claude Code and Codex get no output when there is nothing to
    deny or rewrite (see ``tool_gate.format_pre_tool_allow_output``).
    """
    if permission == "deny":
        return _format_pre_tool_deny_output(
            agent,
            user_message or "Read denied by CYT agent interceptor",
        )
    return _format_pre_tool_allow_output(agent, updated_input)


_SESSION_DIR_UNSAFE_RE = re.compile(r"[^A-Za-z0-9._-]+")
_SESSION_DIR_MAX_LENGTH = 128
_WINDOWS_RESERVED_NAMES = frozenset(
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{index}" for index in range(1, 10)}
    | {f"LPT{index}" for index in range(1, 10)},
)


def safe_skinny_session_dirname(session_id: object) -> str:
    """Reduce a hook-supplied session id to one portable directory name.

    The id comes straight from the hook payload. Path separators, ``..``, drive letters
    (``C:\\x`` replaces everything to its left when joined with pathlib) and characters
    Windows rejects must not reach the filesystem.
    """
    cleaned = _SESSION_DIR_UNSAFE_RE.sub("_", str(session_id or "").strip())
    cleaned = cleaned[:_SESSION_DIR_MAX_LENGTH].strip(". ")
    if not cleaned:
        return "session"
    if cleaned.split(".", 1)[0].upper() in _WINDOWS_RESERVED_NAMES:
        return f"_{cleaned}"
    return cleaned


def skinny_output_path(
    payload: dict[str, Any],
    *,
    session_id: str,
    content_hash: str,
) -> Path:
    session_id = safe_skinny_session_dirname(session_id)
    hash_part = content_hash[:12]
    workspace = _payload_cwd(payload)
    if workspace.is_dir():
        return workspace / ".cyt" / "skinny" / session_id / f"{hash_part}.md"
    return Path("~/.config/cyt/skinny").expanduser() / session_id / f"{hash_part}.md"


def ensure_gitignore_skinny(workspace: Path) -> None:
    gitignore = workspace / ".gitignore"
    entry = ".cyt/skinny/"
    try:
        if gitignore.is_file():
            text = gitignore.read_text(encoding="utf-8")
            if entry in text or ".cyt/skinny" in text:
                return
            suffix = "" if text.endswith("\n") or not text else "\n"
            gitignore.write_text(f"{text}{suffix}{entry}\n", encoding="utf-8")
        else:
            gitignore.write_text(f"{entry}\n", encoding="utf-8")
    except OSError:
        return


def effective_intercept_agent(payload: dict[str, Any]) -> str:
    return (
        infer_harness_agent(payload) or os.environ.get("CYT_LAUNCH_AGENT", "").strip() or "cursor"
    )


def should_attempt_read_intercept(payload: dict[str, Any], tool_name: str) -> bool:
    return skills_hook_agent_interceptor_enabled() and is_native_read_tool(tool_name)


def persist_skill_directories_to_session_log(payload: dict[str, Any]) -> bool:
    path = session_log_path(payload)
    if path is None:
        return False
    _agent, entries = read_session_log_file(path)
    if any(str(entry.get("key") or "") == "skill_directories" for entry in entries):
        return False
    directories: list[str] = []
    seen: set[str] = set()
    for candidate in skill_directories_for_payload(payload):
        try:
            resolved = str(candidate.expanduser().resolve())
        except OSError:
            continue
        if resolved in seen:
            continue
        seen.add(resolved)
        directories.append(resolved)
    if not directories:
        return False
    agent = effective_intercept_agent(payload)
    append_session_log(
        path,
        [
            {
                "kind": "skill_directories",
                "key": "skill_directories",
                "directories": directories,
            },
        ],
        agent=agent,
    )
    return True


def _read_intercept_allow(agent: str) -> str:
    return format_pre_tool_response(agent=agent, permission="allow")


_READ_PATH_FIELDS = ("path", "file_path", "filePath")


def _redirected_read_input(payload: dict[str, Any], new_path: str, *, agent: str) -> dict[str, Any]:
    """Return the Read tool input that points at *new_path*.

    Claude Code and Codex replace the whole input object with ``updatedInput``, and Claude's
    Read names its argument ``file_path``: keep the caller's other arguments and rewrite the
    path field it actually used. Cursor merges ``updated_input`` and reads ``path``.
    """
    if agent not in {"claude", "codex"}:
        return {"path": new_path}
    _tool_name, tool_input = extract_read_tool_call(payload)
    if tool_input is None:
        return {"path": new_path}
    for field in _READ_PATH_FIELDS:
        raw = tool_input.get(field)
        if isinstance(raw, str) and raw.strip():
            return {**tool_input, field: new_path}
    return {"path": new_path}


def _load_skill_deny_policy(
    payload: dict[str, Any],
    *,
    agent: str,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    from cyt.permissions.runtime import resolve_effective_permissions
    from cyt_client.skills import _load_merged_config_for_payload

    config = _load_merged_config_for_payload(payload)
    effective = resolve_effective_permissions(config=config, agent=agent)
    return config, tuple(effective.skills.deny)


def _skill_denied_by_policy(
    read_path: str,
    *,
    config: dict[str, Any],
    deny_entries: tuple[str, ...],
) -> str | None:
    """Return the policy name when *read_path* is a skill disabled by *deny_entries*."""
    from cyt.hook.workspace_config import hook_workspace_from_config
    from cyt.permissions.inventory.skills import skill_policy_name_from_path
    from cyt.permissions.match import is_skill_permission_denied

    skill_path = Path(read_path).expanduser()
    workspace = hook_workspace_from_config(config)
    policy_name, _ = skill_policy_name_from_path(skill_path)
    denied = is_skill_permission_denied(
        skill_name=policy_name,
        skill_path=skill_path,
        deny_entries=deny_entries,
        base=Path(str(workspace)).expanduser() if workspace else None,
    )
    return policy_name if denied else None


def _skill_read_permission_deny(
    payload: dict[str, Any],
    *,
    read_path: str,
    agent: str,
) -> str | None:
    """Return deny stdout when CYT permissions disable the skill at *read_path*.

    Runs before every local shortcut (partial reads, full mode, empty query, daemon down),
    so a disabled skill is refused whichever branch the Read would otherwise take. When the
    policy cannot be loaded the Read is allowed, because nothing says a deny is configured.
    Once a skills deny list is known, a failing check denies.
    """
    try:
        config, deny_entries = _load_skill_deny_policy(payload, agent=agent)
    except Exception as exc:
        print(
            f"cyt-client: skill permission check skipped (policy unavailable): {exc!r}",
            file=sys.stderr,
            flush=True,
        )
        return None
    if not deny_entries:
        return None
    try:
        denied_name = _skill_denied_by_policy(
            read_path,
            config=config,
            deny_entries=deny_entries,
        )
    except Exception as exc:
        return format_pre_tool_response(
            agent=agent,
            permission="deny",
            user_message=(
                "Skill read denied: CYT skill permissions are configured but could not be "
                f"evaluated ({exc!r})."
            ),
        )
    if denied_name is None:
        return None
    return format_pre_tool_response(
        agent=agent,
        permission="deny",
        user_message=f"Skill {denied_name!r} is disabled by CYT permissions",
    )


def _original_path_for_skinny_read(read_path: str, index: SessionLogIndex) -> str | None:
    resolved = resolve_skill_path(read_path)
    if resolved is None:
        return None
    marker = "/.cyt/skinny/"
    normalized = resolved.as_posix()
    if marker not in normalized:
        return None
    skinny_name = normalized.split(marker, 1)[1].rsplit("/", 1)[-1]
    hash_prefix = skinny_name.removesuffix(".md")
    if len(hash_prefix) < 8:
        return None
    for entry in reversed(index.entries):
        if entry.get("kind") != "skill":
            continue
        entry_hash = str(entry.get("hash") or "")
        if not entry_hash.startswith(hash_prefix):
            continue
        key = str(entry.get("key") or "")
        if key.startswith("skill:"):
            return key.removeprefix("skill:").strip()
        path = entry.get("path")
        if isinstance(path, str) and path.strip():
            return path.strip()
    return None


def _skill_entity_id_for_read_path(
    read_path: str,
    payload: dict[str, Any] | None = None,
) -> str | None:
    from cyt.tiers.adapters.skills import (
        is_ephemeral_skill_path,
        tier_entity_id_for_skill,
    )

    skill_file = resolve_skill_path(read_path)
    if (
        skill_file is None
        or not skill_file.is_file()
        or not str(skill_file).lower().endswith(".md")
    ):
        return None

    resolved = str(skill_file)
    if not is_ephemeral_skill_path(resolved):
        return tier_entity_id_for_skill(resolved)

    if payload is not None:
        entries = load_session_entries(payload)
        index = SessionLogIndex.from_entries(entries)
        original = _original_path_for_skinny_read(read_path, index)
        if original:
            entity_id = tier_entity_id_for_skill(original)
            if entity_id:
                return entity_id
    return None


def _notify_skill_used_feedback(
    payload: dict[str, Any],
    read_path: str,
    meta: dict[str, Any] | None = None,
) -> None:
    branch = str((meta or {}).get("branch") or "")
    if branch in {"excluded_system_skill", "not_a_file"}:
        return
    entity_id = _skill_entity_id_for_read_path(read_path, payload)
    if entity_id is None:
        return
    from cyt_client.tier_feedback import notify_skill_used_feedback

    notify_skill_used_feedback(payload, entity_id=entity_id)


def _read_intercept_outside_skill_dirs(
    payload: dict[str, Any],
    read_path: str,
    agent: str,
) -> str | None:
    directories = skill_directories_from_session_or_payload(payload)
    under_dirs = is_skill_md_under_directories(read_path, directories)
    if under_dirs:
        return None
    return _read_intercept_allow(agent)


def _enrich_intercept_payload(payload: dict[str, Any]) -> dict[str, Any]:
    from cyt_client.transcript import enrich_hook_payload

    try:
        enriched = json.loads(enrich_hook_payload(json.dumps(payload).encode()))
    except json.JSONDecodeError:
        return payload
    return enriched if isinstance(enriched, dict) else payload


def _read_intercept_decision(
    payload: dict[str, Any],
    *,
    read_path: str,
    agent: str,
) -> tuple[str | None, dict[str, Any]]:
    """Return optional intercept stdout and debug metadata."""
    skill_file = Path(read_path).expanduser()
    if is_excluded_system_skill(skill_file, agent=infer_launch_agent(payload)):
        return _read_intercept_allow(agent), {"branch": "excluded_system_skill"}

    if not skill_file.is_file():
        return _read_intercept_allow(agent), {"branch": "not_a_file"}

    content_hash = content_sha256_for_file(skill_file)
    key = skill_item_key_for_path(skill_file)
    entries = load_session_entries(payload)
    index = SessionLogIndex.from_entries(entries)
    session_key = session_skill_key_for_read_path(skill_file, index) or key
    session_prompt = latest_turn_prompt_from_session(entries)
    from cyt_client.transcript import last_user_from_payload

    transcript_prompt = last_user_from_payload(payload) or ""
    deny = should_deny_same_turn_preinjected_skill(
        session_key,
        index,
        session_prompt=session_prompt,
        transcript_prompt=transcript_prompt,
        content_hash=content_hash,
        read_path=read_path,
    )
    matched_entry = matching_skill_entry_after_latest_turn(read_path, index)
    meta: dict[str, Any] = {
        "branch": "local_gates",
        "key": key,
        "session_key": session_key,
        "session_prompt": session_prompt,
        "transcript_prompt": transcript_prompt,
        "skill_injected_after_latest_turn": matched_entry is not None,
        "deny_redundant_read": deny,
        "matched_entry_key": str(matched_entry.get("key") or "") if matched_entry else "",
    }
    if deny:
        return (
            format_pre_tool_response(
                agent=agent,
                permission="deny",
                user_message="Skill already injected for this turn; Read is redundant.",
            ),
            meta,
        )

    mode = resolve_read_intercept_mode(
        key=session_key,
        current_hash=content_hash,
        index=index,
    )
    meta["intercept_mode"] = mode
    if mode == "deny_full_reread":
        return (
            format_pre_tool_response(
                agent=agent,
                permission="deny",
                user_message="Full skill file was already read in this session.",
            ),
            meta,
        )
    if mode == "full":
        _append_full_skill_log_entry(
            payload,
            skill_file=skill_file,
            content_hash=content_hash,
            key=key,
            agent=agent,
        )
        _notify_skill_used_feedback(payload, read_path, meta)
        return _read_intercept_allow(agent), meta
    return None, meta


def _read_intercept_from_daemon(
    payload: dict[str, Any],
    *,
    read_path: str,
    query: str,
    agent: str,
    post_hook_inject: PostHookInject,
) -> str:
    hook_url = resolve_hook_url()
    if hook_url is None:
        _notify_skill_used_feedback(payload, read_path)
        return _read_intercept_allow(agent)

    request_payload = build_intercept_request_payload(payload, read_path=read_path, query=query)
    try:
        status, body = post_hook_inject(hook_url, json.dumps(request_payload).encode())
    except OSError:
        _notify_skill_used_feedback(payload, read_path)
        return _read_intercept_allow(agent)

    if status >= 400:
        _notify_skill_used_feedback(payload, read_path)
        return _read_intercept_allow(agent)

    parsed = parse_agent_interceptor_response(body)
    if parsed is None:
        _notify_skill_used_feedback(payload, read_path)
        return _read_intercept_allow(agent)

    if parsed.get("permission") == "deny":
        message = str(parsed.get("user_message") or "Read denied by CYT.")
        return format_pre_tool_response(agent=agent, permission="deny", user_message=message)

    updated_input = parsed.get("updated_input")
    if isinstance(updated_input, dict) and isinstance(updated_input.get("path"), str):
        workspace = _payload_cwd(payload)
        if workspace.is_dir():
            ensure_gitignore_skinny(workspace)
        skill_log_entry = parsed.get("skill_log_entry")
        log_path = session_log_path(payload)
        if log_path is not None and isinstance(skill_log_entry, dict):
            append_skill_entries(log_path, [skill_log_entry], agent=agent)
        return format_pre_tool_response(
            agent=agent,
            permission="allow",
            updated_input=_redirected_read_input(payload, updated_input["path"], agent=agent),
        )

    _notify_skill_used_feedback(payload, read_path)
    return _read_intercept_allow(agent)


def handle_before_read_file_intercept(payload: dict[str, Any]) -> str:
    """Handle Cursor beforeReadFile: deny same-turn skill re-reads; allow otherwise."""
    if not skills_hook_agent_interceptor_enabled():
        return format_pre_tool_allow()

    enriched = _enrich_intercept_payload(payload)
    read_path = read_path_from_payload(enriched)
    if read_path is None:
        return format_pre_tool_allow()

    agent = effective_intercept_agent(enriched)
    outside = _read_intercept_outside_skill_dirs(enriched, read_path, agent)
    if outside is not None:
        return outside

    permission_deny = _skill_read_permission_deny(enriched, read_path=read_path, agent=agent)
    if permission_deny is not None:
        return permission_deny

    local, _meta = _read_intercept_decision(enriched, read_path=read_path, agent=agent)
    if local is not None:
        return local

    return _read_intercept_allow(agent)


def handle_read_intercept(
    payload: dict[str, Any],
    *,
    post_hook_inject: PostHookInject,
) -> str | None:
    """Return preToolUse stdout when intercept handles the Read, else None."""
    if not skills_hook_agent_interceptor_enabled():
        return None

    enriched = _enrich_intercept_payload(payload)
    tool_name, tool_input = extract_read_tool_call(enriched)
    if tool_name is None or tool_input is None:
        return None

    agent = effective_intercept_agent(enriched)
    read_path = read_path_from_tool_input(tool_input)
    if read_path is None:
        return None

    outside = _read_intercept_outside_skill_dirs(enriched, read_path, agent)
    if outside is not None:
        return outside

    permission_deny = _skill_read_permission_deny(enriched, read_path=read_path, agent=agent)
    if permission_deny is not None:
        return permission_deny

    if has_partial_read_params(tool_input):
        _notify_skill_used_feedback(enriched, read_path)
        return _read_intercept_allow(agent)

    local, _meta = _read_intercept_decision(enriched, read_path=read_path, agent=agent)
    if local is not None:
        return local

    entries = load_session_entries(enriched)
    query = intercept_query_for_payload(enriched, entries)
    if not query.strip():
        _notify_skill_used_feedback(enriched, read_path)
        return _read_intercept_allow(agent)

    return _read_intercept_from_daemon(
        enriched,
        read_path=read_path,
        query=query,
        agent=agent,
        post_hook_inject=post_hook_inject,
    )
