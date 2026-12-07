"""Run the PPK2 serial reader in its own process.

Why: the PPK2 streams ~400 kB/s and has no flow control - if the host does not read for a few tens of milliseconds the
device's USB buffer overflows and whole packets are lost. In one Python process the reader thread competes for the GIL
with the Qt event loop (PyQt holds the GIL while it paints) and with the decoder, and a busy dashboard can make it miss
those deadlines. A separate process has its own GIL: it does nothing but ``read -> timestamp -> forward``, so draining
the USB buffer does not depend on what the UI is doing. The parent decodes and stores the bytes at its own pace; a slow
parent only fills a pipe / memory buffer, it cannot cost samples.

Protocol (every message is one ``send_bytes`` with a 1-byte tag):

child -> parent   ``O`` + pickle((info, calibration))   opened and measuring
                  ``D`` + int64 perf_counter_ns + raw    bytes read at that instant
                  ``E`` + pickle((class, message, hint)) failure; the child exits afterwards
parent -> child   ``S``                                 stop (also: the parent closing the pipe)
"""
from __future__ import annotations

import collections
import multiprocessing
import pickle
import struct
import threading
import time
from typing import Optional

from ..core.errors import (DeviceDisconnected, DeviceOpenError, DeviceProtocolError)
from .ppk2_decode import Calibration, Ppk2Decoder
from .specs import PPK2_SAMPLE_RATE_HZ, Ppk2Params

TAG_OPENED, TAG_DATA, TAG_ERROR, TAG_STOP = b"O", b"D", b"E", b"S"
TAG_COMMAND, TAG_ACK = b"C", b"A"           # parent -> child: pickle((name, args)); child -> parent: pickle((ok, message))
COMMAND_TIMEOUT_S = 4.0
COMMANDS = ("set_source_voltage", "set_dut_power")
_STAMP = struct.Struct("<q")
IDLE_SLEEP_S = 0.001
MAX_BUFFER_BYTES = 256 << 20            # ~10 minutes of a PPK2 stream; beyond that the parent is considered dead
OPEN_TIMEOUT_S = 25.0
MAX_DRAIN_BYTES = 2 << 20               # one read_available() hands the worker at most this much

_ERRORS = {"DeviceOpenError": DeviceOpenError, "DeviceDisconnected": DeviceDisconnected,
           "DeviceProtocolError": DeviceProtocolError}


def _send_error(conn, exc: BaseException) -> None:
    try:
        name = type(exc).__name__ if type(exc).__name__ in _ERRORS else "DeviceDisconnected"
        hint = getattr(exc, "hint", "")
        conn.send_bytes(TAG_ERROR + pickle.dumps((name, str(exc), hint)))
    except Exception:
        pass


def _child_main(conn, params_dict: dict, sim_dict: Optional[dict] = None) -> None:
    """Entry point of the reader process. ``sim_dict`` (tests only) swaps the serial device for the simulator."""
    if sim_dict is not None:
        from ..core.clock import SessionClock
        from .sim import SimPpk2Transport
        from .specs import SimParams
        sim_dict = dict(sim_dict)
        supply = sim_dict.pop("_supply", None)
        transport = SimPpk2Transport(SimParams.from_dict(sim_dict), SessionClock(), "sim")
        if supply:
            transport.configure_supply(supply.get("source_mode", False), supply.get("mv", 3300), supply.get("dut", True))
    else:
        from .transports import Ppk2Transport
        transport = Ppk2Transport(Ppk2Params.from_dict(params_dict))
    try:
        transport.open()
    except BaseException as exc:                        # reported to the parent, which raises it in its own worker
        _send_error(conn, exc)
        return
    try:
        conn.send_bytes(TAG_OPENED + pickle.dumps((transport.info, transport.cal)))
    except Exception:
        transport.close()
        return

    stop = threading.Event()
    cv = threading.Condition()
    pending = collections.deque()
    buffered = [0]
    failure: list = []

    def reader() -> None:
        while not stop.is_set():
            try:
                data = transport.read_available()
            except BaseException as exc:
                failure.append(exc)
                stop.set()
                with cv:
                    cv.notify_all()
                return
            if not data:
                time.sleep(IDLE_SLEEP_S)
                continue
            stamp = time.perf_counter_ns()
            with cv:
                pending.append((stamp, data))
                buffered[0] += len(data)
                if buffered[0] > MAX_BUFFER_BYTES:
                    failure.append(DeviceDisconnected("the application stopped reading the PPK2 stream",
                                                      hint="Restart the application."))
                    stop.set()
                cv.notify_all()

    t = threading.Thread(target=reader, name="ppk2-reader", daemon=True)
    t.start()
    try:
        while not stop.is_set():
            with cv:
                if not pending:
                    cv.wait(0.05)
                items = list(pending)
                pending.clear()
                buffered[0] = 0
            for stamp, data in items:
                conn.send_bytes(TAG_DATA + _STAMP.pack(stamp) + data)     # may block while the parent is busy: fine
            try:
                while conn.poll(0):
                    msg = conn.recv_bytes()
                    if msg[:1] == TAG_STOP:
                        stop.set()
                        break
                    if msg[:1] == TAG_COMMAND:
                        name, args = pickle.loads(msg[1:])
                        try:
                            if name not in COMMANDS:
                                raise ValueError(f"unknown command {name!r}")
                            getattr(transport, name)(*args)
                            ack = (True, "")
                        except BaseException as exc:                 # reported to the caller, the stream keeps running
                            ack = (False, f"{type(exc).__name__}: {exc}")
                        conn.send_bytes(TAG_ACK + pickle.dumps(ack))
                if stop.is_set():
                    break
            except (EOFError, OSError):
                break
    except (BrokenPipeError, EOFError, OSError):
        pass
    finally:
        stop.set()
        if failure:
            _send_error(conn, failure[0])
        t.join(timeout=2.0)
        transport.close()


class Ppk2ProcessTransport:
    """Same interface as ``Ppk2Transport`` but the serial port lives in a child process."""

    has_logic = True
    sample_rate_hz = PPK2_SAMPLE_RATE_HZ

    def __init__(self, params: Ppk2Params, sim: Optional[dict] = None) -> None:
        self.params = params
        self._sim = sim                                       # tests: SimParams.to_dict() -> the child simulates
        self.info: dict = {}
        self.cal: Optional[Calibration] = None
        self.last_read_perf_ns: Optional[int] = None         # when the child read the last byte handed out
        self._proc = None
        self._conn = None
        self._decoder = None
        self._deferred: Optional[bytes] = None               # a failure that arrived together with data
        self._backlog: list = []                             # (stamp, bytes) read while waiting for a command acknowledgement

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        ctx = multiprocessing.get_context("spawn")
        parent, child = ctx.Pipe(duplex=True)
        proc = ctx.Process(target=_child_main, args=(child, self.params.to_dict(), self._sim), name="ppk2-reader", daemon=True)
        proc.start()
        child.close()
        self._proc, self._conn = proc, parent
        end = time.time() + OPEN_TIMEOUT_S
        while time.time() < end:
            try:
                if parent.poll(0.1):
                    msg = parent.recv_bytes()
                    if msg[:1] == TAG_OPENED:
                        self.info, self.cal = pickle.loads(msg[1:])
                        self._decoder = Ppk2Decoder(self.cal, spike_filter=self.params.spike_filter)
                        return
                    if msg[:1] == TAG_ERROR:
                        self._raise_remote(msg[1:], opening=True)
            except (EOFError, OSError):
                break
            if not proc.is_alive() and not parent.poll(0):
                break
        self.close()
        raise DeviceOpenError("The PPK2 reader process did not start",
                              hint="Check that the port is free (close nRF Connect Power Profiler) and try again.")

    def _raise_remote(self, payload: bytes, opening: bool = False) -> None:
        name, message, hint = pickle.loads(payload)
        self.close()
        raise _ERRORS.get(name, DeviceOpenError if opening else DeviceDisconnected)(message, hint=hint)

    def make_decoder(self):
        if self._decoder is None:
            raise DeviceProtocolError("transport is not open")
        return self._decoder

    def read_available(self) -> bytes:
        conn = self._conn
        if conn is None:
            raise DeviceDisconnected("PPK2 reader is closed")
        if self._deferred is not None:
            payload, self._deferred = self._deferred, None
            self._raise_remote(payload)
        chunks, total = [], 0
        if self._backlog:
            for stamp, data in self._backlog:
                self.last_read_perf_ns = stamp
                chunks.append(data)
                total += len(data)
            self._backlog.clear()
        try:
            ready = conn.poll(0.005)
            while ready and total < MAX_DRAIN_BYTES:
                msg = conn.recv_bytes()
                tag = msg[:1]
                if tag == TAG_DATA:
                    self.last_read_perf_ns = _STAMP.unpack_from(msg, 1)[0]
                    chunks.append(msg[1 + _STAMP.size:])
                    total += len(chunks[-1])
                elif tag == TAG_ERROR:
                    if chunks:                                  # hand out what arrived before the failure first
                        self._deferred = msg[1:]
                        break
                    self._raise_remote(msg[1:])
                ready = conn.poll(0)
        except (EOFError, OSError):
            raise DeviceDisconnected("the PPK2 reader process ended",
                                     hint="The device was unplugged or reset. It will be reconnected automatically "
                                          "if auto-reconnect is on.")
        if not chunks and self._proc is not None and not self._proc.is_alive() and not conn.poll(0):
            raise DeviceDisconnected("the PPK2 reader process ended",
                                     hint="The device was unplugged or reset. It will be reconnected automatically "
                                          "if auto-reconnect is on.")
        return b"".join(chunks)

    # ---- supply control: executed by the child, which owns the serial port
    def _command(self, name: str, *args) -> None:
        conn = self._conn
        if conn is None:
            raise DeviceDisconnected("PPK2 reader is closed")
        try:
            conn.send_bytes(TAG_COMMAND + pickle.dumps((name, args)))
            end = time.time() + COMMAND_TIMEOUT_S
            while time.time() < end:
                if not conn.poll(0.05):
                    continue
                msg = conn.recv_bytes()
                tag = msg[:1]
                if tag == TAG_ACK:
                    ok, text = pickle.loads(msg[1:])
                    if not ok:
                        raise DeviceProtocolError(text)
                    return
                if tag == TAG_DATA:                       # keep the stream intact while we wait
                    self._backlog.append((_STAMP.unpack_from(msg, 1)[0], msg[1 + _STAMP.size:]))
                elif tag == TAG_ERROR:
                    self._deferred = msg[1:]
                    break
        except (EOFError, OSError):
            raise DeviceDisconnected("the PPK2 reader process ended")
        raise DeviceProtocolError(f"the PPK2 did not confirm {name} in {COMMAND_TIMEOUT_S:.0f} s")

    def set_source_voltage(self, mv: float) -> None:
        self._command("set_source_voltage", mv)
        if self.cal is not None:
            self.cal.set_vdd(mv)                         # the (parent-side) decoder follows the supply voltage

    def set_dut_power(self, on: bool) -> None:
        self._command("set_dut_power", bool(on))

    def close(self) -> None:
        conn, proc = self._conn, self._proc
        self._conn = self._proc = None
        if conn is not None:
            try:
                conn.send_bytes(TAG_STOP)
            except Exception:
                pass
        if proc is not None:
            proc.join(timeout=4.0)
            if proc.is_alive():
                proc.terminate()
                proc.join(timeout=2.0)
        if conn is not None:
            try:
                conn.close()
            except Exception:
                pass
