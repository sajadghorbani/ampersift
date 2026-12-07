"""A simulated Hantek 6022 on a simulated USB bus, for testing ``app/devices/hantek6022.py`` end to end.

It models what the real chip does, as far as the published protocol says: a cold device answers only the FX2 boot request 0xA0 (RAM
load / read, CPUCS at 0xE600); releasing the reset with a firmware in RAM makes it leave the bus and return with the instrument's ids;
a running device accepts the vendor registers 0xE0 / 0xE1 (gain 1, 2, 5, 10), 0xE2 (a sample-rate code of its firmware family), 0xE3
(start / stop) and the EEPROM read 0xA2, stalls everything else, and streams two interleaved 8-bit channels on endpoint 0x86 at the
selected rate (real time, optionally faster with ``time_scale``). CH1 is a 1 kHz 0 - 3.3 V square wave, CH2 a 1 kHz sine of 0.9 V
amplitude. This checks the driver against its authors' understanding of the protocol; it cannot show that a real 6022 behaves so.
"""
from __future__ import annotations

import time
from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np

from app.devices.usbnative import (UsbAccessError, UsbBackend, UsbDevice, UsbInfo, UsbNoDevice, UsbStall, UsbTimeout, VENDOR_IN, VENDOR_OUT)

SPAN = {1: 10.0, 2: 5.0, 5: 2.0, 10: 1.0}                # gain register -> ADC span (V)
SIGROK_RAW = {16: 16e6, 8: 8e6, 4: 4e6, 1: 1e6, 50: 500e3, 20: 200e3, 10: 100e3}


def open_raw(code: int) -> Optional[float]:
    if 1 <= code <= 48:
        return code * 1e6
    if 102 <= code <= 160:
        return (code - 100) * 10e3
    return None


def make_hex(blocks: Sequence[Tuple[int, bytes]]) -> str:
    """Intel HEX text for (address, data) blocks (16 bytes per record) with correct checksums."""
    lines = []
    for addr, data in blocks:
        for off in range(0, len(data), 16):
            part = data[off:off + 16]
            rec = bytes([len(part), ((addr + off) >> 8) & 0xFF, (addr + off) & 0xFF, 0]) + part
            lines.append(":" + (rec + bytes([(-sum(rec)) & 0xFF])).hex().upper())
    lines.append(":00000001FF")
    return "\n".join(lines) + "\n"


class FakeHantek:
    def __init__(self, model: str = "hantek6022be", flavour: str = "sigrok", cold: bool = True, time_scale: float = 1.0,
                 sigrok_ids: bool = False, shorted: bool = False, driver: str = "WinUSB", firmware_ok: bool = True) -> None:
        pid = 0x6022 if model == "hantek6022be" else 0x602A
        self.model, self.flavour = model, flavour
        self.cold_ids = (0x04B4, pid)
        self.warm_ids = (0x1D50, 0x608E) if sigrok_ids else (0x04B5, pid)
        self.bcd = (0x0001 if model == "hantek6022be" else 0x0003) if sigrok_ids else 0x0100
        self.ids: Optional[Tuple[int, int]] = self.cold_ids if cold else self.warm_ids
        self.running_fw = not cold
        self.ram = bytearray(0x4000)
        self.cpucs = 0
        self.regs: Dict[int, int] = {0xE0: 1, 0xE1: 1, 0xE2: 1, 0xE3: 0}
        self.eeprom = bytes((i * 7) & 0xFF for i in range(256))
        self.renumber_at: Optional[float] = None
        self.log: List[tuple] = []
        self.unplugged = False
        self.time_scale = time_scale
        self.shorted = shorted
        self.driver = driver
        self.firmware_ok = firmware_ok
        self.t_origin = time.monotonic()
        self._t_start = 0.0
        self._delivered = 0
        self._phase = 0.0
        self.rng = np.random.default_rng(3)
        self.overruns = 0

    # ------------------------------------------------------------------ bus
    def present_ids(self) -> Optional[Tuple[int, int]]:
        if self.unplugged:
            return None
        if self.renumber_at is not None:
            if time.monotonic() < self.renumber_at:
                return None
            self.ids, self.running_fw, self.renumber_at = self.warm_ids, True, None
        return self.ids

    # ------------------------------------------------------------------ the chip
    def raw_rate(self) -> float:
        code = self.regs[0xE2]
        if self.flavour == "openhantek":
            r = open_raw(code)
        else:
            r = SIGROK_RAW.get(code)
        if r is None:
            raise UsbStall(f"unknown sample rate code {code}")
        return r

    def control_out(self, request: int, value: int, index: int, data: bytes) -> int:
        self.log.append(("out", request, value, index, bytes(data)))
        if self.unplugged:
            raise UsbNoDevice("unplugged")
        if request == 0xA0:
            if value == 0xE600:
                was, self.cpucs = self.cpucs, data[0]
                if was == 1 and self.cpucs == 0 and any(self.ram) and self.firmware_ok:
                    self.renumber_at = time.monotonic() + 0.25                 # leaves the bus, returns as the instrument
                    self.ids = None
                return len(data)
            if self.cpucs == 1 or not self.running_fw:
                if value + len(data) > len(self.ram):
                    raise UsbStall("address out of range")
                self.ram[value:value + len(data)] = data
                return len(data)
            raise UsbStall("the firmware does not take 0xA0")
        if not self.running_fw:
            raise UsbStall(f"request 0x{request:02X} before the firmware runs")
        if request in (0xE0, 0xE1):
            if data[0] not in SPAN:
                raise UsbStall("bad gain")
            self.regs[request] = data[0]
        elif request == 0xE2:
            self.regs[0xE2] = data[0]
            self.raw_rate()                                                    # a code the firmware does not know: stall
        elif request == 0xE3:
            self.regs[0xE3] = data[0]
            if data[0]:
                self._t_start, self._delivered = time.monotonic(), 0
                self._phase = time.monotonic() - self.t_origin
        elif request in (0xE4, 0xE5, 0xE6):
            self.regs[request] = data[0]
        else:
            raise UsbStall(f"unknown request 0x{request:02X}")
        return len(data)

    def control_in(self, request: int, value: int, index: int, length: int, request_type: int) -> bytes:
        self.log.append(("in", request, value, index, length))
        if self.unplugged:
            raise UsbNoDevice("unplugged")
        if request_type == 0x80 and request == 6:
            ids = self.ids or self.cold_ids
            d = bytes([18, 1, 0, 2, 0, 0, 0, 64, ids[0] & 0xFF, ids[0] >> 8, ids[1] & 0xFF, ids[1] >> 8, self.bcd & 0xFF, self.bcd >> 8, 1, 2, 3, 1])
            return d[:length]
        if request == 0xA0 and (self.cpucs == 1 or not self.running_fw):
            return bytes(self.ram[value:value + length])
        if request == 0xA2 and self.running_fw:
            return self.eeprom[value:value + length]
        raise UsbStall(f"unknown request 0x{request:02X}")

    def synth(self, first_byte: int, nbytes: int) -> bytes:
        """Interleaved CH1 / CH2 codes of bytes [first_byte, first_byte + nbytes) of the stream."""
        raw = self.raw_rate()
        k0 = first_byte // 2
        k = np.arange(k0, k0 + (nbytes + 1) // 2 + 1)
        t = self._phase + k / raw
        if self.shorted:
            v1 = v2 = np.zeros(len(k))
        else:
            v1 = np.where((t % 1e-3) < 0.5e-3, 3.3, 0.0)
            v2 = 0.9 * np.sin(2 * np.pi * 1000.0 * t)
        out = np.empty((len(k), 2), dtype=np.uint8)
        for i, v in enumerate((v1, v2)):
            span = SPAN[self.regs[0xE0 + i]]
            code = np.rint(v / span * 255.0 + 128.0 + (2.0 if self.shorted else 0.0) + self.rng.normal(0, 0.4, len(k)))
            out[:, i] = np.clip(code, 0, 255).astype(np.uint8)
        raw_bytes = out.tobytes()
        skip = first_byte - 2 * k0
        return raw_bytes[skip:skip + nbytes]

    def bulk_in(self, endpoint: int, length: int, timeout_ms: int) -> bytes:
        if self.unplugged:
            raise UsbNoDevice("unplugged")
        if endpoint & 0x7F != 0x06:
            raise UsbStall("no such endpoint")
        if not self.regs[0xE3]:
            time.sleep(timeout_ms / 1000.0)
            raise UsbTimeout("idle")
        bps = self.raw_rate() * 2 * self.time_scale
        avail = int((time.monotonic() - self._t_start) * bps) - self._delivered
        need = length - avail
        if need > 0:
            wait = need / bps
            if wait * 1000 > timeout_ms:
                time.sleep(timeout_ms / 1000.0)
                avail = int((time.monotonic() - self._t_start) * bps) - self._delivered
                if avail <= 0:
                    raise UsbTimeout("no data")
                length = avail - avail % 2
            else:
                time.sleep(wait)
        data = self.synth(self._delivered, length)
        self._delivered += length
        return data


class FakeUsbDevice(UsbDevice):
    def __init__(self, dev: FakeHantek, info: UsbInfo) -> None:
        self.dev, self.info, self.closed = dev, info, False

    def _check(self) -> None:
        if self.closed:
            raise UsbNoDevice("closed")
        if self.dev.present_ids() != self.info.ids and not self.dev.unplugged:
            raise UsbNoDevice("the device re-enumerated")

    def control_out(self, request, value=0, index=0, data=b"", timeout_ms=1000, request_type=VENDOR_OUT) -> int:
        self._check()
        return self.dev.control_out(request, value, index, bytes(data))

    def control_in(self, request, value=0, index=0, length=64, timeout_ms=1000, request_type=VENDOR_IN) -> bytes:
        self._check()
        return self.dev.control_in(request, value, index, length, request_type)

    def bulk_in(self, endpoint, length, timeout_ms=1000) -> bytes:
        self._check()
        return self.dev.bulk_in(endpoint, length, timeout_ms)

    def close(self) -> None:
        self.closed = True


class FakeBackend(UsbBackend):
    name = "fake USB"

    def __init__(self, *devices: FakeHantek) -> None:
        self.devices: List[FakeHantek] = list(devices)
        self.opened: List[UsbInfo] = []

    def list_devices(self, ids=None) -> List[UsbInfo]:
        out = []
        for n, d in enumerate(self.devices):
            pid = d.present_ids()
            if pid is not None and (ids is None or pid in [tuple(i) for i in ids]):
                out.append(UsbInfo(pid[0], pid[1], f"fake:{n}" if d.driver == "WinUSB" else "", "Fake 6022", d.driver, f"FAKE\\{n}"))
        return out

    def open(self, info: UsbInfo) -> UsbDevice:
        if not info.path:
            raise UsbAccessError(f"{info} is not bound to WinUSB (it is bound to the '{info.driver}' driver)")
        self.opened.append(info)
        return FakeUsbDevice(self.devices[int(info.path.split(":")[1])], info)
