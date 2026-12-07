"""Check the newer analysis, scope-test, publishing and unattended features against real instruments (read-only).

    python tools/hw_features.py --list                                  # the saved sources; nothing is opened
    python tools/hw_features.py --ppk "PPK A" --seconds 20              # power states, duty cycle, event energy, battery runtime on a real PPK2
    python tools/hw_features.py --scope "DPO4034" --channel CH1         # waveform mask, limits and a test sequence with an HTML report on a real scope
    python tools/hw_features.py --scope "DPO4034" --allow-run           # (the scope must be running to deliver frames; this lets the tool press Run)
    python tools/hw_features.py --ppk "PPK A" --publish                 # Prometheus scrape of the live numbers
    python tools/hw_features.py --ppk "PPK A" --publish --mqtt-broker broker.lan     # and a publish to a broker
    python tools/hw_features.py --ppk "PPK A" --record                  # a rolling recording that starts, writes and finishes cleanly
    python tools/hw_features.py --simulate --publish --record           # the same checks against simulated sources (tests this script)

The checks run inside the application's headless runner as an ``ampersift`` script, so they use exactly what a user's script uses. Each prints PASS / FAIL / INFO, or NOT RUN
with the reason (a signal that is not periodic cannot make a mask; a device that does not duty-cycle has no cycle); the exit code is 3 when a check failed, as for ``--run``.
``--report FILE`` writes them as JUnit XML (.xml) or JSON.

What it never does: switch a supply or a PPK2's output on, change a source voltage, write a scope's flash, or change a scope's settings (it reads the frames the scope delivers;
with ``--allow-run`` it may press Run on a stopped scope, nothing else). Sources are the ones saved in the configuration (``--config-dir`` chooses another - give it a copy of
settings.json with only the sources to check: those saved with *connect at start* connect when the runner starts, as with ``--run``). ``--record`` writes one short recording
named ``hwcheck`` to the recordings folder; the other outputs go to ``--out``.

Nothing here has been run on a real PPK2 or scope by the author of this script: the simulated run proves the script, not the instruments.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
import urllib.request
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOLS = Path(__file__).resolve().parent

LAUNCHER = """import json
import sys

import ampersift as ap

sys.path.insert(0, {tools!r})
import hw_features

hw_features.checks(ap, json.loads(ap.args()[1]))
"""


# ===================================================================================================== reporting (inside the script)
def check(ap, name: str, ok: bool, fail: str = "", note: str = "") -> bool:
    """One PASS / FAIL line (and a test case of the report): ``fail`` says what went wrong and is shown only then, ``note`` is shown either way."""
    shown = note if ok else (fail + (f" ({note})" if note and fail else "") if fail else note)
    print(f"  [{'PASS' if ok else 'FAIL':^7}] {name}" + (f" - {shown}" if shown else ""), flush=True)
    ap.report.case(name, bool(ok), "" if ok else shown)
    return bool(ok)


def info(text: str) -> None:
    print(f"  [{'INFO':^7}] {text}", flush=True)


def not_run(ap, name: str, why: str) -> None:
    print(f"  [{'NOT RUN':^7}] {name} - {why}", flush=True)
    ap.report.case(name, None, why)


def guarded(ap, label: str, fn, opts: dict) -> None:
    """One section must not stop the others: a failure becomes a FAIL line."""
    print(f"\n{label}", flush=True)
    try:
        fn(ap, opts)
    except Exception as exc:                                             # noqa: BLE001
        check(ap, f"{label}: finishes without an error", False, f"{type(exc).__name__}: {exc}")


def finite(*values) -> bool:
    return all(v is not None and math.isfinite(v) for v in values)


# ===================================================================================================== the sections
def ppk_section(ap, o: dict) -> None:
    dev = ap.ppk2(o["ppk"])
    spec = ap.manager().specs.get(dev.id)
    mode = (spec.params or {}).get("mode", "?") if spec is not None else "?"
    info(f"{dev.name}: {'simulated' if getattr(spec, 'simulated', False) else 'real'}, mode {mode}" + ("  (source mode: this tool never switches the output on)" if mode == "source" else ""))
    dev.connect()
    seconds = float(o["seconds"])
    ap.sleep(min(seconds, 2.0))
    got = ap.wait_until(lambda: (dev.stats(seconds=1) or {}).get("samples", 0) > 0, timeout=20)
    if not check(ap, "the PPK2 delivers samples", bool(got), fail="no samples within 20 s: is it connected and is the DUT drawing current?"):
        return
    ap.sleep(seconds)
    exact = dev.stats(seconds=seconds)
    info(f"exact statistics of {seconds:g} s: mean {exact['mean'] * 1e6:.2f} uA, max {exact['max'] * 1e3:.3f} mA, {exact['samples']:,} samples")
    voltage = o.get("voltage")
    states = ap.power.states(dev, seconds=seconds, voltage=voltage)
    if not check(ap, "power.states finds at least one state", bool(states and states["states"]), fail="no samples in the window"):
        return
    rows = states["states"]
    info("states: " + "; ".join(f"{r['name']} {r['mean'] * 1e6:.1f} uA ({r['time_share'] * 100:.1f} % of the time, {r['visits']} visits)" for r in rows))
    check(ap, "the time shares of the states add up to 1", abs(sum(r["time_share"] for r in rows) - 1.0) < 0.02, note=f"sum {sum(r['time_share'] for r in rows):.4f}")
    check(ap, "the states are ordered by current", [r["mean"] for r in rows] == sorted(r["mean"] for r in rows))
    check(ap, "the average of the states agrees with the exact statistics (5 %)", abs(states["mean"] - exact["mean"]) <= 0.05 * abs(exact["mean"]) + 1e-9,
          note=f"states {states['mean'] * 1e6:.2f} uA, exact {exact['mean'] * 1e6:.2f} uA")
    cyc = ap.power.cycle(dev, seconds=seconds, voltage=voltage)
    if cyc and cyc["n"] >= 3:
        info(f"duty cycle: wakes every {cyc['period']:.4f} s, jitter {cyc['interval']['jitter_pp'] * 1e3:.2f} ms p-p, {cyc['n']} cycles, awake {cyc['duty'] * 100:.2f} % of the time")
        check(ap, "the average cycle has a profile", cyc["profile"] is not None and len(cyc["profile"]["t"]) > 10)
    else:
        not_run(ap, "power.cycle", (cyc or {}).get("note", "no samples") if cyc else "no samples")
    now = ap.now()
    times = [now - seconds * f for f in (0.75, 0.5, 0.25)]
    ee = ap.power.event_energy(dev, events=times, post=0.05, seconds=seconds + 1, voltage=voltage)
    check(ap, "power.event_energy measures three windows", bool(ee) and ee["summary"]["n"] == 3 and finite(ee["summary"]["charge"]["mean"]),
          fail="no samples")
    r = ap.power.battery_runtime(states, "hcb-cp502440")
    if r.get("days"):
        info(f"a CP502440 battery would last about {r['days']:.0f} days at this load ({r['confidence']} confidence)")
        check(ap, "power.battery_runtime gives a time", r["days"] > 0)
    else:
        not_run(ap, "power.battery_runtime", "; ".join(r.get("reasons", [])) or "the load is too small to estimate")


def scope_section(ap, o: dict) -> None:
    scope = ap.scope(o["scope"])
    ch = o["channel"]
    scope.connect()
    status = scope.status()
    if status.get("run") != "run":
        if not o.get("allow_run"):
            not_run(ap, "scope frames", "the scope is stopped: press Run on it (or pass --allow-run to let this tool do it)")
            return
        scope.run()
        ap.sleep(1.0)
    frame = scope.wait_frame(timeout=15)
    m = scope.measure(ch, ["freq", "pk2pk", "mean"], frame=frame)
    info(f"{o['scope']} {ch}: {m['freq']:.6g} Hz, {m['pk2pk']:.4g} V p-p, mean {m['mean']:.4g} V" if finite(m["freq"], m["pk2pk"], m["mean"]) else f"{o['scope']} {ch}: {m}")
    check(ap, "the scope delivers frames", frame is not None)
    if not finite(m["freq"], m["pk2pk"]) or m["pk2pk"] <= 0:
        not_run(ap, "waveform mask and limits", f"{ch} has no periodic signal (connect the probe-compensation output, or a signal generator, and choose it with --channel)")
        return
    period = 1.0 / m["freq"]
    tol_v = max(0.1 * m["pk2pk"], 0.01)
    mask = ap.scopetest.make_mask(scope, channel=ch, frames=int(o["frames"]), tolerance=tol_v, time_tolerance=0.1 * period, relative=0.05)
    check(ap, "make_mask builds a band from the live frames", bool(mask.get("upper")) and bool(mask.get("lower")))
    res = ap.scopetest.mask_check(scope, mask, channel=ch, frames=int(o["frames"]))
    info(f"mask: {res['frames'] - res['failed']} of {res['frames']} frames inside, nearest approach {res['min_margin'] * 1e3:.1f} mV")
    check(ap, "later frames of a steady signal stay inside the mask", res["passed"], fail=f"{res['failed']} frames outside, worst excess {res['worst_excess']:.4g} V")
    lim = ap.scopetest.check(scope, {"freq": (0.9 * m["freq"], 1.1 * m["freq"]), "pk2pk": (0.5 * m["pk2pk"], 2.0 * m["pk2pk"])}, channel=ch, frames=int(o["frames"]))
    check(ap, "scopetest.check holds the limits of 10 % around what was measured", lim["passed"], fail=f"failed: {lim['failed']}")
    report = Path(o["out"]) / "scope_sequence.html"
    seq = ap.scopetest.sequence(scope, [{"name": "frequency and amplitude", "limits": {"freq": (0.9 * m["freq"], 1.1 * m["freq"])}},
                                        {"name": "waveform inside the mask", "mask": mask}], title="hw_features", report=report, frames=3, channel=ch, restore=True)
    check(ap, "scopetest.sequence passes both steps", seq["passed"], fail="; ".join(f"{s['name']}: {s['error'] or s['failed']}" for s in seq["steps"] if not s["passed"]))
    html = report.read_text(encoding="utf-8") if report.is_file() else ""
    check(ap, "the HTML report was written", "<svg" in html and "hw_features" in html, note=str(report))
    if o.get("allow_run") and status.get("run") != "run":
        scope.stop()
    not_run(ap, "decode capture rules", "needs a signal with a known protocol (UART / I2C) on the scope: add a capture rule with when=\"decode\" by hand")


def publish_section(ap, o: dict) -> None:
    info = ap.publish.prometheus(port=0)
    print(f"  [{'INFO':^7}] metrics at {info['url']}", flush=True)
    try:
        body = urllib.request.urlopen(info["url"], timeout=20).read().decode("utf-8")
        check(ap, "the scrape endpoint answers", "ampersift_up 1.0" in body)
        up = [ln for ln in body.splitlines() if ln.startswith("ampersift_device_up")]
        check(ap, "every source has a device_up line", len(up) == len(ap.devices()), note=f"{len(up)} lines for {len(ap.devices())} sources")
        values = [ln for ln in body.splitlines() if ln.startswith("ampersift_channel_value")]
        check(ap, "channels have values", bool(values), fail="no channel has a value yet")
        if o.get("ppk"):
            check(ap, f"the current of {o['ppk']} is published", any(f'source="{o["ppk"]}"' in ln and 'channel="I"' in ln for ln in values))
    finally:
        ap.publish.stop(info["id"])
    broker = o.get("mqtt_broker")
    if not broker:
        not_run(ap, "MQTT publisher", "no broker given (--mqtt-broker HOST[:PORT])")
        return
    pub = ap.publish.mqtt(broker, topic="hwcheck/ampersift", interval=0.5, tls=bool(o.get("mqtt_tls")), username=o.get("mqtt_user"), password=o.get("mqtt_password"))
    try:
        ok = ap.wait_until(lambda: ap.publish.all()[0]["published"] > 3, timeout=20)
        row = ap.publish.all()[0]
        check(ap, f"messages reach the broker {pub['broker']}", bool(ok), fail=row["last_error"] or "no message was sent")
        if ok:
            info_text = f"published {row['published']} messages, {row['errors']} errors"
            print(f"  [{'INFO':^7}] {info_text}", flush=True)
    finally:
        ap.publish.stop()


def record_section(ap, o: dict) -> None:
    st = ap.unattended.record("hwcheck", every=0, keep=0)
    try:
        ap.sleep(3.0)
        now = ap.unattended.status()["record"]
        check(ap, "a recording is running", now["recording"] == "recording" and Path(now["path"]).is_dir(), note=now["path"])
    finally:
        ap.unattended.stop()
    manifest = Path(st["path"]) / "manifest.json"
    status = json.loads(manifest.read_text(encoding="utf-8")).get("status") if manifest.is_file() else "missing"
    check(ap, "it finished cleanly (manifest status complete)", status == "complete", fail=f"status {status}")


def checks(ap, opts: dict) -> None:
    """Run the sections the options ask for, inside an ``ampersift`` script. The simulated run adds a scope when none was named."""
    o = dict(opts)
    if o.get("simulate"):
        o["ppk"] = o.get("ppk") or "Sim PPK A"
        if not o.get("scope"):
            ap.add_device("scope", name="Sim Scope", simulated=True, connect=True)
            o["scope"] = "Sim Scope"
    print(f"Ampersift features check  ({'simulated sources' if o.get('simulate') else 'real sources'}; read-only)", flush=True)
    if o.get("ppk"):
        guarded(ap, f"Power analysis on {o['ppk']}", ppk_section, o)
    if o.get("scope"):
        guarded(ap, f"Scope tests on {o['scope']}", scope_section, o)
    if o.get("publish"):
        guarded(ap, "Publishing", publish_section, o)
    if o.get("record"):
        guarded(ap, "Rolling recording", record_section, o)
    s = ap.report.summary()
    print(f"\n{s['passed']} passed, {s['failed']} failed, {s['skipped']} not run", flush=True)


# ===================================================================================================== the command line
def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--list", action="store_true", help="list the saved sources and exit (nothing is opened)")
    p.add_argument("--ppk", metavar="NAME", help="a saved PPK2 / Otii Arc source to analyse (power states, cycle, event energy, battery runtime)")
    p.add_argument("--seconds", type=float, default=15.0, help="seconds of data to analyse (default 15)")
    p.add_argument("--voltage", type=float, help="supply voltage in volts for the energies (default: unknown, no energies)")
    p.add_argument("--scope", metavar="NAME", help="a saved oscilloscope source to run the mask, limit and sequence tests on")
    p.add_argument("--channel", default="CH1", help="the scope channel that carries a periodic signal (default CH1)")
    p.add_argument("--frames", type=int, default=6, help="frames per scope test (default 6)")
    p.add_argument("--allow-run", action="store_true", help="press Run on a stopped scope (and stop it again afterwards)")
    p.add_argument("--publish", action="store_true", help="check the Prometheus endpoint on the live numbers")
    p.add_argument("--mqtt-broker", metavar="HOST[:PORT]", help="with --publish: also publish to this broker (a topic hwcheck/ampersift)")
    p.add_argument("--mqtt-tls", action="store_true", help="use TLS for the broker")
    p.add_argument("--mqtt-user", metavar="NAME")
    p.add_argument("--mqtt-password-file", metavar="FILE", help="the first line is the broker password (or AMPERSIFT_MQTT_PASSWORD)")
    p.add_argument("--record", action="store_true", help="check a rolling recording: start, write for 3 s, finish (one recording named hwcheck in the recordings folder)")
    p.add_argument("--simulate", action="store_true", help="run against simulated sources (tests this script; touches no instrument and no saved configuration)")
    p.add_argument("--config-dir", metavar="DIR", help="use this configuration directory (a copy of settings.json with only the sources to check)")
    p.add_argument("--out", metavar="DIR", help="where files go (the scope report); default a temporary folder")
    p.add_argument("--report", metavar="FILE", help="write the checks as JUnit XML (.xml) or JSON")
    p.add_argument("--timeout", type=float, default=600.0, help="stop after this many seconds (default 600)")
    return p


def list_sources() -> int:
    os.environ["QT_QPA_PLATFORM"] = "offscreen"
    sys.path.insert(0, str(ROOT))
    from app.config.settings import Settings
    s = Settings()
    s.load()
    specs = s.get_sources()
    print(f"{len(specs)} saved source(s) in {s.path}:")
    for sp in specs:
        print(f"  {sp.name:<24} {sp.kind:<12} {'connects at start' if sp.auto_connect else ''}{'  (simulated)' if sp.simulated else ''}")
    return 0


def main(argv=None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.config_dir:
        os.environ["IPPK_CONFIG_DIR"] = args.config_dir
    if args.list:
        return list_sources()
    if not (args.simulate or args.ppk or args.scope or args.publish or args.record):
        parser.error("name something to check: --ppk, --scope, --publish, --record (or --simulate)")
    if args.mqtt_broker and not args.publish:
        parser.error("--mqtt-broker belongs to --publish")
    if args.seconds < 3 or args.frames < 2 or args.timeout <= 0:
        parser.error("--seconds is at least 3, --frames at least 2, --timeout above 0")
    password = None
    if args.mqtt_password_file:
        try:
            password = Path(args.mqtt_password_file).read_text(encoding="utf-8").splitlines()[0].strip()
        except (OSError, IndexError) as exc:
            parser.error(f"cannot read --mqtt-password-file: {exc}")
    password = password or os.environ.get("AMPERSIFT_MQTT_PASSWORD") or None
    out = Path(args.out) if args.out else Path(tempfile.mkdtemp(prefix="ampersift_hw_features_"))
    out.mkdir(parents=True, exist_ok=True)
    if args.simulate and not args.config_dir:
        os.environ["IPPK_CONFIG_DIR"] = str(out / "config")                 # (the demo sources are saved by the application: not into the user's configuration)
        if args.record:
            (out / "config").mkdir(parents=True, exist_ok=True)
            (out / "config" / "settings.json").write_text(json.dumps({"prefs": {"recordings_dir": str(out / "recordings")}}), encoding="utf-8")
    opts = {"ppk": args.ppk, "seconds": args.seconds, "voltage": args.voltage, "scope": args.scope, "channel": args.channel, "frames": args.frames, "allow_run": args.allow_run,
            "publish": args.publish, "mqtt_broker": args.mqtt_broker, "mqtt_tls": args.mqtt_tls, "mqtt_user": args.mqtt_user, "mqtt_password": password, "record": args.record,
            "simulate": args.simulate, "out": str(out)}
    launcher = out / "_hw_features_launcher.py"
    launcher.write_text(LAUNCHER.format(tools=str(TOOLS)), encoding="utf-8")
    sys.path.insert(0, str(ROOT))
    from app.runner import run_script
    return run_script(str(launcher), [json.dumps(opts)], simulate=args.simulate, timeout=args.timeout, report=args.report)


if __name__ == "__main__":
    sys.exit(main())
