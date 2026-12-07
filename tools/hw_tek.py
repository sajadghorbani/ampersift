"""Check the Tektronix DPO4034 driver against a real scope through PyVISA. Start with --list: it only looks.

    python tools/hw_tek.py --list                                   # the USB / LAN instruments VISA sees and what they answer to *IDN?
    python tools/hw_tek.py                                          # find the scope, apply safe settings, fetch 5 waveforms, report
    python tools/hw_tek.py --resource USB0::0x0699::0x0410::C000000::INSTR --channels 1,2 --record 10000 --timebase 0.001
    python tools/hw_tek.py --measure freq,pk2pk,mean,rms            # also let the scope measure (MEASUrement:IMMed)
    python tools/hw_tek.py --autoset                                # also run AUTOSet EXECute and print what it chose
    python tools/hw_tek.py --simulate                               # a simulated DPO4034 (tests this script)

Needs: PyVISA with a backend (``pip install pyvisa pyvisa-py`` plus pyusb and libusb for USB-TMC, or NI-VISA / Keysight IO Libraries),
the scope connected by USB or Ethernet and not held by another program. The default run writes the acquisition settings below (both
inputs DC on a wide range, edge trigger on CH1, auto sweep) and reads waveforms; nothing else on the scope is changed except what AUTOSet
does when asked for. Every command the driver sends is echoed with --trace.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis.scope_measure import measure as app_measure  # noqa: E402
from app.core.clock import SessionClock  # noqa: E402
from app.core.errors import AcquisitionError  # noqa: E402
from app.devices import tek_dpo4000 as tek  # noqa: E402
from app.devices.specs import ScopeParams, ScopeSettings  # noqa: E402

FAILED = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" - {detail}" if detail else ""), flush=True)
    if not ok:
        FAILED.append(name)


def fmt(v, unit: str) -> str:
    if v is None or not math.isfinite(v):
        return "-"
    for scale, prefix in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "u"), (1e-9, "n")):
        if abs(v) >= scale or scale == 1e-9:
            return f"{v / scale:.4g} {prefix}{unit}"
    return f"{v:g} {unit}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list the VISA instruments and their *IDN? answers, then stop")
    ap.add_argument("--resource", default="", help="VISA resource string (default: the first Tektronix DPO4000 found)")
    ap.add_argument("--timeout", type=float, default=10.0, help="VISA timeout in seconds (at least 10)")
    ap.add_argument("--channels", default="1,2", help="channels to acquire, e.g. 1,2,3,4")
    ap.add_argument("--timebase", type=float, default=1e-3, help="seconds per division")
    ap.add_argument("--record", type=int, default=10000, help="record length in points")
    ap.add_argument("--range", type=float, default=100.0, dest="range_v", help="full-screen volts at the probe tip (default 100 = 10 V/div, the safest)")
    ap.add_argument("--probe", type=float, default=1.0, help="probe ratio")
    ap.add_argument("--frames", type=int, default=5)
    ap.add_argument("--measure", default="", help="measurements the scope makes, comma separated (freq,period,pk2pk,mean,rms,...)")
    ap.add_argument("--autoset", action="store_true", help="run AUTOSet EXECute and print the settings it chose")
    ap.add_argument("--trace", action="store_true", help="print every command sent")
    ap.add_argument("--simulate", action="store_true", help="run against the simulated scope")
    a = ap.parse_args()

    module = None
    if a.simulate:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
        import tek_fake as tf
        module = tf.FakePyvisa()
    if a.list:
        try:
            found = tek.list_resources(module)
        except AcquisitionError as exc:
            print(f"VISA unavailable: {exc}\n  {exc.hint}")
            return 2
        if not found:
            print("VISA lists no USB or LAN instrument.")
            return 1
        for name, idn in found:
            print(f"  {name}   {idn or '(no answer)'}   {'<- Tektronix DPO / MSO4000' if tek.is_tek_4000(idn) else ''}")
        return 0

    names = [f"CH{int(x)}" for x in a.channels.split(",") if x.strip()]
    chans = {n: {"enabled": True, "probe": a.probe, "range_v": a.range_v, "coupling": "DC", "offset": 0.5} for n in names}
    st = ScopeSettings(model="dpo4034").merge({"channels": chans, "time_per_div": a.timebase, "record_length": a.record,
                                               "trigger": {"source": names[0], "sweep": "auto", "level": 0.0}})
    p = ScopeParams(model="dpo4034", resource=a.resource, timeout_s=a.timeout, settings=st.to_dict())
    dev = tek.TekDpo4000Device(p, SessionClock(), module=module)
    print("Opening the scope ...", flush=True)
    try:
        dev.open()
    except AcquisitionError as exc:
        print(f"  FAIL  open - {exc}\n        hint: {exc.hint}")
        return 1
    if a.trace:
        orig_w, orig_q = dev.write, dev.query
        dev.write = lambda c: (print("   >", c), orig_w(c))[1]
        dev.query = lambda c, timeout_ms=None: (lambda r: (print("   ?", c, "->", r[:60]), r)[1])(orig_q(c, timeout_ms))
    try:
        print("  info: " + ", ".join(f"{k}={v}" for k, v in dev.info.items()))
        check("opened", True, dev.info.get("idn", ""))
        dev.apply(st)
        e = dev.effective
        print(f"  the scope has: {fmt(e.time_per_div, 's')}/div, {e.record_length:,} points, {fmt(dev.sample_rate, 'Sa/s')}, "
              f"channels {', '.join(e.enabled())}" + (f"\n  note: {dev.info['note']}" if dev.info.get("note") else ""))
        got = 0
        for _ in range(a.frames):
            f = dev.acquire(10.0)
            if f is None:
                continue
            got += 1
            for name, v in f.channels.items():
                m = app_measure(v, f.sample_rate) if len(v) > 3 else {}
                print(f"  frame {got}  {name}: {len(v):,} points  min {fmt(float(v.min()), 'V')}  max {fmt(float(v.max()), 'V')}  "
                      f"mean {fmt(float(v.mean()), 'V')}  freq {fmt(m.get('freq'), 'Hz')}  trigger index {f.trigger_index}"
                      f"{'  CLIPPED' if f.clipped.get(name) else ''}{'' if f.triggered else '  (auto, no trigger)'}")
        check("waveforms received", got >= max(1, a.frames // 2), f"{got} of {a.frames}")
        if a.measure:
            kinds = [k.strip() for k in a.measure.split(",") if k.strip()]
            for name in names:
                res = dev.measure(name, kinds)
                print(f"  scope measures {name}: " + ", ".join(f"{k} {fmt(v, u)}" for k, (v, u) in res.items()))
            check("measurements read", True)
        if a.autoset:
            new = dev.autoset()
            print("  autoset chose: " + ", ".join(f"{n} {fmt(c.range_v / 10, 'V')}/div" for n, c in new.channels.items() if c.enabled)
                  + f", {fmt(new.time_per_div, 's')}/div, trigger {new.trigger.source} at {fmt(new.trigger.level, 'V')}")
            check("autoset", True)
        err = dev.errors()
        check("no errors queued", not err, err)
    finally:
        dev.close()
    print("\nALL CHECKS PASSED" if not FAILED else f"\nFAILED: {', '.join(FAILED)}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
