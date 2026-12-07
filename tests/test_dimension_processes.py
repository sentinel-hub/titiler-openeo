"""dimension_labels, drop_dimension, rename_dimension, add_dimension (ADR 0016 §2.5)."""

from datetime import datetime

import numpy as np
import pytest
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from rio_tiler.models import ImageData

from titiler.openeo.errors import (
    DimensionExists,
    DimensionLabelCountMismatch,
    DimensionNotAvailable,
    FeatureUnsupported,
)
from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.data_model import RasterStack
from titiler.openeo.processes.implementations.vector_model import VectorCube

DATES = [datetime(2024, 1, 1), datetime(2024, 1, 2)]
BOUNDS = (0.0, 0.0, 40.0, 20.0)  # 4 x 2 pixels


def _image(bands=("B04", "B08"), value=1.0):
    return ImageData(
        np.ma.MaskedArray(np.full((len(bands), 2, 4), value, "float32")),
        bounds=BOUNDS,
        crs="EPSG:32631",
        band_descriptions=list(bands),
    )


def _raster(dates=DATES, bands=("B04", "B08")):
    return RasterStack.from_images({date: _image(bands) for date in dates})


def _vector():
    return VectorCube(
        geometries=[
            {"type": "Point", "coordinates": [0.0, 0.0]},
            {"type": "Point", "coordinates": [1.0, 1.0]},
        ],
        values=np.ma.MaskedArray(np.arange(8, dtype="float64").reshape(2, 2, 2)),
        dims=("geometry", "t", "bands"),
        labels={"t": list(DATES), "bands": ["B04", "B08"]},
    )


def _node(process_id, **arguments):
    return {"process_id": process_id, "arguments": arguments}


def _run(cube, *nodes):
    """Run a chain of nodes; each node's `data` is the previous result."""
    graph = {}
    previous = {"from_parameter": "cube"}
    for i, (process_id, arguments) in enumerate(nodes):
        graph[f"n{i}"] = _node(process_id, data=previous, **arguments)
        previous = {"from_node": f"n{i}"}
    graph[f"n{len(nodes) - 1}"]["result"] = True
    fn = OpenEOProcessGraph(pg_data={"process_graph": graph}).to_callable(
        process_registry=process_registry
    )
    return fn(named_parameters={"cube": cube})


MEAN = {
    "process_graph": {
        "m": _node("mean", data={"from_parameter": "data"}) | {"result": True}
    }
}
FIRST = {
    "process_graph": {
        "f": _node("first", data={"from_parameter": "data"}) | {"result": True}
    }
}
ABSOLUTE = {
    "process_graph": {
        "a": _node("absolute", x={"from_parameter": "x"}) | {"result": True}
    }
}


def test_registered():
    for name in ("dimension_labels", "drop_dimension", "rename_dimension"):
        assert name in process_registry[None]


# --- dimension_labels ---------------------------------------------------------


@pytest.mark.parametrize(
    "dimension,expected",
    [
        ("t", ["2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z"]),
        ("time", ["2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z"]),
        ("bands", ["B04", "B08"]),
        ("x", [5.0, 15.0, 25.0, 35.0]),
        ("y", [15.0, 5.0]),
    ],
)
def test_raster_dimension_labels(dimension, expected):
    assert _run(_raster(), ("dimension_labels", {"dimension": dimension})) == expected


def test_vector_dimension_labels():
    cube = _vector()
    assert _run(cube, ("dimension_labels", {"dimension": "bands"})) == ["B04", "B08"]
    assert _run(cube, ("dimension_labels", {"dimension": "t"})) == [
        "2024-01-01T00:00:00Z",
        "2024-01-02T00:00:00Z",
    ]
    assert (
        _run(cube, ("dimension_labels", {"dimension": "geometry"})) == cube.geometries
    )


def test_dimension_labels_missing():
    with pytest.raises(DimensionNotAvailable):
        _run(_raster(), ("dimension_labels", {"dimension": "geometry"}))


def test_dimension_labels_same_as_filter_labels():
    """The labels that dimension_labels gives select in filter_labels."""
    condition = {
        "process_graph": {
            "c": _node("eq", x={"from_parameter": "value"}, y="B08") | {"result": True}
        }
    }
    out = _run(
        _raster(),
        ("filter_labels", {"dimension": "bands", "condition": condition}),
        ("dimension_labels", {"dimension": "bands"}),
    )
    assert out == ["B08"]


# --- rename_dimension -----------------------------------------------------------


def test_raster_rename_dimension_survives_later_processes():
    """The new name stays after a process that rebuilds the stack (apply)."""
    out = _run(
        _raster(),
        ("rename_dimension", {"source": "bands", "target": "spectral_bands"}),
        ("apply", {"process": ABSOLUTE}),
        ("dimension_labels", {"dimension": "spectral_bands"}),
    )
    assert out == ["B04", "B08"]


def test_raster_rename_dimension_old_name_is_gone():
    renamed = _run(_raster(), ("rename_dimension", {"source": "t", "target": "date"}))
    assert renamed.dimension_names() == ("x", "y", "date", "bands")
    with pytest.raises(DimensionNotAvailable):
        renamed.dimension_labels("t")


def test_raster_reduce_renamed_dimension():
    out = _run(
        _raster(),
        ("rename_dimension", {"source": "t", "target": "date"}),
        ("reduce_dimension", {"dimension": "date", "reducer": MEAN}),
    )
    assert not out.has_temporal_dimension
    assert out.dimension_names() == ("x", "y", "bands")


def test_raster_filter_temporal_on_renamed_dimension():
    out = _run(
        _raster(),
        ("rename_dimension", {"source": "t", "target": "date"}),
        (
            "filter_temporal",
            {"extent": ["2024-01-02", "2024-01-03"], "dimension": "date"},
        ),
        ("dimension_labels", {"dimension": "date"}),
    )
    assert out == ["2024-01-02T00:00:00Z"]


def test_rename_dimension_errors():
    with pytest.raises(DimensionExists):
        _run(_raster(), ("rename_dimension", {"source": "t", "target": "bands"}))
    with pytest.raises(DimensionNotAvailable):
        _run(_raster(), ("rename_dimension", {"source": "z", "target": "w"}))
    with pytest.raises(FeatureUnsupported):
        _run(_raster(), ("rename_dimension", {"source": "x", "target": "lon"}))
    with pytest.raises(FeatureUnsupported):
        _run(_vector(), ("rename_dimension", {"source": "geometry", "target": "g"}))


def test_vector_rename_dimension():
    out = _run(_vector(), ("rename_dimension", {"source": "t", "target": "date"}))
    assert out.dims == ("geometry", "date", "bands")
    assert out.dimension_type("date") == "temporal"
    reduced = _run(
        out,
        ("reduce_dimension", {"dimension": "date", "reducer": FIRST}),
    )
    assert reduced.dims == ("geometry", "bands")
    np.testing.assert_array_equal(reduced.values, [[0, 1], [4, 5]])


def test_vector_to_raster_keeps_renamed_names():
    cube = _vector()
    cube = _run(cube, ("rename_dimension", {"source": "t", "target": "date"}))
    target = RasterStack.from_images({DATES[0]: _image(("b",))})
    pg = {
        "process_graph": {
            "r": _node(
                "vector_to_raster",
                data={"from_parameter": "cube"},
                target={"from_parameter": "target"},
            )
            | {"result": True}
        }
    }
    fn = OpenEOProcessGraph(pg_data=pg).to_callable(process_registry=process_registry)
    out = fn(named_parameters={"cube": cube, "target": target})
    assert out.dimension_names() == ("x", "y", "date", "bands")


# --- drop_dimension -------------------------------------------------------------


def test_raster_drop_temporal_with_one_label():
    out = _run(_raster(dates=DATES[:1]), ("drop_dimension", {"name": "t"}))
    assert not out.has_temporal_dimension
    assert out.dimension_names() == ("x", "y", "bands")


def test_raster_drop_bands_then_add_again():
    out = _run(
        _raster(bands=("ndvi",)),
        ("drop_dimension", {"name": "bands"}),
    )
    assert out.dimension_names() == ("x", "y", "t")
    assert out.first.count == 1  # the slices keep their band axis
    with pytest.raises(DimensionNotAvailable):
        _run(out, ("dimension_labels", {"dimension": "bands"}))
    again = _run(
        out, ("add_dimension", {"name": "bands", "label": "ndvi2", "type": "bands"})
    )
    assert again.dimension_labels("bands") == ["ndvi2"]


def test_drop_dimension_with_more_labels():
    with pytest.raises(DimensionLabelCountMismatch):
        _run(_raster(), ("drop_dimension", {"name": "t"}))
    with pytest.raises(DimensionLabelCountMismatch):
        _run(_vector(), ("drop_dimension", {"name": "bands"}))


def test_drop_dimension_errors():
    with pytest.raises(FeatureUnsupported):
        _run(_raster(), ("drop_dimension", {"name": "x"}))
    with pytest.raises(DimensionNotAvailable):
        _run(_raster(), ("drop_dimension", {"name": "z"}))


def test_vector_drop_dimension():
    cube = _run(
        _vector(),
        ("filter_bands", {"bands": ["B08"]}),
        ("drop_dimension", {"name": "bands"}),
    )
    assert cube.dims == ("geometry", "t")
    np.testing.assert_array_equal(cube.values, [[1, 3], [5, 7]])


# --- add_dimension and the bands reducer -----------------------------------------


def test_bands_reducer_removes_the_bands_dimension():
    """`reduce_dimension(bands)` then `add_dimension(bands)`: the NDVI pattern."""
    reduced = _run(
        _raster(), ("reduce_dimension", {"dimension": "bands", "reducer": MEAN})
    )
    assert reduced.dimension_names() == ("x", "y", "t")
    out = _run(
        reduced, ("add_dimension", {"name": "bands", "label": "ndvi", "type": "bands"})
    )
    assert out.dimension_labels("bands") == ["ndvi"]
    assert out.first.band_descriptions == ["ndvi"]


def test_raster_add_temporal_dimension():
    reduced = _run(_raster(), ("reduce_dimension", {"dimension": "t", "reducer": MEAN}))
    out = _run(
        reduced,
        ("add_dimension", {"name": "t", "label": "2024-05-01", "type": "temporal"}),
        ("dimension_labels", {"dimension": "t"}),
    )
    assert out == ["2024-05-01T00:00:00Z"]


def test_raster_add_dimension_errors():
    with pytest.raises(DimensionExists):
        _run(
            _raster(),
            ("add_dimension", {"name": "t", "label": "2024-05-01", "type": "temporal"}),
        )
    with pytest.raises(FeatureUnsupported):
        _run(
            _raster(),
            (
                "add_dimension",
                {"name": "date", "label": "2024-05-01", "type": "temporal"},
            ),
        )
    with pytest.raises(FeatureUnsupported):
        _run(
            _raster(), ("add_dimension", {"name": "z", "label": "1", "type": "spatial"})
        )
    with pytest.raises(DimensionExists):
        _run(
            _raster(),
            ("add_dimension", {"name": "bands", "label": "b", "type": "bands"}),
        )


def test_vector_add_dimension():
    out = _run(_vector(), ("add_dimension", {"name": "statistic", "label": "mean"}))
    assert out.dims == ("geometry", "t", "bands", "statistic")
    assert out.labels["statistic"] == ["mean"]
    assert out.values.shape == (2, 2, 2, 1)
    with pytest.raises(DimensionExists):
        _run(_vector(), ("add_dimension", {"name": "t", "label": "x"}))


def test_vector_add_dimension_to_geometries_only():
    cube = VectorCube(geometries=[{"type": "Point", "coordinates": [0.0, 0.0]}])
    out = _run(
        cube,
        ("add_dimension", {"name": "t", "label": "2024-01-01", "type": "temporal"}),
    )
    assert out.dims == ("geometry", "t")
    assert out.labels["t"] == [datetime(2024, 1, 1)]
    assert np.ma.getmaskarray(out.values).all()
