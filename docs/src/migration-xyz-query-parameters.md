# XYZ Tile Query Parameters Migration Guide

An XYZ tile of a `public` service can be requested without credentials, so the query string of a tile request is chosen by the caller. The tile endpoint now reads only the query parameters that the service declares. This guide lists what changed and how to update the services you stored.

## Stored Services That Use an Undeclared Parameter

A service can use `from_parameter` for a name that its process does not declare in `parameters`. Before, a tile request could set that name in the query string (`?foo=...`). Now the query parameter is ignored, and a graph that needs the value fails with a 400 error such as `Parameter 'foo' missing for process 'load_collection'`.

The server does not check this when the service is created: `POST /services` still returns 201. The error shows when a tile is requested.

### How to Fix a Service

Declare the parameter in the `parameters` of the process of the service, and add a `default` if a tile without the query parameter must still render:

```json
{
  "process": {
    "process_graph": {
      "load1": {
        "process_id": "load_collection",
        "arguments": {
          "id": "S2",
          "spatial_extent": { "from_parameter": "bounding_box" },
          "bands": { "from_parameter": "bands" }
        },
        "result": true
      }
    },
    "parameters": [
      {
        "name": "bands",
        "schema": { "type": "array" },
        "default": ["B04", "B03", "B02"]
      }
    ]
  }
}
```

### How to Find the Affected Services

Look for the services whose process graph contains a `from_parameter` name that is neither in `parameters` nor one of the names that the server sets for a tile: `bounding_box`, `target_crs`, `tile_x`, `tile_y`, `tile_z`, `spatial_extent_*`, `_openeo_user`, `_openeo_service_id`, and `_openeo_tile_store` when a tile store is configured. A `from_parameter` inside a callback (for example `x` or `data` in `reduce_dimension`) refers to the callback and needs no declaration.

## Other Breaking Changes

| Before | After |
| ------ | ----- |
| A tile parameter (`bounding_box`, `target_crs`, `spatial_extent_*`, `tile_x/y/z`) could be replaced by a query parameter of the same name. | These parameters always come from the requested tile. |
| A query parameter that starts with `_openeo_` could be read. | No endpoint reads it, `/result` included. |
| `tile_buffer` had no limit. | `tile_buffer` of `load_collection` and `load_stac` is a number from 0 to `TITILER_OPENEO_PROCESSING_MAX_TILE_BUFFER` (default 64). A boolean, a string that is not a number and a value out of range fail with a 400 error before any read. |
| The pixel limit ignored the buffer. | The pixel limit counts the buffer (2 x `tile_buffer` on each axis), so a read close to `MAX_PIXELS` can be refused. |
| `save_result` passed any `options` to the encoder. | `options` must be ones that `GET /file_formats` lists for the format, with values that fit their schema. `width`, `driver`, `crs` and the like are refused with a 400 error. |

See [Parameter Management](parameter-management.md) for how parameters are resolved.
