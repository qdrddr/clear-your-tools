"""Follow-up fixes that crossed group boundaries in the cross-platform remediation."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest


def test_proxy_app_routes_hook_shutdown() -> None:
    from cyt.proxy.reverse import create_app

    app = create_app(routes={}, config={"skills": {"enabled": False}})
    paths = {getattr(route, "path", None) for route in app.routes}
    assert "/hook/shutdown" in paths


def test_endpoint_upstream_host_uses_upstream_url(monkeypatch: pytest.MonkeyPatch) -> None:
    import cyt.launch.upstream_credentials as creds
    from cyt.proxy import upstream_auth

    monkeypatch.setattr(
        creds,
        "upstream_for_endpoint",
        lambda _config, name: {"url": "https://api.example.com/v1"} if name == "ep" else None,
    )
    assert upstream_auth._endpoint_upstream_host({}, "ep") == "api.example.com"
    assert upstream_auth._endpoint_upstream_host({}, "missing") is None


def test_prevent_hallucinations_overlay_keeps_cursor_rule_file(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import cyt.config
    from cyt.hook import setup_wizard

    captured: dict[str, Any] = {}

    class _StopError(Exception):
        pass

    def fake_save(_path: Path, overlay: dict[str, Any], **_kwargs: object) -> None:
        captured.update(overlay)
        raise _StopError

    monkeypatch.setattr(cyt.config, "save_user_config", fake_save)
    monkeypatch.setattr(setup_wizard.sys.stdin, "isatty", lambda: False, raising=False)
    with pytest.raises(_StopError):
        setup_wizard._apply_prevent_hallucinations_config(
            tmp_path / "config.yaml",
            {},
            agents=["cursor", "claude"],
        )
    agents = captured["agents"]
    assert agents["cursor"]["hook"]["cursor_rule_file"]["enabled"] is False
    assert agents["cursor"]["tools"]["inject_via"] == "hook"
    assert agents["claude"]["tools"]["inject_via"] == "proxy"
