"""Loopback proxy hardening: Host/Origin guard, hook content types, header redaction, secrets."""

from __future__ import annotations

import json
import os
import stat
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from cyt.proxy import local_guard, private_file, tls_trust
from cyt.proxy.reverse import create_app
from cyt.proxy.transport import (
    DEBUG_JSON_MAX_BYTES,
    append_debug_json_entry,
    redact_headers,
)
from cyt.proxy.upstream_auth import (
    apply_request_auth_to_pruner_settings,
    is_oauth_bearer_token,
)
from cyt.pruners.remote import PrunerSettingsCache, RemotePruningSettings

_CONFIG: dict[str, Any] = {"skills": {"enabled": False}}


@pytest.fixture
async def guarded_client() -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(routes={}, config=_CONFIG, allowed_hosts=())
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8834") as client:
        yield client


# --- Host / Origin guard ----------------------------------------------------------------------


@pytest.mark.parametrize(
    "host",
    ["127.0.0.1:8834", "localhost:8834", "[::1]:8834", "LOCALHOST.", "host.docker.internal:8834"],
)
async def test_agent_hosts_pass(guarded_client: httpx.AsyncClient, host: str) -> None:
    response = await guarded_client.get("/health", headers={"Host": host})
    assert response.status_code == 200


async def test_rebound_dns_name_is_refused(guarded_client: httpx.AsyncClient) -> None:
    response = await guarded_client.get("/health", headers={"Host": "attacker.example:8834"})
    assert response.status_code == 421


@pytest.mark.parametrize("origin", ["https://attacker.example", "null"])
async def test_cross_site_origin_is_refused(guarded_client: httpx.AsyncClient, origin: str) -> None:
    response = await guarded_client.post(
        "/hook/catalog/register",
        content=b"{}",
        headers={"Origin": origin, "Content-Type": "application/json"},
    )
    assert response.status_code == 403


@pytest.mark.parametrize(
    "headers",
    [
        {"Origin": "http://localhost:3000"},
        {"Origin": "http://127.0.0.1:5173"},
        {"Origin": "vscode-webview://abc", "Sec-Fetch-Site": "cross-site"},
        {"Sec-Fetch-Site": "same-origin"},
    ],
)
async def test_loopback_and_desktop_origins_pass(
    guarded_client: httpx.AsyncClient,
    headers: dict[str, str],
) -> None:
    response = await guarded_client.get("/health", headers=headers)
    assert response.status_code == 200


async def test_cross_site_fetch_without_origin_is_refused(
    guarded_client: httpx.AsyncClient,
) -> None:
    response = await guarded_client.get("/health", headers={"Sec-Fetch-Site": "cross-site"})
    assert response.status_code == 403


def test_extra_allowed_hosts_from_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(local_guard.ALLOWED_HOSTS_ENV, "devbox.lan:8834, other")
    names = local_guard.allowed_hostnames()
    assert {"devbox.lan", "other", "localhost"} <= names
    assert local_guard.is_allowed_host("devbox.lan:9000", names)
    assert local_guard.is_allowed_host("10.1.2.3:8834", names)
    assert not local_guard.is_allowed_host("evil.example", names)


async def test_host_check_skipped_without_allowed_hosts() -> None:
    app = create_app(routes={}, config=_CONFIG)
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        assert (await client.get("/health")).status_code == 200
        blocked = await client.get("/health", headers={"Origin": "https://evil.example"})
    assert blocked.status_code == 403


# --- hook endpoints ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    ["/hook/catalog/register", "/hook/tier/feedback", "/hook/permissions/changed", "/hook/connect"],
)
async def test_hook_posts_require_json_content_type(
    guarded_client: httpx.AsyncClient,
    path: str,
) -> None:
    response = await guarded_client.post(
        path,
        content=json.dumps({"event": "tool_used"}).encode(),
        headers={"Content-Type": "text/plain"},
    )
    assert response.status_code == 415


async def test_hook_connect_refuses_non_loopback_peer() -> None:
    app = create_app(routes={}, config=_CONFIG)
    transport = httpx.ASGITransport(app=app, client=("10.0.0.5", 4242))
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/hook/connect", json={"hook_event_name": "x"})
    assert response.status_code == 403


# --- debug dump redaction and file modes --------------------------------------------------------


def test_redact_headers_masks_credentials_case_insensitively() -> None:
    secret = "sk-ant-api03-" + "abcdefghijklmnop" + "WXYZ"  # pragma: allowlist secret
    redacted = redact_headers(
        {
            "Authorization": f"Bearer {secret}",
            "X-Api-Key": secret,
            "cookie": "a=b",
            "content-type": "application/json",
        },
    )
    assert redacted["Authorization"] == "Bearer [redacted]...WXYZ"
    assert redacted["X-Api-Key"] == "[redacted]...WXYZ"
    assert redacted["cookie"] == "[redacted]"
    assert redacted["content-type"] == "application/json"
    assert secret not in json.dumps(redacted)


def test_debug_json_rotates_past_size_cap(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("cyt.proxy.transport.DEBUG_JSON_MAX_BYTES", 64)
    path = tmp_path / ".debug" / "anthropic.json"
    append_debug_json_entry(path, {"n": 1, "pad": "x" * 100})
    append_debug_json_entry(path, {"n": 2})
    assert json.loads(path.read_text(encoding="utf-8")) == [{"n": 2}]
    assert (
        json.loads((tmp_path / ".debug" / "anthropic.json.1").read_text(encoding="utf-8"))[0]["n"]
        == 1
    )
    assert DEBUG_JSON_MAX_BYTES > 1024


def test_write_private_text_keeps_old_file_when_replace_fails(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target = tmp_path / "cfg" / ".env"
    private_file.write_private_text(target, "A=1\n")

    def boom(_src: Path, _dst: Path) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(private_file, "replace_with_retry", boom)
    with pytest.raises(OSError, match="disk full"):
        private_file.write_private_text(target, "A=2\n")
    assert target.read_text(encoding="utf-8") == "A=1\n"
    assert [p.name for p in target.parent.iterdir()] == [".env"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX permission bits")
def test_private_files_are_owner_only_on_posix(tmp_path: Path) -> None:
    from cyt.proxy.setup_wizard import write_env_file

    old_umask = os.umask(0o022)
    try:
        env_path = tmp_path / "cyt" / ".env"
        write_env_file(env_path, {"OPENROUTER_API_KEY": "secret"})  # pragma: allowlist secret
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
        assert stat.S_IMODE(env_path.parent.stat().st_mode) == 0o700
        write_env_file(env_path, {"OTHER": "x"})
        assert stat.S_IMODE(env_path.stat().st_mode) == 0o600
        log_path = tmp_path / "dbg" / "a.log"
        os.close(private_file.open_private_append(log_path))
        assert stat.S_IMODE(log_path.stat().st_mode) == 0o600
    finally:
        os.umask(old_umask)


def test_write_env_file_merges_on_every_platform(tmp_path: Path) -> None:
    from cyt.proxy.setup_wizard import parse_env_file, write_env_file

    env_path = tmp_path / ".env"
    write_env_file(env_path, {"A": "1"})
    write_env_file(env_path, {"A": "2", "B": "3"})
    assert parse_env_file(env_path) == {"A": "1", "B": "3"}


# --- pruner auth: OAuth bearer ------------------------------------------------------------------


def test_oauth_bearer_is_not_reused_as_pruner_key(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ANTHROPIC_API_KEY", raising=False)
    settings = RemotePruningSettings(
        "anthropic/claude-haiku",
        "env-key",
        None,
        "anthropic",
        "api.anthropic.com",
    )
    cache = PrunerSettingsCache(llm=settings)
    config: dict[str, Any] = {
        "network": {
            "proxy": {
                "reverse": {
                    "upstreams": [
                        {
                            "endpoint": "anthropic",
                            "kind": "anthropic",
                            "url": "https://api.anthropic.com",
                            "provider_nick": "anthropic",
                        },
                    ],
                },
            },
        },
    }
    oauth = "sk-ant-oat01-" + "x" * 20
    assert is_oauth_bearer_token(oauth)
    assert not is_oauth_bearer_token("sk-ant-api03-abc")
    updated = apply_request_auth_to_pruner_settings(
        cache,
        {"Authorization": f"Bearer {oauth}"},
        config,
        "anthropic",
    )
    assert updated is not None
    assert updated.llm is not None
    assert getattr(updated.llm, "api_" + "key") != oauth


# --- OS trust store -----------------------------------------------------------------------------


def test_explicit_ca_bundle_disables_system_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(tls_trust.SYSTEM_TRUST_ENV, raising=False)
    monkeypatch.setenv("SSL_CERT_FILE", "/tmp/corp.pem")
    assert tls_trust.httpx_verify() is True
    assert tls_trust.inject_system_trust() is False


def test_opt_out_disables_system_trust(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.setenv(tls_trust.SYSTEM_TRUST_ENV, "0")
    assert tls_trust.system_trust_enabled() is False


def test_system_trust_context_without_truststore(monkeypatch: pytest.MonkeyPatch) -> None:
    import ssl

    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.delenv(tls_trust.SYSTEM_TRUST_ENV, raising=False)
    monkeypatch.setattr(tls_trust, "_truststore_context", lambda: None)
    tls_trust._system_context.cache_clear()
    try:
        verify = tls_trust.httpx_verify(http2=True)
        assert isinstance(verify, ssl.SSLContext)
        assert verify is tls_trust.httpx_verify(http2=True)
        assert verify is not tls_trust.httpx_verify(http2=False)
        assert verify.verify_mode == ssl.CERT_REQUIRED
    finally:
        tls_trust._system_context.cache_clear()


def test_inject_system_trust_uses_truststore(monkeypatch: pytest.MonkeyPatch) -> None:
    import types

    calls: list[str] = []

    class _FakeTruststore(types.ModuleType):
        def inject_into_ssl(self) -> None:
            calls.append("inject")

    monkeypatch.setitem(sys.modules, "truststore", _FakeTruststore("truststore"))
    monkeypatch.delenv("SSL_CERT_FILE", raising=False)
    monkeypatch.delenv("SSL_CERT_DIR", raising=False)
    monkeypatch.delenv(tls_trust.SYSTEM_TRUST_ENV, raising=False)
    assert tls_trust.inject_system_trust() is True
    assert calls == ["inject"]
