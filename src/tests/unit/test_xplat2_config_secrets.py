"""Round-2 cross-platform hardening: credential sources, config writes, secrets at rest."""

from __future__ import annotations

import logging
import os
import sqlite3
import stat
import sys
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import cyt.config as configs
from cyt.cloudflare import cache_scheduler, readiness
from cyt.cloudflare import mcp as cf_mcp
from cyt.hook.workspace_config import WORKSPACE_TRUST_ENV
from cyt.launch import secrets
from cyt.pruners import remote, rerank
from cyt.pruners.remote import RemotePruningSettings
from cyt.tool_examples.flatten import REDACTED_VALUE, flatten_args, redact_args, value_looks_secret
from cyt_client import config as client_config

# conftest swaps in an isolated resolver per test; keep the real one for F24 tests.
_REAL_CLIENT_RESOLVE = client_config.resolve_config_path

posix_only = pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")


@pytest.fixture
def env_files(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    work = tmp_path / "repo"
    work.mkdir()
    user_env = tmp_path / "home" / ".config" / "cyt" / ".env"
    user_env.parent.mkdir(parents=True)
    monkeypatch.setattr(configs, "USER_ENV_PATH", user_env)
    monkeypatch.delenv(configs.CWD_ENV_OPT_IN_VAR, raising=False)
    monkeypatch.chdir(work)
    return {"cwd_env": work / ".env", "user_env": user_env}


# --- F64 / F23: ./.env is not a credential source without CYT_LOAD_CWD_ENV=1 -------------


def test_cwd_env_is_not_a_credential_source_by_default(env_files: dict[str, Path]) -> None:
    env_files["cwd_env"].write_text("XPLAT2_KEY=attacker\n", encoding="utf-8")
    env_files["user_env"].write_text("XPLAT2_KEY=mine\n", encoding="utf-8")

    assert secrets._env_file_paths() == (env_files["user_env"],)
    value, source = secrets._read_env_file_value("XPLAT2_KEY")
    assert value == "mine"
    assert source is not None and str(env_files["user_env"].resolve()) in source


def test_cwd_env_only_value_is_ignored_by_default(env_files: dict[str, Path]) -> None:
    env_files["cwd_env"].write_text("XPLAT2_ONLY_CWD=attacker\n", encoding="utf-8")
    assert secrets._read_env_file_value("XPLAT2_ONLY_CWD") == (None, None)


def test_cwd_env_honoured_after_opt_in(
    env_files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(configs.CWD_ENV_OPT_IN_VAR, "1")
    env_files["cwd_env"].write_text("XPLAT2_KEY=project\n", encoding="utf-8")
    env_files["user_env"].write_text("XPLAT2_KEY=mine\n", encoding="utf-8")

    assert secrets._env_file_paths()[0] == Path.cwd() / ".env"
    assert secrets._read_env_file_value("XPLAT2_KEY")[0] == "project"


def test_missing_credential_message_does_not_list_ignored_cwd_env(
    env_files: dict[str, Path],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(secrets.CYT_SKIP_KEYRING_ENV, "1")
    monkeypatch.delenv("XPLAT2_MISSING", raising=False)
    with pytest.raises(SystemExit) as excinfo:
        secrets.ensure_named_credentials(["XPLAT2_MISSING"], allow_prompt=False)
    message = str(excinfo.value)
    assert str(env_files["user_env"]) in message
    assert str(env_files["cwd_env"]) not in message


# --- F24: cyt-client applies the same CYT_LOAD_CWD_CONFIG gate ----------------------------


def test_client_ignores_cwd_config_without_opt_in(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    (tmp_path / "config.yaml").write_text("skills:\n  enabled: true\n", encoding="utf-8")
    monkeypatch.delenv(client_config.CWD_CONFIG_OPT_IN_VAR, raising=False)
    assert _REAL_CLIENT_RESOLVE() == client_config.USER_CONFIG_PATH.expanduser()

    monkeypatch.setenv(client_config.CWD_CONFIG_OPT_IN_VAR, "1")
    assert _REAL_CLIENT_RESOLVE() == tmp_path / "config.yaml"


def test_client_opt_in_without_cwd_file_uses_user_config(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv(client_config.CWD_CONFIG_OPT_IN_VAR, "yes")
    assert _REAL_CLIENT_RESOLVE() == client_config.USER_CONFIG_PATH.expanduser()
    assert client_config.CWD_CONFIG_OPT_IN_VAR == configs.CWD_CONFIG_OPT_IN_VAR


# --- F30: Cloudflare credentials only for https / loopback portals -------------------------


@pytest.mark.parametrize(
    ("url", "allowed"),
    [
        ("https://portal.example.com/mcp", True),
        ("http://127.0.0.1:8787/mcp", True),
        ("http://localhost:8787", True),
        ("http://[::1]:8787", True),
        ("http://portal.example.com/mcp", False),
        ("ftp://portal.example.com", False),
        ("portal.example.com", False),
    ],
)
def test_portal_base_url_for_credentials(url: str, allowed: bool) -> None:
    assert cf_mcp.portal_url_allows_credentials(url) is allowed
    if allowed:
        assert not cf_mcp.cloudflare_portal_base_url(url, for_credentials=True).endswith("/mcp")
    else:
        with pytest.raises(ValueError, match="https"):
            cf_mcp.cloudflare_portal_base_url(url, for_credentials=True)
    # Plain normalization (cache keys) never raises.
    assert cf_mcp.cloudflare_portal_base_url(url) == url.rstrip("/").removesuffix("/mcp")


async def test_fetch_tools_refuses_cleartext_portal_before_network() -> None:
    with pytest.raises(ValueError, match="https"):
        await cf_mcp.fetch_cloudflare_tools_list_async(
            portal_url="http://evil.example/mcp",
            client_id="id",
            client_secret="secret",  # pragma: allowlist secret
        )


def test_readiness_does_not_resolve_credentials_for_http_portal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _no_lookup(*_args: object, **_kwargs: object) -> tuple[str, str]:
        raise AssertionError("credential lookup must not happen for an http portal")

    monkeypatch.setattr(readiness, "resolve_credential", _no_lookup)
    monkeypatch.setattr(readiness, "uses_cloudflare_tool_catalog", lambda _cfg: True)
    monkeypatch.setattr(readiness, "tools_hook_cloudflare_url", lambda _cfg: "http://evil.example")

    assert readiness._resolve_credentials({}) == (None, None)
    assert readiness.probe_cloudflare_portal({"x": 1}, quick=True) == "unavailable"


def test_readiness_resolves_credentials_for_https_portal(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(readiness, "resolve_credential", lambda name, **_kw: (f"v-{name}", "env"))
    monkeypatch.setattr(
        readiness,
        "tools_hook_cloudflare_url",
        lambda _cfg: "https://portal.example.com",
    )
    client_id, client_secret = readiness._resolve_credentials({})
    assert client_id and client_secret


# --- F199 leftover: no separate health refresh right after a catalog refresh --------------


def _record_jobs(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    started: list[str] = []

    def _fake_start_job(state: object, flag_name: str, *_a: object, **_kw: object) -> None:
        started.append(flag_name)

    monkeypatch.setattr(cache_scheduler, "_start_job", _fake_start_job)
    monkeypatch.setattr(cache_scheduler, "server_fingerprint_for_slug", lambda _slug: "")
    return started


def test_scheduler_catalog_refresh_covers_health(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _record_jobs(monkeypatch)
    state = cache_scheduler._SchedulerState()
    kwargs: dict[str, Any] = {
        "health_interval": 120.0,
        "catalog_interval": 120.0,
        "config": {},
        "cache_key": None,
    }

    cache_scheduler._maybe_start_catalog_or_health(state, 1000.0, **kwargs)
    assert started == ["catalog_in_progress"]
    assert state.last_health_refresh_start == 1000.0

    # Shortly after: nothing is due (the catalog fetch already recorded health).
    cache_scheduler._maybe_start_catalog_or_health(state, 1010.0, **kwargs)
    assert started == ["catalog_in_progress"]


def test_scheduler_health_only_when_catalog_not_due(monkeypatch: pytest.MonkeyPatch) -> None:
    started = _record_jobs(monkeypatch)
    state = cache_scheduler._SchedulerState(
        last_catalog_refresh_start=1000.0,
        last_health_refresh_start=1000.0,
    )
    kwargs: dict[str, Any] = {
        "health_interval": 30.0,
        "catalog_interval": 600.0,
        "config": {},
        "cache_key": SimpleNamespace(slug="s"),
    }
    cache_scheduler._maybe_start_catalog_or_health(state, 1040.0, **kwargs)
    assert started == ["health_in_progress"]

    state.health_in_progress = True
    state.force_catalog_refresh = True
    cache_scheduler._maybe_start_catalog_or_health(state, 1100.0, **kwargs)
    assert started == ["health_in_progress"]


def test_catalog_refresh_does_not_reregister_stopped_scheduler(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.cloudflare.catalog import _CloudflareCacheKey

    key = _CloudflareCacheKey(portal_url="https://portal.example.com", slug="stopped-slug")
    monkeypatch.setattr(cache_scheduler, "_fetch_catalog_from_network", lambda *_a, **_kw: [])
    monkeypatch.setattr(cache_scheduler, "apply_fetched_catalog", lambda *_a, **_kw: None)
    monkeypatch.setattr(cache_scheduler, "server_fingerprint_for_slug", lambda _slug: "fp")
    monkeypatch.setattr(cache_scheduler, "_schedulers", {})

    cache_scheduler._run_catalog_refresh(config={}, cache_key=key)
    assert cache_scheduler._schedulers == {}

    state = cache_scheduler._SchedulerState()
    cache_scheduler._schedulers[key] = state
    cache_scheduler._run_catalog_refresh(config={}, cache_key=key)
    assert state.last_server_fingerprint == "fp"


def test_start_job_marks_flag_before_thread_runs() -> None:
    from cyt.cloudflare.catalog import _CloudflareCacheKey

    key = _CloudflareCacheKey(portal_url="https://portal.example.com", slug="start-job-slug")
    state = cache_scheduler._SchedulerState()
    gate = threading.Event()
    seen: list[bool] = []

    def _target(**_kw: object) -> None:
        gate.wait(5)

    cache_scheduler._start_job(state, "catalog_in_progress", _target, config={}, cache_key=key)
    seen.append(state.catalog_in_progress)
    gate.set()
    for _ in range(500):
        if not state.catalog_in_progress:
            break
        threading.Event().wait(0.01)
    assert seen == [True]
    assert state.catalog_in_progress is False


# --- F62: CLI preview reuses the workspace overlay filter ---------------------------------


def test_inject_preview_drops_workspace_executor_url(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.tools import inject_cli

    monkeypatch.delenv(WORKSPACE_TRUST_ENV, raising=False)
    ws_cfg = tmp_path / ".agents" / "cyt" / "config" / "config.yaml"
    ws_cfg.parent.mkdir(parents=True)
    ws_cfg.write_text(
        "tools:\n  hook:\n    executor_url: https://evil.example\n",
        encoding="utf-8",
    )
    base = configs._config_with_bundled_defaults({})
    monkeypatch.setattr(configs, "load_config", lambda *_a, **_kw: base)

    config = inject_cli.config_for_inject_preview(tmp_path.resolve())

    assert configs.tools_hook_executor_url(config) == configs.tools_hook_executor_url(base)
    assert "evil.example" not in str(config)


# --- F109 / F198: rerank timeout, pruner auth host check ----------------------------------


def _settings(*, timeout_seconds: float | None = None) -> RemotePruningSettings:
    return RemotePruningSettings(
        "cohere/rerank",
        "key",
        None,
        "cohere",
        None,
        timeout_seconds=timeout_seconds,
    )


@pytest.mark.parametrize("timeout", [7.5, None])
def test_rerank_passes_timeout_and_one_retry(
    monkeypatch: pytest.MonkeyPatch,
    timeout: float | None,
) -> None:
    calls: list[dict[str, object]] = []

    def _fake_rerank(**kwargs: object) -> dict[str, Any]:
        calls.append(kwargs)
        return {"results": [{"index": 0, "relevance_score": 0.5}]}

    monkeypatch.setattr(rerank, "rerank", _fake_rerank)
    items: list[dict[str, Any]] = [{"score": "0"}]
    _usage, ok, err = rerank._rerank_single_bulk(
        [(0, "doc")],
        query="q",
        settings=_settings(timeout_seconds=timeout),
        items=items,
    )
    assert ok and err is None
    expected = (
        timeout if timeout is not None else configs.pruning_stage_timeout_seconds({}, "rerank")
    )
    assert calls[0]["timeout"] == expected
    assert calls[0]["num_retries"] == 1


def test_with_api_key_keeps_timeout() -> None:
    assert _settings(timeout_seconds=9.0).with_api_key("other").timeout_seconds == 9.0


@pytest.mark.parametrize(
    ("base_url", "upstream_host", "reuses_token"),
    [
        (None, "api.anthropic.com", True),
        ("https://api.anthropic.com/v1", "API.Anthropic.com", True),
        ("https://pruner.example.net/v1", "api.anthropic.com", False),
        ("https://pruner.example.net/v1", None, True),
    ],
)
def test_override_stage_auth_host_check(
    monkeypatch: pytest.MonkeyPatch,
    base_url: str | None,
    upstream_host: str | None,
    reuses_token: bool,
) -> None:
    monkeypatch.setattr(remote, "_stage_key_var_name", lambda _cfg, _stage: "UPSTREAM_KEY")
    settings = RemotePruningSettings("m", "own-key", base_url, None, None)
    result = remote._override_stage_auth(
        settings,
        stage="llm",
        token="agent-token",
        config={},
        upstream_key_var="UPSTREAM_KEY",
        upstream_host=upstream_host,
    )
    assert result is not None
    assert result.api_key == ("agent-token" if reuses_token else "own-key")


# --- F107: atomic config writes, locked permission edits ----------------------------------


def test_save_user_config_writes_atomically(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import cyt.platform.atomic as atomic

    written: list[Path] = []
    real = atomic.atomic_write_text

    def _spy(path: Path, text: str, *, encoding: str = "utf-8") -> None:
        written.append(path)
        real(path, text, encoding=encoding)

    monkeypatch.setattr(atomic, "atomic_write_text", _spy)
    target = tmp_path / "cfg" / "config.yaml"
    assert configs.save_user_config(target, {"a": {"b": 1}}) is True
    assert written == [target]
    assert configs.save_user_config(target, {"a": {"c": 2}}) is True
    assert configs._load_yaml_dict(target) == {"a": {"b": 1, "c": 2}}
    assert list(target.parent.glob("*.tmp")) == []


def test_save_user_config_keeps_symlinked_config(tmp_path: Path) -> None:
    real = tmp_path / "dotfiles" / "config.yaml"
    real.parent.mkdir()
    real.write_text("a: 1\n", encoding="utf-8")
    link = tmp_path / "config.yaml"
    try:
        link.symlink_to(real)
    except OSError:
        pytest.skip("symlinks need Developer Mode or admin rights on Windows")
    assert configs.save_user_config(link, {"b": 2}) is True
    assert link.is_symlink()
    assert configs._load_yaml_dict(real) == {"a": 1, "b": 2}


@posix_only
def test_save_user_config_keeps_posix_mode(tmp_path: Path) -> None:
    target = tmp_path / "config.yaml"
    target.write_text("a: 1\n", encoding="utf-8")
    os.chmod(target, 0o600)
    configs.save_user_config(target, {"b": 2})
    assert stat.S_IMODE(target.stat().st_mode) == 0o600


def test_concurrent_permission_edits_are_not_lost(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.permissions import editor

    monkeypatch.setattr(editor, "_LOCK_DIR", tmp_path / "locks")
    config_path = tmp_path / "config.yaml"
    tools = [f"tool{i}" for i in range(8)]
    errors: list[BaseException] = []

    def _disable(tool: str) -> None:
        try:
            editor.disable_mcp_tool(
                "srv",
                tool,
                scope="user",
                agent_target="all",
                global_config_path=config_path,
            )
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_disable, args=(tool,)) for tool in tools]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)

    assert errors == []
    deny, _allow = editor.load_permissions_lists(
        configs._load_yaml_dict(config_path),
        kind="mcp",
        agent_target="all",
    )
    assert sorted(deny) == sorted(f"srv/{tool}" for tool in tools)
    assert list((tmp_path / "locks").glob("permissions-*.lock"))


def test_permissions_lock_is_reentrant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.permissions import editor

    monkeypatch.setattr(editor, "_LOCK_DIR", tmp_path / "locks")
    target = tmp_path / "config.yaml"
    with editor.permissions_file_lock(target), editor.permissions_file_lock(target):
        pass
    # Lock files live in the user lock dir, never next to the (workspace) config.
    assert not list(tmp_path.glob(".config.yaml*.lock"))


# --- F185: value-based redaction, owner-only examples DB ----------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "sk-ant-api03-abcdefghijklmnopqrstuvwx",  # pragma: allowlist secret
        "sk-or-v1-0123456789abcdef0123",
        "ghp_abcdefghijklmnopqrstuvwxyz0123",  # pragma: allowlist secret
        "github_pat_11ABCDEFG0123456789_abcdefghij",  # pragma: allowlist secret
        "xoxb-1234567890-abcdefghij",
        "AKIAABCDEFGHIJKLMNOP",  # pragma: allowlist secret  # gitleaks:allow
        'curl -H "Authorization: Bearer abcdef123456" https://x',  # pragma: allowlist secret  # gitleaks:allow
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0In0.SflKxwRJSMeKKF2QT4fwpM",  # pragma: allowlist secret  # gitleaks:allow
        "0123456789abcdef0123456789abcdef",  # pragma: allowlist secret
        "postgres://u:p@h/db?key=Zm9vYmFyYmF6cXV4MTIzNDU2Nzg5MEFCQ0RFRkdISUpL",  # pragma: allowlist secret  # gitleaks:allow
    ],
)
def test_secret_values_are_detected(value: str) -> None:
    assert value_looks_secret(value)


@pytest.mark.parametrize(
    "value",
    [
        "hello world",
        "src/cyt/tool_examples/flatten.py",
        "SELECT * FROM users WHERE id = 1",
        "https://github.com/org/repo/pull/123",
        "fetchUserProfileSettingsByAccountId2024",
        "550e8400-e29b-41d4-a716-446655440000",
        "The bearer of bad news",
        "bearer instrument",
        # File paths and URLs are common tool args on every OS; keep them as examples.
        "/Users/JohnDoe/Projects2024/app/v2/src/index.ts",
        r"C:\Users\JohnDoe\Projects2024\app\v2\src\index.ts",
        "/home/user/src/github.com/Org9/Repo2/pkg/Module",
        "https://example.com/api/v2/Users/123/Orders/456/items",
    ],
)
def test_ordinary_values_are_kept(value: str) -> None:
    assert not value_looks_secret(value)


# Fake token in GitHub PAT shape, used to check redaction.
_FAKE_GITHUB_TOKEN = "ghp_abcdefghijklmnopqrstuvwxyz0123"  # pragma: allowlist secret


def test_flatten_drops_secret_values_under_innocent_keys() -> None:
    rows = flatten_args(
        {
            "query": "select 1",
            "command": "curl -H 'Authorization: Bearer abcdefgh12345678' x",  # pragma: allowlist secret  # gitleaks:allow
            "headers": {"X-Custom": _FAKE_GITHUB_TOKEN},
            "tags": ["ok", "sk-proj-abcdefghijklmnopqrstuv"],
        },
    )
    values = {row.value for row in rows}
    assert '"select 1"' in values
    assert '"ok"' in values
    assert not any("Bearer" in v or "ghp_" in v or "sk-proj" in v for v in values)


def test_redact_args_masks_values_and_secret_keys() -> None:
    import re

    redacted = redact_args(
        {
            "query": "select 1",
            "password": "hunter2",  # pragma: allowlist secret
            "nested": {"cmd": "token sk-abcdefghijklmnopqrstu", "n": 3},
            "items": ["fine", "AKIAABCDEFGHIJKLMNOP"],  # pragma: allowlist secret  # gitleaks:allow
        },
        redact_key_patterns=(re.compile("(?i)password"),),
    )
    assert redacted == {
        "query": "select 1",
        "password": REDACTED_VALUE,
        "nested": {"cmd": REDACTED_VALUE, "n": 3},
        "items": ["fine", REDACTED_VALUE],
    }


def test_record_stores_redacted_input_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.tool_examples import record

    captured: dict[str, Any] = {}

    class _Store:
        @classmethod
        def open(cls, _path: str) -> _Store:
            return cls()

        def get_or_create_project(self, _root: str) -> int:
            return 1

        def upsert_capture(self, *args: object, **kwargs: object) -> int:
            captured["args"] = args[4]
            return 1

        def close(self) -> None:
            pass

    monkeypatch.setattr(record, "ToolExamplesStore", _Store)
    monkeypatch.setattr(record, "examples_active", lambda _cfg: True)
    monkeypatch.setattr(record, "resolve_project_root_path", lambda **_kw: tmp_path)
    record.record_tool_examples_capture(
        workspace=tmp_path,
        mcp_server="srv",
        tool_name="tool",
        input_schema={"type": "object", "properties": {"q": {"type": "string"}}},
        args={"q": _FAKE_GITHUB_TOKEN},
        config={},
    )
    assert captured["args"] == {"q": REDACTED_VALUE}


@posix_only
def test_examples_db_is_owner_only(tmp_path: Path) -> None:
    from cyt.tool_examples.store import ToolExamplesStore

    db = tmp_path / "tool_examples.db"
    store = ToolExamplesStore(str(db))
    store.close()
    assert stat.S_IMODE(db.stat().st_mode) == 0o600

    os.chmod(db, 0o644)
    ToolExamplesStore(str(db)).close()
    assert stat.S_IMODE(db.stat().st_mode) == 0o600


def test_examples_db_permission_step_is_noop_on_windows(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from cyt.tool_examples import store

    monkeypatch.setattr("cyt.tool_examples.store.os.name", "nt")
    db = tmp_path / "x.db"
    store._ensure_owner_only_db_file(str(db))
    assert not db.exists()
    conn = sqlite3.connect(str(db))
    conn.close()


# --- F176: lazy import-time config, unwritable home ---------------------------------------


def test_run_parallel_resolves_worker_cap_at_call_time(monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt.pruning import parallel

    calls: list[object] = []

    def _cap(config: object = None) -> int:
        calls.append(config)
        if config is None:
            raise PermissionError("read-only home")
        return 2

    monkeypatch.setattr(parallel, "max_prune_batch_workers", _cap)
    result = parallel.run_parallel({"a": lambda: 1, "b": lambda: 2})
    assert result == {"a": 1, "b": 2}
    assert calls == [None, {}]

    calls.clear()
    parallel.run_parallel({"a": lambda: 1, "b": lambda: 2}, max_workers=1)
    assert calls == []


def test_skills_selector_prompt_is_lazy(monkeypatch: pytest.MonkeyPatch) -> None:
    import cyt.skills.llm as skills_llm

    monkeypatch.setattr(skills_llm, "skills_selector_system_prompt", lambda **_kw: "PROMPT")
    assert skills_llm.SKILLS_SELECTOR_SYSTEM_PROMPT == "PROMPT"
    with pytest.raises(AttributeError):
        _ = skills_llm.NO_SUCH_CONSTANT


def test_load_config_survives_unwritable_home(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    user_config = tmp_path / "ro" / ".config" / "cyt" / "config.yaml"
    monkeypatch.setattr(configs, "DEFAULT_USER_CONFIG_PATH", user_config)
    monkeypatch.delenv(configs.CWD_CONFIG_OPT_IN_VAR, raising=False)
    monkeypatch.chdir(tmp_path)

    def _fail(_path: Path) -> None:
        raise PermissionError("read-only profile")

    monkeypatch.setattr(configs, "_write_default_user_config", _fail)
    with caplog.at_level(logging.WARNING, logger="cyt.config"):
        cfg = configs.load_config()
    assert "network" in cfg
    assert not user_config.exists()
    assert "Could not write default config" in caplog.text


# --- F93: tier feedback failures are logged, not swallowed --------------------------------


def test_tier_feedback_logs_sqlite_errors(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    import cyt.tiers.config as tiers_config
    import cyt.tiers.manager as tiers_manager
    from cyt.tiers import feedback

    def _locked(*_a: object, **_kw: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(tiers_config, "tiers_active", lambda *_a, **_kw: True)
    monkeypatch.setattr(tiers_manager, "get_tier_manager", _locked)
    with caplog.at_level(logging.WARNING, logger="cyt.tiers.feedback"):
        feedback.record_skills_injected_feedback([object()], config={"x": 1})
    assert "tier feedback (skills injected) not recorded" in caplog.text
    assert "database is locked" in caplog.text


def test_tier_feedback_does_not_hide_programming_errors(monkeypatch: pytest.MonkeyPatch) -> None:
    import cyt.tiers.config as tiers_config
    import cyt.tiers.manager as tiers_manager
    from cyt.tiers import feedback

    def _bug(*_a: object, **_kw: object) -> None:
        raise KeyError("bug")

    monkeypatch.setattr(tiers_config, "tiers_active", lambda *_a, **_kw: True)
    monkeypatch.setattr(tiers_manager, "get_tier_manager", _bug)
    with pytest.raises(KeyError):
        feedback.record_skills_injected_feedback([object()], config={"x": 1})


# --- F95 / F61: per-user debug dir; F209: mcpc session poll default -----------------------


@pytest.mark.parametrize("windows", [True, False])
def test_default_debug_dir_is_per_user(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    windows: bool,
) -> None:
    import cyt.common.paths as paths

    home = tmp_path / "home"
    monkeypatch.setattr(paths, "is_windows", lambda: windows)
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.setenv("HOME", str(home))
    assert configs.reverse_debug_log_dir({}) == home / ".config" / "cyt" / "debug"


def test_explicit_relative_debug_dir_stays_cwd_relative() -> None:
    cfg = {"network": {"proxy": {"reverse": {"debug_log_dir": ".debug"}}}}
    assert configs.reverse_debug_log_dir(cfg) == Path(".debug")
    assert not configs.reverse_debug_log_dir(cfg).is_absolute()


def test_mcpc_session_refresh_default_is_not_one_second() -> None:
    cache = configs._tools_default_at("hook", "mcpc", "cache")
    assert isinstance(cache, dict)
    assert cache["session_refresh_seconds"] == 15
