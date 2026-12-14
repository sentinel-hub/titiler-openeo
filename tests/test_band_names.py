"""Band names: one source, and the GTiff output (ADR 0016 §2.2, §2.7).

The labels of the bands dimension come from the stack. A process reads them
there, not from the `band_descriptions` of a slice. The GTiff output writes
them as the band descriptions.
"""

from datetime import datetime

import numpy as np
import pytest
import rasterio
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from rasterio.crs import CRS
from rio_tiler.models import ImageData

from titiler.openeo.processes import process_registry
from titiler.openeo.processes.implementations.data_model import RasterStack

DATES = [datetime(2024, 1, 1), datetime(2024, 1, 2)]
BOUNDS = (0.0, 0.0, 80.0, 40.0)


def _image(names=("B04", "B08")):
    array = np.stack([np.full((4, 8), i + 1.0, "float32") for i in range(len(names))])
    return ImageData(
        np.ma.MaskedArray(array),
        bounds=BOUNDS,
        crs="EPSG:32631",
        band_descriptions=list(names),
    )


def _eager(dates=DATES, names=("B04", "B08")):
    return RasterStack.from_images({date: _image(names) for date in dates})


def _lazy(names=("B04", "B08"), reader_names=("B04_b1", "B08_b1")):
    """A stack as load_collection gives it: the reader names its bands itself."""
    return RasterStack(
        tasks=[(lambda: _image(reader_names), {"datetime": date}) for date in DATES],
        timestamp_fn=lambda asset: asset["datetime"],
        width=8,
        height=4,
        bounds=BOUNDS,
        dst_crs=CRS.from_epsg(32631),
        band_names=list(names),
    )


def _node(process_id, **arguments):
    return {"process_id": process_id, "arguments": arguments}


def _callback(process_id, **arguments):
    return {"process_graph": {"c": _node(process_id, **arguments) | {"result": True}}}


MEAN = _callback("mean", data={"from_parameter": "data"})
ADD = _callback("add", x={"from_parameter": "x"}, y={"from_parameter": "y"})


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


def _gtiff(cube, *nodes):
    """Return the band descriptions and the band count of the GTiff output."""
    result = _run(cube, *nodes, ("save_result", {"format": "GTiff"}))
    with rasterio.MemoryFile(result.data) as memfile, memfile.open() as src:
        return src.descriptions, src.count


# --- RasterStack.band_labels ---------------------------------------------------


def test_band_labels_come_from_the_stack():
    stack = _lazy()
    assert stack.band_labels() == ["B04", "B08"]
    assert stack[DATES[0]].band_descriptions == ["B04", "B08"]


def test_band_labels_without_bands_dimension():
    reduced = _run(
        _eager(), ("reduce_dimension", {"dimension": "bands", "reducer": MEAN})
    )
    assert reduced.band_labels() == []


def test_band_labels_for_another_count():
    """Declared names that do not fit the read bands (a multi-band asset)."""
    stack = _lazy(names=("visual",), reader_names=("visual_b1", "visual_b2"))
    image = stack[DATES[0]]
    assert stack.band_labels_for(2, image) == ["visual_b1", "visual_b2"]
    assert stack.band_labels_for(3) == ["b1", "b2", "b3"]


@pytest.mark.parametrize(
    "nodes",
    [
        [("reduce_dimension", {"dimension": "t", "reducer": MEAN})],
        [("apply_dimension", {"dimension": "bands", "process": MEAN})],
        [("filter_bands", {"bands": ["B08"]})],
        [("rename_labels", {"dimension": "bands", "target": ["red", "nir"]})],
        [("resample_spatial", {"resolution": 20})],
    ],
    ids=["reduce-t", "apply_dimension-bands", "filter_bands", "rename", "resample"],
)
def test_processes_keep_stack_and_slices_in_step(nodes):
    """After each process, the stack labels are the labels of its slices."""
    out = _run(_lazy(), *nodes)
    labels = out.band_labels()
    for image in out.values():
        assert list(image.band_descriptions) == labels
        assert image.count == len(labels)


# --- merge_cubes reads the model ----------------------------------------------


def test_merge_cube_after_drop_dimension_bands():
    """A cube without a bands dimension is merged with each band (spec example 4).

    Before, the slice kept its old band name, so merge_cubes added it as a
    third band.
    """
    single = _eager(names=("ndvi",))
    graph = {
        "drop": _node(
            "drop_dimension", data={"from_parameter": "single"}, name="bands"
        ),
        "merge": _node(
            "merge_cubes",
            cube1={"from_parameter": "cube"},
            cube2={"from_node": "drop"},
            overlap_resolver=ADD,
        )
        | {"result": True},
    }
    fn = OpenEOProcessGraph(pg_data={"process_graph": graph}).to_callable(
        process_registry=process_registry
    )
    out = fn(named_parameters={"cube": _eager(), "single": single})
    assert out.band_labels() == ["B04", "B08"]
    np.testing.assert_array_equal(out.first.array[:, 0, 0], [2.0, 3.0])


def test_merge_keeps_dimension_names():
    renamed = _run(_eager(), ("rename_dimension", {"source": "t", "target": "date"}))
    other = _eager(names=("B11",))
    graph = {
        "merge": _node(
            "merge_cubes",
            cube1={"from_parameter": "cube"},
            cube2={"from_parameter": "other"},
        )
        | {"result": True},
    }
    fn = OpenEOProcessGraph(pg_data={"process_graph": graph}).to_callable(
        process_registry=process_registry
    )
    out = fn(named_parameters={"cube": renamed, "other": other})
    assert out.dimension_names() == ("x", "y", "date", "bands")
    assert out.band_labels() == ["B04", "B08", "B11"]


def test_merge_of_two_cubes_without_bands_has_no_bands_dimension():
    reduce = ("reduce_dimension", {"dimension": "bands", "reducer": MEAN})
    a = _run(_eager(), reduce)
    b = _run(_eager(), reduce)
    graph = {
        "merge": _node(
            "merge_cubes",
            cube1={"from_parameter": "a"},
            cube2={"from_parameter": "b"},
            overlap_resolver=ADD,
        )
        | {"result": True},
    }
    fn = OpenEOProcessGraph(pg_data={"process_graph": graph}).to_callable(
        process_registry=process_registry
    )
    out = fn(named_parameters={"a": a, "b": b})
    assert not out.has_bands_dimension
    np.testing.assert_array_equal(out.first.array[0, 0, 0], 3.0)


# --- GTiff band descriptions (§2.7) --------------------------------------------


def test_gtiff_one_slice_writes_band_names():
    assert _gtiff(_eager(dates=DATES[:1])) == (("B04", "B08"), 2)


def test_gtiff_lazy_stack_writes_stack_names_not_reader_names():
    reduce = ("reduce_dimension", {"dimension": "t", "reducer": MEAN})
    assert _gtiff(_lazy(), reduce) == (("B04", "B08"), 2)


def test_gtiff_after_rename_labels():
    rename = ("rename_labels", {"dimension": "bands", "target": ["red", "nir"]})
    assert _gtiff(_eager(dates=DATES[:1]), rename) == (("red", "nir"), 2)


def test_gtiff_more_slices_writes_date_and_band():
    assert _gtiff(_eager()) == (
        (
            "2024-01-01T00:00:00Z_B04",
            "2024-01-01T00:00:00Z_B08",
            "2024-01-02T00:00:00Z_B04",
            "2024-01-02T00:00:00Z_B08",
        ),
        4,
    )


def test_gtiff_without_bands_dimension_writes_dates():
    reduce = ("reduce_dimension", {"dimension": "bands", "reducer": MEAN})
    assert _gtiff(_eager(), reduce) == (
        ("2024-01-01T00:00:00Z", "2024-01-02T00:00:00Z"),
        2,
    )
    one = _run(_eager(dates=DATES[:1]), reduce)
    assert _gtiff(one) == ((None,), 1)
