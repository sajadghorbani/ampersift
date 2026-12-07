"""The LuxProbe profile: where the hardware plane is in the camera image and which regions of it are read by which decoder.

``ProbeConfig`` is plain data (dataclasses that round-trip through JSON): the perspective ``quad``, the ``plane`` size, the regions
(``Roi``) with their decoder and settings, and the processing rate. The device stores it in its source settings; ``save`` / ``load``
write it as a ``.luxprobe.json`` profile that can be moved to another computer or camera.

Coordinates: the quad is in 0..1 of the camera frame (so a change of the camera's resolution keeps it), a region's rectangle in 0..1 of
the plane (so a change of the plane's size keeps it).
"""
from __future__ import annotations

import copy
import dataclasses
import json
import re
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple

from . import geometry
from .decoders.base import POLARITIES, ParamError, create_decoder, decoder_class

SCHEMA_VERSION = 1
THRESHOLDS = ("auto", "plane", "sauvola", "otsu", "fixed")
ACCUMULATIONS = ("auto", "none", "max", "min", "mean", "decay")
SMOOTHINGS = ("auto", "none", "median", "mode", "hysteresis")
MIN_ROI = 0.004                                         # the smallest side of a region, in 0..1 of the plane
ROI_COLORS = ["#35d07f", "#3b8bff", "#ffd23f", "#ff9f43", "#a66cff", "#22d3ee", "#ff6b9d", "#ff5d73"]


class ConfigError(ValueError):
    """A profile that cannot be used; the message says which region / setting and why."""


def slug(name: str) -> str:
    """The property key of a region name: letters, digits, ``_`` and ``-`` (anything else becomes ``_``; a dot would clash with ``name.output``)."""
    return re.sub(r"[^A-Za-z0-9_\-]+", "_", str(name).strip()).strip("_") or "roi"


@dataclass
class Roi:
    """One region of interest: a rectangle of the plane, the decoder that reads it and how its pixels are prepared.

    ``params`` are the decoder's own settings (checked against its schema). The processing settings: ``polarity`` (lit segments are
    ``bright`` or ``dark`` ink; ``auto`` finds out), ``threshold`` (``auto`` flattens the lighting and splits with Otsu; ``sauvola`` for
    strong uneven glare; ``fixed`` uses ``level``), ``min_contrast`` (grey levels the foreground must stand out by, else the region is
    blank), ``accumulate`` / ``window_s`` (hold the brightest / darkest of the last ``window_s`` seconds so a scanned display reads whole;
    ``auto`` chooses by polarity), ``smoothing`` / ``smooth_n`` (a median or a majority vote over the last readings). ``scale`` and
    ``offset`` turn the primary number into engineering units (``value * scale + offset``)."""
    name: str
    rect: List[float]
    decoder: str = "seven_segment"
    params: Dict[str, Any] = field(default_factory=dict)
    unit: str = ""
    scale: float = 1.0
    offset: float = 0.0
    polarity: str = "auto"
    threshold: str = "auto"
    level: float = 128.0
    min_contrast: float = 16.0
    accumulate: str = "auto"
    window_s: float = 0.3
    smoothing: str = "auto"
    smooth_n: int = 3
    on_change: bool = False
    enabled: bool = True
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:6])
    color: str = ""

    @property
    def key(self) -> str:
        return slug(self.name)

    def to_dict(self) -> Dict[str, Any]:
        return copy.deepcopy(dataclasses.asdict(self))

    @classmethod
    def from_dict(cls, d: Dict[str, Any]) -> "Roi":
        names = {f.name for f in dataclasses.fields(cls)}
        bad = sorted(set(d) - names)
        if bad:
            raise ConfigError(f"region {d.get('name', '?')!r} has unknown setting(s) {', '.join(bad)}; the settings are {', '.join(sorted(names))}")
        if "name" not in d or "rect" not in d:
            raise ConfigError("a region needs a name and a rect")
        r = cls(**copy.deepcopy(d))
        r.rect = [float(v) for v in r.rect]
        return r

    def check(self) -> None:
        who = f"region {self.name!r}"
        if not str(self.name).strip():
            raise ConfigError("a region needs a name")
        if len(self.rect) != 4 or any(not isinstance(v, (int, float)) for v in self.rect):
            raise ConfigError(f"{who}: rect must be [x, y, w, h] in 0..1 of the plane")
        x, y, w, h = self.rect
        if w < MIN_ROI or h < MIN_ROI or x < -1e-9 or y < -1e-9 or x + w > 1 + 1e-9 or y + h > 1 + 1e-9:
            raise ConfigError(f"{who}: rect {self.rect} must lie inside the plane (0..1) and be at least {MIN_ROI:g} wide and high")
        for name, allowed in (("polarity", POLARITIES), ("threshold", THRESHOLDS), ("accumulate", ACCUMULATIONS), ("smoothing", SMOOTHINGS)):
            if getattr(self, name) not in allowed:
                raise ConfigError(f"{who}: {name} must be one of {', '.join(allowed)} (not {getattr(self, name)!r})")
        if not 0.0 <= self.window_s <= 30.0:
            raise ConfigError(f"{who}: window_s must be between 0 and 30 seconds")
        if not 1 <= int(self.smooth_n) <= 99:
            raise ConfigError(f"{who}: smooth_n must be between 1 and 99")
        try:
            decoder_class(self.decoder).resolve_params(self.params)
        except ParamError as exc:
            raise ConfigError(f"{who}: {exc}") from None


@dataclass
class ProbeConfig:
    """The whole profile. ``quad`` None means the plane is the whole camera frame; ``plane`` None gives the plane the size of the quad in
    camera pixels (at most ``plane_max_px`` on the long side). ``process_hz`` caps how often frames are analysed."""
    rois: List[Roi] = field(default_factory=list)
    quad: Optional[List[List[float]]] = None
    plane: Optional[List[int]] = None
    plane_max_px: int = 1280
    patch_max_px: int = 512
    process_hz: float = 15.0
    version: int = SCHEMA_VERSION

    # ---- regions
    def find(self, name_or_id: str) -> Optional[Roi]:
        s = str(name_or_id)
        for r in self.rois:
            if r.id == s or r.name == s or r.key == slug(s):
                return r
        return None

    def roi(self, name_or_id: str) -> Roi:
        r = self.find(name_or_id)
        if r is None:
            raise ConfigError(f"there is no region {name_or_id!r}; the regions are {', '.join(x.name for x in self.rois) or 'none'}")
        return r

    def unique_name(self, base: str) -> str:
        taken = {r.key for r in self.rois}
        if slug(base) not in taken:
            return base
        i = 2
        while slug(f"{base} {i}") in taken:
            i += 1
        return f"{base} {i}"

    def add_roi(self, name: str, rect: Sequence[float], decoder: str = "seven_segment", params: Optional[Dict[str, Any]] = None,
                **settings: Any) -> Roi:
        """Add a region (the decoder's settings in ``params`` are checked, ``settings`` are the region's own: ``unit=``, ``scale=``,
        ``polarity=`` ...). A name that is already used raises ``ConfigError``."""
        if any(r.key == slug(name) for r in self.rois):
            raise ConfigError(f"there is already a region called {name!r}")
        roi = Roi(name=str(name), rect=[float(v) for v in rect], decoder=decoder, params=dict(params or {}), **settings)
        if not roi.color:
            roi.color = ROI_COLORS[len(self.rois) % len(ROI_COLORS)]
        roi.check()
        roi.params = decoder_class(decoder).resolve_params(roi.params)
        self.rois.append(roi)
        return roi

    def remove_roi(self, name_or_id: str) -> None:
        self.rois.remove(self.roi(name_or_id))

    # ---- geometry
    def quad_px(self, frame_w: int, frame_h: int) -> List[Tuple[float, float]]:
        """The corners of the plane in camera pixels (the whole frame when no quad is set)."""
        if self.quad is None:
            return [(0.0, 0.0), (float(frame_w), 0.0), (float(frame_w), float(frame_h)), (0.0, float(frame_h))]
        return [(float(x) * frame_w, float(y) * frame_h) for x, y in self.quad]

    def plane_size(self, frame_w: int, frame_h: int) -> Tuple[int, int]:
        """The size of the plane in pixels: the setting, else the quad's own size in camera pixels, limited to ``plane_max_px``."""
        if self.plane is not None:
            return int(self.plane[0]), int(self.plane[1])
        w, h = geometry.quad_size(self.quad_px(frame_w, frame_h))
        k = min(1.0, self.plane_max_px / max(w, h, 1.0))
        return max(8, int(round(w * k))), max(8, int(round(h * k)))

    def homography(self, frame_w: int, frame_h: int):
        pw, ph = self.plane_size(frame_w, frame_h)
        return geometry.plane_to_frame(self.quad_px(frame_w, frame_h), pw, ph)

    def roi_plane_rect(self, roi: Roi, plane_w: int, plane_h: int) -> Tuple[float, float, float, float]:
        x, y, w, h = roi.rect
        return x * plane_w, y * plane_h, w * plane_w, h * plane_h

    def patch_size(self, roi: Roi, plane_w: int, plane_h: int) -> Tuple[int, int]:
        """Pixels of the region's patch: its size in the plane, the long side limited to ``patch_max_px``."""
        _x, _y, w, h = self.roi_plane_rect(roi, plane_w, plane_h)
        k = min(1.0, self.patch_max_px / max(w, h, 1.0))
        return max(4, int(round(w * k))), max(4, int(round(h * k)))

    # ---- checks and files
    def validate(self) -> "ProbeConfig":
        """Raise ``ConfigError`` for the first problem: a bad quad, a clash of names, a region or decoder setting that is not allowed."""
        if self.version != SCHEMA_VERSION:
            raise ConfigError(f"this profile is version {self.version}; this program reads version {SCHEMA_VERSION}")
        if self.quad is not None:
            if len(self.quad) != 4 or any(len(p) != 2 for p in self.quad):
                raise ConfigError("quad must be four [x, y] corners (top-left, top-right, bottom-right, bottom-left) in 0..1 of the frame")
            if not geometry.quad_is_valid([(float(x), float(y)) for x, y in self.quad]):
                raise ConfigError("the four corners must form a convex quadrilateral in the order top-left, top-right, bottom-right, bottom-left")
        if self.plane is not None and (len(self.plane) != 2 or min(self.plane) < 8 or max(self.plane) > 8192):
            raise ConfigError("plane must be [width, height] in pixels, 8 to 8192")
        if not 0.2 <= float(self.process_hz) <= 120.0:
            raise ConfigError("process_hz must be between 0.2 and 120")
        seen = set()
        for r in self.rois:
            r.check()
            if r.key in seen:
                raise ConfigError(f"two regions are called {r.key!r}")
            seen.add(r.key)
        return self

    def to_dict(self) -> Dict[str, Any]:
        d = {"luxprobe": self.version, "quad": copy.deepcopy(self.quad), "plane": copy.deepcopy(self.plane), "plane_max_px": self.plane_max_px,
             "patch_max_px": self.patch_max_px, "process_hz": self.process_hz, "rois": [r.to_dict() for r in self.rois]}
        return d

    @classmethod
    def from_dict(cls, d: Optional[Dict[str, Any]]) -> "ProbeConfig":
        d = dict(d or {})
        version = d.pop("luxprobe", d.pop("version", SCHEMA_VERSION))
        rois = [Roi.from_dict(r) for r in d.pop("rois", [])]
        names = {f.name for f in dataclasses.fields(cls)} - {"rois", "version"}
        bad = sorted(set(d) - names)
        if bad:
            raise ConfigError(f"unknown profile setting(s) {', '.join(bad)}; the settings are {', '.join(sorted(names))}")
        cfg = cls(rois=rois, version=int(version), **copy.deepcopy(d))
        return cfg.validate()

    def copy(self) -> "ProbeConfig":
        return ProbeConfig.from_dict(self.to_dict())

    def save(self, path) -> Path:
        p = Path(path)
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(json.dumps(self.to_dict(), indent=1), encoding="utf-8")
        return p

    @classmethod
    def load(cls, path) -> "ProbeConfig":
        try:
            data = json.loads(Path(path).read_text(encoding="utf-8"))
        except (OSError, ValueError) as exc:
            raise ConfigError(f"cannot read the profile {path}: {exc}") from None
        if not isinstance(data, dict):
            raise ConfigError(f"{path} is not a LuxProbe profile")
        return cls.from_dict(data)


def new_decoder(roi: Roi):
    """The decoder instance of a region."""
    return create_decoder(roi.decoder, roi.params)
