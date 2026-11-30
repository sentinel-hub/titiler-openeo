"""`urlguard` internals: one DNS lookup per request, no proxy, and errors that
are classified and never name the href."""

import datetime
import ipaddress
import socket
import ssl
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy
import pytest
import rasterio
import requests
import urllib3.util.connection
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from rasterio.errors import RasterioIOError
from rasterio.transform import from_origin

from titiler.openeo import reader as reader_module
from titiler.openeo import urlguard
from titiler.openeo.errors import ProcessParameterInvalid
from titiler.openeo.processes.implementations import io as io_module
from titiler.openeo.stacapi import CallerStacApiIO

PUBLIC_IP = "93.184.215.14"
OTHER_PUBLIC_IP = "93.184.215.15"
SECRET = "sig=s3cret"
LATE = 1 << 19  # Past the opener's first buffered read.


def _is_literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No proxy from the environment, and no real DNS lookup of a name."""
    for scheme in ("HTTP", "HTTPS", "ALL"):
        monkeypatch.delenv(f"{scheme}_PROXY", raising=False)
        monkeypatch.delenv(f"{scheme.lower()}_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        if not _is_literal(host):
            raise socket.gaierror(f"no real DNS in tests: {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)


def _serve(handle, tls=None):
    """A loopback server whose every request ``handle(handler)`` answers, and
    the handlers it saw (their ``headers`` and ``path``)."""
    seen = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            seen.append(self)
            handle(self)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    if tls is not None:
        server.socket = tls.wrap_socket(server.socket, server_side=True)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, seen


def _answer(handler, status, body=b"", headers=()):
    handler.send_response(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


def _ranged(data, late=None):
    """Answer ``data`` with range requests; ``late`` answers a request that
    starts past `LATE` instead."""

    def handle(handler):
        first, _, last = handler.headers.get("Range", "bytes=0-")[6:].partition("-")
        start = int(first)
        if late is not None and start >= LATE:
            return late(handler)
        end = min(int(last) if last else len(data) - 1, len(data) - 1)
        _answer(
            handler,
            206,
            data[start : end + 1],
            [("Content-Range", f"bytes {start}-{end}/{len(data)}")],
        )

    return handle


@pytest.fixture
def servers(monkeypatch):
    """``serve(handle)`` starts a `_serve` server and returns its base URL
    (on 127.0.0.1, which counts as public for the guard) and what it saw."""
    started, public_ports = [], set()

    def addresses(host, port):
        if host == "127.0.0.1" and port in public_ports:
            return [PUBLIC_IP]
        return [host] if _is_literal(host) else []

    monkeypatch.setattr(urlguard, "_addresses", addresses)

    def serve(handle):
        server, seen = _serve(handle)
        started.append(server)
        public_ports.add(server.server_port)
        return f"http://127.0.0.1:{server.server_port}", seen

    yield serve
    for server in started:
        server.shutdown()
        server.server_close()


@pytest.fixture
def sleeps(monkeypatch):
    """The waits `reader._reader` makes between retries (none really made)."""
    waited = []
    monkeypatch.setattr(reader_module, "cancellable_sleep", waited.append)
    return waited


def _geotiff(tmp_path, size=1024):
    """A tiled, uncompressed GeoTIFF larger than `LATE`."""
    path = tmp_path / "a.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=size,
        height=size,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        transform=from_origin(0, 1, 1 / size, 1 / size),
        tiled=True,
    ) as dst:
        dst.write(numpy.full((1, size, size), 42, dtype="uint8"))
    return path.read_bytes()


# ---------------------------------------------------------------------------
# #2: one lookup per request, connect to a vetted address, no proxy
# ---------------------------------------------------------------------------


@pytest.fixture
def connects(monkeypatch):
    """Where urllib3 connects to: recorded, then sent to 127.0.0.1."""
    targets = []

    def create_connection(address, timeout=None, *args, **kwargs):
        targets.append(address)
        return socket.create_connection(("127.0.0.1", address[1]), timeout)

    monkeypatch.setattr(urllib3.util.connection, "create_connection", create_connection)
    return targets


def _rebinding(monkeypatch, first):
    """Resolve each name to ``first[name]`` once, and to 127.0.0.1 after."""
    lookups = []

    def addresses(host, port):
        lookups.append(host)
        return [first[host]] if lookups.count(host) == 1 else ["127.0.0.1"]

    monkeypatch.setattr(urlguard, "_addresses", addresses)
    return lookups


def test_a_request_connects_to_the_address_its_one_lookup_vetted(monkeypatch, connects):
    server, seen = _serve(lambda handler: _answer(handler, 200, b"ok"))
    port = server.server_port
    lookups = _rebinding(monkeypatch, {"rebind.public.test": PUBLIC_IP})
    try:
        response = urlguard._checked_session().get(
            f"http://rebind.public.test:{port}/a", timeout=5
        )
    finally:
        server.shutdown()
        server.server_close()
    assert response.content == b"ok"
    assert lookups == ["rebind.public.test"]
    assert connects == [(PUBLIC_IP, port)]
    assert seen[0].headers["Host"] == f"rebind.public.test:{port}"


def test_each_redirect_hop_is_looked_up_once_and_connected_to_as_vetted(
    monkeypatch, connects
):
    def handle(handler):
        if handler.path == "/moved":
            port = handler.server.server_port
            location = f"http://b.public.test:{port}/a"
            return _answer(handler, 302, headers=[("Location", location)])
        _answer(handler, 200, b"ok")

    server, seen = _serve(handle)
    port = server.server_port
    lookups = _rebinding(
        monkeypatch, {"a.public.test": PUBLIC_IP, "b.public.test": OTHER_PUBLIC_IP}
    )
    try:
        response = urlguard._checked_session().get(
            f"http://a.public.test:{port}/moved", timeout=5
        )
    finally:
        server.shutdown()
        server.server_close()
    assert response.content == b"ok"
    assert lookups == ["a.public.test", "b.public.test"]
    assert connects == [(PUBLIC_IP, port), (OTHER_PUBLIC_IP, port)]
    assert [handler.headers["Host"] for handler in seen] == [
        f"a.public.test:{port}",
        f"b.public.test:{port}",
    ]


def _tls_context(tmp_path, name):
    """A server context with a self-signed certificate for ``name``, and the
    certificate's path to trust it with."""
    key = ec.generate_private_key(ec.SECP256R1())
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = datetime.datetime.now(datetime.timezone.utc)
    ski = x509.SubjectKeyIdentifier.from_public_key(key.public_key())
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - datetime.timedelta(days=1))
        .not_valid_after(now + datetime.timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(name)]), False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), True)
        .add_extension(ski, False)
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_subject_key_identifier(ski), False
        )
        .sign(key, hashes.SHA256())
    )
    cert_path, key_path = tmp_path / f"{name}.pem", tmp_path / f"{name}.key"
    cert_path.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    key_path.write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert_path, key_path)
    return context, str(cert_path)


@pytest.mark.parametrize("certificate_name", ["tls.public.test", "other.public.test"])
def test_https_keeps_the_host_name_for_sni_and_the_certificate(
    monkeypatch, connects, tmp_path, certificate_name
):
    context, trusted = _tls_context(tmp_path, certificate_name)
    server_names = []
    context.sni_callback = lambda sock, name, ctx: server_names.append(name)
    server, _ = _serve(lambda handler: _answer(handler, 200, b"ok"), tls=context)
    port = server.server_port
    lookups = _rebinding(monkeypatch, {"tls.public.test": PUBLIC_IP})
    url = f"https://tls.public.test:{port}/a"
    try:
        if certificate_name == "tls.public.test":
            response = urlguard._checked_session().get(url, verify=trusted, timeout=5)
            assert response.content == b"ok"
        else:
            with pytest.raises(requests.exceptions.SSLError):
                urlguard._checked_session().get(url, verify=trusted, timeout=5)
    finally:
        server.shutdown()
        server.server_close()
    assert lookups == ["tls.public.test"]
    assert connects == [(PUBLIC_IP, port)]
    assert server_names == ["tls.public.test"]


def test_caller_requests_use_no_proxy(servers, monkeypatch):
    origin, origin_seen = servers(lambda handler: _answer(handler, 200, b"origin"))
    proxy, proxy_seen = servers(lambda handler: _answer(handler, 200, b"proxy"))
    monkeypatch.setenv("HTTP_PROXY", proxy)
    monkeypatch.setenv("http_proxy", proxy)
    monkeypatch.delenv("NO_PROXY", raising=False)
    monkeypatch.delenv("no_proxy", raising=False)

    assert urlguard.CheckedFetcher().fetch(f"{origin}/a") == b"origin"
    session = urlguard._checked_session()
    assert session.get(f"{origin}/a", proxies={"http": proxy}).content == b"origin"
    assert len(origin_seen) == 2
    assert proxy_seen == []
    assert session.trust_env is False
    assert CallerStacApiIO().session.trust_env is False


# ---------------------------------------------------------------------------
# #4: refusals and transport errors while GDAL reads
# ---------------------------------------------------------------------------


def _late_refusal(handler):
    location = f"http://10.0.0.7/a.tif?{SECRET}"
    _answer(handler, 302, headers=[("Location", location)])


def test_range_reader_records_an_error_instead_of_raising(servers):
    data = bytes(LATE + 10)
    base, _ = servers(_ranged(data, late=_late_refusal))
    errors = []
    reader = urlguard._RangeReader(urlguard._checked_session(), f"{base}/a", errors)
    reader.seek(LATE)
    # An exception raised into GDAL can abort the process.
    assert reader.readinto(bytearray(4)) == 0
    assert len(errors) == 1
    assert isinstance(errors[0], ProcessParameterInvalid)


@pytest.mark.parametrize("late", [0, LATE])
@pytest.mark.parametrize(
    "location", ["file:///etc/passwd", "s3://bucket/a.tif", "http://[::1"]
)
def test_a_redirect_to_another_scheme_is_a_400_and_is_not_retried(
    servers, tmp_path, sleeps, location, late
):
    def redirect(handler):
        _answer(handler, 302, headers=[("Location", location)])

    data = _geotiff(tmp_path)
    base, _ = servers(redirect if late == 0 else _ranged(data, late=redirect))
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        _ = io_module.load_url(f"{base}/a.tif").first
    assert "not a public http(s) URL" in excinfo.value.message
    assert sleeps == []
    if late == 0:
        with pytest.raises(ProcessParameterInvalid):
            urlguard.CheckedFetcher().fetch(f"{base}/a.xml")


def test_a_refusal_after_the_open_is_a_400_and_is_not_retried(
    servers, tmp_path, sleeps
):
    base, _ = servers(_ranged(_geotiff(tmp_path), late=_late_refusal))
    stack = io_module.load_url(f"{base}/a.tif?{SECRET}")
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        _ = stack.first
    assert "not a public http(s) URL" in excinfo.value.message
    assert SECRET not in excinfo.value.message
    assert sleeps == []


def test_a_server_error_after_the_open_is_retried_and_names_no_href(
    servers, tmp_path, sleeps
):
    base, _ = servers(
        _ranged(_geotiff(tmp_path), late=lambda handler: _answer(handler, 503))
    )
    stack = io_module.load_url(f"{base}/a.tif?{SECRET}")
    with pytest.raises(RasterioIOError) as excinfo:
        _ = stack.first
    assert str(excinfo.value) == "Cannot read a caller-supplied raster: HTTP 503."
    assert len(sleeps) == 9


def test_a_dropped_connection_is_retried_by_the_adapter(servers):
    def handle(handler):
        if len(seen) == 1:
            handler.close_connection = True  # No answer at all.
            return
        _answer(handler, 200, b"ok")

    base, seen = servers(handle)
    assert urlguard.CheckedFetcher().fetch(f"{base}/a.xml") == b"ok"
    assert len(seen) == 2


def test_a_refusal_is_not_retried_by_the_adapter(servers):
    base, seen = servers(_late_refusal)
    with pytest.raises(ProcessParameterInvalid):
        urlguard.CheckedFetcher().fetch(f"{base}/a.xml")
    assert len(seen) == 1


# ---------------------------------------------------------------------------
# #9: HTTP errors and servers without range requests, without the href
# ---------------------------------------------------------------------------


def test_a_missing_raster_is_an_io_error_that_names_no_href(servers):
    base, _ = servers(lambda handler: _answer(handler, 404, b"not found"))
    with pytest.raises(RasterioIOError) as excinfo:
        io_module.load_url(f"{base}/missing.tif?{SECRET}")
    assert str(excinfo.value) == "Cannot read a caller-supplied raster: HTTP 404."


def test_an_unreachable_raster_is_an_io_error_that_names_no_href(monkeypatch):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    monkeypatch.setattr(urlguard, "_addresses", lambda host, port: [PUBLIC_IP])
    with pytest.raises(RasterioIOError) as excinfo:
        io_module.load_url(f"http://127.0.0.1:{closed}/a.tif?{SECRET}")
    assert str(excinfo.value) == (
        "Cannot read a caller-supplied raster: the request failed."
    )


def _full_body(handler):
    _answer(handler, 200, b"II*\x00" + bytes(100))


def _star_size(handler):
    _answer(handler, 206, b"I", [("Content-Range", "bytes 0-0/*")])


def _no_content_range(handler):
    _answer(handler, 206, b"I")


@pytest.mark.parametrize("handle", [_full_body, _star_size, _no_content_range])
def test_a_server_without_range_requests_is_a_400_that_names_no_href(servers, handle):
    base, _ = servers(handle)
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        io_module.load_url(f"{base}/a.tif?{SECRET}")
    assert "range requests" in excinfo.value.message
    assert SECRET not in excinfo.value.message
    assert base not in excinfo.value.message


def test_checked_fetcher_errors_name_no_url(servers):
    base, _ = servers(lambda handler: _answer(handler, 404))
    with pytest.raises(OSError) as excinfo:
        urlguard.CheckedFetcher().fetch(f"{base}/a.xml?{SECRET}")
    assert str(excinfo.value) == "Cannot fetch a caller-supplied file: HTTP 404."

    redirecting, _ = servers(_late_refusal)
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        urlguard.CheckedFetcher().fetch(f"{redirecting}/a.xml")
    assert SECRET not in excinfo.value.message
    assert "10.0.0.7" not in excinfo.value.message


# ---------------------------------------------------------------------------
# Range requests ask for the bytes as stored
# ---------------------------------------------------------------------------


def test_range_requests_ask_for_no_content_encoding(servers, tmp_path):
    base, seen = servers(_ranged(_geotiff(tmp_path)))
    assert int(io_module.load_url(f"{base}/a.tif").first.array.max()) == 42
    assert {handler.headers["Accept-Encoding"] for handler in seen} == {"identity"}
