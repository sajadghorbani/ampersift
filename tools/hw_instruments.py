"""Check the bench-instrument drivers against the real instruments.

    python tools/hw_instruments.py --list
    python tools/hw_instruments.py --meter COM8 --seconds 10           # OWON XDM1041 (serial)
    python tools/hw_instruments.py --dmm6500 192.168.1.50              # Keithley DMM6500 over LAN (raw socket, port 5025)
    python tools/hw_instruments.py --dmm6500 "USB0::0x05E6::0x6500::SERIAL::INSTR"     # ... or a VISA resource (pyvisa)
    python tools/hw_instruments.py --psu COM9 --seconds 10             # OWON SPE6053
    python tools/hw_instruments.py --korad COM5                        # Korad KD3005P
    python tools/hw_instruments.py --etp COM5 --show-frames            # East Tester ETP3005A (RS-232, 9600 baud), read only
    python tools/hw_instruments.py --attenuator 192.168.1.60           # Mini-Circuits RC4DAT / RC8DAT over HTTP (--att-model for others)
    python tools/hw_instruments.py --chamber COM3 --show-frames        # Vötsch VT 4002 climate chamber (RS-232, 9600 baud)
    python tools/hw_instruments.py --psu COM9 --output-test            # switches the output ON at 1.000 V / 0.100 A for ~3 s

The default checks only READ: identify, read the settings, measure for a while and report the reading rate. A supply output is
never touched unless ``--output-test`` is given - run that one with nothing connected to the terminals. The attenuator is only
changed with ``--att-test`` (sets channel 4 to 20 dB and back). Nothing is written to a multimeter except its configuration
(function / range / speed) when ``--function`` is given or when the driver applies the saved settings on connecting.

``--etp`` only READS (identify, rated voltage / current, settings, measure for a while, report): it never sets a value and
the supply has no output switch to test. ``--show-frames`` prints every command sent and every reply received - send that output
along when a reply is rejected; the reply formats of the ETP supplies are not documented. ``--etp-model`` names another model of
the series (default etp3005a). Not tried on a real supply.

``--chamber`` only READS (identify, parse the reply, read for a while, report); ``--show-frames`` prints every frame sent and
received. ``--chamber-test`` writes the chamber's setpoint once to the current actual temperature rounded to a whole degree and
back to the value it had (it keeps the start bit as it is: it neither starts nor stops the chamber; a running chamber regulates to
that temperature for a moment). Not tried on a real chamber.
"""
from __future__ import annotations

import argparse
import math
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.devices.attenuator import Rc4dat, SimAttLink  # noqa: E402
from app.devices.east_tester import EtpLink, EtpSupply, SimEtpLink  # noqa: E402
from app.devices.instruments import SerialScpi, SimSpeLink, SimXdmLink, Spe6053, Xdm1041  # noqa: E402
from app.devices.keithley import Dmm6500, SimDmmLink  # noqa: E402
from app.devices.korad import Kd3005p, KoradLink, SimKoradLink  # noqa: E402
from app.devices.scpi_links import HttpLink, TcpScpi, VisaScpi  # noqa: E402
from app.devices.specs import PSU_MODELS, AttParams, ChamberParams, MeterParams, PsuParams, att_model  # noqa: E402
from app.devices.transports import serial_ports  # noqa: E402
from app.devices.vt4002 import SimVt4002Link, Vt4002, Vt4002Link  # noqa: E402
from app.storage.series_stream import fmt_value  # noqa: E402

FAILED = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" - {detail}" if detail else ""), flush=True)
    if not ok:
        FAILED.append(name)


def measure(driver, seconds: float) -> list:
    rows, t0 = [], time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        t = time.perf_counter()
        rows.append((t - t0, driver.read(), time.perf_counter() - t))
    return rows


def run_meter(port: str, seconds: float, function: str, simulate: bool = False) -> None:
    print(f"multimeter on {port}", flush=True)
    drv = Xdm1041(SimXdmLink() if simulate else SerialScpi(port, 115200), MeterParams(port=port, function=function or "VOLT:DC"))
    try:
        drv.open()
    except Exception as exc:
        check("open + *IDN?", False, f"{type(exc).__name__}: {exc}")
        return
    check("open + *IDN?", True, " / ".join(f"{k}={v}" for k, v in drv.info.items()))
    rows = measure(drv, seconds)
    values = [r[1][0] for r in rows]
    good = [v for v in values if not math.isnan(v)]
    rate = len(rows) / seconds
    check("readings arrive", len(rows) >= 3, f"{len(rows)} readings, {rate:.1f}/s, slowest answer {max(r[2] for r in rows):.2f} s")
    check("readings are numbers", len(good) >= len(rows) * 0.9, f"{len(good)} of {len(rows)} numeric; last: "
          f"{fmt_value(values[-1], drv.channels()[0].unit)}")
    drv.close()


def run_psu(port: str, seconds: float, output_test: bool, simulate: bool = False, korad: bool = False) -> None:
    print(f"{'Korad' if korad else 'OWON'} power supply on {port}", flush=True)
    if korad:
        drv = Kd3005p(SimKoradLink() if simulate else KoradLink(port, 9600), PsuParams(model="kd3005p", port=port, baudrate=9600))
    else:
        drv = Spe6053(SimSpeLink() if simulate else SerialScpi(port, 115200), PsuParams(port=port))
    try:
        drv.open()
    except Exception as exc:
        check("open + *IDN?", False, f"{type(exc).__name__}: {exc}")
        return
    check("open + *IDN?", True, " / ".join(f"{k}={v}" for k, v in drv.info.items()))
    st = drv.state()
    check("settings read", not math.isnan(st["vset"]) and not math.isnan(st["iset"]),
          f"set {st['vset']:g} V, limit {st['iset']:g} A, output {'ON' if st['output'] else 'OFF'}")
    rows = measure(drv, seconds)
    ok = [r for r in rows if not math.isnan(r[1][0])]
    check("measurements arrive", len(ok) >= 3, f"{len(rows)} readings, {len(rows) / seconds:.1f}/s, last "
          f"{fmt_value(rows[-1][1][0], 'V')} {fmt_value(rows[-1][1][1], 'A')}")
    if output_test:
        print("  output test: switching the output ON at 1.000 V / 0.100 A for about 3 s", flush=True)
        before = drv.state()
        try:
            drv.set_current(0.1)
            drv.set_voltage(1.0)
            drv.set_output(True)
            time.sleep(1.5)
            v = [drv.read()[0] for _ in range(5)]
            check("output follows the setpoint", abs(sum(v) / len(v) - 1.0) < 0.1, f"measured {sum(v) / len(v):.3f} V")
        finally:
            drv.set_output(False)
            drv.set_voltage(before["vset"] if not math.isnan(before["vset"]) else 0.0)
            drv.set_current(before["iset"] if not math.isnan(before["iset"]) else 0.0)
        time.sleep(0.8)
        check("output off again", drv.read()[0] < 0.2, f"measured {drv.read()[0]:.3f} V")
    drv.close()


def run_etp(port: str, seconds: float, show_frames: bool, simulate: bool = False, model: str = "etp3005a") -> None:
    """Read only: identify, rating, settings, then READ:ALL? for a while. Nothing is written to the supply."""
    if model not in PSU_MODELS or not model.startswith("etp"):
        check("model", False, f"{model!r} is not one of {', '.join(k for k in PSU_MODELS if k.startswith('etp'))}")
        return
    params = PsuParams(model=model, port=port, baudrate=9600)
    print(f"{PSU_MODELS[model]['label']} on {port} (9600 baud)", flush=True)
    link = SimEtpLink(model=model) if simulate else EtpLink(port, 9600)
    if show_frames:
        link.trace = lambda d, t: print(f"    {'->' if d == 'tx' else '<-'} {t!r}", flush=True)
    drv = EtpSupply(link, params)
    try:
        drv.open()
    except Exception as exc:
        check("open + *IDN?", False, f"{type(exc).__name__}: {exc}" + (f"  hint: {exc.hint}" if getattr(exc, "hint", "") else ""))
        return
    check("open + *IDN?", True, " / ".join(f"{k}={v}" for k, v in drv.info.items()))
    check("rating matches the model", "warning" not in drv.info and "rating" in drv.info, drv.info.get("warning", drv.info.get("rating", "no rating read")))
    st = drv.state()
    check("settings read", not math.isnan(st["vset"]) and not math.isnan(st["iset"]), f"set {st['vset']:g} V, limit {st['iset']:g} A (no output switch: always on)")
    rows = []
    t0 = time.perf_counter()
    try:
        while time.perf_counter() - t0 < seconds:
            t = time.perf_counter()
            rows.append((t - t0, drv.read(), time.perf_counter() - t))
    except Exception as exc:
        check("measurements arrive", False, f"{type(exc).__name__}: {exc}" + (f"  hint: {exc.hint}" if getattr(exc, "hint", "") else ""))
        drv.close()
        return
    check("measurements arrive", len(rows) >= 3, f"{len(rows)} readings, {len(rows) / seconds:.1f}/s, last "
          f"{fmt_value(rows[-1][1][0], 'V')} {fmt_value(rows[-1][1][1], 'A')} {fmt_value(rows[-1][1][2], 'W')}")
    drv.close()


def run_dmm6500(target: str, seconds: float, function: str, simulate: bool = False) -> None:
    print(f"Keithley DMM6500 at {target}", flush=True)
    visa = target.upper().startswith(("USB", "TCPIP", "GPIB", "ASRL"))
    link = SimDmmLink() if simulate else (VisaScpi(target) if visa else TcpScpi(target, 5025))
    drv = Dmm6500(link, MeterParams(model="dmm6500", function=function or "VOLT:DC", connection="visa" if visa else "tcp"))
    try:
        drv.open()
    except Exception as exc:
        check("open + *IDN?", False, f"{type(exc).__name__}: {exc}" + (f"  hint: {exc.hint}" if getattr(exc, "hint", "") else ""))
        return
    check("open + *IDN?", True, " / ".join(f"{k}={v}" for k, v in drv.info.items()))
    check("settings accepted", "warning" not in drv.info, drv.info.get("warning", ""))
    rows = measure(drv, seconds)
    good = [r[1][0] for r in rows if r[1][0] == r[1][0]]
    check("readings arrive", len(rows) >= 3, f"{len(rows)} readings, {len(rows) / seconds:.1f}/s, slowest answer {max(r[2] for r in rows):.2f} s")
    check("readings are numbers", len(good) >= len(rows) * 0.9, f"last: {fmt_value(rows[-1][1][0], drv.channels()[0].unit)}")
    drv.close()


def run_attenuator(host: str, change: bool, simulate: bool = False, model: str = "rc4dat-6g-60") -> None:
    print(f"Mini-Circuits attenuator at {host} (set up as {model})", flush=True)
    drv = Rc4dat(SimAttLink(model=att_model(model).label) if simulate else HttpLink(host, 80), AttParams(model=model, host=host))
    try:
        drv.open()
    except Exception as exc:
        check("open + :MN?", False, f"{type(exc).__name__}: {exc}" + (f"  hint: {exc.hint}" if getattr(exc, "hint", "") else ""))
        return
    check("open + :MN?", True, " / ".join(f"{k}={v}" for k, v in drv.info.items()))
    start = drv.read()
    check("attenuations read", True, f"CH1-{len(start)}: " + ", ".join(f"{a:g} dB" for a in start))
    if change:
        print("  attenuator test: channel 4 -> 20 dB and back", flush=True)
        try:
            drv.set_attenuation(4, 20.0)
            now = drv.read()[3]
            check("channel 4 follows", now == 20.0, f"read {now:g} dB")
        finally:
            drv.set_attenuation(4, start[3])
        check("channel 4 restored", drv.read()[3] == start[3], f"{drv.read()[3]:g} dB")
    drv.close()


def run_chamber(port: str, seconds: float, show_frames: bool, change: bool, simulate: bool = False, address: int = 0,
                baud: int = 9600) -> None:
    print(f"climate chamber on {port} (address {address:02d}, {baud} baud)", flush=True)
    link = SimVt4002Link(address=address) if simulate else Vt4002Link(port, baud, address)
    if show_frames:
        link.trace = lambda d, t: print(f"    {'->' if d == 'tx' else '<-'} {t!r}", flush=True)
    drv = Vt4002(link, ChamberParams(port=port, baudrate=baud, address=address))
    try:
        drv.open()
    except Exception as exc:
        check("open + $%02dI" % address, False, f"{type(exc).__name__}: {exc}" + (f"  hint: {exc.hint}" if getattr(exc, "hint", "") else ""))
        return
    check("open + $%02dI" % address, True, " / ".join(f"{k}={v}" for k, v in drv.info.items()))
    r = drv.reading
    print("  analog (nominal, actual): " + ", ".join(f"({n:g}, {a:g})" for n, a in r.pairs), flush=True)
    print(f"  digital block: {r.bits}  (start={int(r.running)}, alarm={int(r.alarm)}, Temper={int(r.bit(3))})", flush=True)
    st = drv.state()
    check("state read", not math.isnan(st["setpoint"]), f"setpoint {st['setpoint']:g} °C, actual {st['actual']:g} °C, "
          f"{'running' if st['running'] else 'stopped'}" + (f", ALARM: {st['error_text']}" if st["error"] else ""))
    rows, t0 = [], time.perf_counter()
    while time.perf_counter() - t0 < seconds:
        t = time.perf_counter()
        rows.append((t - t0, drv.read(), time.perf_counter() - t))
        time.sleep(1.0)
    good = [r[1][0] for r in rows if not math.isnan(r[1][0])]
    check("readings arrive", len(rows) >= 2 and len(good) == len(rows),
          f"{len(rows)} readings, slowest answer {max(r[2] for r in rows):.2f} s, last {fmt_value(rows[-1][1][0], '°C')} "
          f"(setpoint {fmt_value(rows[-1][1][1], '°C')})")
    if change:
        before = drv.state()
        target = float(round(before["actual"]))
        print(f"  chamber test: setpoint {before['setpoint']:g} -> {target:g} °C and back (start bit stays "
              f"{'on' if before['running'] else 'off'})", flush=True)
        try:
            drv.set_setpoint(target)
            now = drv.state()
            check("setpoint follows", now["setpoint"] == target and now["running"] == before["running"],
                  f"setpoint {now['setpoint']:g} °C, {'running' if now['running'] else 'stopped'}")
        finally:
            drv.set_setpoint(before["setpoint"])
        back = drv.state()
        check("setpoint restored", back["setpoint"] == before["setpoint"] and back["running"] == before["running"],
              f"setpoint {back['setpoint']:g} °C")
    drv.close()


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--list", action="store_true", help="list the serial ports and exit")
    ap.add_argument("--meter", metavar="PORT", help="COM port of the XDM1041")
    ap.add_argument("--psu", metavar="PORT", help="COM port of the SPE6053")
    ap.add_argument("--korad", metavar="PORT", help="COM port of the Korad KD3005P")
    ap.add_argument("--dmm6500", metavar="HOST_OR_VISA", help="IP address or VISA resource of the Keithley DMM6500")
    ap.add_argument("--etp", metavar="PORT", help="COM port of the East Tester ETP3005A (RS-232 / USB-RS232 adapter), read only")
    ap.add_argument("--etp-model", default="etp3005a", help="another model of the ETP3000A series, e.g. etp3010a (default etp3005a)")
    ap.add_argument("--attenuator", metavar="HOST", help="IP address of the Mini-Circuits RC4DAT / RC8DAT")
    ap.add_argument("--att-model", default="rc4dat-6g-60", help="its model: rc4dat-6g-30, rc4dat-6g-60, rc4dat-6g-95, rc4dat-8g-95, "
                    "rc4dat-8g-120h or rc8dat-8g-95 (decides the channels; default rc4dat-6g-60)")
    ap.add_argument("--att-test", action="store_true", help="also set attenuator channel 4 to 20 dB and back")
    ap.add_argument("--chamber", metavar="PORT", help="COM port of the Vötsch VT 4002 climate chamber")
    ap.add_argument("--chamber-address", type=int, default=0, help="chamber address (default 0)")
    ap.add_argument("--chamber-baud", type=int, default=9600, help="chamber baud rate (default 9600)")
    ap.add_argument("--show-frames", action="store_true", help="print the frames / commands sent to and received from the chamber or the ETP supply")
    ap.add_argument("--chamber-test", action="store_true", help="also write the chamber's setpoint to the actual temperature and back")
    ap.add_argument("--seconds", type=float, default=8.0, help="how long to measure (default 8)")
    ap.add_argument("--function", default="", help="configure the multimeter first, e.g. VOLT:DC, CURR:DC, RES")
    ap.add_argument("--simulate", action="store_true", help="run the checks against simulated instruments (tests this script)")
    ap.add_argument("--output-test", action="store_true", help="also switch the supply output on at 1 V / 0.1 A for ~3 s")
    args = ap.parse_args()
    if args.simulate:
        args.meter, args.psu = args.meter or "SIM", args.psu or "SIM"
        args.korad, args.dmm6500, args.attenuator = args.korad or "SIM", args.dmm6500 or "SIM", args.attenuator or "SIM"
        args.chamber = args.chamber or "SIM"
        args.etp = args.etp or "SIM"
    elif args.list or not (args.meter or args.psu or args.korad or args.dmm6500 or args.attenuator or args.chamber or args.etp):
        for p in serial_ports():
            print(f"{p['device']:8} {p['description']}")
        return 0
    if args.meter:
        run_meter(args.meter, args.seconds, args.function, args.simulate)
    if args.psu:
        run_psu(args.psu, args.seconds, args.output_test, args.simulate)
    if args.korad:
        run_psu(args.korad, args.seconds, args.output_test, args.simulate, korad=True)
    if args.etp:
        run_etp(args.etp, min(args.seconds, 4.0) if args.simulate else args.seconds, args.show_frames, args.simulate, args.etp_model)
    if args.dmm6500:
        run_dmm6500(args.dmm6500, args.seconds, args.function, args.simulate)
    if args.attenuator:
        run_attenuator(args.attenuator, args.att_test or (args.simulate and args.output_test), args.simulate, args.att_model)
    if args.chamber:
        run_chamber(args.chamber, min(args.seconds, 4.0) if args.simulate else args.seconds, args.show_frames,
                    args.chamber_test or (args.simulate and args.output_test), args.simulate, args.chamber_address, args.chamber_baud)
    print("FAILED: " + ", ".join(FAILED) if FAILED else "all checks passed")
    return 1 if FAILED else 0


if __name__ == "__main__":
    sys.exit(main())
