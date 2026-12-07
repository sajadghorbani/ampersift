"""Frame sources of LuxProbe: where the pictures come from.

A source is a ``FrameSource`` registered with ``@register_source``: ``open()``, ``read(timeout)`` (the newest frame, or None when none
arrived in time), ``close()``. The core ships the sources that need nothing outside numpy - ``array`` (frames given by the caller; scripts,
tests, recordings you decode yourself) and, in ``synthetic``, the simulated hardware panel. The sources that talk to a camera or read image
files (Qt camera, OpenCV, image folders) are in ``app/devices/luxprobe_sources.py`` and register themselves into the same registry, so that
the core never imports Qt.
"""
from __future__ import annotations

import time
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import Any, ClassVar, Dict, List, Optional, Sequence, Tuple, Type

import numpy as np

from . import imageops


@dataclass
class Frame:
    """One picture: ``image`` is ``uint8`` RGB ``(h, w, 3)``; ``t_ns`` when it was taken (monotonic clock), ``seq`` its number."""
    image: np.ndarray
    t_ns: int
    seq: int = 0


class SourceError(RuntimeError):
    """A source that cannot open or has failed; ``hint`` says what to try."""

    def __init__(self, message: str, hint: str = "") -> None:
        super().__init__(message)
        self.hint = hint


class FrameSource(ABC):
    kind: ClassVar[str] = ""
    label: ClassVar[str] = ""

    def __init__(self, **options: Any) -> None:
        self.options = options
        self.info: Dict[str, str] = {}                   # what the device shows as notes (the camera's name ...)

    @classmethod
    def enumerate(cls) -> List[Dict[str, Any]]:
        """The devices of this kind that can be used, ``[{"id": ..., "name": ...}]``, found without opening any of them."""
        return []

    @classmethod
    def availability(cls) -> Tuple[bool, str]:
        return True, ""

    @abstractmethod
    def open(self) -> None:
        """Start the source; raises ``SourceError`` with a hint when it cannot."""

    @abstractmethod
    def read(self, timeout: float = 0.5) -> Optional[Frame]:
        """The next new frame (waiting up to ``timeout`` seconds), None when none came. Raises ``SourceError`` when the source has failed."""

    def close(self) -> None:
        pass

    @property
    def size(self) -> Optional[Tuple[int, int]]:
        """``(width, height)`` of the pictures once known."""
        return None

    def controls(self) -> Dict[str, Any]:
        """The camera settings this source can change (exposure, gain ...) with their current values; none by default."""
        return {}

    def set_controls(self, **values: Any) -> Dict[str, Any]:
        raise SourceError(f"{self.label or self.kind} has no settings to change")


_SOURCES: Dict[str, Type[FrameSource]] = {}


def register_source(cls: Type[FrameSource]) -> Type[FrameSource]:
    if not cls.kind:
        raise ValueError("a frame source needs a kind")
    _SOURCES[cls.kind] = cls
    return cls


def source_kinds() -> List[str]:
    return list(_SOURCES)


def source_class(kind: str) -> Type[FrameSource]:
    try:
        return _SOURCES[kind]
    except KeyError:
        raise SourceError(f"there is no frame source {kind!r}; the sources are {', '.join(_SOURCES)}") from None


def create_source(kind: str, **options: Any) -> FrameSource:
    return source_class(kind)(**options)


def list_cameras() -> List[Dict[str, Any]]:
    """Every camera the registered sources can name (``kind``, ``id``, ``name``), found without opening any (a source whose list needs
    the camera to be opened - OpenCV - lists nothing here)."""
    out: List[Dict[str, Any]] = []
    for kind, cls in _SOURCES.items():
        for d in cls.enumerate():
            out.append({"kind": kind, **d})
    return out


@register_source
class ArraySource(FrameSource):
    """Frames given by the caller: ``ArraySource(frames=[img, ...], loop=True, fps=None)`` serves them in turn (paced to ``fps`` when set),
    ``push(img)`` adds one (a script feeding its own pictures)."""
    kind = "array"
    label = "Pictures from the script"

    def __init__(self, frames: Optional[Sequence[np.ndarray]] = None, loop: bool = True, fps: Optional[float] = None, **options: Any) -> None:
        super().__init__(**options)
        self._frames: List[np.ndarray] = [imageops.as_rgb(f) for f in (frames or [])]
        self._queue: List[np.ndarray] = []
        self.loop, self.fps = loop, fps
        self._i = 0
        self._seq = 0
        self._next = 0.0

    def push(self, image: np.ndarray) -> None:
        self._queue.append(imageops.as_rgb(image))

    def open(self) -> None:
        self._i, self._seq, self._next = 0, 0, time.monotonic()

    def read(self, timeout: float = 0.5) -> Optional[Frame]:
        if self.fps:
            wait = self._next - time.monotonic()
            if wait > timeout:
                time.sleep(timeout)
                return None
            if wait > 0:
                time.sleep(wait)
            self._next = max(self._next + 1.0 / self.fps, time.monotonic())
        if self._queue:
            img = self._queue.pop(0)
        elif self._frames and (self.loop or self._i < len(self._frames)):
            img = self._frames[self._i % len(self._frames)]
            self._i += 1
        else:
            time.sleep(min(timeout, 0.05))
            return None
        self._seq += 1
        return Frame(img, time.monotonic_ns(), self._seq)

    @property
    def size(self) -> Optional[Tuple[int, int]]:
        img = (self._frames or self._queue or [None])[0]
        return None if img is None else (img.shape[1], img.shape[0])
