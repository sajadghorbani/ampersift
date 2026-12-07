"""Programmable supply voltage for the PPK2 in source mode: the voltage-only face of the sweep engine (``sweep.py``).

Kept for programs, scripts and tests written for the days of "Voltage Control": ``Segment.mv`` is ``Segment.value``, ``VoltageRunner``
is a ``SweepRunner`` with the PPK2's voltage profile and ``parse_text`` / ``format_text`` default to volts.
"""
from __future__ import annotations

from dataclasses import replace
from typing import Callable, Optional

from .sweep import (END_ACTIONS, MAX_MV, MIN_MV, MIN_STEP_S, PPK2_PROFILE, RAMP_MIN_INTERVAL_S, RAMP_STEP_MV, Program, ProgramError, Segment, SweepRunner,
                    fmt_duration, format_text, parse_duration, parse_text, parse_voltage)

__all__ = ["END_ACTIONS", "MAX_MV", "MIN_MV", "MIN_STEP_S", "PPK2_PROFILE", "RAMP_MIN_INTERVAL_S", "RAMP_STEP_MV", "Program", "ProgramError", "Segment", "SweepRunner",
           "VoltageRunner", "fmt_duration", "format_text", "parse_duration", "parse_text", "parse_voltage"]


class VoltageRunner(SweepRunner):
    """Applies a voltage program on schedule in its own thread: ``set_voltage(mv)`` may raise (the run then stops with ``error``)."""

    def __init__(self, set_voltage: Callable[[int], None], on_finish: Optional[Callable[[str], None]] = None,
                 time_scale: float = 1.0) -> None:
        super().__init__(set_voltage, on_finish=on_finish, time_scale=time_scale)

    def start(self, program: Program, start_segment: int = 0, lo_mv: int = MIN_MV, hi_mv: int = MAX_MV, device: str = "PPK2") -> None:
        super().start(program, start_segment, replace(PPK2_PROFILE, lo=lo_mv, hi=hi_mv, device=device))
