"""Vector data cube (ADR 0014 §2.1).

A vector data cube has a `geometry` dimension and, optionally, more
dimensions (for example `t` and `bands`). openEO has no `vector-cube` type:
the process specifications describe it as a `datacube` with a `geometry`
dimension. `VectorCube` is only the name of the Python class.
"""

import itertools
import json
from dataclasses import dataclass, field
from datetime import date
from typing import (
    Annotated,
    Any,
    Dict,
    Iterable,
    Iterator,
    List,
    Optional,
    Tuple,
    Union,
)

import numpy
from geojson_pydantic import Feature, FeatureCollection
from geojson_pydantic.geometries import Geometry
from pydantic import Field, TypeAdapter, ValidationError
from rasterio.crs import CRS
from rasterio.warp import transform_geom
from rio_tiler.constants import WGS84_CRS

from ...errors import DimensionNotAvailable
from .dimensions import (  # noqa: F401 (TEMPORAL_DIMENSION: imported from here)
    BANDS_TYPE,
    GEOMETRY_DIMENSION,
    GEOMETRY_TYPE,
    OTHER_TYPE,
    TEMPORAL_DIMENSION,
    TEMPORAL_TYPE,
    canonical_dimension,
)

# Property values that the GIS formats store as they are. Others become JSON.
_SCALARS = (str, int, float, bool, date)


# GeoJSON (RFC 7946), with the `type` member as discriminator: an error
# names the type that was given, not every type of the union.
_GEOJSON: TypeAdapter[Any] = TypeAdapter(
    Annotated[Union[FeatureCollection, Feature, Geometry], Field(discriminator="type")]
)


def _with_properties(feature: Any) -> Any:
    """Return the feature with `"properties": null` if it has no such member.

    RFC 7946 requires the member, but hand-written GeoJSON often leaves it out.
    """
    if isinstance(feature, dict) and "properties" not in feature:
        return {**feature, "properties": None}
    return feature


def is_empty_geometry(geometry: Optional[Dict[str, Any]]) -> bool:
    """Return True for a null geometry or a geometry without coordinates."""
    return not geometry or not (
        geometry.get("coordinates") or geometry.get("geometries")
    )


def _normalize_features(obj: Any) -> List[Dict[str, Any]]:
    """Return the features of a GeoJSON FeatureCollection, Feature or Geometry.

    Raises:
        ValueError: If the object is not valid GeoJSON (geojson-pydantic).

    """
    if not isinstance(obj, dict) or "type" not in obj:
        raise ValueError("Invalid GeoJSON format")
    if obj["type"] == "FeatureCollection" and isinstance(obj.get("features"), list):
        obj = {**obj, "features": [_with_properties(f) for f in obj["features"]]}
    elif obj["type"] == "Feature":
        obj = _with_properties(obj)
    try:
        _GEOJSON.validate_python(obj)
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first["loc"])
        at = f" at {where}" if where else ""
        raise ValueError(f"Invalid GeoJSON{at}: {first['msg']}") from None
    if obj["type"] == "FeatureCollection":
        return list(obj["features"])
    if obj["type"] == "Feature":
        return [obj]
    return [{"type": "Feature", "geometry": obj, "properties": {}}]


def _unique_name(name: str, used: set) -> str:
    """Return `name`, or `name_1`, `name_2`... if it is already used."""
    candidate, n = name, 0
    while candidate in used:
        n += 1
        candidate = f"{name}_{n}"
    used.add(candidate)
    return candidate


def _cell(value: Any) -> Any:
    """Return a table cell: a Python scalar, or None for no data."""
    if value is None or value is numpy.ma.masked:
        return None
    if isinstance(value, numpy.generic):
        return value.item()
    return value


def _property_cell(value: Any) -> Any:
    """Return a property as a table cell. A list or a dict becomes JSON text."""
    value = _cell(value)
    if value is None or isinstance(value, _SCALARS):
        return value
    return json.dumps(value, default=str)


@dataclass
class VectorRecords:
    """A vector data cube as a flat table, for the GIS formats.

    Attributes:
        geometries: One GeoJSON geometry for each row, in `crs`.
        columns: The columns by name. `None` is a null value.
        crs: The CRS of the geometries.

    """

    geometries: List[Optional[Dict[str, Any]]]
    columns: Dict[str, List[Any]]
    crs: CRS


@dataclass
class VectorCube:
    """A vector data cube.

    Attributes:
        geometries: GeoJSON geometry dicts, in `crs`. One for each label of
            the `geometry` dimension. GeoJSON permits a null geometry.
        crs: The coordinate reference system of the geometries.
        properties: The attributes of each geometry. They are not a
            dimension of the cube.
        values: The data. The first axis is the `geometry` dimension and each
            other axis is a dimension in `dims`. A masked cell has no data.
            `None` for a cube that has geometries only.
        dims: The dimension names. The first one is always `geometry`.
        labels: The labels of each dimension other than `geometry`.
        dim_types: The type of a dimension whose name does not give it, for
            example after `rename_dimension` (ADR 0016 §2.5). By default `t`
            is temporal, `bands` is bands and another name is other.

    """

    geometries: List[Optional[Dict[str, Any]]]
    crs: CRS = field(default_factory=lambda: WGS84_CRS)
    properties: List[Dict[str, Any]] = field(default_factory=list)
    values: Optional[numpy.ma.MaskedArray] = None
    dims: Tuple[str, ...] = (GEOMETRY_DIMENSION,)
    labels: Dict[str, List[Any]] = field(default_factory=dict)
    dim_types: Dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        """Check that the parts of the cube agree."""
        if not self.properties:
            self.properties = [{} for _ in self.geometries]
        if len(self.properties) != len(self.geometries):
            raise ValueError(
                f"A vector cube needs one properties dict for each geometry: "
                f"got {len(self.properties)} for {len(self.geometries)} geometries"
            )
        if not self.dims or self.dims[0] != GEOMETRY_DIMENSION:
            raise ValueError(
                f"The first dimension of a vector cube must be "
                f"'{GEOMETRY_DIMENSION}', got {self.dims}"
            )
        missing = [dim for dim in self.dims[1:] if dim not in self.labels]
        if missing:
            raise ValueError(f"No labels for the dimensions {missing}")
        if self.values is None:
            if len(self.dims) > 1:
                raise ValueError(
                    "A vector cube with more than one dimension needs values"
                )
            return
        expected = (len(self.geometries),) + tuple(
            len(self.labels[dim]) for dim in self.dims[1:]
        )
        if self.values.shape != expected:
            raise ValueError(
                f"The values of the vector cube have the shape "
                f"{self.values.shape}, expected {expected} for the dimensions "
                f"{self.dims}"
            )

    def dimension_names(self) -> Tuple[str, ...]:
        """Return the names of the dimensions (ADR 0016 §2.2)."""
        return tuple(self.dims)

    def dimension_type(self, name: str) -> str:
        """Return the type of a dimension of the cube.

        Raises:
            DimensionNotAvailable: If the cube has no such dimension.

        """
        if name not in self.dims:
            raise DimensionNotAvailable(name)
        if name in self.dim_types:
            return self.dim_types[name]
        if name == GEOMETRY_DIMENSION:
            return GEOMETRY_TYPE
        canonical = canonical_dimension(name)
        if canonical == TEMPORAL_DIMENSION:
            return TEMPORAL_TYPE
        if canonical is not None:
            return BANDS_TYPE
        return OTHER_TYPE

    def dimension_of_type(self, kind: str) -> Optional[str]:
        """Return the name of the first dimension of type `kind`, or None."""
        for name in self.dims:
            if self.dimension_type(name) == kind:
                return name
        return None

    def dimension_labels(self, name: str) -> List[Any]:
        """Return the labels of a dimension, in the order of the cube.

        The labels of `geometry` are the geometries (GeoJSON, in `crs`).

        Raises:
            DimensionNotAvailable: If the cube has no such dimension.

        """
        self.dimension_type(name)  # checks the name
        if name == GEOMETRY_DIMENSION:
            return list(self.geometries)
        return list(self.labels[name])

    def select(self, indices: Iterable[int]) -> "VectorCube":
        """Return a cube with the geometries at `indices` only, in that order."""
        index = numpy.asarray(list(indices), dtype=numpy.intp)
        return VectorCube(
            geometries=[self.geometries[i] for i in index],
            crs=self.crs,
            properties=[dict(self.properties[i]) for i in index],
            values=None if self.values is None else self.values[index],
            dims=self.dims,
            labels=self.labels,
            dim_types=self.dim_types,
        )

    def numeric_values(self) -> Optional[numpy.ma.MaskedArray]:
        """Return the values with a numeric dtype, or None if a value is not a number.

        The values of `aggregate_spatial` have the `object` dtype, so that an
        integer stays an integer in JSON. Here they get the dtype of their
        cells: integers stay integers, booleans stay booleans. Masked cells
        are 0 under the mask. None for a cube without values.
        """
        if self.values is None:
            return None
        mask = numpy.ma.getmaskarray(self.values)
        data = self.values.data
        if data.dtype.kind in "biuf":
            return numpy.ma.MaskedArray(data, mask=mask)
        if data.dtype != object:
            return None
        cells = data[~mask].tolist()
        sample = numpy.asarray(cells) if cells else numpy.zeros(0, dtype="float64")
        if sample.dtype.kind not in "biuf":
            return None
        out = numpy.zeros(data.shape, dtype=sample.dtype)
        out[~mask] = sample
        return numpy.ma.MaskedArray(out, mask=mask)

    def __len__(self) -> int:
        """Return the number of geometries."""
        return len(self.geometries)

    @classmethod
    def from_geojson(cls, obj: Any, crs: CRS = WGS84_CRS) -> "VectorCube":
        """Make a cube with geometries only from a GeoJSON object.

        Args:
            obj: A GeoJSON FeatureCollection, Feature or Geometry.
            crs: The CRS of the coordinates. GeoJSON uses EPSG:4326.

        """
        features = _normalize_features(obj)
        return cls(
            geometries=[feature.get("geometry") for feature in features],
            crs=crs,
            properties=[dict(feature.get("properties") or {}) for feature in features],
        )

    def _geometries_in(self, crs: CRS) -> List[Optional[Dict[str, Any]]]:
        """Return the geometries in `crs`. They are not copied if the CRS is the same.

        Null and empty geometries stay as they are.
        """
        if self.crs == crs:
            return self.geometries
        return [
            geometry
            if is_empty_geometry(geometry)
            else transform_geom(self.crs, crs, geometry)
            for geometry in self.geometries
        ]

    def _nested_values(self, index: Tuple[int, ...], axis: int) -> Any:
        """Return the values of one geometry as dicts nested by dimension label."""
        if axis == len(self.dims):
            assert self.values is not None
            if numpy.ma.getmaskarray(self.values)[index]:
                return numpy.ma.masked
            return self.values.data[index]
        return {
            label: self._nested_values(index + (i,), axis + 1)
            for i, label in enumerate(self.labels[self.dims[axis]])
        }

    def iter_features(self, crs: CRS = WGS84_CRS) -> Iterator[Dict[str, Any]]:
        """Yield the cube as GeoJSON features.

        The values of each geometry go in the property `values`, as dicts
        nested by dimension label (for example `{date: {band: value}}`). For a
        cube with the `geometry` dimension only, the value goes in the
        property `value`. A masked cell is `numpy.ma.masked`.
        """
        geometries = self._geometries_in(crs)
        for i, geometry in enumerate(geometries):
            properties = dict(self.properties[i])
            if self.values is not None:
                key = "values" if len(self.dims) > 1 else "value"
                properties[key] = self._nested_values((i,), 1)
            yield {"type": "Feature", "geometry": geometry, "properties": properties}

    def to_feature_collection(self, crs: CRS = WGS84_CRS) -> Dict[str, Any]:
        """Return the cube as a GeoJSON FeatureCollection, in EPSG:4326 by default.

        RFC 7946 requires EPSG:4326 for GeoJSON. See `iter_features` for the
        properties.
        """
        return {"type": "FeatureCollection", "features": list(self.iter_features(crs))}

    def to_records(self, reserved: Iterable[str] = ()) -> VectorRecords:
        """Return the cube as a flat table, in the CRS of the cube.

        There is one row for each geometry and each label of the `t`
        dimension (one row for each geometry if there is no `t`). The columns
        are: the properties of the geometries, then `t`, then one column for
        each combination of labels of the other dimensions (for example
        `B03`, or `B03_value` with a target dimension). A cube with the
        `geometry` dimension only has a `value` column. The same layout is
        used by the CSV output.

        Args:
            reserved: Column names that the caller uses (for example
                `geometry`). A column with such a name gets a suffix.

        """
        used = set(reserved)
        property_names = list(
            dict.fromkeys(key for properties in self.properties for key in properties)
        )
        property_columns = {
            name: _unique_name(str(name), used) for name in property_names
        }

        # The temporal dimension, whatever its name, becomes the date column.
        temporal = self.dimension_of_type(TEMPORAL_TYPE)
        if self.values is None:
            values = numpy.ma.masked_all((len(self), 1, 0), dtype=object)
            dates: List[Any] = [None]
            value_names: List[str] = []
        else:
            other = [dim for dim in self.dims[1:] if dim != temporal]
            if temporal is not None:
                axis = self.dims.index(temporal)
                values = numpy.ma.MaskedArray(
                    numpy.moveaxis(self.values.data, axis, 1),
                    mask=numpy.moveaxis(numpy.ma.getmaskarray(self.values), axis, 1),
                )
                dates = list(self.labels[temporal])
            else:
                values = self.values[:, numpy.newaxis]
                dates = [None]
            # The size is explicit: `-1` fails when a dimension has no labels.
            width = int(numpy.prod([len(self.labels[dim]) for dim in other]))
            values = values.reshape((len(self), len(dates), width))
            combinations = itertools.product(*(self.labels[dim] for dim in other))
            value_names = (
                ["_".join(str(label) for label in combo) for combo in combinations]
                if other
                else ["value"]
            )
        t_column = _unique_name(temporal, used) if temporal is not None else None
        value_columns = [_unique_name(name, used) for name in value_names]

        columns: Dict[str, List[Any]] = {
            column: [] for column in property_columns.values()
        }
        if t_column:
            columns[t_column] = []
        for column in value_columns:
            columns[column] = []

        mask = numpy.ma.getmaskarray(values)
        geometries: List[Optional[Dict[str, Any]]] = []
        for g, geometry in enumerate(self.geometries):
            for d, label in enumerate(dates):
                geometries.append(geometry)
                for name, column in property_columns.items():
                    columns[column].append(_property_cell(self.properties[g].get(name)))
                if t_column:
                    columns[t_column].append(label)
                for v, column in enumerate(value_columns):
                    cell = None if mask[g, d, v] else values.data[g, d, v]
                    columns[column].append(_cell(cell))

        return VectorRecords(geometries=geometries, columns=columns, crs=self.crs)

    @property
    def __geo_interface__(self) -> Dict[str, Any]:
        """Return the cube as a GeoJSON FeatureCollection in EPSG:4326."""
        return self.to_feature_collection()
