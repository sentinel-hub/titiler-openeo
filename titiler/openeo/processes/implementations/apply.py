"""titiler.openeo.processes Apply.

CRITICAL DEVELOPER WARNING - CALLBACK INVOCATION PATTERN
========================================================

The ``process``/callback passed to ``apply``, ``apply_dimension`` and ``array_apply``
is an openEO process graph compiled by openeo_pg_parser_networkx. Its ``node_callable``
memoizes each node's result in a **shared** ``results_cache`` (and mutates the graph's
``resolved_kwargs`` on every call). Therefore you MUST call each callback EXACTLY ONCE
per operation.

KEY REQUIREMENTS:
-----------------
1. **NEVER iterate and call the callback per element/image**
   ❌ BAD:  results = [process(x=item) for item in data]
   ✅ GOOD: stacked = stack_all(data); result = process(x=stacked)

   Calling the callback more than once returns the FIRST call's cached result for
   every subsequent call (and, run concurrently, corrupts argument resolution —
   e.g. a child ``max`` ends up with no ``data``). Rely on numpy broadcasting to map
   a vectorized callback over every element in a single call instead.

2. **Pass the callback a REALIZED numpy array, not a lazy/duck-array view.**
   Many processes type-check their input with ``isinstance(x, numpy.ndarray)``
   (e.g. ``max``, ``array_element``), so a lazy view is rejected. Realize the stack
   before calling the callback.

3. **Forward the enclosing ``named_parameters``.** A callback may reference an
   outer-scope parameter via ``from_parameter`` — e.g. ``array_apply`` running
   ``neq(x, max(data))`` where ``data`` is the enclosing ``apply_dimension`` array.
   When a process invokes a child callback it must merge its own parameters on top
   of the inherited ones, never replace them.

4. **Why this matters:** the single-call rule is the same caching pitfall documented
   in reduce.py; it has caused production issues (silent wrong results) more than once.

5. **Testing requirements:** cover these processes with *process-graph* integration
   tests (build an ``OpenEOProcessGraph`` and run it via ``to_callable``), not only
   plain-Python callbacks — the latter have no shared cache and hide the bug.

``_apply_spectral_dimension_stack`` evaluates the callback ONCE on the whole stack
(bands moved to the front, broadcasting across time) for exactly this reason.
"""

import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple, Union

import morecantile
import numpy
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from rasterio.enums import MergeAlg
from rasterio.features import bounds as geometry_bounds
from rasterio.features import rasterize

from ...errors import DimensionNotAvailable  # noqa: F401 (imported from here)
from ...errors import FeatureUnsupported, GeometriesOverlap, ProcessParameterInvalid
from .callbacks import recompute_each_call
from .data_model import ImageData, RasterStack
from .dimensions import TEMPORAL_TYPE, label_dimension_type, placeholder_band_names
from .geometry_grid import (
    AREA_TYPES,
    as_vector_cube,
    geometries_on_grid,
    grid_transform,
    stack_grid,
    window_bounds,
)
from .labels import labeled_parameters
from .vector_generic import apply_vector
from .vector_model import VectorCube

__all__ = [
    "apply",
    "apply_dimension",
    "apply_polygon",
    "xyz_to_bbox",
    "xyz_to_tileinfo",
]


def _dimension_labels(labels: Optional[Sequence[Any]], count: int) -> List[str]:
    """Labels of a dimension after ``apply_dimension`` computed ``count`` values.

    Per the openEO ``apply_dimension`` spec, the labels are preserved when the
    number of values is unchanged. Otherwise they become incrementing integers
    starting from zero, which ``rename_labels`` can change afterwards.
    """
    if labels and len(labels) == count:
        return [str(label) for label in labels]
    return [str(i) for i in range(count)]


def _band_labels(names: Optional[Sequence[str]], count: int) -> List[str]:
    """Return the band names for a callback, or placeholders if they do not fit."""
    if names and len(names) == count:
        return list(names)
    return placeholder_band_names(count)


def _band_count(array: numpy.ndarray) -> int:
    """Band count of an ImageData built from ``array`` (2-D is one band)."""
    return 1 if array.ndim == 2 else array.shape[0]


def _stack_rasterstack(data: RasterStack) -> numpy.ma.MaskedArray:
    """Realize a RasterStack into a ``(n, bands, height, width)`` masked array.

    Callbacks must receive a **real** numpy array, not a lazy view: many openEO
    processes type-check their input with ``isinstance(x, numpy.ndarray)``
    (e.g. ``max``, ``array_element``), which any lazy/duck-array fails. Stacking
    here realizes each image exactly once (cached on the RasterStack), which is
    unavoidable for a temporal/whole-cube operation anyway.
    """
    return numpy.ma.stack([data[key].array for key in data.keys()])


def apply(
    data: Union[RasterStack, VectorCube],
    process: Callable,
    context: Optional[Any] = None,
    named_parameters: Optional[Dict[str, Any]] = None,
) -> Union[RasterStack, VectorCube]:
    """Apply a unary process to every value in a RasterStack.

    The callback is evaluated ONCE on the stacked array (see the module-level
    warning): images are stacked to ``(n, bands, height, width)``, the vectorized
    callback maps over every value, then the result is split back per timestamp.
    Calling the callback per image (the previous design) returned the first image's
    cached result for every subsequent image.

    The enclosing ``named_parameters`` (set by the executor) are forwarded to the
    callback, so that it can use a parameter of the enclosing process graph
    (e.g. a UDP or service parameter, ``gt(x, {"from_parameter": "threshold"})``).

    For a vector data cube, the process gets all the values of the cube in
    one array. The geometries and the labels do not change.
    """
    if isinstance(data, VectorCube):
        return apply_vector(data, process, context, named_parameters)

    keys = list(data.keys())
    if not keys:
        return data

    # Stack to a realized (n, bands, h, w) array and call the callback ONCE.
    stacked = _stack_rasterstack(data)
    result = numpy.asanyarray(
        process(
            stacked,
            positional_parameters={"x": 0},
            named_parameters={
                **(named_parameters or {}),
                "x": stacked,
                "context": context,
            },
        )
    )

    # Preserve each image's metadata. Realizing the stack above already cached the
    # ImageData instances, so ``data[key]`` is a cache hit (no extra I/O).
    out: Dict[Any, ImageData] = {}
    for i, key in enumerate(keys):
        img = data[key]
        out[key] = ImageData(
            result[i],
            assets=img.assets,
            crs=img.crs,
            bounds=img.bounds,
            band_descriptions=img.band_descriptions,
        )
    return RasterStack.from_images(out)


def apply_dimension(
    data: RasterStack,
    process: Callable,
    dimension: str,
    target_dimension: Optional[str] = None,
    context: Optional[Any] = None,
) -> RasterStack:
    """Apply a process to all values along a dimension of a data cube.

    Args:
        data: A RasterStack data cube
        process: Process to be applied on all values along the given dimension.
                The process must accept an array and return an array.
        dimension: The name of the source dimension to apply the process on
        target_dimension: The name of the target dimension or None to use the source dimension
        context: Additional data to be passed to the process

    Returns:
        A data cube with the newly computed values

    Raises:
        DimensionNotAvailable: If the specified dimension does not exist
        ValueError: If the input data is invalid or the process returns invalid data
    """
    # Parameters to pass to the process
    positional_parameters = {"data": 0}
    named_parameters = {"context": context}

    kind = label_dimension_type(data, dimension, "apply_dimension")

    # Handle temporal dimension
    if kind == TEMPORAL_TYPE:
        # With one date, there is nothing to apply along.
        if len(data) <= 1:
            return data

        return _apply_temporal_dimension(
            data, process, positional_parameters, named_parameters, target_dimension
        )

    # Handle spectral dimension
    else:
        # Check if we have a single-image stack
        if len(data) == 1:
            # Get the single image and apply on its spectral dimension
            key = next(iter(data))
            result_img = _apply_spectral_dimension_single_image(
                data[key],
                process,
                positional_parameters,
                named_parameters,
                band_names=data.band_names,
            )
            return RasterStack.from_images({key: result_img})
        else:
            return _apply_spectral_dimension_stack(
                data, process, positional_parameters, named_parameters
            )


def _apply_temporal_dimension(
    data: RasterStack,
    process: Callable,
    positional_parameters: Dict,
    named_parameters: Dict,
    target_dimension: Optional[str],
) -> RasterStack:
    """Apply a process to the temporal dimension of a RasterStack.

    The callback receives the temporal series as a lazy array view of shape
    ``(n_times, bands, height, width)`` (realized on access via ``numpy.asarray``)
    and must return a numpy array.

    Args:
        data: A RasterStack with temporal dimension
        process: A process function to apply on the temporal dimension
        positional_parameters: Positional parameters for the process
        named_parameters: Named parameters for the process
        target_dimension: Optional target dimension name

    Returns:
        A RasterStack with the process applied to the temporal dimension

    Raises:
        ValueError: If the process returns invalid data
    """
    if not isinstance(data, dict):
        raise ValueError("Expected a RasterStack for temporal dimension processing")
    if not data:
        # An empty cube stays empty; save_result gives DataCubeEmpty (ADR 0016 §2.6).
        return data

    # Per the openEO ``apply_dimension`` spec the callback receives the values
    # along the dimension as an array (a labeled array), not the datacube itself.
    # It must be a realized numpy array: callbacks include processes that type-check
    # with ``isinstance(x, numpy.ndarray)`` (e.g. ``max``).
    stacked = _stack_rasterstack(data)

    # Apply the process to the temporal dimension (call the callback ONCE).
    # The callback's data is a labeled array: its labels are the dates.
    result_array = process(
        stacked,  # Pass as positional argument: (n_times, bands, height, width)
        positional_parameters=positional_parameters,
        named_parameters=labeled_parameters(
            named_parameters, stacked, list(data.keys())
        ),
    )

    # Validate the result
    if not isinstance(result_array, numpy.ndarray):
        raise ValueError(
            "The process must return a numpy array for temporal dimension processing"
        )

    # Get metadata from first ImageRef WITHOUT loading pixel data
    image_refs = data.get_image_refs()
    if not image_refs:
        raise ValueError("No image refs available for metadata")
    first_key, first_ref = image_refs[0]

    # If target_dimension is None, preserve the temporal dimension with processed values
    # Create a new stack with the same keys but processed data
    if target_dimension is None:
        # A process that gives one value along `t` (for example `mean`) drops
        # the leading axis: (bands, height, width). Never read the bands axis
        # as the temporal axis, also when the two have the same size.
        if result_array.ndim == stacked.ndim - 1:
            result_array = result_array[numpy.newaxis, ...]
        if result_array.ndim != stacked.ndim:
            raise ValueError(
                "The process must return an array of shape (values, bands, height, "
                f"width) for temporal dimension processing, got {result_array.shape}."
            )
        if result_array.shape[0] != len(data):
            # The specification gives integer labels 0..n-1 to the temporal
            # dimension; the temporal labels of a raster cube are dates.
            raise FeatureUnsupported(
                f"apply_dimension: the process gives {result_array.shape[0]} "
                f"value(s) along the temporal dimension for {len(data)} date(s). "
                "A raster data cube cannot have temporal labels that are not "
                "dates. Use reduce_dimension for one value, or apply_dimension "
                "with a target_dimension."
            )

        result = {}
        for i, key in enumerate(data.keys()):
            result[key] = ImageData(
                result_array[i],
                assets=[key],
                crs=first_ref.crs,
                bounds=first_ref.bounds,
                band_descriptions=_dimension_labels(
                    data.band_labels(), _band_count(result_array[i])
                ),
                metadata={
                    "applied_dimension": "temporal",
                },
            )
        return RasterStack.from_images(result)
    else:
        # Replace the temporal dimension with the target dimension: the source
        # ("t") dimension is removed and its per-timestamp values become the new
        # (e.g. spectral) bands of a SINGLE image. The temporal axis must therefore
        # be folded into the band axis, otherwise the ImageData stays 4-D and later
        # rendering (e.g. save_result GTiff) fails with
        # "too many values to unpack (expected 3)".
        #   (n_times, bands, height, width) -> (n_times * bands, height, width)
        collapsed = result_array
        if collapsed.ndim == 4:
            n_times, n_bands = collapsed.shape[:2]
            collapsed = collapsed.reshape(n_times * n_bands, *collapsed.shape[2:])
        elif collapsed.ndim == 2:
            collapsed = collapsed[numpy.newaxis, ...]
        # else: 3-D already has the leading axis acting as the band axis.

        # The target dimension is not the source dimension, so the labels are
        # always incrementing integers from zero (apply_dimension spec), also
        # when there is one band per timestamp.
        band_descriptions = _dimension_labels(None, collapsed.shape[0])

        result_img = ImageData(
            collapsed,
            assets=list(data.keys()),
            crs=first_ref.crs,
            bounds=first_ref.bounds,
            band_descriptions=band_descriptions,
            metadata={
                "applied_dimension": "temporal",
                "target_dimension": target_dimension,
            },
        )
        # Use the first key from the image_refs as the result key
        return RasterStack.from_images({first_key: result_img})


def _apply_spectral_dimension_single_image(
    data: ImageData,
    process: Callable,
    positional_parameters: Dict,
    named_parameters: Dict,
    band_names: Optional[Sequence[str]] = None,
) -> ImageData:
    """Apply a process to the spectral dimension of a single ImageData.

    Args:
        data: An ImageData with spectral dimension
        process: A process function to apply on the spectral dimension
        positional_parameters: Positional parameters for the process
        named_parameters: Named parameters for the process
        band_names: The band names of the cube (the labels of the callback's
            data). The band descriptions of `data` if not given.

    Returns:
        An ImageData with the process applied to the spectral dimension
    """
    # Apply process to the spectral dimension
    # Pass the array (bands, height, width) to the process, with the band
    # names as its labels.
    array = data.array
    labels = _band_labels(band_names or data.band_descriptions, array.shape[0])
    result_array = process(
        array,  # Pass the numpy array, not the ImageData object
        positional_parameters=positional_parameters,
        named_parameters=labeled_parameters(named_parameters, array, labels),
    )

    # Ensure result maintains spatial dimensions
    # If result is scalar or 1D, broadcast it to spatial dimensions
    if isinstance(result_array, (int, float, numpy.number)):
        # Scalar result - broadcast to spatial shape
        result_array = numpy.full((data.height, data.width), result_array)
    elif result_array.ndim == 1:
        # 1D array - needs to be reshaped
        if len(result_array) == 1:
            # Single value - broadcast to spatial shape
            result_array = numpy.full((data.height, data.width), result_array[0])
        else:
            # Multiple values - this shouldn't happen for spectral reduction to scalar
            result_array = result_array.reshape(
                (len(result_array), data.height, data.width)
            )
    elif result_array.ndim == 2:
        # 2D array (height, width) - add band dimension
        result_array = result_array[numpy.newaxis, :]
    # else: 3D array (bands, height, width) - already correct shape

    return ImageData(
        result_array,
        assets=data.assets,
        crs=data.crs,
        bounds=data.bounds,
        band_descriptions=_dimension_labels(
            data.band_descriptions, _band_count(result_array)
        ),
        metadata={
            "applied_dimension": "spectral",
        },
    )


def _apply_spectral_dimension_stack(
    data: RasterStack,
    process: Callable,
    positional_parameters: Dict,
    named_parameters: Dict,
) -> RasterStack:
    """Apply a process to the spectral dimension of each image in a RasterStack.

    Args:
        data: A RasterStack with spectral dimension
        process: A process function to apply on the spectral dimension
        positional_parameters: Positional parameters for the process
        named_parameters: Named parameters for the process

    Returns:
        A RasterStack with the process applied to the spectral dimension of each image

    Raises:
        ValueError: If the process returns invalid data
    """
    if not isinstance(data, dict):
        raise ValueError("Expected a RasterStack for spectral dimension processing")
    if not data:
        # An empty cube stays empty; save_result gives DataCubeEmpty (ADR 0016 §2.6).
        return data

    # CRITICAL: evaluate the callback EXACTLY ONCE on the whole stack, never once
    # per image. The openEO executor (openeo_pg_parser_networkx) memoizes each
    # callback node by id in a shared results_cache, so a per-image loop returns
    # the FIRST image's cached result for every other timestamp — silently
    # collapsing every slice to the first one (e.g. dropping the data of every
    # acquisition but the first). This is the same bug class fixed for apply /
    # array_apply / temporal apply_dimension; see the module-level warning.
    keys = list(data.keys())
    images = [data[k] for k in keys]

    # Stack to (time, bands, height, width), then move bands to the front so the
    # callback's band-wise ops (array_element indexes axis 0) operate on bands
    # while broadcasting across time. numpy.ma.stack (not numpy.stack) preserves
    # the per-image nodata masks. Mirrors _reduce_spectral_dimension_stack.
    stacked = numpy.ma.stack([img.array for img in images], axis=0)
    transposed = numpy.moveaxis(stacked, 1, 0)  # (bands, time, height, width)

    # The callback's data is a labeled array: its labels are the band names.
    band_labels = data.band_labels_for(transposed.shape[0])
    result_array = process(
        transposed,
        positional_parameters=positional_parameters,
        named_parameters=labeled_parameters(named_parameters, transposed, band_labels),
    )

    if not isinstance(result_array, numpy.ndarray):
        raise ValueError(
            "The process must return a numpy array for spectral dimension processing"
        )

    # Map the result back to per-time (out_bands, height, width) slices.
    if result_array.ndim == 4:
        # (out_bands, time, height, width) -> (time, out_bands, height, width)
        per_time = numpy.moveaxis(result_array, 1, 0)
    elif result_array.ndim == 3:
        # (time, height, width) -> (time, 1, height, width): spectral dim reduced
        # to a single band.
        per_time = result_array[:, numpy.newaxis, :, :]
    else:
        raise ValueError(
            "The spectral process must return a 3D (time, height, width) or 4D "
            f"(out_bands, time, height, width) array, got shape {result_array.shape}."
        )

    if per_time.shape[0] != len(keys):
        raise ValueError(
            f"The spectral process changed the temporal dimension size "
            f"(expected {len(keys)}, got {per_time.shape[0]})."
        )

    # The band labels are preserved only when the band count is unchanged.
    labels = _dimension_labels(data.band_labels(), per_time.shape[1])
    result = {}
    for i, (key, img) in enumerate(zip(keys, images)):
        result[key] = ImageData(
            per_time[i],
            assets=img.assets,
            crs=img.crs,
            bounds=img.bounds,
            band_descriptions=labels,
            metadata={
                "applied_dimension": "spectral",
            },
        )

    return RasterStack.from_images(result)


def xyz_to_bbox(
    data: Dict[str, Any],
    context: Optional[Any] = None,
) -> BoundingBox:
    """Apply process on ArrayLike."""

    # find x, y and z attributes
    if not all(k in data for k in ["x", "y", "z"]):
        raise ValueError("Missing x, y or z attributes in data")
    tile: morecantile.Tile = morecantile.Tile(
        x=data["x"],
        y=data["y"],
        z=data["z"],
    )
    tilematrixset = "WebMercatorQuad"
    tms = morecantile.tms.get(tilematrixset)
    tile_bounds = list(tms.xy_bounds(morecantile.Tile(x=tile.x, y=tile.y, z=tile.z)))
    bbox = BoundingBox(
        west=tile_bounds[0],
        south=tile_bounds[1],
        east=tile_bounds[2],
        north=tile_bounds[3],
        crs=tms.crs.to_epsg() or tms.crs.to_wkt(),
    )

    return bbox


def xyz_to_tileinfo(
    x: int,
    y: int,
    z: int,
    stage: str = "test",
    context: Optional[Any] = None,
) -> Dict:
    """Convert XYZ coordinates to tile information."""

    return {
        "x": x,
        "y": y,
        "z": z,
        "stage": stage,
        "context": context or {},
    }


_MERGE_ADD = MergeAlg.add


def _polygon_window(
    geometry: Dict[str, Any], grid: Any
) -> Optional[Tuple[slice, slice]]:
    """Return the grid-aligned pixel window of the bounds of a polygon.

    openEO apply_polygon: a sub data cube covers "the smallest possible
    grid-aligned extent of the corresponding polygon". None if the polygon is
    outside the grid.
    """
    width, height, _, _ = grid
    minx, miny, maxx, maxy = geometry_bounds(geometry)
    inverse = ~grid_transform(grid)
    col0, row0 = inverse * (minx, maxy)
    col1, row1 = inverse * (maxx, miny)
    rows = slice(
        max(math.floor(min(row0, row1)), 0), min(math.ceil(max(row0, row1)), height)
    )
    cols = slice(
        max(math.floor(min(col0, col1)), 0), min(math.ceil(max(col0, col1)), width)
    )
    if rows.stop <= rows.start or cols.stop <= cols.start:
        return None
    return rows, cols


def _polygon_index(
    cube: VectorCube, grid: Any
) -> Tuple[numpy.ndarray, List[Tuple[int, Tuple[slice, slice]]]]:
    """Return the polygon number of each pixel, and the window of each polygon.

    The number of a pixel is the number (1, 2...) of the polygon that covers
    it, 0 for no polygon. A polygon covers a pixel if the pixel center is in
    the polygon. Empty geometries are ignored, and so are polygons outside the
    grid.

    Raises:
        ProcessParameterInvalid: For a geometry that is not a polygon, or no
            polygon.
        GeometriesOverlap: If a pixel is in more than one polygon.
    """
    geometries = geometries_on_grid(cube, grid)
    others = sorted(
        {g["type"] for g in geometries if g and g["type"] not in AREA_TYPES}
    )
    if others:
        raise ProcessParameterInvalid(
            f"apply_polygon: the geometries must be polygons, got {others}."
        )
    shapes = [(g, n) for n, g in enumerate(geometries, 1) if g is not None]
    if not shapes:
        raise ProcessParameterInvalid("apply_polygon: there is no polygon.")
    width, height, _, _ = grid
    options = {
        "out_shape": (height, width),
        "transform": grid_transform(grid),
        "fill": 0,
        "dtype": "int32",
    }
    count = rasterize([(g, 1) for g, _ in shapes], merge_alg=_MERGE_ADD, **options)
    if (count > 1).any():
        raise GeometriesOverlap(
            f"apply_polygon: the polygons overlap on {int((count > 1).sum())} "
            "pixels. Geometries are not allowed to overlap to avoid that pixel "
            "values are processed multiple times."
        )
    windows = [
        (number, window)
        for geometry, number in shapes
        if (window := _polygon_window(geometry, grid)) is not None
    ]
    return rasterize(shapes, **options), windows


def _sub_cube(
    images: List[ImageData],
    keys: List[Any],
    window: Any,
    inside: numpy.ndarray,
    bounds: Any,
    mask_value: Optional[Union[float, bool]],
) -> RasterStack:
    """Return the sub data cube of one polygon: cropped, outside = mask_value."""
    rows, cols = window
    sub: Dict[Any, ImageData] = {}
    for key, img in zip(keys, images):
        array = img.array[:, rows, cols]
        data = numpy.array(array.data)
        mask = numpy.ma.getmaskarray(array).copy()
        outside = numpy.broadcast_to(~inside, data.shape)
        if mask_value is None:
            mask |= outside
        else:
            data = data.astype(
                numpy.result_type(data.dtype, numpy.asarray(mask_value).dtype)
            )
            data[outside] = mask_value
            mask[outside] = False
        sub[key] = ImageData(
            numpy.ma.MaskedArray(data, mask=mask),
            crs=img.crs,
            bounds=bounds,
            band_descriptions=img.band_descriptions,
        )
    return RasterStack.from_images(sub)


def apply_polygon(
    data: RasterStack,
    geometries: Union[VectorCube, Dict[str, Any]],
    process: Callable,
    mask_value: Optional[Union[float, bool, str]] = None,
    context: Optional[Any] = None,
    named_parameters: Optional[Dict[str, Any]] = None,
) -> RasterStack:
    """Apply a process to the pixels of each polygon (openEO apply_polygon).

    For each polygon, the pixels whose center is in the polygon make a sub
    data cube. It covers the grid-aligned window of the polygon bounds; the
    other pixels of the window get `mask_value`. The process is called once
    for each polygon that contains a pixel center, and its result is written
    back. Pixels outside all polygons get `mask_value`. The result keeps the
    dates and band names of the input: the process can rename its own labels,
    but not those of the result.

    Args:
        data: A raster data cube.
        geometries: A vector data cube of polygons, or GeoJSON in EPSG:4326
            (deprecated in openEO).
        process: The process for each sub data cube. It must return a raster
            data cube with the same dates, bands and pixels.
        mask_value: The value of the pixels outside the polygon. None: no
            data. A string is not supported.
        context: Additional data passed to the process.
        named_parameters: Enclosing-scope parameters, forwarded to the process.

    Returns:
        A raster data cube with the same dimensions.

    Raises:
        GeometriesOverlap: If a pixel is in more than one polygon.
        ProcessParameterInvalid: For geometries that are not polygons, a
            string `mask_value`, or a process result of another shape.
    """
    if isinstance(mask_value, str):
        raise ProcessParameterInvalid(
            "apply_polygon: this back-end supports a number, a boolean or null "
            "as mask_value, not a string."
        )
    cube = as_vector_cube(geometries, "apply_polygon")
    # `items()` leaves out the slices whose read failed (TileOutsideBounds).
    items = list(data.items())
    if not items:
        return data
    keys = [key for key, _ in items]
    images = [image for _, image in items]
    grid = stack_grid(data, "apply_polygon")
    width, height, bounds, crs = grid
    index, windows = _polygon_index(cube, grid)
    count = images[0].count

    # The process is called once for each polygon, with other data: the
    # executor must not return the result of the first call (see callbacks.py).
    callback = recompute_each_call(process)
    results = []
    for number, window in windows:
        rows, cols = window
        # Only the window is compared: a small array, not a view of the grid.
        inside = index[rows, cols] == number
        if not inside.any():
            # No pixel center in the polygon: nothing to write back.
            continue
        sub = _sub_cube(
            images, keys, window, inside, window_bounds(grid, window), mask_value
        )
        result = callback(
            sub,
            positional_parameters={"data": 0},
            named_parameters={
                **(named_parameters or {}),
                "data": sub,
                "context": context,
            },
        )
        if not isinstance(result, RasterStack) or len(result) != len(keys):
            raise ProcessParameterInvalid(
                "apply_polygon: the process must return a raster data cube with "
                f"the same {len(keys)} date(s) as its input."
            )
        arrays = [result[key].array for key in result.keys()]
        expected = (count, rows.stop - rows.start, cols.stop - cols.start)
        if any(array.shape != expected for array in arrays):
            raise ProcessParameterInvalid(
                f"apply_polygon: the process must return the same bands and "
                f"pixels as its input (shape {expected}), got "
                f"{arrays[0].shape}."
            )
        results.append((window, inside, arrays))

    # The result: mask_value everywhere, then the pixels of each polygon.
    dtypes = [array.dtype for _, _, arrays in results for array in arrays] or [
        images[0].array.dtype
    ]
    if mask_value is not None:
        dtypes.append(numpy.asarray(mask_value).dtype)
    dtype = numpy.result_type(*dtypes)
    # The labels of the input: the dates and the band names.
    band_names = data.band_labels_for(count, images[0])
    out: Dict[Any, ImageData] = {}
    for d, key in enumerate(keys):
        out_data = numpy.full(
            (count, height, width), 0 if mask_value is None else mask_value, dtype=dtype
        )
        out_mask = numpy.full((count, height, width), mask_value is None)
        for (rows, cols), inside, arrays in results:
            region_data = out_data[:, rows, cols]
            region_mask = out_mask[:, rows, cols]
            region_data[:, inside] = arrays[d].data[:, inside]
            region_mask[:, inside] = numpy.ma.getmaskarray(arrays[d])[:, inside]
        out[key] = ImageData(
            numpy.ma.MaskedArray(out_data, mask=out_mask),
            crs=crs,
            bounds=bounds,
            band_descriptions=band_names,
        )
    return RasterStack.from_images(out)
