"""Session health cache for MCPC hook injection."""

from __future__ import annotations

import copy
import hashlib
import logging
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Any, cast

from cyt.mcpc.cli import restart_mcpc_session, run_mcpc_json
from cyt.mcpc.runtime import connection_health_flapping_settings, load_config
from cyt.mcpc.session_flapping import (
    clear_flapping_cache,
    flapping_policy_from_config,
    flapping_snapshot_fields,
    flapping_state_to_disk,
    gated_sessions,
    load_flapping_state_from_disk,
    update_flapping_states,
)

logger = logging.getLogger(__name__)

_LIVE_STATUS = "live"
_TRANSIENT_STATUSES = frozenset({"connecting", "reconnecting"})
# Restarting cannot fix these: the user has to run ``mcpc login`` first.
_AUTH_STATUSES = frozenset(
    {"unauthorized", "unauthenticated", "forbidden", "auth_required", "needs_auth", "needs_login"},
)
_AUTH_DETAIL_RE = re.compile(
    r"\b401\b|unauthori[sz]ed|unauthenticated|oauth|login required|invalid[_ ]token"
    r"|token (?:has |is )?expired",
    re.IGNORECASE,
)
_AUTH_DETAIL_KEYS = ("error", "lastError", "last_error", "message", "statusMessage", "reason")
_RESTART_BACKOFF_BASE_SECONDS = 5.0
_RESTART_BACKOFF_MAX_SECONDS = 300.0

_health_lock = threading.Lock()
_health_states: dict[str, SessionHealthSnapshot] = {}
_permissive_filter_logged: set[str] = set()
_restart_backoff: dict[tuple[str, str], _RestartBackoff] = {}
_login_hint_logged: set[tuple[str, str]] = set()
_debug_disk_enabled = False


@dataclass(frozen=True)
class SessionKey:
    name: str


@dataclass
class SessionHealthSnapshot:
    sessions: dict[SessionKey, dict[str, Any]] = field(default_factory=dict)
    live_sessions: set[SessionKey] = field(default_factory=set)
    updated_at: float = 0.0
    loaded: bool = False
    auth_required: set[SessionKey] = field(default_factory=set)


@dataclass
class _RestartBackoff:
    attempts: int = 0
    next_attempt_at: float = 0.0


def set_mcpc_debug_disk(enabled: bool) -> None:
    global _debug_disk_enabled
    _debug_disk_enabled = enabled


def debug_disk_enabled() -> bool:
    return _debug_disk_enabled


def clear_session_health_cache() -> None:
    with _health_lock:
        _health_states.clear()
        _permissive_filter_logged.clear()
        _restart_backoff.clear()
        _login_hint_logged.clear()
    clear_flapping_cache()


def session_key_from_dict(session: dict[str, Any]) -> SessionKey | None:
    name = str(session.get("name") or "").strip()
    if not name:
        return None
    return SessionKey(name=name)


def session_key_from_tool(tool: dict[str, Any]) -> SessionKey | None:
    name = str(tool.get("mcpc_session") or "").strip()
    if not name:
        return None
    return SessionKey(name=name)


def sessions_list_to_dict(sessions: list[dict[str, Any]]) -> dict[SessionKey, dict[str, Any]]:
    result: dict[SessionKey, dict[str, Any]] = {}
    for session in sessions:
        key = session_key_from_dict(session)
        if key is None:
            continue
        result[key] = session
    return result


def build_live_sessions(
    sessions: dict[SessionKey, dict[str, Any]] | list[dict[str, Any]],
) -> set[SessionKey]:
    if isinstance(sessions, list):
        sessions = sessions_list_to_dict(sessions)
    live: set[SessionKey] = set()
    for key, session in sessions.items():
        if _session_is_live(session):
            live.add(key)
    return live


def sessions_fingerprint(sessions: dict[SessionKey, dict[str, Any]]) -> str:
    keys = sorted(key.name for key in sessions)
    payload = "\n".join(keys)
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def eligible_sessions(
    *,
    live_sessions: set[SessionKey],
    gated_sessions: set[SessionKey],
) -> set[SessionKey]:
    return live_sessions - gated_sessions


def _session_is_live(session: dict[str, Any]) -> bool:
    return str(session.get("status") or "").strip().lower() == _LIVE_STATUS


def _sessions_raw_from_payload(payload: object | None) -> list[dict[str, Any]]:
    if not isinstance(payload, dict):
        return []
    payload_dict = cast(dict[str, Any], payload)
    raw = payload_dict.get("sessions")
    if not isinstance(raw, list):
        return []
    return [cast(dict[str, Any], item) for item in raw if isinstance(item, dict)]


def session_needs_login(session: dict[str, Any]) -> bool:
    """True when a non-live session is waiting for ``mcpc login`` (restart cannot fix it)."""
    status = str(session.get("status") or "").strip().lower()
    if status == _LIVE_STATUS or status in _TRANSIENT_STATUSES:
        return False
    if status in _AUTH_STATUSES:
        return True
    return any(
        _AUTH_DETAIL_RE.search(str(session.get(key) or "")) is not None for key in _AUTH_DETAIL_KEYS
    )


def _session_server_url(session: dict[str, Any]) -> str:
    server = session.get("server")
    if isinstance(server, dict):
        server = cast(dict[str, Any], server).get("url")
    text = str(server or session.get("url") or session.get("target") or "").strip()
    return text if text.startswith(("http://", "https://")) else ""


def mcpc_login_hint(session: dict[str, Any]) -> str:
    """Return the user-facing fix for a session that needs authentication."""
    name = str(session.get("name") or "").strip() or "@session"
    target = _session_server_url(session) or "<server-url>"
    return (
        f"mcpc session {name} needs authentication. "
        f"Run: mcpc login {target}   then: mcpc {name} restart"
    )


def sessions_needing_login(sessions_raw: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        session
        for session in sessions_raw
        if str(session.get("name") or "").strip() and session_needs_login(session)
    ]


def _sessions_needing_restart(sessions_raw: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for session in sessions_raw:
        status = str(session.get("status") or "").strip().lower()
        if status == _LIVE_STATUS or status in _TRANSIENT_STATUSES:
            continue
        if session_needs_login(session):
            continue
        name = str(session.get("name") or "").strip()
        if name:
            names.append(name)
    return names


def restart_non_live_sessions(
    executable: str,
    sessions_raw: list[dict[str, Any]],
    *,
    quiet: bool = False,
) -> None:
    """Attempt ``mcpc --json @session restart`` for sessions that are not live."""
    for name in _sessions_needing_restart(sessions_raw):
        restart_mcpc_session(executable, name, quiet=quiet)


def _restart_due_sessions(
    slug: str,
    sessions_raw: list[dict[str, Any]],
    *,
    now: float,
) -> list[str]:
    """Return non-live sessions whose restart backoff has elapsed (and arm the next delay).

    The first restart is immediate; a session that stays down is retried after 5 s, 10 s,
    20 s ... up to 5 minutes, instead of on every health poll.
    """
    names = _sessions_needing_restart(sessions_raw)
    # Backoff resets only once a session is live (or gone): a restart usually moves it to
    # "connecting" for a poll or two before it fails again, which must not reset it.
    not_live = {
        str(session.get("name") or "").strip()
        for session in sessions_raw
        if str(session.get("status") or "").strip().lower() != _LIVE_STATUS
    }
    due: list[str] = []
    with _health_lock:
        for key in [key for key in _restart_backoff if key[0] == slug and key[1] not in not_live]:
            del _restart_backoff[key]
        for name in names:
            backoff = _restart_backoff.setdefault((slug, name), _RestartBackoff())
            if now < backoff.next_attempt_at:
                continue
            backoff.attempts += 1
            delay = _RESTART_BACKOFF_BASE_SECONDS * 2.0 ** min(backoff.attempts - 1, 16)
            backoff.next_attempt_at = now + min(_RESTART_BACKOFF_MAX_SECONDS, delay)
            due.append(name)
    return due


def _log_login_hints_once(slug: str, sessions_raw: list[dict[str, Any]]) -> set[SessionKey]:
    needing = sessions_needing_login(sessions_raw)
    names = {str(session.get("name") or "").strip() for session in needing}
    fresh: list[dict[str, Any]] = []
    with _health_lock:
        for key in [key for key in _login_hint_logged if key[0] == slug and key[1] not in names]:
            _login_hint_logged.discard(key)
        for session in needing:
            key = (slug, str(session.get("name") or "").strip())
            if key not in _login_hint_logged:
                _login_hint_logged.add(key)
                fresh.append(session)
    for session in fresh:
        logger.warning("%s", mcpc_login_hint(session))
    return {SessionKey(name=name) for name in names}


def filter_catalog_by_session_health(
    tools: list[dict[str, Any]],
    slug: str,
    *,
    config: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    snapshot = snapshot_health_for_catalog(slug)
    if snapshot is None or not snapshot.loaded:
        _log_permissive_filter_once(slug)
        return tools
    cfg = config or load_config()
    policy = flapping_policy_from_config(connection_health_flapping_settings(cfg))
    gated = gated_sessions(slug, policy=policy)
    filtered: list[dict[str, Any]] = []
    for tool in tools:
        key = session_key_from_tool(tool)
        if key is None:
            continue
        if key in gated:
            continue
        if key not in snapshot.live_sessions:
            continue
        filtered.append(tool)
    return filtered


def snapshot_health_for_catalog(slug: str) -> SessionHealthSnapshot | None:
    with _health_lock:
        snapshot = _health_states.get(slug)
        if snapshot is None:
            return None
        return SessionHealthSnapshot(
            sessions=copy.deepcopy(snapshot.sessions),
            live_sessions=set(snapshot.live_sessions),
            updated_at=snapshot.updated_at,
            loaded=snapshot.loaded,
            auth_required=set(snapshot.auth_required),
        )


def session_health_snapshot_fields(
    slug: str,
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    snapshot = snapshot_health_for_catalog(slug)
    cfg = config or load_config()
    policy = flapping_policy_from_config(connection_health_flapping_settings(cfg))
    fields: dict[str, Any] = {
        "mcpc_catalog_slug": slug,
        "session_health_loaded": bool(snapshot and snapshot.loaded),
    }
    if snapshot is not None and snapshot.loaded:
        fields["live_session_count"] = len(snapshot.live_sessions)
        fields["tracked_session_count"] = len(snapshot.sessions)
        if snapshot.auth_required:
            fields["auth_required_sessions"] = sorted(key.name for key in snapshot.auth_required)
            fields["auth_required_hint"] = (
                "run `mcpc login <server-url>` then `mcpc @session restart`"
            )
    fields.update(flapping_snapshot_fields(slug, policy=policy))
    return fields


def health_snapshot_to_disk(
    snapshot: SessionHealthSnapshot,
    *,
    slug: str,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    cfg = config or load_config()
    policy = flapping_policy_from_config(connection_health_flapping_settings(cfg))
    flapping_block = flapping_state_to_disk(slug, policy=policy)
    sessions_block: dict[str, Any] = {}
    for key, session in sorted(snapshot.sessions.items(), key=lambda item: item[0].name):
        sessions_block[key.name] = {
            "status": str(session.get("status") or "unknown"),
        }
    payload: dict[str, Any] = {"sessions": sessions_block}
    if flapping_block:
        payload["flapping"] = flapping_block
    return payload


def apply_health_snapshot(slug: str, snapshot: SessionHealthSnapshot) -> None:
    with _health_lock:
        _health_states[slug] = snapshot


def refresh_session_health(
    *,
    executable: str,
    slug: str,
    config: dict[str, Any] | None = None,
    quiet: bool = False,
) -> SessionHealthSnapshot:
    cfg = config or load_config()
    payload = run_mcpc_json(executable, [], quiet=quiet)
    sessions_raw = _sessions_raw_from_payload(payload)
    due = _restart_due_sessions(slug, sessions_raw, now=time.monotonic())
    if due:
        for name in due:
            restart_mcpc_session(executable, name, quiet=quiet)
        payload = run_mcpc_json(executable, [], quiet=quiet)
        sessions_raw = _sessions_raw_from_payload(payload)
    auth_required = _log_login_hints_once(slug, sessions_raw)

    sessions = sessions_list_to_dict(sessions_raw)
    live = build_live_sessions(sessions)
    policy = flapping_policy_from_config(connection_health_flapping_settings(cfg))
    update_flapping_states(slug, sessions_raw, policy=policy)

    snapshot = SessionHealthSnapshot(
        sessions=sessions,
        live_sessions=live,
        updated_at=time.monotonic(),
        loaded=True,
        auth_required=auth_required,
    )
    apply_health_snapshot(slug, snapshot)
    return snapshot


def load_session_health_from_disk(
    slug: str,
    payload: dict[str, Any] | None,
    *,
    config: dict[str, Any] | None = None,
) -> None:
    if not payload:
        return
    cfg = config or load_config()
    policy = flapping_policy_from_config(connection_health_flapping_settings(cfg))
    flapping_raw = payload.get("flapping")
    if isinstance(flapping_raw, dict):
        load_flapping_state_from_disk(slug, flapping_raw, policy=policy)

    raw_sessions = payload.get("sessions")
    if not isinstance(raw_sessions, dict):
        return
    sessions: dict[SessionKey, dict[str, Any]] = {}
    for name, item in raw_sessions.items():
        if not isinstance(item, dict):
            continue
        key = SessionKey(name=str(name).strip())
        if not key.name:
            continue
        sessions[key] = {"name": key.name, "status": str(item.get("status") or "unknown")}
    snapshot = SessionHealthSnapshot(
        sessions=sessions,
        live_sessions=build_live_sessions(sessions),
        updated_at=time.monotonic(),
        loaded=True,
    )
    apply_health_snapshot(slug, snapshot)


def session_fingerprint_for_slug(slug: str) -> str:
    snapshot = snapshot_health_for_catalog(slug)
    if snapshot is None or not snapshot.loaded:
        return ""
    return sessions_fingerprint(snapshot.sessions)


def _log_permissive_filter_once(slug: str) -> None:
    with _health_lock:
        if slug in _permissive_filter_logged:
            return
        _permissive_filter_logged.add(slug)
    logger.debug("mcpc session health not loaded slug=%s; permissive catalog filter", slug)


def eligible_session_names(slug: str, *, config: dict[str, Any] | None = None) -> set[str]:
    snapshot = snapshot_health_for_catalog(slug)
    cfg = config or load_config()
    policy = flapping_policy_from_config(connection_health_flapping_settings(cfg))
    gated = gated_sessions(slug, policy=policy)
    if snapshot is None or not snapshot.loaded:
        return set()
    eligible = eligible_sessions(live_sessions=snapshot.live_sessions, gated_sessions=gated)
    return {key.name for key in eligible}
