"""The PPK2 serial reader runs in its own process (see app/devices/proc_reader.py). No hardware is touched here: the child
either simulates the device or tries to open a port that does not exist."""
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from app.core.clock import SessionClock
from app.core.errors import ErrorLog, DeviceDisconnected, DeviceOpenError, SourceHealth
from app.devices import workers
from app.devices.proc_reader import Ppk2ProcessTransport
from app.devices.specs import KIND_PPK2, Ppk2Params, SimParams, SourceSpec
from app.storage.power_stream import PowerStream

ROOT = Path(__file__).resolve().parent.parent


def sim_transport():
    return Ppk2ProcessTransport(Ppk2Params(port="SIM"), sim=SimParams(seed=3).to_dict())


def test_child_streams_wire_bytes_with_its_own_timestamps_and_stops_cleanly():
    tr = sim_transport()
    tr.open()
    try:
        assert tr.cal is not None and tr.info.get("device") == "simulated PPK2"
        got, stamps, end = 0, [], time.time() + 1.5
        while time.time() < end:
            data = tr.read_available()
            if data:
                got += len(data)
                stamps.append(tr.last_read_perf_ns)
        assert 0.8 * 400_000 * 1.5 < got < 1.2 * 400_000 * 1.5            # ~100 kSa/s x 4 bytes
        assert stamps == sorted(stamps)
        assert abs(time.perf_counter_ns() - stamps[-1]) < 300e6           # stamped by the child at read time, same clock
        proc = tr._proc
    finally:
        tr.close()
    assert not proc.is_alive()
    with pytest.raises(DeviceDisconnected):
        tr.read_available()


def test_a_missing_port_is_reported_as_the_same_open_error_with_its_hint():
    tr = Ppk2ProcessTransport(Ppk2Params(port="COM_DOES_NOT_EXIST_99"))
    with pytest.raises(DeviceOpenError) as ei:
        tr.open()
    assert "Cannot open" in str(ei.value) and ei.value.hint
    assert tr._proc is None


def test_killed_reader_process_surfaces_as_a_disconnect_for_the_worker_to_reconnect():
    tr = sim_transport()
    tr.open()
    try:
        tr._proc.terminate()
        tr._proc.join(5)
        with pytest.raises(DeviceDisconnected):
            for _ in range(50):
                tr.read_available()
                time.sleep(0.02)
    finally:
        tr.close()


def test_power_worker_with_the_reader_process_keeps_every_sample_while_the_parent_is_busy(monkeypatch):
    spec = SourceSpec.new(KIND_PPK2, "proc")
    monkeypatch.setattr(workers, "make_power_transport", lambda s, c: sim_transport())
    clock = SessionClock()
    stream = PowerStream(spec.id, "P", 100_000.0, retention_s=30.0, with_logic=True)
    health = SourceHealth(spec.id)
    w = workers.PowerWorker(spec, clock, ErrorLog(), health, stream)
    w.start()
    try:
        end = time.time() + 15
        while health.samples_total < 50_000 and time.time() < end:
            time.sleep(0.05)
        assert health.samples_total >= 50_000

        stop = threading.Event()

        def hog():                                   # a Python thread that never lets go of the GIL for long
            x = 0
            while not stop.is_set():
                x += 1
        hogs = [threading.Thread(target=hog, daemon=True) for _ in range(3)]
        t_busy = time.time()
        for h in hogs:
            h.start()
        time.sleep(3.0)
        stop.set()
        for h in hogs:
            h.join()
        time.sleep(1.0)
        elapsed = time.time() - t_busy
        n = health.samples_total
        assert health.dropped_exact == 0 and health.dropped_estimated == 0
        assert n > 0.9 * 100_000 * (elapsed + 0.5)                    # nothing was lost to the busy parent
    finally:
        w.request_stop()
        w.join(10)
    assert not w.is_alive()


def test_importing_the_app_main_module_does_not_start_the_gui():
    """A multiprocessing child re-imports ``__main__``; for ``python -m app`` that must be harmless."""
    r = subprocess.run([sys.executable, "-c", "import app.__main__; print('imported')"], cwd=str(ROOT),
                       capture_output=True, text=True, timeout=60, env={**__import__("os").environ, "QT_QPA_PLATFORM": "offscreen"})
    assert r.returncode == 0 and "imported" in r.stdout, r.stderr
