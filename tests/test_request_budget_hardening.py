"""Bounds on what one request makes the server read for a caller.

Every read of a caller-supplied raster counts, at the size rio-tiler gives it,
against one `TITILER_OPENEO_PROCESSING_MAX_PIXELS` per request; `load_stac`
takes only a positive integer width and height; an HTTP client error from a
caller's raster is not retried; and a caller's server cannot send more than
`caller_max_bytes` nor take longer than `caller_deadline`.
"""

import ipaddress
import socket
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import numpy
import pystac
import pytest
import rasterio
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from rasterio.crs import CRS
from rasterio.errors import RasterioIOError
from rasterio.transform import from_bounds

from titiler.openeo import reader as reader_module
from titiler.openeo import stacapi, urlguard
from titiler.openeo.errors import OutputLimitExceeded, ProcessParameterInvalid
from titiler.openeo.processes.implementations import io as io_module
from titiler.openeo.reader import OpenEOReader, caller_pixel_budget
from titiler.openeo.stacapi import CallerStacApiIO, LoadStac
from titiler.openeo.urlguard import PermanentReadError

PUBLIC_IP = "93.184.215.14"
GEOTIFF = "image/tiff; application=geotiff"
SECRET = "sig=s3cret"
LATE = 1 << 19  # Past the opener's first buffered read.
EXTENT = BoundingBox(west=0, south=0, east=1, north=1, crs=4326)


def _is_literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """No real DNS lookup, and no connection that leaves the machine."""
    real_getaddrinfo = socket.getaddrinfo
    connect = socket.socket.connect

    def getaddrinfo(host, *args, **kwargs):
        if not _is_literal(host):
            raise socket.gaierror(f"no real DNS in tests: {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    def loopback_connect(self, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            raise ConnectionRefusedError(f"tests connect only to loopback: {address}")
        return connect(self, address)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", loopback_connect)


@pytest.fixture
def max_pixels(monkeypatch):
    def set_limit(value: int) -> None:
        monkeypatch.setenv("TITILER_OPENEO_PROCESSING_MAX_PIXELS", str(value))
        monkeypatch.setattr(stacapi.processing_settings, "max_pixels", value)

    return set_limit


@pytest.fixture
def allow_any_url(monkeypatch):
    """Let a caller's item open local paths (the URL policy is tested elsewhere)."""
    monkeypatch.setattr(urlguard, "_is_allowed", lambda url: True)


@pytest.fixture
def sleeps(monkeypatch):
    """The waits `reader._reader` makes between retries (none really made)."""
    waited = []
    monkeypatch.setattr(reader_module, "cancellable_sleep", waited.append)
    return waited


def _geotiff(path, size=64, count=1, bounds=(0, 0, 1, 1)) -> str:
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=size,
        height=size,
        count=count,
        dtype="uint8",
        crs="EPSG:4326",
        transform=from_bounds(*bounds, size, size),
        tiled=True,
        blockxsize=16,
        blockysize=16,
    ) as dst:
        dst.write(numpy.full((count, size, size), 7, dtype="uint8"))
    return str(path)


def _item(assets: dict, item_id="item") -> dict:
    return {
        "type": "Feature",
        "stac_version": "1.0.0",
        "stac_extensions": [],
        "id": item_id,
        "bbox": [0, 0, 1, 1],
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
        },
        "properties": {"datetime": "2021-01-01T00:00:00Z"},
        "assets": assets,
        "links": [],
    }


@pytest.fixture
def two_band_assets(allow_any_url, tmp_path, monkeypatch):
    """`load_stac` loads an item with assets ``a`` and ``b``, two bands each."""
    item = pystac.Item.from_dict(
        _item(
            {
                name: {
                    "href": _geotiff(tmp_path / f"{name}.tif", count=2),
                    "type": GEOTIFF,
                }
                for name in ("a", "b")
            }
        )
    )
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)


def _load_stac(bands, **kwargs):
    return LoadStac().load_stac(
        url="https://stac.public.test/item.json",
        spatial_extent=EXTENT,
        bands=bands,
        **{"width": 64, "height": 64, **kwargs},
    )


# ---------------------------------------------------------------------------
# R1: one pixel budget per request
# ---------------------------------------------------------------------------


def test_caller_assets_each_within_the_limit_are_over_it_together(
    two_band_assets, max_pixels
):
    """Before the read, two requested bands count 64 x 64 x 2; read, each
    asset is 64 x 64 x 2 bands, and the two together are over the limit."""
    max_pixels(64 * 64 * 3)
    with caller_pixel_budget():
        assert _load_stac(["a"]).first.array.shape == (2, 64, 64)
    with caller_pixel_budget():
        stack = _load_stac(["a", "b"])
        with pytest.raises(OutputLimitExceeded) as excinfo:
            _ = stack.first
    assert "this request" in excinfo.value.message


def _result_body(bands):
    return {
        "process": {
            "process_graph": {
                "load": {
                    "process_id": "load_stac",
                    "arguments": {
                        "url": "https://stac.public.test/item.json",
                        "spatial_extent": {
                            "west": 0,
                            "south": 0,
                            "east": 1,
                            "north": 1,
                        },
                        "bands": bands,
                        "width": 64,
                        "height": 64,
                    },
                },
                "save": {
                    "process_id": "save_result",
                    "arguments": {"data": {"from_node": "load"}, "format": "GTiff"},
                    "result": True,
                },
            }
        }
    }


@pytest.fixture
def store_type():
    """One service store is enough here."""
    return "local"


def test_result_counts_every_caller_read_against_one_budget(
    app_with_auth, two_band_assets, max_pixels
):
    """The budget reaches the threads that read the assets."""
    max_pixels(64 * 64 * 3)
    assert app_with_auth.post("/result", json=_result_body(["a"])).status_code == 200

    response = app_with_auth.post("/result", json=_result_body(["a", "b"]))

    assert response.status_code == 400, response.text
    assert response.json()["code"] == "OutputLimitExceeded"


def test_a_tile_counts_every_caller_read_against_one_budget(
    app_with_auth, two_band_assets, max_pixels
):
    """A tile reads each asset at 256 x 256, two bands each."""
    max_pixels(256 * 256 * 3)

    def tile(bands):
        process = _result_body(bands)["process"]
        created = app_with_auth.post(
            "/services", json={"process": process, "type": "xyz", "configuration": {}}
        )
        assert created.status_code == 201, created.text
        service_id = created.headers["location"].split("/")[-1]
        return app_with_auth.get(f"/services/xyz/{service_id}/tiles/2/2/1")

    assert tile(["a"]).status_code == 200
    response = tile(["a", "b"])
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "OutputLimitExceeded"


@pytest.fixture
def small_raster(allow_any_url, tmp_path):
    """A 64 x 64, 3-band raster over [0, 0, 1, 1]."""
    return _geotiff(tmp_path / "small.tif", count=3)


def test_an_unsized_read_counts_the_size_rio_tiler_gives_it(small_raster, max_pixels):
    """A bbox far larger than the raster reads at its native resolution:
    2560 x 2560 pixels, not 64 x 64."""
    max_pixels(1_000_000)
    with OpenEOReader(small_raster, caller_supplied=True) as src:
        with pytest.raises(OutputLimitExceeded):
            src.part((-20, -20, 20, 20), indexes=1)
        assert src.part((0, 0, 1, 1), indexes=1).width == 64


@pytest.mark.parametrize(
    "read",
    [
        lambda src: src.part((-20, -20, 20, 20), indexes=1),
        lambda src: src.part((0, 0, 0.5, 1)),
        lambda src: src.part((0, 0, 1, 1), dst_crs=CRS.from_epsg(3857)),
        lambda src: src.part((0, 0, 0.5, 1), width=40),
        lambda src: src.part((0, 0, 0.5, 1), height=40),
        lambda src: src.part((-1, -1, 1, 1), max_size=50),
        lambda src: src.part((0, 0, 1, 1), width=30, height=20, buffer=2),
        lambda src: src.part((0, 0, 1, 1), buffer=1.5),
        lambda src: src.read(),
        lambda src: src.read(max_size=40, indexes=[1, 2]),
        lambda src: src.read(width=50),
        lambda src: src.read(dst_crs=CRS.from_epsg(3857)),
        lambda src: src.preview(),
    ],
)
def test_the_budget_counts_exactly_what_is_read(small_raster, max_pixels, read):
    max_pixels(100_000_000)
    with caller_pixel_budget(), OpenEOReader(small_raster, caller_supplied=True) as src:
        img = read(src)
        used = reader_module._CALLER_PIXELS.get().used
    assert used == img.width * img.height * img.count


def test_a_failed_read_is_not_counted(small_raster, max_pixels, monkeypatch):
    """A retried read must not use the budget twice."""
    max_pixels(64 * 64)
    calls = []

    def failing_part(self, *args, **kwargs):
        calls.append(1)
        if len(calls) == 1:
            raise RasterioIOError("transient")
        return "ok"

    monkeypatch.setattr(reader_module.Reader, "part", failing_part)
    with caller_pixel_budget(), OpenEOReader(small_raster, caller_supplied=True) as src:
        with pytest.raises(RasterioIOError):
            src.part((0, 0, 1, 1), indexes=1)
        assert src.part((0, 0, 1, 1), indexes=1) == "ok"


@pytest.mark.parametrize("value", [0.5, 0, -1, -64, 1.5, "abc", True, float("nan")])
@pytest.mark.parametrize("name", ["width", "height"])
def test_load_stac_refuses_a_size_that_is_not_a_positive_integer(
    two_band_assets, name, value
):
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        _load_stac(["a"], **{name: value})
    assert name in excinfo.value.message


def test_load_stac_takes_an_integral_size(two_band_assets):
    stack = _load_stac(["a"], width=32.0, height="32")
    assert stack.first.array.shape == (2, 32, 32)


# ---------------------------------------------------------------------------
# Loopback servers that count as public for the guard
# ---------------------------------------------------------------------------


def _serve(handle):
    seen = []

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def do_GET(self):
            seen.append(self)
            handle(self)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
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


def _trickle(handler, head=b""):
    """Send ``head``, then a byte every 50 ms until the client goes away."""
    try:
        handler.wfile.write(head)
        for _ in range(400):
            handler.wfile.write(b"x")
            handler.wfile.flush()
            time.sleep(0.05)
    except OSError:
        pass
    handler.close_connection = True


@pytest.fixture
def servers(monkeypatch):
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
def big_cog(tmp_path):
    """A tiled, uncompressed 1024 x 1024 GeoTIFF: larger than `LATE`."""
    path = tmp_path / "big.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=1024,
        height=1024,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        transform=from_bounds(0, 0, 1, 1, 1024, 1024),
        tiled=True,
    ) as dst:
        dst.write(numpy.full((1, 1024, 1024), 42, dtype="uint8"))
    return path.read_bytes()


# ---------------------------------------------------------------------------
# R2: an HTTP client error from a caller's raster is not retried
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("status", [400, 403, 404, 410])
def test_a_client_error_after_the_open_is_not_retried(servers, big_cog, sleeps, status):
    base, _ = servers(_ranged(big_cog, late=lambda h: _answer(h, status)))
    stack = io_module.load_url(f"{base}/a.tif?{SECRET}")
    with pytest.raises(PermanentReadError) as excinfo:
        _ = stack.first
    assert isinstance(excinfo.value, RasterioIOError)
    assert str(excinfo.value) == f"Cannot read a caller-supplied raster: HTTP {status}."
    assert sleeps == []


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_a_server_error_or_a_wait_after_the_open_is_retried(
    servers, big_cog, sleeps, status
):
    base, _ = servers(_ranged(big_cog, late=lambda h: _answer(h, status)))
    stack = io_module.load_url(f"{base}/a.tif")
    with pytest.raises(RasterioIOError) as excinfo:
        _ = stack.first
    assert not isinstance(excinfo.value, PermanentReadError)
    assert len(sleeps) == 9


def test_a_missing_caller_asset_is_not_retried(servers, sleeps, monkeypatch):
    """A `load_stac` asset that is a 404 when it is opened."""
    base, seen = servers(lambda h: _answer(h, 404))
    item = pystac.Item.from_dict(
        _item({"a": {"href": f"{base}/a.tif", "type": GEOTIFF}})
    )
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    stack = _load_stac(["a"])
    with pytest.raises(PermanentReadError):
        _ = stack.first
    assert sleeps == []


# ---------------------------------------------------------------------------
# R3: how much, and how long, a caller's server may answer
# ---------------------------------------------------------------------------


@pytest.fixture
def limits(monkeypatch):
    """Small limits; the per-read timeout stays long, so only they can fire."""
    monkeypatch.setattr(urlguard._settings, "caller_max_bytes", 1000)
    monkeypatch.setattr(urlguard._settings, "caller_deadline", 0.5)
    monkeypatch.setattr(urlguard._settings, "caller_timeout", 10.0)
    monkeypatch.setattr(stacapi.pystac_settings, "caller_timeout", 10.0)


def _read_json(url):
    return CallerStacApiIO().read_json(url)


def _fetch(url):
    return urlguard.CheckedFetcher().fetch(url)


@pytest.mark.parametrize("read", [_fetch, _read_json])
def test_an_oversized_answer_is_refused(servers, limits, read):
    base, _ = servers(lambda h: _answer(h, 200, b"{" + b" " * 2000 + b"}"))
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        read(f"{base}/a.json?{SECRET}")
    assert "1000 bytes" in excinfo.value.message
    assert SECRET not in excinfo.value.message
    assert base not in excinfo.value.message


def test_an_oversized_answer_without_a_length_is_refused(servers, limits):
    def chunked(handler):
        handler.send_response(200)
        handler.send_header("Transfer-Encoding", "chunked")
        handler.end_headers()
        for _ in range(5):
            handler.wfile.write(b"190\r\n" + b"x" * 400 + b"\r\n")
        handler.wfile.write(b"0\r\n\r\n")

    base, _ = servers(chunked)
    with pytest.raises(ProcessParameterInvalid):
        _fetch(f"{base}/a.xml")


def test_an_answer_within_the_size_is_read(servers, limits):
    base, _ = servers(lambda h: _answer(h, 200, b'{"a": 1}'))
    assert _read_json(f"{base}/a.json") == {"a": 1}
    assert _fetch(f"{base}/a.json") == b'{"a": 1}'


_BODY_HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"
_HEADER_HEAD = b"HTTP/1.1 200 OK\r\nX-Slow: "


def _cut_off(read, url):
    started = time.monotonic()
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        read(url)
    return time.monotonic() - started, excinfo.value


@pytest.mark.parametrize("head", [_BODY_HEAD, _HEADER_HEAD], ids=["body", "headers"])
@pytest.mark.parametrize("read", [_fetch, _read_json])
def test_a_trickling_server_is_cut_off_at_the_deadline(servers, limits, read, head):
    base, _ = servers(lambda h: _trickle(h, head))
    elapsed, error = _cut_off(read, f"{base}/a.json?{SECRET}")
    assert elapsed < 5
    assert "0.5 seconds" in error.message
    assert SECRET not in error.message
    assert base not in error.message


def test_a_trickling_range_read_is_cut_off_and_not_retried(
    servers, limits, big_cog, sleeps
):
    def slow(handler):
        handler.send_response(206)
        handler.send_header("Content-Range", f"bytes {LATE}-{LATE + 9}/{len(big_cog)}")
        handler.send_header("Content-Length", "10000")
        handler.end_headers()
        _trickle(handler)

    base, _ = servers(_ranged(big_cog, late=slow))
    stack = io_module.load_url(f"{base}/a.tif?{SECRET}")
    elapsed, error = _cut_off(lambda _: stack.first, None)
    assert elapsed < 5
    assert "0.5 seconds" in error.message
    assert SECRET not in error.message
    assert sleeps == []


def test_a_trickling_open_is_cut_off(servers, limits):
    base, _ = servers(lambda h: _trickle(h, _HEADER_HEAD))
    elapsed, error = _cut_off(io_module.load_url, f"{base}/a.tif")
    assert elapsed < 5
    assert "0.5 seconds" in error.message
