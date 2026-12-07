"""The LuxProbe decoders on synthetic instruments: each reads what is drawn, with noise, a lighting gradient, a tilted camera and a reflection, and
says it cannot read when there is nothing to read. (The pictures are drawn by app/luxprobe/synthetic.py; nothing of the decoders is copied into it.)"""
import numpy as np
import pytest

from app.luxprobe import Patch, Pipeline, ProbeConfig, TeachError, create_decoder, synthetic as S
from app.luxprobe.decoders import clock as clockdec, counter as counterdec, dial as dialdec, ocr as ocrdec

RNG = np.random.default_rng(11)


def gray_of(img, noise=0.0, gradient=0.0):
    g = img.astype(np.float32).mean(axis=2)
    if gradient:
        g = g + np.linspace(0, gradient, g.shape[1])[None, :]
    if noise:
        g = g + RNG.normal(0, noise, g.shape).astype(np.float32)
    return np.clip(g, 0, 255)


def read(kind, img, polarity="bright", noise=0.0, gradient=0.0, **params):
    return create_decoder(kind, **params).decode(Patch.from_gray(gray_of(img, noise, gradient), polarity))


# ------------------------------------------------------------------------------------------------------------------------ 7 segments
@pytest.mark.parametrize("text, value", [("12.34", 12.34), ("0.00", 0.0), ("-5.7", -5.7), ("88.88", 88.88), ("1", 1.0), ("9876", 9876.0), ("3.14", 3.14), ("-0.5", -0.5)])
def test_a_seven_segment_display_is_read_with_its_decimal_point_and_sign(text, value):
    r = read("seven_segment", S.seven_segment_image(text, 4, (320, 120)), digits=4, noise=3.0, gradient=30.0) if False else \
        read("seven_segment", S.seven_segment_image(text, 4, (320, 120)), noise=3.0, gradient=30.0, digits=4)
    assert r.valid and abs(r.values[""] - value) < 1e-9, (text, r.text, r.message)
    assert r.values["text"].replace(" ", "") == text and r.confidence > 0.4


def test_a_blank_display_is_blank_not_all_eights():
    r = read("seven_segment", S.seven_segment_image("", 4, (320, 120)), noise=2.0, digits=4)
    assert not r.valid and r.message == "the display is blank" and r.values[""] is None
    full = read("seven_segment", S.seven_segment_image("8888", 4, (320, 120)), noise=2.0, digits=4)
    assert full.valid and full.values[""] == 8888.0


def test_decimals_can_be_fixed_when_the_point_is_not_lit_and_characters_can_be_chosen():
    img = S.seven_segment_image("1234", 4, (320, 120))
    assert read("seven_segment", img, digits=4, decimals=2).values[""] == 12.34
    assert read("seven_segment", img, digits=4, decimals=0).values[""] == 1234.0
    err = read("seven_segment", S.seven_segment_image("Err", 4, (320, 120)), charset="all", digits=4)
    assert err.values["text"].strip().lower() == "err" and not err.valid and err.values[""] is None
    hexa = read("seven_segment", S.seven_segment_image("A5b", 4, (320, 120)), charset="hex", digits=4)
    assert hexa.values["text"].strip() == "A5b"


def test_an_italic_display_needs_its_slant_and_a_dark_on_light_lcd_its_polarity():
    img = S.seven_segment_image("42.7", 4, (360, 120), slant=12.0)
    assert read("seven_segment", img, digits=4, slant=12.0, noise=2.0).values[""] == 42.7
    lcd = S.seven_segment_image("0.255", 4, (320, 120), fg=(255, 255, 255), bg=(20, 20, 20), dark_on_light=True)
    got = read("seven_segment", lcd, polarity="dark", digits=4, noise=2.0)
    assert got.valid and abs(got.values[""] - 0.255) < 1e-9 or got.values["text"].replace(" ", "") == "0.255", got.text


def test_the_sample_points_are_drawn_for_define_mode():
    img = S.seven_segment_image("12", 2, (160, 120))
    dec = create_decoder("seven_segment", digits=2)
    p = Patch.from_gray(gray_of(img), "bright")
    shapes = dec.debug_shapes(p, dec.decode(p))
    assert len(shapes) == 2 * 8 * 5 and {s.color for s in shapes} == {"#35d07f", "#ff5d73"} and all(s.kind == "point" for s in shapes)


def test_a_fourteen_segment_display_spells_words():
    for text in ("HELP", "TEMP 25", "AB-12", "RUN 3.5", "HALT"):
        got = read("fourteen_segment", S.fourteen_segment_image(text, 8, (480, 90)), noise=2.0, chars=8)
        assert got.valid and got.values[""] == text, (text, got.values[""])
    assert read("fourteen_segment", S.fourteen_segment_image("O", 8, (480, 90)), chars=8).values[""] == "0"          # (a digit wins over a look-alike letter)
    assert read("fourteen_segment", S.fourteen_segment_image("RUN 3.5", 8, (480, 90)), chars=8).values["number"] is None
    assert read("fourteen_segment", S.fourteen_segment_image("-12.5", 8, (480, 90)), chars=8).values["number"] == -12.5
    blank = read("fourteen_segment", S.fourteen_segment_image("", 8, (480, 90)), chars=8)
    assert not blank.valid and blank.message == "the display is blank"


# ---------------------------------------------------------------------------------------------------------------------------- lamps
def lamp_pipeline(**params):
    cfg = ProbeConfig(plane=[80, 80])
    cfg.add_roi("lamp", [0.0, 0.0, 1.0, 1.0], "led", params)
    pipe = Pipeline(cfg)
    pipe.warmup = False
    return pipe, cfg


def run_lamp(pipe, levels, colour=(40, 255, 90), dt=0.1, noise=1.5):
    res = None
    for i, level in enumerate(levels):
        img = S.led_image((80, 80), level, colour).astype(np.float32) + RNG.normal(0, noise, (80, 80, 3)).astype(np.float32)
        res = pipe.process(np.clip(img, 0, 255).astype(np.uint8), t_ns=int(i * dt * 1e9))
    return res


def test_a_lamp_is_on_or_off_and_has_a_colour():
    pipe, _cfg = lamp_pipeline()
    on = run_lamp(pipe, [1.0] * 6, (40, 255, 90))
    assert on.properties["lamp"].value == "on" and on.properties["lamp.color"].value == "green" and on.properties["lamp"].valid
    off = run_lamp(pipe, [0.0] * 6)
    assert off.properties["lamp"].value == "off" and off.properties["lamp.color"].value == ""
    for colour, name in (((255, 40, 30), "red"), ((60, 90, 255), "blue"), ((255, 210, 30), "yellow"), ((240, 240, 250), "white")):
        pipe, _c = lamp_pipeline()
        assert run_lamp(pipe, [1.0] * 5, colour).properties["lamp.color"].value == name, name


def test_a_blinking_lamp_is_reported_as_blinking_with_its_rate():
    pipe, _cfg = lamp_pipeline()
    levels = ([1.0] * 5 + [0.0] * 5) * 4                                          # 10 pictures a second: a 1 Hz blink
    res = run_lamp(pipe, levels)
    assert res.properties["lamp"].value == "blink" and abs(res.properties["lamp.blink_hz"].value - 1.0) < 0.15
    assert res.properties["lamp.level"].value is not None
    steady, _c = lamp_pipeline(detect_blink=False)
    assert run_lamp(steady, levels).properties["lamp"].value in ("on", "off")


def test_a_lamp_can_be_taught_its_states_and_colours():
    pipe, cfg = lamp_pipeline()
    run_lamp(pipe, [1.0] * 3, (40, 255, 90))
    updates = pipe.teach("lamp", state="on", color="go")
    assert updates["level_on"] > 0.3 and "go" in updates["palette"]
    run_lamp(pipe, [0.0] * 3)
    assert "level_off" in pipe.teach("lamp", state="off")
    assert cfg.roi("lamp").params["level_on"] > cfg.roi("lamp").params["level_off"]
    assert run_lamp(pipe, [1.0] * 4, (40, 255, 90)).properties["lamp.color"].value == "go"
    dec = create_decoder("led")
    with pytest.raises(TeachError, match="which state"):
        dec.teach([Patch.from_gray(np.zeros((9, 9), np.float32))])
    with pytest.raises(TeachError, match="only be taught with the lamp on"):
        dec.teach([Patch.from_gray(np.zeros((9, 9), np.float32))], state="off", color="x")
    with pytest.raises(TeachError, match="no picture"):
        dec.teach([], state="on")


# ---------------------------------------------------------------------------------------------------------------------------- dials
@pytest.mark.parametrize("angle", [-130, -90, -45, 0, 30, 90, 135])
def test_a_dial_needle_is_found_to_a_degree_and_turned_into_a_value(angle):
    r = read("dial", S.dial_image(angle, (240, 240)), "dark", noise=3.0, gradient=20.0)
    assert r.valid and abs(r.values["angle"] - angle) < 1.5, (angle, r.values)
    assert abs(r.values[""] - (angle + 135) / 270 * 100) < 1.0


def test_a_dial_scale_can_be_set_with_end_stops_a_log_scale_or_marks():
    img = S.dial_image(0, (240, 240))
    assert abs(read("dial", img, "dark", min_value=0, max_value=10).values[""] - 5.0) < 0.1
    assert abs(read("dial", img, "dark", scale="log", min_value=1, max_value=100).values[""] - 10.0) < 0.3
    marks = [[-135, 0], [0, 10], [135, 100]]                                      # a scale that is not linear
    assert abs(read("dial", S.dial_image(67.5, (240, 240)), "dark", points=marks).values[""] - 55.0) < 1.0
    assert abs(dialdec.value_at(-100, {"points": marks, "min_angle": -135, "max_angle": 135}) - 3.0) < 0.5
    off = read("dial", S.dial_image(0, (240, 240)), "dark", center=[0.2, 0.2])
    assert not off.valid or abs(off.values["angle"]) > 1.0


def test_a_dial_that_is_blank_has_no_needle():
    blank = np.full((200, 200, 3), 230, np.uint8)
    r = read("dial", blank, "dark", noise=2.0)
    assert not r.valid and "no needle" in r.message


def test_a_dial_is_taught_its_end_stops_and_marks():
    dec = create_decoder("dial", min_value=0, max_value=100)
    low = [Patch.from_gray(gray_of(S.dial_image(-120, (240, 240))), "dark")]
    high = [Patch.from_gray(gray_of(S.dial_image(120, (240, 240))), "dark")]
    assert abs(dec.teach(low, point="min")["min_angle"] + 120) < 1.5
    assert abs(dec.teach(high, point="max")["max_angle"] - 120) < 1.5
    mark = dec.teach(low, point="mark", value=7.0)
    assert abs(mark["points"][0][0] + 120) < 1.5 and mark["points"][0][1] == 7.0
    wrap = create_decoder("dial", min_angle=0, max_angle=270).teach([Patch.from_gray(gray_of(S.dial_image(-90, (240, 240))), "dark")], point="max")
    assert abs(wrap["max_angle"] - 270) < 1.5                                     # (the end stop is the angle that lies after the minimum)
    with pytest.raises(TeachError, match="say what the needle shows"):
        dec.teach(low)
    with pytest.raises(TeachError, match="needs the value"):
        dec.teach(low, point="mark")
    with pytest.raises(TeachError, match="no needle"):
        dec.teach([Patch.from_gray(np.full((100, 100), 200.0, np.float32), "dark")], point="min")


# --------------------------------------------------------------------------------------------------------------------------- clocks
@pytest.mark.parametrize("h, m, s", [(10, 8, 30), (3, 45, 10), (12, 0, 0), (7, 20, 55), (6, 32, 0), (1, 5, 59), (11, 59, 30), (9, 15, 45)])
def test_an_analog_clock_is_read_including_hands_on_top_of_each_other(h, m, s):
    r = read("clock", S.clock_image(h, m, s, (240, 240)), "dark", noise=2.0, seconds=True)
    assert r.valid and r.text == f"{h if h else 12:02d}:{m:02d}:{s:02d}", (r.text, r.message, r.extra)
    assert abs(r.values["seconds"] - ((h % 12) * 3600 + m * 60 + s)) < 1.5


def test_a_clock_without_a_second_hand_and_a_turned_face():
    r = read("clock", S.clock_image(4, 20, None, (240, 240)), "dark", noise=2.0)
    assert r.valid and r.text == "04:20"
    assert read("clock", S.clock_image(12, 0, None, (240, 240)), "dark").text == "12:00"
    assert clockdec.time_from_hands(150.0, 0.0, None)[:2] == (5, 0)
    assert clockdec.time_from_hands(359.99, 359.99, 359.99)[:3] == (0, 0, 0.0)
    h, m, s, err = clockdec.time_from_hands(100.0, 240.0, 120.0)
    assert (h, m) == (3, 40) and err > 5                                          # (an hour hand that does not agree with the minutes is a big error)
    assert not read("clock", np.full((200, 200, 3), 240, np.uint8), "dark", seconds=True).valid


# ------------------------------------------------------------------------------------------------------------------------------ text
def text_pipeline(chars=10, size=(420, 70)):
    cfg = ProbeConfig(plane=[size[0], size[1]])
    cfg.add_roi("lcd", [0, 0, 1, 1], "lcd_text", {"chars": chars}, smoothing="none")
    pipe = Pipeline(cfg)
    pipe.warmup = False
    return pipe, cfg


def frame_of(img, noise=2.0):
    return np.clip(img.astype(np.float32) + RNG.normal(0, noise, img.shape), 0, 255).astype(np.uint8)


def test_an_lcd_is_read_once_its_characters_are_taught():
    pipe, cfg = text_pipeline()
    first = pipe.process(frame_of(S.lcd_text_image("TEMP 25.3C", 10)), t_ns=1)
    assert not first.properties["lcd"].valid and "no characters taught" in first.properties["lcd"].message
    for text in ("TEMP 01.2C", "TEMP 34.5C", "TEMP 67.8C", "TEMP 90.0C"):
        pipe.reset()
        pipe.process(frame_of(S.lcd_text_image(text, 10)), t_ns=1)
        pipe.teach("lcd", text=text)
    assert len(cfg.roi("lcd").params["templates"]) >= 14
    for text in ("TEMP 25.3C", "TEMP 18.9C", "TEMP 07.6C"):
        res = pipe.process(frame_of(S.lcd_text_image(text, 10)), t_ns=2)
        assert res.properties["lcd.text"].value == text and abs(res.properties["lcd"].value - float(text[5:9])) < 1e-9, text
    odd = pipe.process(frame_of(S.lcd_text_image("TEMP 2K.3C", 10)), t_ns=3)
    reading = odd.results[cfg.roi("lcd").id].reading
    assert not odd.properties["lcd"].valid and "?" in reading.text and reading.message == "a character was not recognised"
    assert odd.properties["lcd.text"].value == "TEMP 07.6C"                       # (the last good reading is kept, marked as not valid now)
    blank = pipe.process(frame_of(S.lcd_text_image("", 10)), t_ns=4)
    assert not blank.properties["lcd"].valid and blank.results[cfg.roi("lcd").id].reading.message == "the display is blank"


def test_teaching_text_that_does_not_fit_the_picture_is_refused():
    pipe, _cfg = text_pipeline()
    pipe.process(frame_of(S.lcd_text_image("12.5", 10)), t_ns=1)
    with pytest.raises(TeachError, match="has 10 characters"):
        pipe.teach("lcd", text="12.5")
    with pytest.raises(TeachError, match="say what the display shows"):
        pipe.teach("lcd")
    cfg = ProbeConfig(plane=[420, 70])
    cfg.add_roi("free", [0, 0, 1, 1], "lcd_text", {"chars": 0})
    free = Pipeline(cfg)
    free.warmup = False
    free.process(frame_of(S.lcd_text_image("123", 10)), t_ns=1)
    with pytest.raises(TeachError, match=r"found \d+ character"):
        free.teach("free", text="12345")
    assert "templates" in free.teach("free", text="1 2 3")
    with pytest.raises(TeachError, match="no frame"):
        Pipeline(cfg).teach("free", text="1")


def test_the_other_ocr_engines_say_when_they_are_missing_and_ctc_decoding_works():
    engines = ocrdec.engines_available()
    assert engines["template"] == (True, "") and set(engines) == {"template", "tesseract", "onnx"}
    scores = np.zeros((6, 5))
    for step, cls in enumerate([1, 1, 0, 3, 3, 2]):                              # class 0 is the blank; "abc" are classes 1..3
        scores[step, cls] = 9.0
    text, conf = ocrdec.ctc_greedy(scores, "abc", "first")
    assert text == "acb" and conf > 0.9
    last = np.zeros((4, 4))
    for step, cls in enumerate([0, 0, 3, 1]):                                     # the blank is the last class
        last[step, cls] = 9.0
    assert ocrdec.ctc_greedy(last, "abc", "last")[0] == "ab"
    assert ocrdec.ctc_greedy(np.zeros((3, 4)), "abc")[1] >= 0.0
    assert ocrdec.parse_number("12.5 V") == 12.5 and ocrdec.parse_number("-3") == -3.0 and ocrdec.parse_number("ok") is None
    cfg = ProbeConfig(plane=[420, 70])
    cfg.add_roi("t", [0, 0, 1, 1], "lcd_text", {"engine": "onnx"})
    pipe = Pipeline(cfg)
    pipe.warmup = False
    res = pipe.process(frame_of(S.lcd_text_image("12", 10)), t_ns=1)
    prop = res.properties["t"]
    assert not prop.valid and ("onnx" in prop.message)


# ------------------------------------------------------------------------------------------------------------------------------ counters
def counter_pipeline(wheels=6, size=(360, 90), **params):
    cfg = ProbeConfig(plane=list(size))
    cfg.add_roi("count", [0, 0, 1, 1], "rolling_counter", dict(wheels=wheels, **params), smoothing="none")
    pipe = Pipeline(cfg)
    pipe.warmup = False
    return pipe, cfg


def taught_counter(**params):
    pipe, cfg = counter_pipeline(**params)
    for digits in ("012345", "678901", "234567", "890123"):
        pipe.reset()
        pipe.process(frame_of(S.counter_image([int(c) for c in digits], (360, 90))), t_ns=1)
        pipe.teach("count", text=digits)
    return pipe, cfg


def test_wheels_are_combined_with_the_carries():
    assert counterdec.resolve_wheels([0, 0, 1, 2, 3, 4]) == 1234.0
    assert abs(counterdec.resolve_wheels([4.7, 9.7]) - 49.7) < 1e-9                # the tens wheel is 70 % of the way to 5 because the units are at 9.7
    assert abs(counterdec.resolve_wheels([4.97, 9.7], "continuous") - 49.7) < 1e-9
    assert abs(counterdec.resolve_wheels([0.0, 9.0, 9.9, 9.95]) - 899.95) < 1e-9    # (the hundreds wheel at 9.0 is the 8.95 of a wheel rolling because the tens are about to carry)
    assert abs(counterdec.resolve_wheels([9.995, 9.95, 9.5]) - 999.5) < 0.6


def test_a_rolling_counter_is_read_when_the_wheels_are_still_and_between_digits():
    pipe, _cfg = taught_counter()
    still = pipe.process(frame_of(S.counter_image([0, 0, 1, 2, 3, 7], (360, 90))), t_ns=2)
    assert still.properties["count"].value == 1237.0 and still.properties["count.text"].value == "001237"
    rolling = pipe.process(frame_of(S.counter_image([0, 0, 1, 2, 3, 7.3], (360, 90))), t_ns=3)                  # the last wheel a third of the way to 8
    assert rolling.properties["count"].value == 1237.0
    carry = pipe.process(frame_of(S.counter_image([0, 0, 0, 0, 4.7, 9.7], (360, 90))), t_ns=4)                  # the tens are moving because the units are about to carry
    assert carry.properties["count"].value == 50.0 and carry.properties["count.text"].value == "000050"
    fine, _c = taught_counter(interpolate=True)
    got = fine.process(frame_of(S.counter_image([0, 0, 1, 2, 3, 7.5], (360, 90))), t_ns=2).properties["count"].value
    assert abs(got - 1237.5) < 0.35


def test_a_counter_with_decimals_and_one_that_was_not_taught():
    pipe, _cfg = taught_counter(decimals=2)
    res = pipe.process(frame_of(S.counter_image([0, 0, 1, 2, 3, 4], (360, 90))), t_ns=2)
    assert abs(res.properties["count"].value - 12.34) < 1e-9 and res.properties["count.text"].value == "0012.34"
    fresh, _c = counter_pipeline()
    res = fresh.process(frame_of(S.counter_image([1, 2, 3, 4, 5, 6], (360, 90))), t_ns=1)
    assert not res.properties["count"].valid and "no digits taught" in res.properties["count"].message
    with pytest.raises(TeachError, match="6 wheels"):
        fresh.teach("count", text="12")
    with pytest.raises(TeachError, match="6 wheels"):
        fresh.teach("count", text="12345a")
