"""Write pruned hook injection to Cursor workspace rules (stdlib only)."""

from __future__ import annotations

import json
import os
import re
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from cyt_client.config import skills_hook_cursor_rule_file_enabled

RULES_REL_PATH = Path(".cursor/rules/cyt-injection.mdc")
GITIGNORE_ENTRY = ".cursor/rules/cyt-injection.mdc"
_RULES_DESCRIPTION = "CYT pruned skills and tools for this prompt"
_RULES_PLACEHOLDER_BODY = "Re-read this file as it constantly updates."
CYT_FORCE_RULES_REFRESH_FIELD = "cyt_force_rules_refresh"
_custom_rules_rel_path: Path | None = None

_SKILLS_BLOCK_RE = re.compile(
    r"(?:Based on the user query[^\n]*\n\n)?<agent-skills[^>]*>.*?</agent-skills>",
    re.DOTALL,
)
_TOOLS_BLOCK_RE = re.compile(
    r"<agent-tools[^>]*>.*?</agent-tools>",
    re.DOTALL,
)
_AGENT_TOOLS_LEGACY_DESCRIPTION_RE = re.compile(
    r"<agent-tools\b[^>]*\sdescription\s*=",
    re.IGNORECASE,
)
_INNER_SOURCE_TAGS = ("cyt-mcp", "mcpc", "cloudflare", "executor", "definitions")
_INNER_SOURCE_RE = {
    tag: re.compile(rf"<{tag}[^>]*>.*?</{tag}>", re.DOTALL) for tag in _INNER_SOURCE_TAGS
}


def set_rules_file_rel_path(path: str | None) -> None:
    """Override the workspace-relative rules path (e.g. from ``--rule``)."""
    global _custom_rules_rel_path
    if path is None or not path.strip():
        _custom_rules_rel_path = None
        return
    _custom_rules_rel_path = Path(path.strip())


def reset_rules_file_rel_path() -> None:
    """Clear any custom rules path override (mainly for tests)."""
    set_rules_file_rel_path(None)


def cursor_rules_file_enabled() -> bool:
    raw = os.environ.get("CYT_CURSOR_RULES_FILE")
    if raw is not None:
        return raw.strip().casefold() not in {"0", "false", "no", "off"}
    return skills_hook_cursor_rule_file_enabled()


def normalize_workspace_path_string(raw: str) -> str:
    """Normalize Cursor workspace paths (including ``/c:/Users/...``) for the host OS."""
    text = raw.strip()
    if not text:
        return text
    # Cursor sometimes sends Git-Bash/MSYS paths on Windows: /c:/Users/...
    if len(text) >= 4 and text[0] == "/" and text[2] == ":":
        drive = text[1].upper()
        rest = text[3:].lstrip("/\\")
        return str(Path(f"{drive}:/{rest}"))
    return text


def _payload_layers(payload: dict[str, Any]) -> list[dict[str, Any]]:
    layers = [payload]
    nested = payload.get("payload")
    if isinstance(nested, dict):
        layers.append(nested)
    return layers


_WORKSPACE_ENV_KEYS = (
    "CYT_WORKSPACE",
    "CURSOR_PROJECT_DIR",
    "CURSOR_WORKSPACE_FOLDER",
    "CYT_SHELL_WORKSPACE",
)


def _is_unexpanded_template(value: str) -> bool:
    text = value.strip()
    return text.startswith("${") and text.endswith("}")


def _workspace_path_from_env() -> str | None:
    for key in _WORKSPACE_ENV_KEYS:
        raw = os.environ.get(key, "").strip()
        if raw and not _is_unexpanded_template(raw):
            return normalize_workspace_path_string(raw)
    return None


def _workspace_path_from_cwd() -> str | None:
    cwd = Path.cwd()
    if is_valid_workspace_root(cwd):
        return str(cwd.resolve())
    return None


_GIT_WALK_MAX_DEPTH = 64
# At most this many workspace candidates (``workspace_roots`` + ``cwd``) are probed.
_MAX_WORKSPACE_CANDIDATES = 16
# Payload flag: ``workspace_roots[0]`` is an explicit primary root (Claude project dir,
# proxy ``X-Cyt-Workspace``), so the "first cyt-initialized root" preference is skipped.
PRIMARY_PINNED_KEY = "cyt_workspace_primary_pinned"
# Marker directory of a cyt-initialized workspace (preferred as the primary root).
_CYT_WORKSPACE_MARKER = Path(".agents") / "cyt" / "config"

_CANONICAL_CACHE_TTL_SECONDS = 30.0
_CANONICAL_CACHE_MAX_ENTRIES = 512
_canonical_cache: dict[str, tuple[float, Path]] = {}
_canonical_cache_lock = threading.Lock()

# Short-lived memo so one hook payload resolves its roots once even though
# ``workspace_root_from_payload`` / ``workspace_path_string`` / rules helpers each ask.
_ROOTS_MEMO_TTL_SECONDS = 1.0
_ROOTS_MEMO_MAX_ENTRIES = 64


@dataclass(frozen=True)
class _Candidate:
    raw: str
    from_cwd: bool


@dataclass(frozen=True)
class _ResolvedRoots:
    """Canonical roots (primary first) plus the raw folder that maps to the primary."""

    roots: tuple[Path, ...] = ()
    primary_raw: Path | None = None


_roots_memo: dict[tuple[str, ...], tuple[float, _ResolvedRoots]] = {}
_roots_memo_lock = threading.Lock()


def clear_workspace_root_caches() -> None:
    """Drop cached git-root walks and payload root resolutions (mainly for tests)."""
    with _canonical_cache_lock:
        _canonical_cache.clear()
    with _roots_memo_lock:
        _roots_memo.clear()


def _resolved_path(path: Path) -> Path:
    try:
        return path.expanduser().resolve()
    except OSError:
        return path.expanduser()


def _canonical_cache_key(path: Path) -> str | None:
    text = str(path)
    if not os.path.isabs(text):
        return None
    return os.path.normcase(os.path.normpath(text))


def canonical_workspace_root(path: Path) -> Path:
    """Return the nearest ancestor of *path* holding ``.git`` (dir or file), else *path*.

    No subprocess: a plain upward walk, so worktrees and submodules (``.git`` file)
    are their own root. A repository at (or above) the user home directory is
    ignored, so a dotfiles repo in ``~`` never swallows project folders. Results for
    absolute paths are cached per process for a short TTL.
    """
    key = _canonical_cache_key(path)
    if key is not None:
        now = time.monotonic()
        with _canonical_cache_lock:
            hit = _canonical_cache.get(key)
            if hit is not None and now - hit[0] < _CANONICAL_CACHE_TTL_SECONDS:
                return hit[1]
    result = _walk_canonical_workspace_root(path)
    if key is not None:
        with _canonical_cache_lock:
            _canonical_cache.pop(key, None)
            while len(_canonical_cache) >= _CANONICAL_CACHE_MAX_ENTRIES:
                _canonical_cache.pop(next(iter(_canonical_cache)))
            _canonical_cache[key] = (time.monotonic(), result)
    return result


def _walk_canonical_workspace_root(path: Path) -> Path:
    resolved = _resolved_path(path)
    try:
        home = Path.home().resolve()
    except (OSError, RuntimeError):
        home = None
    current = resolved
    for _ in range(_GIT_WALK_MAX_DEPTH):
        if home is not None and (current == home or current in home.parents):
            break
        try:
            if (current / ".git").exists():
                return current
        except OSError:
            break
        parent = current.parent
        if parent == current:
            break
        current = parent
    return resolved


def _workspace_dedupe_key(path: Path) -> str:
    return os.path.normcase(str(path))


def _is_network_path(raw: str) -> bool:
    r"""UNC (``\\host``), ``\\?\`` and ``//host`` paths: never probed on Windows (SMB)."""
    if os.name != "nt":
        return False
    return raw.startswith(("\\\\", "//", "\\/", "/\\"))


def _payload_candidates(payload: dict[str, Any]) -> list[_Candidate]:
    """``workspace_roots`` entries from every payload layer, then ``cwd``."""
    candidates: list[_Candidate] = []
    layers = _payload_layers(payload)
    for layer in layers:
        roots = layer.get("workspace_roots")
        if isinstance(roots, list):
            for root in roots:
                if isinstance(root, str) and root.strip():
                    candidates.append(
                        _Candidate(normalize_workspace_path_string(root), from_cwd=False),
                    )
    for layer in layers:
        cwd = layer.get("cwd")
        if isinstance(cwd, str) and cwd.strip():
            candidates.append(_Candidate(normalize_workspace_path_string(cwd), from_cwd=True))
    return candidates


def _explicit_payload_workspace_candidates(payload: dict[str, Any]) -> list[str]:
    return [candidate.raw for candidate in _payload_candidates(payload)]


def _has_cyt_workspace_setup(root: Path) -> bool:
    try:
        return (root / _CYT_WORKSPACE_MARKER).is_dir()
    except OSError:
        return False


def _limit_candidates(candidates: list[_Candidate]) -> list[_Candidate]:
    """Cap candidates, always keeping room for the first ``cwd`` entry."""
    roots = [candidate for candidate in candidates if not candidate.from_cwd]
    cwds = [candidate for candidate in candidates if candidate.from_cwd][:1]
    return roots[: _MAX_WORKSPACE_CANDIDATES - len(cwds)] + cwds


def payload_pins_primary(payload: dict[str, Any]) -> bool:
    """True when ``workspace_roots[0]`` is an explicit primary (see :data:`PRIMARY_PINNED_KEY`)."""
    return any(layer.get(PRIMARY_PINNED_KEY) is True for layer in _payload_layers(payload))


def _resolve_candidates(candidates: list[_Candidate], *, pinned: bool = False) -> _ResolvedRoots:
    roots: list[Path] = []
    seen: set[str] = set()
    # Per canonical root: first raw ``workspace_roots`` entry, first raw ``cwd``.
    raw_roots: dict[str, Path] = {}
    raw_cwds: dict[str, Path] = {}
    for candidate in _limit_candidates(candidates):
        raw = candidate.raw
        if not raw or _is_unexpanded_template(raw) or _is_network_path(raw):
            continue
        normalized = os.path.normpath(raw)
        if _is_network_path(normalized):
            continue
        path = Path(normalized)
        if not path.is_absolute() or not is_valid_workspace_root(path):
            continue
        root = canonical_workspace_root(path)
        if not is_valid_workspace_root(root):
            continue
        key = _workspace_dedupe_key(root)
        (raw_cwds if candidate.from_cwd else raw_roots).setdefault(key, path)
        if key in seen:
            continue
        seen.add(key)
        roots.append(root)
    if not roots:
        return _ResolvedRoots()
    # Prefer the first cyt-initialized ``workspace_roots`` folder as primary, unless the
    # caller pinned ``workspace_roots[0]`` (Claude project dir, proxy launch header).
    # ``cwd`` is never promoted: it follows the agent's ``cd`` and would move the primary.
    primary_index = 0
    if not pinned:
        primary_index = next(
            (
                index
                for index, root in enumerate(roots)
                if _workspace_dedupe_key(root) in raw_roots and _has_cyt_workspace_setup(root)
            ),
            0,
        )
    primary = roots[primary_index]
    ordered = (primary, *roots[:primary_index], *roots[primary_index + 1 :])
    key = _workspace_dedupe_key(primary)
    return _ResolvedRoots(roots=ordered, primary_raw=raw_roots.get(key) or raw_cwds.get(key))


def _resolve_candidates_memo(
    candidates: list[_Candidate],
    *,
    pinned: bool = False,
) -> _ResolvedRoots:
    memo_key = (
        str(int(pinned)),
        *(
            f"{int(candidate.from_cwd)}{candidate.raw}"
            for candidate in _limit_candidates(candidates)
        ),
    )
    now = time.monotonic()
    with _roots_memo_lock:
        hit = _roots_memo.get(memo_key)
        if hit is not None and now - hit[0] < _ROOTS_MEMO_TTL_SECONDS:
            return hit[1]
    result = _resolve_candidates(candidates, pinned=pinned)
    with _roots_memo_lock:
        _roots_memo.pop(memo_key, None)
        while len(_roots_memo) >= _ROOTS_MEMO_MAX_ENTRIES:
            _roots_memo.pop(next(iter(_roots_memo)))
        _roots_memo[memo_key] = (time.monotonic(), result)
    return result


def _resolved_roots_for_payload(payload: dict[str, Any]) -> _ResolvedRoots:
    explicit = _payload_candidates(payload)
    if explicit:
        return _resolve_candidates_memo(explicit, pinned=payload_pins_primary(payload))
    env_path = _workspace_path_from_env()
    if env_path:
        resolved = _resolve_candidates_memo([_Candidate(env_path, from_cwd=True)])
        if resolved.roots:
            return resolved
    cwd_path = _workspace_path_from_cwd()
    if cwd_path:
        return _resolve_candidates_memo([_Candidate(cwd_path, from_cwd=True)])
    return _ResolvedRoots()


def workspace_roots_from_payload(payload: dict[str, Any]) -> list[Path]:
    """Return every hook workspace root (git-root canonical, deduped), primary first.

    Candidates: all ``workspace_roots`` entries, then ``cwd`` (at most
    ``_MAX_WORKSPACE_CANDIDATES``). The user home, missing, non-directory and (on
    Windows) UNC paths are dropped. The primary is the first root with cyt workspace
    setup (``.agents/cyt/config``), else the first root; the others keep their
    order. When the payload names no workspace at all, the env (``CYT_WORKSPACE`` …)
    and process-cwd fallbacks apply.
    """
    return list(_resolved_roots_for_payload(payload).roots)


def _legacy_workspace_path_string(payload: dict[str, Any]) -> str | None:
    explicit = _explicit_payload_workspace_candidates(payload)
    if explicit:
        return explicit[0]
    if env_path := _workspace_path_from_env():
        return env_path
    return _workspace_path_from_cwd()


def workspace_path_string(payload: dict[str, Any]) -> str | None:
    """Return the primary workspace path string from a hook payload, if present.

    Same root as :func:`workspace_root_from_payload` when one is valid; otherwise the
    first raw candidate (normalized) so callers can still label an invalid workspace.
    """
    roots = _resolved_roots_for_payload(payload).roots
    if roots:
        return str(roots[0])
    return _legacy_workspace_path_string(payload)


def workspace_root_from_payload(payload: dict[str, Any]) -> Path | None:
    """Primary hook workspace (see :func:`workspace_roots_from_payload`), git-root canonical."""
    roots = _resolved_roots_for_payload(payload).roots
    if roots:
        return roots[0]
    path_string = _legacy_workspace_path_string(payload)
    if path_string is None:
        return None
    workspace = Path(normalize_workspace_path_string(path_string))
    if _is_user_profile_root(workspace):
        return None
    return workspace


def rules_workspace_from_payload(payload: dict[str, Any]) -> Path | None:
    """Folder that holds the single Cursor rules file for this payload.

    Cursor only reads rules from folders it opened, so this is the raw (normalized,
    not git-root canonicalized) ``workspace_roots`` entry that maps to the primary
    root, else the raw ``cwd`` when the primary came from ``cwd`` only. Session logs,
    config, registry and tiers keep using the canonical primary.
    """
    resolved = _resolved_roots_for_payload(payload)
    if resolved.primary_raw is not None:
        return resolved.primary_raw
    if resolved.roots:
        return resolved.roots[0]
    return workspace_root_from_payload(payload)


def _is_user_profile_root(path: Path) -> bool:
    try:
        return path.expanduser().resolve() == Path.home().resolve()
    except OSError:
        return False


def is_valid_workspace_root(workspace: Path) -> bool:
    """Return True when ``workspace`` exists and is a directory."""
    if _is_user_profile_root(workspace):
        return False
    try:
        return workspace.is_dir()
    except OSError:
        return False


def rules_file_path(workspace: Path) -> Path:
    rel = _custom_rules_rel_path if _custom_rules_rel_path is not None else RULES_REL_PATH
    if rel.is_absolute():
        return rel
    return workspace / rel


def _gitignore_entry_for_rules_path(workspace: Path, path: Path) -> str | None:
    try:
        return path.relative_to(workspace).as_posix()
    except ValueError:
        return None


def build_rules_mdc(injection: str) -> str:
    body = injection.rstrip()
    return f"---\ndescription: {_RULES_DESCRIPTION}\nalwaysApply: true\n---\n\n{body}\n"


def build_rules_mdc_placeholder() -> str:
    """Session lifecycle rules file (frontmatter + re-read reminder, no pruned injection)."""
    return build_rules_mdc(_RULES_PLACEHOLDER_BODY)


def is_rules_placeholder_body(body: str) -> bool:
    return body.strip() == _RULES_PLACEHOLDER_BODY


def _injection_block_inner_empty(body: str, tag: str) -> bool:
    pattern = re.compile(rf"<{tag}[^>]*>(.*?)</{tag}>", re.DOTALL | re.IGNORECASE)
    match = pattern.search(body)
    if not match:
        return True
    return not match.group(1).strip()


def is_substantive_rules_injection(body: str) -> bool:
    text = body.strip()
    if not text or is_rules_placeholder_body(text):
        return False
    lowered = text.casefold()
    has_tools = "<agent-tools" in lowered
    has_skills = "<agent-skills" in lowered
    if not has_tools and not has_skills:
        return False
    tools_empty = not has_tools or _injection_block_inner_empty(text, "agent-tools")
    skills_empty = not has_skills or _injection_block_inner_empty(text, "agent-skills")
    return not (tools_empty and skills_empty)


def rules_injection_needs_format_refresh(body: str) -> bool:
    """True when on-disk rules use the pre-scope-grouping injection layout."""
    text = body.strip()
    if not is_substantive_rules_injection(text):
        return False
    if _AGENT_TOOLS_LEGACY_DESCRIPTION_RE.search(text):
        return True
    lowered = text.casefold()
    if "<cyt-mcp>" in lowered:
        has_scope = "<cyt-mcp-ws>" in lowered or "<cyt-mcp-usr>" in lowered
        has_tools = "<tool " in lowered or "<tool>" in lowered
        if not has_scope and not has_tools:
            return True
        if has_tools and not has_scope:
            return True
    return False


def should_preserve_rules_injection_on_lifecycle(
    payload: dict[str, Any],
    workspace: Path,
) -> bool:
    """Return True when lifecycle sync must keep substantive on-disk rules injection.

    sessionEnd always clears to placeholder. sessionStart clears stale substantive
    content from a prior session, but preserves injection when beforeSubmitPrompt
    already synced rules for the current conversation (sessionStart hook lag).
    """
    if not is_substantive_rules_injection(read_cursor_rules_injection(workspace)):
        return False

    from cyt_client.cursor import is_session_end_event, is_session_start_event

    if is_session_end_event(payload):
        return False
    if is_session_start_event(payload):
        return _session_log_has_injection_items(payload)
    return True


def _session_log_has_injection_items(payload: dict[str, Any]) -> bool:
    from cyt_client.sessions import (
        entries_after_latest_compaction,
        read_session_log_file,
        session_log_path,
    )

    path = session_log_path(payload)
    if path is None or not path.is_file():
        return False
    _agent, entries = read_session_log_file(path)
    sliced = entries_after_latest_compaction(entries)
    return any(entry.get("kind") in {"tool", "skill", "resource"} for entry in sliced)


def _session_log_has_completed_assistant_turn(payload: dict[str, Any]) -> bool:
    from cyt_client.sessions import (
        entries_after_latest_compaction,
        read_session_log_file,
        session_log_path,
    )

    path = session_log_path(payload)
    if path is None or not path.is_file():
        return False
    _agent, entries = read_session_log_file(path)
    sliced = entries_after_latest_compaction(entries)
    return any(
        entry.get("kind") == "turn" and str(entry.get("assistant") or "").strip()
        for entry in sliced
    )


def _session_log_suppresses_rules_refresh(payload: dict[str, Any]) -> bool:
    """True when a lifecycle placeholder should not force-refresh (follow-up turn).

    Pre-exposure skip writes a lifecycle placeholder while the session log still
    holds injected tools. Suppress ``cyt_force_rules_refresh`` only when the session
    has injection items **and** at least one completed assistant turn.

    A brand-new session (or first prompt after daemon restart) may have tool entries
    without a completed turn yet; those must still force-refresh so the hook can
    populate rules / additionalContext on the first question.
    """
    if not _session_log_has_injection_items(payload):
        return False
    return _session_log_has_completed_assistant_turn(payload)


def read_prior_rules_injection_for_hook(
    workspace: Path,
    payload: dict[str, Any] | None = None,
) -> tuple[str, bool]:
    """Return prior rules body for the hook and whether pre-exposure should be bypassed."""
    body = read_cursor_rules_injection(workspace)
    if (
        not body.strip()
        or is_rules_placeholder_body(body)
        or rules_injection_needs_format_refresh(body)
    ):
        force_refresh = not (payload is not None and _session_log_suppresses_rules_refresh(payload))
        return "", force_refresh
    return body, False


def _strip_rules_mdc_frontmatter(content: str) -> str:
    text = content.lstrip()
    if not text.startswith("---"):
        return content.strip()
    end = text.find("\n---", 3)
    if end == -1:
        return content.strip()
    body_start = end + 4
    return text[body_start:].lstrip("\n").strip()


def _extract_injection_section(pattern: re.Pattern[str], text: str) -> str:
    match = pattern.search(text)
    return match.group(0).strip() if match else ""


def _extract_source_section(tag: str, text: str) -> str:
    pattern = _INNER_SOURCE_RE.get(tag)
    if pattern is None:
        return ""
    match = pattern.search(text)
    return match.group(0).strip() if match else ""


def _merge_agent_tools_block(prior_block: str, delta_block: str) -> str:
    prior_block = prior_block.strip()
    delta_block = delta_block.strip()
    if not prior_block:
        return delta_block
    if not delta_block:
        return prior_block

    open_match = re.match(r"(<agent-tools[^>]*>)", delta_block) or re.match(
        r"(<agent-tools[^>]*>)",
        prior_block,
    )
    open_tag = open_match.group(1) if open_match else "<agent-tools>"
    merged_inner: list[str] = []
    for tag in _INNER_SOURCE_TAGS:
        section = _extract_source_section(tag, delta_block) or _extract_source_section(
            tag,
            prior_block,
        )
        if section:
            merged_inner.append(section)
    if merged_inner:
        return "\n".join([open_tag, *merged_inner, "</agent-tools>"])

    delta_body = re.sub(r"^<agent-tools[^>]*>\s*", "", delta_block)
    delta_body = re.sub(r"\s*</agent-tools>\s*$", "", delta_body)
    prior_body = re.sub(r"^<agent-tools[^>]*>\s*", "", prior_block)
    prior_body = re.sub(r"\s*</agent-tools>\s*$", "", prior_body)
    body = delta_body.strip() or prior_body.strip()
    if not body:
        return delta_block or prior_block
    return "\n".join([open_tag, body, "</agent-tools>"])


def merge_rules_injection(prior: str, delta: str) -> str:
    """Merge prior rules body with hook delta, keeping each tag from the newest source."""
    prior_body = prior.strip()
    delta_body = delta.strip()
    if not prior_body:
        return delta_body
    if not delta_body:
        return prior_body

    skills = _extract_injection_section(_SKILLS_BLOCK_RE, delta_body) or _extract_injection_section(
        _SKILLS_BLOCK_RE,
        prior_body,
    )
    delta_tools = _extract_injection_section(_TOOLS_BLOCK_RE, delta_body)
    prior_tools = _extract_injection_section(_TOOLS_BLOCK_RE, prior_body)
    if delta_tools or prior_tools:
        tools = _merge_agent_tools_block(prior_tools, delta_tools)
    else:
        tools = ""

    parts = [part for part in (skills, tools) if part]
    return "\n\n".join(parts)


def injection_section_for_domain(text: str, domain: str) -> str:
    """Return one domain block (skills or tools) from an injection body."""
    body = text.strip()
    if not body:
        return ""
    if domain == "skills":
        return _extract_injection_section(_SKILLS_BLOCK_RE, body)
    if domain == "tools":
        return _extract_injection_section(_TOOLS_BLOCK_RE, body)
    return ""


def extract_verify_only_flag(body: bytes) -> bool:
    if not body.strip():
        return False
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False
    flag = data.get("verify-only")
    if isinstance(flag, bool):
        return flag
    return False


def extract_additional_context(body: bytes) -> str:
    if not body.strip():
        return ""
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return ""
    if not isinstance(data, dict):
        return ""

    hook_output = data.get("hookSpecificOutput")
    if not isinstance(hook_output, dict):
        return ""

    context = hook_output.get("additionalContext") or hook_output.get("additional_context")
    if isinstance(context, str):
        return context.strip()
    return ""


def extract_session_log_entries(body: bytes) -> list[dict[str, Any]]:
    """Return cytSessionLog entries from hook response body."""
    if not body.strip():
        return []
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return []
    if not isinstance(data, dict):
        return []
    raw = data.get("cytSessionLog")
    if not isinstance(raw, list):
        return []
    return [item for item in raw if isinstance(item, dict)]


def extract_cyt_agent(body: bytes) -> str | None:
    if not body.strip():
        return None
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("cytAgent")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


def hook_stdout_bytes_for_agent(body: bytes) -> bytes:
    """Strip cytSessionLog/cytAgent/cytPhaseTiming; return agent-visible hook stdout JSON."""
    if not body.strip():
        return body
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return body
    if not isinstance(data, dict):
        return body

    hook_output = data.get("hookSpecificOutput")
    if hook_output is None:
        return body
    return json.dumps({"hookSpecificOutput": hook_output}, separators=(",", ":")).encode()


def extract_phase_timing(body: bytes) -> dict[str, Any] | None:
    """Return cytPhaseTiming from hook stdout when present."""
    if not body.strip():
        return None
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return None
    if not isinstance(data, dict):
        return None
    raw = data.get("cytPhaseTiming")
    return raw if isinstance(raw, dict) else None


def format_phase_timing_verbose(timing: dict[str, Any]) -> str:
    lines = [f"cyt-client: phase timing total={timing.get('total_ms', 0)}ms"]
    for phase in timing.get("phases", []):
        if not isinstance(phase, dict):
            continue
        name = phase.get("name", "?")
        elapsed = phase.get("elapsed_ms", 0)
        meta = phase.get("meta")
        if meta:
            lines.append(f"  - {name}: {elapsed}ms {meta}")
        else:
            lines.append(f"  - {name}: {elapsed}ms")
    return "\n".join(lines)


def extract_rules_merge_sections(body: bytes) -> bool:
    """Return True when hook stdout requests merging rules sections (combined inject)."""
    if not body.strip():
        return False
    try:
        data = json.loads(body)
    except json.JSONDecodeError:
        return False
    if not isinstance(data, dict):
        return False

    hook_output = data.get("hookSpecificOutput")
    if not isinstance(hook_output, dict):
        return False

    raw = hook_output.get("cytRulesMergeSections")
    if isinstance(raw, bool):
        return raw
    if isinstance(raw, str):
        return raw.strip().casefold() in {"1", "true", "yes", "on"}
    return False


def _inside_git_work_tree(workspace: Path) -> bool:
    """True when *workspace* holds ``.git`` or sits below a (non-home) repository."""
    try:
        if (workspace / ".git").exists():
            return True
    except OSError:
        return False
    root = canonical_workspace_root(workspace)
    return _workspace_dedupe_key(root) != _workspace_dedupe_key(_resolved_path(workspace))


def ensure_gitignore_entry(workspace: Path, rel_path: str = GITIGNORE_ENTRY) -> None:
    """Add *rel_path* (POSIX separators, relative to *workspace*) to ``workspace/.gitignore``.

    Applies when *workspace* is a git root (``.git`` dir or file: worktree /
    submodule) or a subfolder of a git work tree: a nested ``.gitignore`` there is
    valid git and keeps the entry relative to the folder Cursor opened. A backslash
    variant of the same entry written by older versions is rewritten in place.
    """
    if not _inside_git_work_tree(workspace):
        return

    gitignore_path = workspace / ".gitignore"
    line = rel_path.strip().replace("\\", "/")
    if not line:
        return

    if gitignore_path.is_file():
        existing = gitignore_path.read_text(encoding="utf-8")
        lines = existing.splitlines()
        if any(entry.strip() == line for entry in lines):
            return
        legacy = [i for i, entry in enumerate(lines) if entry.strip().replace("\\", "/") == line]
        if legacy:
            lines[legacy[0]] = line
            for index in reversed(legacy[1:]):
                del lines[index]
            trailing = "\n" if existing.endswith("\n") else ""
            gitignore_path.write_text("\n".join(lines) + trailing, encoding="utf-8")
            return
        suffix = "" if existing.endswith("\n") or not existing else "\n"
        gitignore_path.write_text(f"{existing}{suffix}{line}\n", encoding="utf-8")
        return

    gitignore_path.write_text(f"{line}\n", encoding="utf-8")


def delete_cursor_rules_file(workspace: Path, *, force: bool = False) -> bool:
    """Delete the rules file if present. Return True when a file was removed."""
    if not force and not cursor_rules_file_enabled():
        return False
    if not is_valid_workspace_root(workspace):
        return False

    path = rules_file_path(workspace)
    if not path.is_file():
        return False
    path.unlink()
    return True


def reset_cursor_rules_file_to_placeholder(workspace: Path) -> bool:
    """Write frontmatter-only placeholder; return True when disk state changed."""
    if not cursor_rules_file_enabled() or not is_valid_workspace_root(workspace):
        return False

    path = rules_file_path(workspace)
    new_content = build_rules_mdc_placeholder()
    if path.is_file():
        existing = path.read_text(encoding="utf-8")
        if existing == new_content:
            return False
    else:
        path.parent.mkdir(parents=True, exist_ok=True)

    path.write_text(new_content, encoding="utf-8")
    if gitignore_entry := _gitignore_entry_for_rules_path(workspace, path):
        ensure_gitignore_entry(workspace, rel_path=gitignore_entry)
    return True


def read_cursor_rules_injection(workspace: Path) -> str:
    """Read rules file body if present without modifying disk state."""
    if not cursor_rules_file_enabled() or not is_valid_workspace_root(workspace):
        return ""

    path = rules_file_path(workspace)
    if not path.is_file():
        return ""

    content = path.read_text(encoding="utf-8")
    body = _strip_rules_mdc_frontmatter(content)
    return body.strip() if body else ""


def consume_cursor_rules_injection(workspace: Path) -> str:
    """Read rules file body if present, delete the file immediately, return stripped injection."""
    prior = read_cursor_rules_injection(workspace)
    if prior:
        delete_cursor_rules_file(workspace)
    return prior


def sync_cursor_rules_file(
    workspace: Path,
    injection: str,
    *,
    merge_sections: bool = False,
) -> bool:
    """Write rules injection or reset to lifecycle placeholder. Return True when disk state changed."""
    if not cursor_rules_file_enabled() or not is_valid_workspace_root(workspace):
        return False

    path = rules_file_path(workspace)
    if not injection.strip() or not is_substantive_rules_injection(injection.strip()):
        return reset_cursor_rules_file_to_placeholder(workspace)

    prior_body = ""
    if merge_sections and path.is_file():
        prior_body = _strip_rules_mdc_frontmatter(path.read_text(encoding="utf-8"))

    full_injection = (
        merge_rules_injection(prior_body, injection) if merge_sections else injection.strip()
    )
    new_content = build_rules_mdc(full_injection)
    if path.is_file():
        existing = path.read_text(encoding="utf-8")
        if existing == new_content:
            return False

    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new_content, encoding="utf-8")
    if gitignore_entry := _gitignore_entry_for_rules_path(workspace, path):
        ensure_gitignore_entry(workspace, rel_path=gitignore_entry)
    return True
