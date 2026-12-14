"""Dimension names of the data cubes (ADR 0016 §2.1).

One place for the canonical dimension names, their aliases and the
placeholder band names. The processes use these helpers, not their own lists
of aliases.
"""

from typing import List, Optional

from ...errors import DimensionNotAvailable

__all__ = [
    "BANDS_DIMENSION",
    "GEOMETRY_DIMENSION",
    "SPECTRAL_ALIASES",
    "TEMPORAL_ALIASES",
    "TEMPORAL_DIMENSION",
    "X_DIMENSION",
    "Y_DIMENSION",
    "canonical_dimension",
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


def require_temporal_dimension(name: Optional[str]) -> None:
    """Check that `name` is None or names the temporal dimension.

    Raises:
        DimensionNotAvailable: If `name` names another dimension.

    """
    if name is not None and not is_temporal_dimension(name):
        raise DimensionNotAvailable(name)


def placeholder_band_names(count: int) -> List[str]:
    """Return the names `b1` … `b<count>`, for bands that have no name.

    This is the form of rio-tiler, so a band gets the same name in every
    process.
    """
    return [f"b{index + 1}" for index in range(count)]
