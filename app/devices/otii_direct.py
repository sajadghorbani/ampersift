"""Native Qoitech Otii transports: talk to the hardware, not to the Otii desktop application.

Two backends, chosen by ``OtiiParams.connection`` (or automatically):

``ArcSerialTransport``  (**direct USB**, Otii 2 generation)
    Opens the Arc's USB CDC serial port and speaks the documented text protocol
    through the vendored ``otii_native.arc_serial`` driver.  The ``d:`` stream
    carries four 4000 Hz main-current samples per line, so the transport hands the
    worker a real 4 kSa/s sample train.  Needs only ``pyserial``; the Otii
    application, its TCP server and the Automation Toolbox licence are all
    irrelevant on this path.  It speaks only for the older firmware generation
    (hw 1.0-1.3, fw 1.1.x).

``CoreTransport``       (**Otii 3**, reached through Qoitech's own ``otii_core.exe``)
    Spawns (or attaches to) the headless ``otii_core.exe`` console and drives the
    device over its console JSON protocol through the vendored
    ``otii_native.core`` client.  Otii 3 replaced the published serial protocol
    with an unpublished binary USB packet transport, so the core is the supported
    bridge to fw 3.x Arc / Ace units; the core itself needs neither the desktop
    application nor a licence for the verbs used here.  Live data is obtained the
    way the Otii 3 renderer reads it: the transport binds a ``samples`` data view
    to the recording (``session show_only`` + ``dataview <rec> <meas> samples``)
    and keeps a ``viewport fixed`` window moving over it (a 200 ms span, asked for
    at most every 10 ms), so the core pushes full-rate ``samples_view`` /
    ``samples_view_binary`` frames - exact Float32 sample trains in SI units -
    which this transport decodes into the same sample train the rest of the
    application consumes.  ``idle_wait_s`` is small here so the worker picks each
    frame up promptly (see the ``range.to`` note in ``_advance_window``).

Both transports implement the small interface :class:`app.devices.workers.OtiiWorker`
expects (``open`` / ``close`` / ``read_available`` / ``interval_s`` / ``info`` /
``state`` and the supply commands), so the worker, the chart, statistics,
recording and replay are shared with the existing Otii path.
"""
from __future__ import annotations

import logging
import os
import re
import tempfile
import threading
import time
from typing import Dict, List, Optional, Tuple

import numpy as np

from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .otii import OTII_MAX_A, OTII_MAX_V, OTII_MIN_V
from .specs import OTII_ARC_SAMPLE_RATE_HZ, OtiiParams, SourceSpec

_LOG = logging.getLogger("ampersift.otii_direct")

#: Main-current samples per second the Arc's ``d:`` stream carries (4 per 1000 Hz line).
ARC_SAMPLE_RATE = OTII_ARC_SAMPLE_RATE_HZ
#: The Arc's ``mc`` group is decoded as nanoampere counts (see ``arc_serial.CHANNEL_GAINS``).
ARC_CURRENT_GAIN = 1_000_000_000
#: Amperes -> microamperes: the application's internal unit.
A_TO_UA = 1e6
#: Device types ``otii_core.exe`` enumerates that we can measure current from (in preference order).
CORE_DEVICE_TYPES = ("Arc", "Ace", "ArcText", "Simulator")
#: How far ahead of the received position to ask for samples (µs). The core returns only what the recording actually
#: holds, so a window that reaches past the end simply yields the new samples - which is finer than the outline's
#: ~100 ms `range.to` updates. A window this wide also lets the transport catch up in one request after a hiccup.
CORE_LIVE_SPAN_US = 200_000
#: Smallest gap between two ``viewport fixed`` requests: a response arrives asynchronously on the core's rx thread, and
#: the frames come back far faster than this, so the request rate is what paces the live feed (~100 Hz).
CORE_LIVE_MIN_INTERVAL_S = 0.01
#: Smallest gap between two ``logview`` polls for the UART log. The core pushes new log events as they are recorded
#: (``log_viewport follow``); this poll only catches up when a push is missed, so it can be slow.
CORE_LOG_POLL_S = 0.25
#: How many log events to ask for per ``logview`` request.
CORE_LOG_LIMIT = 200
#: Last-resort places to look for ``otii_core.exe`` when it is not installed. The reference toolkit ships one next to a source
#: checkout (``<repo>/otii-native/resources/otii_core.exe``); a real Otii 3 installation always wins over this.
CORE_EXE_HINTS = (
    os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(
        os.path.abspath(__file__))))), "otii-native", "resources", "otii_core.exe"),
)
#: The direct serial driver speaks the Otii 2 firmware generation (1.x).
ARC_SERIAL_FW_PREFIX = "1."

CONNECTION_APP = "app"
CONNECTION_AUTO = "auto"
CONNECTION_ARC = "arc"
CONNECTION_CORE = "core"
CONNECTIONS = (CONNECTION_APP, CONNECTION_AUTO, CONNECTION_ARC, CONNECTION_CORE)
CONNECTION_LABELS = {
    CONNECTION_APP: "Through the Otii application (TCP)",
    CONNECTION_AUTO: "Native - detect automatically",
    CONNECTION_ARC: "Native - Otii Arc serial (direct USB)",
    CONNECTION_CORE: "Native - Otii 3 core (otii_core.exe)",
}

CORE_INSTALL_HINT = ("Install Otii 3 (or point the source at otii_core.exe / set the OTII_CORE_EXE environment "
                     "variable). The core is part of every Otii 3 installation under resources\\otii_core.exe.")


def connection_summary(p: OtiiParams) -> str:
    """Short one-line description of how an Otii source is driven (source cards, device control header)."""
    if p.connection == CONNECTION_APP:
        return f"Otii app {p.host}:{p.port}"
    if p.connection == CONNECTION_ARC:
        return f"USB serial {p.serial_port or 'auto'}"
    if p.connection == CONNECTION_CORE:
        return "otii_core.exe"
    return "native (auto)"


# --------------------------------------------------------------------------- helpers
def arc_ports() -> List[str]:
    """Serial ports of connected Arc units (empty when pyserial is missing or none is attached)."""
    try:
        from .otii_native import arc_serial
        return list(arc_serial.find_arc_ports())
    except Exception:                                   # pyserial missing / odd driver: no ports is the right answer here
        return []


def find_core_exe(preferred: str = "") -> Optional[str]:
    """Path of ``otii_core.exe``: the configured path, then the environment and the usual install locations."""
    if preferred:
        return preferred if os.path.isfile(preferred) else None
    try:
        from .otii_native import core
        found = core.find_core_exe()
    except Exception:
        found = None
    if found:
        return found
    for hint in CORE_EXE_HINTS:                          # the reference toolkit's copy, only if nothing is installed
        if hint and os.path.isfile(hint):
            return hint
    return None


def _import_arc():
    try:
        from .otii_native import arc_serial
    except ImportError as exc:                          # pragma: no cover - the vendored module is always present
        raise DeviceOpenError(f"The vendored Arc serial driver could not be imported ({exc})")
    return arc_serial


def _import_core():
    try:
        from .otii_native import core
    except ImportError as exc:                          # pragma: no cover
        raise DeviceOpenError(f"The vendored Otii 3 core client could not be imported ({exc})")
    return core


#: ``rx`` group fields that look like decimal numbers are byte values, not text.
_INT_FIELD = re.compile(r"[+-]?\d+")
_ESCAPE = re.compile(r"\\(x[0-9A-Fa-f]{2}|[rnt0\\])")
_ESCAPE_CHARS = {"r": "\r", "n": "\n", "t": "\t", "0": "\0", "\\": "\\"}


def _unescape(text: str) -> str:
    def repl(m: "re.Match") -> str:
        body = m.group(1)
        if body.startswith("x"):
            return chr(int(body[1:], 16))
        return _ESCAPE_CHARS.get(body, body)
    return _ESCAPE.sub(repl, text)


def _arc_rx_bytes(fields) -> bytes:
    """Best-effort decode of the Otii 2 ``rx`` group (the received-data path is an open item in ``ARC_PROTOCOL.md``).

    Two shapes are handled: a comma-separated list of decimal byte values, and the literal characters (with the usual
    backslash escapes). A wrong guess can only show as odd text, never as a failed connect."""
    parts = [str(f) for f in fields]
    if not parts or all(f == "" for f in parts):
        return b""
    if all(_INT_FIELD.fullmatch(f) for f in parts):
        vals = [int(f) for f in parts]
        if all(0 <= v <= 0xFF for v in vals):
            return bytes(vals)
        return b""
    return _unescape(",".join(parts)).encode("latin-1", "replace")


# ================================================================================================= Otii 2: direct USB
class ArcSerialTransport:
    """One direct-USB connection to an Otii Arc (Otii 2 generation serial protocol)."""

    has_logic = False
    #: How long the worker waits before polling again when no samples are ready; the driver's own reader thread fills
    #: ``_chunks`` continuously, so a few milliseconds keeps the chart scrolling smoothly (the PPK2 path uses 2 ms).
    idle_wait_s = 0.002

    def __init__(self, params: OtiiParams, arc_module=None) -> None:
        self.p = params
        self._module = arc_module                       # tests pass a stand-in
        self.arc = None
        self.info: Dict[str, str] = {}
        self.interval_s: Optional[float] = 1.0 / ARC_SAMPLE_RATE
        self.state_cache: Dict[str, object] = {}
        self._gain = ARC_CURRENT_GAIN
        self._lock = threading.Lock()
        self._chunks: List[np.ndarray] = []
        self._main_seen: Optional[bool] = None
        self._log_lock = threading.Lock()
        self._log: List[Tuple[Optional[int], bytes]] = []      # received UART bytes, in arrival order
        self._log_enabled = False
        self._uart_note = ""

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        module = self._module or _import_arc()
        port = str(self.p.serial_port or "").strip()
        if not port:
            ports = []
            try:
                ports = list(module.find_arc_ports())
            except Exception as exc:
                raise DeviceOpenError(f"Cannot look for Otii Arc serial ports: {exc}",
                                      hint="Install pyserial (pip install pyserial).")
            if not ports:
                raise DeviceOpenError("No Otii Arc on a serial port",
                                      hint="Connect the Arc by USB (or enter its COM port in the source's settings). "
                                           "A fw 3.x Arc is served by the native Otii 3 core connection instead.")
            port = ports[0]
        try:
            self.arc = module.Arc(port, on_data=self._on_data, on_update=self._on_update,
                                  on_main_change=self._on_main_change, on_alert=self._on_alert,
                                  on_unexpected=self._on_unexpected)
            self.arc.init()
            hw, fw = self.arc.get_version()
        except DeviceOpenError:
            raise
        except Exception as exc:
            self.close()
            raise DeviceOpenError(f"Cannot open the Otii Arc on {port}: {exc}",
                                  hint="Close any other program using the port and check the cable.")
        if not str(fw).startswith(ARC_SERIAL_FW_PREFIX):
            _LOG.warning("Arc firmware %s is not an Otii 2 generation; the serial protocol may not apply", fw)
        try:
            self._setup(port, hw, fw)
        except (DeviceOpenError, DeviceProtocolError):
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise DeviceOpenError(f"The Otii Arc refused its setup: {exc}",
                                  hint="Reconnect the Arc; the port may also be in the middle of a firmware update.")

    def _setup(self, port: str, hw: str, fw: str) -> None:
        p = self.p
        self.arc.set_range("high" if p.range_mode == "high" else "low")
        self.arc.set_max_current(int(round(float(p.max_current_a) * 1000.0)))
        self.arc.set_main_voltage(int(round(float(p.main_voltage_v) * 1000.0)))
        self.arc.set_channel("mc")
        if p.uart_log:
            self._start_uart_log()
        try:
            self.arc.commit()
        except Exception as exc:                        # commit only persists settings; not worth failing a connect
            _LOG.debug("Arc commit failed: %s", exc)
        try:
            gain, _echo = self.arc.get_channel_gain("mc")
            self._gain = int(gain) or ARC_CURRENT_GAIN
        except Exception as exc:
            _LOG.debug("Arc getchgain failed (%s); using the default gain", exc)
        self.arc.monitor(True)
        self.arc.start()
        if p.power_on_start:
            self.arc.main(True)
        name = "Otii Arc"
        try:
            name = self.arc.get_name()[0] or name
        except Exception:
            pass
        self.info = {"device": name, "connection": f"serial {port}", "hardware": str(hw), "firmware": str(fw),
                     "sample rate": f"{ARC_SAMPLE_RATE:.0f} Sa/s"}
        if self._uart_note:
            self.info["uart log"] = self._uart_note
        self.refresh_state()

    def _start_uart_log(self) -> None:
        """Enable the Arc's UART passthrough and ask for the received-data channel.

        The Otii 2 protocol documents ``uart``, ``uartbaud`` and ``writetx``; how *received* bytes reach the host is an
        open item (``ARC_PROTOCOL.md``), so this is best effort: ``setch rx`` puts the device's ``rx`` channel in the
        ``d:`` stream if the firmware supports it, and ``on_unexpected`` catches the same data if it arrives as its own
        line instead.  A device that refuses any of these just produces no log lines, never a failed connect."""
        p = self.p
        baud = int(p.uart_baudrate or 0)
        note = ""
        for what, call in (("uart", lambda: self.arc.uart("on")),
                           ("uartbaud", lambda: self.arc.set_uart_baud(baud) if baud > 0 else None),
                           ("setch rx", lambda: self.arc.set_channel("rx"))):
            try:
                call()
            except Exception as exc:                    # unverified commands: a refusal must not fail the connect
                note = note or f"{what}: {exc}"
                _LOG.debug("Arc UART setup step %s failed: %s", what, exc)
        self._log_enabled = True
        self._uart_note = (f"{baud} baud" if baud else "device default baud") + (f" ({note})" if note else "")

    def close(self) -> None:
        arc, self.arc = self.arc, None
        if arc is None:
            return
        for step in (("stop", ()), ("monitor", (False,))):
            try:
                getattr(arc, step[0])(*step[1])
            except Exception:
                pass
        if self.p.power_off_on_stop:
            try:
                arc.main(False)
            except Exception:
                pass
        try:
            arc.close()
        except Exception:
            pass

    # ------------------------------------------------------------------ reader callbacks (the driver's thread)
    def _on_data(self, sample) -> None:
        try:
            currents = sample.mc_currents(self._gain)
        except Exception:                               # a malformed line must not kill the reader
            return
        chunk = np.asarray(currents, dtype=np.float32) * np.float32(A_TO_UA)
        with self._lock:
            self._chunks.append(chunk)
        if self._log_enabled:
            try:
                rx = sample.groups.get("rx")
            except Exception:
                rx = None
            data = _arc_rx_bytes(rx) if rx else b""
            if data:
                with self._log_lock:
                    self._log.append((None, data))

    def _on_unexpected(self, raw: str) -> None:
        """Unsolicited device line. The received UART data has no documented framing, so accept the plausible shapes
        (``rx:...``) and ignore everything else - the driver already debug-logs the rest."""
        if not self._log_enabled:
            return
        text = raw.strip()
        head, _, rest = text.partition(":")
        if head.lower() != "rx" or not rest:
            return
        if rest == "ok" or rest.startswith("ok:"):
            rest = rest[3:]
        data = _unescape(rest).encode("latin-1", "replace")
        if data:
            with self._log_lock:
                self._log.append((None, data))

    def _on_update(self, update) -> None:
        if getattr(update, "key", "") == "main" and getattr(update, "values", ()):
            self._main_seen = update.values[0] == "on"
            self.state_cache["output"] = self._main_seen

    def _on_main_change(self, on: bool) -> None:
        self._main_seen = bool(on)
        self.state_cache["output"] = bool(on)

    def _on_alert(self, alert) -> None:
        _LOG.warning("Otii Arc alert: %s", getattr(alert, "kind", alert))

    # ------------------------------------------------------------------ samples
    def read_available(self) -> Optional[np.ndarray]:
        with self._lock:
            if not self._chunks:
                reader = getattr(self.arc, "_reader", None)
                if isinstance(reader, threading.Thread) and not reader.is_alive():
                    # the driver's reader thread ends when the serial read fails (unplugged): report it now instead of
                    # waiting for the stall timeout
                    raise DeviceDisconnected("the Otii Arc serial reader stopped",
                                             hint="The Arc was unplugged. It will be reconnected automatically if auto-reconnect is on.")
                return None
            chunks, self._chunks = self._chunks, []
        if len(chunks) == 1:
            return chunks[0]
        return np.concatenate(chunks)

    def read_log(self) -> List[Tuple[Optional[int], bytes]]:
        """Received UART bytes since the last call (empty when the log is off or nothing arrived).

        The Arc's ``d:`` line has no recording-relative clock of its own, so the timestamp is ``None`` and the worker
        stamps the line at its arrival time (as the dedicated UART sources do)."""
        with self._log_lock:
            out, self._log = self._log, []
        return out

    # ------------------------------------------------------------------ commands
    def set_main_voltage(self, volts: float) -> float:
        if not OTII_MIN_V <= volts <= OTII_MAX_V:
            raise DeviceProtocolError(f"{volts:g} V is outside {OTII_MIN_V:g}-{OTII_MAX_V:g} V")
        self._need_arc().set_main_voltage(int(round(float(volts) * 1000.0)))
        self.state_cache["voltage"] = float(volts)
        return float(volts)

    def set_dut_power(self, on: bool) -> bool:
        self._need_arc().main(bool(on))
        self._main_seen = bool(on)
        self.state_cache["output"] = bool(on)
        return bool(on)

    def set_max_current(self, amps: float) -> float:
        if not 0.0 < amps <= OTII_MAX_A:
            raise DeviceProtocolError(f"{amps:g} A is outside 0-{OTII_MAX_A:g} A")
        self._need_arc().set_max_current(int(round(float(amps) * 1000.0)))
        self.state_cache["max_current"] = float(amps)
        return float(amps)

    def set_range(self, mode: str) -> str:
        if mode not in ("auto", "high"):
            raise DeviceProtocolError(f"unknown range mode {mode!r}")
        self._need_arc().set_range("high" if mode == "high" else "low")
        self.state_cache["range"] = mode
        return mode

    # ------------------------------------------------------------------ state
    def refresh_state(self) -> None:
        arc = self._need_arc()
        def _ask(fn, default=None):
            try:
                return fn()
            except Exception:
                return default
        v = _ask(arc.get_main_voltage)
        a = _ask(arc.get_max_current)
        out = _ask(arc.get_main)
        rng = _ask(arc.get_requested_range)
        self.state_cache = {
            "voltage": (float(v) / 1000.0) if v is not None else self.state_cache.get("voltage"),
            "max_current": (float(a) / 1000.0) if a is not None else self.state_cache.get("max_current"),
            "output": bool(out) if out is not None else self._main_seen,
            "range": "high" if str(rng).lower() == "high" else "auto",
        }

    def state(self) -> Dict[str, object]:
        if self._main_seen is not None:
            self.state_cache["output"] = self._main_seen
        return dict(self.state_cache)

    def _need_arc(self):
        if self.arc is None:
            raise DeviceDisconnected("the Arc is not open")
        return self.arc


# ================================================================================================= Otii 3: core console
class CoreTransport:
    """One Otii 3 connection through a headless ``otii_core.exe`` (console JSON) with live sample frames."""

    has_logic = False
    #: How long the worker waits before polling again when no frame is ready. The live feed is paced by
    #: ``CORE_LIVE_MIN_INTERVAL_S`` inside this transport, not by the worker, so poll much faster than the old 200 ms.
    idle_wait_s = 0.002

    def __init__(self, params: OtiiParams, core_module=None, simulators: int = 0) -> None:
        self.p = params
        self._module = core_module                       # tests pass a stand-in
        self._simulators = int(simulators)
        self.client = None
        self.proc = None
        self.dev = None
        self.session = None
        self.info: Dict[str, str] = {}
        self.interval_s: Optional[float] = None
        self.state_cache: Dict[str, object] = {}
        self._rate = float(params.samplerate or 4000)
        self._mc_meas: Optional[str] = None
        self._rec_id: Optional[str] = None
        self._lock = threading.Lock()
        self._chunks: List[np.ndarray] = []
        self._offset_idx: Optional[int] = None
        self._appended = 0
        self._project_dir = ""
        self._console_log: Optional[str] = None
        # live samples are pulled by moving a ``viewport fixed`` window over the recording and harvesting the core's
        # ``samples_view`` frames (see ``_advance_window``); ``_received_us`` is the recording position covered by the
        # samples actually received (so a superseded request can never skip data), ``_requested_at`` paces the requests.
        self._received_us = 0
        self._requested_at = 0.0
        self._window_busy = False
        # UART log (``OtiiParams.uart_log``): the Arc's UART surface is a companion device of type ``Uart`` whose ``rx``
        # channel is a *log* measurement; the core serves it as ``log_view`` messages through a ``logview`` view.
        self._uart_dev: Optional[str] = None
        self._uart_meas: Optional[str] = None
        self._log: List[Tuple[Optional[int], bytes]] = []
        self._log_next_pos = 1
        self._log_polled_at = 0.0

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        module = self._module or _import_core()
        exe = find_core_exe(self.p.core_exe)
        if not exe:
            raise DeviceOpenError("otii_core.exe was not found", hint=CORE_INSTALL_HINT)
        # ``otii_core.exe --init save --project <dir>`` creates the project only when the directory does NOT yet exist; given an
        # existing (empty) directory it reports "incomplete/corrupt project directory" and never starts listening, so the source
        # would retry forever. The default project is therefore a fresh, not-yet-created path. Its stdout is also drained to a log
        # file: an undrained pipe fills up and stalls the core.
        chosen = str(self.p.project_dir or "").strip()
        if chosen:
            self._project_dir, log_dir = chosen, None
        else:
            root = tempfile.mkdtemp(prefix="ampersift-otii-")
            self._project_dir, log_dir = os.path.join(root, "project"), root
        console_log = os.path.join(log_dir, "console.log") if log_dir else None
        self._console_log = console_log
        try:
            self.client, self.proc, info = module.launch_core(simulators=self._simulators, project_dir=self._project_dir,
                                                              core_exe=exe, console_log=console_log)
        except Exception as exc:
            self.close()
            raise DeviceOpenError(f"Cannot start otii_core.exe: {exc}", hint=CORE_INSTALL_HINT)
        try:
            self._setup(info)
        except (DeviceOpenError, DeviceProtocolError):
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise DeviceOpenError(f"otii_core.exe refused the setup: {exc}",
                                  hint="Check the Otii 3 installation and the Arc's USB connection.")

    def _pick_device(self):
        want = str(self.p.device or "").strip().lower()
        candidates = []
        for meta in list(self.client.devices.values()):
            if meta.get("type") not in CORE_DEVICE_TYPES:
                continue
            hw_id = meta.get("hw_id") or meta.get("id")
            if not hw_id:
                continue
            candidates.append(meta)
        candidates.sort(key=lambda m: CORE_DEVICE_TYPES.index(m.get("type")))
        if want:
            named = [m for m in candidates if want in str(m.get("name") or "").lower()]
            if named:
                candidates = named
        if not candidates:
            raise DeviceOpenError("otii_core.exe found no Arc / Ace",
                                  hint="Connect the device by USB and check that Otii 3 sees it.")
        return candidates[0].get("hw_id") or candidates[0].get("id")

    def _setup(self, info: dict) -> None:
        p = self.p
        hw_id = self._pick_device()
        self.dev = self.client.device_add(hw_id)
        self.dev.main_voltage = float(p.main_voltage_v)
        self.dev.max_current = float(p.max_current_a)
        self.dev.highrange = (p.range_mode == "high")
        if p.power_on_start:
            self.dev.main_on = True
        self.session = self._module_or_core().MeasurementSession(self.client, self.dev, ["mc"],
                                                                 name="Ampersift", color_index=2, visible=True)
        self.session.add_measurements()
        self.session.arm()
        self._mc_meas = self._measurement_id()
        rates = list(self.session.list_sample_rates("mc") or [])
        rate = int(round(float(p.samplerate)))
        if rates and rate not in rates:
            rate = min(rates, key=lambda r: abs(int(r) - rate))
            _LOG.info("Otii 3 mc sample rate %d not supported; using %d (supported: %s)", int(p.samplerate), rate, rates)
        if rates:
            try:
                self.session.set_sample_rate(rate)          # the core rejects a no-op change ("failed to change project")
            except Exception as exc:
                _LOG.debug("Otii 3 set_sample_rate(%d) failed (%s); keeping the device's own rate", rate, exc)
        self._rate = float(rate)
        self.interval_s = 1.0 / self._rate
        self.client.add_handler(self._on_message)
        self.session.start()
        self._rec_id = self.session.recording_id or self.session.active_recording()
        # Live data: show only this measurement's view, bind a ``samples`` data view to the recording, and let
        # ``_advance_window`` slide a ``viewport fixed`` window over it. ``session show_only`` + ``dataview`` use the
        # recording id (not a selection name) - the same pair the Otii 3 renderer uses.
        if self._mc_meas and self._rec_id:
            self.client.raw(f"session show_only {self._rec_id} {self._mc_meas}")
            self.client.raw(f"dataview {self._rec_id} {self._mc_meas} samples")
            self._received_us = self._recording_end_us() or 0
        self.info = {"device": str(self.dev.properties.get("name") or self.dev.type or "Otii"),
                     "connection": "otii_core " + str(info.get("port", "")),
                     "core": str(info.get("exe", "")), "usb": str(self.dev.hw_id or ""),
                     "project": str(info.get("project", self._project_dir)),
                     "sample rate": f"{self._rate:.0f} Sa/s"}
        if self._console_log:
            self.info["console log"] = self._console_log
        if p.uart_log:
            try:
                self._setup_uart_log()
            except Exception as exc:                    # the UART log is an extra: never fail the connect over it
                _LOG.debug("Otii 3 UART log setup failed", exc_info=True)
                self.info["uart log"] = f"unavailable ({exc})"
        self.refresh_state()

    def _uart_device_id(self) -> Optional[str]:
        """The companion ``Uart`` device of this Arc. ``otii_core.exe`` enumerates it next to the Arc; prefer one whose
        ``hw_id`` matches the Arc's (an Arc and its UART share the USB serial), then any ``Uart`` device."""
        devices = list((self.client.devices or {}).items()) if self.client else []
        uarts = [(did, meta) for did, meta in devices if meta.get("type") == "Uart"]
        if not uarts:
            return None
        hw = str(getattr(self.dev, "hw_id", "") or "")
        if hw:
            for did, meta in uarts:
                if str(meta.get("hw_id") or "") == hw:
                    return did
        return uarts[0][0]

    def _uart_measurement_id(self, uart_id: str) -> Optional[str]:
        for m in (self.client.project.get("measurements") or []):
            src = m.get("source") or {}
            if src.get("device") == uart_id and src.get("name") == "rx":
                return m.get("id")
        return None

    def _setup_uart_log(self) -> None:
        """Attach the Arc's UART log as a stream of received lines.

        The recipe (reverse-engineered from the Otii 3 renderer; see ``docs/protocols/qoitech-otii3-core.md``): enable the
        Arc's UART passthrough, set the companion UART's baud rate, add and arm its ``rx`` log measurement, then make it
        visible and read it with ``logview``/``log_view``.  Crucially the ``samples`` view is re-bound *after* the log
        measurement is shown: with the log visible the core otherwise switches the viewport to a decimated ``minmax``
        view, which would starve the current trace.  In this order the 4 kSa/s train keeps flowing and the log arrives as
        ``log_view`` frames."""
        p = self.p
        client = self.client
        uart_id = self._uart_device_id()
        if not uart_id:
            self.info["uart log"] = "no UART device (attach the Arc's UART / a Uart accessory)"
            return
        self._uart_dev = uart_id
        baud = int(p.uart_baudrate or 0)
        note = ""
        try:
            if baud > 0:
                client.raw(f"device {uart_id} set_int baudrate {baud}")
        except Exception as exc:
            note = note or f"baudrate: {exc}"
        try:
            self.dev.uart_enable()
        except Exception as exc:
            note = note or f"enable: {exc}"
        try:
            client.txn(f"measurement add {uart_id} rx attributes: measurement.visible false", timeout=5.0)
        except Exception as exc:
            note = note or f"rx measurement: {exc}"
        meas = self._uart_measurement_id(uart_id)
        if meas:
            try:
                client.txn(f"measurement arm {meas}", timeout=5.0)
            except Exception as exc:
                note = note or f"arm: {exc}"
        else:
            note = note or "rx measurement not found"
        self._uart_meas = meas
        if meas and self._rec_id:
            client.raw(f"session show {self._rec_id} {meas}")
            if self._mc_meas:
                client.raw(f"dataview {self._rec_id} {self._mc_meas} samples")
            client.raw(f"logview {self._rec_id} {meas} pos 1")
            client.raw(f"logview {self._rec_id} {meas} limit {CORE_LOG_LIMIT}")
            client.raw("log_viewport follow")
            self._log_next_pos = 1
            self._received_us = self._recording_end_us() or self._received_us
        self.info["uart log"] = (f"{baud} baud" if baud else "device default baud") + (f" ({note})" if note else "")

    def _module_or_core(self):
        return self._module or _import_core()

    def _measurement_id(self) -> Optional[str]:
        ids = list(getattr(self.session, "measurement_ids", []) or [])
        if ids:
            return ids[0]
        for m in (self.client.project.get("measurements") or []):
            src = m.get("source") or {}
            if src.get("device") == self.dev.id and src.get("name") == "mc":
                return m.get("id")
        return None

    def close(self) -> None:
        client, self.client = self.client, None
        session, self.session = self.session, None
        if session is not None:
            try:
                if self.p.power_off_on_stop and self.dev is not None:
                    self.dev.main_on = False
                session.stop()
            except Exception:
                pass
        if client is not None:
            try:
                client.close()
            except Exception:
                pass
        proc, self.proc = self.proc, None
        if proc is not None:
            try:
                proc.kill()
                proc.wait(timeout=3.0)                  # reap it: a killed child otherwise lingers (and keeps its pipe) until GC
            except Exception:
                pass
        self.dev = None

    # ------------------------------------------------------------------ samples (the core's rx thread)
    def _on_message(self, msg: dict) -> None:
        try:
            self._handle(msg)
        except Exception:                               # never let a decode error kill the core rx thread
            _LOG.debug("dropping an unreadable samples frame", exc_info=True)

    def _handle(self, msg: dict) -> None:
        if msg.get("type") == "log_view":
            self._on_log_view(msg)
            return
        if msg.get("type") not in ("samples_view", "samples_view_binary"):
            return
        data = msg.get("data") or {}
        source = data.get("source") or {}
        if self._mc_meas and source.get("measurement") not in (None, self._mc_meas):
            return
        if self._rec_id and source.get("recording") not in (None, self._rec_id):
            return
        payload = data.get("data") or {}
        binary = msg.get("_binary")
        if binary:
            values = np.frombuffer(binary, dtype="<f4")
        elif payload.get("data"):
            values = np.asarray(payload["data"], dtype=np.float32)
        else:
            return
        if values.size == 0:
            return
        frame_n = int(values.size)
        rate = float(payload.get("sample_rate") or 0.0)
        if rate > 0:
            self._rate = rate
            self.interval_s = 1.0 / rate
        values = (values.astype(np.float32) * np.float32(A_TO_UA))     # SI amperes -> microamperes
        with self._lock:
            position = payload.get("position")
            if position is not None and rate > 0:
                idx0 = int(round(float(position) * 1e-6 * rate))
                if self._offset_idx is None:
                    self._offset_idx = idx0
                skip = (self._offset_idx + self._appended) - idx0
                if skip >= values.size:
                    return
                if skip > 0:
                    values = values[skip:]
            self._appended += int(values.size)
            self._chunks.append(np.ascontiguousarray(values, dtype=np.float32))
            if position is not None and rate > 0:
                self._received_us = max(self._received_us, int(float(position)) + int(round(frame_n * 1e6 / rate)))

    def read_available(self) -> Optional[np.ndarray]:
        stop = getattr(self.client, "stop", None)
        if isinstance(stop, threading.Event) and stop.is_set():
            # the console client's rx thread ended (the core exited / the socket died): reconnect now, not after the stall timeout
            raise DeviceDisconnected("the Otii 3 core closed the connection",
                                     hint="It will be reconnected automatically if auto-reconnect is on.")
        self._advance_window()                          # ask the core for any samples recorded since the last request
        self._advance_log()
        with self._lock:
            if not self._chunks:
                return None
            chunks, self._chunks = self._chunks, []
        if len(chunks) == 1:
            return chunks[0]
        return np.concatenate(chunks)

    # ------------------------------------------------------------------ UART log
    def read_log(self) -> List[Tuple[Optional[int], bytes]]:
        """Lines received over the Arc's UART since the last call, as ``(recording_µs, bytes)``.

        ``recording_µs`` is the event's position on the core's recording clock, the same base the sample frames carry,
        so the worker can place the line exactly on the session clock. Each chunk holds one event (newline-terminated)."""
        with self._lock:
            out, self._log = self._log, []
        return out

    @property
    def received_us(self) -> int:
        """Recording position (µs) covered by the samples delivered so far - the anchor for log timestamps."""
        return int(self._received_us)

    def _on_log_view(self, msg: dict) -> None:
        data = msg.get("data") or {}
        source = data.get("source") or {}
        if self._uart_meas and source.get("measurement") not in (None, self._uart_meas):
            return
        if self._rec_id and source.get("recording") not in (None, self._rec_id):
            return
        events = data.get("events")
        if not events:
            return
        try:
            pos = int(data.get("pos") or 0)
        except (TypeError, ValueError):
            pos = 0
        out: List[Tuple[Optional[int], bytes]] = []
        for ev in events:
            if not isinstance(ev, dict):
                continue
            raw = ev.get("data")
            if raw is None:
                raw = ev.get("text") or ev.get("message") or ""
            text = str(raw)
            if text and not text.endswith(("\n", "\r")):
                text += "\n"
            t_us = ev.get("time")
            try:
                t_us = int(t_us) if t_us is not None else None
            except (TypeError, ValueError):
                t_us = None
            out.append((t_us, text.encode("utf-8", "replace")))
        if not out:
            return
        with self._lock:
            self._log.extend(out)
        self._log_next_pos = max(self._log_next_pos, pos + len(events))

    def _advance_log(self) -> None:
        """Catch up on log events the core's ``log_viewport follow`` push may have missed."""
        if self.client is None or not self._uart_meas or not self._rec_id:
            return
        now = time.monotonic()
        if now - self._log_polled_at < CORE_LOG_POLL_S:
            return
        self._log_polled_at = now
        try:
            self.client.raw(f"logview {self._rec_id} {self._uart_meas} pos {self._log_next_pos}")
            self.client.raw(f"logview {self._rec_id} {self._uart_meas} limit {CORE_LOG_LIMIT}")
        except Exception:
            _LOG.debug("could not poll the Otii 3 UART log", exc_info=True)

    # ------------------------------------------------------------------ live window
    def _recording_end_us(self) -> Optional[int]:
        """The recording's current end on the core's clock (µs from the recording start), from the live project state."""
        if not self._rec_id:
            return None
        for state in (getattr(self.client, "outline", None), getattr(self.client, "project", None)):
            for r in (state or {}).get("recordings") or []:
                if isinstance(r, dict) and r.get("id") == self._rec_id:
                    end = (r.get("range") or {}).get("to")
                    if end is not None:
                        return int(end)
        return None

    def _advance_window(self) -> None:
        """Ask the core for the samples recorded past ``_received_us`` and let it push one ``samples_view`` frame.

        Each window is ``_received_us`` .. ``_received_us + CORE_LIVE_SPAN_US``; the core returns only the samples the
        recording actually holds, so a window that reaches past the end simply yields the new samples. That makes the
        feed as fine as this request rate, unlike gating on the outline's coarse (~100 ms) ``range.to``. Requests are
        paced by ``CORE_LIVE_MIN_INTERVAL_S``; the frame carries *every* sample of the range (unlike ``viewport auto``,
        whose ``minmax`` view is decimated for the screen), which is how the Otii 3 renderer reads statistics data.

        The window starts one sample *before* ``_received_us`` because the core treats ``from`` as exclusive: asked for
        a range beginning exactly on a sample it answers with ``position = from + 1 sample``, which would silently drop
        one sample per request (~2% at 100 requests/s). The overlapping sample is removed by the index de-duplication in
        ``_handle``."""
        if self._window_busy or self.client is None or not self._rec_id or not self._mc_meas:
            return
        now = time.monotonic()
        if now - self._requested_at < CORE_LIVE_MIN_INTERVAL_S:
            return
        self._window_busy = True
        try:
            step_us = max(1, int(round(1e6 / self._rate))) if self._rate > 0 else 1
            start = max(0, int(self._received_us) - step_us)
            self.client.raw(f"viewport fixed {start} {start + CORE_LIVE_SPAN_US}")
            self._requested_at = now
        except Exception:
            _LOG.debug("could not move the Otii 3 sample window", exc_info=True)
        finally:
            self._window_busy = False

    # ------------------------------------------------------------------ commands
    def set_main_voltage(self, volts: float) -> float:
        if not OTII_MIN_V <= volts <= OTII_MAX_V:
            raise DeviceProtocolError(f"{volts:g} V is outside {OTII_MIN_V:g}-{OTII_MAX_V:g} V")
        self._need_dev().main_voltage = float(volts)
        self.state_cache["voltage"] = float(volts)
        return float(volts)

    def set_dut_power(self, on: bool) -> bool:
        self._need_dev().main_on = bool(on)
        self.state_cache["output"] = bool(on)
        return bool(on)

    def set_max_current(self, amps: float) -> float:
        if not 0.0 < amps <= OTII_MAX_A:
            raise DeviceProtocolError(f"{amps:g} A is outside 0-{OTII_MAX_A:g} A")
        self._need_dev().max_current = float(amps)
        self.state_cache["max_current"] = float(amps)
        return float(amps)

    def set_range(self, mode: str) -> str:
        if mode not in ("auto", "high"):
            raise DeviceProtocolError(f"unknown range mode {mode!r}")
        self._need_dev().highrange = (mode == "high")
        self.state_cache["range"] = mode
        return mode

    # ------------------------------------------------------------------ state
    def refresh_state(self) -> None:
        dev = self.dev
        if dev is None:
            return
        try:
            dev.refresh()
        except Exception:
            pass
        v = dev.properties.get("mainvolt")
        a = dev.properties.get("maxcur")
        out = dev.state_properties.get("main")
        self.state_cache = {
            "voltage": float(v) if v is not None else self.state_cache.get("voltage"),
            "max_current": float(a) if a is not None else self.state_cache.get("max_current"),
            "output": bool(out) if out is not None else self.state_cache.get("output"),
            "range": "high" if dev.properties.get("highrange") else "auto",
        }

    def state(self) -> Dict[str, object]:
        dev = self.dev
        if dev is not None:
            try:
                dev.refresh()
                out = dev.state_properties.get("main")
                if out is not None:
                    self.state_cache["output"] = bool(out)
            except Exception:
                pass
        return dict(self.state_cache)

    def _need_dev(self):
        if self.dev is None:
            raise DeviceDisconnected("the Otii 3 device is not open")
        return self.dev


# ================================================================================================= factory
def make_native_transport(spec: SourceSpec, arc_module=None, core_module=None):
    """A direct (non-application) transport for a real Otii source, per ``OtiiParams.connection``.

    ``auto`` prefers the direct Arc serial port when one is present (cheap, no core process) and falls back to
    ``otii_core.exe`` (fw 3.x Arc / Ace, or an Arc whose serial port is busy or absent)."""
    p = spec.otii()
    if p.connection == CONNECTION_ARC:
        return ArcSerialTransport(p, arc_module=arc_module)
    if p.connection == CONNECTION_CORE:
        return CoreTransport(p, core_module=core_module)
    if str(p.serial_port or "").strip() or (arc_module is None and arc_ports()):
        return ArcSerialTransport(p, arc_module=arc_module)
    return CoreTransport(p, core_module=core_module)
