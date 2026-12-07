"""Battery simulation core: model, engine, library, PDF extraction + AI import (with a synthetic datasheet) and the runner loop."""
from __future__ import annotations

import json
import os
import time

import numpy as np
import pytest
from PyQt6 import QtWidgets

from app.battery import ai_import, pdf_extract as pe
from app.battery.checks import check_model
from app.battery.engine import BatteryEngine, LoadProfile
from app.battery.library import Library
from app.battery.model import KIND_DATASHEET, KIND_ESTIMATED, KIND_GRAPH, BatteryModel, DischargeCurve
from app.battery.runner import BatterySimRunner, InstrumentLimits, LoadSample, LoadTracker


@pytest.fixture(scope="module")
def cp502440() -> BatteryModel:
    m = Library(user_path=os.path.join(os.environ.get("TEMP", "."), "no-such-battery-dir")).get("hcb-cp502440")
    assert m is not None
    return m


def simple_model(**over) -> BatteryModel:
    """A synthetic cell: 1000 mAh to 2.0 V, flat 3.0 V plateau with a knee, 1 / 10 / 100 mA curves, no temperature data."""
    m = BatteryModel(id="syn", name="Synthetic", chemistry="test")
    m.set("capacity_mah", 1000, kind=KIND_DATASHEET)
    m.set("capacity_ref_ma", 1, kind=KIND_DATASHEET)
    m.set("v_nominal", 3.0, kind=KIND_DATASHEET)
    m.set("cutoff_v", 2.0, kind=KIND_DATASHEET)
    for i_ma, q, drop in ((1.0, 1000.0, 0.02), (10.0, 900.0, 0.15), (100.0, 700.0, 0.5)):
        cap = np.linspace(0, q, 60)
        v = 3.1 - drop - 1.1 * (cap / q) ** 8
        m.discharge_curves.append(DischargeCurve(i_ma, 23.0, list(cap), list(v), KIND_GRAPH, "synthetic"))
    for k, v in over.items():
        setattr(m, k, v)
    return m


# ------------------------------------------------------------------------------------------------ model
def test_model_round_trip_and_kinds(cp502440):
    again = BatteryModel.from_json(cp502440.to_json())
    assert again.to_dict() == cp502440.to_dict()
    assert cp502440.params["capacity_mah"].kind == KIND_DATASHEET
    assert cp502440.discharge_curves[0].kind == KIND_GRAPH
    n = cp502440.kind_counts()
    assert n["datasheet"] >= 10 and n["graph"] == 6 and n["estimated"] >= 3           # estimates are counted, not hidden
    assert cp502440.problems() == []


def test_model_problems_are_reported():
    m = simple_model()
    m.params["cutoff_v"].value = 3.5
    m.discharge_curves.append(DischargeCurve(1.0, 23.0, [0, 1, 2, 3], [3, 3, 3, 3]))             # duplicate current / temperature
    del m.params["capacity_mah"]
    msgs = " ".join(m.problems())
    assert "Nominal capacity is missing" in msgs and "cut-off voltage must be below" in msgs and "share 1 mA" in msgs
    with pytest.raises(ValueError):
        BatteryEngine(m)


def test_builtin_entry_cites_its_sources(cp502440):
    p = cp502440.params["max_continuous_ma"]
    assert p.value == 300 and "page 1" in p.source
    assert "page 2" in cp502440.discharge_curves[0].source and "p2c1" in cp502440.discharge_curves[0].source


# ------------------------------------------------------------------------------------------------ engine
def test_engine_reproduces_the_datasheet_capacities(cp502440):
    for c in cp502440.discharge_curves:
        sim = _run_to_cutoff(BatteryEngine(cp502440), c.current_ma, 23.0)
        assert sim == pytest.approx(c.end_capacity(), rel=0.02)
    assert check_model(cp502440) and not [i for i in check_model(cp502440) if i.level == "error"]


def _run_to_cutoff(eng: BatteryEngine, i_ma: float, temp: float) -> float:
    eng.reset(1.0, temp)
    dt = max(1.0, eng.q_ref_mah(i_ma, temp) / 600.0 / (i_ma / 3600.0))
    st = eng.state
    for _ in range(3000):
        st = eng.step(dt, i_ma / 1000.0, temp)
        if st.depleted:
            break
    assert st.depleted
    return st.used_mah


def test_higher_current_gives_lower_voltage_and_less_capacity(cp502440):
    eng = BatteryEngine(cp502440)
    volts, caps = [], []
    for i in (1, 10, 100, 300):
        eng.reset(1.0, 23.0)
        for _ in range(40):
            st = eng.step(5.0, i / 1000.0, 23.0)
        volts.append(st.v_term)
        caps.append(eng.q_ref_mah(i, 23.0))
    assert volts == sorted(volts, reverse=True) and caps == sorted(caps, reverse=True)
    assert caps[0] == pytest.approx(1198, abs=5) and caps[-1] == pytest.approx(720, abs=10)


def test_temperature_lowers_voltage_and_runtime(cp502440):
    eng = BatteryEngine(cp502440)
    warm = eng.estimate(LoadProfile(mean_a=0.01), 23.0)
    cold = eng.estimate(LoadProfile(mean_a=0.01), -20.0)
    assert cold.seconds < warm.seconds
    assert eng.open_voltage(0.5, -20.0) < eng.open_voltage(0.5, 23.0) - 0.05
    hot_heavy = eng.estimate(LoadProfile(mean_a=0.3), 23.0)
    cold_heavy = eng.estimate(LoadProfile(mean_a=0.3), -25.0)
    assert cold_heavy.seconds < 0.8 * hot_heavy.seconds                           # a heavy load suffers more in the cold


def test_voltage_response_to_a_load_step_is_instant_then_slow():
    eng = BatteryEngine(simple_model())
    eng.reset(1.0, 23.0)
    rest = eng.step(1.0, 0.0, 23.0).v_term
    first = eng.step(0.01, 0.1, 23.0).v_term                  # 100 mA: only the instant share of the drop
    for _ in range(40):
        settled = eng.step(5.0, 0.1, 23.0).v_term
    steady, _v0, _f = eng.loaded_voltage(eng.x, 100.0, 23.0)
    assert rest > first > settled
    assert settled == pytest.approx(steady, abs=0.01)
    assert rest - first == pytest.approx(0.4 * (rest - steady), rel=0.25)      # r_inst_fraction defaults to 0.4


def test_state_of_charge_follows_the_charge_drawn():
    eng = BatteryEngine(simple_model())
    eng.reset(1.0, 23.0)
    st = eng.step(3600.0, 0.001, 23.0)                          # 1 mA for 1 h = 1 mAh of 1000
    assert st.used_mah == pytest.approx(1.0) and st.soc == pytest.approx(0.999, abs=1e-4)
    eng.reset(0.5, 23.0)
    assert eng.state.soc == pytest.approx(0.5)
    assert eng.state.remaining_mah == pytest.approx(500, rel=0.05)


def test_a_pulsed_load_costs_what_its_average_costs(cp502440):
    """150 mA pulses every 2 s average 2.25 mA: the cell is spent at the pace of 2.25 mA, not of 150 mA."""
    pulsed = BatteryEngine(cp502440)
    pulsed.reset(1.0, 23.0)
    for _ in range(360):
        st = pulsed.step(10.0, 0.00225, 23.0, i_peak_a=0.15)
    steady = BatteryEngine(cp502440)
    steady.reset(1.0, 23.0)
    for _ in range(360):
        st2 = steady.step(10.0, 0.00225, 23.0)
    assert st.x == pytest.approx(st2.x, rel=1e-6)


def test_estimate_matches_the_simulation_and_states_its_uncertainty(cp502440):
    eng = BatteryEngine(cp502440)
    load = LoadProfile(mean_a=0.0023, peak_a=0.15)
    eng.reset(1.0, 23.0)
    eng.step(1.0, load.mean_a, 23.0)
    est = eng.estimate(load, 23.0)
    t = 0.0
    eng.reset(1.0, 23.0)
    while not eng.state.depleted and t < 3600 * 24 * 400:
        eng.step(20.0, load.mean_a, 23.0, i_peak_a=load.peak_a)
        t += 20.0
    assert est.seconds == pytest.approx(t, rel=0.02)
    assert est.low_s < est.seconds < est.high_s and 0 < est.sigma < 0.3 and est.confidence in ("high", "medium", "low")
    assert est.reasons                                         # the curves are read from graphs: said so


def test_uncertainty_grows_with_extrapolation_and_estimated_data(cp502440):
    eng = BatteryEngine(cp502440)
    base = eng.estimate(LoadProfile(mean_a=0.01), 23.0).sigma
    assert eng.estimate(LoadProfile(mean_a=0.6), 23.0).sigma > base                # far above the highest measured curve
    assert eng.estimate(LoadProfile(mean_a=0.01), -55.0).sigma > base              # below the temperature range of the data
    assert eng.estimate(LoadProfile(mean_a=0.01, cv=2.0), 23.0).sigma > base       # an erratic load
    est_model = simple_model()
    est_model.discharge_curves = [DischargeCurve(c.current_ma, c.temp_c, c.capacity_mah, c.voltage_v, KIND_ESTIMATED) for c in est_model.discharge_curves]
    assert BatteryEngine(est_model).estimate(LoadProfile(mean_a=0.01), 23.0).sigma > base


def test_constant_power_load_runs_out_sooner_than_constant_current(cp502440):
    eng = BatteryEngine(cp502440)
    eng.reset(1.0, 23.0)
    eng.step(1.0, 0.0033, 23.0)
    cc = eng.estimate(LoadProfile(mean_a=0.0033), 23.0).seconds
    cp = eng.estimate(LoadProfile(mean_a=0.0033, mean_w=0.0099, mode="power"), 23.0).seconds
    assert cp < cc


def test_peak_current_can_end_the_battery_early():
    eng = BatteryEngine(simple_model(), dut_min_v=2.6)             # the DUT browns out below 2.6 V
    mean_only = eng.estimate(LoadProfile(mean_a=0.01), 23.0).seconds
    with_peaks = eng.estimate(LoadProfile(mean_a=0.01, peak_a=0.1), 23.0).seconds
    assert with_peaks < mean_only


def test_model_without_curves_still_simulates_with_a_warning():
    m = BatteryModel(id="bare", name="Bare")
    for k, v in (("capacity_mah", 500), ("v_nominal", 3.0), ("cutoff_v", 2.0)):
        m.set(k, v, kind=KIND_DATASHEET)
    assert any("No discharge curves" in w for w in m.warnings())
    eng = BatteryEngine(m)
    est = eng.estimate(LoadProfile(mean_a=0.005), 23.0)
    assert est.seconds == pytest.approx(500 / 5 * 3600, rel=0.1) and est.confidence == "low"


def test_depleted_flag_and_zero_load():
    eng = BatteryEngine(simple_model())
    eng.reset(0.01, 23.0)
    st = eng.step(3600.0 * 24, 0.5, 23.0)
    assert st.depleted and st.remaining_mah == 0.0
    eng.reset(1.0, 23.0)
    assert eng.estimate(LoadProfile(mean_a=0.0), 23.0).seconds > 1e9


# ------------------------------------------------------------------------------------------------ library
def test_library_ships_the_hcb_cell_and_keeps_user_models_apart(tmp_path):
    lib = Library(user_path=tmp_path)
    cell = lib.get("hcb-cp502440")
    assert cell is not None and cell.builtin and cell.approved
    copy = lib.save(cell.copy("my-cell", "My cell"))
    assert (tmp_path / "my-cell.json").exists() and not copy.builtin
    assert not lib.delete("hcb-cp502440") and lib.delete("my-cell") and not (tmp_path / "my-cell.json").exists()
    (tmp_path / "broken.json").write_text("{not json")
    assert Library(user_path=tmp_path).errors and Library(user_path=tmp_path).get("hcb-cp502440") is not None
    # saving a built-in model under its own id creates a new user model, never overwrites the built-in
    again = lib.save(cell)
    assert again.id != "hcb-cp502440" and lib.get("hcb-cp502440").builtin


# ------------------------------------------------------------------------------------------------ PDF extraction and import
def synthetic_pdf(path, capacity_text="Nominal capacity 200mAh"):
    """A one-page vector 'datasheet': a framed chart with dotted grid lines and two coloured curves, plus text."""
    ops = ["0.5 w", "0 0 0 RG", "100 100 200 150 re S"]
    for x in (140, 180, 220, 260):                                    # dotted vertical grid lines: dots 2 pt apart
        ops += [f"{x} {y} m {x} {y} l S" for y in range(102, 250, 2)]
    for y in (137.5, 175, 212.5):
        ops += [f"{x} {y} m {x} {y} l S" for x in range(102, 300, 2)]

    def curve(q_end, color):
        pts = []
        for k in range(0, 41):
            cap = q_end * k / 40
            v = 2.9 - 0.9 * (cap / q_end) ** 4
            pts.append((100 + cap * 0.8, 100 + (v - 1.0) * 75))        # 0.8 pt per mAh; 75 pt per volt
        return [f"{color} RG 1 w", f"{pts[0][0]:.3f} {pts[0][1]:.3f} m"] + [f"{x:.3f} {y:.3f} l" for x, y in pts[1:]] + ["S"]

    ops += curve(200, "1 0 0") + curve(160, "0 0 1")
    text = ["BT /F1 9 Tf 40 700 Td (%s) Tj ET" % capacity_text, "BT /F1 9 Tf 40 680 Td (Cut-off voltage 2.0V) Tj ET"]
    content = "\n".join(text + ops).encode("latin-1")
    objs = [b"<< /Type /Catalog /Pages 2 0 R >>", b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
            b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
            b"<< /Length %d >>\nstream\n" % len(content) + content + b"\nendstream",
            b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>"]
    out = bytearray(b"%PDF-1.4\n")
    offs = []
    for i, o in enumerate(objs, 1):
        offs.append(len(out))
        out += b"%d 0 obj\n" % i + o + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 %d\n0000000000 65535 f \n" % (len(objs) + 1)
    for off in offs:
        out += b"%010d 00000 n \n" % off
    out += b"trailer\n<< /Size %d /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF\n" % (len(objs) + 1, xref)
    path.write_bytes(bytes(out))


def synthetic_interpretation(**over):
    interp = {
        "battery": {"name": "Synthetic cell", "manufacturer": "Test", "part_number": "SYN-1", "chemistry": "test"},
        "parameters": [
            {"key": "capacity_mah", "value": 200, "unit": "mAh", "page": 1, "quote": "Nominal capacity 200mAh"},
            {"key": "cutoff_v", "value": 2.0, "unit": "V", "page": 1, "quote": "Cut-off voltage 2.0V"},
            {"key": "v_nominal", "value": 2.7, "unit": "V", "page": 1, "quote": "Nominal voltage 2.7V"},          # not in the text
        ],
        "charts": [{"chart": "p1c1", "use": "discharge_vs_capacity", "x_quantity": "capacity_mah",
                    "x_values": {"x0": 0, "x1": 50, "x2": 100, "x3": 150, "x4": 200},
                    "y_values": {"y0": 1.0, "y1": 1.5, "y2": 2.0, "y3": 2.5},
                    "series": [{"color": "#ff0000", "label": "1mA", "current_ma": 1, "temp_c": 23},
                               {"color": "#0000ff", "label": "10mA", "current_ma": 10, "temp_c": 23}]}],
    }
    interp.update(over)
    return interp


@pytest.fixture()
def synthetic_ctx(tmp_path):
    pytest.importorskip("pypdf")
    path = tmp_path / "syn.pdf"
    synthetic_pdf(path)
    return ai_import.build_context(str(path))


def test_charts_grid_lines_and_series_are_found(synthetic_ctx):
    assert len(synthetic_ctx.charts) == 1
    c = synthetic_ctx.charts[0]
    assert [round(v) for v in c.frame] == [100, 100, 300, 250]
    assert [round(v) for v in c.xlines[:5]] == [100, 140, 180, 220, 260]
    assert [round(v, 1) for v in c.ylines[:4]] == [100.0, 137.5, 175.0, 212.5]
    assert sorted(s.color for s in c.series) == ["#0000ff", "#ff0000"]
    assert "Nominal capacity" in synthetic_ctx.page(1).plain_text


def test_digitising_recovers_the_drawn_curve(synthetic_ctx):
    c = synthetic_ctx.charts[0]
    pts = pe.digitize(c, "#ff0000", {"x0": 0, "x1": 50, "x2": 100, "x3": 150, "x4": 200}, {"y0": 1.0, "y1": 1.5, "y2": 2.0, "y3": 2.5}, 60)
    xs, ys = zip(*pts)
    assert xs[0] == pytest.approx(0, abs=0.5) and xs[-1] == pytest.approx(200, abs=0.5)
    for x, y in pts:
        assert y == pytest.approx(2.9 - 0.9 * (x / 200) ** 4, abs=0.02)


def test_a_wrong_tick_assignment_is_refused_not_digitised():
    with pytest.raises(pe.CalibrationError):
        pe.fit_axis([100, 140, 180, 220], [0, 50, 100, 400])
    with pytest.raises(pe.CalibrationError):
        pe.fit_axis([100, 140], [0, None])


def test_interpretation_becomes_a_checked_model(synthetic_ctx):
    model, issues = ai_import.apply_interpretation(synthetic_ctx, synthetic_interpretation())
    assert model.params["capacity_mah"].kind == KIND_DATASHEET and "Nominal capacity" in model.params["capacity_mah"].source
    assert model.params["v_nominal"].kind == KIND_ESTIMATED                    # its quote is not in the datasheet
    assert any("not found in the datasheet text" in i.text for i in issues)
    assert [c.current_ma for c in model.discharge_curves] == [1, 10]
    assert model.discharge_curves[0].end_capacity() == pytest.approx(200, abs=1)
    assert model.discharge_curves[1].end_capacity() == pytest.approx(160, abs=1)
    assert not [i for i in issues if i.level == "error"]
    assert BatteryEngine(model).estimate(LoadProfile(mean_a=0.001), 23.0).seconds > 0


def test_swapped_series_are_flagged(synthetic_ctx):
    interp = synthetic_interpretation()
    interp["charts"][0]["series"][0]["current_ma"], interp["charts"][0]["series"][1]["current_ma"] = 10, 1
    _model, issues = ai_import.apply_interpretation(synthetic_ctx, interp)
    assert any("wrong current" in i.text for i in issues)


def test_bad_claims_are_dropped_with_reasons(synthetic_ctx):
    interp = synthetic_interpretation(parameters=[{"key": "capacity_mah", "value": -5, "quote": "x", "page": 1},
                                                  {"key": "colour_of_cell", "value": 1, "quote": "", "page": 1},
                                                  {"key": "cutoff_v", "value": 2.0, "quote": "", "page": 1}])
    interp["charts"][0]["x_values"] = {"x0": 0, "x1": 50, "x2": 100, "x3": 150, "x4": 999}        # a mislabelled grid line
    model, issues = ai_import.apply_interpretation(synthetic_ctx, interp)
    text = " | ".join(i.text for i in issues)
    assert "outside" in text and "Unknown parameter key" in text and "No quote" in text and "Cannot digitise" in text
    assert "capacity_mah" not in model.params and model.params["cutoff_v"].kind == KIND_ESTIMATED and not model.discharge_curves


def test_llm_answers_are_parsed_leniently_and_the_prompt_lists_the_charts(synthetic_ctx):
    ans = "Here you go:\n```json\n" + json.dumps(synthetic_interpretation()) + "\n```\nHope that helps."
    assert ai_import.parse_response(ans)["battery"]["part_number"] == "SYN-1"
    assert ai_import.parse_response("{\"a\": 1}") == {"a": 1}
    for bad in ("no json here", "{broken", "[1, 2]"):
        with pytest.raises(ai_import.AiError):
            ai_import.parse_response(bad)
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])        # (kept referenced: a dropped app is destroyed)
    system, user, images = ai_import.make_prompt(synthetic_ctx)
    assert app is not None
    assert "p1c1" in user and "x_lines" in user and "Nominal capacity" in user and system
    assert images and images[0][1][:4] == b"\x89PNG"                          # a rendered chart for a vision model
    with pytest.raises(ai_import.AiError):
        ai_import.call_anthropic("", system, user)


# ------------------------------------------------------------------------------------------------ runner
def test_runner_follows_the_battery_to_depletion_and_calls_the_end_action(cp502440):
    eng = BatteryEngine(cp502440, soc0=0.02)                     # nearly empty: runs out within a second at 3000x
    sent, ended = [], []
    runner = BatterySimRunner(eng, lambda a, b: LoadSample(0.01, 0.01, 10), lambda: 23.0, sent.append,
                              InstrumentLimits("test", 0.8, 5.0, 1.0), on_depleted=lambda: ended.append(1),
                              update_s=0.02, lag_s=0.0, time_scale=20000.0)
    runner.start()
    deadline = time.time() + 10
    while runner.state == runner.RUNNING and time.time() < deadline:
        time.sleep(0.02)
    assert runner.state == runner.DEPLETED and ended == [1]
    assert sent[0] > 3.0 and sent == sorted(sent, reverse=True) and sent[-1] <= 2100       # the voltage fell to the cut-off
    assert all(800 <= v <= 5000 for v in sent)
    p = runner.progress()
    assert p["soc"] < 0.05 and p["estimate"] is not None


def test_runner_never_exceeds_the_instrument_range_and_reports_why(cp502440):
    eng = BatteryEngine(cp502440)
    sent = []
    runner = BatterySimRunner(eng, lambda a, b: LoadSample(0.0005, 0.0005, 10), lambda: 23.0, sent.append,
                              InstrumentLimits("narrow", 3.5, 4.0, 1.0), update_s=0.02, lag_s=0.0)
    runner.start()
    time.sleep(0.4)
    runner.stop()
    assert sent and all(3500 <= v <= 3500 for v in sent[:1]) and max(sent) <= 4000 and min(sent) >= 3500
    assert any("below the instrument" in f for f in runner.progress()["flags"])


def test_runner_reports_lost_samples_lost_temperature_and_errors(cp502440):
    eng = BatteryEngine(cp502440)
    runner = BatterySimRunner(eng, lambda a, b: None, lambda: None, lambda mv: None, InstrumentLimits("t", 0.8, 5.0, 1.0),
                              update_s=0.02, lag_s=0.0, manual_temp_c=18.0)
    runner.start()
    time.sleep(0.3)
    runner.stop()
    assert eng.state.temp_c == 18.0                                  # no sensor: the manual temperature
    boom = BatterySimRunner(BatteryEngine(cp502440), lambda a, b: LoadSample(0.001, 0.001, 5), lambda: 23.0,
                            lambda mv: (_ for _ in ()).throw(RuntimeError("supply unplugged")), InstrumentLimits("t", 0.8, 5.0, 1.0),
                            update_s=0.02, lag_s=0.0)
    boom.start()
    deadline = time.time() + 5
    while boom.state == boom.RUNNING and time.time() < deadline:
        time.sleep(0.02)
    assert boom.state == boom.ERROR and "supply unplugged" in boom.error


def test_load_tracker_averages_and_judges_variation_between_blocks():
    tr = LoadTracker(window_s=1000.0)
    for k in range(20):                                          # 30 s intervals alternating 2 / 4 mA
        tr.add((k + 1) * 30.0, 30.0, 0.002 if k % 2 else 0.004, 0.05, 3.0)
    p = tr.profile()
    assert p.mean_a == pytest.approx(0.003, rel=1e-6) and p.peak_a == 0.05 and p.span_s == pytest.approx(600.0)
    assert p.mean_w == pytest.approx(0.009, rel=1e-6) and p.cv == pytest.approx(1 / 3, rel=1e-3)
    assert LoadTracker().profile() is None
    # a duty-cycled load: wild between 0.25 s intervals, steady on average -> no variation is reported
    duty = LoadTracker(window_s=1000.0)
    for k in range(800):
        duty.add((k + 1) * 0.25, 0.25, 0.04 if k % 8 == 0 else 0.0002, 0.04, 3.0)
    assert duty.profile().cv < 0.05


def test_a_briefly_observed_load_widens_the_uncertainty(cp502440):
    eng = BatteryEngine(cp502440)
    long = eng.estimate(LoadProfile(mean_a=0.01, span_s=3600.0), 23.0)
    short = eng.estimate(LoadProfile(mean_a=0.01, span_s=10.0), 23.0)
    assert short.sigma > long.sigma and any("observed for only" in r for r in short.reasons)


# ------------------------------------------------------------------------------------------------ summaries and traceability
def test_summaries_say_what_the_model_rests_on(cp502440):
    from app.battery import summary
    assert summary.data_type(cp502440) == "Manufacturer + Graphs"
    label, sigma = summary.confidence(cp502440)
    assert label in ("high", "medium") and 0.02 < sigma < 0.15
    r, kind, how = summary.resistance_ohm(cp502440)
    assert 0.8 < r < 2.0 and kind == KIND_GRAPH and "1 and 300 mA" in how            # ~1.4 ohm from the curves
    assert summary.c_rate_text(cp502440, 300) == "0.25 C" and summary.origin_text(cp502440) == "Predefined (HCB)"
    note = summary.provenance_note(cp502440)
    assert "CP502440" in note and "AI assistance" in note
    bare = BatteryModel(id="b", name="Bare")
    for k, v in (("capacity_mah", 500), ("v_nominal", 3.0), ("cutoff_v", 2.0)):
        bare.set(k, v, kind=KIND_DATASHEET)
    assert summary.resistance_ohm(bare) is None and summary.data_type(bare) == "Manufacturer" and "no discharge curves" in summary.provenance_note(bare)
    bare.set("r_internal_ohm", 0.5, kind=KIND_DATASHEET)
    assert summary.resistance_ohm(bare)[:2] == (0.5, KIND_DATASHEET)
    low = simple_model()
    low.discharge_curves = [DischargeCurve(c.current_ma, c.temp_c, c.capacity_mah, c.voltage_v, KIND_ESTIMATED) for c in low.discharge_curves]
    assert summary.confidence(low)[0] == "low" or summary.confidence(low)[1] > summary.confidence(cp502440)[1]


def test_ai_assisted_is_recorded_and_curves_can_be_drawn_back_on_the_datasheet(tmp_path):
    pytest.importorskip("pypdf")
    path = tmp_path / "syn.pdf"
    synthetic_pdf(path)
    ctx = ai_import.build_context(str(path))
    model, _issues = ai_import.apply_interpretation(ctx, synthetic_interpretation(), ai_assisted=True)
    assert model.ai_assisted and BatteryModel.from_dict(model.to_dict()).ai_assisted
    by_hand, _ = ai_import.apply_interpretation(ctx, synthetic_interpretation(), ai_assisted=False)
    assert not by_hand.ai_assisted
    # every digitised curve can be traced to its chart with the calibration that turns PDF positions into values
    for c in model.discharge_curves:
        tr = ctx.traces[c.source]
        ax, bx, ay, by = tr["calibration"]
        assert tr["chart"] == "p1c1" and len(tr["points"]) > 10
        for x, y in tr["points"][:5]:
            pos_x, pos_y = (x - bx) / ax, (y - by) / ay                      # back to PDF points ...
            assert ax * pos_x + bx == pytest.approx(x) and 100 <= pos_x <= 300 and 100 <= pos_y <= 250   # ... inside the plot frame
