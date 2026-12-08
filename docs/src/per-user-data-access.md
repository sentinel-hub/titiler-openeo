# Per-user data access

By default, titiler-openeo reads the STAC API anonymously and opens assets with
the deployment's own credentials (`AWS_*` and similar variables). Two opt-in
settings let a logged-in user read their own private STAC collections and files
without other users seeing them. With both unset, nothing changes.

| Variable | Default | Effect |
|---|---|---|
| `TITILER_OPENEO_STAC_FORWARD_AUTH` | `false` | Send the caller's access token to the STAC API |
| `TITILER_OPENEO_ASSET_ENV_HOOK` | unset | `module:function` called for every asset read |

## Forwarding the token to the STAC API

With `TITILER_OPENEO_STAC_FORWARD_AUTH=true`, every request to the configured
STAC API (collections, collection, queryables, item search) carries
`Authorization: Bearer <token>`. `<token>` is the caller's access token without
the openEO prefix: a client sending `Bearer oidc/<provider>/<access_token>`
forwards `Bearer <access_token>`. Anonymous requests stay anonymous.

- The STAC result caches are keyed by the token's sha256, so one user's
  collections are never served to another.
- `/collections`, `/collections/{id}` and `/collections/{id}/queryables` then
  authenticate optionally. Without a header the listing is anonymous. A token
  that is invalid or expired gets openEO's `TokenInvalid` error (a `403`, on
  which openEO clients refresh their token).
- The token goes only to `TITILER_OPENEO_STAC_API_URL`. It is never sent to
  URLs that users pass to `load_stac` or `load_url`.

## The asset environment hook

`TITILER_OPENEO_ASSET_ENV_HOOK` names a function that is imported once, at
startup:

```python
def hook(href: str, token: str | None) -> dict: ...
```

The hook is called for every asset href that is read. `token` is the caller's
access token, or `None` for an anonymous request. The returned dict is added
to the GDAL configuration of that read (`rasterio.Env`), on top of the
deployment's environment.

`AWS_ACCESS_KEY_ID`, `AWS_SECRET_ACCESS_KEY` and `AWS_SESSION_TOKEN` are
passed to GDAL as a rasterio session, because `rasterio.Env` refuses them as
plain options. They are set for the reading thread only, so concurrent reads by
different users do not see each other's keys.

To refuse access, raise `fastapi.HTTPException`. Its status code reaches the
client: a `403` raised by the hook is a `403` response, not a `500`.

```python
# my_hooks.py
from fastapi import HTTPException

def s3_env(href: str, token: str | None) -> dict:
    if not href.startswith("s3://user-data/"):
        return {}  # public data: the deployment's own credentials
    if token is None:
        raise HTTPException(status_code=401, detail="Log in to read this data")
    creds = exchange_token_for_s3_credentials(token)  # your STS / vault call
    return {
        "AWS_ACCESS_KEY_ID": creds.key,
        "AWS_SECRET_ACCESS_KEY": creds.secret,
        "AWS_SESSION_TOKEN": creds.session_token,
        # Never serve one user's bytes to another from GDAL's caches:
        "CPL_VSIL_CURL_NON_CACHED": "/vsis3/user-data/",
        "VSI_CACHE": "FALSE",
    }
```

```bash
TITILER_OPENEO_ASSET_ENV_HOOK=my_hooks:s3_env
```

The hook runs once per asset per read. If it calls an external service, it
should cache that service's answer itself, keyed by token.

!!! warning "Disable GDAL caching for per-user buckets"
    GDAL keeps a process-wide cache of the bytes it downloaded, keyed by URL
    and not by credential. If the hook returns per-user credentials, it should
    also return `CPL_VSIL_CURL_NON_CACHED=/vsis3/<bucket>/` (for each such
    bucket) and `VSI_CACHE=FALSE`. Otherwise a user without access to a file can
    be served bytes another user downloaded.

## Limits

- Public services: tiles are read with the token of the **viewer**, not of the
  service owner. A public service over private data shows each viewer only
  what that viewer can access. Such tiles are then sent with the private
  `Cache-Control` and `Vary: Authorization`, so shared caches do not store them.
- Band-source reads that do not go through GDAL (Sentinel-1 calibration and noise
  annotations, Sentinel-2 tile metadata) use the deployment's credentials and
  are cached by href. They do not use the hook.
