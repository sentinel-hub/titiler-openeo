"""`load_stac` on a caller's catalogue: every read goes through the checked IO,
the caller's links carry no headers, its requests time out, and its items cannot
choose the deployment's signer."""

import ipaddress
import json
import socket
import threading
import time
from contextlib import nullcontext
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from types import SimpleNamespace

import pystac
import pytest
import urllib3.util.retry
from affine import Affine
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from pystac_client.exceptions import APIError
from rasterio.crs import CRS

from titiler.openeo import stacapi, urlguard
from titiler.openeo.errors import (
    NoDataAvailable,
    OutputLimitExceeded,
    ProcessParameterInvalid,
)
from titiler.openeo.processes.implementations import io as io_module
from titiler.openeo.signing import ITEM_SIGNER_KEY, signer_for_item
from titiler.openeo.stacapi import (
    CallerStacApiIO,
    LoadCollection,
    LoadStac,
    stacApiBackend,
)
from titiler.openeo.urlguard import ITEM_CALLER_SUPPLIED, stamp_caller_supplied

PUBLIC_IP = "93.184.215.14"
CONFORMS_TO = [
    "https://api.stacspec.org/v1.0.0/core",
    "https://api.stacspec.org/v1.0.0/collections",
    "https://api.stacspec.org/v1.0.0/item-search",
]


def _is_literal(host):
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


@pytest.fixture
def unchecked_reads(monkeypatch):
    """No proxy, no real DNS lookup of a name; and the hrefs read through
    pystac's default IO, which `check_url` never sees."""
    for scheme in ("HTTP", "HTTPS", "ALL"):
        monkeypatch.delenv(f"{scheme}_PROXY", raising=False)
        monkeypatch.delenv(f"{scheme.lower()}_proxy", raising=False)
    real_getaddrinfo = socket.getaddrinfo

    def getaddrinfo(host, *args, **kwargs):
        if not _is_literal(host):
            raise socket.gaierror(f"no real DNS in tests: {host}")
        return real_getaddrinfo(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", getaddrinfo)

    reads = []
    default_read = pystac.stac_io.DefaultStacIO.read_text_from_href

    def read(self, href):
        reads.append(href)
        return default_read(self, href)

    monkeypatch.setattr(pystac.stac_io.DefaultStacIO, "read_text_from_href", read)
    return reads


@pytest.fixture
def serve(monkeypatch, unchecked_reads):
    """``serve(routes, public=True)`` starts a loopback server answering
    ``routes[path]`` (a document, or a callable taking the base URL), and
    returns its base URL and the requests it saw (method, path, headers,
    body). A public server counts as public for the guard."""
    started, public_ports = [], set()

    def addresses(host, port):
        if host == "127.0.0.1" and port in public_ports:
            return [PUBLIC_IP]
        return [host] if _is_literal(host) else []

    monkeypatch.setattr(urlguard, "_addresses", addresses)

    def start(routes, public=True):
        seen = []

        class Handler(BaseHTTPRequestHandler):
            def _answer(self, body):
                seen.append(
                    (
                        self.command,
                        self.path,
                        dict(self.headers),
                        body and json.loads(body),
                    )
                )
                path = self.path.split("?")[0]
                document = routes.get(path)
                if callable(document):
                    document = document(base, body and json.loads(body))
                data = json.dumps(document).encode()
                self.send_response(200 if document is not None else 404)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self):
                self._answer(None)

            def do_POST(self):
                self._answer(self.rfile.read(int(self.headers["Content-Length"])))

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        started.append(server)
        if public:
            public_ports.add(server.server_port)
        base = f"http://127.0.0.1:{server.server_port}"
        return base, seen

    yield start
    for server in started:
        server.shutdown()
        server.server_close()


def _item(item_id="i", stac_version="1.0.0", links=(), properties=None):
    return {
        "type": "Feature",
        "stac_version": stac_version,
        "id": item_id,
        "collection": "c",
        "geometry": {"type": "Point", "coordinates": [0.5, 0.5]},
        "bbox": [0.5, 0.5, 0.5, 0.5],
        "properties": {"datetime": "2021-01-01T00:00:00Z", **(properties or {})},
        "links": list(links),
        "assets": {"B01": {"href": "https://data.public.test/a.tif"}},
    }


def _collection(base):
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
        "links": [{"rel": "root", "href": f"{base}/api/"}],
    }


def _api(root_href="{base}/api/", search=None, children=(), conforms_to=CONFORMS_TO):
    """Routes of a STAC API at ``/api/`` whose own root link is ``root_href``
    and child links ``children`` (``{base}`` is the server's base URL), and
    whose search answers ``search``."""
    return {
        "/collection.json": lambda base, body: _collection(base),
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
        "/api/collections/c": lambda base, body: _collection(base),
        "/api/search": search
        or {"type": "FeatureCollection", "features": [], "links": []},
    }


def _load_stac(url):
    return LoadStac().load_stac(
        url=url,
        spatial_extent=BoundingBox(west=0, south=0, east=1, north=1, crs="EPSG:4326"),
        width=8,
        height=8,
    )


# ---------------------------------------------------------------------------
# Every read goes through `CallerStacApiIO`
# ---------------------------------------------------------------------------


@pytest.fixture(params=["http", "file"])
def collection_href(request, serve, tmp_path):
    """Where a pre-1.0 item's collection link points: an internal server, or
    a local file. Returns the href and what the internal server saw."""
    if request.param == "file":
        path = tmp_path / "collection.json"
        path.write_text(json.dumps({"id": "c"}))
        return path.as_uri(), []
    internal, seen = serve({"/collection.json": {"id": "c"}}, public=False)
    return f"{internal}/collection.json", seen


@pytest.mark.parametrize("b_version", ["0.8.0", "1.0.0"])
def test_a_caller_api_root_link_is_never_followed(
    serve, unchecked_reads, collection_href, b_version
):
    # Caller Collection -> its API -> the API's root link -> an item B. pystac
    # resolves the root to build the search URL; B is no Catalog, and a pre-1.0
    # B has its collection link read through pystac's default IO, unchecked.
    href, internal_seen = collection_href
    routes = _api(root_href="{base}/b.json")
    links = [{"rel": "collection", "href": href}, {"rel": "root", "href": href}]
    routes["/b.json"] = _item("b", b_version, links=links)
    base, seen = serve(routes)

    with pytest.raises(NoDataAvailable):
        _load_stac(f"{base}/collection.json")
    assert "/b.json" not in [path for _, path, _, _ in seen]
    assert unchecked_reads == []
    assert internal_seen == []


def test_a_pre_1_0_item_behind_a_caller_api_child_is_never_merged(
    serve, unchecked_reads, collection_href
):
    # An API that does not list collections: its child links are followed.
    href, internal_seen = collection_href
    routes = _api(
        children=["{base}/b.json", "{base}/api/collections/c"],
        conforms_to=[c for c in CONFORMS_TO if "collections" not in c],
    )
    routes["/b.json"] = _item("b", "0.8.0", links=[{"rel": "collection", "href": href}])
    base, _ = serve(routes)

    backend = stacApiBackend(url=f"{base}/api/", caller_supplied=True)
    with pytest.raises(pystac.STACError) as excinfo:
        backend.get_collection("c")
    assert isinstance(excinfo.value.__cause__, ProcessParameterInvalid)
    assert unchecked_reads == []
    assert internal_seen == []


@pytest.mark.parametrize("version, extensions", [("0.8.0", []), ("0.9.0", ["commons"])])
def test_caller_io_refuses_a_pre_1_0_item(version, extensions):
    document = {**_item(stac_version=version), "stac_extensions": extensions}
    with pytest.raises(ProcessParameterInvalid):
        CallerStacApiIO().stac_object_from_dict(document)


def test_the_caller_object_resolves_its_links_through_the_checked_io(serve):
    internal, internal_seen = serve({"/": {"id": "x"}}, public=False)
    base, _ = serve({"/collection.json": lambda b, body: _collection(internal)})

    collection = LoadStac()._load_stac_object(f"{base}/collection.json")
    with pytest.raises(pystac.STACError) as excinfo:
        collection.get_root_link().resolve_stac_object()
    assert isinstance(excinfo.value.__cause__, ProcessParameterInvalid)
    assert internal_seen == []


def test_an_internal_root_link_in_a_caller_api_is_not_a_500(serve, app_with_auth):
    internal, internal_seen = serve({"/": {"id": "x"}}, public=False)
    base, _ = serve(_api(root_href=f"{internal}/"))
    process_graph = {
        "process": {
            "process_graph": {
                "load": {
                    "process_id": "load_stac",
                    "arguments": {
                        "url": f"{base}/collection.json",
                        "spatial_extent": {
                            "west": 0,
                            "south": 0,
                            "east": 1,
                            "north": 1,
                        },
                    },
                    "result": True,
                }
            }
        }
    }
    response = app_with_auth.post("/result", json=process_graph)
    # The root link is not followed: the empty search is what answers.
    assert response.status_code == 404, response.text
    assert response.json()["code"] == "NoDataAvailable"
    assert internal_seen == []


# ---------------------------------------------------------------------------
# Links from the caller's API: no headers, POST only to the search endpoint
# ---------------------------------------------------------------------------


def _paged_search(next_link):
    """A search whose first page links to a second with ``next_link``."""

    def search(base, body):
        if body.get("token") == "page2":
            return {"type": "FeatureCollection", "features": [_item("i2")], "links": []}
        link = {
            key: value.format(base=base) if isinstance(value, str) else value
            for key, value in next_link.items()
        }
        return {"type": "FeatureCollection", "features": [_item("i1")], "links": [link]}

    return search


def test_a_next_link_sends_none_of_its_headers(serve):
    routes = _api(
        search=_paged_search(
            {
                "rel": "next",
                "href": "{base}/api/search",
                "method": "POST",
                "body": {"token": "page2"},
                "merge": True,
                "headers": {"Host": "admin.internal", "X-From-Link": "1"},
            }
        )
    )
    base, seen = serve(routes)

    backend = stacApiBackend(url=f"{base}/api/", caller_supplied=True)
    items = backend.get_items(collections=["c"])
    assert [item.id for item in items] == ["i1", "i2"]

    posts = [(path, headers) for method, path, headers, _ in seen if method == "POST"]
    assert len(posts) == 2
    _, headers = posts[1]
    assert headers["Host"] == base.removeprefix("http://")
    assert "X-From-Link" not in headers


def test_a_next_link_cannot_post_elsewhere(serve):
    routes = _api(
        search=_paged_search(
            {
                "rel": "next",
                "href": "{base}/api/other",
                "method": "POST",
                "body": {"token": "page2"},
            }
        )
    )
    routes["/api/other"] = {"type": "FeatureCollection", "features": [], "links": []}
    base, seen = serve(routes)

    backend = stacApiBackend(url=f"{base}/api/", caller_supplied=True)
    with pytest.raises(ProcessParameterInvalid):
        backend.get_items(collections=["c"])
    assert not any(path.startswith("/api/other") for _, path, _, _ in seen)


# ---------------------------------------------------------------------------
# A silent caller catalogue times out
# ---------------------------------------------------------------------------


def test_a_silent_caller_catalogue_times_out(serve, monkeypatch):
    monkeypatch.setattr(stacapi.pystac_settings, "caller_timeout", 0.5)
    # Accepts connections (the kernel completes the handshake) and never answers.
    silent = socket.socket()
    silent.bind(("127.0.0.1", 0))
    silent.listen(8)
    port = silent.getsockname()[1]
    monkeypatch.setattr(urlguard, "_addresses", lambda host, p: [PUBLIC_IP])

    outcome = []

    def read():
        try:
            CallerStacApiIO().read_json(f"http://127.0.0.1:{port}/catalog.json")
        except Exception as e:
            outcome.append(e)

    started = time.monotonic()
    worker = threading.Thread(target=read, daemon=True)
    worker.start()
    worker.join(timeout=10)
    silent.close()
    assert not worker.is_alive(), "the read is still waiting"
    assert isinstance(outcome[0], APIError)
    assert time.monotonic() - started < 10


def test_a_caller_client_keeps_the_timeout(serve, monkeypatch):
    monkeypatch.setattr(stacapi.pystac_settings, "caller_timeout", 7.0)
    base, _ = serve(_api())
    # `Client.open` passes `timeout=None` to the IO it is given.
    client = stacApiBackend(url=f"{base}/api/", caller_supplied=True).client
    assert client._stac_io.timeout == 7.0


# ---------------------------------------------------------------------------
# A caller's item cannot choose the deployment's signer
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("as_dict", [True, False])
@pytest.mark.parametrize("signer_key", [None, "deployment-signer"])
def test_stamp_caller_supplied_replaces_the_callers_signer_key(as_dict, signer_key):
    document = _item(properties={ITEM_SIGNER_KEY: "planetary-computer"})
    item = document if as_dict else pystac.Item.from_dict(document)

    properties = stamp_caller_supplied(item, signer_key)
    properties = properties["properties"] if as_dict else properties.properties
    assert properties[ITEM_CALLER_SUPPLIED] is True
    assert properties.get(ITEM_SIGNER_KEY) == signer_key


@pytest.mark.parametrize("signer_key", [None, "deployment-signer"])
def test_caller_catalogue_items_carry_only_the_deployments_signer_key(
    monkeypatch, signer_key
):
    item = pystac.Item.from_dict(
        _item(properties={ITEM_SIGNER_KEY: "planetary-computer"})
    )
    backend = stacApiBackend(url="https://stac.public.test/", caller_supplied=True)
    monkeypatch.setattr(stacApiBackend, "get_items", lambda self, **kwargs: [item])

    items = LoadCollection(stac_api=backend, signer_key=signer_key)._get_items("c")
    assert items[0].properties.get(ITEM_SIGNER_KEY) == signer_key
    assert items[0].properties[ITEM_CALLER_SUPPLIED] is True
    if signer_key is None:
        assert signer_for_item(items[0]) is None


@pytest.mark.parametrize("signer_key", [None, "deployment-signer"])
def test_a_caller_item_carries_only_the_deployments_signer_key(
    serve, monkeypatch, signer_key
):
    base, _ = serve(
        {"/item.json": _item(properties={ITEM_SIGNER_KEY: "planetary-computer"})}
    )
    read = {}

    def process_spatial_extent(self, items, *args, **kwargs):
        read["items"] = items
        return "stack"

    monkeypatch.setattr(LoadStac, "_process_spatial_extent", process_spatial_extent)
    LoadStac(signer_key=signer_key).load_stac(
        url=f"{base}/item.json",
        spatial_extent=BoundingBox(west=0, south=0, east=1, north=1, crs="EPSG:4326"),
    )
    (item,) = read["items"]
    assert item["properties"].get(ITEM_SIGNER_KEY) == signer_key
    assert item["properties"][ITEM_CALLER_SUPPLIED] is True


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


@pytest.mark.parametrize("signer_key", ["", "deployment-signer"])
def test_load_url_items_carry_the_deployments_signer_key(
    monkeypatch, unchecked_reads, signer_key
):
    monkeypatch.setenv("TITILER_OPENEO_ASSET_SIGNER", signer_key)
    monkeypatch.setattr(urlguard, "_addresses", lambda host, port: [PUBLIC_IP])
    monkeypatch.setattr(io_module, "get_signer", lambda key: None)
    monkeypatch.setattr(io_module, "open_caller_raster", lambda url: nullcontext())
    monkeypatch.setattr(io_module, "COGReader", _fake_cog_reader)

    stack = io_module.load_url("https://data.public.test/a.tif")
    item = stack.get_source_items(next(iter(stack.keys())))[0]
    assert item["properties"].get(ITEM_SIGNER_KEY) == (signer_key or None)
    assert item["properties"][ITEM_CALLER_SUPPLIED] is True


# ---------------------------------------------------------------------------
# A caller's Collection keeps to the pixel limit; its API cannot make the
# server wait
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bands, width, height",
    [
        # No resolution in the caller's items: 1_000_000 x 1024 pixels.
        (["B01"], 1_000_000, None),
        # Exactly the limit for one band, read for two.
        (["B01", "B02"], 10_000, 10_000),
    ],
)
def test_a_caller_collection_counts_every_band_and_date(serve, bands, width, height):
    search = {
        "type": "FeatureCollection",
        "links": [],
        "features": [_item(item_id="i", stac_version="1.0.0")],
    }
    base, _ = serve(_api(search=search))

    with pytest.raises(OutputLimitExceeded):
        LoadStac().load_stac(
            url=f"{base}/collection.json",
            spatial_extent=BoundingBox(west=0, south=0, east=1, north=1, crs=4326),
            bands=bands,
            width=width,
            height=height,
        )


def test_a_caller_api_retry_after_is_not_waited_for(unchecked_reads, monkeypatch):
    monkeypatch.setattr(stacapi.pystac_settings, "retry", 3)
    slept = []
    monkeypatch.setattr(urllib3.util.retry.time, "sleep", slept.append)
    base = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path.startswith("/collection.json"):
                body = json.dumps(_collection(base[0])).encode()
                self.send_response(200)
            else:  # the caller's API root: busy, come back in 6 h
                body = b""
                self.send_response(503)
                self.send_header("Retry-After", "21600")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    monkeypatch.setattr(urlguard, "_addresses", lambda host, port: [PUBLIC_IP])
    base.append(f"http://127.0.0.1:{server.server_port}")
    try:
        with pytest.raises(APIError):
            _load_stac(f"{base[0]}/collection.json")
    finally:
        server.shutdown()
        server.server_close()
    assert slept == []
