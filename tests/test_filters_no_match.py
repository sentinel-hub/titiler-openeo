"""Filters with no match on a raster cube (ADR 0016 §2.6).

As in the openEO specification, a filter with no match is not an error: the
dimension has no labels. An empty cube passes through the other processes.
Only `save_result` gives the error (`DataCubeEmpty`, ADR 0016 §6 decision 2).
"""

from datetime import datetime

import numpy as np
import pytest
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from rio_tiler.models import ImageData

from titiler.openeo.errors import DataCubeEmpty, DimensionMissing, OpenEOException
from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.data_model import RasterStack

DATES = [datetime(2024, 1, 1), datetime(2024, 1, 2)]


def _image():
    return ImageData(
        np.ma.MaskedArray(np.ones((2, 2, 4), "float32")),
        bounds=(0.0, 0.0, 40.0, 20.0),
        crs="EPSG:32631",
        band_descriptions=["B04", "B08"],
    )


def _eager(dates=DATES):
    return RasterStack.from_images({date: _image() for date in dates})


def _lazy():
    return RasterStack(
        tasks=[(lambda: _image(), {"datetime": date}) for date in DATES],
        timestamp_fn=lambda asset: asset["datetime"],
        band_names=["B04", "B08"],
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


NEVER = {
    "process_graph": {
        "c": _node("eq", x={"from_parameter": "value"}, y="nothing") | {"result": True}
    }
}
MEAN = {
    "process_graph": {
        "m": _node("mean", data={"from_parameter": "data"}) | {"result": True}
    }
}
ABSOLUTE = {
    "process_graph": {
        "a": _node("absolute", x={"from_parameter": "x"}) | {"result": True}
    }
}
NO_T = ("filter_labels", {"dimension": "t", "condition": NEVER})
NO_BANDS = ("filter_labels", {"dimension": "bands", "condition": NEVER})
SAVE = ("save_result", {"format": "GTiff"})


@pytest.mark.parametrize("cube", [_eager, _lazy], ids=["eager", "lazy"])
def test_filter_labels_t_no_match_gives_empty_cube(cube):
    out = _run(cube(), NO_T)
    assert len(out) == 0
    assert out.has_temporal_dimension
    assert out.dimension_labels("t") == []


@pytest.mark.parametrize("cube", [_eager, _lazy], ids=["eager", "lazy"])
def test_filter_labels_bands_no_match_gives_zero_bands(cube):
    out = _run(cube(), NO_BANDS)
    assert out.dimension_labels("t") == DATES
    assert out.dimension_labels("bands") == []
    assert [img.count for img in out.values()] == [0, 0]
    assert _run(cube(), NO_BANDS, ("dimension_labels", {"dimension": "bands"})) == []


@pytest.mark.parametrize(
    "nodes",
    [
        [NO_T],
        [("filter_temporal", {"extent": ["2030-01-01", "2030-02-01"]})],
        [NO_T, ("apply", {"process": ABSOLUTE})],
        [NO_T, ("reduce_dimension", {"dimension": "t", "reducer": MEAN})],
        [NO_T, ("reduce_dimension", {"dimension": "bands", "reducer": MEAN})],
        [NO_T, ("apply_dimension", {"dimension": "t", "process": MEAN})],
        [
            NO_T,
            (
                "aggregate_temporal_period",
                {"period": "month", "reducer": MEAN},
            ),
        ],
        [NO_T, ("rename_labels", {"dimension": "bands", "target": ["a", "b"]})],
        [NO_BANDS],
        [NO_BANDS, ("apply", {"process": ABSOLUTE})],
        [NO_BANDS, ("reduce_dimension", {"dimension": "t", "reducer": MEAN})],
    ],
    ids=[
        "filter_labels-t",
        "filter_temporal",
        "apply",
        "reduce-t",
        "reduce-bands",
        "apply_dimension-t",
        "aggregate_temporal_period",
        "rename_labels",
        "filter_labels-bands",
        "zero-bands-apply",
        "zero-bands-reduce-t",
    ],
)
def test_only_save_result_gives_the_error(nodes):
    """The error comes from save_result, not from the processes before it."""
    _run(_eager(), *nodes)  # no error
    with pytest.raises(DataCubeEmpty) as error:
        _run(_eager(), *nodes, SAVE)
    assert error.value.code == "DataCubeEmpty"
    assert error.value.status_code == 400


@pytest.mark.parametrize("format", ["GTiff", "PNG", "JPEG"])
def test_save_result_of_an_empty_cube(format):
    one_date = DATES[:1]  # PNG and JPEG write one slice
    with pytest.raises(DataCubeEmpty, match="empty"):
        _run(_eager(one_date), NO_T, ("save_result", {"format": format}))
    with pytest.raises(DataCubeEmpty, match="no bands"):
        _run(_eager(one_date), NO_BANDS, ("save_result", {"format": format}))


def test_reduce_bands_of_zero_bands_is_not_an_error():
    """The reducer gets an empty array: as in the specification, not an error."""
    out = _run(
        _eager(),
        NO_BANDS,
        ("reduce_dimension", {"dimension": "bands", "reducer": MEAN}),
    )
    assert out.dimension_names() == ("x", "y", "t")


def test_filter_bands_without_bands_dimension():
    reduced = _run(
        _eager(), ("reduce_dimension", {"dimension": "bands", "reducer": MEAN})
    )
    with pytest.raises(DimensionMissing, match="band dimension is missing") as error:
        _run(reduced, ("filter_bands", {"bands": ["B04"]}))
    assert error.value.code == "DimensionMissing"


def test_filter_bands_unknown_band_is_unchanged():
    with pytest.raises(OpenEOException) as error:
        _run(_eager(), ("filter_bands", {"bands": ["B99"]}))
    assert error.value.code == "BandNotAvailable"


def test_filter_bbox_without_pixel_keeps_no_data_available():
    """A raster cannot have a width or height of zero (ADR 0016 §2.6)."""
    extent = {"west": 100, "south": 100, "east": 200, "north": 200, "crs": 32631}
    with pytest.raises(OpenEOException) as error:
        _run(_eager(), ("filter_bbox", {"extent": extent}))
    assert error.value.code == "NoDataAvailable"
