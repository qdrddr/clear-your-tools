"""Smoke tests for the unified dev CLI entry point."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from cyt.cli.exit import INTERRUPTED_EXIT_CODE
from cyt.cli.router import main as router_main
from cyt.proxy.cli_router import main as installed_main
from tests.conftest import WORKSPACE_RESOLUTION_ENV_KEYS, isolated_home_env

REPO = Path(__file__).resolve().parents[3]
APP = REPO / "src" / "cyt" / "cli" / "app.py"
PROXY_SHIM = REPO / "src" / "cyt" / "proxy" / "cli.py"
ENV = {**dict(__import__("os").environ), "PYTHONPATH": str(REPO / "src")}


def _run_cli(script: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        env=ENV,
        check=False,
    )


def test_app_cli_tiers_stats_requires_project(tmp_path: Path) -> None:
    config_path = tmp_path / "config.yaml"
    config_path.write_text("tools:\n  tiers:\n    mode: off\n", encoding="utf-8")
    isolated_home = tmp_path / "home"
    isolated_home.mkdir()
    # ENV is captured at import, so it still holds the developer's IDE workspace variables
    # (e.g. CURSOR_WORKSPACE_LABEL, which resolves through the tier DB in the user's home).
    # Drop every variable the workspace resolver reads, then isolate the home: HOME alone is
    # not enough on Windows, where ``~`` resolves from USERPROFILE.
    env: dict[str, str] = {
        key: value for key, value in ENV.items() if key not in WORKSPACE_RESOLUTION_ENV_KEYS
    }
    env.update(isolated_home_env(isolated_home))
    env["CYT_CONFIG"] = str(config_path)
    env["PWD"] = str(tmp_path)
    result = subprocess.run(
        [sys.executable, str(APP), "tiers", "stats"],
        capture_output=True,
        text=True,
        env=env,
        cwd=tmp_path,
        check=False,
    )
    assert result.returncode == 2
    assert "no project resolved" in (result.stderr or result.stdout)


def test_app_cli_config_current() -> None:
    result = _run_cli(APP, "config", "current")
    assert result.returncode == 0, result.stderr or result.stdout
    assert "schema_version:" in result.stdout or "(missing)" in result.stdout


def test_app_cli_hook_daemon_status() -> None:
    result = _run_cli(APP, "hook", "daemon", "status")
    assert result.returncode == 0, result.stderr or result.stdout


def test_app_cli_help_lists_tiers_and_config() -> None:
    result = _run_cli(APP, "--help")
    assert result.returncode == 0, result.stderr
    assert "tiers" in result.stdout
    assert "config" in result.stdout


def test_proxy_cli_shim_delegates_like_app() -> None:
    app_result = _run_cli(APP, "config", "history")
    shim_result = _run_cli(PROXY_SHIM, "config", "history")
    assert app_result.returncode == 0, app_result.stderr
    assert shim_result.returncode == 0, shim_result.stderr
    assert "head:" in app_result.stdout
    assert shim_result.stdout == app_result.stdout


def test_router_keyboard_interrupt_exits_cleanly(monkeypatch: pytest.MonkeyPatch) -> None:
    def _raise_interrupt(_argv: list[str] | None = None) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("cyt.cli.router._route", _raise_interrupt)

    with pytest.raises(SystemExit) as exc_info:
        router_main([])

    assert exc_info.value.code == INTERRUPTED_EXIT_CODE


def test_installed_cli_keyboard_interrupt_exits_cleanly(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def _raise_interrupt(_argv: list[str] | None = None) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr("cyt.cli.router._route", _raise_interrupt)

    with pytest.raises(SystemExit) as exc_info:
        installed_main([])

    assert exc_info.value.code == INTERRUPTED_EXIT_CODE
