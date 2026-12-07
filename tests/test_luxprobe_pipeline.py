"""The LuxProbe pipeline end to end on the virtual panel seen through a tilted, noisy camera: every kind of region read together, a scanned display held
whole by accumulation, glare and a lighting gradient survived, a changed profile applied without losing what did not change."""
import json
import time

import numpy as np
import pytest

from app.luxprobe import Pipeline, ProbeConfig, Reading, synthetic as S, property_specs
from app.luxprobe.pipeline import Property, format_value

FPS = 10.0


SAFE_END_S = 8.7                                          # (the virtual display changes its value every 1.5 s: 1.2 s after a change it has settled)


def run(pipe, view, seconds=6.0, start=None, fps=FPS):
    """Feed ``seconds`` of pictures that end at a time when the virtual display has settled; returns the last result and its time."""
    start = SAFE_END_S - (int(seconds * fps) - 1) / fps if start is None else start
    res = None
    for k in range(int(seconds * fps)):
        t = start + k / fps
        res = pipe.process(view.frame(t, k), t_ns=int(t * 1e9))
    return res, start + (int(seconds * fps) - 1) / fps


def panel(**camera):
    board = S.DemoBoard(mux=camera.pop("mux", True))
    return board, S.CameraView(board, (640, 400), seed=3, **camera)


def test_every_kind_of_region_of_the_panel_is_read_through_the_camera():
    board, view = panel()
    pipe = Pipeline(S.demo_config())
    res, t = run(pipe, view)
    truth = board.state(t)
    p = res.properties
    assert abs(p["display"].value - truth["volts"]) < 0.015 and p["display"].unit == "V" and p["display.text"].value == f"{truth['volts']:.2f}"
    assert p["power_led"].value == "on" and p["power_led.color"].value == "green"
    assert p["fault_led"].value == "blink" and abs(p["fault_led.blink_hz"].value - 0.5) < 0.15 and p["fault_led.color"].value == "red"
    assert abs(p["pressure.angle"].value - truth["dial"]) < 4.0 and p["pressure"].unit == "bar"
    assert abs(p["pressure"].value - (truth["dial"] + 135) / 27.0) < 0.2
    assert p["lcd.text"].value.replace(" ", "") == f"TEMP{truth['temp']:4.1f}C".replace(" ", "") or abs(p["lcd"].value - truth["temp"]) < 0.11
    assert p["counter"].value == truth["count"] or abs(p["counter"].value - truth["count"]) <= 1
    h, m, s = truth["clock"]
    assert p["clock"].value[:5] == f"{h:02d}:{m:02d}" and abs(p["clock.seconds"].value - (h * 3600 + m * 60 + s)) < 3.0
    assert all(x.valid for x in p.values()) and res.error == "" and res.plane_size == (640, 400)


def test_the_region_that_cannot_be_read_is_reported_not_guessed():
    board, view = panel()
    cfg = S.demo_config()
    cfg.roi("display").rect = [0.45, 0.88, 0.05, 0.05]                                # (a patch of the table: no display there)
    pipe = Pipeline(cfg)
    res, _t = run(pipe, view, 3.0)
    prop = res.properties["display"]
    assert not prop.valid and prop.confidence == 0.0 and prop.message
    assert res.properties["clock"].valid                                              # (the others are unaffected)


def test_properties_are_declared_before_any_picture_and_have_stable_names_and_units():
    cfg = S.demo_config()
    specs = property_specs(cfg)
    names = [s.name for s in specs]
    assert names[:2] == ["display", "display.text"] and "fault_led.blink_hz" in names and "clock.seconds" in names
    assert next(s for s in specs if s.name == "display").unit == "V" and next(s for s in specs if s.name == "fault_led.blink_hz").unit == "Hz"
    assert {s.name for s in specs if s.numeric} == {n for n in names if not n.endswith(("text", "color")) and n not in ("clock", )}
    cfg.roi("clock").enabled = False
    assert not [s for s in property_specs(cfg) if s.name.startswith("clock")]
    assert len(names) == len(set(names))


def test_property_values_become_numbers_for_channels():
    prop = Property("x", "r", "", "enum", "on", "ON", choices=("off", "on", "blink"), valid=True)
    assert prop.numeric() == 1.0
    assert Property("x", "r", "", "bool", True, valid=True).numeric() == 1.0
    assert np.isnan(Property("x", "r", "", "number", 3.0, valid=False).numeric())
    assert np.isnan(Property("x", "r", "", "text", "abc", valid=True).numeric()) and Property("x", "r", "", "text", "12", valid=True).numeric() == 12.0
    assert np.isnan(Property("x", "r", "", "enum", "zzz", choices=("a",), valid=True).numeric())
    assert format_value(None) == "" and format_value(True) == "on" and format_value(1.23456789) == "1.23457" and format_value("x") == "x"
    json.dumps(Property("x", "r", "", "number", 1.0, "1", "V", (), 0.5, True, 1_000_000_000).to_dict())


def test_a_scanned_display_needs_the_accumulation_to_be_read_whole():
    board, view = panel(mux=True)
    cfg = S.demo_config()
    cfg.roi("display").accumulate = "none"
    res, t = run(Pipeline(cfg), view, 4.0)
    shown = res.properties["display.text"]
    assert shown.value != f"{board.state(t)['volts']:.2f}" or not shown.valid                  # (half of the digits are dark in every picture)
    held, t2 = run(Pipeline(S.demo_config()), view, 4.0)
    assert held.properties["display.text"].value == f"{board.state(t2)['volts']:.2f}"
    steady, t3 = run(Pipeline(cfg), panel(mux=False)[1], 4.0)
    assert steady.properties["display.text"].value == f"{board.state(t3)['volts']:.2f}"


def test_a_region_gives_no_reading_until_its_window_of_pictures_has_filled():
    _board, view = panel()
    pipe = Pipeline(S.demo_config())
    first = pipe.process(view.frame(2.0, 0), t_ns=int(2.0e9))
    assert first.properties["display"].message == "collecting frames" and not first.properties["display"].valid
    assert first.properties["clock"].valid                                              # (a clock is not accumulated: no waiting)
    pipe2 = Pipeline(S.demo_config())
    pipe2.warmup = False
    assert pipe2.process(view.frame(2.0, 0), t_ns=int(2.0e9)).properties["display"].message != "collecting frames"


def test_glare_and_a_lighting_gradient_do_not_stop_the_dial_the_lcd_or_the_clock():
    board, view = panel(glare=0.35)
    pipe = Pipeline(S.demo_config())
    res, t = run(pipe, view, 6.0)
    truth = board.state(t)
    p = res.properties
    assert abs(p["pressure.angle"].value - truth["dial"]) < 5.0 and p["clock"].valid and p["lcd"].valid
    assert p["display"].valid and abs(p["display"].value - truth["volts"]) < 0.015


def test_a_noisy_picture_is_still_read():
    board, view = panel(noise=9.0)
    res, t = run(Pipeline(S.demo_config()), view, 6.0)
    truth = board.state(t)
    assert abs(res.properties["display"].value - truth["volts"]) < 0.015 and res.properties["power_led"].value == "on"
    assert abs(res.properties["pressure.angle"].value - truth["dial"]) < 6.0


def test_the_analysis_of_a_picture_is_fast_enough_for_a_live_camera():
    board, view = panel()
    pipe = Pipeline(S.demo_config())
    frames = [view.frame(2.0 + k / FPS, k) for k in range(30)]
    for k in range(10):
        pipe.process(frames[k], t_ns=int((2.0 + k / FPS) * 1e9))
    t0 = time.perf_counter()
    for k in range(10, 30):
        res = pipe.process(frames[k], t_ns=int((2.0 + k / FPS) * 1e9))
    per_frame = (time.perf_counter() - t0) / 20
    assert per_frame < 0.25, per_frame                                                  # (about 40 ms here; the bound is for slow, busy machines)
    assert res.ms > 0 and pipe.ms_avg > 0 and pipe.frames == 30 and set(res.to_dict()) >= {"properties", "rois", "ms", "seq"}
    assert all(r.ms >= 0 for r in res.results.values()) and json.dumps(res.to_dict())


def test_a_changed_profile_keeps_what_did_not_change_and_a_bad_one_is_refused():
    _board, view = panel()
    cfg = S.demo_config()
    pipe = Pipeline(cfg)
    run(pipe, view, 3.0)
    state_before = pipe._states[cfg.roi("clock").id]
    new = cfg.copy()
    new.roi("display").unit = "mV"
    new.remove_roi("power_led")
    pipe.set_config(new)
    assert cfg.roi("clock").id in pipe._states and cfg.roi("power_led").id not in pipe._states
    res = pipe.process(view.frame(5.1, 99), t_ns=int(5.1e9))
    assert pipe._states[new.roi("clock").id] is state_before and res.properties["display"].unit == "mV" and "power_led" not in res.properties
    bad = new.copy()
    bad.quad = [[0, 0], [1, 1], [1, 0], [0, 1]]
    with pytest.raises(Exception):
        pipe.set_config(bad)
    pipe.config.quad = [[0.0, 0.0], [1.0, 1.0], [1.0, 0.0], [0.0, 1.0]]                  # (a profile that went wrong later: the picture's error is reported)
    pipe._geom = None
    assert "convex" in pipe.process(view.frame(5.2, 100), t_ns=int(5.2e9)).error


def test_scale_and_offset_turn_the_reading_into_engineering_units():
    board, view = panel(mux=False)
    cfg = S.demo_config()
    cfg.roi("display").scale, cfg.roi("display").offset, cfg.roi("display").unit = 10.0, 1.0, "mV"
    res, t = run(Pipeline(cfg), view, 3.0)
    assert abs(res.properties["display"].value - (board.state(t)["volts"] * 10 + 1)) < 0.2 and res.properties["display"].unit == "mV"
    assert res.properties["display.text"].value == f"{board.state(t)['volts']:.2f}"                  # (the display's own text is left alone)


def test_a_reading_that_flickers_is_smoothed_and_a_change_is_an_event_when_asked():
    cfg = ProbeConfig(plane=[120, 100])
    roi = cfg.add_roi("d", [0, 0, 1, 1], "seven_segment", {"digits": 2}, smoothing="median", smooth_n=3, on_change=True, accumulate="none")
    pipe = Pipeline(cfg)
    pipe.warmup = False
    values = []
    changes = []
    for k, text in enumerate(["12", "12", "99", "12", "12", "47", "47", "47"]):
        img = S.seven_segment_image(text, 2, (120, 100))
        res = pipe.process(img, t_ns=k * 100_000_000)
        values.append(res.properties["d"].value)
        changes += res.changes
    assert values[2] == 12.0 and values[-1] == 47.0                                      # (one wrong picture changes nothing; a repeated value does)
    assert [c["new"] for c in changes] == ["47"] and changes[0]["old"] == "12" and changes[0]["name"] == "d" and roi.on_change


def test_a_decoder_that_fails_does_not_stop_the_others():
    from app.luxprobe import Decoder, Output, register_decoder
    from app.luxprobe.decoders import base

    @register_decoder
    class Explodes(Decoder):
        kind = "test_explodes"
        outputs = (Output("", "number"),)

        def decode(self, patch):
            raise RuntimeError("boom")
    try:
        cfg = ProbeConfig(plane=[100, 40])
        cfg.add_roi("bad", [0, 0, 0.5, 1], "test_explodes")
        cfg.add_roi("good", [0.5, 0, 0.5, 1], "seven_segment", {"digits": 1})
        pipe = Pipeline(cfg)
        pipe.warmup = False
        res = pipe.process(np.zeros((40, 100, 3), np.uint8))
        assert "boom" in res.properties["bad"].message and not res.properties["bad"].valid and "good" in res.properties
        assert pipe._states[cfg.roi("bad").id].errors == 1
    finally:
        base._REGISTRY.pop("test_explodes", None)
    assert isinstance(Reading.invalid("x").to_dict(), dict)


def test_a_picture_of_any_shape_and_a_flat_plane_work():
    pipe = Pipeline(ProbeConfig(plane=[64, 50]))
    pipe.config.add_roi("d", [0, 0, 1, 1], "seven_segment", {"digits": 2}, accumulate="none")
    pipe.warmup = False
    img = S.seven_segment_image("73", 2, (64, 50))
    for variant in (img, img[:, :, 0], np.dstack([img, np.full(img.shape[:2], 255, np.uint8)]), img.astype(np.float32) / 255.0):
        assert pipe.process(variant).properties["d"].text == "73"
    assert pipe.plane_image(img, 40).shape[1] <= 40


@pytest.mark.parametrize("method", ["auto", "plane", "sauvola", "otsu", "fixed"])
def test_every_threshold_method_reads_a_clean_display(method):
    cfg = ProbeConfig(plane=[100, 80])
    cfg.add_roi("d", [0, 0, 1, 1], "seven_segment", {"digits": 2}, threshold=method, level=90.0, accumulate="none", smoothing="none")
    pipe = Pipeline(cfg)
    pipe.warmup = False
    img = S.seven_segment_image("58", 2, (100, 80))
    assert pipe.process(img).properties["d"].text == "58", method
