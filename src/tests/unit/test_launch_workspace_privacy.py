"""Workspace header privacy and hardening: Claude env stripping, Codex argv, proxy caps."""

from __future__ import annotations

import os
import subprocess
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from cyt.agents.claude import launch as claude_launch
from cyt.agents.codex import launch as codex_launch
from cyt.proxy import workspace_headers as wh


@pytest.fixture(autouse=True)
def _clear_cache() -> None:
    wh.clear_workspace_config_cache()


def _repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    (path / ".git").mkdir(exist_ok=True)
    return path.resolve()


def _enc(path: Path | str) -> str:
    return quote(str(path), safe="/:")


# --- Claude launcher: inherited X-Cyt-Workspace lines never leak -------------------------

_INHERITED = "X-Team: keep\nx-cyt-workspace: /stale/secret\nX-CYT-WORKSPACE-ROOTS: /a,/b\n"
_BRANCHES = pytest.mark.parametrize(
    ("use_proxy", "switch_provider"),
    [(False, False), (False, True), (True, False)],
    ids=["hook-mode", "switch-provider", "proxy-no-workspace"],
)


def _claude_env_branch(
    monkeypatch: pytest.MonkeyPatch,
    *,
    use_proxy: bool,
    switch_provider: bool,
    inherited: str,
) -> dict[str, str]:
    monkeypatch.setenv("ANTHROPIC_CUSTOM_HEADERS", inherited)
    monkeypatch.setattr(claude_launch, "launch_workspace_root", lambda _c, _a: None)
    monkeypatch.setattr(
        "cyt.launch.upstream.direct_upstream_base_url",
        lambda _config, _endpoint: "https://api.example.com",
    )
    env, reportable = claude_launch.build_claude_env(
        config={},
        port=8834,
        endpoint="anthropic",
        use_proxy=use_proxy,
        switch_provider=switch_provider,
        agent_args=[],
    )
    assert "ANTHROPIC_CUSTOM_HEADERS" not in reportable
    return env


@_BRANCHES
def test_claude_env_strips_inherited_workspace_headers(
    monkeypatch: pytest.MonkeyPatch,
    use_proxy: bool,
    switch_provider: bool,
) -> None:
    env = _claude_env_branch(
        monkeypatch,
        use_proxy=use_proxy,
        switch_provider=switch_provider,
        inherited=_INHERITED,
    )
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == "X-Team: keep"


@_BRANCHES
def test_claude_env_drops_custom_headers_left_empty(
    monkeypatch: pytest.MonkeyPatch,
    use_proxy: bool,
    switch_provider: bool,
) -> None:
    env = _claude_env_branch(
        monkeypatch,
        use_proxy=use_proxy,
        switch_provider=switch_provider,
        inherited="X-Cyt-Workspace: /stale\n",
    )
    assert "ANTHROPIC_CUSTOM_HEADERS" not in env


def test_strip_workspace_headers_only_touches_our_names() -> None:
    value = "A: 1\nX-Cyt-Workspace-Rootsy: keep\nB: x-cyt-workspace"
    env = {"ANTHROPIC_CUSTOM_HEADERS": value}
    claude_launch.strip_workspace_headers(env)
    assert env["ANTHROPIC_CUSTOM_HEADERS"] == value
    empty: dict[str, str] = {}
    claude_launch.strip_workspace_headers(empty)
    assert empty == {}


def test_claude_add_dir_home_is_not_a_root(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    primary = _repo(home / "repo")
    assert claude_launch._extra_workspace_roots(["--add-dir", str(home)], primary) == []


# --- Codex argv: launch -c overrides come first -------------------------------------------


def _run_codex_capture(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    *,
    agent_args: list[str],
    use_proxy: bool,
    switch_provider: bool,
    workspace: Path | None,
) -> list[str]:
    captured: list[list[str]] = []

    class _Done:
        returncode = 0

    def fake_run(cmd: list[str], **_kwargs: object) -> _Done:
        captured.append(cmd)
        return _Done()

    monkeypatch.setattr(subprocess, "run", fake_run)
    monkeypatch.setattr(codex_launch, "find_codex", lambda: "codex")
    monkeypatch.setattr(codex_launch, "ensure_provider_configured", lambda **_k: None)
    monkeypatch.setattr(codex_launch, "CODEX_CONFIG_PATH", tmp_path / "config.toml")
    monkeypatch.setattr(wh, "launch_workspace_root", lambda _c, _a: workspace)
    monkeypatch.setattr(
        codex_launch,
        "build_switch_provider_codex_args",
        lambda **_k: ["-c", 'model_provider="up"'],
    )
    result = codex_launch.run(
        config={},
        port=8834,
        endpoint="openai",
        agent_args=agent_args,
        use_proxy=use_proxy,
        switch_provider=switch_provider,
    )
    assert result == 0
    return captured[0]


def test_codex_argv_proxy_puts_header_override_before_user_args(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    user = ["exec", "--model", "m", "--", "prompt text"]
    argv = _run_codex_capture(
        monkeypatch,
        tmp_path,
        agent_args=user,
        use_proxy=True,
        switch_provider=False,
        workspace=repo,
    )
    assert argv == [
        "codex",
        "-c",
        'model_providers.cyt.env_http_headers={"X-Cyt-Workspace"="CYT_CODEX_WORKSPACE_HEADER"}',
        *user,
    ]


def test_codex_argv_switch_provider_puts_overrides_first(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    user = ["resume", "--last", "--", "prompt"]
    argv = _run_codex_capture(
        monkeypatch,
        tmp_path,
        agent_args=user,
        use_proxy=False,
        switch_provider=True,
        workspace=None,
    )
    assert argv == ["codex", "-c", 'model_provider="up"', *user]


def test_codex_argv_helper_order() -> None:
    argv = codex_launch.codex_argv("codex", ["a", "--", "b"], ["-c", "k=v"])
    assert argv == ["codex", "-c", "k=v", "a", "--", "b"]


def test_codex_cd_home_is_not_a_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    home = (tmp_path / "home").resolve()
    home.mkdir()
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert codex_launch.codex_workspace_root({}, ["-C", str(home)]) is None


# --- proxy header hardening ------------------------------------------------------------------


def test_header_roots_capped_in_count(tmp_path: Path) -> None:
    repos = [_repo(tmp_path / f"r{i}") for i in range(wh.MAX_WORKSPACE_ROOTS + 5)]
    headers = {
        "X-Cyt-Workspace": _enc(repos[0]),
        "X-Cyt-Workspace-Roots": ",".join(_enc(r) for r in repos),
    }
    assert wh.workspace_roots_from_headers(headers) == repos[: wh.MAX_WORKSPACE_ROOTS]


def test_oversized_headers_are_ignored(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    other = _repo(tmp_path / "other")
    padding = "," * (wh.MAX_WORKSPACE_HEADER_CHARS + 1)
    oversized_roots = {
        "X-Cyt-Workspace": _enc(repo),
        "X-Cyt-Workspace-Roots": _enc(other) + padding,
    }
    assert wh.workspace_roots_from_headers(oversized_roots) == [repo]
    oversized_primary = {"X-Cyt-Workspace": _enc(repo) + "/" * wh.MAX_WORKSPACE_HEADER_CHARS}
    assert wh.workspace_roots_from_headers(oversized_primary) == []
    assert wh.request_workspace_config(oversized_primary, "claude", {}) is None


def test_header_paths_are_normalized_and_deduped(tmp_path: Path) -> None:
    repo = _repo(tmp_path / "repo")
    other = _repo(tmp_path / "other")
    (repo / "sub").mkdir()
    dotted = f"{repo}/sub/.."
    variants = [dotted, str(other), f"{other}/."]
    if os.name == "nt":
        variants.append(str(other).swapcase())
    headers = {
        "X-Cyt-Workspace": _enc(dotted),
        "X-Cyt-Workspace-Roots": ",".join(_enc(v) for v in variants),
    }
    roots = wh.workspace_roots_from_headers(headers)
    assert [os.path.normcase(str(r)) for r in roots] == [
        os.path.normcase(str(repo)),
        os.path.normcase(str(other)),
    ]


@pytest.mark.parametrize(
    "raw",
    [r"\\evil-host\share\repo", "//evil-host/share/repo", "\\\\?\\C:\\repo", "\\\\.\\C:\\repo"],
)
def test_windows_unc_and_device_paths_rejected_before_fs_access(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    raw: str,
) -> None:
    repo = _repo(tmp_path / "repo")
    monkeypatch.setattr(wh, "_is_windows", lambda: True)
    touched: list[str] = []
    real_is_dir = Path.is_dir

    def spy_is_dir(self: Path) -> bool:
        touched.append(str(self))
        return real_is_dir(self)

    monkeypatch.setattr(Path, "is_dir", spy_is_dir)
    assert wh.workspace_roots_from_headers({"X-Cyt-Workspace": _enc(raw)}) == []
    assert touched == []
    roots = wh.workspace_roots_from_headers(
        {"X-Cyt-Workspace": _enc(repo), "X-Cyt-Workspace-Roots": _enc(raw)},
    )
    assert roots == [repo]
    assert not any("evil-host" in t or t.startswith(("\\\\", "//")) for t in touched)


def test_home_dir_header_rejected(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    home = _repo(tmp_path / "home")
    repo = _repo(tmp_path / "repo")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: home))
    assert wh.workspace_roots_from_headers({"X-Cyt-Workspace": _enc(home)}) == []
    roots = wh.workspace_roots_from_headers(
        {"X-Cyt-Workspace": _enc(repo), "X-Cyt-Workspace-Roots": _enc(home)},
    )
    assert roots == [repo]


def test_header_config_resolution_uses_hook_workspace(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    repo = _repo(tmp_path / "repo")
    seen: list[dict[str, Any]] = []

    def fake_apply(payload: dict[str, Any], _agent: str, **_k: Any) -> tuple[dict[str, Any], Path]:  # noqa: ANN401
        seen.append(payload)
        return {"ok": True}, repo

    monkeypatch.setattr("cyt.hook.workspace_config.apply_hook_workspace", fake_apply)
    assert wh.request_workspace_config({"X-Cyt-Workspace": _enc(repo)}, "claude", {}) == {
        "ok": True,
    }
    assert seen == [
        {
            "cwd": str(repo),
            "workspace_roots": [str(repo)],
            "cyt_workspace_primary_pinned": True,
        },
    ]
