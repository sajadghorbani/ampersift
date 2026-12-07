"""The neural decoders of LuxProbe (``neural_digits``, ``neural_dials``) and the model loader behind them: the way AI-on-the-edge-device reads meters, with the model
a file you provide. The models here are tiny template matchers written by ``luxprobe_models.py`` (an .onnx and a .tflite file with the input and output shapes of the
AI-on-the-edge models); they prove the loading, the preparation of the pictures, the reading of the scores and the combination of the wheels - not the accuracy of
any trained network, which is untested here."""
import numpy as np
import pytest

import luxprobe_models as M
from app.luxprobe import Patch, Pipeline, ProbeConfig, create_decoder, decoder_class, imageops, neural, synthetic as S
from app.luxprobe.decoders.base import ParamError
from app.luxprobe.decoders.glyphs import equal_cells

RNG = np.random.default_rng(5)
FORMATS = ("onnx", "tflite")


def write(kind, path, weights, bias, h, w, **kw):
    fn = M.write_onnx_classifier if kind == "onnx" else M.write_tflite_classifier
    if kind == "tflite":
        kw.pop("layout", None)
    return fn(path, weights, bias, h, w, **kw)


def patch_of(img, noise=0.0):
    """A patch whose colour image is ``img`` (the neural decoders look at the colours, not at the thresholded picture)."""
    rgb = np.clip(img.astype(np.float32) + (RNG.normal(0, noise, img.shape) if noise else 0.0), 0, 255)
    p = Patch.from_gray(imageops.to_gray(rgb))
    p.rgb = p.mean_rgb = rgb
    return p


def wheel(pos):
    """One digit wheel as a 20 x 32 picture (a window of a rolling counter at position ``pos`` 0..10)."""
    return S.counter_image([pos], (20, 32))


def wheels(positions):
    return S.counter_image(list(positions), (20 * len(positions), 32))


@pytest.fixture(scope="module")
def class11_models(tmp_path_factory):
    """``{format: path}`` of a digit classifier with the 11 outputs of ``dig-class11`` (the digits 0-9 and N), made of the wheel pictures."""
    d = tmp_path_factory.mktemp("class11")
    t = np.stack([wheel(k) for k in range(10)] + [np.full((32, 20, 3), 128, np.uint8)]).astype(np.float32)
    w, b = M.template_classifier(t)
    return {k: write(k, d / f"dig-class11.{k}", w, b, 32, 20) for k in FORMATS}


@pytest.fixture(scope="module")
def class100_models(tmp_path_factory):
    """A 100-class model (``dig-class100``): the wheel at every tenth of a turn."""
    d = tmp_path_factory.mktemp("class100")
    w, b = M.template_classifier(np.stack([wheel(k / 10.0) for k in range(100)]).astype(np.float32))
    return {k: write(k, d / f"dig-class100.{k}", w, b, 32, 20) for k in FORMATS}


@pytest.fixture(scope="module")
def pointer_models(tmp_path_factory):
    """A pointer model (``ana-cont``): the sine and cosine of the angle of a pointer, 32 x 32."""
    d = tmp_path_factory.mktemp("pointer")
    w, b = M.pointer_regressor()
    return {k: write(k, d / f"ana-cont.{k}", w, b, 32, 32, softmax=False) for k in FORMATS}


# -------------------------------------------------------------------------------------------------------------------------------------- loader
def test_the_runtimes_are_reported_without_importing_them():
    r = neural.runtimes_available()
    assert set(r) == {"onnx", "tflite"} and all(isinstance(v[0], bool) for v in r.values())


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_model_says_what_it_asks_for_and_what_it_gives(class11_models, pointer_models, fmt):
    info = neural.load_model(class11_models[fmt]).info()
    assert (info["format"], info["height"], info["width"], info["channels"], info["layout"], info["outputs"], info["type"]) == (fmt, 32, 20, 3, "nhwc", 11, "class11")
    assert info["dtype"] == "float32"
    assert neural.load_model(pointer_models[fmt]).info()["type"] == "analog_cont"


def test_a_model_is_opened_once_and_again_when_the_file_changes(class11_models, tmp_path):
    p = class11_models["onnx"]
    assert neural.load_model(p) is neural.load_model(str(p))
    copy = tmp_path / "m.onnx"
    copy.write_bytes(p.read_bytes())
    first = neural.load_model(copy)
    t = np.stack([wheel(k) for k in range(3)]).astype(np.float32)
    w, b = M.template_classifier(t)
    M.write_onnx_classifier(copy, w, b, 32, 20)
    again = neural.load_model(copy)
    assert again is not first and again.n_out == 3


def test_a_model_that_cannot_be_opened_says_why(tmp_path):
    with pytest.raises(neural.ModelError, match="does not exist"):
        neural.load_model(tmp_path / "nope.onnx")
    bad = tmp_path / "bad.onnx"
    bad.write_bytes(b"this is not a model")
    with pytest.raises(neural.ModelError, match="cannot open"):
        neural.load_model(bad)
    other = tmp_path / "m.pt"
    other.write_bytes(b"x")
    with pytest.raises(neural.ModelError, match=r"\.onnx or \.tflite"):
        neural.load_model(other)


def test_an_nchw_model_gets_its_picture_transposed(tmp_path):
    t = np.stack([wheel(k) for k in range(10)]).astype(np.float32)
    w, b = M.template_classifier(t)
    w_nchw = w.reshape(10, 32, 20, 3).transpose(0, 3, 1, 2).reshape(10, -1)
    model = neural.load_model(write("onnx", tmp_path / "chw.onnx", w_nchw, b, 32, 20, layout="nchw"))
    assert model.layout == "nchw" and (model.height, model.width) == (32, 20)
    for k in (0, 3, 7):
        assert int(model.predict([wheel(k)])[0].argmax()) == k


@pytest.mark.parametrize("fmt", FORMATS)
def test_a_picture_of_any_size_is_resized_to_what_the_model_takes(class11_models, fmt):
    big = imageops.resize(wheel(6).astype(np.float32), 96, 60)
    assert neural.interpret(neural.load_model(class11_models[fmt]).predict([big])[0], "class11").label == "6"


def test_the_input_range_and_the_colour_order_follow_the_settings(tmp_path):
    w = np.zeros((1, 32 * 20 * 3), np.float32)
    w[0, 0:3] = (1.0, 0.0, 0.0)                                                      # the first picture's first pixel, channel by channel
    w[0, 3] = 1.0
    model = neural.load_model(write("onnx", tmp_path / "probe.onnx", w, np.zeros(1, np.float32), 32, 20, softmax=False))
    img = np.zeros((32, 20, 3), np.float32)
    img[0, 0] = (10, 20, 30)
    img[0, 1] = (0, 0, 0)
    assert model.predict([img])[0][0] == 10 + 0                                      # (first pixel's red + second pixel's red)
    assert model.predict([img], order="bgr")[0][0] == 30
    assert model.predict([img], value_range="unit")[0][0] == pytest.approx(10 / 255, abs=1e-5)
    assert model.predict([img], value_range="signed")[0][0] == pytest.approx(10 / 127.5 - 1 + (0 / 127.5 - 1), abs=1e-4)


def test_a_quantised_tflite_model_is_fed_and_read_through_its_scale_and_zero_point(monkeypatch, tmp_path):
    seen = {}

    class Fake:
        def __init__(self, model_path):
            pass

        def allocate_tensors(self):
            pass

        def get_input_details(self):
            return [{"index": 0, "shape": np.array([1, 32, 20, 3]), "dtype": np.uint8, "quantization": (0.5, 128)}]

        def get_output_details(self):
            return [{"index": 1, "shape": np.array([1, 11]), "dtype": np.int8, "quantization": (0.25, -4)}]

        def set_tensor(self, index, x):
            seen["x"] = x

        def invoke(self):
            pass

        def get_tensor(self, index):
            return np.arange(11, dtype=np.int8)[None]

    monkeypatch.setattr(neural, "_tflite_interpreter_class", lambda: Fake)
    f = tmp_path / "q.tflite"
    f.write_bytes(b"x")
    model = neural.Model(f)
    out = model.predict([np.full((32, 20, 3), 100, np.uint8)])
    assert seen["x"].dtype == np.uint8 and seen["x"].shape == (1, 32, 20, 3)
    assert int(seen["x"][0, 0, 0, 0]) == 255                                         # 100 / 0.5 + 128 = 328, clipped to the uint8 range
    assert out[0][0] == pytest.approx((0 + 4) * 0.25) and out[0][10] == pytest.approx((10 + 4) * 0.25)


# ---------------------------------------------------------------------------------------------------------------------------------- interpreting
def test_the_scores_of_each_model_type_become_a_position():
    def one_hot(k, n):                                                                # (logits: the softmax is applied by the interpreter)
        return np.eye(n)[k] * 5.0

    c = neural.interpret(one_hot(7, 11), "class11")
    assert (c.position, c.label) == (7.0, "7") and c.confidence > 0.9
    n = neural.interpret(one_hot(10, 11), "class11")
    assert n.position is None and n.label == "N"
    c = neural.interpret(one_hot(42, 100), "class100")
    assert c.position == pytest.approx(4.2) and c.label == "4.2"
    p = np.zeros(10)
    p[3], p[4] = 0.7, 0.3                                                            # between 3 and 4, nearer 3
    assert neural.interpret(p, "digit_cont").position == pytest.approx(3.3)
    p = np.zeros(10)
    p[9], p[0] = 0.6, 0.4                                                            # between 9 and 0: round the circle, not 5
    assert neural.interpret(p, "digit_cont").position == pytest.approx(9.4)
    p = np.zeros(10)
    p[0], p[9] = 0.6, 0.4                                                            # the other side of 0
    assert neural.interpret(p, "digit_cont").position == pytest.approx(9.6)
    for deg, pos in ((0, 0.0), (90, 2.5), (180, 5.0), (270, 7.5)):                    # straight up, 3 o'clock, 6, 9
        a = np.radians(deg)
        assert neural.interpret(np.array([np.sin(a), np.cos(a)]), "analog_cont").position == pytest.approx(pos, abs=1e-6)
    s = neural.interpret(np.array([np.cos(np.radians(90)), np.sin(np.radians(90))]), "analog_cont", swap_sincos=True)
    assert s.position == pytest.approx(2.5)
    assert neural.interpret(np.array([0.1, 0.1]), "analog_cont").confidence < 0.2         # a short vector: the model is not sure
    with pytest.raises(ValueError, match="gives 100 values"):
        neural.interpret(np.zeros(11), "class100")
    assert [neural.guess_type(k) for k in (11, 100, 10, 2, 7)] == ["class11", "class100", "digit_cont", "analog_cont", ""]


def test_scores_that_are_probabilities_are_not_softmaxed_again():
    p = np.array([0.7, 0.2, 0.1])
    assert np.allclose(neural.softmax(p), p)
    assert neural.softmax(np.array([2.0, 0.0, -2.0])).sum() == pytest.approx(1.0)


# --------------------------------------------------------------------------------------------------------------------------------- the decoders
@pytest.mark.parametrize("fmt", FORMATS)
def test_neural_digits_read_a_class11_model(class11_models, fmt):
    for text in ("1234", "0907", "5678"):
        r = create_decoder("neural_digits", model=str(class11_models[fmt]), cells=4).decode(patch_of(wheels([int(c) for c in text]), noise=4.0))
        assert r.valid and r.text == text and r.values[""] == float(text), (text, r.text, r.message)
        assert [c["label"] for c in r.extra["cells"]] == list(text) and r.extra["type"] == "class11" and r.confidence > 0.9
    r = create_decoder("neural_digits", model=str(class11_models[fmt]), cells=4, decimals=2).decode(patch_of(wheels([1, 2, 3, 4])))
    assert r.text == "12.34" and r.values[""] == pytest.approx(12.34)


def test_a_digit_the_model_calls_n_makes_the_reading_invalid_and_says_which(class11_models):
    img = wheels([4, 4, 4]).copy()
    img[:, 20:40] = 128                                                              # the middle cell shows nothing
    r = create_decoder("neural_digits", model=str(class11_models["onnx"]), cells=3).decode(patch_of(img))
    assert not r.valid and r.values[""] is None and r.text == "4?4" and "digit 2 not recognised" in r.message


def test_a_weak_digit_is_not_accepted(class11_models):
    noisy = patch_of(wheels([1, 2, 3, 4]), noise=70.0)
    r = create_decoder("neural_digits", model=str(class11_models["onnx"]), cells=4, min_confidence=0.999999).decode(noisy)
    assert not r.valid and "is unclear" in r.message and r.confidence < 0.999999


@pytest.mark.parametrize("fmt", FORMATS)
def test_rolling_wheels_of_a_class100_model_are_combined_with_the_carries(class100_models, fmt):
    d = create_decoder("neural_digits", model=str(class100_models[fmt]), cells=2, interpolate=True)
    r = d.decode(patch_of(wheels([4.7, 9.7])))                                       # the tens wheel is on its way to 5 because the units are on their way to 0
    assert r.valid and r.values[""] == pytest.approx(49.7, abs=0.11) and r.text == "50", (r.text, r.values, r.message)
    r = create_decoder("neural_digits", model=str(class100_models[fmt]), cells=3).decode(patch_of(wheels([1.0, 2.0, 3.0])))
    assert r.valid and r.values[""] == 123.0 and r.text == "123"
    assert r.extra["type"] == "class100"


@pytest.mark.parametrize("fmt", FORMATS)
def test_neural_dials_combine_the_pointers_of_a_meter(pointer_models, fmt):
    positions = [1.234, 2.34, 3.4, 4.0]                                              # the dials of a water meter showing 0.1234 (each turns ten times as fast as the one before)
    img = np.concatenate([M.pointer_image(p * 36.0) for p in positions], axis=1)
    r = create_decoder("neural_dials", model=str(pointer_models[fmt]), cells=4, interpolate=True).decode(patch_of(img, noise=3.0))
    assert r.valid and r.text == "0.1234" and r.values[""] == pytest.approx(0.1234, abs=0.0002), (r.text, r.values, r.message)
    assert r.extra["type"] == "analog_cont" and len(r.extra["cells"]) == 4


def test_a_pointer_between_the_numbers_does_not_change_the_digit_before_it(pointer_models):
    d = create_decoder("neural_dials", model=str(pointer_models["onnx"]), cells=3)
    for tenths in (0, 1, 9, 10, 55, 99, 100, 501, 999):                               # counts of 0.001 shown by three dials
        s = f"{tenths:03d}"
        pos = [float(s[0]) + int(s[1:]) / 100.0, float(s[1]) + int(s[2]) / 10.0, float(s[2])]
        img = np.concatenate([M.pointer_image(p * 36.0) for p in pos], axis=1)
        r = d.decode(patch_of(img))
        assert r.valid and r.text == f"0.{s}", (s, r.text, r.message)


def test_the_decoders_say_what_is_wrong_instead_of_failing(class11_models, tmp_path):
    img = patch_of(wheels([1, 2]))
    assert "choose the model file" in create_decoder("neural_dials", cells=2).decode(img).message              # (the digits have a model of their own, the dials have none)
    assert "does not exist" in create_decoder("neural_digits", model=str(tmp_path / "x.onnx"), cells=2).decode(img).message
    d = create_decoder("neural_digits", model=str(class11_models["onnx"]), model_type="class100", cells=2).decode(img)
    assert not d.valid and "class100 model gives 100 values" in d.message
    seven = M.write_onnx_classifier(tmp_path / "seven.onnx", np.zeros((7, 32 * 20 * 3), np.float32), np.zeros(7, np.float32), 32, 20)
    odd = create_decoder("neural_digits", model=str(seven), cells=2).decode(img)
    assert not odd.valid and "gives 7 values" in odd.message and "choose its model type" in odd.message
    with pytest.raises(ParamError, match="decimals"):
        create_decoder("neural_digits", cells=2, decimals=3)
    with pytest.raises(ParamError, match="no setting"):
        create_decoder("neural_dials", decimals=1)                                    # (the dials are all decimals: there is nothing to choose)


def test_the_neural_decoders_are_described_for_the_panel_and_for_scripts():
    for kind in ("neural_digits", "neural_dials"):
        info = decoder_class(kind).info()
        assert info["available"] is True and info["teaches"] is False
        by_name = {p["name"]: p for p in info["params"]}
        assert by_name["model"]["type"] == "path" and by_name["model"]["choices"] == ["*.tflite", "*.onnx"]
        assert by_name["model_type"]["choices"] == list(neural.MODEL_TYPES) and by_name["input_range"]["advanced"]
        assert [o["key"] for o in info["outputs"]] == ["", "text"]
    assert decoder_class("neural_dials").resolve_params({})["coupling"] == "continuous"
    assert decoder_class("neural_digits").resolve_params({})["coupling"] == "step"
    assert decoder_class("neural_digits").resolve_params({})["cells"] == 0 and decoder_class("neural_digits").resolve_params({})["model"] == ""


def test_without_any_model_runtime_the_decoders_say_so(monkeypatch):
    monkeypatch.setattr(neural, "runtimes_available", lambda: {"onnx": (False, "install onnxruntime"), "tflite": (False, "install ai-edge-litert")})
    ok, why = decoder_class("neural_dials").availability()
    assert not ok and "onnxruntime" in why and "ai-edge-litert" in why
    assert decoder_class("neural_digits").availability() == (True, "")                  # (the digits run on the built-in model, which needs numpy only)


# ------------------------------------------------------------------------------------------------------------------------------- the pipeline
def test_a_neural_region_reads_the_counter_of_the_virtual_panel_through_the_whole_pipeline(tmp_path):
    """The templates are cut from the pictures the pipeline itself makes of the panel (warped, blurred, lit unevenly), so that the model is a classifier of what the
    decoder will really see; then the region reads the counter as it counts."""
    board = S.DemoBoard(mux=False)
    view = S.CameraView(board, (640, 400), noise=0.5)
    regions = S.demo_regions()
    probe = ProbeConfig(quad=[list(p) for p in S.CAMERA_QUAD], plane=[640, 400])
    probe.add_roi("counter", regions["counter"], "rolling_counter", {"wheels": 6})
    pipe = Pipeline(probe)
    pipe.warmup = False
    seen = {d: [] for d in range(10)}
    for text in ("012345", "678901", "234567", "890123"):
        board.fixed = {"counter": [int(c) for c in text]}
        pipe.reset()
        res = pipe.process(view.frame(0.0, 0), t_ns=1, debug=True)
        patch = res.results[probe.roi("counter").id].patch
        for ch, (x0, x1) in zip(text, equal_cells(patch.shape[1], 6)):
            seen[int(ch)].append(imageops.resize(patch.mean_rgb[:, x0:x1 + 1], 32, 20))
    templates = np.stack([np.mean(seen[d], axis=0) for d in range(10)] + [np.full((32, 20, 3), 128, np.float32)])
    w, b = M.template_classifier(templates, scale=0.05)
    model = write("onnx", tmp_path / "panel-digits.onnx", w, b, 32, 20)

    board.fixed = {}
    cfg = ProbeConfig(quad=probe.quad, plane=probe.plane)
    cfg.add_roi("count", regions["counter"], "neural_digits", {"model": str(model), "cells": 6}, smoothing="none")        # (the default median would lag behind the jumps of this test)
    pipe = Pipeline(cfg)
    pipe.warmup = False
    for k, t in enumerate((0.0, 4.0, 11.0, 40.0, 123.0)):
        res = pipe.process(view.frame(t, k), t_ns=int(t * 1e9) + 1)
        prop = res.properties["count"]
        assert prop.valid and prop.value == float(board.state(t)["count"]), (t, prop.text, prop.message)
        assert prop.text == f"{board.state(t)['count']:06d}"
        assert res.properties["count.text"].value == prop.text


# ---------------------------------------------------------------------------------------------------------------------- scripts and the card
def test_a_script_asks_about_models_and_reads_a_picture_with_a_neural_region(host, class11_models, tmp_path):
    from app.scripting import install_module
    from app.scripting.runtime import ScriptError
    ap = install_module()
    runtimes = ap.vision.model_info()
    assert set(runtimes) == {"onnx", "tflite"} and runtimes["onnx"]["available"] is True and "why" in runtimes["tflite"]
    info = ap.vision.model_info(str(class11_models["onnx"]))
    assert (info["type"], info["outputs"], info["height"], info["width"], info["format"]) == ("class11", 11, 32, 20, "onnx")
    with pytest.raises(ScriptError, match="does not exist"):
        ap.vision.model_info(str(tmp_path / "nope.onnx"))
    assert {"neural_digits", "neural_dials"} <= {d["kind"] for d in ap.vision.decoders()}
    cfg = ProbeConfig()
    cfg.quad, cfg.plane = None, [80, 32]
    cfg.add_roi("count", [0, 0, 1, 1], "neural_digits", {"model": str(class11_models["onnx"]), "cells": 4}, smoothing="none")
    out = ap.vision.analyse(wheels([4, 0, 7, 2]), cfg.to_dict())
    assert out["error"] == "" and out["properties"]["count"]["value"] == 4072.0 and out["properties"]["count.text"]["value"] == "4072"


def test_the_card_offers_a_browse_button_for_the_model_file(app, monkeypatch):
    pytest.importorskip("PyQt6")
    from PyQt6 import QtWidgets
    from app.ui.panels.luxprobe_forms import ParamForm
    cls = decoder_class("neural_dials")
    form = ParamForm(cls.schema(), cls.resolve_params({"model": "C:/models/ana.onnx"}))
    heard = []
    form.changed.connect(lambda: heard.append(1))
    assert form.values()["model"] == "C:/models/ana.onnx"
    buttons = form.findChildren(QtWidgets.QToolButton)
    assert len(buttons) == 1 and buttons[0].toolTip() == "Choose the file"
    asked = {}

    def fake_dialog(parent, caption, start, flt):
        asked.update(caption=caption, start=start, flt=flt)
        return "D:/models/ana-cont.tflite", ""
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(fake_dialog))
    buttons[0].click()
    assert form.values()["model"] == "D:/models/ana-cont.tflite" and heard
    assert asked["start"] == "C:/models/ana.onnx" and "*.tflite *.onnx" in asked["flt"]
