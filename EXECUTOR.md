# Executor

[Executor](https://github.com/UsefulSoftwareCo/executor) is a local MCP aggregator and
Code Mode sandbox. Clear Your Tools integrates with Executor **only in hook injection mode**
(`agents.<agent>.tools.inject_via: hook`) when `executor` is listed in `tools.hook.tools_from`
(scalar or YAML list; default is `[cyt_mcp]` only) in `~/.config/cyt/config.yaml`. Older configs that
still use `pruning.inject_via` / `pruning.tools.hook.*` keep working until `cyt config migrate`
rewrites them (see [CONFIG.md](CONFIG.md#schema-migration)). Proxy injection does not use Executor.
Multiple hook sources can be active at once; executor tools are tagged
`cyt_catalog_source: executor` in the master catalog.

---

## Install

```bash
npm install -g executor   # or: pnpm add -g / bun add -g / yarn global add
executor install          # install the durable background service
executor web              # open the web UI in your browser
```

The integrations page is usually at:

<http://localhost:4789/integrations> (the default `tools.hook.executor_url` is
`http://localhost:4789`)

---

## Configure

Log in to Executor, then:

1. **Copy your Authentication Bearer Key** from the UI. Use the raw token only — do not include a
   `Bearer` prefix.
2. **Add at least one MCP server** under Integrations. Examples: [Context7](https://context7.com) or
   [DeepWiki](https://deepwiki.com).

Export the token for CYT:

Run `cyt hook daemon status`; it should prompt for `EXECUTOR_TOKEN` and store it in the keyring.

```bash
export EXECUTOR_TOKEN='<your-token>'
```

Or add it to `~/.config/cyt/.env`. CYT reads the env var named by
`tools.hook.executor_token_var` (default: `EXECUTOR_TOKEN`).

---

## Use with CYT

With Executor running and at least one MCP server configured:

- **Hook injection** — `cyt hook` fetches tools from `http://localhost:4789` (override with
  `tools.hook.executor_url` in `~/.config/cyt/config.yaml`). Requires
  `agents.<agent>.tools.inject_via: hook`.
- **Proxy injection** — does not use Executor; tools are pruned from the upstream request body.
- **Offline snapshot** — `cyt executor save` writes the current catalog to
  `~/.config/cyt/mcp-definitions.json`.
- Cached requests are also saved to `~/.config/cyt/cache/executor-catalog/` dir

See [CONFIG.md](CONFIG.md#tool-hook-injection) for hook and executor settings.
