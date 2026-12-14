"""Tests for the shared dimension names (ADR 0016 §2.1)."""

import importlib
from datetime import datetime

import numpy as np
import pytest
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from rio_tiler.models import ImageData

from titiler.openeo.errors import DimensionNotAvailable
from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.arrays import rename_labels
from titiler.openeo.processes.implementations.data_model import RasterStack
from titiler.openeo.processes.implementations.dimensions import (
    canonical_dimension,
    is_bands_dimension,
    is_temporal_dimension,
    placeholder_band_names,
    require_temporal_dimension,
)


def _stack():
    img = ImageData(
        np.ma.array(np.arange(2 * 2 * 2, dtype="float32").reshape(2, 2, 2)),
        band_descriptions=["B04", "B08"],
    )
    return RasterStack.from_images(
        {datetime(2024, 4, 1): img, datetime(2024, 4, 2): img}
    )


@pytest.mark.parametrize("name", ["t", "temporal", "time", "T", "Time"])
def test_temporal_aliases(name):
    assert is_temporal_dimension(name)
    assert not is_bands_dimension(name)
    assert canonical_dimension(name) == "t"


@pytest.mark.parametrize("name", ["bands", "spectral", "Bands"])
def test_bands_aliases(name):
    assert is_bands_dimension(name)
    assert not is_temporal_dimension(name)
    assert canonical_dimension(name) == "bands"


@pytest.mark.parametrize("name", ["x", "y", "geometry", "other"])
def test_other_names_have_no_canonical_form(name):
    assert canonical_dimension(name) is None


def test_require_temporal_dimension():
    require_temporal_dimension(None)
    require_temporal_dimension("time")
    with pytest.raises(DimensionNotAvailable) as error:
        require_temporal_dimension("bands")
    assert error.value.dimension == "bands"
    assert error.value.code == "DimensionNotAvailable"
    assert error.value.status_code == 400


def test_placeholder_band_names_match_rio_tiler():
    assert placeholder_band_names(0) == []
    assert placeholder_band_names(3) == ["b1", "b2", "b3"]
    img = ImageData(np.ma.array(np.zeros((3, 2, 2), "float32")))
    assert img.band_descriptions == placeholder_band_names(3)


def test_one_dimension_not_available_class():
    """The raster process modules use the openEO error, not their own class."""
    for name in ("apply", "filter", "reduce"):
        module = importlib.import_module(
            f"titiler.openeo.processes.implementations.{name}"
        )
        assert module.DimensionNotAvailable is DimensionNotAvailable


def _graph(process_id, arguments):
    return {
        "process_graph": {
            "r": {
                "process_id": process_id,
                "arguments": {"data": {"from_parameter": "data"}, **arguments},
                "result": True,
            }
        }
    }


_ABSOLUTE = {
    "process_graph": {
        "a": {
            "process_id": "absolute",
            "arguments": {"x": {"from_parameter": "data"}},
            "result": True,
        }
    }
}
_MEAN = {
    "process_graph": {
        "m": {
            "process_id": "mean",
            "arguments": {"data": {"from_parameter": "data"}},
            "result": True,
        }
    }
}
_TRUE = {
    "process_graph": {
        "c": {
            "process_id": "eq",
            "arguments": {"x": 1, "y": 1},
            "result": True,
        }
    }
}


@pytest.mark.parametrize(
    "process_id,arguments",
    [
        ("reduce_dimension", {"dimension": "xyz", "reducer": _MEAN}),
        ("apply_dimension", {"dimension": "xyz", "process": _ABSOLUTE}),
        (
            "filter_temporal",
            {"extent": ["2024-04-01", "2024-04-03"], "dimension": "xyz"},
        ),
        ("filter_labels", {"dimension": "xyz", "condition": _TRUE}),
        ("rename_labels", {"dimension": "xyz", "target": ["a", "b"]}),
    ],
)
def test_unknown_dimension_is_openeo_error(process_id, arguments):
    """A wrong dimension name gives the openEO error (400), not a 500."""
    fn = OpenEOProcessGraph(pg_data=_graph(process_id, arguments)).to_callable(
        process_registry=process_registry
    )
    with pytest.raises(DimensionNotAvailable) as error:
        fn(named_parameters={"data": _stack()})
    assert error.value.status_code == 400
    assert "'xyz'" in error.value.message


def test_rename_unnamed_bands_uses_placeholders():
    img = ImageData(np.ma.array(np.zeros((2, 2, 2), "float32")), band_descriptions=[])
    stack = RasterStack.from_images({datetime(2024, 4, 1): img})
    out = rename_labels(stack, "bands", target=["x"], source=["b2"])
    assert out.first.band_descriptions == ["b1", "x"]
