"""Scripting: the runtime (output, stop, errors with line numbers) and the ``ampersift`` facade against simulated sources - devices of every
kind, scopes (the USBscope50's reference output, trigger and settings), channels, events, sweeps, recording, export, rules and profiles.
Simulated devices only: nothing here touches an instrument."""
import sys
import time

import numpy as np
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx  # noqa: E402
from app.scripting import install_module, runtime  # noqa: E402
from app.scripting.examples import EXAMPLES, NEEDS_WINDOW, UNTIL_STOPPED  # noqa: E402
from app.scripting.host import QtHost  # noqa: E402

ap = install_module()


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def host(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    h = QtHost(ctx)
    runtime.bind_host(h)
    yield h
    runtime.bind_host(None)
    runtime.stop_all(3.0)
    h.close()
    ctx.shutdown()


def pump_until(cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        QtWidgets.QApplication.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def run_script(host, source, filename="<script>", timeout=30.0, **kw):
    """Start a script on its own thread and keep the GUI thread's event loop going until it ends (its GUI calls need it)."""
    r = runtime.ScriptRun(host, source, filename, **kw).start()
    pump_until(lambda: not r.alive, timeout)
    QtWidgets.QApplication.processEvents()
    return r


# ====================================================================================================== runtime
def test_a_script_prints_to_its_console_and_the_streams_are_restored(host):
    before = (sys.stdout, sys.stderr, sys.stdin)
    seen = []
    r = run_script(host, 'import sys\nprint("out", 1 + 1)\nprint("err", file=sys.stderr)\n', on_output=lambda s, t: seen.append((s, t)))
    assert r.state == runtime.FINISHED and r.failure is None
    assert r.stdout_text == "out 2\n" and r.stderr_text == "err\n"
    assert "".join(t for s, t in seen if s == "stdout") == "out 2\n" and "".join(t for s, t in seen if s == "stderr") == "err\n"
    assert (sys.stdout, sys.stderr, sys.stdin) == before


def test_print_from_other_threads_is_not_taken_while_a_script_runs(host, capsys):
    r = runtime.ScriptRun(host, "import ampersift as ap\nap.sleep(0.5)\n").start()
    time.sleep(0.1)
    print("from the gui thread")                      # not a script thread: goes where it always went
    r.join(5)
    assert "from the gui thread" in capsys.readouterr().out and r.stdout_text == ""


def test_an_error_names_the_line_and_hides_the_applications_own_frames(host):
    r = run_script(host, "import ampersift as ap\nx = 1\nap.log('before')\ny = undefined_name + x\n", "demo.py")
    assert r.state == runtime.ERROR and r.failure.kind == "NameError" and r.failure.line == 4
    assert 'File "demo.py", line 4' in r.failure.text and "undefined_name" in r.stderr_text
    r = run_script(host, "import ampersift as ap\n\nap.device('nope')\n", "demo.py")
    assert r.failure.kind == "DeviceError" and r.failure.line == 3 and "nope" in r.failure.message
    assert "scripting" not in r.failure.text                                  # (no frames of the facade in the traceback)
    r = run_script(host, "x = = 1\n", "demo.py")
    assert r.state == runtime.ERROR and r.failure.kind == "SyntaxError" and r.failure.line == 1
    r = run_script(host, "import ampersift as ap\npsu = ap.add_device('psu', simulated=True, connect=True)\npsu.set_voltage(99)\n", "demo.py")
    assert r.failure.line == 3 and "ampersift.DeviceError: 99.00 V is outside the range" in r.failure.text      # (a refusal, not the manager's chain)
    assert "direct cause" not in r.failure.text and "VoltageControlError" not in r.failure.text


def test_sys_exit_ends_the_script_without_an_error(host):
    r = run_script(host, "import sys\nprint('a')\nsys.exit(0)\nprint('b')\n")
    assert r.state == runtime.FINISHED and r.stdout_text == "a\n"
    r = run_script(host, "raise SystemExit(3)\n")
    assert r.state == runtime.FINISHED and "exited with 3" in r.stderr_text


def test_stop_ends_a_loop_that_calls_ampersift_and_cleanup_still_works(host):
    r = runtime.ScriptRun(host, "import ampersift as ap\ntry:\n    while True:\n        ap.sleep(0.05)\n"
                                "finally:\n    ap.log('tidy')\n    print(len(ap.devices()))\n").start()
    time.sleep(0.3)
    assert r.alive
    r.stop()
    assert pump_until(lambda: not r.alive, 5)
    assert r.state == runtime.STOPPED and "tidy" in r.stdout_text and r.stdout_text.rstrip().endswith("0")


def test_stop_interrupts_a_busy_loop_that_calls_nothing(host):
    r = runtime.ScriptRun(host, "n = 0\nwhile True:\n    n += 1\n", stop_grace_s=0.2).start()
    time.sleep(0.3)
    r.stop()
    assert pump_until(lambda: not r.alive, 5)
    assert r.state == runtime.STOPPED and r.namespace["n"] > 0


def test_a_script_that_swallows_the_stop_is_interrupted_again_later(host):
    src = ("import time\ntry:\n    while True:\n        time.sleep(0.01)\nexcept BaseException:\n    print('caught')\n"
           "while True:\n    time.sleep(0.01)\n")
    r = runtime.ScriptRun(host, src, stop_grace_s=0.1, cleanup_grace_s=0.4).start()
    time.sleep(0.2)
    r.stop()
    assert pump_until(lambda: "caught" in r.stdout_text, 3) and r.alive            # the first interruption was swallowed
    assert pump_until(lambda: not r.alive, 5) and r.state == runtime.STOPPED         # the next one, a cleanup grace later, was not
    src2 = "import ampersift as ap\nwhile True:\n    try:\n        ap.sleep(5)\n    except ap.ScriptStopped:\n        break\nprint('done')\n"
    r2 = runtime.ScriptRun(host, src2).start()
    time.sleep(0.2)
    r2.stop()
    assert pump_until(lambda: not r2.alive, 5) and r2.state == runtime.FINISHED and r2.stdout_text == "done\n"


def test_wait_until_and_sleep_honour_timeout_and_stop(host):
    t0 = time.monotonic()
    assert runtime.wait_until(lambda: False, timeout=0.2, interval=0.02) is False
    with pytest.raises(TimeoutError, match="the thing"):
        runtime.wait_until(lambda: False, timeout=0.1, raise_on_timeout=True, what="the thing")
    box = []
    assert runtime.wait_until(lambda: box.append(1) or len(box) > 3, timeout=2, interval=0.01)
    assert time.monotonic() - t0 < 2
    r = runtime.ScriptRun(host, "import ampersift as ap\nap.wait_until(lambda: False)\n").start()
    time.sleep(0.2)
    r.stop()
    assert pump_until(lambda: not r.alive, 5) and r.state == runtime.STOPPED


def test_a_thread_started_with_ampersift_thread_belongs_to_the_script(host):
    src = ("import ampersift as ap\n"
           "def work():\n    print('in thread')\n    ap.sleep(30)\n"
           "t = ap.thread(work)\n"
           "ap.sleep(0.3)\n"
           "print('main done', t.is_alive())\n")
    r = run_script(host, src)
    assert "in thread" in r.stdout_text and "main done True" in r.stdout_text
    assert r.state == runtime.FINISHED
    t = r.namespace["t"]
    t.join(5)
    assert not t.is_alive()                           # (the script ending asks its threads to stop)


def test_input_is_refused_and_script_dir_is_importable(host, tmp_path):
    r = run_script(host, "input('x')\n")
    assert r.state == runtime.ERROR and "input() is not available" in r.failure.message
    (tmp_path / "helper_mod.py").write_text("VALUE = 41\n", encoding="utf-8")
    path = str(tmp_path / "main.py")
    r = run_script(host, "import helper_mod, ampersift as ap\nprint(helper_mod.VALUE + 1, ap.script_dir() == __import__('os').path.dirname(__file__))\n", path)
    assert r.stdout_text == "42 True\n"
    assert str(tmp_path) not in sys.path


def test_every_ampersift_call_outside_a_script_needs_a_bound_host(host):
    runtime.bind_host(None)
    with pytest.raises(ap.ScriptError, match="not attached"):
        ap.devices()
    runtime.bind_host(host)
    assert ap.devices() == []


def test_submodules_import_as_ampersift_dot_name(host):
    import ampersift.sweep
    from ampersift import recording, export
    assert ampersift.sweep is ap.sweep and recording is ap.recording and export is ap.export


# ==================================================================================================== devices
def test_add_list_find_configure_and_remove_devices(host):
    scope = ap.add_device("scope", simulated=True)
    psu = ap.add_device("psu", name="Bench", simulated=True, model="kd3005p")
    assert [d.name for d in ap.devices()] == ["Sim Scope", "Bench"] and ap.devices("psu") == [psu]
    assert ap.device("Bench") is not psu and ap.device("Bench") == psu and ap.device(psu.id) == psu and ap.device("bench") == psu
    assert ap.scope() == scope and ap.psu("Bench").max_voltage == 30.0 and not psu.connected and psu.state == "idle"
    with pytest.raises(ap.DeviceError, match="There is no multimeter"):
        ap.meter()
    with pytest.raises(ap.DeviceError, match="named 'x'"):
        ap.device("x")
    ap.add_device("scope", name="Other", simulated=True)
    with pytest.raises(ap.DeviceError, match="2 oscilloscopes"):
        ap.scope()
    with pytest.raises(ap.ScriptError, match="already a device named"):
        ap.add_device("scope", name="Other", simulated=True)
    with pytest.raises(ap.ScriptError, match="unknown Power supply setting"):
        ap.add_device("psu", simulated=True, voltage=3)
    with pytest.raises(ap.ScriptError, match="unknown device kind"):
        ap.add_device("toaster")
    # the sidebar's source list follows
    assert set(host.ctx.manager.specs) == {d.id for d in ap.devices()}
    psu.configure(name="Bench 2", model="spe6053")
    assert psu.name == "Bench 2" and psu.params["model"] == "spe6053" and psu.max_voltage == 60.0
    with pytest.raises(ap.ScriptError, match="unknown Power supply setting"):
        psu.configure(bogus=1)
    psu.remove()
    assert [d.name for d in ap.devices()] == ["Sim Scope", "Other"]
    with pytest.raises(ap.DeviceError, match="was removed"):
        psu.state


def test_reuse_returns_the_device_a_script_added_before_instead_of_adding_another(host):
    a = ap.add_device("scope", simulated=True, reuse=True)
    b = ap.add_device("scope", simulated=True, reuse=True)
    assert a.id == b.id and a.name == "Sim Scope" == b.name and len(ap.devices()) == 1 and b.state == "idle"
    c = ap.add_device("scope", simulated=True)                                           # (without reuse another one is made)
    assert c.id != a.id and c.name == "Sim Scope 2" and len(ap.devices()) == 2
    assert ap.add_device("scope", simulated=True, reuse=True).id == a.id                  # (the default name is the first one's)
    ap.device(a).configure(name="Renamed")                                                # (a renamed one, and a left-over of an earlier run)
    assert ap.add_device("scope", simulated=True, reuse=True).id == a.id                  # no "Sim Scope" any more: the first simulated scope is found
    assert [d.name for d in ap.devices("scope")] == ["Renamed", "Sim Scope 2"]            # ... and nothing was added
    ap.device("Sim Scope 2").remove()
    ap.device("Renamed").remove()
    assert ap.add_device("scope", simulated=True, reuse=True).name == "Sim Scope" and len(ap.devices("scope")) == 1     # (none left: one is made)
    p = ap.add_device("psu", name="Bench", simulated=True, reuse=True)
    assert ap.add_device("psu", name="Bench", simulated=True, reuse=True).id == p.id and len(ap.devices("psu")) == 1
    with pytest.raises(ap.ScriptError, match="already a device named 'Bench'"):          # (a name another kind has still raises)
        ap.add_device("scope", name="Bench", simulated=True, reuse=True)
    with pytest.raises(ap.ScriptError, match="already a device named 'Bench'"):
        ap.add_device("psu", name="Bench", simulated=True)
    again = ap.add_device("psu", name="Bench", simulated=True, connect=True, reuse=True)   # (connect applies to the one found)
    assert again.id == p.id and again.state in ("connecting", "running") and again.wait_connected(5) is not None


def test_connect_waits_and_reports_why_it_cannot(host):
    meter = ap.add_device("meter", simulated=True)
    assert meter.connect().connected and meter.state == "running" and meter.info()["samples"] >= 0
    meter.disconnect()
    assert meter.state == "idle"
    real = ap.add_device("meter", name="Real", port="NO-SUCH-PORT")
    with pytest.raises(ap.DeviceError, match="could not connect"):
        real.connect(timeout=10)
    assert real.errors() and real.info()["last_error"]
    ap.disconnect_all()
    assert ap.connect_all(wait=False)[0] == meter


def test_a_scope_runs_triggers_measures_and_reports_refusals(host):
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.set(timebase_s=2e-3)
    s = scope.trigger(source="CH1", edge="fall", level=1.0, sweep="auto", position=0.25)
    assert s["trigger"]["condition"] == "fall" and s["trigger"]["position"] == 0.25
    scope.channel_settings("CH2", enabled=False)
    scope.timebase(per_div=1e-3)
    assert scope.settings()["timebase_s"] == pytest.approx(1e-2) and scope.settings()["channels"]["CH2"]["enabled"] is False
    assert scope.run() == "run"
    f = scope.wait_frame(timeout=5)
    assert f.n == 5000 and set(f.channels) == {"CH1"} and isinstance(f.channels["CH1"], np.ndarray)
    assert scope.frame().seq >= f.seq and scope.status()["run"] == "run" and scope.status()["connected"]
    m = scope.measure("CH1", ["freq", "pk2pk"], frame=f)
    assert m["freq"] == pytest.approx(1000, rel=0.02) and 3.0 < m["pk2pk"] < 4.0
    assert len(scope.capture(2)) == 2
    with pytest.raises(ap.DeviceError, match="at least one channel"):
        scope.channel_settings("CH1", enabled=False)
    with pytest.raises(ap.DeviceError, match="unknown scope setting"):
        scope.set(bogus=1)
    with pytest.raises(ap.ScriptError, match="exactly one"):
        scope.timebase(per_div=1e-3, frame=1e-2)
    with pytest.raises(ap.ScriptError, match="no channel 'CH2'"):
        scope.measure("CH2")
    assert scope.stop() == "stop" and scope.single() == "single"
    t = scope.wait_frame(timeout=5, triggered=True)
    assert t.triggered
    scope.force()
    assert isinstance(scope.autoset(), dict)
    kinds = [e.label for e in ap.events("external")]
    assert "Stop" in kinds and "Single" in kinds and "Autoset" in kinds
    with pytest.raises(ap.DeviceError, match="no reference output"):
        scope.reference_output(True)


def test_the_usbscope50s_reference_output_trigger_and_settings(host):
    scope = ap.add_device("scope", name="USB50", simulated=True, model="usbscope50", connect=True)
    assert scope.hardware.channels == ("CH1",) and scope.hardware.multi_modes == ("comp_off", "comp_on")
    assert scope.settings()["multi"] == "comp_off"
    assert scope.reference_output(True)["multi"] == "comp_on" and scope.status()["settings"]["multi"] == "comp_on"
    assert scope.reference_output(False)["multi"] == "comp_off"
    assert scope.multi("comp_on")["multi"] == "comp_on"
    with pytest.raises(ap.DeviceError):
        scope.multi("out_high")                                                       # (the USBscope50 has no MULTI port)
    scope.channel_settings("CH1", range_v=6.0)
    assert scope.settings()["channels"]["CH1"]["range_v"] == 6.0
    t = scope.trigger(source="CH1", edge="rise", level=1.0, sweep="normal", holdoff=2e-6)
    assert t["trigger"]["sweep"] == "normal" and t["trigger"]["holdoff_s"] == pytest.approx(2e-6)
    with pytest.raises(ap.DeviceError):
        scope.trigger(source="CH2")                                                  # (a single-channel scope)
    assert scope.settings()["multi"] == "comp_on"
    scope.run()
    assert scope.wait_frame(timeout=5).n == 3000
    scope.disconnect()
    assert scope.set(timebase_s=1e-3)["timebase_s"] > 0                              # (settings are kept while disconnected)
    scope.remove()


def test_a_power_supply_is_set_read_and_refuses_what_it_cannot_do(host):
    psu = ap.add_device("psu", simulated=True, connect=True)
    assert psu.set_voltage(3.3) == 3.3 and psu.set_current_limit(0.5) == 0.5
    assert ap.wait_until(lambda: abs(psu.status().get("vset", 0) - 3.3) < 1e-6 and abs(psu.status().get("iset", 0) - 0.5) < 1e-6, 5)
    psu.output(True)
    assert ap.wait_until(lambda: psu.status().get("output") is True, 5)
    assert ap.wait_until(lambda: (psu.voltage() or 0) > 1.0, 5) and psu.current() is not None and psu.power() is not None
    with pytest.raises(ap.DeviceError, match="outside the range"):
        psu.set_voltage(99)
    with pytest.raises(ap.DeviceError, match="outside the range"):
        psu.set_current_limit(50)
    psu.output(False)
    labels = [e.label for e in ap.events("external")]
    assert "3.30 V" in labels and "Limit 0.500 A" in labels and "Output on" in labels and "Output off" in labels
    etp = ap.add_device("psu", name="ETP", simulated=True, model="etp3005a", connect=True)
    assert not etp.has_output_switch
    with pytest.raises(ap.DeviceError, match="no output switch"):
        etp.output(True)
    ap.disconnect_all()
    ap.auto_connect(False)                                                            # (the default connects it again: see the connection tests)
    with pytest.raises(ap.DeviceError, match="not connected"):
        psu.set_voltage(1)


def test_a_multimeter_changes_function_and_reads(host):
    meter = ap.add_device("meter", simulated=True, connect=True)
    assert "VOLT:DC" in meter.functions and meter.function == "VOLT:DC"
    assert ap.wait_until(lambda: meter.read() is not None, 5)
    meter.set_speed("F")
    meter.set_function("RES")
    assert ap.wait_until(lambda: meter.function == "RES", 5)
    with pytest.raises(ap.DeviceError):
        meter.set_function("NOPE")
    assert isinstance(meter.measure(timeout=5), float)
    keith = ap.add_device("meter", name="Keithley", simulated=True, model="dmm6500")
    assert "VOLT:DC" in keith.functions and "TEMP" in keith.functions


def test_an_attenuator_sets_channels_and_refuses_out_of_range(host):
    att = ap.add_device("attenuator", simulated=True, connect=True)
    assert att.channel_count == 4
    assert att.set(1, 12.5) == 12.5 and att.set_all(10) == 10
    assert att.set_many({1: 5.0, 2: 20.0}) == {1: 5.0, 2: 20.0}
    assert ap.wait_until(lambda: att.get()[:2] == [5.0, 20.0], 5)
    with pytest.raises(ap.DeviceError):
        att.set(9, 1)
    with pytest.raises(ap.DeviceError):
        att.set(1, 500)
    labels = [e.label for e in ap.events("external")]
    assert "CH1 12.5 dB" in labels and "all 10 dB" in labels


def test_a_chamber_takes_a_setpoint_and_starts_only_when_told(host):
    ch = ap.add_device("chamber", simulated=True, connect=True)
    assert ap.wait_until(lambda: ch.temperature() is not None, 5)
    assert ch.set_setpoint(40.0) == 40.0
    assert ap.wait_until(lambda: ch.setpoint == 40.0, 5) and ch.status()["running"] is False
    assert ch.start()["running"] is True
    assert ch.stop()["running"] is False
    with pytest.raises(ap.DeviceError, match="outside the range"):
        ch.set_setpoint(900)
    ch.quit_error()


def test_a_uart_is_read_and_waited_for(host):
    u = ap.add_device("uart", simulated=True, connect=True)
    mark = u.mark()
    line = u.wait_for("wake", timeout=10)
    assert isinstance(line, ap.Line) and "wake" in line.text and line.source == u.id and line.seq >= mark and not line.notice
    assert line.t > 0
    assert any(ln.notice for ln in u.lines(notices=True)) and not any(ln.notice for ln in u.lines())
    assert u.tail(2) and len(u.lines(n=1)) == 1
    with pytest.raises(TimeoutError, match="no-such-text"):
        u.wait_for("no-such-text", timeout=0.3)
    assert u.wait_for(r"wake #\d+", timeout=5, regex=True, since=mark).text.startswith("<inf>")
    assert isinstance(u.fields(), dict)


def test_a_ppk2_gives_current_statistics_peaks_and_activity(host):
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    assert ap.wait_until(lambda: ppk.current() is not None, 5)
    ap.sleep(3.2)
    s = ppk.stats(seconds=3)
    assert s["samples"] > 100_000 and s["mean"] > 1e-5 and s["max"] > 5e-3 and s["min"] < 1e-4 and s["duration"] == pytest.approx(3, rel=0.05)
    assert s["charge"] == pytest.approx(s["mean"] * s["duration"], rel=0.05) and s["voltage"] is None and s["energy"] is None
    assert ppk.stats(t0=s["t0"], t1=s["t0"] + 1)["duration"] == pytest.approx(1, rel=0.05)
    peaks = ppk.peaks(threshold=2e-3, seconds=3)
    assert 2 <= len(peaks) <= 5 and all(p["peak"] > 2e-3 and p["duration"] > 0 for p in peaks)
    assert ppk.peaks(seconds=3) is not None
    act = ppk.activity(seconds=3)
    assert {p["state"] for p in act["periods"]} == {"sleep", "active"} and act["threshold"] > 0 and "Sleep time" in act["summary"]
    assert ppk.mode == "ampere" and ppk.voltage() is None
    with pytest.raises(ap.DeviceError, match="ampere mode"):
        ppk.set_voltage(3.0)
    src = ap.add_device("ppk2", name="Src", simulated=True, mode="source", source_mv=3300, connect=True)
    assert src.mode == "source" and src.voltage() == 3.3 and src.set_voltage(2.5) == 2.5
    assert ap.wait_until(lambda: src.stats(seconds=1) is not None, 5)
    src.power(False)
    labels = [e.label for e in ap.events("external")]
    assert "2.50 V" in labels and "DUT off" in labels
    with pytest.raises(ap.DeviceError, match="outside the range"):
        src.set_voltage(9)


def test_channels_list_read_and_wait_for_data(host):
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    psu = ap.add_device("psu", name="Sup", simulated=True, connect=True)
    assert ap.wait_until(lambda: ppk.current() is not None and psu.voltage() is not None, 5)
    labels = [c.label for c in ap.channels()]
    assert "Sim PPK2 · I" in labels and "Sup · V" in labels and [c.name for c in ap.channels(source=psu)] == ["V", "I", "P", "Vset"]
    assert [c.kind for c in ap.channels(kind="power")] == ["power"] and not ap.channels(kind="field")
    ch = ap.channel("Sim PPK2 · I")
    assert ch.unit == "A" and ch.source == ppk.id and ch.session == "live" and ch.alive() and ch.age() < 1
    t, v = ch.window(1.0)
    assert len(t) > 10 and t.max() <= 0.01 and ch.stats(1.0)["n"] > 0 and len(ch.values(0.5)[0]) > 0
    assert ap.channel(psu, "V").key == ap.channel("Sup", "V").key and ap.channel(psu, "V").unit == "V"
    assert ap.read("Sup", "Vset") is not None and ap.read(ch.key) is not None
    assert isinstance(ch.wait(timeout=5), float) and ch.wait(lambda x: x > 0, timeout=5) > 0
    with pytest.raises(ap.ScriptError, match="no channel 'nope'.*Sim PPK2"):
        ap.channel("nope")
    with pytest.raises(TimeoutError):
        ch.wait(lambda x: x < -1, timeout=0.3)
    assert [c.name for c in ppk.channels()] == ["I"] and ppk.latest()["I"] is not None


def test_markers_annotations_and_events(host):
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    assert ap.wait_until(lambda: ppk.current() is not None, 5)
    t0 = ap.now()
    m = ap.marker("first", source=ppk)
    a = ap.annotate("a note", source=ppk)
    b = ap.annotate("far", t=t0 + 1.0, y=1e-3, color="#ff0000", source=None)
    assert m.kind == "marker" and m.source == ppk.id and a.data["shape"] == "text" and a.data["y"] > 0
    assert b.data["y"] == pytest.approx(1000.0) and b.color == "#ff0000" and b.t == pytest.approx(t0 + 1.0)
    got = ap.events(["marker", "annotation"])
    assert [e.label for e in got] == ["first", "a note", "far"] and ap.events("marker", source=ppk) == [m]
    assert [e.label for e in ap.events(since=t0 + 0.5)] == ["far"] and ap.events(until=t0 - 1) == []
    assert ap.remove_event(b) and [e.label for e in ap.events("annotation")] == ["a note"] and not ap.remove_event(b)
    with pytest.raises(ap.ScriptError, match="unknown event kind"):
        ap.events("nonsense")
    import threading
    threading.Timer(0.3, lambda: ap.marker("later")).start()
    ev = ap.wait_event("lat", kinds="marker", timeout=5)
    assert ev.label == "later"
    with pytest.raises(TimeoutError):
        ap.wait_event("never", timeout=0.2)


def test_the_sweep_lists_targets_parses_programs_and_runs_them(host):
    psu = ap.add_device("psu", simulated=True, connect=True)
    att = ap.add_device("attenuator", simulated=True, connect=True)
    keys = [t.key for t in ap.sweep.targets()]
    assert f"{psu.id}|voltage" in keys and f"{psu.id}|current" in keys and f"{att.id}|att:all" in keys and f"{att.id}|att:4" in keys
    t = ap.sweep.target(psu, "current")
    assert t.unit == "A" and t.hi == 5.0 and t.lo == 0.0 and t.note == "" and t.title == f"{psu.name} · Current limit"
    assert ap.sweep.target(psu).param == "voltage" and ap.sweep.target(f"{psu.id}|voltage") == ap.sweep.target(psu.name, "voltage")
    prog = ap.sweep.parse("1V 0.2s, ramp 2V 0.4s, repeat 2, then return", psu)
    assert prog.repeat == 2 and prog.end_action == "initial" and [s.value for s in prog.segments] == [1000, 2000]
    run = ap.sweep.run(psu, prog)
    assert run.done and run.state == "finished" and run.error == "" and run.value == pytest.approx(1.0)
    assert ap.wait_until(lambda: abs(psu.status()["vset"] - 1.0) < 1e-6, 5)                      # "then return": back to the first value
    run = ap.sweep.run(psu, [(1.5, 0.2), (2.5, 0.3, "ramp")], time_scale=2.0)
    assert run.progress()["state"] == "finished" and run.value == pytest.approx(2.5)
    assert ap.wait_until(lambda: abs(psu.status()["vset"] - 2.5) < 1e-6, 5)
    run = ap.sweep.run(ap.sweep.target(att, "att:all"), "10 dB 0.3s, 20 dB 0.3s")
    assert run.state == "finished" and ap.wait_until(lambda: att.get() == [20.0] * 4, 5)
    sweeps = [e.label for e in ap.events("external")]
    assert "1.00 V" in sweeps and any("all 20 dB" in x for x in sweeps)
    slow = ap.sweep.run(psu, "1V 30s", wait=False)
    assert slow.state == "running" and not slow.done
    slow.pause()
    assert slow.state == "paused"
    slow.resume()
    slow.stop()
    assert slow.done and slow.state == "idle"
    with pytest.raises(TimeoutError):
        ap.sweep.run(psu, "1V 30s", timeout=0.2)
    assert ap.sweep.run(psu, "1V 30s", wait=False).stop() is None


def test_a_sweep_refuses_what_the_card_refuses(host):
    psu = ap.add_device("psu", simulated=True)
    ap.auto_connect(False)
    with pytest.raises(ap.DeviceError, match="not connected"):
        ap.sweep.run(psu, "1V 1s")
    ap.auto_connect(True)
    psu.connect()
    with pytest.raises(ap.ScriptError, match="outside the"):
        ap.sweep.run(psu, "99V 1s")
    with pytest.raises(ap.ScriptError, match="Cannot read"):
        ap.sweep.run(psu, "banana")
    with pytest.raises(ap.ScriptError, match="Cannot read"):
        ap.sweep.parse("banana", psu)
    with pytest.raises(ap.ScriptError, match="no steps"):
        ap.sweep.run(psu, [])
    with pytest.raises(ap.ScriptError, match="third item"):
        ap.sweep.program([(1, 1, "bounce")])
    with pytest.raises(ap.ScriptError, match="write"):
        ap.sweep.program([3])
    etp = ap.add_device("psu", name="ETP", simulated=True, model="etp3005a", connect=True)
    with pytest.raises(ap.ScriptError, match="cannot be switched off"):
        ap.sweep.run(etp, "1V 1s, then off")
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    with pytest.raises(ap.DeviceError, match="Ampere Meter mode"):
        ap.sweep.run(ppk, "3V 1s")
    assert [t.note for t in ap.sweep.targets() if t.source == ppk.id] == ["in Ampere Meter mode (it cannot drive a voltage)"]
    with pytest.raises(ap.ScriptError, match="nothing to sweep"):
        ap.sweep.target("nope|voltage")
    with pytest.raises(ap.ScriptError, match="no sweepable quantity"):
        ap.sweep.target(ap.add_device("uart", simulated=True))


def test_a_sweep_a_script_started_is_stopped_when_the_script_ends(host):
    psu = ap.add_device("psu", simulated=True, connect=True)
    src = "import ampersift as ap\nrun = ap.sweep.run(ap.psu(), '1V 60s', wait=False)\nap.sleep(0.3)\nprint(run.state)\n"
    r = run_script(host, src)
    assert r.stdout_text == "running\n" and r.namespace["run"].state != "running" and r.namespace["run"].done
    src = src.replace("wait=False", "wait=False, detach=True")
    r = run_script(host, src)
    run = r.namespace["run"]
    assert run.state == "running"
    run.stop()
    assert psu.connected


def test_recording_start_pause_stop_and_open(host, tmp_path):
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    assert ap.recording.state() == "idle" and not ap.recording.active() and ap.recording.stop() is None and ap.recording.stats() == {}
    with pytest.raises(ap.ScriptError, match="no recording was started"):
        ap.recording.pause()
    folder = ap.recording.start("unit")
    assert folder.parent == ap.recording.folder() == tmp_path / "rec" and ap.recording.state() == "recording" and ap.recording.active()
    with pytest.raises(ap.ScriptError, match="already recording"):
        ap.recording.start("again")
    ap.marker("in the recording")
    ap.sleep(1.0)
    ap.recording.pause()
    assert ap.recording.state() == "paused"
    ap.recording.resume()
    assert ap.recording.state() == "recording" and ap.recording.stats()["samples"] > 0 and ap.recording.path() == folder
    ap.sleep(0.3)
    assert ap.recording.stop() == folder and ap.recording.state() == "stopped"
    assert ap.recording.list_recordings() == [folder]
    rec = ap.recording.open(folder)
    assert rec.name and rec.path == folder
    assert [c.label for c in ap.channels(session=rec.id)] == [f"{ppk.name} [{rec.name}] · I"]
    assert [e.label for e in ap.events("marker", session=rec.id)] == ["in the recording"]
    ap.recording.close(rec)
    assert ap.channels(session=rec.id) == []
    with pytest.raises(ap.ScriptError, match="cannot open the recording"):
        ap.recording.open(tmp_path / "missing")
    with pytest.raises(ap.ScriptError, match="no session"):
        ap.events(session="nope")


def test_export_writes_csv_json_and_window_recordings(host, tmp_path):
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    meter = ap.add_device("meter", simulated=True, connect=True)
    uart = ap.add_device("uart", simulated=True, connect=True)
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.run()
    frame = scope.wait_frame(5)
    uart.wait_for("wake", timeout=10)
    assert ap.wait_until(lambda: meter.read() is not None and ppk.stats(seconds=1) is not None, 5)
    ap.sleep(1.2)
    rows = ap.export.csv(ppk, tmp_path / "raw.csv", seconds=0.2)
    text = (tmp_path / "raw.csv").read_text(encoding="utf-8")
    assert abs(rows - 20_000) < 500 and text.startswith("# source=Sim PPK2") and "time_s,current_uA" in text
    rows = ap.export.csv(ppk, tmp_path / "env.csv", seconds=1, mode="envelope")
    assert rows > 100 and "min_uA,max_uA,mean_uA" in (tmp_path / "env.csv").read_text(encoding="utf-8")
    assert ap.export.csv(meter, tmp_path / "meter.csv", seconds=5) > 0
    assert (tmp_path / "meter.csv").read_text(encoding="utf-8").splitlines()[0].startswith("time_s,wall_s,DCV [V]")
    assert ap.export.csv(uart, tmp_path / "uart.csv") > 0 and "wake" in (tmp_path / "uart.csv").read_text(encoding="utf-8")
    assert ap.export.log(tmp_path / "log.csv", uart) == ap.export.csv(uart, tmp_path / "uart2.csv") and ap.export.log(tmp_path / "all.csv") > 0
    assert ap.export.csv(scope, tmp_path / "scope.csv") == 5000 == ap.export.frame(frame, tmp_path / "frame.csv")
    assert (tmp_path / "frame.csv").read_text(encoding="utf-8").splitlines()[1] == "time_s,CH1_V,CH2_V"
    path = ap.export.analysis(tmp_path / "a.json", mean=np.float64(1.5), runs=[1, 2], note="x")
    import json
    assert json.loads(path.read_text(encoding="utf-8")) == {"mean": 1.5, "runs": [1, 2], "note": "x"}
    ap.marker("m")
    assert ap.export.events_csv(tmp_path / "ev.csv") >= 1
    t1 = ap.now()
    win = ap.export.window_recording(t1 - 1.0, t1, name="slice")
    assert win.is_dir() and (win / "manifest.json").exists() and win.parent == ap.recording.folder()
    with pytest.raises(ap.DeviceError, match="has not delivered a frame"):
        ap.export.frame(ap.add_device("scope", name="Idle", simulated=True), tmp_path / "x.csv")
    with pytest.raises(ap.DeviceError, match="is not an oscilloscope"):
        ap.export.frame(ppk, tmp_path / "x.csv")
    with pytest.raises(ap.ScriptError, match="no session"):
        ap.export.log(tmp_path / "x.csv", session="nope")


def test_uart_rules_turn_lines_into_events(host):
    u = ap.add_device("uart", simulated=True)
    r = ap.rules.add("wake-up", "wake #", source=u, color="#ff0000")
    assert r["name"] == "wake-up" and r["source_ids"] == [u.id] and ap.rules.all() == [r] and host.ctx.rules[0].name == "wake-up"
    assert host.ctx.manager.rule_engine.rules[0].name == "wake-up"
    u.connect()
    ev = ap.wait_event("wake-up", kinds="pattern", timeout=10)
    assert ev.kind == "pattern" and ev.source == u.id and ev.color == "#ff0000"
    with pytest.raises(ap.ScriptError, match="not a valid regular expression"):
        ap.rules.add("bad", "(", regex=True)
    assert ap.rules.set_enabled("wake-up", False) and ap.rules.all()[0]["enabled"] is False and not ap.rules.set_enabled("zzz", True)
    assert ap.rules.remove(r) and ap.rules.all() == [] and not ap.rules.remove("wake-up")
    ap.rules.add("x", "y")
    ap.rules.clear()
    assert ap.rules.all() == []


def test_profiles_save_load_and_delete(host):
    ap.add_device("psu", name="A", simulated=True)
    ap.add_device("scope", name="B", simulated=True)
    ap.rules.add("r", "p")
    assert ap.profiles.names() == []
    ap.profiles.save("bench")
    assert ap.profiles.names() == ["bench"] and host.ctx.active_profile == "bench"
    ap.devices()[0].remove()
    ap.rules.clear()
    assert [d.name for d in ap.devices()] == ["B"]
    assert ap.profiles.load("bench") == ["A", "B"]
    assert [d.name for d in ap.devices()] == ["A", "B"] and ap.rules.all()[0]["name"] == "r"
    with pytest.raises(ap.ScriptError, match="no profile 'zz'.*bench"):
        ap.profiles.load("zz")
    with pytest.raises(ap.ScriptError, match="needs a name"):
        ap.profiles.save("  ")
    ap.profiles.delete("bench")
    assert ap.profiles.names() == []


def test_raw_access_and_workspace_calls_without_a_window(host):
    assert ap.context() is host.ctx and ap.manager() is host.ctx.manager
    assert ap.call_gui(lambda x: x + 1, 1) == 2
    with pytest.raises(ap.ScriptError, match="no application window"):
        ap.workspace.tabs()
    assert "dashboard" in ap.workspace.presets() and "scripts" in ap.workspace.panel_types()
    assert ap.workspace.layouts() == []
    ap.workspace.live_window(30)
    assert host.ctx.live_window_s == 30.0
    ap.workspace.pause_display(True)
    assert host.ctx.display_paused
    ap.workspace.pause_display(False)
    ap.workspace.downsample(4)
    assert host.ctx.display_factor == 4.0
    dev = ap.add_device("psu", simulated=True)
    ap.workspace.focus(dev)
    assert host.ctx.focus_source == dev.id
    ap.workspace.focus(None)
    assert host.ctx.focus_source == ""
    ap.workspace.status("hello")
    for call in (lambda: ap.workspace.load_layout("none"), lambda: ap.workspace.open_tab("dashboard"), ap.workspace.current_tab,
                 lambda: ap.workspace.add_panel("w_gauge"), lambda: ap.workspace.screenshot("x.png"), ap.workspace.reset_layout,
                 lambda: ap.workspace.plot("p"), lambda: ap.workspace.tab("t"), lambda: ap.workspace.panel("w_gauge")):
        with pytest.raises(ap.ScriptError, match="no application window"):
            call()


def test_log_levels_and_script_paths(host):
    r = run_script(host, "import ampersift as ap\nap.log('a', 1, sep='-')\nap.log('b', level='warning')\nap.log('c', level='error')\n"
                         "print(repr(ap.script_path()))\n")
    out = r.stdout_text
    assert "a-1" in out and "''" in out and "WARN  b" in r.stderr_text and "ERROR c" in r.stderr_text
    assert out.split()[0].count(":") == 2


# =================================================================================================== connections
USER_SNIPPET = ("import ampersift as ap\n"
                "usb = ap.scope(\"USBscope50\")\n"
                "usb.channel_settings(\"CH1\", range_v=6.0)\n"
                "usb.trigger(source=\"CH1\", edge=\"rise\", level=1.0, sweep=\"normal\")\n"
                "usb.single()\n"
                "print(usb.state)\n"
                "frame = usb.wait_frame(timeout=5)\n"
                "print(frame.n)\n")


def test_a_script_drives_a_scope_that_was_never_connected(host):
    ap.add_device("scope", name="USBscope50", simulated=True, model="usbscope50")           # in the sidebar, not connected
    r = run_script(host, USER_SNIPPET)
    assert r.state == runtime.FINISHED, (r.failure and r.failure.text) or r.stderr_text
    assert r.stdout_text.split() == ["running", "3000"]
    usb = ap.scope("USBscope50")
    assert usb.connected and ap.wait_until(lambda: usb.status()["run"] == "stop", 5)                         # (single: one frame, then stop)


CONNECTING_CALLS = [
    ("scope", {}, lambda d: d.run(), lambda r, d: r == "run"),
    ("scope", {}, lambda d: d.wait_frame(timeout=5), lambda r, d: r.n == 5000),
    ("scope", {}, lambda d: d.multi("out_high"), lambda r, d: r["multi"] == "out_high"),
    ("scope", {"model": "usbscope50"}, lambda d: d.reference_output(True), lambda r, d: r["multi"] == "comp_on"),
    ("psu", {}, lambda d: d.set_voltage(3.3), lambda r, d: r == 3.3),
    ("psu", {}, lambda d: d.set_current_limit(0.5), lambda r, d: r == 0.5),
    ("psu", {}, lambda d: d.output(True), lambda r, d: r is None),
    ("psu", {}, lambda d: d.voltage(), lambda r, d: isinstance(r, float)),
    ("meter", {}, lambda d: d.read(), lambda r, d: isinstance(r, float)),
    ("meter", {}, lambda d: d.measure(timeout=5), lambda r, d: isinstance(r, float)),
    ("meter", {}, lambda d: d.set_speed("F"), lambda r, d: r is None),
    ("ppk2", {}, lambda d: d.current(), lambda r, d: isinstance(r, float)),
    ("ppk2", {"mode": "source"}, lambda d: d.set_voltage(2.5), lambda r, d: r == 2.5),
    ("attenuator", {}, lambda d: d.set(1, 10), lambda r, d: r == 10.0),
    ("attenuator", {}, lambda d: d.get(), lambda r, d: len(r) == 4),
    ("chamber", {}, lambda d: d.temperature(), lambda r, d: isinstance(r, float)),
    ("chamber", {}, lambda d: d.set_setpoint(30), lambda r, d: r == 30.0),
    ("uart", {}, lambda d: d.wait_for("wake", timeout=10), lambda r, d: "wake" in r.text),
]


@pytest.mark.parametrize("kind, params, call, check", CONNECTING_CALLS, ids=[f"{c[0]}-{i}" for i, c in enumerate(CONNECTING_CALLS)])
def test_a_call_that_needs_the_device_connects_it_first(host, kind, params, call, check):
    d = ap.add_device(kind, simulated=True, **params)
    assert d.state == "idle" and not d.connected and ap.auto_connect() is True
    result = call(d)
    assert d.connected and check(result, d), result


def test_saved_scope_settings_do_not_connect_and_are_applied_when_it_does(host):
    scope = ap.add_device("scope", simulated=True)
    scope.set(timebase_s=2e-3)
    scope.trigger(source="CH1", edge="fall", level=1.0)
    scope.timebase(per_div=1e-3)
    scope.channel_settings("CH1", range_v=5.0)
    assert scope.state == "idle" and scope.settings()["trigger"]["condition"] == "fall" and scope.settings()["timebase_s"] == pytest.approx(1e-2)
    f = scope.wait_frame(timeout=5)                                                 # (this one connects)
    assert scope.connected and f.sample_rate == pytest.approx(5000 / 1e-2) and scope.status()["settings"]["trigger"]["condition"] == "fall"


def test_inspection_calls_never_connect_anything(host):
    d = {k: ap.add_device(k, simulated=True) for k in ("ppk2", "otii", "uart", "meter", "psu", "attenuator", "chamber", "scope")}
    for dev in d.values():
        assert dev.name and dev.kind_label and dev.color and dev.simulated and dev.params is not None and dev.spec and dev.id
        assert dev.state == "idle" and not dev.connected and dev.info()["state"] == "idle" and isinstance(dev.errors(), list)
        assert isinstance(dev.latest(), dict) and isinstance(dev.channels(), list)
    ppk, uart, psu, att, ch, scope, meter = d["ppk2"], d["uart"], d["psu"], d["attenuator"], d["chamber"], d["scope"], d["meter"]
    assert ppk.mode == "ampere" and ppk.stats(seconds=1) is None and ppk.peaks(seconds=1) == [] and ppk.activity(seconds=1) is None
    assert ppk.voltage() is None and uart.mark() >= 0 and uart.lines() == [] and uart.tail() == [] and uart.fields() == {}
    assert psu.status() == {} and psu.max_voltage > 0 and psu.has_output_switch and att.status() == {} and att.channel_count == 4
    assert ch.status() == {} and ch.setpoint is None
    assert meter.function and "VOLT:DC" in meter.functions
    assert scope.status()["connected"] is False and scope.settings()["timebase_s"] > 0 and scope.hardware.channels and scope.frame() is None
    scope.set(timebase_s=1e-3)
    scope.trigger(level=1.0)
    scope.timebase(per_div=1e-3)
    scope.channel_settings("CH1", range_v=5.0)
    with pytest.raises(ap.DeviceError, match="has not delivered a frame"):
        scope.measure()
    assert ap.channels() and ap.channel(psu, "V").latest() is None and ap.read(psu, "V") is None
    assert ap.channel(psu, "V").alive() and ap.sweep.targets() and ap.sweep.target(psu).param == "voltage"
    assert ap.events() == [] and ap.recording.state() == "idle" and ap.profiles.names() == [] and ap.rules.all() == []
    ap.marker("a marker")
    assert all(dev.state == "idle" for dev in d.values())


def test_with_auto_connect_off_a_call_says_how_to_connect(host):
    assert ap.auto_connect() is True and ap.auto_connect(False) is False and ap.auto_connect() is False
    scope = ap.add_device("scope", name="USBscope50", simulated=True, model="usbscope50")
    others = {"psu": ap.add_device("psu", simulated=True), "meter": ap.add_device("meter", simulated=True),
              "ppk2": ap.add_device("ppk2", simulated=True), "uart": ap.add_device("uart", simulated=True),
              "attenuator": ap.add_device("attenuator", simulated=True), "chamber": ap.add_device("chamber", simulated=True)}
    calls = [lambda: scope.single(), lambda: scope.wait_frame(1), lambda: scope.multi("comp_on"), lambda: scope.reference_output(True),
             lambda: others["psu"].set_voltage(1), lambda: others["psu"].voltage(), lambda: others["meter"].read(),
             lambda: others["ppk2"].current(), lambda: others["uart"].wait_for("wake", timeout=1), lambda: others["attenuator"].set(1, 5),
             lambda: others["chamber"].start(), lambda: ap.channel(others["psu"], "V").wait(timeout=1),
             lambda: ap.sweep.run(others["psu"], "1V 0.3s")]
    for call in calls:
        with pytest.raises(ap.DeviceError) as e:
            call()
        text = str(e.value)
        assert "is not connected" in text and "connect()" in text and "ap.connect_all()" in text and "ap.auto_connect(True)" in text, text
        assert e.value.hint and e.value.message.endswith("is not connected.")
    assert scope.state == "idle" and all(d.state == "idle" for d in others.values())
    scope.set(timebase_s=2e-3)                                                      # (saved settings still work)
    scope.connect()                                                                 # explicit control
    assert scope.single() == "single"
    others["psu"].connect()
    assert others["psu"].set_voltage(2.0) == 2.0
    assert ap.auto_connect(True) is True
    assert others["meter"].read() is not None and others["meter"].connected                  # (on again: the call connects it)


def test_a_device_that_cannot_connect_raises_with_its_reason_and_hint(host):
    u = ap.add_device("uart", name="Real", port="NO-SUCH-PORT")
    with pytest.raises(ap.DeviceError) as e:
        u.wait_for("x", timeout=1)
    assert e.value.message.startswith("Real could not connect: ") and len(e.value.message) > 30 and not isinstance(e.value, TimeoutError)
    assert e.value.hint and e.value.hint in str(e.value) and not u.connected
    m = ap.add_device("meter", name="Real DMM", port="NO-SUCH-PORT")
    with pytest.raises(ap.DeviceError, match="Real DMM could not connect"):
        m.read()
    with pytest.raises(ap.DeviceError, match="Real DMM could not connect"):
        m.set_function("RES")
    with pytest.raises(ap.DeviceError, match="could not connect"):
        ap.sweep.run(ap.add_device("psu", name="Real PSU", port="NO-SUCH-PORT"), "1V 0.3s")


def test_a_connection_that_does_not_happen_times_out_and_stop_ends_the_wait(host, monkeypatch):
    from app.devices.manager import SourceManager
    monkeypatch.setattr(SourceManager, "connect", lambda self, sid: None)           # (it never connects: the call waits)
    psu = ap.add_device("psu", simulated=True)
    assert ap.auto_connect(True, timeout=0.3) is True
    t0 = time.monotonic()
    with pytest.raises(ap.DeviceError, match="did not connect within 0.3 s") as e:
        psu.set_voltage(1)
    assert time.monotonic() - t0 < 3 and e.value.hint and not isinstance(e.value, TimeoutError)
    r = runtime.ScriptRun(host, "import ampersift as ap\nap.psu().set_voltage(1)\nprint('not reached')\n").start()
    time.sleep(0.5)
    assert r.alive                                                                  # (the default 10 s wait is going on)
    r.stop()
    assert pump_until(lambda: not r.alive, 5)
    assert r.state == runtime.STOPPED and r.stdout_text == "" and r.elapsed_s < 5


def test_channel_wait_connects_but_reading_a_channel_does_not(host):
    psu = ap.add_device("psu", simulated=True)
    ch = ap.channel(psu, "V")
    assert ch.latest() is None and ch.stats(1.0) is None and len(ch.window(1.0)[0]) == 0 and psu.state == "idle"
    assert isinstance(ch.wait(timeout=10), float)
    assert psu.connected


def test_a_sweep_connects_its_device_like_any_other_call(host):
    psu = ap.add_device("psu", simulated=True)
    run = ap.sweep.run(psu, "1V 0.3s, 2V 0.3s")
    assert psu.connected and run.state == "finished" and run.value == pytest.approx(2.0)


def test_the_switch_belongs_to_the_script_and_ends_with_it(host):
    src = "import ampersift as ap\nprint(ap.auto_connect())\nprint(ap.auto_connect(False))\nprint(ap.auto_connect())\n"
    r = run_script(host, src)
    assert r.stdout_text.split() == ["True", "False", "False"] and r.state == runtime.FINISHED
    assert ap.auto_connect() is True                                                # (the caller's own setting is untouched)
    assert run_script(host, "import ampersift as ap\nprint(ap.auto_connect())\n").stdout_text.strip() == "True"      # (and the next script starts on)
    r = run_script(host, "import ampersift as ap\nap.auto_connect(False, timeout=2)\ndev = ap.add_device('psu', simulated=True)\n"
                         "try:\n    dev.set_voltage(1)\nexcept ap.DeviceError as e:\n    print('refused', 'connect()' in str(e))\n"
                         "t = ap.thread(lambda: print('thread', ap.auto_connect()))\nt.join()\n"
                         "print(ap.auto_connect(), dev.state)\n")
    assert r.stdout_text.split("\n")[:3] == ["refused True", "thread False", "False idle"], r.stdout_text
    assert ap.auto_connect() is True
    ap.psu().set_voltage(1)                                                         # (on again: this connects it)
    assert ap.psu().connected
    ap.auto_connect(False)
    assert ap.auto_connect() is False
    runtime.bind_host(host)                                                         # (a new binding starts from the defaults)
    assert ap.auto_connect() is True


def test_a_missing_device_lists_the_devices_there_are(host):
    ap.add_device("psu", name="Bench", simulated=True)
    ap.add_device("scope", name="USBscope50", simulated=True, model="usbscope50")
    with pytest.raises(ap.DeviceError) as e:
        ap.scope("USBscope")
    msg = str(e.value)
    assert "no oscilloscope named 'USBscope'" in msg and "'Bench' (power supply)" in msg and "'USBscope50' (oscilloscope)" in msg
    with pytest.raises(ap.DeviceError, match="no oscilloscope named 'Bench'.*'Bench' \\(power supply\\)"):
        ap.scope("Bench")                                                           # (it exists, as another kind)
    with pytest.raises(ap.DeviceError, match="no device named 'zz'.*'Bench'"):
        ap.device("zz")
    with pytest.raises(ap.DeviceError, match="There is no multimeter \\(the devices are: 'Bench' \\(power supply\\)"):
        ap.meter()


# ========================================================================================================== paths
def test_export_makes_the_missing_folders_and_takes_str_and_path(host, tmp_path):
    from pathlib import Path
    scope = ap.add_device("scope", simulated=True)
    scope.run()
    frame = scope.wait_frame(5)                                                      # (the case of a script writing to a folder that is not there)
    out = tmp_path / "data" / "frames" / "frame.csv"
    assert ap.export.frame(frame, out) == 5000 and out.read_text(encoding="utf-8").splitlines()[1] == "time_s,CH1_V,CH2_V"
    assert ap.export.frame(scope, str(tmp_path / "d2" / "e2" / "f.csv")) == 5000 and (tmp_path / "d2" / "e2" / "f.csv").exists()
    got = ap.export.analysis(str(tmp_path / "a" / "b" / "c" / "x.json"), v=1)
    assert isinstance(got, Path) and got == tmp_path / "a" / "b" / "c" / "x.json" and got.exists()
    got = ap.export.analysis(tmp_path / "d" / "e" / "y.json", v=2)
    assert isinstance(got, Path) and got == tmp_path / "d" / "e" / "y.json" and got.exists()
    ppk, meter, uart = (ap.add_device(k, simulated=True, connect=True) for k in ("ppk2", "meter", "uart"))
    uart.wait_for("wake", timeout=10)
    assert ap.wait_until(lambda: meter.read() is not None and ppk.stats(seconds=0.5) is not None, 5)
    ap.sleep(0.6)
    assert ap.export.csv(ppk, tmp_path / "n1" / "ppk.csv", seconds=0.2) > 1000 and (tmp_path / "n1" / "ppk.csv").exists()
    assert ap.export.csv(meter, str(tmp_path / "n2" / "m.csv"), seconds=5) > 0 and (tmp_path / "n2" / "m.csv").exists()
    assert ap.export.csv(uart, tmp_path / "n3" / "u.csv") > 0 and ap.export.log(tmp_path / "n4" / "l.csv", uart) > 0
    assert ap.export.csv(scope, tmp_path / "n5" / "s.csv") == 5000 and ap.export.log(tmp_path / "n6" / "all.csv") > 0
    ap.marker("m")
    assert ap.export.events_csv(tmp_path / "n7" / "e.csv") >= 1
    assert all((tmp_path / d).is_dir() for d in ("n1", "n2", "n3", "n4", "n5", "n6", "n7"))


def test_a_failed_export_makes_no_folders(host, tmp_path):
    ppk = ap.add_device("ppk2", simulated=True)
    with pytest.raises(ap.DeviceError, match="is not an oscilloscope"):
        ap.export.frame(ppk, tmp_path / "never" / "f.csv")
    with pytest.raises(ap.ScriptError, match="mode must be"):
        ap.export.csv(ppk, tmp_path / "never" / "p.csv", mode="bogus")
    with pytest.raises(ap.ScriptError, match="no session"):
        ap.export.log(tmp_path / "never" / "l.csv", session="nope")
    assert not (tmp_path / "never").exists()


def test_the_home_folder_is_expanded(host, tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    got = ap.export.analysis("~/exports/x.json", v=1)
    assert got == home / "exports" / "x.json" and got.exists() and ap.resolve_path("~/y.txt") == home / "y.txt"


def test_a_relative_path_is_taken_from_the_scripts_folder_never_the_working_directory(host, tmp_path, monkeypatch):
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    src = ("import ampersift as ap\n"
           "p = ap.export.analysis('out/r.json', a=1)\n"
           "print(p)\n"
           "print(ap.resolve_path('q.txt'), ap.resolve_path('sub/../z.txt'))\n"
           "print(ap.script_dir())\n")
    saved = tmp_path / "proj" / "run.py"                                             # a saved script: its own folder (made on demand)
    r = run_script(host, src, str(saved))
    assert r.state == runtime.FINISHED, (r.failure and r.failure.text) or r.stderr_text
    assert r.stdout_text.split("\n")[:3] == [str(tmp_path / "proj" / "out" / "r.json"),
                                              f"{tmp_path / 'proj' / 'q.txt'} {tmp_path / 'proj' / 'z.txt'}", str(tmp_path / "proj")]
    assert (tmp_path / "proj" / "out" / "r.json").exists()
    r = run_script(host, src)                                                        # an unsaved one: <config dir>/scripts
    assert r.state == runtime.FINISHED
    assert r.stdout_text.split("\n")[0] == str(tmp_path / "scripts" / "out" / "r.json") and (tmp_path / "scripts" / "out" / "r.json").exists()
    assert ap.export.analysis("direct.json", v=1) == tmp_path / "scripts" / "direct.json"      # (outside any script: the same folder)
    assert list(elsewhere.iterdir()) == []                                           # nothing in the working directory
    absolute = tmp_path / "abs" / "a.json"
    assert ap.export.analysis(absolute, v=1) == absolute and ap.resolve_path(absolute) == absolute


def test_the_console_notes_the_full_path_of_each_file_written_and_stays_quiet_in_a_loop(host, tmp_path):
    path = tmp_path / "loop" / "run.py"
    src = ("import ampersift as ap\n"
           "for i in range(30):\n"
           "    ap.export.analysis(f'files/f{i}.json', i=i)\n"
           "print('done')\n")
    r = run_script(host, src, str(path))
    notes = r.info_text.strip().split("\n")
    assert notes[0] == f"wrote {tmp_path / 'loop' / 'files' / 'f0.json'}" and len(notes) == runtime.MAX_NOTES + 1
    assert notes[-1].startswith("(more files were written") and r.stdout_text == "done\n"             # (the script's own output is untouched)
    assert len(list((tmp_path / "loop" / "files").iterdir())) == 30
    assert ap.export.analysis(tmp_path / "quiet.json", v=1).exists()                  # (outside a script nothing is printed)


def test_a_path_that_cannot_be_written_raises_script_error_naming_it(host, tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_text("a file", encoding="utf-8")
    with pytest.raises(ap.ScriptError) as e:
        ap.export.analysis(blocker / "x.json", v=1)                                  # a file where a folder should be
    assert f"cannot write {blocker / 'x.json'}" in str(e.value) and "cannot be made" in str(e.value)
    adir = tmp_path / "adir"
    adir.mkdir()
    with pytest.raises(ap.ScriptError) as e:
        ap.export.analysis(adir, v=1)                                                # a folder where the file should be
    assert str(e.value).startswith(f"cannot write {adir}: ") and len(str(e.value)) > len(f"cannot write {adir}: ") + 3
    with pytest.raises(ap.ScriptError, match="null character"):
        ap.export.analysis("bad\0name.json", v=1)
    with pytest.raises(ap.ScriptError, match="a path is a str or a pathlib.Path, not int"):
        ap.export.analysis(123, v=1)
    if sys.platform == "win32":
        with pytest.raises(ap.ScriptError, match="cannot write .*bad<name>"):
            ap.export.analysis(tmp_path / "bad<name>.json", v=1)
    # in a script: one ScriptError, no raw FileNotFoundError from inside the application
    r = run_script(host, f"import ampersift as ap\nap.export.analysis({str(blocker / 'y.json')!r}, v=1)\n", str(tmp_path / "s.py"))
    assert r.state == runtime.ERROR and r.failure.kind == "ScriptError" and r.failure.line == 2
    assert "ampersift.ScriptError: cannot write" in r.failure.text and str(blocker / "y.json") in r.failure.text
    assert "FileNotFoundError" not in r.failure.text and "scope_store" not in r.failure.text and "storage" not in r.failure.text


def test_resolve_path_and_recording_open_use_the_same_rules(host, tmp_path):
    assert ap.resolve_path("a/b.txt") == tmp_path / "scripts" / "a" / "b.txt" and ap.resolve_path(tmp_path / "x") == tmp_path / "x"
    with pytest.raises(ap.ScriptError, match="not NoneType"):
        ap.resolve_path(None)
    assert not (tmp_path / "scripts" / "a").exists()                                 # (nothing is made)
    with pytest.raises(ap.ScriptError) as e:
        ap.recording.open("missing_rel")
    assert str(tmp_path / "scripts" / "missing_rel") in str(e.value)


# ====================================================================================================== signals
def test_a_script_publishes_numbers_as_channels_the_cards_can_show(host):
    s = ap.signal("Swing", unit="V")
    assert isinstance(s, ap.Signal) and s.name == "Swing" and s.unit == "V" and s.label == "Script · Swing" and s.latest() is None
    assert s.key == "v|live|script|Swing" and [x.name for x in ap.signals()] == ["Swing"] and repr(s) == "<Signal 'Swing' [V]>"
    ch = ap.channel("Script · Swing")
    assert ch.kind == "signal" and ch.unit == "V" and ch.source == "script" and ch.source_name == "Script" and ch.session == "live"
    assert ch.alive() and ch.latest() is None and ap.channel(s.key).key == s.key == s.channel.key
    assert [c.key for c in ap.channels(kind="signal")] == [s.key] and not ap.channels(kind="power") and not ap.channels(kind="field")
    s.set(1.5)
    s.set(2.5)
    assert s.latest() == 2.5 and ap.read(s.key) == 2.5 and ch.latest() == 2.5 and ch.age() < 1
    st = ch.stats(5)
    assert st["n"] == 2 and st["min"] == 1.5 and st["max"] == 2.5 and abs(st["mean"] - 2.0) < 1e-9
    t, v = ch.window(5)
    assert list(v)[-2:] == [1.5, 2.5] and t.max() <= 0.01
    assert ch.wait(lambda x: x > 2, timeout=1) == 2.5


def test_signals_keep_time_order_take_arrays_and_nan_and_look_after_their_style(host):
    s = ap.signal("Ramp", "V")
    s.extend([1.0, 2.0, 3.0], [0.1, 0.2, 0.3])
    assert s.latest() == 3.0
    s.set(9.0, t=0.05)                                       # earlier than the last reading: taken as the last one's time
    t_ns, v = host.ctx.script_signals.arrays("Ramp")
    assert list(v) == [1.0, 2.0, 3.0, 9.0] and list(t_ns[:3]) == [100_000_000, 200_000_000, 300_000_000] and (np.diff(t_ns) >= 0).all()
    s.set(float("nan"))
    assert np.isnan(s.latest())
    again = ap.signal("Ramp", "mV")                          # the same channel; a unit given replaces the old one
    assert [x.name for x in ap.signals()] == ["Ramp"] and again.unit == "mV" and ap.signal("Ramp").unit == "mV"
    a, b = ap.signal("A"), ap.signal("B", color="#112233")
    assert a.color and a.color != ap.signal("Ramp").color and b.color == "#112233"
    assert [x.name for x in ap.signals()] == ["Ramp", "A", "B"]


def test_signals_refuse_what_is_not_a_number_a_name_or_a_matching_pair_of_arrays(host):
    s = ap.signal("S")
    with pytest.raises(ap.ScriptError, match="takes a number, not 'abc'"):
        s.set("abc")
    with pytest.raises(ap.ScriptError, match="as long as each other"):
        s.extend([1, 2], [1])
    with pytest.raises(ap.ScriptError, match="one-dimensional"):
        s.extend([[1, 2]], [[1, 2]])
    for bad in ("", "  ", "two\nlines", 3):
        with pytest.raises(ap.ScriptError, match="needs a name"):
            ap.signal(bad)
    assert s.latest() is None and [x.name for x in ap.signals()] == ["S"]


def test_a_signal_is_cleared_and_removed_and_a_removed_one_says_so(host):
    s = ap.signal("Gone", "Hz")
    s.set(5.0)
    ch = s.channel
    s.clear()
    assert s.latest() is None and ch.alive() and ap.signals() and ch.latest() is None
    s.set(6.0)
    assert s.latest() == 6.0
    s.remove()
    assert not ch.alive() and ap.signals() == [] and not ap.channels(kind="signal")
    for call in (lambda: s.set(1.0), s.latest, s.clear, lambda: s.key, lambda: s.channel):
        with pytest.raises(ap.ScriptError, match="the signal 'Gone' was removed"):
            call()
    with pytest.raises(ap.ScriptError, match="no channel 'Script · Gone'"):
        ap.channel("Script · Gone")
    s.remove()                                               # (removing twice is harmless)
    assert ap.signal("Gone").latest() is None                # (and the name can be made again)


def test_a_signal_a_script_made_outlives_the_script_and_is_not_a_device_channel(host):
    r = run_script(host, "import ampersift as ap\ns = ap.signal('Level', '%')\ns.set(42)\nprint(s.key, ap.read('Script · Level'))\n")
    assert r.state == runtime.FINISHED and "v|live|script|Level 42.0" in r.stdout_text, r.stderr_text
    assert host.ctx.script_signals.has("Level") and host.ctx.script_signals.last("Level")[1] == 42.0
    assert [c.label for c in ap.channels(kind="signal")] == ["Script · Level"]
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    assert ap.wait_until(lambda: ppk.current() is not None, 5)
    assert [c.name for c in ap.channels(source=ppk)] == ["I"] and "Script · Level" in [c.label for c in ap.channels()]


def test_args_gives_the_script_and_its_arguments(host, tmp_path):
    assert ap.args() == []                                                              # (outside a script)
    r = run_script(host, "import ampersift as ap\nprint(ap.args())\n", filename=str(tmp_path / "t.py"), argv=[str(tmp_path / "t.py"), "a", "--b"])
    assert r.state == runtime.FINISHED and repr([str(tmp_path / "t.py"), "a", "--b"]) in r.stdout_text
    r = run_script(host, "import ampersift as ap\nprint(ap.args())\n")                  # (a script that was never saved: just its empty path)
    assert r.state == runtime.FINISHED and "['']" in r.stdout_text


# ================================================================================================ scope automation
def test_scopetest_check_says_whether_the_signal_keeps_to_its_limits(host):
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.run()
    r = ap.scopetest.check(scope, {"freq": (990, 1010), "pk2pk": (3.0, 3.6)}, frames=3)
    assert r["passed"] is True and r["frames"] == 3 and r["failed"] == [] and [x["kind"] for x in r["results"]] == ["freq", "pk2pk"]
    f = r["results"][0]
    assert f["label"] == "CH1 Frequency" and f["unit"] == "Hz" and (f["low"], f["high"]) == (990.0, 1010.0) and f["value"] == pytest.approx(1000.0, rel=0.02)
    assert f["min"] <= f["value"] <= f["max"] and f["std"] >= 0 and f["passed"] and f["margin"] > 0 and f["fails"] == 0 and f["reason"] == ""
    bad = ap.scopetest.check(scope, [("freq", 1100, 1200), ("CH1", "pk2pk", 3.0, None)], frames=2)
    assert bad["passed"] is False and bad["failed"] == ["CH1 Frequency"] and bad["results"][0]["fails"] == 2 and bad["results"][0]["margin"] < 0 and bad["results"][1]["passed"]
    by_mean = ap.scopetest.check(scope, [{"kind": "freq", "min": 990, "max": 1010}], frames=2, each=False)
    assert by_mean["passed"] is True
    two = ap.scopetest.check(scope.frame(), {("CH2", "pk2pk"): (1.0, 3.0), "freq": (990, 1010)})                    # (a frame you already have: nothing is captured)
    assert two["frames"] == 1 and [x["channel"] for x in two["results"]] == ["CH2", "CH1"] and two["passed"] in (True, False)
    frames = scope.capture(2)
    assert ap.scopetest.check(frames, {"freq": (990, 1010)})["frames"] == 2 and ap.scopetest.check(scope.name, {"freq": (990, 1010)})["frames"] == 1
    missing = ap.scopetest.check(scope, [("CH4", "freq", 1, 2)])
    assert not missing["passed"] and "no channel CH4" in missing["results"][0]["reason"] and missing["results"][0]["value"] is None and missing["failed"] == ["CH4 Frequency"]
    for args, kw, msg in (((scope, []), {}, "no limits"), ((scope, [("nothing", 1, 2)]), {}, "unknown measurement"), ((scope, {"freq": 5}), {}, r"are \(low, high\)"),
                          ((scope, {"freq": (1, 2)}), {"frames": 0}, "frames is a number of frames")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.scopetest.check(*args, **kw)
    psu = ap.add_device("psu", simulated=True)
    with pytest.raises(ap.ScriptError, match="is not an oscilloscope"):
        ap.scopetest.check(psu, {"freq": (1, 2)})
    scope.stop()


def test_scopetest_stats_summarise_measurements_over_frames(host):
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.run()
    st = ap.scopetest.stats(scope, frames=4)
    assert list(st) == ["freq", "period", "pk2pk", "amplitude", "mean", "rms"] and st["freq"]["n"] == 4 and st["freq"]["unit"] == "Hz" and st["pk2pk"]["unit"] == "V"
    assert st["freq"]["mean"] == pytest.approx(1000.0, rel=0.02) and st["pk2pk"]["mean"] == pytest.approx(3.3, abs=0.4) and st["freq"]["std"] >= 0
    one = ap.scopetest.stats(scope.frame(), "rms", channel="CH2")
    assert list(one) == ["rms"] and one["rms"]["n"] == 1
    for kw, msg in (({"kinds": ["nothing"]}, "unknown measurement"), ({"kinds": []}, "nothing to measure"), ({"channel": "CH9"}, "no channel 'CH9'")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.scopetest.stats(scope, frames=1, **kw)
    scope.stop()


def test_scopetest_sweep_steps_a_setting_measures_and_puts_everything_back(host):
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.stop()
    before = scope.settings()
    rows = ap.scopetest.sweep(scope, "range", [5, 10, 20], kinds=["pk2pk", "freq"], frames=2, settle=0.1, limits={"pk2pk": (3.0, 3.6)})
    assert [r["value"] for r in rows] == [5, 10, 20] and all(r["frames"] == 2 and r["passed"] and r["failed"] == [] for r in rows)
    assert rows[1]["measurements"]["pk2pk"]["mean"] == pytest.approx(3.3, abs=0.4) and rows[1]["measurements"]["freq"]["unit"] == "Hz"
    assert scope.settings() == before and scope.status()["run"] == "stop"                                             # (the range and the run state are back)
    rows = ap.scopetest.sweep(scope, "timebase", [5e-3, 1e-2], frames=1, settle=0.1, restore=False)
    assert [r["value"] for r in rows] == [5e-3, 1e-2] and "passed" not in rows[0] and scope.settings()["timebase_s"] == pytest.approx(1e-2)
    assert scope.status()["run"] == "run"                                                                              # (not restored: left as the sweep left it)
    scope.stop()
    ap.scopetest.sweep(scope, "per_div", [1e-3], frames=1, settle=0.1, kinds="freq")
    assert scope.settings()["timebase_s"] == pytest.approx(1e-2)                                                      # (restored to what it was: 10 ms)
    ap.scopetest.sweep(scope, "trigger_level", [0.5], frames=1, settle=0.1)
    assert scope.settings()["trigger"]["level"] == before["trigger"]["level"]
    wrong = ap.scopetest.sweep(scope, "range", [5], limits={"pk2pk": (10.0, 20.0)}, frames=1, settle=0.1)
    assert wrong[0]["passed"] is False and wrong[0]["failed"] == ["CH1 Peak-to-peak"]
    with pytest.raises(ap.DeviceError):
        ap.scopetest.sweep(scope, "timebase", [5e-3, 1e9], frames=1, settle=0.1)                                       # (the second is impossible)
    assert scope.settings()["timebase_s"] == pytest.approx(1e-2) and scope.status()["run"] == "stop"                   # (and what the first changed is put back)
    for args, kw, msg in (((scope, "colour", [1]), {}, "unknown setting 'colour'"), ((scope, "range", []), {}, "no values"), ((scope, "range", [5]), {"channel": "CH9"}, "no channel 'CH9'"),
                          ((scope, "range", [5]), {"kinds": ["nothing"]}, "unknown measurement"), ((scope, "range", [5]), {"limits": []}, "no limits")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.scopetest.sweep(*args, **kw)


def test_scopetest_log_writes_a_measurement_to_a_csv_file(host, tmp_path):
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.run()
    path = tmp_path / "logs" / "freq.csv"
    n = ap.scopetest.log(scope, path, ["freq", "pk2pk"], interval=0.05, count=3, limits={"freq": (990, 1010)})
    lines = path.read_text().splitlines()
    assert n == 3 and lines[0] == "time_s,epoch_s,freq,pk2pk,pass" and len(lines) == 4
    cells = lines[1].split(",")
    assert float(cells[2]) == pytest.approx(1000.0, rel=0.02) and float(cells[3]) == pytest.approx(3.3, abs=0.4) and cells[4] == "1" and float(cells[1]) > 1.6e9
    t = [float(x.split(",")[0]) for x in lines[1:]]
    assert t == sorted(t) and t[1] > t[0]
    n = ap.scopetest.log(scope, tmp_path / "timed.csv", channel="CH1", interval=0.05, duration=0.2)
    assert n >= 2 and (tmp_path / "timed.csv").read_text().splitlines()[0] == "time_s,epoch_s,freq,period,pk2pk,amplitude,mean,rms"
    failing = ap.scopetest.log(scope, tmp_path / "fail.csv", ["freq"], count=1, limits={"freq": (2000, 3000)})
    assert failing == 1 and (tmp_path / "fail.csv").read_text().splitlines()[1].endswith(",0")
    for kw, msg in (({"interval": -1}, "interval"), ({"duration": -1}, "duration"), ({"kinds": ["x"]}, "unknown measurement"), ({"channel": "CH9", "count": 1}, "no channel 'CH9'")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.scopetest.log(scope, tmp_path / "bad.csv", **kw)
    scope.stop()


def test_scopetest_waveform_mask_from_a_golden_waveform_checks_later_frames(host, tmp_path):
    import dataclasses
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.run()
    mask = ap.scopetest.make_mask(scope, "CH1", frames=5, tolerance=0.5, time_tolerance=100e-6, name="golden")
    assert mask["name"] == "golden" and set(mask) == {"name", "t", "upper", "lower", "keepouts"} and 20 < len(mask["t"]) <= 600 and mask["keepouts"] == []
    assert all(u > l for u, l in zip(mask["upper"], mask["lower"])) and max(mask["upper"]) > 3.3 and min(mask["lower"]) < 0.0
    r = ap.scopetest.mask_check(scope, mask, frames=3)
    assert r["passed"] is True and r["frames"] == 3 and r["failed"] == 0 and r["violations"] == 0 and r["worst_excess"] == 0.0 and r["min_margin"] > 0
    assert len(r["results"]) == 3 and r["results"][0]["passed"] and r["results"][0]["points"] > 1000 and r["results"][0]["reason"] == ""
    f = scope.frame()
    scaled = dataclasses.replace(f, channels={"CH1": f.channels["CH1"] * 1.4})                                      # (a signal 40 % too big)
    bad = ap.scopetest.mask_check([f, scaled], mask)
    assert bad["passed"] is False and bad["frames"] == 2 and bad["failed"] == 1 and bad["violations"] > 100 and bad["worst_excess"] > 0.5 and bad["min_margin"] < 0
    assert bad["results"][0]["passed"] and not bad["results"][1]["passed"] and bad["results"][1]["worst_t"] is not None
    other = ap.scopetest.mask_check(scope.frame(), mask, channel="CH9")
    assert other["passed"] is False and "no channel 'CH9'" in other["results"][0]["reason"]
    saved = ap.scopetest.save_mask(mask, tmp_path / "masks" / "golden.json")
    assert saved == tmp_path / "masks" / "golden.json" and ap.scopetest.load_mask(saved) == ap.scopetest.load_mask(str(saved)) and ap.scopetest.load_mask(saved)["name"] == "golden"
    assert ap.scopetest.mask_check(scope.frame(), saved)["passed"] and ap.scopetest.mask_check(scope.frame(), saved.read_text())["passed"]
    scope.stop()


def test_scopetest_masks_from_limit_curves_a_band_and_keep_out_areas(host):
    import math
    up = ap.scopetest.make_mask(upper=[(0.0, 2.0), (0.001, 2.0)], name="top")
    assert up["upper"] == [2.0, 2.0] and up["lower"] == [None, None] and up["name"] == "top"
    both = ap.scopetest.make_mask(upper=[(0.0, 4.0), (0.002, 4.0)], lower=[(0.0, -1.0), (0.002, -1.0)], keepout=[[(0.0005, 1.0), (0.0006, 1.0), (0.0006, 2.0)]])
    assert both["keepouts"] == [[[0.0005, 1.0], [0.0006, 1.0], [0.0006, 2.0]]] and both["lower"] == [-1.0, -1.0]
    band = ap.scopetest.make_mask(low=-0.5, high=4.0, t0=-0.002, t1=0.002, name="rails")
    assert band["name"] == "rails" and band["upper"] == [4.0, 4.0] and band["lower"] == [-0.5, -0.5] and band["t"] == [-0.002, 0.002]
    only_low = ap.scopetest.make_mask(low=-0.5, t0=0.0, t1=0.004)
    assert only_low["upper"] == [None, None] and only_low["lower"] == [-0.5, -0.5]
    area = ap.scopetest.make_mask(keepout=[[(0.0, 0.0), (0.001, 0.0), (0.001, 1.0)]])
    assert area["t"] == [] and len(area["keepouts"]) == 1
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.run()
    f = scope.wait_frame(5)
    assert ap.scopetest.mask_check(f, band)["passed"] is True                                                         # (the square wave swings between 0 and 3.3 V, the band allows -0.5 .. 4)
    assert ap.scopetest.mask_check(f, ap.scopetest.make_mask(low=0.0, high=2.0, t0=-0.002, t1=0.002))["passed"] is False
    assert math.isfinite(ap.scopetest.mask_check(f, band)["min_margin"])
    scope.stop()


def test_scopetest_masks_refuse_what_cannot_work(host, tmp_path):
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.run()
    f = scope.wait_frame(5)
    for kw, msg in (({}, "give a reference, limit curves"), ({"reference": f, "upper": [(0, 1), (1, 1)]}, "not both"), ({"low": 0.0}, "needs t0 and t1"),
                    ({"low": 0.0, "high": 1.0, "t0": 1.0, "t1": 0.5}, "t1 must be after t0"), ({"reference": f, "tolerance": -1.0}, "cannot be negative"),
                    ({"reference": f, "channel": "CH7"}, "no channel 'CH7'"), ({"upper": [(0.0, 1.0)]}, "at least two points"),
                    ({"keepout": [[(0, 0), (1, 1)]]}, "keep-out polygon 1 has 2 point")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.scopetest.make_mask(**kw)
    for bad, msg in (({"t": [0, 1], "upper": [1]}, "not a usable mask"), ("{not json", "not a usable mask|cannot read"), (tmp_path / "missing.json", "cannot read the mask")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.scopetest.mask_check(f, bad)
    with pytest.raises(ap.ScriptError, match="frames is a number of frames"):
        ap.scopetest.mask_check(scope, ap.scopetest.make_mask(low=0.0, t0=0.0, t1=1.0), frames=0)
    scope.stop()


# ================================================================================================ power analysis
def test_power_states_of_a_simulated_ppk2_battery_life_what_if_and_compare(host):
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    ap.sleep(5.0)
    r = ap.power.states(ppk, seconds=4, periods=False)
    assert "periods" not in r and len(r["states"]) == 3 and r["energy"] is None and r["voltage"] is None and len(r["thresholds"]) == 2
    sleep, active, burst = r["states"]
    assert sleep["mean"] == pytest.approx(3.2e-6, rel=0.1) and active["mean"] == pytest.approx(6.8e-3, rel=0.1) and burst["mean"] == pytest.approx(14e-3, rel=0.1)
    assert sleep["time_share"] > 0.9 and sleep["visits"] >= 4 and active["energy"] is None and sum(s["time_share"] for s in r["states"]) == pytest.approx(1.0)
    assert r["duration"] == pytest.approx(4.0, rel=0.02) and r["mean"] == pytest.approx(sum(s["time_share"] * s["mean"] for s in r["states"]), rel=0.02)
    named = ap.power.states(ppk.channel("I"), seconds=4, voltage=3.3, names=["sleep", "rx", "tx"])                  # (a Channel works as the source; so does the name)
    assert [s["name"] for s in named["states"]] == ["sleep", "rx", "tx"] and named["voltage"] == 3.3 and named["energy"] == pytest.approx(named["charge"] * 3.3)
    assert named["states"][1]["energy_share"] == pytest.approx(named["states"][1]["charge_share"]) and len(named["periods"]) > 5
    assert named["periods"][0]["t"] < named["periods"][0]["end"] and {p["state"] for p in named["periods"]} == {0, 1, 2}
    fixed = ap.power.states(ppk.name, seconds=4, thresholds=[1e-3], names=["off", "on"])
    assert [s["name"] for s in fixed["states"]] == ["off", "on"] and fixed["thresholds"] == pytest.approx([1e-3]) and fixed["states"][1]["mean"] > 5e-3
    life = ap.power.battery_life(r, 220, usable=0.85)
    assert life["current"] == r["mean"] and life["days"] == pytest.approx(220 * 0.85 / (r["mean"] * 1000) / 24, rel=1e-9) and ap.power.battery_life(1e-3, 1000)["hours"] == pytest.approx(1000)
    better = ap.power.what_if(r, time={2: 0.5}, capacity_mah=220)
    assert better["mean_after"] < r["mean"] and better["life_change_pct"] > 0 and ap.power.what_if(r["states"], current={0: 2.0})["mean_after"] > r["mean"]
    c = ap.power.compare(named, r, capacity_mah=220)
    assert [row["a"] for row in c["rows"]] == ["sleep", "rx", "tx"] and abs(c["mean_change_pct"]) < 10 and "battery life" in c["headline"]
    assert ap.power.states(ppk, t0=ap.now() + 100, t1=ap.now() + 200) is None


def test_power_states_of_a_recording_and_what_the_refusals_say(host, tmp_path):
    ppk = ap.add_device("ppk2", simulated=True, connect=True)
    ap.recording.start("states")
    ap.sleep(3.0)
    folder = ap.recording.stop()
    rec = ap.recording.open(folder)
    got = ap.power.states(ppk, session=rec, periods=False)
    by_id = ap.power.states(ppk.id, session=rec.id, periods=False)
    by_name = ap.power.states(ppk.name, session=rec.id, periods=False)
    assert len(got["states"]) >= 2 and got["duration"] > 2.0 and by_id["states"][0]["mean"] == got["states"][0]["mean"] == by_name["states"][0]["mean"]
    assert got["states"][0]["mean"] == pytest.approx(3.2e-6, rel=0.2) and got["states"][-1]["mean"] > 5e-3
    for kw, msg in (({"session": "nope"}, "there is no session 'nope'"), ({"max_states": 1}, "max_states is between 2 and 12"), ({"min_ratio": 1.0}, "min_ratio is a factor above 1"),
                    ({"thresholds": []}, "thresholds are boundaries"), ({"thresholds": [-1.0]}, "thresholds are boundaries")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.power.states(ppk, **kw)
    with pytest.raises(ap.ScriptError, match="has no current in the live session; the sources that have are:"):
        ap.power.states("nothing")
    uart = ap.add_device("uart", simulated=True)
    with pytest.raises(ap.ScriptError, match="has no current"):
        ap.power.states(uart)
    for fn, args, kw, msg in ((ap.power.battery_life, (1e-3, 0), {}, "capacity"), (ap.power.battery_life, (0.0, 100), {}, "for ever"),
                              (ap.power.what_if, ({"states": []},), {}, "no states"), (ap.power.compare, ({"mean": 1.0}, {"mean": 1.0}), {}, "cannot compare"),
                              (ap.power.what_if, (got,), {"time": {"nothing": 0.5}}, "there is no state 'nothing'")):
        with pytest.raises(ap.ScriptError, match=msg):
            fn(*args, **kw)
    ap.recording.close(rec)


# ================================================================================================ eye diagrams
def _nrz_frames(seeds=(1, 2, 3, 4), **kw):
    from app.devices.scope import ScopeFrame
    from test_eye import nrz                                                          # (random NRZ at 1 Mbit/s, 40 samples per bit)
    return [ScopeFrame(t_ns=0, sample_rate=40e6, trigger_index=0, channels={"CH1": nrz(400, seed=s, offset_ui=0.1 + 0.17 * s, **kw).astype(np.float32)})
            for s in seeds]


def test_ap_eye_folds_frames_into_an_eye_with_measurements_a_density_and_a_csv(host, tmp_path):
    frames = _nrz_frames(noise=0.01, jitter_ui=0.01)
    eye = ap.eye(frames, "CH1", bit_rate=1e6)
    assert isinstance(eye, ap.Eye) and eye.frames == 4 and eye.skipped == 0 and eye.channel == "CH1" and eye.span == 2 and "4 frames" in repr(eye)
    m = eye.metrics()
    assert m["bit_rate"] == pytest.approx(1e6, rel=0.003) and eye.bit_rate == pytest.approx(1e6, rel=0.003) and eye.unit_interval == pytest.approx(1e-6, rel=0.003)
    assert m["amplitude_v"] == pytest.approx(1.0, abs=0.03) and m["eye_height_v"] > 0.85 and m["eye_width_ui"] > 0.85 and 40 < m["crossing_pct"] < 60
    d = eye.density()
    assert d.shape == (180, 240) and eye.x_axis().shape == (240,) and eye.y_axis().shape == (180,) and d.max() > 1.0
    d[:] = 0                                                                          # (a copy: the eye is not changed by it)
    assert eye.density().max() > 1.0 and eye.density(0.5).max() == pytest.approx(1.0) and 0.0 < eye.x_axis()[0] < eye.x_axis()[-1] < 2.0
    out = eye.to_csv(str(tmp_path / "eye" / "density.csv"))
    table = np.loadtxt(out, delimiter=",")
    assert out == tmp_path / "eye" / "density.csv" and table.shape == (181, 241) and np.isnan(table[0, 0])
    assert np.allclose(table[0, 1:], eye.x_axis(), rtol=1e-6) and np.allclose(table[1:, 0], eye.y_axis(), rtol=1e-6) and np.allclose(table[1:, 1:], eye.density(), rtol=1e-6)
    assert ap.eye(frames[0], "CH1").frames == 1                                       # (one frame, the bit rate found)
    assert ap.eye(frames, "CH1", ui=1, x_bins=60, y_bins=40, voltage_range=(-1.0, 2.0)).density().shape == (40, 60)


def test_an_eye_goes_on_with_more_frames_and_says_why_a_frame_cannot_be_used(host):
    from app.devices.scope import ScopeFrame
    frames = _nrz_frames()
    eye = ap.eye(frames[:2], "CH1", bit_rate=1e6, persistence=0)
    assert eye.add(frames[2]) and eye.frames == 3
    flat = ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": np.full(500, 1.0, dtype=np.float32)})
    assert not eye.add(flat) and eye.frames == 3 and eye.skipped == 1 and "flat" in eye.last_error
    peak = ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": np.zeros(100, dtype=np.float32)}, peak=True)
    assert not eye.add(peak) and eye.skipped == 2 and "peak-detect" in eye.last_error
    eye.clear()
    assert eye.frames == 0 and eye.metrics() == {}
    fading, keeping = ap.eye(frames, "CH1", bit_rate=1e6, persistence=2), ap.eye(frames, "CH1", bit_rate=1e6)
    assert fading.density().sum() < 0.6 * keeping.density().sum()


def test_an_eye_is_tested_against_a_mask_a_preset_or_polygons_of_your_own(host):
    clean = ap.eye(_nrz_frames(noise=0.01, jitter_ui=0.01), "CH1", bit_rate=1e6)
    r = clean.mask_test("hexagon")
    assert r["passed"] and r["hit_ratio"] == 0.0 and r["margin_pct"] > 30 and r["mask"] == "hexagon" and r["samples"] > 0 and set(r) == {
        "mask", "passed", "hit_ratio", "hit_bins", "margin_pct", "samples"}
    assert clean.mask_test("diamond", scale=0.5)["margin_pct"] > clean.mask_test("diamond")["margin_pct"] > 0       # (the margin is relative to the mask given)
    assert clean.mask_test("rectangle", width=0.3, height=0.3)["passed"]
    assert not clean.mask_test("hexagon", scale=3.0)["passed"]                                                  # (a mask bigger than the eye)
    assert clean.mask_test("hexagon", x1=0.2, x2=0.1, height=0.4, top=None, bottom=None)["margin_pct"] > r["margin_pct"]
    rail = [[(0.4, 0.9), (0.6, 0.9), (0.6, 1.1), (0.4, 1.1)]]                                                   # (on the high rail: full of samples)
    bad = clean.mask_test(rail)
    assert not bad["passed"] and bad["hit_ratio"] > 0.1 and bad["hit_bins"] > 0
    assert clean.mask_test({"polygons": rail, "name": "rail"}, allowed=0.5)["passed"] and clean.mask_test({"polygons": rail}, allowed=0.5)["mask"] == "custom"
    noisy = ap.eye(_nrz_frames(noise=0.1, jitter_ui=0.03), "CH1", bit_rate=1e6)
    n = noisy.mask_test("hexagon")
    assert not n["passed"] and n["margin_pct"] == -100.0                                                         # (the noise reaches the top / bottom limits)
    assert -100.0 < noisy.mask_test("hexagon", top=None, bottom=None)["margin_pct"] < 0
    for args, kw, msg in ((("oval",), {}, "unknown eye mask 'oval'; the presets are hexagon, diamond, rectangle"), (("hexagon",), {"colour": 1}, "does not take"),
                          (([[(0.1, 0.1), (0.2, 0.2)]],), {}, "polygon 1 has 2 point"), (("hexagon",), {"scale": -1.0}, "scale of a mask")):
        with pytest.raises(ap.ScriptError, match=msg):
            clean.mask_test(*args, **kw)
    clean.clear()
    with pytest.raises(ap.ScriptError, match="holds no data"):
        clean.mask_test("hexagon")


def test_ap_eye_refuses_what_cannot_make_an_eye(host):
    frames = _nrz_frames()
    for kw, msg in (({"ui": 5}, "ui is 1, 2 or 3"), ({"x_bins": 5}, "between 20 and 2000"), ({"bit_rate": -1.0}, "number of bits per second"),
                    ({"channel": "CH9"}, "no channel 'CH9'.*CH1"), ({"bit_rate": 0.37e6}, "no eye: .*does not fit")):
        with pytest.raises(ap.ScriptError, match=msg):
            ap.eye(frames, **kw)
    with pytest.raises(ap.ScriptError, match="no eye: there are no frames"):
        ap.eye([], "CH1")
    from app.devices.scope import ScopeFrame
    with pytest.raises(ap.ScriptError, match="no eye: .*edge"):
        ap.eye([ScopeFrame(t_ns=0, sample_rate=1e6, trigger_index=0, channels={"CH1": np.r_[np.zeros(300), np.ones(300)].astype(np.float32)})], "CH1")


def test_a_scope_captures_frames_and_returns_their_eye(host):
    scope = ap.add_device("scope", simulated=True, connect=True)
    scope.run()
    eye = scope.eye(n=4, channel="CH1")                                               # (the simulated CH1: a 1 kHz square wave, 0.5 ms a bit)
    assert eye.frames == 4 and eye.bit_rate == pytest.approx(2000.0, rel=0.03) and eye.metrics()["clock"] == 0.0 and eye.metrics()["amplitude_v"] == pytest.approx(3.3, abs=0.4)
    period = scope.eye(n=3, channel="CH1", bit_rate=1000.0)                           # (its own frequency: folded on the whole period)
    assert period.bit_rate == pytest.approx(1000.0, rel=0.03) and period.metrics()["clock"] == 1.0
    one = scope.eye(n=3, channel="CH1", bit_rate=2000.0, ui=1, x_bins=100)
    assert one.span == 1 and one.density().shape == (180, 100)
    with pytest.raises(ap.ScriptError, match="no channel 'CH9'"):
        scope.eye(n=1, channel="CH9")
    scope.stop()


def test_a_scope_that_is_not_connected_is_connected_by_its_eye(host):
    scope = ap.add_device("scope", simulated=True)
    assert scope.state == "idle"
    eye = scope.eye(n=2, channel="CH1")                                               # (auto-connect, as for capture)
    assert eye.frames == 2 and scope.state in ("connecting", "running")


# ===================================================================================================== examples
@pytest.mark.parametrize("name", [n for n in EXAMPLES if n not in NEEDS_WINDOW and n not in UNTIL_STOPPED])
def test_every_example_runs_against_simulated_devices(host, name):
    r = run_script(host, EXAMPLES[name], timeout=60)
    assert r.state == runtime.FINISHED, (r.failure and r.failure.text) or r.stderr_text
    assert r.stdout_text.strip() or r.stderr_text.strip()


@pytest.mark.parametrize("name", sorted(UNTIL_STOPPED))
def test_the_examples_that_run_until_stopped_end_cleanly_on_stop(host, name):
    r = runtime.ScriptRun(host, EXAMPLES[name]).start()
    assert pump_until(lambda: r.stdout_text.count("\n") >= 2 or not r.alive, 15)
    assert r.alive
    r.stop()
    assert pump_until(lambda: not r.alive, 10)
    assert r.state == runtime.STOPPED and r.failure is None and r.stdout_text.strip()
    assert all(d.state in ("idle", "running") for d in ap.devices())
