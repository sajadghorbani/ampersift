"""Reverse-engineering workbench for the Elan USBscope50 Virtual COM Port (10C4:F001).

    python tools/hw_usbscope50.py --discover                     # find USBscope50 COM ports by VID/PID or product string
    python tools/hw_usbscope50.py --probe COM7                   # open at every candidate baud and listen; hexdump anything the scope sends
    python tools/hw_usbscope50.py --probe COM7 --baud 115200     # listen at one baud only
    python tools/hw_usbscope50.py --send COM7 --hex "55 AA 01"   # send raw bytes at a baud and hexdump the reply
    python tools/hw_usbscope50.py ... --dtr --rts                # assert modem lines when opening (some MCUs gate on DTR)
    python tools/hw_usbscope50.py ... --rts-cts                  # in case the capture shows hardware flow control
    python tools/hw_usbscope50.py --selftest [COM12]             # the driver on the real scope, with the scope's own 1 kHz source (no probe needed)
    python tools/hw_usbscope50.py ... --ascii "RANGE 3\\n"        # alternative: send as ASCII text

pyserial only, no application code, no files written - everything lands on stdout so it can scroll by
next to a live USBPcap capture. Nothing is sent to the scope unless --send/--ascii says so, so
--discover and --probe are safe to run freely. The serial protocol of this device is NOT known yet
(docs/protocols/usbscope50.md is the plan); use this while capturing the official software's traffic
(USBPcap also reveals the baud the DLL opens, via the SET_LINE_CODING control request) and afterwards
to test one hypothesised command at a time.

Note: the official software cannot be logged through this script - a COM port is exclusive. Capture the
DLL's traffic with USBPcap (or a logic analyser on the CP210x TX/RX) instead, then replay candidate
bytes here.

Needs: the vendor "USBscope50" VCP driver for the custom VID/PID 10C4:F001 (ordinary CP210x drivers do
not bind to it), and no other program holding the port.
"""
from __future__ import annotations

import argparse
import sys
import time

try:
    import serial
    import serial.tools.list_ports
except ImportError:  # pragma: no cover
    print("pyserial is required (it is in requirements.txt): pip install pyserial", file=sys.stderr)
    sys.exit(2)

VID, PID = 0x10C4, 0xF001
PRODUCT_HINT = "usbscope50"
# Small CP210x MCUs of this era talk 9600..115200; the driver is only worth locking to whatever the
# official DLL's SET_LINE_CODING shows. The tail covers CP2102N (up to 3 Mbaud) just in case.
CANDIDATE_BAUDS = (9600, 19200, 38400, 57600, 115200, 230400, 256000, 460800, 500000, 921600, 1000000, 2000000, 3000000)


def match(port) -> bool:
    """Whether an enumerated serial port looks like a USBscope50: exact VID/PID or the product string."""
    keys = " ".join(str(getattr(port, k, "") or "") for k in ("description", "product", "hwid", "name")).lower()
    if getattr(port, "vid", None) == VID and getattr(port, "pid", None) == PID:
        return True
    return PRODUCT_HINT in keys


def discover() -> int:
    ports = serial.tools.list_ports.comports()
    hits = [p for p in ports if match(p)]
    if not hits:
        print("No USBscope50 found on the COM ports in use by Windows.")
        print("If Device Manager lists an unknown device with USBIDs 10C4:F001,")
        print("the vendor VCP INF is missing - pyserial can only see ports with a loaded driver.")
        return 1
    print(f"{len(hits)} USBscope50 port(s):")
    for p in hits:
        print(f"  {p.device}  {p.description!r}")
        print(f"    VID:PID {VID:04X}:{PID:04X}  serial={p.serial_number or '-'}  hwid={p.hwid}")
    print("\nNext: python tools/hw_usbscope50.py --probe {} (before sending anything).".format(hits[0].device))
    return 0


def open_port(args, baud: int):
    """Open the VCP the way the probes want it (line settings guessed, flow control only on request)."""
    s = serial.Serial(port=args.port, baudrate=baud, bytesize=8, parity="N", stopbits=1,
                      timeout=args.timeout, write_timeout=args.timeout,
                      xonxoff=False, rtscts=args.rts_cts)
    s.dtr = bool(args.dtr)
    s.rts = bool(args.rts)
    return s


def hexdump(data: bytes, t0: float, width: int = 16) -> None:
    """stdout-only dump with the since-open timestamp per row (no file I/O here on purpose)."""
    for off in range(0, len(data), width):
        row = data[off:off + width]
        ts = time.time() - t0
        hexs = " ".join(f"{b:02X}" for b in row)
        text = "".join(chr(b) if 0x20 <= b <= 0x7E else "." for b in row)
        print(f"  +{ts:8.3f}s  {off:04X}  {hexs:<{3 * width - 1}}  {text}")


def probe_once(args, baud: int) -> int:
    """Open silently at one baud, listen --window seconds, hexdump whatever arrives. Returns bytes seen."""
    try:
        with open_port(args, baud) as s:
            s.reset_input_buffer()
            s.reset_output_buffer()
            t0 = time.time()
            total = 0
            while time.time() - t0 < args.window:
                chunk = s.read(4096)
                if chunk:
                    hexdump(chunk, t0)
                    total += len(chunk)
            return total
    except serial.SerialException as e:
        print(f"  {baud}: cannot open - {e}")
        return -1


def probe(args) -> int:
    bauds = (args.baud,) if args.baud else CANDIDATE_BAUDS
    print(f"Probing {args.port}: {'DTR' if args.dtr else 'no-DTR'}/{'RTS' if args.rts else 'no-RTS'}, "
          f"{args.window}s listen per baud, nothing transmitted." + ("" if args.rts_cts else " (no flow control)"))
    summary = []
    for baud in bauds:
        n = probe_once(args, baud)
        if n >= 0:
            summary.append((baud, n))
            if n:
                print(f"  {baud}: {n} bytes received")
        else:
            summary.append((baud, None))
    best = [(b, n) for b, n in summary if n]
    if best:
        print("\nBauds that produced anything: " + ", ".join(f"{b} ({n} B)" for b, n in best)
              + "\nRetry those bauds with --send/--ascii to correlate bytes with commands.")
    else:
        print("\nNothing received at any baud. Options: repeat with --dtr --rts; increase --window;")
        print("or the device only speaks after a first command - go capture the official software (USBPcap)")
        print("and replay its bytes with --send.")
    return 0 if best else 1


def parse_hex(text: str) -> bytes:
    """--hex accepts '55 AA 01' or '55AA01'; anything else is a usage error, not garbage on the wire."""
    clean = (text or "").replace(" ", "").replace(",", "").replace("\\x", "").strip()
    if clean.lower().startswith("0x"):
        clean = clean[2:]
    if not clean or len(clean) % 2:
        raise ValueError("expect pairs of hex digits per byte: --hex \"55 AA 01\"")
    return bytes.fromhex(clean)


def send(args) -> int:
    payload = parse_hex(args.hex) if args.hex is not None else args.ascii.encode("ascii", "strict")
    if not payload:
        print("Nothing to send.", file=sys.stderr)
        return 2
    try:
        with open_port(args, args.baud or 115200) as s:
            s.reset_input_buffer()
            t0 = time.time()
            if args.prelisten:
                print(f"(listening {args.prelisten}s before sending...)")
                pre = s.read(max(1, int(args.prelisten / max(args.timeout, 0.01))) * 4096)
                if pre:
                    hexdump(pre, t0)
            s.write(payload)
            print(f"sent {len(payload)} byte(s) at {s.baudrate}: {' '.join(f'{b:02X}' for b in payload)}")
            total = 0
            while True:
                chunk = s.read(4096)
                if not chunk:
                    break
                hexdump(chunk, t0)
                total += len(chunk)
                if args.max_reply and total >= args.max_reply:
                    print(f"(stopped at --max-reply {args.max_reply} bytes)")
                    break
            if not total:
                print("(no reply within the timeout - try --dtr, a different baud, or a longer --timeout)")
            return 0
    except serial.SerialException as e:
        msg = str(e)
        if "PermissionError" in msg or "Access is denied" in msg or "in use" in msg.lower():
            print(f"Cannot open {args.port}: the port is held by another program (official software? terminal?).")
        else:
            print(f"Cannot open {args.port}: {e}")
        return 2


def selftest(port: str = "") -> int:
    """Open the scope with the application's driver, switch its reference (COMP) output on (reg 0x0A bit 7) and check a few frames:
    the frequency, the amplitude on two ranges and the zero level. Needs nothing connected to the BNC input."""
    import numpy as np
    sys.path.insert(0, str(__import__("pathlib").Path(__file__).resolve().parent.parent))
    from app.core.clock import SessionClock
    from app.devices import usbscope50 as us
    from app.devices.specs import ScopeParams, ScopeSettings

    def settings(range_v: float, timebase: float) -> ScopeSettings:
        return ScopeSettings.from_dict({"model": "usbscope50", "timebase_s": timebase, "trigger": {"source": "CH1", "sweep": "auto"},
                                        "channels": {"CH1": {"probe": 1.0, "range_v": range_v, "offset": 0.5}}}).normalised()

    dev = us.UsbScope50Device(ScopeParams(model="usbscope50", settings={}), SessionClock(), port=port)
    dev.open()
    print("opened:", {k: v for k, v in dev.info.items() if k != "warning"})
    ok = True
    try:
        for rng in (0.6, 6.0):
            dev.apply(settings(rng, 6e-3))                          # 500 kSa/s, 6 ms: six periods of the 1 kHz source
            dev._alive().write_reg(us.REG_LED, 0xA0)                # reference output on (LED mode 1 kept)
            frame = dev.acquire(3.0)
            if frame is None:
                print(f"range {rng} V: no frame within 3 s")
                ok = False
                continue
            y = frame.channels["CH1"]
            mid = (float(y.min()) + float(y.max())) / 2
            up = np.nonzero((y[:-1] < mid) & (y[1:] >= mid))[0]
            freq = frame.sample_rate / float(np.mean(np.diff(up))) if len(up) > 2 else float("nan")
            good = abs(freq - 1000.0) < 5.0
            ok &= good
            print(f"range {rng:4.1f} V: {'OK  ' if good else 'FAIL'} f = {freq:8.2f} Hz, low {float(y.min()):+.4f} V, high {float(y.max()):+.4f} V "
                  f"(the source is about 0.19 V)")
        # the hardware trigger: rising edge at about half the source's height, normal sweep; every frame must have the edge at its trigger index
        trig = {"source": "CH1", "mode": "edge", "condition": "rise", "level": 0.09, "position": 0.5, "sweep": "normal"}
        dev.apply(ScopeSettings.from_dict({"model": "usbscope50", "timebase_s": 2.4e-3, "trigger": trig,
                                           "channels": {"CH1": {"probe": 1.0, "range_v": 0.6, "offset": 0.5}}}).normalised())
        dev._alive().write_reg(us.REG_LED, 0xA0)
        offsets = []
        for _ in range(8):
            frame = dev.acquire(2.0)
            if frame is None or not frame.triggered:
                offsets.append(None)
                continue
            y = frame.channels["CH1"]
            edges = np.nonzero(np.diff((y >= 0.09).astype(int)) == 1)[0] + 1       # the first sample past the level
            offsets.append(int(edges[np.argmin(np.abs(edges - frame.trigger_index))] - frame.trigger_index) if len(edges) else None)
        good = all(o is not None and abs(o) <= 2 for o in offsets)
        ok &= good
        print(f"trigger: {'OK  ' if good else 'FAIL'} edge minus trigger index in 8 frames: {offsets} (0 = locked)")
    finally:
        try:
            dev._alive().write_reg(us.REG_LED, 0x20)                # source off again
        except Exception:
            pass
        dev.close()
    print("selftest:", "PASS" if ok else "FAIL")
    return 0 if ok else 1


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="USBscope50 (10C4:F001) VCP reverse-engineering workbench.")
    ap.add_argument("--discover", action="store_true", help="list matching COM ports by VID/PID or product string")
    ap.add_argument("--probe", metavar="PORT", help="open and listen (nothing sent) at candidate bauds")
    ap.add_argument("--send", metavar="PORT", help="send --hex/--ascii bytes and dump the reply")
    ap.add_argument("--selftest", nargs="?", const="", metavar="PORT", help="run the application's driver on the scope and check its own 1 kHz source")
    ap.add_argument("--port", help=argparse.SUPPRESS)
    ap.add_argument("--baud", type=int, help="baud rate (default: try the candidate list / 115200 for --send)")
    ap.add_argument("--ascii", help="send text instead of --hex (e.g. \"?\\n\")")
    ap.add_argument("--hex", help="raw bytes to send, e.g. \"55 AA 01\"")
    add = ap.add_argument
    add("--timeout", type=float, default=0.05, help="serial read timeout [s] (default 0.05)")
    add("--window", type=float, default=1.0, help="listen window per baud for --probe [s] (default 1.0)")
    add("--prelisten", type=float, default=0.5, help="listen before sending, for --send [s] (default 0.5)")
    add("--max-reply", type=int, default=0, help="stop after this many reply bytes (0: until the timeout)")
    add("--dtr", action="store_true", help="assert DTR when opening")
    add("--rts", action="store_true", help="assert RTS when opening")
    add("--rts-cts", action="store_true", help="hardware flow control (only if the capture shows CTS use)")
    args = ap.parse_args(argv)
    if args.send:
        args.port = args.send
        return send(args)
    if args.probe:
        args.port = args.probe
        return probe(args)
    if args.discover:
        return discover()
    if args.selftest is not None:
        return selftest(args.selftest)
    ap.print_usage()
    print("\nPick one: --discover, --probe PORT, --send PORT --hex \"..\"  or  --selftest [PORT] (see the module docstring).")
    return 2


if __name__ == "__main__":
    sys.exit(main())
