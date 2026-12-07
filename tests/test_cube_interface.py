"""The dimension interface of the cubes (ADR 0016 §2.2, §2.3)."""

from datetime import date, datetime, timedelta, timezone

import numpy as np
import pytest
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from rio_tiler.models import ImageData

from titiler.openeo.errors import DimensionNotAvailable, FeatureUnsupported
from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.data_model import RasterStack
from titiler.openeo.processes.implementations.dimensions import (
    parse_temporal_label,
    resolve_dimension,
    resolve_label_dimension,
)
from titiler.openeo.processes.implementations.vector_model import VectorCube

DATES = [datetime(2024, 1, 1), datetime(2024, 1, 2)]
BOUNDS = (0.0, 0.0, 40.0, 20.0)  # 4 x 2 pixels of 10 units


def _image(bands=("B04", "B08")):
    return ImageData(
        np.ma.MaskedArray(np.ones((len(bands), 2, 4), "float32")),
        bounds=BOUNDS,
        crs="EPSG:32631",
        band_descriptions=list(bands),
    )


def _stack():
    return RasterStack.from_images({date: _image() for date in DATES})


def _vector():
    return VectorCube(
        geometries=[{"type": "Point", "coordinates": [0.0, 0.0]}],
        values=np.ma.MaskedArray(np.zeros((1, 2, 2))),
        dims=("geometry", "t", "bands"),
        labels={"t": list(DATES), "bands": ["B04", "B08"]},
    )


# --- RasterStack --------------------------------------------------------------


def test_raster_dimensions():
    stack = _stack()
    assert stack.has_temporal_dimension
    assert stack.dimension_names() == ("x", "y", "t", "bands")
    assert [stack.dimension_type(n) for n in stack.dimension_names()] == [
        "spatial",
        "spatial",
        "temporal",
        "bands",
    ]


def test_raster_dimension_labels():
    stack = _stack()
    assert stack.dimension_labels("x") == [5.0, 15.0, 25.0, 35.0]
    assert stack.dimension_labels("y") == [15.0, 5.0]  # north to south
    assert stack.dimension_labels("t") == DATES
    assert stack.dimension_labels("bands") == ["B04", "B08"]


def test_raster_unnamed_bands_get_placeholders():
    image = ImageData(np.ma.MaskedArray(np.ones((2, 2, 2))), band_descriptions=[])
    stack = RasterStack.from_images({DATES[0]: image})
    assert stack.dimension_labels("bands") == ["b1", "b2"]


def test_raster_without_temporal_dimension():
    stack = RasterStack.without_temporal_dimension(_image())
    assert not stack.has_temporal_dimension
    assert stack.dimension_names() == ("x", "y", "bands")
    with pytest.raises(DimensionNotAvailable):
        stack.dimension_labels("t")
    with pytest.raises(DimensionNotAvailable):
        stack.dimension_type("t")


def test_one_date_is_a_temporal_dimension():
    """One real date is a temporal dimension with one label."""
    stack = RasterStack.from_images({DATES[0]: _image()})
    assert stack.has_temporal_dimension
    assert stack.dimension_labels("t") == [DATES[0]]


def test_empty_cube_has_a_temporal_dimension_without_labels():
    stack = _stack().filter_keys([])
    assert stack.has_temporal_dimension
    assert stack.dimension_labels("t") == []


def test_raster_unknown_dimension():
    with pytest.raises(DimensionNotAvailable):
        _stack().dimension_labels("geometry")


# --- VectorCube ---------------------------------------------------------------


def test_vector_dimensions():
    cube = _vector()
    assert cube.dimension_names() == ("geometry", "t", "bands")
    assert [cube.dimension_type(n) for n in cube.dimension_names()] == [
        "geometry",
        "temporal",
        "bands",
    ]
    assert cube.dimension_labels("t") == DATES
    assert cube.dimension_labels("bands") == ["B04", "B08"]
    assert cube.dimension_labels("geometry") == cube.geometries
    with pytest.raises(DimensionNotAvailable):
        cube.dimension_labels("x")


# --- resolve_dimension ----------------------------------------------------------


@pytest.mark.parametrize("cube", [_stack(), _vector()], ids=["raster", "vector"])
@pytest.mark.parametrize(
    "name,expected",
    [("t", "t"), ("time", "t"), ("temporal", "t"), ("spectral", "bands")],
)
def test_resolve_dimension_aliases(cube, name, expected):
    assert resolve_dimension(cube, name) == expected


def test_resolve_dimension_missing():
    with pytest.raises(DimensionNotAvailable):
        resolve_dimension(RasterStack.without_temporal_dimension(_image()), "time")
    with pytest.raises(DimensionNotAvailable):
        resolve_dimension(_stack(), "xyz")


def test_resolve_label_dimension_refuses_spatial():
    with pytest.raises(FeatureUnsupported):
        resolve_label_dimension(_stack(), "x", "reduce_dimension")


# --- parse_temporal_label ---------------------------------------------------------


@pytest.mark.parametrize(
    "value",
    [
        "2024-01-02T00:00:00Z",
        "2024-01-02",
        "2024-01-02T01:00:00+01:00",
        date(2024, 1, 2),
        datetime(2024, 1, 2),
        datetime(2024, 1, 2, 1, tzinfo=timezone(timedelta(hours=1))),
    ],
)
def test_parse_temporal_label(value):
    assert parse_temporal_label(value) == datetime(2024, 1, 2)


@pytest.mark.parametrize("value", ["B04", 3, None])
def test_parse_temporal_label_not_a_date(value):
    with pytest.raises(ValueError):
        parse_temporal_label(value)


# --- processes on a cube without a temporal dimension ----------------------------


def _run(process_id, cube, **arguments):
    pg = {
        "process_graph": {
            "r": {
                "process_id": process_id,
                "arguments": {"data": {"from_parameter": "cube"}, **arguments},
                "result": True,
            }
        }
    }
    fn = OpenEOProcessGraph(pg_data=pg).to_callable(process_registry=process_registry)
    return fn(named_parameters={"cube": cube})


_MEAN = {
    "process_graph": {
        "m": {
            "process_id": "mean",
            "arguments": {"data": {"from_parameter": "data"}},
            "result": True,
        }
    }
}


def test_reduce_t_twice_is_dimension_not_available():
    """ADR 0016 decision 3: a reduced cube has no `t` to reduce."""
    reduced = _run("reduce_dimension", _stack(), dimension="t", reducer=_MEAN)
    assert not reduced.has_temporal_dimension
    with pytest.raises(DimensionNotAvailable):
        _run("reduce_dimension", reduced, dimension="t", reducer=_MEAN)


def test_apply_dimension_t_without_t_is_dimension_not_available():
    reduced = RasterStack.without_temporal_dimension(_image())
    with pytest.raises(DimensionNotAvailable):
        _run("apply_dimension", reduced, dimension="t", process=_MEAN)


def test_reduce_spatial_dimension_is_unsupported():
    with pytest.raises(FeatureUnsupported):
        _run("reduce_dimension", _stack(), dimension="x", reducer=_MEAN)


def test_aggregate_spatial_without_t_gives_no_t():
    polygon = {
        "type": "Polygon",
        "coordinates": [[[0, 0], [40, 0], [40, 20], [0, 20], [0, 0]]],
    }
    zones = VectorCube(geometries=[polygon], crs="EPSG:32631")
    pg = {
        "process_graph": {
            "r": {
                "process_id": "aggregate_spatial",
                "arguments": {
                    "data": {"from_parameter": "cube"},
                    "geometries": {"from_parameter": "zones"},
                    "reducer": _MEAN,
                },
                "result": True,
            }
        }
    }
    fn = OpenEOProcessGraph(pg_data=pg).to_callable(process_registry=process_registry)
    cube = fn(
        named_parameters={
            "cube": RasterStack.without_temporal_dimension(_image()),
            "zones": zones,
        }
    )
    assert cube.dims == ("geometry", "bands")
    assert cube.values.tolist() == [[1.0, 1.0]]
