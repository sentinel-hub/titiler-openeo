"""Checks on the locations a caller makes this server open.

`load_url` and `load_stac` open a location the caller chose, and so do the
asset hrefs inside a STAC object fetched from it. GDAL, pystac and urllib open
far more than web URLs: local paths, `file://` and `/vsi*` hrefs, `s3://` with
the deployment's own credentials, and http(s) hosts that are only reachable
from inside the deployment, such as a cloud metadata endpoint. Only http(s)
URLs whose host resolves to public addresses alone may be opened for a caller.

Catalogues the operator configured (`load_collection`) are trusted and never
go through this module.
"""

import contextlib
import io
import ipaddress
import re
import socket
import threading
from contextvars import ContextVar
from typing import (
    IO,
    Any,
    Callable,
    ContextManager,
    Iterator,
    List,
    Optional,
    Sequence,
    Tuple,
    Union,
)
from urllib.parse import urlsplit

import rasterio
import requests
from rasterio.errors import RasterioIOError
from rasterio.io import DatasetReader
from requests import PreparedRequest, Response
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import ConnectTimeoutError
from urllib3.util.retry import Retry

from .errors import ProcessParameterInvalid
from .settings import PySTACSettings
from .signing import ITEM_SIGNER_KEY, HrefSigner, stamp_signer_key

__all__ = [
    "CALLER_DRIVER",
    "CheckedAdapter",
    "CheckedFetcher",
    "ITEM_CALLER_SUPPLIED",
    "PermanentReadError",
    "TooLarge",
    "caller_deadline",
    "check_url",
    "checked_signer",
    "is_caller_supplied",
    "open_caller_raster",
    "stamp_caller_supplied",
]

_settings = PySTACSettings()

#: The STAC property that marks an item whose hrefs the caller supplied, so
#: the reader checks every href it opens for it (see `checked_signer`). Set
#: like `signing.ITEM_SIGNER_KEY`, and for the same reason: the readers run on
#: worker threads that only the item reaches.
ITEM_CALLER_SUPPLIED = "titiler:caller_supplied"

#: The one GDAL driver a caller-supplied raster may be opened with. Others make
#: GDAL open more locations, unchecked: a VRT names source files and URLs.
CALLER_DRIVER = "GTiff"

_IPAddress = Union[ipaddress.IPv4Address, ipaddress.IPv6Address]

_NAT64 = ipaddress.ip_network("64:ff9b::/96")
_IPV4_COMPATIBLE = ipaddress.ip_network("::/96")


def _embedded_ipv4(ip: ipaddress.IPv6Address) -> Optional[ipaddress.IPv4Address]:
    """The IPv4 address that ``ip`` routes to, for the forms that carry one."""
    if ip.ipv4_mapped is not None:
        return ip.ipv4_mapped
    if ip.sixtofour is not None:
        return ip.sixtofour
    if ip in _NAT64 or ip in _IPV4_COMPATIBLE:
        return ipaddress.IPv4Address(ip.packed[12:])
    return None


def _is_public(address: str) -> bool:
    """Whether ``address`` (as `getaddrinfo` returns it) is publicly routable."""
    ip: _IPAddress = ipaddress.ip_address(address.split("%", 1)[0])
    if isinstance(ip, ipaddress.IPv6Address):
        ip = _embedded_ipv4(ip) or ip
    # `is_global` alone lets multicast, and on IPv6 site-local, through.
    return ip.is_global and not (
        ip.is_multicast
        or ip.is_reserved
        or ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_unspecified
        or getattr(ip, "is_site_local", False)
    )


def _addresses(host: str, port: Optional[int]) -> List[str]:
    """Every address ``host`` resolves to."""
    return [
        str(info[4][0])
        for info in socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
    ]


def _is_unambiguous(host: str) -> bool:
    """False for a host that libcurl may read as an IPv4 address libc does not.

    A host whose last label is a number is an IPv4 address to libcurl, which
    reads ``0177.0.0.1`` as octal (127.0.0.1) and ``127.1`` as 127.0.0.1; some
    libcs resolve the same names differently. Only plain dotted decimal means
    the same to both.
    """
    if ":" in host:  # an IPv6 literal
        return True
    last = host.rstrip(".").rsplit(".", 1)[-1]
    if not (last.isdigit() or last.startswith("0x")):
        return True
    try:
        ipaddress.IPv4Address(host)
    except ValueError:
        return False
    return True


def _host_and_port(url: Any) -> Optional[Tuple[str, Optional[int]]]:
    """The host and port of ``url``, an http(s) URL with an unambiguous host."""
    if not isinstance(url, str) or any(
        c.isspace() or not c.isprintable() or c == "\\" for c in url
    ):
        return None
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return None
    if not _is_unambiguous(parts.hostname):
        return None
    return parts.hostname, port


def _public_addresses(host: str, port: Optional[int]) -> List[str]:
    """What ``host`` resolves to, from one lookup; empty unless all are public."""
    try:
        addresses = _addresses(host, port)
        if addresses and all(_is_public(a) for a in addresses):
            return addresses
    except (OSError, UnicodeError, ValueError):
        pass
    return []


def _is_allowed(url: Any) -> bool:
    target = _host_and_port(url)
    return target is not None and bool(_public_addresses(*target))


def _refusal(url: Any) -> ProcessParameterInvalid:
    return ProcessParameterInvalid(
        f"Cannot open {url!r}: only http and https URLs to public hosts are allowed."
    )


def check_url(url: Any) -> None:
    """Raise `ProcessParameterInvalid` unless ``url`` may be opened for a caller.

    Allowed: an http or https URL whose host resolves only to public addresses
    (not loopback, private, link-local, CGNAT, unique-local, multicast,
    reserved or unspecified, nor an IPv6 form of one of those IPv4 addresses).
    """
    if not _is_allowed(url):
        raise _refusal(url)


def stamp_caller_supplied(item: Any, signer_key: Optional[str] = None) -> Any:
    """Mark ``item``, a ``pystac.Item`` or a STAC dict, as caller-supplied, and
    stamp it with the deployment's ``signer_key`` (`stamp_signer_key`).

    The caller's own `ITEM_SIGNER_KEY` is removed first: it would pick which of
    the deployment's credentials the reader signs the caller's hrefs with.
    """
    properties = (
        item.setdefault("properties", {}) if isinstance(item, dict) else item.properties
    )
    properties.pop(ITEM_SIGNER_KEY, None)
    properties[ITEM_CALLER_SUPPLIED] = True
    return stamp_signer_key(item, signer_key)


def is_caller_supplied(item: Any) -> bool:
    """Whether ``item``, a ``pystac.Item`` or a STAC dict, is caller-supplied."""
    properties = (
        item.get("properties") if isinstance(item, dict) else item.properties
    ) or {}
    return bool(properties.get(ITEM_CALLER_SUPPLIED))


def checked_signer(item: Any, signer: Optional[HrefSigner]) -> Optional[HrefSigner]:
    """``signer``, checking each href first if ``item`` is caller-supplied.

    The reader applies its signer to every href it opens, so this is the one
    place that sees them all. The href is checked before it is signed, so a
    rejection never echoes a credential.
    """
    if not is_caller_supplied(item):
        return signer

    def check_then_sign(href: str) -> str:
        check_url(href)
        return signer(href) if signer is not None else href

    return check_then_sign


#: The addresses `CheckedAdapter.send` vetted for the request it is sending.
_VETTED: ContextVar[Sequence[str]] = ContextVar("urlguard_vetted", default=())


class _Refused(Exception):
    """A connection outside `CheckedAdapter.send`, so with no vetted address.

    Not an `OSError`, so urllib3 neither wraps nor retries it.
    """


class _OverLimit(ProcessParameterInvalid):
    """A caller's server answered too slowly, or too much."""


class TooLarge(_OverLimit):
    """A caller's server answered more bytes than the read allows."""


class _Deadline:
    """Shuts down the sockets of a request still running ``seconds`` after it
    started, which wakes a read blocked on a server that sends slowly."""

    def __init__(self, seconds: float) -> None:
        self.expired = False
        self._sockets: List[socket.socket] = []
        self._lock = threading.Lock()
        self._timer = threading.Timer(seconds, self._expire)
        self._timer.daemon = True
        self._timer.start()

    def _expire(self) -> None:
        with self._lock:
            self.expired = True
            for sock in self._sockets:
                _shut(sock)

    def watch(self, sock: Optional[socket.socket]) -> None:
        if sock is None:
            return
        with self._lock:
            self._sockets.append(sock)
            if self.expired:
                _shut(sock)

    def cancel(self) -> None:
        self._timer.cancel()


def _shut(sock: socket.socket) -> None:
    # `socket.socket.shutdown`, not the `SSLSocket` override, which drops the
    # TLS state a reading thread is using.
    with contextlib.suppress(OSError):
        socket.socket.shutdown(sock, socket.SHUT_RDWR)


#: The deadline of the caller request being sent.
_DEADLINE: ContextVar[Optional[_Deadline]] = ContextVar(
    "urlguard_deadline", default=None
)


@contextlib.contextmanager
def caller_deadline() -> Iterator[None]:
    """Give the requests in this block `caller_deadline` seconds in all.

    Raises `_OverLimit` when they run out of time. Inside another such block,
    the outer deadline applies.
    """
    if _DEADLINE.get() is not None:
        yield
        return
    seconds = _settings.caller_deadline
    deadline = _Deadline(seconds)
    token = _DEADLINE.set(deadline)
    error = _OverLimit(
        f"A caller-supplied URL did not answer within {seconds:g} seconds."
    )
    try:
        yield
    except Exception:
        if deadline.expired:
            raise error from None
        raise
    finally:
        deadline.cancel()
        _DEADLINE.reset(token)
    if deadline.expired:  # a read cut short may end without an error
        raise error


def _watch(sock: Optional[socket.socket]) -> None:
    deadline = _DEADLINE.get()
    if deadline is not None:
        deadline.watch(sock)


def _read_capped(response: Response, limit: Optional[int] = None) -> bytes:
    """The body of ``response``, refused past ``limit`` (`caller_max_bytes`)."""
    limit = _settings.caller_max_bytes if limit is None else limit
    chunks, size = [], 0
    # A response that is already read (`_content`) has no stream left.
    body = (
        response.iter_content(1 << 16)
        if response._content is False
        else [response._content or b""]
    )
    for chunk in body:
        size += len(chunk)
        if size > limit:
            response.close()
            raise TooLarge(
                f"An answer from a caller-supplied URL is larger than {limit} bytes."
            )
        chunks.append(chunk)
    return b"".join(chunks)


def _connect_vetted(
    conn: HTTPConnection, connect: Callable[[], socket.socket]
) -> socket.socket:
    """Connect ``conn`` to the addresses `CheckedAdapter.send` vetted.

    urllib3 connects to ``conn._dns_host`` and would resolve it a second time,
    and a DNS answer that changed since the check (rebinding) could then reach
    an internal address. It is swapped for a vetted address for the connect
    only: the Host header, TLS SNI and certificate check keep the host name.
    """
    host = conn._dns_host
    addresses = _VETTED.get()
    if not addresses:
        raise _Refused()
    try:
        ipaddress.ip_address(host)
        addresses = [host]  # A literal is its own, only, address.
    except ValueError:
        pass
    error: Optional[Exception] = None
    try:
        for address in addresses:
            conn._dns_host = address
            try:
                sock = connect()
                _watch(sock)
                return sock
            except ConnectTimeoutError as e:  # `NewConnectionError` too
                error = e
    finally:
        conn._dns_host = host
    raise error  # type: ignore[misc]


class _VettedHTTPConnection(HTTPConnection):
    def _new_conn(self) -> socket.socket:
        return _connect_vetted(self, super()._new_conn)

    def getresponse(self, *args: Any, **kwargs: Any) -> Any:
        _watch(self.sock)  # a connection reused from the pool
        return super().getresponse(*args, **kwargs)


class _VettedHTTPSConnection(HTTPSConnection):
    def _new_conn(self) -> socket.socket:
        return _connect_vetted(self, super()._new_conn)

    def getresponse(self, *args: Any, **kwargs: Any) -> Any:
        _watch(self.sock)
        return super().getresponse(*args, **kwargs)


class _VettedHTTPPool(HTTPConnectionPool):
    ConnectionCls = _VettedHTTPConnection


class _VettedHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _VettedHTTPSConnection


class CheckedAdapter(HTTPAdapter):
    """Sends a request only to a public http(s) URL, each redirect hop included.

    The host of each request is resolved once, and a new connection is made
    only to the addresses that lookup returned, after `check_url`'s checks.
    No proxy is used: a proxy would resolve the host itself. A request has
    `caller_deadline` seconds, and an answer read whole `caller_max_bytes`.
    """

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        """Make the pools open connections with `_connect_vetted`."""
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = {
            "http": _VettedHTTPPool,
            "https": _VettedHTTPSPool,
        }

    def send(  # type: ignore[override]
        self,
        request: PreparedRequest,
        stream: bool = False,
        timeout: Any = None,
        verify: Any = True,
        cert: Any = None,
        proxies: Any = None,
    ) -> Response:
        """Send ``request``, without a proxy, if `check_url` allows its URL."""
        target = _host_and_port(request.url)
        addresses = _public_addresses(*target) if target else []
        if not addresses:
            raise _refusal(request.url)
        token = _VETTED.set(addresses)
        try:
            with caller_deadline():
                response = super().send(
                    request, True, timeout, verify, cert, proxies={}
                )
                # requests reads a redirect's body whole, even when streaming.
                if not stream or response.is_redirect:
                    response._content = _read_capped(response)
                return response
        except _Refused:
            raise _refusal(request.url) from None
        finally:
            _VETTED.reset(token)


#: Errors that mean a request went, or redirected, to a location that is not a
#: public http(s) URL. requests raises a `ValueError` (`InvalidSchema`, for a
#: scheme it has no adapter for, `InvalidURL`, or a bare one) for a redirect
#: to a location that is not a valid http(s) URL.
_REFUSALS = (ProcessParameterInvalid, ValueError)


class _NoRanges(Exception):
    """The server does not answer HTTP range requests properly."""


_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+)")


class _RangeReader(io.RawIOBase):
    """``url`` as a seekable file, read with HTTP range requests.

    GDAL reads through `readinto`, where an exception can abort the process,
    so it records the error in ``errors`` and returns no bytes instead: GDAL
    then fails the read, and `open_caller_raster` reports the recorded error.
    """

    def __init__(
        self, session: requests.Session, url: str, errors: List[Exception]
    ) -> None:
        self._session, self._url, self._errors, self._pos = session, url, errors, 0
        with caller_deadline():
            response, self.size = self._get(0, 0)
            response.close()

    def _get(self, start: int, end: int) -> Tuple[Response, int]:
        """The response to a request for bytes ``start``-``end``, and the size."""
        response = self._session.get(
            self._url,
            headers={"Range": f"bytes={start}-{end}", "Accept-Encoding": "identity"},
            stream=True,
            timeout=_settings.caller_timeout,
        )
        try:
            response.raise_for_status()
            match = _CONTENT_RANGE.fullmatch(response.headers.get("Content-Range", ""))
            if response.status_code != 206 or not match or int(match[1]) != start:
                raise _NoRanges()
        except Exception:
            response.close()
            raise
        return response, int(match[3])

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        self._pos = (offset, self._pos + offset, self.size + offset)[whence]
        return self._pos

    def readinto(self, buffer: Any) -> int:
        end = min(self._pos + len(buffer), self.size)
        if end <= self._pos:
            return 0
        try:
            with caller_deadline():
                response, _ = self._get(self._pos, end - 1)
                with response:
                    data = response.raw.read(end - self._pos, decode_content=False)
        except Exception as e:
            self._errors.append(e)
            return 0
        buffer[: len(data)] = data
        self._pos += len(data)
        return len(data)


def _checked_session() -> requests.Session:
    session = requests.Session()
    # No proxy, `.netrc` credential or CA bundle from the environment.
    session.trust_env = False
    # Retries a failed connection or a dropped answer; not a TLS error or a
    # status, and never waits as long as a Retry-After header asks.
    retry = Retry(
        total=2, other=0, backoff_factor=0.5, respect_retry_after_header=False
    )
    adapter = CheckedAdapter(max_retries=retry)
    for prefix in ("http://", "https://"):
        session.mount(prefix, adapter)
    return session


class CheckedFetcher:
    """An ``AssetFetcher`` (`sar.fetcher`) for caller-supplied hrefs: an HTTP
    GET whose every request, each redirect hop included, passes `check_url`.

    Its errors do not name ``href``: it may carry a signer's credential.
    """

    def fetch(self, href: str, max_bytes: Optional[int] = None) -> bytes:
        """Return the bytes at ``href``: `TooLarge` past ``max_bytes``
        (`caller_max_bytes` if None)."""
        try:
            with caller_deadline():
                response = _checked_session().get(
                    href, stream=max_bytes is not None, timeout=_settings.caller_timeout
                )
                with response:
                    response.raise_for_status()
                    return _read_capped(response, max_bytes)
        except _OverLimit:
            raise
        except _REFUSALS:
            raise ProcessParameterInvalid(
                "Cannot fetch a caller-supplied file: it is, or redirects to, a "
                "location that is not a public http(s) URL."
            ) from None
        except requests.RequestException as e:
            raise OSError(
                f"Cannot fetch a caller-supplied file: {_failure(e)}."
            ) from None


def _failure(error: Exception) -> str:
    """What went wrong in a request, without its URL."""
    response = getattr(error, "response", None)
    if isinstance(error, requests.HTTPError) and response is not None:
        return f"HTTP {response.status_code}"
    return "the request failed"


class PermanentReadError(RasterioIOError):
    """A caller-supplied raster cannot be read, and trying again will not help:
    its server answered with an HTTP client error (4xx, but 408 and 429)."""


def _is_permanent(error: Exception) -> bool:
    response = getattr(error, "response", None)
    return (
        isinstance(error, requests.HTTPError)
        and response is not None
        and 400 <= response.status_code < 500
        and response.status_code not in (408, 429)
    )


def _recorded_error(errors: List[Exception]) -> Exception:
    """The error to report for ``errors``, recorded while reading a raster."""
    for error in errors:
        if isinstance(error, _OverLimit):
            return error
    if any(isinstance(e, _REFUSALS) for e in errors):
        return ProcessParameterInvalid(
            "Cannot read a caller-supplied raster: reading it needs a request to "
            "a location that is not a public http(s) URL."
        )
    if any(isinstance(e, _NoRanges) for e in errors):
        return ProcessParameterInvalid(
            "Cannot read a caller-supplied raster: its server does not answer "
            "HTTP range requests."
        )
    error_cls = PermanentReadError if _is_permanent(errors[0]) else RasterioIOError
    return error_cls(f"Cannot read a caller-supplied raster: {_failure(errors[0])}.")


@contextlib.contextmanager
def _reporting(dataset: DatasetReader, errors: List[Exception]) -> Iterator[Any]:
    """``dataset``, raising the recorded error when a read of it fails."""
    with dataset:
        try:
            yield dataset
        except RasterioIOError:
            if errors:
                raise _recorded_error(errors) from None
            raise


def open_caller_raster(href: str) -> ContextManager[DatasetReader]:
    """Open ``href``, a caller-supplied raster, as a GeoTIFF (`CALLER_DRIVER`).

    GDAL's own HTTP client follows redirects without `check_url` seeing them,
    so GDAL reads through an opener instead: it serves ``href`` alone (no
    sidecar files) over requests that `CheckedAdapter` checks, hop by hop.

    Returns a context manager for the dataset. An open, or a read inside it,
    that fails on a refused request or on a server without range requests
    raises `ProcessParameterInvalid`; on an HTTP or connection error,
    `RasterioIOError`. No message names ``href``: it may carry a signer's
    credential.
    """
    if urlsplit(href).scheme not in ("http", "https"):
        # Only a test that lets `check_url` allow any location gets here.
        if not _is_allowed(href):
            raise ProcessParameterInvalid(
                "Cannot open a caller-supplied raster: it is not an http(s) URL."
            )
        return rasterio.open(href, driver=CALLER_DRIVER)

    session = _checked_session()
    opened: List[str] = []
    errors: List[Exception] = []

    def opener(path: str, mode: str = "rb") -> IO[bytes]:
        if path != href:
            raise FileNotFoundError(path)
        try:
            file = io.BufferedReader(_RangeReader(session, href, errors), 1 << 18)
        except Exception as e:
            errors.append(e)
            raise
        opened.append(path)
        return file

    try:
        dataset = rasterio.open(href, driver=CALLER_DRIVER, opener=opener)
    except RasterioIOError:
        # GDAL reports a failed request, or a file it could read but not as a
        # GeoTIFF, as an unreadable file whose message names ``href``.
        if errors:
            raise _recorded_error(errors) from None
        if opened:
            raise ProcessParameterInvalid(
                f"Cannot open a caller-supplied raster: only {CALLER_DRIVER} "
                "(COG) rasters can be read."
            ) from None
        raise RasterioIOError("Cannot open a caller-supplied raster.") from None
    return _reporting(dataset, errors)
