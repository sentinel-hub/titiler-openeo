"""`load_url` and `load_stac` open only public http(s) locations (`urlguard`)."""

import json
import threading
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import numpy
import pystac
import pytest
import rasterio
import requests
from affine import Affine
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from pystac_client.stac_api_io import StacApiIO
from rasterio.crs import CRS
from rasterio.transform import from_origin
from requests.adapters import HTTPAdapter

from titiler.openeo import reader as reader_module
from titiler.openeo import urlguard
from titiler.openeo.errors import ProcessParameterInvalid, STACLoadError
from titiler.openeo.processes.implementations import io as io_module
from titiler.openeo.reader import SimpleSTACReader
from titiler.openeo.stacapi import (
    CallerStacApiIO,
    LoadCollection,
    LoadStac,
    stacApiBackend,
)
from titiler.openeo.urlguard import ITEM_CALLER_SUPPLIED, stamp_caller_supplied

PUBLIC_IP = "93.184.215.14"

BAD_URLS = [
    "/etc/passwd",
    "tiny.tif",
    "file:///etc/passwd",
    "/vsizip//tmp/a.zip/a.tif",
    "/vsicurl/http://169.254.169.254/latest/meta-data/",
    "s3://bucket/a.tif",
    "gs://bucket/a.tif",
    "http://127.0.0.1:8080/a.tif",
    "http://169.254.169.254/latest/meta-data/",
    "http://[::ffff:10.0.0.1]/a.tif",
    "http://internal.test/a.tif",
]

_real_addresses = urlguard._addresses


def _addresses(host, port):
    """``*.public.test`` is public, ``internal.test`` private; literals are real."""
    if host.endswith("public.test"):
        return [PUBLIC_IP]
    if host == "internal.test":
        return ["10.0.0.7"]
    return _real_addresses(host, port)


class Reached(Exception):
    """Raised by a mocked read: the guard let the location through."""


@pytest.fixture(autouse=True)
def _offline(monkeypatch):
    """Mock DNS, and fail any read through pystac's default (unchecked) IO."""
    monkeypatch.setattr(urlguard, "_addresses", _addresses)

    def unchecked_read(self, href):
        raise Reached(href)

    monkeypatch.setattr(
        pystac.stac_io.DefaultStacIO, "read_text_from_href", unchecked_read
    )


def _item_dict(href, stac_version="1.0.0"):
    return {
        "type": "Feature",
        "stac_version": stac_version,
        "id": "item",
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
        },
        "bbox": [0, 0, 1, 1],
        "properties": {"datetime": "2021-01-01T00:00:00Z"},
        "links": [],
        "assets": {"B01": {"href": href, "type": "image/tiff"}},
    }


def _collection_dict(root_href):
    return {
        "type": "Collection",
        "stac_version": "1.0.0",
        "id": "c",
        "description": "d",
        "license": "proprietary",
        "extent": {
            "spatial": {"bbox": [[0, 0, 1, 1]]},
            "temporal": {"interval": [[None, None]]},
        },
        "links": [{"rel": "root", "href": root_href}],
    }


@pytest.fixture
def serve_json(monkeypatch):
    """Answer the requests the HTTP adapter sends: with ``document``, or with
    ``routes[url]`` (a document, or a URL to redirect to), query left out."""
    sent = []

    def install(document=None, routes=None):
        def send(self, request, *args, **kwargs):
            sent.append(request.url)
            answer = routes[request.url.split("?")[0]] if routes else document
            response = requests.Response()
            response.url = request.url
            response.request = request
            if isinstance(answer, str):
                response.status_code = 302
                response.headers["Location"] = answer
                response._content = b""
            else:
                response.status_code = 200
                response._content = json.dumps(answer).encode()
            return response

        monkeypatch.setattr(HTTPAdapter, "send", send)
        return sent

    return install


def _load_stac(url):
    return LoadStac().load_stac(
        url=url,
        spatial_extent=BoundingBox(west=0, south=0, east=1, north=1),
        bands=["B01"],
        width=10,
        height=10,
    )


# ---------------------------------------------------------------------------
# load_url
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", BAD_URLS)
def test_load_url_rejects(monkeypatch, url):
    def open_raster(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(io_module, "open_caller_raster", open_raster)
    with pytest.raises(ProcessParameterInvalid):
        io_module.load_url(url)


def test_load_url_reads_a_public_https_url(monkeypatch):
    opened = []

    def open_raster(url):
        opened.append(url)
        raise Reached

    monkeypatch.setattr(io_module, "open_caller_raster", open_raster)
    with pytest.raises(Reached):
        io_module.load_url("https://data.public.test/a.tif")
    assert opened == ["https://data.public.test/a.tif"]


def _fake_cog_reader(url, **kwargs):
    """Just enough of `COGReader` for `load_url` to build its stack."""
    return nullcontext(
        SimpleNamespace(
            dataset=SimpleNamespace(
                width=10,
                height=10,
                crs=CRS.from_epsg(4326),
                transform=Affine.identity(),
            ),
            bounds=(0.0, 0.0, 1.0, 1.0),
            get_geographic_bounds=lambda crs: (0.0, 0.0, 1.0, 1.0),
        )
    )


def test_load_url_checks_the_href_again_when_it_reads(monkeypatch):
    monkeypatch.setattr(io_module, "open_caller_raster", lambda url: nullcontext())
    monkeypatch.setattr(io_module, "COGReader", _fake_cog_reader)
    stack = io_module.load_url("https://data.public.test/a.tif")
    item = stack.get_source_items(next(iter(stack.keys())))[0]
    assert item["properties"][ITEM_CALLER_SUPPLIED] is True

    # The name now resolves to a private address (DNS rebinding).
    monkeypatch.setattr(urlguard, "_addresses", lambda host, port: ["10.0.0.7"])

    def rasterio_open(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(rasterio, "open", rasterio_open)
    with pytest.raises(ProcessParameterInvalid):
        _ = stack.first


# ---------------------------------------------------------------------------
# load_stac: the URL argument
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("url", BAD_URLS)
def test_load_stac_rejects_url(monkeypatch, url):
    def read_text(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(StacApiIO, "read_text", read_text)
    with pytest.raises(ProcessParameterInvalid):
        _load_stac(url)


def test_load_stac_fetches_a_public_https_url(serve_json, monkeypatch):
    sent = serve_json(_item_dict("https://data.public.test/b01.tif"))
    opened = []

    def rasterio_open(path, *args, **kwargs):
        opened.append(path)
        raise Reached

    monkeypatch.setattr(rasterio, "open", rasterio_open)

    stack = _load_stac("https://stac.public.test/item.json")
    assert sent == ["https://stac.public.test/item.json"]
    item = stack.get_source_items(next(iter(stack.keys())))[0]
    assert item["properties"][ITEM_CALLER_SUPPLIED] is True

    with pytest.raises(Reached):
        _ = stack.first
    assert opened == ["https://data.public.test/b01.tif"]


def test_load_stac_refuses_a_pre_1_0_item(serve_json):
    # pystac would read its collection link through an unchecked StacIO.
    document = _item_dict("https://data.public.test/b01.tif", stac_version="0.8.0")
    document["links"] = [{"rel": "collection", "href": "http://internal.test/c.json"}]
    serve_json(document)
    with pytest.raises(ProcessParameterInvalid):
        _load_stac("https://stac.public.test/item.json")


# ---------------------------------------------------------------------------
# load_stac: the hrefs inside the caller's STAC
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "href",
    [
        "file:///etc/passwd",
        "/vsizip//tmp/a.zip/a.tif",
        "s3://bucket/a.tif",
        "http://169.254.169.254/latest/meta-data/",
        "http://internal.test/a.tif",
    ],
)
def test_load_stac_rejects_asset_hrefs(serve_json, monkeypatch, href):
    serve_json(_item_dict(href))

    def rasterio_open(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(rasterio, "open", rasterio_open)

    stack = _load_stac("https://stac.public.test/item.json")
    with pytest.raises(ProcessParameterInvalid):
        _ = stack.first


@pytest.mark.parametrize("href", ["/etc/passwd", "b01.tif"])
def test_load_stac_resolves_paths_against_the_item_url(serve_json, monkeypatch, href):
    serve_json(_item_dict(href))
    opened = []

    def rasterio_open(path, *args, **kwargs):
        opened.append(path)
        raise Reached

    monkeypatch.setattr(rasterio, "open", rasterio_open)

    stack = _load_stac("https://stac.public.test/items/item.json")
    with pytest.raises(Reached):
        _ = stack.first
    assert opened[0].startswith("https://stac.public.test/")


def test_load_stac_item_root_link_is_never_fetched(serve_json, monkeypatch):
    # pystac resolves a root link through its default StacIO, unchecked,
    # when it transforms hrefs (`Item.to_dict()`).
    document = _item_dict("https://data.public.test/b01.tif")
    document["links"] = [{"rel": "root", "href": "http://169.254.169.254/"}]
    sent = serve_json(document)
    opened = []

    def rasterio_open(path, *args, **kwargs):
        opened.append(path)
        raise Reached

    monkeypatch.setattr(rasterio, "open", rasterio_open)

    stack = _load_stac("https://stac.public.test/item.json")
    with pytest.raises(Reached):
        _ = stack.first
    assert sent == ["https://stac.public.test/item.json"]
    assert opened == ["https://data.public.test/b01.tif"]


def test_load_stac_rejects_an_internal_root_link(serve_json):
    serve_json(_collection_dict("http://169.254.169.254/latest/"))
    with pytest.raises(ProcessParameterInvalid):
        _load_stac("https://stac.public.test/collection.json")


def test_load_stac_delegates_a_caller_catalogue_as_caller_supplied(
    serve_json, monkeypatch
):
    serve_json(_collection_dict("https://stac.public.test/"))
    built = {}

    class FakeLoadCollection:
        def __init__(self, stac_api, **kwargs):
            built["stac_api"] = stac_api

        def load_collection(self, **kwargs):
            return "stack"

    monkeypatch.setattr("titiler.openeo.stacapi.LoadCollection", FakeLoadCollection)
    assert _load_stac("https://stac.public.test/collection.json") == "stack"
    assert built["stac_api"].url == "https://stac.public.test/"
    assert built["stac_api"].caller_supplied is True


def test_caller_catalogue_items_are_stamped(monkeypatch):
    item = pystac.Item.from_dict(_item_dict("s3://bucket/a.tif"))
    backend = stacApiBackend(url="https://stac.public.test/", caller_supplied=True)
    monkeypatch.setattr(stacApiBackend, "get_items", lambda self, **kwargs: [item])

    items = LoadCollection(stac_api=backend)._get_items("c")
    assert items[0].properties[ITEM_CALLER_SUPPLIED] is True


def test_operator_catalogue_items_are_not_stamped(monkeypatch):
    item = pystac.Item.from_dict(_item_dict("s3://bucket/a.tif"))
    backend = stacApiBackend(url="https://stac.operator.example/")
    monkeypatch.setattr(stacApiBackend, "get_items", lambda self, **kwargs: [item])

    items = LoadCollection(stac_api=backend)._get_items("c")
    assert ITEM_CALLER_SUPPLIED not in items[0].properties


@pytest.mark.parametrize(
    "source",
    [
        "/etc/passwd",
        "relative/next.json",
        pystac.Link("next", "http://10.0.0.1/search?page=2"),
        pystac.Link("search", "file:///etc/passwd"),
    ],
)
def test_caller_stac_io_rejects_links_before_reading(source):
    # The parent reads a non-URL href as a local file.
    with pytest.raises(ProcessParameterInvalid):
        CallerStacApiIO().read_text(source)


def test_caller_backend_uses_the_checked_io(serve_json):
    serve_json(
        {
            "type": "Catalog",
            "stac_version": "1.0.0",
            "id": "api",
            "description": "d",
            "links": [],
            "conformsTo": [],
        }
    )
    assert isinstance(
        stacApiBackend(
            url="https://stac.public.test/", caller_supplied=True
        ).client._stac_io,
        CallerStacApiIO,
    )
    assert not isinstance(
        stacApiBackend(url="https://stac.public.test/").client._stac_io,
        CallerStacApiIO,
    )


_API = "https://stac.public.test"


def _api_routes(search_answer):
    """A minimal STAC API whose ``/search`` answers ``search_answer``."""
    return {
        f"{_API}/collections/c": _collection_dict(f"{_API}/"),
        f"{_API}/": {
            "type": "Catalog",
            "stac_version": "1.0.0",
            "id": "api",
            "description": "d",
            "conformsTo": [
                "https://api.stacspec.org/v1.0.0/core",
                "https://api.stacspec.org/v1.0.0/item-search",
                "https://api.stacspec.org/v1.0.0/item-search#fields",
                "https://api.stacspec.org/v1.0.0/item-search#filter",
                "http://www.opengis.net/spec/cql2/1.0/conf/cql2-json",
            ],
            "links": [
                {"rel": "self", "href": f"{_API}/"},
                {"rel": "root", "href": f"{_API}/"},
                {"rel": "search", "href": f"{_API}/search", "method": "POST"},
            ],
        },
        f"{_API}/search": search_answer,
    }


def test_load_stac_checks_asset_hrefs_from_a_caller_api(serve_json, monkeypatch):
    item = _item_dict("s3://bucket/b01.tif")
    item["collection"] = "c"
    sent = serve_json(
        routes=_api_routes(
            {"type": "FeatureCollection", "features": [item], "links": []}
        )
    )

    def rasterio_open(*args, **kwargs):
        raise Reached

    monkeypatch.setattr(rasterio, "open", rasterio_open)

    stack = _load_stac(f"{_API}/collections/c")
    assert f"{_API}/search" in sent
    with pytest.raises(ProcessParameterInvalid):
        _ = stack.first


def test_load_stac_refuses_a_caller_api_redirecting_to_an_internal_host(serve_json):
    sent = serve_json(routes=_api_routes("http://internal.test/search"))
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        _load_stac(f"{_API}/collections/c")
    assert "Cannot open 'http://internal.test/search'" in excinfo.value.message
    assert not any("internal.test" in url for url in sent)


# ---------------------------------------------------------------------------
# Redirects, against a loopback server
# ---------------------------------------------------------------------------


@pytest.fixture
def redirecting_server(monkeypatch):
    """A loopback server: ``/item.json`` is an item, anything else redirects.

    127.0.0.1 counts as public for this test only, so the first request
    passes the check and the redirect is what the test exercises.
    """
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")

    requested = []
    item = json.dumps(_item_dict("https://data.public.test/b01.tif")).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requested.append(self.path)
            if self.path == "/item.json":
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(item)))
                self.end_headers()
                self.wfile.write(item)
            else:
                self.send_response(302)
                self.send_header("Location", self.path.split("?to=", 1)[1])
                self.send_header("Content-Length", "0")
                self.end_headers()

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    def addresses(host, port):
        if host == "127.0.0.1" and port == server.server_port:
            return [PUBLIC_IP]
        return _addresses(host, port)

    monkeypatch.setattr(urlguard, "_addresses", addresses)
    try:
        yield f"http://127.0.0.1:{server.server_port}", requested
    finally:
        server.shutdown()
        server.server_close()


def test_load_stac_follows_a_redirect_to_an_allowed_url(redirecting_server):
    base, requested = redirecting_server
    stack = _load_stac(f"{base}/moved?to={base}/item.json")
    assert stack is not None
    assert requested == ["/moved?to=" + base + "/item.json", "/item.json"]


@pytest.mark.parametrize(
    "target",
    ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:1/item.json"],
)
def test_load_stac_refuses_a_redirect_to_a_rejected_url(redirecting_server, target):
    base, requested = redirecting_server
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        _load_stac(f"{base}/moved?to={target}")
    assert f"Cannot open '{target}'" in excinfo.value.message
    assert requested == [f"/moved?to={target}"]


def test_load_stac_cannot_follow_a_redirect_to_a_file(redirecting_server):
    # requests has no adapter for `file://`.
    base, requested = redirecting_server
    with pytest.raises(STACLoadError) as excinfo:
        _load_stac(f"{base}/moved?to=file:///etc/passwd")
    assert excinfo.value.status_code == 400
    assert requested == ["/moved?to=file:///etc/passwd"]


# ---------------------------------------------------------------------------
# GDAL's reads, against loopback servers
# ---------------------------------------------------------------------------


def _geotiff(tmp_path, value=42, size=8):
    """A GeoTIFF over (0, 0, 1, 1), tiled once it is large enough to be."""
    path = tmp_path / f"{value}.tif"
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
        tiled=size >= 256,
    ) as dst:
        dst.write(numpy.full((1, size, size), value, dtype="uint8"))
    return path


def _vrt(source):
    return f"""<VRTDataset rasterXSize="8" rasterYSize="8">
  <SRS>EPSG:4326</SRS>
  <GeoTransform>0, 0.125, 0, 1, 0, -0.125</GeoTransform>
  <VRTRasterBand dataType="Byte" band="1"><SimpleSource>
    <SourceFilename relativeToVRT="0">{source}</SourceFilename>
    <SourceBand>1</SourceBand>
  </SimpleSource></VRTRasterBand>
</VRTDataset>""".encode()


def _raster_server(routes):
    """A loopback server and the paths it is asked for. A route answers bytes
    (honouring ``Range``) or a URL to redirect to."""
    requested = []

    class Handler(BaseHTTPRequestHandler):
        def do_HEAD(self, body=False):
            requested.append(self.path)
            answer = routes.get(self.path.split("?")[0])
            if answer is None or isinstance(answer, str):
                self.send_response(404 if answer is None else 302)
                if answer is not None:
                    self.send_header("Location", answer)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            start, end, status = 0, len(answer) - 1, 200
            if (rng := self.headers.get("Range", "")).startswith("bytes="):
                first, _, last = rng[6:].partition("-")
                start, status = int(first), 206
                end = min(int(last) if last else end, end)
            self.send_response(status)
            self.send_header("Content-Length", str(end - start + 1))
            if status == 206:
                self.send_header("Content-Range", f"bytes {start}-{end}/{len(answer)}")
            self.end_headers()
            if body:
                self.wfile.write(answer[start : end + 1])

        def do_GET(self):
            self.do_HEAD(body=True)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, requested


@pytest.fixture
def raster_hosts(monkeypatch):
    """``serve(routes, public)`` starts a `_raster_server` and returns its base
    URL and the paths it was asked for. Only a public server's port counts as
    public for the guard; GDAL and requests connect to 127.0.0.1 either way."""
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    public_ports, servers = set(), []

    def addresses(host, port):
        if host == "127.0.0.1" and port in public_ports:
            return [PUBLIC_IP]
        return _addresses(host, port)

    monkeypatch.setattr(urlguard, "_addresses", addresses)

    def serve(routes, public):
        server, requested = _raster_server(routes)
        servers.append(server)
        if public:
            public_ports.add(server.server_port)
        return f"http://127.0.0.1:{server.server_port}", requested

    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MAX_RETRY=0):
        yield serve
    for server in servers:
        server.shutdown()
        server.server_close()


def test_load_url_reads_a_public_geotiff(raster_hosts, tmp_path):
    base, requested = raster_hosts({"/a.tif": _geotiff(tmp_path).read_bytes()}, True)
    stack = io_module.load_url(f"{base}/a.tif?sig=1")
    assert int(stack.first.array.max()) == 42
    # The query string reaches every request, and no sidecar file is asked for.
    assert set(requested) == {"/a.tif?sig=1"}


def test_load_url_follows_a_redirect_to_a_public_host(raster_hosts, tmp_path):
    target, _ = raster_hosts({"/a.tif": _geotiff(tmp_path).read_bytes()}, True)
    base, _ = raster_hosts({"/moved.tif": f"{target}/a.tif"}, True)
    assert int(io_module.load_url(f"{base}/moved.tif").first.array.max()) == 42


def test_load_url_does_not_follow_a_redirect_to_an_internal_host(
    raster_hosts, tmp_path
):
    internal, internal_requested = raster_hosts(
        {"/secret.tif": _geotiff(tmp_path).read_bytes()}, False
    )
    base, _ = raster_hosts({"/a.tif": f"{internal}/secret.tif"}, True)
    with pytest.raises(ProcessParameterInvalid):
        io_module.load_url(f"{base}/a.tif")
    assert internal_requested == []


def _asset_item(href):
    return json.dumps(_item_dict(href)).encode()


def test_load_stac_asset_does_not_follow_a_redirect_to_an_internal_host(
    raster_hosts, tmp_path
):
    internal, internal_requested = raster_hosts(
        {"/secret.tif": _geotiff(tmp_path).read_bytes()}, False
    )
    routes = {"/b01.tif": f"{internal}/secret.tif"}
    base, _ = raster_hosts(routes, True)
    routes["/item.json"] = _asset_item(f"{base}/b01.tif")
    stack = _load_stac(f"{base}/item.json")
    with pytest.raises(ProcessParameterInvalid):
        _ = stack.first
    assert internal_requested == []


@pytest.mark.parametrize("internal", [False, True])
def test_load_url_refuses_a_vrt(raster_hosts, tmp_path, internal):
    """A VRT's sources are opened by GDAL: a local file, or an internal URL."""
    secret = _geotiff(tmp_path)
    internal_base, internal_requested = raster_hosts(
        {"/secret.tif": secret.read_bytes()}, False
    )
    source = f"/vsicurl/{internal_base}/secret.tif" if internal else str(secret)
    base, _ = raster_hosts({"/a.vrt": _vrt(source)}, True)
    with pytest.raises(ProcessParameterInvalid):
        io_module.load_url(f"{base}/a.vrt")
    assert internal_requested == []


def test_load_stac_refuses_a_vrt_asset(raster_hosts, tmp_path):
    internal, internal_requested = raster_hosts(
        {"/secret.tif": _geotiff(tmp_path).read_bytes()}, False
    )
    routes = {"/b01.vrt": _vrt(f"/vsicurl/{internal}/secret.tif")}
    base, _ = raster_hosts(routes, True)
    routes["/item.json"] = _asset_item(f"{base}/b01.vrt")
    stack = _load_stac(f"{base}/item.json")
    with pytest.raises(ProcessParameterInvalid, match="only GTiff"):
        _ = stack.first
    assert internal_requested == []


def test_load_stac_reads_two_large_caller_assets(raster_hosts, tmp_path):
    # Larger than the opener's buffer, so reads seek across range requests.
    routes = {
        "/b01.tif": _geotiff(tmp_path, 42, size=1024).read_bytes(),
        "/b02.tif": _geotiff(tmp_path, 7, size=1024).read_bytes(),
    }
    base, requested = raster_hosts(routes, True)
    document = _item_dict(f"{base}/b01.tif")
    document["assets"]["B02"] = {"href": f"{base}/b02.tif", "type": "image/tiff"}
    routes["/item.json"] = json.dumps(document).encode()

    stack = LoadStac().load_stac(
        url=f"{base}/item.json",
        spatial_extent=BoundingBox(west=0, south=0, east=1, north=1),
        bands=["B01", "B02"],
        width=64,
        height=64,
    )
    data = stack.first.array
    assert (int(data[0].min()), int(data[0].max())) == (42, 42)
    assert (int(data[1].min()), int(data[1].max())) == (7, 7)
    assert {path for path in requested if path != "/item.json"} == {
        "/b01.tif",
        "/b02.tif",
    }


def test_checked_fetcher_does_not_follow_a_redirect_to_an_internal_host(
    raster_hosts,
):
    internal, internal_requested = raster_hosts({"/a.xml": b"<a/>"}, False)
    base, _ = raster_hosts({"/moved.xml": f"{internal}/a.xml", "/b.xml": b"<b/>"}, True)
    assert urlguard.CheckedFetcher().fetch(f"{base}/b.xml") == b"<b/>"
    with pytest.raises(ProcessParameterInvalid):
        urlguard.CheckedFetcher().fetch(f"{base}/moved.xml")
    assert internal_requested == []


def _s1_document(caller_supplied):
    document = _item_dict("https://data.public.test/vv.tif")
    document["collection"] = "sentinel-1-grd"
    document["assets"] = {
        "vv": {
            "href": "https://data.public.test/vv.tif",
            "type": "image/tiff; application=geotiff; profile=cloud-optimized",
            "roles": ["data"],
        },
        "schema-noise-vv": {
            "href": "https://data.public.test/noise-vv.xml",
            "type": "application/xml",
            "roles": ["metadata"],
        },
    }
    return stamp_caller_supplied(document) if caller_supplied else document


def test_caller_items_fetch_through_the_checked_fetcher():
    with SimpleSTACReader(pystac.Item.from_dict(_s1_document(True))) as src:
        assert isinstance(src.band_source_fetcher, urlguard.CheckedFetcher)
    with SimpleSTACReader(pystac.Item.from_dict(_s1_document(False))) as src:
        assert src.band_source_fetcher is None


def test_caller_items_offer_no_band_that_opens_a_sibling_raster():
    # `vv_noise_lut` opens the `vv` measurement for its GCPs, outside
    # `open_caller_raster`.
    with SimpleSTACReader(pystac.Item.from_dict(_s1_document(False))) as src:
        assert "vv_noise_lut" in src._derived_bands
    with SimpleSTACReader(pystac.Item.from_dict(_s1_document(True))) as src:
        assert "vv_noise_lut" not in src._derived_bands


def test_open_caller_raster_refuses_a_non_url_href():
    with pytest.raises(ProcessParameterInvalid):
        urlguard.open_caller_raster("/etc/passwd")


def test_sar_header_probe_opens_a_caller_asset_as_a_caller_raster(monkeypatch):
    # A caller marks an item as SAR to make the reader open its assets early.
    document = stamp_caller_supplied(_item_dict("https://data.public.test/a.vrt"))
    document["properties"]["sar:instrument_mode"] = "IW"
    opened = []

    def open_raster(href):
        opened.append(href)
        raise Reached

    monkeypatch.setattr(reader_module, "open_caller_raster", open_raster)
    item = pystac.Item.from_dict(document)
    assert not reader_module._item_has_untrustworthy_proj(item, ["B01"])
    assert opened == ["https://data.public.test/a.vrt"]


# ---------------------------------------------------------------------------
# Through the API
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "process_id, arguments",
    [
        ("load_url", {"url": "file:///etc/passwd", "format": "GTiff"}),
        ("load_stac", {"url": "s3://bucket/item.json"}),
    ],
)
def test_result_answers_400(app_with_auth, process_id, arguments):
    process_graph = {
        "process": {
            "process_graph": {
                "load": {
                    "process_id": process_id,
                    "arguments": arguments,
                    "result": True,
                }
            }
        }
    }
    response = app_with_auth.post("/result", json=process_graph)
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "ProcessParameterInvalid"
