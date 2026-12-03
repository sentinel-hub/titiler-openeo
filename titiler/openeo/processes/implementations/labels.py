"""Labeled arrays in callbacks (ADR 0016 §2.4).

A callback of `reduce_dimension` or `apply_dimension` gets the values along
a dimension as a labeled array. The array itself is a plain (masked) numpy
array. Its labels go next to it, in the named parameter
`callbacks.DIMENSION_LABELS_PARAMETER`, as in openeo-processes-dask
(`dim_labels`) and VITO (`context["array_labels"]`).

Every process of the callback graph gets the named parameters of the
callback. An array process uses the labels only if its `data` IS the
callback's `data`: a derived array (for example the result of `array_apply`)
does not get labels that do not match it.

A temporal reducer gets the `RasterStack` itself, so that the streaming
reducers stay lazy. A dict is a labeled array: its keys are the labels.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence

import numpy

from .callbacks import DIMENSION_LABELS_PARAMETER
from .dimensions import parse_temporal_label, to_naive_utc

__all__ = [
    "callback_label",
    "callback_label_list",
    "callback_labels",
    "find_label_index",
    "labeled_parameters",
    "output_label",
]


def callback_label(label: Any) -> Any:
    """Return a label in the form that a callback gets (ADR 0016 §2.3).

    A temporal label is an aware UTC datetime: the graph parser makes aware
    datetimes from the date strings of a graph, so the two compare.
    """
    if isinstance(label, datetime):
        return to_naive_utc(label).replace(tzinfo=timezone.utc)
    return label


def callback_label_list(labels: Sequence[Any]) -> List[Any]:
    """Return the labels in the form that a callback gets."""
    return [callback_label(label) for label in labels]


def output_label(label: Any) -> Any:
    """Return a label in the form of a result: a number or a string.

    A temporal label is an RFC 3339 string (ADR 0016 §2.3). A numpy scalar
    becomes a Python number.
    """
    if isinstance(label, datetime):
        return to_naive_utc(label).strftime("%Y-%m-%dT%H:%M:%SZ")
    if isinstance(label, numpy.generic):
        return label.item()
    return label


def labeled_parameters(
    named_parameters: Optional[Dict[str, Any]],
    data: Any,
    labels: Sequence[Any],
) -> Dict[str, Any]:
    """Return the named parameters of a callback whose `data` has `labels`."""
    return {
        **(named_parameters or {}),
        "data": data,
        DIMENSION_LABELS_PARAMETER: callback_label_list(labels),
    }


def callback_labels(
    data: Any, named_parameters: Optional[Dict[str, Any]]
) -> Optional[List[Any]]:
    """Return the labels of `data`, or None if it is not a labeled array.

    Args:
        data: The `data` argument of an array process.
        named_parameters: The named parameters of the callback.

    """
    if isinstance(data, dict):
        return [callback_label(key) for key in data.keys()]
    parameters = named_parameters or {}
    labels = parameters.get(DIMENSION_LABELS_PARAMETER)
    if labels is None or "data" not in parameters or data is not parameters["data"]:
        return None
    # numpy.shape fails on a ragged list.
    shape = (len(data),) if isinstance(data, (list, tuple)) else numpy.shape(data)
    if not shape or shape[0] != len(labels):
        return None
    return list(labels)


def _temporal(value: Any) -> Optional[datetime]:
    """Return `value` as a naive UTC datetime, or None if it is not a date."""
    try:
        return parse_temporal_label(value)
    except ValueError:
        return None


def _label_equals(label: Any, wanted: Any) -> bool:
    """Compare a label with a wanted label, with the typing of the `eq` process.

    A date compares with a date string of the same instant. A string never
    equals a number, and an integer equals a float of the same value.
    """
    if isinstance(label, datetime):
        other = _temporal(wanted)
        return other is not None and to_naive_utc(label) == other
    if isinstance(label, (bool, numpy.bool_)) or isinstance(
        wanted, (bool, numpy.bool_)
    ):
        return False
    if isinstance(label, str) or isinstance(wanted, str):
        return isinstance(label, str) and isinstance(wanted, str) and label == wanted
    if isinstance(label, (int, float, numpy.number)) and isinstance(
        wanted, (int, float, numpy.number)
    ):
        return bool(label == wanted)
    return False


def find_label_index(labels: Sequence[Any], label: Any) -> Optional[int]:
    """Return the index of the first label equal to `label`, or None."""
    for index, candidate in enumerate(labels):
        if _label_equals(candidate, label):
            return index
    return None
