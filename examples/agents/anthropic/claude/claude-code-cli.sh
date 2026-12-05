#!/usr/bin/env bash
export PORT=8834

# Cross-platform alternative that also resolves keys from the cyt keyring: cyt launch -- claude
export ANTHROPIC_API_KEY=""
# OPENROUTER_API_KEY must be exported (any OS). The macOS Keychain lookup is only a fallback.
if [[ -z "${OPENROUTER_API_KEY:-}" ]] && command -v security >/dev/null 2>&1; then
	OPENROUTER_API_KEY="$(security find-generic-password -s "cyt" -a "OPENROUTER_API_KEY" -w 2>/dev/null || true)"
fi
ANTHROPIC_AUTH_TOKEN="${OPENROUTER_API_KEY:?export OPENROUTER_API_KEY first}"
export ANTHROPIC_AUTH_TOKEN
# The proxy binds 127.0.0.1 only; "localhost" may resolve to ::1 first.
export ANTHROPIC_BASE_URL="http://127.0.0.1:${PORT}/openrouter"
export ANTHROPIC_DEFAULT_OPUS_MODEL="deepseek/deepseek-v4-pro"
export ANTHROPIC_DEFAULT_SONNET_MODEL="@preset/moonshotai-kimi-k2-6-fp4"
export ANTHROPIC_DEFAULT_HAIKU_MODEL="google/gemini-3-flash-preview"
export CLAUDE_CODE_SUBAGENT_MODEL="google/gemini-3-flash-preview"

claude --model haiku 'say hi' -p
