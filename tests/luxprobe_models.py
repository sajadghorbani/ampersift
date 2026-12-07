"""Tiny classifier files for the neural decoder tests of LuxProbe: ``Reshape -> fully connected [-> softmax]`` models written byte by byte, an ``.onnx``
file without the onnx package and a ``.tflite`` file with the flatbuffers one. They are template matchers (a row of weights per class), not trained
networks: they have the input and output shapes of the models of AI-on-the-edge-device, which is all the decoders see of them."""
from __future__ import annotations

from pathlib import Path
from typing import List, Sequence

import numpy as np


# ------------------------------------------------------------------------------------------------------------------------------------ ONNX
def _varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _ld(field: int, payload: bytes) -> bytes:
    return _varint(field << 3 | 2) + _varint(len(payload)) + payload


def _int(field: int, v: int) -> bytes:
    return _varint(field << 3) + _varint(v)


def _str(field: int, s: str) -> bytes:
    return _ld(field, s.encode())


def _tensor(name: str, dims: Sequence[int], data_type: int, raw: bytes) -> bytes:
    return b"".join(_int(1, d) for d in dims) + _int(2, data_type) + _str(8, name) + _ld(9, raw)


def _value_info(name: str, dims: Sequence[int]) -> bytes:
    shape = b"".join(_ld(1, _int(1, d)) for d in dims)
    tensor_type = _int(1, 1) + _ld(2, shape)                                  # (float, shape)
    return _str(1, name) + _ld(2, _ld(1, tensor_type))


def _node(op: str, inputs: Sequence[str], outputs: Sequence[str], attrs: bytes = b"") -> bytes:
    return b"".join(_str(1, i) for i in inputs) + b"".join(_str(2, o) for o in outputs) + _str(4, op) + attrs


def write_onnx_classifier(path: Path, weights: np.ndarray, bias: np.ndarray, height: int, width: int, channels: int = 3, layout: str = "nhwc",
                          softmax: bool = True) -> Path:
    """An ``.onnx`` model: a picture ``(1, h, w, c)`` (``layout`` "nhwc") or ``(1, c, h, w)`` ("nchw") of floats in, ``weights @ flatten(picture) + bias``
    out (``softmax`` applied when asked). ``weights`` is ``(classes, h * w * c)`` in the order of the layout."""
    n_out = weights.shape[0]
    dims = [1, height, width, channels] if layout == "nhwc" else [1, channels, height, width]
    shape = np.array([1, -1], np.int64).tobytes()
    nodes = [_ld(1, _node("Reshape", ["input", "flat_shape"], ["flat"])),
             _ld(1, _node("Gemm", ["flat", "w", "b"], ["scores" if softmax else "output"], _ld(5, _str(1, "transB") + _int(3, 1) + _int(20, 2))))]
    if softmax:
        nodes.append(_ld(1, _node("Softmax", ["scores"], ["output"])))
    graph = (b"".join(nodes) + _str(2, "classifier")
             + _ld(5, _tensor("flat_shape", [2], 7, shape))
             + _ld(5, _tensor("w", list(weights.shape), 1, weights.astype("<f4").tobytes()))
             + _ld(5, _tensor("b", [n_out], 1, bias.astype("<f4").tobytes()))
             + _ld(11, _value_info("input", dims)) + _ld(12, _value_info("output", [1, n_out])))
    model = _int(1, 8) + _str(2, "luxprobe-tests") + _ld(7, graph) + _ld(8, _int(2, 13))
    Path(path).write_bytes(model)
    return Path(path)


# ---------------------------------------------------------------------------------------------------------------------------------- TFLITE
def write_tflite_classifier(path: Path, weights: np.ndarray, bias: np.ndarray, height: int, width: int, channels: int = 3, softmax: bool = True) -> Path:
    """A ``.tflite`` model of the same kind (NHWC float input; FULLY_CONNECTED flattens the picture, then SOFTMAX when asked)."""
    import flatbuffers
    b = flatbuffers.Builder(1024)
    n_out = weights.shape[0]

    def vec_i32(values: Sequence[int]) -> int:
        b.StartVector(4, len(values), 4)
        for v in reversed(values):
            b.PrependInt32(v)
        return b.EndVector()

    def tensor(shape: Sequence[int], buffer: int, name: str) -> int:
        n, s = b.CreateString(name), vec_i32(shape)
        b.StartObject(8)
        b.PrependUOffsetTRelativeSlot(0, s, 0)
        b.PrependInt8Slot(1, 0, 0)                                           # FLOAT32
        b.PrependUint32Slot(2, buffer, 0)
        b.PrependUOffsetTRelativeSlot(3, n, 0)
        return b.EndObject()

    def buffer(data: np.ndarray = None) -> int:
        d = b.CreateNumpyVector(np.frombuffer(data.astype("<f4").tobytes(), np.uint8)) if data is not None else None
        b.StartObject(1)
        if d is not None:
            b.PrependUOffsetTRelativeSlot(0, d, 0)
        return b.EndObject()

    def opcode(code: int) -> int:
        b.StartObject(4)
        b.PrependInt8Slot(0, min(code, 127), 0)
        b.PrependInt32Slot(2, 1, 1)
        b.PrependInt32Slot(3, code, 0)
        return b.EndObject()

    def operator(code_index: int, inputs: Sequence[int], outputs: Sequence[int], options_type: int, options: int) -> int:
        i, o = vec_i32(inputs), vec_i32(outputs)
        b.StartObject(5)
        b.PrependUint32Slot(0, code_index, 0)
        b.PrependUOffsetTRelativeSlot(1, i, 0)
        b.PrependUOffsetTRelativeSlot(2, o, 0)
        b.PrependUint8Slot(3, options_type, 0)
        b.PrependUOffsetTRelativeSlot(4, options, 0)
        return b.EndObject()

    def table_of(fn=None) -> int:
        b.StartObject(1)
        if fn:
            fn()
        return b.EndObject()

    def vec_of(offsets: List[int]) -> int:
        b.StartVector(4, len(offsets), 4)
        for off in reversed(offsets):
            b.PrependUOffsetTRelative(off)
        return b.EndVector()

    buffers = [buffer(), buffer(weights), buffer(bias)]
    tensors = [tensor([1, height, width, channels], 0, "input"), tensor(list(weights.shape), 1, "w"), tensor([n_out], 2, "b"),
               tensor([1, n_out], 0, "scores" if softmax else "output")]
    ops = [operator(0, [0, 1, 2], [3], 8, table_of())]                        # FULLY_CONNECTED (options: FullyConnectedOptions, all defaults)
    codes = [opcode(9)]
    if softmax:
        tensors.append(tensor([1, n_out], 0, "output"))
        ops.append(operator(1, [3], [4], 9, table_of(lambda: b.PrependFloat32Slot(0, 1.0, 0.0))))    # SOFTMAX (beta 1)
        codes.append(opcode(25))
    out_index = 4 if softmax else 3
    t_vec, op_vec = vec_of(tensors), vec_of(ops)
    in_vec, out_vec = vec_i32([0]), vec_i32([out_index])
    b.StartObject(5)
    b.PrependUOffsetTRelativeSlot(0, t_vec, 0)
    b.PrependUOffsetTRelativeSlot(1, in_vec, 0)
    b.PrependUOffsetTRelativeSlot(2, out_vec, 0)
    b.PrependUOffsetTRelativeSlot(3, op_vec, 0)
    sub = b.EndObject()
    codes_vec, subs_vec, bufs_vec = vec_of(codes), vec_of([sub]), vec_of(buffers)
    b.StartObject(8)
    b.PrependUint32Slot(0, 3, 0)
    b.PrependUOffsetTRelativeSlot(1, codes_vec, 0)
    b.PrependUOffsetTRelativeSlot(2, subs_vec, 0)
    b.PrependUOffsetTRelativeSlot(4, bufs_vec, 0)
    root = b.EndObject()
    b.Finish(root, file_identifier=b"TFL3")
    Path(path).write_bytes(bytes(b.Output()))
    return Path(path)


# --------------------------------------------------------------------------------------------------------------------------- the classifiers
def template_classifier(templates: np.ndarray, scale: float = 0.1):
    """``(weights, bias)`` of a nearest-template classifier for pictures of floats 0..255: the template ``t`` (``(classes, h, w, c)``, 0..255) with the
    smallest squared distance to the picture gets the highest score (``-scale * |x - t|^2`` in units of 0..1 pixel values)."""
    t = templates.reshape(len(templates), -1).astype(np.float64) / 255.0
    return (2.0 * scale * t / 255.0).astype(np.float32), (-scale * (t * t).sum(axis=1)).astype(np.float32)


def pointer_image(angle_deg: float, size: int = 32) -> np.ndarray:
    """A dark pointer on a white ground from the centre of a ``size x size`` picture to 0.45 of its width, at ``angle_deg`` clockwise from straight up."""
    ys, xs = np.mgrid[0:size, 0:size].astype(np.float64)
    c = (size - 1) / 2.0
    a = np.radians(angle_deg)
    tip = np.array([np.sin(a), -np.cos(a)]) * 0.45 * size
    p = np.stack([xs - c, ys - c], axis=-1)
    t = np.clip((p @ tip) / float(tip @ tip), 0.0, 1.0)
    dist = np.linalg.norm(p - t[..., None] * tip, axis=-1)
    dark = np.clip(1.5 - dist, 0.0, 1.0)                                              # (a pointer about 2 pixels wide)
    return np.repeat((255.0 * (1.0 - dark))[:, :, None], 3, axis=2).astype(np.uint8)


def pointer_regressor(size: int = 32):
    """``(weights, bias)`` of a linear model that gives ``(sin, cos)`` of the angle of ``pointer_image`` from the picture: the dark pixels weighted by their
    position are the pointer's centroid, a point on the pointer, scaled so that a pointer at 90 degrees gives a sine of 1."""
    ys, xs = np.mgrid[0:size, 0:size].astype(np.float64)
    dx, dy = xs - (size - 1) / 2.0, (size - 1) / 2.0 - ys
    w = np.repeat(np.stack([-dx, -dy])[:, :, :, None], 3, axis=3).reshape(2, -1)
    x = pointer_image(90.0, size).astype(np.float64).reshape(-1)
    return (w / float(w[0] @ x)).astype(np.float32), np.zeros(2, np.float32)
