"""Dimension names of the data cubes (ADR 0016 §2.1).

One place for the canonical dimension names, their aliases and the
placeholder band names. The processes use these helpers, not their own lists
of aliases.
"""

from datetime import date, datetime, timezone
from typing import Any, List, Optional, Protocol, Sequence, Tuple

from ...errors import DimensionNotAvailable, FeatureUnsupported

__all__ = [
    "BANDS_DIMENSION",
    "GEOMETRY_DIMENSION",
    "SPECTRAL_ALIASES",
    "TEMPORAL_ALIASES",
    "TEMPORAL_DIMENSION",
    "X_DIMENSION",
    "Y_DIMENSION",
    "SPATIAL_TYPE",
    "TEMPORAL_TYPE",
    "BANDS_TYPE",
    "GEOMETRY_TYPE",
    "OTHER_TYPE",
    "Cube",
    "canonical_dimension",
    "parse_temporal_label",
    "resolve_dimension",
    "label_dimension_type",
    "to_naive_utc",
    "is_bands_dimension",
    "is_temporal_dimension",
    "placeholder_band_names",
    "require_temporal_dimension",
]

X_DIMENSION = "x"
Y_DIMENSION = "y"
TEMPORAL_DIMENSION = "t"
BANDS_DIMENSION = "bands"
GEOMETRY_DIMENSION = "geometry"

# The dimension types of openEO (`add_dimension`, the STAC datacube extension).
SPATIAL_TYPE = "spatial"
TEMPORAL_TYPE = "temporal"
BANDS_TYPE = "bands"
GEOMETRY_TYPE = "geometry"
OTHER_TYPE = "other"

# Names that a process graph can give to the temporal and the bands dimension.
TEMPORAL_ALIASES = (TEMPORAL_DIMENSION, "temporal", "time")
SPECTRAL_ALIASES = (BANDS_DIMENSION, "spectral")


def is_temporal_dimension(name: str) -> bool:
    """Return True if `name` names the temporal dimension (case ignored)."""
    return name.lower() in TEMPORAL_ALIASES


def is_bands_dimension(name: str) -> bool:
    """Return True if `name` names the bands dimension (case ignored)."""
    return name.lower() in SPECTRAL_ALIASES


def canonical_dimension(name: str) -> Optional[str]:
    """Return `t` or `bands` for a name of these dimensions, else None."""
    if is_temporal_dimension(name):
        return TEMPORAL_DIMENSION
    if is_bands_dimension(name):
        return BANDS_DIMENSION
    return None


def require_temporal_dimension(name: Optional[str], cube: Any = None) -> None:
    """Check that `name` is None or names the temporal dimension.

    Args:
        name: The dimension name that the process graph gives.
        cube: The data cube, to find a renamed temporal dimension. Without a
            cube, only `t` and its aliases are accepted.

    Raises:
        DimensionNotAvailable: If `name` names another dimension.

    """
    if name is None:
        return
    if cube is not None and hasattr(cube, "dimension_names"):
        if cube.dimension_type(resolve_dimension(cube, name)) != TEMPORAL_TYPE:
            raise DimensionNotAvailable(name)
        return
    if not is_temporal_dimension(name):
        raise DimensionNotAvailable(name)


def placeholder_band_names(count: int) -> List[str]:
    """Return the names `b1` … `b<count>`, for bands that have no name.

    This is the form of rio-tiler, so a band gets the same name in every
    process.
    """
    return [f"b{index + 1}" for index in range(count)]


class Cube(Protocol):
    """The dimension interface of `RasterStack` and `VectorCube` (ADR 0016 §2.2)."""

    def dimension_names(self) -> Tuple[str, ...]:
        """Return the names of the dimensions of the cube."""
        ...

    def dimension_type(self, name: str) -> str:
        """Return the type of a dimension: spatial, temporal, bands, geometry, other."""
        ...

    def dimension_labels(self, name: str) -> Sequence[Any]:
        """Return the labels of a dimension, in the order of the cube."""
        ...


def resolve_dimension(cube: Cube, name: str) -> str:
    """Return the name in `cube` of the dimension that a process graph names.

    An exact name comes first. Then `temporal` and `time` name the dimension of
    type temporal, and `spectral` the dimension of type bands, whatever their
    names in the cube.

    Raises:
        DimensionNotAvailable: If the cube has no such dimension.

    """
    names = cube.dimension_names()
    if name in names:
        return name
    canonical = canonical_dimension(name)
    if canonical is not None:
        wanted = TEMPORAL_TYPE if canonical == TEMPORAL_DIMENSION else BANDS_TYPE
        for candidate in names:
            if cube.dimension_type(candidate) == wanted:
                return candidate
    raise DimensionNotAvailable(name)


def label_dimension_type(cube: Cube, name: str, process: str) -> str:
    """Return the type of a dimension that a raster process works on by label.

    The processes that work along the labels of a raster cube (reduce,
    apply, filter and rename labels) support the temporal and the bands
    dimension, whatever their names.

    Returns:
        `temporal` or `bands`.

    Raises:
        DimensionNotAvailable: If the cube has no such dimension.
        FeatureUnsupported: For a spatial dimension.

    """
    resolved = resolve_dimension(cube, name)
    kind = cube.dimension_type(resolved)
    if kind == SPATIAL_TYPE:
        raise FeatureUnsupported(
            f"{process} on the spatial dimension '{resolved}' of a raster data "
            "cube is not supported."
        )
    return kind


def to_naive_utc(value: datetime) -> datetime:
    """Return a datetime in naive UTC, the form of the temporal labels in a cube.

    An aware datetime is converted to UTC. A naive datetime is UTC already.
    """
    if value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    return value


def parse_temporal_label(value: Any) -> datetime:
    """Return a temporal label in the form of the cube: a naive UTC datetime.

    Args:
        value: A datetime, a date, or an ISO 8601 / RFC 3339 string.

    Raises:
        ValueError: If `value` is not a date.

    """
    if isinstance(value, datetime):
        return to_naive_utc(value)
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        return to_naive_utc(datetime.fromisoformat(value))
    raise ValueError(f"'{value}' is not a date.")
