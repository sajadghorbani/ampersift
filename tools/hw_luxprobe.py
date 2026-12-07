"""Read-only check of LuxProbe with a real camera (or a picture): lists the cameras Qt knows (without opening any), and - only when you name one - opens it,
reads a few pictures, runs a profile on them and prints what every region read. Nothing is written to the camera or to any device.

    python tools/hw_luxprobe.py --list                              # the cameras Qt lists (none is opened)
    python tools/hw_luxprobe.py --camera "" --frames 20             # the default camera: picture size, rate, brightness
    python tools/hw_luxprobe.py --camera "HD Webcam" --profile panel.luxprobe.json --save shot.png
    python tools/hw_luxprobe.py --picture photo.png --profile panel.luxprobe.json     # no camera: a photograph
    python tools/hw_luxprobe.py --simulate --profile panel.luxprobe.json              # the virtual panel

Exit code 0 when every region of the profile read a valid value in the last picture, 1 otherwise, 2 on a setup problem.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list the cameras (nothing is opened) and exit")
    ap.add_argument("--camera", default=None, help="open this camera (its id or name; empty: the default one) - without this option no camera is opened")
    ap.add_argument("--backend", default="qt", choices=("qt", "opencv"), help="how to open it")
    ap.add_argument("--picture", default=None, help="use this picture file instead of a camera")
    ap.add_argument("--simulate", action="store_true", help="use the virtual panel")
    ap.add_argument("--profile", default=None, help="a .luxprobe.json profile to run on the pictures")
    ap.add_argument("--frames", type=int, default=15, help="how many pictures to read (default 15)")
    ap.add_argument("--save", default=None, help="save the last picture, with the regions and values drawn over it, to this PNG")
    args = ap.parse_args(argv)

    from PyQt6 import QtWidgets
    app = QtWidgets.QApplication.instance() or QtWidgets.QApplication([])
    from app.devices import luxprobe_sources as ls
    from app.luxprobe import ConfigError, Pipeline, ProbeConfig, SourceError, create_source, list_cameras, synthetic

    if args.list:
        cams = [c for c in list_cameras() if c["kind"] == "qt"]
        print(f"{len(cams)} camera(s) found by Qt (none was opened):")
        for c in cams:
            print(f"  id={c['id']!r}  {c['name']}")
        print("OpenCV cameras are not listed (that would open them): give their index to --camera with --backend opencv.")
        return 0
    if args.camera is None and not args.picture and not args.simulate:
        print("Nothing to read: give --camera NAME (opens that camera), --picture FILE or --simulate; --list shows the cameras.")
        return 2
    try:
        if args.simulate:
            source = create_source("synthetic", fps=10)
        elif args.picture:
            source = ls.FileSource(camera=args.picture, fps=10)
        else:
            source = create_source(args.backend, camera=args.camera)
        cfg = ProbeConfig.load(args.profile) if args.profile else (synthetic.demo_config() if args.simulate else ProbeConfig())
        source.open()
    except (SourceError, ConfigError) as exc:
        print(f"cannot start: {exc}" + (f"\n  {exc.hint}" if getattr(exc, 'hint', '') else ""))
        return 2
    pipe = Pipeline(cfg)
    pipe.warmup = False
    res = frame = None
    t0 = time.monotonic()
    got = 0
    try:
        while got < args.frames and time.monotonic() - t0 < 30:
            f = source.read(1.0)
            if f is None:
                continue
            got += 1
            frame = f.image
            res = pipe.process(frame, t_ns=time.monotonic_ns())
            app.processEvents()
    except SourceError as exc:
        print(f"the camera failed: {exc}")
        return 2
    finally:
        source.close()
    if frame is None:
        print("no picture arrived in 30 s")
        return 2
    h, w = frame.shape[:2]
    rate = got / max(time.monotonic() - t0, 1e-6)
    print(f"{source.info.get('camera', '?')}: {got} pictures, {w} x {h}, about {rate:.1f} per second; mean brightness {frame.mean():.0f}/255")
    ok = True
    if cfg.rois and res is not None:
        if res.error:
            print("profile error:", res.error)
            return 1
        print(f"analysis {res.ms:.0f} ms for {len(cfg.rois)} region(s):")
        for name, p in res.properties.items():
            print(f"  {name:24} {p.text:>14} {p.unit:5} confidence {p.confidence * 100:3.0f}%  {'' if p.valid else 'NOT VALID: ' + p.message}")
        ok = all(p.valid for p in res.properties.values())
    if args.save and res is not None:
        from app.ui.luxprobe_overlay import render_picture
        render_picture(frame, res, cfg, True).save(args.save, "PNG")
        print("saved", args.save)
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
