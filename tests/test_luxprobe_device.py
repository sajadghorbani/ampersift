"""The LuxProbe device: a source of the application. Properties become channels of a series, the typed values and the picture are readable, the profile can be
changed while it runs, regions can be taught, and the camera sources fail in a way the user can act on."""
import sys
import time
import types

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from app.core.errors import SourceState, VoltageControlError  # noqa: E402
from app.core.events import KIND_EXTERNAL  # noqa: E402
from app.devices import luxprobe_sources as ls  # noqa: E402
from app.devices.luxprobe import make_source, probe_config, probe_dict, property_channels, region_count  # noqa: E402
from app.devices.manager import SourceManager  # noqa: E402
from app.devices.specs import KIND_LABELS, KIND_LUXPROBE, LuxProbeParams, SourceSpec, VISION_KINDS  # noqa: E402
from app.luxprobe import ProbeConfig, SourceError, synthetic as S  # noqa: E402
from app.storage.session import Session  # noqa: E402


def wait_for(cond, timeout=15.0, step=0.05):
    end = time.time() + timeout
    while time.time() < end:
        value = cond()
        if value:
            return value
        time.sleep(step)
    return cond()


@pytest.fixture
def mgr():
    manager = SourceManager(Session())
    yield manager
    manager.shutdown()


def simulated(mgr, name="Probe", **sim):
    spec = SourceSpec.new(KIND_LUXPROBE, name, simulated=True)
    if sim:
        spec.sim = dict(sim)
    mgr.add(spec)
    return spec


def running(mgr, spec, analysed=12):
    mgr.connect(spec.id)
    assert wait_for(lambda: mgr.luxprobe_state(spec.id).get("analysed", 0) >= analysed), mgr.luxprobe_state(spec.id)
    return mgr.luxprobe_state(spec.id)


def test_the_kind_is_known_everywhere_it_has_to_be():
    assert KIND_LUXPROBE in KIND_LABELS and VISION_KINDS == (KIND_LUXPROBE,)
    spec = SourceSpec.new(KIND_LUXPROBE, "P", simulated=True)
    assert spec.is_vision and not spec.is_instrument and not spec.is_scope and isinstance(spec.luxprobe(), LuxProbeParams)
    assert LuxProbeParams.from_dict(LuxProbeParams(backend="file", camera="x.png", probe={"a": 1}).to_dict()).camera == "x.png"
    assert spec.color


def test_a_simulated_probe_without_a_profile_has_the_virtual_panels_and_counts_its_regions():
    spec = SourceSpec.new(KIND_LUXPROBE, "P", simulated=True)
    assert region_count(spec) == 7 and len(probe_config(spec).rois) == 7 and probe_dict(spec)["rois"][0]["name"] == "display"
    probe_dict(spec)["rois"].pop()                                                         # (a copy: the cached demo profile is not changed)
    assert region_count(spec) == 7
    real = SourceSpec.new(KIND_LUXPROBE, "R")
    assert region_count(real) == 0 and probe_config(real).rois == [] and property_channels(real) == []
    names = [c.name for c in property_channels(spec)]
    assert names[0] == "display" and "clock.seconds" in names and "lcd" in names and "display.text" not in names


def test_a_connected_probe_records_its_properties_as_a_series(mgr):
    spec = simulated(mgr)
    series = mgr.session.series[spec.id]
    assert [c.name for c in series.channels] == [c.name for c in property_channels(spec)] and series.channels[0].unit == "V"
    state = running(mgr, spec)
    assert state["connected"] and state["frame"] == (640, 400) and state["fps"] > 3 and state["latency_ms"] > 0 and state["source"]["camera"] == "Simulated panel"
    assert state["properties"]["display"]["unit"] == "V" and state["rois"]["clock"]["valid"]
    assert wait_for(lambda: series.n >= 10)
    t, values = series.latest()
    row = dict(zip([c.name for c in series.channels], values))
    assert 12.0 <= row["display"] <= 15.0 and row["power_led"] == 1.0 and abs(row["clock.seconds"] - 36480) < 600
    assert mgr.session.health_for(spec.id).state == SourceState.RUNNING and mgr.is_active(spec.id)
    latest, result = mgr.luxprobe_view(spec.id)
    assert latest[1].shape == (400, 640, 3) and latest[1].dtype == np.uint8 and result.seq > 0
    assert mgr.snapshot()[spec.id].state == SourceState.RUNNING


def test_a_probe_that_is_not_connected_has_no_properties_and_no_picture(mgr):
    spec = simulated(mgr)
    state = mgr.luxprobe_state(spec.id)
    assert state["connected"] is False and state["properties"] == {} and state["fps"] == 0.0
    assert mgr.luxprobe_view(spec.id) == (None, None) and mgr.luxprobe_state("nope") == {}
    with pytest.raises(VoltageControlError, match="not connected") as err:
        mgr.luxprobe_command(spec.id, "teach", "display", {"text": "1"})
    assert "Connect" in err.value.hint
    with pytest.raises(VoltageControlError, match="not a LuxProbe"):
        mgr.luxprobe_command("nope", "set_config", {})
    with pytest.raises(VoltageControlError, match="Unknown LuxProbe command"):
        mgr.luxprobe_command(spec.id, "explode")


def test_the_profile_can_be_changed_while_the_probe_runs(mgr):
    spec = simulated(mgr)
    running(mgr, spec)
    series_before = mgr.session.series[spec.id]
    profile = S.demo_config().to_dict()
    profile["rois"] = [r for r in profile["rois"] if r["name"] in ("display", "pressure")]
    stored = mgr.luxprobe_command(spec.id, "set_config", profile)
    assert [r["name"] for r in stored["rois"]] == ["display", "pressure"] and spec.params["probe"] == stored
    assert wait_for(lambda: set(mgr.luxprobe_state(spec.id)["properties"]) == {"display", "display.text", "pressure", "pressure.angle"})
    series = mgr.session.series[spec.id]
    assert series is not series_before and [c.name for c in series.channels] == ["display", "pressure", "pressure.angle"]
    assert wait_for(lambda: series.n >= 3)
    renamed = {**stored, "rois": [dict(r, name=r["name"] + "_x") if r["name"] == "pressure" else r for r in stored["rois"]]}
    mgr.luxprobe_command(spec.id, "set_config", renamed)
    assert wait_for(lambda: [c.name for c in mgr.session.series[spec.id].channels] == ["display", "pressure_x", "pressure_x.angle"])
    assert mgr.session.series[spec.id] is series                                           # (the same number of channels: renamed, not replaced)
    with pytest.raises(VoltageControlError, match="already a region|two regions"):
        mgr.luxprobe_command(spec.id, "set_config", {"rois": [stored["rois"][0], stored["rois"][0]]})
    with pytest.raises(VoltageControlError, match="convex"):
        mgr.luxprobe_command(spec.id, "set_config", {"quad": [[0, 0], [1, 1], [1, 0], [0, 1]]})
    assert [r["name"] for r in spec.params["probe"]["rois"]] == ["display", "pressure_x"]      # (a refused profile changes nothing)


def test_a_profile_can_be_set_while_disconnected_and_is_used_at_connect(mgr):
    spec = simulated(mgr)
    profile = S.demo_config().to_dict()
    profile["rois"] = [r for r in profile["rois"] if r["name"] == "clock"]
    mgr.luxprobe_command(spec.id, "set_config", profile)
    assert [c.name for c in mgr.session.series[spec.id].channels] == ["clock.seconds"]
    running(mgr, spec, 8)
    assert set(mgr.luxprobe_state(spec.id)["properties"]) == {"clock", "clock.seconds"}


def test_a_region_marked_on_change_adds_an_event(mgr):
    spec = simulated(mgr)
    profile = S.demo_config().to_dict()
    for roi in profile["rois"]:
        roi["on_change"] = roi["name"] == "fault_led"
    mgr.luxprobe_command(spec.id, "set_config", profile)
    mgr.connect(spec.id)
    events = lambda: [e for e in mgr.session.events.all() if e.kind == KIND_EXTERNAL and e.source_id == spec.id]       # noqa: E731
    assert wait_for(lambda: len(events()) >= 1, 25.0), mgr.luxprobe_state(spec.id)["properties"].get("fault_led")
    ev = events()[0]
    assert ev.label.startswith("fault_led: ") and ev.data["luxprobe"]["property"] == "fault_led" and ev.color


def test_a_region_is_taught_through_the_running_probe_and_the_lesson_is_stored(mgr):
    spec = simulated(mgr)
    running(mgr, spec)
    before = [r for r in spec.params.get("probe", {}).get("rois", []) if r["name"] == "power_led"]
    assert not before                                                                           # (a simulated probe starts from the demo profile without storing it)
    mgr.luxprobe_command(spec.id, "set_config", probe_dict(spec))
    updates = mgr.luxprobe_command(spec.id, "teach", "power_led", {"state": "on", "color": "go"})
    assert updates["level_on"] > 0.3 and updates["palette"]["go"] >= 0
    stored = next(r for r in spec.params["probe"]["rois"] if r["name"] == "power_led")
    assert stored["params"]["palette"] == updates["palette"]
    assert wait_for(lambda: mgr.luxprobe_state(spec.id)["properties"]["power_led.color"]["value"] == "go")
    with pytest.raises(VoltageControlError, match="nothing to teach"):
        mgr.luxprobe_command(spec.id, "teach", "display", {})
    with pytest.raises(VoltageControlError, match="no region"):
        mgr.luxprobe_command(spec.id, "teach", "ghost", {})
    assert mgr.luxprobe_command(spec.id, "set_controls", {}) == {}                              # (a source without camera settings reports none)


def test_camera_controls_are_refused_by_a_source_that_has_none(mgr):
    spec = simulated(mgr)
    running(mgr, spec, 5)
    with pytest.raises(VoltageControlError, match="no settings"):
        mgr.luxprobe_command(spec.id, "set_controls", {"exposure": 5})


def test_a_probe_that_gets_no_pictures_is_stalled_and_recovers(mgr, monkeypatch):
    spec = simulated(mgr)
    spec.params = LuxProbeParams(stall_timeout_s=1.0).to_dict()
    running(mgr, spec, 5)
    orig = S.SyntheticSource.read
    monkeypatch.setattr(S.SyntheticSource, "read", lambda self, timeout=0.5: (time.sleep(min(timeout, 0.1)), None)[1])
    assert wait_for(lambda: mgr.session.health_for(spec.id).state == SourceState.STALLED, 10.0)
    monkeypatch.setattr(S.SyntheticSource, "read", orig)
    assert wait_for(lambda: mgr.session.health_for(spec.id).state == SourceState.RUNNING, 10.0)


def test_disconnecting_and_connecting_again_keeps_the_series(mgr):
    spec = simulated(mgr)
    running(mgr, spec, 6)
    series = mgr.session.series[spec.id]
    n = series.n
    mgr.disconnect(spec.id)
    assert mgr.session.health_for(spec.id).state == SourceState.IDLE and mgr.luxprobe_state(spec.id)["connected"] is False
    running(mgr, spec, 4)
    assert mgr.session.series[spec.id] is series and series.n > n


def test_removing_a_probe_removes_its_series(mgr):
    spec = simulated(mgr)
    running(mgr, spec, 4)
    mgr.remove(spec.id)
    assert spec.id not in mgr.session.series and spec.id not in mgr.specs


# ----------------------------------------------------------------------------------------------------------------------- real cameras
def test_a_probe_reads_a_picture_file(mgr, tmp_path):
    cam = S.CameraView(S.DemoBoard(mux=False), (640, 400), noise=1.0)
    path = tmp_path / "panel.png"
    from PyQt6 import QtGui
    from app.ui.luxprobe_overlay import to_qimage
    assert to_qimage(cam.frame(3.0)).save(str(path), "PNG")
    spec = SourceSpec.new(KIND_LUXPROBE, "File", color="#fff")
    profile = S.demo_config().to_dict()
    spec.params = LuxProbeParams(backend="file", camera=str(path), fps=10.0, probe=profile).to_dict()
    mgr.add(spec)
    state = running(mgr, spec, 8)
    assert state["source"]["camera"] == "panel.png" and state["frame"] == (640, 400)
    assert state["properties"]["clock"]["valid"] and state["properties"]["clock"]["text"].startswith("10:08")
    assert isinstance(QtGui.QImage(str(path)), QtGui.QImage)
    folder = tmp_path / "pics"
    folder.mkdir()
    for i in range(3):
        to_qimage(cam.frame(3.0 + i)).save(str(folder / f"{i}.png"), "PNG")
    src = ls.FileSource(camera=str(folder), fps=50)
    src.open()
    frames = [src.read(0.5) for _ in range(4)]
    assert [f.seq for f in frames] == [1, 2, 3, 4] and frames[0].image.shape == (400, 640, 3) and src.size == (640, 400) and "3 pictures" in src.info["camera"]
    src.close()


def test_a_camera_that_cannot_be_opened_says_why_and_what_to_try(mgr, tmp_path):
    spec = SourceSpec.new(KIND_LUXPROBE, "Gone", color="#fff")
    spec.params = LuxProbeParams(backend="file", camera=str(tmp_path / "nothing.png")).to_dict()
    spec.auto_reconnect = False
    mgr.add(spec)
    mgr.connect(spec.id)
    assert wait_for(lambda: mgr.session.health_for(spec.id).state == SourceState.ERROR)
    rec = [r for r in mgr.session.errors.snapshot() if r.source_id == spec.id and r.level == "error"][-1]
    assert "does not exist" in rec.message and "picture" in rec.hint
    bad = SourceSpec.new(KIND_LUXPROBE, "Bad", color="#fff")
    bad.params = LuxProbeParams(backend="telepathy").to_dict()
    with pytest.raises(Exception, match="not known"):
        make_source(bad)
    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(SourceError, match="no pictures"):
        ls.FileSource(camera=str(empty)).open()
    junk = tmp_path / "junk.png"
    junk.write_text("not a picture")
    with pytest.raises(SourceError, match="cannot read the picture"):
        ls.FileSource(camera=str(junk)).open()
    (tmp_path / "x.mp4").write_bytes(b"x")
    with pytest.raises(SourceError, match="OpenCV is not installed|cannot open"):                       # (a video needs OpenCV; this "video" is not one either)
        ls.FileSource(camera=str(tmp_path / "x.mp4")).open()


def test_the_qt_camera_lists_cameras_without_opening_them_and_refuses_a_missing_one(app):
    cams = ls.QtCameraSource.enumerate()
    assert isinstance(cams, list) and all({"id", "name"} <= set(c) for c in cams)
    assert ls.QtCameraSource.availability()[0]
    src = ls.QtCameraSource(camera="no-such-camera-id")
    with pytest.raises(SourceError, match="no camera was found|was not found"):
        src.open()
    src.close()


def test_the_qt_camera_is_driven_from_a_worker_thread_through_the_gui_thread(app):
    """What a connected probe does: ``open()`` on its worker thread asks the GUI thread (a blocking queued call) to start the camera; the GUI thread must be
    free to answer. No camera is needed: asking for one that does not exist runs the whole path up to the refusal."""
    import threading
    box = {}

    def worker():
        src = ls.QtCameraSource(camera="no-such-camera-id")
        try:
            src.open()
        except SourceError as exc:
            box["error"] = str(exc)
        finally:
            src.close()
        box["thread"] = threading.current_thread().name
    t = threading.Thread(target=worker, name="probe-worker")
    t.start()
    end = time.time() + 15
    while t.is_alive() and time.time() < end:
        app.processEvents()                                                                 # (the GUI thread answers the worker's call)
        time.sleep(0.01)
    t.join(1.0)
    assert not t.is_alive() and box["thread"] == "probe-worker"
    assert "no camera was found" in box["error"] or "was not found" in box["error"]


def test_a_qt_picture_becomes_an_rgb_array():
    from PyQt6 import QtGui
    for fmt in (QtGui.QImage.Format.Format_RGB32, QtGui.QImage.Format.Format_ARGB32, QtGui.QImage.Format.Format_RGB888, QtGui.QImage.Format.Format_Grayscale8):
        img = QtGui.QImage(7, 5, fmt)
        img.fill(QtGui.QColor(200, 30, 10) if fmt != QtGui.QImage.Format.Format_Grayscale8 else QtGui.QColor(90, 90, 90))
        arr = ls.qimage_to_rgb(img)
        assert arr.shape == (5, 7, 3) and arr.dtype == np.uint8
        if fmt != QtGui.QImage.Format.Format_Grayscale8:
            assert tuple(arr[2, 3]) == (200, 30, 10)


def _fake_cv2(frames, opened=True):
    mod = types.ModuleType("cv2")
    mod.CAP_PROP_FRAME_WIDTH, mod.CAP_PROP_FRAME_HEIGHT, mod.CAP_PROP_FPS = 3, 4, 5
    mod.CAP_PROP_AUTO_EXPOSURE, mod.CAP_PROP_EXPOSURE, mod.CAP_PROP_POS_FRAMES, mod.CAP_DSHOW = 21, 15, 1, 700
    calls = {"set": {}, "released": False, "opened": []}

    class Cap:
        def __init__(self, target, *backend):
            calls["opened"].append(target)
            self.i = 0

        def isOpened(self):
            return opened

        def set(self, prop, value):
            calls["set"][prop] = value
            if prop == mod.CAP_PROP_POS_FRAMES:
                self.i = int(value)

        def get(self, prop):
            return 100.0 if prop == mod.CAP_PROP_FPS else 0.0

        def read(self):
            if self.i >= len(frames):
                return False, None
            self.i += 1
            return True, frames[self.i - 1]

        def release(self):
            calls["released"] = True
    mod.VideoCapture = Cap
    return mod, calls


def test_the_opencv_source_flips_bgr_to_rgb_sets_what_was_asked_and_loops_a_file(monkeypatch, tmp_path):
    bgr = np.zeros((6, 8, 3), np.uint8)
    bgr[..., 0] = 200                                                                          # blue in BGR
    mod, calls = _fake_cv2([bgr, bgr])
    monkeypatch.setitem(sys.modules, "cv2", mod)
    src = ls.OpenCvSource(camera="2", width=640, height=480, fps=30, lock_exposure=True, exposure=8.0)
    src.open()
    assert calls["opened"] == [2] and calls["set"][3] == 640 and calls["set"][4] == 480 and calls["set"][5] == 30 and calls["set"][21] == 0.25 and calls["set"][15] == 8.0
    frame = src.read(0.2)
    assert tuple(frame.image[0, 0]) == (0, 0, 200) and src.size == (8, 6)
    src.close()
    assert calls["released"]
    video = tmp_path / "v.mp4"
    video.write_bytes(b"x")
    mod2, calls2 = _fake_cv2([bgr])
    monkeypatch.setitem(sys.modules, "cv2", mod2)
    play = ls.FileSource(camera=str(video))
    play.open()
    assert play.info["camera"] == "v.mp4" and play.read(0.5) is not None and play.read(0.5) is not None          # (it starts again at the end)
    play.close()
    mod3, _c = _fake_cv2([], opened=False)
    monkeypatch.setitem(sys.modules, "cv2", mod3)
    with pytest.raises(SourceError, match="cannot open"):
        ls.OpenCvSource(camera="0").open()
    monkeypatch.setitem(sys.modules, "cv2", None)
    with pytest.raises(SourceError, match="OpenCV is not installed"):
        ls.OpenCvSource(camera="0").open()
    with pytest.raises(SourceError):
        ls.OpenCvSource().read(0.1)


def test_the_users_decoder_plugins_are_loaded_before_the_sources_and_can_be_switched_off(tmp_path, monkeypatch):
    from pathlib import Path
    from app.devices.luxprobe import PLUGINS_ENV, load_user_plugins
    from app.luxprobe import decoder_kinds
    from app.luxprobe.decoders import base
    folder = tmp_path / ".ampersift" / "luxprobe"
    folder.mkdir(parents=True)
    source = ("from app.luxprobe import Decoder, Output, Reading, register_decoder\n"
              "@register_decoder\n"
              "class Mine(Decoder):\n"
              "    kind = 'test_mine'\n"
              "    outputs = (Output('', 'number'),)\n"
              "    def decode(self, patch):\n"
              "        return Reading(values={'': 1.0}, valid=True, confidence=1.0)\n")
    (folder / "mine.py").write_text(source, encoding="utf-8")
    monkeypatch.setattr(Path, "home", staticmethod(lambda: tmp_path))
    try:
        monkeypatch.setenv(PLUGINS_ENV, "0")
        assert load_user_plugins() == [] and "test_mine" not in decoder_kinds()
        monkeypatch.setenv(PLUGINS_ENV, "1")
        assert "mine.py" in load_user_plugins() and "test_mine" in decoder_kinds()
        cfg = ProbeConfig(plane=[40, 20])
        cfg.add_roi("m", [0, 0, 1, 1], "test_mine")                                                # (a profile that uses it can be read)
        assert ProbeConfig.from_dict(cfg.to_dict()).rois[0].decoder == "test_mine"
    finally:
        base._REGISTRY.pop("test_mine", None)
        sys.modules.pop("luxprobe_plugin_mine", None)


def test_every_registered_backend_is_known_to_the_device():
    from app.luxprobe import source_kinds
    assert set(ls.BACKENDS) <= set(source_kinds())
    cfg = ProbeConfig()
    assert cfg.process_hz == 15.0
