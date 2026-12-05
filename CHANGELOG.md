# Changelog

Releases 1.0.0 through the current 2.x line are tagged in git (`vX.Y.Z`) and published on PyPI;
this file only records the entries below. Use `git log vA.B.C..vX.Y.Z` for the full history.

## Unreleased

### Added

- Dual-scope CYT install: one `cyt hook <agent>` wizard configures Global User and workspace-scoped
  cyt-mcp (`cyt-mcp-usr` + `cyt-mcp-ws`; the old `cyt-mcp` / `cyt-mcp-workspace` keys are still recognized)
  with workspace artifacts under `.agents/cyt/config/` (legacy `.<agent>/cyt/` is still read).
- Each cyt-mcp instance (global and workspace) pushes its tool catalog to the hook daemon via
  `POST /hook/catalog/register`; the daemon merges global + workspace registrations per hook request.
- Hook daemon per-request config merge from `.agents/cyt/config/config.yaml` over global CYT config.
- `cyt hook --uninstall-workspace` removes project-scoped cyt-mcp only.

## 1.0.0

Major release: agent modules reorganization. Old import paths were removed without deprecation shims.

### Migration

| Old import | New import |
| --- | --- |
| `cyt.launch.claude` | `cyt.agents.claude.launch` |
| `cyt.launch.codex` | `cyt.agents.codex.launch` |
| `cyt.launch.cursor` | `cyt.agents.cursor.launch` |
| `cyt.skills.hook_setup` | `cyt.hook.setup_wizard` |
| Cursor payload normalize in `cyt_client` | Server: `cyt.agents.cursor.skills_hook.normalize_cursor_payload` |
| Anthropic proxy skills helpers in `cyt.skills.proxy_inject` | `cyt.agents.claude.skills_proxy` (facade re-exports remain) |
| OpenAI proxy skills helpers in `cyt.skills.proxy_inject` | `cyt.agents.codex.skills_proxy` (facade re-exports remain) |
| `cyt.common.agents` | Still valid; types also in `cyt.agents._types` |

### Highlights

- `cyt/agents/{claude,codex,cursor}/` — launch, hook install, proxy wiring, skills_hook, skills_proxy
- `cyt_client` stays stdlib-only; sends `cyt_agent` and raw Cursor JSON; server normalizes
- Cursor agent-transcript JSONL parsing for skills search query
- Optional extras: `claude`, `codex`, `cursor`, `agents`
