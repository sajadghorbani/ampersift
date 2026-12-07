"""Acquisition workers: one supervised thread per source.

Failure isolation
    Each worker owns its transport, queues and state.  An exception, disconnect or
    stall in one worker is caught inside that worker, recorded with a timestamp and
    source id, and handled by *its* reconnect loop; no other worker is touched.

Power workers use two threads
    reader    - drains the serial port as fast as possible (cheap, never decodes);
                aligns reads to whole 4-byte frames; hands chunks to ...
    processor - decodes (numpy), applies the clock model, writes the PowerStream.

    The hand-off queue is bounded.  If the processor falls behind, the reader waits
    briefly (backpressure) and then *drops the chunk with an exact sample count*,
    which is turned into NaN samples so the time grid stays correct and the loss is
    counted - memory never grows without bound.

Valid data is never discarded on failure: on close the processor drains its queue
into the stream before the thread exits.
"""
from __future__ import annotations

import collections
import queue
import random
import threading
import time
from typing import Optional

import numpy as np

from ..core.clock import SessionClock
from ..core.errors import (DeviceProtocolError, AcquisitionError, DeviceDisconnected, ErrorLog, ErrorRecord, SourceHealth,
                           SourceState)
from ..storage.log_store import FLAG_NOTICE
from ..storage.power_stream import PowerStream
from ..storage.scope_store import ScopeStore
from ..storage.series_stream import SeriesStream
from .clock_sync import ClockMapper
from .log_hub import LogHub
from .instruments import make_instrument
from .otii import make_otii_transport
from .scope import ScopeFrame, apply_invert, make_scope
from .specs import SCOPE_SAMPLES, ScopeSettings, SourceSpec
from .transports import make_power_transport, make_uart_transport
from .uart_lines import LineAssembler

QUEUE_CHUNKS = 400                 # ~ several seconds of 100 kSa/s data
PUT_TIMEOUT_S = 0.05
STALL_RECONNECT_FACTOR = 3.0
IDLE_SLEEP_S = 0.002


class SourceWorker(threading.Thread):
    def __init__(self, spec: SourceSpec, clock: SessionClock, errors: ErrorLog, health: SourceHealth) -> None:
        super().__init__(name=f"worker-{spec.id}", daemon=True)
        self.spec = spec
        self.clock = clock
        self.errors = errors
        self.health = health
        self._stop_evt = threading.Event()
        self._reconnect = threading.Event()
        self.heartbeat_ns = clock.now()
        self._connected_once = False
        self._stalled = False
        self.transport = None
        self._cmds: "queue.Queue" = queue.Queue()

    # ------------------------------------------------------------ device commands (supply voltage, DUT power, ...)
    def command(self, name: str, *args, timeout: float = 6.0):
        """Run ``transport.<name>(*args)`` on the worker thread (the only thread allowed to talk to the device) and wait."""
        done, box = threading.Event(), {}
        self._cmds.put((name, args, done, box))
        if not done.wait(timeout):
            raise DeviceDisconnected(f"{self.spec.name}: the device did not answer in {timeout:.0f} s")
        if "error" in box:
            raise box["error"]
        return box.get("result")

    def _drain_commands(self, error: Optional[Exception] = None) -> None:
        while True:
            try:
                name, args, done, box = self._cmds.get_nowait()
            except queue.Empty:
                return
            try:
                if error is not None:
                    raise error
                fn = getattr(self.transport, name, None)
                if fn is None:
                    raise DeviceProtocolError(f"this device cannot {name}")
                box["result"] = fn(*args)
            except Exception as exc:
                box["error"] = exc
            done.set()

    # ----------------------------------------------------------------- control
    def request_stop(self) -> None:
        self._stop_evt.set()
        self.health.set_state(SourceState.STOPPING, self.clock.now())

    def request_reconnect(self) -> None:
        self._reconnect.set()

    @property
    def stopping(self) -> bool:
        return self._stop_evt.is_set()

    # ------------------------------------------------------------------- hooks
    def _open(self) -> None: ...
    def _pump(self) -> None: ...
    def _close(self) -> None: ...
    def _stall_timeout(self) -> float:
        return 0.0

    # ------------------------------------------------------------------ logging
    def log(self, level: str, code: str, message: str, hint: str = "") -> None:
        self.errors.record(ErrorRecord(self.clock.now(), self.spec.id, level, code, message, hint))
        if level == "error":
            self.health.on_error(message)

    def _set_state(self, state: SourceState) -> None:
        self.health.set_state(state, self.clock.now())

    # --------------------------------------------------------------- main loop
    def run(self) -> None:
        backoff = 0.5
        spec = self.spec
        while not self._stop_evt.is_set():
            self._set_state(SourceState.CONNECTING)
            self.heartbeat_ns = self.clock.now()
            try:
                self._open()
                if self._connected_once:
                    self.health.on_reconnect()
                self._connected_once = True
                self._stalled = False
                self.heartbeat_ns = self.clock.now()
                self.health.last_data_ns = None          # the stall clock restarts with every connection
                self._set_state(SourceState.RUNNING)
                self.log("info", "connected", f"{spec.name}: connected")
                backoff = 0.5
                while not self._stop_evt.is_set() and not self._reconnect.is_set():
                    self.heartbeat_ns = self.clock.now()
                    self._pump()
                    self._check_stall()
            except AcquisitionError as exc:
                self.log("error", exc.code, f"{spec.name}: {exc}", exc.hint)
            except Exception as exc:    # a worker must never take the app down
                self.log("error", "unexpected", f"{spec.name}: unexpected error: {exc!r}",
                         "This is a bug; the source will be restarted.")
            finally:
                try:
                    self._close()
                except Exception as exc:
                    self.log("warning", "close_failed", f"{spec.name}: error while closing: {exc!r}")
            if self._stop_evt.is_set():
                break
            if self._reconnect.is_set():
                self._reconnect.clear()
                self._set_state(SourceState.RECONNECTING)
                continue
            if not spec.auto_reconnect:
                self._set_state(SourceState.ERROR)
                return
            self._set_state(SourceState.RECONNECTING)
            wait = backoff * random.uniform(0.9, 1.1)
            self.log("info", "retry", f"{spec.name}: retrying in {wait:.1f} s")
            end = time.monotonic() + wait
            while not self._stop_evt.is_set() and time.monotonic() < end:
                self.heartbeat_ns = self.clock.now()     # waiting is not "unresponsive"
                self._stop_evt.wait(min(0.5, max(0.0, end - time.monotonic())))
            if self._stop_evt.is_set():
                break
            backoff = min(backoff * 1.7, 5.0)
        self._set_state(SourceState.IDLE)

    def _check_stall(self) -> None:
        timeout = self._stall_timeout()
        if timeout <= 0:
            return
        now = self.clock.now()
        last = self.health.last_data_ns
        if last is None:
            last = self.health.state_since_ns or now
        quiet = (now - last) / 1e9
        if quiet > timeout and not self._stalled:
            self._stalled = True
            self._set_state(SourceState.STALLED)
            self.log("warning", "stall", f"{self.spec.name}: no data for {quiet:.1f} s",
                     "Check the cable and the target; the source will reconnect if the stall persists.")
        elif self._stalled and quiet <= timeout:
            self._stalled = False
            self._set_state(SourceState.RUNNING)
            self.log("info", "recovered", f"{self.spec.name}: data flow recovered")
        if self._stalled and quiet > timeout * STALL_RECONNECT_FACTOR and self.spec.auto_reconnect:
            raise DeviceDisconnected(f"no data for {quiet:.0f} s", hint="Reconnecting.")


class _Conn:
    """State of ONE connection of a power worker. A processor thread only ever touches its own _Conn, so a
    processor that outlives a reconnect (stuck decoder, undelivered sentinel) cannot corrupt the next one."""

    def __init__(self, decoder, mapper) -> None:
        self.q: "queue.Queue" = queue.Queue(maxsize=QUEUE_CHUNKS)
        self.decoder = decoder
        self.mapper = mapper
        self.run_idx = 0
        self.abandoned = False


class PowerWorker(SourceWorker):
    def __init__(self, spec: SourceSpec, clock: SessionClock, errors: ErrorLog, health: SourceHealth,
                 stream: PowerStream) -> None:
        super().__init__(spec, clock, errors, health)
        self.stream = stream
        self.conn: Optional[_Conn] = None
        self._proc: Optional[threading.Thread] = None
        self._carry = b""
        self._pending_gap = 0
        self._decode_err_ns = 0

    def _stall_timeout(self) -> float:
        return float(self.spec.ppk2().stall_timeout_s)

    @property
    def _q(self):                        # (used by tests / UI for queue fill)
        return self.conn.q if self.conn else queue.Queue()

    # -------------------------------------------------------------------- open
    def _open(self) -> None:
        self.transport = make_power_transport(self.spec, self.clock)
        self.transport.open()
        self.conn = _Conn(self.transport.make_decoder(), ClockMapper(self.stream.rate_hz))
        self._carry = b""
        self._pending_gap = 0
        self.stream.begin_run(self.clock.now(), "connect" if not self._connected_once else "reconnect")
        info = getattr(self.transport, "info", {}) or {}
        for k, v in info.items():
            self.health.set_note(k, str(v))
        self._proc = threading.Thread(target=self._process_loop, args=(self.conn,), name=f"proc-{self.spec.id}", daemon=True)
        self._proc.start()

    def _close(self) -> None:
        self._drain_commands(DeviceDisconnected("the device was disconnected"))
        proc, self._proc = self._proc, None
        conn = self.conn
        if proc is not None and conn is not None:
            # let the processor finish what was already read (preserve valid data)
            try:
                conn.q.put(None, timeout=2.0)
            except queue.Full:
                pass
            proc.join(timeout=10.0)
            if proc.is_alive():
                conn.abandoned = True          # it exits at its next iteration and touches nothing of the next connection
        tr, self.transport = self.transport, None
        if tr is not None:
            tr.close()

    # ------------------------------------------------------------------ reader
    def _pump(self) -> None:
        self._drain_commands()
        raw = self.transport.read_available()
        read_at = getattr(self.transport, "last_read_perf_ns", None)    # stamped by the reader process, if any
        arrival = self.clock.from_perf(read_at) if (raw and read_at) else self.clock.now()
        if not raw:
            time.sleep(IDLE_SLEEP_S)
            return
        data = self._carry + raw if self._carry else raw
        usable = len(data) & ~3
        self._carry = bytes(data[usable:])
        if usable == 0:
            return
        chunk = bytes(data[:usable])
        n = usable // 4
        gap = self._pending_gap
        conn = self.conn
        try:
            conn.q.put((arrival, chunk, n, gap), timeout=PUT_TIMEOUT_S)
            self._pending_gap = 0
        except queue.Full:
            # backpressure exhausted: drop this chunk but keep exact accounting
            self._pending_gap += n
            self.health.add_dropped(n, exact=True)
            self.stream_note_queue_drop(n, arrival)
        self.health.queue_fill = conn.q.qsize() / QUEUE_CHUNKS

    def stream_note_queue_drop(self, n: int, arrival: int) -> None:
        now = self.clock.now()
        if now - self._decode_err_ns > 2_000_000_000:
            self._decode_err_ns = now
            self.log("warning", "queue_overflow",
                     f"{self.spec.name}: processing is behind - dropping samples (counted exactly)",
                     "Close busy panels, reduce the number of simultaneous devices, or disable recording.")

    # --------------------------------------------------------------- processor
    def _process_loop(self, conn: _Conn) -> None:
        q = conn.q
        while True:
            try:
                item = q.get(timeout=0.2)
            except queue.Empty:
                if conn.abandoned:
                    return
                continue
            if item is None or conn.abandoned:
                return
            try:
                self._process_chunk(conn, *item)
            except Exception as exc:
                now = self.clock.now()
                if now - self._decode_err_ns > 2_000_000_000:
                    self._decode_err_ns = now
                    self.log("warning", "decode", f"{self.spec.name}: dropped an undecodable chunk: {exc!r}")

    def _process_chunk(self, conn: _Conn, arrival_ns: int, chunk: bytes, n: int, gap_before: int) -> None:
        stream, mapper, decoder = self.stream, conn.mapper, conn.decoder
        if gap_before:
            t = mapper.offset + conn.run_idx * mapper.dt if mapper.offset is not None else arrival_ns
            stream.append_gap(gap_before, int(t), exact=True, reason="queue overflow")
            conn.run_idx += gap_before
            # these samples are already accounted for: the sample-counter jump must not count them a second time
            resync = getattr(decoder, "resync_counter", None)
            if resync is not None:
                resync()
        res = decoder.decode(chunk)
        gaps = res.gaps
        missing_total = sum(m for _, m in gaps)
        total = n + missing_total
        t_first, loss = mapper.update(arrival_ns, conn.run_idx, total)
        if loss is not None:
            stream.note_loss(loss.t_window_start_ns, loss.t_window_end_ns, loss.missing_samples, False, "timing")
            self.health.add_dropped(loss.missing_samples, exact=False)
            self.log("warning", "loss_estimated",
                     f"{self.spec.name}: about {loss.missing_samples} samples lost (estimated from timing)",
                     "The exact position is unknown; the interval is marked as time-uncertain. "
                     "Check USB hubs/cables and CPU load.")
            stream.begin_run(arrival_ns, "timing-loss")
        dt = mapper.dt
        pos, eff = 0, 0
        try:
            for gpos, miss in list(gaps) + [(n, 0)]:
                seg = gpos - pos
                if seg > 0:
                    stream.append(res.current_ua[pos:gpos], res.logic[pos:gpos], t_first + int(round(eff * dt)))
                    eff += seg
                    pos = gpos
                if miss:
                    stream.append_gap(miss, t_first + int(round(eff * dt)), exact=True, reason="sample counter gap")
                    self.health.add_dropped(miss, exact=True)
                    eff += miss
        finally:
            conn.run_idx += total                  # index accounting must survive any failure above
        self.health.on_samples(n, len(chunk), arrival_ns)
        self.health.queue_fill = conn.q.qsize() / QUEUE_CHUNKS
        self.health.set_note("counter", getattr(decoder, "counter_status", ""))


class UartWorker(SourceWorker):
    def __init__(self, spec: SourceSpec, clock: SessionClock, errors: ErrorLog, health: SourceHealth,
                 hub: LogHub) -> None:
        super().__init__(spec, clock, errors, health)
        self.hub = hub
        self.transport = None
        self.assembler: Optional[LineAssembler] = None

    def _stall_timeout(self) -> float:
        return float(self.spec.uart().stall_timeout_s)

    def _open(self) -> None:
        p = self.spec.uart()
        self.transport = make_uart_transport(self.spec, self.clock)
        self.transport.open()
        bpc = getattr(self.transport, "bits_per_char", p.bits_per_char)
        self.assembler = LineAssembler(p.eol, p.encoding, p.baudrate, bpc, p.partial_flush_ms,
                                       p.max_line_bytes, p.strip_ansi)
        desc = (f"{p.port} {p.baudrate} {p.bytesize}{p.parity}{p.stopbits:g}" if not self.spec.simulated
                else "simulated UART")
        self.hub.submit(self.clock.now(), self.spec.id, f"[connected: {desc}]", FLAG_NOTICE)

    def _close(self) -> None:
        asm = self.assembler
        if asm is not None:
            for t, text, flags in asm.flush_idle(self.clock.now() + 10 ** 12):
                self.hub.submit(t, self.spec.id, text, flags)
        tr, self.transport = self.transport, None
        if tr is not None:
            tr.close()
            self.hub.submit(self.clock.now(), self.spec.id, "[disconnected]", FLAG_NOTICE)

    def _pump(self) -> None:
        data = self.transport.read(0.02)
        now = self.clock.now()
        lines = []
        if data:
            self.health.touch(now)
            lines = self.assembler.feed(data, now)
        else:
            lines = self.assembler.flush_idle(now)
        if lines:
            nbytes = len(data)
            for t, text, flags in lines:
                if not self.hub.submit(t, self.spec.id, text, flags):
                    self.health.add_dropped(1, exact=True)
            self.health.on_lines(len(lines), nbytes, now)
        elif not data:
            time.sleep(0.001)


class ScalarWorker(SourceWorker):
    """Polls a bench instrument (multimeter, power supply, attenuator, climate chamber) and appends its readings to a SeriesStream.

    Opening only identifies the instrument and reads its state - it never switches an output. Commands from the user
    (``set_voltage``, ``set_output`` ...) run between two readings on this thread."""

    MAX_CONSECUTIVE_FAILURES = 3

    def __init__(self, spec: SourceSpec, clock: SessionClock, errors: ErrorLog, health: SourceHealth, series: SeriesStream) -> None:
        super().__init__(spec, clock, errors, health)
        self.series = series
        self._fails = 0
        self._warned_ns = 0
        self.state: dict = {}                    # the instrument's last known settings (read by the UI)

    def _params(self):
        return {"meter": self.spec.meter, "psu": self.spec.psu, "attenuator": self.spec.att, "chamber": self.spec.chamber,
                "funcgen": self.spec.awg}[self.spec.kind]()

    def _stall_timeout(self) -> float:
        return float(self._params().stall_timeout_s)

    def _open(self) -> None:
        self.transport = make_instrument(self.spec)
        self.transport.open()
        self._fails = 0
        for k, v in (getattr(self.transport, "info", {}) or {}).items():
            self.health.set_note(k, str(v))
        self._sync_channels(self.clock.now())
        self._publish_state()

    def _close(self) -> None:
        self._drain_commands(DeviceDisconnected("the instrument was disconnected"))
        tr, self.transport = self.transport, None
        if tr is not None:
            tr.close()

    def _sync_channels(self, t_ns: int) -> None:
        """Adopt the instrument's current channels (a multimeter changing function); ``t_ns`` is the reading they apply to."""
        chans = self.transport.channels()
        if [c.to_dict() for c in chans] != [c.to_dict() for c in self.series.channels]:
            self.series.set_channels(chans, t_ns)

    def _publish_state(self) -> None:
        state = getattr(self.transport, "state", None)
        self.state = dict(state()) if state is not None else {}
        if self.spec.kind == "meter":
            self.state.update(function=self.transport.function, speed=self.transport.params.speed)
        elif self.spec.kind == "chamber":
            self.health.set_note("warning", str(self.state.get("error_text", "")))

    def _pump(self) -> None:
        self._drain_commands()
        self._publish_state()
        t_send = self.clock.now()
        try:
            values = self.transport.read()
        except DeviceProtocolError as exc:
            self._fails += 1
            if self._fails >= self.MAX_CONSECUTIVE_FAILURES:
                raise DeviceDisconnected(f"{exc} ({self._fails} failed readings in a row)", hint=getattr(exc, "hint", ""))
            now = self.clock.now()
            if now - self._warned_ns > 2_000_000_000:
                self._warned_ns = now
                self.log("warning", "no_reading", f"{self.spec.name}: {exc}", getattr(exc, "hint", ""))
            time.sleep(0.2)
            return
        self._fails = 0
        t_recv = self.clock.now()
        t_mid = (t_send + t_recv) // 2
        self._sync_channels(t_mid)
        self.series.append(t_mid, values)
        self.health.on_samples(1, 8 * len(values), t_recv)
        self._publish_state()
        poll = float(getattr(self._params(), "poll_s", 0.0))
        if poll > 0:
            end = time.monotonic() + max(0.0, poll - (self.clock.now() - t_send) / 1e9)
            while self._cmds.empty() and time.monotonic() < end:         # a queued command ends the wait
                if self._stop_evt.wait(min(0.05, max(0.0, end - time.monotonic()))):
                    break


class OtiiWorker(SourceWorker):
    """An Otii Arc: polls the Otii application for the samples recorded since the last poll and appends them to the PowerStream.

    Samples come in bursts (one per poll), so the clock model has no loss detection here: every sample has an index of its own
    and Otii reports none missing. Commands run between two polls on this thread.

    When the source captures the Arc's UART log (``OtiiParams.uart_log``) the same thread also drains the received bytes from
    the transport and publishes them as timestamped lines to the shared :class:`LogHub`, so the target's serial output appears
    in the UART Logs panel next to the current trace."""

    POLL_S = 0.2

    def __init__(self, spec: SourceSpec, clock: SessionClock, errors: ErrorLog, health: SourceHealth, stream: PowerStream,
                 hub: Optional[LogHub] = None) -> None:
        super().__init__(spec, clock, errors, health)
        self.stream = stream
        self.hub = hub
        self.mapper: Optional[ClockMapper] = None
        self.run_idx = 0
        self.state: dict = {}
        self._warned_rate = False
        self.assembler: Optional[LineAssembler] = None
        #: session-clock anchor for the core's log timestamps: the recording position (µs) reached by the last sample
        #: frame and the session time (ns) of that position. UART log events carry the same recording-relative µs, so
        #: they can be placed on the session clock exactly instead of at their arrival time.
        self._sync_pos_us: Optional[int] = None
        self._sync_ns: Optional[int] = None

    def _stall_timeout(self) -> float:
        return float(self.spec.otii().stall_timeout_s)

    def _open(self) -> None:
        self.transport = make_otii_transport(self.spec)
        self.transport.open()
        self.mapper = ClockMapper(self.stream.rate_hz, loss_threshold_ns=10 ** 18)
        self.run_idx = 0
        self._warned_rate = False
        self._sync_pos_us = None
        self._sync_ns = None
        p = self.spec.otii()
        self.assembler = None
        if p.uart_log and self.hub is not None and hasattr(self.transport, "read_log"):
            self.assembler = LineAssembler(p.uart_eol, p.uart_encoding, int(p.uart_baudrate), 10.0, 250, 4096,
                                           p.uart_strip_ansi)
        self.stream.begin_run(self.clock.now(), "connect" if not self._connected_once else "reconnect")
        for k, v in (self.transport.info or {}).items():
            self.health.set_note(k, str(v))
        if self.assembler is not None:
            note = str((self.transport.info or {}).get("uart log") or f"{int(p.uart_baudrate)} baud")
            self.hub.submit(self.clock.now(), self.spec.id, f"[UART log: {note}]", FLAG_NOTICE)
        self.state = self.transport.state()

    def _close(self) -> None:
        self._drain_commands(DeviceDisconnected("the Arc was disconnected"))
        asm, self.assembler = self.assembler, None
        if asm is not None and self.hub is not None:
            for t, text, flags in asm.flush_idle(self.clock.now() + 10 ** 12):
                self.hub.submit(t, self.spec.id, text, flags)
        tr, self.transport = self.transport, None
        if tr is not None:
            tr.close()
            if asm is not None and self.hub is not None:
                self.hub.submit(self.clock.now(), self.spec.id, "[UART log closed]", FLAG_NOTICE)

    def _pump(self) -> None:
        self._drain_commands()
        self.state = self.transport.state()
        values = self.transport.read_available()
        if values is not None:
            arrival = self.clock.now()
            n = len(values)
            t_first, _loss = self.mapper.update(arrival, self.run_idx, n)
            self.stream.append(values.astype(np.float32), None, t_first)
            self.run_idx += n
            self._sync_log_clock(t_first, n)
            self.health.on_samples(n, 8 * n, arrival)
            interval = self.transport.interval_s
            if interval and not self._warned_rate and abs(1.0 / interval - self.stream.rate_hz) > 0.02 * self.stream.rate_hz:
                self._warned_rate = True
                self.log("warning", "otii_rate", f"{self.spec.name}: Otii delivers {1.0 / interval:.0f} Sa/s, expected "
                         f"{self.stream.rate_hz:.0f}", "Time stamps of this source are stretched; set the sample rate in its settings.")
        self._pump_log()
        if values is None:
            # Native transports pace the feed themselves (a small ``idle_wait_s``): a 200 ms sleep here would batch the
            # samples into ~5 updates/s and make the chart step. The application/TCP path keeps the old poll period.
            self._stop_evt.wait(float(getattr(self.transport, "idle_wait_s", None) or self.POLL_S))

    # ------------------------------------------------------------------ UART log
    def _sync_log_clock(self, t_first: int, n: int) -> None:
        """Anchor the recording-µs clock the core's log events use to the session clock of the sample train."""
        pos_us = getattr(self.transport, "received_us", None)
        rate = float(self.stream.rate_hz)
        if pos_us is None or rate <= 0:
            return
        self._sync_pos_us = int(pos_us)
        self._sync_ns = int(t_first) + int(round(n * 1e9 / rate))

    def _pump_log(self) -> None:
        asm = self.assembler
        if asm is None or self.hub is None:
            return
        chunks = self.transport.read_log() or []
        if not chunks:
            for t, text, flags in asm.flush_idle(self.clock.now()):
                self.hub.submit(t, self.spec.id, text, flags)
            return
        for time_us, data in chunks:
            exact = time_us is not None
            if exact and self._sync_ns is not None and self._sync_pos_us is not None:
                # A core log event carries its own recording position (µs), the same base as the sample frames, so the line
                # is placed on the session clock exactly - not at its arrival time, and with no wire-time back-dating
                # (``exact_first_ns``): the core already timestamped it.
                arrival = self._sync_ns + (int(time_us) - self._sync_pos_us) * 1000
            else:
                arrival = self.clock.now()
            for t, text, flags in asm.feed(data, arrival, exact_first_ns=exact):
                if not self.hub.submit(t, self.spec.id, text, flags):
                    self.health.add_dropped(1, exact=True)


class ScopeWorker(SourceWorker):
    """An oscilloscope: connects, applies the source's ScopeSettings and acquires frames (or roll chunks) into its ScopeStore
    according to the run state - "run" (continuously, about ``fps`` frames per second), "single" (the next triggered frame,
    then "stop") or "stop". Commands from the user (``set_settings``, ``run``, ``stop``, ``single``, ``force``, ``autoset``,
    ``calibrate``, ``set_multi``, ``read_flash``) run between two acquisitions on this thread. Three failed acquisitions in a
    row end the connection (and reconnect, like the other workers)."""

    MAX_CONSECUTIVE_FAILURES = 3
    ACQ_TIMEOUT_S = 0.25

    def __init__(self, spec: SourceSpec, clock: SessionClock, errors: ErrorLog, health: SourceHealth, store: ScopeStore) -> None:
        super().__init__(spec, clock, errors, health)
        self.store = store
        p = spec.scope()
        self.params = p
        self.settings: ScopeSettings = p.acquisition()
        self.run_state = "run" if p.run_on_connect else self.settings.run_state
        self.settings.run_state = self.run_state
        self.busy = False                         # a long command (autoset, calibration) runs: the watchdog leaves it alone
        self.state: dict = {}                     # published for the UI (SourceManager.scope_state)
        self._settings_dict = self.settings.to_dict()
        self._seq = 0
        self._fails = 0
        self._warned_ns = 0
        self._frame_times: "collections.deque" = collections.deque(maxlen=64)
        self._triggered: Optional[bool] = None
        self._waiting = False
        self._single_samples = 0
        self.sample_rate = self.settings.sample_rate
        self._publish()

    # ------------------------------------------------------------------ lifecycle
    def _stall_timeout(self) -> float:
        free = self.settings.roll_active or self.settings.trigger.sweep == "auto"
        return float(self.params.stall_timeout_s) if self.run_state == "run" and free else 0.0

    def _open(self) -> None:
        self.transport = make_scope(self.spec, self.clock)
        self.transport.open()
        self._fails = 0
        for k, v in (getattr(self.transport, "info", {}) or {}).items():
            self.health.set_note(k, str(v))
        self._apply()
        self._publish()

    def _close(self) -> None:
        self._drain_commands(DeviceDisconnected("the oscilloscope was disconnected"))
        tr, self.transport = self.transport, None
        if tr is not None:
            tr.close()
        self._publish()

    def _apply(self) -> None:
        """Send the settings, with the sweep the run state needs: "single" and sweep "once" wait for a trigger ("normal")."""
        eff = ScopeSettings.from_dict(self.settings.to_dict())
        if self.run_state == "single" or eff.trigger.sweep == "once":
            eff.trigger.sweep = "normal"
        self.transport.apply(eff)
        self.sample_rate = float(getattr(self.transport, "sample_rate", None) or self.settings.sample_rate)
        self._adopt_effective()
        self._settings_dict = self.settings.to_dict()
        self._single_samples = 0
        self._waiting = False
        self.health.touch(self.clock.now())      # a new acquisition: the stall clock starts again

    def _adopt_effective(self) -> None:
        """A scope that rounds settings itself (a Tektronix picks its own scale steps, limits the timebase by the record length and
        decides what its probe is) reports what it really has in ``effective``; the settings shown and saved follow it."""
        eff = getattr(self.transport, "effective", None)
        if not isinstance(eff, ScopeSettings):
            return
        d, e = self.settings.to_dict(), eff.to_dict()
        for k in ("timebase_s", "record_length", "acq_mode", "averages"):
            d[k] = e[k]
        for name, cd in e["channels"].items():
            for k in ("enabled", "coupling", "probe", "range_v", "offset", "bandwidth"):
                d["channels"].setdefault(name, {})[k] = cd[k]
        for k in ("source", "mode", "condition", "compare", "level", "level_low", "position", "width_s", "holdoff_s"):
            d["trigger"][k] = e["trigger"][k]
        new = ScopeSettings.from_dict(d)
        new.run_state = self.run_state
        self.settings = new.normalised()

    def _set_run(self, state: str) -> None:
        self.run_state = state
        self.settings.run_state = state
        self._settings_dict = self.settings.to_dict()
        hook = getattr(self.transport, "set_run_state", None)        # a scope that runs / stops / arms by itself
        if hook is not None:
            try:
                hook(state)
            except DeviceProtocolError:
                pass
        if self._stalled and self._stall_timeout() <= 0:
            self._stalled = False
            self._set_state(SourceState.RUNNING)

    # ------------------------------------------------------------------ commands
    def _drain_commands(self, error: Optional[Exception] = None) -> None:
        while True:
            try:
                name, args, done, box = self._cmds.get_nowait()
            except queue.Empty:
                return
            try:
                if error is not None:
                    raise error
                fn = getattr(self, f"_cmd_{name}", None)
                if fn is None:
                    raise DeviceProtocolError(f"an oscilloscope cannot {name}")
                box["result"] = fn(*args)
            except Exception as exc:
                box["error"] = exc
            self._publish()
            done.set()

    def _change_settings(self, new: ScopeSettings) -> None:
        """Apply ``new``; when the scope refuses it, the previous settings stay in force."""
        new.run_state = self.run_state
        old, self.settings = self.settings, new
        try:
            self._apply()
        except DeviceProtocolError:
            self.settings = old
            try:
                self._apply()
            except DeviceProtocolError:
                pass
            raise

    def _cmd_set_settings(self, changes: dict) -> dict:
        self._change_settings(self.settings.merge(changes))      # merge: ValueError lists what is wrong
        return self.settings.to_dict()

    def _cmd_run(self) -> str:
        self._set_run("run")
        self._apply()                                    # re-arms a scope that stopped after a single / once frame
        return self.run_state

    def _cmd_stop(self) -> str:
        self._set_run("stop")
        return self.run_state

    def _cmd_single(self) -> str:
        self._set_run("single")
        self._apply()
        return self.run_state

    def _cmd_force(self) -> None:
        self.transport.force()

    def _cmd_autoset(self) -> dict:
        self.busy = True
        try:
            new = self.transport.autoset()
        finally:
            self.busy = False
            self.heartbeat_ns = self.clock.now()
        self.settings = ScopeSettings.from_dict(new.to_dict()).normalised()
        self._set_run("run")
        self._apply()
        return self.settings.to_dict()

    def _cmd_calibrate(self) -> bool:
        self.busy = True
        try:
            self.transport.calibrate()
        finally:
            self.busy = False
            self.heartbeat_ns = self.clock.now()
        self._apply()
        return True

    def _cmd_set_multi(self, mode: str) -> str:
        self._change_settings(self.settings.merge({"multi": mode}))
        return self.settings.multi

    def _cmd_measure(self, source: str, kinds) -> dict:
        fn = getattr(self.transport, "measure", None)
        if fn is None:
            raise DeviceProtocolError("this oscilloscope has no measurements of its own")
        return fn(source, list(kinds))

    def _cmd_read_flash(self) -> bytes:
        data = bytes(self.transport.read_flash())
        self._apply()
        return data

    # ------------------------------------------------------------------ state for the UI
    def _fps(self) -> float:
        t = self._frame_times
        if len(t) < 2 or time.monotonic() - t[-1] > 3.0:
            return 0.0
        return (len(t) - 1) / max(1e-9, t[-1] - t[0])

    def _status(self) -> str:
        if self.transport is None or self.run_state == "stop":
            return "stop"
        if self.settings.roll_active:
            return "roll"
        if self._waiting or self._triggered is None:
            return "wait"
        return "trig'd" if self._triggered else "auto"

    def _publish(self) -> None:
        self.state = {"run": self.run_state, "settings": self.settings.to_dict(), "triggered": self._triggered,
                      "status": self._status(), "fps": round(self._fps(), 2), "sample_rate": self.sample_rate,
                      "roll": self.settings.roll_active, "frames": self.store.frames_total, "seq": self._seq,
                      "busy": self.busy, "connected": self.transport is not None}

    # ------------------------------------------------------------------ acquisition
    def _idle(self, seconds: float) -> None:
        """Wait up to ``seconds``; a queued command or a stop request ends the wait."""
        end = time.monotonic() + max(0.0, seconds)
        while self._cmds.empty() and time.monotonic() < end:
            if self._stop_evt.wait(min(0.02, max(0.0, end - time.monotonic()))):
                return

    def _failed(self, exc: Exception) -> None:
        self._fails += 1
        if self._fails >= self.MAX_CONSECUTIVE_FAILURES:
            raise DeviceDisconnected(f"{exc} ({self._fails} failed acquisitions in a row)", hint=getattr(exc, "hint", ""))
        now = self.clock.now()
        if now - self._warned_ns > 2_000_000_000:
            self._warned_ns = now
            self.log("warning", "scope_acquire", f"{self.spec.name}: {exc}", getattr(exc, "hint", ""))
        time.sleep(0.1)

    def _store(self, frame: ScopeFrame) -> None:
        self._seq += 1
        frame.seq = self._seq
        frame.settings = self._settings_dict
        apply_invert(frame, self.settings)
        self.store.append(frame)
        self.health.on_samples(1, frame.nbytes, self.clock.now())
        self._frame_times.append(time.monotonic())

    def _pump(self) -> None:
        self._drain_commands()
        if self.run_state == "stop":
            self._publish()
            self._idle(0.05)
            return
        roll = self.settings.roll_active
        started = time.monotonic()
        try:
            frame = self.transport.roll_read() if roll else self.transport.acquire(self.ACQ_TIMEOUT_S)
        except DeviceProtocolError as exc:
            self._failed(exc)
            return
        self._fails = 0
        if frame is None:
            self._waiting = not roll
            self._publish()
            return
        self._waiting = False
        self._triggered = None if roll else bool(frame.triggered)
        self._store(frame)
        if roll:
            if self.run_state == "single":
                self._single_samples += frame.n
                if self._single_samples >= SCOPE_SAMPLES:
                    self._set_run("stop")
        elif self.run_state == "single" or self.settings.trigger.sweep == "once":
            self._set_run("stop")
        self._publish()
        fps = max(0.1, float(self.params.fps))
        self._idle(1.0 / fps - (time.monotonic() - started))
