"""Eye mask test (app/analysis/eye_mask.py): the presets and custom masks, point-in-polygon, hit ratio, pass / fail, the margin and the top / bottom
limits - on the synthetic NRZ eyes of test_eye.py, whose noise and jitter are known. No Qt, no hardware."""
import numpy as np
import pytest

from app.analysis import eye as E
from app.analysis import eye_mask as M
from test_eye import BR, FS, eye_of, nrz


# ===================================================================================================== masks
def test_the_mask_test_gives_the_same_answer_wherever_the_display_starts():
    frames = [nrz(400, seed=s, offset_ui=0.1 + 0.17 * s, noise=0.01, jitter_ui=0.01) for s in range(1, 6)]
    centred, plain = (E.EyeAccumulator(span=2, x_bins=120, y_bins=100, y_range=(-0.6, 1.9), centered=c) for c in (True, False))
    for acc in (centred, plain):
        for v in frames:
            acc.add_frame(v, FS, 0, BR)
    for name, scale in (("hexagon", 1.0), ("diamond", 1.0), ("rectangle", 1.5), ("hexagon", 3.0)):
        a, b = M.evaluate(centred, M.make(name, scale)), M.evaluate(plain, M.make(name, scale))
        assert (a.passed, a.hit_bins) == (b.passed, b.hit_bins) and a.hit_ratio == pytest.approx(b.hit_ratio) and a.margin_pct == pytest.approx(b.margin_pct, abs=0.5), (name, scale)


def test_the_presets_are_polygons_in_one_unit_interval_with_limits_and_scale_about_the_middle():
    for name, factory in M.PRESETS.items():
        mask = M.make(name)
        assert mask.name == name and len(mask.polygons) == 1 and mask.bottom == -0.3 and mask.top == 1.3 and mask.problems() == []
        assert all(0.0 < u < 1.0 and 0.0 < v < 1.0 for u, v in mask.polygons[0])
        assert M.make(factory()) == mask
    hexa = M.hexagon(x1=0.3, x2=0.15, height=0.6)
    assert hexa.polygons[0] == ((0.2, 0.5), (0.35, 0.8), (0.65, 0.8), (0.8, 0.5), (0.65, 0.2), (0.35, 0.2))
    half = M.make("hexagon", scale=0.5)
    assert half.polygons[0][0] == pytest.approx((0.35, 0.5)) and half.polygons[0][1] == pytest.approx((0.425, 0.65)) and half.top == 1.3
    assert M.make("RECTANGLE", width=0.4, height=0.2, top=None).polygons[0] == ((0.3, 0.4), (0.7, 0.4), (0.7, 0.6), (0.3, 0.6)) and M.make("rectangle", top=None).top is None
    assert M.make("diamond", width=0.2, height=0.4).polygons[0] == ((0.4, 0.5), (0.5, 0.7), (0.6, 0.5), (0.5, 0.3))


def test_a_mask_is_made_from_a_name_a_dict_or_a_list_of_polygons_and_bad_ones_say_why():
    tri = [(0.4, 0.4), (0.6, 0.4), (0.5, 0.6)]
    assert M.make([tri]).polygons == (tuple(tri),) and M.make([tri]).name == "custom" and M.make([tri], top=1.2, bottom=-0.2).top == 1.2
    d = M.make({"name": "mine", "polygons": [tri], "top": 1.2})
    assert d.name == "mine" and d.top == 1.2 and d.bottom is None and M.make(d, scale=2.0).polygons[0][0] == pytest.approx((0.3, 0.3))
    assert M.make({"polygons": [], "top": 1.3}).problems() == []                                 # (limits only)
    cases = (
        ("hexagone", {}, "unknown eye mask 'hexagone'; the presets are hexagon, diamond, rectangle"),
        ("hexagon", {"colour": 1}, "does not take"),
        ([[(0.1, 0.1), (0.2, 0.2)]], {}, "polygon 1 has 2 point"),
        ([[(0.1, 0.1, 0.3), (0.2, 0.2), (0.3, 0.1)]], {}, "a mask point is \\(u, level\\)"),
        ({"polygons": []}, {}, "nothing to test"),
        ({"polygons": [], "bottom": 1.0, "top": 0.5}, {}, "bottom limit"),
    )
    for mask, shape, text in cases:
        with pytest.raises(ValueError, match=text):
            M.make(mask, **shape)
    with pytest.raises(ValueError, match="scale of a mask"):
        M.make("hexagon", scale=0.0)


def test_points_are_inside_a_polygon_by_the_even_odd_rule_and_broadcast():
    square = ((0.2, 0.2), (0.8, 0.2), (0.8, 0.8), (0.2, 0.8))
    u, v = np.array([[0.5, 0.1, 0.9]]), np.array([[0.5], [0.1]])
    assert M.inside(square, u, v).tolist() == [[True, False, False], [False, False, False]]
    arrow = ((0.0, 0.0), (1.0, 0.0), (1.0, 1.0), (0.5, 0.4), (0.0, 1.0))                        # (concave: a notch from the top)
    assert M.inside(arrow, np.array([0.5, 0.5, 0.1]), np.array([0.8, 0.2, 0.8])).tolist() == [False, True, True]
    assert M.inside(square, 0.5, 0.5).shape == () and not M.inside(square, 5.0, 5.0)


# ===================================================================================================== the test
def test_a_clean_eye_passes_with_room_to_spare_and_a_closed_one_fails():
    acc = eye_of(noise=0.01, jitter_ui=0.01)
    r = M.evaluate(acc, M.make("hexagon"))
    assert r.passed and r.hit_ratio == 0.0 and r.hit_bins == 0 and 30 < r.margin_pct < 80 and r.mask == "hexagon" and r.samples > 0
    assert set(r.to_dict()) == {"mask", "passed", "hit_ratio", "hit_bins", "margin_pct", "samples"}
    bad = eye_of(noise=0.1, jitter_ui=0.03)
    f = M.evaluate(bad, M.make("hexagon"))
    assert not f.passed and f.hit_ratio > 0.001 and f.hit_bins > 0 and f.margin_pct == -100.0         # (the noise reaches the top / bottom limits)
    no_limits = M.evaluate(bad, M.make("hexagon", top=None, bottom=None))
    assert not no_limits.passed and no_limits.hit_ratio > 0 and -100.0 < no_limits.margin_pct < 0 and no_limits.hit_ratio <= f.hit_ratio


def test_a_bigger_mask_has_less_margin_and_the_margin_is_where_the_verdict_flips():
    acc = eye_of(noise=0.02, jitter_ui=0.02)
    base = M.evaluate(acc, M.make("rectangle"))
    assert base.passed and base.margin_pct > 0
    edge = base.margin_pct / 100.0 + 1.0
    under, over = M.evaluate(acc, M.make("rectangle", scale=edge * 0.97)), M.evaluate(acc, M.make("rectangle", scale=edge * 1.05))
    assert under.passed and not over.passed                                                          # (a little smaller than the margin: clean; a little bigger: it touches)
    assert under.margin_pct == pytest.approx((1 / 0.97 - 1) * 100, abs=0.5) and over.margin_pct == pytest.approx((1 / 1.05 - 1) * 100, abs=0.5)    # (the margin is relative to the mask given)
    small = M.evaluate(acc, M.make("rectangle", scale=0.5))
    assert small.margin_pct > base.margin_pct and small.passed


def test_the_hit_ratio_allowed_decides_the_verdict_and_not_the_margin_search():
    acc = eye_of(noise=0.1, jitter_ui=0.03)
    mask = M.make("hexagon", top=None, bottom=None)
    strict = M.evaluate(acc, mask)
    assert not strict.passed and strict.margin_pct < 0
    lax = M.evaluate(acc, mask, allowed=strict.hit_ratio * 1.01)
    assert lax.passed and lax.hit_ratio == strict.hit_ratio and lax.margin_pct > strict.margin_pct
    assert M.evaluate(acc, mask, allowed=0.5).passed


def test_overshoot_beyond_the_limits_fails_whatever_the_polygons_are():
    v = nrz(400, seed=2, noise=0.01)
    v[1000:1010] = 1.7                                                                                 # (a ringing spike far above the high rail)
    acc = E.EyeAccumulator(span=2, x_bins=120, y_bins=100, y_range=(-0.6, 1.9))
    acc.add_frame(v, FS, 0, BR)
    r = M.evaluate(acc, M.make("hexagon"))
    assert not r.passed and r.hit_ratio > 0 and r.margin_pct == -100.0
    assert M.evaluate(acc, M.make("hexagon", top=None)).passed                                         # (without the limit the eye is open)
    assert M.evaluate(acc, M.make("hexagon", top=2.0)).passed


def test_a_custom_polygon_is_hit_where_the_samples_are_and_misses_where_they_are_not():
    acc = eye_of(noise=0.0, jitter_ui=0.0)
    rail = [(0.4, 0.9), (0.6, 0.9), (0.6, 1.1), (0.4, 1.1)]                                            # (on the high rail in the middle of the eye: full of samples)
    hit = M.evaluate(acc, M.make({"polygons": [rail]}))
    assert not hit.passed and hit.hit_ratio > 0.1 and hit.hit_bins > 0
    hole = [(0.4, 0.4), (0.6, 0.4), (0.6, 0.6), (0.4, 0.6)]                                            # (the middle of the eye: nothing there)
    assert M.evaluate(acc, M.make({"polygons": [hole]})).passed
    both = M.evaluate(acc, M.make({"polygons": [hole, rail]}))
    assert both.hit_ratio == pytest.approx(hit.hit_ratio)                                              # (every polygon counts; the empty one adds nothing)


def test_the_mask_repeats_in_every_eye_of_the_display():
    acc = eye_of(noise=0.0, jitter_ui=0.0)
    first = [(0.4, 0.9), (0.6, 0.9), (0.6, 1.1), (0.4, 1.1)]
    one = M.evaluate(acc, M.make({"polygons": [first]}))
    assert one.hit_ratio > 0
    wide = E.EyeAccumulator(span=3, x_bins=180, y_bins=100)
    for s in range(1, 6):
        wide.add_frame(nrz(400, seed=s, offset_ui=0.1 + 0.17 * s), FS, 0, BR)
    assert M.evaluate(wide, M.make({"polygons": [first]})).hit_ratio == pytest.approx(one.hit_ratio, rel=0.35)      # (three eyes, the same share in each)


def test_an_empty_eye_cannot_be_tested():
    with pytest.raises(E.EyeError, match="holds no data"):
        M.evaluate(E.EyeAccumulator(), M.make("hexagon"))
