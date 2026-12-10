#!/usr/bin/env bash
# GitHub-hosted macOS still ships /bin/bash 3.2; pytest/prek scripts need bash >= 4.4.
set -euo pipefail

if [[ "$(uname -s)" != "Darwin" ]]; then
	exit 0
fi

if [[ -n "${BASH_VERSINFO:-}" ]] &&
	((BASH_VERSINFO[0] > 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] >= 4))); then
	exit 0
fi

if ! command -v brew >/dev/null 2>&1; then
	echo "error: Homebrew is required on macOS CI to install bash >= 4.4" >&2
	exit 1
fi

brew install bash
gnu_bash="$(brew --prefix bash)/bin"
if [[ ! -x "${gnu_bash}/bash" ]]; then
	echo "error: GNU bash not found under ${gnu_bash}" >&2
	exit 1
fi

if [[ -n "${GITHUB_PATH:-}" ]]; then
	echo "${gnu_bash}" >>"${GITHUB_PATH}"
else
	export PATH="${gnu_bash}:${PATH}"
fi

"${gnu_bash}/bash" --version | head -n1
