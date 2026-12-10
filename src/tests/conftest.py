"""Shared pytest configuration for ``src/tests``."""

from __future__ import annotations

import atexit
import os
import shutil
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path

import pytest

_TRUTHY = {"1", "true", "yes", "on"}
_MANUAL_CATEGORY_FLAGS = ("--run-integration", "--run-paid", "--run-qa", "--run-runtime")
_MANUAL_CATEGORY_ENV = (
    "CYT_RUN_INTEGRATION_TESTS",
    "CYT_RUN_PAID_TESTS",
    "CYT_RUN_QA_TESTS",
    "CYT_RUN_RUNTIME_TESTS",
)


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in _TRUTHY


def _real_user_home_requested() -> bool:
    """Manual categories drive real agent CLIs and credentials, so they keep the real home."""
    if _env_flag("CYT_TEST_REAL_HOME"):
        return True
    if any(flag in sys.argv for flag in _MANUAL_CATEGORY_FLAGS):
        return True
    return any(_env_flag(name) for name in _MANUAL_CATEGORY_ENV)


def _isolate_session_user_home() -> Path | None:
    """Point every home-derived location at a throwaway directory for the whole run.

    Runs before any ``cyt`` import so import-time constants and collection-time
    ``load_config()`` calls resolve there too. ``Path.home()`` / ``expanduser()`` read
    ``USERPROFILE`` on Windows and ``HOME`` elsewhere, so both are set; ``APPDATA`` /
    ``LOCALAPPDATA`` and the XDG dirs cover per-user config and cache roots.
    """
    if _real_user_home_requested():
        return None
    home = Path(tempfile.mkdtemp(prefix="cyt-test-home-")).resolve()
    atexit.register(shutil.rmtree, home, ignore_errors=True)
    env = {
        "HOME": home,
        "USERPROFILE": home,
        "XDG_CONFIG_HOME": home / ".config",
        "XDG_CACHE_HOME": home / ".cache",
        "XDG_DATA_HOME": home / ".local" / "share",
        "XDG_STATE_HOME": home / ".local" / "state",
    }
    if os.name == "nt":
        env["APPDATA"] = home / "AppData" / "Roaming"
        env["LOCALAPPDATA"] = home / "AppData" / "Local"
    for name, path in env.items():
        path.mkdir(parents=True, exist_ok=True)
        os.environ[name] = str(path)
    return home


ISOLATED_SESSION_HOME = _isolate_session_user_home()

import tests.support.bootstrap_env  # noqa: E402, F401
from tests.support.credential_helpers import (  # noqa: E402
    apply_ci_credential_stubs,
    install_test_pre_dotenv,
)

if os.name == "nt":
    _monkeypatch_setenv = pytest.MonkeyPatch.setenv

    def _setenv_home_with_userprofile(
        self: pytest.MonkeyPatch,
        name: str,
        value: str,
        prepend: str | None = None,
    ) -> None:
        """Windows resolves ``~`` from USERPROFILE: a HOME-only redirect must move it too."""
        _monkeypatch_setenv(self, name, value, prepend)
        if name == "HOME":
            _monkeypatch_setenv(self, "USERPROFILE", value)

    pytest.MonkeyPatch.setenv = _setenv_home_with_userprofile  # type: ignore[method-assign]

# Set CYT_TEST_STRICT_TEMPDIR_CLEANUP=1 to surface leaked Windows file handles (WinError 32).
if os.name == "nt" and not _env_flag("CYT_TEST_STRICT_TEMPDIR_CLEANUP"):

    class _WindowsTemporaryDirectory(tempfile.TemporaryDirectory[str]):
        """``TemporaryDirectory`` that always tolerates cleanup errors (leaked handles)."""

        def __init__(
            self,
            suffix: str | None = None,
            prefix: str | None = None,
            dir: str | os.PathLike[str] | None = None,  # noqa: A002
            ignore_cleanup_errors: bool = False,
            *,
            delete: bool = True,
        ) -> None:
            super().__init__(
                suffix=suffix,
                prefix=prefix,
                dir=dir,
                ignore_cleanup_errors=True,
                delete=delete,
            )

    # typeshed declares ``TemporaryDirectory`` as a class definition, so rebinding it is a
    # runtime monkeypatch: do it through pytest's MonkeyPatch for the whole process.
    pytest.MonkeyPatch().setattr(tempfile, "TemporaryDirectory", _WindowsTemporaryDirectory)

DEFAULT_LLM_PRUNE_AGENT = "cursor"
INTEGRATION_SKIP_REASON = (
    "integration tests are manual-only (pytest -m integration --run-integration)"
)
PAID_SKIP_REASON = (
    "paid tests are manual-only (pytest -m paid --run-paid or ./scripts/local/tests/pytest-paid.sh)"
)
QA_SKIP_REASON = "qa tests are manual-only (pytest -m qa --run-qa or ./scripts/local/tests/pytest-category.sh qa)"
RUNTIME_SKIP_REASON = (
    "runtime tests are manual-only (pytest -m runtime --run-runtime or "
    "./scripts/local/tests/pytest-category.sh runtime)"
)
RUNTIME_SPAWN_BLOCK_REASON = (
    "CYT hook daemon / launch proxy spawn blocked in automated tests "
    "(mark test @pytest.mark.runtime and run with --run-runtime or CYT_RUN_RUNTIME_TESTS=1)"
)

_SKIP_TXT_TEST_MARKERS = (
    "hook_skip_enabled",
    "skip_txt",
    "skips_hook_work_when_skip",
    "skip_emits_cursor",
    "skip_verbose_logs",
    "repair_pairing_skips_when_skip",
    "repair_pairing_from_mcp_runtime_skips_when_skip",
    "run_server_skips_pairing_when_skip",
)

_REPO_ROOT = Path(__file__).resolve().parents[2]
_REPO_SKIP_TXT = _REPO_ROOT / ".cursor" / "cyt" / "skip.txt"
_HOOK_DEBUG_ARTIFACT_DIRS = (
    _REPO_ROOT / ".debug" / "hooks",
    Path.home() / ".config" / "cyt" / "debug" / "hooks",
)


def _snapshot_hook_debug_files() -> dict[Path, set[Path]]:
    snapshot: dict[Path, set[Path]] = {}
    for directory in _HOOK_DEBUG_ARTIFACT_DIRS:
        snapshot[directory] = set(directory.glob("*.json")) if directory.is_dir() else set()
    return snapshot


def _cleanup_new_hook_debug_files(before: dict[Path, set[Path]]) -> None:
    """Remove hook debug JSON files created during a test run."""
    for directory in _HOOK_DEBUG_ARTIFACT_DIRS:
        if not directory.is_dir():
            continue
        for path in directory.glob("*.json"):
            if path not in before.get(directory, set()):
                path.unlink(missing_ok=True)
        if directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
            parent = directory.parent
            if parent.name in {".debug", "debug"} and parent.is_dir() and not any(parent.iterdir()):
                parent.rmdir()


def isolate_user_home(monkeypatch: pytest.MonkeyPatch, home: Path) -> None:
    """Point HOME, USERPROFILE and the per-user config/cache roots at *home* (Windows + Unix)."""
    for name, path in isolated_home_env(home).items():
        monkeypatch.setenv(name, path)


def isolated_home_env(home: Path) -> dict[str, str]:
    """Env overrides that keep a subprocess (or the current test) inside *home*."""
    env = {
        "HOME": str(home),
        "USERPROFILE": str(home),
        "XDG_CONFIG_HOME": str(home / ".config"),
        "XDG_CACHE_HOME": str(home / ".cache"),
        "XDG_DATA_HOME": str(home / ".local" / "share"),
        "XDG_STATE_HOME": str(home / ".local" / "state"),
    }
    if os.name == "nt":
        env["APPDATA"] = str(home / "AppData" / "Roaming")
        env["LOCALAPPDATA"] = str(home / "AppData" / "Local")
    return env


def temporary_test_directory() -> tempfile.TemporaryDirectory[str]:  # pyright: ignore[reportGeneralTypeIssues]
    """Windows-safe temp dir when tests leave brief indexer/catalog handles open."""
    return tempfile.TemporaryDirectory(ignore_cleanup_errors=os.name == "nt")


def _test_exercises_skip_txt(test_name: str) -> bool:
    return any(marker in test_name for marker in _SKIP_TXT_TEST_MARKERS)


@pytest.fixture(autouse=True)
def _ignore_repo_skip_txt(request: pytest.FixtureRequest, monkeypatch: pytest.MonkeyPatch) -> None:
    """Developer ``skip.txt`` files must not disable unrelated unit tests."""
    from cyt_client import skip as skip_mod

    real_hook_skip = skip_mod.hook_skip_enabled
    real_paths = skip_mod.skip_hook_paths_for_payload
    exercises_skip = _test_exercises_skip_txt(request.node.name)
    ignored_skip_paths = {
        _REPO_SKIP_TXT.resolve(),
        skip_mod.GLOBAL_SKIP_PATH.resolve(),
    }

    def hook_skip(payload: dict | None = None) -> bool:
        if exercises_skip:
            return real_hook_skip(payload)
        return any(
            path.is_file()
            for path in real_paths(payload)
            if path.resolve() not in ignored_skip_paths
        )

    monkeypatch.setattr("cyt_client.skip.hook_skip_enabled", hook_skip)
    monkeypatch.setattr("cyt_client.cli.hook_skip_enabled", hook_skip)
    monkeypatch.setattr("cyt_client.pairing.hook_skip_enabled", hook_skip)


@pytest.fixture(autouse=True)
def _isolate_cyt_client_user_config(monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests must not inherit developer hook overlays from ~/.config/cyt."""
    from cyt_client import config as cyt_client_config

    def isolated_resolve_config_path() -> Path:
        cwd_config = Path.cwd() / cyt_client_config.CWD_CONFIG_NAME
        if cwd_config.exists() and Path.cwd().resolve() != _REPO_ROOT.resolve():
            return cwd_config
        return cyt_client_config.USER_CONFIG_PATH.expanduser().with_name(
            ".cyt-client-test-no-user-config.yaml",
        )

    monkeypatch.setattr(cyt_client_config, "resolve_config_path", isolated_resolve_config_path)


# Environment variables the workspace resolver reads (cyt.hook.workspace_resolution).
# Unit tests and the subprocess environments they build must drop all of them, or a
# developer's IDE terminal (CYT_WORKSPACE, CURSOR_WORKSPACE_LABEL, ...) leaks into results.
WORKSPACE_RESOLUTION_ENV_KEYS: tuple[str, ...] = (
    "CYT_WORKSPACE",
    "CYT_SHELL_WORKSPACE",
    "PWD",
    "OLDPWD",
    "WORKSPACE_FOLDER",
    "VSCODE_WORKSPACE_FOLDER",
    "CURSOR_WORKSPACE_FOLDER",
    "CYT_HOOK_CWD",
    "CYT_TIER_WORKSPACE",
    "CURSOR_WORKSPACE_LABEL",
    # Agent project dirs read by cyt_client.rules_file for payloads without cwd.
    "CURSOR_PROJECT_DIR",
    "CODEX_PROJECT_DIR",
)


@pytest.fixture(autouse=True)
def _isolate_workspace_resolution_env(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> Iterator[None]:
    """Keep developer shell CYT_WORKSPACE/CYT_SHELL_WORKSPACE and launch leaks out of unit tests."""
    from cyt.hook.workspace_resolution import CYT_SHELL_WORKSPACE_ENV, CYT_WORKSPACE_ENV

    assert {CYT_WORKSPACE_ENV, CYT_SHELL_WORKSPACE_ENV} <= set(WORKSPACE_RESOLUTION_ENV_KEYS)
    saved = {key: os.environ.pop(key, None) for key in WORKSPACE_RESOLUTION_ENV_KEYS}
    registry_path = tmp_path / "active-workspaces.json"
    registry_path.write_text("{}\n", encoding="utf-8")
    monkeypatch.setattr("cyt.hook.active_workspace._ACTIVE_WORKSPACE_FILE", registry_path)
    yield
    for key, value in saved.items():
        if value is None:
            os.environ.pop(key, None)
        else:
            os.environ[key] = value


_CHECKOUT_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture(autouse=True)
def _isolate_checkout_workspace(monkeypatch: pytest.MonkeyPatch) -> None:
    """Never treat the developer's checkout (pytest's cwd) as the consumer workspace.

    ``CytInstallScope.from_cwd()`` is the fallback of hook/MCP setup and uninstall, and the
    process cwd is the fallback for a hook payload without ``cwd`` (pairing repair); without
    this, a test that omits ``scope`` migrates or restores the real ``.cursor/mcp.json``,
    ``.mcp.json``, ``.codex/config.toml``, ``.agents/cyt/config`` and ``.vscode/settings.json``
    of this repository. Tests that need a workspace pass ``scope``/``cwd`` or ``chdir`` to
    ``tmp_path``, which this leaves untouched.
    """
    import cyt.hook.install_scope as install_scope
    import cyt.hook.workspace_resolution as workspace_resolution
    import cyt_client.rules_file as rules_file

    detect = install_scope.detect_workspace_root
    payload_cwd = rules_file._workspace_path_from_cwd

    def detect_outside_checkout(*, cwd: Path | None = None) -> Path | None:
        root = detect(cwd=cwd)
        if root is not None and root.resolve() == _CHECKOUT_ROOT:
            return None
        return root

    def payload_cwd_outside_checkout() -> str | None:
        # Hook payloads without cwd/workspace_roots fall back to the process cwd (pairing
        # repair would then rewrite this repository's .cursor/mcp.json).
        path = payload_cwd()
        if path is not None and Path(path).resolve() == _CHECKOUT_ROOT:
            return None
        return path

    monkeypatch.setattr(install_scope, "detect_workspace_root", detect_outside_checkout)
    monkeypatch.setattr(workspace_resolution, "detect_workspace_root", detect_outside_checkout)
    monkeypatch.setattr(rules_file, "_workspace_path_from_cwd", payload_cwd_outside_checkout)


# Agent and CYT config files of a workspace, relative to its root.
_CHECKOUT_AGENT_CONFIG_FILES = frozenset(
    {
        ".cursor/mcp.json",
        ".cursor/hooks.json",
        ".mcp.json",
        ".claude/settings.json",
        ".claude/settings.local.json",
        ".codex/config.toml",
        ".codex/hooks.json",
        ".vscode/settings.json",
    },
)


def _checkout_agent_config_rel(path: Path) -> str | None:
    try:
        rel = path.resolve().relative_to(_CHECKOUT_ROOT).as_posix()
    except (OSError, ValueError):
        return None
    if rel in _CHECKOUT_AGENT_CONFIG_FILES or rel.startswith(".agents/cyt/config/"):
        return rel
    return None


@pytest.fixture(autouse=True)
def _forbid_checkout_agent_config_writes(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """Fail any test that rewrites this repository's own agent or CYT config files.

    Every config write goes through ``atomic_write_config_text`` and so through
    ``replace_with_retry``. The write is refused and also recorded, so a caller that
    swallows the error still fails the test at teardown.
    """
    import cyt.platform.atomic as atomic

    replace = atomic.replace_with_retry
    violations: list[str] = []

    def guarded_replace(src: Path, dst: Path, *args: object, **kwargs: object) -> None:
        rel = _checkout_agent_config_rel(Path(dst))
        if rel is not None:
            violations.append(rel)
            raise AssertionError(f"unit test tried to rewrite the checkout's {rel}")
        replace(src, dst, *args, **kwargs)

    monkeypatch.setattr(atomic, "replace_with_retry", guarded_replace)
    yield
    assert not violations, f"unit test rewrote checkout config files: {sorted(set(violations))}"


@pytest.fixture(autouse=True)
def _isolate_harness_agent_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep developer shell and prior-test CYT_LAUNCH_AGENT / harness env out of unit tests."""
    from cyt.skills.agents import CYT_LAUNCH_AGENT_ENV
    from cyt_client.agent import (
        CLAUDE_CODE_ENTRYPOINT_ENV,
        CLAUDE_PROJECT_DIR_ENV,
        CLAUDECODE_ENV,
        CODEX_HOME_ENV,
        CURSOR_VERSION_ENV,
    )

    for key in (
        CYT_LAUNCH_AGENT_ENV,
        CODEX_HOME_ENV,
        CURSOR_VERSION_ENV,
        CLAUDE_PROJECT_DIR_ENV,
        CLAUDECODE_ENV,
        CLAUDE_CODE_ENTRYPOINT_ENV,
    ):
        monkeypatch.delenv(key, raising=False)


@pytest.fixture(autouse=True)
def _reset_cyt_client_pairing_sessions() -> Iterator[None]:
    """Pairing repair is session-scoped; clear module state between tests."""
    from cyt_client import pairing as cyt_client_pairing

    cyt_client_pairing._REPAIRED_SESSIONS.clear()
    yield
    cyt_client_pairing._REPAIRED_SESSIONS.clear()


@pytest.fixture(autouse=True)
def _ci_credential_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    """Provide dummy API keys when unset (GitHub Actions has no keyring or .env)."""
    install_test_pre_dotenv(monkeypatch)
    apply_ci_credential_stubs(monkeypatch)


@pytest.fixture(autouse=True)
def _wire_integration_runtimes() -> None:
    """Mirror cyt_core.bootstrap runtime wiring (tests set CYT_NO_AUTO_BOOTSTRAP=1)."""
    from cyt.integrations.executor import wire_executor_runtime
    from cyt.integrations.mcpc import wire_mcpc_runtime

    wire_executor_runtime()
    wire_mcpc_runtime()


@pytest.fixture(autouse=True)
def _deterministic_indexer_cache(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    """Disable async cache writes and clear registry state between tests."""
    from cyt.indexer.bm25_search import configure_bm25_defaults
    from cyt.indexer.cache import configure_memory_cache
    from cyt.skills.catalog import clear_registry_cache

    configure_bm25_defaults(
        index_dir=str(tmp_path_factory.mktemp("bm25-index")),
        mmap=False,
    )
    configure_memory_cache({"async_disk_writes": False, "lazy_registry": False})
    clear_registry_cache()
    yield
    clear_registry_cache()


@pytest.fixture(autouse=True)
def _isolate_hook_debug_dirs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Route hook debug logs to tmp and remove any real-path test artifacts afterward."""
    import cyt.skills.debug_log as debug_log_module

    before = _snapshot_hook_debug_files()
    isolated = tmp_path / "cyt-debug" / "hooks"
    monkeypatch.setattr(debug_log_module, "_FALLBACK_DEBUG_DIR", isolated)

    def _isolated_hooks_debug_dirs(cwd: str | None = None) -> list[Path]:
        del cwd
        return [isolated]

    monkeypatch.setattr(debug_log_module, "hooks_debug_dirs", _isolated_hooks_debug_dirs)
    yield
    _cleanup_new_hook_debug_files(before)


@pytest.fixture(autouse=True)
def _isolate_cyt_mcp_user_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep cyt-mcp setup/tests from writing to the developer's real ~/.config/cyt."""
    import cyt.hook.install_scope as install_scope
    import cyt.tools.cyt_mcp_setup as cyt_mcp_setup
    import cyt_mcp.config as cyt_mcp_config

    isolated = tmp_path / "cyt-user-config"
    mcp_dir = isolated / "mcp"
    mcp_config = isolated / "mcp-config.yaml"
    mcp_dir.mkdir(parents=True, exist_ok=True)

    for module in (cyt_mcp_config, cyt_mcp_setup, install_scope):
        monkeypatch.setattr(module, "DEFAULT_MCP_CONFIG_PATH", mcp_config, raising=False)
        monkeypatch.setattr(module, "DEFAULT_AGGREGATOR_PATH", mcp_config, raising=False)
        monkeypatch.setattr(module, "DEFAULT_MCP_DIR", mcp_dir, raising=False)
        monkeypatch.setattr(module, "GLOBAL_MCP_CONFIG_PATH", mcp_config, raising=False)
        monkeypatch.setattr(module, "GLOBAL_MCP_DIR", mcp_dir, raising=False)


@pytest.fixture(autouse=True)
def _isolate_agent_hook_paths(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep hook/MCP install, restore, and uninstall tests off real agent config files."""
    import cyt.hook.install_scope as install_scope
    import cyt.hook.setup_wizard as hook_setup
    import cyt_client.pairing as cyt_client_pairing

    root = tmp_path / "isolated-agent-config"
    isolated_cursor_hooks = root / "cursor" / "hooks.json"
    isolated_claude_settings = root / "claude" / "settings.json"
    isolated_codex_hooks = root / "codex" / "hooks.json"
    isolated_cursor_hooks_dir = root / "cursor" / "hooks"
    isolated_cursor_mcp = root / "cursor" / "mcp.json"
    isolated_claude_mcp = root / "claude" / "claude.json"
    isolated_codex_mcp = root / "codex" / "config.toml"
    for parent in (
        isolated_cursor_hooks,
        isolated_claude_settings,
        isolated_codex_hooks,
        isolated_cursor_hooks_dir,
        isolated_cursor_mcp,
        isolated_claude_mcp,
        isolated_codex_mcp,
    ):
        parent.parent.mkdir(parents=True, exist_ok=True)
    isolated_cursor_hooks_dir.mkdir(parents=True, exist_ok=True)

    monkeypatch.setattr(hook_setup, "CURSOR_HOOKS_PATH", isolated_cursor_hooks)
    monkeypatch.setattr(hook_setup, "CLAUDE_SETTINGS_PATH", isolated_claude_settings)
    monkeypatch.setattr(hook_setup, "CODEX_HOOKS_PATH", isolated_codex_hooks)
    monkeypatch.setitem(install_scope.GLOBAL_AGENT_MCP_PATHS, "cursor", isolated_cursor_mcp)
    monkeypatch.setitem(install_scope.GLOBAL_AGENT_MCP_PATHS, "claude", isolated_claude_mcp)
    monkeypatch.setitem(install_scope.GLOBAL_AGENT_MCP_PATHS, "codex", isolated_codex_mcp)
    monkeypatch.setattr(
        cyt_client_pairing,
        "_AGENT_HOOK_PATHS",
        {
            "cursor": isolated_cursor_hooks,
            "claude": isolated_claude_settings,
            "codex": isolated_codex_hooks,
        },
    )
    monkeypatch.setattr(
        cyt_client_pairing,
        "_AGENT_MCP_PATHS",
        {
            "cursor": isolated_cursor_mcp,
            "claude": isolated_claude_mcp,
            "codex": isolated_codex_mcp,
        },
    )
    import cyt_client.hook_invocation as hook_invocation

    monkeypatch.setattr(
        hook_invocation,
        "cursor_hooks_dir",
        lambda: isolated_cursor_hooks_dir,
    )
    # agent_cyt_uv_dir() resolves ~/.<agent>/hooks/cyt from this mapping; without the patch
    # tests rewrite the developer's real wrapper scripts (e.g. ~/.cursor/hooks/cyt/mcp-dev.cmd).
    import cyt.hook.workspace_resolution as workspace_resolution

    monkeypatch.setattr(
        workspace_resolution,
        "_AGENT_HOOKS_HOME",
        {agent: str(root / agent) for agent in ("cursor", "claude", "codex")},
    )


def _default_user_cyt_db(name: str) -> Path:
    return Path("~/.config/cyt").expanduser() / name


def _configured_path_is_user_default(path: str, *, default_name: str) -> bool:
    configured = Path(path).expanduser()
    user_default = _default_user_cyt_db(default_name)
    try:
        return configured.resolve() == user_default.resolve()
    except OSError:
        return configured == user_default


@pytest.fixture(autouse=True)
def _isolate_tier_state_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests must not read or mutate the developer's ~/.config/cyt/tier_state.db."""
    import cyt.tiers.config as tier_config

    isolated_db = tmp_path / "tier_state.db"
    real_tier_state_db_path = tier_config.tier_state_db_path

    def isolated_tier_state_db_path(cfg: dict) -> str:
        tools = cfg.get("tools")
        tiers = tools.get("tiers") if isinstance(tools, dict) else None
        database = tiers.get("database") if isinstance(tiers, dict) else None
        if isinstance(database, dict):
            path = database.get("path")
            if isinstance(path, str) and path.strip():
                if not _configured_path_is_user_default(path, default_name="tier_state.db"):
                    return real_tier_state_db_path(cfg)
        return str(isolated_db)

    monkeypatch.setattr(tier_config, "tier_state_db_path", isolated_tier_state_db_path)


@pytest.fixture(autouse=True)
def _isolate_tool_examples_db(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Unit tests must not read or mutate the developer's ~/.config/cyt/tool_examples.db."""
    import cyt.tool_examples.config as examples_config

    isolated_db = tmp_path / "tool_examples.db"
    real_tool_examples_db_path = examples_config.tool_examples_db_path

    def isolated_tool_examples_db_path(cfg: dict) -> str:
        block = examples_config._examples_block(cfg)
        database = block.get("database")
        if isinstance(database, dict):
            path = database.get("path")
            if isinstance(path, str) and path.strip():
                if not _configured_path_is_user_default(path, default_name="tool_examples.db"):
                    return real_tool_examples_db_path(cfg)
        return str(isolated_db)

    monkeypatch.setattr(examples_config, "tool_examples_db_path", isolated_tool_examples_db_path)


@pytest.fixture(autouse=True)
def _isolate_tier_maintenance_marker(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep daily tier maintenance markers out of the developer's ~/.config/cyt/."""
    from cyt.tiers import maintenance as maintenance_mod

    marker = tmp_path / ".tier_db_maintenance_last_run"

    def isolated_maintenance_marker_path(config: dict) -> Path:
        _ = config
        return marker

    monkeypatch.setattr(
        maintenance_mod,
        "_maintenance_marker_path",
        isolated_maintenance_marker_path,
    )


@pytest.fixture(autouse=True)
def _isolate_hook_catalog_state(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Stop background catalog schedulers and clear in-memory hook caches."""
    from cyt.cloudflare.catalog import clear_cloudflare_catalog_cache
    from cyt.cyt_mcp.catalog import clear_cyt_mcp_catalog_cache
    from cyt.executor.http import clear_executor_catalog_cache
    from cyt.mcpc.catalog import clear_mcpc_catalog_cache
    from cyt.tools.catalog_cache import clear_decomposed_catalog_cache
    from cyt.tools.definitions_catalog import clear_definitions_catalog_cache
    from cyt.tools.master_catalog import clear_master_catalog_cache

    isolated_cyt_mcp_catalog_cache = tmp_path / "cyt-mcp-catalog"
    isolated_registry_dir = tmp_path / "catalog-registry"
    monkeypatch.setattr(
        "cyt.cyt_mcp.catalog_disk.cyt_mcp_catalog_cache_dir",
        lambda: isolated_cyt_mcp_catalog_cache,
    )
    monkeypatch.setattr(
        "cyt.hook.catalog_registry.REGISTRY_SNAPSHOT_DIR",
        isolated_registry_dir,
    )
    monkeypatch.setattr(
        "cyt.hook.catalog_registry.REGISTRY_SNAPSHOT_FILE",
        isolated_registry_dir / "registrations.json",
    )

    # Unit tests must not start live executor/MCPC/definitions refresh loops. A local
    # .env with EXECUTOR_TOKEN otherwise triggers real HTTP to localhost on every hook
    # catalog touch, and teardown waits on scheduler stop (appearing hung mid-suite).
    monkeypatch.setattr(
        "cyt.executor.cache_scheduler.start_executor_cache_scheduler",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "cyt.mcpc.cache_scheduler.start_mcpc_cache_scheduler",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "cyt.tools.master_cache_scheduler.start_master_cache_scheduler",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "cyt.cloudflare.cache_scheduler.start_cloudflare_cache_scheduler",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "cyt.tools.definitions_cache_scheduler.start_definitions_cache_scheduler",
        lambda *args, **kwargs: None,
    )

    def _clear_all_hook_catalog_state() -> None:
        from cyt.hook.catalog_registry import wait_for_pending_catalog_hydrations

        wait_for_pending_catalog_hydrations()
        clear_cloudflare_catalog_cache()
        clear_cyt_mcp_catalog_cache()
        clear_executor_catalog_cache()
        clear_mcpc_catalog_cache()
        clear_master_catalog_cache()
        clear_definitions_catalog_cache()
        clear_decomposed_catalog_cache()

    _clear_all_hook_catalog_state()
    yield
    _clear_all_hook_catalog_state()


@pytest.fixture(autouse=True)
def _reset_tier_flush_scheduler_between_tests() -> Iterator[None]:
    """Keep the tier disk-flush daemon from leaking across unit tests."""
    yield
    from cyt.tiers.flush_scheduler import reset_tier_flush_scheduler_for_tests

    reset_tier_flush_scheduler_for_tests()


@pytest.fixture(autouse=True)
def _block_cyt_runtime_spawns_unless_enabled(
    request: pytest.FixtureRequest,
    monkeypatch: pytest.MonkeyPatch,
) -> Iterator[None]:
    """Prevent accidental hook-daemon / launch-proxy subprocesses during pre-commit runs."""
    if request.node.get_closest_marker("runtime"):
        yield
        return
    if _runtime_tests_enabled(request.config):
        yield
        return

    import cyt.hook.daemon as hook_daemon
    import cyt.hook.daemon_client as daemon_client
    import cyt.launch.proxy_guard as proxy_guard

    def blocked_hook_spawn(**kwargs: object) -> object:
        pytest.fail(RUNTIME_SPAWN_BLOCK_REASON)

    def blocked_proxy_spawn(**kwargs: object) -> object:
        pytest.fail(RUNTIME_SPAWN_BLOCK_REASON)

    monkeypatch.setattr(hook_daemon, "_spawn_hook_server", blocked_hook_spawn)
    monkeypatch.setattr(proxy_guard, "_spawn_proxy", blocked_proxy_spawn)
    # A live hook daemon on the developer machine must not repopulate the in-memory
    # catalog registry during hydrate_catalog_registry_for_read() in unit tests.
    monkeypatch.setattr(daemon_client, "resolve_hook_path", lambda _path: None)
    yield


def _integration_tests_enabled(config: pytest.Config) -> bool:
    if config.getoption("--run-integration", default=False):
        return True
    value = os.environ.get("CYT_RUN_INTEGRATION_TESTS", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _paid_tests_enabled(config: pytest.Config) -> bool:
    if config.getoption("--run-paid", default=False):
        return True
    value = os.environ.get("CYT_RUN_PAID_TESTS", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _qa_tests_enabled(config: pytest.Config) -> bool:
    if config.getoption("--run-qa", default=False):
        return True
    value = os.environ.get("CYT_RUN_QA_TESTS", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def _runtime_tests_enabled(config: pytest.Config) -> bool:
    if config.getoption("--run-runtime", default=False):
        return True
    value = os.environ.get("CYT_RUN_RUNTIME_TESTS", "").strip().lower()
    return value in {"1", "true", "yes", "on"}


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--agent",
        action="store",
        default=DEFAULT_LLM_PRUNE_AGENT,
        choices=["cursor", "claude", "codex"],
        help="agent harness to simulate (cyt-client CYT_LAUNCH_AGENT + stdin shape)",
    )
    parser.addoption(
        "--rule",
        action="store",
        default=None,
        help="Cursor rules file path (workspace-relative or absolute); requires --agent cursor",
    )
    parser.addoption(
        "--run-integration",
        action="store_true",
        default=False,
        help="run tests marked integration that call real external APIs",
    )
    parser.addoption(
        "--run-paid",
        action="store_true",
        default=False,
        help="run tests marked paid that call billable LLM/reranking APIs",
    )
    parser.addoption(
        "--run-qa",
        action="store_true",
        default=False,
        help="run tests marked qa (manual BM25 smoke harnesses)",
    )
    parser.addoption(
        "--run-runtime",
        action="store_true",
        default=False,
        help="run tests marked runtime that may spawn cyt hook daemon or launch proxy",
    )
    parser.addoption(
        "--tool-examples-query-id",
        action="store",
        default=None,
        help="fixture query id for tool-examples BM25 report (e.g. 04_oauth_gitnexus)",
    )


def _prek_verbose_pytest_timing_enabled() -> bool:
    return (
        os.environ.get("CYT_PREK_VERBOSE_PYTEST") == "1"
        or os.environ.get("CYT_PREK_PARALLEL_LOG") == "1"
    )


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item: pytest.Item, call: pytest.CallInfo[None]) -> Iterator[None]:
    """Emit one [timing] line per test for prek-loop / parallel logs."""
    outcome: object = yield
    if not _prek_verbose_pytest_timing_enabled() or call.when != "call":
        return
    get_result = getattr(outcome, "get_result", None)
    if get_result is None:
        return
    report = get_result()
    if report.outcome not in ("passed", "failed", "skipped"):
        return
    line = f"\n[timing {report.duration:7.3f}s] {item.nodeid} {report.outcome.upper()}\n"
    # Bypass pytest capture so lines reach prek-loop tee / parallel logs immediately.
    err = sys.__stderr__
    if err is not None:
        err.write(line)
        err.flush()


def _skip_marked_items(
    items: list[pytest.Item],
    *,
    marker: str,
    reason: str,
    enabled: bool,
) -> None:
    if enabled:
        return
    skip = pytest.mark.skip(reason=reason)
    for item in items:
        if item.get_closest_marker(marker):
            item.add_marker(skip)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    _skip_marked_items(
        items,
        marker="integration",
        reason=INTEGRATION_SKIP_REASON,
        enabled=_integration_tests_enabled(config),
    )
    _skip_marked_items(
        items,
        marker="paid",
        reason=PAID_SKIP_REASON,
        enabled=_paid_tests_enabled(config),
    )
    _skip_marked_items(
        items,
        marker="qa",
        reason=QA_SKIP_REASON,
        enabled=_qa_tests_enabled(config),
    )
    _skip_marked_items(
        items,
        marker="runtime",
        reason=RUNTIME_SKIP_REASON,
        enabled=_runtime_tests_enabled(config),
    )


pytest_plugins = [
    "tests.support.cache_layout_consolidation_fixtures",
    "tests.support.db_maintenance_fixtures",
    "tests.support.empty_home_cache_bootstrap_fixtures",
    "tests.support.inject_preview_fixtures",
    "tests.support.tier_ephemeral_guard_fixtures",
    "tests.support.tier_skill_doc_fixtures",
    "tests.support.tool_examples_ephemeral_fixtures",
    "tests.support.tool_examples_identity_fixtures",
    "tests.support.tool_examples_misparsed_fixtures",
]
