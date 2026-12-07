"""Unattended running: the rolling recording and its pruning, the watchdog that connects failed sources again, ``ampersift.unattended``, and ``--serve --record`` /
``--reconnect`` in a real process (plus that a restart finds the rules and sources the last run saved). Simulated devices only; every recording goes to a temporary folder."""
import json
import os
import subprocess
import sys
import textwrap
import time
from pathlib import Path

import pytest

pytest.importorskip("PyQt6")


from app import launch, main, unattended as un  # noqa: E402
from app.scripting import install_module  # noqa: E402
from app.scripting.runtime import ScriptError  # noqa: E402
from test_capture import pump_until  # noqa: E402

ap = install_module()
ROOT = Path(__file__).resolve().parent.parent
HOUR = 3600.0


def quiet(_text):
    pass


def rolling(ctx, **kw):
    kw.setdefault("log", quiet)
    kw.setdefault("clock", lambda: 0.0)
    return un.RollingRecorder(ctx, **kw)


def manifest(path: Path):
    return json.loads((path / "manifest.json").read_text(encoding="utf-8"))


def folders(ctx):
    return sorted(p.name for p in Path(ctx.settings.recordings_dir()).iterdir() if p.is_dir())


# ===================================================================================================== the rolling recording
def test_a_rolling_recording_starts_rolls_over_at_the_time_and_finishes_the_one_before(host):
    ctx = host.ctx
    r = rolling(ctx, name="soak", every_s=HOUR)
    first = r.start()
    assert ctx.recording_state() == "recording" and first.name.endswith("_soak") and r.made == [first.name] and r.started_at == 0.0
    marker = Path(ctx.settings.recordings_dir()) / ".rolling-soak.json"
    assert json.loads(marker.read_text(encoding="utf-8"))["made"] == [first.name]
    r.tick(now=HOUR - 1)
    assert ctx.recorder.path == first and r.rolled == 0                              # (not yet)
    r.tick(now=HOUR)
    second = ctx.recorder.path
    assert second != first and ctx.recording_state() == "recording" and r.rolled == 1 and r.made == [first.name, second.name]
    assert manifest(first)["status"] == "complete" and manifest(second)["status"] == "recording"
    r.tick(now=HOUR + 10)
    assert ctx.recorder.path == second and r.rolled == 1                             # (the clock restarts at the roll-over)
    r.tick(now=2 * HOUR)
    assert r.rolled == 2 and len(r.made) == 3
    r.stop()
    assert ctx.recording_state() == "stopped" and manifest(ctx.recorder.path)["status"] == "complete"


def test_keep_deletes_only_the_old_recordings_this_feature_made_and_only_finished_ones(host):
    ctx = host.ctx
    root = Path(ctx.settings.recordings_dir())
    root.mkdir(parents=True, exist_ok=True)
    foreign = root / "20200101_000000_other"                                         # a recording of somebody else's
    foreign.mkdir()
    (foreign / "manifest.json").write_text(json.dumps({"status": "complete"}), encoding="utf-8")
    notes = root / "my_notes"                                                        # a folder that is not a recording
    notes.mkdir()
    (notes / "readme.txt").write_text("keep me", encoding="utf-8")
    outside = root.parent / "outside"
    outside.mkdir()
    (outside / "manifest.json").write_text(json.dumps({"status": "complete"}), encoding="utf-8")
    (root / ".rolling-soak.json").write_text(json.dumps({"made": ["my_notes", "../outside", "gone_already"]}), encoding="utf-8")
    r = rolling(ctx, name="soak", every_s=HOUR, keep=2)
    r.start()
    assert r.made[0] == "my_notes" and "../outside" not in r.made and "gone_already" not in r.made     # (the file may not name anything that is not a folder here)
    for i in range(1, 5):
        r.tick(now=i * HOUR)
    assert r.rolled == 4
    names = folders(ctx)
    assert foreign.name in names and "my_notes" in names and outside.is_dir()                  # (never touched)
    ours = [n for n in names if n.endswith("_soak") or "_soak_" in n]
    assert len(ours) == 2 and r.made[-2:] == sorted(ours, key=lambda n: r.made.index(n)) and r.removed == 3
    assert (notes / "readme.txt").exists()                                           # (listed in the marker, but not a finished recording: left)
    assert r.made[0] == "my_notes" and len(r.made) == 3
    assert json.loads((root / ".rolling-soak.json").read_text(encoding="utf-8"))["made"] == r.made
    r.stop()


def test_a_recording_that_is_still_running_is_never_pruned_and_the_limit_holds_after_a_restart(host):
    ctx = host.ctx
    r = rolling(ctx, name="soak", every_s=HOUR, keep=1)
    r.start()
    r.tick(now=HOUR)
    assert r.removed == 1 and len(folders(ctx)) == 1                                  # (the first one went: it was finished; the running one stays)
    running = ctx.recorder.path
    again = rolling(ctx, name="soak", every_s=HOUR, keep=1, clock=lambda: HOUR)       # the process restarted (its clock is at HOUR now): the same name, a new object
    assert again.start() == running and again.made == [running.name]                  # (the running recording is taken over)
    again.tick(now=HOUR)
    assert again.rolled == 0                                                          # (its own clock starts at the takeover)
    again.tick(now=2 * HOUR)
    assert again.rolled == 1 and again.removed == 1 and folders(ctx) == [ctx.recorder.path.name]
    again.stop()


def test_a_failed_recording_is_started_again_and_a_stopped_one_is_left_stopped(host, monkeypatch):
    ctx = host.ctx
    r = rolling(ctx, name="soak", every_s=HOUR)
    first = r.start()
    ctx.recorder.state = "error"                                                      # (the disk was full)
    r.tick(now=5)
    assert ctx.recording_state() == "recording" and ctx.recorder.path != first and len(r.made) == 2 and r.started_at == 5
    calls = []

    def broken(name=""):
        calls.append(name)
        raise OSError("no space left")
    ctx.recorder.state = "error"
    monkeypatch.setattr(ctx, "start_recording", broken)
    r.tick(now=10)
    assert calls == ["soak"] and r.next_try == 10 + un.RETRY_S and "no space" in r.last_error
    r.tick(now=20)
    assert len(calls) == 1                                                            # (not before the pause is over)
    r.tick(now=10 + un.RETRY_S)
    assert len(calls) == 2
    monkeypatch.undo()
    ctx.recorder.state = "recording"
    r.next_try = 0
    ap.recording.stop()
    r.tick(now=10 * HOUR)
    assert ctx.recording_state() == "stopped" and r.rolled == 0                       # (somebody stopped it on purpose)


def test_the_options_of_a_rolling_recording_are_checked(host):
    with pytest.raises(ValueError, match="once a minute"):
        rolling(host.ctx, every_s=30)
    with pytest.raises(ValueError, match="keep"):
        rolling(host.ctx, keep=-1)
    assert rolling(host.ctx, every_s=0).every_s == 0.0                                # (0 = never roll over)
    r = rolling(host.ctx, every_s=0)
    r.start()
    r.tick(now=1000 * HOUR)
    assert r.rolled == 0
    r.stop()


# ===================================================================================================== the watchdog
class FakeManager:
    def __init__(self, ctx):
        self.real = ctx.manager
        self.connected = []

    def __getattr__(self, name):
        return getattr(self.real, name)

    def connect(self, sid):
        self.connected.append(sid)


def test_a_source_that_failed_and_gave_up_is_connected_again_at_the_pace_given(host, monkeypatch):
    ctx = host.ctx
    for name in "ABC":
        ap.add_device("ppk2", name=name, simulated=True, connect=False)
    ids = {n: ctx.manager.specs and next(s.id for s in ctx.manager.specs.values() if s.name == n) for n in "ABC"}
    ctx.manager.specs[ids["A"]].auto_connect = True
    ctx.manager.specs[ids["B"]].auto_connect = False
    ctx.manager.specs[ids["C"]].auto_connect = False
    states = {ids["A"]: "error", ids["B"]: "error", ids["C"]: "running"}
    fake = FakeManager(ctx)
    wd = un.Reconnector(ctx, every_s=30, clock=lambda: 0.0, log=quiet)
    monkeypatch.setattr(wd, "ctx", type("Ctx", (), {"manager": fake})())
    monkeypatch.setattr(wd, "states", lambda: dict(states))
    assert wd.tick(now=0) == 1 and fake.connected == [ids["A"]]                       # A connects at start; B was never up and does not; C is fine
    assert wd.tick(now=10) == 0                                                       # (not before the pace)
    assert wd.tick(now=30) == 1 and fake.connected == [ids["A"], ids["A"]] and wd.attempts == 2
    states[ids["C"]] = "error"                                                        # C was up in this process, now it failed: it counts
    assert wd.tick(now=31) == 1 and fake.connected[-1] == ids["C"]
    states[ids["A"]] = "idle"                                                         # somebody disconnected A on purpose
    assert wd.tick(now=100) == 1 and fake.connected[-1] == ids["C"] and fake.connected.count(ids["A"]) == 2
    with pytest.raises(ValueError, match="once a second"):
        un.Reconnector(ctx, every_s=0.1)


def test_the_states_come_from_the_health_of_every_source(host):
    ap.add_device("ppk2", name="A", simulated=True, connect=True)
    ap.add_device("ppk2", name="B", simulated=True, connect=False)
    wd = un.Reconnector(host.ctx, every_s=30, log=quiet)
    assert pump_until(lambda: sorted(wd.states().values()) == ["idle", "running"], 15), wd.states()


# ===================================================================================================== the facade
def test_the_unattended_calls_start_report_and_stop_a_rolling_recording(host):
    ctx = host.ctx
    assert ap.unattended.status() == {"record": None, "reconnect": None}
    st = ap.unattended.record("rig1", every=0.5, keep=2)
    assert st["name"] == "rig1" and st["every_hours"] == 0.5 and st["keep"] == 2 and st["recording"] == "recording" and Path(st["path"]).is_dir() and st["recordings"] == [Path(st["path"]).name]
    assert ap.recording.active() and ap.unattended.status()["record"]["path"] == st["path"] and ctx.unattended._timer.isActive()
    wd = ap.unattended.reconnect(every=5)
    assert wd["every"] == 5 and wd["attempts"] == 0 and ap.unattended.status()["reconnect"]["every"] == 5
    assert ap.unattended.stop("reconnect") == ["reconnect"] and ctx.unattended._timer.isActive()
    assert ap.unattended.stop() == ["record"] and ctx.recording_state() == "stopped" and not ctx.unattended._timer.isActive()
    assert ap.unattended.stop() == [] and ap.unattended.status() == {"record": None, "reconnect": None}


def test_wrong_options_of_the_calls_are_said(host):
    with pytest.raises(ScriptError, match="once a minute"):
        ap.unattended.record(every=0.001)
    with pytest.raises(ScriptError, match="keep"):
        ap.unattended.record(keep=-3)
    with pytest.raises(ScriptError, match="once a second"):
        ap.unattended.reconnect(every=0.2)
    with pytest.raises(ScriptError, match="stop 'record'"):
        ap.unattended.stop("everything")
    assert ap.recording.state() == "idle"                                             # (nothing was started by the refused calls)


def test_a_second_record_replaces_the_first_and_takes_over_its_recording(host):
    one = ap.unattended.record("a", every=1)
    two = ap.unattended.record("b", every=2, keep=1)
    assert two["path"] == one["path"] and two["name"] == "b" and ap.unattended.status()["record"]["every_hours"] == 2
    assert Path(two["path"]).is_dir()
    ap.unattended.stop()


def test_the_application_shutdown_stops_the_timer(host):
    ap.unattended.record("x", every=1)
    ap.unattended.reconnect(every=5)
    timer = host.ctx.unattended._timer
    host.close()
    host.ctx.shutdown()
    assert not timer.isActive()


# ===================================================================================================== the command line
def parse(*argv):
    return main.parse_args(list(argv))


def test_the_unattended_options_are_checked_and_turned_into_a_dict():
    assert launch.unattended_options(parse("--serve")) is None
    assert launch.unattended_options(parse("--serve", "--record")) == {"record": {"name": "rig", "every_hours": 24.0, "keep": 0}, "reconnect": None}
    got = launch.unattended_options(parse("--serve", "--record", "soak", "--record-every", "6", "--record-keep", "14", "--reconnect"))
    assert got == {"record": {"name": "soak", "every_hours": 6.0, "keep": 14}, "reconnect": 30.0}
    assert launch.unattended_options(parse("--serve", "--reconnect", "5"))["reconnect"] == 5.0 and launch.unattended_options(parse("--serve", "--record", "--record-every", "0"))["record"]["every_hours"] == 0
    for argv, why in ((("--record", "--record-every", "0.001"), "at least a minute"), (("--record", "--record-every", "-1"), "number of hours"), (("--record", "--record-keep", "-1"), "number of recordings"),
                      (("--reconnect", "0.5"), "at least 1"), (("--record", " "), "the name")):
        with pytest.raises(ValueError, match=why):
            launch.unattended_options(parse("--serve", *argv))
    assert any("belong to --serve" in p for p in launch.problems(parse("--record")))
    assert any("belong to --serve" in p for p in launch.problems(parse("--reconnect")))
    assert any("need --record" in p for p in launch.problems(parse("--serve", "--record-keep", "3")))
    assert launch.problems(parse("--serve", "--record", "--record-every", "1", "--reconnect", "--metrics")) == []


def settings_with_recordings(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    rec = tmp_path / "rec"
    (cfg / "settings.json").write_text(json.dumps({"prefs": {"recordings_dir": str(rec)}}), encoding="utf-8")
    return cfg, rec


def test_serve_records_from_the_start_and_says_where(tmp_path):
    cfg, rec = settings_with_recordings(tmp_path)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    proc = subprocess.Popen([sys.executable, "-m", "app", "--config-dir", str(cfg), "--serve", "--simulate", "--record", "soak", "--record-every", "6", "--record-keep", "4", "--reconnect", "10"],
                            cwd=str(ROOT), env=env, stderr=subprocess.PIPE, text=True)
    try:
        lines = []
        end = time.time() + 90
        while time.time() < end:
            line = proc.stderr.readline()
            if not line:
                break
            lines.append(line.strip())
            if "Reconnecting" in line:
                break
        text = "\n".join(lines)
        assert "Recording:" in text and "a new one every 6 h, the newest 4 kept" in text and "Reconnecting failed sources every 10 s" in text, text
        made = [p for p in rec.iterdir() if p.is_dir()]
        assert len(made) == 1 and made[0].name.endswith("_soak")
        assert (made[0] / "manifest.json").is_file()
        assert json.loads((rec / ".rolling-soak.json").read_text(encoding="utf-8"))["made"] == [made[0].name]
    finally:
        proc.terminate()
        try:
            proc.wait(15)
        except subprocess.TimeoutExpired:
            proc.kill()


def test_serve_that_cannot_record_exits_2_and_says_why(tmp_path):
    cfg = tmp_path / "cfg"
    cfg.mkdir()
    blocker = tmp_path / "not_a_folder"
    blocker.write_text("a file where the recordings folder should be", encoding="utf-8")
    (cfg / "settings.json").write_text(json.dumps({"prefs": {"recordings_dir": str(blocker / "rec")}}), encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, "-m", "app", "--config-dir", str(cfg), "--serve", "--record"], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
    assert p.returncode == 2 and "--record could not start" in p.stderr, p.stderr
    q = subprocess.run([sys.executable, "-m", "app", "--config-dir", str(cfg), "--serve", "--record", "--record-every", "0.001"], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=120)
    assert q.returncode == 2 and "at least a minute" in q.stderr


def test_a_restart_finds_the_rules_and_sources_the_last_run_saved(tmp_path):
    cfg, _rec = settings_with_recordings(tmp_path)
    env = dict(os.environ, PYTHONIOENCODING="utf-8")

    def run(script_text):
        script = tmp_path / "step.py"
        script.write_text(textwrap.dedent(script_text), encoding="utf-8")
        return subprocess.run([sys.executable, "-m", "app", "--config-dir", str(cfg), "--run", str(script)], cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=180)
    first = run("""
        import ampersift as ap
        ap.add_device("ppk2", name="Bench PPK", simulated=True)
        ap.rules.add("tx done", r"TX done")
        ap.captures.add("late wake", when="event", event="late", regex=False, folder="caps")
        print("saved")
    """)
    assert first.returncode == 0 and "saved" in first.stdout, first.stderr
    second = run("""
        import ampersift as ap
        print("DEVICES", [d.name for d in ap.devices()])
        print("RULES", [r["name"] for r in ap.rules.all()])
        print("CAPTURES", [r["name"] for r in ap.captures.all()])
    """)
    assert second.returncode == 0, second.stderr
    assert "DEVICES ['Bench PPK']" in second.stdout and "RULES ['tx done']" in second.stdout and "CAPTURES ['late wake']" in second.stdout
