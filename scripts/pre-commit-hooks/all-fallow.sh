#!/usr/bin/env bash
# Run fallow checks the same way as: cd ui && task all-fallow
set -euo pipefail

# pwd -P: a logical pwd keeps an inherited Windows-style PWD (C:/...), whose drive colon
# splits the PATH entry below when the hook runs under a native launcher such as rtk.
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd -P)"
export PATH="${ROOT}/node_modules/.bin:${PATH}"

cd "${ROOT}/ui"
task all-fallow
