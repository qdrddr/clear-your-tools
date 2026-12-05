# cyt-indexer Go SDK

Go bindings for [cyt-indexer](../rust/cyt-indexer/) via **cgo**, wrapping the same C library and header as
the [C SDK](../c/README.md).

```text
GitHub Release / build-c-lib.sh  →  libcyt_indexer + cyt_indexer.h
                                           ↓                    ↓
                                       sdk/c (C apps)      sdk/go (cgo)
```

## Prerequisites

- Go 1.25+ with **CGO enabled** (`CGO_ENABLED=1`)
- A C toolchain that cgo supports: gcc or clang on Linux and macOS; on Windows a **MinGW** toolchain
  ([llvm-mingw](https://github.com/mstorsjo/llvm-mingw) or MinGW-w64, see **Windows** below). cgo cannot use MSVC.
- Native C library for your platform (see **C native artifacts** below)

## Quick start

```bash
cd sdk/go
go tool cyt-native-ensure    # downloads prebuilt C FFI for your platform (once per version)
CGO_ENABLED=1 go test ./...
```

```bash
go get github.com/qdrddr/clear-your-tools/sdk/go/v2
```

```go
import cytindexer "github.com/qdrddr/clear-your-tools/sdk/go/v2"

indexJSON, err := cytindexer.BuildCatalogIndex(`[]`, `[]`)
if err != nil {
    log.Fatal(err)
}
```

---

## C native artifacts

The Go module is source-only on `go get`. The Rust/C implementation ships as **prebuilt C FFI artifacts**
attached to each [GitHub Release](https://github.com/qdrddr/clear-your-tools/releases) (published by
`1. Publish C FFI artifacts to GitHub Release` in CI).

### Automatic (recommended)

From your project directory (or this repo's `sdk/go`):

```bash
go tool cyt-native-ensure
# or: go generate ./...   (runs the same via //go:generate in cgo_lib.go)
CGO_ENABLED=1 go build ./...
```

When the module cache is read-only (typical after `go get`), point cgo at the user cache. `--print-env`
prints `CGO_CFLAGS=-I<cache>` and `CGO_LDFLAGS=-L<cache>` in the syntax of your shell (`-shell sh|powershell|cmd`,
detected by default):

```bash
eval "$(go tool cyt-native-ensure --print-env)"
CGO_ENABLED=1 go build ./...
```

```powershell
go tool cyt-native-ensure --print-env | Invoke-Expression
$env:CGO_ENABLED = '1'; go build ./...
```

`cyt-native-ensure`:

1. Reuses `target/<triplet>/release/` when developing in this monorepo (after `build-c-lib.sh`)
2. Otherwise downloads `cyt-indexer-ffi-<triplet>.tar.gz` from GitHub Release matching the SDK version
3. Verifies `SHA256SUMS` from the same release, and the archive hash passed with `-sha256` / `CYT_NATIVE_SHA256`
   when given (`SHA256SUMS` comes from the same release, so only an out-of-band hash detects a replaced asset)
4. On Windows, generates the MinGW import library `libcyt_indexer.a` from `cyt_indexer.dll` with `dlltool`
5. Installs into the user cache dir (`$XDG_CACHE_HOME/cyt-indexer/<version>/<triplet>/` on Linux) and copies into
   `sdk/go/native/<triplet>/` when writable

### Manual download from GitHub Release

For version `v0.6.1`, assets are at:

`https://github.com/qdrddr/clear-your-tools/releases/download/v0.6.1/`

| Rust triplet | Archive |
| --- | --- |
| `x86_64-unknown-linux-gnu` | `cyt-indexer-ffi-x86_64-unknown-linux-gnu.tar.gz` |
| `aarch64-unknown-linux-gnu` | `cyt-indexer-ffi-aarch64-unknown-linux-gnu.tar.gz` |
| `x86_64-apple-darwin` | `cyt-indexer-ffi-x86_64-apple-darwin.tar.gz` |
| `aarch64-apple-darwin` | `cyt-indexer-ffi-aarch64-apple-darwin.tar.gz` |
| `x86_64-pc-windows-msvc` | `cyt-indexer-ffi-x86_64-pc-windows-msvc.tar.gz` |
| `aarch64-pc-windows-msvc` | `cyt-indexer-ffi-aarch64-pc-windows-msvc.tar.gz` |

Each archive contains:

| File | Purpose |
| --- | --- |
| `libcyt_indexer.so` / `.dylib` / `cyt_indexer.dll` | Shared library (C SDK; Windows Go programs load the DLL) |
| `libcyt_indexer.a` | Static library on Linux/macOS (Go links it via `-lcyt_indexer`) |
| `cyt_indexer.lib` | MSVC static library on Windows (C SDK with MSVC only; cgo cannot link it) |
| `cyt_indexer.h` | C header (also published standalone on the release) |
| `cyt_indexer.dll.lib` | MSVC import library on Windows |
| `libcyt_indexer.a` (Windows) | MinGW import library for cgo, when the release includes it (otherwise generated) |

Prefer `cyt-native-ensure` over extracting by hand: it leaves out the files the Go linker must not see
(shared libraries on Linux/macOS, `cyt_indexer.lib` on Windows) and creates the Windows import library.

Verify with `SHA256SUMS` on the release page.

### Manual build from source

Requires Rust and the repo checkout:

```bash
./sdk/c/scripts/build-c-lib.sh --target $(rustc -vV | sed -n 's/^host: //p')
cd sdk/go && go run ./cmd/cyt-native-ensure
CGO_ENABLED=1 go test ./...
```

The Go package searches, in order:

1. `CGO_LDFLAGS` / `CGO_CFLAGS` from `--print-env` (external consumers; the go command puts them first)
2. `sdk/go/native/<triplet>/` (populated by `cyt-native-ensure`)
3. `target/<triplet>/release/` (monorepo layout after `build-c-lib.sh`; Linux and macOS only)

### Environment variables

| Variable | Description |
| --- | --- |
| `CGO_ENABLED` | Must be `1` (default off on some platforms) |
| `CYT_RELEASE_VERSION` | Semver for release download (overrides embedded default) |
| `CYT_NATIVE_DIR` | Root directory for cached natives (instead of XDG cache) |
| `CYT_NATIVE_SHA256` | Expected SHA-256 of the release archive (same as `-sha256`) |
| `CGO_LDFLAGS` / `CGO_CFLAGS` | Set via `--print-env` when the SDK comes from the module cache |

`cyt-native-ensure` flags:

| Flag | Description |
| --- | --- |
| `-static-only` | Install only the static library + header (default on Linux and macOS). Rejected on Windows, where `libcyt_indexer.a` is only an import library for `cyt_indexer.dll` |
| `-shared` | Also install the shared library (Linux/macOS); the linker then prefers it, so the program needs `LD_LIBRARY_PATH` / `DYLD_LIBRARY_PATH` or an rpath at run time |
| `-print-env` | Print the commands that set `CGO_CFLAGS` / `CGO_LDFLAGS` |
| `-shell` | Syntax for `-print-env`: `sh`, `powershell` or `cmd` (default: detect) |
| `-sha256` | Expected SHA-256 of the release archive, obtained out of band |
| `-native-dir` | Copy artifacts into a writable directory (default: `sdk/go/native/<triplet>/` when writable) |
| `-force` | Re-download even if cached artifacts exist |

### Static vs shared linking

GNU ld and Apple ld64 pick the **shared** library over `libcyt_indexer.a` when both are in the same `-L`
directory, and the resulting Go binary has no rpath to find it. That is why `cyt-native-ensure` installs only
the static archive on Linux and macOS unless you pass `-shared`. C SDK consumers typically use the shared library
from the same release archives.

### Windows

cgo on Windows drives a MinGW toolchain, never MSVC:

1. Install [llvm-mingw](https://github.com/mstorsjo/llvm-mingw) (x64 and ARM64) or MinGW-w64 (x64) and put its
   `bin` on `PATH`. It provides the C compiler and the `dlltool` that `cyt-native-ensure` uses to create
   `libcyt_indexer.a`, the MinGW import library for `cyt_indexer.dll`.
2. Set `CGO_ENABLED=1` and `CC=x86_64-w64-mingw32-gcc` (or `aarch64-w64-mingw32-clang` on ARM64).
3. Run `go tool cyt-native-ensure`. It installs `cyt_indexer.dll`, `libcyt_indexer.a` and the header, and leaves out
   the MSVC static `cyt_indexer.lib`, which MinGW cannot link. There is no MinGW-compatible static archive, so
   `-static-only` exits with an error on Windows instead of installing an import library without its DLL.
4. At run time, `cyt_indexer.dll` must be next to your `.exe` or on `PATH`. The DLL is built with MSVC, so the
   [Microsoft Visual C++ Redistributable](https://learn.microsoft.com/cpp/windows/latest-supported-vc-redist) must be
   installed on the target machine.

### Troubleshooting

| Problem | Fix |
| --- | --- |
| `cannot find -lcyt_indexer` | Run `go tool cyt-native-ensure`; with a read-only module cache also apply `--print-env` |
| `error while loading shared libraries: libcyt_indexer.so` / `dyld: Library not loaded` | A shared library was linked: rerun `cyt-native-ensure` without `-shared`, or set `LD_LIBRARY_PATH` / `DYLD_LIBRARY_PATH` |
| Release download 404 | Ensure the GitHub Release exists for your SDK version; C FFI publish runs after crates.io |
| Checksum error | Re-download; confirm `SHA256SUMS` matches the release |
| `CGO_ENABLED=0` | Export `CGO_ENABLED=1` |
| Windows link errors (`undefined reference`, MSVC CRT symbols) | Use a MinGW toolchain (see **Windows**); make sure `dlltool` is on `PATH` and rerun `cyt-native-ensure -force` so `native/<triplet>/` holds `libcyt_indexer.a` |
| Windows program exits at start | Put `cyt_indexer.dll` next to the `.exe` or on `PATH`; install the VC++ Redistributable |

### Monorepo developers

If you already ran `./sdk/c/scripts/build-c-lib.sh`, `cyt-native-ensure` copies from `target/` into
`native/` and **no download** is needed.

---

## Module layout

| File | Wraps |
| ---- | ----- |
| `build.go` | Catalog build, Anthropic helpers, `CatalogBuilder` |
| `catalog_io.go` | `WriteCatalogIndex` |
| `retrieve.go` | `DecomposedCatalog`, `RetrieveTools`, `LoadCatalog` |
| `paths.go` | Path constants, `CollectEnums` |
| `runtime.go` | Runtime scoring defaults |
| `policies.go` | Full policies surface |
| `policy_context.go` | Typed `PolicyContext` JSON, `ScoringPolicyContext`, `ApplyToolKind` |
| `documents.go` | Document extraction |
| `bm25.go` | BM25 cohesion |
| `pageindex.go` | Skills builder, pageindex |
| `cache.go` | Tool/skills cache ensure (`EnsureSkillsRegistry` accepts path strings or inline `{path, content}` objects in JSON) |
| `cgo_lib.go` | Internal cgo bridge (not imported by consumers) |
| `cmd/cyt-native-ensure/` | Downloads or copies C FFI artifacts |

All public functions delegate to `cyt_*` via cgo — no duplicate Rust logic in Go.

### Policy context JSON

Most policy functions take `ctxJSON` — a JSON object with `system_policy`, `mcp_policy`, optional `per_tool`,
and optional `tool_kind` (`"system"` or `"mcp"`). The `tool_kind` field is
a runtime batch override (not read from YAML); set it to `"mcp"` so bare executor-style tool
ids use MCP policies without an `mcp__` prefix.

Use the typed [`PolicyContext`](policy_context.go) helper to build and serialize context JSON:

```go
kind := cytindexer.ToolKindMcp
ctx := cytindexer.PolicyContext{
    SystemPolicy: "prune_optional",
    McpPolicy:    "prune_all",
    ToolKind:     &kind,
}
ctxJSON, _ := ctx.MarshalJSONString()
policy, _ := cytindexer.EffectivePolicy(ctxJSON, "tools.demo.org.search")
```

`ScoringPolicyContext` maps description policy variants to base scoring policies and copies `tool_kind`
(mirrors Python `scoring_policy_context`).

## Testing

```bash
cd sdk/go
go tool cyt-native-ensure
CGO_ENABLED=1 go test ./...
```

Parity tests (`parity_test.go`) compare Go output against the Python `_native` module when `uv sync` has been run at
the repo root. Skip with `CYT_SKIP_PARITY=1`.

## Thread safety

Same as the C API: JSON in/out at the FFI boundary; error messages are thread-local. Global config functions
(`ConfigureRuntimeDefaults`, `ConfigurePathConstants`) match Python/TypeScript semantics.

## Related SDKs

- [C SDK](../c/README.md) — shared build step, header, and GitHub Release artifacts
- [Rust SDK](../rust/README.md)
- [Python SDK](../python/README.md)
- [TypeScript SDK](../typescript/)
