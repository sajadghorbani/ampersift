"""``BatterySimRunner``: makes an instrument behave like the battery.

A closed loop in its own thread (so a busy UI cannot make an update late), every ``update_s``:

    measure the load current of the interval -> advance the battery engine -> command the supply voltage

The instrument is only ever asked for what it can do: the voltage is clamped to its range and changes smaller than
``deadband_mv`` are not sent (each command is a USB / serial transaction). What the instrument cannot reproduce is reported, not
hidden: a battery voltage below the instrument's minimum, a load above its current limit, a current sample stream that has gone
quiet, a temperature sensor that stopped answering. The loop is paced by the host and the supply answers within tens of
milliseconds, so the simulation follows the *average* of the load (and its slow voltage response), not microsecond current
pulses; the configured ``lag_s`` keeps the loop from reading samples that have not arrived yet.

Qt-free: the three callbacks (``read_load``, ``read_temp``, ``set_voltage_mv``) are supplied by the caller.
"""
from __future__ import annotations

import math
import threading
import time
from collections import deque
from dataclasses import dataclass
from typing import Callable, Deque, Dict, List, Optional, Tuple

from .engine import BatteryEngine, BatteryState, LoadProfile, RuntimeEstimate

HISTORY_MAX = 20000


@dataclass
class InstrumentLimits:
    """What the instrument can do, as far as battery emulation cares."""
    label: str
    min_v: float
    max_v: float
    max_a: float
    step_mv: float = 1.0
    note: str = ""

    def clamp(self, v: float) -> Tuple[float, bool, bool]:
        """(voltage within range, was below range, was above range)"""
        if v < self.min_v:
            return self.min_v, True, False
        if v > self.max_v:
            return self.max_v, False, True
        return v, False, False


@dataclass
class LoadSample:
    mean_a: float
    max_a: float
    n: int                       # number of samples behind it (0: the instrument delivered nothing)


class LoadTracker:
    """What the load has been doing over the last ``window_s`` seconds (time-weighted)."""

    def __init__(self, window_s: float = 300.0, peak_window_s: float = 120.0, block_s: float = 30.0) -> None:
        self.window_s = float(window_s)
        self.peak_window_s = float(peak_window_s)
        self.block_s = float(block_s)                 # variation is judged between blocks this long, not between short intervals
        self._items: Deque[Tuple[float, float, float, float, float]] = deque()      # (t_end, dt, mean_a, max_a, volts)

    def add(self, t_end: float, dt: float, mean_a: float, max_a: float, volts: float) -> None:
        if dt <= 0:
            return
        self._items.append((t_end, dt, max(0.0, mean_a), max(mean_a, max_a), volts))
        horizon = t_end - max(self.window_s, self.peak_window_s)
        while self._items and self._items[0][0] < horizon:
            self._items.popleft()

    def profile(self, mode: str = "current") -> Optional[LoadProfile]:
        if not self._items:
            return None
        t_last = self._items[-1][0]
        win = [it for it in self._items if it[0] >= t_last - self.window_s]
        total = sum(it[1] for it in win)
        if total <= 0:
            return None
        mean = sum(it[1] * it[2] for it in win) / total
        power = sum(it[1] * it[2] * it[4] for it in win) / total
        peaks = [it[3] for it in self._items if it[0] >= t_last - self.peak_window_s]
        # a duty-cycled load swings wildly between short intervals yet is steady on average: judge the variation between longer blocks
        blocks: List[Tuple[float, float]] = []
        acc_dt = acc_q = 0.0
        for it in win:
            acc_dt += it[1]
            acc_q += it[1] * it[2]
            if acc_dt >= self.block_s:
                blocks.append((acc_dt, acc_q / acc_dt))
                acc_dt = acc_q = 0.0
        if len(blocks) >= 3:
            bt = sum(b[0] for b in blocks)
            bm = sum(b[0] * b[1] for b in blocks) / bt
            cv = math.sqrt(sum(b[0] * (b[1] - bm) ** 2 for b in blocks) / bt) / bm if bm > 0 else 0.0
        else:
            cv = 0.0
        return LoadProfile(mean_a=mean, peak_a=max(peaks) if peaks else mean, mean_w=power, mode=mode, cv=cv, span_s=total)

    @property
    def span_s(self) -> float:
        return sum(it[1] for it in self._items)


class BatterySimRunner:
    IDLE, RUNNING, PAUSED, DEPLETED, ERROR = "idle", "running", "paused", "depleted", "error"

    def __init__(self, engine: BatteryEngine, read_load: Callable[[float, float], Optional[LoadSample]],
                 read_temp: Callable[[], Optional[float]], set_voltage_mv: Callable[[int], None], limits: InstrumentLimits, *,
                 on_depleted: Optional[Callable[[], None]] = None, update_s: float = 0.25, lag_s: float = 0.4,
                 deadband_mv: float = 2.0, time_scale: float = 1.0, load_mode: str = "current", est_window_s: float = 300.0,
                 manual_temp_c: float = 23.0, estimate_every_s: float = 2.0, clock: Callable[[], float] = time.monotonic) -> None:
        self.engine = engine
        self._read_load, self._read_temp, self._set_mv = read_load, read_temp, set_voltage_mv
        self.limits = limits
        self._on_depleted = on_depleted
        self.update_s = max(0.02, float(update_s))
        self.lag_s = max(0.0, float(lag_s))
        self.deadband_mv = max(0.0, float(deadband_mv))
        self.time_scale = max(1e-6, float(time_scale))
        self.load_mode = load_mode
        self.manual_temp_c = float(manual_temp_c)
        self._est_every = max(0.2, float(estimate_every_s))
        self._clock = clock
        self.tracker = LoadTracker(est_window_s)
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._stop = False
        self._paused = False
        self._thread: Optional[threading.Thread] = None
        self.state = self.IDLE
        self.error = ""
        self.history: List[Tuple[float, float, float, float, float, float]] = []   # (t_sim_s, V, soc, I_a, T, remaining_s)
        self._t0 = 0.0
        self._pause_t = 0.0
        self._paused_total = 0.0
        self._last_end = 0.0
        self._last_set_mv: Optional[int] = None
        self._last_i = 0.0
        self._last_temp: Optional[float] = None
        self._temp_missing_s = 0.0
        self._nodata_s = 0.0
        self._est: Optional[RuntimeEstimate] = None
        self._est_at = -1e9
        self._hist_at = -1e9
        self._flags: Tuple[str, ...] = ()
        self._i_now = 0.0
        self._v_cmd = engine.state.v_term
        self.steps_applied = 0

    # ------------------------------------------------------------------ control
    def start(self) -> None:
        if self.active:
            return
        self._stop = False
        self._paused = False
        self.error = ""
        self.state = self.RUNNING
        self._t0 = self._clock()
        self._paused_total = 0.0
        self._last_end = 0.0
        self._thread = threading.Thread(target=self._run, name="battery-sim", daemon=True)
        self._thread.start()

    @property
    def active(self) -> bool:
        return self.state in (self.RUNNING, self.PAUSED) and self._thread is not None and self._thread.is_alive()

    def pause(self) -> None:
        if self.state == self.RUNNING:
            self._paused = True
            self._pause_t = self._clock()
            self.state = self.PAUSED

    def resume(self) -> None:
        if self.state == self.PAUSED:
            self._paused_total += self._clock() - self._pause_t
            self._paused = False
            self.state = self.RUNNING
            self._wake.set()

    def stop(self, join: bool = True) -> None:
        self._stop = True
        self._paused = False
        self._wake.set()
        t = self._thread
        if join and t is not None and t is not threading.current_thread():
            t.join(timeout=3.0)
        if self.state in (self.RUNNING, self.PAUSED):
            self.state = self.IDLE

    @property
    def paused_total_s(self) -> float:
        """Real time spent paused so far (elapsed time excludes it; the instrument's clock does not)."""
        return self._paused_total

    def set_manual_temp(self, c: float) -> None:
        self.manual_temp_c = float(c)

    def set_load_mode(self, mode: str) -> None:
        self.load_mode = mode if mode in ("current", "power") else "current"

    def _elapsed(self) -> float:
        end = self._pause_t if self._paused else self._clock()
        return max(0.0, end - self._t0 - self._paused_total)

    # ------------------------------------------------------------------ the loop
    def _run(self) -> None:
        try:
            self._apply_voltage(self.engine.state.v_term, first=True)       # the cell's no-load voltage is on the pins at once
            while not self._stop:
                self._wake.wait(self.update_s)
                self._wake.clear()
                if self._stop:
                    break
                if self._paused:
                    continue
                self._cycle()
                if self.engine.state.depleted:
                    self._depleted()
                    return
        except Exception as exc:                                              # a failed command ends the run visibly
            self.error = f"{type(exc).__name__}: {exc}"
            self.state = self.ERROR
        finally:
            if self.state in (self.RUNNING, self.PAUSED):
                self.state = self.IDLE if self._stop else self.state

    def _cycle(self) -> None:
        t = self._elapsed()
        end = max(self._last_end, t - self.lag_s)
        dt = end - self._last_end
        if dt < 0.05:
            return
        a, self._last_end = self._last_end, end
        s = self._read_load(a, end)
        if s is None or s.n <= 0:
            self._nodata_s += dt
            mean_a, max_a = self._last_i, self._last_i
        else:
            self._nodata_s = 0.0
            mean_a, max_a = s.mean_a, max(s.mean_a, s.max_a)
            self._last_i = mean_a
        temp = self._read_temp()
        if temp is None or not math.isfinite(temp):
            self._temp_missing_s += dt
            temp = self._last_temp if self._last_temp is not None else self.manual_temp_c
        else:
            self._temp_missing_s = 0.0
            self._last_temp = temp
        st = self.engine.step(dt * self.time_scale, mean_a, temp, max_a)
        self._i_now = mean_a
        self.tracker.add(end, dt * self.time_scale, mean_a, max_a, st.v_term)
        flags = list(st.flags)
        if self._nodata_s > 2.0:
            flags.append("no current samples from the instrument")
        if self._temp_missing_s > 10.0:
            flags.append("temperature sensor not answering: using the last value" if self._last_temp is not None
                         else "no temperature reading: using the manual value")
        if mean_a > self.limits.max_a:
            flags.append(f"load above the instrument's {self.limits.max_a:g} A limit")
        cap = self.engine.model.get("max_continuous_ma")
        if cap and mean_a * 1e3 > cap:
            flags.append(f"load above the battery's rated {cap:g} mA continuous current")
        self._apply_voltage(st.v_term, flags=flags)
        now = self._elapsed()
        if now - self._est_at >= self._est_every:
            self._est_at = now
            prof = self.tracker.profile(self.load_mode)
            if prof is not None:
                est = self.engine.estimate(prof, temp)
                with self._lock:
                    self._est = est
        if now - self._hist_at >= 1.0:
            self._hist_at = now
            rem = self._est.seconds if self._est is not None else math.nan
            self.history.append((self.engine.elapsed_s, self._v_cmd, st.soc, mean_a, temp, rem))
            if len(self.history) > HISTORY_MAX:
                del self.history[::2]
        with self._lock:
            self._flags = tuple(dict.fromkeys(flags))

    def _apply_voltage(self, v: float, first: bool = False, flags: Optional[List[str]] = None) -> None:
        v_out, below, above = self.limits.clamp(v)
        if below and flags is not None:
            flags.append(f"battery voltage {v:.2f} V is below the instrument's {self.limits.min_v:g} V minimum")
        if above and flags is not None:
            flags.append(f"battery voltage {v:.2f} V is above the instrument's {self.limits.max_v:g} V maximum")
        mv = int(round(v_out * 1000.0 / self.limits.step_mv) * self.limits.step_mv)
        self._v_cmd = mv / 1000.0
        if first or self._last_set_mv is None or abs(mv - self._last_set_mv) >= self.deadband_mv:
            self._set_mv(mv)
            self._last_set_mv = mv
            self.steps_applied += 1

    def _depleted(self) -> None:
        self.state = self.DEPLETED
        if self._on_depleted is not None:
            try:
                self._on_depleted()
            except Exception as exc:
                self.error = f"end action failed: {exc}"

    # ------------------------------------------------------------------ reading
    def progress(self) -> Dict:
        st: BatteryState = self.engine.state
        with self._lock:
            est, flags = self._est, self._flags
        return {"state": self.state, "elapsed_s": self.engine.elapsed_s, "real_s": self._elapsed(), "soc": st.soc,
                "remaining_mah": st.remaining_mah, "used_mah": st.used_mah, "v": self._v_cmd, "v_battery": st.v_term,
                "i_a": self._i_now, "temp_c": st.temp_c, "estimate": est, "mean_a": (est.mean_ma / 1e3 if est is not None else self._i_now), "flags": flags, "error": self.error,
                "span_s": self.tracker.span_s}
