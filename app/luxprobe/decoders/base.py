"""The plugin contract of LuxProbe: a *decoder* turns the picture of one region of interest into a value.

A decoder is a subclass of ``Decoder`` that is registered with ``@register_decoder``. It declares

* ``kind`` / ``label`` - its registry key (``"seven_segment"``) and its name in the menus;
* ``params`` - a typed schema (``Param``) of its settings: the panel builds its form from it and the scripting calls and the profile
  files are checked against it, so a new decoder needs no interface code;
* ``outputs`` - what it publishes (``Output``): the primary value (key ``""``, the property named after the region) and any extras
  (``"color"``, ``"angle"`` ...). A numeric, bool or enumerated output also becomes a channel;
* ``decode(patch)`` - the work: a ``Patch`` (the warped, accumulated, thresholded pixels of the region) in, a ``Reading`` out.

Optionally ``teach`` learns from what is on the camera now (the levels of an LED, the end stops of a dial, the glyphs of a font) and
returns parameter updates, and ``debug_shapes`` gives the sample points / needle that Define mode draws over the region.
A decoder must be stateless between calls except for what it keeps in its own attributes for speed; the pipeline makes one instance per
region and rebuilds it when the parameters change.
"""
from __future__ import annotations

import copy
import dataclasses
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, ClassVar, Dict, List, Optional, Sequence, Tuple, Type

import numpy as np

NUMBER, TEXT, BOOL, ENUM = "number", "text", "bool", "enum"           # the types of an output
POLARITIES = ("auto", "bright", "dark")


class ParamError(ValueError):
    """A parameter that does not exist or is out of range; the message names the decoder, the parameter and what is allowed."""


class TeachError(ValueError):
    """Teaching could not be done (nothing to learn from, the text does not match what was found ...)."""


@dataclass(frozen=True)
class Param:
    """One setting of a decoder. ``type`` is ``int``, ``float``, ``bool``, ``choice`` (``choices``), ``text``, ``point`` (``[x, y]``
    in 0..1 of the region), ``list`` (numbers), ``path`` (a file name; ``choices`` are the patterns the Browse button offers, e.g. ``"*.onnx"``) or
    ``json`` (opaque data the decoder keeps, e.g. taught glyphs; not shown in the form)."""
    name: str
    type: str
    default: Any
    label: str = ""
    help: str = ""
    min: Optional[float] = None
    max: Optional[float] = None
    choices: Tuple[str, ...] = ()
    unit: str = ""
    advanced: bool = False

    def coerce(self, value: Any, owner: str = "") -> Any:
        who = f"{owner}.{self.name}" if owner else self.name
        t = self.type
        try:
            if t == "int":
                v: Any = int(round(float(value)))
            elif t == "float":
                v = float(value)
            elif t == "bool":
                if isinstance(value, str):
                    v = value.strip().lower() in ("1", "true", "yes", "on")
                else:
                    v = bool(value)
            elif t == "choice":
                v = str(value)
                if v not in self.choices:
                    raise ParamError(f"{who} must be one of {', '.join(self.choices)} (not {v!r})")
            elif t in ("text", "path"):
                v = str(value)
            elif t == "point":
                x, y = value
                v = [float(x), float(y)]
            elif t == "list":
                v = [float(x) for x in value]
            elif t == "json":
                v = value
            else:
                raise ParamError(f"{who} has the unknown type {t!r}")
        except ParamError:
            raise
        except (TypeError, ValueError):
            raise ParamError(f"{who} must be a {t} (not {value!r})") from None
        if t in ("int", "float"):
            if self.min is not None and v < self.min:
                raise ParamError(f"{who} must be at least {self.min:g} (not {v:g})")
            if self.max is not None and v > self.max:
                raise ParamError(f"{who} must be at most {self.max:g} (not {v:g})")
        return v

    def to_dict(self) -> Dict[str, Any]:
        d = dataclasses.asdict(self)
        d["choices"] = list(self.choices)
        return d


@dataclass(frozen=True)
class Output:
    """One value a decoder publishes. ``key`` "" is the primary value (the property is named after the region), another key gives the
    property ``<region>.<key>``. ``type``: number, text, bool or enum (``choices``)."""
    key: str
    type: str
    unit: str = ""
    choices: Tuple[str, ...] = ()
    label: str = ""

    @property
    def numeric(self) -> bool:
        """Whether this output becomes a channel (a number, a bool as 0 / 1, an enumeration as its index)."""
        return self.type in (NUMBER, BOOL, ENUM)


@dataclass
class Shape:
    """A bit of debug geometry in the pixels of the region's patch: ``kind`` is ``line`` (x0, y0, x1, y1), ``rect`` (x, y, w, h),
    ``circle`` (cx, cy, r) or ``point`` (x, y)."""
    kind: str
    coords: Tuple[float, ...]
    color: str = "#ffd23f"
    label: str = ""


@dataclass
class History:
    """The recent past of one region: ``t`` (seconds), the brightness ``level`` (mean grey) and the mean colour of its centre, oldest first."""
    t: np.ndarray
    level: np.ndarray
    rgb: np.ndarray                                       # (n, 3) mean colour of the centre of the region

    @staticmethod
    def empty() -> "History":
        return History(np.zeros(0), np.zeros(0), np.zeros((0, 3)))


@dataclass
class Patch:
    """What a decoder sees of one region for one frame (all arrays have the same height and width, the patch's own pixels).

    ``rgb`` is the newest frame, ``mean_rgb`` the colour averaged over the accumulation window; ``gray`` the accumulated grey image
    (max-hold for lit segments, min-hold for dark ink) with glare filled in; ``signal`` the same flattened so that the foreground is
    positive and the background about 0 (grey levels); ``active`` the thresholded foreground. ``polarity`` is "bright" or "dark"."""
    rgb: np.ndarray
    mean_rgb: np.ndarray
    gray: np.ndarray
    signal: np.ndarray
    active: np.ndarray
    polarity: str = "bright"
    contrast: float = 0.0
    threshold: float = 0.0
    glare: float = 0.0
    glare_mask: Optional[np.ndarray] = None
    history: History = field(default_factory=History.empty)
    t_ns: int = 0
    seq: int = 0
    roi: Any = None

    @property
    def shape(self) -> Tuple[int, int]:
        return self.gray.shape[:2]

    @staticmethod
    def from_gray(gray: np.ndarray, polarity: str = "bright", min_contrast: float = 16.0) -> "Patch":
        """A patch made from a grey image alone (tests, scripts: ``ampersift.luxprobe.analyse``): thresholded the way the pipeline does."""
        from .. import imageops
        g = np.asarray(gray, dtype=np.float32)
        rgb = np.repeat(np.clip(g, 0, 255).astype(np.uint8)[:, :, None], 3, axis=2)
        sign = 1 if polarity != "dark" else -1
        active, info = imageops.binarise(g, polarity, "auto", min_contrast)
        return Patch(rgb=rgb, mean_rgb=rgb, gray=g, signal=imageops.flatten_background(g, sign), active=active, polarity=polarity,
                     contrast=info["contrast"], threshold=info["threshold"])


@dataclass
class Reading:
    """What a decoder made of one patch: ``values`` per output key (``""`` the primary value), ``text`` the display text of the primary
    value, ``confidence`` 0..1, ``valid`` whether the reading can be used (with ``message`` saying why not), ``extra`` free diagnostics."""
    values: Dict[str, Any] = field(default_factory=dict)
    text: str = ""
    confidence: float = 0.0
    valid: bool = False
    message: str = ""
    extra: Dict[str, Any] = field(default_factory=dict)

    @staticmethod
    def invalid(message: str, **values) -> "Reading":
        return Reading(values=dict(values), text="", confidence=0.0, valid=False, message=message)

    def to_dict(self) -> Dict[str, Any]:
        return {"values": dict(self.values), "text": self.text, "confidence": round(float(self.confidence), 4), "valid": self.valid,
                "message": self.message, "extra": dict(self.extra)}


class Decoder(ABC):
    """Base class of a decoder plugin; see the module docstring."""

    kind: ClassVar[str] = ""
    label: ClassVar[str] = ""
    description: ClassVar[str] = ""
    params: ClassVar[Tuple[Param, ...]] = ()
    outputs: ClassVar[Tuple[Output, ...]] = (Output("", NUMBER),)
    polarity_hint: ClassVar[str] = "auto"                  # what the region's polarity is when the region says "auto" and nothing is learnt
    needs_history: ClassVar[bool] = False                  # wants Patch.history (a blinking LED)
    teaches: ClassVar[bool] = False                        # has a working ``teach``
    teach_actions: ClassVar[Tuple[Dict[str, Any], ...]] = ()  # what the panel offers for teaching: ``{"label", "hint", "inputs": (Param, ...)}`` (the hint plus the inputs go to ``teach``)
    fills_glare: ClassVar[bool] = True                     # saturated reflections on dark-ink displays are filled in with the background (not for lamps)
    default_accumulate: ClassVar[str] = "auto"             # what a region's ``accumulate = auto`` means: auto = hold the brightest frames of lit displays, none for dark ink;
                                                           # moving things (needles, hands, wheels, a lamp) say "none" so they are not smeared

    def __init__(self, **params: Any) -> None:
        self.params: Dict[str, Any] = self.resolve_params(params)

    # ---- parameters
    @classmethod
    def schema(cls) -> List[Param]:
        return list(cls.params)

    @classmethod
    def resolve_params(cls, given: Optional[Dict[str, Any]]) -> Dict[str, Any]:
        """The settings with the defaults filled in, every value checked; a name that is not a parameter of this decoder raises ``ParamError``."""
        given = dict(given or {})
        known = {p.name: p for p in cls.params}
        bad = sorted(set(given) - set(known))
        if bad:
            raise ParamError(f"{cls.kind} has no setting {', '.join(bad)}; its settings are {', '.join(sorted(known)) or 'none'}")
        out = {}
        for name, p in known.items():
            out[name] = p.coerce(given[name], cls.kind) if name in given else copy.deepcopy(p.default)
        return cls.check_params(out)

    @classmethod
    def check_params(cls, params: Dict[str, Any]) -> Dict[str, Any]:
        """Cross-checks of the parameters (override); raise ``ParamError`` or return the (possibly corrected) dict."""
        return params

    @classmethod
    def availability(cls) -> Tuple[bool, str]:
        """``(usable, why not)``: a decoder that needs an optional package says here when it is missing."""
        return True, ""

    @classmethod
    def info(cls) -> Dict[str, Any]:
        return {"kind": cls.kind, "label": cls.label, "description": cls.description, "params": [p.to_dict() for p in cls.params],
                "outputs": [dataclasses.asdict(o) for o in cls.outputs], "teaches": cls.teaches, "available": cls.availability()[0],
                "teach_actions": [{"label": a["label"], "hint": dict(a.get("hint", {})), "inputs": [p.to_dict() for p in a.get("inputs", ())]} for a in cls.teach_actions]}

    # ---- the work
    @abstractmethod
    def decode(self, patch: Patch) -> Reading:
        """Read the value from the patch. Never raise for a bad picture: return ``Reading.invalid(why)``."""

    def history_level(self, rgb: np.ndarray, gray: np.ndarray) -> float:
        """The number kept in ``Patch.history.level`` for every frame (decoders with ``needs_history``): the mean brightness 0..1 by default."""
        return float(gray.mean()) / 255.0

    def teach(self, patches: Sequence[Patch], **hint: Any) -> Dict[str, Any]:
        """Learn from the current picture(s); returns the parameter updates to store (``hint`` says what the user is showing it)."""
        raise TeachError(f"{self.label or self.kind} has nothing to teach")

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        """Geometry in the pixels of the patch that shows how it was read (Define mode draws it); nothing by default."""
        return []


# ------------------------------------------------------------------------------------------------------------------- registry
_REGISTRY: Dict[str, Type[Decoder]] = {}


def register_decoder(cls: Type[Decoder]) -> Type[Decoder]:
    """Class decorator: make the decoder available under ``cls.kind``. A second registration of a kind replaces the first (a plugin may
    improve a built-in decoder)."""
    if not cls.kind or not cls.kind.replace("_", "").isalnum():
        raise ValueError(f"a decoder needs a kind of letters, digits and underscores, not {cls.kind!r}")
    names = [p.name for p in cls.params]
    if len(names) != len(set(names)):
        raise ValueError(f"decoder {cls.kind} declares a parameter twice")
    keys = [o.key for o in cls.outputs]
    if "" not in keys or len(keys) != len(set(keys)):
        raise ValueError(f"decoder {cls.kind} must declare the primary output (key '') once and every other key once")
    _REGISTRY[cls.kind] = cls
    return cls


def decoder_kinds() -> List[str]:
    return list(_REGISTRY)


def decoder_class(kind: str) -> Type[Decoder]:
    try:
        return _REGISTRY[kind]
    except KeyError:
        raise ParamError(f"there is no decoder {kind!r}; the decoders are {', '.join(_REGISTRY)}") from None


def create_decoder(kind: str, params: Optional[Dict[str, Any]] = None, **more: Any) -> Decoder:
    """A decoder instance of ``kind`` with the given settings (as a dict, or as keywords; defaults filled in, checked)."""
    return decoder_class(kind)(**{**(params or {}), **more})


def decoder_infos() -> List[Dict[str, Any]]:
    return [cls.info() for cls in _REGISTRY.values()]
