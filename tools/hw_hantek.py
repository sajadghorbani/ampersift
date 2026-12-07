"""Check the native Hantek 6022BE / 6022BL driver against a real scope. Start with --list: it only looks.

    python tools/hw_hantek.py --list                                   # the Hantek scopes on USB and the driver each is bound to
    python tools/hw_hantek.py --model hantek6022be --firmware C:\\fw\\fx2lafw-hantek-6022be.fw
                                                                      # open (loads the firmware when needed), fetch 10 frames, report
    python tools/hw_hantek.py ... --timebase 0.001 --range 10 --probe 1 --frames 30
    python tools/hw_hantek.py ... --save-eeprom eeprom.bin             # also save the EEPROM (read only)
    python tools/hw_hantek.py ... --zero                               # also measure the zero offset: SHORT the inputs first
    python tools/hw_hantek.py --simulate                               # the simulated chip (tests this script)

Needs: WinUSB bound to the scope (Zadig) for the ids it has without firmware (04B4:6022 BE / 04B4:602A BL) and after the firmware has
loaded (04B5:6022 / 04B5:602A, or 1D50:608E with sigrok's firmware); no other program using the scope; the firmware file (not shipped
with this application). Nothing is written to the scope but its RAM (the firmware); the EEPROM is only read.
"""
from __future__ import annotations

import argparse
import math
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis.scope_measure import measure  # noqa: E402
from app.core.clock import SessionClock  # noqa: E402
from app.core.errors import AcquisitionError  # noqa: E402
from app.devices import hantek6022 as hk  # noqa: E402
from app.devices.specs import ScopeParams, ScopeSettings  # noqa: E402
from app.devices.usbnative import UsbError, default_backend  # noqa: E402

FAILED = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" - {detail}" if detail else ""), flush=True)
    if not ok:
        FAILED.append(name)


def fmt(v, unit: str) -> str:
    if v is None or not math.isfinite(v):
        return "-"
    for scale, prefix in ((1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "u")):
        if abs(v) >= scale or scale == 1e-6:
            return f"{v / scale:.4g} {prefix}{unit}"
    return f"{v:g} {unit}"


def list_devices(backend) -> int:
    ids = [m.cold for m in hk.MODELS.values()] + [m.warm for m in hk.MODELS.values()] + [hk.WARM_SIGROK]
    found = backend.list_devices(ids)
    print(f"USB backend: {backend.name}")
    if not found:
        print("No Hantek 6022 found (connect it; check the cable and Device Manager).")
        return 1
    for i in found:
        mdl = next((m for m in hk.MODELS.values() if i.ids in (m.cold, m.warm)), None)
        state = "without firmware" if mdl and i.ids == mdl.cold else "firmware running"
        ok = bool(i.path)
        print(f"  {i}  {mdl.label if mdl else 'sigrok firmware (model by version)'}  [{state}]  driver: {i.driver or '?'}  "
              f"{'usable' if ok else 'NOT bound to WinUSB: install it with Zadig for this id'}")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list the scopes on USB and their drivers, then stop")
    ap.add_argument("--model", default="hantek6022be", choices=sorted(hk.MODELS))
    ap.add_argument("--firmware", default="", help="firmware file or folder (Intel HEX or raw .fw)")
    ap.add_argument("--flavour", default="auto", choices=("auto", "sigrok", "openhantek"))
    ap.add_argument("--frames", type=int, default=10)
    ap.add_argument("--timebase", type=float, default=1e-3, help="seconds per division")
    ap.add_argument("--range", type=float, default=10.0, dest="range_v", help="full-screen volts at the probe tip (default 10 = safest)")
    ap.add_argument("--probe", type=float, default=1.0)
    ap.add_argument("--save-eeprom", default="", help="save the EEPROM to this file (read only)")
    ap.add_argument("--zero", action="store_true", help="measure the zero offset (short the inputs first)")
    ap.add_argument("--simulate", action="store_true", help="run against the simulated chip")
    a = ap.parse_args()

    backend = None
    if a.simulate:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
        import hantek_fake as hf
        backend = hf.FakeBackend(hf.FakeHantek(model=a.model, cold=False))
    else:
        try:
            backend = default_backend()
        except UsbError as exc:
            print(f"USB layer unavailable: {exc}")
            return 2
    if a.list:
        return list_devices(backend)

    settings = ScopeSettings(model=a.model).merge({
        "time_per_div": a.timebase,
        "channels": {n: {"probe": a.probe, "range_v": a.range_v, "enabled": True, "coupling": "DC"} for n in ("CH1", "CH2")},
        "trigger": {"sweep": "auto"}}).to_dict()
    p = ScopeParams(model=a.model, firmware=a.firmware, firmware_flavour=a.flavour, settings=settings)
    dev = hk.Hantek6022Device(p, SessionClock(), backend=backend)
    print(f"Opening the {hk.MODELS[a.model].label} ...", flush=True)
    try:
        dev.open()
    except (AcquisitionError, UsbError) as exc:
        print(f"  FAIL  open - {exc}" + (f"\n        hint: {getattr(exc, 'hint', '')}" if getattr(exc, "hint", "") else ""))
        list_devices(backend)
        return 1
    try:
        print("  info: " + ", ".join(f"{k}={v}" for k, v in dev.info.items()))
        check("opened", True, f"firmware family {dev.flavour}")
        dev.apply(dev.settings)
        print(f"  sample rate {fmt(dev.sample_rate, 'Sa/s')}" + (f" ({dev.info['note']})" if dev.info.get("note") else ""))
        got = 0
        for _ in range(a.frames):
            f = dev.acquire(2.0)
            if f is None:
                continue
            got += 1
            for name, v in f.channels.items():
                m = measure(v, f.sample_rate)
                vals = [float(v.min()), float(v.max()), float(v.mean())]
                extra = f"  freq {fmt(m.get('freq'), 'Hz')}"
                print(f"  frame {got:2d} {name}: min {fmt(vals[0], 'V')}  max {fmt(vals[1], 'V')}  mean {fmt(vals[2], 'V')}"
                      f"{'  CLIPPED' if f.clipped.get(name) else ''}{'' if f.triggered else '  (untriggered)'}{extra}")
        check("frames received", got >= max(1, a.frames // 2), f"{got} of {a.frames}")
        if a.save_eeprom:
            data = dev.read_flash()
            Path(a.save_eeprom).write_bytes(bytes(data))
            check("EEPROM saved", len(data) > 0, f"{len(data)} bytes to {a.save_eeprom}")
        if a.zero:
            ans = input("Both inputs shorted (or probes disconnected)? Type 'yes' to measure the zero offset: ").strip().lower()
            if ans == "yes":
                dev.calibrate()
                print("  zero codes: " + ", ".join(f"{n}@gain{g}={z:.2f}" for (n, g), z in sorted(dev._zero.items())))
                check("zero measured", bool(dev._zero))
    finally:
        dev.close()
    print("\nALL CHECKS PASSED" if not FAILED else f"\nFAILED: {', '.join(FAILED)}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
