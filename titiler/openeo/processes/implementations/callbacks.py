"""titiler.openeo.processes callback helpers.

The openEO executor (openeo_pg_parser_networkx) memoizes each callback node by id
in a ``results_cache`` dict SHARED across the whole graph. A process that invokes
a callback more than once (e.g. ``merge_cubes`` once per timestamp and band,
``aggregate_temporal`` once per interval, ``aggregate_spatial`` once per geometry)
therefore gets the FIRST call's result for every later call. The executor skips
the cache only for a callback node whose direct parent is ``aggregate_spatial`` or
``aggregate_temporal_period``, so a callback with more than one node is still hit.

Prefer evaluating a callback ONCE on stacked data (see apply.py). When the calls
cannot be vectorized, wrap the callback with :func:`recompute_each_call`.
"""

import inspect
from typing import Any, Callable, Dict, Optional, Sequence

# Named parameter that ``reduce_dimension`` and ``apply_dimension`` set to the
# labels of the dimension, so that a callback process (``array_element``,
# ``array_labels``, ``array_interpolate_linear``...) can use the labels of its
# labeled array (ADR 0016 §2.4, see labels.py). The leading underscore keeps it
# out of the way of real process parameters.
DIMENSION_LABELS_PARAMETER = "_dimension_labels"


def _callback_results_cache(callback: Callable) -> Optional[Dict[Any, Any]]:
    """Return the openEO executor's shared ``results_cache`` backing a callback.

    The callback compiled by openeo_pg_parser_networkx is a
    ``functools.partial(node_callable, ...)`` whose closure holds the
    ``results_cache`` dict. Returns ``None`` if the structure can't be
    introspected (e.g. a plain Python callable); degrade gracefully.
    """
    func = getattr(callback, "func", callback)  # unwrap functools.partial
    freevars = getattr(getattr(func, "__code__", None), "co_freevars", ()) or ()
    closure = getattr(func, "__closure__", None) or ()
    for name, cell in zip(freevars, closure):
        if name == "results_cache" and isinstance(cell.cell_contents, dict):
            return cell.cell_contents
    return None


def recompute_each_call(callback: Callable) -> Callable:
    """Wrap a callback so that the executor recomputes it on each call.

    The callback's ``results_cache`` is snapshot when wrapping and reset to that
    snapshot before each call: the callback's own nodes recompute, while upstream
    entries are preserved (no re-reads). Wrap after any upstream work that must
    stay cached, and before the first call.
    """
    cache = _callback_results_cache(callback)
    if cache is None:
        return callback
    baseline = dict(cache)

    def wrapper(*args: Any, **kwargs: Any) -> Any:
        cache.clear()
        cache.update(baseline)
        return callback(*args, **kwargs)

    return wrapper


def _accepts_named_parameters(callback: Callable) -> bool:
    """Return True if ``callback`` takes ``named_parameters`` or ``**kwargs``."""
    try:
        params = inspect.signature(callback).parameters.values()
    except (TypeError, ValueError):
        return True
    return any(
        p.name == "named_parameters" or p.kind is inspect.Parameter.VAR_KEYWORD
        for p in params
    )


def _plain_resolver_parameters(resolver: Callable) -> Optional[Dict[str, Any]]:
    """Return the parameters of a plain Python resolver, or None for a graph callback.

    A plain resolver has its own ``x`` and ``y`` parameters. A callback graph
    has neither: it reads them from ``named_parameters``.
    """
    try:
        parameters = inspect.signature(resolver).parameters
    except (TypeError, ValueError):
        return None
    if "x" in parameters and "y" in parameters:
        return dict(parameters)
    return None


def call_overlap_resolver(
    resolver: Callable,
    x: Any,
    y: Any,
    context: Optional[Any] = None,
    named_parameters: Optional[Dict[str, Any]] = None,
) -> Any:
    """Call an overlap resolver of ``merge_cubes`` with ``x``, ``y`` and ``context``.

    A callback graph resolves ``{"from_parameter": "x"}`` from
    ``named_parameters`` (as ``apply`` does), not from keyword arguments: a
    keyword ``x`` goes to the callback process itself, so only a process with
    parameters named ``x`` and ``y`` (``add``) worked, and ``max(data=[x, y])``
    failed. The enclosing ``named_parameters`` (for example a parameter of a
    UDP) are forwarded, with ``x``, ``y`` and ``context`` on top.

    A plain Python resolver, with its own ``x`` and ``y`` parameters, gets
    keyword arguments, and ``context`` if it takes it (also with ``**kwargs``).
    """
    plain = _plain_resolver_parameters(resolver)
    if plain is not None:
        keywords = {"x": x, "y": y}
        if "context" in plain or any(
            p.kind is inspect.Parameter.VAR_KEYWORD for p in plain.values()
        ):
            keywords["context"] = context
        return resolver(**keywords)
    return resolver(
        x,
        y,
        positional_parameters={"x": 0, "y": 1},
        named_parameters={
            **(named_parameters or {}),
            "x": x,
            "y": y,
            "context": context,
        },
    )


def call_reducer(
    reducer: Callable,
    data: Any,
    context: Optional[Any] = None,
    named_parameters: Optional[Dict[str, Any]] = None,
    labels: Optional[Sequence[Any]] = None,
) -> Any:
    """Call a reducer callback with ``data`` and, if given, ``context``.

    A callback graph resolves ``{"from_parameter": ...}`` references from
    ``named_parameters``, not from keyword arguments, so ``context`` is also
    passed there (as ``apply`` does) when the reducer accepts it. The enclosing
    ``named_parameters`` (e.g. the parameters of a UDP or a service) are
    forwarded too, with ``data`` and ``context`` on top. A plain Python reducer
    gets ``context`` as a keyword argument, and only ``data`` when there is no
    context.

    ``labels`` are the labels of ``data`` along its first axis, in the form
    that a callback gets (``labels.callback_label``). A callback graph gets
    them in ``DIMENSION_LABELS_PARAMETER``; a plain Python reducer does not.
    """
    if context is None and not named_parameters and labels is None:
        return reducer(data=data)
    if not _accepts_named_parameters(reducer):
        if context is None:
            return reducer(data=data)
        return reducer(data=data, context=context)
    parameters = {**(named_parameters or {}), "data": data, "context": context}
    if labels is not None:
        parameters[DIMENSION_LABELS_PARAMETER] = list(labels)
    return reducer(data=data, context=context, named_parameters=parameters)
