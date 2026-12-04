"""titiler.openeo endpoint Factory."""

import json
import logging
from copy import deepcopy
from datetime import datetime, timezone
from typing import Annotated, Any, Collection, Dict, List, Optional, Tuple

import morecantile
import pyproj
from attrs import define, field
from fastapi import Depends, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from openeo_pg_parser_networkx import ProcessRegistry
from openeo_pg_parser_networkx.graph import OpenEOProcessGraph
from openeo_pg_parser_networkx.pg_schema import BoundingBox
from pydantic import ValidationError
from rio_tiler.errors import TileOutsideBounds
from starlette.responses import Response

from titiler.core.factory import BaseFactory

from . import __version__ as titiler_version
from .auth import Auth, CredentialsBasic, OIDCAuth
from .cancellation import RequestCancelled, run_cancellable
from .errors import (
    CyclicUdpReference,
    InvalidProcessGraph,
    NoDataAvailable,
    ServiceUnavailable,
)
from .models import openapi
from .models import udp as udp_models
from .models.auth import User
from .processes.implementations.formats import encode_result, file_formats_document
from .reader import caller_pixel_budget
from .reader_requirements import plan_process_registry
from .results_cache import make_results_cache
from .services import ServicesStore, TileAssignmentStore, UdpStore
from .settings import ApiSettings
from .stacapi import stacApiBackend
from .udp_resolution import resolve_udp_references

logger = logging.getLogger(__name__)

STAC_VERSION = "1.0.0"

#: Tile parameters whose value depends on the caller.
CALLER_PARAMETERS = ("_openeo_user", "_openeo_tile_store")

#: Prefix of the parameter names that only the server sets. A name with this
#: prefix is never read from a request or from a declared parameter default.
RESERVED_PARAMETER_PREFIX = "_openeo_"


def _schema_allows_null(schema: Any) -> bool:
    """Return True if a parameter JSON schema accepts ``null``.

    The schema can be a dict or a list of alternatives, and ``type`` can be a
    string or a list (e.g. ``load_collection``'s ``temporal_extent`` lists
    ``{"type": "null", "title": "No filter"}``). A schema without a type
    constraint (e.g. ``{}`` or ``{"description": "Any data type."}``) accepts
    every value, ``null`` too.
    """
    if isinstance(schema, list):
        return any(_schema_allows_null(s) for s in schema)
    if not isinstance(schema, dict):
        return False
    if "type" in schema:
        types = schema["type"]
        return types == "null" or (isinstance(types, list) and "null" in types)
    if "anyOf" in schema or "oneOf" in schema:
        return any(
            _schema_allows_null(s)
            for key in ("anyOf", "oneOf")
            for s in schema.get(key) or []
        )
    if "enum" in schema:
        return None in schema["enum"]
    if "const" in schema:
        return schema["const"] is None
    return True


def _missing_required_parameters(
    required_params: List[Dict[str, Any]], args: Dict[str, Any]
) -> List[str]:
    """Return the names of required parameters that the arguments do not set.

    A required parameter is missing if it is not in ``args``, or if its value is
    ``null`` and its schema does not accept ``null``. A required parameter can
    accept ``null`` (e.g. ``temporal_extent: null`` means "no filter").
    """
    return [
        p["name"]
        for p in required_params
        if p["name"] not in args
        or (args[p["name"]] is None and not _schema_allows_null(p.get("schema")))
    ]


@define(kw_only=True)
class EndpointsFactory(BaseFactory):
    """OpenEO Endpoints Factory."""

    services_store: ServicesStore
    udp_store: UdpStore
    tile_store: Optional[TileAssignmentStore] = None
    stac_client: stacApiBackend
    process_registry: ProcessRegistry
    auth: Auth
    default_services_file: Optional[str] = None
    cache_tiles_private: str = ApiSettings.model_fields["cache_tiles_private"].default
    cache_tile_errors: str = ApiSettings.model_fields["cache_tile_errors"].default
    load_nodes_ids: List[str] = field(factory=lambda: ["load_collection", "load_stac"])

    def get_load_nodes(self, process_graph: Dict[str, Any]) -> List[Dict[str, Any]]:
        """Find the processes a tile loads at its own extent and size."""
        return [
            node
            for _, node in process_graph.items()
            if node["process_id"] in self.load_nodes_ids
        ]

    def overwrite_spatial_extent_without_parameters(self, load_node):
        """Overwrite services Spatial Extent."""
        if "spatial_extent" not in (load_node.get("arguments") or {}):
            raise InvalidProcessGraph(
                f"Process '{load_node['process_id']}' requires a 'spatial_extent' argument"
            )

        load_node["arguments"]["spatial_extent"] = {"from_parameter": "bounding_box"}

        return

    def _add_service(self, user_id: str, service: Dict[str, Any]) -> str:
        """Store a new service with its creation time and return its id.

        `created` (RFC 3339) is part of the service metadata in the openEO
        API. It is kept in the stored service, so all stores return it.
        """
        service = {
            **service,
            "created": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        return self.services_store.add_service(user_id, service)

    def _prepare_service_process(self, process: Dict[str, Any], user) -> None:
        """Validate a service process graph and prepare it for storage, in place.

        Shared by service creation and update so both apply the same checks.
        """
        # Inline any referenced UDPs up front so the stored service graph is
        # self-contained: XYZ tiles are rendered later without an
        # authenticated user, so they can't look UDPs up themselves.
        if process.get("process_graph"):
            process["process_graph"] = self._resolve_udp_references(
                process["process_graph"], user
            )

        try:
            # Every node needs an `arguments` object; the tile endpoint reads it.
            for node_id, node in (process.get("process_graph") or {}).items():
                if not isinstance(node.get("arguments"), dict):
                    raise InvalidProcessGraph(
                        f"Node '{node_id}' must have an 'arguments' object"
                    )

            # Parse and validate process graph structure
            parsed_graph = OpenEOProcessGraph(pg_data=process)

            # Check if all processes exist in registry
            for node in parsed_graph.nodes:
                process_id = node[1].get("process_id")
                if process_id and process_id not in self.process_registry[None]:
                    raise InvalidProcessGraph(
                        f"Process '{process_id}' not found in registry"
                    )

            # Try to create callable to validate parameter types
            parsed_graph.to_callable(process_registry=self.process_registry)

            for node in self.get_load_nodes(process["process_graph"]):
                self.overwrite_spatial_extent_without_parameters(node)

        except Exception as e:
            raise InvalidProcessGraph(f"Invalid process graph: {str(e)}") from e

    @staticmethod
    def _uses_caller_parameters(value: Any) -> bool:
        """Return True if a process graph reads a caller-specific parameter.

        A graph that reads `_openeo_user` or `_openeo_tile_store` can render a
        different tile for each caller, whatever the service scope.
        """
        if isinstance(value, dict):
            if value.get("from_parameter") in CALLER_PARAMETERS:
                return True
            return any(
                EndpointsFactory._uses_caller_parameters(v) for v in value.values()
            )
        if isinstance(value, list):
            return any(EndpointsFactory._uses_caller_parameters(v) for v in value)
        return False

    def _tile_cache_headers(
        self, service: Dict[str, Any]
    ) -> Tuple[Dict[str, str], Optional[Dict[str, str]]]:
        """Return the headers of a tile, and of a tile error, for a service.

        A tile of a non-public service must not go to a shared cache, and
        `Vary` keeps users of one browser apart. A tile that can differ for
        each caller (the graph reads the user or the tile store) is never
        stored: a cached answer would replay a claim or release without
        reaching the server. Errors are cacheable only when they are the same
        for every caller; otherwise the error headers are `None` and the
        middleware sends `no-store`.
        """
        from titiler.openeo.services.auth import get_scope

        if self._uses_caller_parameters(service.get("process")):
            return {"Cache-Control": "no-store", "Vary": "Authorization"}, None
        if get_scope(service.get("configuration")) != "public":
            return {
                "Cache-Control": self.cache_tiles_private,
                "Vary": "Authorization",
            }, None
        return {}, {"Cache-Control": self.cache_tile_errors}

    def _parse_query_parameters(
        self, request: Request, names: Optional[Collection[str]] = None
    ) -> dict:
        """Parse query parameters from request, handling JSON and simple types.

        With `names`, only these parameters are read and the others are
        ignored. A name with the reserved `_openeo_` prefix is never read.
        """
        query_params = {}
        for param_name, param_value in request.query_params.items():
            if param_name.startswith(RESERVED_PARAMETER_PREFIX):
                continue
            if names is not None and param_name not in names:
                continue
            try:
                # Try to parse as JSON for complex types (arrays, objects)
                if param_value.startswith(("[", "{")):
                    query_params[param_name] = json.loads(param_value)
                else:
                    # Handle simple types
                    # Try to convert to number if possible
                    try:
                        if "." in param_value:
                            query_params[param_name] = float(param_value)
                        else:
                            query_params[param_name] = int(param_value)
                    except ValueError:
                        # Keep as string if not a number
                        query_params[param_name] = param_value
            except json.JSONDecodeError as err:
                raise HTTPException(
                    400,
                    detail=f"Invalid JSON in query parameter '{param_name}': {param_value}",
                ) from err
        return query_params

    def _resolve_udp_references(self, process_graph: dict, user) -> dict:
        """Inline any user-defined process (UDP) references in a flat graph.

        Looks UDPs up in ``udp_store``, scoped to the authenticated user, and
        hands the graph transform itself to :mod:`titiler.openeo.udp_resolution`.
        Returns the graph unchanged when there is no authenticated user — an
        unauthenticated request has no UDPs to resolve against.
        """
        if user is None or not process_graph:
            return process_graph

        def get_udp_spec(process_id: str, namespace: str) -> Optional[dict]:
            try:
                return self.udp_store.get_udp(user_id=namespace, udp_id=process_id)
            except Exception as exc:  # noqa: BLE001
                # The store contract signals "no such UDP" with a `None` return,
                # so an exception here is always an infrastructure failure, not a
                # mistyped process_id. Reporting it as one would tell the client
                # its graph is bad and that retrying is pointless, so surface the
                # outage as a 503 instead.
                logger.warning(
                    "UDP store lookup failed for process_id=%r user_id=%r",
                    process_id,
                    namespace,
                    exc_info=True,
                )
                raise ServiceUnavailable(
                    "Could not reach the user-defined process store"
                ) from exc

        return resolve_udp_references(
            process_graph,
            self.process_registry,
            get_udp_spec=get_udp_spec,
            namespace=user.user_id,
        )

    def _validate_tile_bounds(self, tile_bounds, service_extent, tms, x, y, z):
        """Validate that tile is within service extent if configured."""
        if service_extent:
            if not tms.crs._pyproj_crs.equals("EPSG:4326"):
                trans = pyproj.Transformer.from_crs(
                    tms.crs._pyproj_crs,
                    pyproj.CRS.from_epsg(4326),
                    always_xy=True,
                )
                tile_bounds = trans.transform_bounds(*tile_bounds, densify_pts=21)

            if not (
                (tile_bounds[0] < service_extent[2])
                and (tile_bounds[2] > service_extent[0])
                and (tile_bounds[3] > service_extent[1])
                and (tile_bounds[1] < service_extent[3])
            ):
                raise TileOutsideBounds(
                    f"Tile(x={x}, y={y}, z={z}) is outside bounds defined by the Service Configuration"
                )

    def _render_xyz_tile(
        self,
        request: Request,
        service_id: str,
        z: int,
        x: int,
        y: int,
        user: Optional[User],
    ) -> Response:
        """Render one tile of an XYZ service.

        Sync and blocking: the route runs it in a worker thread with
        ``run_cancellable``.
        """
        from titiler.openeo.services.auth import ServiceAuthorizationManager

        service = self.services_store.get_service(service_id)
        if service is None:
            raise HTTPException(404, f"Could not find service: {service_id}")

        # Authorize service access
        auth_manager = ServiceAuthorizationManager()
        auth_manager.authorize(service, user)

        if service.get("enabled") is False:
            raise HTTPException(404, f"Service is disabled: {service_id}")

        tile_headers, error_headers = self._tile_cache_headers(service)

        # Get service configuration
        configuration = service.get("configuration")
        if not isinstance(configuration, dict):
            configuration = {}
        tilematrixset = configuration.get("tilematrixset", "WebMercatorQuad")
        tilesize = configuration.get("tile_size", 256)
        tms = morecantile.tms.get(tilematrixset)

        minzoom = configuration.get("minzoom")
        if minzoom is None:
            minzoom = tms.minzoom
        maxzoom = configuration.get("maxzoom")
        if maxzoom is None:
            maxzoom = tms.maxzoom
        if z < minzoom or z > maxzoom:
            raise HTTPException(
                400,
                f"Invalid ZOOM level {z}. Should be between {minzoom} and {maxzoom}",
                headers=error_headers,
            )

        process = deepcopy(service["process"])

        load_nodes = self.get_load_nodes(process["process_graph"])

        # Force extent and size to the tile's, as service creation does, also
        # for a service stored before `load_stac` was a load node.
        for node in load_nodes:
            node["arguments"]["spatial_extent"] = {"from_parameter": "bounding_box"}
            node["arguments"]["width"] = tilesize
            node["arguments"]["height"] = tilesize

        tile_bounds = list(tms.xy_bounds(morecantile.Tile(x=x, y=y, z=z)))

        # A tile can be requested without credentials. Only the parameters
        # that the stored process declares are read from the query string.
        declared = {
            param["name"]
            for param in process.get("parameters") or []
            if isinstance(param, dict) and isinstance(param.get("name"), str)
        }
        query_params = self._parse_query_parameters(request, names=declared)

        # The tile parameters are set after the query parameters: a request
        # can't replace them.
        parameters = {
            **query_params,
            "spatial_extent_west": tile_bounds[0],
            "spatial_extent_south": tile_bounds[1],
            "spatial_extent_east": tile_bounds[2],
            "spatial_extent_north": tile_bounds[3],
            "spatial_extent_crs": tms.crs.to_epsg() or tms.crs.to_wkt(),
            "target_crs": tms.crs.to_epsg() or tms.crs.to_wkt(),
            "bounding_box": BoundingBox(
                west=tile_bounds[0],
                east=tile_bounds[2],
                south=tile_bounds[1],
                north=tile_bounds[3],
                crs=tms.crs.to_epsg(),
            ),
            "tile_x": x,
            "tile_y": y,
            "tile_z": z,
            "_openeo_user": user,
            "_openeo_service_id": service["id"],
        }
        if self.tile_store:
            parameters["_openeo_tile_store"] = self.tile_store

        # now,with the default parameters from the service configuration, We will fill the default values
        for param in process.get("parameters") or []:
            param_name = param.get("name")
            if (
                isinstance(param_name, str)
                and param_name not in parameters
                and not param_name.startswith(RESERVED_PARAMETER_PREFIX)
            ):
                default_value = param.get("default")
                if default_value is not None:
                    parameters[param_name] = default_value

        # Validate tile bounds against service extent
        service_extent = configuration.get("extent")
        self._validate_tile_bounds(tile_bounds, service_extent, tms, x, y, z)

        parsed_graph = OpenEOProcessGraph(pg_data=process)
        results_cache = make_results_cache(parsed_graph)
        process_registry = plan_process_registry(parsed_graph, self.process_registry)
        pg_callable = parsed_graph.to_callable(
            process_registry=process_registry,
            parameters=process.get("parameters"),
            results_cache=results_cache,
            # parameters=args,  # Use built-in parameter substitution instead of manual
        )

        # One pixel budget for the caller's rasters, also those read lazily
        # while the result is encoded.
        with caller_pixel_budget():
            try:
                img = pg_callable(named_parameters=parameters)
            except NoDataAvailable as e:
                if error_headers:
                    e.headers = error_headers  # type: ignore[attr-defined]
                raise

            # A tile graph without `save_result` gets PNG, the format of web
            # map tiles.
            img = encode_result(img, raster_format="PNG")
        return Response(img.data, media_type=img.media_type, headers=tile_headers)

    def register_routes(self):  # noqa: C901
        """Register Routes."""

        ###########################################################################################
        # L1 - Minimal https://openeo.org/documentation/1.0/developers/profiles/api.html#l1-minimal
        ###########################################################################################
        # Capabilities
        # Ref: https://openeo.org/documentation/1.0/developers/profiles/api.html#capabilities
        @self.router.get(
            "/",
            response_class=JSONResponse,
            summary="Information about the back-end",
            response_model=openapi.Capabilities,
            response_model_exclude_none=True,
            operation_id="capabilities",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                },
            },
            tags=["Capabilities"],
        )
        def openeo_root(request: Request):
            """Lists general information about the back-end, including which version
            and endpoints of the openEO API are supported. May also include billing
            information.

            """
            return {
                "api_version": openapi.OPENEO_VERSION,
                "backend_version": titiler_version,
                "stac_version": STAC_VERSION,
                "type": "Catalog",
                "id": "titiler-openeo",
                "title": "TiTiler for OpenEO",
                "description": "TiTiler OpenEO by [DevelopmentSeed](https://developmentseed.org)",
                "endpoints": [
                    {"path": route.path, "methods": route.methods}
                    for route in self.router.routes
                    if isinstance(route, APIRoute)
                ],
                "links": [
                    {
                        "href": self.url_for(request, "openeo_well_known"),
                        "rel": "version-history",
                        "type": "application/json",
                        "title": "List of supported openEO version",
                    },
                    {
                        "href": self.url_for(request, "openeo_collections"),
                        "rel": "data",
                        "title": "List of Datasets",
                        "type": "application/json",
                    },
                ],
                "conformsTo": [
                    "https://api.openeo.org/1.2.0",
                ],
            }

        # File Formats
        # Ref: https://openeo.org/documentation/1.0/developers/profiles/api.html#file-formats
        @self.router.get(
            "/file_formats",
            response_class=JSONResponse,
            summary="Supported file formats",
            response_model=openapi.FileFormats,
            response_model_exclude_none=True,
            operation_id="list-file-types",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                },
            },
            tags=[
                "Capabilities",
                "Data Processing",
            ],
        )
        def openeo_file_formats(request: Request):
            """Lists supported input and output file formats."""
            return file_formats_document()

        if isinstance(self.auth, OIDCAuth):

            @self.router.get(
                "/credentials/oidc",
                response_class=JSONResponse,
                summary="OpenID Connect authentication",
                response_model=openapi.OIDCProviders,
                response_model_exclude_none=True,
                operation_id="authenticate-oidc",
                responses={
                    200: {
                        "content": {
                            "application/json": {},
                        },
                        "description": "Lists the OpenID Connect Providers.",
                    },
                },
                tags=["Account Management"],
            )
            def openeo_credentials_oidc():
                """Lists the supported OpenID Connect providers (OP)."""
                if not isinstance(self.auth, OIDCAuth):
                    raise HTTPException(
                        status_code=501,
                        detail="OpenID Connect authentication not supported",
                    )

                return openapi.OIDCProviders(
                    providers=[
                        openapi.OIDCProvider(
                            id=self.auth.settings.oidc.provider_id,
                            # Not the discovery `issuer`: Entra's `common`
                            # endpoint returns a `{tenantid}` template there.
                            issuer=self.auth.authority,
                            title=self.auth.settings.oidc.title or "OpenID Connect",
                            scopes=self.auth.settings.oidc.scopes,
                            description=self.auth.settings.oidc.description
                            or "OpenID Connect Provider",
                            default_clients=[
                                openapi.OIDCDefaultClient(
                                    id=self.auth.settings.oidc.client_id,
                                    grant_types=self.auth.settings.oidc.grant_types,
                                    redirect_urls=(
                                        self.auth.settings.oidc.redirect_url or None
                                    ),
                                )
                            ],
                        )
                    ]
                )
        else:

            @self.router.get(
                "/credentials/basic",
                response_class=JSONResponse,
                summary="HTTP Basic authentication",
                response_model=CredentialsBasic,
                response_model_exclude_none=True,
                operation_id="authenticate-basic",
                responses={
                    200: {
                        "content": {
                            "application/json": {},
                        },
                    },
                },
                tags=["Account Management"],
            )
            def openeo_credentials_basic(token=Depends(self.auth.login)):
                """Checks the credentials provided through [HTTP Basic Authentication
                according to RFC 7617](https://www.rfc-editor.org/rfc/rfc7617.html) and returns
                an access token for valid credentials.

                """
                return token

        @self.router.get(
            "/me",
            response_class=JSONResponse,
            summary="Get information about the authenticated user",
            response_model=User,
            response_model_exclude_none=True,
            operation_id="get-current-user",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                    "description": "Information about the currently authenticated user.",
                },
                401: {
                    "description": "The request could not be fulfilled since it was not authenticated.",
                },
            },
            tags=["Account Management"],
        )
        def openeo_me(user=Depends(self.auth.validate)):
            """Get information about the currently authenticated user."""
            return user

        # Well-Known Document
        # Ref: https://openeo.org/documentation/1.0/developers/profiles/api.html#well-known-discovery
        @self.router.get(
            "/.well-known/openeo",
            response_class=JSONResponse,
            summary="Supported openEO versions",
            response_model=openapi.openEOVersions,
            response_model_exclude_none=True,
            operation_id="connect",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                },
            },
            tags=["Capabilities"],
        )
        def openeo_well_known(request: Request):
            """Lists all implemented openEO versions supported by the service provider. This endpoint is the Well-Known URI (see RFC 5785) for openEO."""
            return {
                "versions": [
                    {
                        "url": self.url_for(request, "openeo_root"),
                        "api_version": openapi.OPENEO_VERSION,
                    },
                ]
            }

        # Pre-defined Processes
        # Ref: https://openeo.org/documentation/1.0/developers/profiles/api.html#pre-defined-processes
        @self.router.get(
            "/processes",
            response_class=JSONResponse,
            summary="Supported predefined processes",
            response_model=openapi.Processes,
            response_model_exclude_none=True,
            operation_id="list-processes",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                },
            },
            tags=["Process Discovery"],
        )
        def openeo_processes(request: Request):
            """Lists all predefined processes and returns detailed process descriptions, including parameters and return values."""
            processes = [
                process.spec for process in self.process_registry[None].values()
            ]
            return {"processes": processes, "links": []}

        # Collections
        # Ref: https://openeo.org/documentation/1.0/developers/profiles/api.html#collections
        @self.router.get(
            "/collections",
            response_class=JSONResponse,
            summary="Basic metadata for all datasets",
            response_model=openapi.Collections,
            response_model_exclude_none=True,
            operation_id="list-collections",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                },
            },
            tags=["EO Data Discovery"],
        )
        def openeo_collections(request: Request):
            """Lists available collections with at least the required information."""
            collections = self.stac_client.get_collections()
            for collection in collections:
                # TODO: add links
                collection["links"] = []

            return {
                "collections": collections,
                "links": [],
            }

        # CollectionsId
        # Ref: https://openeo.org/documentation/1.0/developers/profiles/api.html#collections
        @self.router.get(
            r"/collections/{collection_id}",
            response_class=JSONResponse,
            summary="Full metadata for a specific dataset",
            response_model=openapi.Collection,
            response_model_exclude_none=True,
            operation_id="describe-collection",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                },
            },
            tags=["EO Data Discovery"],
        )
        def openeo_collection(
            request: Request,
            collection_id: Annotated[
                str,
                Path(description="STAC Collection Identifier"),
            ],
        ):
            """Lists **all** information about a specific collection specified by the identifier `collection_id`."""
            # Copy: the backend returns a shared cached dictionary.
            collection = dict(self.stac_client.get_collection(collection_id))

            # TODO: add more links
            collection["links"] = [
                {
                    "href": self.url_for(
                        request,
                        "openeo_collection_queryables",
                        collection_id=collection_id,
                    ),
                    "rel": "http://www.opengis.net/def/rel/ogc/1.0/queryables",
                    "type": "application/schema+json",
                    "title": "Queryables",
                }
            ]

            return collection

        # Queryables
        # Ref: https://api.openeo.org/#tag/EO-Data-Discovery/operation/list-collection-queryables
        @self.router.get(
            r"/collections/{collection_id}/queryables",
            response_class=JSONResponse,
            summary="Metadata filters for a specific dataset",
            operation_id="list-collection-queryables",
            responses={
                200: {
                    "content": {
                        "application/schema+json": {},
                    },
                },
            },
            tags=["EO Data Discovery"],
        )
        def openeo_collection_queryables(
            request: Request,
            collection_id: Annotated[
                str,
                Path(description="STAC Collection Identifier"),
            ],
        ):
            """Lists the properties that can be used in the `properties` argument of `load_collection`."""
            queryables = dict(self.stac_client.get_queryables(collection_id))
            queryables["$id"] = str(request.url)

            return JSONResponse(
                content=queryables, media_type="application/schema+json"
            )

        #############################################################################################
        # L3 - Advanced https://openeo.org/documentation/1.0/developers/profiles/api.html#l3-advanced
        #############################################################################################
        @self.router.get(
            "/conformance",
            response_class=JSONResponse,
            summary="Conformance classes this API implements",
            response_model=openapi.Conformance,
            response_model_exclude_none=True,
            operation_id="conformance",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                },
            },
            tags=["Capabilities"],
        )
        def openeo_conformance():
            """Lists all conformance classes specified in various standards that the implementation conforms to."""
            return {
                "conformsTo": [
                    "https://api.openeo.org/1.2.0",
                ]
            }

        @self.router.get(
            "/services",
            response_class=JSONResponse,
            summary="List all web services",
            response_model=openapi.Services,
            response_model_exclude_none=True,
            operation_id="list-services",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                    "description": "Array of secondary web service descriptions",
                },
            },
            tags=["Secondary Services"],
        )
        def openeo_services(request: Request, user=Depends(self.auth.validate)):
            """Lists all secondary web services."""
            services = self.services_store.get_user_services(user.user_id)

            # If services list is empty and default_services_file is configured, load default services
            if not services and self.default_services_file:
                try:
                    import json
                    import os

                    # Check if the file exists
                    if os.path.exists(self.default_services_file):
                        with open(self.default_services_file, "r") as f:
                            default_services_config = json.load(f)

                        # Create each service using the service configuration.
                        # An invalid entry is skipped, so it does not stop the
                        # other services from being created.
                        for name, service_data in default_services_config[
                            "services"
                        ].items():
                            # Extract just the service configuration, ignoring id and user_id
                            service_config = service_data.get("service", {})
                            if "id" in service_config:
                                del service_config[
                                    "id"
                                ]  # Remove the id as it will be generated

                            try:
                                body = openapi.ServiceInput(**service_config)
                            except ValidationError as e:
                                logger.error(
                                    f"Skipping invalid default service {name!r}: {e}"
                                )
                                continue

                            # Create the service
                            self._add_service(
                                user.user_id, body.model_dump(mode="json")
                            )

                        # Reload services after adding defaults
                        services = self.services_store.get_user_services(user.user_id)
                except Exception as e:
                    # Log the error but continue without default services
                    import logging

                    logging.error(f"Failed to load default services: {str(e)}")

            return {
                "services": [
                    {
                        **service,
                        "url": self.url_for(
                            request,
                            "openeo_xyz_service",
                            service_id=service["id"],
                            z="{z}",
                            x="{x}",
                            y="{y}",
                        ),
                    }
                    for service in services
                ],
                "links": [
                    {
                        "href": self.url_for(
                            request, "openeo_service", service_id=service["id"]
                        ),
                        "rel": "related",
                    }
                    for service in services
                ],
            }

        @self.router.get(
            "/services/{service_id}",
            response_class=JSONResponse,
            summary="Full metadata for a service",
            response_model=openapi.Service,
            response_model_exclude_none=True,
            operation_id="describe-service",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                    "description": "Details of the created service",
                },
                401: {
                    "description": "The request could not be fulfilled since it was not authenticated.",
                },
                403: {
                    "description": "The service is not public and the user is not its owner.",
                },
                404: {
                    "description": "The service with the specified identifier does not exist.",
                },
            },
            tags=["Secondary Services"],
        )
        def openeo_service(
            request: Request,
            service_id: str = Path(
                description="A per-backend unique identifier of the secondary web service, generated by the back-end during creation. MUST match the specified pattern.",
            ),
            user=Depends(self.auth.validate),
        ):
            """Lists all information about a secondary web service."""
            from titiler.openeo.services.auth import get_scope

            service = self.services_store.get_service(service_id)
            if not service:
                raise HTTPException(404, f"Could not find service: {service_id}")

            # Other users can read the metadata of public services only (for
            # example to show a shared service). Bearer auth is still required.
            if (
                service.get("user_id") != user.user_id
                and get_scope(service.get("configuration")) != "public"
            ):
                raise HTTPException(403, "User not authorized to read this service")

            # The access list is for the owner only.
            if service.get("user_id") != user.user_id and isinstance(
                service.get("configuration"), dict
            ):
                service = {
                    **service,
                    "configuration": {
                        k: v
                        for k, v in service["configuration"].items()
                        if k != "authorized_users"
                    },
                }

            return {
                **service,
                "url": self.url_for(
                    request,
                    "openeo_xyz_service",
                    service_id=service["id"],
                    z="{z}",
                    x="{x}",
                    y="{y}",
                ),
            }

        @self.router.get(
            "/process_graphs",
            response_class=JSONResponse,
            summary="List user-defined processes",
            response_model=udp_models.UserProcesses,
            response_model_exclude_none=True,
            operation_id="list-udp",
            tags=["Data Processing"],
        )
        def list_udps(
            request: Request,
            limit: int = Query(
                100, ge=0, description="Maximum number of UDPs to return"
            ),
            offset: int = Query(0, ge=0, description="Offset for pagination"),
            user=Depends(self.auth.validate),
        ):
            """List UDPs for the authenticated user."""
            udps = self.udp_store.list_udps(
                user_id=user.user_id, limit=limit, offset=offset
            )

            processes = []
            for udp in udps:
                processes.append(
                    {
                        "id": udp["id"],
                        "summary": udp.get("summary"),
                        "description": udp.get("description"),
                        "parameters": udp.get("parameters"),
                        "returns": udp.get("returns"),
                        "categories": udp.get("categories", []),
                        "deprecated": udp.get("deprecated", False),
                        "experimental": udp.get("experimental", False),
                        "process_graph": udp["process_graph"],
                    }
                )

            links = [
                {
                    "href": self.url_for(request, "list_udps"),
                    "rel": "self",
                }
            ]

            return {"processes": processes, "links": links}

        @self.router.get(
            "/process_graphs/{process_graph_id}",
            response_class=JSONResponse,
            summary="Full metadata for a user-defined process",
            response_model=udp_models.UserProcess,
            response_model_exclude_none=True,
            operation_id="describe-custom-process",
            tags=["Data Processing"],
        )
        def get_udp(
            process_graph_id: str,
            user=Depends(self.auth.validate),
        ):
            """Return full UDP definition for the authenticated user."""
            udp = self.udp_store.get_udp(user_id=user.user_id, udp_id=process_graph_id)
            if not udp:
                raise HTTPException(404, f"Could not find UDP: {process_graph_id}")

            process = {
                "id": udp["id"],
                "summary": udp.get("summary"),
                "description": udp.get("description"),
                "parameters": udp.get("parameters"),
                "returns": udp.get("returns"),
                "categories": udp.get("categories", []),
                "deprecated": udp.get("deprecated", False),
                "experimental": udp.get("experimental", False),
                "process_graph": udp["process_graph"],
            }

            for extra_field in ("exceptions", "examples", "links"):
                if udp.get(extra_field) is not None:
                    process[extra_field] = udp[extra_field]

            return process

        @self.router.delete(
            "/process_graphs/{process_graph_id}",
            response_class=Response,
            status_code=204,
            summary="Delete a user-defined process",
            operation_id="delete-custom-process",
            tags=["Data Processing"],
        )
        def delete_udp(
            process_graph_id: str,
            user=Depends(self.auth.validate),
        ):
            """Delete a UDP for the authenticated user."""
            try:
                self.udp_store.delete_udp(user_id=user.user_id, udp_id=process_graph_id)
            except ValueError as err:
                raise HTTPException(
                    404, f"Could not find UDP: {process_graph_id}"
                ) from err

            return Response(status_code=204)

        @self.router.post(
            "/validation",
            response_class=JSONResponse,
            summary="Validate a user-defined process (graph)",
            response_model=Dict[str, List[Dict[str, Any]]],
            response_model_exclude_none=True,
            operation_id="validate-custom-process",
            tags=["Data Processing"],
        )
        def validate_process_graph(
            body: udp_models.ProcessGraphValidation,
            user=Depends(self.auth.validate_optional),
        ):
            """Validate a process graph without executing it."""
            errors: List[Dict[str, Any]] = []

            raw_pg = body.model_dump().get("process_graph") or {}

            # Inline referenced UDPs so validation sees the fully-resolved graph
            # (a graph that extends a stored UDP is valid).
            try:
                raw_pg = self._resolve_udp_references(raw_pg, user)
            except CyclicUdpReference as err:
                # This endpoint reports what's wrong with a graph in its `errors`
                # list, not as an HTTP error -- a cycle is a finding like any
                # other, and there is no resolved graph left to validate.
                return {
                    "errors": [{"code": "ProcessGraphInvalid", "message": err.message}]
                }

            # Basic per-node validation against registry specs (structure and required params)
            for node_id, node in raw_pg.items():
                node_dict = (
                    node
                    if isinstance(node, dict)
                    else node.model_dump()
                    if hasattr(node, "model_dump")
                    else None
                )
                if not isinstance(node_dict, dict):
                    errors.append(
                        {
                            "code": "ProcessGraphInvalid",
                            "message": f"Process node '{node_id}' must be an object",
                        }
                    )
                    continue

                process_id = node_dict.get("process_id")
                if not process_id:
                    errors.append(
                        {
                            "code": "ProcessGraphInvalid",
                            "message": f"Process node '{node_id}' missing process_id",
                        }
                    )
                    continue

                if process_id not in self.process_registry[None]:
                    errors.append(
                        {
                            "code": "ProcessUnsupported",
                            "message": f"Process '{process_id}' not found in registry",
                        }
                    )
                    continue

                spec = self.process_registry[process_id].spec
                required_params = [
                    p
                    for p in spec.get("parameters", [])
                    if not p.get("optional", False)
                ]
                args = node_dict.get("arguments", {}) or {}
                for param_name in _missing_required_parameters(required_params, args):
                    errors.append(
                        {
                            "code": "ProcessParameterRequired",
                            "message": f"Required parameter '{param_name}' missing for process '{process_id}'",
                        }
                    )

            if errors:
                return {"errors": errors}

            try:
                parsed_graph = OpenEOProcessGraph(pg_data={"process_graph": raw_pg})
            except Exception as err:  # noqa: BLE001
                errors.append(
                    {
                        "code": "ProcessGraphInvalid",
                        "message": str(err),
                    }
                )
                return {"errors": errors}

            # Validate supported processes
            for _, node in parsed_graph.nodes:
                process_id = node.get("process_id")
                if process_id and process_id not in self.process_registry[None]:
                    errors.append(
                        {
                            "code": "ProcessUnsupported",
                            "message": f"Process '{process_id}' not found in registry",
                        }
                    )
                    continue

                if not process_id:
                    errors.append(
                        {
                            "code": "ProcessGraphInvalid",
                            "message": "Process node missing process_id",
                        }
                    )
                    continue

            # Validate argument schema against registry
            try:
                parsed_graph.to_callable(process_registry=self.process_registry)
            except Exception as err:  # noqa: BLE001
                msg = str(err)
                # Unresolvable parameters should not yield validation errors
                lower_msg = msg.lower()
                if "from_parameter" in lower_msg or "from parameter" in lower_msg:
                    # ignore unresolved user-supplied parameters
                    pass
                else:
                    errors.append({"code": "ProcessGraphInvalid", "message": msg})

            return {"errors": errors}

        @self.router.put(
            "/process_graphs/{process_graph_id}",
            response_class=JSONResponse,
            summary="Store a user-defined process",
            response_model=udp_models.UserProcess,
            response_model_exclude_none=True,
            operation_id="store-custom-process",
            tags=["Data Processing"],
        )
        def upsert_udp(
            process_graph_id: str,
            body: udp_models.UserProcess,
            user=Depends(self.auth.validate),
        ):
            """Create or replace a UDP for the authenticated user."""
            data = body.model_dump(exclude_none=True)
            # Enforce path ID over body ID to satisfy spec
            data["id"] = process_graph_id

            # Basic validation: ensure process graph exists
            if "process_graph" not in data or not data["process_graph"]:
                raise HTTPException(
                    400,
                    "process_graph is required and must not be empty",
                )

            # Validate processes exist -- as a predefined process or as one of the
            # user's own stored UDPs -- and required params are present. A UDP
            # reference is left as-is here (see below): only its existence and
            # required parameters are checked, not its shape.
            for node_id, node in data["process_graph"].items():
                node_dict = (
                    node
                    if isinstance(node, dict)
                    else node.model_dump()
                    if hasattr(node, "model_dump")
                    else None
                )
                if not isinstance(node_dict, dict):
                    raise InvalidProcessGraph(
                        f"Process node '{node_id}' must be an object"
                    )

                process_id = node_dict.get("process_id")
                if not process_id:
                    raise InvalidProcessGraph("Process node missing process_id")

                if process_id in self.process_registry[None]:
                    spec = self.process_registry[process_id].spec
                    required_params = [
                        p
                        for p in spec.get("parameters", [])
                        if not p.get("optional", False)
                    ]
                else:
                    try:
                        referenced_udp = self.udp_store.get_udp(
                            user_id=user.user_id, udp_id=process_id
                        )
                    except Exception as exc:  # noqa: BLE001
                        logger.warning(
                            "UDP store lookup failed for process_id=%r user_id=%r",
                            process_id,
                            user.user_id,
                            exc_info=True,
                        )
                        raise ServiceUnavailable(
                            "Could not reach the user-defined process store"
                        ) from exc
                    if not referenced_udp:
                        raise InvalidProcessGraph(
                            f"Process '{process_id}' not found in registry"
                        )
                    # A UDP parameter is required iff it has no default -- see
                    # the `default` property in the openEO API spec's
                    # `parameter` schema ("Required parameters SHOULD NOT
                    # specify a default value. Optional parameters SHOULD
                    # always specify a default value.").
                    required_params = [
                        p
                        for p in referenced_udp.get("parameters") or []
                        if "default" not in p
                    ]

                args = node_dict.get("arguments", {}) or {}
                for param_name in _missing_required_parameters(required_params, args):
                    raise InvalidProcessGraph(
                        f"Required parameter '{param_name}' missing for process '{process_id}'"
                    )

            # Validate argument schema against a resolved copy, so a reference to
            # another stored UDP doesn't fail here for lack of a predefined
            # implementation. The graph is still stored as submitted, below --
            # not this resolved copy -- so the reference stays live: edits to
            # the referenced UDP keep propagating instead of being frozen in at
            # store time (see resolve_udp_references' module docstring).
            try:
                resolved_for_validation = self._resolve_udp_references(
                    deepcopy(data["process_graph"]), user
                )
                parsed_graph = OpenEOProcessGraph(
                    pg_data={"process_graph": resolved_for_validation}
                )
                parsed_graph.to_callable(process_registry=self.process_registry)
            except (ServiceUnavailable, CyclicUdpReference):
                # Both already say precisely what went wrong; rewrapping would
                # bury a store outage, or the named cycle, under "Invalid
                # process graph: ...".
                raise
            except Exception as err:  # noqa: BLE001
                raise InvalidProcessGraph(f"Invalid process graph: {str(err)}") from err

            self.udp_store.upsert_udp(
                user_id=user.user_id,
                udp_id=process_graph_id,
                process_graph=data["process_graph"],
                parameters=data.get("parameters"),
                summary=data.get("summary"),
                description=data.get("description"),
                returns=data.get("returns"),
                categories=data.get("categories"),
                deprecated=data.get("deprecated", False),
                experimental=data.get("experimental", False),
                exceptions=data.get("exceptions"),
                examples=data.get("examples"),
                links=data.get("links"),
            )

            stored = self.udp_store.get_udp(
                user_id=user.user_id, udp_id=process_graph_id
            )
            if not stored:
                raise HTTPException(404, f"Could not find UDP: {process_graph_id}")

            return {
                "id": stored["id"],
                "summary": stored.get("summary"),
                "description": stored.get("description"),
                "parameters": stored.get("parameters"),
                "returns": stored.get("returns"),
                "categories": stored.get("categories", []),
                "deprecated": stored.get("deprecated", False),
                "experimental": stored.get("experimental", False),
                "process_graph": stored["process_graph"],
                "exceptions": stored.get("exceptions"),
                "examples": stored.get("examples"),
                "links": stored.get("links"),
            }

        @self.router.post(
            "/services",
            response_class=Response,
            summary="Publish a new service",
            response_model=openapi.Service,
            response_model_exclude_none=True,
            operation_id="create-service",
            responses={
                201: {
                    "headers": {
                        "Location": {
                            "description": "URL to the newly created service metadata",
                            "schema": {"type": "string"},
                        },
                        "OpenEO-Identifier": {
                            "description": "Unique identifier for the created service",
                            "schema": {"type": "string"},
                        },
                    },
                    "description": "The service has been created successfully.",
                },
                400: {
                    "description": "The request could not be fulfilled due to an error in the request content.",
                },
                401: {
                    "description": "The request could not be fulfilled since it was not authenticated.",
                },
                403: {
                    "description": "The request is not allowed.",
                },
                422: {
                    "description": "The request could not be fulfilled due to an error in the request content.",
                },
            },
            tags=["Secondary Services"],
        )
        def openeo_service_create(
            request: Request,
            body: openapi.ServiceInput,
            user=Depends(self.auth.validate),
        ):
            """Creates a new secondary web service."""
            service_def = body.model_dump(mode="json")

            # Check process and type are present
            if not body.process or not body.type:
                raise HTTPException(
                    422,
                    detail="Both 'process' and 'type' fields are required.",
                )

            self._prepare_service_process(service_def["process"], user)

            service_id = self._add_service(user.user_id, service_def)
            service = self.services_store.get_service(service_id)
            if not service:
                raise HTTPException(404, f"Could not find service: {service_id}")

            service_url = self.url_for(
                request, "openeo_service", service_id=service["id"]
            )

            return Response(
                status_code=201,
                headers={
                    "Location": service_url,
                    "openeo-identifier": service["id"],
                },
            )

        @self.router.delete(
            "/services/{service_id}",
            response_class=Response,
            summary="Delete a service",
            operation_id="delete-service",
            responses={
                204: {
                    "description": "The service has been successfully deleted.",
                },
                400: {
                    "description": "The request could not be fulfilled due to an error in the request content.",
                },
                401: {
                    "description": "The request could not be fulfilled since it was not authenticated.",
                },
                403: {
                    "description": "The request is not allowed.",
                },
                404: {
                    "description": "The service with the specified identifier does not exist.",
                },
            },
            tags=["Secondary Services"],
        )
        def openeo_service_delete(
            service_id: str = Path(
                description="A per-backend unique identifier of the secondary web service.",
            ),
            user=Depends(self.auth.validate),
        ):
            """Deletes all data related to this secondary web service."""
            service = self.services_store.get_service(service_id)
            if not service:
                raise HTTPException(404, f"Could not find service: {service_id}")

            if service.get("user_id") != user.user_id:
                raise HTTPException(403, "User not authorized to delete this service")

            self.services_store.delete_service(service_id)
            return Response(status_code=204)

        @self.router.patch(
            "/services/{service_id}",
            response_class=Response,
            summary="Modify a service",
            operation_id="update-service",
            responses={
                204: {
                    "description": "The service has been successfully modified.",
                },
                400: {
                    "description": "The request could not be fulfilled due to an error in the request content.",
                },
                401: {
                    "description": "The request could not be fulfilled since it was not authenticated.",
                },
                403: {
                    "description": "The request is not allowed.",
                },
                404: {
                    "description": "The service with the specified identifier does not exist.",
                },
                422: {
                    "description": "The request could not be fulfilled due to an error in the request content.",
                },
            },
            tags=["Secondary Services"],
        )
        def openeo_service_update(
            body: openapi.ServiceUpdateInput,
            service_id: str = Path(
                description="A per-backend unique identifier of the secondary web service.",
            ),
            user=Depends(self.auth.validate),
        ):
            """Updates an existing secondary web service.

            Only the fields in the request change. `configuration` is merged
            key by key: keys that the request leaves out stay, and a key set to
            `null` is removed. `scope` cannot be removed.
            """
            from titiler.openeo.services.auth import (
                check_authorized_users_scope,
                get_scope,
            )

            # Get existing service
            existing = self.services_store.get_service(service_id)
            if not existing:
                raise HTTPException(404, f"Could not find service: {service_id}")

            if existing.get("user_id") != user.user_id:
                raise HTTPException(403, "User not authorized to update this service")

            # Only fields present in the request are written: every store
            # merges them into the stored service, so a concurrent update of
            # another field is not overwritten with an old value.
            update_data = (
                body.model_dump(mode="json", exclude_none=True) if body else {}
            )

            # `configuration` is merged key by key, so a partial update does
            # not drop keys it does not repeat (for example `scope`). A key
            # set to null is removed.
            if "configuration" in update_data:
                body_configuration = update_data["configuration"]
                stored = existing.get("configuration")
                configuration = {
                    **(stored if isinstance(stored, dict) else {}),
                    **body_configuration,
                }
                configuration = {
                    k: v for k, v in configuration.items() if v is not None
                }

                # The access list applies to restricted services only: drop a
                # stored one when the scope changes away from restricted, and
                # refuse one sent in the request.
                if (
                    get_scope(configuration) != "restricted"
                    and "authorized_users" not in body_configuration
                ):
                    configuration.pop("authorized_users", None)
                try:
                    check_authorized_users_scope(configuration)
                except ValueError as e:
                    raise HTTPException(400, str(e)) from e

                update_data["configuration"] = configuration

            # A new process gets the same checks and preparation as on
            # creation (UDP inlining, validation, spatial extent rewrite).
            if "process" in update_data:
                self._prepare_service_process(update_data["process"], user)

            self.services_store.update_service(user.user_id, service_id, update_data)
            return Response(status_code=204)

        @self.router.get(
            "/service_types",
            response_class=JSONResponse,
            summary="Supported secondary web service protocols",
            response_model=openapi.ServiceTypes,
            response_model_exclude_none=True,
            operation_id="list-service-types",
            responses={
                200: {
                    "content": {
                        "application/json": {},
                    },
                    "description": "An object with a map containing all service names as keys and an object that defines supported configuration settings and process parameters.",
                },
            },
            tags=["Capabilities", "Secondary Services"],
        )
        def openeo_service_types(request: Request):
            """Lists supported secondary web service protocols."""
            return {
                "XYZ": {
                    "configuration": {
                        "tile_size": {
                            "default": 256,
                            "description": "Tile size in pixels.",
                            "type": "number",
                        },
                        "extent": {
                            "description": "Limits the XYZ service to the specified bounding box. In form of `[West, South, East, North]` in EPSG:4326 CRS.",
                            "type": "object",
                            "required": False,
                            "minItems": 4,
                            "maxItems": 4,
                            "items": {
                                "type": "number",
                                "description": "Extent value",
                            },
                        },
                        "minzoom": {
                            "default": 0,
                            "description": "Minimum Zoom level for the XYZ service.",
                            "type": "number",
                        },
                        "maxzoom": {
                            "default": 24,
                            "description": "Maximum Zoom level for the XYZ service.",
                            "type": "number",
                        },
                        "tilematrixset": {
                            "description": "TileMatrixSetId for the tiling grid to use.",
                            "type": "string",
                            "enum": [
                                "CanadianNAD83_LCC",
                                "EuropeanETRS89_LAEAQuad",
                                "WGS1984Quad",
                                "WebMercatorQuad",
                                "WorldCRS84Quad",
                                "WorldMercatorWGS84Quad",
                            ],
                            "default": "WebMercatorQuad",
                        },
                        "scope": {
                            "description": "Service access scope. private: only owner can access; restricted: any authenticated user can access; public: no authentication required",
                            "type": "string",
                            "enum": ["private", "restricted", "public"],
                            "default": "public",
                        },
                        "authorized_users": {
                            "description": "List of user IDs authorized to access the service when scope is restricted. If not specified, all authenticated users can access.",
                            "type": "array",
                            "items": {"type": "string", "description": "User ID"},
                            "required": False,
                        },
                    },
                    "process_parameters": [
                        {
                            "name": "spatial_extent_west",
                            "description": "The lower left corner for coordinate axis 1 of the extent currently shown to the consumer.",
                            "schema": {"type": "number"},
                        },
                        {
                            "name": "spatial_extent_south",
                            "description": "The lower left corner for coordinate axis 2 of the extent currently shown to the consumer.",
                            "schema": {"type": "number"},
                        },
                        {
                            "name": "spatial_extent_east",
                            "description": "The upper right corner for coordinate axis 1 of the extent currently shown to the consumer.",
                            "schema": {"type": "number"},
                        },
                        {
                            "name": "spatial_extent_north",
                            "description": "The upper right corner for coordinate axis 2 of the extent currently shown to the consumer.",
                            "schema": {"type": "number"},
                        },
                        {
                            "name": "spatial_extent_crs",
                            "description": "The Coordinate reference system of the extent.",
                            "schema": [
                                {
                                    "title": "EPSG Code",
                                    "type": "integer",
                                    "subtype": "epsg-code",
                                    "minimum": 1000,
                                },
                                {
                                    "title": "WKT2",
                                    "type": "string",
                                    "subtype": "wkt2-definition",
                                },
                            ],
                        },
                    ],
                    "title": "XYZ tiled web map",
                }
            }

        @self.router.post(
            "/result",
            response_class=Response,
            summary="Process and download data synchronously",
            response_model=openapi.Service,
            response_model_exclude_none=True,
            operation_id="compute-result",
            responses={
                200: {
                    "content": {
                        "image/png": {},
                        "image/jpeg": {},
                        "image/tiff": {},
                        "application/json": {},
                        "application/geo+json": {},
                        "text/csv": {},
                        "application/vnd.apache.parquet": {},
                        "application/geopackage+sqlite3": {},
                        "application/vnd.flatgeobuf": {},
                        "application/zip": {},
                    },
                    "description": "Return the result in the format of `save_result`.",
                },
                422: {
                    "description": "The request could not be fulfilled due to an error in the request content.",
                },
            },
            tags=["Data Processing"],
        )
        def openeo_result(
            request: Request,
            body: openapi.ResultRequest,
            user=Depends(self.auth.validate),
        ):
            """Executes a user-defined process directly (synchronously) and the result will be
            downloaded in the format specified in the process graph.

            """
            process = body.process.model_dump()

            # Inline any referenced UDPs before executing.
            if isinstance(process.get("process_graph"), dict):
                process["process_graph"] = self._resolve_udp_references(
                    process["process_graph"], user
                )

            # Parse query parameters for dynamic parameter substitution
            query_params = self._parse_query_parameters(request)
            query_params["_openeo_user"] = user

            # Set default parameter values from process definition
            parameters = query_params.copy()
            for param in process.get("parameters") or []:
                param_name = param.get("name")
                if (
                    isinstance(param_name, str)
                    and param_name not in parameters
                    and not param_name.startswith(RESERVED_PARAMETER_PREFIX)
                ):
                    default_value = param.get("default")
                    if default_value is not None:
                        parameters[param_name] = default_value

            parsed_graph = OpenEOProcessGraph(pg_data=process)
            results_cache = make_results_cache(parsed_graph)
            process_registry = plan_process_registry(
                parsed_graph, self.process_registry
            )
            pg_callable = parsed_graph.to_callable(
                process_registry=process_registry,
                parameters=process.get("parameters"),
                results_cache=results_cache,
            )
            with caller_pixel_budget():
                result = encode_result(pg_callable(named_parameters=parameters))

            headers = (
                {"Content-Disposition": f'attachment; filename="{result.filename}"'}
                if result.filename
                else None
            )
            return Response(result.data, media_type=result.media_type, headers=headers)

        @self.router.get(
            "/services/xyz/{service_id}/tiles/{z}/{x}/{y}",
            responses={
                200: {
                    "content": {
                        "image/png": {},
                        "image/jpeg": {},
                        "image/jpg": {},
                    },
                    "description": "Return an image.",
                },
                401: {
                    "description": "The service is not public and the request is not authenticated.",
                },
                403: {
                    "description": "The user is not allowed to access this service.",
                },
                404: {
                    "description": "The service does not exist or is disabled, or the tile has no data.",
                },
            },
            response_class=Response,
            operation_id="tile-service",
            tags=["Secondary Services"],
        )
        async def openeo_xyz_service(
            request: Request,
            service_id: Annotated[
                str,
                Path(
                    description="A per-backend unique identifier of the secondary web service, generated by the back-end during creation.",
                ),
            ],
            z: Annotated[
                int,
                Path(
                    description="Identifier (Z) selecting one of the scales defined in the TileMatrixSet and representing the scaleDenominator the tile.",
                ),
            ],
            x: Annotated[
                int,
                Path(
                    description="Column (X) index of the tile on the selected TileMatrix. It cannot exceed the MatrixHeight-1 for the selected TileMatrix.",
                ),
            ],
            y: Annotated[
                int,
                Path(
                    description="Row (Y) index of the tile on the selected TileMatrix. It cannot exceed the MatrixWidth-1 for the selected TileMatrix.",
                ),
            ],
            user=Depends(self.auth.validate_optional),
        ):
            """Create map tile.

            The tile is rendered in a worker thread. If the client disconnects
            (for example a map viewer that drops tiles when the user pans), the
            render stops at the next checkpoint of the read path.
            """
            try:
                return await run_cancellable(
                    request,
                    lambda: self._render_xyz_tile(request, service_id, z, x, y, user),
                )
            except RequestCancelled:
                logger.debug(
                    "Tile %s/%s/%s of service %s cancelled: client disconnected",
                    z,
                    x,
                    y,
                    service_id,
                )
                # Nobody reads this response: the client is gone.
                return Response(status_code=499, headers={"Cache-Control": "no-store"})
