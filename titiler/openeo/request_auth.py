"""Per-request access token, and the per-user asset environment hook.

The token of an authenticated request is kept in a ``ContextVar``. It is set by
an async dependency of the endpoint (``factory.py``), because a sync FastAPI
dependency runs in a threadpool copy of the context and its changes are lost.

Starlette's ``run_in_threadpool``, ``run_cancellable`` and ``RasterStack``
(``submit_in_context``) copy the context to their threads. rio_tiler's own
thread pools (``create_tasks`` with ``threads > 1``, ``multi_arrays``) do not:
``SimpleSTACReader`` therefore reads the token once, when it is built, and a
call that hands work to such a pool wraps it with ``bind_request_token``.
"""

import hashlib
import importlib
from contextvars import ContextVar
from functools import wraps
from typing import Any, Callable, Dict, Optional, TypeVar

from rasterio.session import Session

from .auth import AuthToken

#: `hook(href, token) -> dict` of GDAL options for one read (`rasterio.Env`
#: keyword arguments). AWS credentials among them are moved to a session.
AssetEnvHook = Callable[[str, Optional[str]], Dict[str, Any]]

#: Credentials `rasterio.Env` refuses as options (`EnvError`).
_AWS_CREDENTIALS = ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN")

T = TypeVar("T")

_request_token: ContextVar[Optional[str]] = ContextVar(
    "titiler_openeo_request_token", default=None
)

_asset_env_hook: Optional[AssetEnvHook] = None


def set_request_token(authorization: Optional[str]) -> None:
    """Store the access token of an already validated `Authorization` header.

    openEO clients send `Bearer <method>/<provider>/<token>`; only `<token>` is
    kept.
    """
    _request_token.set(
        AuthToken.from_token(authorization).token if authorization else None
    )


def get_request_token() -> Optional[str]:
    """Return the access token of the current request, or ``None``."""
    return _request_token.get()


def token_cache_key(token: str) -> str:
    """Return a cache key for ``token``: its sha256, never the token itself."""
    return hashlib.sha256(token.encode()).hexdigest()


def bind_request_token(fn: Callable[..., T]) -> Callable[..., T]:
    """Return ``fn`` bound to the token of the current request.

    For work handed to a thread pool that does not copy the context. The
    token is set per call, not with ``Context.run``: one ``Context`` cannot be
    entered by several threads at once.
    """
    token = get_request_token()

    @wraps(fn)
    def wrapper(*args: Any, **kwargs: Any) -> T:
        reset = _request_token.set(token)
        try:
            return fn(*args, **kwargs)
        finally:
            _request_token.reset(reset)

    return wrapper


def load_asset_env_hook(path: Optional[str]) -> Optional[AssetEnvHook]:
    """Import the hook named by ``module:function``; ``None`` for no hook."""
    if not path:
        return None
    module_name, _, func_name = path.partition(":")
    hook = getattr(importlib.import_module(module_name), func_name, None)
    if not callable(hook):
        raise ValueError(f"Asset env hook {path!r} is not a callable")
    return hook


def set_asset_env_hook(hook: Optional[AssetEnvHook]) -> None:
    """Install ``hook`` (``None`` removes it). Called once, at startup."""
    global _asset_env_hook
    _asset_env_hook = hook


def get_asset_env_hook() -> Optional[AssetEnvHook]:
    """Return the installed hook, or ``None``."""
    return _asset_env_hook


class _CredentialsSession(Session):
    """A rasterio session holding fixed credentials, without boto3.

    `rasterio.Env` refuses AWS credentials as options, and rasterio's
    `AWSSession` needs boto3, which the image does not ship. `Env` sets a
    session's credentials for the current thread only, so concurrent reads by
    different users do not see each other's keys.
    """

    def __init__(self, credentials: Dict[str, str]):
        self.credentials = credentials

    def get_credential_options(self) -> Dict[str, str]:
        return dict(self.credentials)


def asset_env(href: str, token: Optional[str]) -> Dict[str, Any]:
    """Return the hook's environment for reading ``href``; ``{}`` with no hook.

    Exceptions of the hook are not caught: a `fastapi.HTTPException` (e.g. a
    403 for a bucket the user may not read) reaches the client as it is.
    """
    if _asset_env_hook is None:
        return {}
    env = dict(_asset_env_hook(href, token) or {})
    credentials = {key: env.pop(key) for key in _AWS_CREDENTIALS if key in env}
    if credentials:
        env["session"] = _CredentialsSession(credentials)
    return env
