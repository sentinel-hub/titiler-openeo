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

import io
import ipaddress
import socket
from typing import IO, Any, List, Optional, Union
from urllib.parse import urlsplit

import rasterio
import requests
from rasterio.errors import RasterioIOError
from rasterio.io import DatasetReader
from requests import PreparedRequest, Response
from requests.adapters import HTTPAdapter

from .errors import ProcessParameterInvalid
from .signing import HrefSigner

__all__ = [
    "CALLER_DRIVER",
    "CheckedAdapter",
    "CheckedFetcher",
    "ITEM_CALLER_SUPPLIED",
    "check_url",
    "checked_signer",
    "is_caller_supplied",
    "open_caller_raster",
    "stamp_caller_supplied",
]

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


def _is_allowed(url: Any) -> bool:
    if not isinstance(url, str) or any(
        c.isspace() or not c.isprintable() or c == "\\" for c in url
    ):
        return False
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError:
        return False
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return False
    if not _is_unambiguous(parts.hostname):
        return False
    try:
        addresses = _addresses(parts.hostname, port)
        return bool(addresses) and all(_is_public(a) for a in addresses)
    except (OSError, UnicodeError, ValueError):
        return False


def check_url(url: Any) -> None:
    """Raise `ProcessParameterInvalid` unless ``url`` may be opened for a caller.

    Allowed: an http or https URL whose host resolves only to public addresses
    (not loopback, private, link-local, CGNAT, unique-local, multicast,
    reserved or unspecified, nor an IPv6 form of one of those IPv4 addresses).
    """
    if not _is_allowed(url):
        raise ProcessParameterInvalid(
            f"Cannot open {url!r}: only http and https URLs to public hosts "
            "are allowed."
        )


def stamp_caller_supplied(item: Any) -> Any:
    """Mark ``item``, a ``pystac.Item`` or a STAC dict, as caller-supplied."""
    if isinstance(item, dict):
        item.setdefault("properties", {})[ITEM_CALLER_SUPPLIED] = True
    else:
        item.properties[ITEM_CALLER_SUPPLIED] = True
    return item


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


class CheckedAdapter(HTTPAdapter):
    """Checks the URL of every request it sends, each redirect hop included."""

    def send(self, request: PreparedRequest, *args: Any, **kwargs: Any) -> Response:
        """Send ``request`` if `check_url` allows its URL."""
        check_url(request.url)
        return super().send(request, *args, **kwargs)


class _RangeReader(io.RawIOBase):
    """``url`` as a seekable file, read with HTTP range requests."""

    def __init__(self, session: requests.Session, url: str) -> None:
        self._session, self._url, self._pos = session, url, 0
        with self._get(0, 0) as response:
            self.size = int(response.headers["Content-Range"].rpartition("/")[2])

    def _get(self, start: int, end: int) -> Response:
        response = self._session.get(
            self._url,
            headers={"Range": f"bytes={start}-{end}"},
            stream=True,
            timeout=60,
        )
        response.raise_for_status()
        if response.status_code != 206:
            response.close()
            raise OSError(f"{self._url!r} does not answer range requests")
        return response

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
        with self._get(self._pos, end - 1) as response:
            data = response.raw.read(end - self._pos, decode_content=True)
        buffer[: len(data)] = data
        self._pos += len(data)
        return len(data)


def _checked_session() -> requests.Session:
    session = requests.Session()
    for prefix in ("http://", "https://"):
        session.mount(prefix, CheckedAdapter())
    return session


class CheckedFetcher:
    """An ``AssetFetcher`` (`sar.fetcher`) for caller-supplied hrefs: an HTTP
    GET whose every request, each redirect hop included, passes `check_url`."""

    def fetch(self, href: str) -> bytes:
        """Return the bytes at ``href``."""
        response = _checked_session().get(href, timeout=60)
        response.raise_for_status()
        return response.content


def open_caller_raster(href: str) -> DatasetReader:
    """Open ``href``, a caller-supplied raster, as a GeoTIFF (`CALLER_DRIVER`).

    GDAL's own HTTP client follows redirects without `check_url` seeing them,
    so GDAL reads through an opener instead: it serves ``href`` alone (no
    sidecar files) over requests that `CheckedAdapter` checks, hop by hop.
    """
    if urlsplit(href).scheme not in ("http", "https"):
        # Only a test that lets `check_url` allow any location gets here.
        if not _is_allowed(href):
            raise ProcessParameterInvalid(
                "Cannot open a caller-supplied raster: it is not an http(s) URL."
            )
        return rasterio.open(href, driver=CALLER_DRIVER)

    session = _checked_session()

    opened, refused = [], []

    def opener(path: str, mode: str = "rb") -> IO[bytes]:
        if path != href:
            raise FileNotFoundError(path)
        try:
            file = io.BufferedReader(_RangeReader(session, href), 1 << 18)
        except ProcessParameterInvalid:
            refused.append(path)
            raise
        opened.append(path)
        return file

    try:
        return rasterio.open(href, driver=CALLER_DRIVER, opener=opener)
    except RasterioIOError:
        # GDAL reports a refused request, or a file it could read but not as a
        # GeoTIFF, as an unreadable file. Neither message names ``href``: it
        # may carry a signer's credential.
        if refused:
            raise ProcessParameterInvalid(
                "Cannot open a caller-supplied raster: reading it needs a "
                "request to a location that is not a public http(s) URL."
            ) from None
        if opened:
            raise ProcessParameterInvalid(
                f"Cannot open a caller-supplied raster: only {CALLER_DRIVER} "
                "(COG) rasters can be read."
            ) from None
        raise
