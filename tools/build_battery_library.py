"""Build the built-in battery library entries from their datasheets.

    python tools/build_battery_library.py "<path to CP502440 data sheet.pdf>"

Each entry is made by the same code the in-app importer uses (``app.battery.ai_import``): the datasheet is read, its vector graphs
are digitised from the PDF's own coordinates, and an *interpretation* says what is what. The interpretation below was written by
reading the datasheet's text and its rendered charts (it is what the LLM step returns in the application) and every claim in it is
verified by ``apply_interpretation`` - quotes must be found in the datasheet, the grid labelling must fit the geometry. The result is
written to ``app/battery/library/`` together with a report of the checks, so the numbers can be audited against the PDF.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from app.battery import ai_import  # noqa: E402
from app.battery.checks import check_model  # noqa: E402

LIB = os.path.join(ROOT, "app", "battery", "library")

# --- HCB CP502440 (Li-MnO2, 3.0 V, 1200 mAh), HCB-MKT.PM-S V2.0 2018 02 -----------------------------------------------------------
CP502440 = {
    "battery": {"name": "HCB CP502440", "manufacturer": "HCB Battery Co., Ltd", "part_number": "CP502440",
                "chemistry": "Li-MnO2 primary (non-rechargeable)", "rechargeable": False},
    "parameters": [
        {"key": "capacity_mah", "value": 1200, "unit": "mAh", "page": 1, "quote": "1200mAh"},
        {"key": "capacity_ref_ma", "value": 1, "unit": "mA", "page": 1,
         "quote": "battery discharged at continuous current 1mA until voltage reaches cut-off voltage 2.0V"},
        {"key": "capacity_ref_temp_c", "value": 25, "unit": "°C", "page": 1, "quote": "(At +25°C,battery discharged at continuous current 1mA"},
        {"key": "cutoff_v", "value": 2.0, "unit": "V", "page": 1,
         "quote": "battery discharged at continuous current 1mA until voltage reaches cut-off voltage 2.0V"},
        {"key": "v_nominal", "value": 3.0, "unit": "V", "page": 1, "quote": "3.0V [Li-MnO2]"},
        {"key": "v_ocv_fresh", "value": 3.10, "unit": "V", "page": 1, "quote": "Open circuit voltage (at 23±2°C) ≥3.10V"},
        {"key": "t_min_c", "value": -40, "unit": "°C", "page": 1, "quote": "Operating temperature range -40°C~+70°C"},
        {"key": "t_max_c", "value": 70, "unit": "°C", "page": 1, "quote": "Operating temperature range -40°C~+70°C"},
        {"key": "max_continuous_ma", "value": 300, "unit": "mA", "page": 1, "quote": "300mA"},
        {"key": "max_pulse_ma", "value": 500, "unit": "mA", "page": 1, "quote": "Maximum pulse discharge current 500mA"},
        {"key": "pulse_on_s", "value": 3, "unit": "s", "page": 1, "quote": "with max pulse for 3 seconds after 27 seconds break"},
        {"key": "pulse_off_s", "value": 27, "unit": "s", "page": 1, "quote": "with max pulse for 3 seconds after 27 seconds break"},
        {"key": "self_discharge_pct_year", "value": 2, "unit": "%/year", "page": 1,
         "quote": "less than 2% per year of storage at +20°C", "note": "an upper bound (\"less than\")"},
    ],
    "charts": [
        {"chart": "p2c1", "use": "discharge_vs_capacity", "x_quantity": "capacity_mah",
         "x_values": {"x0": 0, "x1": 240, "x2": 480, "x3": 720, "x4": 960, "x5": 1200},
         "y_values": {"y0": 1.5, "y1": 2.0, "y2": 2.5, "y3": 3.0, "y4": 3.5},
         "series": [{"color": "#48ff00", "label": "1mA", "current_ma": 1, "temp_c": 23},
                    {"color": "#3481ff", "label": "10mA", "current_ma": 10, "temp_c": 23},
                    {"color": "#ff5c9c", "label": "300mA", "current_ma": 300, "temp_c": 23}],
         "note": "Figure 1: typical discharge profiles at 23±2 °C"},
        {"chart": "p2c2", "use": "voltage_vs_temperature",
         "x_values": {"x0": -60, "x1": -40, "x2": -20, "x3": 0, "x4": 20, "x5": 40, "x6": 60, "x7": 80, "x8": 100},
         "y_values": {"y0": 2.0, "y1": 2.2, "y2": 2.4, "y3": 2.6, "y4": 2.8, "y5": 3.0, "y6": 3.2, "y7": 3.4},
         "series": [{"color": "#48ff00", "label": "1mA", "current_ma": 1},
                    {"color": "#3481ff", "label": "10mA", "current_ma": 10},
                    {"color": "#ff5c9c", "label": "300mA", "current_ma": 300}],
         "note": "Figure 2: discharge profiles with different current (at the discharge stable phase) against temperature"},
        {"chart": "p2c3", "use": "ignore", "note": "Figure 3: storage characteristics (not simulated)"},
    ],
    "notes": ["Curves are digitised from the datasheet's vector graphs (figure 1 at 23±2 °C, figure 2 against temperature); "
              "the datasheet gives no capacity-against-temperature table, so capacity at other temperatures is derived from the "
              "voltage curves. Internal resistance is not stated: the voltage drop under load comes from the curves."],
}

ENTRIES = {"hcb-cp502440": CP502440}


def build(pdf: str, key: str) -> None:
    ctx = ai_import.build_context(pdf)
    model, issues = ai_import.apply_interpretation(ctx, ENTRIES[key], existing_ids=())
    model.id = key
    model.approved = True
    model.builtin = True
    model.source_file = os.path.basename(pdf)
    issues += check_model(model)
    os.makedirs(LIB, exist_ok=True)
    with open(os.path.join(LIB, key + ".json"), "w", encoding="utf-8") as fh:
        fh.write(model.to_json())
    print(f"{key}: {len(model.params)} parameters, {len(model.discharge_curves)} discharge curves, "
          f"{len(model.voltage_vs_temp)} temperature curves")
    for i in issues:
        print(f"  [{i.level}] {i.where}: {i.text}")
    if any(i.level == "error" for i in issues):
        sys.exit(1)


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    build(sys.argv[1], "hcb-cp502440")
