"""Qoitech Otii Arc / Arc Pro through the Otii desktop application.

The Arc has no documented USB protocol of its own: it is driven by the Otii application (or its command line), which runs a TCP
server (default 127.0.0.1:1905). Qoitech's Python client ``otii-tcp-client`` talks to that server; scripting needs an *Automation
Toolbox* licence reserved by the logged-in application. Otii does not stream samples to a script in real time; a script starts a
recording in the project and reads the new samples of a channel while it runs (``get_channel_data_count`` /
``get_channel_data``), which is what ``OtiiTransport.read_available`` does about five times per second. Consequences: the samples
arrive in bursts, their time on the session clock is accurate to roughly the polling interval plus Otii's own latency, and every
connection leaves a recording in the Otii project.

``OtiiTransport`` only uses a small part of the client API (``OtiiClient().connect``, ``Otii.get_devices`` /
``get_active_project``, ``Arc.add_to_project`` / ``set_main_voltage`` / ``set_main`` / ``get_main`` / ``set_max_current`` /
``set_range`` / ``enable_channel`` / ``set_channel_samplerate``, ``Project.start_recording`` / ``stop_recording`` /
``get_last_recording``, ``Recording.get_channel_data_count`` / ``get_channel_data``); ``SimOtii`` implements the same calls in
Python so that the transport, the worker and the application run without Otii. None of this has been tried against a real Arc.

The same file's ``make_otii_transport`` also dispatches to the **native** connections (direct Arc serial and ``otii_core.exe``) in
``otii_direct.py``, for sources whose ``OtiiParams.connection`` is not ``app``; those talk to the hardware without the Otii
application.
"""
from __future__ import annotations

import time
from typing import Dict, Optional

import numpy as np

from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .sim import SimScenario
from .specs import OtiiParams, SimParams, SourceSpec

MAX_FETCH = 20_000                       # samples per request
RANGE_OF_MODE = {"auto": "low", "high": "high"}          # Otii: "low" = automatic ranging, "high" = forced high range
OTII_MIN_V, OTII_MAX_V = 0.5, 5.0        # the Arc's source range (the device refuses what its supply cannot reach)
OTII_MAX_A = 5.0

INSTALL_HINT = ("Start the Otii desktop application (or its command line), log in, reserve an Automation Toolbox licence, "
                "enable its TCP server and connect the Arc.")


def _import_client():
    try:
        from otii_tcp_client import otii_client
    except ImportError as exc:
        raise DeviceOpenError(f"The Otii Python client is not installed ({exc})",
                              hint="pip install otii-tcp-client   (Python 3.10 or newer)")
    return otii_client


class OtiiTransport:
    """One connection to an Arc through the Otii application; same shape as the other power transports where it matters.

    This path cannot read the Arc's UART log: the application's API only exposes a legacy ``arc_get_rx`` that returns the ``gpi3``
    pin state, not the received bytes. ``OtiiParams.uart_log`` is therefore ignored here (there is no ``read_log``, so
    ``OtiiWorker`` never sets up a line assembler) - use a native connection for UART capture."""

    has_logic = False

    def __init__(self, params: OtiiParams, client_module=None) -> None:
        self.p = params
        self._module = client_module            # the ``otii_client`` module (tests / the simulator pass their own)
        self.info: Dict[str, str] = {}
        self._conn = None
        self._otii = None
        self.device = None
        self.project = None
        self.recording = None
        self._idx = 0
        self.interval_s: Optional[float] = None
        self.state_cache: Dict[str, object] = {}

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        module = self._module or _import_client()
        try:
            self._conn = module.OtiiClient().connect(host=self.p.host, port=int(self.p.port), try_for_seconds=5)
            enter = getattr(self._conn, "__enter__", None)
            self._otii = enter() if enter is not None else self._conn
        except DeviceOpenError:
            raise
        except Exception as exc:
            self._drop_connection()
            raise DeviceOpenError(f"Cannot reach Otii at {self.p.host}:{self.p.port}: {exc}", hint=INSTALL_HINT)
        try:
            self._setup()
        except (DeviceOpenError, DeviceProtocolError):
            self.close()
            raise
        except Exception as exc:
            self.close()
            raise DeviceOpenError(f"Otii refused the Arc setup: {exc}", hint=INSTALL_HINT)

    def _setup(self) -> None:
        p = self.p
        try:
            devices = self._otii.get_devices(timeout=5, devicefilter=["Arc"])
        except TypeError:                                   # an older client without the filter argument
            devices = [d for d in self._otii.get_devices() if getattr(d, "type", "Arc") == "Arc"]
        if p.device:
            devices = [d for d in devices if p.device.lower() in str(getattr(d, "name", "")).lower()] or devices
        if not devices:
            raise DeviceOpenError("Otii found no Arc", hint="Connect the Arc by USB and check that it appears in the Otii application.")
        self.device = dev = devices[0]
        dev.add_to_project()
        dev.set_main_voltage(float(p.main_voltage_v))
        dev.set_max_current(float(p.max_current_a))
        dev.set_range(RANGE_OF_MODE.get(p.range_mode, "low"))
        dev.enable_channel("mc", True)
        dev.set_channel_samplerate("mc", int(p.samplerate))
        if p.power_on_start:
            dev.set_main(True)
        self.project = self._otii.get_active_project()
        self.project.start_recording()
        self.recording = self.project.get_last_recording()
        if self.recording is None:
            raise DeviceProtocolError("Otii did not start a recording", hint="Check the Otii project and the Automation Toolbox licence.")
        self._idx = 0
        self.info = {"device": str(getattr(dev, "name", "Otii Arc")), "otii": f"{p.host}:{p.port}",
                     "sample rate": f"{int(p.samplerate)} Sa/s"}
        self.refresh_state()

    def _drop_connection(self) -> None:
        conn, self._conn, self._otii = self._conn, None, None
        if conn is None:
            return
        try:
            exit_ = getattr(conn, "__exit__", None)
            if exit_ is not None:
                exit_(None, None, None)
        except Exception:
            pass

    def close(self) -> None:
        try:
            if self.project is not None:
                self.project.stop_recording()
            if self.device is not None and self.p.power_off_on_stop:
                self.device.set_main(False)
        except Exception:
            pass
        self.project = self.recording = self.device = None
        self._drop_connection()

    # ------------------------------------------------------------------ samples
    def read_available(self) -> Optional[np.ndarray]:
        """The main-current samples (µA) recorded since the last call, or None."""
        try:
            count = int(self.recording.get_channel_data_count(self.device.id, "mc"))
            if count <= self._idx:
                return None
            n = min(count - self._idx, MAX_FETCH)
            data = self.recording.get_channel_data(self.device.id, "mc", self._idx, n)
        except Exception as exc:
            raise DeviceDisconnected(f"Otii stopped answering: {exc}", hint=INSTALL_HINT)
        if not data or not len(data.get("values", ())):
            return None
        values = np.asarray(data["values"], dtype=np.float64)
        self._idx += len(values)
        interval = data.get("interval")
        self.interval_s = float(interval) if interval else self.interval_s
        return values * 1e6                                   # amperes -> microamperes

    # ------------------------------------------------------------------ commands (the worker thread runs them)
    def set_main_voltage(self, volts: float) -> float:
        if not OTII_MIN_V <= volts <= OTII_MAX_V:
            raise DeviceProtocolError(f"{volts:g} V is outside {OTII_MIN_V:g}-{OTII_MAX_V:g} V")
        self.device.set_main_voltage(float(volts))
        self.state_cache["voltage"] = float(volts)
        return float(volts)

    def set_dut_power(self, on: bool) -> bool:
        self.device.set_main(bool(on))
        self.state_cache["output"] = bool(on)
        return bool(on)

    def set_max_current(self, amps: float) -> float:
        if not 0.0 < amps <= OTII_MAX_A:
            raise DeviceProtocolError(f"{amps:g} A is outside 0-{OTII_MAX_A:g} A")
        self.device.set_max_current(float(amps))
        self.state_cache["max_current"] = float(amps)
        return float(amps)

    def set_range(self, mode: str) -> str:
        if mode not in RANGE_OF_MODE:
            raise DeviceProtocolError(f"unknown range mode {mode!r}")
        self.device.set_range(RANGE_OF_MODE[mode])
        self.state_cache["range"] = mode
        return mode

    def refresh_state(self) -> None:
        d = self.device
        self.state_cache = {"voltage": float(d.get_main_voltage()), "max_current": float(d.get_max_current()),
                            "output": bool(d.get_main()),
                            "range": "high" if str(d.get_range()).lower() == "high" else "auto"}

    def state(self) -> Dict[str, object]:
        return dict(self.state_cache)


# ================================================================================================= simulated Otii
class _SimRecording:
    def __init__(self, arc: "SimArc") -> None:
        self.arc = arc

    def _available(self) -> int:
        a = self.arc
        return int((time.perf_counter() - a.t_start) * a.rate) if a.t_start is not None else 0

    def get_channel_data_count(self, device_id, channel) -> int:
        return self._available()

    def get_channel_data(self, device_id, channel, index, count, strip=True) -> dict:
        a = self.arc
        n = max(0, min(count, self._available() - index))
        cur, _logic = a.scenario.render(index / a.rate, n, a.rate, a.rng)
        if not a.main_on:
            cur = np.zeros(n, dtype=np.float32)
        return {"data_type": "analog", "timestamp": index / a.rate, "interval": 1.0 / a.rate, "values": (cur.astype(np.float64) * 1e-6).tolist()}


class SimArc:
    type = "Arc"
    id = "sim-arc"

    def __init__(self, params: SimParams) -> None:
        self.name = "Simulated Otii Arc"
        self.scenario = SimScenario(params)
        self.rng = np.random.default_rng(int(params.seed) + 29)
        self.rate = 4000
        self.t_start: Optional[float] = None
        self.main_on = False
        self.voltage = 3.3
        self.max_current = 0.5
        self.range = "low"

    def add_to_project(self) -> None: ...
    def set_main_voltage(self, v): self.voltage = float(v)
    def get_main_voltage(self): return self.voltage
    def set_max_current(self, a): self.max_current = float(a)
    def get_max_current(self): return self.max_current
    def set_range(self, r): self.range = r
    def get_range(self): return self.range
    def set_main(self, on): self.main_on = bool(on)
    def get_main(self): return self.main_on
    def enable_channel(self, channel, enable): ...
    def set_channel_samplerate(self, channel, rate): self.rate = int(rate)


class _SimProject:
    def __init__(self, arc: SimArc) -> None:
        self.arc = arc
        self.rec: Optional[_SimRecording] = None

    def start_recording(self) -> None:
        self.arc.t_start = time.perf_counter()
        self.rec = _SimRecording(self.arc)

    def stop_recording(self) -> None:
        self.arc.t_start = None

    def get_last_recording(self):
        return self.rec


class SimOtii:
    def __init__(self, params: SimParams) -> None:
        self.arc = SimArc(params)
        self.project = _SimProject(self.arc)

    def get_devices(self, timeout: int = 10, devicefilter=None):
        return [self.arc]

    def get_active_project(self):
        return self.project


class _SimClient:
    """Stands in for ``otii_tcp_client.otii_client`` when the source is simulated."""

    def __init__(self, params: SimParams) -> None:
        self.params = params

    def OtiiClient(self):
        return self

    def connect(self, **kwargs):
        return SimOtii(self.params)


def make_otii_transport(spec: SourceSpec):
    """A transport for an Otii source: the simulated Otii, the Otii application's TCP client, or a direct (native) transport.

    ``otii_direct`` is imported lazily so the application path and the simulator never need the native modules."""
    if spec.simulated:
        return OtiiTransport(spec.otii(), client_module=_SimClient(spec.sim_params()))
    if spec.otii().connection == "app":
        return OtiiTransport(spec.otii())
    from .otii_direct import make_native_transport
    return make_native_transport(spec)
