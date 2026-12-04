# Administrator Guide

This guide provides information for system administrators managing an openEO by TiTiler deployment. The implementation details can be found in the codebase, particularly in [`titiler/openeo/settings.py`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py) for configuration options.

## System Requirements

### Environment Variables

openEO by TiTiler is configured through environment variables. Key configuration areas include:

#### API Settings ([`ApiSettings`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py#L89))

```bash
TITILER_OPENEO_API_NAME="openEO by TiTiler"
TITILER_OPENEO_API_CORS_ORIGINS="*"
TITILER_OPENEO_API_CORS_ALLOW_METHODS="GET,POST,PUT,PATCH,DELETE,OPTIONS"
TITILER_OPENEO_API_ROOT_PATH=""
TITILER_OPENEO_API_DEBUG=false
```

#### Backend Settings ([`BackendSettings`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py#L127))

```bash
TITILER_OPENEO_STAC_API_URL="https://your-stac-api"
TITILER_OPENEO_STORE_URL="path-to-services-config"
TITILER_OPENEO_TILE_STORE_URL="optional-tile-store-url"
```

#### Asset Signing ([`SigningSettings`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py))

Which signer this deployment's private assets need. Empty — the default — means
no signing. Setting an unregistered name fails loudly at first use.

```bash
TITILER_OPENEO_ASSET_SIGNER=""  # "planetary-computer" for Microsoft Planetary Computer
```

> **Changed in 0.18.0.** Signing used to switch on by itself when
> `TITILER_OPENEO_STAC_API_URL` named `planetarycomputer.microsoft.com`. It is
> now configured explicitly
> ([#377](https://github.com/sentinel-hub/titiler-openeo/issues/377)), so
> deployments upgrading from 0.17.x must set this variable or their private asset
> reads will fail with HTTP 409.

#### Planetary Computer Settings ([`PlanetaryComputerSettings`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py))

Only consulted when `TITILER_OPENEO_ASSET_SIGNER` is `"planetary-computer"`. All
optional — the defaults work with no credentials. See
[Microsoft Planetary Computer](planetary-computer.md).

```bash
TITILER_OPENEO_PC_SUBSCRIPTION_KEY=""  # Optional; raises SAS API rate limits
TITILER_OPENEO_PC_SAS_URL="https://planetarycomputer.microsoft.com/api/sas/v1"
TITILER_OPENEO_PC_EXPIRY_MARGIN=300  # Seconds before expiry to mint a new token
TITILER_OPENEO_PC_TIMEOUT=10  # Per-request timeout when minting a token
```

#### Processing Settings ([`ProcessingSettings`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py#L182))

```bash
TITILER_OPENEO_PROCESSING_MAX_PIXELS=100000000
TITILER_OPENEO_PROCESSING_MAX_ITEMS=20
TITILER_OPENEO_PROCESSING_MAX_TILE_BUFFER=64
TITILER_OPENEO_PROCESSING_MAX_VECTOR_FEATURES=100000
TITILER_OPENEO_PROCESSING_MAX_VECTORIZE_EDGES=5000000
TITILER_OPENEO_PROCESSING_MAX_VECTOR_DOWNLOAD_BYTES=268435456
```

`MAX_VECTOR_FEATURES` limits the number of geometries in a vector data cube. A noisy raster can give one polygon for each pixel in `raster_to_vector`. `load_geojson` and `load_url` apply the same limit. Above the limit, the process fails with `OutputLimitExceeded`.

`MAX_VECTOR_DOWNLOAD_BYTES` limits the bytes of the vector files that one `load_url` downloads, in every vector format (default 256 MiB): the file, the files next to a `.shp`, and, separately, the files unzipped from a zip archive. `load_url` downloads GeoPackage, FlatGeobuf and Shapefile files whole too, so a larger file fails with a `400 ProcessParameterInvalid`, even if only part of it would be read.

`MAX_VECTORIZE_EDGES` limits the work of `raster_to_vector` and `vectorize`. GDAL makes all the polygons before the feature limit applies, and the cost follows the number of pixel edges between zones of different values, for all dates (about 700 ns and 120 bytes for each edge). A smooth classification of 64 million pixels has fewer than one million edges, but random noise of 4 million pixels has more than five million. The process checks the count before GDAL starts, and fails with `OutputLimitExceeded` above the limit.

`MAX_PIXELS` also limits the result of `vector_to_raster`: the width and height of the target, multiplied by the dates and the bands of the vector data cube.

##### Scale and offset

By default, `load_collection` and `load_stac` apply the scale/offset of each band, so that bands are physical values (for example, Sentinel-2 reflectance from 0 to 1) and not raw DN. There are three sources:

| Source | Where the values come from |
| --- | --- |
| `stac` | The `raster:scale`/`raster:offset` of the asset (or of `raster:bands`). |
| `cog` | The scale/offset in the GeoTIFF header. |
| `sentinel2-boa` | Plugin for `sentinel-2-l2a`: `BOA_QUANTIFICATION_VALUE` and `BOA_ADD_OFFSET` in the product metadata (`MTD_MSIL2A.xml`, asset `product_metadata` or `product-metadata`). Also `AOT` and `WVP`. |

The sources are an ordered list. For each band, the first source that has a value wins, so a band is scaled one time only. A source that does not apply to an item is skipped. For example, `sentinel2-boa` is skipped for an item that is not Sentinel-2 L2A or has no product metadata asset. Bands with no value in any listed source (for example, Sentinel-2 `SCL`) do not change and keep their integer type.

A plugin fetches its file only for a band that it knows, and only when no earlier source has a value for that band. The file is cached for each product (`TITILER_OPENEO_SENTINEL2_PRODUCT_METADATA_CACHE_MAXSIZE`, default 128). If a plugin applies but cannot fetch or read its file, the read fails, so raw DN is never returned without an error.

```bash
# Master switch. "false" keeps raw DN for all collections.
TITILER_OPENEO_PROCESSING_APPLY_SCALE_OFFSET=true
# Global order (JSON list or comma list). [] = no scale/offset.
TITILER_OPENEO_PROCESSING_SCALE_OFFSET_SOURCES='["stac", "sentinel2-boa", "cog"]'
# Per-collection order (JSON). A list here replaces the global order for that collection.
TITILER_OPENEO_PROCESSING_SCALE_OFFSET_COLLECTIONS='{"sentinel-2-l2a": ["sentinel2-boa"], "my-raw-collection": []}'
```

Recommended settings for Sentinel-2 L2A, checked on 2026-10-08:

| Catalogue and collection | STAC values | COG header | Setting |
| --- | --- | --- | --- |
| Microsoft Planetary Computer `sentinel-2-l2a` | none ([#134](https://github.com/microsoft/PlanetaryComputer/issues/134)) | 1/0 | `{"sentinel-2-l2a": ["sentinel2-boa"]}` |
| CDSE `sentinel-2-l2a` | correct | 1/0 (JP2) | `{"sentinel-2-l2a": ["stac"]}` |
| Element84 Earth Search `sentinel-2-c1-l2a` | correct | correct | the default |
| Element84 Earth Search `sentinel-2-l2a` | **wrong on many items** | 1/0 | do not use; use `sentinel-2-c1-l2a` |

On the same clear area and dates, Planetary Computer with `sentinel2-boa`, CDSE with `stac` (or with `sentinel2-boa`, which gives the same values) and Earth Search `sentinel-2-c1-l2a` with the default order gave a B04 median reflectance within 0.002 of each other, for a baseline 05.12 product (2026) and for a 2021 product.

Earth Search's legacy `sentinel-2-l2a` collection subtracted the 1000 DN offset from the pixels of many items, but its STAC still declares `offset: -0.1`. Its `earthsearch:boa_offset_applied` flag is also wrong on some items ([Element84/earth-search#9](https://github.com/Element84/earth-search/issues/9), [#66](https://github.com/Element84/earth-search/issues/66), [#71](https://github.com/Element84/earth-search/issues/71)). Element84 recommends `sentinel-2-c1-l2a` instead ([#41](https://github.com/Element84/earth-search/issues/41)). No metadata source is reliable for that collection: STAC values give negative reflectance, and the product XML (`sentinel2-boa`) has the same problem. Its `product_metadata` is also in a requester-pays bucket.

The collection is found from the `collection` field of each STAC item. Items with no `collection` field use the global order. An unknown or repeated source name stops the service at startup. See [ADR 0009 — Scale/offset sources and plugins](https://github.com/sentinel-hub/titiler-openeo/blob/main/docs/adr/0009-scale-offset-sources.md).

#### Store Settings ([`StoreSettings`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py))

Connection pool for SQL stores such as PostgreSQL. They do not apply to SQLite, JSON or DuckDB. These settings need titiler-openeo newer than 0.18.2. Older versions ignore them, and each process then keeps two default pools of up to 15 connections each.

The services, UDP and tile stores share one pool per database URL and per worker process. Each process can open up to `POOL_SIZE + MAX_OVERFLOW` connections. A deployment runs `WEB_CONCURRENCY` worker processes per pod, so keep the worst case below the database's `max_connections` (less the 3 slots Postgres reserves for superusers):

```text
max pods × WEB_CONCURRENCY × (POOL_SIZE + MAX_OVERFLOW) < max_connections - 3
```

Max pods is the largest number of pods that can run at the same time: `autoscaling.maxReplicas` when autoscaling is on, else `replicaCount`, plus the extra pods of a rolling update (25% surge by default). For example, 10 pods with a 25% surge, 1 worker each and `max_connections = 100`: 13 × 1 × 7 = 91 < 97, so `POOL_SIZE=3` and `MAX_OVERFLOW=4`.

```bash
TITILER_OPENEO_STORE_POOL_SIZE=5
TITILER_OPENEO_STORE_MAX_OVERFLOW=10
TITILER_OPENEO_STORE_POOL_TIMEOUT=5       # Seconds to wait for a free connection
TITILER_OPENEO_STORE_POOL_RECYCLE=-1      # Seconds before a connection is replaced; -1 disables, 0 is rejected
TITILER_OPENEO_STORE_POOL_PRE_PING=true   # Test a connection before use, so no request fails on a connection a database restart closed
```

If the login record of an authenticated request cannot reach the database (for example, no free connection within `POOL_TIMEOUT`), the request gets `503 Service Unavailable` with a `Retry-After` header, not `401`.

##### Database schema

The services, UDP and tile stores do not create their tables on a server database such as PostgreSQL. The app starts without connecting to it, and `/readyz` returns `503` until the database answers. Create the tables before the first start and again after each upgrade, with the same store URLs as the app:

```bash
TITILER_OPENEO_STORE_URL=postgresql://user:pass@host/db python -m titiler.openeo.services.create_schema
```

The command reads `TITILER_OPENEO_STORE_URL` and `TITILER_OPENEO_TILE_STORE_URL`, creates the missing tables in each SQL database (it skips a JSON or DuckDB store), and never alters or drops a table, except the one-time `udp_definitions` key change (see [Upgrade notes](#upgrade-notes)). It exits non-zero on any error, or when neither URL is a SQL database. With `database.type: postgresql`, the Helm chart runs it in a Job after each install and upgrade. SQLite stores still create their tables at startup. titiler-openeo 0.20.0 and older create the tables at startup on every database.

#### Cache Settings ([`CacheSettings`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py#L196))

```bash
TITILER_OPENEO_CACHE_TTL=300
TITILER_OPENEO_CACHE_MAXSIZE=512
TITILER_OPENEO_CACHE_DISABLE=false
```

## Authentication

openEO by TiTiler supports two authentication methods:

1. Basic Authentication (default)
   - Configured through [`AuthSettings`](https://github.com/sentinel-hub/titiler-openeo/blob/main/titiler/openeo/settings.py)
   - Set `TITILER_OPENEO_AUTH_METHOD=basic`
   - Configure users in environment, as a JSON object keyed by username:

     ```bash
     TITILER_OPENEO_AUTH_USERS='{"user1": {"password": "pass1", "roles": ["user"]}}'
     ```

   - Users are required: there is no built-in user. With basic authentication and no
     `TITILER_OPENEO_AUTH_USERS`, the backend refuses to start and names the variable.

2. OpenID Connect
   - See [OpenID Connect Configuration](openid-connect.md) for details

## Performance Tuning

### Cache Configuration

The caching system can be tuned through the following settings:

- `TITILER_OPENEO_CACHE_TTL`: Time-to-live for cached items (seconds)
- `TITILER_OPENEO_CACHE_MAXSIZE`: Maximum number of items in cache
- `TITILER_OPENEO_CACHE_DISABLE`: Disable caching entirely

These settings apply to the collection list, the collection metadata and the collection queryables.

### Collection Queryables

`GET /collections/{collection_id}/queryables` returns the properties that a client can use in the `properties` argument of `load_collection`. The backend gets them from the STAC API endpoint `{stac_api}/collections/{collection_id}/queryables` (STAC API Filter extension). It removes `datetime`, `geometry` and `id`, because `load_collection` sets them with `temporal_extent`, `spatial_extent` and `id`. If the STAC API does not supply queryables for the collection, the endpoint returns a valid JSON Schema with an empty `properties` object.

### Processing Limits

To prevent resource exhaustion:

- `TITILER_OPENEO_PROCESSING_MAX_PIXELS`: Maximum allowed pixels for image processing. The pixels of the `tile_buffer` count. `load_stac` checks it before it reads, also when the size comes from the item's native resolution. `load_url` reads the whole raster at its native size, so it refuses a raster whose width times height is larger. Every read of a caller-supplied raster (the `load_url` URL, or an asset of the caller's STAC) also counts against it, at the size the read produces and with the raster bands the file holds. All such reads of one request (a `POST /result` or one XYZ tile) share this one limit: several assets, items or `load_url` nodes that each fit can be refused together. The `width` and `height` of `load_stac` must be positive integers.
- `TITILER_OPENEO_PROCESSING_MAX_ITEMS`: Maximum number of items (STAC items from a API search) in a request
- `TITILER_OPENEO_PROCESSING_MAX_TILE_BUFFER`: Maximum `tile_buffer` of `load_collection` and `load_stac`, in pixels (default: 64). The buffer is read on each side of the image. Increase it only if a process needs a larger overlap.

The XYZ tile endpoint reads only the query parameters that a service declares. It loads `load_collection` and `load_stac` at the extent of the requested tile and the tile size of the service. `load_url` has no extent: each tile reads the whole raster, within `TITILER_OPENEO_PROCESSING_MAX_PIXELS`. See [Parameter Management](parameter-management.md#get-servicesxyzservice_idtileszxy-xyz-tile-service).

The `options` of `save_result` are limited to the parameters that `GET /file_formats` lists for the format. The size, the bands and the data type of the output always come from the data.

### Tile Request Cancellation

When a map viewer aborts a tile (for example, when the user pans), the server stops the work for that tile at the next item read, and frees the worker thread. The server sees the abort only when the connection to it closes. If a reverse proxy is in front of the server, it must close the upstream connection when the client aborts. For nginx (and the NGINX Ingress Controller), `proxy_ignore_client_abort` must stay `off`, which is the default. See [ADR 0011](https://github.com/sentinel-hub/titiler-openeo/blob/main/docs/adr/0011-request-cancellation.md).

## Monitoring

### API Endpoints

The application provides several endpoints for monitoring:

- `/health`: Health check endpoint
- `/docs`: OpenAPI documentation
- `/redoc`: Alternative API documentation

### Logging

Logging configuration is managed through `log_config.yaml`. The default configuration includes:

- Console output
- JSON formatting
- Different log levels for different components

## Security

### CORS Configuration

Configure CORS settings through:

```bash
TITILER_OPENEO_API_CORS_ORIGINS="domain1.com,domain2.com"
TITILER_OPENEO_API_CORS_ALLOW_METHODS="GET,POST,PUT,PATCH,DELETE,OPTIONS"
```

### Cache Control

Configure cache control headers:

```bash
TITILER_OPENEO_API_CACHE_STATIC="public, max-age=3600"
TITILER_OPENEO_API_CACHE_TILES="public, max-age=3600"
TITILER_OPENEO_API_CACHE_TILES_PRIVATE="private, max-age=3600"
TITILER_OPENEO_API_CACHE_TILE_ERRORS="private, max-age=60"
TITILER_OPENEO_API_CACHE_DYNAMIC="no-cache"
TITILER_OPENEO_API_CACHE_DEFAULT="no-store"
```

- `CACHE_STATIC`: For static resources like CSS, JS files
- `CACHE_TILES`: For XYZ tiles (`/services/xyz/`) of `public` services, allowing browsers and shared caches to cache tiles
- `CACHE_TILES_PRIVATE`: For XYZ tiles of `private` and `restricted` services. **This replaces `CACHE_TILES` for these tiles.** It must not allow shared caches (no `public`, no `s-maxage`). If you make `CACHE_TILES` stricter (for example `no-store`), set this one too
- `CACHE_TILE_ERRORS`: For XYZ tile `400` and `404` responses that are the same for every caller (zoom level out of range, no data), on `public` services only. Keep it short and `private`. It is not used when `CACHE_TILES` contains `no-store`
- `CACHE_DYNAMIC`: For dynamic API endpoints that need fresh data
- `CACHE_DEFAULT`: Default policy for other successful responses

All other error responses get `no-store`, whatever these settings are. Tiles whose process graph reads the caller (`_openeo_user`, `_openeo_tile_store`) always get `no-store`.

### Caller-supplied URLs (`load_url`, `load_stac`)

`load_url` and `load_stac` make the server open a location chosen by the caller. They accept only `http` and `https` URLs whose host resolves to public IP addresses alone. Local paths, `file://`, GDAL `/vsi...` paths, `s3://`, `gs://`, `az://` and hosts on loopback, private (RFC 1918), link-local (including `169.254.169.254`), shared (`100.64.0.0/10`), unique-local IPv6 or other non-public addresses are rejected with a `400 ProcessParameterInvalid`. For `load_stac` the same rule applies to the links the server follows in the caller's STAC (root, `search`, `next`, redirects) and to every asset href it reads. There is no setting to relax this.

The vector formats of `load_url` (GeoJSON, GeoParquet, GPKG, FlatGeobuf, ESRI Shapefile) get the same checks. The server downloads the file whole, with requests it sends itself (see below), and for a `.shp` URL also the `.shx` and `.dbf` files next to it, and the `.prj` and `.cpg` files when they exist. GDAL then reads the bytes from memory, and opens only a GeoPackage, FlatGeobuf or Shapefile file (GeoJSON and GeoParquet are parsed without GDAL); from a zip archive it gets only the files of the requested format. A file in another format, such as a VRT, would make GDAL open locations that are not checked, and fails with a `400 FormatUnsuitable`. For the same reason, the `crs` of a GeoParquet file, when present, must be a PROJJSON object, as GeoParquet specifies, or an `AUTHORITY:CODE` string such as `EPSG:4326`.

In the caller's STAC, the server sends none of the `headers` a link asks for, and follows a `POST` link only to the search endpoint it already sent its search to. It does not follow the root link of the caller's STAC API: the API's landing page is its root. It refuses an Item of STAC 0.9 or older when that Item is the URL passed or is reached through a link. A `titiler:sign` property in a caller's item is ignored: the caller's hrefs are signed only as `TITILER_OPENEO_ASSET_SIGNER` says.

`load_collection` reads the catalogue configured by the operator and is not restricted.

A caller-supplied raster (the `load_url` URL, or an asset of the caller's STAC) is opened as a GeoTIFF (COG) only: formats that reference other files, such as a VRT, would make GDAL open locations that are not checked. GDAL reads it over HTTP range requests the server sends itself, so every request and every redirect hop is checked too. The server must answer range requests. Metadata files the server fetches for a caller's item (Sentinel-1 annotation XML, Sentinel-2 product metadata) are checked the same way, request by request. Derived bands that read a second raster for its GCPs (the Sentinel-1 noise and calibration bands) are not offered for a caller's STAC. An asset that the deployment reads with a reader of its own (for example a Zarr reader) is refused with a `400 ProcessParameterInvalid`.

Limits to keep in mind:

- For the requests the server sends itself (the caller's STAC, metadata files, vector files, and raster range requests), each connection goes to an address returned by the same DNS lookup that the check allowed, so a DNS answer that changes after the check (DNS rebinding) is not followed. These requests ignore `HTTP_PROXY`, `HTTPS_PROXY`, `NO_PROXY`, `.netrc` and `REQUESTS_CA_BUNDLE`: a deployment that can reach the internet only through a proxy cannot read caller-supplied URLs. Block egress to internal networks and to the cloud metadata endpoint at the network level as well.
- Each request the server sends to a caller's location (the caller's STAC, a metadata file, a vector file, a raster range request) waits up to `TITILER_OPENEO_PYSTAC_CALLER_TIMEOUT` seconds (default: 30) for a connection, and as long again for each read of the answer. A timed-out request may be retried (`TITILER_OPENEO_PYSTAC_RETRY` for the caller's STAC). A `Retry-After` header from the caller's server is not honoured: an answer that asks to wait is not retried.
- One such request, its redirects, retries and answer included, may take `TITILER_OPENEO_PYSTAC_CALLER_DEADLINE` seconds in all (default: 60). A server that sends its answer too slowly is cut off then, with a `400 ProcessParameterInvalid`. Keep the deadline above the timeout.
- A STAC document or page, or a metadata file, read from a caller's location may be at most `TITILER_OPENEO_PYSTAC_CALLER_MAX_BYTES` bytes once decompressed (default: 50000000); a larger answer fails with a `400 ProcessParameterInvalid`. Raster range requests read only the bytes GDAL asks for. Vector files have their own limit, `MAX_VECTOR_DOWNLOAD_BYTES` (see above).
- For a caller-supplied raster, a refused request, or a server that does not answer range requests, fails with a `400 ProcessParameterInvalid`. An HTTP client error (4xx, except 408 and 429) is not retried. Another HTTP error status, or a failed connection, is a read error, retried like other read errors while pixels are read. These messages do not name the raster's URL.

## Troubleshooting

### Common Issues

1. Authentication Failures
   - Check authentication method configuration
   - Verify user credentials or OIDC settings
   - Check token format and expiration

2. Performance Issues
   - Review cache settings
   - Check processing limits
   - Monitor system resources

3. CORS Issues
   - Verify CORS origins configuration
   - Check allowed methods
   - Review client requests

### Debug Mode

Enable debug mode for detailed logging:

```bash
TITILER_OPENEO_API_DEBUG=true
```

## Maintenance

### Backup Considerations

1. Configuration
   - Environment variables
   - Service configurations
   - Authentication settings

2. Data
   - Tile store data if used
   - Cache contents if persistent

### Updates

When updating openEO by TiTiler:

1. Review the changelog
2. Backup configuration
3. Test in a staging environment
4. Plan for downtime if needed
5. Update the application
6. Verify functionality

### Upgrade notes

#### UDP ids per user (PostgreSQL and other SQL stores)

The first version with
[ADR 0012](https://github.com/sentinel-hub/titiler-openeo/blob/main/docs/adr/0012-udp-per-user-ids.md),
0.20.0, changes the key of the `udp_definitions` table from `id` to
`(user_id, id)` when it starts. From 0.21.0, on a server database, the change
happens when `create_schema` runs (with the Helm chart, in the schema Job after
the upgrade); a SQLite store still changes it when it starts. Until then the
table keeps the old key, so two users cannot yet save the same id. Versions
before 0.20.0 still use `id` alone. If an older pod handles a
request after the change, it can:

- delete the UDPs of all users that have the same id, when one of them deletes
  their UDP,
- return `500` when a user saves a UDP with an id that a different user also
  has.

Thus do not use a rolling update for this upgrade. Stop all old pods before
the new pods start:

- **Helm:** set `strategy.type: Recreate` for this upgrade. You can go back to
  the default rolling update after all pods run the new version.

  ```bash
  helm upgrade <release> <chart> --reuse-values --set strategy.type=Recreate
  ```

- **Other deployments:** scale to zero, run `create_schema` (0.21.0 and later;
  0.20.0 changes the key when it starts), then start the new version.

This upgrade has downtime. DuckDB and the local JSON store are not affected,
because only one process can use them.

For implementation details, refer to the [source code](https://github.com/sentinel-hub/titiler-openeo/tree/main/titiler/openeo).
