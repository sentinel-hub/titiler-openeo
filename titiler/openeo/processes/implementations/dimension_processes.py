"""The processes on the dimensions of a data cube (ADR 0016 §2.5).

`dimension_labels`, `drop_dimension`, `rename_dimension` and `add_dimension`
work on raster and vector data cubes, with the dimension interface of
ADR 0016 §2.2.

A raster cube (`RasterStack`) has the dimensions `x`, `y`, an optional
temporal dimension and an optional bands dimension. The names of the
temporal and the bands dimension can change. The slices always keep a band
axis, also when the cube has no bands dimension.
"""

import dataclasses
from datetime import datetime
from typing import Any, Dict, List, Union

import numpy
from rio_tiler.models import ImageData

from ...errors import (
    DimensionExists,
    DimensionLabelCountMismatch,
    DimensionNotAvailable,
    FeatureUnsupported,
    ProcessParameterInvalid,
)
from .data_model import RasterStack
from .dimensions import (
    BANDS_TYPE,
    GEOMETRY_TYPE,
    SPATIAL_TYPE,
    TEMPORAL_TYPE,
    parse_temporal_label,
    resolve_dimension,
)
from .labels import output_label
from .vector_model import VectorCube

__all__ = [
    "add_dimension",
    "dimension_labels",
    "drop_dimension",
    "rename_dimension",
]

Cube = Union[RasterStack, VectorCube]


def _resolve(data: Any, name: str) -> str:
    """Return the name of a dimension of the cube, or DimensionNotAvailable."""
    if not isinstance(data, (RasterStack, VectorCube)):
        raise DimensionNotAvailable(name)
    return resolve_dimension(data, name)


def _exists(data: Cube, name: str) -> bool:
    """Return True if the cube has a dimension with this name (or alias)."""
    try:
        resolve_dimension(data, name)
    except DimensionNotAvailable:
        return False
    return True


def _copy(data: RasterStack) -> RasterStack:
    """Return a new stack with the slices and the dimension names of `data`.

    The input cube can be used by another process of the graph, so a process
    never changes it.
    """
    return data.filter_keys(data.keys())


def _temporal_label(label: Any, process: str) -> datetime:
    """Return a temporal label as a naive UTC datetime."""
    try:
        return parse_temporal_label(label)
    except ValueError as error:
        raise ProcessParameterInvalid(
            f"{process}: the label {label!r} of a temporal dimension is not a "
            "date. Use an RFC 3339 date, for example '2024-05-01' or "
            "'2024-05-01T00:00:00Z'."
        ) from error


def dimension_labels(data: Cube, dimension: str) -> List[Any]:
    """Return the labels of a dimension, in the order of the cube.

    Temporal labels are RFC 3339 strings. The labels of `x` and `y` are the
    coordinates of the pixel centers. The labels of `geometry` are the
    geometries (GeoJSON).

    Raises:
        DimensionNotAvailable: If the cube has no such dimension.

    """
    name = _resolve(data, dimension)
    return [output_label(label) for label in data.dimension_labels(name)]


def drop_dimension(data: Cube, name: str) -> Cube:
    """Drop a dimension that has one label.

    Raises:
        DimensionNotAvailable: If the cube has no such dimension.
        DimensionLabelCountMismatch: If the dimension has more than one label
            (or none).
        FeatureUnsupported: For a spatial dimension, or the geometry
            dimension of a vector cube.

    """
    resolved = _resolve(data, name)
    kind = data.dimension_type(resolved)
    if kind in (SPATIAL_TYPE, GEOMETRY_TYPE):
        raise FeatureUnsupported(
            f"drop_dimension: the {kind} dimension '{resolved}' cannot be dropped."
        )
    count = len(data.dimension_labels(resolved))
    if count != 1:
        raise DimensionLabelCountMismatch(
            f"drop_dimension: the dimension '{resolved}' has {count} labels. "
            "Only a dimension with one label can be dropped: reduce or filter "
            "it first."
        )

    if isinstance(data, VectorCube):
        axis = data.dims.index(resolved)
        assert data.values is not None  # a dimension other than geometry
        return dataclasses.replace(
            data,
            values=data.values.take(0, axis=axis),
            dims=tuple(dim for dim in data.dims if dim != resolved),
            labels={k: v for k, v in data.labels.items() if k != resolved},
            dim_types={k: v for k, v in data.dim_types.items() if k != resolved},
        )

    if kind == TEMPORAL_TYPE:
        only = data[data.keys()[0]]
        return RasterStack.without_temporal_dimension(only).copy_dimension_names(data)
    # The slices keep their one band axis.
    return _copy(data).set_dimension_names(**{BANDS_TYPE: None})


def rename_dimension(data: Cube, source: str, target: str) -> Cube:
    """Rename a dimension.

    The labels and the values do not change. Later processes find the
    dimension by its new name, and `t`/`bands` aliases still find it by type.

    Raises:
        DimensionNotAvailable: If the cube has no dimension `source`.
        DimensionExists: If the cube has a dimension `target`.
        FeatureUnsupported: For a spatial dimension or the geometry dimension
            (ADR 0016 §6, decision 4).

    """
    resolved = _resolve(data, source)
    if target == resolved:
        return data
    if target in data.dimension_names():
        raise DimensionExists(f"A dimension with the name '{target}' already exists.")
    kind = data.dimension_type(resolved)
    if kind in (SPATIAL_TYPE, GEOMETRY_TYPE):
        raise FeatureUnsupported(
            f"rename_dimension: the {kind} dimension '{resolved}' cannot be "
            "renamed: the output formats and the spatial processes need its name."
        )

    if isinstance(data, VectorCube):
        dim_types = {k: v for k, v in data.dim_types.items() if k != resolved}
        dim_types[target] = kind
        return dataclasses.replace(
            data,
            dims=tuple(target if dim == resolved else dim for dim in data.dims),
            labels={
                (target if k == resolved else k): v for k, v in data.labels.items()
            },
            dim_types=dim_types,
        )

    return _copy(data).set_dimension_names(**{kind: target})


def _add_vector_dimension(
    data: VectorCube, name: str, label: Any, type: str
) -> VectorCube:
    """add_dimension on a vector data cube: a new last axis with one label."""
    if type in (SPATIAL_TYPE, GEOMETRY_TYPE):
        raise FeatureUnsupported(
            f"add_dimension: a vector data cube cannot get a {type} dimension."
        )
    if type == TEMPORAL_TYPE:
        label = _temporal_label(label, "add_dimension")
    if data.values is None:
        values = numpy.ma.masked_all((len(data), 1), dtype=object)
    else:
        values = data.values[..., numpy.newaxis]
    return dataclasses.replace(
        data,
        values=values,
        dims=data.dims + (name,),
        labels={**data.labels, name: [label]},
        dim_types={**data.dim_types, name: type},
    )


def _label_bands(data: RasterStack, name: str, label: Any) -> RasterStack:
    """add_dimension of type bands on a raster cube: name its one band."""
    bands = [n for n in data.dimension_names() if data.dimension_type(n) == BANDS_TYPE]
    if bands:
        count = len(data.dimension_labels(bands[0]))
        if count > 1:
            raise DimensionExists(
                f"A dimension with the name '{name}' already exists: the data cube "
                f"has {count} bands, so a new single-label band dimension cannot "
                "be added. Reduce the spectral dimension first."
            )
    names = [str(label)]

    def relabel(img: ImageData) -> ImageData:
        return ImageData(
            img.array,
            assets=img.assets,
            crs=img.crs,
            bounds=img.bounds,
            band_descriptions=names,
            metadata=img.metadata or {},
        )

    return data.map_images(relabel, band_names=names).set_dimension_names(
        **{BANDS_TYPE: name}
    )


def add_dimension(
    data: Cube, name: str, label: Union[str, float], type: str = "other"
) -> Cube:
    """Add a dimension with one label.

    On a raster cube:

    - `bands`: the cube gets a bands dimension with the one band `label`.
      A cube with one band (for example after `ndvi`) also gets it: its band
      gets the name `label`. A cube with more bands gives DimensionExists.
    - `temporal`: a cube without a temporal dimension gets one, with the
      date `label`.
    - `other`: not a real dimension: an extra slice with the label in its
      metadata (unchanged behavior, ADR 0016 §5).
    - `spatial`: FeatureUnsupported.

    On a vector cube, a new last dimension with one label (no data in it if
    the cube had geometries only).

    Raises:
        DimensionExists: If the cube has a dimension with this name.
        FeatureUnsupported: For a dimension that the cube kind cannot have.
        ProcessParameterInvalid: For a temporal label that is not a date.

    """
    if not isinstance(data, (RasterStack, VectorCube)) and not data:
        # An empty cube from create_data_cube (unchanged behavior).
        return RasterStack.from_images(
            {
                datetime.now(): ImageData(
                    # As `array_create()` without data.
                    numpy.ma.masked_array(numpy.empty((1, 1, 1), dtype=numpy.uint8)),
                    metadata={"dimension": name, "label": label, "type": type},
                    bounds=(0, 0, 1, 1),
                    crs="EPSG:4326",
                )
            }
        )

    if isinstance(data, RasterStack) and type in (BANDS_TYPE, "spectral"):
        # Before the name check: naming the one band of a cube is the usual
        # way to tell two cubes apart before merge_cubes (spec example 3a).
        return _label_bands(data, name, label)

    if _exists(data, name):
        raise DimensionExists(f"A dimension with the name '{name}' already exists.")

    if isinstance(data, VectorCube):
        return _add_vector_dimension(data, name, label, type)

    if type == SPATIAL_TYPE:
        raise FeatureUnsupported(
            "add_dimension: a raster data cube cannot get another spatial dimension."
        )
    if type == TEMPORAL_TYPE:
        if data.has_temporal_dimension:
            raise FeatureUnsupported(
                "add_dimension: a raster data cube can have only one temporal "
                "dimension."
            )
        key = _temporal_label(label, "add_dimension")
        only = data[data.keys()[0]]
        stack = RasterStack.from_images({key: only})
        return stack.copy_dimension_names(data).set_dimension_names(
            **{TEMPORAL_TYPE: name}
        )

    # type "other": unchanged behavior, an extra slice with the label in its
    # metadata (a raster cube has no other dimension, ADR 0016 §5).
    image_refs = data.get_image_refs()
    if not image_refs:
        raise ValueError("No image refs available for metadata")
    _, first_ref = image_refs[0]
    new_data: Dict[datetime, ImageData] = dict(data.items())
    new_data[datetime.now()] = ImageData(
        numpy.ma.masked_array(
            numpy.zeros((1, first_ref.height, first_ref.width)), mask=True
        ),
        metadata={"dimension": name, "label": label, "type": type},
        crs=first_ref.crs,
        bounds=first_ref.bounds,
    )
    return RasterStack.from_images(new_data)
