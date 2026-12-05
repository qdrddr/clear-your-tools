#!/usr/bin/env bash
# Dev checkout convenience wrapper — canonical script ships in src/cyt/hook/.
set -euo pipefail
# Run through bash so this works even when uv.sh was checked out without the executable bit.
exec bash "$(cd "$(dirname "${BASH_SOURCE[0]}")/../src/cyt/hook" && pwd)/uv.sh" "$@"
