"""Check the Otii Arc / Arc Pro driver against the real hardware, over any of the supported connections.

    python tools/hw_otii.py                      # through the Otii application: connect, read for 8 s, report the sample rate
    python tools/hw_otii.py --connection arc      # natively on the Arc's own USB serial port (Otii 2 firmware)
    python tools/hw_otii.py --connection core     # natively through Qoitech's headless otii_core.exe (Otii 3 firmware)
    python tools/hw_otii.py --connection auto     # pick the serial port when one is present, otherwise otii_core.exe
    python tools/hw_otii.py --seconds 20 --samplerate 4000
    python tools/hw_otii.py --output-test        # also switches the output ON at 3.3 V (limit 0.1 A) for ~3 s
    python tools/hw_otii.py --connection core --uart-log --uart-baud 115200    # also capture the target's UART output

Needs: the Arc connected by USB, and - depending on ``--connection`` - either the Otii desktop application running on this
computer, logged in, with an Automation Toolbox licence reserved and its TCP server enabled (``--connection app``, the default,
``pip install otii-tcp-client``); or pyserial and Otii 2 firmware on the Arc (``arc``); or an Otii 3 installation with its
``resources\\otii_core.exe`` (``core``, the default install path is found automatically). The native connections need neither the
desktop application nor a licence. The default check only reads; with ``--output-test`` the output is switched on - run that with
nothing sensitive connected to the Arc's output. A recording is created in the Otii project by every application/core run.

``--uart-log`` additionally asks for the Arc's UART capture (the target's own serial output) and prints what arrives. Its two
native paths are the least verified part of the driver: the Otii 2 received-data framing is not documented, and the Otii 3 log has
only been exercised against the core's simulator, which produces no traffic. Point the target at the Arc's UART and let it print
while this runs; the byte count and the ``repr`` of the first bytes say whether the framing guess is right.
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app.devices.otii import make_otii_transport  # noqa: E402
from app.devices.specs import KIND_OTII, OtiiParams, SimParams, SourceSpec  # noqa: E402

FAILED = []


def check(name: str, ok: bool, detail: str = "") -> None:
    print(f"  {'PASS' if ok else 'FAIL'}  {name}" + (f" - {detail}" if detail else ""), flush=True)
    if not ok:
        FAILED.append(name)


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--connection", choices=("app", "auto", "arc", "core"), default="app",
                    help="how the Arc is driven (default: through the Otii application)")
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=1905)
    ap.add_argument("--device", default="", help="part of the Arc's name when several are connected")
    ap.add_argument("--serial-port", default="", help="the Arc's COM port for the arc/auto connections (empty = find it)")
    ap.add_argument("--core-exe", default="", help="path to otii_core.exe (empty = the OTII_CORE_EXE variable, then the install)")
    ap.add_argument("--project-dir", default="", help="Otii 3 project folder for the core connection (empty = a temporary one)")
    ap.add_argument("--seconds", type=float, default=8.0)
    ap.add_argument("--samplerate", type=int, default=4000)
    ap.add_argument("--output-test", action="store_true", help="switch the output on at 3.3 V / 0.1 A for ~3 s")
    ap.add_argument("--uart-log", action="store_true", help="also capture the target's UART log (native connections)")
    ap.add_argument("--uart-baud", type=int, default=115200, help="baud rate of the target's UART (default 115200)")
    ap.add_argument("--simulate", action="store_true", help="run against the simulated Otii (tests this script)")
    args = ap.parse_args()
    params = OtiiParams(connection=args.connection, host=args.host, port=args.port, device=args.device,
                        serial_port=args.serial_port, core_exe=args.core_exe, project_dir=args.project_dir,
                        samplerate=args.samplerate, max_current_a=0.1, power_on_start=False,
                        uart_log=args.uart_log, uart_baudrate=args.uart_baud)
    spec = SourceSpec.new(KIND_OTII, "hw-otii", simulated=args.simulate, **params.to_dict())
    if args.simulate:
        spec.sim = SimParams(seed=1).to_dict()
    tr = make_otii_transport(spec)
    print(f"Otii, connection {args.connection}" + (" (simulated)" if args.simulate else ""), flush=True)
    try:
        tr.open()
    except Exception as exc:
        check("connect + set up", False, f"{type(exc).__name__}: {exc}" + (f"  hint: {exc.hint}" if getattr(exc, "hint", "") else ""))
        return 1
    check("connect + set up", True, " / ".join(f"{k}={v}" for k, v in tr.info.items()))
    st = tr.state()
    check("settings read", True, f"set {st['voltage']:g} V, limit {st['max_current']:g} A, output {'ON' if st['output'] else 'OFF'}, "
                                 f"range {st['range']}")
    if args.output_test:
        print("  output test: switching the output ON at 3.3 V for ~3 s", flush=True)
        tr.set_main_voltage(3.3)
        tr.set_dut_power(True)
    # Warm up first: the core answers a sample window only after it is requested, so the first reads return little.
    # Poll at the transport's own cadence (native paths deliver small windows ~every 10 ms; the application path is
    # polled slowly) so this measures the feed the application actually sees.
    wait = float(getattr(tr, "idle_wait_s", None) or 0.05)
    read_log = getattr(tr, "read_log", None)
    log_chunks = []
    warm = time.perf_counter()
    while time.perf_counter() - warm < 0.5:
        tr.read_available()
        if read_log is not None:
            log_chunks.extend(read_log())
        time.sleep(wait)
    total, t0 = 0, time.perf_counter()
    try:
        while time.perf_counter() - t0 < args.seconds:
            got = tr.read_available()
            if got is not None:
                total += len(got)
            if read_log is not None:
                log_chunks.extend(read_log())
            if args.output_test and time.perf_counter() - t0 > 3.0 and tr.state()["output"]:
                tr.set_dut_power(False)
            time.sleep(wait)
        elapsed = time.perf_counter() - t0
        got = tr.read_available()                       # the frame for the interval's last window arrives just after it
        if got is not None:
            total += len(got)
    finally:
        if args.output_test:
            tr.set_dut_power(False)
        tr.close()
    rate = total / elapsed
    check("samples arrive", total > 0, f"{total} samples in {elapsed:.1f} s = {rate:.0f} Sa/s (asked for {args.samplerate})")
    check("rate is as asked", abs(rate - args.samplerate) < 0.15 * args.samplerate, f"{rate:.0f} Sa/s")
    check("sample spacing reported", tr.interval_s is not None, f"{1 / tr.interval_s:.0f} Sa/s" if tr.interval_s else "")
    if args.uart_log:
        report_uart_log(read_log is not None, log_chunks, args.uart_baud, args.connection)
    print("FAILED: " + ", ".join(FAILED) if FAILED else "all checks passed")
    return 1 if FAILED else 0


def report_uart_log(supported: bool, chunks, baud: int, connection: str) -> None:
    """Print what the target's UART log produced. Never a PASS/FAIL: no traffic is normal if nothing prints."""
    if not supported:
        print(f"  UART log: the {connection} connection cannot read the target's UART log", flush=True)
        return
    data = b"".join(b for _t, b in chunks)
    stamps = [t for t, _b in chunks if t is not None]
    when = f", first at {stamps[0] / 1e6:.3f} s of the recording" if stamps else ""
    print(f"  UART log: {len(chunks)} chunks, {len(data)} bytes at {baud} baud{when}", flush=True)
    if not data:
        print("      nothing received - is the target printing on the Arc's UART at that baud rate?", flush=True)
        return
    print("      first bytes: " + repr(data[:200]), flush=True)
    for line in data.decode("utf-8", "replace").splitlines()[:20]:
        print("      | " + line, flush=True)


if __name__ == "__main__":
    sys.exit(main())
