"""Per-user STAC access: token forwarding, per-token caches, asset env hook."""

import json
import threading
from concurrent.futures import ThreadPoolExecutor

import attr
import numpy
import pystac
import pytest
import rasterio
import requests
from cachetools.keys import hashkey
from fastapi import HTTPException
from openeo_pg_parser_networkx.pg_schema import BoundingBox, TemporalInterval
from pystac import Item
from rasterio.transform import from_bounds

from titiler.openeo import request_auth, stacapi
from titiler.openeo.reader import SimpleSTACReader
from titiler.openeo.request_auth import (
    asset_env,
    bind_request_token,
    get_request_token,
    load_asset_env_hook,
    set_asset_env_hook,
    set_request_token,
    token_cache_key,
)
from titiler.openeo.stacapi import stacApiBackend

STAC_URL = "https://stac.example.com"

ROOT = {
    "type": "Catalog",
    "id": "root",
    "stac_version": "1.0.0",
    "description": "test API",
    "conformsTo": [
        "https://api.stacspec.org/v1.0.0/core",
        "https://api.stacspec.org/v1.0.0/collections",
        "https://api.stacspec.org/v1.0.0/item-search",
        "http://www.opengis.net/spec/ogcapi-features-1/1.0/conf/core",
    ],
    "links": [
        {"rel": "self", "href": STAC_URL, "type": "application/json"},
        {"rel": "root", "href": STAC_URL, "type": "application/json"},
        {"rel": "data", "href": f"{STAC_URL}/collections", "type": "application/json"},
        {
            "rel": "search",
            "href": f"{STAC_URL}/search",
            "type": "application/geo+json",
            "method": "POST",
        },
    ],
}

COLLECTION = {
    "type": "Collection",
    "id": "private",
    "stac_version": "1.0.0",
    "description": "a private collection",
    "license": "proprietary",
    "extent": {
        "spatial": {"bbox": [[0, 0, 10, 10]]},
        "temporal": {"interval": [["2025-01-01T00:00:00Z", None]]},
    },
    "links": [],
}


def _response(prepped: requests.PreparedRequest, payload: dict) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response._content = json.dumps(payload).encode()
    response.headers["Content-Type"] = "application/json"
    response.url = prepped.url
    response.request = prepped
    return response


@pytest.fixture
def stac_http(monkeypatch):
    """Mock the HTTP layer of pystac_client; record (url, Authorization) pairs."""
    calls = []

    def send(session, prepped, **kwargs):
        calls.append((prepped.url, prepped.headers.get("Authorization")))
        url = prepped.url.rstrip("/").split("?")[0]
        if url == STAC_URL:
            return _response(prepped, ROOT)
        if url == f"{STAC_URL}/collections":
            return _response(prepped, {"collections": [COLLECTION], "links": []})
        if url == f"{STAC_URL}/collections/private":
            return _response(prepped, COLLECTION)
        if url == f"{STAC_URL}/search":
            return _response(
                prepped, {"type": "FeatureCollection", "features": [], "links": []}
            )
        raise AssertionError(f"unexpected request {prepped.url}")

    monkeypatch.setattr(requests.Session, "send", send)
    yield calls


@pytest.fixture(autouse=True)
def _clean_state():
    """Fresh caches, no token and no hook around each test."""

    def clear():
        stacapi.collections_cache.clear()
        stacapi.collection_cache.clear()
        stacapi.queryables_cache.clear()
        stacapi.token_clients_cache.clear()
        set_asset_env_hook(None)

    clear()
    reset = request_auth._request_token.set(None)
    yield
    request_auth._request_token.reset(reset)
    clear()


def _client(main_module):
    """A test client of the app, with the mock auth of `tests/conftest.py`."""
    from starlette.testclient import TestClient

    from tests.conftest import MockAuth

    app = main_module.create_app()
    mock_auth = MockAuth(store=main_module.service_store)
    app.dependency_overrides[app.endpoints.auth.validate] = mock_auth.validate
    app.dependency_overrides[app.endpoints.auth.validate_optional] = (
        mock_auth.validate_optional
    )
    return TestClient(app)


def _exercise(backend: stacApiBackend) -> None:
    backend.get_collections()
    backend.get_collection("private")
    backend.get_items(collections=["private"])


# ---------------------------------------------------------------------------
# Token parsing and propagation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "header,token",
    [
        ("Bearer oidc/egi/abc.def", "abc.def"),
        ("Bearer basic//dXNlcjpwYXNz", "dXNlcjpwYXNz"),
        # The token itself can contain "/".
        ("Bearer oidc/egi/a/b/c", "a/b/c"),
        (None, None),
    ],
)
def test_set_request_token_strips_the_openeo_prefix(header, token):
    set_request_token(header)
    assert get_request_token() == token


def test_bind_request_token_reaches_a_thread_pool():
    set_request_token("Bearer oidc/egi/abc")

    with ThreadPoolExecutor(max_workers=2) as pool:
        unbound = pool.submit(get_request_token).result()
        bound = pool.submit(bind_request_token(get_request_token)).result()

    assert unbound is None
    assert bound == "abc"


# ---------------------------------------------------------------------------
# Forwarding off: unchanged
# ---------------------------------------------------------------------------


def test_forwarding_off_sends_no_authorization(stac_http):
    set_request_token("Bearer oidc/egi/secret")
    _exercise(stacApiBackend(url=STAC_URL))

    assert stac_http, "the STAC API was not called"
    assert all(auth is None for _, auth in stac_http)


def test_forwarding_off_keeps_the_cache_keys(stac_http):
    backend = stacApiBackend(url=STAC_URL)

    set_request_token("Bearer oidc/egi/a")
    backend.get_collections()
    backend.get_collection("private")
    set_request_token("Bearer oidc/egi/b")
    backend.get_collections()
    backend.get_collection("private")

    assert list(stacapi.collections_cache.keys()) == [hashkey(STAC_URL)]
    assert list(stacapi.collection_cache.keys()) == [hashkey(STAC_URL, "private")]
    # The second token was served from the cache: one request each.
    assert sum(url.endswith("/collections") for url, _ in stac_http) == 1


# ---------------------------------------------------------------------------
# Forwarding on
# ---------------------------------------------------------------------------


def test_forwarding_on_sends_the_token(stac_http):
    set_request_token("Bearer oidc/egi/secret")
    _exercise(stacApiBackend(url=STAC_URL, forward_auth=True))

    urls = [url.rstrip("/") for url, _ in stac_http]
    assert STAC_URL in urls
    assert f"{STAC_URL}/collections" in urls
    assert f"{STAC_URL}/collections/private" in urls
    assert f"{STAC_URL}/search" in urls
    assert all(auth == "Bearer secret" for _, auth in stac_http)


def test_forwarding_on_without_token_is_anonymous(stac_http):
    _exercise(stacApiBackend(url=STAC_URL, forward_auth=True))

    assert all(auth is None for _, auth in stac_http)


def test_forwarding_on_keys_caches_and_clients_by_token(stac_http):
    backend = stacApiBackend(url=STAC_URL, forward_auth=True)

    for header in ("Bearer oidc/egi/a", "Bearer oidc/egi/b", "Bearer oidc/egi/a"):
        set_request_token(header)
        backend.get_collections()
        backend.get_collection("private")

    assert set(stacapi.collections_cache.keys()) == {
        hashkey(STAC_URL, token_cache_key("a")),
        hashkey(STAC_URL, token_cache_key("b")),
    }
    assert len(stacapi.collection_cache) == 2
    assert len(stacapi.token_clients_cache) == 2
    # The raw token is never a cache key.
    assert not any("a" in key or "b" in key for key in stacapi.collections_cache)
    # Token "a" a second time came from the cache.
    collection_calls = [auth for url, auth in stac_http if url.endswith("/collections")]
    assert collection_calls == ["Bearer a", "Bearer b"]


def test_collections_endpoint_forwards_the_stripped_token(
    monkeypatch, main_module, stac_http
):
    """Async dependency -> threadpool endpoint -> STAC API, end to end."""
    monkeypatch.setattr(
        main_module, "stac_client", stacApiBackend(url=STAC_URL, forward_auth=True)
    )
    client = _client(main_module)

    response = client.get(
        "/collections", headers={"Authorization": "Bearer oidc/egi/tok"}
    )
    assert response.status_code == 200
    assert [c["id"] for c in response.json()["collections"]] == ["private"]
    assert stac_http and all(auth == "Bearer tok" for _, auth in stac_http)

    # Anonymous: no token reaches the STAC API.
    stac_http.clear()
    assert client.get("/collections").status_code == 200
    assert stac_http and all(auth is None for _, auth in stac_http)


# ---------------------------------------------------------------------------
# Asset env hook
# ---------------------------------------------------------------------------


@pytest.fixture
def local_item(tmp_path):
    """A one-asset item on a small local GeoTIFF."""
    path = tmp_path / "b1.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=16,
        height=16,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        transform=from_bounds(0, 0, 1, 1, 16, 16),
    ) as dst:
        dst.write(numpy.full((1, 16, 16), 7, dtype="uint8"))

    return Item.from_dict(
        {
            "type": "Feature",
            "stac_version": "1.0.0",
            "id": "local",
            "bbox": [0, 0, 1, 1],
            "geometry": {
                "type": "Polygon",
                "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
            },
            "properties": {"datetime": "2025-01-01T00:00:00Z"},
            "assets": {
                "b1": {
                    "href": str(path),
                    "type": "image/tiff; application=geotiff",
                    "file:header_size": 16384,
                }
            },
        }
    )


def test_load_asset_env_hook():
    assert load_asset_env_hook(None) is None
    assert load_asset_env_hook("os.path:join") is __import__("os").path.join
    with pytest.raises(ImportError):
        load_asset_env_hook("no_such_module_xyz:hook")
    with pytest.raises(ValueError):
        load_asset_env_hook("os:sep")


def test_no_hook_leaves_the_env_unchanged(local_item):
    with SimpleSTACReader(local_item) as src:
        info = src._get_asset_info("b1")
    assert info["env"] == {"GDAL_INGESTED_BYTES_AT_OPEN": 16384}
    assert asset_env("s3://x/y", "t") == {}


def test_hook_env_is_used_for_the_read(local_item):
    """AWS credentials reach the read as a rasterio session: `rasterio.Env`
    refuses them as options, and the image has no boto3 for `AWSSession`."""
    seen = []

    def hook(href, token):
        seen.append((href, token, threading.current_thread().name))
        return {
            "AWS_ACCESS_KEY_ID": f"key-{token}",
            "AWS_SECRET_ACCESS_KEY": "secret",
            "VSI_CACHE": "FALSE",
        }

    set_asset_env_hook(hook)
    set_request_token("Bearer oidc/egi/user-a")

    used_envs = []

    def recording_env(**options):
        used_envs.append(options)
        return rasterio.Env(**options)

    with SimpleSTACReader(local_item, ctx=recording_env) as src:
        info = src._get_asset_info("b1")
        # `part` reads through rio_tiler's `multi_arrays` thread pool, which
        # does not see the request context: the reader carries the token.
        img = src.part((0, 0, 1, 1), assets=["b1"], max_size=8)

    assert info["env"]["GDAL_INGESTED_BYTES_AT_OPEN"] == 16384
    assert info["env"]["VSI_CACHE"] == "FALSE"
    assert img.count == 1
    used = used_envs[-1]
    assert used["VSI_CACHE"] == "FALSE"
    assert "AWS_ACCESS_KEY_ID" not in used
    assert used["session"].get_credential_options() == {
        "AWS_ACCESS_KEY_ID": "key-user-a",
        "AWS_SECRET_ACCESS_KEY": "secret",
    }
    assert all(token == "user-a" for _, token, _ in seen)
    assert seen[0][0] == local_item.assets["b1"].href


def test_hook_credentials_stay_on_their_thread():
    """Two users reading at once each see only their own keys."""
    from rasterio._env import get_gdal_config

    set_asset_env_hook(lambda href, token: {"AWS_ACCESS_KEY_ID": f"key-{token}"})
    seen = {}
    alice_in, bob_done = threading.Event(), threading.Event()

    def alice():
        with rasterio.Env(**asset_env("s3://b/x.tif", "alice")):
            alice_in.set()
            bob_done.wait(5)
            seen["alice"] = get_gdal_config("AWS_ACCESS_KEY_ID")

    def bob():
        alice_in.wait(5)
        seen["bob_outside"] = get_gdal_config("AWS_ACCESS_KEY_ID")
        with rasterio.Env(**asset_env("s3://b/x.tif", "bob")):
            seen["bob"] = get_gdal_config("AWS_ACCESS_KEY_ID")
        bob_done.set()

    threads = [threading.Thread(target=alice), threading.Thread(target=bob)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert seen == {"alice": "key-alice", "bob_outside": None, "bob": "key-bob"}


def test_hook_gets_none_for_anonymous_requests(local_item):
    tokens = []
    set_asset_env_hook(lambda href, token: tokens.append(token) or {})

    with SimpleSTACReader(local_item) as src:
        src._get_asset_info("b1")

    assert tokens == [None]


def _load_collection_graph():
    return {
        "process": {
            "process_graph": {
                "load": {
                    "process_id": "load_collection",
                    "arguments": {
                        "id": "private",
                        "spatial_extent": {
                            "west": 0,
                            "south": 0,
                            "east": 1,
                            "north": 1,
                        },
                        "temporal_extent": ["2025-01-01", "2025-01-02"],
                        "bands": ["b1"],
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
def result_client(monkeypatch, main_module, local_item):
    """`/result` on an app whose STAC API returns ``local_item``."""
    monkeypatch.setattr(
        stacApiBackend, "get_items", lambda self, *args, **kwargs: [local_item]
    )
    return _client(main_module)


@pytest.mark.parametrize("store_type", ["local"])
def test_result_passes_the_token_to_the_hook(result_client):
    tokens = []

    def hook(href, token):
        tokens.append(token)
        return {}

    set_asset_env_hook(hook)
    response = result_client.post(
        "/result",
        json=_load_collection_graph(),
        headers={"Authorization": "Bearer oidc/egi/user-a"},
    )

    assert response.status_code == 200, response.text
    assert tokens and set(tokens) == {"user-a"}


@pytest.mark.parametrize("store_type", ["local"])
def test_hook_http_exception_reaches_the_client(result_client):
    def hook(href, token):
        raise HTTPException(status_code=403, detail="no access to this bucket")

    set_asset_env_hook(hook)
    response = result_client.post(
        "/result",
        json=_load_collection_graph(),
        headers={"Authorization": "Bearer oidc/egi/user-a"},
    )

    assert response.status_code == 403, response.text
    assert "no access to this bucket" in response.text


# ---------------------------------------------------------------------------
# Tile cache headers of public services
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("store_type", ["local"])
@pytest.mark.parametrize(
    "forward_auth,hook,with_token,private",
    [
        # Settings off: a public tile stays publicly cacheable, token or not.
        (False, False, True, False),
        # Per-user reads on, anonymous viewer: still public.
        (True, False, False, False),
        (False, True, False, False),
        # Per-user reads on, logged-in viewer: the tile can hold their data.
        (True, False, True, True),
        (False, True, True, True),
    ],
)
def test_public_tile_cache_headers(
    monkeypatch, main_module, forward_auth, hook, with_token, private
):
    from tests.test_service_access import OWNER, _create, _make_client, _tile

    monkeypatch.setattr(
        main_module,
        "stac_client",
        stacApiBackend(url=STAC_URL, forward_auth=forward_auth),
    )
    if hook:
        set_asset_env_hook(lambda href, token: {})
    client = _make_client(main_module)
    service_id = _create(client, {"scope": "public"})

    response = client.get(_tile(service_id), headers=OWNER if with_token else None)

    assert response.status_code == 200, response.text
    if private:
        assert response.headers["cache-control"].startswith("private")
        assert "Authorization" in response.headers["vary"]
    else:
        assert response.headers["cache-control"].startswith("public")


# ---------------------------------------------------------------------------
# load_stac: never forwards the token; its threaded read gets it
# ---------------------------------------------------------------------------


def test_load_stac_never_forwards_the_token(monkeypatch, stac_http):
    """A user-supplied catalogue must not receive the caller's token."""
    from titiler.openeo.errors import NoDataAvailable
    from titiler.openeo.stacapi import LoadStac

    collection = pystac.Collection.from_dict(COLLECTION)
    # An in-memory root, so pystac does not fetch it over its own HTTP client.
    collection.set_root(pystac.Catalog.from_dict(ROOT))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: collection)
    set_request_token("Bearer oidc/egi/secret")

    with pytest.raises(NoDataAvailable):
        LoadStac().load_stac(
            f"{STAC_URL}/collections/private",
            spatial_extent=BoundingBox(west=0, south=0, east=1, north=1),
            temporal_extent=TemporalInterval(["2025-01-01", "2025-01-02"]),
        )

    assert any(url.endswith("/search") for url, _ in stac_http)
    assert all(auth is None for _, auth in stac_http)


def test_load_stac_item_read_passes_the_token_to_the_hook(monkeypatch, local_item):
    """The item path reads through rio_tiler's own thread pool."""
    from titiler.openeo.stacapi import LoadStac

    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: local_item)
    tokens = []
    set_asset_env_hook(
        lambda href, token: tokens.append((token, threading.current_thread().name))
        or {}
    )
    set_request_token("Bearer oidc/egi/user-a")

    # This path does not forward `bands` to the read (an existing gap), so the
    # reader names its default asset itself.
    @attr.s
    class B1Reader(SimpleSTACReader):
        default_assets = attr.ib(default=("b1",))

    LoadStac(reader_cls=B1Reader).load_stac(
        "https://catalog.example.com/item.json", width=8, height=8
    )

    assert tokens and {token for token, _ in tokens} == {"user-a"}
    # Read on worker threads, which do not see the request context.
    assert any(name != threading.current_thread().name for _, name in tokens)


# ---------------------------------------------------------------------------
# Header opens outside the pixel read: SAR proj check and load_url
# ---------------------------------------------------------------------------


def _sar_header_check(item: Item) -> None:
    from titiler.openeo.reader import _item_has_untrustworthy_proj

    item.properties["sar:instrument_mode"] = "IW"
    _item_has_untrustworthy_proj(item, ["b1"])


def _load_url(item: Item) -> None:
    from titiler.openeo.processes.implementations.io import load_url

    load_url(item.assets["b1"].href)  # lazy: only the header is read


HEADER_READS = pytest.mark.parametrize(
    "read", [_sar_header_check, _load_url], ids=["sar", "load_url"]
)


@HEADER_READS
def test_header_read_uses_the_hook(local_item, read):
    calls = []
    set_asset_env_hook(lambda href, token: calls.append((href, token)) or {})
    set_request_token("Bearer oidc/egi/user-a")

    read(local_item)

    assert calls == [(local_item.assets["b1"].href, "user-a")]


@HEADER_READS
def test_header_read_lets_the_hook_refuse(local_item, read):
    """The SAR check calls the hook outside `_is_asset_gcp_referenced`, which
    swallows errors."""

    def hook(href, token):
        raise HTTPException(status_code=403, detail="no")

    set_asset_env_hook(hook)

    with pytest.raises(HTTPException) as err:
        read(local_item)
    assert err.value.status_code == 403
