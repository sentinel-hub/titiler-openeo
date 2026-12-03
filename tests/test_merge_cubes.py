"""Test merge_cubes process implementation."""

from datetime import datetime

import numpy as np
import pytest
from rio_tiler.models import ImageData

from titiler.openeo.processes.implementations.arrays import (
    OverlapResolverMissing,
    _merge_images_bands,
    add_dimension,
    merge_cubes,
)
from titiler.openeo.processes.implementations.data_model import RasterStack

# --- Helpers ---


def _make_image(
    bands: int = 2,
    height: int = 10,
    width: int = 10,
    fill: float = 1.0,
    band_names: list | None = None,
    crs: str = "EPSG:4326",
    bounds: tuple = (-180, -90, 180, 90),
) -> ImageData:
    """Create a test ImageData."""
    array = np.ma.ones((bands, height, width)) * fill
    return ImageData(
        array,
        crs=crs,
        bounds=bounds,
        band_descriptions=band_names or [],
    )


def _make_stack(
    dates: list[datetime],
    bands: int = 2,
    height: int = 10,
    width: int = 10,
    fill: float = 1.0,
    band_names: list | None = None,
) -> RasterStack:
    """Create a test RasterStack."""
    images = {}
    for i, dt in enumerate(dates):
        images[dt] = _make_image(
            bands=bands,
            height=height,
            width=width,
            fill=fill + i,
            band_names=band_names,
        )
    return RasterStack.from_images(images)


# --- Overlap resolvers ---


def add_resolver(x, y, context=None):
    """Overlap resolver that adds values."""
    return x + y


def multiply_resolver(x, y, context=None):
    """Overlap resolver that multiplies values."""
    return x * y


def pick_x_resolver(x, y, context=None):
    """Overlap resolver that returns x (cube1)."""
    return x


def pick_y_resolver(x, y, context=None):
    """Overlap resolver that returns y (cube2)."""
    return y


def context_resolver(x, y, context=None):
    """Overlap resolver that uses context."""
    factor = context.get("factor", 1.0) if context else 1.0
    return (x + y) * factor


# =============================================================================
# Test _merge_images_bands
# =============================================================================


class TestMergeImagesBands:
    def test_disjoint_bands(self):
        """Bands are disjoint → concatenate without resolver."""
        img1 = _make_image(bands=2, fill=1.0, band_names=["B1", "B2"])
        img2 = _make_image(bands=2, fill=2.0, band_names=["B3", "B4"])

        result = _merge_images_bands(img1, img2, overlap_resolver=None)

        assert result.count == 4
        assert result.band_descriptions == ["B1", "B2", "B3", "B4"]
        np.testing.assert_array_equal(result.array[0], 1.0)  # B1 from cube1
        np.testing.assert_array_equal(result.array[1], 1.0)  # B2 from cube1
        np.testing.assert_array_equal(result.array[2], 2.0)  # B3 from cube2
        np.testing.assert_array_equal(result.array[3], 2.0)  # B4 from cube2

    def test_overlapping_bands_with_resolver(self):
        """Overlapping bands resolved with add_resolver."""
        img1 = _make_image(bands=2, fill=1.0, band_names=["B1", "B2"])
        img2 = _make_image(bands=2, fill=3.0, band_names=["B2", "B3"])

        result = _merge_images_bands(img1, img2, overlap_resolver=add_resolver)

        assert result.count == 3
        assert result.band_descriptions == ["B1", "B2", "B3"]
        np.testing.assert_array_equal(result.array[0], 1.0)  # B1 from cube1
        np.testing.assert_array_equal(result.array[1], 4.0)  # B2: 1+3
        np.testing.assert_array_equal(result.array[2], 3.0)  # B3 from cube2

    def test_overlapping_bands_missing_resolver(self):
        """Overlapping bands without resolver → OverlapResolverMissing."""
        img1 = _make_image(bands=2, fill=1.0, band_names=["B1", "B2"])
        img2 = _make_image(bands=2, fill=3.0, band_names=["B2", "B3"])

        with pytest.raises(OverlapResolverMissing):
            _merge_images_bands(img1, img2, overlap_resolver=None)

    def test_no_band_names_requires_resolver(self):
        """Both images without band names → all data overlaps → needs resolver."""
        img1 = _make_image(bands=2, fill=1.0, band_names=[])
        img2 = _make_image(bands=2, fill=2.0, band_names=[])

        with pytest.raises(OverlapResolverMissing):
            _merge_images_bands(img1, img2, overlap_resolver=None)

    def test_no_band_names_with_resolver(self):
        """Both images without band names → resolver applied."""
        img1 = _make_image(bands=2, fill=1.0)
        img2 = _make_image(bands=2, fill=2.0)

        result = _merge_images_bands(img1, img2, overlap_resolver=add_resolver)

        assert result.count == 2
        np.testing.assert_array_equal(result.array[0], 3.0)  # 1+2

    def test_fully_overlapping_bands(self):
        """All bands overlap → resolver for all."""
        img1 = _make_image(bands=2, fill=10.0, band_names=["B1", "B2"])
        img2 = _make_image(bands=2, fill=5.0, band_names=["B1", "B2"])

        result = _merge_images_bands(img1, img2, overlap_resolver=multiply_resolver)

        assert result.count == 2
        assert result.band_descriptions == ["B1", "B2"]
        np.testing.assert_array_equal(result.array[0], 50.0)  # 10*5
        np.testing.assert_array_equal(result.array[1], 50.0)  # 10*5

    def test_context_passed_to_resolver(self):
        """Context is forwarded to the overlap resolver."""
        img1 = _make_image(bands=1, fill=1.0, band_names=["B1"])
        img2 = _make_image(bands=1, fill=2.0, band_names=["B1"])

        result = _merge_images_bands(
            img1, img2, overlap_resolver=context_resolver, context={"factor": 10.0}
        )

        # (1+2)*10 = 30
        np.testing.assert_array_equal(result.array[0], 30.0)


# =============================================================================
# Test merge_cubes
# =============================================================================


class TestMergeCubes:
    """Test the merge_cubes process."""

    def test_disjoint_timestamps(self):
        """Two cubes with no temporal overlap → simple merge."""
        dates1 = [datetime(2021, 1, 1), datetime(2021, 1, 2)]
        dates2 = [datetime(2021, 1, 3), datetime(2021, 1, 4)]

        cube1 = _make_stack(dates1, fill=1.0, band_names=["B1"])
        cube2 = _make_stack(dates2, fill=5.0, band_names=["B1"])

        result = merge_cubes(cube1=cube1, cube2=cube2)

        assert isinstance(result, RasterStack)
        assert len(result) == 4
        # Keys should be sorted
        result_keys = list(result.keys())
        assert result_keys == sorted(dates1 + dates2)

    def test_mixed_timezone_awareness_keys(self):
        """Cubes with tz-aware vs naive datetime keys merge without crashing.

        Regression: raw load_collection keeps tz-aware STAC datetimes while
        aggregate_temporal/filter_temporal normalize to naive UTC. Merging the
        two raised "can't compare offset-naive and offset-aware datetimes" and
        also failed to match the same instant across cubes. Keys are normalized
        to naive UTC for union/sort/membership and in the output.
        """
        from datetime import timezone

        # cube1: tz-aware keys; cube2: naive keys, one of which is the SAME instant.
        cube1 = RasterStack.from_images(
            {
                datetime(2021, 6, 1, tzinfo=timezone.utc): _make_image(
                    bands=1, fill=10.0, band_names=["B1"]
                ),
                datetime(2022, 6, 1, tzinfo=timezone.utc): _make_image(
                    bands=1, fill=20.0, band_names=["B1"]
                ),
            }
        )
        cube2 = RasterStack.from_images(
            {
                datetime(2022, 6, 1): _make_image(
                    bands=1, fill=5.0, band_names=["B1"]
                ),  # same instant as cube1's tz-aware 2022-06-01
                datetime(2023, 6, 1): _make_image(
                    bands=1, fill=30.0, band_names=["B1"]
                ),
            }
        )

        result = merge_cubes(cube1=cube1, cube2=cube2, overlap_resolver=add_resolver)

        # Output keys are naive UTC and sorted; the shared instant merged once.
        assert list(result.keys()) == [
            datetime(2021, 6, 1),
            datetime(2022, 6, 1),
            datetime(2023, 6, 1),
        ]
        np.testing.assert_array_equal(result[datetime(2021, 6, 1)].array[0], 10.0)
        np.testing.assert_array_equal(
            result[datetime(2022, 6, 1)].array[0], 25.0
        )  # 20 + 5
        np.testing.assert_array_equal(result[datetime(2023, 6, 1)].array[0], 30.0)

    def test_disjoint_bands_same_timestamps(self):
        """Same timestamps, disjoint bands → concatenate bands."""
        dates = [datetime(2021, 1, 1), datetime(2021, 1, 2)]

        cube1 = _make_stack(dates, bands=2, fill=1.0, band_names=["B1", "B2"])
        cube2 = _make_stack(dates, bands=2, fill=5.0, band_names=["B3", "B4"])

        result = merge_cubes(cube1=cube1, cube2=cube2)

        assert len(result) == 2
        for key in dates:
            img = result[key]
            assert img.count == 4
            assert img.band_descriptions == ["B1", "B2", "B3", "B4"]

    def test_overlapping_bands_with_resolver(self):
        """Same timestamps, overlapping bands → resolver applied."""
        dt = datetime(2021, 1, 1)

        cube1 = RasterStack.from_images(
            {dt: _make_image(bands=2, fill=2.0, band_names=["B1", "B2"])}
        )
        cube2 = RasterStack.from_images(
            {dt: _make_image(bands=2, fill=3.0, band_names=["B2", "B3"])}
        )

        result = merge_cubes(cube1=cube1, cube2=cube2, overlap_resolver=add_resolver)

        assert len(result) == 1
        img = result[dt]
        assert img.count == 3
        assert img.band_descriptions == ["B1", "B2", "B3"]
        np.testing.assert_array_equal(img.array[0], 2.0)  # B1
        np.testing.assert_array_equal(img.array[1], 5.0)  # B2: 2+3
        np.testing.assert_array_equal(img.array[2], 3.0)  # B3

    def test_overlapping_bands_missing_resolver_raises(self):
        """Same timestamps, overlapping bands, no resolver → error."""
        dt = datetime(2021, 1, 1)

        cube1 = RasterStack.from_images(
            {dt: _make_image(bands=2, fill=1.0, band_names=["B1", "B2"])}
        )
        cube2 = RasterStack.from_images(
            {dt: _make_image(bands=2, fill=2.0, band_names=["B2", "B3"])}
        )

        with pytest.raises(OverlapResolverMissing):
            merge_cubes(cube1=cube1, cube2=cube2)

    def test_partial_temporal_overlap(self):
        """Some timestamps overlap, some don't."""
        dt_shared = datetime(2021, 1, 2)
        dates1 = [datetime(2021, 1, 1), dt_shared]
        dates2 = [dt_shared, datetime(2021, 1, 3)]

        cube1 = _make_stack(dates1, bands=1, fill=1.0, band_names=["B1"])
        cube2 = _make_stack(dates2, bands=1, fill=10.0, band_names=["B2"])

        result = merge_cubes(cube1=cube1, cube2=cube2)

        assert len(result) == 3
        # Non-overlapping: keep as-is
        assert result[datetime(2021, 1, 1)].count == 1
        assert result[datetime(2021, 1, 3)].count == 1
        # Overlapping timestamp with disjoint bands: concatenated
        merged_img = result[dt_shared]
        assert merged_img.count == 2
        assert merged_img.band_descriptions == ["B1", "B2"]

    def test_different_spatial_dimensions(self):
        """cube2 has different spatial dims → resized to match cube1."""
        dt = datetime(2021, 1, 1)

        cube1 = RasterStack.from_images(
            {dt: _make_image(bands=1, height=10, width=10, fill=1.0, band_names=["B1"])}
        )
        cube2 = RasterStack.from_images(
            {dt: _make_image(bands=1, height=20, width=20, fill=2.0, band_names=["B2"])}
        )

        result = merge_cubes(cube1=cube1, cube2=cube2)

        img = result[dt]
        assert img.height == 10
        assert img.width == 10
        assert img.count == 2

    def test_multi_sensor_fusion(self):
        """Simulate Sentinel-1 + Sentinel-2 fusion with different bands."""
        s1_dates = [datetime(2021, 1, 1), datetime(2021, 1, 3)]
        s2_dates = [datetime(2021, 1, 2), datetime(2021, 1, 3)]

        # Sentinel-1: VV, VH bands
        s1_cube = _make_stack(s1_dates, bands=2, fill=0.5, band_names=["VV", "VH"])
        # Sentinel-2: B04, B08 bands
        s2_cube = _make_stack(s2_dates, bands=2, fill=0.3, band_names=["B04", "B08"])

        result = merge_cubes(cube1=s1_cube, cube2=s2_cube)

        assert len(result) == 3

        # Jan 1: only S1
        img_jan1 = result[datetime(2021, 1, 1)]
        assert img_jan1.band_descriptions == ["VV", "VH"]

        # Jan 2: only S2
        img_jan2 = result[datetime(2021, 1, 2)]
        assert img_jan2.band_descriptions == ["B04", "B08"]

        # Jan 3: merged (disjoint bands)
        img_jan3 = result[datetime(2021, 1, 3)]
        assert img_jan3.count == 4
        assert img_jan3.band_descriptions == ["VV", "VH", "B04", "B08"]

    def test_context_passed_through(self):
        """Context is forwarded to overlap resolver."""
        dt = datetime(2021, 1, 1)

        cube1 = RasterStack.from_images(
            {dt: _make_image(bands=1, fill=1.0, band_names=["B1"])}
        )
        cube2 = RasterStack.from_images(
            {dt: _make_image(bands=1, fill=2.0, band_names=["B1"])}
        )

        result = merge_cubes(
            cube1=cube1,
            cube2=cube2,
            overlap_resolver=context_resolver,
            context={"factor": 5.0},
        )

        img = result[dt]
        # (1+2)*5 = 15
        np.testing.assert_array_equal(img.array[0], 15.0)

    def test_temporal_ordering_preserved(self):
        """Result timestamps are sorted even if inputs are unordered."""
        dt1 = datetime(2021, 3, 1)
        dt2 = datetime(2021, 1, 1)
        dt3 = datetime(2021, 2, 1)

        cube1 = RasterStack.from_images({dt1: _make_image(fill=1.0, band_names=["B1"])})
        cube2 = RasterStack.from_images(
            {
                dt2: _make_image(fill=2.0, band_names=["B2"]),
                dt3: _make_image(fill=3.0, band_names=["B3"]),
            }
        )

        result = merge_cubes(cube1=cube1, cube2=cube2)
        result_keys = list(result.keys())
        assert result_keys == [dt2, dt3, dt1]  # sorted

    def test_pick_x_resolver(self):
        """Overlap resolver that picks cube1 values."""
        dt = datetime(2021, 1, 1)

        cube1 = RasterStack.from_images(
            {dt: _make_image(bands=1, fill=100.0, band_names=["B1"])}
        )
        cube2 = RasterStack.from_images(
            {dt: _make_image(bands=1, fill=999.0, band_names=["B1"])}
        )

        result = merge_cubes(cube1=cube1, cube2=cube2, overlap_resolver=pick_x_resolver)

        np.testing.assert_array_equal(result[dt].array[0], 100.0)

    def test_pick_y_resolver(self):
        """Overlap resolver that picks cube2 values."""
        dt = datetime(2021, 1, 1)

        cube1 = RasterStack.from_images(
            {dt: _make_image(bands=1, fill=100.0, band_names=["B1"])}
        )
        cube2 = RasterStack.from_images(
            {dt: _make_image(bands=1, fill=999.0, band_names=["B1"])}
        )

        result = merge_cubes(cube1=cube1, cube2=cube2, overlap_resolver=pick_y_resolver)

        np.testing.assert_array_equal(result[dt].array[0], 999.0)

    def test_masked_data_preserved(self):
        """Masked (nodata) values are preserved through merge."""
        dt = datetime(2021, 1, 1)

        data1 = np.ma.ones((1, 10, 10))
        data1[0, 0:5, :] = np.ma.masked
        img1 = ImageData(
            data1,
            crs="EPSG:4326",
            bounds=(-180, -90, 180, 90),
            band_descriptions=["B1"],
        )

        data2 = np.ma.ones((1, 10, 10)) * 2.0
        img2 = ImageData(
            data2,
            crs="EPSG:4326",
            bounds=(-180, -90, 180, 90),
            band_descriptions=["B2"],
        )

        cube1 = RasterStack.from_images({dt: img1})
        cube2 = RasterStack.from_images({dt: img2})

        result = merge_cubes(cube1=cube1, cube2=cube2)

        merged = result[dt]
        assert merged.count == 2
        # B1 mask should be preserved
        assert np.ma.is_masked(merged.array[0])
        assert merged.array[0, 0, 0] is np.ma.masked
        # B2 should not be masked
        assert (
            not np.any(merged.array[1].mask)
            if isinstance(merged.array[1].mask, np.ndarray)
            else True
        )

    def test_single_timestamp_merge_bands(self):
        """Spec example 1: same x,y,t, different bands - no resolver needed."""
        dt = datetime(2021, 6, 15)

        cube1 = RasterStack.from_images(
            {dt: _make_image(bands=2, fill=1.0, band_names=["B1", "B2"])}
        )
        cube2 = RasterStack.from_images(
            {dt: _make_image(bands=2, fill=2.0, band_names=["B3", "B4"])}
        )

        result = merge_cubes(cube1=cube1, cube2=cube2)

        img = result[dt]
        assert img.count == 4
        assert img.band_descriptions == ["B1", "B2", "B3", "B4"]

    def test_add_dimension_then_merge_spec_example_3a(self):
        """Spec example 3a: same x,y,t – use add_dimension to distinguish cubes.

        The spec says: keep overlapping values separately by adding a new dimension
        with distinct labels (e.g. 'scene1' vs 'scene2') before merging. The merge
        then sees disjoint band labels and needs no resolver.

        This is also the pattern used when merging per-sensor composites (e.g.
        reduce S1 temporal → add_dimension('spectral', 'vh_t1') and similarly for
        a second period, then merge_cubes without a resolver).
        """
        dt = datetime(2021, 6, 15)

        # Two cubes share the same temporal label and have unlabeled single bands
        raw1 = RasterStack.from_images({dt: _make_image(bands=1, fill=1.0)})
        raw2 = RasterStack.from_images({dt: _make_image(bands=1, fill=2.0)})

        # add_dimension must label the band so merge_cubes can see they're disjoint
        cube1 = add_dimension(data=raw1, name="spectral", label="scene1", type="bands")
        cube2 = add_dimension(data=raw2, name="spectral", label="scene2", type="bands")

        assert cube1.first.band_descriptions == ["scene1"]
        assert cube2.first.band_descriptions == ["scene2"]

        result = merge_cubes(cube1=cube1, cube2=cube2)

        assert len(result) == 1
        img = result[dt]
        assert img.count == 2
        assert img.band_descriptions == ["scene1", "scene2"]
        np.testing.assert_array_equal(img.array[0], 1.0)
        np.testing.assert_array_equal(img.array[1], 2.0)

    def test_add_dimension_no_resolver_without_labeling_raises(self):
        """Spec example 3b: same x,y,t, no band labels, no resolver → error.

        Without add_dimension (i.e. no distinct band labels), merge_cubes cannot
        distinguish the two cubes and must raise OverlapResolverMissing.
        """
        dt = datetime(2021, 6, 15)

        # Both cubes have unlabeled bands and the same temporal key
        cube1 = RasterStack.from_images({dt: _make_image(bands=1, fill=1.0)})
        cube2 = RasterStack.from_images({dt: _make_image(bands=1, fill=2.0)})

        with pytest.raises(OverlapResolverMissing):
            merge_cubes(cube1=cube1, cube2=cube2)

    def test_via_process_graph(self):
        """merge_cubes works end-to-end through the openEO process graph executor."""
        from openeo_pg_parser_networkx.graph import OpenEOProcessGraph

        from titiler.openeo.processes import process_registry

        dt1 = datetime(2021, 1, 1)
        dt2 = datetime(2021, 1, 2)
        cube1 = RasterStack.from_images(
            {dt1: _make_image(bands=1, fill=1.0, band_names=["B1"])}
        )
        cube2 = RasterStack.from_images(
            {dt2: _make_image(bands=1, fill=2.0, band_names=["B1"])}
        )
        pg = {
            "process_graph": {
                "m": {
                    "process_id": "merge_cubes",
                    "arguments": {
                        "cube1": {"from_parameter": "cube1"},
                        "cube2": {"from_parameter": "cube2"},
                    },
                    "result": True,
                }
            }
        }
        fn = OpenEOProcessGraph(pg_data=pg).to_callable(
            process_registry=process_registry
        )
        result = fn(named_parameters={"cube1": cube1, "cube2": cube2})
        assert len(result) == 2
        assert sorted(result.keys()) == [dt1, dt2]


# =============================================================================
# Test merge_cubes with a cube that has no temporal dimension (#436)
# =============================================================================


class TestMergeCubesTemporalBroadcast:
    """A temporally-reduced cube is merged with each time step of the other cube."""

    DATES = [datetime(2023, 1, 5), datetime(2023, 1, 10), datetime(2023, 1, 15)]

    @staticmethod
    def _static(bands=1, fill=100.0, band_names=None, height=10, width=10):
        from titiler.openeo.processes.implementations.reduce import (
            REDUCED_TEMPORAL_SENTINEL,
        )

        return RasterStack.from_images(
            {
                REDUCED_TEMPORAL_SENTINEL: _make_image(
                    bands=bands,
                    fill=fill,
                    band_names=band_names,
                    height=height,
                    width=width,
                )
            }
        )

    def test_static_bands_added_to_each_time_step(self):
        """(x, y, t, bands) + (x, y, bands) with new labels: no resolver needed."""
        s2 = _make_stack(self.DATES, bands=2, band_names=["B03", "SCL"])
        dem = self._static(band_names=["data"])

        result = merge_cubes(cube1=s2, cube2=dem)

        assert list(result.keys()) == self.DATES
        for i, dt in enumerate(self.DATES):
            img = result[dt]
            assert img.band_descriptions == ["B03", "SCL", "data"]
            np.testing.assert_array_equal(img.array[0], 1.0 + i)
            np.testing.assert_array_equal(img.array[2], 100.0)

    def test_static_cube_first_keeps_cube1_band_order(self):
        """The reduced cube can also be cube1; its bands come first."""
        s2 = _make_stack(self.DATES, bands=1, band_names=["B03"])
        dem = self._static(band_names=["data"])

        result = merge_cubes(cube1=dem, cube2=s2)

        assert list(result.keys()) == self.DATES
        assert result[self.DATES[1]].band_descriptions == ["data", "B03"]

    def test_static_cube_resized_to_cube1_grid(self):
        """The reduced cube is resampled to the grid of cube1."""
        s2 = _make_stack(self.DATES, bands=1, band_names=["B03"])
        dem = self._static(band_names=["data"], height=5, width=5)

        result = merge_cubes(cube1=s2, cube2=dem)

        assert result[self.DATES[0]].array.shape == (2, 10, 10)

    def test_overlapping_band_needs_resolver(self):
        """A band label in both cubes still needs an overlap resolver."""
        s2 = _make_stack(self.DATES, bands=1, band_names=["B03"])
        static = self._static(band_names=["B03"])

        with pytest.raises(OverlapResolverMissing):
            merge_cubes(cube1=s2, cube2=static)

    def test_spec_example_4_without_band_dimension(self):
        """Spec example 4: (x, y, t) * (x, y), resolver applied at each time step."""
        s2 = _make_stack(self.DATES, bands=1)
        dem = self._static(fill=2.0)

        result = merge_cubes(cube1=s2, cube2=dem, overlap_resolver=multiply_resolver)

        assert list(result.keys()) == self.DATES
        for i, dt in enumerate(self.DATES):
            assert result[dt].count == 1
            np.testing.assert_array_equal(result[dt].array, (1.0 + i) * 2.0)

    def test_cube_without_bands_applies_to_each_band(self):
        """A cube without band labels is merged with each band of the other cube."""
        s2 = _make_stack(self.DATES, bands=2, band_names=["B03", "B04"])
        dem = self._static(fill=2.0)

        result = merge_cubes(cube1=s2, cube2=dem, overlap_resolver=multiply_resolver)

        img = result[self.DATES[0]]
        assert img.band_descriptions == ["B03", "B04"]
        np.testing.assert_array_equal(img.array, 2.0)

    def test_cube_without_bands_resolver_returns_list(self):
        """A resolver result that is not an array is converted to one."""
        s2 = _make_stack(self.DATES, bands=2, band_names=["B03", "B04"])
        dem = self._static(fill=2.0)

        def list_resolver(x, y, context=None):
            return (x * y).tolist()

        result = merge_cubes(cube1=s2, cube2=dem, overlap_resolver=list_resolver)

        img = result[self.DATES[0]]
        assert img.band_descriptions == ["B03", "B04"]
        np.testing.assert_array_equal(img.array, 2.0)

    def test_cube_without_bands_requires_resolver(self):
        """A cube without band labels overlaps every band, so a resolver is needed."""
        s2 = _make_stack(self.DATES, bands=2, band_names=["B03", "B04"])
        dem = self._static(fill=2.0)

        with pytest.raises(OverlapResolverMissing):
            merge_cubes(cube1=s2, cube2=dem)

    def test_two_reduced_cubes_still_merge_on_one_slice(self):
        """Two reduced cubes keep the single reduced slice."""
        a = self._static(band_names=["a"])
        b = self._static(band_names=["b"])

        result = merge_cubes(cube1=a, cube2=b)

        assert len(result) == 1
        assert result.first.band_descriptions == ["a", "b"]


def test_graph_resolver_gets_x_and_y_as_parameters():
    """A callback resolver reads x and y with from_parameter (not only `add`).

    Before, x and y were keyword arguments of the callback process, so
    max(array_create([x, y])) failed with a TypeError.
    """
    from datetime import datetime

    import numpy as np
    from openeo_pg_parser_networkx import OpenEOProcessGraph
    from rasterio.crs import CRS
    from rio_tiler.models import ImageData

    from titiler.openeo.processes import process_registry
    from titiler.openeo.processes.implementations.data_model import RasterStack

    date = datetime(2023, 1, 5)

    def stack(value):
        image = ImageData(
            np.ma.ones((1, 2, 2)) * value,
            crs=CRS.from_epsg(4326),
            bounds=(0, 0, 2, 2),
            band_descriptions=["B04"],
        )
        return RasterStack.from_images({date: image})

    resolver = {
        "process_graph": {
            "both": {
                "process_id": "array_create",
                "arguments": {
                    "data": [{"from_parameter": "x"}, {"from_parameter": "y"}]
                },
            },
            "max": {
                "process_id": "max",
                "arguments": {"data": {"from_node": "both"}},
                "result": True,
            },
        }
    }
    graph = {
        "merge": {
            "process_id": "merge_cubes",
            "arguments": {
                "cube1": {"from_parameter": "a"},
                "cube2": {"from_parameter": "b"},
                "overlap_resolver": resolver,
            },
            "result": True,
        }
    }
    run = OpenEOProcessGraph(pg_data={"process_graph": graph}).to_callable(
        process_registry=process_registry
    )
    result = run(named_parameters={"a": stack(1.0), "b": stack(5.0)})
    assert result[date].array.tolist() == [[[5.0, 5.0], [5.0, 5.0]]]


def test_graph_resolver_reads_an_enclosing_parameter():
    """Raster merge: the resolver graph reads a parameter of the enclosing graph."""
    from datetime import datetime

    import numpy as np
    from openeo_pg_parser_networkx import OpenEOProcessGraph
    from rasterio.crs import CRS
    from rio_tiler.models import ImageData

    from titiler.openeo.processes import process_registry
    from titiler.openeo.processes.implementations.data_model import RasterStack

    date = datetime(2023, 1, 5)
    stack = RasterStack.from_images(
        {
            date: ImageData(
                np.ma.ones((1, 2, 2)),
                crs=CRS.from_epsg(4326),
                bounds=(0, 0, 2, 2),
                band_descriptions=["B04"],
            )
        }
    )
    graph = {
        "merge": {
            "process_id": "merge_cubes",
            "arguments": {
                "cube1": {"from_parameter": "a"},
                "cube2": {"from_parameter": "a"},
                "overlap_resolver": {
                    "process_graph": {
                        "add": {
                            "process_id": "add",
                            "arguments": {
                                "x": {"from_parameter": "x"},
                                "y": {"from_parameter": "offset"},
                            },
                            "result": True,
                        }
                    }
                },
            },
            "result": True,
        }
    }
    run = OpenEOProcessGraph(pg_data={"process_graph": graph}).to_callable(
        process_registry=process_registry
    )
    result = run(named_parameters={"a": stack, "offset": 100.0})
    assert result[date].array.tolist() == [[[101.0, 101.0], [101.0, 101.0]]]
