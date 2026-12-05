# Development

Guide for working on Clear Your Tools from a source checkout or integrating the Python package.

## Prerequisites

Install on your machine before the setup steps below:

| Tool | Used for |
| ---- | -------- |
| [`uv`](https://docs.astral.sh/uv/) | Python deps, `prek`, `uv run` |
| Python **3.13+** | App and SDK (see [`pyproject.toml`](pyproject.toml)) |
| **Rust** (stable) | Editable `cyt-indexer-sdk` (maturin), `cargo` prek hooks, TypeScript native build |
| **Go 1.25+** | [`sdk/go/`](sdk/go/) cgo bindings; dev linters via `go install` ([`go-sdk-tools.sh`](scripts/pre-commit-hooks/go-sdk-tools.sh)) |
| **Node.js ≥20** | TypeScript SDK build and prek hooks under `sdk/typescript/` |
| **`ast-grep`** CLI | `ast-grep` / `ast-scan` prek hooks ([install](https://ast-grep.github.io/guide/quick-start.html#install)) |
| **C toolchain** | [`sdk/c/`](sdk/c/) examples and cgo; same as Rust FFI build |
| **clang-format, clang-tidy, cppcheck, cpplint** | C SDK pre-commit hooks (macOS: `brew install llvm cppcheck cpplint`) |
| **bash ≥ 4.4** | Dev, test and prek scripts under `scripts/` (`mapfile`, `declare -A`, empty arrays under `set -u`). Stock macOS `/bin/bash` is 3.2: `brew install bash` and put Homebrew's `bin` first in `PATH`. Windows: Git for Windows bash |
| `rtk` | Output shortener. Optional for `task` (`Taskfile.yml` uses it only when it is on `PATH` and runs the plain command otherwise); needed for `prek run -a`, because several hooks in `.pre-commit-config.yaml` call it directly |

Registry E2E (published crates/PyPI/npm only) needs `cargo`, `npm`, and network access — see [`sdk/e2e/README.md`](sdk/e2e/README.md).

## Setup

Dependencies are managed with [`uv`](https://docs.astral.sh/uv/):

```bash
uv sync --all-extras
```

### TypeScript SDK (for `prek run -a`)

`native.cjs`, `native.d.ts`, `*.node`, and `dist/` under `sdk/typescript/` are **gitignored** — they are built from Rust,
not copied from another checkout. After clone:

```bash
cd sdk/typescript
npm ci
npm run build   # needs Node ≥20 and a Rust toolchain
```

Run this before the first full `prek run -a` (typecheck runs before the `typescript-build` hook).
Python-only work needs only `uv sync`.

From PyPI (proxy + pruners):

```bash
uv pip install 'clear-your-tools[all]'
```

Copy API keys into `~/.config/cyt/.env` (the default `bm25` pipeline needs none; `DEEPINFRA_API_KEY`
is used by the reranker and `OPENROUTER_API_KEY` by the upstream and the optional LLM stage):

```bash
mkdir -p ~/.config/cyt
cp .env.example ~/.config/cyt/.env   # then fill in the values
```

A `./.env` or `./config.yaml` in the checkout is ignored unless you opt in, because cyt treats the
current directory as possibly untrusted. For local-config development export `CYT_LOAD_CWD_ENV=1`
and/or `CYT_LOAD_CWD_CONFIG=1` (or pass `--config ./config.yaml`). See
[Environment variables](CONFIG.md#environment-variables).

## Dev CLI

From a source checkout, run all core `cyt` commands through the unified dev entry point:

```bash
uv run src/cyt/cli/app.py tiers stats
uv run src/cyt/cli/app.py hook daemon restart
uv run src/cyt/cli/app.py proxy --port 8834
uv run src/cyt/cli/app.py config current
```

The installed `cyt` console script uses the same router. `cyt-client` and `cyt-mcp` stay separate
(`src/cyt_client/cli.py`, `src/cyt_mcp/cli.py`). The legacy shim `src/cyt/proxy/cli.py` still works.

## Checks

After setup, run hooks locally before pushing:

```bash
uv run prek run -a          # all pre-commit hooks (build TS SDK first; see above)
task ci                     # Python checks mirroring CI (sync, ast-grep, import checks, ruff, mypy, pytest, build)
```

TypeScript-only hooks: `task -d sdk prek` or `cd sdk/typescript && npm test`.

Skip one hook: `SKIP=<hook-id> git commit …` (for example `SKIP=pytest-unit`). Registry E2E against live packages: [`sdk/e2e/scripts/run-local.sh`](sdk/e2e/scripts/run-local.sh).

Pre-publish packaged-artifact smoke (manual — not part of `prek run -a`):

```bash
uv run prek run simulate-registry --stage manual --all-files
task simulate-registry   # same via Taskfile
./scripts/local/dev/workflow.sh simulate-registry
KEEP_SIM_DIR=1 ./scripts/local/dev/workflow.sh simulate-registry   # keep temp dir for inspection
```

### C SDK (for clang-tidy pre-commit hook)

Generate `compile_commands.json` once after clone (re-run when `sdk/c/CMakeLists.txt` changes):

```bash
cmake -S sdk/c -B sdk/c/build -DCMAKE_EXPORT_COMPILE_COMMANDS=ON -DCMAKE_BUILD_TYPE=Release
```

Build the shared library and C examples:

```bash
bash sdk/c/scripts/build-c-lib.sh
cmake --build sdk/c/build
ctest --test-dir sdk/c/build --output-on-failure
```

### Go SDK (for pre-commit hooks)

Requires **Go 1.25+** with **CGO enabled**. Install pinned dev tools into the module:

```bash
bash sdk/c/scripts/build-c-lib.sh
cd sdk/go && go mod tidy
go tool gofumpt -version
go test ./...
```

### Secret scanning

Pre-commit runs layered scanners: `detect-secrets` (baseline in [`.secrets.baseline`](.secrets.baseline)),
[gitleaks](.gitleaks.toml), truffleHog, and [talisman](.talismanrc). After intentional false positives, update
the relevant allowlist or baseline:

```bash
detect-secrets scan --baseline .secrets.baseline
detect-secrets audit .secrets.baseline
```

## Run from a checkout

```bash
uv run cyt proxy --port 8834
```

Other CLI entry points work the same way with `uv run` (for example `uv run cyt stats totals`).

Hook wrappers (`src/cyt/hook/uv.sh`, `src/cyt/hook/uv.ps1`; dev shortcuts `scripts/cyt-uv.sh` and
`scripts/cyt-uv.ps1`) pick how to start cyt in this order, first match wins:

1. the wrapper sits inside a clear-your-tools checkout: `uv run` in that checkout;
2. `cyt-invocation.json` next to it says `mode: dev`: `uv run` in its `repo_root`;
3. `CYT_DEV_REPO` names a checkout: `uv run` in that checkout;
4. otherwise `uv tool run` (package and executable from `cyt-invocation.json` when present).

### Windows line endings

[`.gitattributes`](.gitattributes) checks text files out with LF on every OS (overriding
`core.autocrlf=true`) and `*.ps1`, `*.cmd`, `*.bat` with CRLF. Files checked out before that rule
keep their old line endings until Git rewrites them; a stale CRLF `*.sh` fails in bash with
`$'\r': command not found`. To refresh a clone, commit or stash your work first, then run in Git Bash
or PowerShell:

```bash
git rm --cached -r -q .
git reset --hard
```

To refresh a single file instead: `git checkout -- scripts/cyt-uv.sh` (only when it has no local
changes; delete it first if Git reports nothing to do).

## Repository layout

```text
.
├── README.md
├── DEV.md
├── LIMITATIONS.md
├── pyproject.toml
├── count_request_tokens.py      # estimate savings on a captured request JSON
├── sdk/                         # independently published SDKs (not bundled in clear-your-tools wheel)
│   ├── rust/cyt-indexer/        # crates.io: cyt-indexer
│   ├── python/                  # PyPI: cyt-indexer-sdk (import name: cyt_indexer)
│   ├── typescript/              # npm: cyt-indexer-sdk
│   ├── c/                       # libcyt_indexer (GitHub releases)
│   └── go/                      # github.com/qdrddr/clear-your-tools/sdk/go
└── src/
    ├── cyt/                     # installable package (Clear Your Tools)
    │   ├── config/              # load_config, defaults.yaml
    │   ├── common/              # path_constants, runtime_constants, token_usage, pricing
    │   ├── indexer/             # adapter over cyt-indexer-sdk (+ app helpers)
    │   ├── pruners/             # llm, rerank, policies
    │   └── proxy/               # transport, reverse, anthropic, stats, cli
    ├── cyt_core/                # headless core (no import side effects)
    └── cyt_client/              # lightweight client helpers
```

## Package boundaries

The monorepo builds several **independently publishable** artifacts. The main Python app must not
couple to `sdk/python` source paths — it depends on the installed **`cyt-indexer-sdk`** package
(PyPI module name: `cyt_indexer`).

```text
sdk/rust/cyt-indexer  →  cyt-indexer-sdk (PyPI / npm / libcyt_indexer / Go cgo)
                              ↓ declared dependency (cyt-indexer-sdk==X.Y.Z)
clear-your-tools (PyPI) →  cyt, cyt_core, cyt_client
```

### Import rules (main app)

| Allowed | Not allowed |
| ------- | ----------- |
| `from cyt.indexer import ...` | `from cyt_indexer import ...` outside adapter modules |
| `from cyt_core.indexer import ...` | Adding `sdk/python` to `PYTHONPATH` or `sys.path` |
| `from cyt_core.types import PolicyContext` | Importing `sdk/python/src/...` by filesystem path |

**Adapter modules** (the only places that may import `cyt_indexer` directly):

- `src/cyt/indexer/**` — app-facing facade (`cache`, `documents`, `policies`, `build`, …)
- `src/cyt_core/indexer/**` — headless core facade
- `src/cyt_core/bootstrap.py` — SDK runtime configuration
- `src/cyt_core/types/**` — type aliases over the SDK

Application code (proxy, pruners, tools, skills, config, …) must use `cyt.indexer` or `cyt_core`
facades. Tests may import `cyt_indexer` only in documented SDK parity tests (for example
[`src/tests/quality_metrics/test_removed_chunks.py`](src/tests/quality_metrics/test_removed_chunks.py)).

Enforcement:

- [`src/tests/quality_metrics/test_import_boundaries.py`](src/tests/quality_metrics/test_import_boundaries.py)
  — AST check on every CI run (via pytest)
- `.ast-grep/rules/python-no-direct-cyt-indexer-import.yml` — `ast-grep scan` in CI and prek
- `scripts/pre-commit-hooks/check_agent_imports.py` and
`scripts/pre-commit-hooks/check_cyt_client_imports.py` — import smoke checks in CI and prek

### Dev vs production dependency resolution

| Context | `cyt-indexer-sdk` source |
| ------- | ------------------------ |
| Monorepo dev (`uv sync`) | Editable path: `[tool.uv.sources] cyt-indexer-sdk = { path = "sdk/python", editable = true }` |
| Published `clear-your-tools` wheel | PyPI pin: `cyt-indexer-sdk==X.Y.Z` in `[project.dependencies]` |

Local workflow: [`scripts/local/dev/workflow.sh`](scripts/local/dev/workflow.sh) (`app-setup`, `sdk-python`, `app-verify`).

Parallel monorepo gate (recommended — sharded Rust/Python tests, same coverage as prek-loop):

```bash
./scripts/local/dev/workflow.sh --short all
# legacy serial path: ./scripts/local/dev/workflow.sh --serial all
# optional pytest xdist per shard: ./scripts/local/dev/workflow.sh --short --xdist all
```

Release flow (parallel gate runs automatically before version bump):

```bash
./scripts/publish/publish-git.sh bump-minor
# emergency skip gate: ./scripts/publish/publish-git.sh --skip-tests bump-minor
# fast local publish: ./scripts/publish/publish-git.sh --skip-tests --skip-hooks bump-minor
```

On failure: `target/.prek-parallel-logs/failures.log`. Shard tuning: `PREK_RUST_UNIT_SHARDS`, `PREK_PYTEST_UNIT_SHARDS`.

Pre-publish smoke: `prek run simulate-registry --stage manual --all-files` or
`./scripts/local/dev/workflow.sh simulate-registry` (builds wheels, isolated venv install).
`publish-git.sh` also runs the `release` group (includes simulate-registry) via `--mode publish`.

Published-package E2E: [`sdk/e2e/README.md`](sdk/e2e/README.md) (post-publish registry isolation only;
the name **e2e** is reserved for that tree).

Optional publish check: `CYT_ENFORCE_INSTALLED_SDK=1 uv run pytest src/tests/quality_metrics/test_import_boundaries.py`
asserts `cyt_indexer` resolves from site-packages, not `sdk/python`.

## Test layout

Python tests live under [`src/tests/`](src/tests/) in category subfolders:

| Folder | Purpose |
| ------ | ------- |
| `unit/` | Default CI pytest (mocked/isolated) |
| `integration/` | Live API tests (`pytest -m integration --run-integration`) |
| `unit/gherkin/`, `integration/gherkin/` | BDD via pytest-bdd (feature files first, then step definitions) |
| `quality_metrics/` | Import boundaries, pricing/timing/stats gates |
| `qa/` | Manual harness scripts |
| `mutation/`, `coverage/` | Scaffold for future workflows |

Prek runs each category as a separate hook (failures name the type):

| Hook | Command |
| ---- | ------- |
| `pytest-unit` | `scripts/local/tests/pytest-category.sh unit` |
| `pytest-gherkin-unit` | `scripts/local/tests/pytest-category.sh gherkin-unit` |
| `pytest-quality-metrics` | `scripts/local/tests/pytest-category.sh quality_metrics` |
| `pytest-coverage` | `scripts/local/tests/pytest-category.sh coverage` |
| `pytest-mutation` | `scripts/local/tests/pytest-category.sh mutation` |
| `pytest-qa` | `scripts/local/tests/pytest-category.sh qa` (manual) |
| `pytest-sdk-python` | `scripts/local/tests/pytest-sdk-python.sh` |
| `typescript-test-unit` | `npm run test:unit` in `sdk/typescript` |
| `typescript-test-parity` | `npm run test:parity` in `sdk/typescript` |
| `cargo-test-unit` | `scripts/local/tests/cargo-test-category.sh unit` |
| `cargo-test-integration` | `scripts/local/tests/cargo-test-category.sh integration` |
| `cargo-test-cucumber` | `scripts/local/tests/cargo-test-category.sh cucumber` |
| `cargo-test-ffi` | `scripts/local/tests/cargo-test-category.sh ffi` |
| `cargo-test-coverage` | `scripts/local/tests/cargo-test-category.sh coverage` |
| `cargo-test-mutation` | `scripts/local/tests/cargo-test-category.sh mutation` |
| `cargo-test-quality-metrics` | `scripts/local/tests/cargo-test-category.sh quality_metrics` |
| `cargo-test-qa` | `scripts/local/tests/cargo-test-category.sh qa` |

Run commands:

```bash
./scripts/local/tests/pytest-app-ci.sh                # all automated app categories (CI/prek parity)
./scripts/local/tests/pytest-unit.sh                  # fast: unit + quality_metrics only
./scripts/local/tests/pytest-sdk-python.sh            # sdk/python/tests/unit
./scripts/local/tests/pytest-category.sh qa           # manual QA harnesses
task test-gherkin                           # unit BDD only
task test-gherkin-integration             # manual LLM prune gherkin
cargo test -p cyt-indexer --features testing,ffi   # Rust unit + integration + cucumber
task test-cucumber                          # Rust bm25 cohesion .feature
```

SDK test layout:

| Path | Layout |
| ---- | ------ |
| [`sdk/python/tests/unit/`](sdk/python/tests/unit/) | Python binding unit tests |
| [`sdk/typescript/src/test/unit/`](sdk/typescript/src/test/unit/) | TS smoke + pure-JS helpers |
| [`sdk/typescript/src/test/parity/`](sdk/typescript/src/test/parity/) | Cross-language parity vs Python |
| [`sdk/c/examples/`](sdk/c/examples/) | User samples + CTest smoke |
| [`sdk/c/tests/`](sdk/c/tests/) | Scaffold for C/CMake-only regressions |
| [`sdk/go/`](sdk/go/) | Colocated `*_test.go` (unchanged) |

Gherkin workflow: write or edit `.feature` under `features/`, then implement matching
`@given`/`@when`/`@then` steps and bind with `scenarios(...)`. Step files stay co-located
with their feature directory.

Rust cyt-indexer tests: [`sdk/rust/cyt-indexer/tests/`](sdk/rust/cyt-indexer/tests/) —
`unit/`, `integration/` (+ cucumber), `ffi/`, and scaffold folders (`qa/`, `quality_metrics/`,
`mutation/`, `coverage/`). Inline `#[test]` blocks were extracted to `tests/unit/`; enable
with `--features testing`.

## Library usage

```python
from cyt.indexer import CatalogIndex, build_catalog_index, load_catalog, retrieve_tools
from cyt.pruners import rerank_catalog_dict, llm_catalog_dict
from cyt.pruners.policies import configure_policies_from_config
from cyt.proxy.reverse import create_app  # requires clear-your-tools[proxy]
```

Advanced (not re-exported from `cyt.indexer`):

```python
from cyt.indexer.catalog_io import CatalogBuilder, write_catalog_index
from cyt.indexer.tokens import count_tokens, count_json_tokens, compact_json
from cyt.indexer.build import collect_enums, prepare_tool_entry, prepare_system_tool_entry
from cyt.common.path_constants import DECOMPOSED_PREFIX
```

## Configuration reference

Main config file: [`~/.config/cyt/config.yaml`](~/.config/cyt/config.yaml) (created on first run), or
the file passed with `--config`. `config.yaml` in the working directory is read only with
`CYT_LOAD_CWD_CONFIG=1`.
Run `cyt setup` for an interactive wizard that writes the user config and optional `~/.config/cyt/.env`.
Bundled defaults ship in the package as `cyt.config.defaults.yaml`.

User-facing guides (pricing overrides, `rerank` → `llm` pipeline, OpenRouter vs OpenAI pruning models):
[CONFIG.md — Configuration](CONFIG.md#configuration).

| Section                                                     | Purpose                                                    |
| ----------------------------------------------------------- | ---------------------------------------------------------- |
| `pruning.tools.policy.system_tool` / `mcp_tool`             | Default pruning behavior for system vs MCP tools           |
| `pruning.tools.policy.minimum_tools`                        | Tool-count threshold for rerank/llm stages                 |
| `pruning.tools.pipelines.rerank.model_nick`                 | Reranker catalog nick for the `rerank` stage               |
| `pruning.tools.pipelines.llm.model_nick`                    | LLM pruner catalog nick for the `llm` stage                |
| `pruning.tools.pipelines.bm25.index_dir`                    | BM25 index directory                                       |
| `pruning.tools.sequence`                                    | Ordered list of stages: `rerank`, `llm`, `bm25`            |
| `pruning.tools.policy.per_tool`                             | Per-tool policy overrides                                  |
| `models.providers[]` + model `provider_nick`                | Provider credentials (legacy inline fields still work)     |
| `models.rerankers` / `models.llm`                           | Remote model definitions and API keys                      |
| `network.proxy.reverse`                                     | Listen port, upstream URLs, HTTP/2, TLS                    |
| `stats`                                                     | Stats DB path, optional full tool JSON storage             |
| `cyt.schema_version`                                        | On-disk schema revision (auto-migrated on load)            |

Legacy paths (`pruning.pipeline`, `pruning.policy`, `pruning.<stage>`, …) resolve via
[`src/cyt/migrations/legacy.py`](src/cyt/migrations/legacy.py) at read time. Run
`cyt config migrate` to rewrite on-disk YAML to the canonical shape.

### Adding a config migration

1. Copy [`src/cyt/migrations/templates/revision.py.mako`](src/cyt/migrations/templates/revision.py.mako)
   to `src/cyt/migrations/versions/00N_description.py` exporting `revision`, `down_revision`,
   `applies_to`, `upgrade`, `downgrade`.
2. Register the module name in [`src/cyt/migrations/versions/__init__.py`](src/cyt/migrations/versions/__init__.py) `_REVISION_MODULE_NAMES`.
3. Implement idempotent `upgrade()` (skip when canonical keys already present).
4. Add unit tests under `src/tests/unit/test_config_migration_*.py`.
5. Bump head is automatic (last module in the chain).

Auto-migrate runs on `load_config()` and workspace overlay load; test with `cyt config migrate --dry-run`.

Environment variables (see [`.env.example`](.env.example)):

- `DEEPINFRA_API_KEY` — reranker stage
- `OPENROUTER_API_KEY` — upstream forwarding and optional LLM stage

Behaviour switches (`CYT_LOAD_CWD_CONFIG`, `CYT_LOAD_CWD_ENV`, `CYT_TRUST_WORKSPACE_CONFIG`,
`CYT_MCP_WORKSPACE_TRUST`, `CYT_MCP_OAUTH*`, ...) are listed in
[CONFIG.md — Environment variables](CONFIG.md#environment-variables).

## Estimate savings on a captured request

Use `count_request_tokens.py` on a JSON snapshot from debug dry-run (see [debug/](debug/)):

```bash
uv run count_request_tokens.py \
  --tool-savings-percent 85 \
  --requestfile temp_example_claude_call.json
```

---

## HTTP/2 and TLS

Some clients prefer HTTP/2. Generate a local certificate (gitignored under `src/crt/`):

```bash
mkdir -p src/crt
openssl req -x509 -nodes -days 365 -newkey rsa:4096 \
  -keyout src/crt/key.pem \
  -out src/crt/cert.pem \
  -subj "/CN=localhost" \
  -addext "subjectAltName=DNS:localhost,IP:127.0.0.1"
```

Trust the cert on macOS: Keychain Access → System → import `cert.pem` → Trust → "Always Trust".

Run with HTTP/2:

```bash
uv pip install h2 'hypercorn[h2]'
cyt proxy --http2-serve \
  --ssl-keyfile src/crt/key.pem \
  --ssl-certfile src/crt/cert.pem \
  --port 8834
```

TLS settings can also live in `config.yaml` under `network.proxy.reverse.http2.ssl`.
