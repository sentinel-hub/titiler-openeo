# ADR 0016 — One model for dimensions and labels

- **Status:** Proposed
- **Date:** 2026-12-03
- **Deciders:** @emmanuelmathot, @vincentsarago
- **Related:** [#511](https://github.com/sentinel-hub/titiler-openeo/issues/511)
  (this refactor), [ADR 0014](0014-vector-cubes-and-formats.md) (vector
  cubes), [#436](https://github.com/sentinel-hub/titiler-openeo/issues/436),
  [#438](https://github.com/sentinel-hub/titiler-openeo/issues/438),
  [#458](https://github.com/sentinel-hub/titiler-openeo/issues/458),
  [#459](https://github.com/sentinel-hub/titiler-openeo/issues/459)
  (earlier label bugs)

---

## 1. Context

### 1.1 The problem

The cubes have no shared model for their dimensions and labels. Each process
finds the labels in its own way. Label bugs come back one at a time: the
bugs #436, #438, #458 and #459 each got an isolated fix.

The bug that started this ADR: in a `bands` reducer, `array_element` works
with `index` but not with `label`.

```json
"reducer": {"process_graph": {"e": {
  "process_id": "array_element",
  "arguments": {"data": {"from_parameter": "data"}, "label": "B08"},
  "result": true
}}}
```

```
ValueError: Label parameter is only supported for RasterStack/dict data types
```

The openEO Python client does not show the bug, because `cube.band("B08")`
sends an index. A hand-written graph, or another client, fails.

### 1.2 What the openEO specification says

- The `data` of a `reduce_dimension` reducer and of an `apply_dimension`
  process is a **labeled array** (subtype `labeled-array`).
- `array_element` throws `ArrayNotLabeled` only "if the given array is not a
  labeled array". Thus `label="B08"` must work in a `bands` reducer.
- `array_labels`, `array_find_label` and `dimension_labels` give the labels.
  `drop_dimension` and `rename_dimension` change the dimensions.
- `filter_labels`, `filter_bands` and `filter_temporal` define no error when
  no label matches: the dimension has "less (or the same) dimension labels".
  `filter_bands` on a cube without a bands dimension throws
  `DimensionMissing`.

### 1.3 What the other back-ends do

- **openeo-processes-dask:** `reduce_dimension` calls the reducer with
  `dim_labels=data[dimension].values`. `array_element` finds the index with
  `np.where(dim_labels == label)`.
- **VITO (geopyspark):** the callback gets `context["array_labels"]` (band
  names, or ISO dates for a temporal reducer). The Scala
  `arrayElementFunction` resolves the label with `indexOf(label)`.

Both give the labels **next to** the array, not inside it. titiler-openeo is
the only one of the three without `array_element(label)`.

### 1.4 What exists in titiler-openeo

**Band labels have two sources.** `RasterStack.band_names` (stack metadata)
and `ImageData.band_descriptions` (each slice). `_label_bands` in
`data_model.py` copies one into the other. The placeholder names differ:
`band{i}` (`rename_labels`), `b{i}` (`dem.py`, `formats.py`, `reader.py`,
and the rio-tiler default), and `<asset>_b<index>` from rio-tiler (#458).
A partial `bands` reduction clears the names when the band count changes.
The GTiff output does not write the band names.

**Callbacks do not get the labels.** A `bands` reducer gets a plain masked
array with shape `(bands, time, y, x)`. A `t` reducer gets the `RasterStack`
itself (a dict keyed by date): this is why `array_element(label=<date>)`
works there, and why `mean`, `first` and others can stream the slices
(`apply_pixel_selection`). `apply_dimension(t)` gives the labels in a hidden
named parameter, `_dimension_labels` (`callbacks.DIMENSION_LABELS_PARAMETER`),
which only `array_interpolate_linear` reads.

**Temporal labels have more than one form.** Stack keys are naive UTC
datetimes. `filter_labels` gives aware UTC datetimes to its condition,
because the graph parser makes aware datetimes from the date strings of a
graph. `_find_stack_label` and `_coerce_temporal_label` parse strings. "No
temporal dimension" is a fake date, `REDUCED_TEMPORAL_SENTINEL =
datetime(1900, 1, 1)`, with special cases in `merge_cubes`,
`raster_to_vector` and `vector_to_raster`.

**Dimension names are hard-coded.** Each process checks the aliases
`t`/`temporal`/`time` and `bands`/`spectral` (in `reduce.py`, `apply.py`,
`arrays.py`, `filter.py`, `vector_generic.py`). `DimensionNotAvailable`
exists three times: the openEO error in `errors.py` (400), and a plain
`Exception` in `reduce.py` and in `apply.py` (500). A raster cube cannot have
a dimension with another name. `dimension_labels`, `drop_dimension`,
`rename_dimension`, `array_labels` and `array_find_label` are not
implemented.

**Vector cubes are different again.** `VectorCube` has explicit `dims` and
`labels` (ADR 0014), with its own helpers in `vector_generic.py`.

**The filters disagree when no label matches.** On a raster cube:

| Process, no match | Raster cube today | Vector cube (ADR 0014) |
|---|---|---|
| `filter_temporal` | empty cube | empty dimension |
| `filter_labels(t)` | `NoDataAvailable` | empty dimension |
| `filter_labels(bands)` | `NoDataAvailable` | empty dimension |
| `filter_bbox` | `NoDataAvailable` | empty `geometry` dimension |

### 1.5 Probe (2026-12-03)

A process in a callback graph gets the `named_parameters` of the callback:
`data`, `context`, and the parameters of the enclosing scopes. A probe with
`array_element` in a `bands` reducer showed `named_parameters` keys
`['context', 'cube', 'data']`. The decorator resolves
`{"from_parameter": "data"}` to the object in `named_parameters["data"]`.
Thus a callback-level entry reaches every nested process, and a process can
check by identity that its `data` is the callback's `data`.

---

## 2. Decision

### 2.1 One module for dimension names

A new module `processes/implementations/dimensions.py` holds:

- The canonical names: `x`, `y`, `t`, `bands`, `geometry`.
- The aliases: `temporal` and `time` for the temporal dimension, `spectral`
  for the bands dimension. `is_temporal_dimension`, `is_bands_dimension`,
  `canonical_dimension` and `require_temporal_dimension` replace the alias
  lists of each process.
- `placeholder_band_names(n) -> ["b1", ..., "bn"]`: the rio-tiler form, used
  everywhere. `band{i}` in `rename_labels` goes.
- With the cube interface of §2.2: `resolve_dimension(cube, name, process)
  -> str`, the name of the dimension in the cube, or `DimensionNotAvailable`.
  It replaces the remaining checks and `vector_generic.vector_dimension`. The
  alias match is then on the dimension **type**, so an alias also works after
  `rename_dimension`.

`DimensionNotAvailable` is the class in `errors.py` (code
`DimensionNotAvailable`, status 400). The two plain classes in `reduce.py`
and `apply.py` go. `filter.py` imported the class of `reduce.py`, so
`filter_temporal` and `filter_labels` also gave a 500 for a wrong dimension.

### 2.2 The cube gives its dimensions and labels

Both cube kinds give the same small interface:

```python
cube.dimension_names() -> Tuple[str, ...]
cube.dimension_type(name) -> str      # "spatial", "temporal", "bands", "geometry", "other"
cube.dimension_labels(name) -> List[Any]
```

- `VectorCube` already has `dims` and `labels`. It gets these methods only.
- `RasterStack` keeps its storage (a dict of slices keyed by date, each slice
  an `ImageData` with a band axis). Its dimensions are `x`, `y`, `t` and
  `bands`, and `has_temporal_dimension` says if `t` exists (§2.3). For
  `rename_dimension` (§2.5), it adds a mapping from dimension type to name,
  by default `{"temporal": "t", "bands": "bands"}`.
- The labels of `bands` come from `RasterStack.band_names` only. It is the
  **one source**. `ImageData.band_descriptions` is filled from it when a
  slice is realized (as `_label_bands` does now), never read back. A process
  that changes the bands gives the new names to the stack. When it cannot
  name them, it uses `placeholder_band_names`.
  - The processes read the names with `RasterStack.band_labels()` (empty for
    a cube without a bands dimension) or `band_labels_for(count, image)`.
  - Two fallbacks stay. A stack without names takes them from its first
    slice. When the declared names do not match the read bands (a multi-band
    asset declared as one band), `band_labels_for` gives the names of the
    slice, else placeholders.
  - `merge_cubes` reads `has_bands_dimension`, not the slice names, to find a
    cube without a bands dimension. Bands without any name (on the stack and
    on the slice) are still merged as a cube without a bands dimension.
- The labels of `x` and `y` are the coordinates of the pixel centers, in the
  cube CRS, from `bounds`, `width` and `height`. No pixel is read.

### 2.3 One form for temporal labels, and no fake date

- **Inside the cube:** naive UTC `datetime`, as the stack keys are now. The
  `t` labels of a `VectorCube` use the same form.
- **In callbacks** (`filter_labels` condition, labeled arrays): aware UTC
  `datetime`. The graph parser makes aware datetimes from the date strings
  of a graph, so this form compares with them in `gte`, `lte` and `eq`.
- **Out of the back-end** (`dimension_labels` and `array_labels` in a JSON
  result): RFC 3339 strings, for example `2024-05-01T00:00:00Z`.
- One parser, `dimensions.parse_temporal_label`, takes a string, a `date` or
  a `datetime` and gives the inside form. It replaces `_find_stack_label`,
  `_coerce_temporal_label` and `filter._temporal_label`.
- A cube without a temporal dimension says so with its flag,
  `RasterStack.has_temporal_dimension`. The stack still stores its one slice
  under a key, but that key is never a label: `dimension_labels("t")` and
  `reduce_dimension(dimension="t")` give `DimensionNotAvailable`, and
  `merge_cubes`, `aggregate_spatial`, `raster_to_vector` and
  `vector_to_raster` read the flag. `RasterStack.without_temporal_dimension`
  makes such a cube.
- The flag is read from the key: the cube has no temporal dimension if its
  only key is the reserved `data_model._NO_TEMPORAL_KEY` (the former
  `REDUCED_TEMPORAL_SENTINEL`). An attribute would get lost, because many
  processes make a new stack from the keys and the images of the old one
  (`RasterStack.from_images`). The key survives all of them. Only
  `data_model.py` knows the key.
- `aggregate_spatial` on a cube without a temporal dimension gives a vector
  cube without a `t` dimension (before: a `t` label of 1900).

### 2.4 Labeled arrays in callbacks

The callback gets the array as now. The labels go **next to it**, as in
openeo-processes-dask and VITO (§1.3):

- `reduce_dimension`, `apply_dimension` and `aggregate_temporal` put the
  labels of the dimension in `named_parameters["_dimension_labels"]`, for
  every dimension and both cube kinds. The name already exists
  (`callbacks.DIMENSION_LABELS_PARAMETER`).
- `array_element`, `array_labels`, `array_find_label` and
  `array_interpolate_linear` use these labels only if their `data` **is** the
  callback's `data` (`data is named_parameters["data"]`, §1.5). Otherwise
  the array has no labels, and the processes do what the specification says
  for an array without labels: `array_element(label=...)` throws
  `ArrayNotLabeled`, `array_labels` gives the indices and
  `array_find_label` gives null. Thus a derived array (for example the
  result of `array_apply`) never gets labels that do not match it.
- A `t` reducer still gets the `RasterStack`, so that `mean`, `first` and
  the other streaming reducers keep their lazy path. The stack is a labeled
  array: its keys are the labels. One helper, `labels.callback_labels(data,
  named_parameters)`, gives the labels for a stack, a dict or a sidecar.
- Labels are compared in their callback form (§2.3): a date string in the
  graph is parsed before the comparison.

**Rejected:** a numpy subclass that carries its labels (`LabeledArray`).
`__array_finalize__` copies the labels into every view, so `data[0]` or
`numpy.take(data, 0, axis=0)` gets labels of the wrong length. Every math
process must keep the subclass, and `numpy.ma.MaskedArray` subclasses are
fragile. xarray was rejected in ADR 0014.

### 2.5 The dimension processes

On top of §2.2, for raster and vector cubes (`dimension_processes.py`):

- `dimension_labels(data, dimension)`: the labels, in the form of §2.3. The
  labels of `x` and `y` are the pixel centers (`y` from north to south). The
  labels of `geometry` are the geometries (GeoJSON).
- `drop_dimension(data, name)`: only a dimension with one label, else
  `DimensionLabelCountMismatch`. On a raster cube, dropping `t` gives a cube
  without a temporal dimension (§2.3), and dropping `bands` removes the bands
  name; the slice keeps its one band axis. `x`, `y` and `geometry` give
  `FeatureUnsupported`.
- `rename_dimension(data, source, target)`: `DimensionNotAvailable`,
  `DimensionExists`. On a raster cube it changes the mapping of §2.2. The
  encoders and the spatial processes use the names `x`, `y` and `geometry`,
  so a rename of these gives `FeatureUnsupported` for now (§6, decision 4).
  The type aliases (`t`, `time`, `spectral`…) still find a renamed dimension.
- `add_dimension(data, name, label, type)`:
  - `bands` on a raster cube: the cube gets a bands dimension with the one
    band `label`. This check comes before the name check, so a cube with one
    band (for example after `ndvi`) can name its band before `merge_cubes`.
    A cube with more bands gives `DimensionExists`.
  - `temporal` on a raster cube: only on a cube without a temporal dimension.
    A cube with `t` gives `DimensionExists` (same name or alias) or
    `FeatureUnsupported` (another name).
  - `spatial` on a raster cube: `FeatureUnsupported`.
  - `other` on a raster cube: unchanged (an extra slice with the label in its
    metadata, §5).
  - On a vector cube: a new last dimension with one label.
- `array_labels(data)` and `array_find_label(data, label)` (§2.4).

**How a raster cube keeps the names.** The names of the temporal and the
bands dimension, and the absence of a bands dimension, are in
`RasterStack._dimension_names` (`set_dimension_names`, `copy_dimension_names`).
Most processes build a new stack from slices. So that they keep the names,
the `@process` decorator copies them from the input `data` to the result,
when the result is a new `RasterStack` without names
(`core._carry_dimension_names`). A process that changes the dimensions sets
the names itself. `reduce_dimension(bands)` removes the bands dimension when
the reducer gives one value per pixel; `add_dimension(bands)` adds it again
(the NDVI pattern).

The specifications of these processes are copied from openeo-processes
2.0.0-rc.2. The names leave `core.VECTOR_CUBE_NOT_YET_SUPPORTED`.

### 2.6 Filters with no match

On a raster cube, the filters follow the specification (§1.2), as on a vector
cube:

- `filter_labels(t)` with no match gives an empty cube, as `filter_temporal`
  does now.
- `filter_labels(bands)` with no match gives a cube with zero bands.
  `ImageData` accepts a `(0, y, x)` array (checked with rio-tiler on
  2026-12-03). `filter_bands` selects bands by name, so it has no "no match":
  a name that the cube does not have still gives `BandNotAvailable`.
- `filter_bands` on a cube without a bands dimension gives `DimensionMissing`
  (the class exists since #513).
- An empty cube passes through the other processes and stays empty
  (`reduce_dimension`, `apply_dimension`, `aggregate_temporal(_period)`,
  `rename_labels`, `resample_cube_spatial`). Before, some of them gave a
  `ValueError` (500).
- The error comes only from `save_result` (§6, decision 2). The
  specification of `save_result` defines `DataCubeEmpty` for this case, so
  `save_result` of a cube with no slice or with zero bands gives
  `DataCubeEmpty` (400).
- `filter_bbox` and `filter_spatial` keep `NoDataAvailable` when no pixel is
  left: a raster with zero width or height cannot be read by rio-tiler. This
  is documented in the process descriptions.

### 2.7 Outputs keep the band names

The GTiff encoder writes the band labels as the band descriptions.
rio-tiler `render` cannot write them, so the encoder writes the GTiff with
rasterio (same profile, pixels and nodata). A cube with more than one date
gives one band for each date and band: `<date>_<band>`, with the date in
RFC 3339 (§2.3). A cube without a bands dimension gives `<date>` only. The
other raster encoders (PNG, JPEG) have no place for the names.

---

## 3. Consequences

- `array_element(label)` works in every callback that gets a labeled array,
  on raster and vector cubes.
- A wrong dimension name gives `DimensionNotAvailable` (400) everywhere, not
  a 500.
- **Behavior changes:**
  - `reduce_dimension(dimension="t")` on a cube without a temporal dimension
    gives `DimensionNotAvailable`. Today it reduces a one-slice stack.
  - `filter_labels` with no match gives an empty dimension, not
    `NoDataAvailable` (§2.6). `save_result` of an empty cube gives
    `DataCubeEmpty`.
  - `filter_bands` on a raster cube without a bands dimension gives
    `DimensionMissing`.
  - `rename_labels` placeholders are `b1`…, not `band1`….
  - `reduce_dimension`, `apply_dimension`, `filter_labels` and
    `rename_labels` on `x` or `y` give `FeatureUnsupported`. Before, they
    gave `DimensionNotAvailable`, but the cube has these dimensions.
  - `add_dimension(type="temporal")` on a cube with `t` gives
    `DimensionExists`. Before, it added an extra slice. `add_dimension` of
    type `spatial` gives `FeatureUnsupported`.
  - After `reduce_dimension(bands)`, the cube has no bands dimension
    (`dimension_labels(bands)` gives `DimensionNotAvailable`).
  - `apply_dimension(dimension="t")` without `target_dimension`, with a
    process that changes the number of values, gives `FeatureUnsupported`
    (§6, decision 5). Before, it gave a `ValueError` (500), or wrong data
    when the number of bands was the number of dates.
  - A GTiff with more than one date names its bands `<RFC 3339 date>_<band>`.
    Before, the date was `2024-01-01 00:00:00`, and a single-band slice gave
    the date only.
- The tests of #436, #438, #458 and #459 must still pass.
- `RasterStack` keeps its dict storage and its lazy slices. The refactor
  does not change how data is read or streamed.

---

## 4. Delivery

Stacked PRs, each with the full test suite green:

1. **This ADR and the shared helpers** (§2.1, without `resolve_dimension`):
   `dimensions.py`, one `DimensionNotAvailable`, `placeholder_band_names`.
   No feature change; the error status changes from 500 to 400.
2. **Labeled callbacks** (§2.4): `_dimension_labels` from `reduce_dimension`
   and `apply_dimension` on both cube kinds; `array_element(label)`,
   `array_labels`, `array_find_label`. Tests with process graphs for
   `label="B08"` in a `bands` reducer and `label=<date>` in a `t` reducer.
3. **Cube interface and temporal form** (§2.2, §2.3): `dimension_names`,
   `dimension_labels`, `resolve_dimension`, the temporal flag, the sentinel
   removed.
4. **Dimension processes** (§2.5): `dimension_labels`, `drop_dimension`,
   `rename_dimension`, `add_dimension` on the model.
5. **Filters** (§2.6).
6. **Band names, one source, and GTiff** (§2.2, §2.7).

PR 2 closes the bug of §1.1. It needs only PR 1, not PR 3.

---

## 5. Non-goals

- Dimensions other than `x`, `y`, `t`, `bands` on a raster cube (for example
  a second `other` dimension). `add_dimension(type="other")` stays as it is.
- `apply_dimension` and `aggregate_temporal` on vector cubes (they stay in
  `VECTOR_CUBE_NOT_YET_SUPPORTED` until a separate PR).
- A change to how the slices are stored or read.

---

## 6. Decisions on the review questions

@emmanuelmathot answered these questions on 2026-12-03.

1. **Labels next to the array (§2.4).** The sidecar with an identity check.
   No labeled array type.
2. **Empty dimensions on a raster cube (§2.6).** A filter with no match gives
   a zero-band (or empty) cube. The error comes only from `save_result`.
3. **`reduce_dimension(t)` without a temporal dimension (§3).**
   `DimensionNotAvailable`, as the specification says. This can change later
   if a client needs the old behavior.
4. **`rename_dimension` of `x`, `y` and `geometry` (§2.5).**
   `FeatureUnsupported` for now. Support can come later, after the encoders
   and the spatial processes read the names from the cube.
5. **`apply_dimension` over `t` with another number of values (§3).** The
   specification gives the integer labels `0`…`n-1` to `t`; the temporal
   labels of a raster cube are dates. `FeatureUnsupported` for now, with a
   hint to use `reduce_dimension` or `target_dimension`. The same number of
   values keeps the dates. (Answered during PR 6.)
