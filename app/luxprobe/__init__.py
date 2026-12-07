"""LuxProbe: read physical indicators from a camera picture and turn them into values.

The headless core (this package; numpy only, no Qt, no device):

* ``ProbeConfig`` / ``Roi`` (``config``) - the profile: where the hardware plane is in the picture (a 4-point perspective quad) and which
  regions of it are read by which decoder;
* ``Pipeline`` (``pipeline``) - frame in, ``FrameResult`` out: warp, accumulate, adaptive threshold, decode, smooth;
* ``Decoder`` and ``register_decoder`` (``decoders``) - the plugin contract; 7- and 14-segment displays, LCD / OLED text, lamps, rolling
  counters, dials and gauges, analog clocks are built in;
* ``FrameSource`` (``sources``) - where pictures come from; ``synthetic`` is a simulated panel for tests and the simulated device.

The application's device (``app/devices/luxprobe.py``) and panel (``app/ui/panels/luxprobe.py``) are thin layers over this package.
"""
from __future__ import annotations

from . import accumulate, geometry, imageops, neural, smoothing, synthetic
from .config import ConfigError, ProbeConfig, Roi, slug
from .decoders import (BOOL, ENUM, NUMBER, TEXT, Decoder, Output, Param, ParamError, Patch, Reading, Shape, TeachError, create_decoder,
                       decoder_class, decoder_infos, decoder_kinds, load_plugins, plugin_folder, register_decoder)
from .pipeline import FrameResult, Pipeline, Property, PropertySpec, RoiResult, property_specs
from .sources import (ArraySource, Frame, FrameSource, SourceError, create_source, list_cameras, register_source, source_class, source_kinds)

OVERLAY_OPACITY = 0.6                                    # how opaque the values painted over the live picture are (RUN mode)

__all__ = [
    "ArraySource", "BOOL", "ConfigError", "Decoder", "ENUM", "Frame", "FrameResult", "FrameSource", "NUMBER", "OVERLAY_OPACITY", "Output", "Param",
    "ParamError", "Patch", "Pipeline", "ProbeConfig", "Property", "PropertySpec", "Reading", "Roi", "RoiResult", "Shape", "SourceError", "TEXT",
    "TeachError", "accumulate", "create_decoder", "create_source", "decoder_class", "decoder_infos", "decoder_kinds", "geometry", "imageops",
    "list_cameras", "load_plugins", "neural", "plugin_folder", "property_specs", "register_decoder", "register_source", "slug", "smoothing",
    "source_class", "source_kinds", "synthetic"]
