"""Labeled arrays in callbacks (ADR 0016 §2.4, issue #511)."""

from datetime import datetime, timezone

import numpy as np
import pytest
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from rio_tiler.models import ImageData

from titiler.openeo.errors import (
    ArrayElementNotAvailable,
    ArrayElementParameterConflict,
    ArrayElementParameterMissing,
    ArrayNotLabeled,
)
from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.arrays import (
    array_element,
    array_find_label,
    array_labels,
)
from titiler.openeo.processes.implementations.callbacks import (
    DIMENSION_LABELS_PARAMETER,
)
from titiler.openeo.processes.implementations.data_model import RasterStack
from titiler.openeo.processes.implementations.labels import (
    callback_labels,
    find_label_index,
)
from titiler.openeo.processes.implementations.vector_model import VectorCube

DATES = [datetime(2024, 1, 1), datetime(2024, 1, 2)]


def _raster():
    """Two dates, bands B04 (4, 40) and B08 (8, 80)."""
    images = {}
    for scale, date in zip((1, 10), DATES):
        array = np.ma.MaskedArray(
            np.stack([np.full((2, 2), 4.0), np.full((2, 2), 8.0)]).astype("float32")
            * scale
        )
        images[date] = ImageData(array, band_descriptions=["B04", "B08"])
    return RasterStack.from_images(images)


def _vector():
    """Two points, dims (geometry, t, bands), values = 100*g + 10*t + band."""
    values = np.ma.MaskedArray(
        np.array(
            [
                [[100 * g + 10 * t + b for b in range(2)] for t in range(2)]
                for g in range(2)
            ],
            dtype="float64",
        )
    )
    return VectorCube(
        geometries=[
            {"type": "Point", "coordinates": [0.0, 0.0]},
            {"type": "Point", "coordinates": [1.0, 1.0]},
        ],
        values=values,
        dims=("geometry", "t", "bands"),
        labels={"t": list(DATES), "bands": ["B04", "B08"]},
    )


def _node(process_id, **arguments):
    return {"process_id": process_id, "arguments": arguments}


def _callback(nodes):
    """A callback graph; the last node is the result."""
    graph = {name: dict(node) for name, node in nodes.items()}
    graph[list(graph)[-1]]["result"] = True
    return {"process_graph": graph}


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


DATA = {"from_parameter": "data"}


def _element(**arguments):
    return _callback({"e": _node("array_element", data=DATA, **arguments)})


def _slice_means(stack):
    return [float(img.array.mean()) for img in stack.values()]


# --- raster cubes -----------------------------------------------------------


def test_raster_bands_reducer_array_element_label():
    """The example of issue #511: `label="B08"` in a bands reducer."""
    out = _run(
        "reduce_dimension", _raster(), dimension="bands", reducer=_element(label="B08")
    )
    assert _slice_means(out) == [8.0, 80.0]


def test_raster_bands_reducer_label_is_same_as_index():
    by_label = _run(
        "reduce_dimension", _raster(), dimension="bands", reducer=_element(label="B04")
    )
    by_index = _run(
        "reduce_dimension", _raster(), dimension="bands", reducer=_element(index=0)
    )
    assert _slice_means(by_label) == _slice_means(by_index) == [4.0, 40.0]


def test_raster_bands_reducer_ndvi_with_labels():
    """NDVI written with band names, a common openEO pattern."""
    reducer = _callback(
        {
            "red": _node("array_element", data=DATA, label="B04"),
            "nir": _node("array_element", data=DATA, label="B08"),
            "num": _node("subtract", x={"from_node": "nir"}, y={"from_node": "red"}),
            "den": _node("add", x={"from_node": "nir"}, y={"from_node": "red"}),
            "ndvi": _node("divide", x={"from_node": "num"}, y={"from_node": "den"}),
        }
    )
    out = _run("reduce_dimension", _raster(), dimension="bands", reducer=reducer)
    assert _slice_means(out) == pytest.approx([1 / 3, 1 / 3])


@pytest.mark.parametrize("label", ["2024-01-02T00:00:00Z", "2024-01-02"])
def test_raster_temporal_reducer_array_element_label(label):
    out = _run(
        "reduce_dimension", _raster(), dimension="t", reducer=_element(label=label)
    )
    assert _slice_means(out) == [60.0]


def test_raster_bands_reducer_array_find_label():
    """`array_find_label` gives the index for `array_element`."""
    reducer = _callback(
        {
            "i": _node("array_find_label", data=DATA, label="B08"),
            "e": _node("array_element", data=DATA, index={"from_node": "i"}),
        }
    )
    out = _run("reduce_dimension", _raster(), dimension="bands", reducer=reducer)
    assert _slice_means(out) == [8.0, 80.0]


def test_raster_bands_reducer_unknown_label():
    with pytest.raises(ArrayElementNotAvailable, match="'B12'"):
        _run(
            "reduce_dimension",
            _raster(),
            dimension="bands",
            reducer=_element(label="B12"),
        )


def test_raster_bands_reducer_unknown_label_return_nodata():
    out = _run(
        "reduce_dimension",
        _raster(),
        dimension="bands",
        reducer=_element(label="B12", return_nodata=True),
    )
    for img in out.values():
        assert np.ma.getmaskarray(img.array).all()


def test_derived_array_has_no_labels():
    """The result of `array_apply` is not the callback's data: no labels."""
    reducer = _callback(
        {
            "abs": _node(
                "array_apply",
                data=DATA,
                process=_callback({"a": _node("absolute", x={"from_parameter": "x"})}),
            ),
            "e": _node("array_element", data={"from_node": "abs"}, label="B08"),
        }
    )
    with pytest.raises(ArrayNotLabeled):
        _run("reduce_dimension", _raster(), dimension="bands", reducer=reducer)


def test_raster_unnamed_bands_get_placeholder_labels():
    images = {
        date: ImageData(
            np.ma.MaskedArray(np.stack([np.full((2, 2), 1.0), np.full((2, 2), 2.0)]))
        )
        for date in DATES
    }
    stack = RasterStack.from_images(images)
    out = _run(
        "reduce_dimension", stack, dimension="bands", reducer=_element(label="b2")
    )
    assert _slice_means(out) == [2.0, 2.0]


def test_raster_apply_dimension_bands_array_element_label():
    out = _run(
        "apply_dimension", _raster(), dimension="bands", process=_element(label="B08")
    )
    assert _slice_means(out) == [8.0, 80.0]


def test_raster_apply_dimension_bands_single_date():
    stack = RasterStack.from_images({DATES[0]: _raster()[DATES[0]]})
    out = _run(
        "apply_dimension", stack, dimension="bands", process=_element(label="B08")
    )
    assert _slice_means(out) == [8.0]


# --- vector cubes -----------------------------------------------------------


def test_vector_bands_reducer_array_element_label():
    out = _run(
        "reduce_dimension", _vector(), dimension="bands", reducer=_element(label="B08")
    )
    assert out.dims == ("geometry", "t")
    np.testing.assert_array_equal(out.values, [[1, 11], [101, 111]])


@pytest.mark.parametrize("label", ["2024-01-02T00:00:00Z", "2024-01-02"])
def test_vector_temporal_reducer_array_element_label(label):
    out = _run(
        "reduce_dimension", _vector(), dimension="t", reducer=_element(label=label)
    )
    assert out.dims == ("geometry", "bands")
    np.testing.assert_array_equal(out.values, [[10, 11], [110, 111]])


# --- the array processes ----------------------------------------------------


def test_registered():
    for name in ("array_labels", "array_find_label"):
        assert name in process_registry[None]


def test_array_element_index_and_label_conflict():
    with pytest.raises(ArrayElementParameterConflict):
        array_element(_raster(), index=0, label="2024-01-01")


def test_array_element_index_or_label_missing():
    with pytest.raises(ArrayElementParameterMissing):
        array_element(_raster())


def test_array_element_label_on_plain_array():
    with pytest.raises(ArrayNotLabeled):
        array_element(np.arange(3), label="a")


def test_array_element_label_on_dict():
    """A dict is a labeled array, for example a `context` dict (#511)."""
    assert array_element({"indicator": 3, "scale": 2}, label="scale") == 2


def test_array_element_return_nodata_on_index():
    assert array_element([1, 2], index=5, return_nodata=True) is None
    out = array_element(np.zeros((2, 3, 3)), index=5, return_nodata=True)
    assert out.shape == (3, 3) and np.ma.getmaskarray(out).all()


def test_array_labels():
    data = np.zeros((2, 3))
    labeled = {"data": data, DIMENSION_LABELS_PARAMETER: ["B04", "B08"]}
    assert array_labels(data, named_parameters=labeled) == ["B04", "B08"]
    # Without labels: the indices, as the specification says.
    assert array_labels(data) == [0, 1]
    assert array_labels([5, 6, 7]) == [0, 1, 2]


def test_array_labels_temporal_are_rfc3339_strings():
    assert array_labels(_raster()) == ["2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z"]


def test_array_find_label():
    data = np.zeros((2, 3))

    def labeled():
        # A new dict for each call: the decorator writes into it.
        return {"data": data, DIMENSION_LABELS_PARAMETER: ["B04", "B08"]}

    assert array_find_label(data, "B08", named_parameters=labeled()) == 1
    assert array_find_label(data, "B12", named_parameters=labeled()) is None
    assert array_find_label(data, "B08") is None
    assert array_find_label(_raster(), "2024-01-02") == 1


def test_callback_labels_need_the_callback_data():
    data = np.zeros((2, 3))
    other = np.zeros((2, 3))
    parameters = {"data": data, DIMENSION_LABELS_PARAMETER: ["a", "b"]}
    assert callback_labels(data, parameters) == ["a", "b"]
    assert callback_labels(other, parameters) is None
    # The labels must fit the first axis.
    assert (
        callback_labels(data, {"data": data, DIMENSION_LABELS_PARAMETER: ["a"]}) is None
    )


def test_find_label_index_typing():
    labels = ["1", 2, datetime(2024, 1, 2, tzinfo=timezone.utc)]
    assert find_label_index(labels, 1) is None  # a string is not a number
    assert find_label_index(labels, "1") == 0
    assert find_label_index(labels, 2.0) == 1
    assert find_label_index(labels, "2024-01-02T00:00:00Z") == 2
    assert find_label_index(labels, "2024-01-02") == 2
    assert find_label_index(labels, "not a date") is None
    assert find_label_index([True], 1) is None
