"""apply_dimension over the temporal dimension of a raster cube.

A process that gives one value along `t` (for example `mean`) returns an
array without the temporal axis. Before, this axis was read as the bands
axis: with as many bands as dates, each date got the mean of one band and
no error came (ADR 0016 §6, decision 5).
"""

from datetime import datetime

import numpy as np
import pytest
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from rio_tiler.models import ImageData

from titiler.openeo.errors import FeatureUnsupported
from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.data_model import RasterStack


def _stack(n_dates, bands=("B04", "B08")):
    """Pixel value = 10 * date number + band index."""
    return RasterStack.from_images(
        {
            datetime(2024, 1, day): ImageData(
                np.ma.MaskedArray(
                    np.stack(
                        [
                            np.full((2, 2), 10.0 * day + b, "float32")
                            for b in range(len(bands))
                        ]
                    )
                ),
                bounds=(0, 0, 20, 20),
                crs="EPSG:32631",
                band_descriptions=list(bands),
            )
            for day in range(1, n_dates + 1)
        }
    )


def _callback(process_id, **arguments):
    return {
        "process_graph": {
            "c": {"process_id": process_id, "arguments": arguments, "result": True}
        }
    }


MEAN = _callback("mean", data={"from_parameter": "data"})
ABSOLUTE = _callback("absolute", x={"from_parameter": "data"})


def _apply_t(cube, process, **arguments):
    graph = {
        "a": {
            "process_id": "apply_dimension",
            "arguments": {
                "data": {"from_parameter": "cube"},
                "dimension": "t",
                "process": process,
                **arguments,
            },
            "result": True,
        }
    }
    fn = OpenEOProcessGraph(pg_data={"process_graph": graph}).to_callable(
        process_registry=process_registry
    )
    return fn(named_parameters={"cube": cube})


@pytest.mark.parametrize(
    "n_dates,bands",
    [
        (2, ("B04", "B08")),
        (3, ("B04", "B08")),
        (2, ("B04",)),
        (3, ("B04", "B08", "B11")),
    ],
    ids=["dates=bands", "dates>bands", "one-band", "3x3"],
)
def test_fewer_values_along_t_is_unsupported(n_dates, bands):
    """Before: wrong data (dates = bands) or ValueError (500)."""
    with pytest.raises(FeatureUnsupported, match="reduce_dimension"):
        _apply_t(_stack(n_dates, bands), MEAN)


def test_one_date_and_one_value_keeps_the_date():
    out = _apply_t(_stack(1), MEAN)
    assert out.dimension_labels("t") == [datetime(2024, 1, 1)]
    assert out.band_labels() == ["B04", "B08"]
    np.testing.assert_array_equal(out.first.array[:, 0, 0], [10.0, 11.0])


def test_same_number_of_values_keeps_dates_and_bands():
    out = _apply_t(_stack(2), ABSOLUTE)
    assert out.dimension_labels("t") == [datetime(2024, 1, 1), datetime(2024, 1, 2)]
    assert out.band_labels() == ["B04", "B08"]
    assert [img.array[:, 0, 0].tolist() for img in out.values()] == [
        [10.0, 11.0],
        [20.0, 21.0],
    ]


def test_mean_with_target_dimension_is_unchanged():
    """With a target dimension, the values go to the new dimension (spec)."""
    out = _apply_t(_stack(2), MEAN, target_dimension="stat")
    np.testing.assert_array_equal(out.first.array[:, 0, 0], [15.0, 16.0])
