"""titiler.openeo.processes."""

from datetime import datetime, timezone
from typing import Dict, Optional, Union

import numpy
import pystac
from pystac.extensions.projection import ProjectionExtension
from rio_tiler.constants import WGS84_CRS
from rio_tiler.io import COGReader
from rio_tiler.tasks import create_tasks

from ...reader import _check_pixel_limit, _reader
from ...settings import SigningSettings
from ...signing import get_signer
from ...urlguard import check_url, open_caller_raster, stamp_caller_supplied
from .data_model import RasterStack
from .formats import SaveResultData, encode, get_input_format
from .vector_io import check_url as check_vector_url
from .vector_model import VectorCube

__all__ = ["save_result", "SaveResultData", "load_url"]


def _unsigned(href: str) -> str:
    return href


def load_url(
    url: str, format: Optional[str] = None, options: Optional[Dict] = None
) -> Union[RasterStack, VectorCube]:
    """Load data from a URL.

    Args:
        url: The URL to read from (must be a valid HTTP/HTTPS URL)
        format: Input format, see `formats.INPUT_FORMATS`. A vector format
            (GeoJSON, GeoParquet, GPKG, FlatGeobuf, ESRI Shapefile) gives a
            vector data cube. Any other name gives a raster data cube, read
            with rio-tiler (GDAL).
        options: The options of the format, see `/file_formats`.

    Returns:
        A raster data cube, or a vector data cube for a vector format.

    Raises:
        ProcessParameterInvalid: If the URL is not an http(s) URL to a public
            host (`urlguard.check_url`) or redirects to one that is not; for a
            raster, if it is not a GeoTIFF (`urlguard.open_caller_raster`);
            for a vector format, if the files are larger than
            `max_vector_download_bytes` in all.
        OutputLimitExceeded: If the COG's width times height is above the
            pixel limit
        FormatUnsuitable: If the file can't be read in the vector format, or
            if the vector format is not installed.
    """
    # Unlike every other read path, this one has no catalogue behind it:
    # `load_url` is a plain process implementation running inside an
    # already-evaluating graph, so there is no ingest step to stamp its item and
    # no `LoadCollection` holding the deployment's choice. It reads that choice
    # straight from settings instead (docs/adr/0005-asset-href-signing.md S2.6).
    # The signer still returns any href it has nothing to add to untouched, so a
    # user-supplied URL cannot widen what gets signed.
    signer_key = SigningSettings().asset_signer or None

    fmt = get_input_format(format) if format else None
    if fmt is not None and fmt.reader is not None:
        check_vector_url(url)  # The vector formats' message for another scheme.
        check_url(url)
        # The reader signs each file it fetches: a `.shp` has files next to it.
        signer = get_signer(signer_key)
        return fmt.reader(url, signer or _unsigned, dict(options or {}))

    check_url(url)

    # Get metadata from COG to build the item and set dimensions and CRS. This
    # open is outside any reader, so it signs the href itself.
    signer = get_signer(signer_key)
    href = signer(url) if signer else url
    with open_caller_raster(href) as dataset, COGReader(href, dataset=dataset) as cog:
        cog_width = cog.dataset.width
        cog_height = cog.dataset.height
        # Read whole, at its native size. Its bands count when it is read
        # (`OpenEOReader`).
        _check_pixel_limit(cog_width, cog_height, 1, 1)
        cog_crs = cog.dataset.crs
        cog_bounds = tuple(float(x) for x in cog.bounds)
        geographic_bounds = [float(x) for x in cog.get_geographic_bounds(WGS84_CRS)]
        cog_transform = list(cog.dataset.transform)[:6]

    # Build a valid STAC item for the COG, so `_reader` can parse it into the
    # `pystac.Item` that `SimpleSTACReader` needs. The `proj:*` fields let the
    # reader use the native grid; without them it takes the bbox as WGS84.
    west, south, east, north = geographic_bounds
    item = pystac.Item(
        id="cog",
        geometry={
            "type": "Polygon",
            "coordinates": [
                [
                    [west, south],
                    [east, south],
                    [east, north],
                    [west, north],
                    [west, south],
                ]
            ],
        },
        bbox=geographic_bounds,
        datetime=datetime.now(timezone.utc),
        properties={},
    )
    # No media type: any raster GDAL opens is accepted, not only COGs.
    item.add_asset("data", pystac.Asset(href=url))
    proj = ProjectionExtension.ext(item, add_if_missing=True)
    proj.shape = [cog_height, cog_width]
    proj.transform = cog_transform
    if cog_crs.to_epsg():
        proj.epsg = cog_crs.to_epsg()
    else:
        proj.wkt2 = cog_crs.to_wkt()

    # Stamped so the read path resolves the same credential as the open above,
    # and checks the href again when it opens it.
    item_dict = stamp_caller_supplied(item.to_dict(), signer_key)

    # Create the tasks, read on the native grid of the COG
    # threads=0: a lazy task, read when the stack is read (in the context of
    # the request, so it sees the cancel flag).
    tasks = create_tasks(
        _reader,
        [item_dict],
        0,
        cog_bounds,
        assets=["data"],
        bounds_crs=cog_crs,
        dst_crs=cog_crs,
        width=cog_width,
        height=cog_height,
    )

    # Return a RasterStack that will only execute the tasks when accessed
    return RasterStack(
        tasks=tasks,
        timestamp_fn=lambda _: datetime.now(),  # Use current time as timestamp
        allowed_exceptions=(),
        # New parameters for truly lazy behavior
        width=cog_width,
        height=cog_height,
        bounds=cog_bounds,
        dst_crs=cog_crs,
        band_names=["data"],
    )


def save_result(
    data: Union[numpy.ndarray, numpy.ma.MaskedArray, RasterStack, VectorCube, dict],
    format: str,
    options: Optional[Dict] = None,
) -> SaveResultData:
    """Save Result.

    Args:
        data: The result to save: a raster (RasterStack, numpy array), a vector
            data cube (VectorCube, or a GeoJSON FeatureCollection) or other
            data. A VectorCube keeps its CRS in the GIS formats.
        format: Output format name or alias, case-insensitive. See
            `formats.OUTPUT_FORMATS`.
        options: Additional rendering options

    Returns:
        SaveResultData: the encoded bytes and their media type.

    Raises:
        FormatUnsuitable: If the format is unknown or can't store the data.
    """
    return encode(data, format, options)
