"""Native USB access for instruments that have no serial port: WinUSB (Windows) and libusb-1.0 (Linux, macOS) through ``ctypes``.

No ``pyusb``, no vendor package: the application talks to the operating system's own USB stack. Both backends offer the same small
interface - ``UsbBackend.list_devices`` / ``open`` and ``UsbDevice.control_out`` / ``control_in`` / ``bulk_in`` - which is all a
streaming instrument like the Hantek 6022 needs, and which tests replace with a simulated device.

Drivers. Windows reaches a device through WinUSB only if that driver is bound to it (the instrument's own vendor driver usually is
not): install WinUSB for it with Zadig (https://zadig.akeo.ie). ``list_devices`` reports the driver a device is bound to, so the
application can say exactly what is wrong. libusb on Linux needs permission to the device (a udev rule) and on macOS none.

Nothing here has been run against hardware in this repository; the enumeration code runs on Windows without a device (it lists what
is plugged in) and everything else is exercised through the simulated backend in the tests.
"""
from __future__ import annotations

import ctypes
import ctypes.util
import os
import sys
import threading
from abc import ABC, abstractmethod
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

VENDOR_OUT = 0x40            # bmRequestType: host to device, vendor, device
VENDOR_IN = 0xC0             # bmRequestType: device to host, vendor, device


class UsbError(Exception):
    """A USB operation failed."""


class UsbTimeout(UsbError):
    """A transfer did not complete in time."""


class UsbNoDevice(UsbError):
    """The device is gone (unplugged, reset or re-enumerated)."""


class UsbStall(UsbError):
    """The device answered a request with a STALL: it does not understand or refuse it (a protocol error, not a lost device)."""


class UsbAccessError(UsbError):
    """The device cannot be opened: no suitable driver, or another program has it."""


class UsbUnavailable(UsbError):
    """This computer has no usable USB library."""


@dataclass
class UsbInfo:
    vid: int
    pid: int
    path: str = ""             # backend specific (a device interface path, or bus:address)
    description: str = ""
    driver: str = ""           # the driver / service the device is bound to, when the backend can tell
    instance: str = ""

    @property
    def ids(self) -> Tuple[int, int]:
        return self.vid, self.pid

    def __str__(self) -> str:
        return f"{self.vid:04X}:{self.pid:04X}" + (f" ({self.description})" if self.description else "")


class UsbDevice(ABC):
    info: UsbInfo

    @abstractmethod
    def control_out(self, request: int, value: int = 0, index: int = 0, data: bytes = b"", timeout_ms: int = 1000,
                    request_type: int = VENDOR_OUT) -> int:
        """A control transfer to the device; returns the number of bytes sent."""

    @abstractmethod
    def control_in(self, request: int, value: int = 0, index: int = 0, length: int = 64, timeout_ms: int = 1000,
                   request_type: int = VENDOR_IN) -> bytes:
        """A control transfer from the device."""

    @abstractmethod
    def bulk_in(self, endpoint: int, length: int, timeout_ms: int = 1000) -> bytes:
        """Read up to ``length`` bytes from a bulk IN endpoint (``endpoint`` with or without the 0x80 direction bit). A timeout with
        some bytes received returns them; with none it raises ``UsbTimeout``."""

    def bulk_out(self, endpoint: int, data: bytes, timeout_ms: int = 1000) -> int:
        """Write ``data`` to a bulk OUT endpoint (with or without the direction bit clear); returns the bytes sent."""
        raise UsbError("this USB backend cannot write to a bulk endpoint")

    @abstractmethod
    def close(self) -> None: ...

    def endpoints(self, interface: int = 0) -> List[int]:
        """The endpoint addresses of interface ``interface`` (setting 0), read from the configuration descriptor with a standard
        GET_DESCRIPTOR: the same on every backend."""
        head = self.control_in(6, 0x0200, 0, 9, 1000, 0x80)
        if len(head) < 9:
            raise UsbError("the configuration descriptor is too short")
        total = head[2] | (head[3] << 8)
        raw = self.control_in(6, 0x0200, 0, max(9, min(total, 1024)), 1000, 0x80)
        out, at, current = [], 0, -1
        while at + 2 <= len(raw) and raw[at] >= 2:
            length, kind = raw[at], raw[at + 1]
            if kind == 4 and at + 8 <= len(raw):                     # interface descriptor
                current = raw[at + 2] if raw[at + 3] == 0 else -2
            elif kind == 5 and at + 3 <= len(raw) and current == interface:
                out.append(raw[at + 2])                              # endpoint descriptor
            at += length
        return out

    def device_descriptor(self) -> bytes:
        """The 18 bytes of the device descriptor (standard GET_DESCRIPTOR through a control transfer)."""
        return self.control_in(6, 0x0100, 0, 18, 1000, 0x80)

    @property
    def bcd_device(self) -> int:
        d = self.device_descriptor()
        return d[12] | (d[13] << 8) if len(d) >= 14 else 0


class UsbBackend(ABC):
    name = "usb"

    @abstractmethod
    def list_devices(self, ids: Optional[Sequence[Tuple[int, int]]] = None) -> List[UsbInfo]:
        """The USB devices present (only those whose (vid, pid) is in ``ids`` when given)."""

    @abstractmethod
    def open(self, info: UsbInfo) -> UsbDevice:
        """Open a device found by ``list_devices`` and make it ready for transfers (raises ``UsbAccessError``)."""


# ===================================================================================================== Windows: WinUSB
class _WinUsb:
    """The Windows API pieces, declared once (64-bit safe)."""

    def __init__(self) -> None:
        from ctypes import wintypes
        self.w = wintypes
        self.setupapi = ctypes.WinDLL("setupapi", use_last_error=True)
        self.winusb = ctypes.WinDLL("winusb", use_last_error=True)
        self.kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        self.advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
        W = wintypes

        class GUID(ctypes.Structure):
            _fields_ = [("Data1", W.DWORD), ("Data2", W.WORD), ("Data3", W.WORD), ("Data4", ctypes.c_ubyte * 8)]

        class SP_DEVINFO_DATA(ctypes.Structure):
            _fields_ = [("cbSize", W.DWORD), ("ClassGuid", GUID), ("DevInst", W.DWORD), ("Reserved", ctypes.c_size_t)]

        class SP_DEVICE_INTERFACE_DATA(ctypes.Structure):
            _fields_ = [("cbSize", W.DWORD), ("InterfaceClassGuid", GUID), ("Flags", W.DWORD), ("Reserved", ctypes.c_size_t)]

        class SETUP_PACKET(ctypes.Structure):
            _pack_ = 1
            _fields_ = [("RequestType", ctypes.c_ubyte), ("Request", ctypes.c_ubyte), ("Value", W.USHORT), ("Index", W.USHORT),
                        ("Length", W.USHORT)]

        self.GUID, self.SP_DEVINFO_DATA, self.SP_DEVICE_INTERFACE_DATA, self.SETUP_PACKET = GUID, SP_DEVINFO_DATA, SP_DEVICE_INTERFACE_DATA, SETUP_PACKET
        H, P = ctypes.c_void_p, ctypes.POINTER
        sa = self.setupapi
        sa.SetupDiGetClassDevsW.restype, sa.SetupDiGetClassDevsW.argtypes = H, [P(GUID), W.LPCWSTR, H, W.DWORD]
        sa.SetupDiEnumDeviceInfo.restype, sa.SetupDiEnumDeviceInfo.argtypes = W.BOOL, [H, W.DWORD, P(SP_DEVINFO_DATA)]
        sa.SetupDiGetDeviceRegistryPropertyW.restype = W.BOOL
        sa.SetupDiGetDeviceRegistryPropertyW.argtypes = [H, P(SP_DEVINFO_DATA), W.DWORD, P(W.DWORD), ctypes.c_char_p, W.DWORD, P(W.DWORD)]
        sa.SetupDiGetDeviceInstanceIdW.restype = W.BOOL
        sa.SetupDiGetDeviceInstanceIdW.argtypes = [H, P(SP_DEVINFO_DATA), W.LPWSTR, W.DWORD, P(W.DWORD)]
        sa.SetupDiOpenDevRegKey.restype = H
        sa.SetupDiOpenDevRegKey.argtypes = [H, P(SP_DEVINFO_DATA), W.DWORD, W.DWORD, W.DWORD, W.DWORD]
        sa.SetupDiEnumDeviceInterfaces.restype = W.BOOL
        sa.SetupDiEnumDeviceInterfaces.argtypes = [H, P(SP_DEVINFO_DATA), P(GUID), W.DWORD, P(SP_DEVICE_INTERFACE_DATA)]
        sa.SetupDiGetDeviceInterfaceDetailW.restype = W.BOOL
        sa.SetupDiGetDeviceInterfaceDetailW.argtypes = [H, P(SP_DEVICE_INTERFACE_DATA), H, W.DWORD, P(W.DWORD), P(SP_DEVINFO_DATA)]
        sa.SetupDiDestroyDeviceInfoList.restype, sa.SetupDiDestroyDeviceInfoList.argtypes = W.BOOL, [H]
        ad = self.advapi32
        ad.RegQueryValueExW.restype = ctypes.c_long
        ad.RegQueryValueExW.argtypes = [H, W.LPCWSTR, P(W.DWORD), P(W.DWORD), ctypes.c_char_p, P(W.DWORD)]
        ad.RegCloseKey.restype, ad.RegCloseKey.argtypes = ctypes.c_long, [H]
        k = self.kernel32
        k.CreateFileW.restype = H
        k.CreateFileW.argtypes = [W.LPCWSTR, W.DWORD, W.DWORD, H, W.DWORD, W.DWORD, H]
        k.CloseHandle.restype, k.CloseHandle.argtypes = W.BOOL, [H]
        u = self.winusb
        u.WinUsb_Initialize.restype, u.WinUsb_Initialize.argtypes = W.BOOL, [H, P(H)]
        u.WinUsb_Free.restype, u.WinUsb_Free.argtypes = W.BOOL, [H]
        u.WinUsb_ControlTransfer.restype = W.BOOL
        u.WinUsb_ControlTransfer.argtypes = [H, SETUP_PACKET, ctypes.c_char_p, W.ULONG, P(W.ULONG), H]
        u.WinUsb_ReadPipe.restype = W.BOOL
        u.WinUsb_ReadPipe.argtypes = [H, ctypes.c_ubyte, ctypes.c_char_p, W.ULONG, P(W.ULONG), H]
        u.WinUsb_WritePipe.restype = W.BOOL
        u.WinUsb_WritePipe.argtypes = [H, ctypes.c_ubyte, ctypes.c_char_p, W.ULONG, P(W.ULONG), H]
        u.WinUsb_SetPipePolicy.restype = W.BOOL
        u.WinUsb_SetPipePolicy.argtypes = [H, ctypes.c_ubyte, W.ULONG, W.ULONG, ctypes.c_void_p]
        u.WinUsb_ResetPipe.restype, u.WinUsb_ResetPipe.argtypes = W.BOOL, [H, ctypes.c_ubyte]
        u.WinUsb_FlushPipe.restype, u.WinUsb_FlushPipe.argtypes = W.BOOL, [H, ctypes.c_ubyte]


_WIN: Optional[_WinUsb] = None
_WIN_LOCK = threading.Lock()


def _win() -> _WinUsb:
    global _WIN
    with _WIN_LOCK:
        if _WIN is None:
            _WIN = _WinUsb()
        return _WIN


DIGCF_PRESENT, DIGCF_ALLCLASSES, DIGCF_DEVICEINTERFACE = 0x2, 0x4, 0x10
SPDRP_DEVICEDESC, SPDRP_HARDWAREID, SPDRP_SERVICE = 0, 1, 4
DICS_FLAG_GLOBAL, DIREG_DEV, KEY_READ = 1, 1, 0x20019
PIPE_TRANSFER_TIMEOUT = 3
ERR_ACCESS_DENIED, ERR_SEM_TIMEOUT, ERR_IO_TIMEOUT, ERR_GEN_FAILURE = 5, 121, 1460, 31
NO_DEVICE_ERRORS = {2, 22, 433, 1167, 1168}                  # file not found, bad command, no such device, device not connected / not found
INVALID_HANDLE = ctypes.c_void_p(-1).value


def _guid_from_string(text: str):
    import uuid
    u = uuid.UUID(text.strip("{}"))
    w = _win()
    g = w.GUID()
    g.Data1, g.Data2, g.Data3 = u.time_low, u.time_mid, u.time_hi_version
    for i, b in enumerate(u.bytes[8:]):
        g.Data4[i] = b
    return g


def _registry_strings(raw: bytes, reg_type: int) -> List[str]:
    text = raw.decode("utf-16-le", "ignore")
    return [t for t in text.split("\x00") if t]


def parse_hardware_id(text: str) -> Optional[Tuple[int, int]]:
    """(vid, pid) of a hardware id like ``USB\\VID_04B4&PID_6022&REV_0001`` (None for anything else)."""
    t = text.upper()
    if not t.startswith("USB\\") or "VID_" not in t or "PID_" not in t:
        return None
    try:
        vid = int(t.split("VID_")[1][:4], 16)
        pid = int(t.split("PID_")[1][:4], 16)
    except ValueError:
        return None
    return vid, pid


class WinUsbDevice(UsbDevice):
    def __init__(self, info: UsbInfo, file_handle, iface) -> None:
        self.info = info
        self._file, self._iface = file_handle, iface
        self._timeouts: dict = {}
        self._lock = threading.Lock()

    # -- helpers
    def _timeout(self, pipe: int, ms: int) -> None:
        ms = max(1, int(ms))
        if self._timeouts.get(pipe) != ms:
            val = ctypes.c_ulong(ms)
            _win().winusb.WinUsb_SetPipePolicy(self._iface, pipe, PIPE_TRANSFER_TIMEOUT, 4, ctypes.byref(val))
            self._timeouts[pipe] = ms

    @staticmethod
    def _raise(what: str, err: int) -> None:
        if err in (ERR_SEM_TIMEOUT, ERR_IO_TIMEOUT):
            raise UsbTimeout(f"{what} timed out")
        if err in NO_DEVICE_ERRORS:
            raise UsbNoDevice(f"{what}: the device is gone (Windows error {err})")
        if err == ERR_GEN_FAILURE:                      # what WinUSB reports for a STALL (a request the device refuses)
            raise UsbStall(f"{what} was refused by the device (stall)")
        raise UsbError(f"{what} failed (Windows error {err})")

    # -- transfers
    def control_out(self, request, value=0, index=0, data=b"", timeout_ms=1000, request_type=VENDOR_OUT) -> int:
        w = _win()
        data = bytes(data)
        with self._lock:
            self._timeout(0, timeout_ms)
            pkt = w.SETUP_PACKET(request_type & 0xFF, request & 0xFF, value & 0xFFFF, index & 0xFFFF, len(data))
            n = ctypes.c_ulong(0)
            ok = w.winusb.WinUsb_ControlTransfer(self._iface, pkt, data, len(data), ctypes.byref(n), None)
            if not ok:
                self._raise(f"control request 0x{request:02X}", ctypes.get_last_error())
        return int(n.value)

    def control_in(self, request, value=0, index=0, length=64, timeout_ms=1000, request_type=VENDOR_IN) -> bytes:
        w = _win()
        buf = ctypes.create_string_buffer(int(length))
        with self._lock:
            self._timeout(0, timeout_ms)
            pkt = w.SETUP_PACKET(request_type & 0xFF, request & 0xFF, value & 0xFFFF, index & 0xFFFF, int(length))
            n = ctypes.c_ulong(0)
            ok = w.winusb.WinUsb_ControlTransfer(self._iface, pkt, buf, int(length), ctypes.byref(n), None)
            if not ok:
                self._raise(f"control request 0x{request:02X}", ctypes.get_last_error())
        return buf.raw[:n.value]

    def bulk_in(self, endpoint: int, length: int, timeout_ms: int = 1000) -> bytes:
        w = _win()
        pipe = endpoint | 0x80
        buf = ctypes.create_string_buffer(int(length))
        n = ctypes.c_ulong(0)
        with self._lock:
            self._timeout(pipe, timeout_ms)
            ok = w.winusb.WinUsb_ReadPipe(self._iface, pipe, buf, int(length), ctypes.byref(n), None)
            err = 0 if ok else ctypes.get_last_error()
        if not ok:
            if n.value and err in (ERR_SEM_TIMEOUT, ERR_IO_TIMEOUT):
                return buf.raw[:n.value]
            self._raise(f"bulk read on endpoint 0x{pipe:02X}", err)
        return buf.raw[:n.value]

    def bulk_out(self, endpoint: int, data: bytes, timeout_ms: int = 1000) -> int:
        w = _win()
        pipe = endpoint & 0x7F
        data = bytes(data)
        n = ctypes.c_ulong(0)
        with self._lock:
            self._timeout(pipe, timeout_ms)
            ok = w.winusb.WinUsb_WritePipe(self._iface, pipe, data, len(data), ctypes.byref(n), None)
            err = 0 if ok else ctypes.get_last_error()
        if not ok:
            self._raise(f"bulk write on endpoint 0x{pipe:02X}", err)
        return int(n.value)

    def flush(self, endpoint: int) -> None:
        w = _win()
        w.winusb.WinUsb_FlushPipe(self._iface, endpoint | 0x80)

    def close(self) -> None:
        w = _win()
        iface, self._iface = self._iface, None
        fh, self._file = self._file, None
        if iface:
            w.winusb.WinUsb_Free(iface)
        if fh:
            w.kernel32.CloseHandle(fh)


class WinUsbBackend(UsbBackend):
    name = "WinUSB"

    def __init__(self) -> None:
        if sys.platform != "win32":
            raise UsbUnavailable("WinUSB exists on Windows only")
        _win()

    def list_devices(self, ids: Optional[Sequence[Tuple[int, int]]] = None) -> List[UsbInfo]:
        w = _win()
        want = {tuple(i) for i in ids} if ids else None
        out: List[UsbInfo] = []
        h = w.setupapi.SetupDiGetClassDevsW(None, "USB", None, DIGCF_PRESENT | DIGCF_ALLCLASSES)
        if h is None or h == INVALID_HANDLE:
            raise UsbError(f"cannot list USB devices (Windows error {ctypes.get_last_error()})")
        try:
            idx = 0
            while True:
                dev = w.SP_DEVINFO_DATA()
                dev.cbSize = ctypes.sizeof(dev)
                if not w.setupapi.SetupDiEnumDeviceInfo(h, idx, ctypes.byref(dev)):
                    break
                idx += 1
                hw = self._property(w, h, dev, SPDRP_HARDWAREID)
                vp = next((p for p in (parse_hardware_id(t) for t in hw) if p), None)
                if vp is None or (want is not None and vp not in want):
                    continue
                desc = (self._property(w, h, dev, SPDRP_DEVICEDESC) or [""])[0]
                service = (self._property(w, h, dev, SPDRP_SERVICE) or [""])[0]
                inst = self._instance_id(w, h, dev)
                out.append(UsbInfo(vp[0], vp[1], self._interface_path(w, h, dev, vp, inst), desc, service, inst))
        finally:
            w.setupapi.SetupDiDestroyDeviceInfoList(h)
        return out

    @staticmethod
    def _property(w, h, dev, prop: int) -> List[str]:
        need = w.w.DWORD(0)
        reg_type = w.w.DWORD(0)
        w.setupapi.SetupDiGetDeviceRegistryPropertyW(h, ctypes.byref(dev), prop, ctypes.byref(reg_type), None, 0, ctypes.byref(need))
        if not need.value:
            return []
        buf = ctypes.create_string_buffer(need.value)
        if not w.setupapi.SetupDiGetDeviceRegistryPropertyW(h, ctypes.byref(dev), prop, ctypes.byref(reg_type), buf, need.value,
                                                            ctypes.byref(need)):
            return []
        return _registry_strings(buf.raw[:need.value], reg_type.value)

    @staticmethod
    def _instance_id(w, h, dev) -> str:
        buf = ctypes.create_unicode_buffer(512)
        need = w.w.DWORD(0)
        if w.setupapi.SetupDiGetDeviceInstanceIdW(h, ctypes.byref(dev), buf, 512, ctypes.byref(need)):
            return buf.value
        return ""

    def _interface_path(self, w, h, dev, vp, instance: str) -> str:
        """The device-interface path of a device bound to WinUSB (empty when its driver publishes no interface GUID)."""
        key = w.setupapi.SetupDiOpenDevRegKey(h, ctypes.byref(dev), DICS_FLAG_GLOBAL, 0, DIREG_DEV, KEY_READ)
        if key is None or key == INVALID_HANDLE:
            return ""
        try:
            size = w.w.DWORD(0)
            typ = w.w.DWORD(0)
            if w.advapi32.RegQueryValueExW(key, "DeviceInterfaceGUIDs", None, ctypes.byref(typ), None, ctypes.byref(size)) != 0 or not size.value:
                return ""
            raw = ctypes.create_string_buffer(size.value)
            if w.advapi32.RegQueryValueExW(key, "DeviceInterfaceGUIDs", None, ctypes.byref(typ), raw, ctypes.byref(size)) != 0:
                return ""
            guids = _registry_strings(raw.raw[:size.value], typ.value)
        finally:
            w.advapi32.RegCloseKey(key)
        marker = instance.replace("\\", "#").lower()
        for text in guids:
            guid = _guid_from_string(text)
            hi = w.setupapi.SetupDiGetClassDevsW(ctypes.byref(guid), None, None, DIGCF_PRESENT | DIGCF_DEVICEINTERFACE)
            if hi is None or hi == INVALID_HANDLE:
                continue
            try:
                i = 0
                while True:
                    ifd = w.SP_DEVICE_INTERFACE_DATA()
                    ifd.cbSize = ctypes.sizeof(ifd)
                    if not w.setupapi.SetupDiEnumDeviceInterfaces(hi, None, ctypes.byref(guid), i, ctypes.byref(ifd)):
                        break
                    i += 1
                    need = w.w.DWORD(0)
                    w.setupapi.SetupDiGetDeviceInterfaceDetailW(hi, ctypes.byref(ifd), None, 0, ctypes.byref(need), None)
                    if not need.value:
                        continue
                    detail = ctypes.create_string_buffer(need.value)
                    ctypes.c_uint32.from_buffer(detail).value = 8 if ctypes.sizeof(ctypes.c_void_p) == 8 else 6      # cbSize of the fixed part
                    if not w.setupapi.SetupDiGetDeviceInterfaceDetailW(hi, ctypes.byref(ifd), ctypes.addressof(detail), need.value,
                                                                         ctypes.byref(need), None):
                        continue
                    path = ctypes.wstring_at(ctypes.addressof(detail) + 4)
                    pl = path.lower()
                    if f"vid_{vp[0]:04x}&pid_{vp[1]:04x}" in pl and (not marker or marker in pl):
                        return path
            finally:
                w.setupapi.SetupDiDestroyDeviceInfoList(hi)
        return ""

    def open(self, info: UsbInfo) -> UsbDevice:
        w = _win()
        if not info.path:
            service = f" (it is bound to the '{info.driver}' driver)" if info.driver else ""
            raise UsbAccessError(f"{info} is not bound to WinUSB{service}")
        h = w.kernel32.CreateFileW(info.path, 0xC0000000, 3, None, 3, 0x80 | 0x40000000, None)
        if h is None or h == INVALID_HANDLE:
            err = ctypes.get_last_error()
            if err == ERR_ACCESS_DENIED:
                raise UsbAccessError(f"{info} is in use by another program")
            raise UsbAccessError(f"cannot open {info} (Windows error {err})")
        iface = ctypes.c_void_p()
        if not w.winusb.WinUsb_Initialize(h, ctypes.byref(iface)):
            err = ctypes.get_last_error()
            w.kernel32.CloseHandle(h)
            raise UsbAccessError(f"WinUSB cannot use {info} (Windows error {err}): bind WinUSB to it with Zadig")
        return WinUsbDevice(info, h, iface)


# ===================================================================================================== libusb-1.0
class _LibUsbDescriptor(ctypes.Structure):
    _fields_ = [("bLength", ctypes.c_uint8), ("bDescriptorType", ctypes.c_uint8), ("bcdUSB", ctypes.c_uint16), ("bDeviceClass", ctypes.c_uint8),
                ("bDeviceSubClass", ctypes.c_uint8), ("bDeviceProtocol", ctypes.c_uint8), ("bMaxPacketSize0", ctypes.c_uint8),
                ("idVendor", ctypes.c_uint16), ("idProduct", ctypes.c_uint16), ("bcdDevice", ctypes.c_uint16),
                ("iManufacturer", ctypes.c_uint8), ("iProduct", ctypes.c_uint8), ("iSerialNumber", ctypes.c_uint8),
                ("bNumConfigurations", ctypes.c_uint8)]


LIBUSB_ERRORS = {-1: "I/O error", -2: "invalid parameter", -3: "access denied", -4: "no such device", -5: "not found", -6: "busy",
                 -7: "timeout", -8: "overflow", -9: "pipe error", -10: "interrupted", -11: "out of memory", -12: "not supported"}


def _find_libusb() -> Optional[str]:
    names = ["libusb-1.0.dll", "libusb-1.0.so.0", "libusb-1.0.so", "libusb-1.0.dylib"]
    found = ctypes.util.find_library("usb-1.0") or ctypes.util.find_library("libusb-1.0")
    here = os.path.dirname(os.path.abspath(sys.argv[0] or "."))
    candidates = [found] if found else []
    candidates += [os.path.join(here, n) for n in names[:1]] + names + ["/opt/homebrew/lib/libusb-1.0.dylib", "/usr/local/lib/libusb-1.0.dylib"]
    for c in candidates:
        if not c:
            continue
        try:
            ctypes.CDLL(c)
            return c
        except OSError:
            continue
    return None


class LibUsbDevice(UsbDevice):
    def __init__(self, backend: "LibUsbBackend", info: UsbInfo, handle) -> None:
        self.info = info
        self._b = backend
        self._h = handle
        self._lock = threading.Lock()

    def _check(self, what: str, rc: int) -> int:
        if rc >= 0:
            return rc
        if rc == -7:
            raise UsbTimeout(f"{what} timed out")
        if rc == -9:
            raise UsbStall(f"{what} was refused by the device (stall)")
        if rc in (-4, -1):
            raise UsbNoDevice(f"{what}: the device is gone ({LIBUSB_ERRORS.get(rc, rc)})")
        raise UsbError(f"{what} failed: {LIBUSB_ERRORS.get(rc, rc)}")

    def control_out(self, request, value=0, index=0, data=b"", timeout_ms=1000, request_type=VENDOR_OUT) -> int:
        data = bytes(data)
        with self._lock:
            rc = self._b.lib.libusb_control_transfer(self._h, request_type & 0xFF, request & 0xFF, value & 0xFFFF, index & 0xFFFF,
                                                     data, len(data), int(timeout_ms))
        return self._check(f"control request 0x{request:02X}", rc)

    def control_in(self, request, value=0, index=0, length=64, timeout_ms=1000, request_type=VENDOR_IN) -> bytes:
        buf = ctypes.create_string_buffer(int(length))
        with self._lock:
            rc = self._b.lib.libusb_control_transfer(self._h, request_type & 0xFF, request & 0xFF, value & 0xFFFF, index & 0xFFFF,
                                                     buf, int(length), int(timeout_ms))
        n = self._check(f"control request 0x{request:02X}", rc)
        return buf.raw[:n]

    def bulk_in(self, endpoint: int, length: int, timeout_ms: int = 1000) -> bytes:
        buf = ctypes.create_string_buffer(int(length))
        n = ctypes.c_int(0)
        with self._lock:
            rc = self._b.lib.libusb_bulk_transfer(self._h, endpoint | 0x80, buf, int(length), ctypes.byref(n), int(timeout_ms))
        if rc == -7 and n.value:
            return buf.raw[:n.value]
        self._check(f"bulk read on endpoint 0x{endpoint | 0x80:02X}", rc)
        return buf.raw[:n.value]

    def bulk_out(self, endpoint: int, data: bytes, timeout_ms: int = 1000) -> int:
        data = bytes(data)
        n = ctypes.c_int(0)
        with self._lock:
            rc = self._b.lib.libusb_bulk_transfer(self._h, endpoint & 0x7F, data, len(data), ctypes.byref(n), int(timeout_ms))
        self._check(f"bulk write on endpoint 0x{endpoint & 0x7F:02X}", rc)
        return int(n.value)

    def close(self) -> None:
        h, self._h = self._h, None
        if h:
            lib = self._b.lib
            lib.libusb_release_interface(h, 0)
            lib.libusb_close(h)


class LibUsbBackend(UsbBackend):
    name = "libusb"

    def __init__(self, path: Optional[str] = None) -> None:
        found = path or _find_libusb()
        if not found:
            raise UsbUnavailable("libusb-1.0 was not found: install it (Linux: libusb-1.0-0; macOS: brew install libusb; Windows: put "
                                 "libusb-1.0.dll next to the program)")
        lib = ctypes.CDLL(found)
        P, V = ctypes.POINTER, ctypes.c_void_p
        lib.libusb_init.argtypes, lib.libusb_init.restype = [P(V)], ctypes.c_int
        lib.libusb_get_device_list.argtypes, lib.libusb_get_device_list.restype = [V, P(P(V))], ctypes.c_ssize_t
        lib.libusb_free_device_list.argtypes, lib.libusb_free_device_list.restype = [P(V), ctypes.c_int], None
        lib.libusb_get_device_descriptor.argtypes, lib.libusb_get_device_descriptor.restype = [V, P(_LibUsbDescriptor)], ctypes.c_int
        lib.libusb_get_bus_number.argtypes, lib.libusb_get_bus_number.restype = [V], ctypes.c_uint8
        lib.libusb_get_device_address.argtypes, lib.libusb_get_device_address.restype = [V], ctypes.c_uint8
        lib.libusb_open.argtypes, lib.libusb_open.restype = [V, P(V)], ctypes.c_int
        lib.libusb_close.argtypes, lib.libusb_close.restype = [V], None
        lib.libusb_set_configuration.argtypes, lib.libusb_set_configuration.restype = [V, ctypes.c_int], ctypes.c_int
        lib.libusb_claim_interface.argtypes, lib.libusb_claim_interface.restype = [V, ctypes.c_int], ctypes.c_int
        lib.libusb_release_interface.argtypes, lib.libusb_release_interface.restype = [V, ctypes.c_int], ctypes.c_int
        lib.libusb_control_transfer.argtypes = [V, ctypes.c_uint8, ctypes.c_uint8, ctypes.c_uint16, ctypes.c_uint16, ctypes.c_char_p,
                                                ctypes.c_uint16, ctypes.c_uint]
        lib.libusb_control_transfer.restype = ctypes.c_int
        lib.libusb_bulk_transfer.argtypes = [V, ctypes.c_ubyte, ctypes.c_char_p, ctypes.c_int, P(ctypes.c_int), ctypes.c_uint]
        lib.libusb_bulk_transfer.restype = ctypes.c_int
        for name in ("libusb_kernel_driver_active", "libusb_detach_kernel_driver"):
            if hasattr(lib, name):
                getattr(lib, name).argtypes, getattr(lib, name).restype = [V, ctypes.c_int], ctypes.c_int
        self.lib = lib
        self.ctx = V()
        rc = lib.libusb_init(ctypes.byref(self.ctx))
        if rc < 0:
            raise UsbUnavailable(f"libusb could not start: {LIBUSB_ERRORS.get(rc, rc)}")

    def _walk(self):
        lib = self.lib
        devs = ctypes.POINTER(ctypes.c_void_p)()
        n = lib.libusb_get_device_list(self.ctx, ctypes.byref(devs))
        if n < 0:
            raise UsbError(f"cannot list USB devices: {LIBUSB_ERRORS.get(n, n)}")
        try:
            for i in range(n):
                dev = devs[i]
                desc = _LibUsbDescriptor()
                if lib.libusb_get_device_descriptor(dev, ctypes.byref(desc)) != 0:
                    continue
                yield dev, desc, f"{lib.libusb_get_bus_number(dev)}:{lib.libusb_get_device_address(dev)}"
        finally:
            lib.libusb_free_device_list(devs, 1)

    def list_devices(self, ids: Optional[Sequence[Tuple[int, int]]] = None) -> List[UsbInfo]:
        want = {tuple(i) for i in ids} if ids else None
        return [UsbInfo(d.idVendor, d.idProduct, path) for _dev, d, path in self._walk() if want is None or (d.idVendor, d.idProduct) in want]

    def open(self, info: UsbInfo) -> UsbDevice:
        lib = self.lib
        for dev, d, path in self._walk():
            if path != info.path or (d.idVendor, d.idProduct) != info.ids:
                continue
            handle = ctypes.c_void_p()
            rc = lib.libusb_open(dev, ctypes.byref(handle))
            if rc == -3:
                raise UsbAccessError(f"{info}: permission denied (Linux: add a udev rule for this device)")
            if rc < 0:
                raise UsbAccessError(f"cannot open {info}: {LIBUSB_ERRORS.get(rc, rc)}")
            if hasattr(lib, "libusb_kernel_driver_active") and lib.libusb_kernel_driver_active(handle, 0) == 1:
                lib.libusb_detach_kernel_driver(handle, 0)
            lib.libusb_set_configuration(handle, 1)               # (an already configured device answers busy: fine)
            rc = lib.libusb_claim_interface(handle, 0)
            if rc < 0:
                lib.libusb_close(handle)
                raise UsbAccessError(f"cannot claim {info}: {LIBUSB_ERRORS.get(rc, rc)} (another program may be using it)")
            return LibUsbDevice(self, info, handle)
        raise UsbNoDevice(f"{info} is no longer present")


def default_backend() -> UsbBackend:
    """The native backend of this platform (WinUSB on Windows, libusb elsewhere)."""
    if sys.platform == "win32":
        return WinUsbBackend()
    return LibUsbBackend()
