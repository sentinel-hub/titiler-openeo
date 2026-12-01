"""Query parameters of the XYZ tile endpoint (real route, only the STAC search is replaced)."""

import io
from copy import deepcopy
from datetime import datetime, timezone

import numpy
import pystac
import pytest
import rasterio
from rasterio.transform import from_bounds
from shapely.geometry import box, mapping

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


def _service(params=(), **load_args):
    """SERVICE with declared parameters and load_collection arguments."""
    service = deepcopy(SERVICE)
    service["process"]["parameters"] = list(params)
    service["process"]["process_graph"]["load"]["arguments"].update(load_args)
    return service


@pytest.fixture
def reads(tmp_path, monkeypatch):
    """Serve one local raster as the catalogue and record every read."""
    path = tmp_path / "world.tif"
    height, width = 512, 1024
    values = (numpy.arange(height * width) % 251).reshape(1, height, width)
    profile = {"driver": "GTiff", "height": height, "width": width, "count": 1}
    profile |= {"dtype": "uint8", "crs": "EPSG:4326"}
    profile["transform"] = from_bounds(-180, -90, 180, 90, width, height)
    with rasterio.open(path, "w", **profile) as dst:
        dst.write(values.astype("uint8"))

    item = pystac.Item(
        id="world",
        geometry=mapping(box(-180, -90, 180, 90)),
        bbox=[-180, -90, 180, 90],
        datetime=datetime(2021, 1, 1, tzinfo=timezone.utc),
        properties={},
    )
    item.add_asset("data", pystac.Asset(href=str(path)))
    monkeypatch.setattr(LoadCollection, "_get_items", lambda *args, **kwargs: [item])

    calls = []
    mosaic_reader = stacapi.mosaic_reader

    def recording_mosaic_reader(items, reader, bbox, **kwargs):
        keys = ("width", "height", "buffer", "assets")
        calls.append({k: kwargs.get(k) for k in keys})
        calls[-1]["bbox"] = [round(value) for value in bbox]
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


BOX = '{"west":0,"south":0,"east":1000000,"north":1000000,"crs":3857}'


def test_tile_ignores_undeclared_query_parameters(app_with_auth, reads):
    """Query names that the service does not declare have no effect on the tile."""
    service_id = _create(app_with_auth)
    expected = _get(app_with_auth, service_id)
    assert expected.status_code == 200, expected.text
    expected_reads = deepcopy(reads)
    assert expected_reads[0]["width"] == expected_reads[0]["height"] == 256
    assert not expected_reads[0]["buffer"]
    reads.clear()

    query = (
        f'?tile_buffer=16&options={{"width":300,"height":300}}&bounding_box={BOX}'
        "&target_crs=4326&spatial_extent_west=0&_openeo_tile_store=other"
        "&unknown=1&access_token=abc"
    )
    response = _get(app_with_auth, service_id, query)
    assert response.status_code == 200, response.text
    assert reads == expected_reads
    assert response.content == expected.content


def test_tile_reads_declared_query_parameters(app_with_auth, reads):
    """A declared parameter takes its value from the query, or its default."""
    service = _service(
        [{"name": "bands", "schema": {"type": "array"}, "default": ["data"]}],
        bands={"from_parameter": "bands"},
    )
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
    """Tile parameters can't be replaced by the query, even when declared."""
    names = ("bounding_box", "target_crs", "tile_x", "_openeo_user")
    service = _service([{"name": name, "schema": {}} for name in names])
    service_id = _create(app_with_auth, service)

    expected = _get(app_with_auth, service_id)
    assert expected.status_code == 200, expected.text
    expected_reads = deepcopy(reads)
    reads.clear()

    query = f"?bounding_box={BOX}&target_crs=4326&tile_x=3&_openeo_user=someone"
    response = _get(app_with_auth, service_id, query)
    assert response.status_code == 200, response.text
    assert reads == expected_reads
    assert response.content == expected.content


def test_tile_buffer_parameter_is_limited(app_with_auth, reads):
    """A service can declare the tile buffer as a parameter; its limit applies."""
    service = _service(
        [{"name": "tile_buffer", "schema": {"type": "integer"}, "default": 0}],
        tile_buffer={"from_parameter": "tile_buffer"},
    )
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
