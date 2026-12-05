"""OAuth for remote MCP backends behind the cyt-mcp gateway.

The gateway usually runs as a stdio child of an agent (Cursor, Claude Code, Codex), often
several processes at once. It must never block on a human or open a callback listener inside
that process. So there are two modes:

* gateway mode (``interactive=False``): attach stored tokens, refresh them, and on a 401 raise
  :class:`OAuthLoginRequired` straight away. The gateway then starts ``cyt-mcp auth login`` as a
  detached child, which is the only place a browser is opened.
* login mode (``interactive=True``): the foreground browser flow used by ``cyt-mcp auth login``.

Tokens live in an encrypted file store shared by every gateway process; only the encryption
key is kept in the OS keyring (token blobs do not fit in Windows Credential Manager).
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import logging
import os
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import AsyncGenerator, Awaitable, Callable, Generator
from contextlib import aclosing
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import anyio
from fastmcp.client.auth import OAuth
from fastmcp.client.oauth_callback import OAuthCallbackResult, create_oauth_callback_server
from key_value.aio.protocols import AsyncKeyValue
from mcp.shared.auth import AuthorizationCodeResult
from uvicorn.server import Server as UvicornServer

if TYPE_CHECKING:
    # MCP SDK v2 / fastmcp 4 run their HTTP client and auth flow on httpx2.
    import httpx2

logger = logging.getLogger(__name__)

OAUTH_ENABLED_ENV = "CYT_MCP_OAUTH"
OAUTH_DIR_ENV = "CYT_MCP_OAUTH_DIR"
OAUTH_AUTO_LOGIN_ENV = "CYT_MCP_OAUTH_AUTO_LOGIN"
OAUTH_NO_BROWSER_ENV = "CYT_MCP_OAUTH_NO_BROWSER"
OAUTH_KEYRING_ENV = "CYT_MCP_OAUTH_KEYRING"  # pragma: allowlist secret
OAUTH_RETRY_SECONDS_ENV = "CYT_MCP_OAUTH_RETRY_SECONDS"

KEYRING_SERVICE = "cyt"
KEYRING_ACCOUNT = "cyt-mcp-oauth-key"
CLIENT_NAME = "Clear Your Tools (cyt-mcp)"
CALLBACK_HOST = "127.0.0.1"
CALLBACK_PORT_BASE = 33400
CALLBACK_PORT_SPAN = 500
DEFAULT_CALLBACK_TIMEOUT = 300.0
DEFAULT_AUTO_LOGIN_RETRY_SECONDS = 600.0
_METADATA_COLLECTION = "cyt-oauth-metadata"
_LISTENER_START_TIMEOUT = 10.0
_TOKEN_POLL_INTERVAL = 2.0

LOGIN_EXIT_OK = 0
LOGIN_EXIT_FAILED = 1
LOGIN_EXIT_BUSY = 3

LoginRequiredCallback = Callable[["AuthRequired"], None]
LoginCompleteCallback = Callable[[str], Awaitable[None]]


class OAuthLoginRequired(Exception):  # noqa: N818 - a state, not a fault
    """A backend needs an interactive sign-in that the gateway will not do in-process."""

    def __init__(self, server_key: str, url: str) -> None:
        super().__init__(
            f"MCP server '{server_key}' requires sign-in. Run: cyt-mcp auth login {server_key}",
        )
        self.server_key = server_key
        self.url = url


class OAuthTokensChanged(Exception):  # noqa: N818 - transient, retry succeeds
    """Another process stored newer tokens; the next request will use them."""


class OAuthCallbackListenerError(RuntimeError):
    """The local callback listener could not start or stopped before the redirect arrived."""


@dataclass(frozen=True)
class AuthRequired:
    server_key: str
    url: str
    since: float


class _ExpectedFlowErrorFilter(logging.Filter):
    """mcp logs every auth-flow exception with a traceback; ours are expected states."""

    def filter(self, record: logging.LogRecord) -> bool:
        exc = record.exc_info[1] if record.exc_info else None
        return not isinstance(exc, OAuthLoginRequired | OAuthTokensChanged)


logging.getLogger("mcp.client.auth.oauth2").addFilter(_ExpectedFlowErrorFilter())


def _env_flag(name: str, *, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return default
    return raw.strip().lower() not in {"0", "false", "no", "off"}


def oauth_enabled() -> bool:
    return _env_flag(OAUTH_ENABLED_ENV, default=True)


def auto_login_enabled() -> bool:
    return _env_flag(OAUTH_AUTO_LOGIN_ENV, default=True)


def oauth_state_dir() -> Path:
    """Directory for the token store, key fallback, locks and login log."""
    override = os.environ.get(OAUTH_DIR_ENV)
    if override and override.strip():
        return Path(override.strip()).expanduser()
    from cyt_mcp.config import DEFAULT_MCP_DIR

    return DEFAULT_MCP_DIR.expanduser() / "oauth"


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    if os.name != "nt":
        with contextlib.suppress(OSError):
            path.chmod(0o700)


def stable_callback_port(url: str) -> int:
    """Port derived from the server URL so the registered redirect URI survives restarts."""
    digest = hashlib.sha256(url.rstrip("/").encode("utf-8")).digest()
    return CALLBACK_PORT_BASE + int.from_bytes(digest[:4], "big") % CALLBACK_PORT_SPAN


def _port_is_free(port: int, host: str = CALLBACK_HOST) -> bool:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        try:
            probe.bind((host, port))
        except OSError:
            return False
    return True


def _free_port(host: str = CALLBACK_HOST) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


def browser_available() -> bool:
    """False when opening a GUI browser cannot work or would grab the terminal."""
    if _env_flag(OAUTH_NO_BROWSER_ENV, default=False):
        return False
    if os.environ.get("SSH_CONNECTION") or os.environ.get("SSH_TTY"):
        return False
    if sys.platform.startswith("linux"):
        return bool(os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))
    return True


def is_safe_authorization_url(url: str) -> bool:
    """Only http(s) URLs may be handed to the OS opener (os.startfile runs anything)."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return parts.scheme in {"http", "https"} and bool(parts.netloc)


# --------------------------------------------------------------------------------------
# Token store
# --------------------------------------------------------------------------------------

_key_lock = threading.Lock()
_key_cache: dict[str, bytes] = {}
_store_cache: dict[str, AsyncKeyValue] = {}


def _keyring_get_or_create() -> bytes | None:
    if not _env_flag(OAUTH_KEYRING_ENV, default=True) or os.environ.get("CYT_SKIP_KEYRING") == "1":
        return None
    try:
        import keyring
        from cryptography.fernet import Fernet

        backend = keyring.get_keyring()
        if backend.__class__.__module__ == "keyring.backends.fail":
            return None
        existing = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        if existing:
            return existing.encode("ascii")
        keyring.set_password(KEYRING_SERVICE, KEYRING_ACCOUNT, Fernet.generate_key().decode())
        # Re-read: a concurrent gateway may have won the race; both must use one key.
        stored = keyring.get_password(KEYRING_SERVICE, KEYRING_ACCOUNT)
        return stored.encode("ascii") if stored else None
    except Exception as exc:
        logger.warning("cyt-mcp oauth: OS keyring unavailable (%s); using a key file", exc)
        return None


def _key_file_get_or_create(directory: Path) -> bytes:
    from cryptography.fernet import Fernet

    key_path = directory / "oauth.key"
    try:
        fd = os.open(key_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return key_path.read_bytes().strip()
    with os.fdopen(fd, "wb") as handle:
        key = Fernet.generate_key()
        handle.write(key)
    return key


def _encryption_key(directory: Path) -> bytes:
    cache_key = str(directory)
    with _key_lock:
        cached = _key_cache.get(cache_key)
        if cached is not None:
            return cached
        _ensure_private_dir(directory)
        key_path = directory / "oauth.key"
        # An existing key file wins so a store never ends up split across two keys.
        key = key_path.read_bytes().strip() if key_path.is_file() else _keyring_get_or_create()
        if not key:
            key = _key_file_get_or_create(directory)
        _key_cache[cache_key] = key
        return key


def build_token_store(directory: Path | None = None) -> AsyncKeyValue:
    """Encrypted, disk-backed store shared by all gateway processes of this user."""
    from cryptography.fernet import Fernet
    from key_value.aio.stores.filetree import (
        FileTreeStore,
        FileTreeV1CollectionSanitizationStrategy,
        FileTreeV1KeySanitizationStrategy,
    )
    from key_value.aio.wrappers.encryption import FernetEncryptionWrapper
    from key_value.aio.wrappers.retry import RetryWrapper

    root = directory or oauth_state_dir()
    cache_key = str(root)
    cached = _store_cache.get(cache_key)
    if cached is not None:
        return cached
    key = _encryption_key(root)
    data_dir = root / "store"
    _ensure_private_dir(data_dir)
    files = FileTreeStore(
        data_directory=data_dir,
        key_sanitization_strategy=FileTreeV1KeySanitizationStrategy(data_dir),
        collection_sanitization_strategy=FileTreeV1CollectionSanitizationStrategy(data_dir),
    )
    # Windows: os.replace fails with PermissionError while another gateway reads the file.
    retrying = RetryWrapper(
        key_value=files,
        max_retries=6,
        initial_delay=0.05,
        max_delay=1.0,
        retry_on=(PermissionError,),
    )
    store: AsyncKeyValue = FernetEncryptionWrapper(
        key_value=retrying,
        fernet=Fernet(key),
        raise_on_decryption_error=False,
    )
    _store_cache[cache_key] = store
    return store


def reset_caches_for_tests() -> None:
    with _key_lock:
        _key_cache.clear()
    _store_cache.clear()
    with _registry_lock:
        _auth_required.clear()
        _login_attempted.clear()
        _login_complete_callbacks.clear()
        _watchers.clear()


# --------------------------------------------------------------------------------------
# Auth-required registry (gateway side)
# --------------------------------------------------------------------------------------

_registry_lock = threading.Lock()
_auth_required: dict[str, AuthRequired] = {}
_login_attempted: set[str] = set()
_login_complete_callbacks: list[LoginCompleteCallback] = []
_watchers: dict[str, asyncio.Task[None]] = {}


def auth_required_servers() -> list[str]:
    with _registry_lock:
        return sorted(_auth_required)


def auth_required_entry(server_key: str) -> AuthRequired | None:
    with _registry_lock:
        return _auth_required.get(server_key)


def _note_login_required(server_key: str, url: str) -> AuthRequired:
    with _registry_lock:
        entry = _auth_required.get(server_key)
        if entry is None:
            entry = AuthRequired(server_key=server_key, url=url, since=time.time())
            _auth_required[server_key] = entry
            logger.warning(
                "cyt-mcp: MCP server '%s' requires sign-in (%s). Run: cyt-mcp auth login %s",
                server_key,
                url,
                server_key,
            )
        return entry


def _clear_login_required(server_key: str) -> None:
    with _registry_lock:
        _auth_required.pop(server_key, None)
        _login_attempted.discard(server_key)


def register_login_complete_callback(callback: LoginCompleteCallback) -> None:
    """Called (in the gateway loop) after tokens for a server appear in the shared store."""
    with _registry_lock:
        _login_complete_callbacks.append(callback)


def unregister_login_complete_callback(callback: LoginCompleteCallback) -> None:
    with _registry_lock, contextlib.suppress(ValueError):
        _login_complete_callbacks.remove(callback)


# --------------------------------------------------------------------------------------
# OAuth provider
# --------------------------------------------------------------------------------------


class CytOAuth(OAuth):
    """fastmcp OAuth client with a shared persistent store and a non-blocking gateway mode."""

    def __init__(
        self,
        mcp_url: str | None = None,
        *,
        server_key: str,
        interactive: bool = False,
        token_storage: AsyncKeyValue | None = None,
        callback_port: int | None = None,
        callback_timeout: float = DEFAULT_CALLBACK_TIMEOUT,
        scopes: str | list[str] | None = None,
        client_id: str | None = None,
        client_secret: str | None = None,
        on_login_required: LoginRequiredCallback | None = None,
        announce: Callable[[str], None] | None = None,
    ) -> None:
        self.server_key = server_key
        self.interactive = interactive
        self._on_login_required = on_login_required
        self._announce = announce or _announce_stderr
        self._kv: AsyncKeyValue = token_storage or build_token_store()
        self._loaded_access_token: str | None = None
        self._pending_authorization_url: str | None = None
        self._metadata_persisted = False
        super().__init__(
            mcp_url,
            scopes=scopes,
            client_name=CLIENT_NAME,
            token_storage=self._kv,
            callback_port=callback_port,
            callback_host=CALLBACK_HOST,
            callback_timeout=callback_timeout,
            client_id=client_id,
            client_secret=client_secret,
        )

    # -- storage -----------------------------------------------------------------------

    def _metadata_key(self) -> str:
        return f"{self.mcp_url}/oauth_metadata"

    def _redirect_uri(self) -> str:
        return f"http://{CALLBACK_HOST}:{self.redirect_port}/callback"

    async def _initialize(self) -> None:
        await super()._initialize()
        client_info = self.context.client_info
        if (
            client_info is not None
            and self._static_client_info is None
            and client_info.redirect_uris is not None
            and self._redirect_uri() not in {str(uri) for uri in client_info.redirect_uris}
        ):
            # Registered for another callback port: strict servers reject it, so re-register.
            logger.info("cyt-mcp oauth: redirect URI changed for %s; re-registering", self.mcp_url)
            self.context.client_info = None
        if self.context.oauth_metadata is None:
            await self._load_metadata()
        tokens = self.context.current_tokens
        self._loaded_access_token = tokens.access_token if tokens else None

    async def _load_metadata(self) -> None:
        from mcp.shared.auth import OAuthMetadata

        try:
            raw = await self._kv.get(key=self._metadata_key(), collection=_METADATA_COLLECTION)
            if raw:
                self.context.oauth_metadata = OAuthMetadata.model_validate(dict(raw))
                self._metadata_persisted = True
        except Exception as exc:
            logger.debug("cyt-mcp oauth: stored metadata unusable for %s: %s", self.mcp_url, exc)

    async def _persist_metadata(self) -> None:
        metadata = self.context.oauth_metadata
        if metadata is None or self._metadata_persisted:
            return
        try:
            await self._kv.put(
                key=self._metadata_key(),
                value=metadata.model_dump(mode="json", exclude_none=True),
                collection=_METADATA_COLLECTION,
            )
            self._metadata_persisted = True
        except Exception as exc:
            logger.debug("cyt-mcp oauth: could not persist metadata for %s: %s", self.mcp_url, exc)

    async def has_stored_tokens(self) -> bool:
        return await self.token_storage_adapter.get_tokens() is not None

    async def stored_token_expiry(self) -> float | None:
        return await self.token_storage_adapter.get_token_expiry()

    async def logout(self) -> None:
        await self.token_storage_adapter.clear()
        with contextlib.suppress(Exception):
            await self._kv.delete(key=self._metadata_key(), collection=_METADATA_COLLECTION)
        self._initialized = False

    # -- flow --------------------------------------------------------------------------

    async def async_auth_flow(
        self,
        request: httpx2.Request,
    ) -> AsyncGenerator[httpx2.Request, httpx2.Response]:
        if not self.interactive and self._bound and not self.context.is_token_valid():
            # Another process may have signed in or rotated the refresh token.
            self._initialized = False
        async with aclosing(super().async_auth_flow(request)) as flow:
            response: httpx2.Response | None = None
            while True:
                try:
                    # Prime with anext() (== asend(None)); afterwards send each response back.
                    outgoing = await (anext(flow) if response is None else flow.asend(response))
                except StopAsyncIteration:
                    break
                response = yield outgoing
        if response is not None and response.status_code not in (401, 403):
            _clear_login_required(self.server_key)
        await self._persist_metadata()

    async def redirect_handler(self, authorization_url: str) -> None:
        if not is_safe_authorization_url(authorization_url):
            raise RuntimeError(
                f"Refusing non-http(s) authorization URL from MCP server '{self.server_key}'",
            )
        if not self.interactive:
            stored = await self.token_storage_adapter.get_tokens()
            if stored is not None and stored.access_token != self._loaded_access_token:
                self._initialized = False
                raise OAuthTokensChanged(
                    f"Tokens for MCP server '{self.server_key}' were updated; retry.",
                )
            entry = _note_login_required(self.server_key, self.mcp_url)
            if self._on_login_required is not None:
                try:
                    self._on_login_required(entry)
                except Exception as exc:
                    logger.warning("cyt-mcp oauth: login trigger failed: %s", exc)
            raise OAuthLoginRequired(self.server_key, self.mcp_url)

        # Same pre-flight as fastmcp: a 400 means the stored client registration is stale.
        from fastmcp.client.auth.oauth import ClientNotFoundError

        async with self.httpx_client_factory() as client:
            response = await client.get(authorization_url, follow_redirects=False)
        if response.status_code == 400:
            raise ClientNotFoundError("OAuth client not found - cached credentials may be stale")
        if response.status_code not in (200, 302, 303, 307, 308):
            raise RuntimeError(f"Unexpected authorization response: {response.status_code}")
        # The browser is opened from callback_handler, once the listener is accepting.
        self._pending_authorization_url = authorization_url

    async def callback_handler(self) -> AuthorizationCodeResult:
        if not self.interactive:
            raise OAuthLoginRequired(self.server_key, self.mcp_url)
        result = OAuthCallbackResult()
        result_ready = anyio.Event()
        listener_error: list[BaseException] = []
        server = create_oauth_callback_server(
            port=self.redirect_port,
            host=CALLBACK_HOST,
            server_url=self.mcp_url,
            result_container=result,
            result_ready=result_ready,
        )

        async def _serve() -> None:
            try:
                await server.serve()
            except SystemExit as exc:  # uvicorn exits the process when the bind fails
                listener_error.append(
                    OAuthCallbackListenerError(
                        f"Could not listen on {CALLBACK_HOST}:{self.redirect_port} (exit {exc.code})",
                    ),
                )
            else:
                if not result_ready.is_set():
                    listener_error.append(
                        OAuthCallbackListenerError("Sign-in was interrupted before it completed"),
                    )
            finally:
                result_ready.set()

        # Outcomes are carried out of the task group: anyio wraps anything raised inside it
        # in an ExceptionGroup, which callers (and httpx) do not expect.
        failure: BaseException | None = None
        async with anyio.create_task_group() as tg:
            tg.start_soon(_serve)
            try:
                await self._await_redirect(server, result_ready, listener_error)
            except TimeoutError:
                failure = TimeoutError(
                    f"Sign-in to '{self.server_key}' timed out after "
                    f"{self._callback_timeout:g} seconds",
                )
            except Exception as exc:
                failure = exc
            finally:
                server.should_exit = True
                with anyio.CancelScope(shield=True):
                    await anyio.sleep(0.1)
                tg.cancel_scope.cancel()
        failure = failure or (listener_error[0] if listener_error else None) or result.error
        if failure is not None:
            raise failure
        if result.code is None:
            raise OAuthCallbackListenerError("Callback did not carry an authorization code")
        return AuthorizationCodeResult(code=result.code, state=result.state, iss=result.iss)

    async def _await_redirect(
        self,
        server: UvicornServer,
        result_ready: anyio.Event,
        listener_error: list[BaseException],
    ) -> None:
        """Wait until the listener accepts, then open the browser and wait for the redirect."""
        deadline = time.monotonic() + _LISTENER_START_TIMEOUT
        while not server.started and not result_ready.is_set():
            if time.monotonic() > deadline:
                raise OAuthCallbackListenerError("Callback listener did not start in time")
            await anyio.sleep(0.02)
        if not listener_error:
            await self._open_authorization_url()
        with anyio.fail_after(self._callback_timeout):
            await result_ready.wait()

    async def _open_authorization_url(self) -> None:
        url = self._pending_authorization_url
        if not url:
            return
        self._announce(f"Sign in to MCP server '{self.server_key}' by opening:\n  {url}")
        if not browser_available():
            self._announce("No desktop browser detected; open the URL above on this machine.")
            return
        try:
            opened = await anyio.to_thread.run_sync(webbrowser.open, url)
        except Exception as exc:
            opened = False
            logger.debug("cyt-mcp oauth: webbrowser.open failed: %s", exc)
        if not opened:
            self._announce("Could not start a browser; open the URL above manually.")


def _announce_stderr(message: str) -> None:
    print(message, file=sys.stderr, flush=True)


# --------------------------------------------------------------------------------------
# Spec handling
# --------------------------------------------------------------------------------------

OAUTH_OPTIONS_KEY = "cyt_oauth"


def _has_authorization_header(spec: dict[str, Any]) -> bool:
    headers = spec.get("headers")
    if not isinstance(headers, dict):
        return False
    return any(str(name).lower() == "authorization" for name in headers)


def spec_wants_oauth(spec: dict[str, Any]) -> bool:
    """True for a remote spec that has no static credential (or asks for OAuth explicitly)."""
    url = spec.get("url")
    if not isinstance(url, str) or not url.strip():
        return False
    options = spec.get(OAUTH_OPTIONS_KEY)
    if options is False:
        return False
    auth = spec.get("auth")
    if auth == "oauth" or isinstance(options, dict):
        return True
    if auth is not None:
        return False
    return not _has_authorization_header(spec)


def build_oauth_for_spec(
    server_key: str,
    spec: dict[str, Any],
    *,
    interactive: bool = False,
    on_login_required: LoginRequiredCallback | None = None,
    callback_timeout: float = DEFAULT_CALLBACK_TIMEOUT,
    token_storage: AsyncKeyValue | None = None,
) -> CytOAuth:
    url = str(spec["url"]).strip()
    raw_options = spec.get(OAUTH_OPTIONS_KEY)
    options: dict[str, Any] = dict(raw_options) if isinstance(raw_options, dict) else {}
    port = options.get("callback_port")
    callback_port = port if isinstance(port, int) and 0 < port < 65536 else None
    if callback_port is None:
        callback_port = stable_callback_port(url)
        if interactive and not _port_is_free(callback_port):
            callback_port = _free_port()
    scopes = options.get("scopes")
    client_id = options.get("client_id")
    client_secret = options.get("client_secret")
    return CytOAuth(
        url,
        server_key=server_key,
        interactive=interactive,
        token_storage=token_storage,
        callback_port=callback_port,
        callback_timeout=callback_timeout,
        scopes=scopes if isinstance(scopes, str | list) else None,
        client_id=client_id if isinstance(client_id, str) and client_id else None,
        client_secret=client_secret if isinstance(client_secret, str) and client_secret else None,
        on_login_required=on_login_required,
    )


def spec_for_fastmcp(spec: dict[str, Any], auth: httpx2.Auth | None = None) -> dict[str, Any]:
    """Copy *spec* without cyt-only keys, optionally replacing ``auth``."""
    cleaned = {key: value for key, value in spec.items() if key != OAUTH_OPTIONS_KEY}
    if auth is not None:
        cleaned["auth"] = auth
    return cleaned


# --------------------------------------------------------------------------------------
# Login process: lock, throttle, spawn
# --------------------------------------------------------------------------------------


def _server_token(server_key: str, url: str) -> str:
    digest = hashlib.sha256(f"{server_key}\n{url.rstrip('/')}".encode()).hexdigest()[:16]
    safe = "".join(ch if ch.isalnum() or ch in "-_" else "_" for ch in server_key)[:40]
    return f"{safe}-{digest}"


def _locks_dir() -> Path:
    path = oauth_state_dir() / "locks"
    _ensure_private_dir(path)
    return path


@contextlib.contextmanager
def login_lock(server_key: str, url: str) -> Generator[bool]:
    """Cross-process lock for one server's sign-in; yields False when another holds it."""
    from cyt.platform.filelock import release_exclusive_file_lock, try_exclusive_file_lock

    path = _locks_dir() / f"{_server_token(server_key, url)}.lock"
    fd = os.open(path, os.O_RDWR | os.O_CREAT, 0o600)
    acquired = False
    try:
        os.lseek(fd, 0, os.SEEK_SET)  # msvcrt locks at the current position
        acquired = try_exclusive_file_lock(fd)
        yield acquired
    finally:
        if acquired:
            with contextlib.suppress(OSError):
                os.lseek(fd, 0, os.SEEK_SET)
                release_exclusive_file_lock(fd)
        os.close(fd)


def _attempt_path(server_key: str, url: str) -> Path:
    return _locks_dir() / f"{_server_token(server_key, url)}.attempt"


def _retry_seconds() -> float:
    raw = os.environ.get(OAUTH_RETRY_SECONDS_ENV)
    try:
        return max(0.0, float(raw)) if raw else DEFAULT_AUTO_LOGIN_RETRY_SECONDS
    except ValueError:
        return DEFAULT_AUTO_LOGIN_RETRY_SECONDS


def recently_attempted(server_key: str, url: str) -> bool:
    try:
        age = time.time() - _attempt_path(server_key, url).stat().st_mtime
    except OSError:
        return False
    return 0 <= age < _retry_seconds()


def mark_attempt(server_key: str, url: str) -> None:
    path = _attempt_path(server_key, url)
    with contextlib.suppress(OSError):
        path.write_text(str(int(time.time())), encoding="utf-8")


def login_command(
    server_key: str,
    *,
    agent: str,
    config_path: Path | None,
    workspace: Path | None,
) -> list[str]:
    argv = [sys.executable, "-m", "cyt_mcp.cli"]
    if workspace is not None:
        argv += ["--workspace", str(workspace)]
    # --agent/--config go after the subcommand: its own defaults would override earlier ones.
    argv += ["auth", "login", server_key, "--auto", "--agent", agent]
    if config_path is not None:
        argv += ["--config", str(config_path)]
    return argv


def spawn_login_process(argv: list[str]) -> subprocess.Popen[bytes] | None:
    """Start the sign-in child detached from the gateway's stdio (the JSON-RPC stream)."""
    state_dir = oauth_state_dir()
    _ensure_private_dir(state_dir)
    # Windows: no console, own process group. POSIX: new session (creationflags must be 0).
    is_windows = os.name == "nt"
    creationflags = (
        getattr(subprocess, "CREATE_NO_WINDOW", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        if is_windows
        else 0
    )
    try:
        with open(state_dir / "login.log", "ab") as log:
            return subprocess.Popen(
                argv,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=log,
                close_fds=True,
                creationflags=creationflags,
                start_new_session=not is_windows,
            )
    except OSError as exc:
        logger.warning("cyt-mcp oauth: could not start sign-in helper: %s", exc)
        return None


@dataclass(frozen=True)
class AutoLoginContext:
    """What the gateway needs to start ``cyt-mcp auth login`` for one of its backends."""

    agent: str
    config_path: Path | None = None
    workspace: Path | None = None
    allowed_servers: frozenset[str] | None = None  # None: every server may auto-open a browser

    def trigger(self, entry: AuthRequired) -> None:
        """Called from the auth flow (gateway event loop) when a backend needs sign-in."""
        server_key = entry.server_key
        _start_token_watcher(entry)
        if not auto_login_enabled():
            return
        if self.allowed_servers is not None and server_key not in self.allowed_servers:
            logger.warning(
                "cyt-mcp: '%s' comes from workspace config; not opening a browser "
                "automatically. Run: cyt-mcp auth login %s",
                server_key,
                server_key,
            )
            return
        with _registry_lock:
            if server_key in _login_attempted:
                return
            _login_attempted.add(server_key)
        if recently_attempted(server_key, entry.url):
            return
        argv = login_command(
            server_key,
            agent=self.agent,
            config_path=self.config_path,
            workspace=self.workspace,
        )
        if spawn_login_process(argv) is not None:
            logger.warning("cyt-mcp: opening a browser to sign in to '%s'", server_key)


def _start_token_watcher(entry: AuthRequired) -> None:
    """Poll the shared store; when tokens for *entry* appear, run the completion callbacks."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    with _registry_lock:
        existing = _watchers.get(entry.server_key)
        if existing is not None and not existing.done():
            return
        if not _login_complete_callbacks:
            return
        task = loop.create_task(
            _watch_for_tokens(entry),
            name=f"cyt-mcp-oauth-watch-{entry.server_key}",
        )
        _watchers[entry.server_key] = task


async def _watch_for_tokens(entry: AuthRequired) -> None:
    from fastmcp.client.auth.oauth import TokenStorageAdapter

    adapter = TokenStorageAdapter(async_key_value=build_token_store(), server_url=entry.url)
    try:
        baseline = await adapter.get_tokens()
    except Exception:
        baseline = None
    baseline_access = baseline.access_token if baseline else None
    deadline = time.monotonic() + DEFAULT_CALLBACK_TIMEOUT + 60.0
    while time.monotonic() < deadline:
        await asyncio.sleep(_TOKEN_POLL_INTERVAL)
        try:
            tokens = await adapter.get_tokens()
        except Exception:
            continue
        if tokens is not None and tokens.access_token != baseline_access:
            _clear_login_required(entry.server_key)
            with _registry_lock:
                callbacks = list(_login_complete_callbacks)
            for callback in callbacks:
                try:
                    await callback(entry.server_key)
                except Exception as exc:
                    logger.warning("cyt-mcp oauth: post-login refresh failed: %s", exc)
            return


# --------------------------------------------------------------------------------------
# ``cyt-mcp auth`` commands
# --------------------------------------------------------------------------------------


def remote_specs(mcp_servers: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {
        str(name): spec
        for name, spec in mcp_servers.items()
        if isinstance(spec, dict) and isinstance(spec.get("url"), str) and spec["url"].strip()
    }


async def run_login(
    server_key: str,
    spec: dict[str, Any],
    *,
    auto: bool = False,
    timeout_seconds: float = DEFAULT_CALLBACK_TIMEOUT,
) -> int:
    """Interactive sign-in for one backend. Returns a process exit code."""
    from fastmcp import Client
    from fastmcp.mcp_config import RemoteMCPServer

    url = str(spec["url"]).strip()
    with login_lock(server_key, url) as acquired:
        if not acquired:
            _announce_stderr(f"A sign-in for '{server_key}' is already in progress.")
            return LOGIN_EXIT_BUSY
        if auto:
            mark_attempt(server_key, url)
        oauth = build_oauth_for_spec(
            server_key,
            spec,
            interactive=True,
            callback_timeout=timeout_seconds,
        )
        transport = RemoteMCPServer(**spec_for_fastmcp(spec, oauth)).to_transport()
        try:
            async with Client(transport) as client:
                tools = await client.list_tools()
        except Exception as exc:
            _announce_stderr(f"Sign-in to '{server_key}' failed: {exc}")
            return LOGIN_EXIT_FAILED
        if await oauth.has_stored_tokens():
            _announce_stderr(f"Signed in to '{server_key}' ({len(tools)} tools).")
        else:
            _announce_stderr(f"'{server_key}' did not ask for sign-in ({len(tools)} tools).")
        return LOGIN_EXIT_OK


async def run_status(mcp_servers: dict[str, Any]) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for name, spec in sorted(remote_specs(mcp_servers).items()):
        row: dict[str, Any] = {"server": name, "url": spec["url"], "oauth": spec_wants_oauth(spec)}
        if row["oauth"]:
            oauth = build_oauth_for_spec(name, spec)
            row["signed_in"] = await oauth.has_stored_tokens()
            row["expires_at"] = await oauth.stored_token_expiry()
        rows.append(row)
    return rows


async def run_logout(server_key: str, spec: dict[str, Any]) -> None:
    await build_oauth_for_spec(server_key, spec).logout()
