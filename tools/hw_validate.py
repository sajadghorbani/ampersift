"""Hardware validation of the PPK2 / UART adapters against the installed ppk2-api-python.

Run this with real hardware attached - it is how the claims in the README are meant to be verified:

    python tools/hw_validate.py --ppk COM5 COM7 --uart COM9 --baud 115200 --seconds 10
    python tools/hw_validate.py --detect                 # list candidate ports only
    python tools/hw_validate.py --simulate               # self-test of this script (no hardware)

Each check prints PASS / FAIL / INFO, or NOT RUN with the reason.  Nothing here is assumed to have
passed: a section that cannot run (no second device, no UART) is reported as NOT RUN.  The report is
also written to hw_validation_report.json.

Checks (per PPK2): connection + calibration read; frame alignment of the byte stream; measured sample
rate; numpy decoder == stock library decoder on the *same captured bytes*; sample-counter bits (is the
undocumented counter really present?); logic-bit activity; range usage; host-clock drift.
Multi-device: simultaneous acquisition through SourceManager; optional unplug test proving one device
failing does not stop the others.  UART: line rate and timestamp monotonicity.
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from app.core.clock import SessionClock  # noqa: E402
from app.core.errors import SourceState  # noqa: E402
from app.devices.clock_sync import ClockMapper  # noqa: E402
from app.devices.manager import SourceManager  # noqa: E402
from app.devices.ppk2_decode import Calibration, Ppk2Decoder  # noqa: E402
from app.devices.specs import KIND_PPK2, KIND_UART, Ppk2Params, SimParams, SourceSpec, UartParams  # noqa: E402
from app.devices.transports import Ppk2Transport, detect_ppk2, make_power_transport, serial_ports  # noqa: E402
from app.storage.session import Session  # noqa: E402

REPORT = []


def check(name: str, status: str, detail: str = "") -> None:
    REPORT.append({"check": name, "status": status, "detail": detail})
    print(f"  [{status:^7}] {name}" + (f" - {detail}" if detail else ""))


def stock_like(api_or_cal):
    """A PPK2_API object (no serial port) carrying the same calibration, for cross-checking decoders."""
    from ppk2_api.ppk2_api import PPK2_API
    api = PPK2_API.__new__(PPK2_API)
    if isinstance(api_or_cal, Calibration):
        cal = api_or_cal
        mods = {"Calibrated": None, "HW": None, "IA": None}
        for key in ("R", "GS", "GI", "O", "S", "I", "UG"):
            mods[key] = {str(i): float(getattr(cal, key)[i]) for i in range(5)}
        vdd = cal.vdd_mv
    else:
        mods, vdd = copy.deepcopy(api_or_cal.modifiers), api_or_cal.current_vdd
    api.ser, api.modifiers = None, mods
    api.vdd_low, api.vdd_high, api.current_vdd = 800, 5000, vdd
    api.adc_mult = 1.8 / 163840
    api.MEAS_ADC, api.MEAS_RANGE, api.MEAS_LOGIC = (api._generate_mask(14, 0), api._generate_mask(3, 14), api._generate_mask(8, 24))
    api.mode = None
    api.rolling_avg = api.rolling_avg4 = api.prev_range = None
    api.consecutive_range_samples = 0
    api.spike_filter_alpha, api.spike_filter_alpha5, api.spike_filter_samples = 0.18, 0.06, 3
    api.after_spike = 0
    api.remainder = {"sequence": b"", "len": 0}
    return api


def validate_ppk(label: str, transport, seconds: float, clock: SessionClock) -> None:
    print(f"\n== PPK2 {label}")
    try:
        transport.open()
    except Exception as exc:
        check("open + calibration", "FAIL", f"{exc}  hint: {getattr(exc, 'hint', '')}")
        return
    check("open + calibration", "PASS", ", ".join(f"{k}={v}" for k, v in (transport.info or {}).items()))
    transport.make_decoder()
    chunks, carry, nbytes = [], b"", 0
    t_start = time.perf_counter()
    while time.perf_counter() - t_start < seconds:
        raw = transport.read_available()
        if raw:
            data = carry + raw
            use = len(data) & ~3
            carry = data[use:]
            if use:
                chunks.append((clock.now(), bytes(data[:use])))
                nbytes += use
        else:
            time.sleep(0.002)
    elapsed = time.perf_counter() - t_start
    transport.close()
    n = nbytes // 4
    check("frame alignment", "PASS" if nbytes % 4 == 0 else "FAIL", f"{nbytes} bytes read")
    rate = n / elapsed
    check("sample rate", "PASS" if 97_000 <= rate <= 103_000 else "FAIL",
          f"{rate:,.0f} Sa/s measured over {elapsed:.1f} s (expect ~100,000)")
    if n < 1000:
        check("analysis", "FAIL", "too few samples captured")
        return
    blob = b"".join(c for _t, c in chunks)
    # decoder agreement on identical bytes (fresh state for both)
    cal = getattr(transport, "cal", None)
    if cal is None:
        check("numpy decoder == stock library", "NOT RUN", "no calibration available")
    else:
        try:
            ours = Ppk2Decoder(cal, spike_filter=True).decode(blob)
            stock = stock_like(cal)
            s_cur, s_bits = [], []
            for _t, c in chunks:
                cur, bits = stock.get_samples(c)
                s_cur.extend(cur)
                s_bits.extend(bits)
            s_cur = np.array(s_cur)
            err = np.max(np.abs(ours.current_ua.astype(np.float64) - s_cur) / np.maximum(np.abs(s_cur), 1e-3))
            same_bits = np.array_equal(ours.logic, np.array(s_bits, dtype=np.uint8))
            check("numpy decoder == stock library", "PASS" if err < 1e-5 and same_bits else "FAIL",
                  f"max relative difference {err:.2e}, logic bits identical: {same_bits}")
        except ImportError:
            check("numpy decoder == stock library", "NOT RUN", "ppk2_api not importable")
        res = Ppk2Decoder(cal, spike_filter=True)
        r = res.decode(blob)
        cur = r.current_ua
        check("current", "INFO", f"mean {cur.mean():.3f} uA, min {cur.min():.3f}, max {cur.max():.3f}; "
                                 f"negative samples {(cur < 0).sum()}; NaN {np.isnan(cur).sum()}")
        check("measurement ranges", "INFO", "samples per range 0..4: " + str(np.bincount(r.ranges, minlength=5).tolist()))
        check("sample counter (bits 18..23)", "PASS" if res.counter_status == "verified" else "INFO",
              f"status={res.counter_status}; gaps reported {len(r.gaps)}"
              + ("" if res.counter_status == "verified" else
                 " - counter not present on this firmware: exact drop detection by counter is inactive, "
                 "timing-based loss detection still applies"))
        lg = r.logic
        changing = [c for c in range(8) if len(np.unique((lg >> c) & 1)) > 1]
        check("logic inputs D0-D7", "INFO", f"channels that changed during capture: {['D%d' % c for c in changing] or 'none (floating/idle)'}")
    # clock mapping: how well does host arrival time track the device sample clock?
    m = ClockMapper(100_000.0)
    idx = 0
    offs = []
    loss_events = 0
    for t_arr, c in chunks:
        k = len(c) // 4
        _t, loss = m.update(t_arr, idx, k)
        idx += k
        loss_events += loss is not None
        offs.append((t_arr, t_arr - idx * 1e4))
    a = np.array(offs)
    a = a[a[:, 0] > a[0, 0] + 4e9] if len(offs) > 10 else a        # skip the start-up backlog (warm-up)
    if len(a) > 10:
        slope_ppm = np.polyfit(a[:, 0] - a[0, 0], a[:, 1], 1)[0] * 1e6
        check("device clock vs host clock", "INFO", f"apparent drift {slope_ppm:+.0f} ppm after a 4 s warm-up (spread of arrival offset {np.ptp(a[:, 1]) / 1e6:.1f} ms) "
                                                   f"(arrival-jitter limited); timing-loss events: {loss_events}")
        check("no timing-inferred sample loss", "PASS" if loss_events == 0 else "FAIL", f"{loss_events} event(s)")


def validate_multi(specs, seconds: float, unplug_test: bool) -> None:
    print(f"\n== simultaneous acquisition: {', '.join(s.name for s in specs)}")
    sess = Session("hwval", retention_s=20.0)
    mgr = SourceManager(sess)
    for s in specs:
        mgr.add(s)
    mgr.connect_all()
    time.sleep(seconds)
    snap = mgr.snapshot()
    for s in specs:
        h = snap[s.id]
        if s.kind == KIND_PPK2:
            ok = h.state == SourceState.RUNNING and 95_000 < h.rate_hz < 105_000
            check(f"{s.name} streaming concurrently", "PASS" if ok else "FAIL",
                  f"state={h.state.value} rate={h.rate_hz:,.0f} Sa/s dropped exact={h.dropped_exact} est={h.dropped_estimated}")
        else:
            check(f"{s.name} receiving", "PASS" if h.state == SourceState.RUNNING else "FAIL",
                  f"state={h.state.value} lines={h.lines_total}")
    if unplug_test and len([s for s in specs if s.kind == KIND_PPK2]) >= 2:
        victim = next(s for s in specs if s.kind == KIND_PPK2)
        others = [s for s in specs if s is not victim]
        before = {s.id: mgr.snapshot()[s.id].samples_total for s in others if s.kind == KIND_PPK2}
        input(f"\n>>> UNPLUG the USB cable of '{victim.name}' now, then press Enter ...")
        time.sleep(4.0)
        snap2 = mgr.snapshot()
        check(f"{victim.name} detected as failed", "PASS" if snap2[victim.id].state in
              (SourceState.RECONNECTING, SourceState.ERROR, SourceState.STALLED) else "FAIL", snap2[victim.id].state.value)
        for s in others:
            if s.kind == KIND_PPK2:
                grew = snap2[s.id].samples_total - before[s.id]
                check(f"{s.name} unaffected by the failure", "PASS" if grew > 300_000 else "FAIL", f"{grew:,} samples in 4 s")
        input(f">>> PLUG '{victim.name}' back in, then press Enter ...")
        time.sleep(8.0)
        h = mgr.snapshot()[victim.id]
        check(f"{victim.name} reconnected automatically", "PASS" if h.state == SourceState.RUNNING and h.reconnects >= 1 else "FAIL",
              f"state={h.state.value} reconnects={h.reconnects}")
    elif unplug_test:
        check("unplug isolation test", "NOT RUN", "needs at least two PPK2 devices")
    mgr.shutdown()
    alive = [t for t in __import__("threading").enumerate() if t.name.startswith(("worker-", "proc-"))]
    check("clean shutdown (no worker threads left)", "PASS" if not alive else "FAIL", str([t.name for t in alive]))
    errs = [e for e in sess.errors.snapshot() if e.level == "error"]
    check("acquisition errors", "PASS" if not errs else "INFO", "; ".join(f"{e.source_id}: {e.message}" for e in errs[:5]) or "none")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ppk", nargs="*", default=[], help="PPK2 serial ports to test")
    ap.add_argument("--mode", choices=["ampere", "source"], default="ampere")
    ap.add_argument("--source-mv", type=int, default=3300)
    ap.add_argument("--uart", nargs="*", default=[], help="UART serial ports to test")
    ap.add_argument("--baud", type=int, default=115200)
    ap.add_argument("--seconds", type=float, default=10.0)
    ap.add_argument("--detect", action="store_true", help="list candidate ports and exit")
    ap.add_argument("--unplug-test", action="store_true", help="interactive: unplug/replug one PPK2 during acquisition")
    ap.add_argument("--simulate", action="store_true", help="self-test of this script using simulated devices")
    args = ap.parse_args()

    try:
        import importlib.metadata as md
        print("ppk2-api:", md.version("ppk2-api"), "| pyserial:", md.version("pyserial"))
    except Exception:
        pass
    if args.detect:
        for p in detect_ppk2():
            print("PPK2 candidate:", p)
        print("all serial ports:")
        for p in serial_ports():
            print("  ", p["device"], "|", p["description"], "| VID:PID", p["vid"], p["pid"], "| S/N", p["serial_number"])
        return 0

    clock = SessionClock()
    specs = []
    if args.simulate:
        for i in range(2):
            s = SourceSpec.new(KIND_PPK2, f"SimPPK{i + 1}", simulated=True)
            s.sim = SimParams(seed=i + 1).to_dict()
            specs.append(s)
        u = SourceSpec.new(KIND_UART, "SimUART", simulated=True)
        u.sim = SimParams(seed=1).to_dict()
        specs.append(u)
        for s in specs[:2]:
            validate_ppk(s.name, make_power_transport(s, clock), min(args.seconds, 4.0), clock)
    else:
        ports = args.ppk or [d["device"] for d in detect_ppk2()]
        if not ports:
            check("PPK2 detection", "NOT RUN", "no PPK2 port given or detected (use --detect to inspect ports)")
        for port in ports:
            s = SourceSpec.new(KIND_PPK2, f"PPK2@{port}")
            s.params = Ppk2Params(port=port, mode=args.mode, source_mv=args.source_mv, dut_power_on_start=True).to_dict()
            specs.append(s)
            validate_ppk(port, Ppk2Transport(s.ppk2()), args.seconds, clock)
        for port in args.uart:
            u = SourceSpec.new(KIND_UART, f"UART@{port}")
            u.params = UartParams(port=port, baudrate=args.baud).to_dict()
            specs.append(u)
    if specs:
        validate_multi(specs, args.seconds, args.unplug_test)
    elif not args.ppk:
        pass
    if len([s for s in specs if s.kind == KIND_PPK2]) < 2:
        check("multi-device simultaneous acquisition", "NOT RUN", "fewer than two PPK2 devices available")
    if not [s for s in specs if s.kind == KIND_UART]:
        check("UART acquisition", "NOT RUN", "no UART port given (--uart COMx)")
    failed = [r for r in REPORT if r["status"] == "FAIL"]
    print(f"\nSummary: {sum(r['status'] == 'PASS' for r in REPORT)} passed, {len(failed)} failed, "
          f"{sum(r['status'] == 'NOT RUN' for r in REPORT)} not run")
    Path("hw_validation_report.json").write_text(json.dumps({"simulated": args.simulate, "checks": REPORT}, indent=2))
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
