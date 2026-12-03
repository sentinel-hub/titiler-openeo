"""TiTiler.openeo data models."""

import copy
import logging
import threading
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import (
    Any,
    Callable,
    Dict,
    Iterable,
    List,
    Optional,
    Set,
    Tuple,
    TypeVar,
    Union,
    overload,
)

import numpy as np
from rasterio.crs import CRS
from rasterio.features import rasterize
from rasterio.transform import from_bounds
from rasterio.warp import transform_geom
from rio_tiler.constants import MAX_THREADS, WGS84_CRS
from rio_tiler.errors import TileOutsideBounds
from rio_tiler.models import ImageData
from rio_tiler.tasks import TaskType, filter_tasks
from rio_tiler.types import BBox

from ...cancellation import raise_if_cancelled, submit_in_context
from ...errors import DimensionNotAvailable
from .dimensions import (
    BANDS_DIMENSION,
    BANDS_TYPE,
    SPATIAL_TYPE,
    TEMPORAL_DIMENSION,
    TEMPORAL_TYPE,
    X_DIMENSION,
    Y_DIMENSION,
    placeholder_band_names,
    to_naive_utc,
)

# https://openeo.org/documentation/1.0/developers/backends/performance.html#datacube-processing
# Here it is important to note that openEO does not enforce or define how the datacube should look like on the backend.
# The datacube can be a set of files, or arrays in memory distributed over a cluster.
# These choices are left to the backend implementor, this guide only tries to highlight the possibilities.
# NOTE: RasterStack is now a class, not a type alias. The class is defined below.

T = TypeVar("T")


def _label_bands(img: Any, band_names: Optional[List[str]]) -> Any:
    """Return ``img`` with ``band_names`` as its band descriptions.

    The stack's ``band_names`` are the labels of the band dimension (for
    example the collection band names given to ``load_collection``). The images
    a reader returns carry their own descriptions instead (rio-tiler names them
    ``<asset>_b<index>``), and a process that rebuilds a stack from its images
    reads the labels back from these descriptions. So every image that leaves
    the stack must carry the stack labels.

    The image is left as is when the number of labels does not match its band
    count, and is copied (not changed in place) because the same ImageData can
    be shared by other stacks.
    """
    if (
        not isinstance(img, ImageData)
        or not band_names
        or len(band_names) != img.count
        or list(img.band_descriptions or []) == list(band_names)
    ):
        return img
    labelled = copy.copy(img)
    labelled.band_descriptions = list(band_names)
    return labelled


# The one source of truth for the temporal key form; other modules import it
# from here (ADR 0016 §2.3).
_normalize_to_naive_utc = to_naive_utc

# The key of the one slice of a cube WITHOUT a temporal dimension (ADR 0016
# §2.3), for example after `reduce_dimension(dimension="t")`. It is not a label:
# `RasterStack.has_temporal_dimension` is False for such a cube, and the
# processes use that property, never this key. The key stays a datetime (the
# keys are sorted and normalized as datetimes), and it is the same for every
# such cube, so that it survives the processes that rebuild a stack from its
# keys. A date of 1900 cannot be an acquisition date.
_NO_TEMPORAL_KEY = datetime(1900, 1, 1)


def compute_cutline_mask(
    geometry: Union[Dict[str, Any], List[Dict[str, Any]]],
    width: int,
    height: int,
    bounds: BBox,
    dst_crs: Optional[CRS] = None,
) -> np.ndarray:
    """
    Compute a cutline mask from geometry without needing an existing ImageData.

    This creates a mask from one or more geometries (typically from STAC item footprints),
    which indicates which pixels are outside the valid data area. When multiple geometries
    are provided, the mask represents the union of all footprints.

    Args:
        geometry: GeoJSON geometry dict or list of geometry dicts (typically in EPSG:4326)
        width: Output width in pixels
        height: Output height in pixels
        bounds: Output bounds as (west, south, east, north)
        dst_crs: Target CRS for the geometry transformation

    Returns:
        numpy.ndarray: Boolean mask where True indicates pixels outside the geometry/geometries
    """
    # Normalize to list of geometries
    geometries = geometry if isinstance(geometry, list) else [geometry]

    # Filter out None geometries
    geometries = [g for g in geometries if g is not None]

    if not geometries:
        # No valid geometries - return mask indicating all pixels are outside
        return np.ones((height, width), dtype=bool)

    # Transform geometries from WGS84 to the destination CRS if needed
    if dst_crs is not None and dst_crs != WGS84_CRS:
        geometries = [transform_geom(WGS84_CRS, dst_crs, g) for g in geometries]

    # Compute affine transform from bounds
    west, south, east, north = bounds
    transform = from_bounds(west, south, east, north, width, height)

    # Create cutline mask using rasterize with all geometries
    # The mask is True where data is invalid (outside ALL geometries)
    # Rasterize fills pixels inside any geometry with 0, outside with 1
    cutline_mask = rasterize(
        geometries,
        out_shape=(height, width),
        transform=transform,
        default_value=0,
        fill=1,
        dtype="uint8",
    ).astype("bool")

    return cutline_mask


@dataclass
class ImageRef:
    """A unified image reference that manages lazy or eager data access.

    ImageRef provides a single interface for accessing image metadata and data,
    whether the image is loaded lazily (from a task function) or eagerly (pre-loaded).

    The class tracks its `realized` state:
    - When created with a task function: starts unrealized, loads on first realize()
    - When created with pre-loaded ImageData: starts already realized

    This eliminates the need for isinstance checks - all code works with ImageRef.
    """

    _width: int
    _height: int
    _bounds: BBox
    _crs: Optional[CRS]
    _band_names: List[str]
    _count: int
    _geometry: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = None
    _task_fn: Optional[Callable[[], ImageData]] = field(default=None, repr=False)
    _image: Optional[ImageData] = field(default=None, repr=False)
    _cutline_mask_cache: Optional[np.ndarray] = field(default=None, repr=False)

    @property
    def geometry(self) -> Optional[Union[Dict[str, Any], List[Dict[str, Any]]]]:
        """GeoJSON geometry dict or list of dicts representing footprints (typically in EPSG:4326)."""
        return self._geometry

    @property
    def width(self) -> int:
        """Output width in pixels."""
        return self._width

    @property
    def height(self) -> int:
        """Output height in pixels."""
        return self._height

    @property
    def bounds(self) -> BBox:
        """Bounding box as (west, south, east, north)."""
        return self._bounds

    @property
    def crs(self) -> Optional[CRS]:
        """Coordinate reference system."""
        return self._crs

    @property
    def band_names(self) -> List[str]:
        """List of band names."""
        return self._band_names

    @property
    def count(self) -> int:
        """Number of bands."""
        return self._count

    @property
    def realized(self) -> bool:
        """Whether the image data has been loaded."""
        return self._image is not None

    def cutline_mask(self) -> Optional[np.ndarray]:
        """Compute or return the cutline mask.

        Prefers the footprint geometry (the source of truth) when available, so a
        ref that caches a realized image (e.g. a ``filter_keys`` subset) still
        reports the geometry-based cutline rather than the image's own mask. Falls
        back to the realized image's ``cutline_mask`` when there is no geometry,
        and to None otherwise. The geometry result is cached.
        """
        # Prefer geometry (no data load, independent of whether the image is cached)
        if self._geometry is not None:
            if self._cutline_mask_cache is None:
                self._cutline_mask_cache = compute_cutline_mask(
                    geometry=self._geometry,
                    width=self._width,
                    height=self._height,
                    bounds=self._bounds,
                    dst_crs=self._crs,
                )
            return self._cutline_mask_cache

        # No geometry: fall back to the realized image's cutline mask
        if self._image is not None:
            return self._image.cutline_mask

        return None

    def realize(self) -> ImageData:
        """Get the ImageData, loading it if necessary.

        For lazy refs: executes the task function on first call, caches result.
        For eager refs: returns the pre-loaded image immediately.

        Returns:
            ImageData: The image data.
        """
        if self._image is None:
            if self._task_fn is None:
                raise RuntimeError("ImageRef has no task function and no cached image")
            logging.info(
                f"Realizing ImageRef: size={self._width}x{self._height}, "
                f"bands={self._band_names}, bounds={self._bounds}"
            )
            self._image = self._task_fn()
        return self._image

    @classmethod
    def from_task(
        cls,
        task_fn: Callable[[], ImageData],
        width: int,
        height: int,
        bounds: BBox,
        crs: Optional[CRS] = None,
        band_names: Optional[List[str]] = None,
        geometry: Optional[Union[Dict[str, Any], List[Dict[str, Any]]]] = None,
    ) -> "ImageRef":
        """Create a lazy ImageRef from a task function.

        The task will be executed when realize() is called.

        Args:
            task_fn: Function that loads the image data when called
            width: Output width in pixels
            height: Output height in pixels
            bounds: Bounding box as (west, south, east, north)
            crs: Coordinate reference system
            band_names: List of band names
            geometry: GeoJSON geometry dict or list of dicts for cutline mask computation
        """
        return cls(
            _width=width,
            _height=height,
            _bounds=bounds,
            _crs=crs,
            _band_names=band_names or [],
            _count=len(band_names) if band_names else 0,
            _geometry=geometry,
            _task_fn=task_fn,
            _image=None,
        )

    @classmethod
    def from_image(cls, image: ImageData) -> "ImageRef":
        """Create an eager ImageRef from pre-loaded ImageData.

        The image is already loaded, so realize() returns it immediately.
        """
        return cls(
            _width=image.width,
            _height=image.height,
            _bounds=image.bounds,
            _crs=image.crs,
            _band_names=image.band_descriptions or [],
            _count=image.count,
            _geometry=None,
            _task_fn=None,
            _image=image,
        )

    def __repr__(self) -> str:
        """Safe debug representation that does NOT trigger lazy loading."""
        state = "realized" if self._image is not None else "lazy"
        crs_str = str(self._crs) if self._crs else "None"
        return (
            f"ImageRef(state={state}, "
            f"size={self._width}x{self._height}, bands={self._count}, "
            f"crs={crs_str})"
        )


class RasterStack(Dict[datetime, ImageData]):
    """A raster stack with lazy loading and temporal awareness.

    This is THE data structure for collections of raster images in titiler-openeo.
    All images share the same spatial extent and CRS.

    Keys are datetime objects, ensuring:
    - Unique identification for each temporal slice
    - Natural temporal ordering
    - No string conversion overhead
    - ImageRef instances enable cutline mask computation without task execution
    """

    # Set by the reference-counted results cache when this stack has exactly one
    # downstream consumer, so that consumer may stream-and-release it slice by
    # slice. See titiler.openeo.results_cache.
    _single_consumer: bool = False

    # The names of the temporal and the bands dimension, by type; a bands name
    # of None: the cube has no bands dimension (ADR 0016 §2.5). None: the
    # defaults `t` and `bands`. Many processes make a new stack from the
    # images of the old one, so the `@process` decorator copies this state
    # from the input cube `data` to the result, unless the process set it
    # (`core._carry_dimension_names`).
    _dimension_names: Optional[Dict[str, Optional[str]]] = None

    def __init__(
        self,
        tasks: TaskType,
        timestamp_fn: Callable[[Dict[str, Any]], datetime],
        allowed_exceptions: Optional[Tuple] = None,
        max_workers: int = MAX_THREADS,
        width: Optional[int] = None,
        height: Optional[int] = None,
        bounds: Optional[BBox] = None,
        dst_crs: Optional[CRS] = None,
        band_names: Optional[List[str]] = None,
    ):
        """Initialize a RasterStack.

        Args:
            tasks: The tasks created by rio_tiler.tasks.create_tasks
            timestamp_fn: Function that extracts datetime objects from assets.
                         The datetime is used directly as the key.
            allowed_exceptions: Exceptions allowed during task execution
            max_workers: Maximum number of threads for concurrent execution
            width: Output width in pixels (for ImageRef)
            height: Output height in pixels (for ImageRef)
            bounds: Output bounds as (west, south, east, north) (for ImageRef)
            dst_crs: Target CRS (for ImageRef)
            band_names: List of band names (for ImageRef)
        """
        super().__init__()
        self._tasks = tasks
        self._allowed_exceptions = allowed_exceptions or (TileOutsideBounds,)
        self._max_workers = max_workers
        self._timestamp_fn = timestamp_fn

        # Output dimensions for ImageRef
        self._width = width
        self._height = height
        self._bounds = bounds
        self._dst_crs = dst_crs
        self._band_names = band_names or []

        # Per-key execution cache instead of global execution flag
        self._data_cache: Dict[datetime, ImageData] = {}
        self._cache_lock = threading.Lock()  # Thread-safe cache access

        # Pre-compute keys (timestamps) in sorted order
        self._keys: List[datetime] = []
        self._key_to_task_index: Dict[
            datetime, int
        ] = {}  # Maps timestamps to task indices

        # ImageRef instances for deferred cutline computation
        self._image_refs: Dict[datetime, ImageRef] = {}

        # Keys whose task raised an allowed exception (see `_drop`)
        self._skipped: Set[datetime] = set()

        self._compute_metadata()

    @property
    def width(self) -> Optional[int]:
        """Output width in pixels."""
        return self._width

    @property
    def height(self) -> Optional[int]:
        """Output height in pixels."""
        return self._height

    @property
    def bounds(self) -> Optional[BBox]:
        """Output bounds as (west, south, east, north)."""
        return self._bounds

    @property
    def dst_crs(self) -> Optional[CRS]:
        """Target CRS."""
        return self._dst_crs

    @property
    def band_names(self) -> List[str]:
        """List of band names."""
        return self._band_names

    def dimension_names_by_type(self) -> Dict[str, Optional[str]]:
        """Return the names of the temporal and bands dimensions, by type.

        The bands name is None for a cube without a bands dimension.
        """
        names: Dict[str, Optional[str]] = {
            TEMPORAL_TYPE: TEMPORAL_DIMENSION,
            BANDS_TYPE: BANDS_DIMENSION,
        }
        names.update(self._dimension_names or {})
        return names

    def set_dimension_names(self, **names: Optional[str]) -> "RasterStack":
        """Set the name of the `temporal` or `bands` dimension (by type).

        A `bands` name of None removes the bands dimension: the slices keep
        their one band axis. Returns the stack itself.
        """
        current = self.dimension_names_by_type()
        for kind, name in names.items():
            if kind not in current:
                raise ValueError(f"Unknown dimension type '{kind}'")
            if name is None and kind != BANDS_TYPE:
                raise ValueError("Only the bands dimension can be removed by name")
            current[kind] = name
        self._dimension_names = current
        return self

    def copy_dimension_names(self, other: "RasterStack") -> "RasterStack":
        """Set the dimension names of `other` on this stack. Returns the stack."""
        self._dimension_names = dict(other.dimension_names_by_type())
        return self

    @property
    def has_bands_dimension(self) -> bool:
        """Return False if the bands dimension was removed (ADR 0016 §2.5)."""
        return self.dimension_names_by_type()[BANDS_TYPE] is not None

    @property
    def has_temporal_dimension(self) -> bool:
        """Return False for a cube without a temporal dimension (ADR 0016 §2.3).

        An empty cube (for example after a temporal filter with no match) has
        a temporal dimension without labels.
        """
        return self._keys != [_NO_TEMPORAL_KEY]

    def dimension_names(self) -> Tuple[str, ...]:
        """Return the names of the dimensions (ADR 0016 §2.2)."""
        names = self.dimension_names_by_type()
        result: Tuple[str, ...] = (X_DIMENSION, Y_DIMENSION)
        temporal, bands = names[TEMPORAL_TYPE], names[BANDS_TYPE]
        if self.has_temporal_dimension and temporal is not None:
            result += (temporal,)
        if bands is not None:
            result += (bands,)
        return result

    def dimension_type(self, name: str) -> str:
        """Return the type of a dimension of the cube.

        Raises:
            DimensionNotAvailable: If the cube has no such dimension.
        """
        if name not in self.dimension_names():
            raise DimensionNotAvailable(name)
        if name in (X_DIMENSION, Y_DIMENSION):
            return SPATIAL_TYPE
        names = self.dimension_names_by_type()
        return TEMPORAL_TYPE if name == names[TEMPORAL_TYPE] else BANDS_TYPE

    def dimension_labels(self, name: str) -> List[Any]:
        """Return the labels of a dimension, in the order of the cube.

        - `x`, `y`: the coordinates of the pixel centers, in the cube CRS
          (`y` from north to south). No pixel is read.
        - temporal (`t`): naive UTC datetimes (the keys).
        - bands: the band names, or `b1`, `b2`... for bands without a name.

        Raises:
            DimensionNotAvailable: If the cube has no such dimension.
        """
        kind = self.dimension_type(name)
        if kind == TEMPORAL_TYPE:
            return list(self._keys)
        if kind == BANDS_TYPE:
            return self.band_labels()
        if self._bounds is None or not self._width or not self._height:
            return []
        west, south, east, north = self._bounds
        if name == X_DIMENSION:
            step = (east - west) / self._width
            return [west + (i + 0.5) * step for i in range(self._width)]
        step = (north - south) / self._height
        return [north - (j + 0.5) * step for j in range(self._height)]

    def band_labels(self) -> List[str]:
        """Return the labels of the bands dimension (ADR 0016 §2.2).

        This is the one source of the band names: a process reads them here,
        not from the `band_descriptions` of a slice. The slices get them when
        they are realized. A cube without a bands dimension (for example after
        `reduce_dimension` over the bands) gives an empty list.

        A stack without names (a reader that gives none) takes them from its
        first slice, else `b1`, `b2`...
        """
        if not self.has_bands_dimension:
            return []
        if self._band_names:
            return list(self._band_names)
        if not self._keys:
            return []
        ref = self.get_image_ref(self._keys[0])
        if ref is not None and ref.band_names:
            return list(ref.band_names)
        first = self.first
        return list(first.band_descriptions or placeholder_band_names(first.count))

    def band_labels_for(
        self, count: int, image: Optional[ImageData] = None
    ) -> List[str]:
        """Return `count` band names for a slice or an array of this cube.

        The labels of the bands dimension if there are `count` of them. Else
        (the declared band names do not match the read bands, for example a
        multi-band asset) the names of `image`, else `b1`, `b2`...
        """
        labels = self.band_labels()
        if len(labels) == count:
            return labels
        names = list(image.band_descriptions or []) if image is not None else []
        return names if len(names) == count else placeholder_band_names(count)

    def get_image_ref(self, key: datetime) -> Optional[ImageRef]:
        """Get the ImageRef for a given timestamp key.

        Args:
            key: The datetime key to look up

        Returns:
            ImageRef if available, None otherwise
        """
        return self._image_refs.get(key)

    def get_image_refs(self) -> List[Tuple[datetime, ImageRef]]:
        """Get all ImageRef instances in temporal order.

        Returns:
            List of (datetime, ImageRef) tuples in temporal order
        """
        return [
            (key, self._image_refs[key])
            for key in self._keys
            if key in self._image_refs
        ]

    def _compute_metadata(self) -> None:
        """Compute keys from timestamps and create ImageRef instances.

        Keys are datetime objects directly, ensuring natural temporal ordering.
        """
        # First pass: extract timestamps, normalized to naive UTC so a stack never
        # mixes tz-aware and tz-naive keys (which can't be compared when sorting).
        timestamp_task_pairs: List[Tuple[datetime, int, Dict[str, Any]]] = []
        for i, (_task_fn, asset) in enumerate(self._tasks):
            timestamp = _normalize_to_naive_utc(self._timestamp_fn(asset))
            timestamp_task_pairs.append((timestamp, i, asset))

        # Sort by timestamp to ensure temporal ordering
        timestamp_task_pairs.sort(key=lambda x: x[0])

        # Second pass: build keys and mappings in sorted order. A key is listed
        # once: when two tasks share a timestamp, only the last one is reachable
        # (`_key_to_task_index`), so listing the key twice would show a date
        # two times, or keep a copy after `_drop`.
        for timestamp, task_index, asset in timestamp_task_pairs:
            if timestamp in self._key_to_task_index:
                logging.warning(
                    "Two tasks share the timestamp '%s'; only the last one is kept.",
                    timestamp,
                )
            else:
                self._keys.append(timestamp)
            self._key_to_task_index[timestamp] = task_index

            # Create ImageRef if we have the required dimensions
            if (
                self._width is not None
                and self._height is not None
                and self._bounds is not None
            ):
                geometry = asset.get("geometry") if isinstance(asset, dict) else None
                task_fn, _ = self._tasks[task_index]

                # Create a closure that captures the task_fn for this specific item
                def make_task_executor(
                    key: datetime, tf: Any
                ) -> Callable[[], ImageData]:
                    def executor() -> ImageData:
                        return self._execute_task(key, tf)

                    return executor

                self._image_refs[timestamp] = ImageRef.from_task(
                    task_fn=make_task_executor(timestamp, task_fn),
                    width=self._width,
                    height=self._height,
                    bounds=self._bounds,
                    crs=self._dst_crs,
                    band_names=self._band_names,
                    geometry=geometry,
                )

    def prefetch(self, keys: Iterable[datetime]) -> None:
        """Eagerly load the given timestamps concurrently into the cache.

        Reads run in parallel via the thread pool; keys already cached or not
        present in the stack are skipped. Subsequent ``__getitem__`` calls for
        these keys return the cached result without further I/O. This lets
        callers that otherwise read slice-by-slice (e.g. aggregate_temporal,
        apply_pixel_selection) benefit from concurrency.

        Args:
            keys: The datetime keys to pre-load.
        """
        self._execute_selected_tasks(set(keys))

    def _drop(self, key: datetime) -> None:
        """Take ``key`` out of the stack: its task raised an allowed exception.

        The label leaves `keys()`, `len()` and `timestamps()`, so they stay
        aligned with `values()` and `items()`, and a consumer never pairs a
        label with the image of another date. `_key_to_task_index` keeps the
        key: a stack built with `map_tasks` still finds the task, and skips it
        in turn.
        """
        with self._cache_lock:
            self._skipped.add(key)
            if key in self._keys:
                self._keys.remove(key)
            self._image_refs.pop(key, None)

    def _execute_task(self, key: datetime, task_func: Any) -> ImageData:
        """Execute a single task and return the result.

        Args:
            key: The datetime key for error reporting
            task_func: The task function or Future to execute

        Returns:
            ImageData: The result of the task execution, labelled with the
            stack band names
        """
        raise_if_cancelled()
        if isinstance(task_func, Future):
            img = task_func.result()
        else:
            img = task_func()
        return _label_bands(img, self._band_names)

    def _execute_selected_tasks(self, selected_keys: Set[datetime]) -> None:
        """Execute tasks for the selected keys only with concurrent execution.

        Args:
            selected_keys: Set of keys to execute tasks for
        """

        # Filter out keys that are already cached
        with self._cache_lock:
            keys_to_execute = [
                key
                for key in selected_keys
                if key in self._key_to_task_index
                and key not in self._data_cache
                and key not in self._skipped
            ]

        if not keys_to_execute:
            return

        # Get the tasks for the selected keys with their corresponding keys
        key_task_pairs = [
            (key, self._tasks[self._key_to_task_index[key]]) for key in keys_to_execute
        ]

        # Execute tasks concurrently
        with ThreadPoolExecutor(max_workers=self._max_workers) as executor:
            # Submit all tasks. Each one runs in a copy of this context, so it
            # sees the cancel flag of the request.
            key_to_future = {
                key: submit_in_context(executor, self._execute_task, key, task_func)
                for key, (task_func, _asset) in key_task_pairs
            }

            # Collect results as they complete
            try:
                for key, future in key_to_future.items():
                    try:
                        data = future.result()
                        with self._cache_lock:
                            self._data_cache[key] = data
                    except self._allowed_exceptions as e:
                        # Log task failures for visibility in production scenarios
                        logging.warning(
                            "Task execution failed for key '%s' during concurrent execution: %s. "
                            "This item will be skipped, which may result in incomplete data.",
                            key,
                            str(e),
                        )
                        # Skip failed tasks, don't cache them
                        self._drop(key)
                        continue
            except BaseException:
                # The result is lost (cancelled request or failed task): do not
                # start the queued reads. Reads in progress complete.
                executor.shutdown(wait=True, cancel_futures=True)
                raise

    def _execute_all_tasks(self) -> None:
        """Execute all tasks and populate the cache (for backward compatibility)."""
        for data, asset in filter_tasks(
            self._tasks, allowed_exceptions=self._allowed_exceptions
        ):
            timestamp = self._timestamp_fn(asset)
            with self._cache_lock:
                self._data_cache[timestamp] = _label_bands(data, self._band_names)

    def timestamps(self) -> List[datetime]:
        """Return list of timestamps in the stack (keys are timestamps)."""
        return list(self._keys)

    def __repr__(self) -> str:
        """Safe debug representation that does NOT trigger lazy loading.

        Shows metadata about the stack without executing any tasks.
        This is important for debugging with breakpoints, as VS Code's
        variable watcher calls __repr__ to display objects.
        """
        num_keys = len(self._keys)
        num_cached = len(self._data_cache)

        # Show a few sample timestamps without loading data
        sample_keys = self._keys[:3] if self._keys else []
        keys_preview = ", ".join(k.isoformat() for k in sample_keys)
        if num_keys > 3:
            keys_preview += f", ... (+{num_keys - 3} more)"

        crs_str = str(self._dst_crs) if self._dst_crs else "None"
        size_str = (
            f"{self._width}x{self._height}"
            if self._width and self._height
            else "unknown"
        )

        return (
            f"RasterStack(items={num_keys}, cached={num_cached}/{num_keys}, "
            f"size={size_str}, crs={crs_str}, "
            f"timestamps=[{keys_preview}])"
        )

    def __getitem__(self, key: datetime) -> ImageData:
        """Get an item from the RasterStack, executing the task if necessary."""
        with self._cache_lock:
            if key in self._data_cache:
                return self._data_cache[key]

        if key in self._skipped:
            raise KeyError(f"Task execution failed for key '{key}'")
        if key not in self._key_to_task_index:
            raise KeyError(f"Key '{key}' not found in RasterStack")

        task_index = self._key_to_task_index[key]
        task_func, asset = self._tasks[task_index]

        try:
            data = self._execute_task(key, task_func)
            with self._cache_lock:
                self._data_cache[key] = data
            return data
        except self._allowed_exceptions as err:
            self._drop(key)
            raise KeyError(f"Task execution failed for key '{key}'") from err

    def __iter__(self) -> Any:
        """Iterate over the keys of the RasterStack."""
        # A copy: reading a slice can `_drop` its key during the iteration.
        return iter(list(self._keys))

    def __len__(self) -> int:
        """Return the number of items in the RasterStack."""
        return len(self._keys)

    def __contains__(self, key: object) -> bool:
        """Check if a key is in the RasterStack."""
        return key in self._keys

    def keys(self) -> Any:
        """Return the keys of the RasterStack.

        A copy: a key whose task raises an allowed exception leaves the stack
        when it is read (`_drop`), so the keys can shrink after a read.
        """
        return list(self._keys)

    def values(self) -> Any:
        """Return the values of the RasterStack, executing tasks if necessary."""
        # Execute all tasks if not already cached
        all_keys = set(self._keys)
        self._execute_selected_tasks(all_keys)
        # Return values in temporal order
        with self._cache_lock:
            return [
                self._data_cache[key] for key in self._keys if key in self._data_cache
            ]

    def items(self) -> Any:
        """Return the items of the RasterStack, executing tasks if necessary."""
        # Execute all tasks if not already cached
        all_keys = set(self._keys)
        self._execute_selected_tasks(all_keys)
        # Return items in temporal order
        with self._cache_lock:
            return [
                (key, self._data_cache[key])
                for key in self._keys
                if key in self._data_cache
            ]

    @overload
    def get(self, key: datetime) -> Optional[ImageData]: ...

    @overload
    def get(self, key: datetime, default: T) -> Union[ImageData, T]: ...

    def get(
        self, key: datetime, default: Optional[T] = None
    ) -> Union[ImageData, T, None]:
        """Get an item from the RasterStack, executing the task if necessary."""
        if key not in self:
            return default
        try:
            return self[key]  # Uses lazy execution via __getitem__
        except KeyError:
            return default

    @property
    def first(self) -> ImageData:
        """Get first item (in temporal/key order).

        Returns:
            ImageData: The first item in the stack

        Raises:
            KeyError: If the stack is empty or first task fails
        """
        if not self._keys:
            raise KeyError("RasterStack is empty")

        # Try each key in order until we find one that succeeds
        for key in list(self._keys):
            try:
                return self[key]
            except KeyError:
                continue
        raise KeyError("No successful tasks found in RasterStack")

    @property
    def last(self) -> ImageData:
        """Get last item (in temporal/key order).

        Returns:
            ImageData: The last item in the stack

        Raises:
            KeyError: If the stack is empty or all tasks fail
        """
        if not self._keys:
            raise KeyError("RasterStack is empty")

        # Try each key in reverse order until we find one that succeeds
        for key in list(reversed(self._keys)):
            try:
                return self[key]
            except KeyError:
                continue
        raise KeyError("No successful tasks found in RasterStack")

    def release(self, *keys: datetime) -> None:
        """Drop realized slices from this stack so their arrays can be collected.

        Removes the given keys from the per-key cache and clears any realized
        ImageRef image. This only drops *this stack's* references — arrays still
        referenced elsewhere survive — so the underlying ImageData becomes
        collectable once nothing else holds it.

        Eviction timing/safety is decided by the caller. The reference-counted
        results cache (:mod:`titiler.openeo.results_cache`) only calls this once
        the graph topology guarantees every consumer of the result has run, so
        nothing re-reads the stack afterwards.

        Args:
            keys: Keys to evict. If none are given, all cached slices are evicted.
        """
        target = keys if keys else tuple(self._keys)
        with self._cache_lock:
            for key in target:
                self._data_cache.pop(key, None)
                ref = self._image_refs.get(key)
                if ref is not None:
                    ref._image = None

    def clear(self) -> None:
        """Evict all realized slices. See :meth:`release`."""
        self.release()

    def filter_keys(self, keys: List[datetime]) -> "RasterStack":
        """Return a new RasterStack restricted to the given keys.

        The subset preserves lazy loading: tasks for the selected timestamps are
        reused (not executed) and any already-cached data is carried over. The
        resulting stack keeps the same spatial metadata (size, bounds, CRS,
        band names) as the source.

        Args:
            keys: The datetime keys to keep. Keys not present in this stack are
                ignored. Temporal ordering of the source is preserved.

        Returns:
            RasterStack: A new stack containing only the matching timestamps.
        """
        selected = set(keys)
        ordered_keys = [k for k in self._keys if k in selected]

        new_tasks = [self._tasks[self._key_to_task_index[k]] for k in ordered_keys]

        instance = RasterStack(
            tasks=new_tasks,
            timestamp_fn=self._timestamp_fn,
            allowed_exceptions=self._allowed_exceptions,
            max_workers=self._max_workers,
            width=self._width,
            height=self._height,
            bounds=self._bounds,
            dst_crs=self._dst_crs,
            band_names=self._band_names,
        )
        instance._dimension_names = self._dimension_names

        # Carry over any already-computed data so we don't recompute it and
        # so that stacks built via `from_images` (whose tasks are no-ops)
        # remain usable.
        with self._cache_lock:
            preserved = {
                k: self._data_cache[k] for k in ordered_keys if k in self._data_cache
            }
        if preserved:
            instance._data_cache.update(preserved)

            # Cache the already-computed image directly on each ImageRef (same as
            # from_images), instead of wrapping it in a task closure. Storing it on
            # `_image` keeps the ref's geometry/task while letting `release()` free
            # the array — a closure over `img` would pin it past eviction.
            for k, img in preserved.items():
                ref = instance._image_refs.get(k)
                if ref is not None:
                    ref._image = img
                else:
                    instance._image_refs[k] = ImageRef.from_image(image=img)

        return instance

    def get_source_items(self, key: datetime) -> List[Any]:
        """Return the STAC item(s) behind ``key``, without executing its task.

        A single key can be backed by **several** source items: ``load_collection``
        groups items by acquisition datetime and mosaics each group into one
        image, so anything that needs genuinely per-item metadata (asset hrefs,
        properties) must handle a list, not assume one item.

        Two task-metadata shapes exist and are normalized here:

        * ``load_collection`` (:mod:`titiler.openeo.stacapi`) stores a date-group
          dict carrying its source items under ``"items"``.
        * ``load_stac`` / ``_process_spatial_extent`` pass each STAC item through
          as the task metadata itself.

        Items may be ``pystac.Item`` objects (the ``load_collection`` path) or
        plain dicts (``load_stac``); callers must handle both. Returns an empty
        list when the key is unknown or its task carries no item metadata.
        """
        index = self._key_to_task_index.get(key)
        if index is None:
            return []
        _task_fn, meta = self._tasks[index]

        if isinstance(meta, dict):
            items = meta.get("items")
            if items is not None:
                return list(items)
            # A bare STAC item dict (load_stac): treat as a single source item.
            if "assets" in meta:
                return [meta]
            return []

        # A pystac.Item (or anything item-like) passed through directly.
        if hasattr(meta, "assets"):
            return [meta]
        return []

    def map_tasks(
        self,
        transform: Callable[[datetime, Callable[[], ImageData]], ImageData],
        **overrides: Any,
    ) -> "RasterStack":
        """Build a new RasterStack whose per-key task applies ``transform``, lazily.

        Calling this executes nothing -- not even one call to ``transform``. Each
        key's task in the *returned* stack, only once actually consumed (via
        indexing, ``.items()``, ``.values()``, etc.), calls
        ``transform(key, realize)`` where ``realize()`` runs the *original* task
        to get the raw ``ImageData``.

        ``transform`` receives the *key* rather than the task's metadata because
        that metadata's shape varies by loader (see :meth:`get_source_items`);
        the key is the slice's identity, and everything else about the slice --
        its source items included -- is reachable from it.

        ``realize()`` deliberately does not go through ``self[key]``: that would
        write into ``self._data_cache``, which the reference-counted results
        cache (:mod:`titiler.openeo.results_cache`) may have already released by
        the time the returned stack's tasks actually run (it releases a node's
        input stack as soon as that node's process function returns, which for a
        lazy rewrite is *before* any of these tasks fire). Writing into an
        already-released cache would leak -- nothing would ever release it again.

        Args:
            transform: Called once per key, only on actual consumption, with the
                key and a zero-arg ``realize`` that runs the original task and
                returns its ``ImageData``.
            overrides: Stack-level metadata to replace on the new stack (e.g.
                ``band_names`` when the transform changes band count/naming).
                Anything not given here is copied from this stack.

        Returns:
            RasterStack: A new, unrealized stack of the same keys.
        """

        def _build_new_task(key: datetime) -> Callable[[], ImageData]:
            def new_task() -> ImageData:
                task_fn, _meta = self._tasks[self._key_to_task_index[key]]

                def realize() -> ImageData:
                    return self._execute_task(key, task_fn)

                return transform(key, realize)

            return new_task

        # Carry each task's original metadata through unchanged, so the new stack
        # keeps working with the same `timestamp_fn` and still exposes the source
        # items/geometry to whatever consumes it next.
        new_tasks = [
            (_build_new_task(k), self._tasks[self._key_to_task_index[k]][1])
            for k in self._keys
        ]

        kwargs: Dict[str, Any] = {
            "timestamp_fn": self._timestamp_fn,
            "allowed_exceptions": self._allowed_exceptions,
            "max_workers": self._max_workers,
            "width": self._width,
            "height": self._height,
            "bounds": self._bounds,
            "dst_crs": self._dst_crs,
            "band_names": self._band_names,
        }
        kwargs.update(overrides)
        stack = RasterStack(tasks=new_tasks, **kwargs)
        stack._dimension_names = self._dimension_names
        return stack

    def map_images(
        self, func: Callable[[ImageData], ImageData], **overrides: Any
    ) -> "RasterStack":
        """Apply ``func`` to each slice, lazily when the stack still has read tasks.

        A stack built by :meth:`from_images` (or a subset of one) has no-op tasks
        and holds its images on the refs only, so :meth:`map_tasks` cannot realize
        it. Such a stack is mapped eagerly; any other stack is mapped lazily.

        Args:
            func: Called with each slice's ``ImageData``; returns the new slice.
            overrides: Stack-level metadata to replace on the new stack (e.g.
                ``band_names``, or ``width``/``height``/``bounds`` for a crop).

        Returns:
            RasterStack: A new stack of the same keys.
        """
        refs = self.get_image_refs()
        if refs and all(ref.realized for _, ref in refs):
            return RasterStack.from_images(
                {key: func(ref.realize()) for key, ref in refs}, **overrides
            )
        return self.map_tasks(lambda _key, realize: func(realize()), **overrides)

    @classmethod
    def without_temporal_dimension(cls, image: ImageData, **kwargs) -> "RasterStack":
        """Return a cube of one image, without a temporal dimension.

        Args:
            image: The image.
            **kwargs: As for `from_images`.
        """
        return cls.from_images({_NO_TEMPORAL_KEY: image}, **kwargs)

    @classmethod
    def from_images(cls, images: Dict[datetime, ImageData], **kwargs) -> "RasterStack":
        """Create a RasterStack from pre-loaded ImageData instances.

        This wraps existing ImageData in the RasterStack interface for consistency.
        The images are already loaded, so they are placed directly in the cache
        and ImageRefs are created as eager refs (already realized).

        Args:
            images: Dictionary mapping datetime keys to ImageData instances
            **kwargs: Optional overrides for width, height, bounds, dst_crs, band_names

        Returns:
            RasterStack: A stack containing the provided images

        Raises:
            ValueError: If images is empty
        """
        if not images:
            raise ValueError("Cannot create RasterStack from empty images dict")

        # Normalize keys to naive UTC up front so the cache/ImageRefs/keys stay in
        # sync and a stack never mixes tz-aware and tz-naive datetimes (e.g. an
        # aware load_collection key combined with a naive datetime.now()).
        images = {_normalize_to_naive_utc(dt): img for dt, img in images.items()}
        if kwargs.get("band_names"):
            images = {
                dt: _label_bands(img, kwargs["band_names"])
                for dt, img in images.items()
            }

        # Get first image for dimension parameters
        first_key = next(iter(images))
        first_img = images[first_key]

        # Create no-op tasks - they won't be executed since we pre-populate the cache
        tasks = [(lambda: None, {"datetime": dt}) for dt in images.keys()]

        # Create the instance
        instance = cls(
            tasks=tasks,
            timestamp_fn=lambda asset: asset["datetime"],
            width=kwargs.get("width", first_img.width),
            height=kwargs.get("height", first_img.height),
            bounds=kwargs.get("bounds", first_img.bounds),
            dst_crs=kwargs.get("dst_crs", first_img.crs),
            band_names=kwargs.get(
                "band_names",
                first_img.band_descriptions if first_img.band_descriptions else [],
            ),
        )

        # Pre-populate the cache with the provided images
        instance._data_cache = dict(images)

        # Replace the lazy ImageRefs with eager ones (already realized)
        instance._image_refs = {
            dt: ImageRef.from_image(image=img) for dt, img in images.items()
        }

        return instance
