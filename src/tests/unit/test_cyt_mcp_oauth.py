"""OAuth for remote backends behind cyt-mcp (gateway mode and interactive login)."""

from __future__ import annotations

import asyncio
import threading
import time
import urllib.error
import urllib.request
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx2
import pytest

from cyt_mcp import oauth as cyt_oauth
from cyt_mcp.oauth import (
    AuthRequired,
    CytOAuth,
    OAuthLoginRequired,
    OAuthTokensChanged,
    auth_required_servers,
    build_oauth_for_spec,
    build_token_store,
    is_safe_authorization_url,
    login_lock,
    spec_for_fastmcp,
    spec_wants_oauth,
    stable_callback_port,
)

MCP_URL = "https://mcp.example.test/mcp"
ISSUER = "https://auth.example.test"


@pytest.fixture(autouse=True)
def _isolated_oauth_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    state = tmp_path / "oauth"
    monkeypatch.setenv(cyt_oauth.OAUTH_DIR_ENV, str(state))
    monkeypatch.setenv(cyt_oauth.OAUTH_KEYRING_ENV, "0")
    monkeypatch.delenv("SSH_CONNECTION", raising=False)
    monkeypatch.delenv("SSH_TTY", raising=False)
    monkeypatch.delenv(cyt_oauth.OAUTH_NO_BROWSER_ENV, raising=False)
    cyt_oauth.reset_caches_for_tests()
    yield state
    cyt_oauth.reset_caches_for_tests()


@pytest.fixture(autouse=True)
def _oauth_unit_tests_use_simulated_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    """Linux CI has no DISPLAY; interactive tests drive login via patched webbrowser.open."""
    monkeypatch.setattr(cyt_oauth, "browser_available", lambda: True)


class FakeAuthServer:
    """Protected MCP resource + authorization server behind httpx2.MockTransport (MCP SDK v2)."""

    def __init__(self) -> None:
        self.valid_tokens = {"access-1"}
        self.issued = 0
        self.registrations: list[dict[str, Any]] = []
        self.refresh_calls = 0
        self.requests: list[str] = []

    def handler(self, request: httpx2.Request) -> httpx2.Response:
        path = request.url.path
        self.requests.append(f"{request.method} {request.url.host}{path}")
        if request.url.host == "mcp.example.test":
            if path.startswith("/.well-known/oauth-protected-resource"):
                return httpx2.Response(
                    200,
                    json={"resource": MCP_URL, "authorization_servers": [ISSUER]},
                )
            bearer = request.headers.get("Authorization", "").removeprefix("Bearer ")
            if bearer in self.valid_tokens:
                return httpx2.Response(200, json={"ok": True})
            return httpx2.Response(401, headers={"WWW-Authenticate": "Bearer"})
        if path.startswith("/.well-known/oauth-authorization-server"):
            return httpx2.Response(
                200,
                json={
                    "issuer": ISSUER,
                    "authorization_endpoint": f"{ISSUER}/oauth2/authorize",
                    "token_endpoint": f"{ISSUER}/oauth2/token",
                    "registration_endpoint": f"{ISSUER}/oauth2/register",
                    "response_types_supported": ["code"],
                    "grant_types_supported": ["authorization_code", "refresh_token"],
                    "code_challenge_methods_supported": ["S256"],
                },
            )
        if path == "/oauth2/register":
            import json

            body = json.loads(request.content)
            self.registrations.append(body)
            return httpx2.Response(
                201,
                json={**body, "client_id": f"client-{len(self.registrations)}"},
            )
        if path == "/oauth2/authorize":
            return httpx2.Response(302, headers={"Location": "https://auth.example.test/login"})
        if path == "/oauth2/token":
            form = parse_qs(request.content.decode())
            if form.get("grant_type") == ["refresh_token"]:
                self.refresh_calls += 1
            self.issued += 1
            access = f"access-{self.issued}"
            self.valid_tokens.add(access)
            return httpx2.Response(
                200,
                json={
                    "access_token": access,
                    "token_type": "Bearer",
                    "expires_in": 3600,
                    "refresh_token": f"refresh-{self.issued}",
                },
            )
        return httpx2.Response(404)

    def client(self, auth: httpx2.Auth) -> httpx2.AsyncClient:
        return httpx2.AsyncClient(auth=auth, transport=httpx2.MockTransport(self.handler))

    def attach(self, provider: CytOAuth) -> CytOAuth:
        provider.httpx_client_factory = self._client_factory
        return provider

    def _client_factory(
        self,
        headers: dict[str, str] | None = None,
        timeout: httpx2.Timeout | None = None,
        auth: httpx2.Auth | None = None,
    ) -> httpx2.AsyncClient:
        """``McpHttpClientFactory`` routing the provider's own requests to this fake IdP."""
        del headers, timeout, auth
        return httpx2.AsyncClient(transport=httpx2.MockTransport(self.handler))


def _browser_that_completes_login(
    opened: list[str],
    code: str = "code-1",
) -> Callable[[str], bool]:
    """Stand-in for webbrowser.open: hits the real loopback listener like an IdP redirect."""

    def _open(url: str) -> bool:
        opened.append(url)
        params = parse_qs(urlsplit(url).query)
        redirect = f"{params['redirect_uri'][0]}?code={code}&state={params['state'][0]}"

        def _hit() -> None:
            deadline = time.monotonic() + cyt_oauth._LISTENER_START_TIMEOUT + 5.0
            last_error: BaseException | None = None
            while time.monotonic() < deadline:
                try:
                    with urllib.request.urlopen(redirect, timeout=2) as response:
                        response.read()
                    return
                except (urllib.error.URLError, TimeoutError, OSError) as exc:
                    last_error = exc
                    time.sleep(0.05)
            if last_error is not None:
                raise last_error

        threading.Thread(target=_hit, daemon=True).start()
        return True

    return _open


def _read_all_bytes(root: Path) -> bytes:
    return b"".join(path.read_bytes() for path in root.rglob("*") if path.is_file())


def _forbid_browser(monkeypatch: pytest.MonkeyPatch) -> None:
    def _fail(_url: str) -> bool:
        raise AssertionError("gateway mode must never open a browser")

    monkeypatch.setattr("cyt_mcp.oauth.webbrowser.open", _fail)


async def test_gateway_mode_raises_login_required_without_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_browser(monkeypatch)
    fake = FakeAuthServer()
    seen: list[AuthRequired] = []
    provider = fake.attach(
        build_oauth_for_spec("linear", {"url": MCP_URL}, on_login_required=seen.append),
    )
    async with fake.client(provider) as client:
        with pytest.raises(OAuthLoginRequired) as excinfo:
            await client.post(MCP_URL, json={})
    assert "cyt-mcp auth login linear" in str(excinfo.value)
    assert [entry.server_key for entry in seen] == ["linear"]
    assert auth_required_servers() == ["linear"]


async def test_interactive_login_persists_tokens_for_other_processes(
    monkeypatch: pytest.MonkeyPatch,
    _isolated_oauth_state: Path,
) -> None:
    fake = FakeAuthServer()
    fake.valid_tokens.clear()
    opened: list[str] = []
    monkeypatch.setattr("cyt_mcp.oauth.webbrowser.open", _browser_that_completes_login(opened))
    announced: list[str] = []
    login = fake.attach(build_oauth_for_spec("linear", {"url": MCP_URL}, interactive=True))
    login._announce = announced.append
    async with fake.client(login) as client:
        response = await client.post(MCP_URL, json={})
    assert response.status_code == 200
    assert len(opened) == 1
    assert opened[0].startswith(f"{ISSUER}/oauth2/authorize?")
    assert any(opened[0] in line for line in announced), "URL must always be printed"
    redirect = parse_qs(urlsplit(opened[0]).query)["redirect_uri"][0]
    assert redirect.startswith("http://127.0.0.1:"), "RFC 8252: loopback literal, not localhost"

    # Tokens are encrypted at rest.
    on_disk = await asyncio.to_thread(_read_all_bytes, _isolated_oauth_state)
    assert b"access-1" not in on_disk
    assert b"refresh-1" not in on_disk

    # A second gateway process (fresh caches, same store dir) reuses them, no browser.
    cyt_oauth.reset_caches_for_tests()
    _forbid_browser(monkeypatch)
    gateway = fake.attach(build_oauth_for_spec("linear", {"url": MCP_URL}))
    async with fake.client(gateway) as client:
        response = await client.post(MCP_URL, json={})
    assert response.status_code == 200
    assert len(fake.registrations) == 1, "client registration must be reused"
    assert auth_required_servers() == []
    # Token endpoint metadata survives the restart, so refresh does not guess '/token'.
    assert gateway.context.oauth_metadata is not None
    assert str(gateway.context.oauth_metadata.token_endpoint) == f"{ISSUER}/oauth2/token"


async def test_gateway_picks_up_login_done_by_another_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake = FakeAuthServer()
    fake.valid_tokens.clear()
    gateway = fake.attach(build_oauth_for_spec("linear", {"url": MCP_URL}))
    async with fake.client(gateway) as client:
        with pytest.raises(OAuthLoginRequired):
            await client.post(MCP_URL, json={})

        monkeypatch.setattr("cyt_mcp.oauth.webbrowser.open", _browser_that_completes_login([]))
        login = fake.attach(build_oauth_for_spec("linear", {"url": MCP_URL}, interactive=True))
        login._announce = lambda _message: None
        async with fake.client(login) as login_client:
            assert (await login_client.post(MCP_URL, json={})).status_code == 200

        _forbid_browser(monkeypatch)
        response = await client.post(MCP_URL, json={})
    assert response.status_code == 200
    assert auth_required_servers() == []


async def test_gateway_reports_tokens_changed_instead_of_login(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A 401 on a token another process has since replaced is a retry, not a new login."""
    _forbid_browser(monkeypatch)
    fake = FakeAuthServer()
    fake.valid_tokens.clear()
    monkeypatch.setattr("cyt_mcp.oauth.webbrowser.open", _browser_that_completes_login([]))
    login = fake.attach(build_oauth_for_spec("linear", {"url": MCP_URL}, interactive=True))
    login._announce = lambda _message: None
    async with fake.client(login) as client:
        await client.post(MCP_URL, json={})
    _forbid_browser(monkeypatch)

    gateway = fake.attach(build_oauth_for_spec("linear", {"url": MCP_URL}))
    original_initialize = gateway._initialize

    async def _initialize_then_rotate() -> None:
        await original_initialize()
        # Simulate another process rotating the token right after we loaded it.
        from mcp.shared.auth import OAuthToken

        fake.valid_tokens.clear()
        fake.valid_tokens.add("access-rotated")
        await gateway.token_storage_adapter.set_tokens(
            OAuthToken(access_token="access-rotated", token_type="Bearer", expires_in=3600),
        )
        gateway._initialize = original_initialize  # type: ignore[method-assign]

    gateway._initialize = _initialize_then_rotate  # type: ignore[method-assign]
    async with fake.client(gateway) as client:
        with pytest.raises(OAuthTokensChanged):
            await client.post(MCP_URL, json={})
        assert (await client.post(MCP_URL, json={})).status_code == 200
    assert auth_required_servers() == []


async def test_stale_client_registration_for_other_port_is_dropped() -> None:
    fake = FakeAuthServer()
    first = fake.attach(
        build_oauth_for_spec("linear", {"url": MCP_URL, "cyt_oauth": {"callback_port": 33001}}),
    )
    async with fake.client(first) as client:
        with pytest.raises(OAuthLoginRequired):
            await client.post(MCP_URL, json={})
    second = fake.attach(
        build_oauth_for_spec("linear", {"url": MCP_URL, "cyt_oauth": {"callback_port": 33002}}),
    )
    async with fake.client(second) as client:
        with pytest.raises(OAuthLoginRequired):
            await client.post(MCP_URL, json={})
    uris = [reg["redirect_uris"] for reg in fake.registrations]
    assert uris == [["http://127.0.0.1:33001/callback"], ["http://127.0.0.1:33002/callback"]]


async def test_headless_login_prints_url_and_skips_browser(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_browser(monkeypatch)
    monkeypatch.setenv(cyt_oauth.OAUTH_NO_BROWSER_ENV, "1")
    fake = FakeAuthServer()
    fake.valid_tokens.clear()
    announced: list[str] = []
    login = fake.attach(
        build_oauth_for_spec("linear", {"url": MCP_URL}, interactive=True, callback_timeout=0.3),
    )
    login._announce = announced.append
    async with fake.client(login) as client:
        with pytest.raises(TimeoutError, match="timed out"):
            await client.post(MCP_URL, json={})
    assert any(f"{ISSUER}/oauth2/authorize?" in line for line in announced)


def test_unsafe_authorization_urls_are_rejected() -> None:
    assert is_safe_authorization_url("https://auth.example.test/authorize?x=1")
    assert is_safe_authorization_url("http://127.0.0.1:9000/authorize")
    assert not is_safe_authorization_url("file:///C:/Windows/System32/calc.exe")
    assert not is_safe_authorization_url("C:\\Windows\\System32\\calc.exe")
    assert not is_safe_authorization_url("javascript:alert(1)")
    assert not is_safe_authorization_url("https:///no-host")


@pytest.mark.parametrize(
    ("spec", "expected"),
    [
        ({"url": MCP_URL}, True),
        ({"url": MCP_URL, "auth": "oauth"}, True),
        ({"url": MCP_URL, "cyt_oauth": {"client_id": "abc"}}, True),
        ({"url": MCP_URL, "auth": "static-bearer-token"}, False),
        ({"url": MCP_URL, "headers": {"authorization": "Bearer x"}}, False),
        ({"url": MCP_URL, "headers": {"X-Trace": "1"}}, True),
        ({"url": MCP_URL, "cyt_oauth": False}, False),
        ({"command": "npx", "args": ["server"]}, False),
    ],
)
def test_spec_wants_oauth(spec: dict[str, Any], expected: bool) -> None:
    assert spec_wants_oauth(spec) is expected


def test_spec_for_fastmcp_strips_cyt_keys() -> None:
    spec = {"url": MCP_URL, "cyt_oauth": {"client_id": "abc"}, "headers": {"X": "1"}}
    assert spec_for_fastmcp(spec) == {"url": MCP_URL, "headers": {"X": "1"}}
    assert "cyt_oauth" in spec, "input must not be mutated"


def test_stable_callback_port_is_deterministic_and_in_range() -> None:
    port = stable_callback_port(MCP_URL)
    assert port == stable_callback_port(MCP_URL + "/")
    assert (
        cyt_oauth.CALLBACK_PORT_BASE
        <= port
        < (cyt_oauth.CALLBACK_PORT_BASE + cyt_oauth.CALLBACK_PORT_SPAN)
    )
    assert build_oauth_for_spec("a", {"url": MCP_URL}).redirect_port == port


def test_login_lock_is_exclusive() -> None:
    with login_lock("linear", MCP_URL) as first:
        assert first is True
        with login_lock("linear", MCP_URL) as second:
            assert second is False
        with login_lock("other", MCP_URL) as other:
            assert other is True
    with login_lock("linear", MCP_URL) as again:
        assert again is True


async def test_token_store_round_trips_large_values(_isolated_oauth_state: Path) -> None:
    """Tokens of a few KB must fit (they do not in Windows Credential Manager)."""
    store = build_token_store()
    blob = {"access_token": "a" * 4000}
    await store.put(key=f"{MCP_URL}/tokens", value=blob, collection="mcp-oauth-token")
    cyt_oauth.reset_caches_for_tests()
    again = build_token_store()
    assert await again.get(key=f"{MCP_URL}/tokens", collection="mcp-oauth-token") == blob
    assert (_isolated_oauth_state / "oauth.key").is_file()


def test_backend_proxy_spec_attaches_gateway_oauth(monkeypatch: pytest.MonkeyPatch) -> None:
    from cyt_mcp.backends import backend_proxy_spec

    spec = backend_proxy_spec("linear", {"url": MCP_URL, "type": "http"})
    assert isinstance(spec["auth"], CytOAuth)
    assert spec["auth"].interactive is False
    static = backend_proxy_spec("gh", {"url": MCP_URL, "headers": {"Authorization": "Bearer t"}})
    assert "auth" not in static
    monkeypatch.setenv(cyt_oauth.OAUTH_ENABLED_ENV, "0")
    assert "auth" not in backend_proxy_spec("linear", {"url": MCP_URL})
