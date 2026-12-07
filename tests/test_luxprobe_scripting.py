"""LuxProbe from a script: ``ampersift.luxprobe(...)`` (properties, waiting, regions, teaching, pictures, profiles) and ``ampersift.vision`` (decoders, cameras, reading a
picture without a device). Simulated sources only: no camera is opened."""
import json
import math
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from app.scripting import install_module  # noqa: E402
from app.scripting.runtime import DeviceError, ScriptError  # noqa: E402
from app.luxprobe import synthetic as S  # noqa: E402

ap = install_module()


@pytest.fixture
def lp(host):
    probe = ap.add_device("luxprobe", simulated=True, connect=True)
    assert ap.vision is not None
    deadline = time.time() + 20
    while time.time() < deadline and not probe.status().get("analysed", 0) >= 12:
        time.sleep(0.05)
    return probe


def test_a_luxprobe_is_added_found_and_typed(host, lp):
    assert type(lp).__name__ == "LuxProbe" and lp.kind == "luxprobe" and lp.simulated and lp.connected and lp.name == "Sim LuxProbe"
    assert ap.luxprobe() == lp and ap.luxprobe("Sim LuxProbe") == lp and ap.device(kind="camera") == lp and lp in ap.devices("luxprobe")
    assert [c.name for c in lp.channels()][:1] == ["display"] and lp.kind_label == "LuxProbe"
    with pytest.raises(ScriptError, match="unknown LuxProbe setting"):
        ap.add_device("luxprobe", name="x", mystery=1)
    assert ap.add_device("luxprobe", simulated=True, reuse=True) == lp
    assert ap.add_device("luxprobe", name="Wall", backend="file", camera="x.png").params["backend"] == "file"


def test_properties_have_values_units_confidence_and_age(lp):
    props = lp.properties()
    assert {"display", "display.text", "power_led", "power_led.color", "fault_led.blink_hz", "pressure", "pressure.angle", "lcd", "counter", "clock", "clock.seconds"} <= set(props)
    d = props["display"]
    assert d["unit"] == "V" and d["type"] == "number" and d["valid"] and 12 <= d["value"] <= 15 and 0 < d["confidence"] <= 1 and d["age"] is not None and 0 <= d["age"] < 5
    assert props["power_led"]["choices"] == ["off", "on", "blink"] and props["power_led"]["value"] == "on" and props["clock"]["value"].startswith("10:08")
    json.dumps(props)                                                                       # (the control API sends it as JSON)
    st = lp.status()
    assert st["connected"] and st["frame"] == (640, 400) and st["analysed"] >= 12 and st["latency_ms"] > 0 and st["source"]["camera"]
    assert lp.regions() == ["display", "power_led", "fault_led", "pressure", "lcd", "counter", "clock"]
    assert 12 <= lp.value("display") <= 15 and lp.value("power_led") == "on"
    with pytest.raises(DeviceError, match="no property 'nope'") as err:
        lp.value("nope")
    assert "display" in err.value.hint


def test_a_script_can_wait_for_a_value_a_state_or_a_change(lp):
    assert lp.wait_for("power_led", "on", timeout=10)["value"] == "on"
    assert lp.wait_for("display", lambda v: v > 11, timeout=10)["valid"]
    assert lp.wait_for("fault_led", "blink", timeout=15)["value"] == "blink"
    assert lp.wait_for("display")["valid"]
    t0 = time.time()
    with pytest.raises(TimeoutError, match="power_led of Sim LuxProbe to be 'off'"):
        lp.wait_for("power_led", "off", timeout=0.6)
    assert time.time() - t0 < 5
    first = lp.properties()["clock"]["text"]
    assert lp.wait_change("clock", timeout=10)["text"] != first                              # (the clock's seconds move)
    with pytest.raises(DeviceError, match="no property"):
        lp.wait_change("ghost", timeout=0.2)


def test_properties_are_channels_other_cards_and_scripts_can_use(lp):
    ch = lp.channel("display")
    assert ch.unit == "V" and 12 <= ch.latest() <= 15
    assert math.isnan(lp.channel("fault_led").latest()) or lp.channel("fault_led").latest() in (0.0, 1.0, 2.0)
    assert all(not c.name.endswith(".text") for c in lp.channels())
    assert set(lp.latest()) == {c.name for c in lp.channels()}


def test_regions_are_added_changed_and_removed_and_mistakes_are_explained(lp):
    stored = lp.add_region("spare", [0.05, 0.75, 0.2, 0.15], "seven_segment", {"digits": 3}, unit="A")
    assert stored["name"] == "spare" and stored["params"]["digits"] == 3 and stored["unit"] == "A" and "spare" in lp.regions()
    deadline = time.time() + 15
    while time.time() < deadline and "spare" not in lp.properties():
        time.sleep(0.05)
    assert "spare" in lp.properties() and lp.properties()["spare"]["unit"] == "A"
    changed = lp.set_region("spare", rect=[0.06, 0.75, 0.2, 0.15], params={"decimals": 1}, unit="mA", scale=1000.0)
    assert changed["rect"][0] == 0.06 and changed["params"]["decimals"] == 1 and changed["params"]["digits"] == 3 and changed["scale"] == 1000.0
    for call, match in ((lambda: lp.add_region("spare", [0, 0, 0.1, 0.1]), "already a region"), (lambda: lp.add_region("big", [0.5, 0.5, 0.9, 0.9]), "inside the plane"),
                        (lambda: lp.add_region("x", [0, 0, 0.1, 0.1], "nonsense"), "no decoder 'nonsense'"), (lambda: lp.add_region("y", [0, 0, 0.1, 0.1], "led", {"digits": 2}), "no setting digits"),
                        (lambda: lp.set_region("spare", colour="red"), "no setting 'colour'"), (lambda: lp.set_region("ghost", unit="x"), "no region 'ghost'"),
                        (lambda: lp.set_region("spare", polarity="sideways"), "polarity must be one of")):
        with pytest.raises(DeviceError, match=match):
            call()
    assert lp.regions().count("spare") == 1 and lp.profile()["rois"][-1]["scale"] == 1000.0                  # (a refused change changes nothing)
    lp.remove_region("spare")
    assert "spare" not in lp.regions()
    with pytest.raises(DeviceError, match="no region"):
        lp.remove_region("spare")


def test_the_corners_and_the_plane_are_set_and_checked(lp):
    q = [(0.1, 0.1), (0.9, 0.12), (0.88, 0.9), (0.08, 0.88)]
    lp.set_corners(q, plane=(800, 500))
    prof = lp.profile()
    assert prof["quad"] == [[0.1, 0.1], [0.9, 0.12], [0.88, 0.9], [0.08, 0.88]] and prof["plane"] == [800, 500]
    with pytest.raises(DeviceError, match="convex"):
        lp.set_corners([(0, 0), (1, 1), (1, 0), (0, 1)])
    assert lp.profile()["plane"] == [800, 500]
    lp.set_corners(S.CAMERA_QUAD, plane=(640, 400))
    lp.set_corners(None)
    assert lp.profile()["quad"] is None and lp.profile()["plane"] is None


def test_a_profile_is_saved_loaded_and_replaced_as_a_whole(lp, tmp_path):
    path = lp.save_profile(tmp_path / "panel.luxprobe.json")
    assert path.endswith("panel.luxprobe.json") and json.loads(open(path).read())["luxprobe"] == 1
    lp.remove_region("clock")
    assert "clock" not in lp.regions()
    lp.load_profile(path)
    assert "clock" in lp.regions()
    small = lp.profile()
    small["rois"] = small["rois"][:2]
    assert [r["name"] for r in lp.set_profile(small)["rois"]] == ["display", "power_led"]
    assert lp.regions() == ["display", "power_led"]
    lp.set_profile(S.demo_config())
    assert len(lp.regions()) == 7
    with pytest.raises(DeviceError, match="cannot read the profile"):
        lp.set_profile(tmp_path / "missing.json")
    with pytest.raises(ScriptError, match="a profile is a dict"):
        lp.set_profile(42)
    with pytest.raises(DeviceError, match="unknown profile setting"):
        lp.set_profile({"colour": 1})


def test_a_region_is_taught_from_a_script(lp):
    lp.set_profile(lp.profile())                                                        # (store the demo profile: the teaching changes the stored one)
    got = lp.teach("power_led", state="on", color="go")
    assert got["level_on"] > 0.3 and "go" in got["palette"]
    assert next(r for r in lp.profile()["rois"] if r["name"] == "power_led")["params"]["level_on"] == got["level_on"]
    with pytest.raises(DeviceError, match="nothing to teach"):
        lp.teach("display")
    with pytest.raises(DeviceError, match="no region"):
        lp.teach("ghost", text="1")
    assert lp.controls() == {}
    with pytest.raises(DeviceError, match="no settings"):
        lp.set_controls(exposure=3)


def test_the_picture_is_an_array_and_can_be_saved_with_the_values_over_it(lp, tmp_path):
    img = lp.frame()
    assert img.shape == (400, 640, 3) and img.dtype == np.uint8
    raw = lp.snapshot()
    over = lp.snapshot(overlay=True)
    assert over.shape == raw.shape and np.abs(over.astype(int) - raw.astype(int)).sum() > 10_000                  # (the regions and values are drawn)
    path = lp.snapshot(tmp_path / "shot.png", overlay=True)
    assert path.endswith("shot.png")
    from PyQt6 import QtGui
    saved = QtGui.QImage(path)
    assert (saved.width(), saved.height()) == (640, 400)


def test_a_probe_that_is_off_connects_when_a_call_needs_it(host):
    probe = ap.add_device("luxprobe", simulated=True)
    assert not probe.connected and probe.properties() == {} and probe.regions()
    assert probe.value("clock") is not None and probe.connected                           # (auto-connect: the call connects it and waits for the first reading)
    ap.auto_connect(False)
    probe.disconnect()
    with pytest.raises(DeviceError, match="not connected"):
        probe.frame()
    ap.auto_connect(True)


def test_the_numbers_can_be_exported_like_any_instrument(lp, tmp_path):
    time.sleep(0.5)
    rows = ap.export.csv(lp, tmp_path / "lux.csv")
    text = (tmp_path / "lux.csv").read_text()
    assert rows >= 3 and "display" in text.splitlines()[0] and "clock.seconds" in text.splitlines()[0]


# --------------------------------------------------------------------------------------------------------------------------- vision
def test_the_vision_namespace_lists_decoders_cameras_and_the_demo_profile():
    kinds = [d["kind"] for d in ap.vision.decoders()]
    assert {"seven_segment", "fourteen_segment", "lcd_text", "led", "rolling_counter", "dial", "clock", "neural_digits", "neural_dials"} <= set(kinds)
    json.dumps(ap.vision.decoders())
    assert any(c["kind"] == "synthetic" for c in ap.vision.cameras())
    prof = ap.vision.demo_profile()
    assert len(prof["rois"]) == 7 and prof["quad"] and ap.vision.plugins("~/this/does/not/exist") is not None


def test_a_picture_is_read_without_a_device(tmp_path):
    flat = S.DemoBoard(mux=False).render(3.0)
    prof = S.demo_config()
    prof.quad = None
    prof.plane = [960, 600]
    out = ap.vision.analyse(flat, prof.to_dict())
    p = out["properties"]
    assert out["error"] == "" and out["frame"] == [960, 600] and p["display.text"]["value"].strip() != "" and p["clock"]["valid"] and p["clock"]["value"].startswith("10:08")
    assert p["display"]["unit"] == "V" and "dial" not in p and out["rois"]["pressure"]["polarity"] in ("dark", "bright")
    json.dumps(out)
    from PyQt6 import QtGui
    from app.ui.luxprobe_overlay import to_qimage
    path = tmp_path / "flat.png"
    to_qimage(flat).save(str(path), "PNG")
    prof.save(tmp_path / "p.luxprobe.json")
    again = ap.vision.analyse(str(path), str(tmp_path / "p.luxprobe.json"))
    assert again["properties"]["clock"]["value"] == p["clock"]["value"] and isinstance(QtGui.QImage(str(path)), QtGui.QImage)
    with pytest.raises(ScriptError, match="a picture is a numpy array"):
        ap.vision.analyse(3.14, prof.to_dict())
    with pytest.raises(ScriptError, match="a profile is a dict"):
        ap.vision.analyse(flat, 7)
    with pytest.raises(ScriptError, match="unknown profile setting"):
        ap.vision.analyse(flat, {"nope": 1})
    with pytest.raises(ScriptError, match="no region|cannot read|does not exist|cannot read the picture"):
        ap.vision.analyse(str(tmp_path / "missing.png"), prof.to_dict())
