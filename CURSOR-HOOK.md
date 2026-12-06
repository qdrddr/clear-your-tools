# Stop Drowning Your Cursor/Grok Build Agent in MCP Noise

Are you manually toggling MCP tools on and off? Typing *"use the XYZ tool"* to force skipping irrelevant
tools?
You're fighting a losing battle against context bloat—and paying for every wasted token.

## The Problem: Too Much Signal, Not Enough Relevance

Agent harnesses dump **every** MCP tool into the LLM context on **every** request. Even frontier
models suffer from information overload, hunting for needles in haystacks while your token bill grows.

Take Google Calendar's `events.list`: it exposes 20+ properties. For a simple prompt like *"When is
my first meeting tomorrow?"*, only 5 fields matter. The rest are schema noise that confuse the model
and burn context window.
See more tool examples in the [chunk-your-tools examples](https://github.com/qdrddr/chunk-your-tools/tree/main/examples).

Skills have the opposite problem. The agent sees only a short frontmatter description. Write it too
short, and the LLM misses it semantically. Write it too long, and you drown the context. Either way,
you end up manually adding and removing `SKILL.md` files mid-project.
See more skill examples in the [chunk-your-skills examples](https://github.com/qdrddr/chunk-your-skills/tree/main/examples).

## The Fix: CYT

**CYT** (`clear-your-tools`) automatically injects only the relevant context your agent needs, when
it needs it.

It works by **chunking** tools and skills into granular pieces, running them through a pruning
pipeline, and **recomposing** a "skinny" version:

- **Tools:** Drops irrelevant tools, optional properties, and enum values. Keeps schema intact.
- **Skills:** Decomposes markdown into semantic nodes (frontmatter, headers, prose), then restores
  only the relevant sections in their original hierarchy.

CYT uses three gating strategies—**BM25 lexical search**, **reranking**, and **LLM evaluation**—to
decide what survives without breaking JSON schema or markdown structure.

**Example:** A GitHub `create_issue` tool has properties `title` (required), `body`, and `labels`.
If your prompt doesn't need labeling, CYT drops `labels` entirely. The tool still validates; the LLM
just sees less noise.

## Why Cursor Needs MCPC + Hooks

Claude Code and Codex allow HTTP request interception via a reverse proxy. **Cursor does not**
(unless you BYOK). So CYT uses **hooks** instead.

Here's the problem: Cursor's `beforeSubmitPrompt` hook currently cannot mutate the tool list or add
direct context. Until it supports `additional_content`, we work around it by moving all content into
the `.cursor/rules/cyt-injection.mdc` file that Cursor always reads.

Here's the catch with hooks: It does not allow manipulate tools in the agent; so we have to move them
out of Cursor and into an MCP aggregator.

**MCPC** is that aggregator. It hosts your servers; CYT dynamically exposes only the relevant
subset back to Cursor via project rules.

### Install & Configure (cyt-mcp — recommended)

Install [UV](https://docs.astral.sh/uv/getting-started/installation/), then:

```bash
uv tool install 'clear-your-tools[cyt-mcp]'
cyt hook grok-build
```

The wizard migrates backend MCP servers into two layers:

| Layer | Backend defs | MCP frontend key | Agent MCP file |
| --- | --- | --- | --- |
| User-global | `~/.config/cyt/mcp/<agent>.json` | `cyt-mcp-usr` | `~/.cursor/mcp.json` |
| Project | `.agents/cyt/config/mcp/<agent>.json` | `cyt-mcp-ws` | `.cursor/mcp.json` |

The cyt-mcp settings for each layer live in `~/.config/cyt/mcp-config.yaml` (user-global) and
`.agents/cyt/config/mcp-config.yaml` (project). Both frontends use stdio by default (`command: cyt-mcp` with
`CYT_WORKSPACE=${workspaceFolder}`). If the same backend name exists in both layers, the user-global
copy wins and the workspace frontend omits it.

CYT injects full tool schemas via hooks while the agent sees minimal MCP stubs from cyt-mcp.

**Cursor MCP allowlist:** hooks can **deny** bad tool calls but returning `allow` does not bypass
Cursor's separate MCP approval UI. Add **`cyt-mcp-usr`** and **`cyt-mcp-ws`** (or individual stub
tool names) under **Settings → Tools & MCP → allowlist** to avoid per-call approval prompts.

**Legacy MCPC path** (optional): install `@apify/mcpc` and set `tools.hook.tools_from: [mcpc]`.

```bash
uv tool install 'clear-your-tools[all]'
npm install -g @apify/mcpc
cyt hook grok-build
```

mcpc signs in to OAuth servers itself. For a session that needs sign-in (or whose token expired), run
`mcpc login <server-url>` and then `mcpc @<session> restart`. CYT does not restart such sessions on
its own; it logs this hint once, and restarts other non-live sessions with a backoff from 5 s up to
300 s.

CYT will now create and update `.cursor/rules/cyt-injection.mdc` automatically as you submit prompts,
injecting only the tool schemas and skill chunks relevant to your current intent.

<p align="center">
  <img src="assets/Cursor-hook.gif" alt="CYT Cursor hook pruning and injecting relevant MCP tools and skills" />
</p>

## What You Gain

- **~30% token reduction** on typical agent sessions.
- **Higher accuracy:** Less noise means fewer hallucinations and wrong tool picks.
- **Fewer steps:** No more "chicken-and-egg" discovery loops where the LLM can't choose a tool it
  hasn't seen.
- **Smart deduplication:** If a skill or tool is already exposed in the session, CYT won't re-inject
  it. If a skill's name + description is already strong enough, CYT gates itself to avoid
  double-spending context.

## Bonus: Skills over MCP

Stop copying `SKILL.md` files across projects. Host skills remotely and let CYT pull and prune them
on the fly:

```bash
mcpc connect https://mcp.skillsovermcp.com/mcp/upstash/context7 @context7-skill
cyt hook daemon restart
cyt hook grok-build
```

## Dual-scope MCP (Global User + workspace)

One `cyt hook grok-build` run from a repo configures **two** cyt-mcp servers in Cursor:

| Layer | Agent MCP file | Server defs | CYT config | MCP config |
| --- | --- | --- | --- | --- |
| **Global User** | `~/.cursor/mcp.json` (`cyt-mcp-usr`) | `~/.config/cyt/mcp/cursor.json` | `~/.config/cyt/config.yaml` | `~/.config/cyt/mcp-config.yaml` |
| **Workspace-scoped** | `.cursor/mcp.json` (`cyt-mcp-ws`) | `.agents/cyt/config/mcp/cursor.json` | `.agents/cyt/config/config.yaml` | `.agents/cyt/config/mcp-config.yaml` |

Hooks stay **global only** (`~/.cursor/hooks.json`). Workspace behavior uses hook payload `workspace_roots`:

- The hook daemon deep-merges `~/.config/cyt/config.yaml` with `.agents/cyt/config/config.yaml` per request.
- Each live cyt-mcp instance (global + workspace, stdio or HTTP) **pushes** its tool catalog to
  the hook daemon via `POST /hook/catalog/register`. The daemon merges global + workspace
  registrations per hook request.

Remove workspace artifacts only:

```bash
cyt hook grok-build --uninstall-workspace
```

Committing `.agents/cyt/` is optional (the wizard does not edit `.gitignore`).

A workspace `config.yaml` cannot set models, URLs, executables or credential variables, and can only
narrow `tools.sequence` / `tools.hook.tools_from`; workspace MCP server definitions can be gated
behind `cyt-mcp trust` with `CYT_MCP_WORKSPACE_TRUST=1`. See
[Workspace config and trust](CONFIG.md#workspace-config-and-trust).

## MCP & skills permissions

Disable MCP servers/tools or skills without editing MCP JSON or moving `SKILL.md` files. Policy lives in cyt config only:

| Layer | Config path |
| --- | --- |
| **Global** | `~/.config/cyt/config.yaml` |
| **Workspace** | `.agents/cyt/config/config.yaml` |

Example global policy:

```yaml
tools:
  permissions:
    deny:
      - jcodemunch
      - fff/find_files
skills:
  permissions:
    deny:
      - noisy-skill
agents:
  cursor:
    tools:
      permissions:
        deny: [gitnexus]
```

Older configs that still use `mcp.permissions` keep working; `cyt config migrate` rewrites them
to `tools.permissions` (see [CONFIG.md](CONFIG.md)).

Effective deny lists are the **union** of global, `agents.<agent>`, and workspace layers (not deep-merged arrays).

```bash
cyt permissions show
cyt permissions mcp servers list
cyt permissions mcp servers disable jcodemunch --scope global --agent all
cyt permissions mcp tools disable fff/find_files --scope workspace
cyt permissions skills list
cyt permissions skills disable noisy-skill
cyt permissions export --format claude --output ~/.claude/settings.json
```

Use `--scope global|workspace` for writes, `--scope effective` (default) for list/show. After MCP
changes, restart the agent or refresh cyt-mcp.

The legacy `enabled` key in `cyt/mcp/<agent>.json` is kept in sync for compatibility but is
**not used at runtime** — only `config.yaml` permissions deny lists control which servers load.
Wizard migration copies `enabled: false` entries into config deny automatically.

The same commands work via `cyt-mcp permissions ...`.

### Remote servers that need sign-in (OAuth)

Remote MCP servers (`url` entries, streamable HTTP or SSE) that use OAuth work behind cyt-mcp on
Windows, macOS and Linux. Once a server is moved behind cyt-mcp, the agent's own sign-in no
longer applies, so cyt-mcp signs in itself:

- A remote server with no static credential (`headers.Authorization`, a bearer `auth` string) is
  treated as possibly needing OAuth. Nothing happens unless the server answers `401`.
- When a server asks for sign-in, cyt-mcp opens your browser once and keeps serving the other
  servers meanwhile. After you approve, the server's tools appear without restarting the agent.
- Tokens are shared by every cyt-mcp process and survive restarts. They are stored encrypted in
  `~/.config/cyt/mcp/oauth/`; the encryption key is kept in the OS keyring (a `0600` key file is
  used when no keyring is available).

```bash
cyt-mcp auth status --agent cursor        # which remote servers are signed in
cyt-mcp auth login <server> --agent cursor # sign in now (prints the URL; use over SSH/headless)
cyt-mcp auth logout <server> --agent cursor
```

Servers defined in a project's workspace config never open a browser on their own; run
`cyt-mcp auth login <server>` for those.

Per-server options, in `cyt/mcp/<agent>.json`:

```json
{
  "mcpServers": {
    "example": {
      "url": "https://mcp.example.com/mcp",
      "cyt_oauth": { "client_id": "...", "client_secret": "...", "scopes": ["read"], "callback_port": 33418 }
    },
    "no-oauth": { "url": "https://internal.example.com/mcp", "cyt_oauth": false }
  }
}
```

Agent-specific fields are understood as written by each agent: Claude Code `"type": "sse"` and
`"oauth": {"clientId", "callbackPort"}`, Cursor `"auth": {"CLIENT_ID", "CLIENT_SECRET", "scopes"}`,
Codex `bearer_token_env_var`, `http_headers` and `env_http_headers`.

| Environment variable | Effect |
| --- | --- |
| `CYT_MCP_OAUTH=0` | Turn off OAuth handling in cyt-mcp entirely |
| `CYT_MCP_OAUTH_AUTO_LOGIN=0` | Never open a browser automatically; use `cyt-mcp auth login` |
| `CYT_MCP_OAUTH_NO_BROWSER=1` | Only print the sign-in URL (also the default over SSH and on Linux without a display) |
| `CYT_MCP_OAUTH_RETRY_SECONDS` | Minimum gap between automatic sign-in attempts per server (default 600) |
| `CYT_MCP_OAUTH_DIR` | Token store location |
| `CYT_MCP_OAUTH_KEYRING=0` | Keep the encryption key in a file instead of the OS keyring |

The redirect listener binds `127.0.0.1` on a port derived from the server URL (33400–33899), so
the registered redirect URI stays the same between sign-ins. The sign-in helper logs to
`~/.config/cyt/mcp/oauth/login.log`.

## Build Your Own

Want granular pruning in your own harness? The underlying chunkers are open-source (Apache 2.0) with
bindings for Python, TypeScript, C, Go, and natively in Rust:

```bash
cargo install chunk-your-tools
cargo install chunk-your-skills

# Test with CLI before embedding into your app
chunk-your-skills decompose --help
chunk-your-skills recompose --help

chunk-your-tools decompose --help
chunk-your-tools recompose --help
```

- **[`chunk-your-tools`](https://github.com/qdrddr/chunk-your-tools):** Decomposes tools into required properties,
  optional properties, and enums. Restores the shape based on the survivors.
- **[`chunk-your-skills`](https://github.com/qdrddr/chunk-your-skills):** Decomposes skills into frontmatter
  and markdown header nodes. Restores the SKILL file hierarchy, index, and structure.

Give the repos a star if you find them useful.

---

<details>
<summary><strong>FAQ</strong></summary>

**Why not just use progressive tool discovery?**
Discovery adds expensive reasoning steps, and the LLM still can't select a tool it has never seen.
CYT closes that gap by direct injection.

**Why MCPC specifically?**
It is reliable under heavy load where other aggregators flake or flap.

**What if Cursor adds `additional_content` support to hooks?**
CYT already implements it. The moment Cursor enables it, injection will work natively without the
MCPC workaround.

</details>

---

**Ready to cut the noise?**

```bash
uv tool install 'clear-your-tools[all]'
cyt hook grok-build
```
