"""What `load_url` and `load_stac` open, read, retry and count for a caller.

Loopback servers stand in for the caller's hosts; names are resolved by a mock.
The URL policy itself is tested in test_url_guard.py.
"""

import datetime
import io
import ipaddress
import json
import socket
import ssl
import threading
import time
import urllib.request
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

import numpy
import pystac
import pytest
import rasterio
import requests
import urllib3.util.connection
import urllib3.util.retry
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from pystac_client.exceptions import APIError
from rasterio.crs import CRS
from rasterio.errors import RasterioIOError
from rasterio.transform import from_bounds
from rio_tiler.io.base import BaseReader

from titiler.openeo import reader as reader_module
from titiler.openeo import stacapi, urlguard
from titiler.openeo.errors import (
    FormatUnsuitable,
    NoDataAvailable,
    OutputLimitExceeded,
    ProcessParameterInvalid,
    STACLoadError,
)
from titiler.openeo.processes.implementations import io as io_module
from titiler.openeo.processes.implementations.formats import encode
from titiler.openeo.processes.implementations.vector_model import VectorCube
from titiler.openeo.reader import OpenEOReader, SimpleSTACReader, caller_pixel_budget
from titiler.openeo.signing import ITEM_SIGNER_KEY, signer_for_item
from titiler.openeo.stacapi import (
    CallerStacApiIO,
    LoadCollection,
    LoadStac,
    stacApiBackend,
)
from titiler.openeo.urlguard import (
    ITEM_CALLER_SUPPLIED,
    PermanentReadError,
    stamp_caller_supplied,
)

PUBLIC_IP = "93.184.215.14"
OTHER_PUBLIC_IP = "93.184.215.15"
GEOTIFF = "image/tiff; application=geotiff"
ZARR = "application/vnd+zarr"
SECRET = "sig=s3cret"
LATE = 1 << 19  # Past the opener's first buffered read.
EXTENT = BoundingBox(west=0, south=0, east=1, north=1, crs=4326)
TILE = "tiles/2/1/1"
FIXTURES = Path(__file__).parent / "fixtures" / "sentinel2"
BAD_URLS = [
    "/etc/passwd",
    "file:///etc/passwd",
    "/vsicurl/http://169.254.169.254/latest/meta-data/",
    "s3://bucket/a.tif",
    "http://127.0.0.1:8080/a.tif",
    "http://169.254.169.254/latest/meta-data/",
    "http://internal.test/a.tif",
    "http://[::ffff:10.0.0.1]/a.tif",
]
CONFORMS_TO = [
    "https://api.stacspec.org/v1.0.0/core",
    "https://api.stacspec.org/v1.0.0/collections",
    "https://api.stacspec.org/v1.0.0/item-search",
]


class Reached(Exception):
    """Raised by a mocked read: the guard let the location through."""


def _is_literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


# --- Fixtures and builders


@pytest.fixture(autouse=True)
def net(monkeypatch):
    """No proxy, no real DNS, no connection off the machine, and no read
    through pystac's unchecked IO. ``*.public.test`` and the loopback ports in
    ``net.ports`` are public; ``internal.test`` is private; other names fail."""
    for scheme in ("HTTP", "HTTPS", "ALL"):
        monkeypatch.delenv(f"{scheme}_PROXY", raising=False)
        monkeypatch.delenv(f"{scheme.lower()}_proxy", raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1")
    real_getaddrinfo, connect = socket.getaddrinfo, socket.socket.connect
    state = SimpleNamespace(ports=set(), unchecked=[])

    def getaddrinfo(host, *args, **kwargs):
        if not _is_literal(host):
            raise socket.gaierror(f"no real DNS in tests: {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    def loopback_connect(self, address):
        if isinstance(address, tuple) and address[0] not in ("127.0.0.1", "::1"):
            raise ConnectionRefusedError(f"tests connect only to loopback: {address}")
        return connect(self, address)

    def addresses(host, port):
        if host.endswith("public.test") or (
            host == "127.0.0.1" and port in state.ports
        ):
            return [PUBLIC_IP]
        if host == "internal.test":
            return ["10.0.0.7"]
        return [host] if _is_literal(host) else []

    default_read = pystac.stac_io.DefaultStacIO.read_text_from_href

    def unchecked_read(self, href):
        state.unchecked.append(href)
        return default_read(self, href)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)
    monkeypatch.setattr(socket.socket, "connect", loopback_connect)
    monkeypatch.setattr(urlguard, "_addresses", addresses)
    monkeypatch.setattr(
        pystac.stac_io.DefaultStacIO, "read_text_from_href", unchecked_read
    )
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR", GDAL_HTTP_MAX_RETRY=0):
        yield state
    assert state.unchecked == [], "an href was read without the URL check"


@pytest.fixture
def serve(net):
    """``serve(handle, public=True, tls=None)`` starts a loopback server whose
    every request ``handle(handler)`` answers; returns its base URL and the
    handlers it saw (``command``, ``path``, ``headers``, ``body``)."""
    servers = []

    def start(handle, public=True, tls=None):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def _go(self):
                self.body = self.rfile.read(int(self.headers.get("Content-Length", 0)))
                seen.append(
                    SimpleNamespace(
                        **{
                            k: getattr(self, k)
                            for k in ("command", "path", "headers", "body")
                        }
                    )
                )
                handle(self)

            do_GET = do_HEAD = do_POST = _go

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        if tls is not None:
            server.socket = tls.wrap_socket(server.socket, server_side=True)
        Handler.base = f"http://127.0.0.1:{server.server_port}"
        threading.Thread(target=server.serve_forever, daemon=True).start()
        servers.append(server)
        if public:
            net.ports.add(server.server_port)
        return Handler.base, seen

    yield start
    for server in servers:
        server.shutdown()
        server.server_close()


def answer(handler, status=200, body=b"", headers=()):
    handler.send_response(status)
    for name, value in headers:
        handler.send_header(name, value)
    handler.send_header("Content-Length", str(len(body)))
    handler.end_headers()
    if handler.command != "HEAD":
        handler.wfile.write(body)


def ranged(data, late=None):
    """Answer ``data`` with range requests; ``late`` answers a request that
    starts past `LATE` instead."""

    def handle(handler):
        if not (spec := handler.headers.get("Range", "")):
            return answer(handler, 200, data)
        first, _, last = spec[6:].partition("-")
        start = int(first)
        if late is not None and start >= LATE:
            return late(handler)
        end = min(int(last) if last else len(data) - 1, len(data) - 1)
        content_range = f"bytes {start}-{end}/{len(data)}"
        answer(handler, 206, data[start : end + 1], [("Content-Range", content_range)])

    return handle


def routes(table):
    """Answer ``table[path]``: a document (JSON), bytes (ranged), a URL to
    redirect to, or a callable of (base URL, request body) giving one."""

    def handle(handler):
        value = table.get(handler.path.split("?")[0])
        if callable(value):
            value = value(
                handler.base, json.loads(handler.body) if handler.body else None
            )
        if value is None:
            return answer(handler, 404)
        if isinstance(value, bytes):
            return ranged(value)(handler)
        if isinstance(value, str):
            return answer(handler, 302, headers=[("Location", value)])
        answer(
            handler,
            200,
            json.dumps(value).encode(),
            [("Content-Type", "application/json")],
        )

    return handle


def trickle(handler, head=b""):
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


def late_refusal(handler):
    location = f"http://10.0.0.7/a.tif?{SECRET}"
    answer(handler, 302, headers=[("Location", location)])


@pytest.fixture
def opened(monkeypatch):
    """The paths handed to `rasterio.open`, which then raises `Reached`."""
    paths = []

    def fake(path, *args, **kwargs):
        paths.append(path)
        raise Reached

    monkeypatch.setattr(rasterio, "open", fake)
    return paths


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


@pytest.fixture
def store_type():
    return "local"


def geotiff(path, size=64, count=1, value=7, bounds=(0, 0, 1, 1), block=16) -> str:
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
        blockxsize=block,
        blockysize=block,
    ) as dst:
        dst.write(numpy.full((count, size, size), value, dtype="uint8"))
    return str(path)


@pytest.fixture
def big_cog(tmp_path):
    """A tiled, uncompressed GeoTIFF larger than `LATE`, as bytes."""
    path = geotiff(tmp_path / "big.tif", size=1024, value=42, block=256)
    return Path(path).read_bytes()


@pytest.fixture
def cog_url(serve, tmp_path):
    """``cog_url(count)``: the URL of a public 64 x 64 GeoTIFF of ``count`` bands."""

    def make(count=1):
        data = Path(geotiff(tmp_path / f"{count}.tif", count=count)).read_bytes()
        return f"{serve(ranged(data))[0]}/cog.tif"

    return make


def stac_item(
    assets=None,
    *,
    href="https://data.public.test/b01.tif",
    collection="c",
    version="1.0.0",
    links=(),
    properties=None,
    shape=None,
    item_id="item",
) -> dict:
    """A STAC item dict over [0, 0, 1, 1]; ``shape`` adds `proj:*`."""
    props = {"datetime": "2021-01-01T00:00:00Z", **(properties or {})}
    extensions = []
    if shape is not None:
        extensions = ["https://stac-extensions.github.io/projection/v1.1.0/schema.json"]
        props.update(
            {
                "proj:epsg": 4326,
                "proj:shape": list(shape),
                "proj:transform": [1 / shape[1], 0, 0, 0, -1 / shape[0], 1],
            }
        )
    return {
        "type": "Feature",
        "stac_version": version,
        "stac_extensions": extensions,
        "id": item_id,
        "collection": collection,
        "bbox": [0, 0, 1, 1],
        "geometry": {
            "type": "Polygon",
            "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
        },
        "properties": props,
        "assets": assets or {"B01": {"href": href, "type": GEOTIFF}},
        "links": list(links),
    }


def collection_doc(root_href):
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


def api(root_href="{base}/api/", search=None, children=(), conforms_to=CONFORMS_TO):
    """Routes of a STAC API at ``/api/`` with root link ``root_href`` and child
    links ``children`` (``{base}`` is the server's URL), whose search answers
    ``search``."""
    return {
        "/collection.json": lambda base, body: collection_doc(f"{base}/api/"),
        "/api/": lambda base, body: {
            "type": "Catalog",
            "stac_version": "1.0.0",
            "id": "api",
            "description": "d",
            "conformsTo": conforms_to,
            "links": [
                {"rel": "self", "href": f"{base}/api/"},
                {"rel": "root", "href": root_href.format(base=base)},
                *({"rel": "child", "href": c.format(base=base)} for c in children),
                {"rel": "data", "href": f"{base}/api/collections"},
                {
                    "rel": "search",
                    "href": f"{base}/api/search",
                    "type": "application/geo+json",
                    "method": "POST",
                },
            ],
        },
        "/api/collections/c": lambda base, body: collection_doc(f"{base}/api/"),
        "/api/search": search
        or {"type": "FeatureCollection", "features": [], "links": []},
    }


def search_of(*features):
    return {"type": "FeatureCollection", "features": list(features), "links": []}


def load_stac(url="https://stac.public.test/item.json", **kwargs):
    return LoadStac().load_stac(
        url=url,
        **{
            "spatial_extent": EXTENT,
            "bands": ["B01"],
            "width": 64,
            "height": 64,
            **kwargs,
        },
    )


def stack_of(monkeypatch, entry, url):
    """The stack ``entry`` ("load_url" or "load_stac") builds for the raster at
    ``url``."""
    if entry == "load_url":
        return io_module.load_url(url)
    item = pystac.Item.from_dict(stac_item(href=url))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, u: item)
    return load_stac()


def read(monkeypatch, entry, url):
    """Read ``url`` through ``entry``: a stack's first image, or fetched bytes."""
    if entry == "fetcher":
        return urlguard.CheckedFetcher().fetch(url)
    return stack_of(monkeypatch, entry, url).first


def process(node, fmt="GTiff", parameters=None):
    body = {
        "process_graph": {
            "load": node,
            "save": {
                "process_id": "save_result",
                "arguments": {"data": {"from_node": "load"}, "format": fmt},
                "result": True,
            },
        }
    }
    if parameters is not None:
        body["parameters"] = parameters
    return body


def load_stac_node(**arguments):
    return {"process_id": "load_stac", "arguments": arguments}


def create_service(client, node, parameters=None) -> str:
    service = {"process": process(node, "png", parameters), "type": "xyz"}
    response = client.post("/services", json={**service, "configuration": {}})
    assert response.status_code == 201, response.text
    return response.headers["location"].split("/")[-1]


# --- The URL, and the hrefs inside the caller's STAC, are checked


@pytest.mark.parametrize("url", BAD_URLS)
@pytest.mark.parametrize("entry", ["load_url", "load_stac", "opener"])
def test_a_rejected_url_is_refused_before_anything_opens_it(monkeypatch, entry, url):
    monkeypatch.setattr(io_module, "open_caller_raster", lambda *a: pytest.fail())
    monkeypatch.setattr(stacapi.StacApiIO, "read_text", lambda *a, **k: pytest.fail())
    with pytest.raises(ProcessParameterInvalid):
        if entry == "opener":
            urlguard.open_caller_raster(url)
        else:
            stack_of(monkeypatch, entry, url) if entry == "load_url" else load_stac(url)


def test_load_url_checks_the_href_again_when_it_reads(monkeypatch, cog_url):
    stack = io_module.load_url(cog_url())
    # The name now resolves to a private address (DNS rebinding).
    monkeypatch.setattr(urlguard, "_addresses", lambda host, port: ["10.0.0.7"])
    monkeypatch.setattr(rasterio, "open", lambda *a, **k: pytest.fail())
    with pytest.raises(ProcessParameterInvalid):
        _ = stack.first


@pytest.mark.parametrize("signer_key", ["", "deployment-signer"])
def test_load_url_items_carry_the_deployments_signer_key(
    monkeypatch, cog_url, signer_key
):
    monkeypatch.setenv("TITILER_OPENEO_ASSET_SIGNER", signer_key)
    monkeypatch.setattr(io_module, "get_signer", lambda key: None)
    stack = io_module.load_url(cog_url())
    item = stack.get_source_items(next(iter(stack.keys())))[0]
    assert item["properties"].get(ITEM_SIGNER_KEY) == (signer_key or None)
    assert item["properties"][ITEM_CALLER_SUPPLIED] is True


def test_load_stac_refuses_a_pre_1_0_item(serve):
    links = [{"rel": "collection", "href": "http://10.0.0.7/c.json"}]
    base, _ = serve(routes({"/item.json": stac_item(version="0.8.0", links=links)}))
    with pytest.raises(ProcessParameterInvalid):
        load_stac(f"{base}/item.json")


def test_load_stac_fetches_a_public_url_and_never_its_root_link(serve, opened):
    document = stac_item(links=[{"rel": "root", "href": "http://169.254.169.254/"}])
    base, seen = serve(routes({"/item.json": document}))
    stack = load_stac(f"{base}/item.json")
    item = stack.get_source_items(next(iter(stack.keys())))[0]
    assert item["properties"][ITEM_CALLER_SUPPLIED] is True
    with pytest.raises(Reached):
        _ = stack.first
    assert [s.path for s in seen] == ["/item.json"]
    assert opened == ["https://data.public.test/b01.tif"]


@pytest.mark.parametrize("href", BAD_URLS[1:4] + BAD_URLS[5:])
def test_load_stac_rejects_asset_hrefs(serve, opened, href):
    base, _ = serve(routes({"/item.json": stac_item(href=href)}))
    stack = load_stac(f"{base}/item.json")
    with pytest.raises(ProcessParameterInvalid):
        _ = stack.first


@pytest.mark.parametrize("href", ["/etc/passwd", "b01.tif"])
def test_load_stac_resolves_paths_against_the_item_url(serve, opened, href):
    base, _ = serve(routes({"/items/item.json": stac_item(href=href)}))
    with pytest.raises(Reached):
        _ = load_stac(f"{base}/items/item.json").first
    assert opened[0].startswith(base)


def test_load_stac_rejects_an_internal_root_link(serve):
    document = collection_doc("http://169.254.169.254/latest/")
    base, _ = serve(routes({"/collection.json": document}))
    with pytest.raises(ProcessParameterInvalid):
        load_stac(f"{base}/collection.json")


def test_load_stac_delegates_a_caller_catalogue_as_caller_supplied(serve, monkeypatch):
    base, _ = serve(routes({"/collection.json": lambda b, _: collection_doc(f"{b}/")}))
    built = {}

    class FakeLoadCollection:
        def __init__(self, stac_api, **kwargs):
            built["stac_api"] = stac_api

        def load_collection(self, **kwargs):
            return "stack"

    monkeypatch.setattr("titiler.openeo.stacapi.LoadCollection", FakeLoadCollection)
    assert load_stac(f"{base}/collection.json") == "stack"
    assert built["stac_api"].url == f"{base}/"
    assert built["stac_api"].caller_supplied is True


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


def test_caller_backend_uses_the_checked_io(serve):
    catalog = {"type": "Catalog", "stac_version": "1.0.0", "id": "a", "links": []}
    base, _ = serve(routes({"/": {**catalog, "description": "d", "conformsTo": []}}))
    caller = stacApiBackend(url=f"{base}/", caller_supplied=True)
    assert isinstance(caller.client._stac_io, CallerStacApiIO)
    assert not isinstance(
        stacApiBackend(url=f"{base}/").client._stac_io, CallerStacApiIO
    )


def test_load_stac_checks_asset_hrefs_from_a_caller_api(serve, opened):
    item = stac_item(href="s3://bucket/b01.tif")
    base, seen = serve(routes(api(search=search_of(item))))
    stack = load_stac(f"{base}/collection.json")
    assert "/api/search" in [s.path for s in seen]
    with pytest.raises(ProcessParameterInvalid):
        _ = stack.first


def test_load_stac_refuses_a_caller_api_redirecting_to_an_internal_host(serve):
    internal, internal_seen = serve(routes({}), public=False)
    base, _ = serve(routes(api(search=f"{internal}/search")))
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        load_stac(f"{base}/collection.json")
    assert f"Cannot open '{internal}/search'" in excinfo.value.message
    assert internal_seen == []


@pytest.mark.parametrize(
    "target",
    ["http://169.254.169.254/latest/meta-data/", "http://127.0.0.1:1/item.json"],
)
def test_load_stac_refuses_a_redirect_to_a_rejected_url(serve, target):
    base, seen = serve(routes({"/moved": target}))
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        load_stac(f"{base}/moved")
    assert f"Cannot open '{target}'" in excinfo.value.message
    assert [s.path for s in seen] == ["/moved"]


def test_load_stac_follows_a_redirect_to_an_allowed_url(serve):
    table = {"/moved": lambda b, _: f"{b}/item.json", "/item.json": stac_item()}
    base, seen = serve(routes(table))
    assert load_stac(f"{base}/moved") is not None
    assert [s.path for s in seen] == ["/moved", "/item.json"]


def test_load_stac_cannot_follow_a_redirect_to_a_file(serve):
    # requests has no adapter for `file://`.
    base, seen = serve(routes({"/moved": "file:///etc/passwd"}))
    with pytest.raises(STACLoadError) as excinfo:
        load_stac(f"{base}/moved")
    assert excinfo.value.status_code == 400
    assert [s.path for s in seen] == ["/moved"]


@pytest.mark.parametrize(
    "process_id, arguments",
    [
        ("load_url", {"url": "file:///etc/passwd", "format": "GTiff"}),
        ("load_stac", {"url": "s3://bucket/item.json"}),
    ],
)
def test_result_answers_400(app_with_auth, process_id, arguments):
    node = {"process_id": process_id, "arguments": arguments}
    response = app_with_auth.post("/result", json={"process": process(node)})
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "ProcessParameterInvalid"


# --- GDAL and requests reads: redirects, VRTs, the checked opener


def test_load_url_reads_a_public_geotiff_and_follows_a_redirect_to_a_public_host(
    serve, tmp_path
):
    data = Path(geotiff(tmp_path / "a.tif", value=42)).read_bytes()
    base, seen = serve(ranged(data))
    assert int(io_module.load_url(f"{base}/a.tif?sig=1").first.array.max()) == 42
    # The query string reaches every request, and no sidecar file is asked for.
    assert {s.path for s in seen} == {"/a.tif?sig=1"}
    moved, _ = serve(routes({"/moved.tif": f"{base}/a.tif"}))
    assert int(io_module.load_url(f"{moved}/moved.tif").first.array.max()) == 42


@pytest.mark.parametrize("entry", ["load_url", "load_stac", "fetcher"])
def test_a_redirect_to_an_internal_host_is_not_followed(
    serve, monkeypatch, big_cog, entry
):
    internal, internal_seen = serve(ranged(big_cog), public=False)
    base, _ = serve(routes({"/a.tif": f"{internal}/secret.tif"}))
    with pytest.raises(ProcessParameterInvalid):
        read(monkeypatch, entry, f"{base}/a.tif")
    assert internal_seen == []


@pytest.mark.parametrize("entry", ["load_url", "load_stac"])
@pytest.mark.parametrize("internal", [False, True])
def test_a_vrt_is_refused(serve, monkeypatch, tmp_path, entry, internal):
    """A VRT's sources are opened by GDAL: a local file, or an internal URL."""
    secret = geotiff(tmp_path / "secret.tif")
    internal_base, internal_seen = serve(
        ranged(Path(secret).read_bytes()), public=False
    )
    source = f"/vsicurl/{internal_base}/secret.tif" if internal else secret
    vrt = f"""<VRTDataset rasterXSize="64" rasterYSize="64">
  <VRTRasterBand dataType="Byte" band="1"><SimpleSource>
    <SourceFilename relativeToVRT="0">{source}</SourceFilename>
    <SourceBand>1</SourceBand>
  </SimpleSource></VRTRasterBand>
</VRTDataset>""".encode()
    base, _ = serve(routes({"/a.vrt": vrt}))
    with pytest.raises(ProcessParameterInvalid, match="only GTiff"):
        read(monkeypatch, entry, f"{base}/a.vrt")
    assert internal_seen == []


def test_load_stac_reads_two_large_caller_assets(serve, tmp_path):
    # Larger than the opener's buffer, so reads seek across range requests.
    table = {
        f"/b0{n}.tif": Path(geotiff(tmp_path / f"{n}.tif", 1024, value=v, block=256))
        for n, v in ((1, 42), (2, 7))
    }
    table = {path: file.read_bytes() for path, file in table.items()}
    base, seen = serve(routes(table))
    assets = {f"B0{n}": {"href": f"{base}/b0{n}.tif", "type": GEOTIFF} for n in (1, 2)}
    table["/item.json"] = json.dumps(stac_item(assets)).encode()
    data = load_stac(f"{base}/item.json", bands=["B01", "B02"]).first.array
    assert [(int(band.min()), int(band.max())) for band in data] == [(42, 42), (7, 7)]
    assert {s.path for s in seen} - {"/item.json"} == {"/b01.tif", "/b02.tif"}


def test_range_requests_ask_for_no_content_encoding(serve, big_cog):
    base, seen = serve(ranged(big_cog))
    assert int(io_module.load_url(f"{base}/a.tif").first.array.max()) == 42
    assert {s.headers["Accept-Encoding"] for s in seen} == {"identity"}


# --- One lookup per request, connect to a vetted address, no proxy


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


def test_each_redirect_hop_is_looked_up_once_and_connected_to_as_vetted(
    serve, monkeypatch, connects
):
    def handle(handler):
        if handler.path == "/moved":
            location = f"http://b.public.test:{handler.server.server_port}/a"
            return answer(handler, 302, headers=[("Location", location)])
        answer(handler, 200, b"ok")

    base, seen = serve(handle)
    port = int(base.rsplit(":", 1)[1])
    lookups = _rebinding(
        monkeypatch, {"a.public.test": PUBLIC_IP, "b.public.test": OTHER_PUBLIC_IP}
    )
    response = urlguard._checked_session().get(
        f"http://a.public.test:{port}/moved", timeout=5
    )
    assert response.content == b"ok"
    assert lookups == ["a.public.test", "b.public.test"]
    assert connects == [(PUBLIC_IP, port), (OTHER_PUBLIC_IP, port)]
    assert [s.headers["Host"] for s in seen] == [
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
    pem = tmp_path / "cert.pem"
    pem.write_bytes(
        certificate.public_bytes(serialization.Encoding.PEM)
        + key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem)
    return context, str(pem)


@pytest.mark.parametrize("certificate_name", ["tls.public.test", "other.public.test"])
def test_https_keeps_the_host_name_for_sni_and_the_certificate(
    serve, monkeypatch, connects, tmp_path, certificate_name
):
    context, trusted = _tls_context(tmp_path, certificate_name)
    server_names = []
    context.sni_callback = lambda sock, name, ctx: server_names.append(name)
    base, _ = serve(lambda handler: answer(handler, 200, b"ok"), tls=context)
    port = int(base.rsplit(":", 1)[1])
    lookups = _rebinding(monkeypatch, {"tls.public.test": PUBLIC_IP})
    get = urlguard._checked_session().get
    url = f"https://tls.public.test:{port}/a"
    if certificate_name == "tls.public.test":
        assert get(url, verify=trusted, timeout=5).content == b"ok"
    else:
        with pytest.raises(requests.exceptions.SSLError):
            get(url, verify=trusted, timeout=5)
    assert lookups == ["tls.public.test"]
    assert connects == [(PUBLIC_IP, port)]
    assert server_names == ["tls.public.test"]


def test_caller_requests_use_no_proxy(serve, monkeypatch):
    origin, origin_seen = serve(lambda handler: answer(handler, 200, b"origin"))
    proxy, proxy_seen = serve(lambda handler: answer(handler, 200, b"proxy"))
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, proxy)
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)

    assert urlguard.CheckedFetcher().fetch(f"{origin}/a") == b"origin"
    session = urlguard._checked_session()
    assert session.get(f"{origin}/a", proxies={"http": proxy}).content == b"origin"
    assert len(origin_seen) == 2
    assert proxy_seen == []
    assert session.trust_env is False
    assert CallerStacApiIO().session.trust_env is False


# --- Refusals, transport errors and retries while a raster is read


def test_range_reader_records_an_error_instead_of_raising(serve):
    base, _ = serve(ranged(bytes(LATE + 10), late=late_refusal))
    errors = []
    reader = urlguard._RangeReader(urlguard._checked_session(), f"{base}/a", errors)
    reader.seek(LATE)
    # An exception raised into GDAL can abort the process.
    assert reader.readinto(bytearray(4)) == 0
    assert len(errors) == 1
    assert isinstance(errors[0], ProcessParameterInvalid)


@pytest.mark.parametrize("late", [False, True])
@pytest.mark.parametrize(
    "location",
    [
        "file:///etc/passwd",
        "s3://bucket/a.tif",
        "http://[::1",
        f"http://10.0.0.7/a.tif?{SECRET}",
    ],
)
def test_a_refusal_is_a_400_that_names_no_href_and_is_not_retried(
    serve, sleeps, big_cog, location, late
):
    def redirect(handler):
        answer(handler, 302, headers=[("Location", location)])

    base, _ = serve(ranged(big_cog, late=redirect) if late else redirect)
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        _ = io_module.load_url(f"{base}/a.tif?{SECRET}").first
    assert "not a public http(s) URL" in excinfo.value.message
    assert SECRET not in excinfo.value.message
    assert sleeps == []
    if not late:
        with pytest.raises(ProcessParameterInvalid):
            urlguard.CheckedFetcher().fetch(f"{base}/a.xml")


@pytest.mark.parametrize("status", [400, 403, 404, 410])
def test_a_client_error_after_the_open_is_not_retried(serve, big_cog, sleeps, status):
    base, _ = serve(ranged(big_cog, late=lambda h: answer(h, status)))
    stack = io_module.load_url(f"{base}/a.tif?{SECRET}")
    with pytest.raises(PermanentReadError) as excinfo:
        _ = stack.first
    assert isinstance(excinfo.value, RasterioIOError)
    assert str(excinfo.value) == f"Cannot read a caller-supplied raster: HTTP {status}."
    assert sleeps == []


@pytest.mark.parametrize("status", [408, 429, 500, 503])
def test_a_server_error_or_a_wait_after_the_open_is_retried_and_names_no_href(
    serve, big_cog, sleeps, status
):
    base, _ = serve(ranged(big_cog, late=lambda h: answer(h, status)))
    stack = io_module.load_url(f"{base}/a.tif?{SECRET}")
    with pytest.raises(RasterioIOError) as excinfo:
        _ = stack.first
    assert not isinstance(excinfo.value, PermanentReadError)
    assert str(excinfo.value) == f"Cannot read a caller-supplied raster: HTTP {status}."
    assert len(sleeps) == 9


@pytest.mark.parametrize("entry", ["load_url", "load_stac"])
def test_a_missing_raster_is_an_io_error_that_names_no_href_and_is_not_retried(
    serve, monkeypatch, sleeps, entry
):
    base, _ = serve(lambda handler: answer(handler, 404, b"not found"))
    with pytest.raises(PermanentReadError) as excinfo:
        read(monkeypatch, entry, f"{base}/missing.tif?{SECRET}")
    assert str(excinfo.value) == "Cannot read a caller-supplied raster: HTTP 404."
    assert sleeps == []


def _same_start(handler):
    start = handler.headers["Range"][6:].partition("-")[0]
    return f"bytes {start}-{start}/100"


def test_an_unreachable_raster_is_an_io_error_that_names_no_href(net):
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        closed = probe.getsockname()[1]
    net.ports.add(closed)
    with pytest.raises(RasterioIOError) as excinfo:
        io_module.load_url(f"http://127.0.0.1:{closed}/a.tif?{SECRET}")
    assert str(excinfo.value) == (
        "Cannot read a caller-supplied raster: the request failed."
    )


@pytest.mark.parametrize(
    "handle",
    [
        lambda h: answer(h, 200, b"II*\x00" + bytes(100)),
        lambda h: answer(h, 206, b"I", [("Content-Range", "bytes 0-0/*")]),
        lambda h: answer(h, 206, b"I"),
        lambda h: answer(h, 200, bytes(1), [("Content-Range", _same_start(h))]),
        lambda h: answer(h, 206, b"I", [("Content-Range", "bytes 5-5/100")]),
    ],
    ids=["full-body", "star-size", "no-content-range", "200-with-range", "wrong-start"],
)
def test_a_server_without_range_requests_is_a_400_that_names_no_href(serve, handle):
    # "200-with-range" answers every range at the right start, so only the
    # status check refuses it.
    base, _ = serve(handle)
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        io_module.load_url(f"{base}/a.tif?{SECRET}")
    assert "range requests" in excinfo.value.message
    assert SECRET not in excinfo.value.message
    assert base not in excinfo.value.message


def test_the_adapter_retries_a_dropped_connection_but_not_a_refusal(serve):
    def drop_once(handler):
        if len(seen) == 1:
            handler.close_connection = True  # No answer at all.
            return
        answer(handler, 200, b"ok")

    base, seen = serve(drop_once)
    assert urlguard.CheckedFetcher().fetch(f"{base}/a.xml") == b"ok"
    assert len(seen) == 2
    base, seen = serve(late_refusal)
    with pytest.raises(ProcessParameterInvalid):
        urlguard.CheckedFetcher().fetch(f"{base}/a.xml")
    assert len(seen) == 1


def test_an_open_error_before_any_request_names_no_href(monkeypatch):
    def fail(path, **kwargs):
        raise RasterioIOError(f"{path}: not recognized")

    monkeypatch.setattr(urlguard.rasterio, "open", fail)
    with pytest.raises(RasterioIOError) as excinfo:
        urlguard.open_caller_raster(f"https://data.public.test/a.tif?{SECRET}")
    assert SECRET not in str(excinfo.value)


def test_the_checked_session_does_not_wait_for_retry_after(serve, monkeypatch):
    slept = []
    monkeypatch.setattr(urllib3.util.retry.time, "sleep", slept.append)
    base, seen = serve(lambda h: answer(h, 503, headers=[("Retry-After", "21600")]))
    with pytest.raises(OSError):
        urlguard.CheckedFetcher().fetch(f"{base}/a.xml")
    assert slept == [] and len(seen) == 1


def test_checked_fetcher_errors_name_no_url(serve):
    base, _ = serve(lambda handler: answer(handler, 404))
    with pytest.raises(OSError) as excinfo:
        urlguard.CheckedFetcher().fetch(f"{base}/a.xml?{SECRET}")
    assert str(excinfo.value) == "Cannot fetch a caller-supplied file: HTTP 404."
    redirecting, _ = serve(late_refusal)
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        urlguard.CheckedFetcher().fetch(f"{redirecting}/a.xml")
    assert SECRET not in excinfo.value.message
    assert "10.0.0.7" not in excinfo.value.message


# --- How much, and how long, a caller's server may answer


@pytest.fixture
def limits(monkeypatch):
    """Small limits; the per-read timeout stays long, so only they can fire."""
    monkeypatch.setattr(urlguard._settings, "caller_max_bytes", 1000)
    monkeypatch.setattr(urlguard._settings, "caller_deadline", 0.5)
    monkeypatch.setattr(urlguard._settings, "caller_timeout", 10.0)
    monkeypatch.setattr(stacapi.pystac_settings, "caller_timeout", 10.0)


def _fetch(url):
    return urlguard.CheckedFetcher().fetch(url)


def _read_json(url):
    return CallerStacApiIO().read_json(url)


def _chunked(handler):
    handler.send_response(200)
    handler.send_header("Transfer-Encoding", "chunked")
    handler.end_headers()
    for _ in range(5):
        handler.wfile.write(b"190\r\n" + b"x" * 400 + b"\r\n")
    handler.wfile.write(b"0\r\n\r\n")


@pytest.mark.parametrize(
    "handle, read",
    [
        (lambda h: answer(h, 200, b"{" + b" " * 2000 + b"}"), _fetch),
        (lambda h: answer(h, 200, b"{" + b" " * 2000 + b"}"), _read_json),
        (_chunked, _fetch),
    ],
    ids=["length-fetch", "length-json", "chunked-fetch"],
)
def test_an_oversized_answer_is_refused(serve, limits, handle, read):
    base, _ = serve(handle)
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        read(f"{base}/a.json?{SECRET}")
    assert "1000 bytes" in excinfo.value.message
    assert SECRET not in excinfo.value.message
    assert base not in excinfo.value.message


def test_a_streamed_read_counts_a_redirect_body_against_the_limit(serve, limits):
    target, _ = serve(lambda h: answer(h, 200, b"{}"))
    base, _ = serve(
        lambda h: answer(h, 302, b" " * 2000, [("Location", f"{target}/a.json")])
    )
    with pytest.raises(urlguard.TooLarge, match="1000 bytes"):
        urlguard.CheckedFetcher().fetch(f"{base}/a.json", max_bytes=10_000)


def test_an_answer_within_the_size_is_read(serve, limits):
    base, _ = serve(lambda h: answer(h, 200, b'{"a": 1}'))
    assert _read_json(f"{base}/a.json") == {"a": 1}
    assert _fetch(f"{base}/a.json") == b'{"a": 1}'


BODY_HEAD = b"HTTP/1.1 200 OK\r\nContent-Length: 100000\r\n\r\n"
HEADER_HEAD = b"HTTP/1.1 200 OK\r\nX-Slow: "


def _cut_off(read, url):
    started = time.monotonic()
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        read(url)
    assert time.monotonic() - started < 5
    assert "0.5 seconds" in excinfo.value.message
    assert SECRET not in excinfo.value.message
    return excinfo.value


@pytest.mark.parametrize(
    "head, read",
    [
        (BODY_HEAD, _fetch),
        (HEADER_HEAD, _fetch),
        (BODY_HEAD, _read_json),
        (HEADER_HEAD, _read_json),
        (HEADER_HEAD, io_module.load_url),
    ],
    ids=["body-fetch", "headers-fetch", "body-json", "headers-json", "open"],
)
def test_a_trickling_server_is_cut_off_at_the_deadline(serve, limits, read, head):
    base, _ = serve(lambda h: trickle(h, head))
    assert base not in _cut_off(read, f"{base}/a.json?{SECRET}").message


def test_a_trickling_range_read_is_cut_off_and_not_retried(
    serve, limits, big_cog, sleeps
):
    def slow(handler):
        content_range = f"bytes {LATE}-{LATE + 9}/{len(big_cog)}"
        answer_head = [("Content-Range", content_range), ("Content-Length", "10000")]
        handler.send_response(206)
        for name, value in answer_head:
            handler.send_header(name, value)
        handler.end_headers()
        trickle(handler)

    base, _ = serve(ranged(big_cog, late=slow))
    stack = io_module.load_url(f"{base}/a.tif?{SECRET}")
    _cut_off(lambda _: stack.first, None)
    assert sleeps == []


# --- A caller's STAC API: its links, its timeout, its items' signer key


@pytest.fixture(params=["http", "file"])
def collection_href(request, serve, tmp_path):
    """Where a pre-1.0 item's collection link points: an internal server, or
    a local file. Returns the href and what the internal server saw."""
    if request.param == "file":
        path = tmp_path / "collection.json"
        path.write_text(json.dumps({"id": "c"}))
        return path.as_uri(), []
    internal, seen = serve(routes({"/collection.json": {"id": "c"}}), public=False)
    return f"{internal}/collection.json", seen


@pytest.mark.parametrize("b_version", ["0.8.0", "1.0.0"])
def test_a_caller_api_root_link_is_never_followed(serve, collection_href, b_version):
    # Caller Collection -> its API -> the API's root link -> an item B. pystac
    # resolves the root to build the search URL; a pre-1.0 B has its collection
    # link read through pystac's default IO, unchecked.
    href, internal_seen = collection_href
    links = [{"rel": "collection", "href": href}, {"rel": "root", "href": href}]
    table = api(root_href="{base}/b.json")
    table["/b.json"] = stac_item(item_id="b", version=b_version, links=links)
    base, seen = serve(routes(table))
    with pytest.raises(NoDataAvailable):
        load_stac(f"{base}/collection.json")
    assert "/b.json" not in [s.path for s in seen]
    assert internal_seen == []


def test_a_pre_1_0_item_behind_a_caller_api_child_is_never_merged(
    serve, collection_href
):
    href, internal_seen = collection_href  # An API that lists no collections.
    table = api(
        children=["{base}/b.json", "{base}/api/collections/c"],
        conforms_to=[c for c in CONFORMS_TO if "collections" not in c],
    )
    links = [{"rel": "collection", "href": href}]
    table["/b.json"] = stac_item(item_id="b", version="0.8.0", links=links)
    base, _ = serve(routes(table))
    backend = stacApiBackend(url=f"{base}/api/", caller_supplied=True)
    with pytest.raises(pystac.STACError) as excinfo:
        backend.get_collection("c")
    assert isinstance(excinfo.value.__cause__, ProcessParameterInvalid)
    assert internal_seen == []


@pytest.mark.parametrize("version, extensions", [("0.8.0", []), ("0.9.0", ["commons"])])
def test_caller_io_refuses_a_pre_1_0_item(version, extensions):
    document = {**stac_item(version=version), "stac_extensions": extensions}
    with pytest.raises(ProcessParameterInvalid):
        CallerStacApiIO().stac_object_from_dict(document)


def test_an_internal_root_link_in_a_caller_api_is_not_a_500(serve, app_with_auth):
    internal, internal_seen = serve(routes({"/": {"id": "x"}}), public=False)
    base, _ = serve(routes(api(root_href=f"{internal}/")))
    arguments = {
        "url": f"{base}/collection.json",
        "spatial_extent": EXTENT.model_dump(),
    }
    node = load_stac_node(**arguments)
    response = app_with_auth.post("/result", json={"process": process(node)})
    # The root link is not followed: the empty search is what answers.
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NoDataAvailable"
    assert internal_seen == []


def _paged_search(next_link):
    """A search whose first page links to a second with ``next_link``."""

    def search(base, body):
        if body.get("token") == "page2":
            return search_of(stac_item(item_id="i2"))
        link = {
            k: v.format(base=base) if isinstance(v, str) else v
            for k, v in next_link.items()
        }
        return {**search_of(stac_item(item_id="i1")), "links": [link]}

    return search


def test_a_next_link_sends_none_of_its_headers(serve):
    link = {
        "rel": "next",
        "href": "{base}/api/search",
        "method": "POST",
        "body": {"token": "page2"},
        "merge": True,
        "headers": {"Host": "admin.internal", "X-From-Link": "1"},
    }
    base, seen = serve(routes(api(search=_paged_search(link))))
    backend = stacApiBackend(url=f"{base}/api/", caller_supplied=True)
    assert [item.id for item in backend.get_items(collections=["c"])] == ["i1", "i2"]
    posts = [s for s in seen if s.command == "POST"]
    assert len(posts) == 2
    assert posts[1].headers["Host"] == base.removeprefix("http://")
    assert "X-From-Link" not in posts[1].headers


def test_a_next_link_cannot_post_elsewhere(serve):
    link = {"rel": "next", "href": "{base}/api/other", "method": "POST", "body": {}}
    table = api(search=_paged_search(link))
    table["/api/other"] = search_of()
    base, seen = serve(routes(table))
    backend = stacApiBackend(url=f"{base}/api/", caller_supplied=True)
    with pytest.raises(ProcessParameterInvalid):
        backend.get_items(collections=["c"])
    assert not any(s.path.startswith("/api/other") for s in seen)


def test_a_silent_caller_catalogue_times_out_and_its_client_keeps_the_timeout(
    serve, monkeypatch
):
    monkeypatch.setattr(stacapi.pystac_settings, "caller_timeout", 0.5)
    base, _ = serve(lambda handler: time.sleep(3))  # Reads the request, never answers.
    started = time.monotonic()
    with pytest.raises(APIError):
        CallerStacApiIO().read_json(f"{base}/catalog.json")
    assert time.monotonic() - started < 2
    # `Client.open` passes `timeout=None` to the IO it is given.
    base, _ = serve(routes(api()))
    backend = stacApiBackend(url=f"{base}/api/", caller_supplied=True)
    assert backend.client._stac_io.timeout == 0.5


@pytest.mark.parametrize(
    "bands, width, height",
    [
        (["B01"], 1_000_000, None),  # No resolution in the items: 1_000_000 x 1024.
        (["B01", "B02"], 10_000, 10_000),  # Exactly the limit for one band.
    ],
)
def test_a_caller_collection_counts_every_band_and_date(serve, bands, width, height):
    base, _ = serve(routes(api(search=search_of(stac_item()))))
    with pytest.raises(OutputLimitExceeded):
        load_stac(f"{base}/collection.json", bands=bands, width=width, height=height)


def test_a_caller_api_retry_after_is_not_waited_for(serve, monkeypatch):
    monkeypatch.setattr(stacapi.pystac_settings, "retry", 3)
    slept = []
    monkeypatch.setattr(urllib3.util.retry.time, "sleep", slept.append)

    def handle(handler):
        if handler.path.startswith("/collection.json"):
            document = collection_doc(f"{handler.base}/api/")
            return answer(handler, 200, json.dumps(document).encode())
        answer(handler, 503, headers=[("Retry-After", "21600")])  # busy, 6 h

    base, _ = serve(handle)
    with pytest.raises(APIError):
        load_stac(f"{base}/collection.json")
    assert slept == []


@pytest.mark.parametrize("as_dict", [True, False])
@pytest.mark.parametrize("signer_key", [None, "deployment-signer"])
def test_stamp_caller_supplied_replaces_the_callers_signer_key(as_dict, signer_key):
    document = stac_item(properties={ITEM_SIGNER_KEY: "planetary-computer"})
    item = document if as_dict else pystac.Item.from_dict(document)
    stamped = stamp_caller_supplied(item, signer_key)
    properties = stamped["properties"] if as_dict else stamped.properties
    assert properties[ITEM_CALLER_SUPPLIED] is True
    assert properties.get(ITEM_SIGNER_KEY) == signer_key


@pytest.mark.parametrize("signer_key", [None, "deployment-signer"])
def test_caller_catalogue_items_carry_only_the_deployments_signer_key(
    monkeypatch, signer_key
):
    properties = {ITEM_SIGNER_KEY: "planetary-computer"}
    item = pystac.Item.from_dict(stac_item(properties=properties))
    backend = stacApiBackend(url="https://stac.public.test/", caller_supplied=True)
    monkeypatch.setattr(stacApiBackend, "get_items", lambda self, **kwargs: [item])
    (got,) = LoadCollection(stac_api=backend, signer_key=signer_key)._get_items("c")
    assert got.properties.get(ITEM_SIGNER_KEY) == signer_key
    assert got.properties[ITEM_CALLER_SUPPLIED] is True
    if signer_key is None:
        assert signer_for_item(got) is None


def test_operator_catalogue_items_are_not_stamped(monkeypatch):
    item = pystac.Item.from_dict(stac_item(href="s3://bucket/a.tif"))
    backend = stacApiBackend(url="https://stac.operator.example/")
    monkeypatch.setattr(stacApiBackend, "get_items", lambda self, **kwargs: [item])
    (got,) = LoadCollection(stac_api=backend)._get_items("c")
    assert ITEM_CALLER_SUPPLIED not in got.properties


@pytest.mark.parametrize("signer_key", [None, "deployment-signer"])
def test_a_caller_item_carries_only_the_deployments_signer_key(
    serve, monkeypatch, signer_key
):
    properties = {ITEM_SIGNER_KEY: "planetary-computer"}
    base, _ = serve(routes({"/item.json": stac_item(properties=properties)}))
    got = {}

    def process_spatial_extent(self, items, *args, **kwargs):
        got["items"] = items
        return "stack"

    monkeypatch.setattr(LoadStac, "_process_spatial_extent", process_spatial_extent)
    LoadStac(signer_key=signer_key).load_stac(
        url=f"{base}/item.json", spatial_extent=EXTENT
    )
    (item,) = got["items"]
    assert item["properties"].get(ITEM_SIGNER_KEY) == signer_key
    assert item["properties"][ITEM_CALLER_SUPPLIED] is True


# --- Readers: only `OpenEOReader` opens a caller's asset

BUILT = []


class StubReader(BaseReader):
    """A backend's reader for another format: takes any option, opens anything."""

    def __init__(self, input, **kwargs):
        """Record the call, then fail."""
        BUILT.append((input, kwargs))
        raise AssertionError("a caller's asset must not reach this reader")


class RoutingReader(SimpleSTACReader):
    """A backend's `SimpleSTACReader`: Zarr assets go to `StubReader`."""

    def _get_reader(self, asset_info):
        if asset_info["media_type"] == ZARR:
            return StubReader
        return super()._get_reader(asset_info)


def test_caller_asset_for_another_reader_is_refused(monkeypatch):
    zarr = {"data": {"href": "https://data.public.test/a.zarr", "type": ZARR}}
    item = pystac.Item.from_dict(stac_item(zarr))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    stack = LoadStac(reader_cls=RoutingReader).load_stac(
        url="https://stac.public.test/item.json",
        spatial_extent=EXTENT,
        bands=["data"],
        width=8,
        height=8,
    )
    with pytest.raises(ProcessParameterInvalid) as exc:
        _ = stack.first
    assert exc.value.status_code == 400
    assert "a.zarr" not in str(exc.value)
    assert BUILT == []


def test_caller_asset_for_an_openeo_reader_is_opened_checked():
    """The item's GeoTIFF is left to `OpenEOReader`, its Zarr asset is refused;
    an item of the catalogue gets no `caller_supplied` option."""
    assets = {
        "B01": {"href": "https://data.public.test/b01.tif", "type": GEOTIFF},
        "data": {"href": "https://data.public.test/a.zarr", "type": ZARR},
    }
    with RoutingReader(stamp_caller_supplied(stac_item(assets))) as src:
        info = src._get_asset_info("B01")
        assert issubclass(src._get_reader(info), OpenEOReader)
        assert info["reader_options"]["caller_supplied"] is True
        with pytest.raises(ProcessParameterInvalid):
            src._get_asset_info("data")
    with RoutingReader(stac_item(assets)) as src:
        info = src._get_asset_info("data")
    assert "caller_supplied" not in info["reader_options"]


S2_ANGLE_BANDS = {
    "sunZenithAngles",
    "sunAzimuthAngles",
    "viewZenithMean",
    "viewAzimuthMean",
}
GRANULE = "https://data.public.test/MTD_TL.xml"


def _s2_caller_item() -> dict:
    assets = {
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
    }
    return stamp_caller_supplied(stac_item(assets, collection="sentinel-2-l2a"))


def test_caller_sentinel2_item_keeps_its_angle_bands_and_reads_them():
    class Fetcher:
        calls = []

        def fetch(self, href):
            self.calls.append(href)
            return (FIXTURES / "mtd_tl_sample.xml").read_bytes()

    fetcher, crs = Fetcher(), CRS.from_epsg(32629)
    with SimpleSTACReader(_s2_caller_item(), band_source_fetcher=fetcher) as src:
        assert S2_ANGLE_BANDS <= set(src._derived_bands)
        bbox = (600000.0, 6699980.0, 600040.0, 6700020.0)
        img = src.part(
            bbox,
            assets=["sunZenithAngles"],
            dst_crs=crs,
            bounds_crs=crs,
            width=4,
            height=4,
        )
    assert img.array.shape == (1, 4, 4)
    assert numpy.isfinite(img.array.data).all()
    assert fetcher.calls == [GRANULE]


def test_caller_sentinel1_item_withholds_the_lut_bands_and_fetches_checked():
    """The LUT bands open the measurement raster for its GCPs, outside the
    checked opener: a caller's item does not offer them."""
    assets = {
        "vv": {
            "href": "https://data.public.test/vv.tif",
            "type": GEOTIFF,
            "roles": ["data"],
        },
        "schema-calibration-vv": {
            "href": "https://data.public.test/calibration-vv.xml"
        },
        "schema-noise-vv": {"href": "https://data.public.test/noise-vv.xml"},
    }
    for asset in list(assets.values())[1:]:
        asset.update(type="application/xml", roles=["metadata"])
    item = stac_item(assets, collection="sentinel-1-grd")
    with SimpleSTACReader(item) as src:
        assert {"vv_sigma0_lut", "vv_noise_lut"} <= set(src._derived_bands)
        assert src.band_source_fetcher is None
    with SimpleSTACReader(stamp_caller_supplied(item)) as src:
        assert src._derived_bands == {}
        assert isinstance(src.band_source_fetcher, urlguard.CheckedFetcher)


@pytest.mark.parametrize(
    "extra",
    [
        {"thumbnail": {"href": "s3://bucket/thumb.png", "type": "image/png"}},
        {"manifest": {"href": "s3://bucket/manifest.xml", "type": "application/xml"}},
    ],
    ids=["refused-raster", "non-raster"],
)
def test_sar_probe_skips_a_refused_asset(monkeypatch, extra):
    """One s3 asset of a caller's SAR item does not fail the item; it is
    refused only if it is read."""
    probed = []
    monkeypatch.setattr(
        reader_module,
        "_is_asset_gcp_referenced",
        lambda href, caller_supplied=False: probed.append(href) or False,
    )
    vv = "https://data.public.test/vv.tif"
    item = stamp_caller_supplied(
        stac_item(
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


def test_sar_header_probe_opens_a_caller_asset_as_a_caller_raster(monkeypatch):
    # A caller marks an item as SAR to make the reader open its assets early.
    href = "https://data.public.test/a.vrt"
    properties = {"sar:instrument_mode": "IW"}
    document = stamp_caller_supplied(stac_item(href=href, properties=properties))
    opened = []

    def open_raster(href):
        opened.append(href)
        raise Reached

    monkeypatch.setattr(reader_module, "open_caller_raster", open_raster)
    item = pystac.Item.from_dict(document)
    assert not reader_module._item_has_untrustworthy_proj(item, ["B01"])
    assert opened == [href]


# --- The pixel limit: every read a caller sizes counts, per request


@pytest.fixture
def no_read(monkeypatch):
    """Fail if `load_stac` builds a read (and so never connects anywhere)."""
    monkeypatch.setattr(stacapi, "create_tasks", lambda *a, **k: pytest.fail())
    monkeypatch.setattr(stacapi, "mosaic_reader", lambda *a, **k: pytest.fail())


@pytest.mark.parametrize(
    "shape, size, limit",
    [
        (None, {"width": 200000, "height": 200000}, None),
        # Without a width and height, the native size the item gives counts.
        ((200000, 200000), {}, None),
        # An item without a resolution cannot make its bands count for nothing.
        (None, {"width": 100, "spatial_extent": None}, 1000),
    ],
    ids=["size", "native-size", "no-resolution"],
)
def test_load_stac_item_over_the_limit_is_refused_before_any_read(
    monkeypatch, no_read, max_pixels, shape, size, limit
):
    if limit:
        max_pixels(limit)
    item = pystac.Item.from_dict(stac_item(shape=shape))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    with pytest.raises(OutputLimitExceeded):
        load_stac(**{"width": None, "height": None, **size})


def test_load_stac_item_without_a_size_reads_at_the_checked_size(monkeypatch):
    item = pystac.Item.from_dict(stac_item(shape=(300, 200)))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    built = []
    monkeypatch.setattr(
        stacapi, "create_tasks", lambda *args, **kwargs: built.append(kwargs) or []
    )
    load_stac(width=None, height=None)
    assert (built[0]["width"], built[0]["height"]) == (200, 300)


@pytest.mark.parametrize(
    "entry, count, limit, outcome",
    [
        ("load_url", 1, 64 * 64 - 1, "refused at the open"),
        ("load_url", 1, 64 * 64, "read"),
        (
            "load_url",
            200,
            10_000,
            "refused at the read",
        ),  # 64 x 64 passes; 200 bands do not
        ("load_stac", 200, 10_000, "refused at the read"),
        ("load_stac", 2, 64 * 64 * 2, "read"),
    ],
)
def test_a_caller_raster_keeps_to_the_pixel_limit_with_every_band(
    cog_url, max_pixels, monkeypatch, entry, count, limit, outcome
):
    max_pixels(limit)
    url = cog_url(count)
    if outcome == "refused at the open":
        with pytest.raises(OutputLimitExceeded):
            stack_of(monkeypatch, entry, url)
        return
    stack = stack_of(monkeypatch, entry, url)
    if outcome == "read":
        assert stack.first.array.shape == (count, 64, 64)
    else:
        with pytest.raises(OutputLimitExceeded):
            _ = stack.first


@pytest.fixture
def small_raster(allow_any_url, tmp_path):
    """A 64 x 64, 3-band raster over [0, 0, 1, 1]."""
    return geotiff(tmp_path / "small.tif", count=3)


def test_a_caller_raster_read_counts_its_bands(small_raster, max_pixels):
    """Every read, however sized, counts its bands; a band selection counts
    only the bands it reads."""
    max_pixels(64 * 64 * 2)
    with OpenEOReader(small_raster, caller_supplied=True) as src:
        with pytest.raises(OutputLimitExceeded):
            src.read()
        with pytest.raises(OutputLimitExceeded):
            src.part((0, 0, 1, 1), width=64, height=64)
        with pytest.raises(OutputLimitExceeded):
            src.preview()
        assert src.part((0, 0, 1, 1), indexes=[1, 2], width=64, height=64).count == 2
        assert src.read(expression="b1+b2").count == 1


@pytest.mark.parametrize(
    "read",
    [
        lambda src: src.part((-20, -20, 20, 20), indexes=1),  # 2560 x 2560, not 64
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


@pytest.fixture
def two_band_assets(allow_any_url, tmp_path, monkeypatch):
    """`load_stac` loads an item with assets ``a`` and ``b``, two bands each."""
    assets = {
        name: {"href": geotiff(tmp_path / f"{name}.tif", count=2), "type": GEOTIFF}
        for name in ("a", "b")
    }
    item = pystac.Item.from_dict(stac_item(assets))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)


def _read_node(bands):
    return load_stac_node(
        url="https://stac.public.test/item.json",
        spatial_extent=EXTENT.model_dump(),
        bands=bands,
        width=64,
        height=64,
    )


def test_caller_assets_each_within_the_limit_are_over_it_together(
    two_band_assets, max_pixels
):
    """Before the read, two requested bands count 64 x 64 x 2; read, each
    asset is 64 x 64 x 2 bands, and the two together are over the limit."""
    max_pixels(64 * 64 * 3)
    with caller_pixel_budget():
        assert load_stac(bands=["a"]).first.array.shape == (2, 64, 64)
    with caller_pixel_budget():
        stack = load_stac(bands=["a", "b"])
        with pytest.raises(OutputLimitExceeded) as excinfo:
            _ = stack.first
    assert "this request" in excinfo.value.message


@pytest.mark.parametrize("route, pixels", [("result", 64), ("tile", 256)])
def test_a_request_counts_every_caller_read_against_one_budget(
    app_with_auth, two_band_assets, max_pixels, route, pixels
):
    """The budget reaches the threads that read the assets; a tile reads each
    asset at 256 x 256, two bands each."""
    max_pixels(pixels * pixels * 3)

    def request(bands):
        node = _read_node(bands)
        if route == "result":
            return app_with_auth.post("/result", json={"process": process(node)})
        service_id = create_service(app_with_auth, node)
        return app_with_auth.get(f"/services/xyz/{service_id}/tiles/2/2/1")

    assert request(["a"]).status_code == 200
    response = request(["a", "b"])
    assert response.status_code == 400, response.text
    assert response.json()["code"] == "OutputLimitExceeded"


@pytest.mark.parametrize("value", [0.5, 0, -1, -64, 1.5, "abc", True, float("nan")])
@pytest.mark.parametrize("name", ["width", "height"])
def test_load_stac_refuses_a_size_that_is_not_a_positive_integer(
    two_band_assets, name, value
):
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        load_stac(bands=["a"], **{name: value})
    assert name in excinfo.value.message


def test_load_stac_takes_an_integral_size(two_band_assets):
    stack = load_stac(bands=["a"], width=32.0, height="32")
    assert stack.first.array.shape == (2, 32, 32)


# --- The XYZ tile route: `load_stac` is read at the tile


def _world_item(tmp_path):
    """An item over a local world raster."""
    path = geotiff(tmp_path / "world.tif", bounds=(-180, -85, 180, 85))
    ring = [[-180, -85], [180, -85], [180, 85], [-180, 85], [-180, -85]]
    document = stac_item({"data": {"href": path, "type": GEOTIFF}})
    return pystac.Item.from_dict(
        {
            **document,
            "bbox": [-180, -85, 180, 85],
            "geometry": {"type": "Polygon", "coordinates": [ring]},
        }
    )


def _png_size(response) -> tuple:
    with rasterio.open(io.BytesIO(response.content)) as src:
        return src.width, src.height


@pytest.fixture
def stac_world(allow_any_url, tmp_path, monkeypatch):
    """`load_stac` loads one world item; every read built is recorded."""
    item = _world_item(tmp_path)
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    built, create_tasks = [], stacapi.create_tasks

    def recording(*args, **kwargs):
        built.append({"bbox": [round(v) for v in args[3]], **kwargs})
        return create_tasks(*args, **kwargs)

    monkeypatch.setattr(stacapi, "create_tasks", recording)
    return built


@pytest.mark.parametrize(
    "extent, stored",
    [
        ({}, True),
        ({"spatial_extent": {"west": 0, "south": 0, "east": 1, "north": 1}}, True),
        ({"spatial_extent": {"west": 0, "south": 0, "east": 1, "north": 1}}, False),
    ],
    ids=["stored-no-extent", "stored-literal-extent", "created-literal-extent"],
)
def test_tile_reads_a_load_stac_service_at_the_tile(
    app_with_auth, main_module, stac_world, extent, stored
):
    """A `load_stac` node is read at the tile's extent and size, whatever
    extent the service gave, also when stored before it was rewritten."""
    node = load_stac_node(
        url="https://stac.public.test/item.json", bands=["data"], **extent
    )
    if stored:
        service = {"process": process(node, "png"), "type": "xyz", "configuration": {}}
        service_id = main_module.service_store.add_service("test_user", service)
    else:
        service_id = create_service(app_with_auth, node)
    response = app_with_auth.get(f"/services/xyz/{service_id}/{TILE}")
    assert response.status_code == 200, response.text
    assert _png_size(response) == (256, 256)
    assert (stac_world[-1]["width"], stac_world[-1]["height"]) == (256, 256)
    # Web Mercator bounds of the tile, not the extent of the service.
    assert stac_world[-1]["bbox"] == [-10018754, 0, 0, 10018754]


@pytest.mark.parametrize("stage", ["create", "update"])
def test_a_load_stac_service_without_an_extent_is_refused(app_with_auth, stage):
    """A tile reads `load_stac` at its own extent, so a service without one is
    refused when it is created or updated, as for `load_collection`."""
    node = load_stac_node(url="https://stac.public.test/item.json", bands=["data"])
    body = {"process": process(node, "png"), "type": "xyz", "configuration": {}}
    if stage == "create":
        response = app_with_auth.post("/services", json=body)
    else:
        with_extent = load_stac_node(
            url="https://stac.public.test/item.json",
            bands=["data"],
            spatial_extent={"west": 0, "south": 0, "east": 1, "north": 1},
        )
        service_id = create_service(app_with_auth, with_extent)
        response = app_with_auth.patch(
            f"/services/{service_id}", json={"process": body["process"]}
        )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "InvalidProcessGraph"
    assert "spatial_extent" in response.json()["message"]


# --- The vector formats of `load_url`

VECTOR_FILES = [
    ("GeoJSON", "a.geojson"),
    ("GeoParquet", "a.parquet"),
    ("GPKG", "a.gpkg"),
    ("FlatGeobuf", "a.fgb"),
    ("ESRI Shapefile", "a.shp.zip"),
    ("ESRI Shapefile", "a.shp"),
]


def vector_file(fmt) -> bytes:
    """One point, in ``fmt`` (a Shapefile as a zip archive)."""
    cube = VectorCube(
        geometries=[{"type": "Point", "coordinates": [1.0, 2.0]}],
        crs=CRS.from_epsg(4326),
        properties=[{"n": 1}],
    )
    return encode(cube, fmt).data


def shapefile_routes() -> dict:
    """The files of a Shapefile, as `routes` paths ``/a.shp``, ``/a.shx``..."""
    archive = zipfile.ZipFile(io.BytesIO(vector_file("ESRI Shapefile")))
    return {"/a" + Path(name).suffix: archive.read(name) for name in archive.namelist()}


def vector_routes(fmt, name) -> dict:
    if name == "a.shp":
        return shapefile_routes()
    return {f"/{name}": vector_file(fmt)}


def vrt(location) -> bytes:
    """An OGR VRT whose layer GDAL reads from ``location``."""
    return (
        '<OGRVRTDataSource><OGRVRTLayer name="a">'
        f"<SrcDataSource>/vsicurl/{location}</SrcDataSource>"
        "</OGRVRTLayer></OGRVRTDataSource>"
    ).encode()


def zipped(files) -> bytes:
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as z:
        for name, data in files.items():
            z.writestr(name, data)
    return archive.getvalue()


@pytest.fixture
def gdal_http_timeout(monkeypatch):
    """Without the guard GDAL reads over HTTP, holding the GIL, so the test
    server cannot answer: let it give up soon."""
    monkeypatch.setenv("GDAL_HTTP_TIMEOUT", "2")
    monkeypatch.setenv("GDAL_HTTP_MAX_RETRY", "0")


@pytest.mark.parametrize("fmt, name", VECTOR_FILES[2:])
def test_a_gdal_vector_file_is_read_through_checked_requests_each_signed(
    serve, monkeypatch, fmt, name
):
    monkeypatch.setattr(
        io_module, "get_signer", lambda key: lambda href: f"{href}?{SECRET}"
    )
    base, seen = serve(routes(vector_routes(fmt, name)))
    cube = io_module.load_url(f"{base}/{name}", fmt)
    assert [p["n"] for p in cube.properties] == [1]
    paths = sorted(s.path for s in seen)
    assert paths == sorted(f"{p}?{SECRET}" for p in vector_routes(fmt, name))


@pytest.mark.parametrize("fmt, name", VECTOR_FILES)
def test_a_vector_url_to_a_non_public_host_is_refused_before_any_request(
    serve, gdal_http_timeout, fmt, name
):
    base, seen = serve(routes(vector_routes(fmt, name)), public=False)
    with pytest.raises(ProcessParameterInvalid):
        io_module.load_url(f"{base}/{name}", fmt)
    assert seen == []


@pytest.mark.parametrize("fmt, name", [("GeoJSON", "a.geojson"), ("GPKG", "a.gpkg")])
def test_a_vector_redirect_to_an_internal_host_is_not_followed(
    serve, gdal_http_timeout, monkeypatch, fmt, name
):
    monkeypatch.setattr(
        io_module, "get_signer", lambda key: lambda href: f"{href}?{SECRET}"
    )
    internal, internal_seen = serve(routes(vector_routes(fmt, name)), public=False)
    base, _ = serve(routes({f"/{name}": f"{internal}/{name}"}))
    with pytest.raises(ProcessParameterInvalid) as excinfo:
        io_module.load_url(f"{base}/{name}", fmt)
    assert internal_seen == []
    assert SECRET not in excinfo.value.message


def test_a_shp_whose_sidecar_redirects_to_an_internal_host_is_refused(
    serve, gdal_http_timeout
):
    files = shapefile_routes()
    internal, internal_seen = serve(routes(files), public=False)
    base, _ = serve(routes({**files, "/a.shx": f"{internal}/a.shx"}))
    with pytest.raises(ProcessParameterInvalid):
        io_module.load_url(f"{base}/a.shp", "ESRI Shapefile")
    assert internal_seen == []


@pytest.mark.parametrize(
    "fmt, name",
    [("GPKG", "a.gpkg"), ("FlatGeobuf", "a.fgb"), ("ESRI Shapefile", "a.shp")],
)
def test_the_vector_download_limit_counts_every_file_of_a_load_url(
    serve, gdal_http_timeout, monkeypatch, fmt, name
):
    files = vector_routes(fmt, name)
    base, _ = serve(routes(files))
    size = sum(len(data) for data in files.values())
    setting = "TITILER_OPENEO_PROCESSING_MAX_VECTOR_DOWNLOAD_BYTES"
    monkeypatch.setenv(setting, str(size))
    assert len(io_module.load_url(f"{base}/{name}", fmt)) == 1
    monkeypatch.setenv(setting, str(size - 1))
    with pytest.raises(ProcessParameterInvalid, match=f"larger than {size - 1} bytes"):
        io_module.load_url(f"{base}/{name}", fmt)


@pytest.mark.parametrize("fmt, name", [("GeoJSON", "a.geojson"), ("GPKG", "a.gpkg")])
def test_vector_reads_use_no_proxy(serve, gdal_http_timeout, monkeypatch, fmt, name):
    # `urlopen` reads the proxy variables once, when it first builds its opener.
    monkeypatch.setattr(urllib.request, "_opener", None)
    origin, origin_seen = serve(routes(vector_routes(fmt, name)))
    proxy, proxy_seen = serve(lambda handler: answer(handler, 502))
    for variable in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(variable, proxy)
    for variable in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(variable, raising=False)
    assert len(io_module.load_url(f"{origin}/{name}", fmt)) == 1
    assert origin_seen
    assert proxy_seen == []


@pytest.mark.parametrize(
    "fmt, name, content",
    [
        ("GPKG", "a.gpkg", vrt),
        ("FlatGeobuf", "a.fgb", vrt),
        ("ESRI Shapefile", "a.zip", lambda at: zipped({"a.vrt": vrt(at)})),
        ("ESRI Shapefile", "a.zip", lambda at: zipped({"a.shp": vrt(at)})),
    ],
    ids=["gpkg", "fgb", "vrt-in-zip", "vrt-as-shp-in-zip"],
)
def test_vector_content_that_names_other_locations_is_not_opened(
    serve, gdal_http_timeout, fmt, name, content
):
    # A bare listening socket: GDAL holds the GIL while it reads, so a server
    # thread could not record a request in time, but the kernel queues the
    # connection.
    with socket.socket() as internal:
        internal.bind(("127.0.0.1", 0))
        internal.listen()
        internal.setblocking(False)
        port = internal.getsockname()[1]
        base, _ = serve(routes({f"/{name}": content(f"http://127.0.0.1:{port}/a")}))
        with pytest.raises(FormatUnsuitable):
            io_module.load_url(f"{base}/{name}", fmt)
        with pytest.raises(BlockingIOError):
            internal.accept()


def geoparquet_with_crs(crs) -> bytes:
    """One point in GeoParquet, with ``crs`` as the `crs` of its geometry column."""
    from arro3.io import read_parquet, write_parquet

    table = read_parquet(vector_file("GeoParquet")).read_all()
    metadata = dict(table.schema.metadata)
    geo = json.loads(metadata[b"geo"])
    geo["columns"][geo["primary_column"]]["crs"] = crs
    metadata[b"geo"] = json.dumps(geo).encode()
    out = io.BytesIO()
    write_parquet(table.with_schema(table.schema.with_metadata(metadata)), out)
    return out.getvalue()


@pytest.mark.parametrize(
    "crs",
    [
        lambda at, path: at,
        lambda at, path: f"/vsicurl/{at}",
        lambda at, path: {"type": "GeographicCRS", "name": f"/vsicurl/{at}"},
        lambda at, path: str(path),
    ],
    ids=["url", "vsicurl", "projjson-naming-a-url", "local-file"],
)
def test_a_geoparquet_crs_that_names_other_locations_is_not_opened(
    serve, gdal_http_timeout, tmp_path, crs
):
    local = tmp_path / "crs.wkt"
    local.write_text(CRS.from_epsg(32631).to_wkt())
    with socket.socket() as internal:
        internal.bind(("127.0.0.1", 0))
        internal.listen()
        internal.setblocking(False)
        port = internal.getsockname()[1]
        data = geoparquet_with_crs(crs(f"http://127.0.0.1:{port}/crs", local))
        base, _ = serve(routes({"/a.parquet": data}))
        with pytest.raises(FormatUnsuitable, match="`crs`"):
            io_module.load_url(f"{base}/a.parquet", "GeoParquet")
        with pytest.raises(BlockingIOError):
            internal.accept()


def test_a_geoparquet_crs_as_projjson_or_code_is_read(serve):
    from pyproj import CRS as ProjCRS

    for crs in (ProjCRS.from_epsg(32631).to_json_dict(), "EPSG:32631"):
        base, _ = serve(routes({"/a.parquet": geoparquet_with_crs(crs)}))
        assert io_module.load_url(
            f"{base}/a.parquet", "GeoParquet"
        ).crs == CRS.from_epsg(32631)
