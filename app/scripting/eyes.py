"""Eye diagrams: the frames of an oscilloscope channel folded on the unit interval (the time of one bit) - the same analysis as the *Eye
Diagram* card (``ui/panels/eye.py``), for a script.

``ampersift.eye(frames, channel, bit_rate)`` (or ``scope.eye(n)``, which captures the frames first) returns an ``Eye``: the density a scope
draws in colour (``density()`` over ``x_axis()`` unit intervals and ``y_axis()`` volts) and its ``metrics()`` - eye height, eye width, jitter,
signal-to-noise ratio, the bit rate found. The clock is recovered from the edges of every frame, so the bit rate may be left out (it is found)
or be a few percent off. ``ampersift.workspace.eye(...)`` puts the live card in a tab.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any, Dict, Iterable, Optional, Tuple

import numpy as np

from ..analysis import eye as _eye
from ..analysis import eye_mask as _mask
from .paths import writing
from .runtime import ScriptError, check_stop, current_host


class Eye:
    """The eye of some frames of one channel. ``metrics()`` are its measurements, ``density()`` the colour image, ``add(frame)`` folds another
    frame in, ``clear()`` starts again; ``bit_rate`` / ``unit_interval`` are what the edges gave."""

    def __init__(self, acc: "_eye.EyeAccumulator", channel: str, bit_rate: Optional[float]) -> None:
        self._acc, self.channel, self._given = acc, channel, bit_rate

    def __repr__(self) -> str:
        return f"<Eye {self.channel} {self._acc.frames} frames {self._acc.bit_rate:.6g} bit/s>"

    # ---- what it holds
    @property
    def frames(self) -> int:
        """The frames folded in."""
        return self._acc.frames

    @property
    def skipped(self) -> int:
        """The frames that could not make an eye (no edges, a bit rate that does not fit ...); ``last_error`` says why for the last."""
        return self._acc.skipped

    @property
    def last_error(self) -> str:
        return self._acc.last_error

    @property
    def unit_interval(self) -> float:
        """The unit interval in seconds (the time of one bit), as the edges gave it."""
        return self._acc.unit_interval

    @property
    def bit_rate(self) -> float:
        """Bits per second, as the edges gave it (1 / ``unit_interval``); for a clock (``metrics()["clock"]``) its frequency in hertz."""
        return self._acc.bit_rate

    @property
    def span(self) -> int:
        """How many unit intervals the eye is drawn over (2 or 3: the display starts in the middle of an eye - half an eye, a whole eye, half an eye)."""
        return self._acc.span

    def metrics(self) -> Dict[str, float]:
        """The eye's measurements: ``clock`` (1 when a square wave was folded on its whole period because ``bit_rate`` is its own frequency, else 0), ``bit_rate``, ``ui_s``, ``low_v`` / ``high_v`` / ``amplitude_v`` (the rails), ``eye_height_v`` (statistical:
        (mean1 - 3 sigma1) - (mean0 + 3 sigma0) in the middle of the eye), ``eye_width_ui`` / ``eye_width_s`` (1 UI minus six sigma of the edge
        timing; for a clock 0.5 UI minus that, as its unit interval is its period), ``jitter_rms_ui`` / ``jitter_pp_ui`` / ``jitter_rms_s`` / ``jitter_pp_s`` (the edges against the recovered clock), ``snr``,
        ``crossing_pct`` (where the crossings are between the rails: 50 for a symmetric eye), ``lock`` (how well the edges agree with the clock,
        0 .. 1) and ``frames``."""
        return self._acc.metrics()

    def density(self, gamma: Optional[float] = None) -> np.ndarray:
        """The folded waveform as a 2-D array: row *i* is the voltage ``y_axis()[i]`` (lowest first), column *j* the phase ``x_axis()[j]`` in
        unit intervals; the values are the counts (frames weigh the same). With ``gamma`` they are scaled to 0 .. 1 (the count over the largest, to
        the power ``gamma``; 0.5 shows the faint tails as the card does)."""
        return self._acc.counts.copy() if gamma is None else self._acc.image(float(gamma))

    def x_axis(self) -> np.ndarray:
        """The centres of the columns of ``density()`` in unit intervals (0 .. ``span``). With a ``span`` of 2 or 3 the display starts in the middle of an eye, as a scope's
        does - half an eye, a whole eye (two with 3), half an eye - so the crossings are at 0.5, 1.5 ...; with 1 they are at 0 and 1."""
        return self._acc.x_centres()

    def y_axis(self) -> np.ndarray:
        """The centres of the rows of ``density()`` in volts."""
        return self._acc.y_centres()

    def mask_test(self, mask="hexagon", allowed: float = 0.0, scale: float = 1.0, **shape) -> Dict[str, Any]:
        """The eye mask test: does the eye keep out of a region it must not enter? ``mask`` is a preset - ``"hexagon"``, ``"diamond"`` or
        ``"rectangle"`` (``shape`` its parameters: ``x1``, ``x2``, ``width``, ``height`` in unit intervals / of the amplitude, ``top`` and
        ``bottom`` the levels beyond which the eye must not go, None to drop a limit) - or your own polygons: a list of ``[(u, level), ...]``
        (``u`` 0 .. 1 across the bit with 0.5 the middle of the eye, ``level`` 0 at the low rail and 1 at the high rail) or a dict with
        ``polygons`` / ``top`` / ``bottom``. ``scale`` grows or shrinks the polygons about the middle of the eye; ``allowed`` is the share of
        the samples that may be inside the mask and still pass (0: none). Returns ``mask`` (name), ``passed``, ``hit_ratio`` (the share of the
        samples inside the mask), ``hit_bins``, ``margin_pct`` (how much the polygons could grow before the eye hits them; negative: how much they
        must shrink; -100 when the top / bottom limits are hit) and ``samples``. ``ScriptError`` for a mask that cannot work or an empty eye."""
        try:
            return _mask.evaluate(self._acc, _mask.make(mask, scale, **shape), float(allowed)).to_dict()
        except ValueError as exc:                                                            # (the eye's own EyeError too)
            raise ScriptError(str(exc)) from None

    # ---- going on
    def add(self, frame) -> bool:
        """Fold one more frame (a ``ScopeFrame``) in; False (and ``last_error`` says why) when it cannot make an eye."""
        if getattr(frame, "roll", False) or getattr(frame, "peak", False):
            self._acc.skipped += 1
            self._acc.last_error = "roll chunks and peak-detect frames have no waveform to fold"
            return False
        if self.channel not in frame.channels:
            raise ScriptError(f"the frame has no channel {self.channel!r} (it has {', '.join(frame.channels)})")
        return self._acc.try_add(frame.channels[self.channel], frame.sample_rate, frame.trigger_index, self._given)

    def clear(self) -> None:
        """Forget what was folded."""
        self._acc.clear()

    def to_csv(self, path) -> Path:
        """The density as a CSV file: the first row holds the phases (unit intervals), the first column the volts; returns the full path
        written (path rules as for exports)."""
        with writing(path) as out:
            table = np.vstack([np.concatenate([[np.nan], self.x_axis()]), np.hstack([self.y_axis()[:, None], self._acc.counts])])
            np.savetxt(out, table, delimiter=",", fmt="%.9g")
        return out


def eye(frames: Iterable, channel: str = "CH1", bit_rate: Optional[float] = None, ui: int = 2, x_bins: int = 240, y_bins: int = 180,
        voltage_range: Optional[Tuple[float, float]] = None, persistence: int = 0) -> Eye:
    """The eye of oscilloscope ``frames`` (a list from ``scope.capture(n)``, or one frame) on ``channel``. ``bit_rate`` (bits per second) is
    found from the edges when None or 0 - the clock is recovered from every frame, so a rate a few percent off still works; ``ui`` is how many
    unit intervals to draw (1, 2 or 3); ``x_bins`` x ``y_bins`` the size of the density; ``voltage_range`` ``(low, high)`` fixes the voltage axis
    (default: from the first frame); ``persistence`` > 0 keeps about that many frames (older ones fade), 0 keeps all. Raises ``ScriptError`` when
    no frame could make an eye - the reason of the last is in the message."""
    current_host()
    if ui not in (1, 2, 3):
        raise ScriptError("ui is 1, 2 or 3 unit intervals")
    if not (20 <= int(x_bins) <= 2000 and 20 <= int(y_bins) <= 2000):
        raise ScriptError("x_bins and y_bins are between 20 and 2000")
    if bit_rate is not None and float(bit_rate) < 0:
        raise ScriptError("the bit rate is a number of bits per second (or None to find it)")
    persistence = int(persistence)
    decay = 1.0 if persistence <= 0 else (0.0 if persistence == 1 else 1.0 - 1.0 / persistence)
    acc = _eye.EyeAccumulator(span=int(ui), x_bins=int(x_bins), y_bins=int(y_bins), y_range=voltage_range, decay=decay)
    result = Eye(acc, str(channel), float(bit_rate) if bit_rate else None)
    if hasattr(frames, "channels"):                                                       # (one frame)
        frames = [frames]
    n = 0
    for f in frames:
        check_stop()
        n += 1
        result.add(f)
    if acc.frames == 0:
        raise ScriptError(f"no eye: {acc.last_error or 'there are no frames'}" if n else "no eye: there are no frames")
    return result
