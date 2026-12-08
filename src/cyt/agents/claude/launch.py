"""Claude Code launcher through the CYT reverse proxy."""

from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

from cyt.launch.agent_credentials import AgentAuthBinding
from cyt.launch.config import launch_claude_models
from cyt.launch.upstream_credentials import (
    is_canonical_upstream,
    upstream_for_endpoint,
)
from cyt.proxy.workspace_headers import (
    WORKSPACE_HEADER,
    WORKSPACE_ROOTS_HEADER,
    encode_header_path,
    launch_workspace_root,
)
from cyt_client.hook_executable import find_executable_in_dirs, reject_cmd_shim_unsafe_args


def _claude_candidate_dirs() -> tuple[Path, ...]:
    """Install locations to try when ``claude`` is not on PATH (read at call time)."""
    home = Path.home()
    return (
        home / ".local" / "bin",
        home / ".claude" / "local",
    )


# OAuth env vars override ANTHROPIC_AUTH_TOKEN in interactive Claude Code sessions.
_CLAUDE_OAUTH_ENV_VARS = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "CLAUDE_CODE_OAUTH_REFRESH_TOKEN",
)

# Claude Code (>= 2.1.227) sends these "Name: Value" lines (newline-separated) on API calls.
_CUSTOM_HEADERS_ENV = "ANTHROPIC_CUSTOM_HEADERS"

# Hook mode launches Claude with default upstream routing; strip CYT proxy wiring.
_HOOK_MODE_UNSET_ENV_VARS = (
    "ANTHROPIC_BASE_URL",
    "ANTHROPIC_AUTH_TOKEN",
)


def find_claude() -> str:
    """Locate the Claude Code CLI binary."""
    if found := shutil.which("claude"):
        return found
    # The native installer puts claude(.exe) here; PATH is stale until the shell restarts.
    if found := find_executable_in_dirs("claude", _claude_candidate_dirs()):
        return found
    raise SystemExit(
        "Claude Code CLI not found. Install it or add `claude` to PATH.",
    )


def _claude_add_dirs(agent_args: list[str]) -> list[str]:
    """Return ``--add-dir`` values (variadic and ``--add-dir=<dir>`` forms)."""
    dirs: list[str] = []
    index = 0
    while index < len(agent_args):
        arg = agent_args[index]
        index += 1
        if arg == "--":
            break
        if arg.startswith("--add-dir="):
            dirs.append(arg.split("=", 1)[1])
        elif arg == "--add-dir":
            while index < len(agent_args) and not agent_args[index].startswith("-"):
                dirs.append(agent_args[index])
                index += 1
    return [value for value in dirs if value.strip()]


def _extra_workspace_roots(agent_args: list[str], primary: Path) -> list[Path]:
    from cyt_client.rules_file import canonical_workspace_root, is_valid_workspace_root

    seen = {os.path.normcase(str(primary))}
    roots: list[Path] = []
    for raw in _claude_add_dirs(agent_args):
        candidate = Path(raw).expanduser()
        if not candidate.is_absolute():
            # Claude runs in this process's cwd (the child gets no ``cwd=``).
            candidate = Path.cwd() / candidate
        if not candidate.is_dir():
            continue
        root = canonical_workspace_root(candidate)
        if not is_valid_workspace_root(root):
            continue
        key = os.path.normcase(str(root))
        if key not in seen:
            seen.add(key)
            roots.append(root)
    return roots


def claude_workspace_header_lines(
    config: dict[str, Any],
    agent_args: list[str],
) -> list[str]:
    """``X-Cyt-Workspace`` (+ ``X-Cyt-Workspace-Roots`` for ``--add-dir``) header lines."""
    primary = launch_workspace_root(config, "claude")
    if primary is None:
        return []
    lines = [f"{WORKSPACE_HEADER}: {encode_header_path(primary)}"]
    extras = _extra_workspace_roots(agent_args, primary)
    if extras:
        joined = ",".join(encode_header_path(root) for root in [primary, *extras])
        lines.append(f"{WORKSPACE_ROOTS_HEADER}: {joined}")
    return lines


def merge_custom_headers(existing: str | None, lines: list[str]) -> str:
    """Append *lines* to an ``ANTHROPIC_CUSTOM_HEADERS`` value, replacing our own names."""
    ours = {line.split(":", 1)[0].strip().lower() for line in lines}
    kept = [
        line
        for line in (existing or "").splitlines()
        if line.strip() and line.split(":", 1)[0].strip().lower() not in ours
    ]
    return "\n".join([*kept, *lines])


_OWN_HEADER_NAMES = frozenset({WORKSPACE_HEADER.lower(), WORKSPACE_ROOTS_HEADER.lower()})


def strip_workspace_headers(env: dict[str, str]) -> None:
    """Drop inherited ``X-Cyt-Workspace*`` lines from ``ANTHROPIC_CUSTOM_HEADERS``.

    A parent ``cyt launch`` (or the user's shell) may have exported them; when this launch
    does not route through our proxy they would leak local paths to the real upstream.
    Other lines are kept; the variable is removed when nothing else remains.
    """
    existing = env.get(_CUSTOM_HEADERS_ENV)
    if existing is None:
        return
    kept = [
        line
        for line in existing.splitlines()
        if line.strip() and line.split(":", 1)[0].strip().lower() not in _OWN_HEADER_NAMES
    ]
    if kept:
        env[_CUSTOM_HEADERS_ENV] = "\n".join(kept)
    else:
        env.pop(_CUSTOM_HEADERS_ENV, None)


def _apply_workspace_headers(
    env: dict[str, str],
    reportable: dict[str, str],
    *,
    config: dict[str, Any],
    agent_args: list[str],
) -> None:
    lines = claude_workspace_header_lines(config, agent_args)
    if not lines:
        strip_workspace_headers(env)
        return
    ours = "\n".join(lines)
    merged = merge_custom_headers(env.get(_CUSTOM_HEADERS_ENV), lines)
    env[_CUSTOM_HEADERS_ENV] = merged
    # Report only our lines (one-line form): pre-existing custom headers may carry secrets.
    shown = "\\n".join(lines)
    reportable[_CUSTOM_HEADERS_ENV] = shown if merged == ours else f"<existing>\\n{shown}"


def build_claude_env(
    *,
    config: dict[str, Any],
    port: int,
    endpoint: str,
    auth_binding: AgentAuthBinding | None = None,
    use_proxy: bool = True,
    switch_provider: bool = False,
    agent_args: list[str] | None = None,
) -> tuple[dict[str, str], dict[str, str]]:
    """Build process env for Claude Code; return (env, reportable non-secrets)."""
    from cyt.launch.upstream import direct_upstream_base_url

    env = dict(os.environ)
    reportable: dict[str, str] = {}
    if not use_proxy and not switch_provider:
        for name in _HOOK_MODE_UNSET_ENV_VARS:
            env.pop(name, None)
        strip_workspace_headers(env)
        return env, reportable

    if use_proxy:
        from cyt.launch.proxy_guard import LOCAL_HOST

        base_url = f"http://{LOCAL_HOST}:{port}/{endpoint}"
        _apply_workspace_headers(env, reportable, config=config, agent_args=agent_args or [])
    else:
        strip_workspace_headers(env)
        base_url = direct_upstream_base_url(config, endpoint)
    env["ANTHROPIC_BASE_URL"] = base_url
    reportable["ANTHROPIC_BASE_URL"] = base_url

    upstream = upstream_for_endpoint(config, endpoint)
    if upstream is not None and not is_canonical_upstream(upstream):
        if auth_binding is not None:
            env[auth_binding.agent_env_var] = auth_binding.token
            reportable[auth_binding.agent_env_var] = auth_binding.source
        elif token := os.environ.get("ANTHROPIC_AUTH_TOKEN"):
            env["ANTHROPIC_AUTH_TOKEN"] = token
            reportable["ANTHROPIC_AUTH_TOKEN"] = "env"
        # Claude Code must use ANTHROPIC_AUTH_TOKEN for third-party gateways; clear API key.
        env["ANTHROPIC_API_KEY"] = ""
        reportable["ANTHROPIC_API_KEY"] = '""'
        for oauth_var in _CLAUDE_OAUTH_ENV_VARS:
            env.pop(oauth_var, None)
    else:
        env.setdefault("ANTHROPIC_AUTH_TOKEN", os.environ.get("ANTHROPIC_API_KEY", ""))

    models = launch_claude_models(config)
    model_env_map = {
        "opus": "ANTHROPIC_DEFAULT_OPUS_MODEL",
        "sonnet": "ANTHROPIC_DEFAULT_SONNET_MODEL",
        "haiku": "ANTHROPIC_DEFAULT_HAIKU_MODEL",
        "subagent": "CLAUDE_CODE_SUBAGENT_MODEL",
    }
    for key, env_name in model_env_map.items():
        if key in models:
            env[env_name] = models[key]
            reportable[env_name] = models[key]

    return env, reportable


def run(
    *,
    config: dict[str, Any],
    port: int,
    endpoint: str,
    agent_args: list[str],
    auth_binding: AgentAuthBinding | None = None,
    use_proxy: bool = True,
    switch_provider: bool = False,
) -> int:
    """Exec Claude Code with proxy or direct upstream env wiring."""
    claude = find_claude()
    env, _reportable = build_claude_env(
        config=config,
        port=port,
        endpoint=endpoint,
        auth_binding=auth_binding,
        use_proxy=use_proxy,
        switch_provider=switch_provider,
        agent_args=agent_args,
    )
    reject_cmd_shim_unsafe_args(claude, agent_args, label="claude")
    try:
        result = subprocess.run([claude, *agent_args], env=env, check=False)
    except KeyboardInterrupt:
        return 130
    return int(result.returncode)
