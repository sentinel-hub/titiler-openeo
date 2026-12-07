"""titiler.processes.implementations arrays."""

import logging
from datetime import datetime
from typing import Any, Callable, Dict, List, Optional, Union

import numpy
from numpy.typing import ArrayLike
from rio_tiler.models import ImageData

from ...errors import (  # noqa: F401 (OverlapResolverMissing: imported from here)
    ArrayElementNotAvailable,
    ArrayElementParameterConflict,
    ArrayElementParameterMissing,
    ArrayNotLabeled,
    DimensionNotAvailable,
    OpenEOException,
    OverlapResolverMissing,
    ProcessParameterInvalid,
)
from .callbacks import call_overlap_resolver, recompute_each_call
from .core import process
from .data_model import RasterStack
from .dimensions import (
    is_bands_dimension,
    is_temporal_dimension,
    placeholder_band_names,
)
from .labels import callback_labels, find_label_index
from .reduce import REDUCED_TEMPORAL_SENTINEL, _normalize_to_naive_utc
from .vector_generic import merge_vector_cubes, vector_dimension, with_labels
from .vector_model import TEMPORAL_DIMENSION, VectorCube

__all__ = [
    "array_element",
    "array_find_label",
    "array_labels",
    "array_contains",
    "array_apply",
    "array_interpolate_linear",
    "to_image",
    "array_create",
    "create_data_cube",
    "add_dimension",
    "merge_cubes",
    "rename_labels",
]


def _no_element(
    data: Any, return_nodata: bool, message: str
) -> Union[None, numpy.ma.MaskedArray]:
    """Return no-data for a missing element, or raise ArrayElementNotAvailable.

    The no-data value has the shape of one element: masked pixels for an
    array of slices, `None` for a scalar element.
    """
    if not return_nodata:
        raise ArrayElementNotAvailable(message)
    if isinstance(data, RasterStack):
        sample = data.first.array
    elif isinstance(data, dict) or isinstance(data, (list, tuple)):
        return None
    else:
        array = numpy.ma.asanyarray(data)
        if array.ndim <= 1:
            return None
        sample = array[0]
    return numpy.ma.masked_all(sample.shape, dtype=sample.dtype)


@process
def array_element(
    data: Union[ArrayLike, RasterStack],
    index: Optional[int] = None,
    label: Optional[Union[float, str]] = None,
    return_nodata: bool = False,
    named_parameters: Optional[Dict[str, Any]] = None,
) -> ArrayLike:
    """Return the element of an array at an index or with a label.

    In a callback of `reduce_dimension` or `apply_dimension`, `data` is a
    labeled array (ADR 0016 §2.4): a label is a band name, a date or another
    label of the dimension. A temporal label can be a date string.

    Args:
        data: An array. In a temporal reducer, the RasterStack itself: its
            elements are the time steps.
        index: The zero-based index of the element.
        label: The label of the element.
        return_nodata: Return no-data in place of an error when the element
            does not exist.
        named_parameters: Set by the executor. It holds the labels of the
            callback's data.

    Returns:
        The element. For an array of slices, the slice.

    Raises:
        ArrayElementParameterMissing: If neither `index` nor `label` is set.
        ArrayElementParameterConflict: If both are set.
        ArrayNotLabeled: If `label` is set and the array has no labels.
        ArrayElementNotAvailable: If there is no such element.

    """
    if index is None and label is None:
        raise ArrayElementParameterMissing()
    if index is not None and label is not None:
        raise ArrayElementParameterConflict()

    if label is not None:
        labels = callback_labels(data, named_parameters)
        if labels is None:
            raise ArrayNotLabeled()
        index = find_label_index(labels, label)
        if index is None:
            return _no_element(
                data,
                return_nodata,
                f"The array has no element with the label '{label}'.",
            )
    assert index is not None  # guarded above

    if isinstance(data, dict):
        # In a reducer over the temporal dimension, ``data`` is the stack
        # itself and its elements are the time steps (keys in temporal
        # order). Select ONE time step, not one band of every time step (#437).
        keys = list(data.keys())
        if not 0 <= index < len(keys):
            return _no_element(
                data,
                return_nodata,
                f"Index {index} is out of bounds for axis 0 with size {len(keys)}.",
            )
        element = data[keys[index]]
        return element.array if isinstance(element, ImageData) else element

    # Get the array to work with
    array_data = data.array if isinstance(data, ImageData) else data

    # Convert to numpy array to ensure we have a shape attribute.
    # Use numpy.ma.asanyarray (not numpy.asarray) so a MaskedArray keeps its
    # nodata mask; numpy.asarray strips it, turning masked nodata into valid data.
    array_data = numpy.ma.asanyarray(array_data)

    # A 0-dimensional array (a scalar) has one element, at index 0.
    if array_data.ndim == 0:
        if index == 0:
            return array_data.item()
        return _no_element(
            data,
            return_nodata,
            f"Cannot index scalar (0-dimensional array) with index {index}.",
        )

    if not 0 <= index < array_data.shape[0]:
        return _no_element(
            data,
            return_nodata,
            f"Index {index} is out of bounds for axis 0 with size "
            f"{array_data.shape[0]}.",
        )

    return numpy.take(array_data, index, axis=0)


def _output_label(label: Any) -> Any:
    """Return a label in the form of the `array_labels` result: number or string."""
    if isinstance(label, datetime):
        return _normalize_to_naive_utc(label).strftime("%Y-%m-%dT%H:%M:%SZ")
    return label


@process
def array_labels(
    data: Union[ArrayLike, RasterStack],
    named_parameters: Optional[Dict[str, Any]] = None,
) -> List[Any]:
    """Return the labels of a labeled array, or the indices of another array.

    Temporal labels are RFC 3339 strings (ADR 0016 §2.3).

    Args:
        data: An array.
        named_parameters: Set by the executor. It holds the labels of the
            callback's data.

    Returns:
        The labels, or the zero-based indices, in the order of the array.

    """
    labels = callback_labels(data, named_parameters)
    if labels is not None:
        return [_output_label(label) for label in labels]
    shape = (len(data),) if isinstance(data, (list, tuple)) else numpy.shape(data)
    return list(range(shape[0])) if shape else []


@process
def array_find_label(
    data: Union[ArrayLike, RasterStack],
    label: Union[float, str],
    named_parameters: Optional[Dict[str, Any]] = None,
) -> Optional[int]:
    """Return the zero-based index of a label in a labeled array.

    Args:
        data: An array.
        label: The label to find. A temporal label can be a date string.
        named_parameters: Set by the executor. It holds the labels of the
            callback's data.

    Returns:
        The index, or None if the array has no labels or not this label.

    """
    labels = callback_labels(data, named_parameters)
    if labels is None:
        return None
    return find_label_index(labels, label)


def _is_bool(v: Any) -> bool:
    """Return True for Python and numpy booleans."""
    return isinstance(v, (bool, numpy.bool_))


def _is_number(v: Any) -> bool:
    """Return True for Python and numpy numbers, booleans excluded."""
    return isinstance(v, (int, float, numpy.number)) and not _is_bool(v)


def _strict_eq(a: Any, b: Any) -> bool:
    """Compare two scalars with the strict typing of the openEO ``eq`` process.

    A string never equals a number and a boolean never equals a number, but an
    integer equals a float of the same value. A no-data operand never matches.
    """
    if a is None or b is None or a is numpy.ma.masked:
        return False
    if _is_bool(a) or _is_bool(b):
        return _is_bool(a) and _is_bool(b) and bool(a) == bool(b)
    if _is_number(a) and _is_number(b):
        return bool(a == b)
    if isinstance(a, str) and isinstance(b, str):
        return a == b
    return False


def _dtype_accepts(dtype: numpy.dtype, value: Any) -> bool:
    """Return True if ``value`` can strictly equal elements of ``dtype``."""
    if _is_bool(value):
        return dtype.kind == "b"
    if _is_number(value):
        return dtype.kind in "iuf"
    if isinstance(value, str):
        return dtype.kind in "US"
    return False


def array_contains(data: Any, value: Any) -> Any:
    """Check whether the array contains a given value.

    For a list, the elements are compared one by one with the strict typing of
    ``eq``. For a numpy array (e.g. the data of a ``reduce_dimension`` callback),
    the check reduces the leading axis: a ``(bands, H, W)`` array gives a
    ``(H, W)`` boolean array and a 1-D array gives a boolean. Masked (no-data)
    elements never match.

    Args:
        data: List or array to find the value in
        value: Value to find. A no-data value (or null) always gives false

    Returns:
        True if the array contains the value, False otherwise

    Examples:
        >>> array_contains([1, 2, 3], 2)
        True
        >>> array_contains(["A", "B", "C"], "b")
        False
        >>> array_contains([1, 2, 3], "2")
        False
        >>> array_contains([1, 2, None], None)
        False
    """
    if value is None or value is numpy.ma.masked:
        return False

    if isinstance(data, (list, tuple)) and any(
        isinstance(v, numpy.ndarray) for v in data
    ):
        data = numpy.ma.stack(data)

    if isinstance(data, numpy.ndarray):
        reduced_shape = data.shape[1:] if data.ndim > 1 else ()
        if data.size == 0 or not _dtype_accepts(data.dtype, value):
            matches = numpy.zeros(reduced_shape, dtype=bool)
        else:
            matches = numpy.ma.filled(data == value, False).any(axis=0)
        return matches if data.ndim > 1 else bool(matches)

    if isinstance(data, (list, tuple)):
        return any(_strict_eq(v, value) for v in data)

    raise TypeError(f"Unsupported data type for array_contains: {type(data)}")


def to_image(data: Union[numpy.ndarray, numpy.ma.MaskedArray]) -> RasterStack:
    """Create a RasterStack from an array."""
    return RasterStack.from_images({datetime.now(): ImageData(data)})


@process
def array_create(data: Optional[ArrayLike] = None, repeat: int = 1) -> ArrayLike:
    """Creates a new array.

    Args:
        data: A (native) array to fill the newly created array with. Defaults to an empty array.
        repeat: The number of times the array is repeatedly added. Defaults to 1.

    Returns:
        A numpy array containing the repeated data.
    """
    if data is None:
        # Return a default array for XYZ tiles
        return numpy.empty((1, 1, 1), dtype=numpy.uint8)

    # If data is a list/tuple of arrays, stack them along axis 0
    if isinstance(data, (list, tuple)):
        # Convert each element to array and stack them
        arrays = [numpy.asanyarray(item) for item in data]
        # Stack along first axis - this creates (n_elements, *spatial_dims).
        # Use numpy.ma.stack (not numpy.stack) so masked nodata in any element is
        # preserved; plain numpy.stack silently drops the masks.
        return numpy.ma.stack(arrays, axis=0)

    # Handle single array input
    arr = numpy.asanyarray(data)

    # # check that the array is no more than 2D
    # if arr.ndim > 2:
    #     raise ValueError("Array must be 1D or 2D")
    # if arr.shape[0] == 0 or arr.shape[1] == 0:
    #     raise ValueError("Array must not be empty")
    # # conceptually, repeating a 2d array is like stacking it in the third dimension
    # # so we cannot repeat it in this function
    # if repeat != 1:
    #     raise ValueError("Cannot repeat a 2D array")

    return arr


@process
def create_data_cube() -> RasterStack:
    """Creates a new data cube without dimensions.

    Returns:
        An empty data cube (RasterStack) with no dimensions.
    """
    # Return empty dict - type: ignore needed as RasterStack.from_images requires non-empty
    return {}  # type: ignore[return-value]


@process
def add_dimension(
    data: RasterStack, name: str, label: Union[str, float], type: str = "other"
) -> RasterStack:
    """Adds a new named dimension to the data cube.

    Args:
        data: A data cube to add the dimension to.
        name: Name for the dimension.
        label: A dimension label.
        type: The type of dimension. Defaults to 'other'.

    Returns:
        The data cube with a newly added dimension.

    Raises:
        ValueError: If trying to add a spatial dimension (not supported).
        DimensionExists: If a band dimension is added to a multi-band cube.
    """
    if type == "spatial":
        raise ValueError(
            "Cannot add spatial dimensions - they are inherent to the raster data"
        )

    # For empty data cube, we can add any non-spatial dimension
    if not data:
        new_data = {
            datetime.now(): ImageData(
                numpy.ma.masked_array(array_create()),
                metadata={"dimension": name, "label": label, "type": type},
                bounds=(0, 0, 1, 1),
                crs="EPSG:4326",
            )
        }
        return RasterStack.from_images(new_data)

    if type in ("bands", "spectral"):
        # For spectral/band dimensions: label the band_descriptions of every image.
        # The added dimension has a single label, so the images must end up with
        # exactly one band name — that name is what merge_cubes uses to detect
        # overlap. Appending instead of setting would leave more labels than the
        # array has bands (e.g. ["vv", "vv_before"] on a 1-band image after
        # reduce_dimension("spectral")), and merge_cubes would then see a phantom
        # shared band and raise OverlapResolverMissing for logically distinct cubes.
        result: Dict[datetime, ImageData] = {}
        for key in data.keys():
            img = data[key]
            band_count = img.array.shape[0] if img.array.ndim == 3 else 1
            if band_count > 1:
                raise DimensionExists(
                    f"A dimension with the name '{name}' already exists: the data cube "
                    f"has {band_count} bands, so a new single-label band dimension "
                    "cannot be added. Reduce the spectral dimension first."
                )
            new_bands = [str(label)]
            result[key] = ImageData(
                img.array,
                assets=img.assets,
                crs=img.crs,
                bounds=img.bounds,
                band_descriptions=new_bands,
                metadata=img.metadata or {},
            )
        return RasterStack.from_images(result)

    # For temporal/other dimensions: add a new temporal entry (preserves existing images)
    image_refs = data.get_image_refs()
    if not image_refs:
        raise ValueError("No image refs available for metadata")
    _, first_ref = image_refs[0]
    empty_array = numpy.ma.masked_array(
        numpy.zeros((1, first_ref.height, first_ref.width)),
        mask=True,
    )
    new_data = dict(data.items())
    new_data[datetime.now()] = ImageData(
        empty_array,
        metadata={"dimension": name, "label": label, "type": type},
        crs=first_ref.crs,
        bounds=first_ref.bounds,
    )
    return RasterStack.from_images(new_data)


class DimensionExists(OpenEOException):
    """Raised when adding a dimension the data cube already has."""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="DimensionExists", status_code=400)


class LabelMismatch(OpenEOException):
    """Raised when the number of source and target labels don't match."""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="LabelMismatch", status_code=400)


class LabelExists(OpenEOException):
    """Raised when a renamed label collides with an existing label."""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="LabelExists", status_code=400)


class LabelsNotEnumerated(OpenEOException):
    """Raised when the dimension labels are not enumerated/available."""

    def __init__(self, message: str) -> None:
        super().__init__(message=message, code="LabelsNotEnumerated", status_code=400)


def _compute_renamed_labels(
    current: List[Any], source: List[Any], target: List[Any]
) -> List[Any]:
    """Rename ``current`` per the source/target mapping (generic over hashables).

    - source empty: ``target`` replaces all labels by position (lengths must match).
    - source given: each ``source`` label is renamed to its ``target`` counterpart.

    Enforces the openEO ``LabelMismatch``/``LabelsNotEnumerated``/``LabelExists``
    exceptions.
    """
    if source:
        if len(source) != len(target):
            raise LabelMismatch(
                f"The number of labels in 'source' ({len(source)}) and 'target' "
                f"({len(target)}) don't match."
            )
        missing = [s for s in source if s not in current]
        if missing:
            raise LabelsNotEnumerated(
                f"Source label(s) {missing} do not exist in the dimension."
            )
        mapping = dict(zip(source, target))
        renamed = [mapping.get(label, label) for label in current]
    else:
        if len(target) != len(current):
            raise LabelMismatch(
                f"Renaming by position requires one 'target' label per existing "
                f"label (expected {len(current)}, got {len(target)})."
            )
        renamed = list(target)

    seen: set = set()
    for label in renamed:
        if label in seen:
            raise LabelExists(f"A label with the name '{label}' already exists.")
        seen.add(label)
    return renamed


def _rename_band_labels(
    data: RasterStack, source: List[Any], target: List[Any]
) -> RasterStack:
    """Rename the spectral (band) labels of every image in the stack."""
    result: Dict[datetime, ImageData] = {}
    for key, img in data.items():
        current = list(img.band_descriptions or [])
        if not current:
            # Bands are not named yet; positional placeholders of the right length.
            current = placeholder_band_names(img.count)
        renamed = _compute_renamed_labels(current, source, target)
        result[key] = ImageData(
            img.array,
            assets=img.assets,
            crs=img.crs,
            bounds=img.bounds,
            band_descriptions=renamed,
            metadata=img.metadata,
        )
    return RasterStack.from_images(result)


def _coerce_temporal_label(label: Any) -> datetime:
    """Parse a temporal label into a naive-UTC datetime (stack keys are datetimes)."""
    if isinstance(label, datetime):
        return _normalize_to_naive_utc(label)
    try:
        return _normalize_to_naive_utc(datetime.fromisoformat(str(label)))
    except (ValueError, TypeError) as err:
        raise LabelsNotEnumerated(
            f"Temporal label '{label}' is not a valid ISO datetime."
        ) from err


def _rename_temporal_labels(
    data: RasterStack, source: List[Any], target: List[Any]
) -> RasterStack:
    """Rename temporal labels (the stack keys); targets are parsed to datetimes."""
    current = list(data.keys())
    src = [_coerce_temporal_label(s) for s in source]
    tgt = [_coerce_temporal_label(t) for t in target]
    renamed = _compute_renamed_labels(current, src, tgt)
    result: Dict[datetime, ImageData] = {
        new_key: data[old_key] for old_key, new_key in zip(current, renamed)
    }
    return RasterStack.from_images(result)


@process
def rename_labels(
    data: Union[RasterStack, VectorCube],
    dimension: str,
    target: List[Union[str, float]],
    source: Optional[List[Union[str, float]]] = None,
) -> Union[RasterStack, VectorCube]:
    """Rename the labels of a dimension in the data cube.

    Supports the spectral (``"bands"``/``"spectral"``) and temporal
    (``"t"``/``"temporal"``/``"time"``) dimensions: for bands the band descriptions
    are renamed; for the temporal dimension the stack keys are renamed (targets are
    parsed to datetimes). The data itself is unchanged.

    Args:
        data: The data cube.
        dimension: The name of the dimension to rename the labels for.
        target: The new label names. If a target label already exists, a
            ``LabelExists`` exception is raised.
        source: The original label names to rename. When empty (default), labels
            are renamed by position and ``target`` must have one entry per label.

    Returns:
        The data cube with renamed labels.

    Raises:
        LabelMismatch: If the number of source and target labels don't match.
        LabelsNotEnumerated: If a source label does not exist.
        LabelExists: If a renamed label collides with another label.
    """
    source = list(source or [])
    target = list(target)

    if isinstance(data, VectorCube):
        name = vector_dimension(data, dimension, "rename_labels")
        current = list(data.labels[name])
        old: List[Any] = list(source)
        new: List[Any] = list(target)
        if name == TEMPORAL_DIMENSION:
            old = [_coerce_temporal_label(s) for s in old]
            new = [_coerce_temporal_label(t) for t in new]
        return with_labels(data, name, _compute_renamed_labels(current, old, new))

    if not data:
        raise ValueError("Expected a non-empty data cube")

    if is_bands_dimension(dimension):
        return _rename_band_labels(data, source, target)
    if is_temporal_dimension(dimension):
        return _rename_temporal_labels(data, source, target)

    raise DimensionNotAvailable(dimension)


def _merge_images_bands(
    img1: ImageData,
    img2: ImageData,
    overlap_resolver: Optional[Callable],
    context: Optional[Any] = None,
    named_parameters: Optional[Dict[str, Any]] = None,
) -> ImageData:
    """Merge two ImageData objects along the band dimension.

    Handles three cases:
    1. Disjoint bands: concatenate arrays
    2. Overlapping bands with resolver: apply resolver to overlapping, concatenate rest
    3. No band names: treat all pixels as overlapping

    Args:
        img1: Image from cube1
        img2: Image from cube2 (already resized to match img1 spatial dims)
        overlap_resolver: Function to resolve overlapping values
        context: Additional context for the overlap resolver

    Returns:
        Merged ImageData

    Raises:
        OverlapResolverMissing: When overlap exists but no resolver was provided
    """
    bands1 = list(img1.band_descriptions)
    bands2 = list(img2.band_descriptions)

    def _resolve(x: numpy.ndarray, y: numpy.ndarray) -> numpy.ndarray:
        if overlap_resolver is None:
            raise OverlapResolverMissing()
        return numpy.asanyarray(
            call_overlap_resolver(overlap_resolver, x, y, context, named_parameters)
        )

    def _image(array: numpy.ndarray, band_names: List[str]) -> ImageData:
        return ImageData(
            array,
            assets=(img1.assets or []) + (img2.assets or []),
            crs=img1.crs,
            bounds=img1.bounds,
            band_descriptions=band_names,
            metadata=img1.metadata or {},
        )

    # Without band names on either side, all data overlaps. A single-band image
    # without band names comes from a cube that has no bands dimension (e.g.
    # reduced with array_element); per spec example 4 it is merged with each band
    # of the other cube. In both cases the resolver gets the whole images.
    if (
        (not bands1 and not bands2)
        or (not bands1 and img1.count == 1)
        or (not bands2 and img2.count == 1)
    ):
        return _image(_resolve(img1.array, img2.array), bands1 or bands2)

    # Find overlapping and unique bands
    set1 = set(bands1)
    set2 = set(bands2)
    overlapping = set1 & set2
    unique_to_2 = [b for b in bands2 if b not in set1]  # preserve order from cube2

    if overlapping and overlap_resolver is None:
        raise OverlapResolverMissing()

    # Start building the result from cube1's bands (preserving order)
    result_arrays: List[numpy.ndarray] = []
    result_band_names: List[str] = []

    for idx, band_name in enumerate(bands1):
        band_data_1 = img1.array[idx : idx + 1]  # shape (1, h, w)

        if band_name in overlapping:
            idx2 = bands2.index(band_name)
            band_data_2 = img2.array[idx2 : idx2 + 1]  # shape (1, h, w)
            resolved = _resolve(band_data_1, band_data_2)
            # Ensure 3D shape
            if resolved.ndim == 2:
                resolved = resolved[numpy.newaxis, :, :]
            result_arrays.append(resolved)
        else:
            result_arrays.append(band_data_1)
        result_band_names.append(band_name)

    # Append bands unique to cube2 (preserving cube2 order)
    for band_name in unique_to_2:
        idx2 = bands2.index(band_name)
        result_arrays.append(img2.array[idx2 : idx2 + 1])
        result_band_names.append(band_name)

    return _image(numpy.ma.concatenate(result_arrays, axis=0), result_band_names)


@process
def merge_cubes(
    cube1: Union[RasterStack, VectorCube],
    cube2: Union[RasterStack, VectorCube],
    overlap_resolver: Optional[Callable] = None,
    context: Optional[Any] = None,
    named_parameters: Optional[Dict[str, Any]] = None,
) -> Union[RasterStack, VectorCube]:
    """Merge two compatible data cubes.

    The data cubes must share compatible spatial dimensions. Temporal and band
    dimensions are merged according to the openEO specification:

    - Timestamps unique to either cube are included as-is
    - Overlapping timestamps with disjoint bands are concatenated
    - Overlapping timestamps with overlapping bands require an overlap_resolver
    - A cube without a temporal dimension is merged with each time step of the
      other cube, and a single-band cube without band labels with each band
      (spec example 4)
    - Spatial dimensions of cube2 are resampled to match cube1 if needed

    Args:
        cube1: The base data cube.
        cube2: The other data cube to merge with cube1.
        overlap_resolver: A reducer function that resolves conflicts when data
            overlaps. Called with (x=value_from_cube1, y=value_from_cube2).
            Required when there is overlap. Default is None.
        context: Additional data to be passed to the overlap resolver.

    Returns:
        The merged data cube as a RasterStack.

    Raises:
        OverlapResolverMissing: When overlapping data exists but no resolver
            was provided.
        ProcessParameterInvalid: When one cube is a raster data cube and the
            other a vector data cube.
        IncompatibleGeometryTypes: When two vector data cubes have
            different base geometry types.
    """
    vector1, vector2 = isinstance(cube1, VectorCube), isinstance(cube2, VectorCube)
    if vector1 != vector2:
        raise ProcessParameterInvalid(
            "merge_cubes: it is not possible to merge a vector and a raster "
            "data cube (openEO specification). Use vector_to_raster to convert "
            "the vector data cube first."
        )
    if isinstance(cube1, VectorCube) and isinstance(cube2, VectorCube):
        return merge_vector_cubes(
            cube1, cube2, overlap_resolver, context, named_parameters
        )
    assert isinstance(cube1, RasterStack) and isinstance(cube2, RasterStack)

    # Get reference spatial dimensions from cube1 metadata (avoids loading pixel data)
    target_height = cube1.height
    target_width = cube1.width
    if target_height is None or target_width is None:
        raise ValueError("cube1 has no spatial dimensions")

    # The resolver is invoked once PER timestamp and overlapping band; without
    # this every call after the first returns the first call's result (#449, see
    # callbacks.py).
    resolver = (
        recompute_each_call(overlap_resolver) if overlap_resolver is not None else None
    )

    def _match_size(img: ImageData) -> ImageData:
        if img.height != target_height or img.width != target_width:
            logging.warning(
                "Resizing cube2 image from %dx%d to %dx%d to match cube1",
                img.width,
                img.height,
                target_width,
                target_height,
            )
            img = img.resize(target_height, target_width)
        return img

    # The two cubes may carry datetime keys with inconsistent tz-awareness:
    # raw load_collection keeps STAC tz-aware datetimes, while processes such as
    # aggregate_temporal/filter_temporal normalize to naive UTC. Comparing the two
    # directly raises "can't compare offset-naive and offset-aware datetimes" and
    # would also fail to match the same instant across cubes. Normalize every key
    # to naive UTC for union/sort/membership, keeping a map back to each cube's
    # original key for lookups, and emit the merged cube with normalized keys.
    def _norm(key: datetime) -> datetime:
        return _normalize_to_naive_utc(key) if isinstance(key, datetime) else key

    norm_to_key1 = {_norm(k): k for k in cube1.keys()}
    norm_to_key2 = {_norm(k): k for k in cube2.keys()}

    # A temporally-reduced cube has no temporal dimension. When only one of the
    # two cubes is reduced, `t` is not an overlapping dimension: the reduced cube
    # is merged with each time step of the other cube (spec example 4, #436).
    reduced = {REDUCED_TEMPORAL_SENTINEL}
    if set(norm_to_key2) == reduced and set(norm_to_key1) != reduced:
        norm_to_key2 = dict.fromkeys(
            norm_to_key1, norm_to_key2[REDUCED_TEMPORAL_SENTINEL]
        )
    elif set(norm_to_key1) == reduced and set(norm_to_key2) != reduced:
        norm_to_key1 = dict.fromkeys(
            norm_to_key2, norm_to_key1[REDUCED_TEMPORAL_SENTINEL]
        )

    merged_images: Dict[datetime, ImageData] = {}
    for key in sorted(norm_to_key1.keys() | norm_to_key2.keys()):
        if key not in norm_to_key2:
            merged_images[key] = cube1[norm_to_key1[key]]
        elif key not in norm_to_key1:
            merged_images[key] = _match_size(cube2[norm_to_key2[key]])
        else:
            merged_images[key] = _merge_images_bands(
                cube1[norm_to_key1[key]],
                _match_size(cube2[norm_to_key2[key]]),
                resolver,
                context,
                named_parameters,
            )

    return RasterStack.from_images(merged_images)


@process
def array_apply(
    data: ArrayLike,
    process: Callable,
    context: Optional[Any] = None,
    named_parameters: Optional[Dict[str, Any]] = None,
) -> ArrayLike:
    """Apply a process to each element in an array.

    Applies a process to each individual value in the array. This is basically
    what other languages call either a `for each` loop or a `map` function.

    The callback is a vectorized openEO process graph, so it is evaluated **once**
    on the whole array and numpy broadcasting maps it over every element. This is
    both correct and efficient:

    - Correct: the openEO graph executor (openeo_pg_parser_networkx) memoizes each
      callback node by id in a shared ``results_cache``. Invoking the callback once
      per element — as a Python loop would — returns the first element's cached
      result for every subsequent element (and, run concurrently, corrupts the
      shared argument resolution). Evaluating it once sidesteps this entirely.
    - Efficient: no Python-level per-element loop; the work happens in numpy.

    Elements are taken along the leading axis. ``index`` is supplied as the
    zero-based position along that axis, shaped to broadcast over the remaining
    axes so callbacks may use it. ``label`` is only populated for labeled arrays
    and is ``None`` here.

    The callback's enclosing parameters (``named_parameters``) are forwarded so that
    nested ``from_parameter`` references to an outer scope resolve — e.g. a callback
    computing ``neq(x, max(data))`` where ``data`` is the enclosing
    ``apply_dimension`` array. The element parameters (``x``/``index``/``label``/
    ``context``) take precedence over any inherited ones.

    Args:
        data: An array to process
        process: A vectorized process applied to all elements at once (NOT once per
                 element — see the apply.py callback warning). It must operate on
                 whole numpy arrays rather than Python scalars. It receives:
                 - x: The whole array of element values (numpy array)
                 - index: The zero-based element index along the leading axis, shaped
                          to broadcast over each element's dimensions
                 - label: The element label (only for labeled arrays, ``None`` here)
                 - context: Additional data passed by the user (optional)
        context: Additional data to be passed to the process
        named_parameters: Enclosing-scope parameters injected by the process
                          executor; forwarded to the callback so outer references
                          resolve.

    Returns:
        An array with the newly computed values. The number of elements is the
        same as for the original array.
    """
    # Convert input to numpy array if needed, preserving masks
    arr = numpy.asanyarray(data)

    # Handle scalar case (treat as a single-element array)
    if arr.ndim == 0:
        arr = arr.reshape(1)

    # Zero-based index per leading-axis element, shaped to broadcast over the
    # element's own dimensions (so ``x * index`` works element-wise).
    n = arr.shape[0]
    index = numpy.arange(n).reshape((n,) + (1,) * (arr.ndim - 1))

    # Inherit the enclosing scope, then override with this callback's element
    # parameters so nested ``from_parameter`` references (e.g. ``data``) still resolve.
    child_named_parameters = {
        **(named_parameters or {}),
        "x": arr,
        "index": index,
        "label": None,
        "context": context,
    }

    # Evaluate the callback once on the whole array; broadcasting maps it over
    # every element.
    result = process(
        arr,
        positional_parameters={"x": 0},
        named_parameters=child_named_parameters,
    )

    return numpy.asanyarray(result)


def _label_positions(labels: Optional[List[Any]], n: int) -> Optional[numpy.ndarray]:
    """Return the labels as numeric x positions, or None to use the indices.

    Numeric labels are used as they are and temporal labels as seconds. Other
    labels (for example band names) have no inherent distance, so the indices
    are used.
    """
    if labels is None or len(labels) != n:
        return None
    if all(isinstance(v, datetime) for v in labels):
        epoch = datetime(1970, 1, 1)
        return numpy.array(
            [(_normalize_to_naive_utc(v) - epoch).total_seconds() for v in labels],
            dtype="float64",
        )
    if all(_is_number(v) for v in labels):
        return numpy.array(labels, dtype="float64")
    return None


def _interpolate_leading_axis(
    arr: numpy.ma.MaskedArray, x: Optional[numpy.ndarray]
) -> numpy.ma.MaskedArray:
    """Fill NaN and no-data values along axis 0 by linear interpolation.

    ``x`` holds the position of each element along axis 0; None uses the
    indices. Infinite values are valid values, as in the openEO spec.
    """
    if not numpy.issubdtype(arr.dtype, numpy.floating):
        arr = arr.astype("float32")

    invalid = numpy.ma.getmaskarray(arr) | numpy.isnan(arr.filled(numpy.nan))
    n = arr.shape[0]
    index = numpy.arange(n).reshape((n,) + (1,) * (arr.ndim - 1))

    # For each element, the index of the previous and of the next valid value.
    prev_idx = numpy.maximum.accumulate(numpy.where(invalid, -1, index), axis=0)
    next_idx = numpy.flip(
        numpy.minimum.accumulate(
            numpy.flip(numpy.where(invalid, n, index), axis=0), axis=0
        ),
        axis=0,
    )
    gap = invalid & (prev_idx >= 0) & (next_idx < n)
    if not gap.any():
        return arr

    positions = numpy.arange(n, dtype="float64") if x is None else x
    prev_safe = numpy.clip(prev_idx, 0, n - 1)
    next_safe = numpy.clip(next_idx, 0, n - 1)
    values = arr.filled(numpy.nan)
    y0 = numpy.take_along_axis(values, prev_safe, axis=0)
    y1 = numpy.take_along_axis(values, next_safe, axis=0)
    x_here = positions.reshape(index.shape)
    with numpy.errstate(invalid="ignore", divide="ignore"):
        weight = (x_here - positions[prev_safe]) / (
            positions[next_safe] - positions[prev_safe]
        )
        # This form keeps an infinite end value: (-inf, 0.1) gives -inf.
        interpolated = y0 * (1 - weight) + y1 * weight

    result = numpy.where(gap, interpolated, values).astype(arr.dtype)
    return numpy.ma.MaskedArray(
        result, mask=numpy.ma.getmaskarray(arr) & ~gap, fill_value=arr.fill_value
    )


def _interpolate_list(values: List[Any], labels: Optional[List[Any]]) -> List[Any]:
    """Interpolate a Python list, where None is no-data."""
    if not values:
        return []
    arr = numpy.ma.MaskedArray(
        [numpy.nan if v is None else v for v in values],
        mask=[v is None for v in values],
        dtype="float64",
    )
    filled = _interpolate_leading_axis(arr, _label_positions(labels, len(values)))
    mask = numpy.ma.getmaskarray(filled)
    return [None if m else float(v) for v, m in zip(filled.data, mask)]


def array_interpolate_linear(
    data: ArrayLike, named_parameters: Optional[Dict[str, Any]] = None
) -> ArrayLike:
    """Fill NaN and no-data values by linear interpolation along the array.

    The interpolation is along the leading axis (the time axis in an
    ``apply_dimension(dimension="t")`` callback), for each pixel. The x axis of
    the interpolants is the label of each element when the labels are numbers
    or dates, so irregular dates get correct weights; otherwise it is the
    index. Leading and trailing NaN and no-data values are not changed.
    Infinite values are valid values.

    Args:
        data: An array of numbers: a list, a dict (labeled array), an ndarray
            or a masked array
        named_parameters: Set by the executor. ``apply_dimension`` puts the
            labels of the dimension in it.

    Returns:
        An array of the same shape with the gaps filled. A list gives a list
        and a dict gives a dict.

    Examples:
        >>> array_interpolate_linear([None, 1, None, 6, None, -8])
        [None, 1.0, 3.5, 6.0, -1.0, -8.0]
        >>> array_interpolate_linear({1: 1.0, 3: None, 4: 4.0})
        {1: 1.0, 3: 3.0, 4: 4.0}
    """
    labels = callback_labels(data, named_parameters)

    if isinstance(data, dict):
        keys = list(data.keys())
        return dict(zip(keys, _interpolate_list(list(data.values()), keys)))
    if isinstance(data, (list, tuple)):
        return _interpolate_list(list(data), None)

    arr = numpy.ma.asanyarray(data)
    if arr.ndim == 0 or arr.shape[0] < 2:
        return data
    return _interpolate_leading_axis(arr, _label_positions(labels, arr.shape[0]))
