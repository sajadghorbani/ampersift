"""LuxProbe without a device: the decoders, the cameras, and reading a picture you already have.

``vision.analyse(picture, profile)`` runs the vision pipeline of a LuxProbe on one picture - a numpy array, or a picture file - and returns what
every region read. It needs no camera and no device, so it can decode photographs, frames of a video you decoded yourself, or a picture from
``LuxProbe.frame()``. ``vision.decoders()`` lists the decoders (with their settings, to build a profile from), ``vision.cameras()`` the cameras that can
be used, ``vision.demo_profile()`` the profile of the simulated panel, ``vision.plugins()`` loads decoders you wrote and ``vision.model_info()`` tells what a neural model file
(for the ``neural_digits`` / ``neural_dials`` decoders) asks for and gives.
"""
from __future__ import annotations

import importlib
import os
from typing import Any, Dict, List, Optional

import numpy as np

from .. import luxprobe as _lux
from .runtime import ScriptError, check_stop


def decoders() -> List[Dict[str, Any]]:
    """The decoders a region can use: ``[{"kind", "label", "description", "params", "outputs", "teaches", "available"}]``. ``params`` lists each setting
    with its ``name``, ``type``, ``default``, ``min`` / ``max`` / ``choices`` and ``help``; ``outputs`` the values the decoder publishes (the first, with
    the empty key, is the property named after the region). Built in: ``seven_segment``, ``fourteen_segment``, ``lcd_text``, ``led``, ``rolling_counter``,
    ``dial`` and ``clock``, and the neural ``neural_digits`` and ``neural_dials`` (a model file you provide; ``available`` is false when no model runtime is installed)."""
    check_stop()
    return _lux.decoder_infos()


def cameras() -> List[Dict[str, Any]]:
    """The cameras that can be used, ``[{"kind", "id", "name"}]`` (``kind`` is the backend: ``"qt"``; the simulated panel is ``"synthetic"``). They are only
    listed, never opened. OpenCV cameras are not listed (that would open them): give their index as the camera."""
    check_stop()
    importlib.import_module("..devices.luxprobe_sources", __package__)       # (registers the Qt camera, OpenCV and file sources)
    return _lux.list_cameras()


def demo_profile() -> Dict[str, Any]:
    """The profile of the simulated panel (a 4-digit display, two lamps, a dial, an LCD, a counter and a clock, with the LCD and the counter already taught):
    a starting point for a profile, and what ``add_device("luxprobe", simulated=True)`` uses."""
    check_stop()
    return _lux.synthetic.demo_config().to_dict()


def plugins(folder: Optional[str] = None) -> List[str]:
    """Load decoders you wrote: the python files in ``folder`` (default ``~/.ampersift/luxprobe``) and the installed packages that declare the entry point group
    ``ampersift.luxprobe.decoders``; each file registers its decoders with ``@register_decoder`` (see docs/LUXPROBE.md). Returns what was loaded; a file
    that fails to load is listed as ``"name.py: the error"``."""
    check_stop()
    from pathlib import Path
    return _lux.load_plugins(Path(os.path.expanduser(folder)) if folder else None)


def model_info(path: Optional[str] = None) -> Dict[str, Any]:
    """The neural models of the ``neural_digits`` / ``neural_dials`` decoders. Without ``path``: which kinds of model file can be run on this computer,
    ``{"onnx": {"available": bool, "why": str}, "tflite": {...}}`` (``why`` says what to install when one is not available). With the path of a ``.onnx`` or
    ``.tflite`` model: what it asks for and gives, ``{"path", "format", "layout", "height", "width", "channels", "dtype", "outputs", "type"}`` - ``type`` is
    the model type the decoders choose for it (``class11``, ``class100``, ``digit_cont`` or ``analog_cont``, from the number of values it returns; empty when it
    fits none and the decoder's ``model_type`` has to say). ``"builtin"`` is the digit model that comes with LuxProbe."""
    check_stop()
    if path is None:
        return {k: {"available": ok, "why": why} for k, (ok, why) in _lux.neural.runtimes_available().items()}
    from .paths import resolve_path
    try:
        return _lux.neural.load_model(path if str(path).strip().lower() in _lux.neural.BUILTIN_NAMES else resolve_path(path)).info()
    except _lux.neural.ModelError as exc:
        raise ScriptError(str(exc)) from None


def _picture(image) -> np.ndarray:
    if isinstance(image, np.ndarray):
        return _lux.imageops.as_rgb(image)
    if isinstance(image, (str, os.PathLike)):
        from ..devices.luxprobe_sources import read_picture
        from .paths import resolve_path
        try:
            return read_picture(resolve_path(image))
        except _lux.SourceError as exc:
            raise ScriptError(str(exc)) from None
    raise ScriptError(f"a picture is a numpy array or the path of a picture file, not {type(image).__name__}")


def _config(profile) -> "_lux.ProbeConfig":
    try:
        if isinstance(profile, _lux.ProbeConfig):
            return profile.validate()
        if isinstance(profile, dict):
            return _lux.ProbeConfig.from_dict(profile)
        if isinstance(profile, (str, os.PathLike)):
            from .paths import resolve_path
            return _lux.ProbeConfig.load(resolve_path(profile))
    except (_lux.ConfigError, _lux.ParamError) as exc:
        raise ScriptError(str(exc)) from None
    raise ScriptError(f"a profile is a dict, a ProbeConfig or the path of a .luxprobe.json file, not {type(profile).__name__}")


def analyse(picture, profile) -> Dict[str, Any]:
    """Read the regions of ``profile`` (a dict as ``LuxProbe.profile()`` gives it, or the path of a ``.luxprobe.json`` file) from one ``picture`` (a numpy
    array of shape ``(h, w, 3)``, or the path of a picture file). Returns ``{"properties": {name: {"value", "text", "unit", "type", "confidence", "valid",
    "message"}}, "rois": {name: {"text", "values", "confidence", "valid", "message", "polarity", "glare", "contrast"}}, "frame", "plane", "ms", "error"}``.
    One picture has no past: a lamp's blinking and the holding of a multiplexed display's frames need a running ``LuxProbe``."""
    check_stop()
    img = _picture(picture)
    pipe = _lux.Pipeline(_config(profile))
    pipe.warmup = False
    return pipe.process(img).to_dict()
