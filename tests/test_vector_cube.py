"""Tests for the vector data cube (ADR 0014)."""

import json
from datetime import datetime
from typing import Any, Dict

import numpy as np
import pytest
from rasterio.crs import CRS
from rio_tiler.models import ImageData

from titiler.openeo.errors import ProcessParameterInvalid
from titiler.openeo.processes.implementations.core import process
from titiler.openeo.processes.implementations.data_model import RasterStack
from titiler.openeo.processes.implementations.formats import (
    data_kind,
    encode,
    encode_result,
)
from titiler.openeo.processes.implementations.spatial import (
    TargetDimensionExists,
    aggregate_spatial,
    mask_polygon,
)
from titiler.openeo.processes.implementations.vector_model import VectorCube

SQUARE = {
    "type": "Polygon",
    "coordinates": [[[0.0, 0.0], [2.0, 0.0], [2.0, 2.0], [0.0, 2.0], [0.0, 0.0]]],
}
D1, D2 = datetime(2023, 1, 5), datetime(2023, 2, 1)


def _stack(*values: float) -> RasterStack:
    """One single-band 4x4 image for each value, on the grid (0, 0, 4, 4)."""
    return RasterStack.from_images(
        {
            date: ImageData(
                np.ma.array(np.full((1, 4, 4), value, np.float32)),
                band_descriptions=["b1"],
                crs=CRS.from_epsg(4326),
                bounds=(0, 0, 4, 4),
            )
            for date, value in zip((D1, D2), values, strict=False)
        }
    )


def _mean(data, **kwargs):
    return np.ma.mean(data)


class TestVectorCubeModel:
    """The VectorCube dataclass."""

    def test_geometry_only_cube(self):
        """A cube with geometries only has no `value` property."""
        cube = VectorCube.from_geojson(
            {"type": "Feature", "geometry": SQUARE, "properties": {"name": "a"}}
        )
        assert len(cube) == 1
        assert cube.dims == ("geometry",)
        assert cube.values is None
        feature = cube.to_feature_collection()["features"][0]
        assert feature["geometry"] is SQUARE
        assert feature["properties"] == {"name": "a"}

    @pytest.mark.parametrize(
        "obj, count",
        [
            (SQUARE, 1),
            ({"type": "Feature", "geometry": SQUARE, "properties": None}, 1),
            (
                {
                    "type": "FeatureCollection",
                    "features": [
                        {"type": "Feature", "geometry": SQUARE, "properties": {}}
                    ]
                    * 3,
                },
                3,
            ),
        ],
    )
    def test_from_geojson(self, obj, count):
        """A Geometry, a Feature and a FeatureCollection are accepted."""
        cube = VectorCube.from_geojson(obj)
        assert len(cube) == count
        assert cube.properties == [{}] * count

    def test_from_geojson_rejects_invalid(self):
        """A dict that is not GeoJSON is rejected."""
        with pytest.raises(ValueError, match="Invalid GeoJSON"):
            VectorCube.from_geojson({"foo": 1})

    def test_single_dimension_values(self):
        """With the geometry dimension only, the value goes in `value`."""
        cube = VectorCube(
            geometries=[SQUARE, SQUARE],
            values=np.ma.array([1.5, 2.0], mask=[False, True]),
        )
        features = cube.to_feature_collection()["features"]
        assert features[0]["properties"] == {"value": 1.5}
        assert features[1]["properties"]["value"] is np.ma.masked

    def test_nested_values(self):
        """The values are nested by dimension label, in dimension order."""
        values = np.ma.masked_all((1, 2, 2), dtype=object)
        values[0, 0, 0], values[0, 0, 1], values[0, 1, 0] = 1, 2, 3
        cube = VectorCube(
            geometries=[SQUARE],
            values=values,
            dims=("geometry", "t", "bands"),
            labels={"t": [D1, D2], "bands": ["B03", "B04"]},
        )
        nested = cube.to_feature_collection()["features"][0]["properties"]["values"]
        assert nested[D1] == {"B03": 1, "B04": 2}
        assert nested[D2]["B03"] == 3
        assert nested[D2]["B04"] is np.ma.masked

    def test_reprojects_to_epsg_4326(self):
        """GeoJSON output is in EPSG:4326 (RFC 7946); the cube keeps its CRS."""
        point = {"type": "Point", "coordinates": [500000.0, 0.0]}
        cube = VectorCube(geometries=[point], crs=CRS.from_epsg(32631))
        lon, lat = cube.to_feature_collection()["features"][0]["geometry"][
            "coordinates"
        ]
        assert lon == pytest.approx(3.0)
        assert lat == pytest.approx(0.0, abs=1e-9)
        assert cube.geometries[0] is point
        assert cube.__geo_interface__ == cube.to_feature_collection()

    @pytest.mark.parametrize(
        "kwargs, message",
        [
            ({"properties": [{}, {}]}, "one properties dict"),
            ({"dims": ("t",)}, "first dimension"),
            ({"dims": ("geometry", "t")}, "No labels"),
            (
                {"dims": ("geometry", "t"), "labels": {"t": [D1]}},
                "needs values",
            ),
            ({"values": np.ma.array([1.0, 2.0])}, "shape"),
        ],
    )
    def test_invalid_cube(self, kwargs: Dict[str, Any], message: str):
        """Inconsistent parts are rejected when the cube is made."""
        with pytest.raises(ValueError, match=message):
            VectorCube(geometries=[SQUARE], **kwargs)


class TestAggregateSpatialCube:
    """aggregate_spatial returns a VectorCube."""

    def test_dimensions_and_labels(self):
        """The cube has the dimensions geometry and t, and the target dimension."""
        cube = aggregate_spatial(
            data=_stack(1.0, 2.0),
            geometries=SQUARE,
            reducer=_mean,
            target_dimension="stats",
        )
        assert isinstance(cube, VectorCube)
        assert cube.dims == ("geometry", "t", "stats")
        assert cube.labels == {
            "t": [D1, D2],
            "stats": ["value", "total_count", "valid_count"],
        }
        assert cube.values.shape == (1, 2, 3)
        assert cube.crs == CRS.from_epsg(4326)

    @pytest.mark.parametrize("name", ["t", "geometry"])
    def test_target_dimension_exists(self, name):
        """openEO TargetDimensionExists (400) for a name the cube already has."""
        with pytest.raises(TargetDimensionExists) as error:
            aggregate_spatial(
                data=_stack(1.0),
                geometries=SQUARE,
                reducer=_mean,
                target_dimension=name,
            )
        assert error.value.code == "TargetDimensionExists"
        assert error.value.status_code == 400

    def test_target_dimension_bands(self):
        """`bands` is a dimension only when the cube has more than one band."""
        two_bands = RasterStack.from_images(
            {
                D1: ImageData(
                    np.ma.array(np.ones((2, 4, 4), np.float32)),
                    band_descriptions=["B04", "B08"],
                    crs=CRS.from_epsg(4326),
                    bounds=(0, 0, 4, 4),
                )
            }
        )
        with pytest.raises(TargetDimensionExists, match="'bands'"):
            aggregate_spatial(
                data=two_bands,
                geometries=SQUARE,
                reducer=_mean,
                target_dimension="bands",
            )
        one_band = aggregate_spatial(
            data=_stack(1.0), geometries=SQUARE, reducer=_mean, target_dimension="bands"
        )
        assert one_band.dims == ("geometry", "t", "bands")

    @pytest.mark.parametrize(
        "geometry",
        [
            {"type": "Point", "coordinates": [9, 9]},
            {
                "type": "Polygon",
                "coordinates": [[[0, 0], [0.2, 0], [0.2, 0.2], [0, 0.2], [0, 0]]],
            },
            {"type": "Polygon", "coordinates": []},
            {
                "type": "GeometryCollection",
                "geometries": [
                    {
                        "type": "Polygon",
                        "coordinates": [
                            [[0, 0], [0.2, 0], [0.2, 0.2], [0, 0.2], [0, 0]]
                        ],
                    }
                ],
            },
            None,
        ],
        ids=["outside", "no-center", "empty", "collection-no-center", "null"],
    )
    def test_uncovered_geometry_keeps_its_index(self, geometry):
        """A missing result must not shift the next feature in JSON or CSV."""
        features = [
            {"type": "Feature", "geometry": geometry, "properties": {"id": 7}},
            {"type": "Feature", "geometry": SQUARE, "properties": {"id": 9}},
        ]
        cube = aggregate_spatial(
            data=_stack(1.0, 2.0),
            geometries={"type": "FeatureCollection", "features": features},
            reducer=_mean,
        )
        assert cube.geometries == [geometry, SQUARE]
        assert cube.properties == [{"id": 7}, {"id": 9}]
        for fmt in ("JSON", "GeoJSON"):
            result = json.loads(encode(cube, fmt).data)["features"]
            assert result[0]["properties"]["values"] == {
                D1.isoformat(): None,
                D2.isoformat(): None,
            }
            assert result[1]["properties"]["values"] == {
                D1.isoformat(): 1.0,
                D2.isoformat(): 2.0,
            }
        assert encode(cube, "CSV").data.decode().splitlines() == [
            "date,feature_index,value",
            f"{D1.isoformat()},0,",
            f"{D2.isoformat()},0,",
            f"{D1.isoformat()},1,1.0",
            f"{D2.isoformat()},1,2.0",
        ]

    def test_uncovered_geometry_keeps_bands_and_stats(self):
        """Even without a reducer result, all band and statistic labels remain."""
        img = ImageData(
            np.ma.ones((2, 4, 4)),
            band_descriptions=["B04", "B08"],
            crs=CRS.from_epsg(4326),
            bounds=(0, 0, 4, 4),
        )
        cube = aggregate_spatial(
            data=RasterStack.from_images({D1: img}),
            geometries=VectorCube(
                geometries=[{"type": "Point", "coordinates": [9, 9]}]
            ),
            reducer=lambda **kwargs: pytest.fail("No pixels to reduce"),
            target_dimension="stats",
        )
        assert cube.labels == {
            "t": [D1],
            "bands": ["B04", "B08"],
            "stats": ["value", "total_count", "valid_count"],
        }
        assert cube.values.shape == (1, 1, 2, 3)
        assert cube.values.mask.all()

    @pytest.mark.parametrize(
        "geometry",
        [
            {
                "type": "Polygon",
                "coordinates": [[[0.5, 0], [0.8, 0], [0.8, 1], [0.5, 1], [0.5, 0]]],
            },
            {
                "type": "Polygon",
                "coordinates": [[[0.2, 0], [0.5, 0], [0.5, 1], [0.2, 1], [0.2, 0]]],
            },
            {
                "type": "Polygon",
                "coordinates": [[[0, 0.5], [1, 0.5], [1, 0.8], [0, 0.8], [0, 0.5]]],
            },
            {
                "type": "Polygon",
                "coordinates": [[[0, 0.2], [1, 0.2], [1, 0.5], [0, 0.5], [0, 0.2]]],
            },
            {
                "type": "GeometryCollection",
                "geometries": [
                    {
                        "type": "Polygon",
                        "coordinates": [
                            [[0.5, 0], [0.8, 0], [0.8, 1], [0.5, 1], [0.5, 0]]
                        ],
                    }
                ],
            },
        ],
        ids=["left-edge", "right-edge", "bottom-edge", "top-edge", "collection-edge"],
    )
    def test_polygon_boundary_pixel_center_is_included(self, geometry):
        """A polygon whose boundary intersects a pixel center covers that pixel."""
        cube = aggregate_spatial(
            data=_stack(1.0, 2.0),
            geometries=geometry,
            reducer=_mean,
        )
        assert cube.values.tolist() == [[1.0, 2.0]]

    def test_geometry_collection_mixed_polygon_and_point(self):
        """A GeometryCollection applies polygon and point rules to each member."""
        tiny = {
            "type": "Polygon",
            "coordinates": [[[0, 0], [0.2, 0], [0.2, 0.2], [0, 0.2], [0, 0]]],
        }
        point = {"type": "Point", "coordinates": [0.9, 0.9]}
        collection = {"type": "GeometryCollection", "geometries": [tiny, point]}
        cube = aggregate_spatial(
            data=_stack(1.0, 2.0),
            geometries=collection,
            reducer=_mean,
        )
        assert cube.values.tolist() == [[1.0, 2.0]]

    def test_points_on_polygon_boundary_fallback(self):
        """Pure-NumPy boundary fallback matches pixel centers on polygon edges."""
        from titiler.openeo.processes.implementations.geometry_grid import (
            _points_on_polygon_boundary,
        )

        left_edge = {
            "type": "Polygon",
            "coordinates": [[[0.5, 0], [0.8, 0], [0.8, 1], [0.5, 1], [0.5, 0]]],
        }
        tiny = {
            "type": "Polygon",
            "coordinates": [[[0, 0], [0.2, 0], [0.2, 0.2], [0, 0.2], [0, 0]]],
        }
        xs = np.array([0.5, 1.5])
        ys = np.array([0.5, 0.5])
        assert _points_on_polygon_boundary(xs, ys, [left_edge]).tolist() == [
            True,
            False,
        ]
        assert _points_on_polygon_boundary(xs, ys, [tiny]).tolist() == [False, False]

    def test_integer_result_stays_integer_in_json(self):
        """Each result keeps its type: a count is written as 4, not 4.0."""
        cube = aggregate_spatial(
            data=_stack(1.0),
            geometries=SQUARE,
            reducer=lambda data, **kwargs: int(np.ma.count(data)),
        )
        document = json.loads(encode(cube, "JSON").data)
        assert document["features"][0]["properties"]["values"] == {
            "2023-01-05T00:00:00": 4
        }

    def test_vector_cube_as_geometries(self):
        """The geometries of a vector cube can be aggregated again (zonal statistics)."""
        first = aggregate_spatial(data=_stack(1.0), geometries=SQUARE, reducer=_mean)
        again = aggregate_spatial(data=_stack(3.0), geometries=first, reducer=_mean)
        assert again.values[0, 0] == 3.0
        assert again.geometries == first.geometries

    def test_vector_data_kind_and_default_encoding(self):
        """A VectorCube is vector data, and JSON is its default encoding."""
        cube = aggregate_spatial(data=_stack(1.0), geometries=SQUARE, reducer=_mean)
        assert data_kind(cube) == "vector"
        result = encode_result(cube)
        assert result.media_type == "application/json"
        assert json.loads(result.data)["type"] == "FeatureCollection"


class TestVectorCubeThroughDecorator:
    """The @process decorator and vector cube arguments."""

    def test_dict_geometry_parameter_gets_geojson(self):
        """mask_polygon(mask: Dict) gets the FeatureCollection of a vector cube."""
        cube = VectorCube.from_geojson(SQUARE)
        result = process(mask_polygon)(
            positional_parameters={"data": 0, "mask": 1},
            named_parameters={"data": _stack(10.0), "mask": cube},
        )
        img = next(iter(result.values()))
        assert not img.array.mask[0, 3, 0]  # inside the square
        assert img.array.mask[0, 0, 3]  # outside the square

    def test_any_parameter_keeps_the_cube(self):
        """A parameter typed Any gets the VectorCube as it is."""

        def takes_any(data: Any) -> Any:
            return data

        cube = VectorCube.from_geojson(SQUARE)
        assert process(takes_any)(data=cube) is cube

    def test_raster_parameter_rejects_the_cube(self):
        """A raster-only parameter gives a clear error for a vector cube."""

        def takes_raster(data: RasterStack) -> RasterStack:
            return data

        with pytest.raises(ProcessParameterInvalid, match="needs a raster data cube"):
            process(takes_raster)(data=VectorCube.from_geojson(SQUARE))
