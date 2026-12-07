"""The digits of LuxProbe that need no set-up: ``neural_digits`` with no model file and no settings finds the digits, the decimal point and the minus sign in a region and reads
them with the model that comes with LuxProbe (``app/luxprobe/models/digits11.npz``, trained by ``tools/train_digit_model.py`` from drawn digits). These tests use the drawn
panel and drawn displays; **real displays and real photographs are not covered** - the model has never seen one."""
import numpy as np
import pytest

from app.luxprobe import Patch, Pipeline, ProbeConfig, create_decoder, decoder_class, neural, synthetic as S
from app.luxprobe.decoders import neural_meter as nm

RNG = np.random.default_rng(3)


def patch_of(img, polarity, noise=3.0, gradient=30.0):
    """A patch of a coloured picture with some noise and a lighting gradient (the colours are what the model looks at, the thresholded picture is what finds the digits)."""
    img = img.astype(np.float32)
    if gradient:
        img = img + np.linspace(0, gradient, img.shape[1])[None, :, None]
    if noise:
        img = img + RNG.normal(0, noise, img.shape).astype(np.float32)
    img = np.clip(img, 0, 255)
    p = Patch.from_gray(img.mean(axis=2), polarity)
    p.rgb = p.mean_rgb = img
    return p


def test_the_built_in_model_comes_with_luxprobe_and_runs_on_numpy_alone():
    m = neural.load_model("")
    assert m is neural.load_model("builtin") and m.format == "builtin"
    info = m.info()
    assert (info["type"], info["outputs"], info["height"], info["width"], info["channels"]) == ("class11", 11, 32, 20, 3)
    assert m.meta["classes"] == "0123456789N" and m.meta["unseen_fonts_accuracy"] > 0.99 and m.meta["drawn_styles_accuracy"] > 0.99
    for k in range(10):                                                                   # (a digit is shown to the model centred, as the decoder cuts it out)
        img = S.seven_segment_image(str(k), 1, (60, 96))
        ys, xs = np.nonzero(img.max(axis=2) > 128)
        p = m.predict([nm.crop(img, int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))])[0]
        assert int(p.argmax()) == k and p.sum() == pytest.approx(1.0, abs=1e-4)
    blank = m.predict([np.full((40, 30, 3), 90, np.uint8)])[0]
    assert int(blank.argmax()) == 10


def test_a_display_is_read_with_no_settings_at_all():
    d = create_decoder("neural_digits")
    assert d.params["model"] == "" and d.params["cells"] == 0
    r = d.decode(patch_of(S.seven_segment_image("12.34", 4, (320, 150)), "bright"))
    assert r.valid and r.text == "12.34" and r.values[""] == pytest.approx(12.34) and r.extra["model"] == "built in" and r.extra["type"] == "class11"
    assert len(r.extra["boxes"]) == 4 and r.confidence > 0.8


STYLES = {"red": ((255, 60, 40), (10, 8, 8), "bright"), "green": ((60, 255, 90), (8, 10, 8), "bright"), "amber": ((255, 170, 20), (15, 10, 5), "bright"),
          "lcd": ((25, 30, 25), (150, 175, 120), "dark"), "blue": ((60, 140, 255), (5, 5, 15), "bright")}


@pytest.mark.parametrize("style", sorted(STYLES))
@pytest.mark.parametrize("slant", [0.0, 9.0])
@pytest.mark.parametrize("text", ["12.34", "0.00", "-5.7", "88.88", "1", "9876", "3.14", "-0.5", "7.05", "60.2"])
def test_seven_segment_displays_of_every_colour_and_slant_are_read(text, slant, style):
    fg, bg, polarity = STYLES[style]
    cells = max(4, len(text.replace(".", "")))
    img = S.seven_segment_image(text, cells, (80 * cells, 150), fg=fg, bg=bg, slant=slant)
    r = create_decoder("neural_digits").decode(patch_of(img, polarity))
    assert r.valid and r.values[""] == pytest.approx(float(text)), (text, r.text, r.message)
    assert r.text.replace(" ", "") == text


def test_a_blank_region_is_blank_and_says_so():
    r = create_decoder("neural_digits").decode(patch_of(S.seven_segment_image("", 4, (320, 150)), "bright"))
    assert not r.valid and r.values[""] is None and "no digits found" in r.message


def test_the_digits_are_read_through_the_whole_pipeline_on_a_steady_and_a_scanned_display():
    r = S.demo_regions()
    for mux in (False, True):
        board = S.DemoBoard(mux=mux)
        view = S.CameraView(board, (640, 400), noise=2.5)
        cfg = ProbeConfig(quad=[list(p) for p in S.CAMERA_QUAD], plane=[640, 400])
        cfg.add_roi("display", r["display"], "neural_digits", {}, unit="V", smoothing="none")
        pipe = Pipeline(cfg)
        pipe.warmup = False
        good = total = 0
        for k, t in enumerate(np.arange(0.0, 30.0, 0.1)):
            res = pipe.process(view.frame(float(t), k), t_ns=int(t * 1e9) + 1)
            if t < 1.5 or t % 1.5 < 0.9:                                                  # (the supply's reading changes every 1.5 s)
                continue
            prop = res.properties["display"]
            total += 1
            good += prop.valid and prop.text == f"{board.state(float(t))['volts']:.2f}" and prop.unit == "V"
        assert total > 80 and good == total, (mux, good, total)


def test_the_wheels_of_a_counter_are_read_when_their_number_is_given():
    board = S.DemoBoard(mux=False)
    view = S.CameraView(board, (640, 400), noise=2.5)
    cfg = ProbeConfig(quad=[list(p) for p in S.CAMERA_QUAD], plane=[640, 400])
    cfg.add_roi("counter", S.demo_regions()["counter"], "neural_digits", {"cells": 6}, smoothing="none")
    pipe = Pipeline(cfg)
    pipe.warmup = False
    for k, t in enumerate((0.0, 7.0, 23.0, 61.0, 140.0, 333.0, 702.0)):
        prop = pipe.process(view.frame(t, k), t_ns=int(t * 1e9) + 1).properties["counter"]
        assert prop.valid and prop.value == float(board.state(t)["count"]) and prop.text == f"{board.state(t)['count']:06d}", (t, prop.text, prop.message)


def test_the_marks_between_the_digits_are_a_point_and_a_minus_not_digits():
    act = lambda text, cells=4: S.seven_segment_image(text, cells, (80 * cells, 150), fg=(255, 255, 255), bg=(0, 0, 0)).max(axis=2) > 128      # noqa: E731
    boxes, dot, minus = nm.find_glyphs(act("12.34"))
    assert len(boxes) == 4 and dot == 2 and not minus
    boxes, dot, minus = nm.find_glyphs(act("-5.7"))
    assert len(boxes) == 2 and dot == 1 and minus
    boxes, dot, minus = nm.find_glyphs(act("9876"))
    assert len(boxes) == 4 and dot is None and not minus
    assert nm.find_glyphs(np.zeros((50, 50), bool)) == ([], None, False)


def test_the_region_of_an_italic_display_is_straightened_before_it_is_cut():
    img = S.seven_segment_image("8.8.8.8", 4, (320, 150), fg=(255, 255, 255), bg=(0, 0, 0), slant=10.0).max(axis=2) > 128
    straight, _rgb, margin = nm.deskew(img, np.zeros(img.shape + (3,), np.uint8))
    assert margin > 0 and straight.shape[1] == img.shape[1] + 2 * margin
    plain = S.seven_segment_image("8.8.8.8", 4, (320, 150), fg=(255, 255, 255), bg=(0, 0, 0)).max(axis=2) > 128
    assert nm.deskew(plain, np.zeros(plain.shape + (3,), np.uint8))[2] == 0                # (an upright display is left alone)


def test_a_script_reads_a_picture_with_a_zero_config_region_and_asks_about_the_built_in_model(host):
    from app.scripting import install_module
    ap = install_module()
    info = ap.vision.model_info("builtin")
    assert (info["format"], info["type"], info["outputs"]) == ("builtin", "class11", 11)
    cfg = ProbeConfig()
    cfg.quad, cfg.plane = None, [960, 600]
    cfg.add_roi("volts", S.demo_regions()["display"], "neural_digits", {}, smoothing="none")
    out = ap.vision.analyse(S.DemoBoard(mux=False).render(3.0), cfg.to_dict())
    assert out["error"] == "" and out["properties"]["volts"]["text"] == "12.14" and out["properties"]["volts"]["valid"]
    info = decoder_class("neural_digits").info()
    assert info["available"] is True and {p["name"]: p["default"] for p in info["params"]}["cells"] == 0
