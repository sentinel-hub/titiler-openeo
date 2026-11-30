"""Tests for I/O process implementations."""

from datetime import datetime

import numpy as np
import pystac
import pytest
import rasterio
import rasterio.warp
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from rasterio.errors import RasterioIOError
from rasterio.io import MemoryFile
from rasterio.transform import from_origin
from rio_tiler.models import ImageData

from titiler.openeo import urlguard
from titiler.openeo.processes.implementations.data_model import RasterStack
from titiler.openeo.processes.implementations.io import (
    SaveResultData,
    load_url,
    save_result,
)
from titiler.openeo.stacapi import LoadStac


@pytest.fixture
def allow_any_url(monkeypatch):
    """Let these reads open local paths: the URL policy itself is tested in
    test_url_guard.py and test_load_url_load_stac_guard.py."""
    monkeypatch.setattr(urlguard, "_is_allowed", lambda url: True)


@pytest.fixture
def cog_url():
    """URL to a sample COG."""
    return "https://data.geo.admin.ch/ch.swisstopo.swissalti3d/swissalti3d_2019_2573-1160/swissalti3d_2019_2573-1160_0.5_2056_5728.tif"


@pytest.fixture
def local_cog(tmp_path):
    """A small single-band GeoTIFF in UTM, with values 0..99."""
    path = tmp_path / "tiny.tif"
    with rasterio.open(
        path,
        "w",
        driver="GTiff",
        width=10,
        height=10,
        count=1,
        dtype="uint16",
        crs="EPSG:32631",
        transform=from_origin(500000, 5000000, 10, 10),
    ) as dst:
        dst.write(np.arange(100, dtype="uint16").reshape(1, 10, 10))
    return str(path)


@pytest.fixture
def sample_image_data():
    """Create a sample ImageData object for testing."""
    # Create a 3-band image (e.g., RGB)
    data = np.ma.array(
        np.random.randint(0, 256, size=(3, 10, 10), dtype=np.uint8),
        mask=np.zeros((3, 10, 10), dtype=bool),
    )
    return ImageData(data, band_descriptions=["red", "green", "blue"])


@pytest.fixture
def sample_raster_stack(sample_image_data):
    """Create a sample RasterStack for testing."""
    # Create a second ImageData
    data2 = np.ma.array(
        np.random.randint(0, 256, size=(3, 10, 10), dtype=np.uint8),
        mask=np.zeros((3, 10, 10), dtype=bool),
    )
    image_data2 = ImageData(data2, band_descriptions=["red", "green", "blue"])

    # Return a RasterStack with two samples (datetime keys)
    return RasterStack.from_images(
        {datetime(2021, 1, 1): sample_image_data, datetime(2021, 1, 2): image_data2}
    )


@pytest.fixture
def sample_feature_collection():
    """Create a sample GeoJSON FeatureCollection for testing."""
    return {
        "type": "FeatureCollection",
        "features": [
            {
                "type": "Feature",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
                },
                "properties": {
                    "name": "Test Feature",
                    "values": {"2021-01-01": 123.45, "2021-01-02": 678.90},
                },
            }
        ],
    }


# skip this one - url is flaky
@pytest.mark.skip(reason="URL is flaky")
@pytest.mark.vcr()
def test_load_url(cog_url):
    """Test loading a COG from a URL."""
    result = load_url(cog_url)

    # Test that we get a RasterStack
    assert isinstance(result, dict)

    # Access should be lazy, so no actual data loaded yet
    assert "data" in result


def test_load_url_reads_data(local_cog, allow_any_url):
    """Evaluating a load_url stack reads the COG on its native grid (issue #383)."""
    stack = load_url(local_cog)

    img = stack.first
    assert img.crs == "EPSG:32631"
    assert img.array.shape == (1, 10, 10)
    np.testing.assert_array_equal(
        img.array.data, np.arange(100, dtype="uint16").reshape(1, 10, 10)
    )


def test_load_stac_single_item_reads_data(monkeypatch, local_cog, allow_any_url):
    """Evaluating a load_stac stack built from a single Item URL works (issue #383)."""
    item = pystac.Item(
        id="tiny",
        geometry={
            "type": "Polygon",
            "coordinates": [[[0, 0], [1, 0], [1, 1], [0, 1], [0, 0]]],
        },
        bbox=[0, 0, 1, 1],
        datetime=datetime(2021, 1, 1),
        properties={},
    )
    item.add_asset("B01", pystac.Asset(href=local_cog, media_type="image/tiff"))
    with rasterio.open(local_cog) as src:
        item.bbox = list(
            rasterio.warp.transform_bounds(src.crs, "EPSG:4326", *src.bounds)
        )
    monkeypatch.setattr(LoadStac, "_load_stac_object", lambda self, url: item)

    stack = LoadStac().load_stac(
        url="https://example.com/item.json",
        spatial_extent=BoundingBox(
            west=item.bbox[0],
            south=item.bbox[1],
            east=item.bbox[2],
            north=item.bbox[3],
        ),
        bands=["B01"],
        width=10,
        height=10,
    )

    img = stack.first
    assert img.array.shape == (1, 10, 10)
    assert not np.ma.getmaskarray(img.array).all()


@pytest.mark.vcr()
def test_load_url_invalid(tmp_path, allow_any_url):
    """Test loading from an invalid URL."""
    not_a_cog = tmp_path / "not-a-cog.tif"
    not_a_cog.write_bytes(b"not a cog")
    with pytest.raises(RasterioIOError):
        load_url(str(not_a_cog))


def test_save_result_png(sample_image_data):
    """Test saving a single ImageData as PNG."""
    # Create a single-entry RasterStack with datetime key
    single_stack = RasterStack.from_images({datetime(2021, 1, 1): sample_image_data})

    # Save as PNG
    result = save_result(data=single_stack, format="png")

    # For single images, should get a single SaveResultData
    assert isinstance(result, SaveResultData)
    assert result.media_type == "image/png"
    assert isinstance(result.data, bytes)


def test_save_result_numpy_array():
    """Test saving a numpy array directly."""
    # Create a simple numpy array
    array = np.random.randint(0, 256, size=(3, 10, 10), dtype=np.uint8)

    # Save as JPEG
    result = save_result(data=array, format="jpeg")

    # Should get a single SaveResultData
    assert isinstance(result, SaveResultData)
    assert result.media_type == "image/jpeg"
    assert isinstance(result.data, bytes)


def test_save_result_single_image_stack(sample_raster_stack):
    """Test saving a RasterStack with a single image."""
    # Create a stack with just one image using datetime key
    first_key = next(iter(sample_raster_stack.keys()))
    single_stack = RasterStack.from_images({first_key: sample_raster_stack[first_key]})

    # Save as PNG
    result = save_result(data=single_stack, format="png")

    # For single-image stacks, should get a single SaveResultData
    assert isinstance(result, SaveResultData)
    assert result.media_type == "image/png"
    assert isinstance(result.data, bytes)


def test_save_result_geojson(sample_feature_collection):
    """Test saving a GeoJSON FeatureCollection."""
    # Save as JSON
    result = save_result(data=sample_feature_collection, format="json")

    # Should get a single SaveResultData
    assert isinstance(result, SaveResultData)
    assert result.media_type == "application/json"
    assert isinstance(result.data, bytes)

    # Convert bytes back to string to verify it's valid JSON
    json_str = result.data.decode("utf-8")
    assert "FeatureCollection" in json_str  # Just check for the string presence
    assert "features" in json_str


def test_save_result_geotiff(sample_raster_stack):
    """Test saving a RasterStack as GeoTIFF."""
    # Add CRS and bounds to make it a valid GeoTIFF
    for _key, img in sample_raster_stack.items():
        img.crs = "epsg:4326"
        img.bounds = (0, 0, 1, 1)

    # Save as GeoTIFF
    result = save_result(
        data=sample_raster_stack,
        format="gtiff",  # Use gtiff instead of tiff
    )

    # Should get a single SaveResultData with all bands
    assert isinstance(result, SaveResultData)
    assert result.media_type == "image/tiff"
    assert isinstance(result.data, bytes)

    # 2 dates x 3 bands: every band of every date is written, in date order.
    with MemoryFile(result.data) as memfile, memfile.open() as dataset:
        assert dataset.count == 6
        stack = list(sample_raster_stack.values())
        np.testing.assert_array_equal(dataset.read(1), stack[0].array[0])
        np.testing.assert_array_equal(dataset.read(6), stack[1].array[2])
