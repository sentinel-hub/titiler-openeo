"""Vector readers for `load_url` (ADR 0014 §2.5).

Each reader takes the URL of the user, the signer of the deployment (it
returns a URL it has nothing to add to unchanged) and the format options, and
returns a `VectorCube`. The geometries keep the CRS of the file, and the
attributes of the file become the properties of each geometry.

Every file is fetched whole, with `urlguard.CheckedFetcher` (each request and
redirect hop checked, no proxy, `caller_deadline`), within
`max_vector_download_bytes` for all the files of one `load_url`. GDAL reads
the bytes from memory, and only a file that starts like the requested format:
GDAL picks its driver from the content, and would open the locations that a
VRT, for example, names.

The readers of the `vector` extra import pyogrio, shapely and arro3 inside the
function. This module is not star-imported into `implementations`: its
functions are not openEO processes.
"""

import io
import json
import math
import posixpath
import re
import warnings
import zipfile
import zlib
from typing import Any, Callable, Dict, List, Optional, Sequence
from urllib.parse import urlparse, urlsplit, urlunsplit

from rasterio.crs import CRS
from rasterio.errors import CRSError
from rio_tiler.constants import WGS84_CRS

from ...errors import (
    FormatUnsuitable,
    ProcessParameterInvalid,
    VectorFeatureLimitExceeded,
)
from ...settings import ProcessingSettings
from ...urlguard import CheckedFetcher, TooLarge
from .vector_model import VectorCube

_PROCESS = "load_url"
_PARQUET_MAGIC = b"PAR1"

#: The first bytes of the files of each OGR format (of the `.shp` of a
#: Shapefile). GDAL opens nothing else.
_MAGIC = {
    "GPKG": b"SQLite format 3\x00",
    "FlatGeobuf": b"fgb\x03",
    "ESRI Shapefile": b"\x00\x00\x27\x0a",
}
#: The parts of a Shapefile, the `.shp` first; the last two may be missing.
_SHAPEFILE_PARTS = (".shp", ".shx", ".dbf", ".prj", ".cpg")
_OPTIONAL_PARTS = (".prj", ".cpg")
#: The files each format reads from a zip archive, its main file first.
_ZIP_MEMBERS = {
    "GPKG": (".gpkg",),
    "FlatGeobuf": (".fgb",),
    "ESRI Shapefile": _SHAPEFILE_PARTS,
}

Signer = Callable[[str], str]


def check_url(url: str) -> None:
    """Accept HTTP and HTTPS URLs only, as the spec of `load_url` does.

    `urlguard.check_url` checks the host next; this check keeps the message of
    the vector formats for another scheme.
    """
    if urlparse(url).scheme.lower() not in ("http", "https"):
        raise ProcessParameterInvalid(
            "load_url reads vector files from HTTP and HTTPS URLs only."
        )


def _check_count(count: int) -> None:
    limit = ProcessingSettings().max_vector_features
    if count > limit:
        raise VectorFeatureLimitExceeded(_PROCESS, limit)


class _Downloads:
    """The files of one `load_url`, within one `max_vector_download_bytes`.

    A failed request raises ``error_cls`` (an OGR format gives
    `FormatUnsuitable`, as when GDAL could not open the file); a refused
    location, the deadline or the size limit give `ProcessParameterInvalid`.
    No message names a signed URL.
    """

    def __init__(self, url: str, sign: Signer, error_cls: type) -> None:
        self.url, self._sign, self._error_cls = url, sign, error_cls
        self.limit = self.left = ProcessingSettings().max_vector_download_bytes

    def get(self, url: str, optional: bool = False) -> bytes:
        """Return the bytes at ``url``; none if ``optional`` and it fails."""
        try:
            data = CheckedFetcher().fetch(self._sign(url), max_bytes=self.left)
        except TooLarge:
            raise self.too_large() from None
        except OSError as error:  # A failed request or an HTTP error status
            if optional:
                return b""
            raise self._error_cls(f"load_url can't download {url}: {error}") from None
        self.left -= len(data)
        return data

    def too_large(self) -> ProcessParameterInvalid:
        return ProcessParameterInvalid(
            f"The file at {self.url} is larger than {self.limit} bytes, the limit "
            "of this back-end for a vector file."
        )


def _download(url: str, sign: Signer) -> bytes:
    """Return the bytes at ``url``, up to `max_vector_download_bytes`."""
    return _Downloads(url, sign, ProcessParameterInvalid).get(url)


def _cell(value: Any) -> Any:
    """Return a property value. A float NaN (no data in OGR) becomes None."""
    if isinstance(value, float) and math.isnan(value):
        return None
    return value


def _rows(names: Sequence[str], columns: Sequence[List[Any]], count: int) -> List[Dict]:
    """Return one properties dict for each row of the columns."""
    return [
        {name: _cell(column[i]) for name, column in zip(names, columns)}
        for i in range(count)
    ]


def _geometries(wkb: Sequence[Optional[bytes]]) -> List[Optional[Dict[str, Any]]]:
    """Return WKB geometries as GeoJSON geometry dicts (None stays None)."""
    import shapely
    from shapely.geometry import mapping

    return [
        None if geometry is None else mapping(geometry)
        for geometry in shapely.from_wkb(list(wkb))
    ]


def read_geojson(url: str, sign: Signer, options: Dict) -> VectorCube:
    """Read a GeoJSON file (RFC 7946, so the coordinates are in EPSG:4326)."""
    data = _download(url, sign)
    try:
        cube = VectorCube.from_geojson(json.loads(data))
    except ValueError as error:  # json.JSONDecodeError is a ValueError
        raise FormatUnsuitable(
            f"load_url can't read {url} as GeoJSON: {error}"
        ) from None
    _check_count(len(cube))
    return cube


def _kind(data: bytes) -> Optional[str]:
    """The format that ``data`` starts like, to name it in an error."""
    for name, magic in _MAGIC.items():
        if data.startswith(magic):
            return name
    if data.lstrip(b"\xef\xbb\xbf \t\r\n")[:1] == b"{":
        return "GeoJSON"
    return None


def _check_kind(data: bytes, url: str, format_name: str) -> None:
    """Refuse ``data`` unless it starts like a ``format_name`` file."""
    kind = _kind(data)
    if kind != format_name:
        reason = f"it is a {kind} file" if kind else f"it is not a {format_name} file"
        raise FormatUnsuitable(f"load_url can't read {url} as {format_name}: {reason}.")


def _zip(files: Dict[str, bytes]) -> bytes:
    """``files`` as an uncompressed zip archive, which GDAL opens as a folder."""
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_STORED) as zipped:
        for name, data in files.items():
            zipped.writestr(name, data)
    return archive.getvalue()


def _unzip(data: bytes, format_name: str, downloads: _Downloads) -> bytes:
    """The files of ``format_name`` in the zip archive ``data``, for GDAL.

    Other files are left out. The unzipped files count against the same limit
    as the download.
    """
    suffixes = _ZIP_MEMBERS[format_name]
    files: Dict[str, bytes] = {}
    left = downloads.limit
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for info in archive.infolist():
                suffix = posixpath.splitext(info.filename)[1].lower()
                # Defense in depth: the drivers ignore other members today.
                if info.is_dir() or suffix not in suffixes:
                    continue
                with archive.open(info) as member:
                    content = member.read(left + 1)
                left -= len(content)
                if left < 0:
                    raise downloads.too_large()
                if suffix == suffixes[0]:
                    _check_kind(content, downloads.url, format_name)
                files[info.filename] = content
    # RuntimeError: an encrypted file, or an unsupported compression.
    except (zipfile.BadZipFile, RuntimeError, EOFError, zlib.error) as error:
        raise FormatUnsuitable(
            f"load_url can't read {downloads.url} as {format_name}: {error}"
        ) from None
    if not any(posixpath.splitext(n)[1].lower() == suffixes[0] for n in files):
        raise FormatUnsuitable(
            f"load_url can't read {downloads.url} as {format_name}: the zip "
            f"archive has no {suffixes[0]} file."
        )
    # A single file in an archive is opened as that file, so GDAL reads it.
    return files[next(iter(files))] if len(files) == 1 else _zip(files)


def _fetch_ogr(url: str, sign: Signer, format_name: str) -> bytes:
    """The bytes GDAL reads for ``url``: the file, the files of a zip archive,
    or a `.shp` and the files next to it, as an archive."""
    downloads = _Downloads(url, sign, FormatUnsuitable)
    data = downloads.get(url)
    parts = urlsplit(url)
    stem, suffix = posixpath.splitext(parts.path)
    if suffix.lower() == ".zip":
        return _unzip(data, format_name, downloads)
    _check_kind(data, url, format_name)
    if format_name == "ESRI Shapefile":
        name = posixpath.basename(stem) or "data"
        upper = suffix.isupper()
        files = {f"{name}.shp": data}
        for part in _SHAPEFILE_PARTS[1:]:
            part = part.upper() if upper else part
            sidecar = urlunsplit(parts._replace(path=stem + part))
            content = downloads.get(sidecar, optional=part.lower() in _OPTIONAL_PARTS)
            if content:
                files[f"{name}{part.lower()}"] = content
        return _zip(files)
    return data


def _ogr_reader(format_name: str, layer_option: Optional[str] = None):
    """Return a reader for an OGR format (pyogrio)."""

    def read(url: str, sign: Signer, options: Dict) -> VectorCube:
        import pyogrio.raw
        from pyogrio.errors import DataLayerError, DataSourceError

        # GDAL warns when the path of a GeoPackage does not end with `.gpkg`,
        # as for the in-memory file it reads here. GDAL reads the file
        # correctly. `filterwarnings` replaces an equal filter, so a call for
        # each read does not add filters.
        warnings.filterwarnings(
            "ignore",
            message=r".*has GPKG application_id, but non conformant file extension",
            category=RuntimeWarning,
        )
        limit = ProcessingSettings().max_vector_features
        data = _fetch_ogr(url, sign, format_name)
        # Layer 0 if no layer is given: with more than one layer, pyogrio warns.
        layer = (options.get(layer_option) if layer_option else None) or 0
        try:
            # pyogrio opens a file with any driver: check that the file has the
            # requested format.
            driver = pyogrio.read_info(data, layer=layer)["driver"]
            if driver != format_name:
                raise FormatUnsuitable(
                    f"load_url can't read {url} as {format_name}: it is a "
                    f"{driver} file."
                )
            meta, _, wkb, fields = pyogrio.raw.read(
                data,
                layer=layer,
                encoding=options.get("encoding"),
                max_features=limit + 1,
            )
        except (DataSourceError, DataLayerError) as error:
            raise FormatUnsuitable(
                f"load_url can't read {url} as {format_name}: {error}"
            ) from None
        _check_count(len(wkb))

        # `tolist` gives Python values: datetime for a date, None for NaT.
        names = list(meta["fields"])
        columns = [array.tolist() for array in fields]
        return VectorCube(
            geometries=_geometries(wkb),
            crs=CRS.from_user_input(meta["crs"]) if meta.get("crs") else WGS84_CRS,
            properties=_rows(names, columns, len(wkb)),
        )

    return read


read_gpkg = _ogr_reader("GPKG", layer_option="layer_name")
read_flatgeobuf = _ogr_reader("FlatGeobuf")
read_shapefile = _ogr_reader("ESRI Shapefile")


def _read_parquet_table(data: bytes, url: str):
    """Return the Parquet file as an arro3 Table.

    The rows are read batch by batch, and the read stops above
    `max_vector_features`: a small compressed file can hold millions of rows.
    """
    from arro3.core import Table
    from arro3.io import read_parquet

    # arro3 panics on a file that is not Parquet. A Rust panic is a
    # BaseException, so check the magic bytes first, and catch it too.
    if not (data.startswith(_PARQUET_MAGIC) and data.endswith(_PARQUET_MAGIC)):
        raise FormatUnsuitable(
            f"load_url can't read {url} as GeoParquet: not a Parquet file"
        )
    limit = ProcessingSettings().max_vector_features
    try:
        reader = read_parquet(data)
        batches, rows = [], 0
        for batch in reader:
            rows += batch.num_rows
            if rows > limit:
                raise VectorFeatureLimitExceeded(_PROCESS, limit)
            batches.append(batch)
        return Table.from_batches(batches, schema=reader.schema)
    except (KeyboardInterrupt, SystemExit, VectorFeatureLimitExceeded):
        raise
    except BaseException as error:
        raise FormatUnsuitable(
            f"load_url can't read {url} as GeoParquet: {error}"
        ) from None


def _geoparquet_crs(column: Dict[str, Any]) -> CRS:
    """Return the CRS of a GeoParquet geometry column (PROJJSON, OGC:CRS84 if absent).

    GeoParquet: an absent `crs` is OGC:CRS84, but `"crs": null` is an unknown
    CRS, which a vector data cube can't have. Only a PROJJSON object or an
    ``AUTHORITY:CODE`` string is parsed: GDAL reads other strings as file
    names or URLs, which it would open itself.
    """
    if "crs" not in column:
        return WGS84_CRS
    crs = column["crs"]
    if crs is None:
        raise FormatUnsuitable(
            "load_url can't read a GeoParquet file with an unknown CRS "
            '(`"crs": null` in the `geo` metadata).'
        )
    if isinstance(crs, dict):
        crs = json.dumps(crs)
    elif not (isinstance(crs, str) and re.fullmatch(r"[A-Za-z]+:\d+", crs)):
        raise FormatUnsuitable(
            "load_url can't read a GeoParquet file whose `crs` is not a "
            "PROJJSON object."
        )
    try:
        return CRS.from_user_input(crs)
    except CRSError:
        raise FormatUnsuitable(
            "load_url can't read a GeoParquet file whose `crs` is not a valid CRS."
        ) from None


def read_geoparquet(url: str, sign: Signer, options: Dict) -> VectorCube:
    """Read a GeoParquet file (1.0 or 1.1) with WKB geometries."""
    table = _read_parquet_table(_download(url, sign), url)
    metadata = table.schema.metadata or {}
    try:
        geo = json.loads(metadata[b"geo"])
        primary = geo["primary_column"]
        column = geo["columns"][primary]
        if not isinstance(column, dict):
            raise TypeError("the metadata of the geometry column is not an object")
    except (KeyError, TypeError, ValueError):
        raise FormatUnsuitable(
            f"load_url can't read {url} as GeoParquet: no valid `geo` metadata"
        ) from None
    if str(column.get("encoding", "")).upper() != "WKB":
        raise FormatUnsuitable(
            f"load_url reads GeoParquet geometries in the WKB encoding only, "
            f"got {column.get('encoding')!r}."
        )
    _check_count(table.num_rows)

    # Leave out the geometry columns and the bounding box columns.
    skip = set(geo["columns"])
    for spec in geo["columns"].values():
        skip.update(
            path[0] for path in (spec.get("covering") or {}).get("bbox", {}).values()
        )
    names = [name for name in table.column_names if name not in skip]
    columns = [table.column(name).to_pylist() for name in names]
    return VectorCube(
        geometries=_geometries(table.column(primary).to_pylist()),
        crs=_geoparquet_crs(column),
        properties=_rows(names, columns, table.num_rows),
    )
