"""Check the OWON VDS1022 / VDS1022I driver against a real scope through the ``vds1022`` package.

    python tools/hw_scope.py --firmware C:\\path\\to\\fwr            # open, show the scope, fetch 20 frames, report fps and readings
    python tools/hw_scope.py --firmware ... --frames 50 --timebase 0.005 --probe 10
    python tools/hw_scope.py --firmware ... --autoset               # also let the scope choose ranges / timebase / level
    python tools/hw_scope.py --firmware ... --save-flash flash.bin  # also save a backup of the flash memory (read only)
    python tools/hw_scope.py --firmware ... --calibrate             # zero calibration: asks first; disconnect the probes
    python tools/hw_scope.py --simulate                             # the simulated scope (tests this script)

Needs: ``pip install "git+https://github.com/florentbr/OWON-VDS1022.git#subdirectory=api/python"`` (with pyusb and a libusb
library), a libusb-compatible driver for the scope on Windows (OWON's libusb0 driver from its installer, or WinUSB via Zadig), no
other program using the scope, and OWON's FPGA firmware (a VDS1022_FPGAV<n>_*.bin file, or a folder holding them) - this
application does not ship it. The default run only reads: it applies safe acquisition settings (both inputs DC, wide ranges)
and fetches frames; nothing is switched (the MULTI port is left as the trigger output). The flash memory is never written.
"""
from __future__ import annotations

import argparse
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.analysis.scope_measure import measure  # noqa: E402
from app.core.clock import SessionClock  # noqa: E402
from app.devices.scope import SimScope, Vds1022Device  # noqa: E402
from app.devices.specs import SCOPE_MODELS, ScopeParams, ScopeSettings  # noqa: E402

FAILED = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" - {detail}" if detail else ""), flush=True)
    if not ok:
        FAILED.append(name)


def fmt(v: float, unit: str) -> str:
    if v is None or not math.isfinite(v):
        return "-"
    for scale, prefix in ((1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "u"), (1e-9, "n")):
        if abs(v) >= scale or scale == 1e-9:
            return f"{v / scale:.4g} {prefix}{unit}"
    return f"{v:g} {unit}"


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--firmware", default="", help="FPGA firmware file or folder (empty = the package's own fwr folder)")
    ap.add_argument("--model", default="vds1022", choices=sorted(SCOPE_MODELS))
    ap.add_argument("--frames", type=int, default=20)
    ap.add_argument("--timebase", type=float, default=5e-3, help="frame duration in s (10 divisions); default 5 ms")
    ap.add_argument("--probe", type=float, default=10.0, help="probe ratio of both channels (1, 10, 100)")
    ap.add_argument("--range", type=float, default=0.0, help="full-screen range in V at the probe tip (default: the widest)")
    ap.add_argument("--autoset", action="store_true", help="run the scope's autoset before fetching")
    ap.add_argument("--save-flash", default="", metavar="FILE", help="save a copy of the flash memory (read only)")
    ap.add_argument("--calibrate", action="store_true", help="zero calibration (asks first; the probes must be disconnected)")
    ap.add_argument("--yes", action="store_true", help="do not ask before calibrating")
    ap.add_argument("--simulate", action="store_true", help="run against the simulated scope (tests this script)")
    args = ap.parse_args()

    params = ScopeParams(model=args.model, firmware=args.firmware)
    clock = SessionClock()
    dev = SimScope(seed=1, clock=clock, model=args.model) if args.simulate else Vds1022Device(params, clock=clock)
    print(f"{SCOPE_MODELS[args.model]['label']} ({'simulated' if args.simulate else 'USB, through the vds1022 package'})", flush=True)
    try:
        dev.open()
    except Exception as exc:
        check("open", False, f"{type(exc).__name__}: {exc}" + (f"\n        hint: {exc.hint}" if getattr(exc, "hint", "") else ""))
        return 1
    try:
        check("open", True, " / ".join(f"{k}={v}" for k, v in dev.info.items()))
        widest = 50.0 * args.probe
        rng = args.range or widest
        settings = ScopeSettings().merge({
            "channels": {n: {"enabled": True, "coupling": "DC", "probe": args.probe, "range_v": rng, "offset": 0.5}
                         for n in ("CH1", "CH2")},
            "timebase_s": args.timebase, "roll": "off", "peak": False, "multi": "trigger_out",
            "trigger": {"source": "CH1", "mode": "edge", "condition": "rise", "level": 0.0, "position": 0.5, "sweep": "auto"}})
        dev.apply(settings)
        check("apply settings", True, f"{settings.sample_rate:g} Sa/s, {rng:g} V full screen, probe x{args.probe:g}")
        if args.autoset:
            settings = dev.autoset()
            c = settings.channels
            check("autoset", True, f"CH1 {c['CH1'].range_v:g} V, CH2 {c['CH2'].range_v:g} V, {settings.time_per_div * 1e3:g} ms/div, "
                                   f"trigger {settings.trigger.source} {settings.trigger.level:.3g} V")
        frames, t0 = [], time.perf_counter()
        while len(frames) < args.frames and time.perf_counter() - t0 < max(10.0, 3 * args.frames * settings.timebase_s):
            f = dev.acquire(1.0)
            if f is not None:
                frames.append(f)
        elapsed = time.perf_counter() - t0
        check("frames arrive", len(frames) == args.frames, f"{len(frames)} frames in {elapsed:.1f} s = {len(frames) / elapsed:.1f} fps")
        if frames:
            f = frames[-1]
            check("frame size", f.n > 0, f"{f.n} samples per channel, trigger at sample {f.trigger_index}, "
                                         f"{'triggered' if f.triggered else 'free running'}")
            for name, y in f.channels.items():
                m = measure(y, f.sample_rate, ["pk2pk", "rms", "mean", "freq"])
                print(f"    {name}: Vpp {fmt(m['pk2pk'], 'V')}  Vrms {fmt(m['rms'], 'V')}  mean {fmt(m['mean'], 'V')}  "
                      f"frequency {fmt(m['freq'], 'Hz')}" + ("  CLIPPED" if f.clipped.get(name) else ""), flush=True)
        if args.save_flash:
            data = dev.read_flash()
            Path(args.save_flash).write_bytes(data)
            check("flash backup", len(data) > 0, f"{len(data)} bytes -> {args.save_flash}")
        if args.calibrate:
            ok = args.yes or input("Calibrate the zero offsets now? Disconnect the probes from CH1 and CH2 first. [y/N] ").strip().lower() == "y"
            if ok:
                t1 = time.perf_counter()
                dev.calibrate()
                check("calibration", True, f"{time.perf_counter() - t1:.0f} s (saved by the package next to its module)")
            else:
                print("  calibration skipped", flush=True)
    except Exception as exc:
        check("acquisition", False, f"{type(exc).__name__}: {exc}" + (f"\n        hint: {exc.hint}" if getattr(exc, "hint", "") else ""))
    finally:
        dev.close()
    print("FAILED: " + ", ".join(FAILED) if FAILED else "all checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
