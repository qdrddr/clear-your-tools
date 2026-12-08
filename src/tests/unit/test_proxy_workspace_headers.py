"""Proxy-mode workspace headers: launcher wiring, per-request config, upstream stripping."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock
from urllib.parse import quote

import httpx
import pytest
from httpx import ASGITransport
from starlette.applications import Starlette

from cyt.agents.claude import launch as claude_launch
from cyt.agents.codex import launch as codex_launch
from cyt.hook.workspace_config import (
    HOOK_WORKSPACE_CONFIG_KEY,
    hook_workspace_from_config,
    hook_workspace_roots_from_config,
)
from cyt.proxy import reverse
from cyt.proxy import workspace_headers as wh
from cyt.proxy.stats import StatsDB
from cyt.proxy.upstream_auth import prepare_forward_headers


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    wh.clear_workspace_config_cache()


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".git").mkdir(exist_ok=True)
    return path.resolve()


# --- (a) Claude launcher -------------------------------------------------------------


def _claude_env(
    monkeypatch: pytest.MonkeyPatch,
    primary: Path | None,
    agent_args: list[str],
    *,
    use_proxy: bool = True,
) -> tuple[dict[str, str], dict[str, str]]:
    monkeypatch.setattr(claude_launch, "launch_workspace_root", lambda _c, _a: primary)
    return claude_launch.build_claude_env(
        config={},
        port=8834,
        endpoint="anthropic",
        use_proxy=use_proxy,
        agent_args=agent_args,
    )


def test_claude_env_sets_workspace_header(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    primary = _repo(tmp_path / "my repo,1")
    env, reportable = _claude_env(monkeypatch, primary, [])
    value = env["ANTHROPIC_CUSTOM_HEADERS"]
    assert value == f"X-Cyt-Workspace: {quote(str(primary), safe='/:')}"
    assert " " not in value.split(": ", 1)[1]
    assert "," not in value.split(": ", 1)[1]
    assert reportable["ANTHROPIC_CUSTOM_HEADERS"] == value


def test_claude_env_add_dir_roots(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    primary = _repo(tmp_path / "main")
    other = _repo(tmp_path / "other")
    (other / "sub").mkdir()
    third = _repo(tmp_path / "third")
    monkeypatch.chdir(tmp_path)
    args = ["--add-dir", "other/sub", str(primary), "--add-dir=" + str(third), "-p", "hi"]
    env, _ = _claude_env(monkeypatch, primary, args)
    lines = env["ANTHROPIC_CUSTOM_HEADERS"].split("\n")
    assert lines[0] == f"X-Cyt-Workspace: {quote(str(primary), safe='/:')}"
    expected = ",".join(quote(str(p), safe="/:") for p in (primary, other, third))
    assert lines[1] == f"X-Cyt-Workspace-Roots: {expected}"


def test_claude_env_preserves_existing_custom_headers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    primary = _repo(tmp_path / "repo")
    monkeypatch.setenv(
        "ANTHROPIC_CUSTOM_HEADERS",
        "X-Team: secret-ish\nx-cyt-workspace: /stale",
    )
    env, reportable = _claude_env(monkeypatch, primary, [])
    lines = env["ANTHROPIC_CUSTOM_HEADERS"].split("\n")
    assert lines == ["X-Team: secret-ish", f"X-Cyt-Workspace: {quote(str(primary), safe='/:')}"]
    assert "secret-ish" not in reportable["ANTHROPIC_CUSTOM_HEADERS"]
    assert reportable["ANTHROPIC_CUSTOM_HEADERS"].startswith("<existing>")


def test_claude_env_no_header_without_workspace_or_proxy(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("ANTHROPIC_CUSTOM_HEADERS", raising=False)
    env, reportable = _claude_env(monkeypatch, None, [])
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env
    assert "ANTHROPIC_CUSTOM_HEADERS" not in reportable
    env, _ = _claude_env(monkeypatch, _repo(tmp_path / "r"), [], use_proxy=False)
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env


def test_claude_add_dirs_parsing() -> None:
    args = ["--add-dir", "a", "b", "--model", "x", "--add-dir=c", "--", "--add-dir", "d"]
    assert claude_launch._claude_add_dirs(args) == ["a", "b", "c"]


# --- (b) Codex launcher ---------------------------------------------------------------


def test_codex_workspace_header_args(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    primary = _repo(tmp_path / "repo")
    monkeypatch.setattr(wh, "launch_workspace_root", lambda _c, _a: primary)
    env: dict[str, str] = {}
    args = codex_launch.apply_workspace_header(env, config={}, agent_args=[])
    assert env[codex_launch.WORKSPACE_HEADER_ENV] == quote(str(primary), safe="/:")
    assert args == [
        "-c",
        'model_providers.cyt.env_http_headers={"X-Cyt-Workspace"="CYT_CODEX_WORKSPACE_HEADER"}',
    ]


def test_codex_workspace_uses_cd_flag(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    (repo / "pkg").mkdir()
    monkeypatch.setattr(wh, "launch_workspace_root", lambda _c, _a: None)
    monkeypatch.chdir(tmp_path)
    assert codex_launch.codex_workspace_root({}, ["-C", "repo/pkg"]) == repo
    assert codex_launch.codex_workspace_root({}, [f"--cd={repo / 'pkg'}"]) == repo
    env: dict[str, str] = {}
    assert codex_launch.apply_workspace_header(env, config={}, agent_args=["--cd", "nope"]) == []
    assert env == {}


# --- (c)/(d) proxy request handling ------------------------------------------------------


def _app(
    monkeypatch: pytest.MonkeyPatch,
    config: dict[str, Any],
) -> tuple[Starlette, list[httpx.Request], list[dict[str, Any] | None]]:
    seen_upstream: list[httpx.Request] = []
    seen_configs: list[dict[str, Any] | None] = []

    async def fake_transform(
        body: bytes,
        _content_type: str | None,
        _kind: str | None,
        *_args: object,
        config: dict[str, Any] | None = None,
        **_kwargs: object,
    ) -> tuple[bytes, None, None, None]:
        seen_configs.append(config)
        return body, None, None, None

    monkeypatch.setattr(reverse, "transform_request_body", fake_transform)

    def handler(request: httpx.Request) -> httpx.Response:
        seen_upstream.append(request)
        return httpx.Response(200, stream=httpx.ByteStream(b"{}"))

    app = reverse.create_app(
        {"/anthropic": ("https://api.example.com", "anthropic")},
        config=config,
    )
    app.state.http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return app, seen_upstream, seen_configs


async def _post(app: Starlette, headers: dict[str, str]) -> httpx.Response:
    transport = ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        return await client.post(
            "/anthropic/v1/messages",
            content=json.dumps({"model": "m", "messages": []}),
            headers={"content-type": "application/json", **headers},
        )


@pytest.mark.asyncio
async def test_proxy_uses_header_workspace_and_strips_cyt_headers(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    primary = _repo(tmp_path / "proj a")
    extra = _repo(tmp_path / "proj-b")
    base_config: dict[str, Any] = {"pruning": {}}
    app, upstream, configs = _app(monkeypatch, base_config)
    headers = {
        "X-Cyt-Workspace": quote(str(primary), safe="/:"),
        "X-Cyt-Workspace-Roots": ",".join(quote(str(p), safe="/:") for p in (primary, extra)),
        "x-cyt-launch-agent": "claude",
        "x-api-key": "k",
    }
    response = await _post(app, headers)
    assert response.status_code == 200
    request_config = configs[0]
    assert request_config is not None and request_config is not base_config
    assert hook_workspace_from_config(request_config) == primary
    assert hook_workspace_roots_from_config(request_config) == [primary, extra]
    assert HOOK_WORKSPACE_CONFIG_KEY not in base_config
    assert app.state.cyt_config is base_config
    forwarded = {k.lower() for k in upstream[0].headers}
    assert not any(k.startswith("x-cyt-") for k in forwarded)
    assert "x-api-key" in forwarded


@pytest.mark.asyncio
async def test_proxy_without_header_uses_app_config(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    base_config: dict[str, Any] = {"pruning": {}}
    app, _, configs = _app(monkeypatch, base_config)
    await _post(app, {})
    assert configs[0] is base_config


@pytest.mark.asyncio
async def test_proxy_ignores_invalid_header(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    base_config: dict[str, Any] = {"pruning": {}}
    app, upstream, configs = _app(monkeypatch, base_config)
    for value in ("relative/path", quote(str(tmp_path / "missing"), safe="/:")):
        await _post(app, {"X-Cyt-Workspace": value})
    assert configs == [base_config, base_config]
    assert all("x-cyt-workspace" not in req.headers for req in upstream)


@pytest.mark.asyncio
async def test_tier_feedback_and_stats_receive_request_config(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    from cyt.proxy.anthropic import PruneResult

    primary = _repo(tmp_path / "repo")
    base_config: dict[str, Any] = {"pruning": {}}

    async def fake_transform(body: bytes, *_a: object, **_k: object) -> tuple[Any, ...]:
        result = PruneResult(
            tools=[{"name": "t"}],
            status="applied",
            query="q",
            tools_in=1,
            mcp_tools_in=0,
            tools_out=1,
            error=None,
            tools_final=[{"name": "t"}],
        )
        return body, result, None, None

    monkeypatch.setattr(reverse, "transform_request_body", fake_transform)
    feedback: list[dict[str, Any]] = []
    stats_configs: list[dict[str, Any]] = []

    def fake_feedback(_tools: object, *, config: dict[str, Any]) -> None:
        feedback.append(config)

    monkeypatch.setattr("cyt.tiers.feedback.record_tools_injected_feedback", fake_feedback)

    def fake_stats(*, config: dict[str, Any], **_kwargs: object) -> object:
        stats_configs.append(config)
        return object()

    monkeypatch.setattr(reverse, "build_stats_record", fake_stats)
    monkeypatch.setattr(reverse, "_schedule_stats_record", lambda *_a: None)
    app = reverse.create_app(
        {"/anthropic": ("https://api.example.com", "anthropic")},
        config=base_config,
        stats_db=MagicMock(spec=StatsDB),
    )
    app.state.http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _r: httpx.Response(200, stream=httpx.ByteStream(b""))),
    )
    await _post(app, {"X-Cyt-Workspace": quote(str(primary), safe="/:")})
    assert hook_workspace_from_config(feedback[0]) == primary
    assert hook_workspace_from_config(stats_configs[0]) == primary
    assert HOOK_WORKSPACE_CONFIG_KEY not in base_config


def test_request_workspace_config_is_cached(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    primary = _repo(tmp_path / "repo")
    calls: list[Any] = []
    import cyt.hook.workspace_config as wc

    real = wc.apply_hook_workspace

    def counting(*args: Any, **kwargs: Any) -> tuple[dict[str, Any], Path | None]:  # noqa: ANN401
        calls.append(args)
        return real(*args, **kwargs)

    monkeypatch.setattr(wc, "apply_hook_workspace", counting)
    base: dict[str, Any] = {}
    headers = {"X-Cyt-Workspace": quote(str(primary), safe="/:")}
    first = wh.request_workspace_config(headers, "claude", base)
    second = wh.request_workspace_config(headers, "claude", base)
    assert first is second
    assert len(calls) == 1
    other_base: dict[str, Any] = {}
    wh.request_workspace_config(headers, "claude", other_base)
    assert len(calls) == 2
    assert wh.request_workspace_config(headers, None, base) is None


def test_prepare_forward_headers_strips_cyt_headers() -> None:
    headers = {
        "X-Cyt-Workspace": "/x",
        "X-CYT-Workspace-Roots": "/x,/y",
        "x-cyt-launch-agent": "claude",
        "anthropic-version": "2023-06-01",
    }
    configs: tuple[dict[str, Any] | None, ...] = (None, {})
    for config in configs:
        forwarded = prepare_forward_headers(headers, config=config, endpoint_name="anthropic")
        assert forwarded == {"anthropic-version": "2023-06-01"}
