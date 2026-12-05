"""Runtime environment summary printed before proxy or agent start."""

from __future__ import annotations

import sys
from pathlib import Path
from typing import Any, Literal

from cyt.config import reverse_debug_log_dir
from cyt.launch.agent_credentials import AgentAuthBinding
from cyt.launch.config import codex_env_key_name
from cyt.launch.proxy_guard import LOCAL_HOST
from cyt.launch.upstream import AgentName, direct_upstream_base_url
from cyt.platform.compat import is_windows

AgentRecipe = Literal["claude", "codex", "cursor"]


def _print_section(title: str, lines: list[str]) -> None:
    print(f"\n{title}", file=sys.stderr)
    for line in lines:
        print(line, file=sys.stderr)


def _format_sources(credential_sources: dict[str, str]) -> list[str]:
    lines: list[str] = []
    for name, source in sorted(credential_sources.items()):
        lines.append(f"  {name}: {source}")
    return lines


def _server_summary_lines(
    *,
    port: int,
    endpoint: str | None,
    agent: AgentName | None = None,
    hook_mode: bool = False,
) -> list[str]:
    from cyt.hook.port import hook_url_for_port

    title = "hook server" if hook_mode else "proxy"
    lines = [f"  port: {port}", f"  mode: {title}"]
    if agent is not None:
        lines.append(f"  agent: {agent}")
    lines.append(f"  health: http://{LOCAL_HOST}:{port}/health")
    lines.append(f"  hook: {hook_url_for_port(port)}")
    if endpoint is not None and not hook_mode:
        lines.append(f"  endpoint: http://{LOCAL_HOST}:{port}/{endpoint}")
    return lines


# Recipes are copy-paste snippets: POSIX shell syntax, or PowerShell on Windows.


def _env_placeholder_line(name: str, source: str) -> str:
    """Line that sets *name* to a value the user fills in."""
    if is_windows():
        return f'$env:{name} = "..."  # {source}'
    return f"export {name}=...  # {source}"


def _env_literal_line(name: str, value: str) -> str:
    if is_windows():
        return f'$env:{name} = "{value}"'
    return f'export {name}="{value}"'


def _env_copy_line(name: str, from_name: str) -> str:
    """Line that sets *name* from another environment variable."""
    if is_windows():
        return f"$env:{name} = $env:{from_name}"
    return f'export {name}="${from_name}"'


def _curl_command() -> str:
    # Windows PowerShell 5.1 aliases ``curl`` to Invoke-WebRequest.
    return "curl.exe" if is_windows() else "curl"


def _line_continuation() -> str:
    return " `" if is_windows() else " \\"


def _codex_override_arg(value: str, *, posix_quote: bool = True) -> str:
    """Quote a Codex ``-c key="value"`` TOML override for the recipe's shell."""
    if is_windows():
        # TOML literal strings avoid embedded double quotes, which Windows PowerShell 5.1
        # drops when passing arguments to native commands.
        return '"' + value.replace('"', "'") + '"'
    return f"'{value}'" if posix_quote else value


def _credential_export_lines(credential_sources: dict[str, str]) -> list[str]:
    lines: list[str] = []
    for name, source in sorted(credential_sources.items()):
        lines.append(_env_placeholder_line(name, source))
    return lines


def _proxy_recipe_credential_sources(
    credential_sources: dict[str, str],
    *,
    auth_binding: AgentAuthBinding | None = None,
) -> dict[str, str]:
    """Proxy-only credentials (exclude agent-facing auth copied from upstream keys)."""
    agent_var = auth_binding.agent_env_var if auth_binding is not None else None
    return {name: source for name, source in credential_sources.items() if name != agent_var}


def _proxy_recipe_lines(
    *,
    port: int,
    endpoint: str | None,
    upstream_url: str | None,
    credential_sources: dict[str, str],
    config_path: Path | None = None,
    agent: AgentName | None = None,
    auth_binding: AgentAuthBinding | None = None,
    debug: bool = False,
    debug_dry_run: bool = False,
    debug_strict: bool = False,
) -> list[str]:
    lines = ["# Manual proxy recipe (reproduce this launch)"]
    proxy_sources = _proxy_recipe_credential_sources(
        credential_sources,
        auth_binding=auth_binding,
    )
    lines.extend(_credential_export_lines(proxy_sources))
    if lines == ["# Manual proxy recipe (reproduce this launch)"]:
        lines.append("# (no credential env vars required for this run)")
    proxy_cmd = f"cyt proxy --port {port}"
    if config_path is not None:
        proxy_cmd += f" --config {config_path}"
    if upstream_url:
        proxy_cmd += f" --upstream {upstream_url}"
    if agent is not None:
        proxy_cmd += f" --launch-agent {agent}"
    if debug:
        proxy_cmd += " --debug"
    if debug_dry_run:
        proxy_cmd += " --debug-dry-run"
        if debug_strict:
            proxy_cmd += " --debug-strict"
    lines.append(proxy_cmd)
    lines.append(f"{_curl_command()} -s http://{LOCAL_HOST}:{port}/health")
    if endpoint is not None:
        lines.append(f"# Proxy endpoint: http://{LOCAL_HOST}:{port}/{endpoint}")
    return lines


def _hook_recipe_lines(
    *,
    port: int,
    config_path: Path | None = None,
) -> list[str]:
    lines = ["# Manual hook-server recipe (reproduce this launch)"]
    hook_cmd = "cyt hook daemon start --unattended"
    if config_path is not None:
        hook_cmd += f" --config {config_path}"
    lines.append(hook_cmd)
    lines.append(f"{_curl_command()} -s http://{LOCAL_HOST}:{port}/health")
    lines.append("# Agent LLM traffic uses the configured upstream directly (no reverse proxy)")
    return lines


def _claude_recipe_lines(
    *,
    port: int,
    endpoint: str,
    auth_binding: AgentAuthBinding | None = None,
    key_var_name: str | None = None,
    hook_mode: bool = False,
    switch_provider: bool = False,
    config: dict[str, Any] | None = None,
) -> list[str]:
    lines = ["# Manual Claude Code recipe"]
    if hook_mode and not switch_provider:
        lines.append('claude --model haiku -p "say hi"')
        lines.append("# Uses existing Claude auth/settings; CYT injects via hooks only")
        return lines

    if auth_binding is not None:
        lines.append(_env_placeholder_line(auth_binding.agent_env_var, auth_binding.source))
        lines.append(_env_literal_line("ANTHROPIC_API_KEY", ""))
    elif key_var_name:
        lines.append(_env_literal_line("ANTHROPIC_API_KEY", ""))
        lines.append(_env_copy_line("ANTHROPIC_AUTH_TOKEN", key_var_name))
    else:
        lines.append(_env_copy_line("ANTHROPIC_AUTH_TOKEN", "ANTHROPIC_API_KEY"))

    if switch_provider and config is not None:
        base_url = direct_upstream_base_url(config, endpoint)
        lines.append(_env_literal_line("ANTHROPIC_BASE_URL", base_url))
    else:
        lines.append(
            _env_literal_line("ANTHROPIC_BASE_URL", f"http://{LOCAL_HOST}:{port}/{endpoint}"),
        )
    lines.append('claude --model haiku -p "say hi"')
    return lines


def _codex_recipe_lines(
    *,
    port: int,
    endpoint: str,
    env_key: str,
    auth_binding: AgentAuthBinding | None = None,
    hook_mode: bool = False,
    switch_provider: bool = False,
    config: dict[str, Any] | None = None,
) -> list[str]:
    if hook_mode and not switch_provider:
        from cyt.agents.codex.launch import hook_mode_codex_launch_args

        lines = ["# Manual Codex recipe"]
        launch_args = hook_mode_codex_launch_args()
        if launch_args:
            lines.append(f"codex -m gpt-5.4-mini{_line_continuation()}")
            override = _codex_override_arg(launch_args[1], posix_quote=False)
            lines.append(f"  {launch_args[0]} {override}")
        else:
            lines.append("codex -m gpt-5.4-mini")
        lines.append("# Uses existing Codex provider/auth; CYT injects via hooks only")
        return lines

    source = auth_binding.source if auth_binding is not None else "resolved"
    if switch_provider and config is not None:
        from cyt.agents.codex.launch import build_switch_provider_codex_args

        args = build_switch_provider_codex_args(
            config=config,
            endpoint=endpoint,
            env_key=env_key,
        )
        lines = [
            "# Manual Codex recipe (--switch-provider)",
            _env_placeholder_line(env_key, source),
            f"codex -m gpt-5.4-mini{_line_continuation()}",
        ]
        for index in range(0, len(args), 2):
            suffix = _line_continuation() if index + 2 < len(args) else ""
            override = _codex_override_arg(args[index + 1], posix_quote=False)
            lines.append(f"  {args[index]} {override}{suffix}")
        return lines

    base_url = f"http://127.0.0.1:{port}/{endpoint}/v1"
    overrides = (
        'model_provider="cyt"',
        f'model_providers.cyt.base_url="{base_url}"',
        'model_providers.cyt.wire_api="responses"',
        f'model_providers.cyt.env_key="{env_key}"',
    )
    lines = [
        "# Manual Codex recipe",
        _env_placeholder_line(env_key, source),
        f"codex -m gpt-5.4-mini{_line_continuation()}",
    ]
    for index, override in enumerate(overrides):
        suffix = _line_continuation() if index + 1 < len(overrides) else ""
        lines.append(f"  -c {_codex_override_arg(override)}{suffix}")
    return lines


def _injection_path_lines(config: dict[str, Any]) -> list[str]:
    from cyt.config import inject_via_map

    mode = inject_via_map(config)
    return [
        f"  injection path: {mode}  (agents.*.tools.inject_via)",
    ]


def _debug_log_lines(*, endpoint: str, debug_log_dir: Path) -> list[str]:
    return [
        "# Debug request snapshots (append-only JSON arrays):",
        f"  {debug_log_dir}/{endpoint}-original.json  # before pruning",
        f"  {debug_log_dir}/{endpoint}.json           # after pruning",
        f"  {debug_log_dir}/{endpoint}-proxy.log      # pruning text log",
    ]


def _launch_env_source_lines(
    launch_env: dict[str, str],
    credential_sources: dict[str, str],
) -> list[str]:
    lines: list[str] = []
    for key, value in sorted(launch_env.items()):
        if key in credential_sources:
            continue
        if key.endswith(("_TOKEN", "_API_KEY")) or "AUTH" in key:
            lines.append(f"  {key}: {value}")
        else:
            lines.append(f"  {key}={value}")
    return lines


def _cursor_recipe_lines() -> list[str]:
    return [
        "# Manual Cursor recipe",
        "cursor .",
        "# Pruned skills/tools inject via ~/.cursor/hooks.json + cyt-client rules file",
        "# Requires agents.*.tools.inject_via: hook",
    ]


def _agent_recipe_lines(
    *,
    agent: AgentName,
    port: int,
    endpoint: str,
    config: dict[str, Any] | None,
    auth_binding: AgentAuthBinding | None,
    hook_mode: bool = False,
    switch_provider: bool = False,
) -> list[str]:
    if agent == "claude":
        key_var_name = None
        if config is not None:
            from cyt.launch.upstream_credentials import (
                is_canonical_upstream,
                lookup_upstream_key_var,
                upstream_for_endpoint,
            )

            upstream = upstream_for_endpoint(config, endpoint)
            if upstream is not None and not is_canonical_upstream(upstream):
                key_var_name = lookup_upstream_key_var(config, upstream)
        return _claude_recipe_lines(
            port=port,
            endpoint=endpoint,
            auth_binding=auth_binding,
            key_var_name=key_var_name,
            hook_mode=hook_mode,
            switch_provider=switch_provider,
            config=config,
        )

    if agent == "cursor":
        return _cursor_recipe_lines()

    env_key = codex_env_key_name(config or {})
    return _codex_recipe_lines(
        port=port,
        endpoint=endpoint,
        env_key=env_key,
        auth_binding=auth_binding,
        hook_mode=hook_mode,
        switch_provider=switch_provider,
        config=config,
    )


def print_runtime_env_report(
    *,
    quiet: bool,
    credential_sources: dict[str, str],
    port: int,
    endpoint: str | None,
    upstream_url: str | None,
    include_agent_recipe: bool,
    agent: AgentName | None = None,
    launch_env: dict[str, str] | None = None,
    config: dict[str, Any] | None = None,
    config_path: Path | None = None,
    auth_binding: AgentAuthBinding | None = None,
    debug: bool = False,
    debug_dry_run: bool = False,
    debug_strict: bool = False,
    hook_mode: bool = False,
    switch_provider: bool = False,
) -> None:
    """Print env summary and manual recipes to stderr."""
    if quiet:
        return

    source_lines: list[str] = []
    if config is not None and endpoint is not None and (not hook_mode or switch_provider):
        from cyt.launch.upstream_credentials import (
            describe_upstream_key_var_resolution,
            format_upstream_key_var_resolution_line,
            upstream_for_endpoint,
        )

        upstream = upstream_for_endpoint(config, endpoint)
        if resolution := describe_upstream_key_var_resolution(config, upstream, agent=agent):
            source_lines.append(format_upstream_key_var_resolution_line(resolution))

    source_lines.extend(_format_sources(credential_sources))
    if launch_env:
        source_lines.extend(_launch_env_source_lines(launch_env, credential_sources))

    server_title = "Hook server:" if hook_mode else "Proxy:"
    _print_section(
        server_title,
        _server_summary_lines(
            port=port,
            endpoint=endpoint,
            agent=agent,
            hook_mode=hook_mode,
        ),
    )
    _print_section("Vars used this run:", source_lines or ["  (none)"])

    recipe_title = "Manual hook recipe:" if hook_mode else "Manual proxy recipe:"
    recipe_lines = (
        _hook_recipe_lines(port=port, config_path=config_path)
        if hook_mode
        else _proxy_recipe_lines(
            port=port,
            endpoint=endpoint,
            upstream_url=upstream_url,
            credential_sources=credential_sources,
            config_path=config_path,
            agent=agent,
            auth_binding=auth_binding,
            debug=debug,
            debug_dry_run=debug_dry_run,
            debug_strict=debug_strict,
        )
    )
    _print_section(recipe_title, recipe_lines)

    if (debug or debug_dry_run) and config is not None:
        debug_lines = _injection_path_lines(config)
        if endpoint is not None and not hook_mode:
            debug_lines.extend(
                _debug_log_lines(
                    endpoint=endpoint,
                    debug_log_dir=reverse_debug_log_dir(config).resolve(),
                ),
            )
        elif hook_mode:
            debug_lines.append("  # Hook mode: agent LLM requests bypass the reverse proxy")
        _print_section("Debug:", debug_lines)

    if not include_agent_recipe or agent is None or endpoint is None:
        return

    _print_section(
        "Manual agent recipe:",
        _agent_recipe_lines(
            agent=agent,
            port=port,
            endpoint=endpoint,
            config=config,
            auth_binding=auth_binding,
            hook_mode=hook_mode,
            switch_provider=switch_provider,
        ),
    )
