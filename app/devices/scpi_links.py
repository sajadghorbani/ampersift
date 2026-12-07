"""Text links to bench instruments: serial lines, a TCP socket, VISA, HTTP, and a simulated base class.

A link carries one command per call: ``write`` sends, ``query`` sends and returns the reply line. Drivers (``instruments.py``,
``korad.py``, ``keithley.py``, ``attenuator.py``) sit on top of them and never touch a port themselves.
"""
from __future__ import annotations

import http.client
import math
import random
import socket
import time
from typing import Optional

from ..core.errors import DeviceDisconnected, DeviceOpenError, DeviceProtocolError

try:  # pragma: no cover - import guard
    import serial
    SerialException = serial.SerialException
except Exception:  # pragma: no cover
    serial = None

    class SerialException(Exception):
        pass


def parse_number(text: str) -> float:
    """A reading as float; an unreadable or overload value (instruments report huge numbers) is NaN."""
    try:
        v = float(text.strip().split(",")[0])
    except ValueError:
        return math.nan
    return math.nan if abs(v) > 1e30 else v


def parse_bool(text: str) -> bool:
    return text.strip().upper() in ("1", "ON", "TRUE")


class SerialScpi:
    """Text lines over a serial port: commands end with LF, replies are read up to LF."""

    def __init__(self, port: str, baudrate: int = 115200, timeout_s: float = 1.5) -> None:
        self.port, self.baudrate, self.timeout_s = port, int(baudrate), timeout_s
        self.ser = None

    def open(self) -> None:
        if serial is None:
            raise DeviceOpenError("pyserial is not installed", hint="pip install pyserial")
        if not self.port:
            raise DeviceOpenError("No serial port is set", hint="Choose the instrument's COM port in its settings.")
        try:
            self.ser = serial.Serial(port=self.port, baudrate=self.baudrate, bytesize=8, parity="N", stopbits=1,
                                     timeout=self.timeout_s, write_timeout=1.0)
        except (SerialException, OSError, ValueError) as exc:
            raise DeviceOpenError(f"Cannot open {self.port}: {exc}",
                                  hint="The port may be used by another program (the instrument's PC software), or the "
                                       "instrument is unplugged or switched off.")

    def write(self, cmd: str) -> None:
        try:
            self.ser.write(cmd.encode("ascii") + b"\n")
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial write failed: {exc}", hint="The instrument was unplugged or switched off.")

    def query(self, cmd: str) -> str:
        try:
            self.ser.reset_input_buffer()
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial port failed: {exc}", hint="The instrument was unplugged or switched off.")
        self.write(cmd)
        try:
            line = self.ser.readline()
        except (SerialException, OSError, AttributeError, TypeError) as exc:
            raise DeviceDisconnected(f"Serial read failed: {exc}", hint="The instrument was unplugged or switched off.")
        if not line.endswith(b"\n"):
            raise DeviceProtocolError(f"No answer to {cmd!r} within {self.timeout_s:.1f} s",
                                      hint="Check the cable, the baud rate and that the instrument is in remote mode.")
        return line.decode("ascii", errors="replace").strip()

    def close(self) -> None:
        ser, self.ser = self.ser, None
        if ser is not None:
            try:
                ser.close()
            except Exception:
                pass


class TcpScpi:
    """SCPI over a raw TCP socket (Keithley DMM6500: port 5025): commands end with LF, replies are read up to LF."""

    def __init__(self, host: str, port: int = 5025, timeout_s: float = 3.0) -> None:
        self.host, self.port, self.timeout_s = host, int(port), timeout_s
        self.sock: Optional[socket.socket] = None
        self._buf = b""

    def open(self) -> None:
        if not self.host:
            raise DeviceOpenError("No network address is set", hint="Enter the instrument's IP address in its settings.")
        try:
            self.sock = socket.create_connection((self.host, self.port), timeout=self.timeout_s)
            self.sock.settimeout(self.timeout_s)
        except OSError as exc:
            self.sock = None
            raise DeviceOpenError(f"Cannot connect to {self.host}:{self.port}: {exc}",
                                  hint="Check the address, the network cable and that the instrument's LAN port is enabled.")
        self._buf = b""

    def write(self, cmd: str) -> None:
        try:
            self.sock.sendall(cmd.encode("ascii") + b"\n")
        except (OSError, AttributeError) as exc:
            raise DeviceDisconnected(f"Network write failed: {exc}", hint="The instrument was switched off or the cable pulled.")

    def _discard_pending(self) -> None:
        """Drop bytes still in the socket (the late answer of an earlier, timed-out query) so they are not read as this answer."""
        s = self.sock
        if s is None:
            return
        try:
            s.settimeout(0.0)
            while s.recv(4096):
                pass
        except (BlockingIOError, InterruptedError, socket.timeout):
            pass
        except (OSError, AttributeError):
            pass                                   # a dead socket is reported by the write / read that follows
        finally:
            try:
                s.settimeout(self.timeout_s)
            except (OSError, AttributeError):
                pass

    def query(self, cmd: str) -> str:
        self._buf = b""
        self._discard_pending()
        self.write(cmd)
        try:
            while b"\n" not in self._buf:
                chunk = self.sock.recv(4096)
                if not chunk:
                    raise DeviceDisconnected("The instrument closed the connection", hint="It may have been switched off.")
                self._buf += chunk
        except socket.timeout:
            raise DeviceProtocolError(f"No answer to {cmd!r} within {self.timeout_s:.1f} s",
                                      hint="Check that the instrument accepts SCPI commands on this port.")
        except OSError as exc:
            raise DeviceDisconnected(f"Network read failed: {exc}", hint="The instrument was switched off or the cable pulled.")
        line, _, self._buf = self._buf.partition(b"\n")
        return line.decode("ascii", errors="replace").strip()

    def close(self) -> None:
        s, self.sock = self.sock, None
        if s is not None:
            try:
                s.close()
            except Exception:
                pass


class VisaScpi:
    """SCPI through a VISA resource (USB-TMC or LAN VXI-11) with ``pyvisa``: ``USB0::0x05E6::0x6500::<serial>::INSTR``."""

    def __init__(self, resource: str, timeout_ms: int = 3000, module=None) -> None:
        self.resource, self.timeout_ms = resource, int(timeout_ms)
        self._module = module
        self._rm = None
        self.inst = None

    def open(self) -> None:
        if not self.resource:
            raise DeviceOpenError("No VISA resource is set", hint="Enter the resource string, e.g. USB0::0x05E6::0x6500::SERIAL::INSTR.")
        try:
            pyvisa = self._module
            if pyvisa is None:
                import pyvisa
            self._rm = pyvisa.ResourceManager()
            self.inst = self._rm.open_resource(self.resource)
            self.inst.timeout = self.timeout_ms
            self.inst.read_termination = "\n"
            self.inst.write_termination = "\n"
        except ImportError as exc:
            raise DeviceOpenError(f"pyvisa is not installed ({exc})", hint="pip install pyvisa pyvisa-py (and libusb for USB-TMC), or NI-VISA.")
        except Exception as exc:
            self.close()
            raise DeviceOpenError(f"Cannot open {self.resource}: {exc}", hint="List the resources with pyvisa's ResourceManager().list_resources().")

    def write(self, cmd: str) -> None:
        try:
            self.inst.write(cmd)
        except Exception as exc:
            raise DeviceDisconnected(f"VISA write failed: {exc}", hint="The instrument was unplugged or switched off.")

    def query(self, cmd: str) -> str:
        try:
            return str(self.inst.query(cmd)).strip()
        except Exception as exc:
            raise DeviceProtocolError(f"No answer to {cmd!r}: {exc}", hint="Check the connection and that the instrument is in SCPI mode.")

    def close(self) -> None:
        inst, rm, self.inst, self._rm = self.inst, self._rm, None, None
        for obj in (inst, rm):
            try:
                if obj is not None:
                    obj.close()
            except Exception:
                pass


class HttpLink:
    """Commands as HTTP GET requests, the answer is the response body: ``http://<host>/:ATT?`` (Mini-Circuits attenuators)."""

    def __init__(self, host: str, port: int = 80, timeout_s: float = 3.0) -> None:
        self.host, self.port, self.timeout_s = host, int(port), timeout_s
        self._open = False

    def open(self) -> None:
        if not self.host:
            raise DeviceOpenError("No network address is set", hint="Enter the device's IP address in its settings.")
        self._open = True

    def query(self, cmd: str) -> str:
        conn = http.client.HTTPConnection(self.host, self.port, timeout=self.timeout_s)
        try:
            conn.request("GET", "/" + cmd)
            resp = conn.getresponse()
            body = resp.read().decode("ascii", errors="replace").strip()
            if resp.status != 200:
                raise DeviceProtocolError(f"{self.host} answered HTTP {resp.status} to {cmd!r}",
                                          hint="Check that the device is a Mini-Circuits attenuator and that no password is required.")
            return body
        except (OSError, http.client.HTTPException) as exc:
            if not self._open:
                raise DeviceOpenError(f"Cannot reach {self.host}:{self.port}: {exc}",
                                      hint="Check the address and the network cable (the device's own IP, default 192.168.1.x).")
            raise DeviceDisconnected(f"Network request failed: {exc}", hint="The device was switched off or the cable pulled.")
        finally:
            conn.close()

    def write(self, cmd: str) -> None:
        self.query(cmd)

    def close(self) -> None:
        self._open = False


class SimLink:
    """A link that interprets the instrument's lines itself. ``write`` ignores replies; ``query`` returns them."""

    def __init__(self, seed: int = 1) -> None:
        self.rng = random.Random(seed)
        self.opened = False
        self.t0 = time.monotonic()
        self.fail_after: Optional[int] = None         # tests: raise DeviceDisconnected after this many queries
        self.queries = 0

    def open(self) -> None:
        self.opened = True

    def close(self) -> None:
        self.opened = False

    def write(self, cmd: str) -> None:
        self._exec(cmd.strip())

    def query(self, cmd: str) -> str:
        self.queries += 1
        if self.fail_after is not None and self.queries > self.fail_after:
            raise DeviceDisconnected("simulated unplug")
        reply = self._exec(cmd.strip())
        if reply is None:
            raise DeviceProtocolError(f"No answer to {cmd!r}")
        return reply

    def _exec(self, cmd: str) -> Optional[str]:               # pragma: no cover - overridden
        raise NotImplementedError
