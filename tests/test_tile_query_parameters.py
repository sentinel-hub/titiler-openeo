"""Query parameters of the XYZ tile endpoint (real route, only the STAC search is replaced)."""

import io
from copy import deepcopy
from datetime import datetime, timezone

import numpy
import pystac
import pytest
import rasterio
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from rasterio.transform import from_bounds
from shapely.geometry import box, mapping

import titiler.openeo.stacapi as stacapi
from titiler.openeo.errors import OutputLimitExceeded, ProcessParameterInvalid
from titiler.openeo.stacapi import LoadCollection, LoadStac, _validate_tile_buffer

GEOTIFF = "image/tiff; application=geotiff"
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


# --- A tile buffer is a number, also when a query string spells it


@pytest.fixture
def max_pixels(monkeypatch):
    def set_limit(value: int) -> None:
        monkeypatch.setenv("TITILER_OPENEO_PROCESSING_MAX_PIXELS", str(value))
        monkeypatch.setattr(stacapi.processing_settings, "max_pixels", value)

    return set_limit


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


def create_service(client, node, parameters=None) -> str:
    service = {"process": process(node, "png", parameters), "type": "xyz"}
    response = client.post("/services", json={**service, "configuration": {}})
    assert response.status_code == 201, response.text
    return response.headers["location"].split("/")[-1]


@pytest.mark.parametrize(
    "value, expected",
    [
        ("64", 64.0),
        ("1e1", 10.0),
        (3, 3.0),
        ("abc", None),
        ("nan", None),
        ("1e3", None),
        ("-1", None),
        ([1], None),
    ],
)
def test_tile_buffer_is_a_float_in_range_or_refused(value, expected):
    if expected is None:
        with pytest.raises(ProcessParameterInvalid):
            _validate_tile_buffer(value, "load_collection")
    else:
        result = _validate_tile_buffer(value, "load_collection")
        assert result == expected
        assert isinstance(result, float)


@pytest.mark.parametrize("value", [True, False])
def test_tile_buffer_refuses_a_boolean(value):
    """A boolean is not a number of pixels, although ``float(True)`` is 1.0."""
    with pytest.raises(ProcessParameterInvalid):
        _validate_tile_buffer(value, "load_collection")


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


@pytest.fixture
def world(tmp_path, monkeypatch):
    """`load_collection` finds one world item; every mosaic read is recorded."""
    item = _world_item(tmp_path)
    monkeypatch.setattr(LoadCollection, "_get_items", lambda *args, **kwargs: [item])
    calls, mosaic_reader = [], stacapi.mosaic_reader

    def recording(items, reader, bbox, **kwargs):
        calls.append(kwargs)
        return mosaic_reader(items, reader, bbox, **kwargs)

    monkeypatch.setattr(stacapi, "mosaic_reader", recording)
    return calls


@pytest.mark.parametrize("value, expected", [("64", 64.0), ("1e1", 10.0)])
def test_load_collection_reads_a_string_tile_buffer_as_a_number(
    world, max_pixels, value, expected
):
    """``"64"`` pads 2 x 64 pixels, not ``int("6464")``; ``"1e1"`` is 10."""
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


def test_load_stac_reads_a_string_tile_buffer_as_a_number(monkeypatch, max_pixels):
    max_pixels(10**6)
    item = pystac.Item.from_dict(stac_item())
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    reads = []
    monkeypatch.setattr(
        stacapi, "mosaic_reader", lambda *a, **k: reads.append(k) or ("image", None)
    )
    LoadStac().load_stac(
        url="https://stac.public.test/item.json",
        bands=["B01"],
        width=100,
        height=100,
        tile_buffer="1e1",
    )
    assert reads[-1]["buffer"] == 10.0


def test_load_stac_pixel_limit_counts_tile_buffer(monkeypatch, max_pixels):
    """A 100 x 100 read with a buffer of 10 is 120 x 120 pixels."""
    max_pixels(110 * 110)
    item = pystac.Item.from_dict(stac_item(shape=(100, 100)))
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)
    monkeypatch.setattr(stacapi, "mosaic_reader", lambda *a, **k: ("image", None))
    args = {
        "url": "https://stac.public.test/item.json",
        "bands": ["B01"],
        "width": 100,
        "height": 100,
    }
    assert LoadStac().load_stac(**args) == "image"
    with pytest.raises(OutputLimitExceeded, match="120x120 pixels"):
        LoadStac().load_stac(**args, tile_buffer=10)


def test_tile_buffer_query_string_spelled_as_an_exponent(app_with_auth, world):
    """``?tile_buffer=1e1`` reaches the process as a string; it reads as 10."""
    node = {
        "process_id": "load_collection",
        "arguments": {
            "id": "world",
            "spatial_extent": {"west": 0, "south": 0, "east": 1, "north": 1},
            "bands": ["data"],
            "tile_buffer": {"from_parameter": "tile_buffer"},
        },
    }
    parameters = [{"name": "tile_buffer", "schema": {}, "default": 0}]
    service_id = create_service(app_with_auth, node, parameters)
    response = app_with_auth.get(f"/services/xyz/{service_id}/{TILE}?tile_buffer=1e1")
    assert response.status_code == 200, response.text
    assert world[-1]["buffer"] == 10.0
    assert _png_size(response) == (276, 276)


def _png_size(response) -> tuple:
    with rasterio.open(io.BytesIO(response.content)) as src:
        return src.width, src.height
