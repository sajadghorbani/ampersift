"""Everything that can be swept: what a ``Sweep`` can be connected to.

A *target* is one adjustable quantity of one source: the voltage of a PPK2 (source mode), an Otii Arc or a power supply, a supply's
current limit, the attenuation of one channel of an RC4DAT / RC8DAT (or of all channels), the setpoint temperature of a climate
chamber. Each has a ``Profile`` (unit, range, resolution, how a ramp is cut into steps, whether it reads back), knows how to apply a
value through the ``SourceManager`` and what to say about itself. Qt-free; ``manager`` is a ``SourceManager``, ``ctx`` anything with
``manager`` and ``stream`` (the application context).
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import List, Optional, Tuple

from .otii import OTII_MAX_V, OTII_MIN_V
from .specs import KIND_ATT, KIND_CHAMBER, KIND_OTII, KIND_PPK2, KIND_PSU, PSU_MODELS, SourceSpec, att_model
from .sweep import PPK2_PROFILE, Profile, Program, fmt_duration, format_text

SWEEPABLE_KINDS = (KIND_PPK2, KIND_OTII, KIND_PSU, KIND_ATT, KIND_CHAMBER)
GROUPS = {KIND_PPK2: "Power", KIND_OTII: "Power", KIND_PSU: "Power", KIND_ATT: "RF attenuator", KIND_CHAMBER: "Climate chamber"}


def psu_label(spec: SourceSpec) -> str:
    """The model of a supply as range messages name it ("OWON SPE6053")."""
    return PSU_MODELS.get(spec.psu().model, PSU_MODELS["spe6053"])["label"]


@dataclass
class SweepTarget:
    source_id: str
    param: str                    # "voltage" | "current" | "att:<n>" | "att:all" | "temperature"
    source_name: str
    kind: str
    profile: Profile
    label: str                    # "Voltage", "Current limit", "CH2 attenuation", "All channels", "Temperature"
    note: str = ""                # why it cannot be swept now ("" = it can)
    channel: Optional[int] = None  # an attenuator channel (None: all channels)

    @property
    def key(self) -> str:
        return f"{self.source_id}|{self.param}"

    @property
    def title(self) -> str:
        return f"{self.source_name} · {self.label}"

    @property
    def group(self) -> str:
        return GROUPS.get(self.kind, "Other")

    @property
    def short(self) -> str:
        """What the card's title shows after "Sweep"."""
        return self.source_name if self.param in ("voltage", "temperature") else f"{self.source_name} {self.label}"

    # ---------------------------------------------------------------------------------------------------- doing it
    def apply(self, mgr, value: int, mark: bool = True) -> None:
        """Set the device to ``value`` (thousandths of the unit); raises ``VoltageControlError`` with the reason when refused."""
        sid, p = self.source_id, self.param
        if p == "voltage":
            mgr.set_source_voltage(sid, value, mark=mark)
        elif p == "current":
            mgr.set_current_limit(sid, value / 1000.0, mark=mark)
        elif p == "temperature":
            mgr.set_chamber_setpoint(sid, value / 1000.0, mark=mark)
        else:
            mgr.set_attenuation(sid, self.channel, value / 1000.0, mark=mark)

    def finish(self, mgr, program: Program, action: str, mark: bool = True) -> None:
        """What the end action does when a run has finished ("keep" does nothing)."""
        if action == "initial":
            self.apply(mgr, program.first_value, mark)
        elif action == "off":
            if self.kind == KIND_CHAMBER:
                mgr.set_chamber(self.source_id, run=False)
            elif self.kind in (KIND_PPK2, KIND_OTII, KIND_PSU):
                mgr.set_dut_power(self.source_id, False)

    def state(self, mgr) -> dict:
        return mgr.instrument_state(self.source_id) if self.kind != KIND_PPK2 else {}

    def actual(self, mgr) -> Optional[float]:
        """What the device reports for itself (thousandths of the unit), None when it does not or cannot say."""
        st = self.state(mgr)
        if self.param == "temperature":
            v = st.get("actual", math.nan)
            return v * 1000.0 if v == v else None
        if self.channel is not None:
            vals = st.get("att") or []
            if 0 < self.channel <= len(vals) and vals[self.channel - 1] == vals[self.channel - 1]:
                return float(vals[self.channel - 1]) * 1000.0
        return None

    def has_actual(self) -> bool:
        return self.param == "temperature" or self.channel is not None

    def read(self, ctx) -> Tuple[Optional[int], Optional[bool]]:
        """(the value the device has now in thousandths of the unit or None, whether its output is on or None if it has no output)."""
        mgr, sid, p = ctx.manager, self.source_id, self.param
        spec = mgr.specs.get(sid)
        if spec is None:
            return None, None
        if self.kind == KIND_PPK2:
            st = ctx.stream(("live", sid))
            if st is not None and st.voltage_mv is not None and st.voltage_basis == "set":
                return int(round(st.voltage_mv)), None
            return (int(spec.ppk2().source_mv), None) if spec.ppk2().mode == "source" else (None, None)
        st = mgr.instrument_state(sid)
        if self.kind == KIND_PSU:
            v = st.get("vset" if p == "voltage" else "iset", math.nan)
            return (None if v != v else int(round(v * 1000)), bool(st.get("output")))
        if self.kind == KIND_OTII:
            v = st.get("voltage", math.nan)
            return (None if v != v else int(round(v * 1000)), bool(st.get("output")))
        if self.kind == KIND_CHAMBER:
            v = st.get("setpoint", math.nan)
            return (None if v != v else int(round(v * 1000)), None)
        vals = [x for x in (st.get("att") or []) if x == x]
        if self.channel is not None:
            vals = [st["att"][self.channel - 1]] if 0 < self.channel <= len(st.get("att") or []) else []
        if not vals or any(abs(x - vals[0]) > 1e-9 for x in vals):
            return None, None
        return int(round(vals[0] * 1000)), None

    def confirm_text(self, mgr, program: Program) -> str:
        """The question asked before the first run on this device in this session."""
        p = self.profile
        sp = mgr.specs[self.source_id]
        top = p.fmt(max(s.value for s in program.segments), decimals=p.decimals)
        total = fmt_duration(program.total_s)
        text = format_text(program, p)
        st = mgr.instrument_state(self.source_id) if self.kind != KIND_PPK2 else {}
        off_note = ""
        if self.kind == KIND_PSU:
            if self.param == "voltage":
                amps = st.get("iset", math.nan)
                limit = f" (current limit {amps:.3f} A)" if amps == amps else ""
                body = (f"Run this program on {sp.name} ({p.device}, 0-{p.hi / 1000:g} V)?\n\n{text}\n\n"
                        f"The supply will output up to {top}{limit} onto whatever is connected to its terminals for {total}.")
            else:
                body = (f"Run this program on {sp.name} ({p.device})?\n\n{text}\n\nThe supply's current limit will go up to {top} "
                        f"for {total}: a load can then draw that much.")
            if not st.get("output"):
                off_note = (f"\n\nThe supply output is currently OFF: the program changes the {p.noun} setpoint only. Switch the output on in its "
                            "Device Control card.")
        elif self.kind == KIND_OTII:
            body = (f"Run this program on {sp.name}?\n\n{text}\n\nThe Arc will output up to {top} onto whatever is connected to its "
                    f"output for {total}.")
            if not st.get("output"):
                off_note = ("\n\nThe Arc output is currently OFF: the program changes the voltage setpoint only. Switch the output on in "
                            "its Device Control card.")
        elif self.kind == KIND_ATT:
            what = f"channel {self.channel}" if self.channel is not None else "every channel"
            body = (f"Run this program on {sp.name} ({what})?\n\n{text}\n\nThe attenuation of {what} will change between "
                    f"{p.fmt(min(s.value for s in program.segments), decimals=p.decimals)} and {top} for {total}: the signal level at the device under "
                    f"test changes with it.")
        elif self.kind == KIND_CHAMBER:
            body = (f"Run this program on {sp.name}?\n\n{text}\n\nThe chamber setpoint will be taken up to {top} for at least {total}. "
                    "The chamber is not started or stopped by the program (except by the end action \"Stop the chamber\").")
        else:
            body = (f"Run this program on {sp.name}?\n\n{text}\n\nThe PPK2 will drive up to {top} onto whatever is connected to its "
                    f"output pins for {total}.")
        return body + off_note


# -------------------------------------------------------------------------------------------------------- the list
def _targets_of(mgr, spec: SourceSpec) -> List[SweepTarget]:
    sid, name, kind = spec.id, spec.name, spec.kind
    if kind == KIND_PPK2:
        note = "" if spec.ppk2().mode == "source" else "in Ampere Meter mode (it cannot drive a voltage)"
        return [SweepTarget(sid, "voltage", name, kind, PPK2_PROFILE, "Voltage", note)]
    if kind == KIND_OTII:
        prof = replace(PPK2_PROFILE, device="Otii Arc", lo=int(round(OTII_MIN_V * 1000)), hi=int(round(OTII_MAX_V * 1000)),
                       off_label="Switch the output off")
        return [SweepTarget(sid, "voltage", name, kind, prof, "Voltage")]
    if kind == KIND_PSU:
        max_v, max_a = spec.psu().limits()
        off = "Switch the output off" if spec.psu().output_switch() else ""
        hi_v = int(round(max_v * 1000))
        volt = replace(PPK2_PROFILE, device=psu_label(spec), lo=0, hi=hi_v, drag_snap=50 if hi_v <= 10000 else 100, off_label=off)
        cur = Profile("current", "A", "Current limit", "current limit", psu_label(spec), 0, int(round(max_a * 1000)), 3, 1, 0.2, "smooth",
                      10, 0.25, drag_snap=50, off_label=off)
        return [SweepTarget(sid, "voltage", name, kind, volt, "Voltage"), SweepTarget(sid, "current", name, kind, cur, "Current limit")]
    if kind == KIND_ATT:
        st = mgr.instrument_state(sid)
        m = att_model(spec.att().model)
        n = int(st.get("channels") or m.channels)
        max_db = float(st.get("max_db") or m.max_db)
        step = float(st.get("step_db") or m.step_db)
        label = str(st.get("model") or m.label)
        q = max(1, int(round(step * 1000)))
        prof = Profile("attenuation", "dB", "Attenuation", "attenuation", label, 0, int(round(max_db * 1000)), 2, q, 0.25, "smooth", q,
                       0.25, drag_snap=max(q, 500), off_label="")
        out = [SweepTarget(sid, f"att:{c}", name, kind, prof, f"CH{c} attenuation", channel=c) for c in range(1, n + 1)]
        out.append(SweepTarget(sid, "att:all", name, kind, prof, "All channels attenuation", channel=None))
        return out
    if kind == KIND_CHAMBER:
        lo, hi = spec.chamber().limits()
        prof = Profile("temperature", "°C", "Temperature", "temperature", spec.chamber().label, int(round(lo * 1000)), int(round(hi * 1000)),
                       1, 100, 5.0, "coarse", 100, 0.1, 500, 10.0, settle=True, drag_snap=500, off_label="Stop the chamber")
        return [SweepTarget(sid, "temperature", name, kind, prof, "Temperature")]
    return []


def list_targets(mgr) -> List[SweepTarget]:
    """Everything sweepable among the configured sources, in the order of the source list."""
    out: List[SweepTarget] = []
    for spec in list(mgr.specs.values()):
        if spec.kind in SWEEPABLE_KINDS:
            out.extend(_targets_of(mgr, spec))
    return out


def find_target(mgr, key: Optional[str]) -> Optional[SweepTarget]:
    """The target for a key (``"<source id>|<param>"``). A bare source id (from the days of "Voltage Control" and its saved layouts)
    means that source's first target."""
    if not key:
        return None
    sid, _, param = str(key).partition("|")
    spec = mgr.specs.get(sid)
    if spec is None or spec.kind not in SWEEPABLE_KINDS:
        return None
    targets = _targets_of(mgr, spec)
    for t in targets:
        if t.param == (param or targets[0].param):
            return t
    return None


def primary_target(mgr, source_id: Optional[str]) -> Optional[SweepTarget]:
    return find_target(mgr, source_id) if source_id else None
