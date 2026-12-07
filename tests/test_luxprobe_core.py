"""LuxProbe core (app/luxprobe): image operations, the perspective warp, the profile, accumulation, smoothing and the decoder registry.
None of it needs Qt (the first test checks that it never imports it)."""
import json
import os
import subprocess
import sys
from pathlib import Path

import numpy as np
import pytest

from app.luxprobe import (ArraySource, ConfigError, Decoder, Output, Param, ParamError, ProbeConfig, Roi, accumulate, create_decoder, decoder_infos,
                          decoder_kinds, geometry, imageops, list_cameras, load_plugins, register_decoder, slug, smoothing, source_kinds, synthetic)
from app.luxprobe.decoders import base as decoders_base

ROOT = Path(__file__).resolve().parent.parent


def test_the_core_never_imports_qt():
    code = ("import sys; import app.luxprobe, app.luxprobe.synthetic, app.luxprobe.pipeline; "
            "bad = sorted(m for m in sys.modules if m.startswith(('PyQt', 'PySide'))); assert not bad, bad")
    done = subprocess.run([sys.executable, "-c", code], cwd=str(ROOT), env=dict(os.environ, PYTHONPATH=str(ROOT)), capture_output=True, text=True)
    assert done.returncode == 0, done.stderr


# ------------------------------------------------------------------------------------------------------------------- image operations
def test_resize_averages_when_shrinking_and_interpolates_when_enlarging():
    a = np.tile(np.array([[0.0, 100.0]], np.float32), (4, 2))                 # columns 0, 100, 0, 100
    small = imageops.resize(a, 2, 2)
    assert np.allclose(small, 50.0)
    ramp = np.tile(np.linspace(0, 100, 5, dtype=np.float32), (3, 1))
    big = imageops.resize(ramp, 3, 10)
    assert big.shape == (3, 10) and np.all(np.diff(big[0]) >= -1e-4) and abs(big[0, 0]) < 15 and abs(big[0, -1] - 100) < 15
    assert np.allclose(imageops.resize(np.full((5, 7), 3.0, np.float32), 9, 4), 3.0, atol=1e-4)
    rgb = np.zeros((4, 4, 3), np.float32)
    rgb[..., 1] = 8
    assert imageops.resize(rgb, 2, 2).shape == (2, 2, 3)


def test_box_blur_matches_a_direct_computation():
    rng = np.random.default_rng(3)
    a = rng.uniform(0, 255, (9, 11)).astype(np.float32)
    got = imageops.box_blur(a, 2)
    pad = np.pad(a, 2, mode="edge")
    want = np.array([[pad[y:y + 5, x:x + 5].mean() for x in range(11)] for y in range(9)])
    assert np.allclose(got, want, atol=1e-3)
    assert np.allclose(imageops.box_blur(a, 0), a)
    assert imageops.box_blur(np.ones((6, 6, 3), np.float32), 1).shape == (6, 6, 3)


def test_the_sampling_plan_is_the_same_as_sampling_directly():
    rng = np.random.default_rng(1)
    img = rng.integers(0, 255, (20, 30, 3), dtype=np.uint8)
    x, y = rng.uniform(0, 30, (5, 7)), rng.uniform(0, 20, (5, 7))
    plan = imageops.bilinear_plan(20, 30, x, y)
    assert np.allclose(imageops.sample_plan(img, plan), imageops.sample_bilinear(img, x, y))
    centre = imageops.sample_bilinear(img, np.array([3.5]), np.array([2.5]))                     # the middle of pixel (3, 2)
    assert np.allclose(centre[0], img[2, 3])
    with pytest.raises(ValueError):
        imageops.sample_plan(img[:10], plan)


def test_otsu_splits_two_levels_and_reports_how_far_apart_they_are():
    v = np.concatenate([np.full(300, 40.0), np.full(100, 200.0)]) + np.random.default_rng(0).normal(0, 2, 400)
    t, sep = imageops.otsu(v)
    assert 60 < t < 180 and abs(sep - 160) < 6
    assert imageops.otsu(np.full(50, 7.0)) == (7.0, 0.0)


def test_the_background_plane_is_removed_and_the_foreground_stays():
    h, w = 60, 120
    yy, xx = np.mgrid[0:h, 0:w]
    ramp = 30 + 0.6 * xx + 0.4 * yy                                              # a gradient of light of 100 grey levels
    img = ramp.astype(np.float32)
    img[20:40, 30:50] += 90                                                      # a lit block
    flat = imageops.flatten_background(img, +1)
    assert abs(float(np.median(flat))) < 3.0 and flat[20:40, 30:50].mean() > 70
    dark = imageops.flatten_background(255 - img, -1)
    assert dark[20:40, 30:50].mean() > 70


def test_a_reflection_of_any_smooth_shape_is_taken_away_from_the_foreground():
    h, w = 80, 160
    yy, xx = np.mgrid[0:h, 0:w]
    glow = 60 * np.exp(-((xx - 60) ** 2 + (yy - 40) ** 2) / (2 * 25.0 ** 2))               # a round reflection: no plane fits it
    img = (50 + glow).astype(np.float32)
    ink = np.zeros((h, w), bool)
    ink[30:36, 20:140] = True
    img[ink] -= 50                                                                          # thin dark strokes
    flat = imageops.flatten_local(img, -1)
    assert abs(float(np.median(flat))) < 4 and flat[ink].mean() > 35
    active, info = imageops.binarise(img, "dark")
    assert (active & ink).sum() / ink.sum() > 0.9 and (active & ~ink).sum() / (~ink).sum() < 0.03
    lit = (50 + glow).astype(np.float32)
    lit[ink] += 110
    active, _ = imageops.binarise(lit, "bright")                                            # (a lit reflection on a lit display is as bright as a segment: the strokes are found, the haze may stay)
    assert (active & ink).sum() / ink.sum() > 0.9


def test_binarise_finds_lit_segments_and_says_nothing_for_a_blank_or_noisy_region():
    rng = np.random.default_rng(5)
    h, w = 50, 100
    yy, xx = np.mgrid[0:h, 0:w]
    g = (40 + 0.5 * xx).astype(np.float32) + rng.normal(0, 3, (h, w)).astype(np.float32)
    want = np.zeros((h, w), bool)
    want[10:20, 10:70] = True
    want[30:40, 40:90] = True
    g[want] += 110
    active, info = imageops.binarise(g, "bright")
    assert (active & want).sum() / want.sum() > 0.95 and (active & ~want).sum() / (~want).sum() < 0.02 and info["contrast"] > 80
    blank, binfo = imageops.binarise(40 + rng.normal(0, 3, (h, w)).astype(np.float32), "bright")
    assert not blank.any() and binfo["contrast"] < 16
    ink, _ = imageops.binarise(255 - g, "dark")
    assert (ink & want).sum() / want.sum() > 0.95
    fixed, finfo = imageops.binarise(g, "bright", "fixed", level=150.0)
    assert fixed.any() and finfo["threshold"] == 150.0
    local, _ = imageops.binarise(g, "bright", "sauvola")
    assert (local & want).sum() / want.sum() > 0.8


def test_a_reflection_is_saturated_white_a_lit_colour_is_not():
    img = np.full((30, 30, 3), 90, np.uint8)
    img[5:12, 5:12] = 255                                                        # a white reflection
    img[20:26, 20:26] = (255, 40, 30)                                            # a red lamp
    m = imageops.glare_mask(img, grow=0)
    assert m[8, 8] and not m[22, 22] and not m[15, 15]
    filled = imageops.fill_masked(img[..., 0].astype(np.float32), m)
    assert abs(float(filled[8, 8]) - 90.0) < 1 and imageops.fill_masked(filled, np.zeros_like(m)) is filled


def test_hsv_of_the_primary_colours():
    px = np.array([[[255, 0, 0], [0, 255, 0], [0, 0, 255], [255, 255, 255], [0, 0, 0]]], np.uint8)
    h, s, v = imageops.rgb_to_hsv(px)
    assert np.allclose(h[0, :3], [0, 120, 240]) and np.allclose(s[0], [1, 1, 1, 0, 0]) and np.allclose(v[0], [1, 1, 1, 1, 0])
    assert imageops.as_rgb(np.zeros((4, 5))).shape == (4, 5, 3) and imageops.as_rgb(np.zeros((4, 5, 4), np.uint8)).shape == (4, 5, 3)
    assert imageops.as_rgb(np.full((2, 2), 0.5)).max() in (127, 128)
    with pytest.raises(ValueError):
        imageops.as_rgb(np.zeros((2, 2, 2)))


def test_the_opencv_backend_is_optional():
    assert imageops.use_opencv(False) is False and imageops.backend() == "numpy"
    have = imageops.use_opencv(True)
    try:
        assert imageops.backend() == ("opencv" if have else "numpy")
        if have:                                                                 # (only where OpenCV is installed: it must agree with numpy)
            frame = np.random.default_rng(2).integers(0, 255, (40, 60, 3), dtype=np.uint8)
            h = geometry.plane_to_frame([(5, 5), (55, 8), (52, 35), (8, 33)], 50, 30)
            with_cv = geometry.warp_patch(frame, h, 5, 4, 30, 20, 30, 20)
            imageops.use_opencv(False)
            geometry._PLANS.clear()
            plain = geometry.warp_patch(frame, h, 5, 4, 30, 20, 30, 20)
            assert np.abs(with_cv.astype(int) - plain.astype(int)).mean() < 3
    finally:
        imageops.use_opencv(False)


# ------------------------------------------------------------------------------------------------------------------------------ geometry
def test_a_homography_maps_the_four_points_and_a_degenerate_one_is_refused():
    src = [(0, 0), (10, 0), (10, 5), (0, 5)]
    dst = [(2, 3), (40, 6), (38, 30), (4, 24)]
    h = geometry.homography(src, dst)
    u, v = geometry.apply(h, np.array([p[0] for p in src]), np.array([p[1] for p in src]))
    assert np.allclose(u, [p[0] for p in dst]) and np.allclose(v, [p[1] for p in dst])
    with pytest.raises(geometry.GeometryError):
        geometry.homography(src, [(0, 0), (1, 1), (2, 2), (3, 3)])
    with pytest.raises(geometry.GeometryError):
        geometry.homography(src[:3], dst[:3])


def test_a_quad_is_ordered_checked_and_measured():
    messy = [(90, 80), (10, 10), (10, 80), (90, 10)]
    assert geometry.order_quad(messy) == [(10.0, 10.0), (90.0, 10.0), (90.0, 80.0), (10.0, 80.0)]
    assert geometry.quad_is_valid([(0, 0), (10, 0), (10, 10), (0, 10)])
    assert not geometry.quad_is_valid([(0, 0), (10, 10), (10, 0), (0, 10)])          # a bow tie
    assert not geometry.quad_is_valid([(0, 0), (5, 0), (10, 0), (0, 0)])
    assert geometry.quad_size([(0, 0), (20, 0), (20, 10), (0, 10)]) == (20.0, 10.0)
    with pytest.raises(geometry.GeometryError):
        geometry.plane_to_frame([(0, 0), (10, 10), (10, 0), (0, 10)], 10, 10)


def test_warping_a_photographed_panel_gives_the_panel_back():
    board = synthetic.DemoBoard(mux=False)
    flat = board.render(3.0)
    view = synthetic.CameraView(board, (640, 400), noise=0.0)
    frame = view.frame(3.0)
    pts = [(x * 640, y * 400) for x, y in synthetic.CAMERA_QUAD]
    h = geometry.plane_to_frame(pts, 960, 600)
    back = geometry.warp_patch(frame, h, 0, 0, 960, 600, 480, 300)
    ref = imageops.resize(flat.astype(np.float32).mean(axis=2), 300, 480)
    got = back.astype(np.float32).mean(axis=2)
    inner = (slice(10, 290), slice(10, 470))
    corr = np.corrcoef(ref[inner].ravel(), got[inner].ravel())[0, 1]
    assert corr > 0.9, corr


# ------------------------------------------------------------------------------------------------------------------------------- profile
def test_a_profile_round_trips_through_a_file(tmp_path):
    cfg = synthetic.demo_config()
    path = cfg.save(tmp_path / "x.luxprobe.json")
    again = ProbeConfig.load(path)
    assert again.to_dict() == cfg.to_dict() and [r.name for r in again.rois] == [r.name for r in cfg.rois]
    assert json.loads(path.read_text())["luxprobe"] == 1 and cfg.copy().to_dict() == cfg.to_dict()


def test_a_profile_that_cannot_be_used_says_which_region_and_setting():
    cfg = ProbeConfig()
    cfg.add_roi("a", [0.1, 0.1, 0.3, 0.2], "seven_segment", {"digits": 4})
    with pytest.raises(ConfigError, match="already a region called 'a'"):
        cfg.add_roi("a", [0.5, 0.5, 0.2, 0.2])
    with pytest.raises(ConfigError, match="inside the plane"):
        cfg.add_roi("b", [0.9, 0.9, 0.5, 0.5])
    with pytest.raises(ConfigError, match="digits must be at most"):
        cfg.add_roi("c", [0.1, 0.5, 0.2, 0.2], "seven_segment", {"digits": 99})
    with pytest.raises(ConfigError, match="has no setting nope"):
        cfg.add_roi("d", [0.1, 0.5, 0.2, 0.2], "seven_segment", {"nope": 1})
    with pytest.raises(ConfigError, match="polarity must be one of"):
        cfg.add_roi("e", [0.1, 0.5, 0.2, 0.2], polarity="sideways")
    with pytest.raises(ConfigError, match="no region 'zzz'"):
        cfg.roi("zzz")
    with pytest.raises(ConfigError, match="unknown setting"):
        ProbeConfig.from_dict({"rois": [{"name": "x", "rect": [0, 0, 0.1, 0.1], "colour": "red"}]})
    with pytest.raises(ConfigError, match="convex"):
        ProbeConfig.from_dict({"quad": [[0, 0], [1, 1], [1, 0], [0, 1]]})
    with pytest.raises(ConfigError, match="version 9"):
        ProbeConfig.from_dict({"luxprobe": 9})
    with pytest.raises(ConfigError, match="process_hz"):
        ProbeConfig.from_dict({"process_hz": 1000})
    assert [r.name for r in cfg.rois] == ["a"]


def test_regions_are_found_by_name_key_or_id_and_names_stay_unique():
    cfg = ProbeConfig()
    r = cfg.add_roi("Pressure 1", [0.1, 0.1, 0.2, 0.2], "dial")
    assert cfg.roi("Pressure 1") is r and cfg.roi(r.id) is r and cfg.roi("Pressure_1") is r
    assert slug("a.b c") == "a_b_c" and slug("   ") == "roi" and r.key == "Pressure_1"
    assert cfg.unique_name("Pressure 1") == "Pressure 1 2" and cfg.unique_name("Free") == "Free"
    cfg.remove_roi("Pressure 1")
    assert not cfg.rois


def test_the_plane_takes_its_size_from_the_corners_or_from_the_profile():
    cfg = ProbeConfig(quad=[[0.1, 0.1], [0.9, 0.1], [0.9, 0.9], [0.1, 0.9]])
    assert cfg.plane_size(1000, 500) == (800, 400)
    cfg.plane_max_px = 400
    assert cfg.plane_size(1000, 500) == (400, 200)
    cfg.plane = [640, 480]
    assert cfg.plane_size(1000, 500) == (640, 480)
    assert ProbeConfig().plane_size(320, 240) == (320, 240)
    r = Roi("x", [0.0, 0.0, 0.5, 0.5])
    cfg.patch_max_px = 100
    assert cfg.patch_size(r, 640, 480) == (100, 75)
    assert cfg.roi_plane_rect(r, 640, 480) == (0.0, 0.0, 320.0, 240.0)
    cfg.plane = None
    assert len(cfg.quad_px(100, 50)) == 4 and cfg.homography(1000, 500).shape == (3, 3)


# ----------------------------------------------------------------------------------------------------------------------- accumulation
def _fed(mode, frames, window=10.0, dark=False):
    acc = accumulate.Accumulator()
    for i, g in enumerate(frames):
        rgb = np.repeat(np.asarray(g, np.uint8)[:, :, None], 3, axis=2)
        acc.push(i * 0.1, rgb, np.asarray(g, np.float32))
        acc.trim(window)
    return acc.result(mode, 0.3, dark)


def test_the_accumulator_holds_the_brightest_the_darkest_or_the_mean():
    a = np.array([[0, 200], [0, 0]], np.uint8)
    b = np.array([[0, 0], [100, 0]], np.uint8)
    assert np.array_equal(_fed("max", [a, b])[0], [[0, 200], [100, 0]])
    assert np.array_equal(_fed("min", [a, b])[0], [[0, 0], [0, 0]])
    assert np.allclose(_fed("mean", [a, b])[0], [[0, 100], [50, 0]])
    assert np.array_equal(_fed("none", [a, b])[0], b)
    acc = accumulate.Accumulator()                                               # (the held peak is a running state: asked for with every frame, as the pipeline does)
    for i, g in enumerate([a, b]):
        acc.push(i * 0.1, np.repeat(g[:, :, None], 3, axis=2), g.astype(np.float32))
        held, colour = acc.result("decay", 0.3)
    assert held[0, 1] > 0 and held[1, 0] == 100 and colour.shape == (2, 2, 3)
    ink = accumulate.Accumulator()
    for i, g in enumerate([255 - a, 255 - b]):
        ink.push(i * 0.1, np.repeat(g[:, :, None], 3, axis=2), g.astype(np.float32))
        held_dark, _c = ink.result("decay", 0.3, dark=True)
    assert held_dark[0, 1] < 255 and held_dark[1, 0] == 155


def test_old_frames_leave_the_window_and_a_resized_region_starts_again():
    acc = accumulate.Accumulator()
    for i in range(20):
        acc.push(i * 0.1, np.zeros((3, 3, 3), np.uint8), np.full((3, 3), float(i), np.float32))
        acc.trim(0.35)
    assert 3 <= len(acc) <= 5 and acc.result("max")[0].max() == 19
    acc.push(3.0, np.zeros((4, 4, 3), np.uint8), np.zeros((4, 4), np.float32))
    assert len(acc) == 1
    acc.reset()
    assert len(acc) == 0
    capped = accumulate.Accumulator(max_frames=3)
    for i in range(10):
        capped.push(i, np.zeros((2, 2, 3), np.uint8), np.zeros((2, 2), np.float32))
    assert len(capped) == 3


def test_the_period_of_a_flicker_is_found_and_a_steady_lamp_has_none():
    t = np.arange(0, 4.0, 0.05)
    flicker = 100 + 80 * (np.sin(2 * np.pi * t / 0.4) > 0)
    assert abs(accumulate.estimate_period(t, flicker) - 0.4) < 0.06
    assert accumulate.estimate_period(t, np.full_like(t, 100.0)) is None
    assert accumulate.estimate_period(t[:5], flicker[:5]) is None
    noisy = 100 + np.random.default_rng(1).normal(0, 1, len(t))
    assert accumulate.estimate_period(t, noisy) is None


def test_the_polarity_follows_the_minority_of_pixels_and_keeps_its_mind_for_a_blank_region():
    lit = np.full((30, 60), 20.0, np.float32)
    lit[10:15, 5:50] = 220
    tracker = accumulate.PolarityTracker()
    assert tracker.update(lit) == "bright"
    ink = np.full((30, 60), 230.0, np.float32)
    ink[10:15, 5:50] = 20
    other = accumulate.PolarityTracker()
    for _ in range(4):
        other.update(ink)
    assert other.state == "dark"
    other.update(np.full((30, 60), 230.0, np.float32))
    assert other.state == "dark"
    assert accumulate.PolarityTracker("dark").state == "dark" and accumulate.PolarityTracker("auto").state == "bright"


# -------------------------------------------------------------------------------------------------------------------------- smoothing
def test_filters_take_a_median_a_vote_or_wait_for_a_value_to_repeat():
    med = smoothing.ValueFilter("median", 3)
    assert [med.update(v) for v in (1.0, 100.0, 2.0, 3.0)] == [1.0, 50.5, 2.0, 3.0]
    vote = smoothing.ValueFilter("mode", 3)
    assert [vote.update(v) for v in ("on", "on", "off", "on", "off", "off")] == ["on", "on", "on", "on", "off", "off"]
    deb = smoothing.ValueFilter("hysteresis", 3)
    assert [deb.update(v) for v in ("a", "b", "a", "b", "b", "b", "c")] == ["a", "a", "a", "a", "a", "b", "b"]
    none = smoothing.ValueFilter("none", 5)
    assert none.update(4.0) == 4.0 and none.update(None) == 4.0
    assert med.update(None) == 3.0
    med.reset()
    assert med.update(None) is None
    with pytest.raises(ValueError):
        smoothing.ValueFilter("bogus")
    assert smoothing.default_kind("number") == "median" and smoothing.default_kind("enum") == "mode"
    assert smoothing.make_filter("auto", 3, "number").kind == "median" and smoothing.make_filter("none", 3, "text").kind == "none"


# --------------------------------------------------------------------------------------------------------------- the plugin contract
def test_the_built_in_decoders_describe_themselves_as_json():
    assert {"seven_segment", "fourteen_segment", "lcd_text", "led", "rolling_counter", "dial", "clock", "neural_digits", "neural_dials"} <= set(decoder_kinds())
    infos = decoder_infos()
    json.dumps(infos)                                                            # (the panel, scripts and the control API all take it as JSON)
    for info in infos:
        assert info["label"] and info["description"] and info["outputs"][0]["key"] == ""
        for p in info["params"]:
            assert p["name"] and p["type"] in ("int", "float", "bool", "choice", "text", "point", "list", "path", "json")
    teachers = {i["kind"] for i in infos if i["teach_actions"]}
    assert teachers == {"led", "dial", "lcd_text", "rolling_counter"}


def test_settings_are_checked_against_the_schema():
    d = create_decoder("seven_segment", digits=6, decimals=2)
    assert d.params["digits"] == 6 and d.params["charset"] == "digits"
    with pytest.raises(ParamError, match="digits must be at least 1"):
        create_decoder("seven_segment", digits=0)
    with pytest.raises(ParamError, match="charset must be one of"):
        create_decoder("seven_segment", charset="klingon")
    with pytest.raises(ParamError, match="has no setting"):
        create_decoder("led", digits=4)
    with pytest.raises(ParamError, match="there is no decoder 'nope'"):
        create_decoder("nope")
    with pytest.raises(ParamError, match="must be more than min_angle"):
        create_decoder("dial", min_angle=10, max_angle=5)
    with pytest.raises(ParamError, match="logarithmic"):
        create_decoder("dial", scale="log", min_value=0)
    p = Param("x", "float", 1.0, min=0, max=2)
    assert p.coerce("1.5") == 1.5 and Param("b", "bool", False).coerce("yes") is True and Param("l", "list", []).coerce(["1", 2]) == [1.0, 2.0]
    with pytest.raises(ParamError):
        p.coerce("abc")
    with pytest.raises(ParamError):
        Param("pt", "point", [0, 0]).coerce([1])


def test_a_decoder_is_a_few_lines_and_registers_itself():
    @register_decoder
    class Brightness(Decoder):
        kind = "test_brightness"
        label = "Test brightness"
        params = (Param("scale", "float", 1.0),)
        outputs = (Output("", "number", "lux"),)

        def decode(self, patch):
            from app.luxprobe import Reading
            return Reading(values={"": float(patch.gray.mean()) * self.params["scale"]}, confidence=1.0, valid=True)

    try:
        assert "test_brightness" in decoder_kinds()
        cfg = ProbeConfig(plane=[40, 20])
        cfg.add_roi("lux", [0.0, 0.0, 1.0, 1.0], "test_brightness", {"scale": 2.0}, unit="lux")
        from app.luxprobe import Pipeline
        pipe = Pipeline(cfg)
        pipe.warmup = False
        res = pipe.process(np.full((20, 40, 3), 50, np.uint8))
        assert abs(res.properties["lux"].value - 100.0) < 1 and res.properties["lux"].unit == "lux"
        with pytest.raises(ValueError, match="primary output"):
            register_decoder(type("Bad", (Decoder,), {"kind": "bad_one", "decode": lambda s, p: None, "outputs": (Output("x", "number"),)}))
        with pytest.raises(ValueError, match="declares a parameter twice"):
            register_decoder(type("Bad2", (Decoder,), {"kind": "bad_two", "decode": lambda s, p: None, "params": (Param("a", "int", 1), Param("a", "int", 2))}))
        with pytest.raises(ValueError, match="needs a kind"):
            register_decoder(type("Bad3", (Decoder,), {"kind": "", "decode": lambda s, p: None}))
    finally:
        decoders_base._REGISTRY.pop("test_brightness", None)
    assert "test_brightness" not in decoder_kinds()


def test_decoder_plugins_are_loaded_from_a_folder_and_a_broken_one_is_reported(tmp_path):
    (tmp_path / "good.py").write_text(
        "from app.luxprobe import Decoder, Output, Reading, register_decoder\n"
        "@register_decoder\n"
        "class Plugged(Decoder):\n"
        "    kind = 'test_plugged'\n    label = 'Plugged'\n    outputs = (Output('', 'number'),)\n"
        "    def decode(self, patch):\n        return Reading(values={'': 1.0}, valid=True, confidence=1.0)\n", encoding="utf-8")
    (tmp_path / "broken.py").write_text("raise RuntimeError('boom')\n", encoding="utf-8")
    try:
        loaded = load_plugins(tmp_path)
        assert "good.py" in loaded and any(x.startswith("broken.py: boom") for x in loaded)
        assert "test_plugged" in decoder_kinds()
        assert load_plugins(tmp_path / "missing") is not None
    finally:
        decoders_base._REGISTRY.pop("test_plugged", None)
        for name in ("luxprobe_plugin_good", "luxprobe_plugin_broken"):
            sys.modules.pop(name, None)


def test_frame_sources_are_registered_and_the_array_source_serves_pictures():
    assert {"array", "synthetic"} <= set(source_kinds())
    img = np.zeros((6, 8, 3), np.uint8)
    src = ArraySource(frames=[img, img + 1], loop=False)
    src.open()
    first, second = src.read(0.1), src.read(0.1)
    assert first.seq == 1 and second.seq == 2 and src.read(0.05) is None and src.size == (8, 6)
    src.push(img + 5)
    assert src.read(0.1).image[0, 0, 0] == 5
    assert any(c["kind"] == "synthetic" for c in list_cameras())
    with pytest.raises(Exception, match="no settings"):
        src.set_controls(exposure=1)
