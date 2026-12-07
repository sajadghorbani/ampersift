"""Neural classifiers for LuxProbe: a small picture model run on every digit or pointer of a region, the way AI-on-the-edge-device reads utility meters.

The model is a file you provide: ``.onnx`` (run with onnxruntime) or ``.tflite`` (run with ai-edge-litert, tflite-runtime or TensorFlow, whichever is
installed). It takes one small colour picture and returns one row of scores. The models of AI-on-the-edge-device are of four kinds, told apart by what
they return (``guess_type``):

* ``class11`` - a digit picture (20 x 32) in, 11 scores out: the digits 0-9 and ``N`` (not a number);
* ``class100`` - a digit or pointer picture in, 100 scores out: the position 0.0-9.9 on the wheel or dial in steps of a tenth;
* ``digit_cont`` - a digit picture in, 10 scores out: the digits 0-9, a value between two digits shown by the two neighbouring neurons;
* ``analog_cont`` - a pointer picture (32 x 32) in, 2 values out: the sine and cosine of the pointer's angle.

``interpret`` turns the scores of one picture into a *position* on a 0..10 scale (the digit and how far the wheel has turned towards the next one),
which is what ``decoders.counter.resolve_wheels`` combines into a number. Nothing here needs Qt, and the packages are only imported when a model is opened.
"""
from __future__ import annotations

import importlib
import importlib.util
import json
import math
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Dict, Optional, Sequence, Tuple

import numpy as np

from . import imageops

MODEL_TYPES = ("auto", "class11", "class100", "digit_cont", "analog_cont")
OUTPUTS = {"class11": 11, "class100": 100, "digit_cont": 10, "analog_cont": 2}          # the number of values per picture of each type
INPUT_RANGES = ("raw", "unit", "signed")                                                  # 0..255 (as the AI-on-the-edge firmware feeds it), 0..1, -1..1
COLOR_ORDERS = ("rgb", "bgr")
DIGIT_SIZE = (32, 20)                                                                     # (height, width) of the digit pictures of the AI-on-the-edge models
POINTER_SIZE = (32, 32)
_TFLITE_MODULES = ("ai_edge_litert.interpreter", "tflite_runtime.interpreter", "tensorflow.lite")
_CACHE_SIZE = 8


class ModelError(RuntimeError):
    """A model that cannot be opened or run; ``hint`` says what to install or change."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint

    def __str__(self) -> str:
        return f"{super().__str__()} ({self.hint})" if self.hint else super().__str__()


# --------------------------------------------------------------------------------------------------------------------------------- runtimes
def runtimes_available() -> Dict[str, Tuple[bool, str]]:
    """``{"onnx": (usable, why not), "tflite": (usable, why not)}``: which model files can be run (checked without importing the packages)."""
    res: Dict[str, Tuple[bool, str]] = {}
    res["onnx"] = (True, "") if importlib.util.find_spec("onnxruntime") is not None else (False, "install onnxruntime")
    have = [m.split(".")[0] for m in _TFLITE_MODULES if importlib.util.find_spec(m.split(".")[0]) is not None]
    res["tflite"] = (True, have[0]) if have else (False, "install ai-edge-litert (or tflite-runtime, or tensorflow)")
    return res


def _tflite_interpreter_class() -> Any:
    for name in _TFLITE_MODULES:
        if importlib.util.find_spec(name.split(".")[0]) is None:
            continue
        try:
            cls = getattr(importlib.import_module(name), "Interpreter", None)
        except Exception:                                                                  # (a runtime that is installed but broken: try the next)
            continue
        if cls is not None:
            return cls
    return None


# --------------------------------------------------------------------------------------------------------------------------------- the model
_ONNX_TYPES = {"tensor(float)": np.float32, "tensor(float16)": np.float16, "tensor(uint8)": np.uint8, "tensor(int8)": np.int8}


class Model:
    """An opened model file. ``predict`` runs it on a list of pictures and returns one row of scores for each."""

    def __init__(self, path: Any) -> None:
        p = Path(str(path)).expanduser()
        if not p.is_file():
            raise ModelError(f"the model file {p} does not exist")
        self.path = str(p)
        self.format = p.suffix.lower().lstrip(".")
        self._lock = threading.Lock()
        self._quant_in: Optional[Tuple[float, float]] = None
        self._quant_out: Optional[Tuple[float, float]] = None
        self.layout = "nhwc"
        self.height: Optional[int] = None
        self.width: Optional[int] = None
        self.channels = 3
        self.in_dtype: Any = np.float32
        self.n_out = 0
        if self.format == "onnx":
            self._open_onnx(p)
        elif self.format == "tflite":
            self._open_tflite(p)
        else:
            raise ModelError(f"{p.name}: a model file is .onnx or .tflite")

    # ---- opening
    def _open_onnx(self, p: Path) -> None:
        ok, why = runtimes_available()["onnx"]
        if not ok:
            raise ModelError("an .onnx model needs onnxruntime", why)
        import onnxruntime as ort                                                           # type: ignore[import-not-found]
        try:
            self._sess = ort.InferenceSession(str(p), providers=["CPUExecutionProvider"])
        except Exception as exc:
            raise ModelError(f"cannot open the model {p.name}: {exc}") from None
        inp = self._sess.get_inputs()[0]
        self._in_name = inp.name
        self.in_dtype = _ONNX_TYPES.get(inp.type, np.float32)
        self._set_input([d if isinstance(d, int) else -1 for d in inp.shape], p.name)
        shape = self._sess.get_outputs()[0].shape
        self.n_out = int(shape[-1]) if shape and isinstance(shape[-1], int) else 0

    def _open_tflite(self, p: Path) -> None:
        cls = _tflite_interpreter_class()
        if cls is None:
            raise ModelError("a .tflite model needs a TFLite runtime", runtimes_available()["tflite"][1] or "install ai-edge-litert")
        try:
            it = cls(model_path=str(p))
            it.allocate_tensors()
        except Exception as exc:
            raise ModelError(f"cannot open the model {p.name}: {exc}") from None
        self._interp = it
        din = it.get_input_details()[0]
        dout = it.get_output_details()[0]
        self._in_index, self._out_index = din["index"], dout["index"]
        self.in_dtype = din["dtype"]
        scale, zero = din.get("quantization", (0.0, 0))
        self._quant_in = (float(scale), float(zero)) if scale and np.dtype(self.in_dtype).kind in "iu" else None
        oscale, ozero = dout.get("quantization", (0.0, 0))
        self._quant_out = (float(oscale), float(ozero)) if oscale and np.dtype(dout["dtype"]).kind in "iu" else None
        self._set_input([int(x) for x in din["shape"]], p.name)
        self.n_out = int(dout["shape"][-1]) if len(dout["shape"]) else 0

    def _set_input(self, shape: Sequence[int], name: str) -> None:
        if len(shape) != 4:
            raise ModelError(f"{name}: the model takes a picture as (batch, height, width, channels); this one takes {list(shape)}")
        if shape[3] in (1, 3):
            self.layout, self.channels, h, w = "nhwc", shape[3], shape[1], shape[2]
        elif shape[1] in (1, 3):
            self.layout, self.channels, h, w = "nchw", shape[1], shape[2], shape[3]
        else:
            raise ModelError(f"{name}: cannot tell the channels of the input {list(shape)} (a grey or RGB picture has 1 or 3)")
        self.height = h if h > 0 else None
        self.width = w if w > 0 else None

    # ---- running
    def info(self) -> Dict[str, Any]:
        """What the model asks for and gives: ``{"path", "format", "layout", "height", "width", "channels", "dtype", "outputs", "type"}`` (``type`` is the guess of ``guess_type``)."""
        return {"path": self.path, "format": self.format, "layout": self.layout, "height": self.height, "width": self.width, "channels": self.channels,
                "dtype": np.dtype(self.in_dtype).name, "outputs": self.n_out, "type": guess_type(self.n_out)}

    def _prepare(self, image: np.ndarray, size: Tuple[int, int], order: str, value_range: str) -> np.ndarray:
        h, w = self.height or size[0], self.width or size[1]
        img = imageops.resize(np.asarray(image, dtype=np.float32) if np.ndim(image) == 3 else imageops.as_rgb(image).astype(np.float32), h, w)
        if self.channels == 1:
            img = imageops.to_gray(img)[:, :, None]
        elif order == "bgr":
            img = img[:, :, ::-1]
        if value_range == "unit":
            img = img / np.float32(255.0)
        elif value_range == "signed":
            img = img / np.float32(127.5) - np.float32(1.0)
        if self._quant_in is not None:
            scale, zero = self._quant_in
            info = np.iinfo(self.in_dtype)
            img = np.clip(np.round(img / scale + zero), info.min, info.max)
        img = np.ascontiguousarray(img.astype(self.in_dtype))
        if self.layout == "nchw":
            img = np.ascontiguousarray(img.transpose(2, 0, 1))
        return img[None]

    def _run(self, x: np.ndarray) -> np.ndarray:
        if self.format == "onnx":
            out = self._sess.run(None, {self._in_name: x})[0]
        else:
            self._interp.set_tensor(self._in_index, x)
            self._interp.invoke()
            out = self._interp.get_tensor(self._out_index)
            if self._quant_out is not None:
                scale, zero = self._quant_out
                out = (out.astype(np.float32) - zero) * scale
        return np.asarray(out, dtype=np.float32).reshape(-1)

    def predict(self, images: Sequence[np.ndarray], order: str = "rgb", value_range: str = "raw", size: Tuple[int, int] = DIGIT_SIZE) -> np.ndarray:
        """The scores of every picture (RGB ``uint8`` or float 0..255, any size: it is resized to what the model takes, or to ``size`` when the model
        accepts any), ``(len(images), outputs)`` float32. ``order`` rgb / bgr is the channel order the model was trained with; ``value_range`` raw (0..255),
        unit (0..1) or signed (-1..1) is what its input expects."""
        with self._lock:
            rows = [self._run(self._prepare(im, size, order, value_range)) for im in images]
        return np.stack(rows) if rows else np.zeros((0, self.n_out), np.float32)


_CACHE: Dict[Tuple[str, int, int], Model] = {}
_CACHE_LOCK = threading.Lock()


def load_model(path: Any) -> Model:
    """The model at ``path`` (opened once and kept; opened again when the file changes); "" or "builtin" is the digit model that comes with LuxProbe. Raises ``ModelError``."""
    if str(path).strip().lower() in BUILTIN_NAMES:
        return builtin_digits()
    p = Path(str(path)).expanduser()
    try:
        st = p.stat()
    except OSError:
        raise ModelError(f"the model file {p} does not exist") from None
    key = (str(p.resolve()), st.st_mtime_ns, st.st_size)
    with _CACHE_LOCK:
        model = _CACHE.get(key)
    if model is None:
        model = Model(p)
        with _CACHE_LOCK:
            if len(_CACHE) >= _CACHE_SIZE:
                _CACHE.pop(next(iter(_CACHE)))
            _CACHE[key] = model
    return model


def clear_models() -> None:
    with _CACHE_LOCK:
        _CACHE.clear()


# ----------------------------------------------------------------------------------------------------------------------- the built-in model
BUILTIN_NAMES = ("", "builtin", "builtin:digits")                                         # what the ``model`` setting says for "the one that comes with LuxProbe"
_BUILTIN_FILE = Path(__file__).with_name("models") / "digits11.npz"


def _conv3(x: np.ndarray, w: np.ndarray, b: np.ndarray) -> np.ndarray:
    """3 x 3 convolution with zero padding of ``x`` ``(n, c, h, w)`` by ``w`` ``(o, c, 3, 3)``."""
    n, c, h, wd = x.shape
    win = np.lib.stride_tricks.sliding_window_view(np.pad(x, ((0, 0), (0, 0), (1, 1), (1, 1))), (3, 3), axis=(2, 3))          # (n, c, h, w, 3, 3)
    cols = win.transpose(0, 2, 3, 1, 4, 5).reshape(n * h * wd, c * 9)
    return (cols @ w.reshape(w.shape[0], -1).T + b).reshape(n, h, wd, -1).transpose(0, 3, 1, 2)


def _pool2(x: np.ndarray) -> np.ndarray:
    n, c, h, w = x.shape
    return x.reshape(n, c, h // 2, 2, w // 2, 2).max(axis=(3, 5))


class BuiltinDigits(Model):
    """The digit classifier that comes with LuxProbe (``models/digits11.npz``, made by ``tools/train_digit_model.py`` from drawn digits - fonts, 7- and 14-segment,
    dot matrix and rolling wheels in LED, LCD and printed colours - not from any third-party model): a picture of one digit 32 x 20, any colours, light on dark or dark on
    light, in; 11 probabilities out (the digits 0-9 and N, not a digit). It runs with numpy alone: no runtime package, no file to choose."""

    def __init__(self) -> None:
        self.path, self.format, self.layout = "builtin:digits", "builtin", "nhwc"
        self.height, self.width, self.channels, self.in_dtype, self.n_out = 32, 20, 3, np.float32, 11
        self._lock = threading.Lock()
        self._quant_in = self._quant_out = None
        try:
            z = np.load(_BUILTIN_FILE)
            self._w = {k: np.asarray(z[k], np.float32) for k in ("c1w", "c1b", "c2w", "c2b", "f1w", "f1b", "f2w", "f2b")}
            self.meta = json.loads(str(z["meta"]))
        except (OSError, KeyError, ValueError) as exc:
            raise ModelError(f"the built-in digit model cannot be read ({_BUILTIN_FILE.name}): {exc}") from None

    def _run(self, x: np.ndarray) -> np.ndarray:
        w = self._w
        t = np.ascontiguousarray(x.transpose(0, 3, 1, 2), dtype=np.float32)               # (n, 3, h, w) in 0..255
        t = (t - t.mean(axis=(1, 2, 3), keepdims=True)) / (t.std(axis=(1, 2, 3), keepdims=True) + 4.0)            # (no lighting, no colour, no polarity: the model sees contrast)
        t = _pool2(np.maximum(_conv3(t, w["c1w"], w["c1b"]), 0.0))
        t = _pool2(np.maximum(_conv3(t, w["c2w"], w["c2b"]), 0.0))
        t = np.maximum(t.reshape(len(t), -1) @ w["f1w"].T + w["f1b"], 0.0)
        z = t @ w["f2w"].T + w["f2b"]
        e = np.exp(z - z.max(axis=1, keepdims=True))
        return (e / e.sum(axis=1, keepdims=True))[0].astype(np.float32)


_BUILTIN: Optional[BuiltinDigits] = None


def builtin_digits() -> BuiltinDigits:
    """The built-in digit model (read once)."""
    global _BUILTIN
    with _CACHE_LOCK:
        if _BUILTIN is None:
            _BUILTIN = BuiltinDigits()
        return _BUILTIN


# ------------------------------------------------------------------------------------------------------------------------- the scores
def guess_type(n_out: int) -> str:
    """The model type that gives ``n_out`` values per picture (11 class11, 100 class100, 10 digit_cont, 2 analog_cont), "" when none does."""
    for kind, n in OUTPUTS.items():
        if n == n_out:
            return kind
    return ""


def softmax(scores: np.ndarray) -> np.ndarray:
    """The scores as probabilities: unchanged when they already are (non-negative, summing to 1), else the softmax of them."""
    s = np.asarray(scores, dtype=np.float64)
    if s.min() >= 0.0 and abs(float(s.sum()) - 1.0) < 0.05:
        return s / max(float(s.sum()), 1e-12)
    e = np.exp(s - s.max())
    return e / e.sum()


@dataclass
class Cell:
    """What a model made of one picture: ``position`` on the 0..10 scale (None when the model says it is not a digit), ``confidence`` 0..1, ``label``."""
    position: Optional[float]
    confidence: float
    label: str


def interpret(scores: np.ndarray, kind: str, swap_sincos: bool = False) -> Cell:
    """The ``Cell`` for the scores of one picture of a model of type ``kind`` (``class11`` ... ``analog_cont``)."""
    s = np.asarray(scores, dtype=np.float64).reshape(-1)
    if kind not in OUTPUTS:
        raise ValueError(f"unknown model type {kind!r}; the types are {', '.join(OUTPUTS)}")
    if len(s) != OUTPUTS[kind]:
        raise ValueError(f"a {kind} model gives {OUTPUTS[kind]} values per picture, this one gives {len(s)}")
    if kind == "analog_cont":
        sin_v, cos_v = (s[1], s[0]) if swap_sincos else (s[0], s[1])
        frac = (math.atan2(float(sin_v), float(cos_v)) / (2.0 * math.pi)) % 1.0                       # 0 is straight up, 0.25 is 3 o'clock
        pos = frac * 10.0
        return Cell(pos, float(min(1.0, math.hypot(float(sin_v), float(cos_v)))), f"{pos:.1f}")
    p = softmax(s)
    k = int(p.argmax())
    if kind == "class11":
        return Cell(None if k == 10 else float(k), float(p[k]), "N" if k == 10 else str(k))
    if kind == "class100":
        return Cell(k / 10.0, float(p[k]), f"{k / 10.0:.1f}")
    # digit_cont: the value between two digits is the weighted mean of the best neuron and its better neighbour (round the circle: 9 is next to 0)
    up, down = p[(k + 1) % 10], p[(k - 1) % 10]
    lo, hi = (k, k + 1) if up >= down else (k - 1, k)
    w_lo, w_hi = float(p[lo % 10]), float(p[hi % 10])
    pos = ((lo * w_lo + hi * w_hi) / max(w_lo + w_hi, 1e-12)) % 10.0
    return Cell(pos, float(min(1.0, w_lo + w_hi)), f"{pos:.1f}")
