"""A simulated OWON VDS1022 on a simulated USB bus, for testing ``app/devices/owon_native.py`` end to end.

It speaks the protocol as the driver understands it (command packets answered by 5 bytes, the flash, the numbered FPGA chunks, the
5211-byte data blocks, the roll-mode ring), with CH1 a 1 kHz 0 - 3.3 V square wave and CH2 a 1 kHz sine of 0.9 V amplitude, and a
trigger that finds the signal's edge at the level and slope the registers say. Because it is built from the same reading of the protocol
as the driver, it checks the driver's arithmetic and flow, not that a real scope behaves so.
"""
from __future__ import annotations

import math
import struct
import time
from typing import Dict, List, Optional

import numpy as np

from app.devices.owon_native import (ADC_RANGE, ADC_SIZE, CMD, FLASH_SIZE, FRAME_SIZE, HEADER_SIZE, HTP_ERR, ROLL_SIZE, USB_IDS)
from app.devices.specs import SCOPE_VOLT_RANGES
from app.devices.usbnative import UsbAccessError, UsbBackend, UsbDevice, UsbInfo, UsbNoDevice, UsbTimeout

ADDR: Dict[int, str] = {}
for _name in dir(CMD):
    _v = getattr(CMD, _name)
    if hasattr(_v, "address"):
        ADDR[_v.address] = _v.name
    elif isinstance(_v, tuple) and _name.startswith("SET_"):
        for _c in _v:
            ADDR[_c.address] = _c.name
# a few addresses are shared by different commands in the protocol (the per channel tables use other numbers); the driver never mixes them


def make_flash(version: str = "V2.7.0", serial: str = "VDS1022I2400001") -> bytes:
    raw = bytearray(FLASH_SIZE)
    struct.pack_into("<H", raw, 0, 0x55AA)
    struct.pack_into("<I", raw, 2, 2)
    at = 6
    for kind in range(3):
        for ch in range(2):
            for vb in range(10):
                val = (1000 if kind == 0 else 100 if kind == 1 else 2000) + (100 * ch + vb if kind != 1 else 0)
                struct.pack_into("<H", raw, at + 20 * ch + 2 * vb, val)
        at += 40
    raw[206] = 0
    p = 207
    for text in (version, serial):
        raw[p:p + len(text)] = text.encode()
        p += len(text) + 1
    struct.pack_into("<H", raw, p + 100, 77)
    return bytes(raw)


class FakeOwon:
    def __init__(self, fpga_loaded: bool = True, version: str = "V2.7.0", serial: str = "VDS1022I2400001", machine: int = 1,
                 time_scale: float = 1.0, driver: str = "WinUSB", present: bool = True, fine: int = 7, gnd_offset: float = 0.0) -> None:
        self.flash = make_flash(version, serial)
        self.fpga_loaded = fpga_loaded
        self.machine = machine
        self.regs: Dict[str, int] = {}
        self.sent: List[tuple] = []                   # (command name, value) in order
        self.out_queue = bytearray()
        self.loading: Optional[dict] = None
        self.fpga_image = bytearray()
        self.driver = driver
        self.present = present
        self.unplugged = False
        self.fine = fine
        self.t0 = time.monotonic()
        self.time_scale = time_scale
        self.ep_out, self.ep_in = 0x01, 0x81
        self.eps = [self.ep_out, self.ep_in]
        self.busy_reads = 0                            # answer the next n GET_DATA with "not ready"
        self.no_answer = False
        self.data_requests = 0
        self.gnd_offset = gnd_offset                      # codes the analogue front end adds (read with the input grounded)

    # ------------------------------------------------------------------ the signal
    def now(self) -> float:
        return (time.monotonic() - self.t0) * self.time_scale

    @staticmethod
    def signal(ch: int, t: np.ndarray) -> np.ndarray:
        if ch == 0:
            return np.where((t % 1e-3) < 0.5e-3, 3.3, 0.0)
        return 0.9 * np.sin(2 * np.pi * 1000.0 * t)

    @staticmethod
    def edges(ch: int, level: float, fall: bool) -> Optional[float]:
        """Time within the 1 ms period at which the signal crosses ``level`` in the given direction (None if it never does)."""
        if ch == 0:
            if not 0.0 < level < 3.3:
                return None
            return 0.5e-3 if fall else 0.0
        if abs(level) >= 0.9:
            return None
        a = math.asin(level / 0.9) / (2 * math.pi * 1000.0)
        return (0.5e-3 - a) % 1e-3 if fall else a % 1e-3

    def channel_params(self, ch: int) -> tuple:
        reg = self.regs.get(f"SET_CHANNEL_CH{ch + 1}")
        on = bool(reg & 0x80) if reg is not None else False
        coupling = (reg >> 5) & 3 if reg is not None else 1
        gain = self.regs.get(f"SET_VOLT_GAIN_CH{ch + 1}", 1000 + 100 * ch)
        vb = max(0, min(9, gain - 1000 - 100 * ch))
        zero = self.regs.get(f"SET_ZERO_OFF_CH{ch + 1}", 2000 + 100 * ch + vb)
        pos0 = (2000 + 100 * ch + vb) - zero                  # amplitude calibration is 100 in the flash
        return on, coupling, SCOPE_VOLT_RANGES[vb], pos0 / ADC_RANGE

    def adc(self, ch: int, t: np.ndarray) -> np.ndarray:
        on, coupling, vr, vo = self.channel_params(ch)
        v = self.signal(ch, t)
        if coupling == 2:                                       # GND
            code = np.rint(self.gnd_offset + np.zeros(len(t)))
        else:
            if coupling == 0:                                   # AC: the mean is removed
                v = v - float(np.mean(self.signal(ch, np.arange(1000) * 1e-6)))
            code = np.rint((v / vr + vo) * ADC_RANGE + self.gnd_offset)       # the analogue front end's own offset in every coupling
        return np.clip(code, -125, 125).astype(np.int8)

    def rate(self) -> float:
        return 1e8 / max(1, self.regs.get("SET_TIMEBASE", 100))

    # ------------------------------------------------------------------ the data blocks
    def trigger_info(self) -> tuple:
        trg = self.regs.get("SET_TRIGGER", 0)
        ext = bool(trg & 1)
        ch = (trg >> 13) & 1
        fall = bool(trg & (1 << 12))
        level_reg = self.regs.get(f"SET_EDGE_LEVEL_CH{ch + 1}", 0x7F80)
        hi = struct.unpack("b", bytes([(level_reg >> 8) & 0xFF]))[0]
        _on, _c, vr, vo = self.channel_params(ch)
        v = hi - (10 if fall else 0)
        level = (v / ADC_RANGE - vo) * vr
        sweep = (trg >> 10) & 3
        return ext, ch, fall, level, sweep

    def positions(self) -> float:
        suf = self.regs.get("SET_SUF_TRG", ADC_SIZE >> 1)
        htp = suf - (ADC_SIZE >> 1) - HTP_ERR
        return 0.5 - htp / 5000.0

    def trigger_time(self) -> Optional[float]:
        ext, ch, fall, level, _sweep = self.trigger_info()
        if ext:
            return None
        phase = self.edges(ch, level, fall)
        if phase is None:
            return None
        rate = self.rate()
        latest = self.now() - 2600.0 / rate - 1e-4
        k = math.floor((latest - phase) / 1e-3)
        return phase + k * 1e-3

    def triggered_mask(self) -> int:
        if self.regs.get("SET_ROLLMODE", 0) or self.trigger_time() is None:       # roll mode: the trigger has cleared itself
            return 0
        return sum(1 << i for i in range(2) if self.channel_params(i)[0])

    def data_blocks(self, arg: int) -> bytes:
        rate = self.rate()
        pos = self.positions()
        te = self.trigger_time()
        roll = bool(self.regs.get("SET_ROLLMODE", 0))
        out = b""
        for ch in range(2):
            if ((arg >> (8 * ch)) & 0xFF) != 5:
                continue
            if roll:
                n_total = int(self.now() * rate)
                idx = np.arange(n_total - ROLL_SIZE, n_total)
                t = np.maximum(idx, 0) / rate
                codes = self.adc(ch, t)
                ring = np.zeros(ROLL_SIZE, dtype=np.int8)
                ring[idx % ROLL_SIZE] = codes
                block = struct.pack("<BIIH", ch, 0, 0, n_total % ROLL_SIZE) + bytes(FRAME_SIZE - ROLL_SIZE - HEADER_SIZE) + ring.tobytes()
            else:
                if te is None:
                    te_use, cursor = self.now() - 2600.0 / rate, 5000
                else:
                    te_use, cursor = te, 5000 - self.fine
                j = np.arange(ADC_SIZE)
                t = te_use + (j - (50 + round(5000 * pos))) / rate
                block = struct.pack("<BIIH", ch, 0, 0, cursor) + bytes(100) + self.adc(ch, t).tobytes()
            assert len(block) == FRAME_SIZE
            out += block
        return out

    # ------------------------------------------------------------------ the command protocol
    def handle(self, data: bytes) -> None:
        if self.unplugged:
            raise UsbNoDevice("unplugged")
        if self.loading is not None:
            idx = struct.unpack_from("<I", data)[0]
            self.fpga_image += data[4:]
            self.loading["parts"].append(idx)
            self.out_queue += struct.pack("<BI", 83, idx)
            if len(self.fpga_image) >= self.loading["size"]:
                self.fpga_loaded = True
                self.loading = None
            return
        address, size = struct.unpack_from("<IB", data)
        value = int.from_bytes(data[5:5 + size], "little")
        name = ADDR.get(address, f"0x{address:X}")
        self.sent.append((name, value))
        if self.no_answer:
            return
        ans = 0
        if name == "GET_MACHINE":
            ans = self.machine
        elif name == "QUERY_FPGA":
            ans = 1 if self.fpga_loaded else 0
        elif name == "LOAD_FPGA":
            self.loading = {"size": value, "parts": []}
            self.fpga_image = bytearray()
            ans = 1024
        elif name == "READ_FLASH":
            self.out_queue += self.flash
            return
        elif name == "GET_DATA":
            self.data_requests += 1
            if self.busy_reads > 0:
                self.busy_reads -= 1
                self.out_queue += struct.pack("<BI", 69, 0)
                return
            roll = bool(self.regs.get("SET_ROLLMODE", 0))
            sweep = self.trigger_info()[4]
            if not roll and sweep in (1, 2) and self.trigger_time() is None:
                self.out_queue += struct.pack("<BI", 69, 0)
                return
            self.out_queue += self.data_blocks(value)
            return
        elif name == "GET_TRIGGERED":
            ans = self.triggered_mask()
        elif name == "GET_DATAFINISHED":
            ans = 1
        else:
            self.regs[name] = value
        self.out_queue += struct.pack("<BI", 68, ans)


class FakeOwonUsb(UsbDevice):
    def __init__(self, dev: FakeOwon, info: UsbInfo) -> None:
        self.dev, self.info, self.closed = dev, info, False

    def _check(self) -> None:
        if self.closed or self.dev.unplugged:
            raise UsbNoDevice("the device is gone")

    def control_out(self, request, value=0, index=0, data=b"", timeout_ms=1000, request_type=0x40) -> int:
        self._check()
        return len(data)

    def control_in(self, request, value=0, index=0, length=64, timeout_ms=1000, request_type=0xC0) -> bytes:
        self._check()
        if request_type == 0x80 and request == 6 and (value >> 8) == 2:                  # the configuration descriptor
            cfg = bytes([9, 2, 0, 0, 1, 1, 0, 0x80, 50])
            iface = bytes([9, 4, 0, 0, len(self.dev.eps), 0xFF, 0, 0, 0])
            eps = b"".join(bytes([7, 5, e, 2, 0, 2, 0]) for e in self.dev.eps)
            full = cfg + iface + eps
            full = full[:2] + struct.pack("<H", len(full)) + full[4:]
            return full[:length]
        if request_type == 0x80 and request == 6:
            return bytes(18)[:length]
        return bytes(length)

    def bulk_out(self, endpoint: int, data: bytes, timeout_ms: int = 1000) -> int:
        self._check()
        if endpoint & 0x7F != self.dev.ep_out:
            raise UsbNoDevice("wrong endpoint")
        self.dev.handle(bytes(data))
        return len(data)

    def bulk_in(self, endpoint: int, length: int, timeout_ms: int = 1000) -> bytes:
        self._check()
        q = self.dev.out_queue
        if not q:
            time.sleep(min(timeout_ms, 50) / 1000.0)
            raise UsbTimeout("nothing to read")
        n = min(length, len(q))
        out = bytes(q[:n])
        del q[:n]
        return out

    def close(self) -> None:
        self.closed = True


class FakeOwonBackend(UsbBackend):
    name = "fake USB"

    def __init__(self, *devices: FakeOwon) -> None:
        self.devices = list(devices)
        self.opened: List[UsbInfo] = []

    def list_devices(self, ids=None) -> List[UsbInfo]:
        out = []
        for n, d in enumerate(self.devices):
            if d.present and not d.unplugged and (ids is None or USB_IDS in [tuple(i) for i in ids]):
                out.append(UsbInfo(USB_IDS[0], USB_IDS[1], f"fake:{n}" if d.driver == "WinUSB" else "", "OWON VDS1022", d.driver, f"FAKE\\{n}"))
        return out

    def open(self, info: UsbInfo) -> UsbDevice:
        if not info.path:
            raise UsbAccessError(f"{info} is not bound to WinUSB (it is bound to the '{info.driver}' driver)")
        self.opened.append(info)
        return FakeOwonUsb(self.devices[int(info.path.split(":")[1])], info)
