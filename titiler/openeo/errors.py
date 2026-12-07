"""titiler.openeo errors.

This module implements the OpenEO API error handling specification.
See: https://api.openeo.org/#section/API-Principles/Error-Handling
"""

import logging
from typing import Optional, Sequence

from fastapi import HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette import status


class OpenEOException(Exception):
    """Base class for OpenEO API exceptions."""

    def __init__(
        self,
        message: str,
        code: str,
        status_code: int = status.HTTP_400_BAD_REQUEST,
        id: Optional[str] = None,
        url: Optional[str] = None,
    ):
        """Initialize error with required OpenEO error fields.

        Args:
            message: Explains what went wrong and how to fix it
            code: Machine-readable error code
            status_code: HTTP status code
            id: Optional unique error instance identifier
            url: Optional URL with more information about the error
        """
        super().__init__(message)
        self.message = message
        self.code = code
        self.status_code = status_code
        self.id = id
        self.url = url

    def to_dict(self) -> dict:
        """Convert error to OpenEO API compliant dict format."""
        error = {
            "code": self.code,
            "message": self.message,
        }
        if self.id:
            error["id"] = self.id
        if self.url:
            error["url"] = self.url
        return error


class ExceptionHandler:
    """Class to handle all OpenEO API exceptions."""

    def __init__(self, logger: logging.Logger):
        """Initialize exception handler with a logger.

        Args:
            logger: Logger instance to log exceptions
        """
        self.logger = logger

    def _log(self, status_code: int, message: str, exc: Exception) -> None:
        """Log a server error (5xx) at ERROR with its traceback.

        A client error (4xx), such as a wrong password, is expected traffic:
        one WARNING line, as for a rejected OIDC token in `auth`. The line
        carries the status, since without a traceback nothing else does.
        """
        message = f"{message} (status {status_code})"
        if status_code >= 500:
            self.logger.error(message, exc_info=exc)
        else:
            self.logger.warning(message)

    def openeo_exception_handler(
        self, request: Request, exc: OpenEOException
    ) -> JSONResponse:
        """Handle OpenEO exceptions."""
        self._log(exc.status_code, f"OpenEO Exception {exc.code}: {exc.message}", exc)
        return JSONResponse(
            status_code=exc.status_code,
            content=exc.to_dict(),
            headers=getattr(exc, "headers", None),
        )

    def validation_exception_handler(
        self, request: Request, exc: RequestValidationError
    ) -> JSONResponse:
        """Handle FastAPI validation errors."""
        # str(exc) spans several lines, which line-based log shippers split.
        self._log(400, "Validation Error: " + " ".join(str(exc).split()), exc)
        return JSONResponse(
            status_code=400,
            content={
                "code": "InvalidRequest",
                "message": str(exc),
            },
        )

    def http_exception_handler(
        self, request: Request, exc: HTTPException
    ) -> JSONResponse:
        """Handle HTTP exceptions."""
        self._log(exc.status_code, f"HTTP Exception: {exc.detail}", exc)
        return JSONResponse(
            status_code=exc.status_code,
            content={
                "code": "Internal" if exc.status_code >= 500 else "InvalidRequest",
                "message": exc.detail,
            },
            headers=getattr(exc, "headers", None),
        )

    def general_exception_handler(
        self, request: Request, exc: Exception
    ) -> JSONResponse:
        """Handle general exceptions.

        This is a safety net for exceptions that are not (yet) raised as a
        specific ``OpenEOException`` subclass. ``ValueError``/``TypeError`` are
        treated as client-input errors, since process implementations raise
        them for bad parameter values/types; anything else is a genuine
        server fault, reported with the standardized ``Internal`` code (see
        https://github.com/Open-EO/openeo-api/blob/master/errors.json).
        """
        self.logger.error(f"General Exception: {str(exc)}", exc_info=exc)
        # Starlette can also call this handler outside the app middleware
        # (when `UnhandledExceptionMiddleware` re-raises), so the cache-control
        # middleware may not see its responses: set the header here.
        headers = {"Cache-Control": "no-store"}
        if isinstance(exc, (ValueError, TypeError)):
            return JSONResponse(
                status_code=400,
                content={
                    "code": "InvalidRequest",
                    "message": str(exc),
                },
                headers=headers,
            )
        return JSONResponse(
            status_code=500,
            content={
                "code": "Internal",
                "message": f"Server error: {exc}",
            },
            headers=headers,
        )


class ProcessParameterInvalid(OpenEOException):
    """Invalid parameter value or type."""

    def __init__(self, message: str):
        """Initialize error with invalid process parameter."""
        super().__init__(
            message=message,
            code="ProcessParameterInvalid",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class ProcessParameterRequired(OpenEOException):
    """A required process parameter is missing."""

    def __init__(self, parameter: str):
        """Initialize error with missing process parameter."""
        super().__init__(
            message=f"Required process parameter '{parameter}' is missing",
            code="ProcessParameterRequired",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class FormatUnsuitable(OpenEOException):
    """The output format can't store the data, or the back-end doesn't support it."""

    def __init__(self, message: str):
        """Initialize error with the unsuitable output format."""
        super().__init__(
            message=message,
            code="FormatUnsuitable",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class FeatureUnsupported(OpenEOException):
    """The functionality (process, parameter, ...) is not supported by this back-end."""

    def __init__(self, message: str):
        """Initialize error with the unsupported feature."""
        super().__init__(
            message=message,
            code="FeatureUnsupported",
            status_code=status.HTTP_501_NOT_IMPLEMENTED,
        )


class DigitalElevationModelInvalid(OpenEOException):
    """The specified elevation model is not supported or invalid."""

    def __init__(self, message: str):
        """Initialize error with the invalid elevation model."""
        super().__init__(
            message=message,
            code="DigitalElevationModelInvalid",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class NoDataAvailable(OpenEOException):
    """No data available for the requested extent."""

    def __init__(
        self, message: str = "There is no data available for the given extents"
    ):
        """Initialize error with no data available."""
        super().__init__(
            message=message,
            code="NoDataAvailable",
            status_code=status.HTTP_404_NOT_FOUND,
        )


class InvalidProcessGraph(OpenEOException):
    """The process graph is invalid."""

    def __init__(self, message: str):
        """Initialize error with invalid process graph."""
        super().__init__(
            message=message,
            code="InvalidProcessGraph",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class CyclicUdpReference(InvalidProcessGraph):
    """A chain of user-defined process references that loops back on itself."""

    def __init__(self, cycle: Sequence[str]):
        """Initialize error with the cycle, as the chain of process_ids that closes it."""
        self.cycle = list(cycle)
        super().__init__(
            message=(
                "User-defined processes reference each other in a cycle: "
                + " -> ".join(self.cycle)
            )
        )


class TemporalExtentEmpty(OpenEOException):
    """Invalid temporal extent."""

    def __init__(self):
        """Initialize error with empty temporal extent."""
        super().__init__(
            message="The temporal extent is empty. The second instant in time must be greater/later than the first instant in time",
            code="TemporalExtentEmpty",
            status_code=status.HTTP_422_UNPROCESSABLE_CONTENT,
        )


class AuthenticationRequired(OpenEOException):
    """Authentication is required."""

    def __init__(self):
        """Initialize error with authentication required."""
        super().__init__(
            message="Authentication is required to access this resource",
            code="AuthenticationRequired",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )


class AuthenticationFailed(OpenEOException):
    """Authentication failed."""

    def __init__(self):
        """Initialize error with authentication failed."""
        super().__init__(
            message="The provided credentials are invalid",
            code="AuthenticationFailed",
            status_code=status.HTTP_401_UNAUTHORIZED,
        )


class TokenInvalid(OpenEOException):
    """The bearer token is expired or invalid.

    On this code the openEO Python client refreshes the access token and retries.
    """

    def __init__(self, message: str):
        """Initialize error with the reason the token was rejected."""
        super().__init__(
            message=message,
            code="TokenInvalid",
            # 403 as errors.json says, not RFC 6750's 401: openeo-python-client
            # refreshes on 401 only from 0.26.0, but on 403 since 0.13.0.
            status_code=status.HTTP_403_FORBIDDEN,
        )
        self.headers = {"WWW-Authenticate": 'Bearer error="invalid_token"'}


class AccessDenied(OpenEOException):
    """Access to the resource is forbidden."""

    def __init__(self):
        """Initialize error with access denied."""
        super().__init__(
            message="You don't have permission to access this resource",
            code="AccessDenied",
            status_code=status.HTTP_403_FORBIDDEN,
        )


class ResourceNotFound(OpenEOException):
    """The requested resource was not found."""

    def __init__(self, resource_type: str, resource_id: str):
        """Initialize error with resource not found."""
        super().__init__(
            message=f"The requested {resource_type} with id '{resource_id}' does not exist",
            code="ResourceNotFound",
            status_code=status.HTTP_404_NOT_FOUND,
        )


class ServiceUnavailable(OpenEOException):
    """The service is temporarily unavailable."""

    def __init__(
        self,
        detail: str = "The service is temporarily unavailable",
        retry_after: Optional[int] = None,
    ):
        """Initialize error with service unavailable."""
        super().__init__(
            message=detail,
            code="ServiceUnavailable",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
        )
        if retry_after is not None:
            self.headers = {"Retry-After": str(retry_after)}


class OutputLimitExceeded(OpenEOException):
    """The output size exceeds the maximum allowed limit."""

    def __init__(
        self,
        width: int,
        height: int,
        max_pixels: int,
        items_count: Optional[int] = None,
        bands_count: Optional[int] = None,
    ):
        """Initialize error with output size limit exceeded."""
        total_pixels = width * height * (items_count or 1) * (bands_count or 1)
        message = (
            f"Estimated output size too large: {width}x{height} pixels"
            + (f" x {items_count} items" if items_count else "")
            + (f" x {bands_count} bands" if bands_count else "")
            + f" = {total_pixels:,} total pixels (max allowed: {max_pixels:,} pixels)"
        )
        super().__init__(
            message=message,
            code="OutputLimitExceeded",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class VectorFeatureLimitExceeded(OpenEOException):
    """A vector data cube has more geometries than the maximum allowed."""

    def __init__(self, process: str, max_features: int):
        """Initialize error with the process and the limit."""
        super().__init__(
            message=(
                f"{process} makes more than {max_features:,} geometries "
                f"(max allowed: {max_features:,}). Reduce the area, or group "
                "the values first (for example with a classification)."
            ),
            code="OutputLimitExceeded",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class VectorizeEdgeLimitExceeded(OpenEOException):
    """A raster has too many zone boundaries to convert into polygons."""

    def __init__(self, process: str, edges: int, max_edges: int):
        """Initialize error with the process, the edge count and the limit."""
        super().__init__(
            message=(
                f"{process}: the raster has {edges:,} pixel edges between "
                f"zones of different values (max allowed: {max_edges:,}). The "
                "polygons would be too many or too complex. Group the values "
                "first (for example with a classification), use a coarser "
                "resolution, or reduce the area."
            ),
            code="OutputLimitExceeded",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class UnitMismatch(OpenEOException):
    """A distance in metres is given for a CRS whose unit is not the metre."""

    def __init__(self, message: str):
        """Initialize error with the message."""
        super().__init__(
            message=message,
            code="UnitMismatch",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class DimensionNotAvailable(OpenEOException):
    """A process names a dimension that the data cube does not have."""

    def __init__(self, dimension: str):
        """Initialize error with the name of the dimension."""
        self.dimension = dimension
        super().__init__(
            message=f"A dimension with the name '{dimension}' does not exist.",
            code="DimensionNotAvailable",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class DimensionMissing(OpenEOException):
    """A process needs a dimension of a type that the data cube does not have."""

    def __init__(self, message: str):
        """Initialize error with the message of the process."""
        super().__init__(
            message=message,
            code="DimensionMissing",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class OverlapResolverMissing(OpenEOException):
    """Raised when overlapping data cubes have no overlap resolver specified."""

    def __init__(self) -> None:
        """Initialize error."""
        super().__init__(
            message="Overlapping data cubes, but no overlap resolver has been specified.",
            code="OverlapResolverMissing",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class IncompatibleGeometryTypes(OpenEOException):
    """merge_cubes: two vector data cubes with different base geometry types."""

    def __init__(self, message: str):
        """Initialize error with the geometry types."""
        super().__init__(
            message=message,
            code="IncompatibleGeometryTypes",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class GeometriesOverlap(OpenEOException):
    """apply_polygon: a pixel is in more than one polygon."""

    def __init__(self, message: str):
        """Initialize error with the overlapping polygons."""
        super().__init__(
            message=message,
            code="GeometriesOverlap",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class MixedCRSError(OpenEOException):
    """The input data contains mixed coordinate reference systems."""

    def __init__(self, found_crs: str, expected_crs: str):
        """Initialize error with mixed CRS details."""
        super().__init__(
            message=f"Mixed CRS in items: found {found_crs} but expected {expected_crs}",
            code="MixedCRSError",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class ItemsLimitExceeded(OpenEOException):
    """The number of items exceeds the maximum allowed limit."""

    def __init__(self, items_count: int, max_items: int):
        """Initialize error with items limit exceeded."""
        super().__init__(
            message=f"Number of items in the workflow pipeline exceeds maximum allowed: {items_count} (max allowed: {max_items})",
            code="ItemsLimitExceeded",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class UnsupportedSTACObject(OpenEOException):
    """The STAC object type is not supported."""

    def __init__(self, object_type: str):
        """Initialize error with unsupported STAC object type."""
        super().__init__(
            message=f"Unsupported STAC object type: {object_type}",
            code="UnsupportedSTACObject",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class STACLoadError(OpenEOException):
    """Failed to load STAC object from URL."""

    def __init__(self, url: str, error: str):
        """Initialize error with STAC loading failure details."""
        super().__init__(
            message=f"Failed to read STAC from URL: {url}. Error: {error}",
            code="STACLoadError",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class ArrayElementNotAvailable(OpenEOException):
    """The array has no element with the index or label."""

    def __init__(self, message: str):
        """Initialize error with the message."""
        super().__init__(
            message=message,
            code="ArrayElementNotAvailable",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class ArrayElementParameterMissing(OpenEOException):
    """`array_element` has neither `index` nor `label`."""

    def __init__(self) -> None:
        """Initialize error with the message of the specification."""
        super().__init__(
            message=(
                "The process `array_element` requires either the `index` or "
                "`label` parameter to be set."
            ),
            code="ArrayElementParameterMissing",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class ArrayElementParameterConflict(OpenEOException):
    """`array_element` has both `index` and `label`."""

    def __init__(self) -> None:
        """Initialize error with the message of the specification."""
        super().__init__(
            message=(
                "The process `array_element` only allows that either the "
                "`index` or the `label` parameter is set."
            ),
            code="ArrayElementParameterConflict",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class ArrayNotLabeled(OpenEOException):
    """A process needs a labeled array, but the array has no labels."""

    def __init__(self) -> None:
        """Initialize error with the message of the specification."""
        super().__init__(
            message=(
                "The array is not a labeled array, but the `label` parameter "
                "is set. Use the `index` instead."
            ),
            code="ArrayNotLabeled",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class DimensionExists(OpenEOException):
    """A dimension with the name already exists."""

    def __init__(self, message: str) -> None:
        """Initialize error with the message."""
        super().__init__(
            message=message,
            code="DimensionExists",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class DimensionLabelCountMismatch(OpenEOException):
    """`drop_dimension` on a dimension with more than one label."""

    def __init__(self, message: str) -> None:
        """Initialize error with the message."""
        super().__init__(
            message=message,
            code="DimensionLabelCountMismatch",
            status_code=status.HTTP_400_BAD_REQUEST,
        )


class DataCubeEmpty(OpenEOException):
    """`save_result` of a data cube without data (no slice, or zero bands)."""

    def __init__(self, message: str) -> None:
        """Initialize error with the message."""
        super().__init__(
            message=message,
            code="DataCubeEmpty",
            status_code=status.HTTP_400_BAD_REQUEST,
        )
