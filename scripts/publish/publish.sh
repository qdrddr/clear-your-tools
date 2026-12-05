#!/usr/bin/env bash
# Tag and push a release (update pyproject.toml version first; see also publish-git.sh).
# Pushing the tag starts publish-crates.yml, which chains the PyPI / npm / C FFI workflows;
# CI publishes every platform. This script does NOT publish to npm unless asked:
#
#   ./scripts/publish/publish.sh                   # tag + push only (normal release)
#   ./scripts/publish/publish.sh --bootstrap-npm   # also manual npm publish (bootstrap only)
set -euo pipefail

BOOTSTRAP_NPM=0
case "${1:-}" in
"") ;;
--bootstrap-npm) BOOTSTRAP_NPM=1 ;;
-h | --help)
	sed -n '2,7p' "$0"
	exit 0
	;;
*)
	echo "error: unknown argument: $1" >&2
	exit 2
	;;
esac

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
export ROOT
version="$(
	grep -E '^version[[:space:]]*=' "${ROOT}/pyproject.toml" |
		head -1 |
		sed -E 's/^version[[:space:]]*=[[:space:]]*"(.*)".*/\1/'
)"
export version
export tag="v${version}"

# Release publishes all platforms via publish-npm-sdk.yml (single fat package).
# Manual npm publish is only for bootstrapping or emergencies and needs every
# cyt-indexer-sdk.*.node in sdk/typescript; check before tagging so a refusal pushes nothing.
if [[ "${BOOTSTRAP_NPM}" -eq 1 ]]; then
	expected_nodes=(
		cyt-indexer-sdk.darwin-arm64.node
		cyt-indexer-sdk.darwin-x64.node
		cyt-indexer-sdk.linux-arm64-gnu.node
		cyt-indexer-sdk.linux-arm64-musl.node
		cyt-indexer-sdk.linux-x64-gnu.node
		cyt-indexer-sdk.linux-x64-musl.node
		cyt-indexer-sdk.win32-arm64-msvc.node
		cyt-indexer-sdk.win32-x64-msvc.node
	)
	missing=()
	for node in "${expected_nodes[@]}"; do
		[[ -f "${ROOT}/sdk/typescript/${node}" ]] || missing+=("${node}")
	done
	if ((${#missing[@]} > 0)); then
		echo "error: refusing npm publish; missing native bindings in sdk/typescript:" >&2
		printf '  %s\n' "${missing[@]}" >&2
		exit 1
	fi
fi

# Commit pending changes with opencommit (skipped when the tree is clean).
if [[ -n "$(git -C "${ROOT}" status --porcelain)" ]]; then
	oco -n
fi
git checkout main
git pull origin main
git tag "${tag}"
git push origin "${tag}"

git tag "sdk/go/v${version}"
git push origin "sdk/go/v${version}"

# git tag -f cyt-indexer-rust-v0.1.6
# git push -f origin cyt-indexer-rust-v0.1.6

# bash scripts/publish/sync-version.sh
# export CARGO_REGISTRY_TOKEN="$(security find-generic-password -s "cyt" -a "CARGO_REGISTRY_TOKEN" -w)"
# cargo build -p cyt-indexer
# cargo test -p cyt-indexer
# cargo publish -p cyt-indexer --dry-run
# cargo publish
# gh workflow run publish-crates.yml --ref rust -f version=0.1.0

# git tag cyt-indexer-rust-v0.1.4
# git push origin cyt-indexer-rust-v0.1.4

# git tag cyt-indexer-sdk-v0.1.5
# git push origin cyt-indexer-sdk-v0.1.5
# (triggers PyPI + npm SDK publish workflows)

# npm login
# npm whoami
# npm view cyt-indexer-sdk
# cd sdk/typescript
# npm version 0.1.4 --no-git-tag-version
# npm ci
# npm test

if [[ "${BOOTSTRAP_NPM}" -ne 1 ]]; then
	echo "pushed ${tag} and sdk/go/v${version}; CI publishes crates, PyPI, npm and C FFI."
	exit 0
fi

cd "${ROOT}/sdk/typescript"
npm login
npm whoami
npm ci
npm run build:js
npm publish --access public
