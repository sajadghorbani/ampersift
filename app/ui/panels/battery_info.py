"""Battery Info: what is known about the selected battery, in one panel whose mode is chosen from its options menu.

Model (electrical characteristics, temperature range, cut-off, the estimated simulation dynamics), Datasheet (where the model came
from and every value taken from it) and Parameters (every parameter with its provenance). Every value carries a coloured dot - datasheet,
from graph, estimated, manual - and its tooltip says exactly where it came from.
"""
from __future__ import annotations

from typing import Dict, Optional

from PyQt6 import QtCore, QtWidgets

from ...battery import summary
from ...battery.model import KIND_DATASHEET, PARAM_SPECS, BatteryModel
from .. import theme
from ..battery_ctl import controller
from ..context import AppContext
from .base import Panel
from .battery_common import CONFIDENCE_COLORS, KIND_COLORS, CollapsibleSection, KeyValue, kind_text

Qt = QtCore.Qt


class BatteryInfoPanel(Panel):
    panel_type = "battery_info"
    default_title = "Battery Info"
    has_header = False
    VIEWS = (("model", "Model"), ("datasheet", "Datasheet"), ("parameters", "Parameters"))

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.ctl = controller(ctx)
        self.view = "model"
        body = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(body)
        lay.setContentsMargins(14, 0, 14, 10)
        lay.setSpacing(2)
        self.page = body
        self._root.addWidget(self.scroll_body(body), 1)
        self.ctl.changed.connect(self._fill)
        self.set_view("model")

    # ------------------------------------------------------------------ the view is a choice of the options menu
    def set_view(self, key: str) -> None:
        if key not in dict(self.VIEWS):
            key = "model"
        self.view = key
        if self.title.startswith(self.default_title):
            self.set_title(f"{self.default_title} · {dict(self.VIEWS)[key]}")
        self._fill()

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        sub = menu.addMenu("Show")
        for key, label in self.VIEWS:
            act = sub.addAction(label)
            act.setCheckable(True)
            act.setChecked(key == self.view)
            act.triggered.connect(lambda _=False, k=key: self.set_view(k))

    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg["view"] = self.view
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        if cfg.get("view"):
            self.set_view(cfg["view"])

    # ------------------------------------------------------------------ actions
    def open_import(self) -> None:
        from .battery_import_dialog import open_import
        open_import(self, self.ctx)

    def open_library(self) -> None:
        from .battery_runtime import open_library
        open_library(self, self.ctx)

    # ------------------------------------------------------------------ filling
    def _fill(self) -> None:
        lay = self.page.layout()
        while lay.count():
            it = lay.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        m = self.ctl.model()
        if m is None:
            lay.addWidget(QtWidgets.QLabel("No battery model selected."))
            lay.addStretch(1)
            return
        {"model": self._model_view, "datasheet": self._sheet_view, "parameters": self._params_view}[self.view](m)

    def _model_view(self, m: BatteryModel) -> None:
        lay = self.page.layout()

        def fmt(key: str, unit: str, digits: str = "g") -> str:
            v = m.params.get(key)
            return "—" if v is None else f"{format(v.value, digits)} {unit}".strip()

        def kind(key: str) -> str:
            v = m.params.get(key)
            return v.kind if v is not None else ""

        sec = CollapsibleSection("Electrical Characteristics")
        kv = KeyValue()
        kv.add("Nominal voltage", fmt("v_nominal", "V"), kind("v_nominal"))
        cap = m.params.get("capacity_mah")
        kv.add("Capacity (typ.)", fmt("capacity_mah", "mAh"), kind("capacity_mah"),
               f"at {m.get('capacity_ref_ma', 0):g} mA and {m.get('capacity_ref_temp_c', 23):g} °C" if cap else "")
        r = summary.resistance_ohm(m)
        kv.add("Internal resistance (typ.)", "—" if r is None else (f"≈ {r[0] * 1e3:.0f} mΩ" if r[0] < 1 else f"≈ {r[0]:.2f} Ω"),
               "" if r is None else r[1], "" if r is None else r[2])
        mc = m.params.get("max_continuous_ma")
        kv.add("Max. discharge current", "—" if mc is None else f"{mc.value:g} mA ({summary.c_rate_text(m, mc.value)})", kind("max_continuous_ma"))
        mp = m.params.get("max_pulse_ma")
        if mp is not None:
            on, off = m.get("pulse_on_s", 0) or 0, m.get("pulse_off_s", 0) or 0
            kv.add("Max. pulse current", f"{mp.value:g} mA", mp.kind, f"for {on:g} s every {on + off:g} s" if on else "")
        sec.body_lay.addWidget(kv)
        lay.addWidget(sec)

        sec = CollapsibleSection("Temperature Range")
        kv = KeyValue()
        lo, hi = m.params.get("t_min_c"), m.params.get("t_max_c")
        kv.add("Operating", "—" if lo is None or hi is None else f"{lo.value:g} – {hi.value:g} °C", lo.kind if lo else "")
        dlo, dhi = m.temp_range_c()
        if m.discharge_curves or m.voltage_vs_temp:
            kv.add("Measured data", f"{dlo:.0f} – {dhi:.0f} °C", "graph", "The temperatures the datasheet's graphs cover")
        sec.body_lay.addWidget(kv)
        lay.addWidget(sec)

        sec = CollapsibleSection("Cutoff Voltage")
        kv = KeyValue()
        kv.add("Min. discharge voltage", fmt("cutoff_v", "V"), kind("cutoff_v"))
        dm = float(self.ctl.cfg["dut_min_v"])
        if dm > 0:
            kv.add("DUT minimum voltage", f"{dm:g} V", "manual", "The battery counts as empty here (Advanced setup)")
        sec.body_lay.addWidget(kv)
        lay.addWidget(sec)

        est = [(spec, v) for spec in PARAM_SPECS for v in [m.effective_params().get(spec.key)]
               if spec.key in ("r_inst_fraction", "tau_relax_s", "rate_window_s") and v is not None]
        sec = CollapsibleSection("Simulation Dynamics", expanded=False, count="estimated")
        kv = KeyValue()
        for spec, v in est:
            kv.add(spec.label, f"{v.value:g} {spec.unit}".strip(), v.kind, f"{v.source}" + (f" - {v.note}" if v.note else ""))
        sec.body_lay.addWidget(kv)
        lay.addWidget(sec)
        lay.addWidget(self._dot_legend())
        lay.addStretch(1)

    @staticmethod
    def _dot_legend() -> QtWidgets.QLabel:
        """What the coloured dots mean (the tooltip of each value says it too)."""
        l = QtWidgets.QLabel("   ".join(f'<span style="color:{KIND_COLORS[k]};">●</span> {kind_text(k)}' for k in ("datasheet", "graph", "estimated", "manual")))
        l.setTextFormat(Qt.TextFormat.RichText)
        l.setStyleSheet(f"color:{theme.TEXT_DIM}; font-size:8pt; padding-top:4px;")
        l.setToolTip("Where each number comes from")
        return l

    def _sheet_view(self, m: BatteryModel) -> None:
        lay = self.page.layout()
        kv = KeyValue()
        f = kv.add("Datasheet", m.source_file or "—", tip=(f"SHA-256 {m.source_sha256}" if m.source_sha256 else ""))
        f.setWordWrap(True)
        kv.add("Interpretation", "AI-assisted, checked" if m.ai_assisted else "By hand" if m.source_file else "—",
               tip="An LLM said what each value and curve is; the curve numbers were measured from the PDF and every claim was checked" if m.ai_assisted else "")
        ok = m.approved or m.builtin
        kv.add("Approved", "Yes" if ok else "No (draft)", color=theme.GREEN if ok else theme.ORANGE)
        kv.add("Source", summary.origin_text(m) + ("" if ok else "  (draft)"))
        kv.add("Data type", summary.data_type(m), tip="The kinds of the numbers the model is made of")
        label, sigma = summary.confidence(m)
        c = kv.add("Confidence", "", tip="Relative uncertainty of the runtime estimate at the model's reference load, from the kinds of numbers it rests on"
                   + ("".join("\n• " + w for w in m.warnings()) if m.warnings() else ""))
        c.setTextFormat(Qt.TextFormat.RichText)
        c.setText(f'<span style="color:{CONFIDENCE_COLORS.get(label, theme.TEXT)};">●</span>&nbsp;{label.capitalize()}&nbsp;'
                  f'<span style="font-weight:400; color:{theme.TEXT_DIM};">(± {sigma * 100:.0f} %)</span>')
        kv.add("Created", (m.created or "—").split(" ")[0])
        lay.addWidget(kv)
        items = [(s.label, m.params[s.key]) for s in PARAM_SPECS if s.key in m.params and m.params[s.key].kind == KIND_DATASHEET]
        if items:
            sec = CollapsibleSection("Values from the datasheet", expanded=True, count=str(len(items)))
            kv = KeyValue()
            for label, v in items:
                page = v.source.split(":")[0].strip().replace("page ", "p.") if v.source.startswith("page") else "datasheet"
                row = kv.add(label, f"{v.value:g} {v.unit}".strip() + f"   ·   {page}", tip=v.source + (f" - {v.note}" if v.note else ""))
                row.setTextFormat(Qt.TextFormat.PlainText)
            sec.body_lay.addWidget(kv)
            lay.addWidget(sec)
        curves = len(m.discharge_curves) + len(m.voltage_vs_temp)
        if curves:
            sec = CollapsibleSection("Curves from the graphs", expanded=False, count=str(curves))
            kv = KeyValue()
            for c in m.discharge_curves:
                kv.add(f"Discharge {c.current_ma:g} mA at {c.temp_c:g} °C", f"{len(c.capacity_mah)} points", c.kind, c.source)
            for c in m.voltage_vs_temp:
                kv.add(f"Voltage vs temperature, {c.current_ma:g} mA", f"{len(c.temp_c)} points", c.kind, c.source)
            sec.body_lay.addWidget(kv)
            lay.addWidget(sec)
        b = QtWidgets.QPushButton("Import another datasheet…")
        b.clicked.connect(self.open_import)
        lay.addWidget(b)
        lay.addStretch(1)

    def _params_view(self, m: BatteryModel) -> None:
        lay = self.page.layout()
        kv = KeyValue()
        eff = m.effective_params()
        for spec in PARAM_SPECS:
            v = eff.get(spec.key)
            if v is not None:
                kv.add(spec.label, f"{v.value:g} {spec.unit}".strip(), v.kind, f"{v.source}" + (f" — {v.note}" if v.note else ""))
        lay.addWidget(kv)
        b = QtWidgets.QPushButton("Edit model…")
        b.clicked.connect(self.open_library)
        lay.addWidget(b)
        lay.addStretch(1)
