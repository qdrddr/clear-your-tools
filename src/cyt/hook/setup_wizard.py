"""Interactive wizard for installing cyt-client and hook daemon agent hooks."""

from __future__ import annotations

import copy
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any, Literal, TypedDict, cast

from cyt.agents._types import CYT_LAUNCH_AGENT_ENV, AgentName
from cyt.cloudflare.readiness import report_cloudflare_hook_readiness
from cyt.config import (
    inject_via_agents,
    inject_via_for_agent,
    load_config,
    load_user_config_overlay,
    resolve_setup_config_path,
    save_user_config,
    skills_enabled,
    skills_hook_agent_interceptor_enabled,
    tools_enabled,
    tools_hook_sources,
)
from cyt.config.sections import (
    build_agents_inject_via_overlay,
    build_cursor_rule_file_overlay,
    build_defaults_hallucination_gate_overlay,
)
from cyt.cyt_mcp.readiness import report_cyt_mcp_hook_readiness
from cyt.hook.cli_invocation import (
    INSTALLED_CYT_CLIENT_COMMAND,
    INSTALLED_CYT_DAEMON_START_COMMAND,
    INSTALLED_CYT_DAEMON_START_COMMAND_BASE,
    HookCliInvocation,
    agent_hook_command_env,
    cursor_hook_client_command,
    cursor_hook_daemon_start_command,
    cyt_client_command,
    cyt_daemon_start_command,
    detect_hook_cli_invocation,
    install_hook_shell_wrappers,
    is_dev_cyt_hook_command,
    is_hook_shell_wrapper_command,
    prefix_agent_hook_command,
    remove_hook_shell_wrappers,
    use_hook_shell_wrappers,
)
from cyt.hook.install_scope import CytInstallScope
from cyt.launch.inject_via_prompt import ensure_hook_inject_via
from cyt.mcpc.readiness import report_mcpc_hook_readiness
from cyt.platform.compat import is_windows
from cyt.proxy.setup_wizard import _prompt as _wizard_prompt
from cyt.proxy.setup_wizard import _prompt_choice as _wizard_prompt_choice
from cyt.proxy.setup_wizard import _prompt_yes_no as _wizard_prompt_yes_no
from cyt.proxy.setup_wizard import parse_path_list
from cyt.skills.directories import merge_skills_directory_lists
from cyt.tools.hook_setup import prompt_tools_hook_config
from cyt_client.agent_home import relocate_agent_home_path
from cyt_client.hook_executable import unquote_hook_command
from cyt_client.hook_invocation import (
    CURSOR_POST_TOOL_DEFINITIONS_MATCHER,
    CURSOR_POST_TOOL_EXAMPLES_MATCHER,
    CURSOR_POST_TOOL_MATCHER,
)
from cyt_client.pairing import (
    ConfigFileError,
    atomic_write_config_text,
    read_json_config_object,
)

__all__ = [
    "sys",
]

CLAUDE_SETTINGS_PATH = Path("~/.claude/settings.json")
_DEFAULT_CLAUDE_SETTINGS_PATH = CLAUDE_SETTINGS_PATH
CODEX_HOOKS_PATH = Path("~/.codex/hooks.json")
CURSOR_HOOKS_PATH = Path("~/.cursor/hooks.json")
CLAUDE_SKILLS_DIR = Path("~/.claude/skills")
_DEFAULT_CLAUDE_SKILLS_DIR = CLAUDE_SKILLS_DIR
CODEX_SKILLS_DIR = Path("~/.codex/skills")
CURSOR_SKILLS_DIR = Path("~/.cursor/skills")
HOOK_EVENT_NAME = "UserPromptSubmit"
SESSION_START_EVENT = "SessionStart"
SESSION_END_EVENT = "SessionEnd"
CURSOR_BEFORE_SUBMIT_EVENT = "beforeSubmitPrompt"
CURSOR_SESSION_START_EVENT = "sessionStart"
CURSOR_SESSION_END_EVENT = "sessionEnd"
CURSOR_PRE_TOOL_EVENT = "preToolUse"
CURSOR_BEFORE_READ_FILE_EVENT = "beforeReadFile"
CURSOR_POST_TOOL_EVENT = "postToolUse"
PRE_COMPACT_EVENT = "PreCompact"
CURSOR_PRE_COMPACT_EVENT = "preCompact"
# Legacy Cursor MCP-only hook events removed in favor of preToolUse/postToolUse.
_LEGACY_CURSOR_TOOL_HOOK_EVENTS = ("beforeMCPExecution", "afterMCPExecution")
POST_TOOL_USE_EVENT = "PostToolUse"
POST_TOOL_USE_MATCHER = (
    "mcp__cyt-mcp-usr__get-tool-definitions|"
    "mcp__cyt-mcp-ws__get-tool-definitions|"
    "mcp__cyt-mcp__get-tool-definitions"
)
PRE_TOOL_USE_EVENT = "PreToolUse"
PRE_TOOL_USE_MATCHER = "mcp__*"
PRE_TOOL_USE_READ_MATCHER = "Read"
CURSOR_PRE_TOOL_READ_MATCHER = PRE_TOOL_USE_READ_MATCHER
HookAgentName = Literal["claude", "codex", "cursor"]
HOOK_TIMEOUT_SECONDS = 60
SESSION_START_TIMEOUT_SECONDS = 60
USER_PROMPT_TIMEOUT_SECONDS = 60
CYT_HOOK_COMMAND_PREFIX = "cyt hook"
CYT_CLIENT_COMMAND = INSTALLED_CYT_CLIENT_COMMAND
CYT_DAEMON_START_COMMAND = INSTALLED_CYT_DAEMON_START_COMMAND
CYT_DAEMON_START_COMMAND_BASE = INSTALLED_CYT_DAEMON_START_COMMAND_BASE
HOOK_STDIN_TEST_PAYLOAD: dict[str, Any] = {
    "conversation_id": "sess-00000000-0000-4000-8000-000000000001",
    "session_id": "sess-00000000-0000-4000-8000-000000000001",
    "turn_id": "turn-00000000-0000-4000-8000-000000000001",
    "transcript_path": str(
        Path("~/.cursor/projects/example/agent-transcripts/example.jsonl").expanduser(),
    ),
    "workspace_roots": [str(Path.cwd())],
    "cwd": str(Path.cwd()),
    "hook_event_name": "beforeSubmitPrompt",
    "model": "example-model",
    "permission_mode": "default",
    "prompt": "say hi",
}
HOOK_STDIN_VERIFY_ONLY_TEST_PAYLOAD: dict[str, Any] = {
    "session_id": "sess-00000000-0000-4000-8000-000000000001",
    "cwd": str(Path.cwd()),
    "hook_event_name": "preToolUse",
    "tool_name": "Shell",
    "tool_input": {"command": "echo hi"},
}


# Non-interactive opt-in for prompts whose "yes" rewrites agent MCP configs.
CYT_HOOK_ASSUME_YES_ENV = "CYT_HOOK_ASSUME_YES"


def _claude_settings_path() -> Path:
    """Claude Code ``settings.json``; honors ``CLAUDE_CONFIG_DIR`` like Claude Code does."""
    return relocate_agent_home_path(CLAUDE_SETTINGS_PATH) or CLAUDE_SETTINGS_PATH.expanduser()


def _codex_hooks_path() -> Path:
    """Codex ``hooks.json``, under ``CODEX_HOME`` when that is set."""
    return relocate_agent_home_path(CODEX_HOOKS_PATH) or CODEX_HOOKS_PATH.expanduser()


def _claude_skills_dir() -> Path:
    """Claude Code skills directory, under ``CLAUDE_CONFIG_DIR`` when that is set."""
    return relocate_agent_home_path(CLAUDE_SKILLS_DIR) or CLAUDE_SKILLS_DIR


def _codex_skills_dir() -> Path:
    """Codex skills directory, under ``CODEX_HOME`` when that is set."""
    return relocate_agent_home_path(CODEX_SKILLS_DIR) or CODEX_SKILLS_DIR


def _report_prompt_eof() -> None:
    print("\n(no input available on stdin; using the default)", file=sys.stderr)


def _prompt(text: str, default: str | None = None) -> str:
    """Wizard prompt that falls back to *default* when stdin is closed (CI, ``< /dev/null``)."""
    try:
        return _wizard_prompt(text, default)
    except EOFError:
        _report_prompt_eof()
        return default or ""


def _prompt_yes_no(text: str, *, default_yes: bool = True) -> bool:
    try:
        return _wizard_prompt_yes_no(text, default_yes=default_yes)
    except EOFError:
        _report_prompt_eof()
        return default_yes


def _prompt_choice[ChoiceT: str](
    text: str,
    choices: list[ChoiceT],
    default_index: int = 0,
) -> ChoiceT:
    try:
        return _wizard_prompt_choice(text, choices, default_index)
    except EOFError:
        _report_prompt_eof()
        return choices[default_index]


def _hook_assume_yes(assume_yes: bool) -> bool:
    return assume_yes or os.environ.get(CYT_HOOK_ASSUME_YES_ENV, "").strip() == "1"


def _powershell_call_command(command: str) -> str:
    """Render *command* so PowerShell runs it as a pipeline element (``&`` call operator)."""
    stripped = command.strip()
    if " " in stripped and not stripped.startswith('"') and is_hook_shell_wrapper_command(stripped):
        stripped = f'"{stripped}"'
    return f"& {stripped}"


def format_hook_stdin_test_command(
    *,
    debug: bool = False,
    invocation: HookCliInvocation | None = None,
    selected_agents: list[HookAgentName] | None = None,
    verify_only: bool = False,
) -> str:
    """Return a copy-paste shell snippet that pipes anonymized hook JSON to ``cyt-client``."""
    command = cyt_client_command(invocation=invocation)
    # cyt-client only enables hook diagnostics through its --debug flag. It is appended after
    # quoting, so it never ends up inside a quoted executable path.
    debug_suffix = " --debug" if debug else ""
    payload = _hook_stdin_test_payload(
        verify_only=verify_only,
        selected_agents=selected_agents or [],
    )
    payload_json = json.dumps(payload, indent=2)
    if is_windows():
        return "\n".join(
            (
                "@'",
                payload_json,
                # A quoted executable path is only a pipeline command behind the call operator.
                f"'@ | {_powershell_call_command(command)}{debug_suffix}",
            ),
        )
    return "\n".join(
        (
            f"cat <<'EOF' | {command}{debug_suffix}",
            payload_json,
            "EOF",
        ),
    )


def _hook_stdin_test_payload(
    *,
    verify_only: bool,
    selected_agents: list[HookAgentName],
) -> dict[str, Any]:
    if not verify_only:
        return HOOK_STDIN_TEST_PAYLOAD
    if selected_agents == ["cursor"]:
        return HOOK_STDIN_TEST_PAYLOAD
    return HOOK_STDIN_VERIFY_ONLY_TEST_PAYLOAD


def _hook_stdin_test_event_label(
    *,
    verify_only: bool,
    selected_agents: list[HookAgentName],
) -> str:
    payload = _hook_stdin_test_payload(
        verify_only=verify_only,
        selected_agents=selected_agents,
    )
    event = payload.get("hook_event_name")
    return str(event) if isinstance(event, str) else HOOK_EVENT_NAME


def _print_hook_stdin_test_example(
    *,
    debug: bool,
    invocation: HookCliInvocation | None = None,
    selected_agents: list[HookAgentName] | None = None,
    verify_only: bool = False,
) -> None:
    agents = selected_agents or []
    event_label = _hook_stdin_test_event_label(verify_only=verify_only, selected_agents=agents)
    print("\n--- Test manually ---")
    print(f"\nTest the hook locally ({event_label} payload on stdin) like so:")
    print()
    print(
        format_hook_stdin_test_command(
            debug=debug,
            invocation=invocation,
            selected_agents=agents,
            verify_only=verify_only,
        ),
    )
    print()
    print("Hook JSON output is written to stdout.")
    if debug:
        print("The --debug flag enables extra diagnostics on the hook server.")


def _print_hook_uninstall_instructions() -> None:
    print("\n--- Remove Hooks ---")
    print("\nTo remove installed agent hooks later, run:")
    print("  cyt hook --uninstall")


def _selected_agents_use_hook_injection(
    config: dict[str, Any],
    selected_agents: list[HookAgentName],
) -> bool:
    for agent in selected_agents:
        if agent == "cursor":
            return True
        if inject_via_for_agent(config, agent) == "hook":
            return True
    return False


def _should_propose_hook_daemon_start(
    config: dict[str, Any],
    selected_agents: list[HookAgentName],
    *,
    prevent_hallucinations: bool,
) -> bool:
    del prevent_hallucinations
    return _selected_agents_use_hook_injection(config, selected_agents)


def _propose_hook_daemon_start(
    *,
    config_path: Path | None = None,
    invocation: HookCliInvocation | None = None,
    selected_agents: list[HookAgentName],
    prevent_hallucinations: bool = False,
) -> None:
    from cyt.hook.daemon import daemon_start

    resolved_invocation = invocation or detect_hook_cli_invocation()
    command = cyt_daemon_start_command(invocation=resolved_invocation)
    print("\n--- Hook Daemon ---")
    if prevent_hallucinations:
        mode = "development CLI" if resolved_invocation.is_dev else "packaged cyt"
        print(f"\n\nStarting hook daemon for verify-only mode via {mode}:\n  {command}")
        daemon_start(config_path=config_path, unattended=True)
        return
    if "cursor" in selected_agents:
        prompt = "Start the hook daemon so Cursor session hooks pick up the new configuration?"
    else:
        prompt = "Start the hook daemon so session hooks pick up the new configuration?"
    print()
    if not _prompt_yes_no(prompt, default_yes=True):
        print(f"Skipped. Run manually when ready:\n  {command}")
        return
    mode = "development CLI" if resolved_invocation.is_dev else "packaged cyt"
    print(f"\nStarting hook daemon via {mode}:\n  {command}")
    daemon_start(config_path=config_path, unattended=True)


def cursor_before_submit_entry(
    *,
    agent: AgentName = "cursor",
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
) -> dict[str, Any]:
    return cyt_client_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        use_cursor_wrappers=True,
    )


def cursor_session_start_entries(
    *,
    agent: AgentName = "cursor",
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
    install_wrappers: bool = True,
) -> list[dict[str, Any]]:
    """sessionStart: start hook daemon, then reset rules file to lifecycle placeholder."""
    return [
        cyt_daemon_start_entry(
            agent=agent,
            set_launch_agent=set_launch_agent,
            invocation=invocation,
            use_cursor_wrappers=True,
            install_wrappers=install_wrappers,
        ),
        cyt_session_end_entry(
            agent=agent,
            set_launch_agent=set_launch_agent,
            invocation=invocation,
            use_cursor_wrappers=True,
            install_wrappers=install_wrappers,
        ),
    ]


def cursor_session_start_entry(
    *,
    agent: AgentName = "cursor",
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
) -> dict[str, Any]:
    """Back-compat alias; prefer :func:`cursor_session_start_entries`."""
    return cursor_session_start_entries(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
    )[0]


def cursor_session_end_entry(
    *,
    agent: AgentName = "cursor",
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
    install_wrappers: bool = True,
) -> dict[str, Any]:
    return cyt_client_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        use_cursor_wrappers=True,
        install_wrappers=install_wrappers,
    )


class CursorHookEntries(TypedDict):
    before_submit: dict[str, Any]
    session_start: list[dict[str, Any]]
    session_end: dict[str, Any]
    pre_tool: dict[str, Any]
    pre_tool_read: dict[str, Any]
    before_read_file: dict[str, Any]
    post_tool: dict[str, Any]
    pre_compact: dict[str, Any]


def _cursor_post_tool_matcher(config: dict[str, Any] | None) -> str:
    if config is None:
        return CURSOR_POST_TOOL_MATCHER
    from cyt.tool_examples.config import examples_active, tool_examples_config

    if not examples_active(config):
        return CURSOR_POST_TOOL_DEFINITIONS_MATCHER
    cfg = tool_examples_config(config)
    examples_matcher = cfg.post_tool_matcher.strip() or CURSOR_POST_TOOL_EXAMPLES_MATCHER
    return f"{CURSOR_POST_TOOL_DEFINITIONS_MATCHER}|{examples_matcher}"


def cursor_hook_entries(
    *,
    agent: AgentName = "cursor",
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
    include_post_tool_use: bool = True,
    config: dict[str, Any] | None = None,
    install_wrappers: bool = False,
) -> CursorHookEntries:
    client_entry = cyt_client_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        use_cursor_wrappers=True,
        install_wrappers=install_wrappers,
    )
    post_tool: dict[str, Any] = {
        **client_entry,
        "matcher": _cursor_post_tool_matcher(config),
    }
    pre_tool_read: dict[str, Any] = {
        **client_entry,
        "matcher": CURSOR_PRE_TOOL_READ_MATCHER,
    }
    return {
        "before_submit": client_entry,
        "session_start": cursor_session_start_entries(
            agent=agent,
            set_launch_agent=set_launch_agent,
            invocation=invocation,
            install_wrappers=install_wrappers,
        ),
        "session_end": cursor_session_end_entry(
            agent=agent,
            set_launch_agent=set_launch_agent,
            invocation=invocation,
            install_wrappers=install_wrappers,
        ),
        "pre_tool": client_entry,
        "pre_tool_read": pre_tool_read,
        "before_read_file": client_entry,
        "post_tool": post_tool if include_post_tool_use else {},
        "pre_compact": client_entry,
    }


def cursor_read_intercept_hook_options(
    entries: CursorHookEntries,
    *,
    config: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return ``upsert_cursor_hooks_into_file`` kwargs for skill read interception."""
    if not skills_hook_agent_interceptor_enabled(config):
        return {
            "before_read_file_entry": None,
            "pre_tool_read_entry": None,
        }
    return {
        "before_read_file_entry": entries["before_read_file"],
        "pre_tool_read_entry": entries["pre_tool_read"],
    }


def cursor_upsert_hook_kwargs(
    entries: CursorHookEntries,
    *,
    config: dict[str, Any] | None = None,
    include_post_tool_use: bool = True,
) -> dict[str, Any]:
    """Build keyword arguments for ``upsert_cursor_hooks_into_file``."""
    return {
        "before_submit_entry": entries["before_submit"],
        "session_start_entries": entries["session_start"],
        "session_end_entry": entries["session_end"],
        "pre_tool_entry": entries["pre_tool"],
        "post_tool_entry": entries["post_tool"],
        "pre_compact_entry": entries["pre_compact"],
        "include_post_tool_use": include_post_tool_use,
        **cursor_read_intercept_hook_options(entries, config=config),
    }


def _cursor_hooks_need_wrapper_refresh(
    existing_commands: list[str],
    desired_commands: list[str],
) -> bool:
    if set(existing_commands) != set(desired_commands):
        return True
    if len(existing_commands) != len(desired_commands):
        return True
    for command in existing_commands:
        if not is_hook_shell_wrapper_command(command):
            continue
        # Wrapper paths with spaces are written quoted (quote_hook_script_path).
        if not Path(unquote_hook_command(command)).is_file():
            return True
    return False


def cursor_desired_hook_commands(
    *,
    agent: AgentName = "cursor",
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
    include_post_tool_use: bool = True,
    config: dict[str, Any] | None = None,
    install_wrappers: bool = False,
) -> list[str]:
    entries = cursor_hook_entries(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        include_post_tool_use=include_post_tool_use,
        config=config,
        install_wrappers=install_wrappers,
    )
    session_start_commands = [
        str(entry.get("command")) for entry in entries["session_start"] if isinstance(entry, dict)
    ]
    commands = [
        str(entries["before_submit"].get("command")),
        *session_start_commands,
        str(entries["session_end"].get("command")),
        str(entries["pre_tool"].get("command")),
        str(entries["pre_compact"].get("command")),
    ]
    if skills_hook_agent_interceptor_enabled(config):
        commands.append(str(entries["before_read_file"].get("command")))
        commands.append(str(entries["pre_tool_read"].get("command")))
    if include_post_tool_use and entries["post_tool"]:
        commands.append(str(entries["post_tool"].get("command")))
    return commands


def normalize_cursor_hooks_section(hooks_section: object) -> dict[str, Any]:
    """Return a Cursor-native hooks map (event name -> list of flat hook entries)."""
    if not isinstance(hooks_section, dict):
        return {}
    section = cast(dict[str, Any], hooks_section)
    normalized: dict[str, Any] = {}
    for event_name, event_entries in section.items():
        if not isinstance(event_name, str) or not isinstance(event_entries, list):
            continue
        kept: list[Any] = []
        for entry in event_entries:
            if not isinstance(entry, dict):
                continue
            command = entry.get("command")
            if isinstance(command, str):
                kept.append(copy.deepcopy(entry))
        if kept:
            normalized[event_name] = kept
    return normalized


def default_hook_skills_directories(
    skills_cfg: dict[str, Any],
    *,
    include_claude: bool,
    include_codex: bool,
    include_cursor: bool = False,
) -> list[str]:
    agent_defaults: list[str] = []
    if include_claude:
        agent_defaults.append(_claude_skills_dir().as_posix())
    if include_codex:
        agent_defaults.append(_codex_skills_dir().as_posix())
    if include_cursor:
        agent_defaults.append(CURSOR_SKILLS_DIR.as_posix())

    selected_agents = sum((include_claude, include_codex, include_cursor))
    if selected_agents == 1:
        return agent_defaults

    raw = skills_cfg.get("directories")
    if isinstance(raw, list) and raw:
        return [str(path) for path in raw if str(path).strip()]

    return agent_defaults


def _prompt_hook_skills_directories(
    skills_cfg: dict[str, Any],
    *,
    include_claude: bool,
    include_codex: bool,
    include_cursor: bool = False,
) -> list[str]:
    default_dirs = default_hook_skills_directories(
        skills_cfg,
        include_claude=include_claude,
        include_codex=include_codex,
        include_cursor=include_cursor,
    )
    default_str = ", ".join(default_dirs)
    while True:
        raw = _prompt("\nSkills directories (comma-separated paths)", default_str)
        parsed = parse_path_list(raw)
        if parsed is not None:
            return parsed
        if default_str:
            return default_dirs
        print("Enter at least one directory path.", file=sys.stderr)


def _ensure_skill_directories_exist(directories: list[str]) -> None:
    for raw in directories:
        path = Path(raw).expanduser()
        path.mkdir(parents=True, exist_ok=True)


def _merge_hook_agent_skills_overlays(
    by_agent: dict[str, list[str]],
    existing_agents: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    agents_overlay: dict[str, Any] = {}
    agents_changed = False
    for agent, agent_dirs in by_agent.items():
        if not agent_dirs:
            continue
        existing_agent_block = existing_agents.get(agent)
        existing_agent_skills = (
            existing_agent_block.get("skills") if isinstance(existing_agent_block, dict) else None
        )
        existing_agent_dirs: list[str] = []
        if isinstance(existing_agent_skills, dict):
            raw = existing_agent_skills.get("directories")
            if isinstance(raw, list):
                existing_agent_dirs = [str(path) for path in raw if str(path).strip()]
        merged_agent_dirs, agent_changed = merge_skills_directory_lists(
            existing_agent_dirs,
            agent_dirs,
        )
        if agent_changed:
            agents_changed = True
        agents_overlay[agent] = {"skills": {"directories": merged_agent_dirs}}
    return agents_overlay, agents_changed


def _hook_skills_directories_match_config(
    merged_config: dict[str, Any],
    directories: list[str],
    *,
    global_changed: bool,
    agents_changed: bool,
) -> bool:
    from cyt.config import inject_via_agents, skills_agent_directories, skills_directories

    configured_global = {str(Path(path).expanduser()) for path in skills_directories(merged_config)}
    configured_agent: set[str] = set()
    for agent in inject_via_agents():
        configured_agent.update(skills_agent_directories(merged_config, agent=agent))
    requested = {str(Path(path).expanduser()) for path in directories if str(path).strip()}
    return (
        requested.issubset(configured_global | configured_agent)
        and not global_changed
        and not agents_changed
    )


def build_hook_skills_config_overlay(
    existing_skills: dict[str, Any],
    directories: list[str] | None = None,
    *,
    enabled: bool = True,
    config: dict[str, Any] | None = None,
    existing_agents: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Build a skills overlay for hook mode, or ``None`` when no config write is needed."""
    from cyt.config import (
        inject_via_agents,
        inject_via_for_agent,
        split_skill_directories_by_scope,
        tools_hook_cyt_mcp_agent,
    )

    hook_agent = tools_hook_cyt_mcp_agent(config or {})
    inject_ok = inject_via_for_agent(config or {}, hook_agent) == "hook"
    inject_overlay = build_agents_inject_via_overlay(
        dict.fromkeys(inject_via_agents(), "hook"),
    )

    if not enabled:
        if existing_skills.get("enabled") is False and inject_ok:
            return None
        return {**inject_overlay, "skills": {"enabled": False}}

    if directories is None:
        return None

    merged_config = config or {}
    global_dirs, by_agent = split_skill_directories_by_scope(directories)

    existing_global = existing_skills.get("directories")
    if not isinstance(existing_global, list):
        existing_global = []
    merged_global, global_changed = merge_skills_directory_lists(existing_global, global_dirs)

    agents_cfg = existing_agents if isinstance(existing_agents, dict) else {}
    agents_overlay, agents_changed = _merge_hook_agent_skills_overlays(by_agent, agents_cfg)

    dirs_ok = _hook_skills_directories_match_config(
        merged_config,
        directories,
        global_changed=global_changed,
        agents_changed=agents_changed,
    )

    enabled_ok = existing_skills.get("enabled") is True
    if enabled_ok and inject_ok and dirs_ok:
        return None

    overlay: dict[str, Any] = {
        **inject_overlay,
        "skills": {
            "enabled": True,
            "directories": merged_global or ["~/.agents/skills"],
        },
    }
    if agents_overlay:
        merged_agents = dict(inject_overlay.get("agents", {}))
        for agent, block in agents_overlay.items():
            existing_block = merged_agents.get(agent)
            if isinstance(existing_block, dict) and isinstance(block, dict):
                merged_agents[agent] = {**existing_block, **block}
            else:
                merged_agents[agent] = block
        overlay["agents"] = merged_agents
    return overlay


def _save_hook_skills_directories(
    config_path: Path,
    directories: list[str],
    *,
    user_overlay: dict[str, Any],
) -> bool:
    skills_cfg = user_overlay.get("skills")
    existing_skills = skills_cfg if isinstance(skills_cfg, dict) else {}
    overlay = build_hook_skills_config_overlay(
        existing_skills,
        directories,
        enabled=True,
        config=load_config(config_path),
        existing_agents=user_overlay.get("agents")
        if isinstance(user_overlay.get("agents"), dict)
        else None,
    )
    if overlay is None:
        return False
    return save_user_config(config_path, overlay, apply_bundled_sections=False)


def _save_hook_skills_disabled(config_path: Path, *, user_overlay: dict[str, Any]) -> bool:
    skills_cfg = user_overlay.get("skills")
    existing_skills = skills_cfg if isinstance(skills_cfg, dict) else {}
    overlay = build_hook_skills_config_overlay(
        existing_skills,
        enabled=False,
        config=load_config(config_path),
    )
    if overlay is None:
        return False
    return save_user_config(config_path, overlay, apply_bundled_sections=False)


def _save_hook_agent_interceptor_enabled(config_path: Path, *, enabled: bool) -> bool:
    overlay: dict[str, Any] = {
        "skills": {"hook": {"agent_interceptor": {"enabled": enabled}}},
    }
    return save_user_config(config_path, overlay, apply_bundled_sections=False)


def _configure_hook_agent_interceptor(config_path: Path) -> None:
    enabled = _prompt_yes_no("Enable hook skill interceptor?", default_yes=True)
    if _save_hook_agent_interceptor_enabled(config_path, enabled=enabled):
        state = "enabled" if enabled else "disabled"
        print(f"Updated skills config in {config_path} (agent_interceptor: {state})")
    else:
        state = "enabled" if enabled else "disabled"
        print(f"\nSkills agent interceptor config already set in {config_path} ({state})")


def _configure_hook_skills(
    *,
    config_path: Path,
    include_claude: bool,
    include_codex: bool,
    include_cursor: bool = False,
) -> None:
    if not sys.stdin.isatty():
        return

    user_overlay = load_user_config_overlay(config_path)
    skills_cfg = user_overlay.get("skills")
    skills_cfg = skills_cfg if isinstance(skills_cfg, dict) else {}
    merged_config = load_config(config_path)
    default_enabled = skills_enabled(merged_config)

    print("\n--- Skills injection ---")
    enabled = _prompt_yes_no("Enable skills injection?", default_yes=default_enabled)
    if not enabled:
        if _save_hook_skills_disabled(config_path, user_overlay=user_overlay):
            print(f"Updated skills config in {config_path} (disabled)")
        else:
            print(f"\nSkills config already set for hook mode in {config_path}")
        return

    _configure_hook_agent_interceptor(config_path)

    directories = _prompt_hook_skills_directories(
        skills_cfg,
        include_claude=include_claude,
        include_codex=include_codex,
        include_cursor=include_cursor,
    )
    _ensure_skill_directories_exist(directories)
    if _save_hook_skills_directories(config_path, directories, user_overlay=user_overlay):
        print(f"Updated skills config in {config_path} (enabled, inject_via: hook, directories)")
    else:
        print(f"\nSkills config already set for hook mode in {config_path}")
    _ensure_workspace_skills_config_for_hook()


def _ensure_workspace_skills_config_for_hook() -> None:
    from cyt.hook.install_scope import CytInstallScope
    from cyt.skills.directories import ensure_workspace_skills_config

    scope = CytInstallScope.from_cwd()
    if not scope.has_workspace or scope.workspace_root is None:
        return
    if ensure_workspace_skills_config(scope.workspace_root):
        config_path = scope.workspace_all_agents_cyt_config_path()
        print(f"Updated workspace skills config in {config_path} (.agents/skills)")


_WINDOWS_AGENT_WRAPPER_AGENTS: frozenset[str] = frozenset({"claude", "codex"})
# Paths made only of these characters mean the same thing to Git Bash and cmd.exe unquoted.
_SHELL_NEUTRAL_PATH_RE = re.compile(r"[A-Za-z0-9_.:/+@-]+")


def _bash_and_cmd_script_path(path: Path) -> str:
    """Render a ``.cmd`` path that both Git Bash (``bash -c``) and ``cmd /c`` can run.

    Forward slashes survive bash (backslashes would be eaten) and cmd.exe accepts them in a
    command path. Paths with spaces or shell metacharacters are double-quoted.
    """
    text = path.as_posix()
    if _SHELL_NEUTRAL_PATH_RE.fullmatch(text):
        return text
    return f'"{text}"'


def _windows_agent_wrapper_names(invocation: HookCliInvocation) -> tuple[str, str]:
    from cyt_client.hook_invocation import (
        WINDOWS_CLIENT_DEV_WRAPPER,
        WINDOWS_CLIENT_WRAPPER,
        WINDOWS_DAEMON_START_DEV_WRAPPER,
        WINDOWS_DAEMON_START_WRAPPER,
    )

    if invocation.is_dev:
        return WINDOWS_CLIENT_DEV_WRAPPER, WINDOWS_DAEMON_START_DEV_WRAPPER
    return WINDOWS_CLIENT_WRAPPER, WINDOWS_DAEMON_START_WRAPPER


def _windows_agent_hook_wrapper_command(
    *,
    agent: AgentName,
    hook_env: dict[str, str],
    invocation: HookCliInvocation | None,
    daemon: bool,
    install_wrappers: bool,
) -> str:
    """Write ``~/.<agent>/hooks/cyt/<wrapper>.cmd`` and return the hook command for it.

    Claude Code runs Windows hooks through Git Bash, which mangles an inline ``cmd /c`` line
    (``/c`` path conversion, eaten backslashes, nested quotes). A ``.cmd`` wrapper carries
    the env itself, and its forward-slash path runs from bash and from cmd.exe alike. The
    wrapper lives in the agent's own hooks dir, so its baked-in env never clobbers Cursor's.
    """
    from cyt_client.hook_invocation import _write_windows_wrapper, agent_hooks_cyt_dir

    resolved = invocation or detect_hook_cli_invocation()
    client_name, daemon_name = _windows_agent_wrapper_names(resolved)
    path = agent_hooks_cyt_dir(agent) / (daemon_name if daemon else client_name)
    if install_wrappers:
        inner = (
            cyt_daemon_start_command(invocation=resolved)
            if daemon
            else cyt_client_command(invocation=resolved)
        )
        _write_windows_wrapper(path, inner, env=hook_env)
    return _bash_and_cmd_script_path(path)


def _remove_windows_agent_hook_wrappers(agent: HookAgentName) -> list[Path]:
    """Delete the per-agent ``.cmd`` hook wrappers written for Claude Code / Codex."""
    from cyt_client.hook_invocation import _WINDOWS_HOOK_WRAPPER_NAMES, agent_hooks_cyt_dir

    if agent not in _WINDOWS_AGENT_WRAPPER_AGENTS:
        return []
    removed: list[Path] = []
    cyt_dir = agent_hooks_cyt_dir(agent)
    for name in _WINDOWS_HOOK_WRAPPER_NAMES:
        path = cyt_dir / name
        if path.is_file():
            path.unlink()
            removed.append(path)
    return removed


def _finalize_hook_command(
    *,
    agent: AgentName | None,
    set_launch_agent: bool,
    invocation: HookCliInvocation | None,
    use_cursor_wrappers: bool,
    daemon: bool,
    install_wrappers: bool = True,
) -> str:
    hook_env = agent_hook_command_env(agent=agent if set_launch_agent else None)
    if (
        agent is not None
        and agent in _WINDOWS_AGENT_WRAPPER_AGENTS
        and not use_cursor_wrappers
        and is_windows()
    ):
        return _windows_agent_hook_wrapper_command(
            agent=agent,
            hook_env=hook_env,
            invocation=invocation,
            daemon=daemon,
            install_wrappers=install_wrappers,
        )
    if daemon:
        if use_cursor_wrappers:
            command = cursor_hook_daemon_start_command(
                invocation=invocation,
                hook_env=hook_env,
                install_wrappers=install_wrappers,
            )
        else:
            command = cyt_daemon_start_command(invocation=invocation)
    elif use_cursor_wrappers:
        command = cursor_hook_client_command(
            invocation=invocation,
            hook_env=hook_env,
            install_wrappers=install_wrappers,
        )
    else:
        command = cyt_client_command(invocation=invocation)
    if use_cursor_wrappers:
        from cyt.hook.cli_invocation import use_hook_shell_wrappers

        if use_hook_shell_wrappers(invocation=invocation):
            return command
    return prefix_agent_hook_command(
        command,
        agent=agent if set_launch_agent else None,
    )


def cyt_client_entry(
    *,
    agent: AgentName | None = None,
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
    use_cursor_wrappers: bool = False,
    install_wrappers: bool = True,
) -> dict[str, Any]:
    command = _finalize_hook_command(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        use_cursor_wrappers=use_cursor_wrappers,
        daemon=False,
        install_wrappers=install_wrappers,
    )
    return {"type": "command", "command": command, "timeout": USER_PROMPT_TIMEOUT_SECONDS}


def cyt_session_end_entry(
    *,
    agent: AgentName | None = None,
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
    use_cursor_wrappers: bool = False,
    install_wrappers: bool = True,
) -> dict[str, Any]:
    command = _finalize_hook_command(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        use_cursor_wrappers=use_cursor_wrappers,
        daemon=False,
        install_wrappers=install_wrappers,
    )
    return {"type": "command", "command": command, "timeout": HOOK_TIMEOUT_SECONDS}


def cyt_daemon_start_entry(
    *,
    agent: AgentName | None = None,
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
    use_cursor_wrappers: bool = False,
    install_wrappers: bool = True,
) -> dict[str, Any]:
    command = _finalize_hook_command(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        use_cursor_wrappers=use_cursor_wrappers,
        daemon=True,
        install_wrappers=install_wrappers,
    )
    return {"type": "command", "command": command, "timeout": SESSION_START_TIMEOUT_SECONDS}


def cyt_hook_entry(
    *,
    debug: bool = False,
    agent: AgentName | None = None,
    set_launch_agent: bool = False,
    invocation: HookCliInvocation | None = None,
) -> dict[str, Any]:
    """Back-compat alias; prefer :func:`cyt_client_entry`."""
    del debug
    return cyt_client_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
    )


def _is_legacy_cyt_hook_stdin_command(command: str) -> bool:
    normalized = f" {command.strip()} "
    return (
        f" {CYT_HOOK_COMMAND_PREFIX} ".casefold() in normalized.casefold()
        and " --stdin" in normalized
    )


# Executable tokens as CYT writes them: bare, absolute POSIX path, or a quoted Windows path
# such as ``cmd /c set CYT_WORKSPACE=... && "C:\Users\me\.local\bin\cyt-client.exe"``.
_EXECUTABLE_SUFFIX_RE = r"(?:\.(?:exe|cmd|bat))?"
_CYT_CLIENT_EXECUTABLE_RE = re.compile(
    rf"""(?:^|[\s"'/\\]){re.escape(CYT_CLIENT_COMMAND)}{_EXECUTABLE_SUFFIX_RE}(?=$|[\s"'])""",
    re.IGNORECASE,
)
_CYT_HOOK_SUBCOMMAND_RE = re.compile(
    rf"""(?:^|[\s"'/\\])cyt{_EXECUTABLE_SUFFIX_RE}["']?\s+hook(?=$|[\s"'])""",
    re.IGNORECASE,
)


def _command_invokes_cyt_client(command: str) -> bool:
    return _CYT_CLIENT_EXECUTABLE_RE.search(command.strip()) is not None


def _is_cyt_hook_command(command: object) -> bool:
    if not isinstance(command, str):
        return False
    normalized = command.strip()
    if is_hook_shell_wrapper_command(normalized):
        return True
    if _command_invokes_cyt_client(normalized):
        return True
    if is_dev_cyt_hook_command(normalized):
        return True
    if CYT_DAEMON_START_COMMAND in normalized or CYT_DAEMON_START_COMMAND_BASE in normalized:
        return True
    if normalized.startswith("cyt skills"):
        return True
    lowered = normalized.casefold()
    # Legacy Cursor wrapper scripts from older cyt hook cursor installs.
    if "cursor-hook-bridge" in lowered or "cyt-skills.sh" in lowered:
        return True
    if "daemon-start.sh" in lowered:
        return True
    # Agent hooks prefix the command with CYT_LAUNCH_AGENT=...; installed mode on Windows
    # (and any path with spaces) writes a quoted absolute ``cyt`` executable.
    return _CYT_HOOK_SUBCOMMAND_RE.search(normalized) is not None


def _collect_cyt_hook_commands(hooks_section: object) -> list[str]:
    """Return all configured CYT hook command strings."""
    if not isinstance(hooks_section, dict):
        return []
    section = cast(dict[str, Any], hooks_section)
    return [
        command
        for command in _iter_hook_commands(section)
        if isinstance(command, str) and _is_cyt_hook_command(command)
    ]


def _cyt_hook_has_debug_flag(command: str) -> bool:
    normalized = f" {command.strip()} "
    return " --debug " in normalized or normalized.rstrip().endswith(" --debug")


def _format_existing_hook_status(commands: list[str]) -> str:
    unique_commands = list(dict.fromkeys(commands))
    if len(unique_commands) < len(commands):
        debug_bits = {_cyt_hook_has_debug_flag(command) for command in unique_commands}
        if len(debug_bits) == 1:
            debug_label = "with --debug" if debug_bits.pop() else "without --debug"
            duplicate_count = len(commands) - len(unique_commands)
            return (
                f"found {len(commands)} CYT hooks "
                f"({duplicate_count} duplicate command(s), {debug_label})"
            )
        return f"found {len(commands)} CYT hooks (duplicate commands, mixed debug settings)"
    if len(commands) > 1:
        debug_bits = {_cyt_hook_has_debug_flag(command) for command in commands}
        if len(debug_bits) == 1:
            debug_label = "with --debug" if debug_bits.pop() else "without --debug"
            return f"found {len(commands)} CYT hooks across events ({debug_label})"
        return f"found {len(commands)} CYT hooks across events (mixed debug settings)"
    command = commands[0]
    debug_label = "with --debug" if _cyt_hook_has_debug_flag(command) else "without --debug"
    return f"CYT hook already configured ({debug_label})"


def _format_hook_action_status(existing_commands: list[str]) -> str:
    if not existing_commands:
        return "no CYT hooks configured"
    return _format_existing_hook_status(existing_commands)


def _cyt_hook_needs_update(existing_commands: list[str], entry: dict[str, Any]) -> bool:
    desired = entry.get("command")
    if not isinstance(desired, str):
        return True
    if len(existing_commands) != 1:
        return True
    existing = existing_commands[0]
    if existing.strip().startswith("cyt skills"):
        return False
    if _is_legacy_cyt_hook_stdin_command(existing):
        return True
    return existing != desired


def _iter_hook_commands(hooks_section: dict[str, Any]) -> Iterator[object]:
    for event_entries in hooks_section.values():
        if not isinstance(event_entries, list):
            continue
        for wrapper in event_entries:
            if not isinstance(wrapper, dict):
                continue
            inner = wrapper.get("hooks")
            if isinstance(inner, list):
                for hook in inner:
                    if isinstance(hook, dict):
                        yield hook.get("command")
                continue
            command = wrapper.get("command")
            if command is not None:
                yield command


def _append_flat_hook_entry(
    hooks_section: dict[str, Any],
    entry: dict[str, Any],
    *,
    event_name: str,
) -> dict[str, Any]:
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    entries = merged.setdefault(event_name, [])
    if not isinstance(entries, list):
        entries = []
        merged[event_name] = entries
    entries.append(copy.deepcopy(entry))
    return merged


def _collect_cyt_hook_commands_for_flat_event(
    hooks_section: dict[str, Any],
    event_name: str,
) -> list[str]:
    event_entries = hooks_section.get(event_name)
    if not isinstance(event_entries, list):
        return []
    commands: list[str] = []
    for entry in event_entries:
        if not isinstance(entry, dict):
            continue
        command = entry.get("command")
        if isinstance(command, str) and _is_cyt_hook_command(command):
            commands.append(command)
    return commands


def _flat_event_cyt_commands_match(
    existing_commands: list[str],
    desired_commands: list[str],
) -> bool:
    return existing_commands == desired_commands


def _upsert_cursor_flat_event(
    hooks_section: dict[str, Any],
    event_name: str,
    entries: list[dict[str, Any]],
) -> tuple[dict[str, Any], bool]:
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    existing = _collect_cyt_hook_commands_for_flat_event(merged, event_name)
    desired = [command for entry in entries if isinstance((command := entry.get("command")), str)]
    if _flat_event_cyt_commands_match(existing, desired):
        return merged, False

    merged, _ = _remove_cyt_hooks_for_event(merged, event_name)
    for entry in entries:
        merged = _append_flat_hook_entry(merged, entry, event_name=event_name)
    return merged, True


def _append_cursor_flat_hook_if_missing(
    hooks_section: dict[str, Any],
    event_name: str,
    entry: dict[str, Any],
    *,
    matcher: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Append a flat Cursor hook entry when no matching matcher/command exists."""
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    wrappers = merged.get(event_name)
    if not isinstance(wrappers, list):
        wrappers = []
        merged[event_name] = wrappers
    for wrapper in wrappers:
        if not isinstance(wrapper, dict):
            continue
        wrapper_matcher = str(wrapper.get("matcher") or "")
        if matcher is not None:
            if wrapper_matcher != matcher:
                continue
        elif wrapper_matcher:
            continue
        existing = _collect_cyt_hook_commands_for_flat_event({event_name: [wrapper]}, event_name)
        if existing and not _cyt_hook_needs_update(existing, entry):
            return merged, False
    merged = _append_flat_hook_entry(merged, copy.deepcopy(entry), event_name=event_name)
    return merged, True


def _remove_legacy_cursor_tool_hook_events(
    hooks_section: dict[str, Any],
) -> tuple[dict[str, Any], bool]:
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    changed = False
    for event_name in _LEGACY_CURSOR_TOOL_HOOK_EVENTS:
        merged, event_changed = _remove_cyt_hooks_for_event(merged, event_name)
        changed = changed or event_changed
    return merged, changed


def upsert_cursor_hooks(
    hooks_section: dict[str, Any],
    *,
    before_submit_entry: dict[str, Any],
    session_start_entries: list[dict[str, Any]],
    session_end_entry: dict[str, Any],
    pre_tool_entry: dict[str, Any],
    post_tool_entry: dict[str, Any],
    pre_compact_entry: dict[str, Any],
    before_read_file_entry: dict[str, Any] | None = None,
    pre_tool_read_entry: dict[str, Any] | None = None,
    include_post_tool_use: bool = True,
) -> tuple[dict[str, Any], bool]:
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    changed = False

    merged, deprecated_changed = _remove_legacy_cursor_tool_hook_events(merged)
    changed = changed or deprecated_changed

    event_specs: list[tuple[str, list[dict[str, Any]]]] = [
        (CURSOR_BEFORE_SUBMIT_EVENT, [before_submit_entry]),
        (CURSOR_SESSION_START_EVENT, session_start_entries),
        (CURSOR_SESSION_END_EVENT, [session_end_entry]),
        (CURSOR_PRE_TOOL_EVENT, [pre_tool_entry]),
        (CURSOR_PRE_COMPACT_EVENT, [pre_compact_entry]),
    ]
    if before_read_file_entry is not None:
        event_specs.append((CURSOR_BEFORE_READ_FILE_EVENT, [before_read_file_entry]))
    if include_post_tool_use and post_tool_entry:
        event_specs.append((CURSOR_POST_TOOL_EVENT, [post_tool_entry]))
    else:
        merged, removed_post = _remove_cyt_hooks_for_event(merged, CURSOR_POST_TOOL_EVENT)
        changed = changed or removed_post

    for event_name, entries in event_specs:
        merged, event_changed = _upsert_cursor_flat_event(merged, event_name, entries)
        changed = changed or event_changed

    if pre_tool_read_entry is not None:
        merged, changed_read = _append_cursor_flat_hook_if_missing(
            merged,
            CURSOR_PRE_TOOL_EVENT,
            pre_tool_read_entry,
            matcher=CURSOR_PRE_TOOL_READ_MATCHER,
        )
        changed = changed or changed_read

    return merged, changed


def upsert_cursor_hooks_into_file(
    path: Path,
    *,
    before_submit_entry: dict[str, Any],
    session_start_entries: list[dict[str, Any]],
    session_end_entry: dict[str, Any],
    pre_tool_entry: dict[str, Any],
    post_tool_entry: dict[str, Any],
    pre_compact_entry: dict[str, Any] | None = None,
    before_read_file_entry: dict[str, Any] | None = None,
    pre_tool_read_entry: dict[str, Any] | None = None,
    include_post_tool_use: bool = True,
) -> bool:
    resolved_pre_compact = pre_compact_entry or pre_tool_entry
    existing = _load_json_object(path)
    hooks_section = normalize_cursor_hooks_section(existing.get("hooks"))
    merged_hooks, changed = upsert_cursor_hooks(
        hooks_section,
        before_submit_entry=before_submit_entry,
        session_start_entries=session_start_entries,
        session_end_entry=session_end_entry,
        pre_tool_entry=pre_tool_entry,
        post_tool_entry=post_tool_entry,
        pre_compact_entry=resolved_pre_compact,
        before_read_file_entry=before_read_file_entry,
        pre_tool_read_entry=pre_tool_read_entry,
        include_post_tool_use=include_post_tool_use,
    )
    if not changed:
        return False

    _write_cursor_hooks_file(path, existing, merged_hooks)
    return True


def cyt_hook_command_exists(hooks_section: object) -> bool:
    """Return True when a CYT hook command is already configured."""
    if not isinstance(hooks_section, dict):
        return False
    section = cast(dict[str, Any], hooks_section)
    return any(_is_cyt_hook_command(command) for command in _iter_hook_commands(section))


def _append_hook_entry(
    hooks_section: dict[str, Any],
    entry: dict[str, Any],
    *,
    event_name: str = HOOK_EVENT_NAME,
) -> dict[str, Any]:
    merged = copy.deepcopy(hooks_section) if hooks_section else {}

    wrappers = merged.setdefault(event_name, [])
    if not isinstance(wrappers, list):
        wrappers = []
        merged[event_name] = wrappers

    # Only reuse a wrapper that fires for every event: a user's matcher-scoped wrapper
    # (SessionStart "compact", PreCompact "manual", ...) would restrict the CYT hook too.
    target: dict[str, Any] | None = None
    for wrapper in wrappers:
        if (
            isinstance(wrapper, dict)
            and isinstance(wrapper.get("hooks"), list)
            and not wrapper.get("matcher")
        ):
            target = wrapper
            break
    if target is None:
        target = {"hooks": []}
        wrappers.append(target)

    inner = target["hooks"]
    assert isinstance(inner, list)
    inner.append(copy.deepcopy(entry))
    return merged


def _collect_cyt_hook_commands_for_event(
    hooks_section: dict[str, Any],
    event_name: str,
) -> list[str]:
    event_entries = hooks_section.get(event_name)
    if not isinstance(event_entries, list):
        return []
    return [
        command
        for command in _iter_hook_commands({event_name: event_entries})
        if isinstance(command, str) and _is_cyt_hook_command(command)
    ]


def _event_has_cyt_hook(hooks_section: dict[str, Any], event_name: str) -> bool:
    return bool(_collect_cyt_hook_commands_for_event(hooks_section, event_name))


def merge_cyt_hook(
    hooks_section: dict[str, Any],
    entry: dict[str, Any],
    *,
    event_name: str = HOOK_EVENT_NAME,
) -> tuple[dict[str, Any], bool]:
    """Append *entry* to *event_name* unless a current CYT hook already exists there."""
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    existing = _collect_cyt_hook_commands_for_event(merged, event_name)
    if not _cyt_hook_needs_update(existing, entry):
        return merged, False
    if existing:
        merged, _ = _remove_cyt_hooks_for_event(merged, event_name)
    return _append_hook_entry(merged, entry, event_name=event_name), True


def upsert_cyt_hook(
    hooks_section: dict[str, Any],
    entry: dict[str, Any],
    *,
    event_name: str = HOOK_EVENT_NAME,
) -> tuple[dict[str, Any], bool]:
    """Ensure exactly one CYT hook exists and matches *entry* for *event_name*."""
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    existing = _collect_cyt_hook_commands_for_event(merged, event_name)
    if not _cyt_hook_needs_update(existing, entry):
        return merged, False

    merged, _ = _remove_cyt_hooks_for_event(merged, event_name)
    merged = _append_hook_entry(merged, entry, event_name=event_name)
    return merged, True


def _collect_cyt_matcher_commands(
    hooks_section: dict[str, Any],
    event_name: str,
    matcher: str,
    sibling_matchers: tuple[str, ...],
) -> tuple[list[str], list[str]]:
    """Return CYT commands under *matcher* and under matchers CYT does not manage."""
    matched: list[str] = []
    stray: list[str] = []
    wrappers = hooks_section.get(event_name)
    for wrapper in wrappers if isinstance(wrappers, list) else []:
        commands = _collect_cyt_hook_commands_for_event({event_name: [wrapper]}, event_name)
        wrapper_matcher = str(wrapper.get("matcher") or "") if isinstance(wrapper, dict) else ""
        if wrapper_matcher == matcher:
            matched.extend(commands)
        elif wrapper_matcher not in sibling_matchers:
            stray.extend(commands)
    return matched, stray


def upsert_cyt_matcher_hook(
    hooks_section: dict[str, Any],
    entry: dict[str, Any],
    *,
    event_name: str,
    matcher: str,
    sibling_matchers: tuple[str, ...] = (),
) -> tuple[dict[str, Any], bool]:
    """Ensure exactly one CYT hook under *matcher*; *sibling_matchers* are other CYT wrappers."""
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    existing, stray = _collect_cyt_matcher_commands(merged, event_name, matcher, sibling_matchers)
    if not stray and not _cyt_hook_needs_update(existing, entry):
        return merged, False

    merged, _ = _remove_cyt_hooks_for_event(merged, event_name)
    wrappers = merged.setdefault(event_name, [])
    if not isinstance(wrappers, list):
        wrappers = []
        merged[event_name] = wrappers
    wrappers.append(
        {
            "matcher": matcher,
            "hooks": [copy.deepcopy(entry)],
        },
    )
    return merged, True


def append_cyt_matcher_hook_if_missing(
    hooks_section: dict[str, Any],
    entry: dict[str, Any],
    *,
    event_name: str,
    matcher: str,
) -> tuple[dict[str, Any], bool]:
    """Append a matcher wrapper for *event_name* when *matcher* is not already present."""
    merged = copy.deepcopy(hooks_section) if hooks_section else {}
    wrappers = merged.get(event_name)
    if not isinstance(wrappers, list):
        wrappers = []
        merged[event_name] = wrappers
    for wrapper in wrappers:
        if isinstance(wrapper, dict) and str(wrapper.get("matcher") or "") == matcher:
            existing = _collect_cyt_hook_commands_for_event({event_name: [wrapper]}, event_name)
            if existing and not _cyt_hook_needs_update(existing, entry):
                return merged, False
    wrappers.append(
        {
            "matcher": matcher,
            "hooks": [copy.deepcopy(entry)],
        },
    )
    return merged, True


def merge_cyt_hooks(
    hooks_section: dict[str, Any],
    *,
    user_prompt_entry: dict[str, Any],
    session_start_entry: dict[str, Any],
    session_end_entry: dict[str, Any],
    pre_tool_use_entry: dict[str, Any],
    post_tool_use_entry: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    merged, changed_user = merge_cyt_hook(
        hooks_section,
        user_prompt_entry,
        event_name=HOOK_EVENT_NAME,
    )
    merged, changed_session = merge_cyt_hook(
        merged,
        session_start_entry,
        event_name=SESSION_START_EVENT,
    )
    merged, changed_end = merge_cyt_hook(
        merged,
        session_end_entry,
        event_name=SESSION_END_EVENT,
    )
    merged, changed_pre = upsert_cyt_matcher_hook(
        merged,
        pre_tool_use_entry,
        event_name=PRE_TOOL_USE_EVENT,
        matcher=PRE_TOOL_USE_MATCHER,
        sibling_matchers=(PRE_TOOL_USE_READ_MATCHER,),
    )
    merged, changed_read = append_cyt_matcher_hook_if_missing(
        merged,
        pre_tool_use_entry,
        event_name=PRE_TOOL_USE_EVENT,
        matcher=PRE_TOOL_USE_READ_MATCHER,
    )
    changed_pre = changed_pre or changed_read
    changed_post = False
    if post_tool_use_entry is not None:
        merged, changed_post = upsert_cyt_matcher_hook(
            merged,
            post_tool_use_entry,
            event_name=POST_TOOL_USE_EVENT,
            matcher=POST_TOOL_USE_MATCHER,
        )
    else:
        merged, removed_post = _remove_cyt_hooks_for_event(merged, POST_TOOL_USE_EVENT)
        changed_post = removed_post
    return merged, changed_user or changed_session or changed_end or changed_pre or changed_post


def upsert_cyt_hooks(
    hooks_section: dict[str, Any],
    *,
    user_prompt_entry: dict[str, Any],
    session_start_entry: dict[str, Any],
    session_end_entry: dict[str, Any],
    pre_tool_use_entry: dict[str, Any],
    post_tool_use_entry: dict[str, Any] | None = None,
    pre_compact_entry: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bool]:
    merged, changed_user = upsert_cyt_hook(
        hooks_section,
        user_prompt_entry,
        event_name=HOOK_EVENT_NAME,
    )
    merged, changed_session = upsert_cyt_hook(
        merged,
        session_start_entry,
        event_name=SESSION_START_EVENT,
    )
    merged, changed_end = upsert_cyt_hook(
        merged,
        session_end_entry,
        event_name=SESSION_END_EVENT,
    )
    merged, changed_pre = upsert_cyt_matcher_hook(
        merged,
        pre_tool_use_entry,
        event_name=PRE_TOOL_USE_EVENT,
        matcher=PRE_TOOL_USE_MATCHER,
        sibling_matchers=(PRE_TOOL_USE_READ_MATCHER,),
    )
    merged, changed_read = append_cyt_matcher_hook_if_missing(
        merged,
        pre_tool_use_entry,
        event_name=PRE_TOOL_USE_EVENT,
        matcher=PRE_TOOL_USE_READ_MATCHER,
    )
    changed_pre = changed_pre or changed_read
    changed_post = False
    if post_tool_use_entry is not None:
        merged, changed_post = upsert_cyt_matcher_hook(
            merged,
            post_tool_use_entry,
            event_name=POST_TOOL_USE_EVENT,
            matcher=POST_TOOL_USE_MATCHER,
        )
    else:
        merged, removed_post = _remove_cyt_hooks_for_event(merged, POST_TOOL_USE_EVENT)
        changed_post = removed_post
    changed_compact = False
    if pre_compact_entry is not None:
        merged, changed_pre_compact = upsert_cyt_hook(
            merged,
            pre_compact_entry,
            event_name=PRE_COMPACT_EVENT,
        )
        changed_compact = changed_compact or changed_pre_compact
    else:
        merged, removed_pre_compact = _remove_cyt_hooks_for_event(merged, PRE_COMPACT_EVENT)
        changed_compact = changed_compact or removed_pre_compact
    return (
        merged,
        changed_user
        or changed_session
        or changed_end
        or changed_pre
        or changed_post
        or changed_compact,
    )


def remove_cyt_hooks(hooks_section: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    """Remove CYT hook commands from all events in a hooks section."""
    merged = copy.deepcopy(hooks_section)
    changed = False
    for event_name in list(merged):
        updated, event_changed = _remove_cyt_hooks_for_event(merged, event_name)
        merged = updated
        changed = changed or event_changed
    return merged, changed


def _filter_wrapper_inner_hooks(
    wrapper: dict[str, Any],
    inner: list[Any],
) -> tuple[dict[str, Any] | None, bool]:
    filtered = [
        hook
        for hook in inner
        if not (isinstance(hook, dict) and _is_cyt_hook_command(hook.get("command")))
    ]
    if not filtered:
        return None, len(filtered) != len(inner)
    if len(filtered) == len(inner):
        return copy.deepcopy(wrapper), False
    kept_wrapper = copy.deepcopy(wrapper)
    kept_wrapper["hooks"] = filtered
    return kept_wrapper, True


def _remove_cyt_hooks_for_event(
    hooks_section: dict[str, Any],
    event_name: str,
) -> tuple[dict[str, Any], bool]:
    merged = copy.deepcopy(hooks_section)
    changed = False
    event_entries = merged.get(event_name)
    if not isinstance(event_entries, list):
        return merged, False

    kept_wrappers: list[Any] = []
    for wrapper in event_entries:
        if not isinstance(wrapper, dict):
            kept_wrappers.append(wrapper)
            continue

        inner = wrapper.get("hooks")
        if isinstance(inner, list):
            kept_wrapper, wrapper_changed = _filter_wrapper_inner_hooks(wrapper, inner)
            changed = changed or wrapper_changed
            if kept_wrapper is not None:
                kept_wrappers.append(kept_wrapper)
            continue

        if _is_cyt_hook_command(wrapper.get("command")):
            changed = True
            continue

        kept_wrappers.append(copy.deepcopy(wrapper))

    if kept_wrappers != event_entries:
        changed = True
    if kept_wrappers:
        merged[event_name] = kept_wrappers
    elif event_name in merged:
        del merged[event_name]
        changed = True

    return merged, changed


def uninstall_hooks_from_file(
    path: Path,
    *,
    hooks_key: str = "hooks",
    preserve_empty_hooks_object: bool = False,
) -> bool:
    """Remove CYT hooks from *path*; return True when the file changed."""
    if not path.is_file():
        return False

    existing = _load_json_object(path)
    hooks_section = existing.get(hooks_key)
    if not isinstance(hooks_section, dict) or not cyt_hook_command_exists(hooks_section):
        return False

    merged_hooks, changed = remove_cyt_hooks(hooks_section)
    if not changed:
        return False

    if preserve_empty_hooks_object:
        _write_cursor_hooks_file(path, existing, merged_hooks)
    elif merged_hooks:
        existing[hooks_key] = merged_hooks
        _write_json_object(path, existing)
    else:
        existing.pop(hooks_key, None)
        _write_json_object(path, existing)
    return True


def _load_json_object(path: Path) -> dict[str, Any]:
    """Load an agent hook config; exit with a clear message instead of overwriting bad JSON."""
    try:
        return read_json_config_object(path)
    except ConfigFileError as exc:
        raise SystemExit(f"{exc}; fix or remove it, then re-run.") from exc


def _probe_hooks_section(path: Path) -> dict[str, Any] | None:
    """Return the ``hooks`` object of *path* for read-only checks; warn when it is unreadable."""
    try:
        hooks_section = read_json_config_object(path).get("hooks")
    except ConfigFileError as exc:
        print(f"cyt: ignoring hook config: {exc}", file=sys.stderr)
        return None
    return hooks_section if isinstance(hooks_section, dict) else None


def _write_json_object(path: Path, data: dict[str, Any]) -> None:
    # Agents watch these files: never let them observe a truncated or half-written config.
    atomic_write_config_text(path, json.dumps(data, indent=2) + "\n")


def _finalize_cursor_hooks_payload(
    existing: dict[str, Any],
    merged_hooks: dict[str, Any],
) -> dict[str, Any]:
    """Return Cursor hooks.json payload preserving the minimum ``version`` + ``hooks`` shape."""
    payload = copy.deepcopy(existing)
    payload["version"] = payload.get("version", 1)
    payload["hooks"] = merged_hooks if merged_hooks else {}
    return payload


def _write_cursor_hooks_file(
    path: Path,
    existing: dict[str, Any],
    merged_hooks: dict[str, Any],
) -> None:
    _write_json_object(path, _finalize_cursor_hooks_payload(existing, merged_hooks))


def _save_hooks_section_to_file(
    path: Path,
    hooks_section: dict[str, Any],
    *,
    hooks_key: str = "hooks",
) -> None:
    existing = _load_json_object(path)
    if hooks_section:
        existing[hooks_key] = hooks_section
    else:
        existing.pop(hooks_key, None)
    _write_json_object(path, existing)


def merge_hooks_into_file(
    path: Path,
    entry: dict[str, Any],
    *,
    hooks_key: str = "hooks",
) -> bool:
    """Merge CYT hook into *path*; return True when the file changed."""
    existing = _load_json_object(path)
    hooks_section = existing.get(hooks_key)
    if not isinstance(hooks_section, dict):
        hooks_section = {}
    merged_hooks, changed = merge_cyt_hook(hooks_section, entry)
    if not changed:
        return False
    _save_hooks_section_to_file(path, merged_hooks, hooks_key=hooks_key)
    return True


def upsert_hooks_into_file(
    path: Path,
    entry: dict[str, Any],
    *,
    hooks_key: str = "hooks",
    event_name: str = HOOK_EVENT_NAME,
) -> bool:
    """Replace CYT hooks in *path* with a single *entry*; return True when changed."""
    existing = _load_json_object(path)
    hooks_section = existing.get(hooks_key)
    if not isinstance(hooks_section, dict):
        hooks_section = {}
    merged_hooks, changed = upsert_cyt_hook(hooks_section, entry, event_name=event_name)
    if not changed:
        return False
    _save_hooks_section_to_file(path, merged_hooks, hooks_key=hooks_key)
    return True


def upsert_all_hooks_into_file(
    path: Path,
    *,
    user_prompt_entry: dict[str, Any],
    session_start_entry: dict[str, Any],
    session_end_entry: dict[str, Any],
    pre_tool_use_entry: dict[str, Any],
    post_tool_use_entry: dict[str, Any] | None = None,
    pre_compact_entry: dict[str, Any] | None = None,
    hooks_key: str = "hooks",
) -> bool:
    existing = _load_json_object(path)
    hooks_section = existing.get(hooks_key)
    if not isinstance(hooks_section, dict):
        hooks_section = {}
    merged_hooks, changed = upsert_cyt_hooks(
        hooks_section,
        user_prompt_entry=user_prompt_entry,
        session_start_entry=session_start_entry,
        session_end_entry=session_end_entry,
        pre_tool_use_entry=pre_tool_use_entry,
        post_tool_use_entry=post_tool_use_entry,
        pre_compact_entry=pre_compact_entry,
    )
    if not changed:
        return False
    _save_hooks_section_to_file(path, merged_hooks, hooks_key=hooks_key)
    return True


def _agent_config_path(path: Path) -> Path:
    return path.expanduser()


def _hook_agent_ready(agent: HookAgentName, path: Path) -> bool:
    if agent == "cursor":
        return True
    resolved = path.expanduser()
    if resolved.is_file():
        return True
    return resolved.parent.is_dir()


def _agent_config_ready(path: Path) -> bool:
    """Back-compat helper for Claude/Codex paths."""
    resolved = path.expanduser()
    if resolved.is_file():
        return True
    return resolved.parent.is_dir()


def _agent_hook_label(agent: HookAgentName) -> str:
    return {
        "claude": "Claude Code",
        "codex": "Codex",
        "cursor": "Cursor",
    }[agent]


def _agent_hook_path(agent: HookAgentName) -> Path:
    return {
        "claude": _claude_settings_path(),
        "codex": _codex_hooks_path(),
        "cursor": _agent_config_path(CURSOR_HOOKS_PATH),
    }[agent]


def _ensure_hook_credentials(config: dict[str, Any]) -> None:
    from cyt.hook.credentials import report_and_ensure_hook_credentials

    if not skills_enabled(config) and not tools_enabled(config):
        return
    report_and_ensure_hook_credentials(config, exit_on_missing_non_tty=True)


def _primary_hook_agent(selected_agents: list[HookAgentName]) -> HookAgentName | None:
    for agent in ("cursor", "claude", "codex"):
        if agent in selected_agents:
            return agent
    return None


def _report_hook_tools_readiness(config: dict[str, Any], *, quick: bool = False) -> None:
    if not tools_enabled(config):
        return
    sources = set(tools_hook_sources(config))
    if "cyt_mcp" in sources:
        report_cyt_mcp_hook_readiness(config, quick=quick)
    if "mcpc" in sources:
        report_mcpc_hook_readiness(config, quick=quick)
    if "cloudflare" in sources:
        report_cloudflare_hook_readiness(config, quick=quick)


def _save_tools_hook_wizard_config(
    resolved_config_path: Path,
    config: dict[str, Any],
    *,
    config_path: Path | None,
    hook_agent: HookAgentName | None = None,
    install_scope: CytInstallScope | None = None,
) -> dict[str, Any]:
    if not sys.stdin.isatty():
        return config

    print("\n--- Tools injection ---")
    enable_tools = _prompt_yes_no("Enable tools injection?", default_yes=True)
    if not enable_tools:
        if save_user_config(
            resolved_config_path,
            {
                **build_agents_inject_via_overlay(dict.fromkeys(inject_via_agents(), "hook")),
                "tools": {"enabled": False},
            },
            apply_bundled_sections=False,
        ):
            print(f"Saved tools hook settings to {resolved_config_path} (disabled)")
            return load_config(config_path)
        return config

    tools_overlay = prompt_tools_hook_config(
        config,
        context="hook",
        agent=hook_agent,
        install_scope=install_scope,
    )
    if save_user_config(
        resolved_config_path,
        {
            **build_agents_inject_via_overlay(dict.fromkeys(inject_via_agents(), "hook")),
            "tools": {"enabled": True, **tools_overlay},
        },
        apply_bundled_sections=False,
    ):
        print(f"Saved tools hook settings to {resolved_config_path}")
        return load_config(config_path)
    return config


def _build_nested_hook_entries(
    agent: AgentName,
    *,
    set_launch_agent: bool,
    invocation: HookCliInvocation,
    include_post_tool_use: bool,
) -> tuple[
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any],
    dict[str, Any] | None,
    dict[str, Any],
]:
    user_prompt_entry = cyt_client_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
    )
    session_start_entry = cyt_daemon_start_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
    )
    session_end_entry = cyt_session_end_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
    )
    pre_tool_use_entry = cyt_client_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
    )
    post_tool_use_entry = (
        cyt_client_entry(
            agent=agent,
            set_launch_agent=set_launch_agent,
            invocation=invocation,
        )
        if include_post_tool_use
        else None
    )
    pre_compact_entry = cyt_client_entry(
        agent=agent,
        set_launch_agent=set_launch_agent,
        invocation=invocation,
    )
    return (
        user_prompt_entry,
        session_start_entry,
        session_end_entry,
        pre_tool_use_entry,
        post_tool_use_entry,
        pre_compact_entry,
    )


def _upsert_nested_hooks_file(
    path: Path,
    *,
    user_prompt_entry: dict[str, Any],
    session_start_entry: dict[str, Any],
    session_end_entry: dict[str, Any],
    pre_tool_use_entry: dict[str, Any],
    post_tool_use_entry: dict[str, Any] | None,
    pre_compact_entry: dict[str, Any],
) -> bool:
    return upsert_all_hooks_into_file(
        path,
        user_prompt_entry=user_prompt_entry,
        session_start_entry=session_start_entry,
        session_end_entry=session_end_entry,
        pre_tool_use_entry=pre_tool_use_entry,
        post_tool_use_entry=post_tool_use_entry,
        pre_compact_entry=pre_compact_entry,
    )


def _handle_existing_nested_hooks(
    label: str,
    path: Path,
    hooks_section: dict[str, Any],
    *,
    user_prompt_entry: dict[str, Any],
    session_start_entry: dict[str, Any],
    session_end_entry: dict[str, Any],
    pre_tool_use_entry: dict[str, Any],
    post_tool_use_entry: dict[str, Any] | None,
    pre_compact_entry: dict[str, Any],
    existing_commands: list[str],
    desired_commands: set[str],
    needs_update: bool,
    action_choices: tuple[str, ...],
) -> bool | None:
    """Return True/False when changed, or None when the caller should continue the loop."""
    print(f"{label}: {_format_hook_action_status(existing_commands)} in {path}")
    default_action = "update" if needs_update else "skip"
    action = _prompt_choice(
        f"{label}: existing CYT hook — choose action (update | remove | skip)",
        list(action_choices),
        default_index=action_choices.index(default_action),
    )
    if action == "skip":
        print(f"{label}: kept existing hook")
        return None
    if action == "remove":
        merged_hooks, changed = remove_cyt_hooks(hooks_section)
        if changed:
            _save_hooks_section_to_file(path, merged_hooks)
            print(f"{label}: removed CYT hook from {path}")
            return True
        print(f"{label}: no CYT hook to remove in {path}")
        return None

    if _upsert_nested_hooks_file(
        path,
        user_prompt_entry=user_prompt_entry,
        session_start_entry=session_start_entry,
        session_end_entry=session_end_entry,
        pre_tool_use_entry=pre_tool_use_entry,
        post_tool_use_entry=post_tool_use_entry,
        pre_compact_entry=pre_compact_entry,
    ):
        print(f"{label}: updated CYT hooks in {path}")
        return True
    print(f"{label}: CYT hooks already match selected settings")
    return None


def _nested_hook_desired_commands(
    *,
    user_prompt_entry: dict[str, Any],
    session_start_entry: dict[str, Any],
    session_end_entry: dict[str, Any],
    pre_tool_use_entry: dict[str, Any],
    post_tool_use_entry: dict[str, Any] | None,
    pre_compact_entry: dict[str, Any],
) -> set[str]:
    desired_commands = {
        str(user_prompt_entry.get("command")),
        str(session_start_entry.get("command")),
        str(session_end_entry.get("command")),
        str(pre_tool_use_entry.get("command")),
        str(pre_compact_entry.get("command")),
    }
    if post_tool_use_entry is not None:
        desired_commands.add(str(post_tool_use_entry.get("command")))
    return desired_commands


def _install_single_nested_hook_target(
    label: str,
    path: Path,
    *,
    user_prompt_entry: dict[str, Any],
    session_start_entry: dict[str, Any],
    session_end_entry: dict[str, Any],
    pre_tool_use_entry: dict[str, Any],
    post_tool_use_entry: dict[str, Any] | None,
    pre_compact_entry: dict[str, Any],
    hooks_section: dict[str, Any],
    existing_commands: list[str],
    desired_commands: set[str],
    needs_update: bool,
    action_choices: tuple[str, ...],
    apply_silently: bool,
    always_prompt_hook_action: bool,
) -> bool | None:
    if apply_silently:
        if not needs_update:
            return None
        if _upsert_nested_hooks_file(
            path,
            user_prompt_entry=user_prompt_entry,
            session_start_entry=session_start_entry,
            session_end_entry=session_end_entry,
            pre_tool_use_entry=pre_tool_use_entry,
            post_tool_use_entry=post_tool_use_entry,
            pre_compact_entry=pre_compact_entry,
        ):
            print(f"{label}: updated CYT hooks with selected command options")
            return True
        return None
    if existing_commands or always_prompt_hook_action:
        return _handle_existing_nested_hooks(
            label,
            path,
            hooks_section,
            user_prompt_entry=user_prompt_entry,
            session_start_entry=session_start_entry,
            session_end_entry=session_end_entry,
            pre_tool_use_entry=pre_tool_use_entry,
            post_tool_use_entry=post_tool_use_entry,
            pre_compact_entry=pre_compact_entry,
            existing_commands=existing_commands,
            desired_commands=desired_commands,
            needs_update=needs_update if existing_commands else True,
            action_choices=action_choices,
        )
    if not _prompt_yes_no(f"Install CYT hooks for {label}?", default_yes=True):
        print(f"{label}: skipped")
        return None
    if _upsert_nested_hooks_file(
        path,
        user_prompt_entry=user_prompt_entry,
        session_start_entry=session_start_entry,
        session_end_entry=session_end_entry,
        pre_tool_use_entry=pre_tool_use_entry,
        post_tool_use_entry=post_tool_use_entry,
        pre_compact_entry=pre_compact_entry,
    ):
        print(f"{label}: added CYT hooks to {path}")
        return True
    print(f"{label}: CYT hooks already configured in {path}")
    return None


def _install_nested_hooks_for_targets(
    targets: list[tuple[str, Path, AgentName]],
    *,
    debug: bool,
    set_launch_agent: bool,
    invocation: HookCliInvocation,
    include_post_tool_use: bool = True,
    always_prompt_hook_action: bool = False,
    apply_silently: bool = False,
) -> bool:
    any_changed = False
    action_choices = ("update", "remove", "skip")
    for label, path, agent in targets:
        (
            user_prompt_entry,
            session_start_entry,
            session_end_entry,
            pre_tool_use_entry,
            post_tool_use_entry,
            pre_compact_entry,
        ) = _build_nested_hook_entries(
            agent,
            set_launch_agent=set_launch_agent,
            invocation=invocation,
            include_post_tool_use=include_post_tool_use,
        )
        hooks_data = _load_json_object(path)
        hooks_section = hooks_data.get("hooks")
        if not isinstance(hooks_section, dict):
            hooks_section = {}

        existing_commands = _collect_cyt_hook_commands(hooks_section)
        desired_commands = _nested_hook_desired_commands(
            user_prompt_entry=user_prompt_entry,
            session_start_entry=session_start_entry,
            session_end_entry=session_end_entry,
            pre_tool_use_entry=pre_tool_use_entry,
            post_tool_use_entry=post_tool_use_entry,
            pre_compact_entry=pre_compact_entry,
        )
        # One command serves several events, so compare per event: an upsert dry run.
        _merged_preview, needs_update = upsert_cyt_hooks(
            hooks_section,
            user_prompt_entry=user_prompt_entry,
            session_start_entry=session_start_entry,
            session_end_entry=session_end_entry,
            pre_tool_use_entry=pre_tool_use_entry,
            post_tool_use_entry=post_tool_use_entry,
            pre_compact_entry=pre_compact_entry,
        )
        changed = _install_single_nested_hook_target(
            label,
            path,
            user_prompt_entry=user_prompt_entry,
            session_start_entry=session_start_entry,
            session_end_entry=session_end_entry,
            pre_tool_use_entry=pre_tool_use_entry,
            post_tool_use_entry=post_tool_use_entry,
            pre_compact_entry=pre_compact_entry,
            hooks_section=hooks_section,
            existing_commands=existing_commands,
            desired_commands=desired_commands,
            needs_update=needs_update,
            action_choices=action_choices,
            apply_silently=apply_silently,
            always_prompt_hook_action=always_prompt_hook_action,
        )
        if changed is True:
            any_changed = True
    return any_changed


def _apply_cursor_hook_wrappers(
    *,
    invocation: HookCliInvocation,
    set_launch_agent: bool,
) -> None:
    if not use_hook_shell_wrappers(invocation=invocation):
        return
    install_hook_shell_wrappers(
        invocation=invocation,
        hook_env=agent_hook_command_env(agent="cursor" if set_launch_agent else None),
    )


def _handle_existing_cursor_hooks(
    label: str,
    path: Path,
    hooks_section: dict[str, Any],
    *,
    needs_update: bool,
    upsert_kwargs: dict[str, Any],
    invocation: HookCliInvocation,
    set_launch_agent: bool,
    include_post_tool_use: bool = True,
) -> bool:
    """Prompt for update/remove/skip when CYT hooks already exist; return whether file changed."""
    action_choices = ("update", "remove", "skip")
    default_action = "update" if needs_update else "skip"
    action = _prompt_choice(
        f"{label}: existing CYT hook — choose action (update | remove | skip)",
        list(action_choices),
        default_index=action_choices.index(default_action),
    )
    if action == "skip":
        print(f"{label}: kept existing hook")
        return False
    if action == "remove":
        merged_hooks, changed = remove_cyt_hooks(hooks_section)
        if changed:
            existing = _load_json_object(path)
            _write_cursor_hooks_file(path, existing, merged_hooks)
            print(f"{label}: removed CYT hook from {path}")
            return True
        print(f"{label}: no CYT hook to remove in {path}")
        return False

    _apply_cursor_hook_wrappers(invocation=invocation, set_launch_agent=set_launch_agent)
    if upsert_cursor_hooks_into_file(path, **upsert_kwargs):
        print(f"{label}: updated CYT hooks in {path}")
        return True
    print(f"{label}: CYT hooks already match selected settings")
    return False


def _install_cursor_hooks_for_target(
    label: str,
    path: Path,
    *,
    debug: bool,
    set_launch_agent: bool,
    invocation: HookCliInvocation,
    include_post_tool_use: bool = True,
    always_prompt_hook_action: bool = False,
    apply_silently: bool = False,
    config: dict[str, Any] | None = None,
) -> bool:
    del debug
    entries = cursor_hook_entries(
        agent="cursor",
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        include_post_tool_use=include_post_tool_use,
        config=config,
        install_wrappers=False,
    )
    upsert_kwargs = cursor_upsert_hook_kwargs(
        entries,
        config=config,
        include_post_tool_use=include_post_tool_use,
    )

    hooks_data = _load_json_object(path)
    hooks_section = hooks_data.get("hooks")
    if not isinstance(hooks_section, dict):
        hooks_section = {}

    existing_commands = _collect_cyt_hook_commands(hooks_section)
    desired_commands = cursor_desired_hook_commands(
        agent="cursor",
        set_launch_agent=set_launch_agent,
        invocation=invocation,
        include_post_tool_use=include_post_tool_use,
        config=config,
        install_wrappers=False,
    )
    needs_update = _cursor_hooks_need_wrapper_refresh(existing_commands, desired_commands)

    if apply_silently:
        if not needs_update:
            return False
        _apply_cursor_hook_wrappers(invocation=invocation, set_launch_agent=set_launch_agent)
        if upsert_cursor_hooks_into_file(path, **upsert_kwargs):
            print(f"{label}: updated CYT hooks with selected command options")
            return True
        return False

    if existing_commands or always_prompt_hook_action:
        print(f"{label}: {_format_hook_action_status(existing_commands)} in {path}")
        return _handle_existing_cursor_hooks(
            label,
            path,
            hooks_section,
            needs_update=needs_update if existing_commands else True,
            upsert_kwargs=upsert_kwargs,
            invocation=invocation,
            set_launch_agent=set_launch_agent,
            include_post_tool_use=include_post_tool_use,
        )

    if not _prompt_yes_no(f"Install CYT hooks for {label}?", default_yes=True):
        print(f"{label}: skipped")
        return False
    _apply_cursor_hook_wrappers(invocation=invocation, set_launch_agent=set_launch_agent)
    if upsert_cursor_hooks_into_file(path, **upsert_kwargs):
        print(f"{label}: added CYT hooks to {path}")
        return True
    print(f"{label}: CYT hooks already configured in {path}")
    return False


def _resolve_hook_setup_agents(
    agents: list[HookAgentName] | None,
) -> list[HookAgentName]:
    if agents is None:
        return ["claude", "codex", "cursor"]
    return list(dict.fromkeys(agents))


def _collect_hook_setup_targets(
    selected_agents: list[HookAgentName],
) -> tuple[
    list[tuple[str, Path, AgentName]],
    list[tuple[str, Path]],
    bool,
    bool,
    bool,
]:
    nested_targets: list[tuple[str, Path, AgentName]] = []
    cursor_targets: list[tuple[str, Path]] = []
    include_claude = False
    include_codex = False
    include_cursor = False

    for agent in selected_agents:
        path = _agent_hook_path(agent)
        label = _agent_hook_label(agent)
        if not _hook_agent_ready(agent, path):
            message = f"Skipping {label} ({path}): config file not found."
            if len(selected_agents) == 1:
                raise SystemExit(
                    f"No agent config found for {label}; create {path} first.",
                )
            print(message)
            continue

        if agent == "cursor":
            cursor_targets.append((label, path))
            include_cursor = True
        elif agent == "claude":
            nested_targets.append((label, path, "claude"))
            include_claude = True
        else:
            nested_targets.append((label, path, "codex"))
            include_codex = True

    return nested_targets, cursor_targets, include_claude, include_codex, include_cursor


def _prompt_prevent_hallucinations_inject_via(
    agent: HookAgentName,
    config: dict[str, Any],
) -> str:
    choices = ("hook", "proxy")
    current = inject_via_for_agent(config, agent)
    default = current if current in choices else "proxy"
    print(f"\n--- Tool detection ({agent}) ---")
    return _prompt_choice(
        f"Detect tools for {agent} via (hook | proxy)",
        list(choices),
        default_index=choices.index(default),
    )


def _report_mcp_migration_skipped(agent: str) -> None:
    lines = [
        f"Skipping MCP backend migration for {agent}: stdin is not a terminal, so the "
        "prompt cannot be answered.",
        f"Re-run in an interactive terminal, or set {CYT_HOOK_ASSUME_YES_ENV}=1 to accept it.",
    ]
    if is_windows() and os.environ.get("MSYSTEM"):
        lines.append(
            "Git Bash (mintty) hides the console from Python: prefix the command with winpty.",
        )
    print("\n".join(lines), file=sys.stderr)


def _prompt_prevent_hallucinations_mcp_migration(
    agent: HookAgentName,
    *,
    install_scope: CytInstallScope,
    assume_yes: bool = False,
) -> tuple[bool, bool]:
    if not sys.stdin.isatty():
        # Migration rewrites the agent's MCP config: never do it on an unanswered default.
        if _hook_assume_yes(assume_yes):
            return True, install_scope.has_workspace
        _report_mcp_migration_skipped(agent)
        return False, False
    print(f"\n--- Migrate ({agent}) user-global MCP config ---")
    migrate_user = _prompt_yes_no(
        "Migrate user-global MCP backends and install cyt-mcp-usr?",
        default_yes=True,
    )
    migrate_workspace = False
    if install_scope.has_workspace:
        print(f"\n--- Migrate ({agent}) workspace MCP config ---")
        migrate_workspace = _prompt_yes_no(
            "Migrate project MCP backends and install cyt-mcp-ws?",
            default_yes=True,
        )
    return migrate_user, migrate_workspace


def _apply_injection_hook_config(
    config_path: Path,
    config: dict[str, Any],
    *,
    agents: list[HookAgentName],
) -> dict[str, Any]:
    """Restore full hook injection settings after verify-only / prevent-hallucinations."""
    from cyt.config import save_user_config, sync_config_in_place

    del agents
    overlay: dict[str, Any] = {
        **build_defaults_hallucination_gate_overlay(enabled=False),
        "tools": {"enabled": True},
    }
    if save_user_config(config_path, overlay, apply_bundled_sections=False):
        sync_config_in_place(config, config_path)
    return config


def _configure_cursor_rule_file(
    config_path: Path,
    config: dict[str, Any],
) -> dict[str, Any]:
    """Prompt to enable Cursor rules file injection when hook injection is active."""
    from cyt.config import save_user_config, sync_config_in_place

    skills_injection_enabled = skills_enabled(config)
    tools_injection_enabled = tools_enabled(config)
    if not skills_injection_enabled and not tools_injection_enabled:
        enabled = False
    elif sys.stdin.isatty():
        print("\n--- Cursor rules file ---")
        enabled = _prompt_yes_no(
            "Enable Cursor rules file injection (.cursor/rules/cyt-injection.mdc)?",
            default_yes=True,
        )
    else:
        enabled = True

    overlay = build_cursor_rule_file_overlay(enabled=enabled)
    if save_user_config(config_path, overlay, apply_bundled_sections=False):
        sync_config_in_place(config, config_path)
        print(
            f"Updated cursor rules file config in {config_path} "
            f"({'enabled' if enabled else 'disabled'})",
        )
    else:
        print(
            f"\nCursor rules file config already set in {config_path} "
            f"({'enabled' if enabled else 'disabled'})",
        )
    return config


def _apply_prevent_hallucinations_config(
    config_path: Path,
    config: dict[str, Any],
    *,
    agents: list[HookAgentName],
    install_scope: CytInstallScope | None = None,
    assume_yes: bool = False,
) -> dict[str, Any]:
    from cyt.config import deep_merge, save_user_config, sync_config_in_place
    from cyt.hook.install_scope import CytInstallScope
    from cyt.tools.cyt_mcp_setup import (
        has_migratable_mcp_backends,
        setup_cyt_mcp_for_agent,
        write_mcp_aggregator_yaml,
    )

    inject_map: dict[str, str] = {
        "cursor": "hook",
        "claude": "proxy",
        "codex": "proxy",
    }
    if sys.stdin.isatty():
        for name in ("claude", "codex"):
            if name not in agents:
                continue
            inject_map[name] = _prompt_prevent_hallucinations_inject_via(name, config)
    # Deep merge: the cursor rule-file and inject_via overlays both live under "agents".
    overlay = deep_merge(
        {
            **build_defaults_hallucination_gate_overlay(enabled=True),
            "skills": {
                "enabled": False,
            },
            **build_cursor_rule_file_overlay(enabled=False),
            "tools": {"enabled": False},
        },
        build_agents_inject_via_overlay(inject_map),
    )
    save_user_config(config_path, overlay, apply_bundled_sections=False)
    sync_config_in_place(config, config_path)

    invocation = detect_hook_cli_invocation()
    scope = install_scope or CytInstallScope.from_cwd()
    if invocation.is_dev and invocation.repo_root is not None:
        print(
            f"\nInstalling development cyt-mcp via uv run --directory {invocation.repo_root}",
            file=sys.stderr,
        )

    for agent in agents:
        if inject_map.get(agent) != "hook":
            write_mcp_aggregator_yaml(agent, transport="stdio", verify_only=True)
            continue
        if not invocation.is_dev and not has_migratable_mcp_backends(agent, scope):
            print(
                f"No MCP backend servers found; skipping cyt-mcp injection for {agent}.",
                file=sys.stderr,
            )
            continue
        migrate_user, migrate_workspace = _prompt_prevent_hallucinations_mcp_migration(
            agent,
            install_scope=scope,
            assume_yes=assume_yes,
        )
        if migrate_user or migrate_workspace:
            setup_cyt_mcp_for_agent(
                agent,
                invocation=invocation,
                transport="stdio",
                verify_only=True,
                configure_user=migrate_user,
                configure_workspace=migrate_workspace,
                migrate_user_backends=migrate_user,
                migrate_workspace_backends=migrate_workspace,
                require_user_backends=False,
                require_workspace_backends=False,
                scope=scope,
            )
    return config


def _install_hook_setup_targets(
    nested_targets: list[tuple[str, Path, AgentName]],
    cursor_targets: list[tuple[str, Path]],
    *,
    debug: bool,
    set_launch_agent: bool,
    invocation: HookCliInvocation,
    include_post_tool_use: bool,
    config: dict[str, Any] | None = None,
    always_prompt_hook_action: bool = False,
    apply_silently: bool = False,
) -> bool:
    any_changed = False
    if nested_targets:
        any_changed = (
            _install_nested_hooks_for_targets(
                nested_targets,
                debug=debug,
                set_launch_agent=set_launch_agent,
                invocation=invocation,
                include_post_tool_use=include_post_tool_use,
                always_prompt_hook_action=always_prompt_hook_action,
                apply_silently=apply_silently,
            )
            or any_changed
        )
    for label, path in cursor_targets:
        any_changed = (
            _install_cursor_hooks_for_target(
                label,
                path,
                debug=debug,
                set_launch_agent=set_launch_agent,
                invocation=invocation,
                include_post_tool_use=include_post_tool_use,
                always_prompt_hook_action=always_prompt_hook_action,
                apply_silently=apply_silently,
                config=config,
            )
            or any_changed
        )
    return any_changed


def _hook_setup_install_options(
    *,
    prevent_hallucinations: bool,
    resolved_config_path: Path,
    include_claude: bool,
    include_codex: bool,
    include_cursor: bool,
) -> tuple[bool, bool]:
    if prevent_hallucinations:
        return False, False
    set_launch_agent = _prompt_yes_no(
        f"\nPrefix hook commands with {CYT_LAUNCH_AGENT_ENV}=<agent>?",
        default_yes=False,
    )
    debug = _prompt_yes_no("Enable hook debug logging (--debug)?", default_yes=False)
    return set_launch_agent, debug


def _load_hook_setup_config(
    *,
    config_path: Path | None,
    resolved_config_path: Path,
    selected_agents: list[HookAgentName],
    prevent_hallucinations: bool,
    install_scope: CytInstallScope | None = None,
    assume_yes: bool = False,
) -> dict[str, Any]:
    config = load_config(config_path)
    if prevent_hallucinations:
        return _apply_prevent_hallucinations_config(
            resolved_config_path,
            config,
            agents=selected_agents,
            install_scope=install_scope,
            assume_yes=assume_yes,
        )
    config = _apply_injection_hook_config(
        resolved_config_path,
        config,
        agents=selected_agents,
    )
    if sys.stdin.isatty() and _selected_agents_use_hook_injection(config, selected_agents):
        config = ensure_hook_inject_via(resolved_config_path, config)
    return config


def _run_standard_hook_setup_steps(
    *,
    resolved_config_path: Path,
    config_path: Path | None,
    config: dict[str, Any],
    selected_agents: list[HookAgentName],
    include_claude: bool,
    include_codex: bool,
    include_cursor: bool,
    install_scope: CytInstallScope | None = None,
) -> dict[str, Any]:
    _configure_hook_skills(
        config_path=resolved_config_path,
        include_claude=include_claude,
        include_codex=include_codex,
        include_cursor=include_cursor,
    )
    config = _save_tools_hook_wizard_config(
        resolved_config_path,
        config,
        config_path=config_path,
        hook_agent=_primary_hook_agent(selected_agents),
        install_scope=install_scope,
    )
    config = load_config(config_path)
    _ensure_hook_credentials(config)
    # Wizard already validated cyt-mcp/MCP install; avoid a full catalog subprocess here.
    _report_hook_tools_readiness(config, quick=True)
    if "cursor" in selected_agents:
        config = _configure_cursor_rule_file(resolved_config_path, config)
    return config


def _finish_hook_setup(
    *,
    config_path: Path | None,
    config: dict[str, Any],
    selected_agents: list[HookAgentName],
    prevent_hallucinations: bool,
    nested_targets: list[tuple[str, Path, AgentName]],
    cursor_targets: list[tuple[str, Path]],
    invocation: HookCliInvocation,
    include_post_tool_use: bool,
) -> None:
    set_launch_agent, debug = _hook_setup_install_options(
        prevent_hallucinations=prevent_hallucinations,
        resolved_config_path=resolve_setup_config_path(config_path),
        include_claude="claude" in selected_agents,
        include_codex="codex" in selected_agents,
        include_cursor="cursor" in selected_agents,
    )
    if set_launch_agent:
        if _install_hook_setup_targets(
            nested_targets,
            cursor_targets,
            debug=debug,
            set_launch_agent=True,
            invocation=invocation,
            include_post_tool_use=include_post_tool_use,
            config=config,
            apply_silently=True,
        ):
            print("\nRestart your agent so hook changes take effect.")

    if _should_propose_hook_daemon_start(
        config,
        selected_agents,
        prevent_hallucinations=prevent_hallucinations,
    ):
        _propose_hook_daemon_start(
            config_path=config_path,
            invocation=invocation,
            selected_agents=selected_agents,
            prevent_hallucinations=prevent_hallucinations,
        )

    _print_hook_stdin_test_example(
        debug=debug,
        invocation=invocation,
        selected_agents=selected_agents,
        verify_only=prevent_hallucinations,
    )
    _print_hook_uninstall_instructions()


def _prepare_hook_setup_workspace(
    *,
    workspace: Path | None,
    hook_agent: str,
    selected_agents: list[HookAgentName],
) -> tuple[Any, Path | None]:
    from cyt.hook.workspace_resolution import (
        WorkspaceResolutionConflictError,
        ensure_cyt_mcp_dev_wrapper,
        ensure_cyt_uv_wrapper_scripts,
        ensure_vscode_terminal_workspace_env,
        finalize_hook_setup_consumer_root,
        print_hook_setup_workspace_report,
        resolve_hook_setup_workspace,
    )
    from cyt.migrations.migrate import ensure_workspace_config_current

    for agent in selected_agents:
        ensure_cyt_uv_wrapper_scripts(agent)
        ensure_cyt_mcp_dev_wrapper(agent)
    try:
        hook_workspace_resolution = resolve_hook_setup_workspace(
            workspace=workspace,
            agent=hook_agent,
        )
    except WorkspaceResolutionConflictError as exc:
        raise SystemExit(str(exc)) from exc
    print_hook_setup_workspace_report(hook_workspace_resolution)
    print()
    consumer_root = finalize_hook_setup_consumer_root(
        hook_workspace_resolution,
        workspace=workspace,
        agent=hook_agent,
    )
    if consumer_root is not None:
        ensure_workspace_config_current(workspace_root=consumer_root)
        settings_path = consumer_root / ".vscode" / "settings.json"
        if ensure_vscode_terminal_workspace_env(consumer_root):
            print(
                f"Updated {settings_path} with terminal.integrated.env "
                f"CYT_WORKSPACE (Windows/Linux/macOS)",
            )
    return hook_workspace_resolution, consumer_root


def run_hook_setup(
    *,
    config_path: Path | None = None,
    agents: list[HookAgentName] | None = None,
    prevent_hallucinations: bool = False,
    workspace: Path | None = None,
    assume_yes: bool = False,
) -> None:
    """Install CYT agent hooks and ensure runtime credentials.

    *assume_yes* accepts prompts that cannot be answered because stdin is not a terminal
    and whose "yes" rewrites agent MCP configs (same as ``CYT_HOOK_ASSUME_YES=1``).
    """
    selected_agents = _resolve_hook_setup_agents(agents)
    if len(selected_agents) == 1:
        print(f"CYT hook setup ({selected_agents[0]})\n")
    else:
        print("CYT hook setup\n")

    resolved_config_path = resolve_setup_config_path(config_path)
    from cyt.migrations.migrate import ensure_config_file_current

    ensure_config_file_current(resolved_config_path, scope="user")

    hook_agent = selected_agents[0] if len(selected_agents) == 1 else "cursor"
    hook_workspace_resolution, consumer_root = _prepare_hook_setup_workspace(
        workspace=workspace,
        hook_agent=hook_agent,
        selected_agents=selected_agents,
    )
    from cyt.hook.install_scope import CytInstallScope
    from cyt.hook.workspace_resolution import hook_setup_mcp_workspace_root

    install_scope = CytInstallScope.from_consumer_root(
        hook_setup_mcp_workspace_root(hook_workspace_resolution, consumer_root),
    )
    config = _load_hook_setup_config(
        config_path=config_path,
        resolved_config_path=resolved_config_path,
        selected_agents=selected_agents,
        prevent_hallucinations=prevent_hallucinations,
        install_scope=install_scope,
        assume_yes=assume_yes,
    )

    nested_targets, cursor_targets, include_claude, include_codex, include_cursor = (
        _collect_hook_setup_targets(selected_agents)
    )

    if not nested_targets and not cursor_targets:
        raise SystemExit("No agent config files found for the selected hook targets.")

    if prevent_hallucinations:
        print("Verify-only hallucination prevention enabled (no prompt injection).")
    else:
        config = _run_standard_hook_setup_steps(
            resolved_config_path=resolved_config_path,
            config_path=config_path,
            config=config,
            selected_agents=selected_agents,
            include_claude=include_claude,
            include_codex=include_codex,
            include_cursor=include_cursor,
            install_scope=install_scope,
        )

    if sys.stdin.isatty():
        print("\n--- Install Hooks ---")

    invocation = detect_hook_cli_invocation()
    if invocation.is_dev and invocation.repo_root is not None:
        print(
            f"\nInstalling development hook commands via uv run --directory {invocation.repo_root}",
        )

    include_post_tool_use = not prevent_hallucinations
    any_changed = _install_hook_setup_targets(
        nested_targets,
        cursor_targets,
        debug=False,
        set_launch_agent=False,
        invocation=invocation,
        include_post_tool_use=include_post_tool_use,
        config=config,
        always_prompt_hook_action=prevent_hallucinations,
    )

    if prevent_hallucinations or any_changed:
        print("\nRestart your agent so hook changes take effect.")
    else:
        print("\nNo hook files were modified.")

    _finish_hook_setup(
        config_path=config_path,
        config=config,
        selected_agents=selected_agents,
        prevent_hallucinations=prevent_hallucinations,
        nested_targets=nested_targets,
        cursor_targets=cursor_targets,
        invocation=invocation,
        include_post_tool_use=include_post_tool_use,
    )


def cyt_hooks_installed() -> bool:
    """Return True when any agent config file contains CYT hooks."""
    for path in (
        _claude_settings_path(),
        _codex_hooks_path(),
        _agent_config_path(CURSOR_HOOKS_PATH),
    ):
        if not path.is_file():
            continue
        hooks_section = _probe_hooks_section(path)
        if hooks_section is not None and cyt_hook_command_exists(hooks_section):
            return True
    return False


def _agent_hooks_config_path(agent: str) -> Path | None:
    if agent == "claude":
        return _claude_settings_path()
    if agent == "codex":
        return _codex_hooks_path()
    if agent == "cursor":
        return _agent_config_path(CURSOR_HOOKS_PATH)
    return None


def pre_tool_use_hooks_installed(agent: str) -> bool:
    """Return True when the agent config has a CYT cyt-client PreToolUse hook."""
    path = _agent_hooks_config_path(agent)
    if path is None or not path.is_file():
        return False
    hooks_section = _probe_hooks_section(path)
    if hooks_section is None:
        return False
    event_name = CURSOR_PRE_TOOL_EVENT if agent == "cursor" else PRE_TOOL_USE_EVENT
    commands = _collect_cyt_hook_commands_for_event(hooks_section, event_name)
    return bool(commands)


def ensure_pre_tool_hooks_for_launch(agent: AgentName, *, quiet: bool = False) -> bool:
    """Install or refresh PreToolUse hooks before launching Claude/Codex/Cursor."""
    if agent == "cursor":
        from cyt.agents.cursor.launch import ensure_cursor_hooks_for_launch

        return ensure_cursor_hooks_for_launch(quiet=quiet)

    path = _agent_hooks_config_path(agent)
    if path is None:
        return False
    invocation = detect_hook_cli_invocation()
    user_prompt_entry = cyt_client_entry(agent=agent, invocation=invocation)
    session_start_entry = cyt_daemon_start_entry(agent=agent, invocation=invocation)
    session_end_entry = cyt_session_end_entry(agent=agent, invocation=invocation)
    pre_tool_use_entry = cyt_client_entry(agent=agent, invocation=invocation)
    pre_compact_entry = cyt_client_entry(agent=agent, invocation=invocation)
    changed = upsert_all_hooks_into_file(
        path,
        user_prompt_entry=user_prompt_entry,
        session_start_entry=session_start_entry,
        session_end_entry=session_end_entry,
        pre_tool_use_entry=pre_tool_use_entry,
        post_tool_use_entry=cyt_client_entry(agent=agent, invocation=invocation),
        pre_compact_entry=pre_compact_entry,
    )
    if changed and not quiet:
        print(f"Updated CYT hooks (including PreToolUse) in {path}")
    return changed


def _remove_workspace_terminal_env(
    scope: CytInstallScope,
    selected_agents: list[HookAgentName],
) -> bool:
    """Drop the ``CYT_WORKSPACE`` terminal env keys once every agent is being uninstalled."""
    from cyt.hook.workspace_resolution import remove_vscode_terminal_workspace_env

    if scope.workspace_root is None or not scope.has_workspace:
        return False
    if set(selected_agents) != {"claude", "codex", "cursor"}:
        return False
    if not remove_vscode_terminal_workspace_env(scope.workspace_root):
        return False
    settings_path = scope.workspace_root / ".vscode" / "settings.json"
    print(f"Removed CYT_WORKSPACE terminal env from {settings_path}")
    return True


def _hook_uninstall_scope(
    *,
    workspace: Path | None = None,
    workspace_root: Path | None = None,
) -> CytInstallScope:
    """Resolve the workspace to revert the way ``cyt hook`` setup resolved it.

    See :func:`~cyt.hook.workspace_resolution.resolve_hook_uninstall_workspace_root`: the
    ``uv --directory`` wrapper makes the process cwd the cyt checkout, so cwd alone would
    miss the consumer project (or revert the checkout instead).
    """
    from cyt.hook.workspace_resolution import resolve_hook_uninstall_workspace_root

    if workspace_root is not None:
        return CytInstallScope.from_consumer_root(workspace_root)
    try:
        root = resolve_hook_uninstall_workspace_root(workspace=workspace)
    except ValueError as exc:
        raise SystemExit(str(exc)) from exc
    return CytInstallScope.from_consumer_root(root)


def run_hook_uninstall_workspace(
    *,
    agents: list[HookAgentName] | None = None,
    workspace_root: Path | None = None,
    workspace: Path | None = None,
) -> None:
    """Restore workspace-scoped agent MCP configs from cyt backend defs."""
    from cyt.tools.cyt_mcp_setup import restore_workspace_cyt_mcp_for_agent

    selected_agents = _resolve_hook_setup_agents(agents)
    scope = _hook_uninstall_scope(workspace=workspace, workspace_root=workspace_root)
    if not scope.has_workspace:
        print("No workspace project detected; nothing to uninstall.")
        return

    print("CYT workspace MCP uninstall\n")
    any_changed = False
    for agent in selected_agents:
        if restore_workspace_cyt_mcp_for_agent(agent, scope):
            any_changed = True
    if _remove_workspace_terminal_env(scope, selected_agents):
        any_changed = True

    if any_changed:
        print("\nRestart your agent so MCP changes take effect.")
    else:
        print("\nNo workspace MCP files were modified.")


def _uninstall_agent_hook_entries(agent: HookAgentName, label: str) -> bool:
    """Remove CYT entries from *agent*'s hook config (and its Windows wrappers)."""
    changed = False
    path = _agent_hook_path(agent)
    if not path.is_file():
        print(f"{label}: skipped ({path} not found)")
    elif uninstall_hooks_from_file(path, preserve_empty_hooks_object=agent == "cursor"):
        print(f"{label}: removed CYT hook from {path}")
        changed = True
    else:
        print(f"{label}: no CYT hook in {path}")
    agent_wrappers = _remove_windows_agent_hook_wrappers(agent)
    if agent_wrappers:
        print(f"{label}: removed {len(agent_wrappers)} hook wrapper(s)")
    return changed


def run_hook_uninstall(
    *,
    agents: list[HookAgentName] | None = None,
    workspace: Path | None = None,
) -> None:
    """Remove CYT agent hooks and restore migrated MCP configs (user and workspace)."""
    from cyt.tools.cyt_mcp_setup import (
        restore_user_cyt_mcp_for_agent,
        restore_workspace_cyt_mcp_for_agent,
    )

    selected_agents = _resolve_hook_setup_agents(agents)

    if len(selected_agents) == 1:
        print(f"CYT hook uninstall ({selected_agents[0]})\n")
    else:
        print("CYT hook uninstall\n")

    scope = _hook_uninstall_scope(workspace=workspace)
    if scope.workspace_root is not None:
        print(f"Workspace: {scope.workspace_root}\n")
    else:
        print(
            "No workspace project detected: reverting user-scoped MCP configs only "
            "(pass --workspace PATH to also revert a project).\n",
        )

    any_changed = False
    for agent in selected_agents:
        label = _agent_hook_label(agent)
        any_changed = _uninstall_agent_hook_entries(agent, label) or any_changed

        if restore_user_cyt_mcp_for_agent(agent, scope):
            print(f"{label}: restored user MCP config")
            any_changed = True

        if scope.has_workspace and restore_workspace_cyt_mcp_for_agent(agent, scope):
            print(f"{label}: restored workspace MCP config")
            any_changed = True

    if "cursor" in selected_agents:
        removed = remove_hook_shell_wrappers()
        if removed:
            print(f"Cursor: removed {len(removed)} hook wrapper(s)")

    any_changed = _remove_workspace_terminal_env(scope, selected_agents) or any_changed

    if any_changed:
        print("\nRestart your agent so hook and MCP changes take effect.")
    else:
        print("\nNo hook or MCP files were modified.")
