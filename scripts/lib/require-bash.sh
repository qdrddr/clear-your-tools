#!/usr/bin/env bash
# Source this at the top of scripts that use bash >= 4.4 features (mapfile,
# declare -A, "${empty[@]}" under set -u). Stock macOS /bin/bash is 3.2.
# Keep this file bash 3.2 compatible so the error message is reached.
#
#   # shellcheck source=scripts/lib/require-bash.sh
#   source "$(dirname "${BASH_SOURCE[0]}")/../lib/require-bash.sh"

if [ -z "${BASH_VERSINFO:-}" ] ||
	((BASH_VERSINFO[0] < 4 || (BASH_VERSINFO[0] == 4 && BASH_VERSINFO[1] < 4))); then
	echo "error: bash >= 4.4 is required (found ${BASH_VERSION:-unknown})." >&2
	echo "  macOS: brew install bash, then make sure Homebrew's bin dir comes first in PATH." >&2
	exit 1
fi
