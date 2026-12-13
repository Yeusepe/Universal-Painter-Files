"""Reads and writes .spp files, which are HDF5, without losing how their data is stored."""
from itertools import product
from math import prod

import h5py
from h5py import h5a, h5d, h5p, h5s, h5t
import numpy as np

BLOCK = 1024 * 1024  # Datasets are copied in pieces of at most this many bytes.

# HDF5 creation properties. Each is saved under its name, and read and written by h5py's get_ and set_ functions.
SHARED = {"attr_creation_order": "attr_creation_order", "attr_phase_change": "attr_phase_change", "track_times": "obj_track_times"}
GROUP = SHARED | {"link_creation_order": "link_creation_order"}
DATASET = SHARED | {"alloc_time": "alloc_time", "fill_time": "fill_time", "layout": "layout"}


def _plain(value):
    """A value that JSON can hold."""
    if hasattr(value, "tolist"):
        return value.tolist()
    return [_plain(item) for item in value] if isinstance(value, tuple) else value


def _order(type):
    return type.get_order() if hasattr(type, "get_order") else None


def describe_attributes(obj):
    values, types, orders = {}, {}, {}
    for name, value in obj.attrs.items():
        if np.asarray(value).dtype.kind == "f" and not np.isfinite(value).all():
            raise ValueError(f"Unsupported non-finite native attribute: {obj.name}:{name}")
        values[name] = _plain(value)
        if hasattr(value, "dtype"):
            types[name] = str(value.dtype)
        if (order := _order(obj.attrs.get_id(name).get_type())) is not None:
            orders[name] = order
    return {"attributes": values, "attributes_dtypes": types, "attributes_orders": orders}


def describe_storage(obj):
    properties = obj.id.get_create_plist()
    names = GROUP if isinstance(obj, h5py.Group) else DATASET
    stored = {name: _plain(getattr(properties, f"get_{function}")()) for name, function in names.items()}
    stored["track_times"] = bool(stored["track_times"])
    if isinstance(obj, h5py.Dataset):
        stored |= {name: _plain(getattr(obj, name)) for name in (
            "shape", "maxshape", "chunks", "compression", "compression_opts", "shuffle", "fletcher32", "scaleoffset", "fillvalue")}
        stored |= {"fill_value_defined": properties.fill_value_defined(), "dtype_order": _order(obj.id.get_type())}
    return stored


def write_attributes(obj, saved):
    for name, value in saved.get("attributes", {}).items():
        write_attribute(obj, name, value, saved.get("attributes_dtypes", {}).get(name), saved.get("attributes_orders", {}).get(name))


def write_attribute(obj, name, value, dtype, order):
    if dtype is None:
        obj.attrs[name] = value
        return
    array = np.asarray(value, dtype=dtype)
    h5a.create(obj.id, name.encode(), _type(array.dtype, order), _space(array.shape)).write(array)


def _type(dtype, order, **options):
    datatype = h5t.py_create(dtype, **options)
    if order in (h5t.ORDER_LE, h5t.ORDER_BE):
        datatype.set_order(order)
    return datatype


def _space(shape, maximum=None):
    limits = maximum and tuple(h5s.UNLIMITED if size is None else size for size in maximum)
    return h5s.create_simple(tuple(shape), limits) if shape else h5s.create(h5s.SCALAR)


def create_group(parent, name, saved):
    stored = saved.get("creation_props") or {}
    options = {option: bool(stored[key]) for option, key in (("track_order", "link_creation_order"), ("track_times", "track_times"))
               if key in stored}
    group = parent.create_group(name, **options)
    write_attributes(group, saved)
    return group


def create_dataset(parent, name, dtype, shape, size, saved, *, changed, fast):
    """An empty dataset for `size` bytes, stored like the original. Changed data can have another size."""
    dtype, stored = np.dtype(dtype), saved.get("creation_props") or {}
    if not dtype.itemsize or size % dtype.itemsize:
        raise ValueError(f"Payload byte size disagrees with native dtype for {name}")
    shape = tuple(stored.get("shape", shape))
    resized = prod(shape) * dtype.itemsize != size
    if resized and not changed:
        raise ValueError(f"Payload shape disagrees with native metadata for {name}")
    if resized:
        shape = (size // dtype.itemsize,)
    limit, chunks = stored.get("maxshape"), stored.get("chunks")
    limit = tuple(limit) if limit and not resized and tuple(limit) != shape else None
    if chunks and changed:
        chunks = tuple(min(chunk, max(1, length)) for chunk, length in zip(chunks, shape))
    elif not chunks and (changed or "chunks" not in stored) and dtype == np.uint8 and len(shape) == 1 and size > 0x8000:
        chunks = (min(size, 0x10000),)
    compression, level = stored.get("compression"), stored.get("compression_opts")
    properties = h5py.filters.fill_dcpl(
        h5p.create(h5p.DATASET_CREATE), shape, dtype, chunks=chunks and tuple(chunks), compression=compression,
        compression_opts=1 if fast and compression == "gzip" else level, shuffle=stored.get("shuffle"),
        fletcher32=stored.get("fletcher32"), maxshape=limit, scaleoffset=stored.get("scaleoffset"), external=None)
    if stored.get("fillvalue") is not None and stored.get("fill_value_defined") in (None, h5d.FILL_VALUE_USER_DEFINED):
        properties.set_fill_value(np.array(stored["fillvalue"], dtype=dtype))
    for key, function in DATASET.items():
        value = stored.get(key)
        if value is None or key == "layout" and (changed or value == properties.get_layout()):
            continue
        getattr(properties, f"set_{function}")(*value if isinstance(value, list) else [value])
    return h5py.Dataset(h5d.create(parent.id, name.encode(), _type(dtype, stored.get("dtype_order"), logical=True),
                                   _space(shape, limit), dcpl=properties))


def _blocks(dataset):
    """The parts to copy a dataset in: (selection, shape)."""
    if not dataset.shape:
        yield (), ()
        return
    if not dataset.size:
        return
    axis, row = dataset.ndim - 1, dataset.dtype.itemsize
    while axis and row * dataset.shape[axis] <= BLOCK:
        row *= dataset.shape[axis]
        axis -= 1
    step, length, inner = max(1, BLOCK // row), dataset.shape[axis], dataset.shape[axis + 1:]
    for outer in product(*map(range, dataset.shape[:axis])):
        for start in range(0, length, step):
            yield (*outer, slice(start, start + step), ...), (min(step, length - start), *inner)


def read_blocks(dataset):
    try:
        if dataset.dtype.hasobject or dataset.shape is None:
            raise ValueError("variable-length, object and null data is not supported")
        for part, shape in _blocks(dataset):
            values = np.empty(shape, dataset.dtype)
            dataset.read_direct(values, part)  # This keeps every bit, also of numbers that are not finite.
            yield values.tobytes()
    except Exception as problem:
        raise ValueError(f"Failed to read native dataset {dataset.name.lstrip('/')}: {problem}") from problem


def write_blocks(dataset, stream):
    for part, shape in _blocks(dataset):
        size = prod(shape) * dataset.dtype.itemsize
        data = stream.read(size)
        if len(data) != size:
            raise ValueError(f"Truncated original payload for {dataset.name}")
        dataset[part] = np.frombuffer(data, dataset.dtype).reshape(shape)
