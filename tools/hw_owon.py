"""Check the native OWON VDS1022 / VDS1022I driver against a real scope. Start with --list: it only looks.

    python tools/hw_owon.py --list                          # the scope on USB and the driver it is bound to
    python tools/hw_owon.py                                 # open (loads the bundled FPGA image when needed), fetch 10 frames, report
    python tools/hw_owon.py --frames 30 --timebase 0.001 --range 10 --probe 1
    python tools/hw_owon.py --raw                           # also print the raw header of every data block (cursor etc.)
    python tools/hw_owon.py --save-flash flash.bin          # also save a backup of the flash memory (read only)
    python tools/hw_owon.py --calibrate                     # also measure the zero offsets with the inputs grounded inside the scope
    python tools/hw_owon.py --simulate                      # the simulated scope (tests this script)

Needs: the WinUSB driver bound to the scope (Zadig, USB 5345:1234; it replaces OWON's libusb0 driver) and no other program using the
scope. The FPGA firmware comes with the application (app/assets/firmware/owon); --firmware chooses another file or folder.
The default run only reads: it applies safe acquisition settings (both inputs DC, the widest range) and fetches frames. The flash
memory is never written.

If a real scope disagrees with the driver (a trace that is displaced or mirrored, no trigger, garbage in roll mode) the --raw output and
the number printed as "window shift" are what is needed to correct the frame alignment described in docs/protocols/owon-vds1022.md.
"""
from __future__ import annotations

import argparse
import math
import struct
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis.scope_measure import measure  # noqa: E402
from app.core.clock import SessionClock  # noqa: E402
from app.core.errors import AcquisitionError  # noqa: E402
from app.devices import owon_native as on  # noqa: E402
from app.devices.specs import SCOPE_CHANNELS, ScopeParams, ScopeSettings  # noqa: E402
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
    found = backend.list_devices([on.USB_IDS])
    print(f"USB backend: {backend.name}")
    if not found:
        print("No OWON VDS1022 (USB 5345:1234) found: connect it and check Device Manager.")
        return 1
    for i in found:
        ok = bool(i.path)
        print(f"  {i}  driver: {i.driver or '?'}  " + ("usable" if ok else "NOT bound to WinUSB: install it with Zadig for 5345:1234"))
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list the scope on USB and its driver, then stop")
    ap.add_argument("--model", default="vds1022", choices=("vds1022", "vds1022i"))
    ap.add_argument("--firmware", default="", help="FPGA firmware file or folder (default: the bundled one)")
    ap.add_argument("--frames", type=int, default=10)
    ap.add_argument("--timebase", type=float, default=1e-3, help="seconds per division")
    ap.add_argument("--range", type=float, default=50.0, dest="range_v", help="full-screen volts at the probe tip (default: the widest)")
    ap.add_argument("--probe", type=float, default=1.0)
    ap.add_argument("--raw", action="store_true", help="print the raw header of every data block")
    ap.add_argument("--save-flash", default="", help="save the flash to this file (read only)")
    ap.add_argument("--calibrate", action="store_true", help="measure the zero offsets (inputs grounded inside the scope)")
    ap.add_argument("--simulate", action="store_true", help="run against the simulated scope")
    a = ap.parse_args()

    if a.simulate:
        sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "tests"))
        import owon_fake as of
        backend = of.FakeOwonBackend(of.FakeOwon(fpga_loaded=False))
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
        "channels": {n: {"probe": a.probe, "range_v": a.range_v, "enabled": True, "coupling": "DC"} for n in SCOPE_CHANNELS},
        "trigger": {"sweep": "auto", "source": "CH1", "level": 0.0}}).to_dict()
    p = ScopeParams(model=a.model, firmware=a.firmware, link="native", settings=settings)
    dev = on.OwonNativeDevice(p, SessionClock(), backend=backend)
    print(f"Opening the {on.SCOPE_MODELS[a.model]['label']} ...", flush=True)
    try:
        dev.open()
    except (AcquisitionError, UsbError) as exc:
        print(f"  FAIL  open - {exc}" + (f"\n        hint: {getattr(exc, 'hint', '')}" if getattr(exc, "hint", "") else ""))
        list_devices(backend)
        return 1
    try:
        print("  info: " + ", ".join(f"{k}={v}" for k, v in dev.info.items()))
        check("opened", True, f"FPGA v{dev.flash.vfpga}, hardware {dev.flash.version}")
        dev.apply(dev.settings)
        print(f"  sample rate {fmt(dev.sample_rate, 'Sa/s')}")
        got = 0
        for _ in range(a.frames):
            if a.raw:
                dev._abort = False
                blocks = dev._get_blocks(__import__("time").monotonic() + 2.0)
                if blocks:
                    for name, b in blocks.items():
                        ch, ts, pn, cursor = struct.unpack_from("<BIIH", b)
                        print(f"  raw {name}: channel byte {ch}, time_sum {ts}, period_num {pn}, cursor {cursor}  "
                              f"window shift {on.SCOPE_SAMPLES - min(max(cursor, 0), on.SCOPE_SAMPLES)}")
            f = dev.acquire(2.0)
            if f is None:
                continue
            got += 1
            for name, v in f.channels.items():
                m = measure(v, f.sample_rate)
                print(f"  frame {got:2d} {name}: min {fmt(float(v.min()), 'V')}  max {fmt(float(v.max()), 'V')}  mean {fmt(float(v.mean()), 'V')}  "
                      f"freq {fmt(m.get('freq'), 'Hz')}  trigger index {f.trigger_index}"
                      f"{'  CLIPPED' if f.clipped.get(name) else ''}{'' if f.triggered else '  (untriggered)'}")
        check("frames received", got >= max(1, a.frames // 2), f"{got} of {a.frames}")
        if a.save_flash:
            data = dev.read_flash()
            Path(a.save_flash).write_bytes(bytes(data))
            check("flash saved", len(data) == on.FLASH_SIZE, f"{len(data)} bytes to {a.save_flash}")
        if a.calibrate:
            dev.calibrate()
            print("  zero codes: " + ", ".join(f"{n}@range{vb}={z:.2f}" for (n, vb), z in sorted(dev._zero.items())))
            check("zero measured", bool(dev._zero))
    finally:
        dev.close()
    print("\nALL CHECKS PASSED" if not FAILED else f"\nFAILED: {', '.join(FAILED)}")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
