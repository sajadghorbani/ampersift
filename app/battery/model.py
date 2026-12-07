"""Battery model: what a datasheet says about a cell, with the origin of every number.

A model is *data*, not code: scalar parameters, a family of discharge curves (voltage against delivered capacity at a given
current and temperature) and the stable-phase voltage against temperature. Every number carries a ``kind`` so that the user -
and the runtime estimate - can tell what is solid and what is a guess:

``datasheet``   printed in the manufacturer's text or table
``graph``       measured off a graph of the datasheet (digitised; accurate to the line width, not better)
``estimated``   derived or assumed by the software, because the datasheet does not say
``manual``      typed in by the user

Qt-free: the simulator, the importer and the tests use it without a display.
"""
from __future__ import annotations

import copy
import hashlib
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Dict, Iterable, List, Optional, Tuple

KIND_DATASHEET = "datasheet"
KIND_GRAPH = "graph"
KIND_ESTIMATED = "estimated"
KIND_MANUAL = "manual"
KINDS = (KIND_DATASHEET, KIND_GRAPH, KIND_ESTIMATED, KIND_MANUAL)
KIND_LABELS = {KIND_DATASHEET: "Datasheet", KIND_GRAPH: "From graph", KIND_ESTIMATED: "Estimated", KIND_MANUAL: "Manual"}
#: How much a number of each kind is trusted when the runtime estimate states its uncertainty (relative, one sigma).
KIND_UNCERTAINTY = {KIND_DATASHEET: 0.02, KIND_MANUAL: 0.05, KIND_GRAPH: 0.05, KIND_ESTIMATED: 0.15}

SCHEMA = 1


@dataclass
class Value:
    """One scalar with its unit and where it came from."""
    value: float
    unit: str = ""
    kind: str = KIND_MANUAL
    source: str = ""                 # e.g. "page 1: 'Nominal capacity 1200mAh'" or "figure 1, 1 mA curve"
    note: str = ""

    def to_dict(self) -> dict:
        d = {"value": float(self.value), "unit": self.unit, "kind": self.kind, "source": self.source}
        if self.note:
            d["note"] = self.note
        return d

    @staticmethod
    def from_dict(d: dict) -> "Value":
        kind = d.get("kind", KIND_MANUAL)
        return Value(float(d["value"]), str(d.get("unit", "")), kind if kind in KINDS else KIND_MANUAL, str(d.get("source", "")),
                     str(d.get("note", "")))


@dataclass
class ParamSpec:
    key: str
    label: str
    unit: str
    lo: float
    hi: float
    required: bool = False
    help: str = ""


#: The scalar parameters a model can carry, in the order the UI lists them.
PARAM_SPECS: Tuple[ParamSpec, ...] = (
    ParamSpec("capacity_mah", "Nominal capacity", "mAh", 0.01, 1e6, True, "Capacity to the cut-off voltage at the reference current and temperature"),
    ParamSpec("capacity_ref_ma", "Reference discharge current", "mA", 1e-6, 1e5, False, "The current the nominal capacity is quoted at"),
    ParamSpec("capacity_ref_temp_c", "Reference temperature", "°C", -60, 100, False, "The temperature the nominal capacity is quoted at"),
    ParamSpec("v_nominal", "Nominal voltage", "V", 0.5, 60, True),
    ParamSpec("v_ocv_fresh", "Open-circuit voltage (fresh)", "V", 0.5, 60, False, "Minimum no-load voltage of a fresh cell"),
    ParamSpec("cutoff_v", "Cut-off voltage", "V", 0.1, 60, True, "Below this the cell is considered empty"),
    ParamSpec("t_min_c", "Lowest operating temperature", "°C", -80, 100, False),
    ParamSpec("t_max_c", "Highest operating temperature", "°C", -80, 200, False),
    ParamSpec("max_continuous_ma", "Maximum continuous current", "mA", 1e-3, 1e6, False),
    ParamSpec("max_pulse_ma", "Maximum pulse current", "mA", 1e-3, 1e6, False),
    ParamSpec("pulse_on_s", "Pulse length", "s", 1e-3, 1e5, False, "Duration of the rated maximum pulse"),
    ParamSpec("pulse_off_s", "Pulse pause", "s", 0, 1e6, False, "Pause between rated maximum pulses"),
    ParamSpec("self_discharge_pct_year", "Self-discharge", "%/year", 0, 100, False, "Not simulated; shown for reference"),
    ParamSpec("r_internal_ohm", "Internal resistance (datasheet)", "Ω", 1e-4, 1e5, False,
              "Optional: overrides the resistance implied by the discharge curves"),
    ParamSpec("r_inst_fraction", "Instant share of the voltage drop", "", 0.0, 1.0, False,
              "How much of the load-induced drop appears at once (the rest builds up with the relaxation time)"),
    ParamSpec("tau_relax_s", "Relaxation time", "s", 0.01, 1e5, False, "Time constant of the slow part of the voltage drop"),
    ParamSpec("rate_window_s", "Rate-capacity averaging time", "s", 1.0, 1e5, False,
              "Averaging time of the current that decides how much capacity the cell delivers"),
)
PARAM_BY_KEY = {p.key: p for p in PARAM_SPECS}

#: What the software assumes when a datasheet is silent (always ``estimated``).
DEFAULT_ESTIMATES = {
    "capacity_ref_temp_c": (23.0, "Assumed: most datasheets quote capacity at room temperature"),
    "r_inst_fraction": (0.4, "Assumed split between the instant and the slowly building voltage drop"),
    "tau_relax_s": (8.0, "Assumed relaxation time of a primary lithium cell"),
    "rate_window_s": (60.0, "Assumed averaging time of the rate-capacity effect"),
}


@dataclass
class DischargeCurve:
    """Terminal voltage against delivered capacity for a constant current at one temperature."""
    current_ma: float
    temp_c: float
    capacity_mah: List[float]
    voltage_v: List[float]
    kind: str = KIND_GRAPH
    source: str = ""

    def end_capacity(self) -> float:
        return float(self.capacity_mah[-1]) if self.capacity_mah else 0.0

    def to_dict(self) -> dict:
        return {"current_ma": float(self.current_ma), "temp_c": float(self.temp_c), "kind": self.kind, "source": self.source,
                "capacity_mah": [round(float(x), 3) for x in self.capacity_mah],
                "voltage_v": [round(float(x), 4) for x in self.voltage_v]}

    @staticmethod
    def from_dict(d: dict) -> "DischargeCurve":
        kind = d.get("kind", KIND_GRAPH)
        return DischargeCurve(float(d["current_ma"]), float(d.get("temp_c", 23.0)), [float(x) for x in d["capacity_mah"]],
                              [float(x) for x in d["voltage_v"]], kind if kind in KINDS else KIND_GRAPH, str(d.get("source", "")))


@dataclass
class TempCurve:
    """Stable-phase terminal voltage against temperature for one discharge current."""
    current_ma: float
    temp_c: List[float]
    voltage_v: List[float]
    kind: str = KIND_GRAPH
    source: str = ""

    def to_dict(self) -> dict:
        return {"current_ma": float(self.current_ma), "kind": self.kind, "source": self.source,
                "temp_c": [round(float(x), 2) for x in self.temp_c], "voltage_v": [round(float(x), 4) for x in self.voltage_v]}

    @staticmethod
    def from_dict(d: dict) -> "TempCurve":
        kind = d.get("kind", KIND_GRAPH)
        return TempCurve(float(d["current_ma"]), [float(x) for x in d["temp_c"]], [float(x) for x in d["voltage_v"]],
                         kind if kind in KINDS else KIND_GRAPH, str(d.get("source", "")))


@dataclass
class CapacityPoint:
    """Available capacity at a temperature, as a fraction of the nominal capacity."""
    temp_c: float
    factor: float
    kind: str = KIND_ESTIMATED
    source: str = ""


@dataclass
class BatteryModel:
    id: str
    name: str
    manufacturer: str = ""
    part_number: str = ""
    chemistry: str = ""
    rechargeable: bool = False
    params: Dict[str, Value] = field(default_factory=dict)
    discharge_curves: List[DischargeCurve] = field(default_factory=list)
    voltage_vs_temp: List[TempCurve] = field(default_factory=list)
    capacity_vs_temp: List[CapacityPoint] = field(default_factory=list)
    source_file: str = ""
    source_sha256: str = ""
    created: str = ""
    builtin: bool = False
    approved: bool = False                      # the user reviewed and accepted an imported model
    ai_assisted: bool = False                   # an LLM interpreted the datasheet (its claims were checked by the importer)
    notes: List[str] = field(default_factory=list)

    # ------------------------------------------------------------------ access
    def get(self, key: str, default: Optional[float] = None) -> Optional[float]:
        v = self.params.get(key)
        if v is not None:
            return float(v.value)
        if key in DEFAULT_ESTIMATES:
            return DEFAULT_ESTIMATES[key][0]
        return default

    def kind_of(self, key: str) -> str:
        v = self.params.get(key)
        if v is not None:
            return v.kind
        return KIND_ESTIMATED if key in DEFAULT_ESTIMATES else ""

    def set(self, key: str, value: float, unit: str = "", kind: str = KIND_MANUAL, source: str = "", note: str = "") -> None:
        spec = PARAM_BY_KEY.get(key)
        self.params[key] = Value(float(value), unit or (spec.unit if spec else ""), kind, source, note)

    def effective_params(self) -> Dict[str, Value]:
        """All parameters including the defaults the software assumes where the model has none (listed as ``estimated``)."""
        out = dict(self.params)
        for key, (val, why) in DEFAULT_ESTIMATES.items():
            if key not in out:
                out[key] = Value(val, PARAM_BY_KEY[key].unit, KIND_ESTIMATED, "software default", why)
        return out

    def kind_counts(self) -> Dict[str, int]:
        """How many numbers of each kind the model holds (curves count one per curve)."""
        n = {k: 0 for k in KINDS}
        for v in self.effective_params().values():
            n[v.kind] += 1
        for c in self.discharge_curves:
            n[c.kind] += 1
        for c in self.voltage_vs_temp:
            n[c.kind] += 1
        for c in self.capacity_vs_temp:
            n[c.kind] += 1
        return n

    def temps(self) -> List[float]:
        return sorted({c.temp_c for c in self.discharge_curves})

    def currents_ma(self, temp_c: Optional[float] = None) -> List[float]:
        return sorted({c.current_ma for c in self.discharge_curves if temp_c is None or abs(c.temp_c - temp_c) < 0.5})

    def current_range_ma(self) -> Tuple[float, float]:
        cur = self.currents_ma()
        return (cur[0], cur[-1]) if cur else (0.0, 0.0)

    def temp_range_c(self) -> Tuple[float, float]:
        """The temperatures the data covers (curve temperatures and the voltage-against-temperature graph)."""
        ts = [c.temp_c for c in self.discharge_curves]
        for tc in self.voltage_vs_temp:
            ts.extend(tc.temp_c)
        if not ts:
            return (0.0, 0.0)
        return (min(ts), max(ts))

    def uncertainty_sources(self) -> Dict[str, float]:
        """Relative capacity uncertainty (one sigma) by cause, from the kinds of the numbers the estimate rests on."""
        out: Dict[str, float] = {}
        cap = self.params.get("capacity_mah")
        out["capacity"] = KIND_UNCERTAINTY[cap.kind] if cap else KIND_UNCERTAINTY[KIND_ESTIMATED]
        if self.discharge_curves:
            out["curves"] = max(KIND_UNCERTAINTY[c.kind] for c in self.discharge_curves)
        else:
            out["curves"] = 0.30                     # no curves at all: the model is a straight line from nominal values
        return out

    # ------------------------------------------------------------------ checks
    def problems(self) -> List[str]:
        """Things that make the model unusable (a model with problems is not offered to the simulator)."""
        out: List[str] = []
        for spec in PARAM_SPECS:
            v = self.params.get(spec.key)
            if v is None:
                if spec.required:
                    out.append(f"{spec.label} is missing.")
                continue
            if not math.isfinite(v.value) or not spec.lo <= v.value <= spec.hi:
                out.append(f"{spec.label}: {v.value:g} {spec.unit} is outside {spec.lo:g} to {spec.hi:g}.")
        cutoff, vnom = self.get("cutoff_v"), self.get("v_nominal")
        if cutoff is not None and vnom is not None and cutoff >= vnom:
            out.append("The cut-off voltage must be below the nominal voltage.")
        t0, t1 = self.get("t_min_c"), self.get("t_max_c")
        if t0 is not None and t1 is not None and t0 >= t1:
            out.append("The lowest operating temperature must be below the highest.")
        for c in self.discharge_curves:
            tag = f"Discharge curve {c.current_ma:g} mA / {c.temp_c:g} °C"
            if len(c.capacity_mah) != len(c.voltage_v) or len(c.capacity_mah) < 4:
                out.append(f"{tag}: needs at least 4 points with equal numbers of capacity and voltage values.")
                continue
            if c.current_ma <= 0:
                out.append(f"{tag}: the current must be positive.")
            if any(b < a for a, b in zip(c.capacity_mah, c.capacity_mah[1:])):
                out.append(f"{tag}: capacity must not decrease.")
            if not all(math.isfinite(x) for x in list(c.capacity_mah) + list(c.voltage_v)):
                out.append(f"{tag}: contains a value that is not a number.")
            if c.capacity_mah and c.capacity_mah[0] < -1e-6:
                out.append(f"{tag}: capacity cannot be negative.")
        seen = set()
        for c in self.discharge_curves:
            k = (round(c.current_ma, 6), round(c.temp_c, 3))
            if k in seen:
                out.append(f"Two discharge curves share {c.current_ma:g} mA / {c.temp_c:g} °C.")
            seen.add(k)
        for tc in self.voltage_vs_temp:
            if len(tc.temp_c) != len(tc.voltage_v) or len(tc.temp_c) < 2:
                out.append(f"Voltage against temperature at {tc.current_ma:g} mA needs at least 2 points.")
        return out

    def warnings(self) -> List[str]:
        """Things the simulator can work around but the user should know about."""
        out: List[str] = []
        if not self.discharge_curves:
            out.append("No discharge curves: the voltage follows a straight line from the nominal voltage to the cut-off voltage.")
        else:
            if len(self.currents_ma()) < 2:
                out.append("Only one discharge current is known: the voltage drop under load is estimated from the resistance setting.")
            if len(self.temps()) < 2 and not self.voltage_vs_temp and not self.capacity_vs_temp:
                out.append("No temperature data: temperature changes the capacity only through a generic estimate.")
        if not self.capacity_vs_temp and (self.voltage_vs_temp or len(self.temps()) > 1):
            out.append("Capacity at other temperatures is derived from the voltage curves, not given by the datasheet.")
        cap = self.params.get("capacity_mah")
        if self.discharge_curves and cap is not None:
            ref = self.get("capacity_ref_ma", None)
            ends = [c for c in self.discharge_curves if ref is not None and abs(c.current_ma - ref) / ref < 0.05]
            if ends:
                e = max(c.end_capacity() for c in ends)
                if cap.value > 0 and abs(e - cap.value) / cap.value > 0.1:
                    out.append(f"The longest curve at the reference current ends at {e:g} mAh but the nominal capacity is {cap.value:g} mAh.")
        return out

    # ------------------------------------------------------------------ persistence
    def to_dict(self) -> dict:
        return {"schema": SCHEMA, "id": self.id, "name": self.name, "manufacturer": self.manufacturer, "part_number": self.part_number,
                "chemistry": self.chemistry, "rechargeable": bool(self.rechargeable),
                "params": {k: v.to_dict() for k, v in self.params.items()},
                "discharge_curves": [c.to_dict() for c in self.discharge_curves],
                "voltage_vs_temp": [c.to_dict() for c in self.voltage_vs_temp],
                "capacity_vs_temp": [{"temp_c": c.temp_c, "factor": c.factor, "kind": c.kind, "source": c.source}
                                     for c in self.capacity_vs_temp],
                "source_file": self.source_file, "source_sha256": self.source_sha256, "created": self.created,
                "approved": bool(self.approved), "ai_assisted": bool(self.ai_assisted), "notes": list(self.notes)}

    @staticmethod
    def from_dict(d: dict) -> "BatteryModel":
        if int(d.get("schema", SCHEMA)) > SCHEMA:
            raise ValueError("The battery model was written by a newer version of the application.")
        m = BatteryModel(id=str(d["id"]), name=str(d.get("name") or d["id"]), manufacturer=str(d.get("manufacturer", "")),
                         part_number=str(d.get("part_number", "")), chemistry=str(d.get("chemistry", "")),
                         rechargeable=bool(d.get("rechargeable", False)))
        for k, v in (d.get("params") or {}).items():
            if k in PARAM_BY_KEY:
                m.params[k] = Value.from_dict(v)
        m.discharge_curves = [DischargeCurve.from_dict(c) for c in d.get("discharge_curves", [])]
        m.voltage_vs_temp = [TempCurve.from_dict(c) for c in d.get("voltage_vs_temp", [])]
        m.capacity_vs_temp = [CapacityPoint(float(c["temp_c"]), float(c["factor"]),
                                            c.get("kind", KIND_ESTIMATED) if c.get("kind") in KINDS else KIND_ESTIMATED,
                                            str(c.get("source", ""))) for c in d.get("capacity_vs_temp", [])]
        m.source_file = str(d.get("source_file", ""))
        m.source_sha256 = str(d.get("source_sha256", ""))
        m.created = str(d.get("created", ""))
        m.approved = bool(d.get("approved", False))
        m.ai_assisted = bool(d.get("ai_assisted", False))
        m.notes = [str(n) for n in d.get("notes", [])]
        return m

    def copy(self, new_id: Optional[str] = None, new_name: Optional[str] = None) -> "BatteryModel":
        m = copy.deepcopy(self)
        m.builtin = False
        if new_id:
            m.id = new_id
        if new_name:
            m.name = new_name
        return m

    def to_json(self) -> str:
        return json.dumps(self.to_dict(), indent=1, ensure_ascii=False)

    @staticmethod
    def from_json(text: str) -> "BatteryModel":
        return BatteryModel.from_dict(json.loads(text))


def make_id(name: str, existing: Iterable[str] = ()) -> str:
    """A file-name safe id from a name that is not in ``existing``."""
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-") or "battery"
    taken = set(existing)
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def now_stamp() -> str:
    return time.strftime("%Y-%m-%d %H:%M:%S")


def sha256_of(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()
