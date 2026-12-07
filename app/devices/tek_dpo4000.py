"""Tektronix DPO4034 (MSO / DPO4000 series) oscilloscope through PyVISA, USB (USBTMC) or Ethernet (VXI-11).

Commands and data formats follow the MSO4000 / DPO4000 Series Programmer Manual (077-0248-01): ``*IDN?``, ``SELect:CH<x>``,
``CH<x>:SCAle / POSition / COUPling / BANdwidth / PRObe:GAIN``, ``HORizontal:RECOrdlength / SCAle / POSition / SAMPLERate``,
``ACQuire:MODe / NUMAVg / STATE / STOPAfter / NUMACq?``, ``TRIGger:A:...``, ``DATa:SOUrce / STARt / STOP / ENCdg``,
``WFMOutpre:BYT_Nr / XINcr / XZEro / YMUlt / YOFf / YZEro / NR_Pt / PT_Fmt`` and the binary ``CURVe?``, ``MEASUrement:IMMed:...``,
``AUTOSet``, ``*ESR?`` / ``ALLEv?``. Responses are requested without headers (``HEADer OFF``). A waveform value in volts is

    ``(code - YOFf) * YMUlt + YZEro``          sample ``n`` (1 ... N) is at     ``XZEro + XINcr * (n - 1)`` seconds from the trigger,

so the trigger point is at index ``-XZEro / XINcr``. Waveforms are transferred in binary (``DATa:ENCdg SRIbinary``: signed, least
significant byte first, so NumPy reads them directly) with one byte per point, or two in the averaging / hi-res modes that have the
extra bits; records of up to 10 M points are read in large chunks with a timeout that grows with their size.

The application's frame model is 10 horizontal divisions of ``record_length`` points around the trigger point and 10 vertical
divisions per channel (the DPO4000's ADC spans +-5 divisions): ``range_v`` is ten times the scale per division at the probe tip, the
channel ``offset`` is the screen position (``CH<x>:POSition = (offset - 0.5) * 10`` divisions) and the horizontal trigger position
is ``HORizontal:POSition`` in percent. The scope rounds what it is told (scale steps, the timebase limit set by the record length,
what its probe is); ``effective`` holds what it really has after ``apply`` and the worker adopts it.

Written from the manual and tested against a simulated instrument (``tests/tek_fake.py``); it has not been run on a real DPO4034.
"""
from __future__ import annotations

import re
import sys
import time
from typing import Dict, List, Optional, Tuple

import numpy as np

from ..core.clock import SessionClock
from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError
from .scope import ScopeFrame
from .specs import SCOPE_DIVS_X, SCOPE_MODELS, ScopeParams, ScopeSettings

TEK_VENDOR_ID = 0x0699
VISA_TIMEOUT_ERROR = -1073807339                      # VI_ERROR_TMO
INVALID_MEASUREMENT = 9.0e37                          # the scope answers 9.9E37 when a measurement cannot be made
MIN_TIMEOUT_S = 10.0
TRANSFER_BYTES_PER_S = 400e3                          # a conservative USBTMC / VXI-11 rate for sizing the timeout of a long record
CHUNK_BYTES = 1 << 20
ESR_ERRORS = 0x3C                                     # command, execution, device-dependent and query errors
# Measured on a real DPO4034 over Ethernet (docs/protocols/tektronix-dpo4034.md, "Speed"): every WFMOutpre query costs 29 ms in the scope (the 7-part
# preamble 192 ms per channel), *ESR? 22 ms, a normal query 2.5 ms, 10 000 points of CURVe? 44 ms at best. So a frame reads the header only
# when something it depends on changed, is read once, and looks at the event queue about once a second.
PREAMBLE_QUERY = "WFMOutpre:XINcr?;XZEro?;YMUlt?;YOFf?;YZEro?;NR_Pt?;PT_Fmt?"
SLOW_TRANSFER_S = 0.03                                # a frame that took longer than this to read is not read again to make its channels coherent
ERROR_CHECK_S = 1.0                                   # seconds between looks at the event queue while frames are read

INSTALL_HINT = ("Install PyVISA and a VISA backend: pip install pyvisa pyvisa-py (and pyusb with a libusb library for USB), or install "
                "NI-VISA / Keysight IO Libraries.")
CONNECT_HINT = ("Connect the scope by USB (USBTMC) or Ethernet and switch it on. In the settings give its IP address (Ethernet) or its "
                "VISA resource (for example USB0::0x0699::0x0410::C000000::INSTR or TCPIP0::192.168.1.20::INSTR), or leave both empty to "
                "use the first Tektronix DPO4000 that VISA lists (a scope on Ethernet is only found by its address). Close TekVISA's "
                "OpenChoice or other programs that hold the scope.")
LAN_RESOURCE = re.compile(r"^\s*TCPIP\d*::([^:\s]+)::INSTR\s*$", re.IGNORECASE)      # TCPIP0::10.16.0.76::INSTR (VXI-11)

COUPLING = {"DC": "DC", "AC": "AC", "GND": "GND"}
BANDWIDTH = {"full": "FULl", "250m": "TWOfifty", "20m": "TWEnty"}
ACQ_MODES = {"sample": "SAMple", "peak": "PEAKdetect", "hires": "HIRes", "average": "AVErage", "envelope": "ENVelope"}
ACQ_BACK = {"SAMPLE": "sample", "PEAKDETECT": "peak", "HIRES": "hires", "AVERAGE": "average", "ENVELOPE": "envelope"}
MEASUREMENTS = {"freq": "FREQuency", "period": "PERIod", "pk2pk": "PK2Pk", "amplitude": "AMPlitude", "mean": "MEAN", "rms": "RMS",
                "max": "MAXimum", "min": "MINImum", "high": "HIGH", "low": "LOW", "rise": "RISe", "fall": "FALL", "pwidth": "PWIdth",
                "nwidth": "NWIdth", "pduty": "PDUty", "nduty": "NDUty", "povershoot": "POVershoot", "novershoot": "NOVershoot",
                "cmean": "CMEan", "crms": "CRMs"}
WIDTH_WHEN = {">": "MOREthan", "<": "LESSthan", "=": "EQual"}
SLOPE_WHEN = {">": "SLOWer", "<": "FASTer", "=": "EQual"}


def _num(text: str) -> float:
    return float(str(text).strip().strip('"').split()[-1])


def _is_timeout(exc: Exception) -> bool:
    return getattr(exc, "error_code", None) == VISA_TIMEOUT_ERROR or "timeout" in str(exc).lower() or "timed out" in str(exc).lower()


def parse_idn(idn: str) -> Dict[str, str]:
    """``TEKTRONIX,DPO4034,SN123456789,CF:91.1CT FV:v1.00000`` -> manufacturer, model, serial, firmware."""
    parts = [p.strip() for p in str(idn).strip().split(",")]
    fw = parts[3] if len(parts) > 3 else ""
    m = re.search(r"FV:\s*(\S+)", fw)
    return {"manufacturer": parts[0] if parts else "", "model": parts[1] if len(parts) > 1 else "", "serial": parts[2] if len(parts) > 2 else "",
            "firmware": m.group(1) if m else fw}


def is_tek_4000(idn: str) -> bool:
    d = parse_idn(idn)
    return "TEKTRONIX" in d["manufacturer"].upper() and re.match(r"(DPO|MSO)4\d{3}", d["model"].upper()) is not None


def lan_resource(host: str) -> str:
    """The VISA resource of a scope on Ethernet: ``lan_resource("10.16.0.76")`` -> ``TCPIP0::10.16.0.76::INSTR`` (a text that already is a
    resource string is kept; empty stays empty)."""
    host = str(host).strip()
    return host if not host or "::" in host else f"TCPIP0::{host}::INSTR"


def lan_host(resource: str) -> str:
    """The address in a ``TCPIP0::<host>::INSTR`` resource ("" for any other resource)."""
    m = LAN_RESOURCE.match(str(resource))
    return m.group(1) if m else ""


def _pyvisa(module=None):
    if module is not None:
        return module
    try:
        import pyvisa
    except ImportError as exc:
        raise DeviceOpenError(f"PyVISA is not installed ({exc})", hint=INSTALL_HINT)
    return pyvisa


def _manager(pyvisa):
    try:
        return pyvisa.ResourceManager()
    except Exception as first:
        try:
            return pyvisa.ResourceManager("@py")                     # pyvisa-py when no vendor VISA library is installed
        except Exception:
            raise DeviceOpenError(f"No VISA backend is available ({first})", hint=INSTALL_HINT)


def list_resources(module=None, probe: bool = True, timeout_ms: int = 2000) -> List[Tuple[str, str]]:
    """The VISA instrument resources (USB and LAN ``INSTR``) with, when ``probe`` is set, their ``*IDN?`` answer ("" when they do not
    answer): what the settings dialog offers and what the auto-detection of the driver looks through."""
    pv = _pyvisa(module)
    rm = _manager(pv)
    out: List[Tuple[str, str]] = []
    try:
        names = [n for n in rm.list_resources() if str(n).upper().startswith(("USB", "TCPIP")) and str(n).upper().endswith("INSTR")]
        names.sort(key=lambda n: (0 if f"0x{TEK_VENDOR_ID:04X}" in str(n).upper() or "0X0699" in str(n).upper() else 1, str(n)))
        for name in names:
            idn = ""
            if probe:
                inst = None
                try:
                    inst = rm.open_resource(name)
                    inst.timeout = timeout_ms
                    inst.read_termination = "\n"
                    inst.write_termination = "\n"
                    idn = str(inst.query("*IDN?")).strip()
                except Exception:
                    idn = ""
                finally:
                    if inst is not None:
                        try:
                            inst.close()
                        except Exception:
                            pass
            out.append((str(name), idn))
    finally:
        try:
            rm.close()
        except Exception:
            pass
    return out


def quick_ack(inst) -> bool:
    """Ask Windows to acknowledge the data of a VXI-11 (Ethernet) connection at once (``SIO_TCP_SET_ACK_FREQUENCY`` = 1). The scope sends a
    waveform in 4 kB pieces and waits for the acknowledgement of one before the next; Windows delays it by up to 40 ms, which made 10 000 points
    take 94 ms instead of 44 ms on a real DPO4034. Only pyvisa-py exposes the socket; with a vendor VISA library, USB or another system this
    does nothing. True when it was set."""
    if sys.platform != "win32":
        return False
    try:
        import ctypes
        import socket
        core = inst.visalib.sessions[inst.session].interface
        sock = getattr(core, "sock", None)
        if not isinstance(sock, socket.socket):
            return False
        value, returned = ctypes.c_int(1), ctypes.c_ulong(0)
        rc = ctypes.windll.ws2_32.WSAIoctl(ctypes.c_size_t(sock.fileno()), 0x98000017, ctypes.byref(value), 4, None, 0,
                                           ctypes.byref(returned), None, None)
        return rc == 0
    except Exception:
        return False


def identify(resource: str, module=None, timeout_ms: int = 5000) -> str:
    """What the instrument at one VISA resource answers to ``*IDN?`` - the settings dialog's *Test* button; nothing else is sent. Raises
    ``DeviceOpenError`` (with the reason and a hint) when VISA is missing, the resource cannot be opened or nothing answers."""
    resource = str(resource).strip()
    if not resource:
        raise DeviceOpenError("No VISA resource or IP address is set", hint=CONNECT_HINT)
    rm = _manager(_pyvisa(module))
    inst = None
    try:
        try:
            inst = rm.open_resource(resource)
        except Exception as exc:
            raise DeviceOpenError(f"Cannot open {resource}: {exc}", hint=CONNECT_HINT)
        inst.timeout = timeout_ms
        inst.read_termination = "\n"
        inst.write_termination = "\n"
        try:
            return str(inst.query("*IDN?")).strip()
        except Exception as exc:
            raise DeviceOpenError(f"{resource} does not answer *IDN?: {exc}", hint=CONNECT_HINT)
    finally:
        for closing in (inst, rm):
            try:
                if closing is not None:
                    closing.close()
            except Exception:
                pass


class TekDpo4000Device:
    """A Tektronix DPO4034 (or another MSO / DPO4000) through PyVISA. ``module`` is the ``pyvisa`` module (tests pass a simulated one)."""

    def __init__(self, params: ScopeParams, clock: Optional[SessionClock] = None, module=None) -> None:
        self.p = params
        self.clock = clock or SessionClock()
        self._module = module
        self._rm = None
        self.inst = None
        self.info: Dict[str, str] = {}
        self.settings = params.acquisition()
        self.effective: Optional[ScopeSettings] = None
        self.sample_rate = self.settings.sample_rate
        self._run = "run"
        self._last_n: Optional[int] = None
        self._timeout_ms = int(max(MIN_TIMEOUT_S, float(params.timeout_s or MIN_TIMEOUT_S)) * 1000)
        self._width = 1
        self._pre: Dict[str, Tuple[float, float, float, float, float, float, str]] = {}   # channel -> its waveform header (see _transfer)
        self._pre_key: Optional[str] = None             # what the headers were read under (timebase, scales, positions, record length, mode)
        self._xfer_key: Optional[Tuple[int, int]] = None    # (bytes per point, record length) as last written to DATa: / WFMOutpre:
        self._esr_at = 0.0
        self.quick_ack = False                          # immediate acknowledgements were set on the connection (see ``quick_ack``)

    def _reset_transfer(self) -> None:
        """Forget the cached waveform headers and transfer set-up: the settings were changed from here."""
        self._pre, self._pre_key, self._xfer_key = {}, None, None

    # ------------------------------------------------------------------ low level
    def _alive(self):
        if self.inst is None:
            raise DeviceDisconnected("the scope is not open")
        return self.inst

    def _gone(self, exc: Exception, what: str):
        raise DeviceDisconnected(f"{what} failed: {exc}", hint="The scope was switched off or unplugged, or another program took it. " + CONNECT_HINT)

    def write(self, cmd: str) -> None:
        inst = self._alive()
        try:
            inst.write(cmd)
        except Exception as exc:
            if _is_timeout(exc):
                raise DeviceProtocolError(f"the scope did not accept {cmd!r} in time", hint="Check the connection; a long waveform transfer may be running.")
            self._gone(exc, f"writing {cmd!r}")

    def query(self, cmd: str, timeout_ms: Optional[int] = None) -> str:
        inst = self._alive()
        old = inst.timeout
        try:
            if timeout_ms is not None:
                inst.timeout = timeout_ms
            return str(inst.query(cmd)).strip()
        except Exception as exc:
            if _is_timeout(exc):
                raise DeviceProtocolError(f"no answer to {cmd!r} (timeout)", hint="Check the connection and raise the timeout in the scope's settings.")
            self._gone(exc, f"querying {cmd!r}")
        finally:
            if timeout_ms is not None:
                try:
                    inst.timeout = old
                except Exception:
                    pass

    def _qf(self, cmd: str) -> float:
        text = self.query(cmd)
        try:
            return _num(text)
        except (ValueError, IndexError):
            raise DeviceProtocolError(f"unexpected answer to {cmd!r}: {text!r}")

    def errors(self) -> str:
        """Empty when the scope's event status register reports no error; else the queued event messages (which are removed)."""
        try:
            esr = int(self._qf("*ESR?"))
        except DeviceProtocolError:
            return ""
        if not esr & ESR_ERRORS:
            return ""
        text = self.query("ALLEv?")
        return re.sub(r"^ALLEV\s*", "", text).strip()

    def _opc(self, seconds: float = 30.0) -> None:
        self.query("*OPC?", timeout_ms=int(seconds * 1000))

    # ------------------------------------------------------------------ lifecycle
    def open(self) -> None:
        pv = _pyvisa(self._module)
        self._rm = _manager(pv)
        resource = (self.p.resource or "").strip()
        try:
            if resource:
                inst, idn = self._open_resource(resource)
            else:
                inst, idn, resource = self._detect()
        except DeviceOpenError:
            self._release()
            raise
        except Exception as exc:
            self._release()
            raise DeviceOpenError(f"Cannot open the scope: {exc}", hint=CONNECT_HINT)
        self.inst = inst
        ident = parse_idn(idn)
        if not is_tek_4000(idn):
            self.close()
            raise DeviceOpenError(f"{resource} is not a Tektronix DPO / MSO4000 (it answers {idn!r})", hint=CONNECT_HINT)
        model = ident["model"]
        kind = "USB (USBTMC)" if resource.upper().startswith("USB") else "Ethernet (VXI-11)" if resource.upper().startswith("TCPIP") else resource.split("::")[0]
        self.info = {"device": f"Tektronix {model}", "serial": ident["serial"], "firmware": ident["firmware"], "resource": resource,
                     "interface": kind, "idn": idn}
        if model.upper() != "DPO4034":
            self.info["warning"] = f"This is a {model}: the settings say {SCOPE_MODELS[self.p.model]['label']} (the command set is the same)"
        try:
            self.write("*CLS")
            self.write("HEADer OFF")
            self.write("VERBose ON")
            self.write("DATa:ENCdg SRIbinary")
            self.info["max_sample_rate"] = f"{self._qf('ACQuire:MAXSamplerate?'):g}"
            self.errors()
        except DeviceProtocolError as exc:
            self.close()
            raise DeviceOpenError(f"The scope does not answer as a DPO4000 should: {exc}", hint=CONNECT_HINT)
        except DeviceDisconnected as exc:
            self.close()
            raise DeviceOpenError(str(exc), hint=CONNECT_HINT)
        self._last_n = None
        self._reset_transfer()

    def _open_resource(self, resource: str):
        try:
            inst = self._rm.open_resource(resource)
        except Exception as exc:
            raise DeviceOpenError(f"Cannot open {resource}: {exc}", hint=CONNECT_HINT)
        self._configure(inst)
        try:
            idn = str(inst.query("*IDN?")).strip()
        except Exception as exc:
            try:
                inst.close()
            except Exception:
                pass
            raise DeviceOpenError(f"{resource} does not answer *IDN?: {exc}", hint=CONNECT_HINT)
        return inst, idn

    def _configure(self, inst) -> None:
        inst.timeout = self._timeout_ms
        inst.read_termination = "\n"
        inst.write_termination = "\n"
        try:
            inst.chunk_size = CHUNK_BYTES
        except Exception:
            pass
        self.quick_ack = quick_ack(inst)

    def _detect(self):
        try:
            names = [n for n in self._rm.list_resources() if str(n).upper().startswith(("USB", "TCPIP")) and str(n).upper().endswith("INSTR")]
        except Exception as exc:
            raise DeviceOpenError(f"VISA cannot list the instruments: {exc}", hint=INSTALL_HINT)
        names.sort(key=lambda n: (0 if "0X0699" in str(n).upper() else 1, str(n)))
        tried = []
        for name in names[:8]:
            try:
                inst = self._rm.open_resource(name)
            except Exception:
                tried.append(f"{name} (cannot open)")
                continue
            self._configure(inst)
            inst.timeout = 3000
            try:
                idn = str(inst.query("*IDN?")).strip()
            except Exception:
                tried.append(f"{name} (no answer)")
                try:
                    inst.close()
                except Exception:
                    pass
                continue
            if is_tek_4000(idn):
                inst.timeout = self._timeout_ms
                return inst, idn, str(name)
            tried.append(f"{name} ({parse_idn(idn)['model'] or 'unknown'})")
            try:
                inst.close()
            except Exception:
                pass
        found = ", ".join(tried) if tried else "no USB or LAN instruments"
        raise DeviceOpenError(f"No Tektronix DPO4000 found through VISA ({found})", hint=CONNECT_HINT)

    def _release(self) -> None:
        inst, rm, self.inst, self._rm = self.inst, self._rm, None, None
        for obj in (inst, rm):
            if obj is not None:
                try:
                    obj.close()
                except Exception:
                    pass

    def close(self) -> None:
        self._release()

    # ------------------------------------------------------------------ settings
    def _try(self, cmd: str) -> str:
        """Write a command that the scope may refuse; the error text it queued ("" when accepted)."""
        self.write(cmd)
        return self.errors()

    def apply(self, settings: ScopeSettings) -> None:
        self._alive()
        self._reset_transfer()
        s = self.settings = ScopeSettings.from_dict(dict(settings.to_dict(), model=self.p.model)).normalised()
        notes: List[str] = []
        self.errors()                                                  # start with an empty event queue
        for name in s.hw.channels:
            c = s.channels[name]
            self.write(f"SELect:{name} {'ON' if c.enabled else 'OFF'}")
            if not c.enabled:
                continue
            self.write(f"{name}:COUPling {COUPLING[c.coupling]}")
            self.write(f"{name}:BANdwidth {BANDWIDTH[c.bandwidth]}")
            self.write(f"{name}:INVert OFF")                          # the application inverts in software
            self._set_probe(name, float(c.probe), notes)
            self.write(f"{name}:SCAle {c.range_v / 10.0:.6g}")
            self.write(f"{name}:OFFSet 0")
            self.write(f"{name}:POSition {(c.offset - 0.5) * 10.0:.6g}")
        self.write(f"HORizontal:RECOrdlength {int(s.record_length)}")
        self.write(f"HORizontal:SCAle {s.time_per_div:.6g}")
        self.write("HORizontal:DELay:MODe OFF")
        self.write(f"HORizontal:POSition {s.trigger.position * 100.0:.6g}")
        self.write(f"ACQuire:MODe {ACQ_MODES[s.acq_mode]}")
        if s.acq_mode == "average":
            self.write(f"ACQuire:NUMAVg {int(s.averages)}")
        self._trigger(s)
        self._opc()
        err = self.errors()
        if err:
            raise DeviceProtocolError(f"the scope refused part of the settings: {err}", hint="Check the ranges: the scope limits the timebase by the record length.")
        self.effective = self._read_settings(s)
        self.sample_rate = self._qf("HORizontal:SAMPLERate?")
        self._width = 2 if s.acq_mode in ("hires", "average") else 1
        self.write(f"WFMOutpre:BYT_Nr {self._width}")
        self.write("DATa:STARt 1")
        self.write(f"DATa:STOP {int(self.effective.record_length)}")
        if notes:
            self.info["note"] = "; ".join(notes)
        else:
            self.info.pop("note", None)
        self.set_run_state(s.run_state)

    def _set_probe(self, name: str, ratio: float, notes: List[str]) -> None:
        """The attenuation of a probe without a coded identity is told to the scope as its gain (1 / ratio); a TekVPI probe reports its
        own and keeps it."""
        try:
            have = self._qf(f"{name}:PRObe:GAIN?")
        except DeviceProtocolError:
            return
        if have > 0 and abs(have * ratio - 1.0) < 1e-3:
            return
        err = self._try(f"{name}:PRObe:GAIN {1.0 / ratio:.6g}")
        if err:
            notes.append(f"{name}: the probe ratio is {1.0 / have if have > 0 else 1:g}x (the scope did not accept {ratio:g}x: {err.splitlines()[0][:60]})")

    def _trigger(self, s: ScopeSettings) -> None:
        tr = s.trigger
        pol = "POSitive" if tr.condition == "rise" else "NEGative"
        self.write(f"TRIGger:A:MODe {'AUTO' if tr.sweep == 'auto' else 'NORMal'}")
        if tr.mode == "edge":
            self.write("TRIGger:A:TYPe EDGe")
            self.write(f"TRIGger:A:EDGE:SOUrce {tr.source}")
            self.write(f"TRIGger:A:EDGE:SLOpe {'RISe' if tr.condition == 'rise' else 'FALL'}")
            self.write(f"TRIGger:A:LEVel:{tr.source} {tr.level:.6g}")
        elif tr.mode == "pulse":
            self.write("TRIGger:A:TYPe PULSe")
            self.write("TRIGger:A:PULse:CLAss WIDth")
            self.write(f"TRIGger:A:PULSEWidth:SOUrce {tr.source}")
            self.write(f"TRIGger:A:PULSEWidth:POLarity {pol}")
            self.write(f"TRIGger:A:PULSEWidth:WHEn {WIDTH_WHEN[tr.compare]}")
            self.write(f"TRIGger:A:PULSEWidth:WIDth {tr.width_s:.6g}")
            self.write(f"TRIGger:A:LEVel:{tr.source} {tr.level:.6g}")
        else:                                                            # slope: the rise / fall time between two thresholds
            self.write("TRIGger:A:TYPe PULSe")
            self.write("TRIGger:A:PULse:CLAss TRANsition")
            self.write(f"TRIGger:A:TRANsition:SOUrce {tr.source}")
            self.write(f"TRIGger:A:TRANsition:POLarity {pol}")
            self.write(f"TRIGger:A:TRANsition:WHEn {SLOPE_WHEN[tr.compare]}")
            self.write(f"TRIGger:A:TRANsition:DELTatime {tr.width_s:.6g}")
            self.write(f"TRIGger:A:UPPerthreshold:{tr.source} {max(tr.level, tr.level_low):.6g}")
            self.write(f"TRIGger:A:LOWerthreshold:{tr.source} {min(tr.level, tr.level_low):.6g}")
        self.write(f"TRIGger:A:HOLDoff:TIMe {tr.holdoff_s:.6g}")

    def _read_settings(self, base: ScopeSettings) -> ScopeSettings:
        """What the scope really has now, in the application's terms (``base`` supplies what the scope does not report)."""
        d = base.to_dict()
        for name in base.hw.channels:
            cd = d["channels"][name]
            cd["enabled"] = self.query(f"SELect:{name}?").upper() in ("1", "ON")
            if not cd["enabled"]:
                continue
            cd["coupling"] = self.query(f"{name}:COUPling?").upper().strip('"')
            gain = self._qf(f"{name}:PRObe:GAIN?")
            if gain > 0:
                cd["probe"] = round(1.0 / gain, 3)
            cd["range_v"] = self._qf(f"{name}:SCAle?") * 10.0
            cd["offset"] = 0.5 + self._qf(f"{name}:POSition?") / 10.0
            bw = self.query(f"{name}:BANdwidth?").upper()
            try:
                hz = float(bw)
                cd["bandwidth"] = "20m" if hz <= 25e6 else "250m" if hz <= 260e6 else "full"
            except ValueError:
                cd["bandwidth"] = "20m" if bw.startswith("TWE") else "250m" if bw.startswith("TWO") else "full"
        d["record_length"] = int(self._qf("HORizontal:RECOrdlength?"))
        d["timebase_s"] = self._qf("HORizontal:SCAle?") * SCOPE_DIVS_X
        mode = ACQ_BACK.get(self.query("ACQuire:MODe?").upper().strip('"'))
        if mode:
            d["acq_mode"] = mode
        d["averages"] = int(self._qf("ACQuire:NUMAVg?"))
        tr = d["trigger"]
        tr["position"] = min(1.0, max(0.0, self._qf("HORizontal:POSition?") / 100.0))
        ttype = self.query("TRIGger:A:TYPe?").upper().strip('"')
        if ttype.startswith("EDG"):
            tr["mode"] = "edge"
            tr["source"] = self.query("TRIGger:A:EDGE:SOUrce?").upper().strip('"')
            tr["condition"] = "rise" if self.query("TRIGger:A:EDGE:SLOpe?").upper().startswith("RIS") else "fall"
        elif ttype.startswith("PULS"):
            klass = self.query("TRIGger:A:PULse:CLAss?").upper().strip('"')
            if klass.startswith("TRAN"):
                tr["mode"] = "slope"
                tr["source"] = self.query("TRIGger:A:TRANsition:SOUrce?").upper().strip('"')
                tr["condition"] = "rise" if self.query("TRIGger:A:TRANsition:POLarity?").upper().startswith("POS") else "fall"
                tr["width_s"] = self._qf("TRIGger:A:TRANsition:DELTatime?")
            elif klass.startswith("WID"):
                tr["mode"] = "pulse"
                tr["source"] = self.query("TRIGger:A:PULSEWidth:SOUrce?").upper().strip('"')
                tr["condition"] = "rise" if self.query("TRIGger:A:PULSEWidth:POLarity?").upper().startswith("POS") else "fall"
                tr["width_s"] = self._qf("TRIGger:A:PULSEWidth:WIDth?")
        if tr["source"] in base.hw.channels:
            try:
                tr["level"] = self._qf(f"TRIGger:A:LEVel:{tr['source']}?")
            except DeviceProtocolError:
                pass
        tr["holdoff_s"] = self._qf("TRIGger:A:HOLDoff:TIMe?")
        return ScopeSettings.from_dict(d).normalised()

    def set_multi(self, state: str) -> None:
        raise DeviceProtocolError("the Tektronix DPO4034 has no MULTI port")

    # ------------------------------------------------------------------ run control
    def set_run_state(self, state: str) -> None:
        """"run": continuous acquisitions; "single": one sequence (armed, stops after it); "stop"."""
        self._alive()
        if state == "stop":
            self.write("ACQuire:STATE STOP")
        else:
            self.write(f"ACQuire:STOPAfter {'SEQuence' if state == 'single' else 'RUNSTop'}")
            self.write("ACQuire:STATE RUN")
        self._run = state
        self._last_n = None

    def force(self) -> None:
        self._alive()
        self.write("TRIGger FORCe")

    # ------------------------------------------------------------------ acquisition
    def _numacq(self) -> int:
        return int(self._qf("ACQuire:NUMACq?"))

    def acquire(self, timeout_s: float) -> Optional[ScopeFrame]:
        self._alive()
        if self._run == "stop":
            time.sleep(min(max(timeout_s, 0.0), 0.05))
            return None
        deadline = time.monotonic() + max(0.01, timeout_s)
        while True:
            n = self._numacq()
            if n > 0 and n != self._last_n:
                break
            if time.monotonic() >= deadline:
                return None
            time.sleep(0.02)
        t_seen = self.clock.now()
        t_read = time.monotonic()
        frame = self._transfer()
        # An acquisition that completed during a quick transfer is read again, so that all channels come from one acquisition; a slow transfer
        # (a long record, Ethernet) is not: it would be repeated every time, as a free-running scope always completes another meanwhile.
        if self._run == "run" and time.monotonic() - t_read < SLOW_TRANSFER_S:
            for _ in range(2):
                n2 = self._numacq()
                if n2 == n or n2 == 0:
                    break
                n = n2
                t_seen = self.clock.now()
                frame = self._transfer()
        self._last_n = n
        if frame is None:
            return None
        ok = self.query("TRIGger:STATE?").upper()
        frame.triggered = not ok.startswith("AUTO")
        rate = frame.sample_rate
        frame.t_ns = t_seen - int(round((frame.n - frame.trigger_index) * 1e9 / rate))
        return frame

    def _setup_key(self, names: List[str]) -> str:
        """Everything a waveform header depends on, in one cheap query (about 8 ms): while it is unchanged the headers read before still hold."""
        return self.query("HORizontal:SCAle?;POSition?;RECOrdlength?;DELay:MODe?;:ACQuire:MODe?"
                          + "".join(f";:{n}:SCAle?;POSition?;OFFSet?" for n in names))

    def _read_preamble(self) -> Tuple[float, float, float, float, float, float, str]:
        """The header of the waveform of the source set by ``DATa:SOUrce``: xinc, xzero, ymult, yoff, yzero, points, format."""
        pre = self.query(PREAMBLE_QUERY)
        fields = [f.strip() for f in pre.split(";")]
        if len(fields) < 7:
            raise DeviceProtocolError(f"unexpected waveform preamble {pre!r}")
        try:
            xinc, xzero, ymult, yoff, yzero, npt = (float(f) for f in fields[:6])
        except ValueError:
            raise DeviceProtocolError(f"unreadable waveform preamble {pre!r}")
        if xinc <= 0 or npt < 1:
            raise DeviceProtocolError(f"the scope sent a waveform preamble without points ({pre!r})", hint="Is the channel switched on and acquiring?")
        return xinc, xzero, ymult, yoff, yzero, npt, fields[6].strip('"').upper()

    def _transfer(self) -> Optional[ScopeFrame]:
        s = self.settings
        eff = self.effective or s
        names = [n for n in s.hw.channels if eff.channels[n].enabled]
        if not names:
            return None
        width = self._width
        record = int(eff.record_length)
        if self._xfer_key != (width, record):                          # (written when it changes: not three round trips per frame)
            self.write(f"WFMOutpre:BYT_Nr {width};:DATa:STARt 1;:DATa:STOP {record}")
            self._xfer_key = (width, record)
            self._pre, self._pre_key = {}, None                        # (the headers' point count follows DATa:STOP)
            self._esr_at = 0.0                                         # (and the event queue is looked at after a change)
        key = self._setup_key(names)
        if key != self._pre_key:                                       # the timebase, a scale, a position ... was changed: read the headers again
            self._pre, self._pre_key = {}, key
        chans: Dict[str, np.ndarray] = {}
        clipped: Dict[str, bool] = {}
        rate = 0.0
        trig = 0
        peak = False
        for name in names:
            self.write(f"DATa:SOUrce {name}")
            if name not in self._pre:
                self._pre[name] = self._read_preamble()
            xinc, xzero, ymult, yoff, yzero, npt, fmt = self._pre[name]
            count = int(npt) * (2 if fmt.startswith("ENV") else 1)
            raw = self._curve(count * width, width)
            if len(raw) != count:
                self._pre, self._pre_key = {}, None                    # (the headers may be out of date: read them again next time)
                raise DeviceProtocolError(f"{name}: {len(raw)} points arrived, {count} expected")
            y = (raw.astype(np.float32) - np.float32(yoff)) * np.float32(ymult) + np.float32(yzero)
            if fmt.startswith("ENV"):                                    # (max, min) pairs -> the application's (min, max) pairs
                y = y.reshape(-1, 2)[:, ::-1].reshape(-1).copy()
                peak = True
            chans[name] = y
            limit = 32767.0 if width == 2 else 127.0
            clipped[name] = bool(np.any(np.abs(raw.astype(np.float32)) >= 0.99 * limit))
            rate = 1.0 / xinc
            trig = int(round(-xzero / xinc)) if not peak else int(round(-xzero / xinc)) * 2
        n = max(len(v) for v in chans.values())
        trig = min(max(trig, 0), n - 1)
        if time.monotonic() - self._esr_at >= ERROR_CHECK_S:           # (a *ESR? costs 22 ms on the scope: about once a second is enough)
            self._esr_at = time.monotonic()
            err = self.errors()
            if err:
                self.info["last_error"] = err[:200]
        return ScopeFrame(t_ns=self.clock.now(), sample_rate=rate, trigger_index=trig, channels=chans, clipped=clipped, triggered=True, peak=peak)

    def _curve(self, nbytes: int, width: int) -> np.ndarray:
        """``CURVe?`` read as an IEEE 488.2 definite-length block: ``#<digits><length><data>``."""
        inst = self._alive()
        old = inst.timeout
        inst.timeout = int(max(self._timeout_ms, 10000 + nbytes / TRANSFER_BYTES_PER_S * 1000))
        try:
            self.write("CURVe?")
            data = inst.read_raw()
            if not data.startswith(b"#") or len(data) < 3 or not chr(data[1]).isdigit():
                raise DeviceProtocolError(f"the scope answered CURVe? without a data block ({data[:20]!r})")
            digits = int(chr(data[1]))
            length = int(data[2:2 + digits] or b"0")
            start = 2 + digits
            buf = bytearray(data[start:start + length])
            while len(buf) < length:
                more = inst.read_raw()
                if not more:
                    break
                buf += more[:length - len(buf)]
        except DeviceProtocolError:
            raise
        except Exception as exc:
            if _is_timeout(exc):
                raise DeviceProtocolError("the waveform transfer timed out", hint="Raise the timeout in the scope's settings or lower the record length.")
            self._gone(exc, "reading the waveform")
        finally:
            try:
                inst.timeout = old
            except Exception:
                pass
        if len(buf) < length:
            raise DeviceProtocolError(f"the waveform block is incomplete ({len(buf)} of {length} bytes)")
        return np.frombuffer(bytes(buf), dtype="<i2" if width == 2 else "<i1")

    def roll_read(self) -> Optional[ScopeFrame]:
        time.sleep(0.02)
        return None

    # ------------------------------------------------------------------ device actions
    def measure(self, source: str, kinds: List[str]) -> Dict[str, Tuple[Optional[float], str]]:
        """Measurements made by the scope on ``source`` ("CH1" ...): ``{kind: (value or None, unit)}``; None when the scope cannot make
        one (it answers 9.9E37)."""
        self._alive()
        if source not in self.settings.hw.channels:
            raise DeviceProtocolError(f"{source} is not an input of this scope")
        out: Dict[str, Tuple[Optional[float], str]] = {}
        self.write(f"MEASUrement:IMMed:SOUrce1 {source}")
        for kind in kinds:
            tek = MEASUREMENTS.get(kind)
            if tek is None:
                raise DeviceProtocolError(f"unknown measurement {kind!r} (one of {', '.join(MEASUREMENTS)})")
            self.write(f"MEASUrement:IMMed:TYPe {tek}")
            value = self._qf("MEASUrement:IMMed:VALue?")
            unit = self.query("MEASUrement:IMMed:UNIts?").strip().strip('"')
            out[kind] = (None if abs(value) >= INVALID_MEASUREMENT else value, unit)
        self.errors()
        return out

    def autoset(self) -> ScopeSettings:
        self._alive()
        self._reset_transfer()
        self.write("AUTOSet EXECute")
        self._opc(60.0)
        err = self.errors()
        if err:
            raise DeviceProtocolError(f"autoset failed: {err}")
        new = self._read_settings(self.settings)
        d = new.to_dict()
        d["trigger"]["sweep"] = "auto"
        d["run_state"] = "run"
        return ScopeSettings.from_dict(d).normalised()

    def calibrate(self) -> None:
        raise DeviceProtocolError("the signal path compensation of the DPO4034 is run from its front panel (Utility > Calibration)",
                                  hint="Disconnect the probes and use the scope's own menu.")

    def read_flash(self) -> bytes:
        raise DeviceProtocolError("the Tektronix DPO4034 has no calibration flash to back up")
