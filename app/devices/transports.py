"""Hardware transports: the only module that talks to ``ppk2_api`` and ``pyserial``.

Anything that changes when those libraries change is confined here; workers only
see ``open() / read_available() / close()`` plus a decoder.
"""
from __future__ import annotations

import time
from typing import Dict, Optional

import numpy as np

from ..core.clock import SessionClock
from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .ppk2_decode import Calibration, DecodeResult, Ppk2Decoder
from .sim import SimPpk2Transport, SimUartTransport
from .specs import (KIND_PPK2, KIND_UART, PPK2_SAMPLE_RATE_HZ, Ppk2Params, SourceSpec, UartParams)

try:  # pragma: no cover - import guard exercised on machines without pyserial
    import serial
    import serial.tools.list_ports as list_ports
    SerialException = serial.SerialException
except Exception:  # pragma: no cover
    serial = None
    list_ports = None

    class SerialException(Exception):
        pass


NORDIC_VID = 0x1915


def serial_ports() -> list:
    """[{device, description, vid, pid, serial_number, location}] for every serial port."""
    if list_ports is None:
        return []
    out = []
    for p in list_ports.comports():
        out.append({
            "device": p.device, "description": p.description or "", "vid": p.vid, "pid": p.pid,
            "serial_number": p.serial_number or "", "location": p.location or "", "hwid": p.hwid or "",
            "manufacturer": p.manufacturer or "", "product": p.product or "",
        })
    return sorted(out, key=lambda d: _port_sort_key(d["device"]))


def _port_sort_key(dev: str):
    digits = "".join(c for c in dev if c.isdigit())
    return (dev.rstrip("0123456789"), int(digits) if digits else 0)


def detect_ppk2() -> list:
    """Candidate PPK2 ports: those the library recognises plus Nordic-VID ports.

    ``PPK2_API.list_devices()`` matches on the USB description on Windows
    ("nRF Connect USB CDC ACM") and on the product string elsewhere.  A PPK2 may
    expose more than one CDC interface; we report every candidate (with its USB
    serial number and location) and let the user choose - we do not guess which
    interface carries the measurement stream.
    """
    lib_ports = set()
    try:
        from ppk2_api.ppk2_api import PPK2_API
        lib_ports = set(PPK2_API.list_devices())
    except Exception:
        pass
    cands = []
    for p in serial_ports():
        by_lib = p["device"] in lib_ports
        by_vid = p["vid"] == NORDIC_VID
        if by_lib or by_vid:
            p = dict(p, matched_by="ppk2_api" if by_lib else "nordic-vid")
            cands.append(p)
    return cands


def detect_uart_ports() -> list:
    """Serial ports that could be a target UART: every port except the PPK2's own interfaces (Nordic VID).

    Nothing is opened (opening a port can reset some adapters / boards); each entry carries a ``note`` for ports that
    are usually not what you want (Bluetooth virtual ports) so the user can choose.
    """
    out, seen = [], {}
    for p in serial_ports():
        if p["vid"] == NORDIC_VID:
            continue
        if p["device"] in seen:                       # Windows can list one COM name twice (USB + Bluetooth entry)
            if p["vid"] is not None and out[seen[p["device"]]]["vid"] is None:
                out[seen[p["device"]]] = dict(p, note="")
            continue
        seen[p["device"]] = len(out)
        desc = (p.get("description") or "").lower()
        note = ""
        if "bluetooth" in desc:
            note = "Bluetooth virtual port - usually not a target UART"
        elif p["vid"] is None and not p.get("serial_number"):
            note = "no USB identity (virtual or on-board port)"
        out.append(dict(p, note=note))
    return out


class StockLibDecoder:
    """Decoder that delegates to ``PPK2_API.get_samples`` (slower; the reference implementation)."""

    counter_status = "unavailable"

    def __init__(self, api) -> None:
        self.api = api

    def decode(self, buf) -> DecodeResult:
        if len(buf) == 0:
            return DecodeResult(np.empty(0, np.float32), np.empty(0, np.uint8), np.empty(0, np.uint8))
        samples, bits = self.api.get_samples(bytes(buf))     # never call with an empty buffer (phantom sample)
        cur = np.asarray(samples, dtype=np.float64).astype(np.float32)
        lg = np.asarray(bits, dtype=np.uint8)
        if len(lg) != len(cur):
            lg = np.zeros(len(cur), dtype=np.uint8)
        return DecodeResult(cur, lg, np.zeros(len(cur), np.uint8))


class Ppk2Transport:
    """A real PPK2 behind ``ppk2_api.PPK2_API``."""

    has_logic = True
    sample_rate_hz = PPK2_SAMPLE_RATE_HZ

    def __init__(self, params: Ppk2Params) -> None:
        self.params = params
        self.api = None
        self.info: Dict[str, str] = {}
        self.cal: Optional[Calibration] = None      # calibration read from the device (kept after close)
        self._decoder = None

    def open(self) -> None:
        p = self.params
        if serial is None:
            raise DeviceOpenError("pyserial is not installed", hint="pip install pyserial")
        try:
            from ppk2_api.ppk2_api import PPK2_API
        except Exception as exc:
            raise DeviceOpenError(f"ppk2-api-python could not be imported: {exc}",
                                  hint="pip install ppk2-api  (tested with 0.9.2)")
        if not p.port:
            raise DeviceOpenError("No serial port selected for this PPK2",
                                  hint="Use 'Detect PPK2' or choose the port in the device settings.")
        try:
            api = PPK2_API(p.port, timeout=1, write_timeout=1)
        except (SerialException, OSError, ValueError) as exc:
            raise DeviceOpenError(
                f"Cannot open {p.port}: {exc}",
                hint="Close nRF Connect Power Profiler or any other program using the port, check the USB cable, "
                     "and make sure the selected port is the PPK2's data port.")
        try:
            self._configure(api)
        except Exception:
            self._safe_close(api)
            raise
        try:                                  # a large driver queue rides out UI stalls (no samples lost in the OS buffer)
            api.ser.set_buffer_size(rx_size=1 << 20, tx_size=1 << 12)
        except Exception:
            pass
        self.api = api

    @staticmethod
    def _drain(api, quiet_s: float = 0.15, limit_s: float = 2.0) -> None:
        """Discard whatever a previous session left streaming until the line has been quiet for ``quiet_s``."""
        end, last = time.time() + limit_s, time.time()
        while time.time() < end and time.time() - last < quiet_s:
            try:
                n = api.ser.in_waiting
                if n:
                    api.ser.read(n)
                    last = time.time()
                else:
                    time.sleep(0.01)
            except Exception:
                break
        try:
            api.ser.reset_input_buffer()
        except Exception:
            pass

    def _configure(self, api) -> None:
        p = self.params
        # A previous session may still be streaming; calibration metadata is parsed from text,
        # so stop and flush first or binary samples corrupt the parse.
        api.stop_measuring()
        time.sleep(0.15)
        self._drain(api)
        ok = None
        for _attempt in range(5):
            try:
                ok = api.get_modifiers()
            except (UnicodeDecodeError, SerialException):
                ok = None
            if ok:
                break
            api.stop_measuring()
            time.sleep(0.25)
            self._drain(api)
        if not ok:
            raise DeviceProtocolError(
                "The PPK2 did not return calibration data",
                hint="Unplug and re-plug the PPK2, and verify this is the right COM port. Measuring without "
                     "calibration would give wrong currents, so the connection was refused.")
        if p.mode == "source":
            api.use_source_meter()
            mv = max(800, min(5000, int(p.source_mv)))
            api.set_source_voltage(mv)
            if p.dut_power_on_start:
                api.toggle_DUT_power("ON")
        else:
            api.use_ampere_meter()
            api.set_source_voltage(max(800, min(5000, int(p.reference_mv))))
        api.start_measuring()
        mods = api.modifiers
        self.cal = Calibration.from_api(api)
        self.info = {
            "port": p.port, "mode": p.mode, "hw": str(mods.get("HW")), "calibrated": str(mods.get("Calibrated")),
        }
        if self.cal.substituted:
            self.info["calibration_defaults"] = ", ".join(self.cal.substituted)
        self._decoder = (StockLibDecoder(api) if p.decoder == "stock"
                         else Ppk2Decoder(self.cal, spike_filter=p.spike_filter))

    def make_decoder(self):
        if self._decoder is None:
            raise DeviceProtocolError("transport is not open")
        return self._decoder

    # ---- supply control (source mode only) - NOT exercised on real hardware by the test-suite
    def _need_source(self) -> None:
        if self.api is None:
            raise DeviceDisconnected("PPK2 is not connected")
        if self.params.mode != "source":
            raise DeviceProtocolError("the PPK2 is in ampere mode: it does not drive a supply voltage",
                                      hint="Switch the device to Source Voltage mode (Device Control ▸ Settings) first.")

    def set_source_voltage(self, mv: float) -> None:
        self._need_source()
        mv = int(round(mv))
        if not 800 <= mv <= 5000:
            raise DeviceProtocolError(f"{mv} mV is outside the PPK2 source range (800-5000 mV)")
        try:
            self.api.set_source_voltage(mv)
        except (SerialException, OSError) as exc:
            raise DeviceDisconnected(f"PPK2 write failed: {exc}")
        if self.cal is not None:
            self.cal.set_vdd(mv)                       # the decoder shares this object: later samples use the new voltage

    def set_dut_power(self, on: bool) -> None:
        self._need_source()
        try:
            self.api.toggle_DUT_power("ON" if on else "OFF")
        except (SerialException, OSError) as exc:
            raise DeviceDisconnected(f"PPK2 write failed: {exc}")

    def read_available(self) -> bytes:
        try:
            return self.api.get_data()
        except (SerialException, OSError, AttributeError) as exc:
            raise DeviceDisconnected(
                f"PPK2 read failed: {exc}",
                hint="The device was unplugged or reset. It will be reconnected automatically if auto-reconnect is on.")

    def close(self) -> None:
        api, self.api = self.api, None
        if api is None:
            return
        try:
            api.stop_measuring()
        except Exception:
            pass
        if self.params.mode == "source" and self.params.dut_power_on_stop == "off":
            try:
                api.toggle_DUT_power("OFF")
            except Exception:
                pass
        self._safe_close(api)

    @staticmethod
    def _safe_close(api) -> None:
        try:
            if api.ser is not None:
                api.ser.close()
        except Exception:
            pass


class SerialTransport:
    """A UART via pyserial."""

    def __init__(self, params: UartParams) -> None:
        self.params = params
        self.ser = None
        self.bits_per_char = params.bits_per_char

    def open(self) -> None:
        p = self.params
        if serial is None:
            raise DeviceOpenError("pyserial is not installed", hint="pip install pyserial")
        if not p.port:
            raise DeviceOpenError("No serial port selected for this UART", hint="Choose a COM port in the settings.")
        parity = {"N": serial.PARITY_NONE, "E": serial.PARITY_EVEN, "O": serial.PARITY_ODD,
                  "M": serial.PARITY_MARK, "S": serial.PARITY_SPACE}.get(p.parity.upper())
        stop = {1.0: serial.STOPBITS_ONE, 1.5: serial.STOPBITS_ONE_POINT_FIVE, 2.0: serial.STOPBITS_TWO}.get(float(p.stopbits))
        size = {5: serial.FIVEBITS, 6: serial.SIXBITS, 7: serial.SEVENBITS, 8: serial.EIGHTBITS}.get(int(p.bytesize))
        if parity is None or stop is None or size is None:
            raise DeviceOpenError("Invalid serial settings", hint="Data bits 5-8, parity N/E/O/M/S, stop bits 1/1.5/2.")
        try:
            self.ser = serial.Serial(
                port=p.port, baudrate=int(p.baudrate), bytesize=size, parity=parity, stopbits=stop,
                timeout=0.02, write_timeout=1, xonxoff=p.xonxoff, rtscts=p.rtscts, dsrdtr=p.dsrdtr)
        except (SerialException, OSError, ValueError) as exc:
            raise DeviceOpenError(
                f"Cannot open {p.port}: {exc}",
                hint="The port may be used by another program (terminal, debugger), or the device is unplugged.")

    def read(self, timeout_s: float = 0.02) -> bytes:
        try:
            n = max(1, self.ser.in_waiting)
            return self.ser.read(n)
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(
                f"Serial read failed: {exc}",
                hint="The adapter was unplugged. It will be reconnected automatically if auto-reconnect is on.")

    def close(self) -> None:
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


def _plan_for(spec: SourceSpec):
    """One simulated fault plan per source spec, shared by every connection of that source."""
    from .sim import _FaultPlan
    plan = getattr(spec, "_fault_plan", None)
    if plan is None:
        plan = _FaultPlan(spec.sim_params().faults)
        object.__setattr__(spec, "_fault_plan", plan)
    return plan


def make_power_transport(spec: SourceSpec, clock: SessionClock):
    assert spec.kind == KIND_PPK2
    if spec.simulated:
        tr = SimPpk2Transport(spec.sim_params(), clock, spec.name, plan=_plan_for(spec))
        p = spec.ppk2()
        tr.configure_supply(p.mode == "source", p.source_mv, p.dut_power_on_start)
        return tr
    params = spec.ppk2()
    if params.isolate_reader and params.decoder != "stock":
        from .proc_reader import Ppk2ProcessTransport
        return Ppk2ProcessTransport(params)
    return Ppk2Transport(params)


def make_uart_transport(spec: SourceSpec, clock: SessionClock):
    assert spec.kind == KIND_UART
    if spec.simulated:
        return SimUartTransport(spec.sim_params(), clock, spec.name, plan=_plan_for(spec))
    return SerialTransport(spec.uart())
