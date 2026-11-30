"""Reads of a caller's items, and the pixel limit on every read a caller sizes.

A caller's asset is opened only by `OpenEOReader` (through
`open_caller_raster`); a caller's item keeps the derived bands that do not open
a second raster; the SAR probe skips an asset the guard refuses; a tile buffer
is a number; `load_stac`, `load_url` and the XYZ tile route keep to
`TITILER_OPENEO_PROCESSING_MAX_PIXELS`; an anonymous tile of a legacy graph that
reads `_openeo_user` as a string is a 401.
"""

import io
import ipaddress
import socket
import threading
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Optional

import numpy
import pystac
import pytest
import rasterio
from fastapi import Header
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from rasterio.crs import CRS
from rasterio.transform import from_bounds
from rio_tiler.io.base import BaseReader
from starlette.testclient import TestClient

from titiler.openeo import reader as reader_module
from titiler.openeo import stacapi, urlguard
from titiler.openeo.auth import User
from titiler.openeo.errors import (
    AuthenticationRequired,
    OutputLimitExceeded,
    ProcessParameterInvalid,
)
from titiler.openeo.processes.implementations.io import load_url
from titiler.openeo.reader import OpenEOReader, SimpleSTACReader
from titiler.openeo.services.sqlalchemy_tile import SQLAlchemyTileStore
from titiler.openeo.stacapi import LoadCollection, LoadStac, _validate_tile_buffer
from titiler.openeo.urlguard import stamp_caller_supplied

PUBLIC_IP = "93.184.215.14"
GEOTIFF = "image/tiff; application=geotiff"
ZARR = "application/vnd+zarr"
FIXTURES = Path(__file__).parent / "fixtures" / "sentinel2"


def _is_literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@pytest.fixture(autouse=True)
def _loopback_only(monkeypatch):
    """No connection leaves the machine, whatever the guard lets through."""
    connect = socket.socket.connect

    def loopback_connect(self, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            raise ConnectionRefusedError(f"tests connect only to loopback: {address}")
        return connect(self, address)

    monkeypatch.setattr(socket.socket, "connect", loopback_connect)


@pytest.fixture
def public_names(monkeypatch):
    """Every host name is public for the guard, and none is really looked up.
    A literal address is itself (so 127.0.0.1 is refused) unless it is in the
    returned set of public ports."""
    public_ports: set = set()

    def addresses(host, port):
        if _is_literal(host):
            return [PUBLIC_IP] if port in public_ports else [host]
        return [PUBLIC_IP]

    def getaddrinfo(host, *args, **kwargs):
        if not _is_literal(host):
            raise socket.gaierror(f"no real DNS in tests: {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    real_getaddrinfo = socket.getaddrinfo
    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(urlguard, "_addresses", addresses)
    for scheme in ("HTTP", "HTTPS", "ALL"):
        monkeypatch.delenv(f"{scheme}_PROXY", raising=False)
        monkeypatch.delenv(f"{scheme.lower()}_proxy", raising=False)
    return public_ports


@pytest.fixture
def allow_any_url(monkeypatch):
    """Let a caller's item open local paths (the URL policy is tested elsewhere)."""
    monkeypatch.setattr(urlguard, "_is_allowed", lambda url: True)


@pytest.fixture
def max_pixels(monkeypatch):
    """``max_pixels(n)`` sets the pixel limit for every check."""

    def set_limit(value: int) -> None:
        monkeypatch.setenv("TITILER_OPENEO_PROCESSING_MAX_PIXELS", str(value))
        monkeypatch.setattr(stacapi.processing_settings, "max_pixels", value)

    return set_limit


def _geotiff(path: Path, size: int = 16, bounds=(0, 0, 1, 1)) -> str:
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=size,
        height=size,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        transform=from_bounds(*bounds, size, size),
        tiled=True,
        blockxsize=16,
        blockysize=16,
    ) as dst:
        dst.write(numpy.full((1, size, size), 7, dtype="uint8"))
    return str(path)


def _item(assets: dict, collection=None, properties=None, shape=None) -> dict:
    """A STAC 1.0 item dict over [0, 0, 1, 1]; ``shape`` adds `proj:*`."""
    props = {"datetime": "2021-01-01T00:00:00Z", **(properties or {})}
    extensions = []
    if shape is not None:
        extensions.append(
            "https://stac-extensions.github.io/projection/v1.1.0/schema.json"
        )
        props.update(
            {
                "proj:epsg": 4326,
                "proj:shape": list(shape),
                "proj:transform": [1 / shape[1], 0, 0, 0, -1 / shape[0], 1],
            }
        )
    item = {
        "type": "Feature",
        "stac_version": "1.0.0",
        "stac_extensions": extensions,
        "id": "item",
        "bbox": [0, 0, 1, 1],
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
        },
        "properties": props,
        "assets": assets,
        "links": [],
    }
    if collection:
        item["collection"] = collection
    return item


# ---------------------------------------------------------------------------
# #3: only `OpenEOReader` opens a caller's asset
# ---------------------------------------------------------------------------


class StubReader(BaseReader):
    """A backend's reader for another format: takes any option, opens anything."""

    built: list = []

    def __init__(self, input, **kwargs):
        """Record the call, then fail: nothing may build this reader."""
        type(self).built.append((input, kwargs))
        raise AssertionError("a caller's asset must not reach this reader")


class RoutingReader(SimpleSTACReader):
    """A backend's `SimpleSTACReader`: Zarr assets go to `StubReader`."""

    def _get_reader(self, asset_info):
        if asset_info["media_type"] == ZARR:
            return StubReader
        return super()._get_reader(asset_info)


@pytest.fixture(autouse=True)
def _reset_stub():
    StubReader.built = []
    yield
    StubReader.built = []


def test_caller_asset_for_another_reader_is_refused(public_names, monkeypatch):
    """Through the backend seam, a caller's asset that the backend routes to its
    own reader is a 400, and that reader is never built."""
    item = _item({"data": {"href": "https://data.public.test/a.zarr", "type": ZARR}})
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item_obj)
    item_obj = pystac.Item.from_dict(item)

    stack = LoadStac(reader_cls=RoutingReader).load_stac(
        url="https://stac.public.test/item.json",
        spatial_extent=BoundingBox(west=0, south=0, east=1, north=1, crs=4326),
        bands=["data"],
        width=8,
        height=8,
    )
    with pytest.raises(ProcessParameterInvalid) as exc:
        _ = stack.first

    assert exc.value.status_code == 400
    assert "a.zarr" not in str(exc.value)
    assert StubReader.built == []


def test_caller_asset_for_an_openeo_reader_is_opened_checked(public_names):
    """An asset the backend leaves to `OpenEOReader` is opened through
    `open_caller_raster`; the same item's Zarr asset is refused."""
    item = stamp_caller_supplied(
        _item(
            {
                "B01": {"href": "https://data.public.test/b01.tif", "type": GEOTIFF},
                "data": {"href": "https://data.public.test/a.zarr", "type": ZARR},
            }
        )
    )
    with RoutingReader(item) as src:
        info = src._get_asset_info("B01")
        assert issubclass(src._get_reader(info), OpenEOReader)
        assert info["reader_options"]["caller_supplied"] is True
        with pytest.raises(ProcessParameterInvalid):
            src._get_asset_info("data")


def test_catalogue_asset_for_another_reader_gets_no_caller_option():
    """An item of the deployment's catalogue is not caller-supplied: its own
    reader gets no `caller_supplied` option."""
    item = _item({"data": {"href": "s3://bucket/a.zarr", "type": ZARR}})
    with RoutingReader(item) as src:
        info = src._get_asset_info("data")
    assert "caller_supplied" not in info["reader_options"]


# ---------------------------------------------------------------------------
# #5: a caller's item keeps the derived bands that open no second raster
# ---------------------------------------------------------------------------

S2_ANGLE_BANDS = {
    "sunZenithAngles",
    "sunAzimuthAngles",
    "viewZenithMean",
    "viewAzimuthMean",
}
GRANULE = "https://data.public.test/MTD_TL.xml"


def _s2_caller_item() -> dict:
    return stamp_caller_supplied(
        _item(
            {
                "red": {
                    "href": "https://data.public.test/B04.tif",
                    "type": GEOTIFF,
                    "roles": ["data"],
                    "gsd": 10,
                },
                "granule_metadata": {
                    "href": GRANULE,
                    "type": "application/xml",
                    "roles": ["metadata"],
                },
            },
            collection="sentinel-2-l2a",
        )
    )


class _Fetcher:
    def __init__(self, documents):
        self.documents = documents
        self.calls = []

    def fetch(self, href):
        self.calls.append(href)
        return self.documents[href]


def test_caller_sentinel2_item_keeps_its_angle_bands(public_names):
    """The angle readers never open their sibling: a caller's item has them."""
    with SimpleSTACReader(_s2_caller_item()) as src:
        assert S2_ANGLE_BANDS <= set(src._derived_bands)


def test_caller_sentinel2_angle_band_reads(public_names):
    """A sun angle band of a caller's item reads, from the metadata alone."""
    fetcher = _Fetcher({GRANULE: (FIXTURES / "mtd_tl_sample.xml").read_bytes()})
    tile_crs = CRS.from_epsg(32629)
    bbox = (600000.0, 6699980.0, 600040.0, 6700020.0)
    with SimpleSTACReader(_s2_caller_item(), band_source_fetcher=fetcher) as src:
        img = src.part(
            bbox,
            assets=["sunZenithAngles"],
            dst_crs=tile_crs,
            bounds_crs=tile_crs,
            width=4,
            height=4,
        )
    assert img.array.shape == (1, 4, 4)
    assert numpy.isfinite(img.array.data).all()
    assert fetcher.calls == [GRANULE]


def test_caller_sentinel1_item_withholds_the_lut_bands(public_names):
    """The Sentinel-1 LUT bands open the measurement raster for its GCPs with
    GDAL: a caller's item does not offer them; the catalogue's item does."""
    assets = {
        "vv": {
            "href": "https://data.public.test/vv.tif",
            "type": GEOTIFF,
            "roles": ["data"],
        },
        "schema-calibration-vv": {
            "href": "https://data.public.test/calibration-vv.xml",
            "type": "application/xml",
            "roles": ["metadata"],
        },
        "schema-noise-vv": {
            "href": "https://data.public.test/noise-vv.xml",
            "type": "application/xml",
            "roles": ["metadata"],
        },
    }
    with SimpleSTACReader(_item(assets, collection="sentinel-1-grd")) as src:
        assert {"vv_sigma0_lut", "vv_noise_lut"} <= set(src._derived_bands)

    caller = stamp_caller_supplied(_item(assets, collection="sentinel-1-grd"))
    with SimpleSTACReader(caller) as src:
        assert src._derived_bands == {}


# ---------------------------------------------------------------------------
# #6: the SAR probe skips an asset the guard refuses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "extra",
    [
        {"thumbnail": {"href": "s3://bucket/thumb.png", "type": "image/png"}},
        {"manifest": {"href": "s3://bucket/manifest.xml", "type": "application/xml"}},
    ],
    ids=["refused-raster", "non-raster"],
)
def test_sar_probe_skips_a_refused_asset(public_names, monkeypatch, extra):
    """One s3 asset of a caller's SAR item does not fail the item; it is
    refused only if it is read."""
    probed = []

    def probe(href, caller_supplied=False):
        probed.append(href)
        return False

    monkeypatch.setattr(reader_module, "_is_asset_gcp_referenced", probe)
    vv = "https://data.public.test/vv.tif"
    item = stamp_caller_supplied(
        _item(
            {"vv": {"href": vv, "type": GEOTIFF}, **extra},
            collection="sentinel-1-grd",
            properties={"sar:instrument_mode": "IW"},
            shape=(100, 100),
        )
    )

    with SimpleSTACReader(item) as src:
        assert probed == [vv]
        assert src._get_asset_info("vv")["url"] == vv
        with pytest.raises(ProcessParameterInvalid):
            src._get_asset_info(next(iter(extra)))


# ---------------------------------------------------------------------------
# #8: a tile buffer is a number
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("value, expected", [("64", 64.0), ("1e1", 10.0), (3, 3.0)])
def test_tile_buffer_is_returned_as_a_float(value, expected):
    result = _validate_tile_buffer(value, "load_collection")
    assert result == expected
    assert isinstance(result, float)


@pytest.mark.parametrize("value", ["abc", "nan", "1e3", "-1", [1]])
def test_tile_buffer_that_is_not_a_number_in_range_is_refused(value):
    with pytest.raises(ProcessParameterInvalid):
        _validate_tile_buffer(value, "load_collection")


@pytest.fixture
def world(tmp_path, monkeypatch):
    """`load_collection` finds one item over a local world raster, and every
    mosaic read is recorded."""
    path = _geotiff(tmp_path / "world.tif", size=64, bounds=(-180, -90, 180, 90))
    item = pystac.Item(
        id="world",
        geometry={
            "type": "Polygon",
            "coordinates": [
                [[-180, -90], [180, -90], [180, 90], [-180, 90], [-180, -90]]
            ],
        },
        bbox=[-180, -90, 180, 90],
        datetime=datetime(2021, 1, 1, tzinfo=timezone.utc),
        properties={},
    )
    item.add_asset("data", pystac.Asset(href=path))
    monkeypatch.setattr(LoadCollection, "_get_items", lambda *args, **kwargs: [item])

    calls = []
    mosaic_reader = stacapi.mosaic_reader

    def recording(items, reader, bbox, **kwargs):
        calls.append(kwargs)
        return mosaic_reader(items, reader, bbox, **kwargs)

    monkeypatch.setattr(stacapi, "mosaic_reader", recording)
    return calls


@pytest.mark.parametrize("value, expected", [("64", 64.0), ("1e1", 10.0)])
def test_load_collection_reads_a_string_tile_buffer_as_a_number(
    world, max_pixels, value, expected
):
    """A string buffer is the number it spells: ``"64"`` pads 2 x 64 pixels,
    not ``int("6464")``; ``"1e1"`` is 10, not a 500."""
    max_pixels(400 * 400)
    stack = LoadCollection(stac_api=None).load_collection(
        id="world",
        spatial_extent=BoundingBox(west=0, south=0, east=10, north=10, crs=4326),
        bands=["data"],
        width=256,
        height=256,
        tile_buffer=value,
    )
    _ = stack.first
    assert world[-1]["buffer"] == expected


def test_load_stac_reads_a_string_tile_buffer_as_a_number(
    public_names, monkeypatch, max_pixels
):
    """`load_stac` counts ``"1e1"`` as 10 pixels of padding, not a 500."""
    max_pixels(10**6)
    item = pystac.Item.from_dict(
        _item({"B01": {"href": "https://data.public.test/b.tif", "type": GEOTIFF}})
    )
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    reads = []
    monkeypatch.setattr(
        stacapi,
        "mosaic_reader",
        lambda *args, **kwargs: reads.append(kwargs) or ("image", None),
    )

    LoadStac().load_stac(
        url="https://stac.public.test/item.json",
        bands=["B01"],
        width=100,
        height=100,
        tile_buffer="1e1",
    )
    assert reads[-1]["buffer"] == 10.0


# ---------------------------------------------------------------------------
# #10: load_stac, load_url and the tile route keep to the pixel limit
# ---------------------------------------------------------------------------


@pytest.fixture
def no_read(monkeypatch):
    """Fail if `load_stac` builds a read (and so never connects anywhere)."""

    def fail(*args, **kwargs):
        raise AssertionError("no read may be built")

    monkeypatch.setattr(stacapi, "create_tasks", fail)
    monkeypatch.setattr(stacapi, "mosaic_reader", fail)


def _stac_item(href, shape=None) -> pystac.Item:
    return pystac.Item.from_dict(
        _item({"B01": {"href": href, "type": GEOTIFF}}, shape=shape)
    )


def test_load_stac_item_too_large_is_refused_before_any_read(
    public_names, monkeypatch, no_read
):
    item = _stac_item("https://data.public.test/b01.tif")
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)

    with pytest.raises(OutputLimitExceeded):
        LoadStac().load_stac(
            url="https://stac.public.test/item.json",
            spatial_extent=BoundingBox(west=0, south=0, east=1, north=1, crs=4326),
            bands=["B01"],
            width=200000,
            height=200000,
        )


def test_load_stac_item_without_a_size_is_limited_at_its_native_size(
    public_names, monkeypatch, no_read
):
    """Without a width and height, the native size the item gives counts."""
    item = _stac_item("https://data.public.test/b01.tif", shape=(200000, 200000))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)

    with pytest.raises(OutputLimitExceeded):
        LoadStac().load_stac(
            url="https://stac.public.test/item.json",
            spatial_extent=BoundingBox(west=0, south=0, east=1, north=1, crs=4326),
            bands=["B01"],
        )


def test_load_stac_item_without_a_size_reads_at_the_checked_size(
    public_names, monkeypatch
):
    """The read is built at the size that was checked, not left unsized."""
    item = _stac_item("https://data.public.test/b01.tif", shape=(300, 200))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    built = []
    monkeypatch.setattr(
        stacapi, "create_tasks", lambda *args, **kwargs: built.append(kwargs) or []
    )

    LoadStac().load_stac(
        url="https://stac.public.test/item.json",
        spatial_extent=BoundingBox(west=0, south=0, east=1, north=1, crs=4326),
        bands=["B01"],
    )
    assert (built[0]["width"], built[0]["height"]) == (200, 300)


def test_load_stac_item_without_resolution_counts_every_band(
    public_names, monkeypatch, no_read, max_pixels
):
    """A caller's item that gives no resolution cannot make its bands count
    for nothing."""
    max_pixels(1000)
    item = _stac_item("https://data.public.test/b01.tif")
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)

    with pytest.raises(OutputLimitExceeded):
        LoadStac().load_stac(
            url="https://stac.public.test/item.json", bands=["B01"], width=100
        )


def _answer(handler, status, body=b"", headers=()):
    handler.send_response(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    handler.wfile.write(body)


@pytest.fixture
def cog_server(public_names, tmp_path):
    """A loopback server answering range requests for one 64 x 64 GeoTIFF; the
    guard counts it as public. Returns its URL and the ranges it was asked."""
    data = Path(_geotiff(tmp_path / "cog.tif", size=64)).read_bytes()
    ranges = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            first, _, last = self.headers.get("Range", "bytes=0-")[6:].partition("-")
            start = int(first)
            end = min(int(last) if last else len(data) - 1, len(data) - 1)
            ranges.append((start, end))
            _answer(
                self,
                206,
                data[start : end + 1],
                [("Content-Range", f"bytes {start}-{end}/{len(data)}")],
            )

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    public_names.add(server.server_port)
    yield f"http://127.0.0.1:{server.server_port}/cog.tif", ranges
    server.shutdown()
    server.server_close()


def test_load_url_above_the_limit_is_refused(cog_server, max_pixels):
    url, _ = cog_server
    max_pixels(64 * 64 - 1)
    with pytest.raises(OutputLimitExceeded):
        load_url(url)


def test_load_url_within_the_limit_reads(cog_server, max_pixels):
    url, ranges = cog_server
    max_pixels(64 * 64)
    img = load_url(url).first
    assert img.array.shape == (1, 64, 64)
    assert ranges


@pytest.fixture
def bands_cog_server(public_names, tmp_path):
    """``serve(count)``: a loopback server answering range requests for a
    64 x 64 GeoTIFF of ``count`` bands, public for the guard. Returns its URL."""
    started = []

    def serve(count: int) -> str:
        path = tmp_path / f"bands{count}.tif"
        with rasterio.open(
            path,
            "w",
            driver="GTiff",
            width=64,
            height=64,
            count=count,
            dtype="uint8",
            crs="EPSG:4326",
            transform=from_bounds(0, 0, 1, 1, 64, 64),
            tiled=True,
            blockxsize=16,
            blockysize=16,
        ) as dst:
            dst.write(numpy.full((count, 64, 64), 7, dtype="uint8"))
        data = path.read_bytes()

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self):
                first, _, last = self.headers.get("Range", "bytes=0-")[6:].partition(
                    "-"
                )
                start = int(first)
                end = min(int(last) if last else len(data) - 1, len(data) - 1)
                _answer(
                    self,
                    206,
                    data[start : end + 1],
                    [("Content-Range", f"bytes {start}-{end}/{len(data)}")],
                )

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(server)
        public_names.add(server.server_port)
        return f"http://127.0.0.1:{server.server_port}/bands.tif"

    yield serve
    for server in started:
        server.shutdown()
        server.server_close()


def test_load_url_counts_the_raster_bands(bands_cog_server, max_pixels):
    """64 x 64 is within the limit; 200 bands of it are not."""
    max_pixels(10_000)
    with pytest.raises(OutputLimitExceeded):
        _ = load_url(bands_cog_server(200)).first


def _load_stac_caller_asset(monkeypatch, href):
    item = _stac_item(href)
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    return LoadStac().load_stac(
        url="https://stac.public.test/item.json",
        spatial_extent=BoundingBox(west=0, south=0, east=1, north=1, crs=4326),
        bands=["B01"],
        width=64,
        height=64,
    )


def test_load_stac_counts_the_raster_bands_of_a_caller_asset(
    bands_cog_server, max_pixels, monkeypatch
):
    """One requested asset passes the check before the read; its 200 bands
    are counted when it is read."""
    max_pixels(10_000)
    stack = _load_stac_caller_asset(monkeypatch, bands_cog_server(200))
    with pytest.raises(OutputLimitExceeded):
        _ = stack.first


def test_load_stac_reads_a_caller_asset_whose_bands_fit(
    bands_cog_server, max_pixels, monkeypatch
):
    max_pixels(64 * 64 * 2)
    stack = _load_stac_caller_asset(monkeypatch, bands_cog_server(2))
    assert stack.first.array.shape == (2, 64, 64)


def test_a_caller_raster_read_counts_its_bands(bands_cog_server, max_pixels):
    """Every read of a caller's raster, however it is sized, counts its bands;
    a band selection counts only the bands it reads."""
    max_pixels(64 * 64 * 2)
    url = bands_cog_server(3)
    with OpenEOReader(url, caller_supplied=True) as src:
        with pytest.raises(OutputLimitExceeded):
            src.read()
        with pytest.raises(OutputLimitExceeded):
            src.part((0, 0, 1, 1), width=64, height=64)
        with pytest.raises(OutputLimitExceeded):
            src.preview()
        assert src.part((0, 0, 1, 1), indexes=[1, 2], width=64, height=64).count == 2
        assert src.read(expression="b1+b2").count == 1


TILE = "tiles/2/1/1"


def _service(load_node: dict, parameters: Optional[list] = None) -> dict:
    process: dict = {
        "process_graph": {
            "load": load_node,
            "save": {
                "process_id": "save_result",
                "arguments": {"data": {"from_node": "load"}, "format": "png"},
                "result": True,
            },
        }
    }
    if parameters is not None:
        process["parameters"] = parameters
    return {"process": process, "type": "xyz", "configuration": {}}


def _create(client, service) -> str:
    response = client.post("/services", json=service)
    assert response.status_code == 201, response.text
    return response.headers["location"].split("/")[-1]


def _png_size(response) -> tuple:
    with rasterio.open(io.BytesIO(response.content)) as src:
        return src.width, src.height


@pytest.fixture
def stac_world(allow_any_url, tmp_path, monkeypatch):
    """`load_stac` loads one item over a local world raster; every read built
    is recorded."""
    path = _geotiff(tmp_path / "world.tif", size=64, bounds=(-180, -85, 180, 85))
    item = pystac.Item.from_dict(
        {
            **_item({"data": {"href": path, "type": GEOTIFF}}),
            "bbox": [-180, -85, 180, 85],
            "geometry": {
                "type": "Polygon",
                "coordinates": [
                    [[-180, -85], [180, -85], [180, 85], [-180, 85], [-180, -85]]
                ],
            },
        }
    )
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    built = []
    create_tasks = stacapi.create_tasks

    def recording(*args, **kwargs):
        built.append({"bbox": [round(v) for v in args[3]], **kwargs})
        return create_tasks(*args, **kwargs)

    monkeypatch.setattr(stacapi, "create_tasks", recording)
    return built


def _load_stac_node(**extent) -> dict:
    return {
        "process_id": "load_stac",
        "arguments": {
            "url": "https://stac.public.test/item.json",
            "bands": ["data"],
            **extent,
        },
    }


def _assert_read_at_the_tile(response, built):
    assert response.status_code == 200, response.text
    assert _png_size(response) == (256, 256)
    assert (built[-1]["width"], built[-1]["height"]) == (256, 256)
    # Web Mercator bounds of the tile, not the extent of the service.
    assert built[-1]["bbox"] == [-10018754, 0, 0, 10018754]


def test_tile_reads_a_load_stac_service_at_the_tile_size(app_with_auth, stac_world):
    """A `load_stac` node is read at the tile's extent and size, whatever
    extent the service gave."""
    extent = {"west": 0, "south": 0, "east": 1, "north": 1}
    service_id = _create(
        app_with_auth, _service(_load_stac_node(spatial_extent=extent))
    )

    response = app_with_auth.get(f"/services/xyz/{service_id}/{TILE}")

    _assert_read_at_the_tile(response, stac_world)


@pytest.mark.parametrize(
    "extent",
    [{}, {"spatial_extent": {"west": 0, "south": 0, "east": 1, "north": 1}}],
    ids=["no-extent", "literal-extent"],
)
def test_tile_reads_a_stored_load_stac_service_at_the_tile(
    app_with_auth, main_module, stac_world, extent
):
    """A service stored before `load_stac` was rewritten at creation is read
    at the tile too."""
    service_id = main_module.service_store.add_service(
        "test_user", _service(_load_stac_node(**extent))
    )

    response = app_with_auth.get(f"/services/xyz/{service_id}/{TILE}")

    _assert_read_at_the_tile(response, stac_world)


def test_tile_buffer_query_string_spelled_as_an_exponent(app_with_auth, world):
    """``?tile_buffer=1e1`` reaches the process as a string; it reads as 10."""
    service_id = _create(
        app_with_auth,
        _service(
            {
                "process_id": "load_collection",
                "arguments": {
                    "id": "world",
                    "spatial_extent": {"west": 0, "south": 0, "east": 1, "north": 1},
                    "bands": ["data"],
                    "tile_buffer": {"from_parameter": "tile_buffer"},
                },
            },
            [{"name": "tile_buffer", "schema": {}, "default": 0}],
        ),
    )

    response = app_with_auth.get(f"/services/xyz/{service_id}/{TILE}?tile_buffer=1e1")

    assert response.status_code == 200, response.text
    assert world[-1]["buffer"] == 10.0
    assert _png_size(response) == (276, 276)


# ---------------------------------------------------------------------------
# #11: an anonymous tile of a legacy `user_id` graph is a 401
# ---------------------------------------------------------------------------


class HeaderAuth:
    """Authenticate the user named in the bearer token."""

    def validate(self, authorization: str = Header(default=None)) -> User:
        """Return the user, or refuse an anonymous request."""
        if not authorization:
            raise AuthenticationRequired()
        return User(user_id=authorization.split()[-1])

    def validate_optional(
        self, authorization: str = Header(default=None)
    ) -> Optional[User]:
        """Return the user, or None for an anonymous request."""
        return User(user_id=authorization.split()[-1]) if authorization else None


@pytest.fixture
def store_type():
    """One service store is enough here."""
    return "local"


def test_anonymous_tile_of_a_legacy_user_id_graph_is_a_401(
    main_module, monkeypatch, tmp_path
):
    monkeypatch.setattr(
        main_module,
        "tile_store",
        SQLAlchemyTileStore(f"sqlite:///{tmp_path / 'tiles.db'}"),
    )
    app = main_module.create_app()
    auth = HeaderAuth()
    app.dependency_overrides[app.endpoints.auth.validate] = auth.validate
    app.dependency_overrides[app.endpoints.auth.validate_optional] = (
        auth.validate_optional
    )
    client = TestClient(app)
    response = client.post(
        "/services",
        json={
            "process": {
                "process_graph": {
                    "claim": {
                        "process_id": "tile_assignment",
                        "arguments": {
                            "zoom": 12,
                            "x_range": [0, 1],
                            "y_range": [0, 1],
                            "stage": "claim",
                            "store": {"from_parameter": "_openeo_tile_store"},
                            "user_id": {"from_parameter": "_openeo_user"},
                        },
                        "result": True,
                    }
                }
            },
            "type": "xyz",
            "configuration": {"scope": "public"},
        },
        headers={"Authorization": "Bearer alice"},
    )
    assert response.status_code == 201, response.text
    service_id = response.headers["location"].split("/")[-1]

    anonymous = client.get(f"/services/xyz/{service_id}/{TILE}")
    assert anonymous.status_code == 401, anonymous.text

    alice = client.get(
        f"/services/xyz/{service_id}/{TILE}",
        headers={"Authorization": "Bearer alice"},
    )
    assert alice.status_code == 200, alice.text


def test_resolve_user_id_of_no_user_is_none():
    from titiler.openeo.processes.implementations.core import _resolve_special_parameter

    assert _resolve_special_parameter("_openeo_user", None, Optional[str]) is None
