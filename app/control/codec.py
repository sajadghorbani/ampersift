"""JSON encoding of what the ``ampersift`` calls return and take over the control API.

* plain values stay as they are (NaN and infinity become ``null``: JSON has no such numbers);
* a NumPy array is ``{"$ndarray": {"dtype": "float32", "shape": [n, ...], "data": "<base64 of the little-endian bytes>"}}``;
* an oscilloscope frame is ``{"$frame": {"sample_rate", "trigger_index", "t_ns", "triggered", "seq", "channels": {name: <ndarray>}}}``;
* a dataclass (``PanelInfo``, ``EventInfo`` ...) is an object of its fields;
* an object of the facade - a device, a channel, a signal, an eye, a plot, a sweep run - is a *handle*: ``{"$handle": 7, "type": "Scope",
  "repr": "...", "members": {"measure": "method", "state": "property", ...}}``, kept by the connection; calls on it are ``"@7.measure"``.

``Encoder`` makes the handles of one connection, ``decode`` turns handles and arrays in arguments back into the objects.
"""
from __future__ import annotations

import base64
import dataclasses
import inspect
import math
import pathlib
import threading
from typing import Any, Callable, Dict, Optional

import numpy as np

MAX_HANDLES = 2000
MAX_DEPTH = 12


class CodecError(ValueError):
    """A value that cannot be sent (too deeply nested, a type the API does not know)."""


def encode_array(a: np.ndarray) -> Dict[str, Any]:
    a = np.ascontiguousarray(a)
    if a.dtype.byteorder == ">":
        a = a.astype(a.dtype.newbyteorder("<"))
    return {"$ndarray": {"dtype": a.dtype.name, "shape": list(a.shape), "data": base64.b64encode(a.tobytes()).decode("ascii")}}


def decode_array(d: Dict[str, Any]) -> np.ndarray:
    try:
        dtype = np.dtype(d["dtype"])
        if dtype.kind not in "biuf":
            raise ValueError(f"unsupported dtype {d['dtype']!r}")
        raw = base64.b64decode(d["data"])
        return np.frombuffer(raw, dtype=dtype.newbyteorder("<")).reshape([int(n) for n in d["shape"]]).copy()
    except (KeyError, TypeError, ValueError) as exc:
        raise CodecError(f"a bad $ndarray: {exc}") from None


def members(cls, obj: Any = None) -> Dict[str, str]:
    """``{name: "method" | "property"}`` of the public members of a class of the facade - and, given the object, of its own public attributes
    (a device's ``id``, a signal's ``name`` ...), which are properties to a caller."""
    out: Dict[str, str] = {}
    for klass in reversed(cls.__mro__):
        for name, value in vars(klass).items():
            if name.startswith("_"):
                continue
            if isinstance(value, property):
                out[name] = "property"
            elif inspect.isfunction(value) or isinstance(value, (staticmethod, classmethod)):
                out[name] = "method"
            elif isinstance(value, (str, int, float, bool, tuple)):              # (a class attribute such as Device.kind)
                out[name] = "property"
    for name, value in (vars(obj).items() if obj is not None and hasattr(obj, "__dict__") else ()):
        if not name.startswith("_") and name not in out and not callable(value):
            out[name] = "property"
    return out


def identity(obj: Any) -> Any:
    """What makes two objects of the facade 'the same' to a caller: a device's ``id``, a channel's ``key``, a card's ``id`` - the facade makes a new
    wrapper object at every call, and the same device must keep one handle; anything else is told apart by ``id()``."""
    for attr in ("id", "key"):
        try:
            value = getattr(obj, attr, None)
        except Exception:                                    # noqa: BLE001  (a removed signal's key raises)
            value = None
        if isinstance(value, str):
            return (type(obj).__name__, value)
    return id(obj)


class Encoder:
    """Turns results into JSON-able values; the handles it hands out are looked up again with ``handle``."""

    def __init__(self, is_handle: Callable[[Any], bool], max_handles: int = MAX_HANDLES) -> None:
        self._is_handle = is_handle
        self._handles: Dict[int, Any] = {}
        self._ids: Dict[Any, int] = {}                      # identity(object) -> handle number (the same thing keeps its number)
        self._next = 1
        self._lock = threading.Lock()
        self.max_handles = max_handles

    def handle(self, number: int) -> Any:
        with self._lock:
            if number not in self._handles:
                raise KeyError(number)
            return self._handles[number]

    def release(self, number: int) -> bool:
        with self._lock:
            obj = self._handles.pop(number, None)
            if obj is not None:
                self._ids.pop(identity(obj), None)
            return obj is not None

    def count(self) -> int:
        return len(self._handles)

    def _make_handle(self, obj: Any) -> Dict[str, Any]:
        with self._lock:
            key = identity(obj)
            number = self._ids.get(key)
            if number is None or number not in self._handles:
                if len(self._handles) >= self.max_handles:
                    raise CodecError(f"too many handles open on this connection ({self.max_handles}): release some with rpc.release")
                number = self._next
                self._next += 1
                self._handles[number] = obj
                self._ids[key] = number
        try:
            text = repr(obj)
        except Exception:                                    # noqa: BLE001
            text = type(obj).__name__
        return {"$handle": number, "type": type(obj).__name__, "repr": text, "members": members(type(obj), obj)}

    def encode(self, value: Any, depth: int = 0) -> Any:
        if depth > MAX_DEPTH:
            raise CodecError("a value is nested too deeply")
        if value is None or isinstance(value, (bool, str)):
            return value
        if isinstance(value, (int, np.integer)):
            return int(value)
        if isinstance(value, (float, np.floating)):
            f = float(value)
            return f if math.isfinite(f) else None
        if isinstance(value, np.ndarray):
            return encode_array(value)
        if isinstance(value, (bytes, bytearray)):
            return {"$bytes": base64.b64encode(bytes(value)).decode("ascii")}
        if isinstance(value, pathlib.PurePath):
            return str(value)
        if self._is_handle(value):
            return self._make_handle(value)
        if hasattr(value, "channels") and hasattr(value, "sample_rate") and hasattr(value, "trigger_index"):         # a ScopeFrame
            return {"$frame": {"sample_rate": float(value.sample_rate), "trigger_index": int(value.trigger_index), "t_ns": int(getattr(value, "t_ns", 0)),
                               "triggered": bool(getattr(value, "triggered", True)), "seq": int(getattr(value, "seq", 0)),
                               "peak": bool(getattr(value, "peak", False)),
                               "channels": {str(k): encode_array(np.asarray(v)) for k, v in value.channels.items()}}}
        if isinstance(value, dict):
            return {str(k): self.encode(v, depth + 1) for k, v in value.items()}
        if isinstance(value, (list, tuple, set, frozenset)):
            return [self.encode(v, depth + 1) for v in value]
        if dataclasses.is_dataclass(value) and not isinstance(value, type):
            return {f.name: self.encode(getattr(value, f.name), depth + 1) for f in dataclasses.fields(value)}
        if hasattr(value, "value") and hasattr(type(value), "__members__"):                     # an enum
            return self.encode(value.value, depth + 1)
        raise CodecError(f"the API cannot send a {type(value).__name__}")


def decode(value: Any, lookup: Callable[[int], Any], depth: int = 0) -> Any:
    """Arguments from JSON: ``{"$handle": n}`` becomes the object, ``{"$ndarray": ...}`` the array; everything else as it is."""
    if depth > MAX_DEPTH:
        raise CodecError("a value is nested too deeply")
    if isinstance(value, dict):
        if "$handle" in value:
            try:
                return lookup(int(value["$handle"]))
            except (KeyError, TypeError, ValueError):
                raise CodecError(f"there is no handle {value['$handle']!r} on this connection") from None
        if "$ndarray" in value and isinstance(value["$ndarray"], dict):
            return decode_array(value["$ndarray"])
        if "$frame" in value and isinstance(value["$frame"], dict):
            try:
                return decode_frame(value)
            except (KeyError, TypeError, ValueError) as exc:
                raise CodecError(f"a bad $frame: {exc}") from None
        return {k: decode(v, lookup, depth + 1) for k, v in value.items()}
    if isinstance(value, list):
        return [decode(v, lookup, depth + 1) for v in value]
    return value


def decode_frame(d: Dict[str, Any]) -> Optional[Any]:
    """A ``$frame`` object back into a ``ScopeFrame`` (for a client that wants the object); None when it is not one."""
    if not isinstance(d, dict) or "$frame" not in d:
        return None
    from ..devices.scope import ScopeFrame
    f = d["$frame"]
    return ScopeFrame(t_ns=int(f["t_ns"]), sample_rate=float(f["sample_rate"]), trigger_index=int(f["trigger_index"]),
                      channels={k: decode_array(v["$ndarray"]) for k, v in f["channels"].items()}, triggered=bool(f.get("triggered", True)),
                      seq=int(f.get("seq", 0)), peak=bool(f.get("peak", False)))
