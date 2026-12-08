"""titiler-openeo app."""

import logging

from fastapi import FastAPI, HTTPException
from fastapi.exceptions import RequestValidationError
from openeo_pg_parser_networkx.process_registry import (
    Process,  # type: ignore[import-untyped]
)
from starlette.middleware.cors import CORSMiddleware
from starlette_cramjam.middleware import CompressionMiddleware

from . import __version__ as titiler_version
from .auth import get_auth
from .errors import ExceptionHandler, OpenEOException
from .factory import EndpointsFactory
from .health import register_health_endpoints
from .middleware import DynamicCacheControlMiddleware, UnhandledExceptionMiddleware
from .processes import PROCESS_SPECIFICATIONS, process_registry
from .request_auth import load_asset_env_hook, set_asset_env_hook
from .services import get_store, get_tile_store, get_udp_store
from .settings import ApiSettings, AuthSettings, BackendSettings, SigningSettings
from .stacapi import LoadCollection, LoadStac, stacApiBackend

STAC_VERSION = "1.0.0"

logger = logging.getLogger(__name__)

api_settings = ApiSettings()
auth_settings = AuthSettings()

# BackendSettings requires stac_api_url and store_url to be set via environment variables
try:
    backend_settings = BackendSettings()  # type: ignore[call-arg]
except Exception as err:
    raise ValueError(
        "Missing required environment variables for BackendSettings. "
        "Please set TITILER_OPENEO_STAC_API_URL and TITILER_OPENEO_STORE_URL"
    ) from err

stac_client = stacApiBackend(
    str(backend_settings.stac_api_url),
    exclude_collections=backend_settings.exclude_collections,
    forward_auth=backend_settings.stac_forward_auth,
)  # type: ignore
service_store = get_store(str(backend_settings.store_url))
udp_store = get_udp_store(str(backend_settings.store_url))
tile_store = (
    get_tile_store(backend_settings.tile_store_url)
    if backend_settings.tile_store_url
    else None
)
auth = get_auth(auth_settings, store=service_store)

# Which signer this deployment's assets need, read once from configuration --
# not inferred from the catalogue's hostname (docs/adr/0005-asset-href-signing.md
# S2.3, issue #377). `None` for every deployment that needs none, which is the
# unchanged path.
signer_key = SigningSettings().asset_signer or None

# The per-user asset environment hook, imported once. `None` (unset) leaves
# every read as it was.
set_asset_env_hook(load_asset_env_hook(backend_settings.asset_env_hook))


def create_app():
    app = FastAPI(
        title=api_settings.name,
        openapi_url="/api",
        docs_url="/api.html",
        description="""TiTiler backend for openEO.

**Documentation**: <a href="https://sentinel-hub.github.io/titiler-openeo" target="_blank">https://sentinel-hub.github.io/titiler-openeo</a>

**Source Code**: <a href="https://github.com/sentinel-hub/titiler-openeo" target="_blank">https://github.com/sentinel-hub/titiler-openeo</a>

        """,
        version=titiler_version,
        root_path=api_settings.root_path,
        debug=api_settings.debug,
    )

    # Create exception handler instance
    exception_handler = ExceptionHandler(logger=logging.getLogger(__name__))

    # Added before CORSMiddleware so that it is inside it: error responses for
    # unhandled exceptions then also get the CORS headers (issue #368).
    app.add_middleware(
        UnhandledExceptionMiddleware,
        handler=exception_handler.general_exception_handler,
    )

    # Set all CORS enabled origins
    if api_settings.cors_origins:
        app.add_middleware(
            CORSMiddleware,
            allow_origins=api_settings.cors_origins,
            # The CORS specification forbids credentials with a wildcard
            # origin, and Starlette then omits `Access-Control-Allow-Origin`.
            # openEO uses the `Authorization` header, not cookies, so a
            # wildcard deployment does not need credentials (issue #368).
            allow_credentials="*" not in api_settings.cors_origins,
            allow_methods=api_settings.cors_allow_methods,
            allow_headers=["*"],
            expose_headers=["*"],
        )

    app.add_middleware(
        CompressionMiddleware,
        minimum_size=0,
        exclude_mediatype={
            "image/jpeg",
            "image/jpg",
            "image/png",
            "image/jp2",
            "image/webp",
        },
        compression_level=6,
    )

    app.add_middleware(
        DynamicCacheControlMiddleware,
        static_paths=["/static/"],
        dynamic_paths=[
            "/processes/",
            "/jobs/",
            "/collections/",
            "/services/",
            "/results/",
        ],
    )

    # Say out loud whether signing is on: a deployment that reads private assets
    # but forgot the setting otherwise finds out through an opaque HTTP 409 from
    # the storage host (ADR 0005 S3.1).
    if signer_key:
        logger.info(
            "Asset href signing enabled for %s: %s",
            backend_settings.stac_api_url,
            signer_key,
        )

    # Register backend specific load_collection methods
    loaders = LoadCollection(stac_client, signer_key=signer_key)  # type: ignore
    process_registry["load_collection"] = Process(
        spec=PROCESS_SPECIFICATIONS["load_collection"],
        implementation=loaders.load_collection,
    )
    loaders = LoadStac(signer_key=signer_key)  # type: ignore
    process_registry["load_stac"] = Process(
        spec=PROCESS_SPECIFICATIONS["load_stac"],
        implementation=loaders.load_stac,
    )

    # Register OpenEO endpoints
    # Create endpoints with optional tile_store
    factory_args = {
        "services_store": service_store,
        "udp_store": udp_store,
        "stac_client": stac_client,
        "process_registry": process_registry,
        "auth": auth,
        "default_services_file": backend_settings.default_services_file,
        "cache_tiles_private": api_settings.cache_tiles_private,
        "cache_tile_errors": api_settings.tile_errors_policy,
    }
    if tile_store:
        factory_args["tile_store"] = tile_store

    endpoints = EndpointsFactory(**factory_args)
    app.include_router(endpoints.router)
    app.endpoints = endpoints

    # Kubernetes-style health endpoints. Registered after the OpenEO router
    # so the explicit /healthz and /readyz paths take precedence and are
    # excluded from the OpenAPI schema.
    register_health_endpoints(
        app,
        service_store=service_store,
        tile_store=tile_store,
        stac_client=stac_client,
        auth=auth,
    )

    # Add OpenEO-specific exception handlers
    app.add_exception_handler(
        OpenEOException, exception_handler.openeo_exception_handler
    )
    app.add_exception_handler(
        RequestValidationError, exception_handler.validation_exception_handler
    )
    app.add_exception_handler(HTTPException, exception_handler.http_exception_handler)
    app.add_exception_handler(Exception, exception_handler.general_exception_handler)

    return app


app = create_app()
