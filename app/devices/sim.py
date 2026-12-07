"""Hardware-free simulation: a deterministic firmware scenario and simulated transports.

The simulated PPK2 emits frames in the *real PPK2 wire format* (range bits, 14-bit
ADC, sample counter, logic byte), so the production decoder and reader code paths
are exercised end to end.  The simulated UART emits the text a firmware would print
at the scenario's event times.

Because the scenario is a pure function of ``(params, session time)``, a simulated
PPK2 and a simulated UART configured with the same parameters describe the *same*
firmware: UART lines and current/logic transitions line up on the session timeline,
which is what the synchronisation tests rely on (``scenario.cycle(k)`` is ground truth).
"""
from __future__ import annotations

import heapq
import math
import time
from collections import deque
from dataclasses import dataclass
from typing import Deque, Dict, List, Optional, Tuple

import numpy as np

from ..core.clock import SessionClock
from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .ppk2_decode import Calibration, Ppk2Decoder, encode_frames
from .specs import SimParams

LOGIC_ACTIVE = 0x01      # D0: high while the MCU is active
LOGIC_TX = 0x02          # D1: high during radio TX
LOGIC_SPIKE = 0x08       # D3: pulses with sensor spikes
LOGIC_TICK_HZ = 100.0    # D2: free-running 100 Hz square wave (stress for edge detection)
LOGIC_TICK = 0x04


@dataclass
class Cycle:
    k: int
    start_s: float
    active_s: float
    anomaly: bool
    tx_start_s: float
    tx_len_s: float
    spike_s: Optional[float]
    spike_len_s: float = 0.0004


class SimScenario:
    """Periodic sleep/active firmware with radio bursts, sensor spikes and rare anomalies."""

    def __init__(self, p: SimParams) -> None:
        self.p = p
        self._cache: Dict[int, Cycle] = {}

    def cycle(self, k: int) -> Cycle:
        c = self._cache.get(k)
        if c is None:
            p = self.p
            rng = np.random.default_rng([int(p.seed) & 0xFFFFFFFF, 7919 + k])
            jitter = rng.uniform(-1, 1) * 0.12 * p.period_s
            anomaly = (k % 7 == 6)
            active = p.active_ms / 1000.0 * (3.0 if anomaly else 1.0)
            start = p.phase_s + k * p.period_s + jitter
            spike = start + active * 0.6 if rng.random() < 0.5 else None
            c = Cycle(k, start, active, anomaly, start + 0.002, p.tx_ms / 1000.0, spike)
            if len(self._cache) > 512:
                self._cache.clear()
            self._cache[k] = c
        return c

    def cycles_in(self, t0_s: float, t1_s: float) -> List[Cycle]:
        p = self.p
        k0 = int(math.floor((t0_s - p.phase_s - 0.5) / p.period_s)) - 1
        k1 = int(math.ceil((t1_s - p.phase_s) / p.period_s)) + 1
        out = []
        for k in range(max(0, k0), max(0, k1) + 1):
            c = self.cycle(k)
            if c.start_s <= t1_s and c.start_s + c.active_s + 0.01 >= t0_s:
                out.append(c)
        return out

    def events_between(self, t0_s: float, t1_s: float) -> List[Tuple[float, str]]:
        """Log lines whose event time is in [t0, t1)."""
        ev: List[Tuple[float, str]] = []
        for c in self.cycles_in(t0_s - 0.05, t1_s + 0.05):
            items = [(c.start_s, f"<inf> APP: wake #{c.k}"),
                     (c.tx_start_s, "<dbg> RADIO: TX start"),
                     (c.tx_start_s + c.tx_len_s, "<inf> RADIO: TX done"),
                     (c.start_s + c.active_s, "<inf> APP: sleep")]
            if c.anomaly:
                items.append((c.start_s + 0.010, f"<wrn> RADIO: retry #{c.k}"))
            if c.spike_s is not None:
                items.append((c.spike_s, "<dbg> SENSOR: sample ready"))
            ev.extend(i for i in items if t0_s <= i[0] < t1_s)
        ev.sort()
        return ev

    def render(self, t0_s: float, n: int, rate_hz: float, rng: np.random.Generator,
               ) -> Tuple[np.ndarray, np.ndarray]:
        """Current (uA) and logic byte for samples at ``t0 + i/rate``."""
        p = self.p
        t1_s = t0_s + n / rate_hz
        noise = p.noise_pct / 100.0
        cur = p.sleep_ua * (1.0 + noise * rng.standard_normal(n))
        logic = np.zeros(n, dtype=np.uint8)
        tick = (np.floor((t0_s + np.arange(n) / rate_hz) * LOGIC_TICK_HZ * 2) % 2).astype(np.uint8)
        logic |= tick * LOGIC_TICK

        def span(a_s, b_s):
            a = max(0, int(math.ceil((a_s - t0_s) * rate_hz)))
            b = min(n, int(math.ceil((b_s - t0_s) * rate_hz)))
            return a, b

        for c in self.cycles_in(t0_s, t1_s):
            a, b = span(c.start_s, c.start_s + c.active_s)
            if b > a:
                ph = np.arange(a, b) / rate_hz
                cur[a:b] = p.active_ma * 1000.0 * (1 + 0.12 * np.sin(2 * math.pi * 200 * ph)) \
                    * (1.0 + noise * rng.standard_normal(b - a))
                logic[a:b] |= LOGIC_ACTIVE
            a, b = span(c.tx_start_s, c.tx_start_s + c.tx_len_s)
            if b > a:
                cur[a:b] = p.tx_ma * 1000.0 * (1.0 + noise * rng.standard_normal(b - a))
                logic[a:b] |= LOGIC_TX
            if c.spike_s is not None:
                a, b = span(c.spike_s, c.spike_s + c.spike_len_s)
                if b > a:
                    cur[a:b] = p.spike_ma * 1000.0
                    logic[a:b] |= LOGIC_SPIKE
        return np.clip(cur, 0, None).astype(np.float32), logic


class _FaultPlan:
    """Faults fire once, at ``at_s`` seconds after the *first* open."""

    def __init__(self, faults: List[dict]) -> None:
        self.faults = [dict(f, _fired=False) for f in faults]
        self.t_first_open: Optional[float] = None
        self.down_until = 0.0          # the simulated device stays unplugged until this perf_counter time

    def due(self, kind: str, now_s: float) -> Optional[dict]:
        if self.t_first_open is None:
            return None
        for f in self.faults:
            if f["kind"] == kind and not f["_fired"] and now_s - self.t_first_open >= float(f["at_s"]):
                f["_fired"] = True
                return f
        return None


class SimPpk2Transport:
    """Simulated PPK2: real-time paced, wire-format frames, optional faults."""

    has_logic = True

    def __init__(self, params: SimParams, clock: SessionClock, name: str = "sim", plan: Optional[_FaultPlan] = None) -> None:
        self.p = params
        self.clock = clock
        self.name = name
        self.sample_rate_hz = float(params.rate_hz)
        self.scenario = SimScenario(params)
        # the fault plan belongs to the *device*, not to one connection: it must survive reconnects, otherwise an
        # outage would end instantly and every fault would fire again after each reconnect
        self.faults = plan or _FaultPlan(params.faults)
        self.cal = Calibration.ideal()
        self.rng = np.random.default_rng(int(params.seed) + 17)
        self.info: Dict[str, str] = {"device": "simulated PPK2"}
        self.source_mode = False                      # set by the factory from the device settings
        self.supply_mv = 3300.0
        self.dut_on = True
        self.voltage_history: list = []               # (perf_counter s, mV) - for tests
        self._open = False
        self._t_open_ns = 0
        self._produced = 0
        self._drop_pending = 0
        self._stall_until = 0.0
        self.opens = 0

    def _now_s(self) -> float:
        return time.perf_counter()

    def open(self) -> None:
        now = self._now_s()
        if now < self.faults.down_until:
            raise DeviceOpenError("simulated device is unplugged", hint="Simulated: waiting for the fault to end.")
        if self.faults.t_first_open is None:
            self.faults.t_first_open = now
        self._open = True
        self._t_open_ns = self.clock.now()
        self._produced = 0
        self.opens += 1

    def make_decoder(self) -> Ppk2Decoder:
        return Ppk2Decoder(self.cal, spike_filter=False)

    def configure_supply(self, source_mode: bool, source_mv: float, dut_on: bool) -> None:
        self.source_mode, self.supply_mv, self.dut_on = bool(source_mode), float(source_mv), bool(dut_on)

    def set_source_voltage(self, mv: float) -> None:
        if not self.source_mode:
            raise DeviceProtocolError("the simulated PPK2 is in ampere mode: it does not drive a supply voltage")
        if not self._open:
            raise DeviceDisconnected("not open")
        self.supply_mv = float(mv)
        self.cal.set_vdd(mv)
        self.voltage_history.append((time.perf_counter(), float(mv)))

    def set_dut_power(self, on: bool) -> None:
        if not self.source_mode:
            raise DeviceProtocolError("the simulated PPK2 is in ampere mode: it does not switch the DUT supply")
        self.dut_on = bool(on)

    def read_available(self) -> bytes:
        if not self._open:
            raise DeviceDisconnected("not open")
        now_s = self._now_s()
        f = self.faults.due("disconnect", now_s)
        if f:
            self._open = False
            self.faults.down_until = now_s + float(f.get("duration_s", 2.0))
            raise DeviceDisconnected("simulated USB disconnect", hint="Simulated fault.")
        f = self.faults.due("delay", now_s)
        if f:
            self._stall_until = now_s + float(f.get("duration_s", 1.0))
        f = self.faults.due("drop", now_s)
        if f:
            self._drop_pending += int(f.get("samples", 1000))
        if now_s < self._stall_until:
            time.sleep(0.002)
            return b""
        latency_ns = int(self.rng.uniform(0.2, 2.5) * 1e6)
        avail = int((self.clock.now() - latency_ns - self._t_open_ns) * self.sample_rate_hz / 1e9) - self._produced
        if avail <= 0:
            time.sleep(0.001)
            return b""
        n = min(avail, int(self.sample_rate_hz * 1.0))      # up to 1 s per read after a stall (burst)
        i0 = self._produced
        t0_s = (self._t_open_ns + i0 * 1e9 / self.sample_rate_hz) / 1e9
        cur, lg = self.scenario.render(t0_s, n, self.sample_rate_hz, self.rng)
        if self.source_mode:                           # a resistive-ish DUT: current follows the supply, none when it is off
            cur = cur * np.float32((self.supply_mv / 3300.0) if self.dut_on else 0.0)
        self._produced += n
        skip = 0
        if self._drop_pending:
            skip = min(self._drop_pending, n)
            self._drop_pending -= skip
        if skip >= n:
            return b""
        buf, _ = encode_frames(cur[skip:], lg[skip:] if self.p.logic else None, self.cal,
                               counter_start=(i0 + skip) & 0x3F)
        return buf

    def close(self) -> None:
        self._open = False


class SimUartTransport:
    """Simulated UART printing the scenario's log lines (with transport latency)."""

    bits_per_char = 10.0

    def __init__(self, params: SimParams, clock: SessionClock, name: str = "sim-uart", plan: Optional[_FaultPlan] = None) -> None:
        self.p = params
        self.clock = clock
        self.scenario = SimScenario(params)
        self.faults = plan or _FaultPlan(params.faults)
        self.rng = np.random.default_rng(int(params.seed) + 29)
        self._pending: List[Tuple[float, int, bytes]] = []
        self._cursor_s = 0.0
        self._open = False
        self._seq = 0
        self.truth: Deque[Tuple[float, str]] = deque(maxlen=2_000)    # (true event time s, text), for tests

    def _now_s(self) -> float:
        return time.perf_counter()

    def open(self) -> None:
        now = self._now_s()
        if now < self.faults.down_until:
            raise DeviceOpenError("simulated serial port is unplugged", hint="Simulated: waiting for the fault to end.")
        if self.faults.t_first_open is None:
            self.faults.t_first_open = now
        self._open = True
        self._cursor_s = max(self._cursor_s, self.clock.now() / 1e9)

    def read(self, timeout_s: float = 0.02) -> bytes:
        if not self._open:
            raise DeviceDisconnected("not open")
        deadline = time.perf_counter() + timeout_s
        while True:
            now_s = self._now_s()
            f = self.faults.due("disconnect", now_s)
            if f:
                self._open = False
                self.faults.down_until = now_s + float(f.get("duration_s", 2.0))
                raise DeviceDisconnected("simulated serial disconnect", hint="Simulated fault.")
            sess_s = self.clock.now() / 1e9
            if sess_s > self._cursor_s:
                for t_ev, text in self.scenario.events_between(self._cursor_s, sess_s):
                    release = t_ev + self.p.uart_latency_ms / 1000.0 + float(self.rng.uniform(0, 0.001))
                    self._seq += 1
                    heapq.heappush(self._pending, (release, self._seq, (text + "\r\n").encode()))
                    self.truth.append((t_ev, text))
                self._cursor_s = sess_s
            out = b""
            while self._pending and self._pending[0][0] <= sess_s:
                out += heapq.heappop(self._pending)[2]
            g = self.faults.due("garbage", now_s)
            if g:
                out += b"\xff\xfe garbled \x80\x81\r\n"
            if out:
                return out
            if time.perf_counter() >= deadline:
                return b""
            time.sleep(0.001)

    def close(self) -> None:
        self._open = False
