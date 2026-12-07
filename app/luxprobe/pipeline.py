"""The vision pipeline of LuxProbe: one camera frame in, the values of every region out.

For each region: warp its rectangle of the hardware plane out of the frame, hold the brightest / darkest of the last fraction of a second
(accumulation, for scanned and flickering displays), flatten the lighting and threshold adaptively (glare, gradients), hand the prepared
``Patch`` to the region's decoder, then smooth the readings in time and turn them into *properties*: named, typed, with a confidence.

The pipeline is plain numpy with no Qt and no device: feed it frames (``process``), read ``FrameResult``. It keeps the per-region state
(accumulators, history, filters) between frames and applies a changed profile (``set_config``) without losing it for the regions that did
not change.
"""
from __future__ import annotations

import json
import math
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Any, Deque, Dict, List, Optional, Tuple

import numpy as np

from . import geometry, imageops
from .accumulate import Accumulator, PolarityTracker, estimate_period, MAX_WINDOW_S
from .config import ProbeConfig, Roi
from .decoders import BOOL, ENUM, NUMBER, Decoder, Patch, Reading, Shape, TeachError, decoder_class
from .decoders.base import History
from .smoothing import ValueFilter, make_filter

HISTORY_S = 4.0                                          # seconds of brightness history every region keeps (blink / flicker analysis)
RECENT_PATCHES = 4                                       # patches kept for teaching, by regions whose decoder can learn


def format_value(value: Any, digits: int = 6) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "on" if value else "off"
    if isinstance(value, float):
        return f"{value:.{digits}g}"
    return str(value)


@dataclass
class Property:
    """One value of the device: a region's primary output is the property ``<region>``, another output ``<region>.<key>``.

    ``value`` is the last good reading (after smoothing); ``valid`` says whether the *newest* frame gave a usable one, and ``t_ns`` is when
    the last usable one was read, so ``age`` shows how stale a value is."""
    name: str
    roi: str
    output: str
    type: str
    value: Any = None
    text: str = ""
    unit: str = ""
    choices: Tuple[str, ...] = ()
    confidence: float = 0.0
    valid: bool = False
    t_ns: int = 0
    message: str = ""

    def numeric(self) -> float:
        """The value as a number for a channel: a number, a bool as 0 / 1, an enumeration as its index; NaN when there is none."""
        v = self.value
        if v is None or not self.valid:
            return math.nan
        if self.type == BOOL:
            return 1.0 if v else 0.0
        if self.type == ENUM:
            return float(self.choices.index(v)) if v in self.choices else math.nan
        try:
            return float(v)
        except (TypeError, ValueError):
            return math.nan

    def to_dict(self) -> Dict[str, Any]:
        return {"name": self.name, "roi": self.roi, "output": self.output, "type": self.type, "value": self.value, "text": self.text,
                "unit": self.unit, "choices": list(self.choices), "confidence": round(float(self.confidence), 4), "valid": self.valid,
                "t": self.t_ns / 1e9, "message": self.message}


@dataclass
class PropertySpec:
    """A property as the profile declares it (before any frame): its name, type and unit."""
    name: str
    roi: str
    output: str
    type: str
    unit: str = ""
    choices: Tuple[str, ...] = ()

    @property
    def numeric(self) -> bool:
        return self.type in (NUMBER, BOOL, ENUM)


def property_specs(config: ProbeConfig) -> List[PropertySpec]:
    """Every property the enabled regions of a profile publish, in a stable order (regions as listed, outputs as the decoder declares them)."""
    out: List[PropertySpec] = []
    for roi in config.rois:
        if not roi.enabled:
            continue
        for o in decoder_class(roi.decoder).outputs:
            primary_unit = roi.unit if (o.key == "" and o.type == NUMBER) else o.unit
            out.append(PropertySpec(roi.key if o.key == "" else f"{roi.key}.{o.key}", roi.id, o.key, o.type, primary_unit, tuple(o.choices)))
    return out


@dataclass
class RoiResult:
    roi: str                                              # the region's id
    name: str
    reading: Reading
    properties: List[str]                                 # names of the properties it publishes
    patch_size: Tuple[int, int]
    polarity: str = "bright"
    glare: float = 0.0
    contrast: float = 0.0
    window_s: float = 0.0
    ms: float = 0.0
    shapes: List[Shape] = field(default_factory=list)
    patch: Optional[Patch] = None                         # only with ``debug``

    def to_dict(self) -> Dict[str, Any]:
        d = self.reading.to_dict()
        d.update(roi=self.roi, name=self.name, polarity=self.polarity, glare=round(self.glare, 3), contrast=round(self.contrast, 1),
                 patch=list(self.patch_size), ms=round(self.ms, 2))
        return d


@dataclass
class FrameResult:
    t_ns: int
    seq: int
    frame_size: Tuple[int, int]
    plane_size: Tuple[int, int]
    results: Dict[str, RoiResult] = field(default_factory=dict)        # by region id
    properties: Dict[str, Property] = field(default_factory=dict)      # by property name
    changes: List[Dict[str, Any]] = field(default_factory=list)
    ms: float = 0.0
    error: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {"t": self.t_ns / 1e9, "seq": self.seq, "frame": list(self.frame_size), "plane": list(self.plane_size), "ms": round(self.ms, 2),
                "error": self.error, "properties": {k: v.to_dict() for k, v in self.properties.items()},
                "rois": {r.name: r.to_dict() for r in self.results.values()}}


class _RoiState:
    """Everything the pipeline keeps of one region between frames."""

    def __init__(self, roi: Roi) -> None:
        self.signature = ""
        self.decoder: Decoder
        self.acc = Accumulator()
        self.polarity = PolarityTracker()
        self.history: Deque[Tuple[float, float, Tuple[float, float, float]]] = deque()
        self.filters: Dict[str, ValueFilter] = {}
        self.last_valid_ns: Dict[str, int] = {}
        self.last_text: Dict[str, str] = {}
        self.recent: Deque[Patch] = deque(maxlen=RECENT_PATCHES)
        self.errors = 0
        self.roi = roi
        self.t_first: Optional[float] = None

    def rebuild(self, roi: Roi, signature: str) -> None:
        self.roi, self.signature = roi, signature
        self.decoder = decoder_class(roi.decoder)(**roi.params)
        self.polarity = PolarityTracker(self.decoder.polarity_hint if self.decoder.polarity_hint != "auto" else "bright")
        self.filters = {}
        self.errors = 0


class Pipeline:
    """Frames in, readings out (see the module docstring). Not thread-safe: one thread calls ``process``; give it a new profile with ``set_config``."""

    def __init__(self, config: Optional[ProbeConfig] = None) -> None:
        self.config = config if config is not None else ProbeConfig()
        self.warmup = True                               # a region gives no reading until its accumulation window has filled (False: at once, for one still picture)
        self._states: Dict[str, _RoiState] = {}
        self._geom: Optional[Tuple[Any, np.ndarray, int, int]] = None      # (key, homography, plane_w, plane_h)
        self.frames = 0
        self.ms_avg = 0.0
        self.seq = 0

    # ---- profile
    def set_config(self, config: ProbeConfig) -> None:
        """Use a new profile. Regions that are unchanged keep their accumulated frames and filters."""
        config.validate()
        self.config = config
        self._geom = None
        keep = {r.id for r in config.rois}
        for rid in list(self._states):
            if rid not in keep:
                del self._states[rid]

    def reset(self) -> None:
        self._states.clear()
        self.frames, self.ms_avg, self.seq = 0, 0.0, 0

    def geometry(self, frame_w: int, frame_h: int) -> Tuple[np.ndarray, int, int]:
        """``(homography plane -> frame, plane_w, plane_h)`` for a frame size (cached while the quad and the size stay)."""
        cfg = self.config
        key = (frame_w, frame_h, json.dumps(cfg.quad), json.dumps(cfg.plane), cfg.plane_max_px)
        if self._geom is None or self._geom[0] != key:
            pw, ph = cfg.plane_size(frame_w, frame_h)
            self._geom = (key, cfg.homography(frame_w, frame_h), pw, ph)
        return self._geom[1], self._geom[2], self._geom[3]

    def plane_image(self, frame: np.ndarray, max_px: int = 960) -> np.ndarray:
        """The hardware plane as seen straight on (``uint8`` RGB), at most ``max_px`` on the long side: what the corners of the quad frame."""
        rgb = imageops.as_rgb(frame)
        h_mat, pw, ph = self.geometry(rgb.shape[1], rgb.shape[0])
        k = min(1.0, max_px / max(pw, ph))
        return geometry.warp_patch(rgb, h_mat, 0.0, 0.0, float(pw), float(ph), max(4, int(round(pw * k))), max(4, int(round(ph * k))))

    # ---- one frame
    def _state(self, roi: Roi) -> _RoiState:
        sig = json.dumps(roi.to_dict(), sort_keys=True)
        st = self._states.get(roi.id)
        if st is None:
            st = self._states[roi.id] = _RoiState(roi)
            st.rebuild(roi, sig)
        elif st.signature != sig:
            st.rebuild(roi, sig)
        return st

    def process(self, frame: np.ndarray, t_ns: Optional[int] = None, debug: bool = False) -> FrameResult:
        """Analyse one frame (any image shape ``as_rgb`` accepts). ``debug`` keeps each region's ``Patch`` and the decoder's debug shapes in
        the result (Define mode, scripts); the running device does not need them."""
        t0 = time.perf_counter()
        t_ns = time.monotonic_ns() if t_ns is None else int(t_ns)
        rgb = imageops.as_rgb(frame)
        fh, fw = rgb.shape[:2]
        self.seq += 1
        res = FrameResult(t_ns=t_ns, seq=self.seq, frame_size=(fw, fh), plane_size=(0, 0))
        try:
            h_mat, pw, ph = self.geometry(fw, fh)
        except (geometry.GeometryError, ValueError) as exc:
            res.error = str(exc)
            return res
        res.plane_size = (pw, ph)
        for roi in self.config.rois:
            if not roi.enabled:
                continue
            r0 = time.perf_counter()
            st = self._state(roi)
            try:
                rr = self._run_roi(rgb, h_mat, pw, ph, roi, st, t_ns, res, debug)
            except Exception as exc:                                         # (one region's failure must not stop the others, or the device)
                st.errors += 1
                rd = Reading.invalid(f"{roi.name}: {type(exc).__name__}: {exc}")
                rr = RoiResult(roi=roi.id, name=roi.name, reading=rd, properties=self._publish(roi, st, st.decoder, rd, t_ns, res),
                               patch_size=(0, 0))
            rr.ms = (time.perf_counter() - r0) * 1000.0
            res.results[roi.id] = rr
        res.ms = (time.perf_counter() - t0) * 1000.0
        self.frames += 1
        self.ms_avg = res.ms if self.frames == 1 else 0.9 * self.ms_avg + 0.1 * res.ms
        return res

    def _run_roi(self, rgb: np.ndarray, h_mat: np.ndarray, pw: int, ph: int, roi: Roi, st: _RoiState, t_ns: int, res: FrameResult,
                 debug: bool) -> RoiResult:
        cfg = self.config
        dec = st.decoder
        x0, y0, w, h = cfg.roi_plane_rect(roi, pw, ph)
        out_w, out_h = cfg.patch_size(roi, pw, ph)
        patch_rgb = geometry.warp_patch(rgb, h_mat, x0, y0, w, h, out_w, out_h)
        gray = imageops.to_gray(patch_rgb)
        t_s = t_ns / 1e9
        polarity = roi.polarity if roi.polarity != "auto" else st.polarity.update(gray)

        # history of the region's brightness (blink and flicker analysis)
        level = dec.history_level(patch_rgb, gray) if dec.needs_history else float(gray.mean()) / 255.0
        cy, cx = slice(out_h // 4, max(out_h // 4 + 1, 3 * out_h // 4)), slice(out_w // 4, max(out_w // 4 + 1, 3 * out_w // 4))
        mean_c = patch_rgb[cy, cx].reshape(-1, 3).mean(axis=0)
        keep_s = max(HISTORY_S, float(dec.params.get("blink_window", 0.0)) * 1.2)
        st.history.append((t_s, level, (float(mean_c[0]), float(mean_c[1]), float(mean_c[2]))))
        while len(st.history) > 2 and t_s - st.history[0][0] > keep_s:
            st.history.popleft()
        hist_t = np.fromiter((x[0] for x in st.history), dtype=np.float64, count=len(st.history))
        hist_l = np.fromiter((x[1] for x in st.history), dtype=np.float64, count=len(st.history))

        # accumulation
        mode = roi.accumulate
        if mode == "auto":
            mode = dec.default_accumulate if dec.default_accumulate != "auto" else ("max" if polarity == "bright" else "none")
        window = roi.window_s
        if mode in ("max", "min") and roi.accumulate == "auto":
            period = estimate_period(hist_t, hist_l)
            if period is not None:
                window = min(MAX_WINDOW_S, max(window, 1.25 * period))
        st.acc.push(t_s, patch_rgb, gray)
        st.acc.trim(window)
        g_acc, mean_rgb = st.acc.result(mode, window, polarity == "dark")

        # glare: a saturated reflection on a dark-ink display is not background (an emissive display's white segments are not glare)
        glare = 0.0
        gmask = None
        if polarity == "dark" and dec.fills_glare:
            gm = imageops.glare_mask(patch_rgb) & (gray >= float(np.median(gray)) + 20.0)
            frac = float(gm.mean())
            if 0.0 < frac < 0.4:
                g_acc = imageops.fill_masked(g_acc, gm)
                glare, gmask = frac, gm
            elif frac >= 0.4:
                glare = frac
        active, info, signal = imageops.binarise_signal(g_acc, polarity, roi.threshold, roi.min_contrast, level=roi.level)
        hist = History(hist_t, hist_l, np.array([x[2] for x in st.history], dtype=np.float64).reshape(-1, 3))
        patch = Patch(rgb=patch_rgb, mean_rgb=mean_rgb, gray=g_acc, signal=signal, active=active, polarity=polarity, contrast=info["contrast"],
                      threshold=info["threshold"], glare=glare, glare_mask=gmask, history=hist, t_ns=t_ns, seq=res.seq, roi=roi)
        if dec.teaches:
            st.recent.append(patch)
        if st.t_first is None:
            st.t_first = t_s
        if self.warmup and mode != "none" and t_s - st.t_first < 0.95 * window:           # (a scanned display is not whole until the window has filled)
            reading = Reading.invalid("collecting frames")
        else:
            try:
                reading = dec.decode(patch)
            except Exception as exc:                                          # (a decoder bug must not stop the others or the device)
                st.errors += 1
                reading = Reading.invalid(f"{roi.decoder} failed: {type(exc).__name__}: {exc}")
        reading.confidence = float(reading.confidence) * (1.0 - min(glare, 1.0))
        if glare > 0.5 and reading.valid:
            reading.valid, reading.message = False, f"too much glare ({glare * 100:.0f}% of the region is a reflection)"
        names = self._publish(roi, st, dec, reading, t_ns, res)
        shapes = dec.debug_shapes(patch, reading) if debug else []
        return RoiResult(roi=roi.id, name=roi.name, reading=reading, properties=names, patch_size=(out_w, out_h), polarity=polarity, glare=glare,
                         contrast=info["contrast"], window_s=window, shapes=shapes, patch=patch if debug else None)

    def _publish(self, roi: Roi, st: _RoiState, dec: Decoder, reading: Reading, t_ns: int, res: FrameResult) -> List[str]:
        names: List[str] = []
        for o in dec.outputs:
            name = roi.key if o.key == "" else f"{roi.key}.{o.key}"
            raw = reading.values.get(o.key)
            if raw is not None and o.key == "" and o.type == NUMBER:
                raw = float(raw) * roi.scale + roi.offset
            flt = st.filters.get(o.key)
            if flt is None:
                flt = st.filters[o.key] = make_filter(roi.smoothing, roi.smooth_n, o.type)           # type: ignore[assignment]
            usable = reading.valid and raw is not None
            value = flt.update(raw if usable else None)
            if usable:
                st.last_valid_ns[o.key] = t_ns
            text = format_value(value)
            if o.key == "" and value is not None and value == raw and reading.text and (o.type != NUMBER or (roi.scale == 1.0 and roi.offset == 0.0)):
                text = reading.text                                            # (the display's own text: "12.50", not 12.5)
            prop = Property(name=name, roi=roi.id, output=o.key, type=o.type, value=value, text=text,
                            unit=roi.unit if (o.key == "" and o.type == NUMBER) else o.unit, choices=tuple(o.choices),
                            confidence=reading.confidence if usable else 0.0, valid=usable and value is not None,
                            t_ns=st.last_valid_ns.get(o.key, 0), message=reading.message)
            res.properties[name] = prop
            names.append(name)
            if roi.on_change and o.key == "" and prop.valid and st.last_text.get(name) not in (None, prop.text):
                res.changes.append({"name": name, "old": st.last_text[name], "new": prop.text, "t_ns": t_ns, "roi": roi.id})
            if prop.valid:
                st.last_text[name] = prop.text
        return names

    # ---- teaching
    def teach(self, name_or_id: str, **hint: Any) -> Dict[str, Any]:
        """Teach a region's decoder from the last frames it saw (``hint`` says what is on the hardware now: ``text="12.5"``, ``state="on"``,
        ``point="min"`` ...). The learnt parameters are stored in the region's settings and returned."""
        roi = self.config.roi(name_or_id)
        if not decoder_class(roi.decoder).teaches:
            raise TeachError(f"{decoder_class(roi.decoder).label} has nothing to teach")
        st = self._states.get(roi.id)
        if st is None or not st.recent:
            raise TeachError("no frame has been analysed yet: let the camera run for a moment first")
        updates = st.decoder.teach(list(st.recent), **hint)
        merged = dict(roi.params)
        merged.update(updates)
        roi.params = decoder_class(roi.decoder).resolve_params(merged)
        return updates
