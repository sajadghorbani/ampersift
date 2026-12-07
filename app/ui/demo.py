"""The demo set of simulated sources - two PPK2 and two UART, connected: ``--simulate``, *Add demo set* in the Sources menu and the headless runner."""
from __future__ import annotations

from ..devices.specs import KIND_PPK2, KIND_UART, SimParams, SourceSpec

PALETTE = ["#4aa3ff", "#ff8a3d", "#5ad17a", "#e06cff"]


def add_demo_sources(ctx) -> None:
    mgr = ctx.manager
    for kind, label, shift in ((KIND_PPK2, "PPK", 0), (KIND_UART, "UART", 1)):
        for i in range(2):
            s = SourceSpec.new(kind, f"Sim {label} {chr(65 + i)}", PALETTE[(i + shift) % 4], True)
            s.sim = SimParams(seed=i + 1, sleep_ua=3.2 * (1 + 8 * i), period_s=1.0 + 0.4 * i, active_ma=6.5 + 2 * i, phase_s=0.4).to_dict()
            mgr.add(s)
    ctx.sources_changed.emit()
    mgr.connect_all()
    ctx.save_settings()
