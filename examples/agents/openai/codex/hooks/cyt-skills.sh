#!/usr/bin/env bash
# Codex hook wrapper for `cyt hook --stdin`. Codex hooks use a minimal PATH (inherit = "core"),
# so do not rely on `uv` or `cyt` being on PATH — use the repo venv or absolute paths.
set -euo pipefail

# API keys for the [rerank, llm] pipelines are resolved by cyt itself on every OS: exported env
# vars, ~/.config/cyt/.env, or the OS keyring written by `cyt setup` (macOS Keychain, Windows
# Credential Manager, Secret Service on Linux). Nothing to look up here.

CYT_REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/../../../../.." && pwd)"
CLI="${CYT_REPO}/src/cyt/proxy/cli.py"
DEBUG_ARGS=()
if [[ "${CYT_SKILLS_DEBUG:-}" == 1 || "${CYT_SKILLS_DEBUG:-}" == true ]]; then
	DEBUG_ARGS=(--debug)
fi

if [[ -f "${CYT_REPO}/pyproject.toml" && -f "${CLI}" ]]; then
	# .venv/bin (macOS/Linux) or .venv/Scripts (Windows, run via Git Bash).
	for VENV_PY in "${CYT_REPO}/.venv/bin/python" "${CYT_REPO}/.venv/Scripts/python.exe"; do
		if [[ -x "${VENV_PY}" ]]; then
			exec "${VENV_PY}" "${CLI}" hook --stdin "${DEBUG_ARGS[@]}"
		fi
	done
	for uv in "${UV:-}" "$(command -v uv 2>/dev/null || true)" /opt/homebrew/bin/uv /usr/local/bin/uv "${HOME}/.local/bin/uv" "${HOME}/.cargo/bin/uv"; do
		if [[ -n "${uv}" && -x "${uv}" ]]; then
			exec "${uv}" run --directory "${CYT_REPO}" src/cyt/proxy/cli.py hook --stdin "${DEBUG_ARGS[@]}"
		fi
	done
fi

for cyt in "$(command -v cyt 2>/dev/null || true)" /opt/homebrew/bin/cyt /usr/local/bin/cyt "${HOME}/.local/bin/cyt"; do
	if [[ -n "${cyt}" && -x "${cyt}" ]]; then
		exec "${cyt}" hook --stdin "${DEBUG_ARGS[@]}"
	fi
done

echo "cyt-skills.sh: no python/uv/cyt found for ${CYT_REPO}" >&2
exit 127
