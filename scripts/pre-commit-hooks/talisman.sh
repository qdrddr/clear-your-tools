#!/usr/bin/env bash
# Run talisman's pre-commit secret scan from the official release binary.
#
# The upstream prek/pre-commit hook (language: golang) runs `go install ./...`
# on the talisman repo, whose main package lives in ./cmd, so the hook binary
# is named cmd.exe on Windows. Microsoft Defender's attack surface reduction
# rule "Block use of copied or impersonated system tools"
# (C0033C00-D16D-4114-A5A0-DC9B3A7D2CEB) blocks that file, so the hook could
# not run on managed Windows machines. This script downloads the release
# binary under its real name, checks it against a pinned SHA-256 and caches it.
#
# Bump TALISMAN_VERSION and every checksum together (from the release's
# `checksums` asset). Keep this file bash 3.2 compatible.
set -euo pipefail

TALISMAN_VERSION="1.37.0"

case "$(uname -s)" in
Linux*) os="linux" ;;
Darwin*) os="darwin" ;;
MINGW* | MSYS* | CYGWIN*) os="windows" ;;
*)
	echo "talisman.sh: unsupported OS $(uname -s)" >&2
	exit 1
	;;
esac

case "$(uname -m)" in
x86_64 | amd64) arch="amd64" ;;
aarch64 | arm64) arch="arm64" ;;
i386 | i686) arch="386" ;;
*)
	echo "talisman.sh: unsupported CPU $(uname -m)" >&2
	exit 1
	;;
esac

# Git Bash on Windows ARM64 runs as x86_64 under emulation; prefer the native
# binary when the OS reports ARM64.
if [ "${os}" = "windows" ] && [ "${PROCESSOR_ARCHITEW6432:-${PROCESSOR_ARCHITECTURE:-}}" = "ARM64" ]; then
	arch="arm64"
fi

asset="talisman_${os}_${arch}"
if [ "${os}" = "windows" ]; then
	asset="${asset}.exe"
fi

case "${asset}" in
talisman_darwin_amd64) sha256="9a67e015d6c99650c45d653ce4a597f885bf661164c2671f08a3827013b277fb" ;;      # pragma: allowlist secret
talisman_darwin_arm64) sha256="4806746b2ba0190941f0606853990b4da6eb7df2d64c261212a6aa66eb6b15c2" ;;      # pragma: allowlist secret
talisman_linux_386) sha256="8de2384ecd56fbf1d51b08db4670a067b3209244a1707ed941ec64ee3af0041f" ;;         # pragma: allowlist secret
talisman_linux_amd64) sha256="8e0ae8bb7b160bf10c4fa1448beb04a32a35e63505b3dddff74a092bccaaa7e4" ;;       # pragma: allowlist secret
talisman_linux_arm64) sha256="ca706f428a45d7a4ed3cc5c3cf7b3e5b0dfce6f2f584000a117d0d602a0342b7" ;;       # pragma: allowlist secret
talisman_windows_386.exe) sha256="06baa1703b9e50c67567aafc92aa699929a54069f0ca6df1cb6a99fe36c98538" ;;   # pragma: allowlist secret
talisman_windows_amd64.exe) sha256="64b4f61fadd254f0bf32b5411e678564a8f201bd61a811105e286495df644be1" ;; # pragma: allowlist secret
talisman_windows_arm64.exe) sha256="ce3649680a427fa1204b418c9e5b67c83f32737c1426993796cd9ee6cde1ebc9" ;; # pragma: allowlist secret
*)
	echo "talisman.sh: no release binary for ${asset}" >&2
	exit 1
	;;
esac

sha256_of() {
	if command -v sha256sum >/dev/null 2>&1; then
		sha256sum "$1" | cut -d' ' -f1
	else
		shasum -a 256 "$1" | cut -d' ' -f1
	fi
}

cache_root="${CYT_DEV_TOOLS_CACHE:-${XDG_CACHE_HOME:-${HOME}/.cache}/cyt-dev}"
bin_dir="${cache_root}/talisman/${TALISMAN_VERSION}"
bin_name="talisman"
if [ "${os}" = "windows" ]; then
	bin_name="talisman.exe"
fi
bin="${bin_dir}/${bin_name}"

if [ ! -f "${bin}" ] || [ "$(sha256_of "${bin}")" != "${sha256}" ]; then
	mkdir -p "${bin_dir}"
	tmp="$(mktemp "${bin_dir}/.download.XXXXXX")"
	trap 'rm -f "${tmp}"' EXIT
	url="https://github.com/thoughtworks/talisman/releases/download/v${TALISMAN_VERSION}/${asset}"
	curl -fsSL --proto '=https' --tlsv1.2 --retry 3 -o "${tmp}" "${url}"
	actual="$(sha256_of "${tmp}")"
	if [ "${actual}" != "${sha256}" ]; then
		echo "talisman.sh: checksum mismatch for ${asset}: expected ${sha256}, got ${actual}" >&2
		exit 1
	fi
	chmod +x "${tmp}"
	mv -f "${tmp}" "${bin}"
	trap - EXIT
fi

exec "${bin}" --githook pre-commit "$@"
