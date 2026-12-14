"""Process decorator for OpenEO parameter resolution.

This module provides the @process decorator which is the core mechanism for resolving
OpenEO process graph parameters. The decorator handles:
1. ParameterReference resolution (converting references to actual values)
2. Multiple parameter sources (args, kwargs, positional_parameters, named_parameters)
3. Type-based special parameter handling (User -> user_id, dict -> BoundingBox, etc.)
4. Type validation using Pydantic
5. Idempotent operation (safe for recursive/nested process calls)

Key Design Decisions:
- Removed "special_args" list to ensure ALL ParameterReference objects get resolved
- Made parameter handling idempotent to support recursive decorator calls
- Simplified parameter flow: all parameters end up in resolved_kwargs
- Support both OpenEO graph calls (with positional_parameters/named_parameters dicts)
  and regular Python function calls (with positional args)
"""

import inspect
import logging
import types
from functools import wraps
from typing import Any, Dict, Optional, Tuple, Union, get_args, get_origin

from geojson_pydantic import (
    Feature,
    FeatureCollection,
    GeometryCollection,
    LineString,
    MultiLineString,
    MultiPoint,
    MultiPolygon,
    Point,
    Polygon,
)
from openeo_pg_parser_networkx.pg_schema import (
    BoundingBox,
    Date,
    DateTime,
    ParameterReference,
    TemporalInterval,
    Time,
    Year,
)
from pydantic import BaseModel, TypeAdapter, ValidationError

from ...errors import (
    FeatureUnsupported,
    ProcessParameterInvalid,
    ProcessParameterRequired,
)
from .data_model import RasterStack
from .dimensions import BANDS_DIMENSION, BANDS_TYPE
from .vector_model import VectorCube

# Union of all GeoJSON types for validation
_GeoJSON = Union[
    Point,
    MultiPoint,
    LineString,
    MultiLineString,
    Polygon,
    MultiPolygon,
    GeometryCollection,
    Feature,
    FeatureCollection,
]
_geojson_adapter: TypeAdapter[_GeoJSON] = TypeAdapter(_GeoJSON)

logger = logging.getLogger(__name__)

# Arguments that may appear in named_parameters but should be removed
# if not explicitly in the function signature
_SPECIAL_OPENEO_ARGS = frozenset(["axis", "keepdims", "context", "dim_labels", "data"])


def _handle_positional_parameters(
    args: Tuple[Any, ...],
    positional_parameters: Dict[str, int],
    named_parameters: Dict[str, Any],
) -> None:
    """Map positional parameters to named parameters (idempotent).

    When the @process decorator calls a function that is also decorated with @process,
    this function may be called multiple times. We preserve already-resolved values
    and don't overwrite them with ParameterReference objects from inner decorator calls.

    Args:
        args: Tuple of positional arguments from function call
        positional_parameters: Maps parameter names to argument positions
        named_parameters: Dictionary to store mapped parameters (modified in place)
    """
    for arg_name, i in positional_parameters.items():
        existing = named_parameters.get(arg_name)
        # Keep existing value if it's already resolved (not a ParameterReference)
        if existing is not None and not isinstance(existing, ParameterReference):
            continue
        named_parameters[arg_name] = args[i]


def _resolve_positional_args(
    args: Tuple[Any, ...],
    named_parameters: Dict[str, Any],
    func_name: str,
) -> Tuple[Any, ...]:
    """Resolve ParameterReference objects in positional arguments.

    Args:
        args: Tuple of positional arguments
        named_parameters: Dictionary of parameter values
        func_name: Name of the function for error messages

    Returns:
        Tuple of resolved arguments (only those that were ParameterReferences)

    Raises:
        ProcessParameterRequired: If a parameter reference cannot be resolved
    """
    resolved = []
    for arg in args:
        if isinstance(arg, ParameterReference):
            if arg.from_parameter not in named_parameters:
                raise ProcessParameterRequired(
                    f"Parameter '{arg.from_parameter}' missing for process '{func_name}'"
                )
            resolved.append(named_parameters[arg.from_parameter])
    return tuple(resolved)


def _is_union(param_type: Any) -> bool:
    """Check if a type is a Union, written as ``Union[A, B]`` or ``A | B``.

    ``get_origin`` returns ``typing.Union`` for the first form and
    ``types.UnionType`` for the PEP 604 form, so both must be accepted.
    """
    return get_origin(param_type) in (Union, types.UnionType)


def _is_optional_type(param_type: Any) -> Tuple[bool, Any]:
    """Check if a type is Optional[T] and extract the underlying type.

    Args:
        param_type: Type annotation to check

    Returns:
        (is_optional, underlying_type): If optional, underlying_type is the non-None type
    """
    if not _is_union(param_type):
        return False, param_type

    args = get_args(param_type)
    if type(None) not in args:
        return False, param_type

    non_none = [a for a in args if a is not type(None)]
    if len(non_none) == 1:
        return True, non_none[0]
    if len(non_none) > 1:
        return True, Union[tuple(non_none)]
    return True, type(None)


def _is_string_type(param_type: Any) -> bool:
    """Check if a type is str or Optional[str]."""
    _, underlying = _is_optional_type(param_type)
    return underlying is str


def _convert_to_bounding_box(value: Any) -> BoundingBox:
    """Convert a dict to BoundingBox if needed."""
    if isinstance(value, BoundingBox):
        return value
    if isinstance(value, dict):
        return BoundingBox(
            west=value.get("west"),
            east=value.get("east"),
            south=value.get("south"),
            north=value.get("north"),
            crs=value.get("crs"),
        )
    return value


def _convert_to_temporal_interval(value: Any) -> TemporalInterval:
    """Convert a dict or list to TemporalInterval if needed."""
    if isinstance(value, TemporalInterval):
        return value
    if isinstance(value, dict):
        return TemporalInterval([value.get("start"), value.get("end")])
    if isinstance(value, list) and len(value) == 2:
        return TemporalInterval(value)
    return value


def _resolve_special_parameter(
    param_name: str,
    param_value: Any,
    param_type: Any,
) -> Any:
    """Handle special parameters based on type annotation.

    Transforms:
    - User objects to user_id string (when param_name is _openeo_user and type is str)
    - Dicts to BoundingBox or TemporalInterval objects
    """
    # Extract user_id from User objects when string type expected
    if param_name == "_openeo_user" and _is_string_type(param_type):
        return param_value.user_id

    _, effective_type = _is_optional_type(param_type)

    if effective_type == BoundingBox:
        return _convert_to_bounding_box(param_value)
    # A parameter that takes a bounding box or GeoJSON (load_collection
    # spatial_extent): convert only the dicts that are a bounding box.
    if (
        _accepts_type(param_type, BoundingBox)
        and isinstance(param_value, dict)
        and "west" in param_value
    ):
        return _convert_to_bounding_box(param_value)
    if effective_type == TemporalInterval:
        return _convert_to_temporal_interval(param_value)

    return param_value


def _accepts_type(param_type: Any, target: Any) -> bool:
    """Return True if ``param_type`` is ``target`` or a Union that contains it."""
    if param_type is target:
        return True
    if _is_union(param_type):
        return any(_accepts_type(t, target) for t in get_args(param_type))
    return False


# Wrappers the graph parser builds from date and time strings
_PARSED_TEMPORAL_TYPES = (Year, Date, DateTime, Time)


def _temporal_to_label(value: Any) -> Any:
    """Serialize a value parsed from a date or time string back to a string."""
    if isinstance(value, Date):
        return value.root.date().isoformat()
    if isinstance(value, Year):
        return f"{value.root.year:04d}"
    root = getattr(value, "root", value)
    return root.isoformat() if hasattr(root, "isoformat") else root


def _uncoerce_temporal_values(
    resolved_kwargs: Dict[str, Any], param_types: Dict[str, Any]
) -> None:
    """Turn parsed temporal values back into strings where none is expected.

    The graph parser converts every array of two date strings to a
    ``TemporalInterval`` and every date string to a ``Date``/``DateTime``, also
    when the parameter is a plain array or string (for example ``labels`` of
    ``aggregate_temporal`` or ``label`` of ``array_element``). Only parameters
    that declare ``TemporalInterval`` keep the parsed interval (#438).
    """
    for name, value in resolved_kwargs.items():
        param_type = param_types.get(name)
        if (
            param_type is None
            or param_type is inspect.Parameter.empty
            or param_type is Any
        ):
            continue
        if isinstance(value, TemporalInterval):
            if not _accepts_type(param_type, TemporalInterval):
                resolved_kwargs[name] = [_temporal_to_label(v) for v in value.root]
        elif isinstance(value, _PARSED_TEMPORAL_TYPES):
            if _accepts_type(param_type, str):
                resolved_kwargs[name] = _temporal_to_label(value)


def _resolve_nested(
    value: Any,
    named_parameters: Dict[str, Any],
    func_name: str,
) -> Any:
    """Recursively resolve ParameterReference objects nested inside lists or dicts.

    This is needed for the ``context`` argument of callbacks (apply, apply_dimension,
    reduce_dimension, etc.), which the openEO spec designates as the mechanism for
    passing outer UDP parameters into a child process graph. When a caller writes
    ``context=[indicator, min_value]``, the parser produces
    ``context=[ParameterReference("indicator"), ParameterReference("min_value")]``;
    those refs must be resolved before the callback receives the value.

    References that are NOT in ``named_parameters`` are left unchanged — they belong
    to a nested callback scope (e.g. a ``properties`` filter sub-graph) and will be
    resolved when that callback executes.
    """
    if isinstance(value, ParameterReference):
        ref_name = value.from_parameter
        if ref_name not in named_parameters:
            # Leave callback-scoped refs (e.g. {"from_parameter": "value"} inside a
            # properties filter) intact; they are not outer-scope parameters.
            return value
        return named_parameters[ref_name]
    if type(value) is list:
        return [_resolve_nested(item, named_parameters, func_name) for item in value]
    if type(value) is dict:
        return {
            k: _resolve_nested(v, named_parameters, func_name) for k, v in value.items()
        }
    return value


def _resolve_kwargs(
    kwargs: Dict[str, Any],
    named_parameters: Dict[str, Any],
    param_types: Dict[str, Any],
    func_name: str,
) -> Dict[str, Any]:
    """Resolve ParameterReference objects in keyword arguments.

    All ParameterReference objects are resolved from named_parameters.
    Special parameter transformations (User->user_id, dict->BoundingBox) are applied.
    Special OpenEO args (context, axis, etc.) are skipped if they reference
    non-existent parameters, as they will be removed later if not in the function signature.

    Raises:
        ProcessParameterRequired: If a required parameter reference cannot be resolved
    """
    resolved = {}
    for key, value in kwargs.items():
        if not isinstance(value, ParameterReference):
            resolved[key] = _resolve_nested(value, named_parameters, func_name)
            continue

        ref_name = value.from_parameter
        if ref_name not in named_parameters:
            # Skip special OpenEO args that reference non-existent parameters
            # They will be removed later by _handle_special_args if not in signature
            if key in _SPECIAL_OPENEO_ARGS:
                continue
            raise ProcessParameterRequired(
                f"Parameter '{ref_name}' missing for process '{func_name}'"
            )

        resolved_value = named_parameters[ref_name]
        if key in param_types:
            resolved_value = _resolve_special_parameter(
                ref_name, resolved_value, param_types[key]
            )
        resolved[key] = resolved_value

    return resolved


def _handle_special_args(
    resolved_kwargs: Dict[str, Any],
    func_signature: inspect.Signature,
) -> None:
    """Remove OpenEO special arguments not in function signature."""
    for arg in _SPECIAL_OPENEO_ARGS:
        if arg not in func_signature.parameters:
            resolved_kwargs.pop(arg, None)


def _is_array_like_union(non_none_types: list, args: tuple) -> str:
    """Check if a Union type represents an ArrayLike type.

    Returns "array" or "array or null" if array-like, empty string otherwise.
    Uses heuristic: 70%+ of types are array indicators or primitives.
    """
    type_strs = [str(t) for t in non_none_types]
    array_keywords = ("array", "sequence", "_SupportsArray", "ndarray")
    primitives = (bool, int, float, complex, str, bytes)

    array_count = sum(
        1 for ts in type_strs if any(k in ts.lower() for k in array_keywords)
    )
    primitive_count = sum(1 for t in non_none_types if t in primitives)
    total = array_count + primitive_count

    if total >= len(non_none_types) * 0.7:
        return "array or null" if type(None) in args else "array"
    return ""


def _handle_union_types(args: tuple) -> str:
    """Convert Union type to human-readable OpenEO name."""
    non_none = [a for a in args if a is not type(None)]

    if len(non_none) == 1:
        base = _type_to_openeo_name(non_none[0])
        return f"{base} or null" if type(None) in args else base

    # Check for array-like union
    result = _is_array_like_union(non_none, args)
    if result:
        return result

    # Multiple distinct types - deduplicate names
    names = [_type_to_openeo_name(t) for t in non_none]
    unique = list(dict.fromkeys(names))  # Preserves order, removes duplicates
    return " or ".join(unique)


# Mapping of Python types to OpenEO type names
_TYPE_TO_OPENEO = {
    int: "integer",
    float: "number",
    str: "string",
    bool: "boolean",
    dict: "object",
    type(None): "null",
}


def _type_to_openeo_name(param_type: Any) -> str:
    """Convert a Python type annotation to OpenEO type name for error messages."""
    # Handle None type
    if param_type is type(None):
        return "null"

    # Handle ArrayLike before Union (string check)
    type_str = str(param_type)
    if "ArrayLike" in type_str or "ndarray" in type_str:
        return "array"

    # Handle Union/Optional
    if _is_union(param_type):
        return _handle_union_types(get_args(param_type))

    # Handle dict types
    if param_type is dict or (
        hasattr(param_type, "__origin__") and param_type.__origin__ is dict
    ):
        return "object"

    # Handle basic types
    if param_type in _TYPE_TO_OPENEO:
        return _TYPE_TO_OPENEO[param_type]

    # Handle custom types by name
    if hasattr(param_type, "__name__"):
        name = param_type.__name__
        if name == "RasterStack":
            return "datacube"
        if name == "VectorCube":
            return "vector datacube"
        return name

    return str(param_type)


def _value_to_openeo_name(value: Any) -> str:
    """Convert a value's type to OpenEO type name for error messages."""
    if value is None:
        return "null"

    # Handle OpenEO schema types first
    if isinstance(value, BoundingBox):
        return "bounding-box"
    if isinstance(value, TemporalInterval):
        return "temporal-interval"
    # RasterStack is a dict subclass, so check it first for explicit typing
    if isinstance(value, RasterStack):
        return "datacube"
    if isinstance(value, VectorCube):
        return "vector datacube"
    if isinstance(value, dict):
        # Validate as GeoJSON using geojson-pydantic
        try:
            _geojson_adapter.validate_python(value)
            return "geojson"
        except ValidationError:
            return "object"
    if hasattr(value, "__array__"):
        return "array"

    return _TYPE_TO_OPENEO.get(type(value), type(value).__name__)


def _is_rasterstack_type_expected(param_type: Any) -> bool:
    """Check if the parameter type explicitly expects a RasterStack.

    Only matches RasterStack directly or as part of a Union.
    Plain dict annotations do not qualify — RasterStack is a specialized
    datacube type that should be explicitly declared.
    """
    if _is_union(param_type):
        actual_types = [a for a in get_args(param_type) if a is not type(None)]
        return any(t is RasterStack for t in actual_types)

    return param_type is RasterStack


def _accepts_dict(param_type: Any) -> bool:
    """Return True if ``param_type`` is a dict type or a Union that contains one."""
    if _is_union(param_type):
        return any(_accepts_dict(t) for t in get_args(param_type))
    return param_type is dict or get_origin(param_type) is dict


def _accepts_vector_cube(param_type: Any) -> bool:
    """Return True if the parameter takes a VectorCube as it is (or any value)."""
    return _accepts_type(param_type, VectorCube) or _accepts_type(param_type, Any)


def _convert_vector_cubes(
    resolved_kwargs: Dict[str, Any], param_types: Dict[str, Any]
) -> None:
    """Give GeoJSON to the parameters that take a dict but not a vector cube.

    Geometry parameters such as ``mask`` of ``mask_polygon`` or
    ``spatial_extent`` of ``load_collection`` are typed as a dict. A vector
    data cube is valid there in openEO, so it is converted to a GeoJSON
    FeatureCollection in EPSG:4326 (ADR 0014 §2.2).
    """
    for name, value in resolved_kwargs.items():
        if not isinstance(value, VectorCube):
            continue
        param_type = param_types.get(name)
        if param_type is None or param_type is inspect.Parameter.empty:
            continue
        if not _accepts_vector_cube(param_type) and _accepts_dict(param_type):
            resolved_kwargs[name] = value.to_feature_collection()


# The openEO processes whose data cube parameter accepts a vector data cube
# in the specification (ADR 0014 §7), when the implementation here does not
# accept one yet. A vector data cube gives `FeatureUnsupported` for them, not
# "needs a raster data cube". Remove a process when it accepts vector cubes.
VECTOR_CUBE_NOT_YET_SUPPORTED = frozenset(
    {
        "aggregate_temporal",
        "aggregate_temporal_period",
        "apply_dimension",
    }
)

_RASTER_CUBE = "a raster data cube (dimensions x and y)"
_VECTOR_CUBE = "a vector data cube (dimension geometry)"


def _hint(processes: Tuple[str, ...], func_name: str, action: str) -> str:
    """Return " Use a or b to <action>.", without the process that failed."""
    names = [name for name in processes if name != func_name]
    if not names:
        return ""
    joined = names[0] if len(names) == 1 else ", ".join(names[:-1]) + " or " + names[-1]
    return f" Use {joined} to {action}."


def _reject_vector_cube(param_name: str, param_type: Any, func_name: str) -> None:
    """Raise a clear error for a vector data cube that the parameter does not take.

    `FeatureUnsupported` (501) only for a data cube parameter of a process that
    openEO allows on vector cubes: a vector cube in another parameter (for
    example the `name` text of `add_dimension`) is an invalid request (400).
    """
    if func_name in VECTOR_CUBE_NOT_YET_SUPPORTED and _is_rasterstack_type_expected(
        param_type
    ):
        raise FeatureUnsupported(
            f"Process '{func_name}' does not support vector data cubes yet "
            f"(parameter '{param_name}')."
        )
    if _is_rasterstack_type_expected(param_type):
        raise ProcessParameterInvalid(
            f"Process '{func_name}' needs {_RASTER_CUBE} for the parameter "
            f"'{param_name}', but got {_VECTOR_CUBE}."
            + _hint(("vector_to_raster",), func_name, "convert it")
        )
    raise ProcessParameterInvalid(
        f"Parameter '{param_name}' in process '{func_name}': "
        f"expected '{_type_to_openeo_name(param_type)}' but got 'vector datacube'"
    )


def _validate_datacube_param(
    param_name: str, param_value: Any, param_type: Any, func_name: str
) -> None:
    """Validate that datacube values are expected by the parameter type.

    Only RasterStack and VectorCube instances are treated as datacubes. Plain
    dicts are not pre-rejected here; they fall through to Pydantic validation
    instead.
    """
    if isinstance(param_value, VectorCube):
        if not _accepts_vector_cube(param_type):
            _reject_vector_cube(param_name, param_type, func_name)
        return

    if not isinstance(param_value, RasterStack):
        return

    if _accepts_type(param_type, VectorCube) and not _is_rasterstack_type_expected(
        param_type
    ):
        raise ProcessParameterInvalid(
            f"Process '{func_name}' needs {_VECTOR_CUBE} for the parameter "
            f"'{param_name}', but got {_RASTER_CUBE}."
            + _hint(
                ("raster_to_vector", "aggregate_spatial", "load_geojson"),
                func_name,
                "make a vector data cube",
            )
        )

    if not _is_rasterstack_type_expected(param_type):
        raise ProcessParameterInvalid(
            f"Parameter '{param_name}' in process '{func_name}': "
            f"expected '{_type_to_openeo_name(param_type)}' but got '{_value_to_openeo_name(param_value)}'"
        )


def _validate_basemodel_param(param_value: Any, param_type: Any) -> bool:
    """Check if BaseModel value matches expected type. Returns True if valid/skip."""
    if not isinstance(param_value, BaseModel):
        return False

    _, underlying = _is_optional_type(param_type)
    origin = get_origin(underlying)
    check_type = origin if origin is not None else underlying

    try:
        if isinstance(check_type, type) and isinstance(param_value, check_type):
            return True
    except TypeError:
        pass
    return False


def _validate_with_pydantic(
    param_name: str, param_value: Any, param_type: Any, func_name: str
) -> None:
    """Validate parameter using Pydantic TypeAdapter."""
    try:
        TypeAdapter(param_type).validate_python(param_value)
    except ValidationError as e:
        raise ProcessParameterInvalid(
            f"Parameter '{param_name}' in process '{func_name}': "
            f"expected '{_type_to_openeo_name(param_type)}' but got '{_value_to_openeo_name(param_value)}'. "
            f"Details: {e}"
        ) from e
    except Exception:
        logger.debug(f"Could not validate '{param_name}' with type '{param_type}'")


def _validate_parameter_types(
    resolved_kwargs: Dict[str, Any],
    param_types: Dict[str, Any],
    func_name: str,
) -> None:
    """Validate parameter types using Pydantic.

    Catches common type mismatches:
    - None values for non-Optional types
    - Datacubes (dict/RasterStack) passed to array parameters
    - General type mismatches via Pydantic validation
    """
    for param_name, param_value in resolved_kwargs.items():
        param_type = param_types.get(param_name)
        if (
            param_type is None
            or param_type is inspect.Parameter.empty
            or param_type is Any
        ):
            continue

        # Handle None values
        if param_value is None:
            is_optional, _ = _is_optional_type(param_type)
            if not is_optional:
                raise ProcessParameterInvalid(
                    f"Parameter '{param_name}' in process '{func_name}' cannot be None"
                )
            continue

        # Check datacube/dict type mismatches
        _validate_datacube_param(param_name, param_value, param_type, func_name)

        # A vector cube that passed the check above needs no Pydantic validation
        if isinstance(param_value, VectorCube):
            continue

        # Skip already-validated BaseModel instances
        if _validate_basemodel_param(param_value, param_type):
            continue

        # General Pydantic validation
        _validate_with_pydantic(param_name, param_value, param_type, func_name)


def _auto_map_positional_parameters(
    args: Tuple[Any, ...],
    sig: inspect.Signature,
) -> Dict[str, int]:
    """Create positional_parameters mapping from function signature for regular Python calls."""
    if not args:
        return {}

    param_names = [
        p
        for p in sig.parameters.keys()
        if p not in ("positional_parameters", "named_parameters")
    ]
    return {param_names[i]: i for i in range(min(len(args), len(param_names)))}


def _resolve_parameter_reference(
    param_name: str,
    value: ParameterReference,
    named_parameters: Dict[str, Any],
    param_types: Dict[str, Any],
    func_name: str,
) -> Optional[Any]:
    """Resolve a single ParameterReference. Returns None if circular reference detected."""
    ref_param = value.from_parameter

    if ref_param not in named_parameters:
        raise ProcessParameterRequired(
            f"Parameter '{ref_param}' missing for process '{func_name}'"
        )

    resolved = named_parameters[ref_param]

    # Circular reference check
    if isinstance(resolved, ParameterReference):
        logger.warning(
            f"Parameter {param_name} references {ref_param} which is also a ParameterReference"
        )
        return None

    # Apply special parameter transformations
    param_type = param_types.get(param_name)
    if param_type and param_type != inspect.Parameter.empty:
        resolved = _resolve_special_parameter(ref_param, resolved, param_type)

    return resolved


def _extract_remaining_parameters(
    sig: inspect.Signature,
    resolved_kwargs: Dict[str, Any],
    named_parameters: Dict[str, Any],
    param_types: Dict[str, Any],
    func_name: str,
) -> None:
    """Extract parameters from named_parameters that weren't in kwargs (modifies resolved_kwargs)."""
    skip_params = {"positional_parameters", "named_parameters"}

    for param_name in sig.parameters:
        if param_name in resolved_kwargs or param_name in skip_params:
            continue

        if param_name not in named_parameters:
            continue

        value = named_parameters[param_name]

        if isinstance(value, ParameterReference):
            resolved = _resolve_parameter_reference(
                param_name, value, named_parameters, param_types, func_name
            )
            if resolved is not None:
                resolved_kwargs[param_name] = resolved
        else:
            resolved_kwargs[param_name] = value


def _carry_dimension_names(data: Any, result: Any) -> None:
    """Copy the dimension names of the input cube `data` to the result.

    Many processes make a new stack from the images of their input, which
    loses the dimension names set by `rename_dimension`, `drop_dimension` or
    `add_dimension` (ADR 0016 §2.5). The registry wraps every process with
    `process`, so this one place keeps them. A process that sets the names of
    its result itself is not changed.
    """
    if (
        not isinstance(result, RasterStack)
        or not isinstance(data, RasterStack)
        or result is data
        or result._dimension_names is not None
        or data._dimension_names is None
    ):
        return
    names = data.dimension_names_by_type()
    if names[BANDS_TYPE] is None and len(result.band_names) > 1:
        # The result has more than one band, so it has a bands dimension.
        names[BANDS_TYPE] = BANDS_DIMENSION
    result._dimension_names = names


def process(f):
    """Handle parameter resolution in the OpenEO processing pipeline.

    This decorator resolves OpenEO ParameterReference objects and handles two calling patterns:

    1. OpenEO Process Graph Calls:
       function(positional_parameters={"x": 0}, named_parameters={"x": value})

    2. Regular Python Calls:
       function(x, y, z) or function(x=1, y=2)

    The decorator is idempotent - nested @process calls won't re-resolve already-resolved values.
    """

    @wraps(f)
    def wrapper(
        *args,
        positional_parameters: Optional[Dict[str, int]] = None,
        named_parameters: Optional[Dict[str, Any]] = None,
        **kwargs,
    ):
        # Initialize defaults
        positional_parameters = positional_parameters or {}
        named_parameters = named_parameters or {}

        sig = inspect.signature(f)
        param_types = {name: p.annotation for name, p in sig.parameters.items()}

        # Auto-map positional args for regular Python calls
        if args and not positional_parameters:
            positional_parameters = _auto_map_positional_parameters(args, sig)

        # Map positional args to named_parameters (idempotent)
        _handle_positional_parameters(args, positional_parameters, named_parameters)

        # Resolve ParameterReferences in kwargs
        resolved_kwargs = _resolve_kwargs(
            kwargs, named_parameters, param_types, f.__name__
        )

        # Extract remaining parameters from named_parameters
        _extract_remaining_parameters(
            sig, resolved_kwargs, named_parameters, param_types, f.__name__
        )

        # Remove OpenEO special args not in signature
        _handle_special_args(resolved_kwargs, sig)

        # Pass named_parameters if function expects it
        if "named_parameters" in sig.parameters:
            resolved_kwargs["named_parameters"] = named_parameters

        # Undo the parser's date coercion for plain array and string parameters
        _uncoerce_temporal_values(resolved_kwargs, param_types)

        # Give GeoJSON to geometry parameters that are given a vector cube
        _convert_vector_cubes(resolved_kwargs, param_types)

        # Validate parameter types
        _validate_parameter_types(resolved_kwargs, param_types, f.__name__)

        logger.debug(f"Running {f.__name__} with: {list(resolved_kwargs.keys())}")

        result = f(**resolved_kwargs)
        _carry_dimension_names(resolved_kwargs.get("data"), result)
        return result

    return wrapper
