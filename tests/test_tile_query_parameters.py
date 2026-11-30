"""Query parameters of the XYZ tile endpoint.

The tests run the real tile route with the real ``load_collection`` and
``save_result``. Only the STAC search is replaced: it returns one item that
points to a local GeoTIFF.
"""

import io
from copy import deepcopy
from datetime import datetime, timezone

import numpy
import pystac
import pytest
import rasterio
from rasterio.transform import from_bounds

import titiler.openeo.stacapi as stacapi
from titiler.openeo.stacapi import LoadCollection

TILE = "tiles/2/1/1"

SERVICE = {
    "process": {
        "process_graph": {
            "load": {
                "process_id": "load_collection",
                "arguments": {
                    "id": "world",
                    "spatial_extent": {"west": 0, "south": 0, "east": 1, "north": 1},
                    "bands": ["data"],
                },
            },
            "save": {
                "process_id": "save_result",
                "arguments": {"data": {"from_node": "load"}, "format": "png"},
                "result": True,
            },
        }
    },
    "type": "xyz",
    "title": "World",
    "configuration": {},
}


@pytest.fixture
def reads(tmp_path, monkeypatch):
    """Serve one local world raster as the catalogue and record every read."""
    path = tmp_path / "world.tif"
    height, width = 512, 1024
    # A gradient, so that two different areas give two different tiles.
    values = numpy.arange(height * width, dtype="uint32").reshape(height, width) % 251
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        height=height,
        width=width,
        count=1,
        dtype="uint8",
        crs="EPSG:4326",
        transform=from_bounds(-180, -90, 180, 90, width, height),
    ) as dst:
        dst.write(values.astype("uint8"), 1)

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
    item.add_asset("data", pystac.Asset(href=str(path)))
    monkeypatch.setattr(LoadCollection, "_get_items", lambda *args, **kwargs: [item])

    calls = []
    mosaic_reader = stacapi.mosaic_reader

    def recording_mosaic_reader(items, reader, bbox, **kwargs):
        calls.append(
            {
                "bbox": [round(value) for value in bbox],
                "width": kwargs.get("width"),
                "height": kwargs.get("height"),
                "buffer": kwargs.get("buffer"),
                "assets": kwargs.get("assets"),
            }
        )
        return mosaic_reader(items, reader, bbox, **kwargs)

    monkeypatch.setattr(stacapi, "mosaic_reader", recording_mosaic_reader)
    return calls


def _create(app, service=SERVICE) -> str:
    response = app.post("/services", json=service)
    assert response.status_code == 201, response.text
    return response.headers["location"].split("/")[-1]


def _size(response) -> tuple:
    with rasterio.open(io.BytesIO(response.content)) as src:
        return src.driver, src.width, src.height


def _get(app, service_id: str, query: str = ""):
    """Request a tile without credentials."""
    return app.get(f"/services/xyz/{service_id}/{TILE}{query}")


@pytest.mark.parametrize(
    "query",
    [
        "?tile_buffer=16",
        '?options={"width":300,"height":300}',
        '?bounding_box={"west":0,"south":0,"east":1000000,"north":1000000,"crs":3857}',
        "?target_crs=4326",
        "?spatial_extent_west=0",
        "?_openeo_tile_store=other",
        "?unknown=1&access_token=abc",
    ],
)
def test_tile_ignores_undeclared_query_parameters(app_with_auth, reads, query):
    """A query name that the service does not declare has no effect on the tile."""
    service_id = _create(app_with_auth)

    expected = _get(app_with_auth, service_id)
    assert expected.status_code == 200, expected.text
    assert _size(expected) == ("PNG", 256, 256)
    expected_reads = deepcopy(reads)
    assert expected_reads[0]["width"] == expected_reads[0]["height"] == 256
    assert not expected_reads[0]["buffer"]
    reads.clear()

    response = _get(app_with_auth, service_id, query)
    assert response.status_code == 200, response.text
    # Same read (area, size, buffer) and same image.
    assert reads == expected_reads
    assert _size(response) == ("PNG", 256, 256)
    assert response.content == expected.content


def test_tile_reads_declared_query_parameters(app_with_auth, reads):
    """A declared parameter takes its value from the query, or its default."""
    service = deepcopy(SERVICE)
    service["process"]["parameters"] = [
        {"name": "bands", "schema": {"type": "array"}, "default": ["data"]}
    ]
    service["process"]["process_graph"]["load"]["arguments"]["bands"] = {
        "from_parameter": "bands"
    }
    service_id = _create(app_with_auth, service)

    response = _get(app_with_auth, service_id)
    assert response.status_code == 200, response.text
    assert reads[-1]["assets"] == ["data"]

    response = _get(app_with_auth, service_id, '?bands=["data","data"]')
    assert response.status_code == 200, response.text
    assert reads[-1]["assets"] == ["data", "data"]

    # Only the declared name is read.
    response = _get(app_with_auth, service_id, '?bands=["data"]&tile_buffer=16')
    assert response.status_code == 200, response.text
    assert reads[-1]["assets"] == ["data"]
    assert not reads[-1]["buffer"]
    assert _size(response) == ("PNG", 256, 256)

    # A declared parameter is still parsed as JSON.
    response = _get(app_with_auth, service_id, "?bands=[")
    assert response.status_code == 400


def test_tile_parameters_come_from_the_tile(app_with_auth, reads):
    """The tile parameters can't be replaced, also when the service declares them."""
    service = deepcopy(SERVICE)
    service["process"]["parameters"] = [
        {"name": name, "schema": {}}
        for name in ("bounding_box", "target_crs", "tile_x", "_openeo_user")
    ]
    service_id = _create(app_with_auth, service)

    expected = _get(app_with_auth, service_id)
    assert expected.status_code == 200, expected.text
    expected_reads = deepcopy(reads)
    reads.clear()

    response = _get(
        app_with_auth,
        service_id,
        '?bounding_box={"west":0,"south":0,"east":1000000,"north":1000000,"crs":3857}'
        "&target_crs=4326&tile_x=3&_openeo_user=someone",
    )
    assert response.status_code == 200, response.text
    assert reads == expected_reads
    assert response.content == expected.content


def test_tile_outside_extent_with_query_bounding_box(app_with_auth, reads):
    """The configured extent applies to the area that is read."""
    service = deepcopy(SERVICE)
    # The tile 2/1/1 covers longitudes -90 to 0, north of the equator.
    service["configuration"] = {"extent": [-80, 10, -10, 60]}
    service_id = _create(app_with_auth, service)

    response = _get(
        app_with_auth,
        service_id,
        '?bounding_box={"west":10,"south":-60,"east":80,"north":-10,"crs":4326}',
    )
    assert response.status_code == 200, response.text
    # Web Mercator bounds of the tile, not the box of the query.
    assert reads[-1]["bbox"] == [-10018754, 0, 0, 10018754]


def test_tile_buffer_parameter_is_limited(app_with_auth, reads):
    """A service can declare the tile buffer as a parameter; its limit applies."""
    service = deepcopy(SERVICE)
    service["process"]["parameters"] = [
        {"name": "tile_buffer", "schema": {"type": "integer"}, "default": 0}
    ]
    service["process"]["process_graph"]["load"]["arguments"]["tile_buffer"] = {
        "from_parameter": "tile_buffer"
    }
    service_id = _create(app_with_auth, service)

    response = _get(app_with_auth, service_id, "?tile_buffer=2")
    assert response.status_code == 200, response.text
    assert reads[-1]["buffer"] == 2
    assert _size(response) == ("PNG", 260, 260)
    reads.clear()

    response = _get(app_with_auth, service_id, "?tile_buffer=65")
    assert response.status_code == 400
    assert "tile_buffer" in response.text
    assert reads == []
