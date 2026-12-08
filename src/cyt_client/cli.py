"""``cyt-client`` entry point: stdin JSON → POST /hook/connect → stdout injection."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import time
import traceback
from pathlib import Path
from typing import Any

from cyt_client.agent import (
    CLAUDE_PROJECT_DIR_ENV,
    infer_harness_agent,
    looks_like_cursor_payload,
)
from cyt_client.compat import ensure_utf8_stdio
from cyt_client.config import inject_via_for_agent, verify_only_mode
from cyt_client.cursor import (
    format_cursor_continue,
    format_cursor_post_tool_stdout,
    format_cursor_stdout,
    is_cursor_hook_payload,
    is_session_end_event,
    is_session_start_event,
)
from cyt_client.pairing import repair_pairing
from cyt_client.port import (
    clear_hook_url_cache,
    find_hook_server_port_excluding,
    hook_url_for_port,
    resolve_hook_url,
)
from cyt_client.rules_file import (
    PRIMARY_PINNED_KEY,
    delete_cursor_rules_file,
    extract_additional_context,
    extract_cyt_agent,
    extract_phase_timing,
    extract_rules_merge_sections,
    extract_session_log_entries,
    extract_verify_only_flag,
    format_phase_timing_verbose,
    hook_stdout_bytes_for_agent,
    is_substantive_rules_injection,
    is_valid_workspace_root,
    read_prior_rules_injection_for_hook,
    reset_cursor_rules_file_to_placeholder,
    rules_workspace_from_payload,
    set_rules_file_rel_path,
    should_preserve_rules_injection_on_lifecycle,
    sync_cursor_rules_file,
    workspace_path_string,
)
from cyt_client.session_capture import (
    is_post_tool_capture_event,
    is_prompt_submit_event,
    persist_cyt_mcp_search_result,
    persist_turn_to_session_log,
)
from cyt_client.session_compaction import (
    is_pre_compact_event,
    persist_compaction_to_session_log,
)
from cyt_client.session_pre_tool_exposure import persist_pre_tool_deny_exposure
from cyt_client.sessions import (
    append_resource_entries,
    append_session_log,
    append_skill_entries,
    append_tool_catalog_entries,
    append_tool_entries,
    cleanup_stale_session_logs,
    session_id_from_payload,
    session_log_path,
    sessions_dir_for_payload,
)
from cyt_client.skip import hook_skip_enabled
from cyt_client.tool_gate import (
    extract_gated_tool_use_feedback,
    format_claude_deny,
    format_codex_deny,
    format_cursor_deny,
    is_before_read_file_event,
    is_pre_tool_event,
    validate_pre_tool_call,
)
from cyt_client.transcript import enrich_hook_payload
from cyt_client.transport import post_hook_inject

_verbose = False
_debug = False
_fresh_hook = False


def _parse_client_flags(argv: list[str] | None = None) -> tuple[bool, bool, bool, str | None]:
    parser = argparse.ArgumentParser(prog="cyt-client", add_help=False)
    parser.add_argument("--verbose", action="store_true")
    parser.add_argument("--debug", action="store_true")
    parser.add_argument(
        "--fresh",
        action="store_true",
        help="Ignore existing .cursor/rules/cyt-injection.mdc for this hook call (CLI testing)",
    )
    parser.add_argument(
        "--rule",
        metavar="PATH",
        help="Cursor rules file path (relative to workspace); default: .cursor/rules/cyt-injection.mdc",
    )
    args, _unknown = parser.parse_known_args(argv)
    fresh = bool(args.fresh) or _env_flag("CYT_CLI_FRESH_HOOK")
    # CYT_HOOK_DEBUG=1 is the documented alias of --debug (setup wizard, gate docs).
    debug = bool(args.debug) or _env_flag("CYT_HOOK_DEBUG")
    return bool(args.verbose), debug, fresh, args.rule


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().casefold() in {"1", "true", "yes", "on"}


def _stderr_safe(text: str) -> str:
    """Escape characters stderr's codec cannot carry (cp1252 on Windows) instead of failing."""
    encoding = getattr(sys.stderr, "encoding", None) or "utf-8"
    try:
        return text.encode(encoding, errors="backslashreplace").decode(encoding)
    except (LookupError, UnicodeError):
        return text.encode("ascii", errors="backslashreplace").decode("ascii")


def _verbose_log(message: str) -> None:
    if _verbose:
        print(message, file=sys.stderr, flush=True)


def _verbose_exception(context: str) -> None:
    if not _verbose:
        return
    print(f"cyt-client: {context}", file=sys.stderr, flush=True)
    traceback.print_exc(file=sys.stderr)


def _parse_payload(raw: bytes) -> dict | None:
    if not raw.strip():
        return None
    try:
        payload = json.loads(raw)
    except json.JSONDecodeError:
        return None
    if not isinstance(payload, dict):
        return None
    return payload


def _claude_project_dir() -> str | None:
    """``CLAUDE_PROJECT_DIR`` when it is an absolute existing directory (not a template)."""
    raw = os.environ.get(CLAUDE_PROJECT_DIR_ENV, "").strip()
    if not raw or (raw.startswith("${") and raw.endswith("}")):
        return None
    path = Path(raw)
    try:
        if not path.is_absolute() or not path.is_dir():
            return None
    except OSError:
        return None
    return raw


def _apply_claude_project_dir(raw: bytes, payload: dict | None) -> bytes:
    """Claude Code: pin the project dir as the primary workspace root.

    Claude's hook ``cwd`` follows the agent's ``cd``; ``CLAUDE_PROJECT_DIR`` is the
    folder the session was opened in. When the payload carries no ``workspace_roots``,
    add it so the primary root stays the project while ``cwd`` remains an extra root.
    Runs once, where stdin is read (the daemon's env is not per-session). Returns the
    bytes to forward (re-serialized only when the payload changed).
    """
    if payload is None:
        return raw
    nested = payload.get("payload")
    layers = [payload, nested] if isinstance(nested, dict) else [payload]
    if any(layer.get("workspace_roots") for layer in layers):
        return raw
    if _effective_agent(payload) != "claude":
        return raw
    project_dir = _claude_project_dir()
    if project_dir is None:
        return raw
    payload["workspace_roots"] = [project_dir]
    payload[PRIMARY_PINNED_KEY] = True
    return json.dumps(payload).encode()


def _write_hook_stdout(body: bytes, *, cursor_output: bool) -> None:
    agent_body = hook_stdout_bytes_for_agent(body)
    if cursor_output:
        print(format_cursor_stdout(agent_body.decode()), flush=True)
        return
    if agent_body:
        sys.stdout.buffer.write(agent_body)
        sys.stdout.flush()


def _emit_cursor_continue() -> None:
    print(format_cursor_continue(), flush=True)


def _should_emit_cursor_continue_on_skip(
    payload: dict | None,
    *,
    cursor_output: bool,
) -> bool:
    if cursor_output:
        return True
    if os.environ.get("CYT_LAUNCH_AGENT", "").strip().lower() == "cursor":
        return True
    return payload is not None and looks_like_cursor_payload(payload)


def _emit_cursor_hook_stdout(body: bytes) -> None:
    print(format_cursor_stdout(hook_stdout_bytes_for_agent(body).decode()), flush=True)


def _workspace_for_cursor_hook(payload: dict) -> Path | None:
    """Folder holding the Cursor rules file (a folder Cursor actually opened)."""
    workspace = rules_workspace_from_payload(payload)
    if workspace is None:
        return None
    if not is_valid_workspace_root(workspace):
        label = workspace_path_string(payload) or str(workspace)
        _verbose_log(f"cyt-client: invalid workspace root: {label}")
        return None
    return workspace


def _resolve_hook_url_for_submit(*, retries: int = 20, delay_seconds: float = 0.25) -> str | None:
    """Resolve hook URL with brief retries (sessionStart may still be starting the daemon)."""
    for attempt in range(retries):
        hook_url = resolve_hook_url()
        if hook_url is not None:
            if attempt:
                _verbose_log(f"cyt-client: hook server available after {attempt + 1} attempt(s)")
            return hook_url
        if attempt + 1 < retries:
            time.sleep(delay_seconds)
            clear_hook_url_cache()
    return None


def _post_hook_inject_resilient(
    hook_url: str,
    payload_bytes: bytes,
) -> tuple[int, bytes, str] | None:
    try:
        status, body = post_hook_inject(hook_url, payload_bytes, debug=_debug)
    except ConnectionError as exc:
        _verbose_log(f"cyt-client: hook server connection failed: {exc}")
        return None

    if status < 400:
        return status, body, hook_url

    excluded_port = None
    if match := re.search(r":(\d+)/", hook_url):
        try:
            excluded_port = int(match.group(1))
        except ValueError:
            excluded_port = None
    clear_hook_url_cache()
    fallback_port = find_hook_server_port_excluding(excluded_port)
    if fallback_port is not None:
        fallback_url = hook_url_for_port(fallback_port)
        if fallback_url != hook_url:
            _verbose_log(
                f"cyt-client: hook server returned HTTP {status}; retrying {fallback_url}",
            )
            try:
                status, body = post_hook_inject(fallback_url, payload_bytes, debug=_debug)
                return status, body, fallback_url
            except ConnectionError as exc:
                _verbose_log(f"cyt-client: hook server connection failed: {exc}")
                return None

    return status, body, hook_url


def _hook_url_port(hook_url: str) -> int | None:
    if match := re.search(r":(\d+)/", hook_url):
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def _recover_hook_inject_on_empty_context(
    hook_url: str,
    payload_bytes: bytes,
    *,
    force_rules_refresh: bool,
) -> tuple[int, bytes, str] | None:
    """Retry on another hook port or restart daemon when injection is unexpectedly empty."""
    if not force_rules_refresh:
        return None

    excluded_port = _hook_url_port(hook_url)
    clear_hook_url_cache()
    fallback_port = find_hook_server_port_excluding(excluded_port)
    if fallback_port is not None:
        fallback_url = hook_url_for_port(fallback_port)
        if fallback_url != hook_url:
            _verbose_log(
                f"cyt-client: empty hook injection; retrying alternate hook server {fallback_url}",
            )
            retry = _post_hook_inject_resilient(fallback_url, payload_bytes)
            if retry is not None and extract_additional_context(retry[1]).strip():
                return retry

    _verbose_log("cyt-client: empty hook injection; restarting hook daemon and retrying")
    try:
        from cyt_client.hook_invocation import restart_hook_daemon_unattended

        restart_hook_daemon_unattended(verbose=_verbose)
    except Exception:
        _verbose_exception("hook daemon restart after empty injection failed")
        return None

    clear_hook_url_cache()
    recovered_url = _resolve_hook_url_for_submit()
    if recovered_url is None:
        return None
    retry = _post_hook_inject_resilient(recovered_url, payload_bytes)
    if retry is not None and extract_additional_context(retry[1]).strip():
        return retry
    return None


def _persist_session_log_response(payload: dict, body: bytes) -> None:
    entries = extract_session_log_entries(body)
    if not entries:
        return
    path = session_log_path(payload)
    if path is None:
        return
    agent = extract_cyt_agent(body)
    deduped_kinds = frozenset({"tool", "skill", "resource", "tool_catalog"})
    tool_entries = [entry for entry in entries if entry.get("kind") == "tool"]
    skill_entries = [entry for entry in entries if entry.get("kind") == "skill"]
    resource_entries = [entry for entry in entries if entry.get("kind") == "resource"]
    catalog_entries = [entry for entry in entries if entry.get("kind") == "tool_catalog"]
    other_entries = [entry for entry in entries if entry.get("kind") not in deduped_kinds]
    try:
        if tool_entries:
            append_tool_entries(path, tool_entries, agent=agent)
        if skill_entries:
            append_skill_entries(path, skill_entries, agent=agent)
        if resource_entries:
            append_resource_entries(path, resource_entries, agent=agent)
        if catalog_entries:
            append_tool_catalog_entries(path, catalog_entries, agent=agent)
        if other_entries:
            append_session_log(path, other_entries, agent=agent)
    except OSError as exc:
        _verbose_log(f"cyt-client: failed to append session log: {exc}")


def _rules_lifecycle_applies(payload: dict) -> bool:
    """Rules-file lifecycle writes (and ``.gitignore`` edits) are Cursor-only."""
    return _effective_agent(payload) == "cursor"


def _sync_cursor_rules_for_lifecycle(payload: dict) -> None:
    """Verify-only: remove rules file. Otherwise: reset to session placeholder."""
    if not _rules_lifecycle_applies(payload):
        return
    workspace = rules_workspace_from_payload(payload)
    if workspace is None or not is_valid_workspace_root(workspace):
        return
    if _verify_only_for_agent(payload):
        delete_cursor_rules_file(workspace, force=True)
    elif should_preserve_rules_injection_on_lifecycle(payload, workspace):
        return
    else:
        reset_cursor_rules_file_to_placeholder(workspace)


def _handle_pre_compact(payload: dict, *, cursor_output: bool) -> None:
    if _verify_only_for_agent(payload):
        if cursor_output:
            _emit_cursor_continue()
        return
    try:
        persist_compaction_to_session_log(payload)
    except OSError as exc:
        _verbose_log(f"cyt-client: failed to persist compaction: {exc}")
    workspace = rules_workspace_from_payload(payload)
    if (
        _rules_lifecycle_applies(payload)
        and workspace is not None
        and is_valid_workspace_root(workspace)
    ):
        reset_cursor_rules_file_to_placeholder(workspace)
    if cursor_output:
        _emit_cursor_continue()


def _handle_post_tool_capture(payload: dict, *, cursor_output: bool) -> None:
    try:
        persist_cyt_mcp_search_result(payload)
    except OSError as exc:
        _verbose_log(f"cyt-client: failed to persist search result: {exc}")
    try:
        from cyt_client.tool_examples_capture import notify_tool_examples_capture

        notify_tool_examples_capture(payload)
    except Exception as exc:
        _verbose_log(f"cyt-client: failed to record tool examples: {exc}")
    try:
        from cyt_client.config import tier_tool_capture_via_hooks
        from cyt_client.tier_feedback import notify_tool_used_feedback
        from cyt_client.tool_gate import extract_post_tool_tier_feedback

        if tier_tool_capture_via_hooks():
            tier_feedback = extract_post_tool_tier_feedback(payload)
            if tier_feedback is not None:
                notify_tool_used_feedback(payload, **tier_feedback)
    except Exception as exc:
        _verbose_log(f"cyt-client: failed to record post-tool tier feedback: {exc}")
    if cursor_output:
        print(format_cursor_post_tool_stdout(), flush=True)


def _pre_tool_name_from_payload(payload: dict) -> str:
    for key in ("tool_name", "toolName", "tool", "name"):
        raw = payload.get(key)
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    tool_input = payload.get("tool_input")
    if isinstance(tool_input, dict):
        nested = tool_input.get("name") or tool_input.get("tool_name")
        if isinstance(nested, str) and nested.strip():
            return nested.strip()
    return "?"


def _handle_before_read_file(payload: dict) -> None:
    from cyt_client.agent_interceptor import handle_before_read_file_intercept

    print(handle_before_read_file_intercept(payload), flush=True)


def _handle_pre_tool(payload: dict, *, cursor_output: bool) -> None:
    from cyt_client.agent_interceptor import handle_read_intercept
    from cyt_client.cursor import format_pre_tool_allow
    from cyt_client.transport import post_hook_inject

    intercept_stdout = handle_read_intercept(payload, post_hook_inject=post_hook_inject)
    if intercept_stdout is not None:
        # Empty for Claude/Codex when there is nothing to deny or rewrite: stay silent.
        if intercept_stdout:
            print(intercept_stdout, flush=True)
        return

    validation = validate_pre_tool_call(payload)
    agent = (
        infer_harness_agent(payload) or os.environ.get("CYT_LAUNCH_AGENT", "").strip() or "cursor"
    )
    if validation.allowed:
        from cyt_client.config import tier_tool_capture_via_hooks

        feedback = extract_gated_tool_use_feedback(payload)
        if feedback is not None and tier_tool_capture_via_hooks():
            from cyt_client.tier_feedback import notify_tool_used_feedback

            notify_tool_used_feedback(payload, **feedback)
        if cursor_output or agent == "cursor":
            print(format_pre_tool_allow(), flush=True)
        # Claude Code / Codex: no output. An explicit "allow" would skip the user's own
        # permission prompt (Claude) or is rejected without updatedInput (Codex).
        return
    try:
        persist_pre_tool_deny_exposure(payload, validation.exposure)
    except Exception as exc:
        # Best-effort bookkeeping: a failure here must never turn the deny into an allow.
        _verbose_log(f"cyt-client: failed to persist pre-tool deny exposure: {exc!r}")
    _emit_pre_tool_deny(payload, validation.reason, cursor_output=cursor_output)


def _emit_pre_tool_deny(payload: dict, reason: str, *, cursor_output: bool) -> None:
    """Print the deny in the agent's schema and exit 2 (always raises SystemExit)."""
    agent = infer_harness_agent(payload) or os.environ.get("CYT_LAUNCH_AGENT", "").strip()
    tool_label = _pre_tool_name_from_payload(payload)
    if cursor_output or agent == "cursor":
        stderr_reason = (reason.splitlines() or [""])[0]
        stdout = format_cursor_deny(reason)
    else:
        # Exit 2 blocks the call and the agent reads stderr as the reason, so the full
        # corrective text (available tools, correct definition) must be there too.
        stderr_reason = reason
        stdout = format_codex_deny(reason) if agent == "codex" else format_claude_deny(reason)
    try:
        print(
            _stderr_safe(f"cyt-client: preToolUse DENY tool={tool_label!r}: {stderr_reason}"),
            file=sys.stderr,
            flush=True,
        )
    except (OSError, ValueError) as exc:
        # A closed or legacy-codepage stderr (cp1252 console) must not undo the deny.
        _verbose_log(f"cyt-client: failed to write pre-tool deny reason to stderr: {exc!r}")
    print(stdout, flush=True)
    raise SystemExit(2)


def _effective_agent(payload: dict) -> str:
    agent = infer_harness_agent(payload) or os.environ.get("CYT_LAUNCH_AGENT", "").strip()
    return agent or "cursor"


def _verify_only_for_agent(payload: dict) -> bool:
    return verify_only_mode() and inject_via_for_agent(_effective_agent(payload)) in {
        "hook",
        "proxy",
    }


def _handle_session_start(payload: dict, *, cursor_output: bool) -> None:
    _sync_cursor_rules_for_lifecycle(payload)
    try:
        repair_pairing(payload, verbose=_verbose, session_start=True)
    except Exception:
        _verbose_exception("sessionStart pairing repair failed")
    if cursor_output:
        _emit_cursor_continue()


def _handle_session_end(payload: dict, *, cursor_output: bool) -> None:
    _sync_cursor_rules_for_lifecycle(payload)
    try:
        repair_pairing(payload, verbose=_verbose, session_start=False)
    except Exception:
        _verbose_exception("sessionEnd pairing repair failed")

    sessions_dir = sessions_dir_for_payload(payload)
    current_session_id = session_id_from_payload(payload)
    try:
        removed = cleanup_stale_session_logs(sessions_dir, current_session_id)
        if _verbose and removed:
            _verbose_log(f"cyt-client: removed {len(removed)} stale session log(s)")
    except OSError as exc:
        _verbose_log(f"cyt-client: failed to cleanup session logs: {exc}")

    if cursor_output:
        _emit_cursor_continue()


def _handle_cursor_before_submit(raw: bytes, payload: dict) -> None:  # noqa: C901
    workspace = _workspace_for_cursor_hook(payload)
    if workspace is None:
        _emit_cursor_continue()
        return

    agent = _effective_agent(payload)
    verify_only = _verify_only_for_agent(payload)
    if inject_via_for_agent(agent) == "proxy" and not verify_only_mode():
        prior_rules_injection, force_rules_refresh = read_prior_rules_injection_for_hook(
            workspace,
            payload,
        )
        payload_bytes = enrich_hook_payload(
            raw,
            rules_injection=prior_rules_injection,
            force_rules_refresh=force_rules_refresh,
        )
        if is_prompt_submit_event(payload):
            try:
                enriched = json.loads(payload_bytes)
                if isinstance(enriched, dict):
                    persist_turn_to_session_log(enriched)
                    from cyt_client.agent_interceptor import (
                        persist_skill_directories_to_session_log,
                    )

                    persist_skill_directories_to_session_log(enriched)
            except (json.JSONDecodeError, OSError) as exc:
                _verbose_log(f"cyt-client: failed to persist turn: {exc}")
        _emit_cursor_continue()
        return

    if verify_only_mode() and inject_via_for_agent(agent) == "proxy":
        _emit_cursor_continue()
        return

    prior_rules_injection, force_rules_refresh = (
        ("", False)
        if (_fresh_hook or verify_only)
        else read_prior_rules_injection_for_hook(workspace, payload)
    )
    payload_bytes = enrich_hook_payload(
        raw,
        rules_injection=prior_rules_injection,
        force_rules_refresh=force_rules_refresh,
    )
    if is_prompt_submit_event(payload) and not (
        verify_only_mode() and inject_via_for_agent(agent) == "hook"
    ):
        try:
            enriched = json.loads(payload_bytes)
            if isinstance(enriched, dict):
                persist_turn_to_session_log(enriched)
        except (json.JSONDecodeError, OSError) as exc:
            _verbose_log(f"cyt-client: failed to persist turn: {exc}")

    if verify_only_mode() and inject_via_for_agent(agent) == "hook":
        hook_url = resolve_hook_url()
        if hook_url is None:
            _verbose_log("cyt-client: hook server unavailable (verify-only)")
            _emit_cursor_continue()
            return
        result = _post_hook_inject_resilient(hook_url, payload_bytes)
        if result is None:
            _emit_cursor_continue()
            return
        status, body, _hook_url = result
        if status >= 400:
            _verbose_log(f"cyt-client: hook server returned HTTP {status}")
            _emit_cursor_continue()
            return
        if extract_verify_only_flag(body):
            _emit_cursor_hook_stdout(body)
            return
        _persist_session_log_response(payload, body)
        _emit_cursor_hook_stdout(body)
        return

    hook_url = _resolve_hook_url_for_submit()
    if hook_url is None:
        _verbose_log("cyt-client: hook server unavailable")
        if force_rules_refresh:
            reset_cursor_rules_file_to_placeholder(workspace)
        _emit_cursor_continue()
        return

    result = _post_hook_inject_resilient(hook_url, payload_bytes)
    if result is None:
        if force_rules_refresh:
            reset_cursor_rules_file_to_placeholder(workspace)
        _emit_cursor_continue()
        return
    status, body, active_hook_url = result

    if status >= 400:
        _verbose_log(f"cyt-client: hook server returned HTTP {status}")
        error_preview = body[:300].decode(errors="replace") if body else ""
        if error_preview:
            _verbose_log(f"cyt-client: hook error body: {error_preview}")
        if force_rules_refresh:
            reset_cursor_rules_file_to_placeholder(workspace)
        _emit_cursor_continue()
        return

    _persist_session_log_response(payload, body)

    if is_prompt_submit_event(payload):
        try:
            enriched = json.loads(payload_bytes)
            if isinstance(enriched, dict):
                from cyt_client.agent_interceptor import persist_skill_directories_to_session_log

                persist_skill_directories_to_session_log(enriched)
        except (json.JSONDecodeError, OSError) as exc:
            _verbose_log(f"cyt-client: failed to persist skill directories: {exc}")

    phase_timing = extract_phase_timing(body)
    if phase_timing:
        _verbose_log(format_phase_timing_verbose(phase_timing))

    injection = extract_additional_context(body)
    merge_sections = extract_rules_merge_sections(body)
    if not injection.strip() and force_rules_refresh:
        recovered = _recover_hook_inject_on_empty_context(
            active_hook_url,
            payload_bytes,
            force_rules_refresh=force_rules_refresh,
        )
        if recovered is not None:
            status, body, active_hook_url = recovered
            _persist_session_log_response(payload, body)
            injection = extract_additional_context(body)
            merge_sections = extract_rules_merge_sections(body)
    if not injection.strip():
        if is_substantive_rules_injection(prior_rules_injection):
            _verbose_log(
                "cyt-client: hook returned no additionalContext; "
                "resetting rules file to lifecycle placeholder (pre-exposure skip)",
            )
        else:
            _verbose_log(
                "cyt-client: hook returned no additionalContext; "
                "keeping session lifecycle placeholder",
            )
        reset_cursor_rules_file_to_placeholder(workspace)
        _emit_cursor_hook_stdout(body)
        return

    try:
        sync_cursor_rules_file(
            workspace,
            injection,
            merge_sections=merge_sections,
        )
    except OSError as exc:
        _verbose_log(f"cyt-client: failed to sync rules file: {exc}")
        _emit_cursor_continue()
        return

    _emit_cursor_hook_stdout(body)


def _maybe_persist_prompt_turn(payload_bytes: bytes, payload: dict[str, Any]) -> None:
    if not is_prompt_submit_event(payload):
        return
    agent = _effective_agent(payload)
    if verify_only_mode() and inject_via_for_agent(agent) == "hook":
        return
    try:
        enriched = json.loads(payload_bytes)
        if isinstance(enriched, dict):
            persist_turn_to_session_log(enriched)
            from cyt_client.agent_interceptor import persist_skill_directories_to_session_log

            persist_skill_directories_to_session_log(enriched)
    except (json.JSONDecodeError, OSError) as exc:
        _verbose_log(f"cyt-client: failed to persist turn: {exc}")


def _forward_hook_inject(
    hook_url: str,
    payload_bytes: bytes,
    payload: dict[str, Any],
    *,
    verify_only_response: bool,
) -> None:
    try:
        status, body = post_hook_inject(hook_url, payload_bytes, debug=_debug)
    except ConnectionError as exc:
        _verbose_log(f"cyt-client: hook server connection failed: {exc}")
        return

    if status >= 400:
        _verbose_log(f"cyt-client: hook server returned HTTP {status}")
        return

    if verify_only_response and extract_verify_only_flag(body):
        _write_hook_stdout(body, cursor_output=False)
        return

    _persist_session_log_response(payload, body)
    _write_hook_stdout(body, cursor_output=False)


def _handle_non_cursor_hook(raw: bytes, payload: dict) -> None:
    if not raw.strip():
        return

    agent = _effective_agent(payload)
    if inject_via_for_agent(agent) == "proxy" and not verify_only_mode():
        payload_bytes = enrich_hook_payload(raw)
        _maybe_persist_prompt_turn(payload_bytes, payload)
        return

    if verify_only_mode() and inject_via_for_agent(agent) == "proxy":
        return

    payload_bytes = enrich_hook_payload(raw)
    _maybe_persist_prompt_turn(payload_bytes, payload)

    if verify_only_mode() and inject_via_for_agent(agent) == "hook":
        hook_url = resolve_hook_url()
        if hook_url is None:
            _verbose_log("cyt-client: hook server unavailable (verify-only)")
            return
        _forward_hook_inject(
            hook_url,
            payload_bytes,
            payload,
            verify_only_response=True,
        )
        return

    hook_url = resolve_hook_url()
    if hook_url is None:
        _verbose_log("cyt-client: hook server unavailable")
        return

    _forward_hook_inject(
        hook_url,
        payload_bytes,
        payload,
        verify_only_response=False,
    )


def _run_hook(raw: bytes, payload: dict | None, *, cursor_output: bool) -> None:
    if payload is None:
        if cursor_output:
            _emit_cursor_continue()
        return

    if is_post_tool_capture_event(payload):
        _handle_post_tool_capture(payload, cursor_output=cursor_output)
        return

    if is_before_read_file_event(payload):
        _handle_before_read_file(payload)
        return

    if is_pre_tool_event(payload):
        _handle_pre_tool(payload, cursor_output=cursor_output)
        return

    if is_pre_compact_event(payload):
        _handle_pre_compact(payload, cursor_output=cursor_output)
        return

    if is_session_end_event(payload):
        _handle_session_end(payload, cursor_output=cursor_output)
        return

    if is_session_start_event(payload):
        _handle_session_start(payload, cursor_output=cursor_output)
        return

    if cursor_output:
        _handle_cursor_before_submit(raw, payload)
        return

    _handle_non_cursor_hook(raw, payload)


def main(argv: list[str] | None = None) -> None:
    global _verbose, _debug, _fresh_hook
    ensure_utf8_stdio()
    _verbose, _debug, _fresh_hook, rule_path = _parse_client_flags(argv)

    try:
        from cyt_client.hook_invocation import ensure_hook_wrapper_scripts_for_hooks_file

        ensure_hook_wrapper_scripts_for_hooks_file()
    except Exception:
        _verbose_exception("hook wrapper repair failed")

    cursor_output = False
    payload: dict[str, Any] | None = None
    try:
        raw = sys.stdin.buffer.read()
        payload = _parse_payload(raw)
        raw = _apply_claude_project_dir(raw, payload)
        cursor_output = payload is not None and is_cursor_hook_payload(payload)
        if hook_skip_enabled(payload):
            _verbose_log("cyt-client: skip.txt present; hook disabled")
            if _should_emit_cursor_continue_on_skip(payload, cursor_output=cursor_output):
                _emit_cursor_continue()
            return
        if cursor_output and rule_path:
            set_rules_file_rel_path(rule_path)
        _run_hook(raw, payload, cursor_output=cursor_output)
    except Exception:
        _verbose_exception("unexpected error")
        if payload is not None and (
            is_pre_tool_event(payload) or is_before_read_file_event(payload)
        ):
            # Fail open, in the agent's own schema: Cursor needs an explicit allow, while
            # Claude Code / Codex treat "no output" as "no objection".
            if cursor_output or _effective_agent(payload) == "cursor":
                from cyt_client.cursor import format_pre_tool_allow

                print(format_pre_tool_allow(), flush=True)
        elif cursor_output:
            _emit_cursor_continue()


if __name__ == "__main__":
    main()
