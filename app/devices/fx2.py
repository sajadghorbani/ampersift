"""Cypress EZ-USB FX2 / FX2LP firmware loading (the Hantek 6022 has no firmware of its own: the host loads it into RAM at every power-up).

A freshly powered FX2 enumerates with Cypress' (or the vendor's) default ids and answers the built-in vendor request 0xA0, which reads
and writes its RAM. Loading is: hold the 8051 in reset (write 1 to CPUCS at 0xE600), write the image into RAM in chunks, release the
reset (write 0). The chip then re-enumerates as the instrument.

Files: Intel HEX (``.hex`` / ``.ihx``, what compilers and the OpenHantek project produce) and the raw image of sigrok's
``fx2lafw-*.fw`` (a flat binary loaded at address 0). The firmware itself is NOT part of this application: it is the property of
whoever made it (Hantek, the sigrok and OpenHantek projects) - point the application at a file or folder you have.
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from typing import Callable, List, Optional, Sequence, Tuple

from .usbnative import UsbDevice, UsbError, UsbStall

CPUCS = 0xE600
LOAD_REQUEST = 0xA0
CHUNK = 4096
#: FX2LP RAM the host can write while the 8051 is in reset: 16 kB program / data memory and 512 bytes of scratch.
WRITABLE = ((0x0000, 0x4000), (0xE000, 0xE200))


class FirmwareError(ValueError):
    """The firmware file is unusable."""


@dataclass
class FirmwareImage:
    name: str
    blocks: List[Tuple[int, bytes]] = field(default_factory=list)       # (address, data), sorted, not overlapping

    @property
    def size(self) -> int:
        return sum(len(b) for _a, b in self.blocks)

    def checksum(self) -> int:
        return sum(sum(b) for _a, b in self.blocks) & 0xFFFFFFFF

    def validate(self) -> None:
        if not self.blocks or not self.size:
            raise FirmwareError(f"{self.name} contains no data")
        end = -1
        for addr, data in self.blocks:
            if addr < end:
                raise FirmwareError(f"{self.name}: overlapping records at 0x{addr:04X}")
            end = addr + len(data)
            if not any(lo <= addr and addr + len(data) <= hi for lo, hi in WRITABLE):
                raise FirmwareError(
                    f"{self.name}: data at 0x{addr:04X}-0x{addr + len(data) - 1:04X} is outside the memory an FX2 lets the host write "
                    "(0x0000-0x3FFF and 0xE000-0xE1FF); this firmware needs a second-stage loader")


def parse_intel_hex(text: str, name: str = "firmware") -> FirmwareImage:
    """The data records of an Intel HEX file (record types 00 data, 01 end, 02 / 04 segment and linear address, 03 / 05 start address
    ignored). Every checksum is verified."""
    chunks: dict = {}
    base = 0
    done = False
    for n, raw in enumerate(text.splitlines(), 1):
        line = raw.strip()
        if not line:
            continue
        if not line.startswith(":"):
            raise FirmwareError(f"{name} line {n}: not an Intel HEX record")
        try:
            rec = bytes.fromhex(line[1:])
        except ValueError:
            raise FirmwareError(f"{name} line {n}: bad hex digits")
        if len(rec) < 5 or len(rec) != rec[0] + 5:
            raise FirmwareError(f"{name} line {n}: wrong record length")
        if sum(rec) & 0xFF:
            raise FirmwareError(f"{name} line {n}: checksum error")
        count, addr, kind = rec[0], (rec[1] << 8) | rec[2], rec[3]
        data = rec[4:4 + count]
        if kind == 0:
            chunks[base + addr] = data
        elif kind == 1:
            done = True
            break
        elif kind == 2:
            base = ((data[0] << 8) | data[1]) << 4
        elif kind == 4:
            base = ((data[0] << 8) | data[1]) << 16
    if not done:
        raise FirmwareError(f"{name}: no end-of-file record (truncated file?)")
    # merge adjacent records into blocks
    blocks: List[Tuple[int, bytes]] = []
    for addr in sorted(chunks):
        data = chunks[addr]
        if not data:
            continue
        if blocks and blocks[-1][0] + len(blocks[-1][1]) == addr:
            blocks[-1] = (blocks[-1][0], blocks[-1][1] + data)
        else:
            blocks.append((addr, data))
    return FirmwareImage(name, blocks)


def load_firmware(path: str) -> FirmwareImage:
    """Read a firmware file: Intel HEX (by content, whatever the extension) or a raw image loaded at address 0."""
    try:
        with open(path, "rb") as fh:
            raw = fh.read()
    except OSError as exc:
        raise FirmwareError(f"cannot read the firmware {path}: {exc}")
    name = os.path.basename(path)
    head = raw.lstrip()[:1]
    if head == b":":
        try:
            image = parse_intel_hex(raw.decode("ascii"), name)
        except UnicodeDecodeError:
            raise FirmwareError(f"{name} looks like Intel HEX but is not plain text")
    else:
        if len(raw) > 0x4000:
            raise FirmwareError(f"{name}: a raw image larger than 16 kB cannot be an FX2 firmware")
        image = FirmwareImage(name, [(0, raw)] if raw else [])
    image.validate()
    return image


def upload_firmware(dev: UsbDevice, image: FirmwareImage, verify: bool = True, log: Optional[Callable[[str], None]] = None) -> None:
    """Load ``image`` into the RAM of an FX2 and start it. The 8051 is held in reset while writing; with ``verify`` every chunk is read
    back (a chip that refuses reading, which some boot loaders do, is tolerated; a mismatch is an error)."""
    image.validate()
    say = log or (lambda _m: None)
    dev.control_out(LOAD_REQUEST, CPUCS, 0, b"\x01", 1000)
    for addr, data in image.blocks:
        for off in range(0, len(data), CHUNK):
            piece = data[off:off + CHUNK]
            at = addr + off
            sent = dev.control_out(LOAD_REQUEST, at, 0, piece, 2000)
            if sent != len(piece):
                raise UsbError(f"firmware write at 0x{at:04X}: {sent} of {len(piece)} bytes accepted")
            if verify:
                try:
                    back = dev.control_in(LOAD_REQUEST, at, 0, len(piece), 2000)
                except UsbStall:
                    verify = False
                    say("the chip does not answer read-back: not verifying")
                else:
                    if back != piece:
                        raise UsbError(f"firmware verification failed at 0x{at:04X}")
    dev.control_out(LOAD_REQUEST, CPUCS, 0, b"\x00", 1000)
    say(f"firmware loaded ({image.size} bytes); the device restarts")


# ------------------------------------------------------------------------------------------------ finding a firmware file
FIRMWARE_EXTENSIONS = (".hex", ".ihx", ".ihex", ".fw", ".bin")


def guess_flavour(path: str) -> str:
    """Which family a firmware file belongs to, by its name: ``sigrok`` (sigrok's fx2lafw-*, and the sample-rate codes of Hantek's
    own firmware) or ``openhantek`` (the OpenHantek6022 project's)."""
    n = os.path.basename(path).lower()
    if "fx2lafw" in n or "sigrok" in n:
        return "sigrok"
    if "openhantek" in n or "dso6022" in n or "dso-6022" in n:
        return "openhantek"
    return "sigrok"


def default_search_dirs() -> List[str]:
    dirs: List[str] = []
    try:
        from .assets import firmware_dir
        dirs.append(str(firmware_dir("hantek")))               # the firmware that comes with the application
    except Exception:
        pass
    try:
        from ..config.settings import config_dir
        dirs.append(str(config_dir() / "firmware"))
    except Exception:
        pass
    for env in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if base:
            dirs += [os.path.join(base, d) for d in ("OpenHantek6022", "OpenHantek", "sigrok", "PulseView", "Hantek", "sigrok-firmware")]
    home = os.path.expanduser("~")
    dirs += ["/usr/share/sigrok-firmware", "/usr/local/share/sigrok-firmware", "/usr/share/openhantek6022", "/usr/share/hantek6022",
             os.path.join(home, ".local", "share", "sigrok-firmware")]
    return dirs


def find_firmware(where: str, model_tokens: Sequence[str], search_default: bool = True, max_files: int = 4000) -> List[str]:
    """Firmware files for a model: ``where`` itself when it is a file, else the files in that folder (searched in depth) and the usual
    install folders whose name contains one of ``model_tokens`` (e.g. ``6022be``), best match first."""
    where = (where or "").strip()
    if where and os.path.isfile(where):
        return [where]
    roots = ([where] if where and os.path.isdir(where) else []) + (default_search_dirs() if (search_default or not where) else [])
    tokens = [t.lower() for t in model_tokens]
    found: List[Tuple[int, str]] = []
    seen = 0
    for root in roots:
        if not os.path.isdir(root):
            continue
        for dirpath, _dirs, files in os.walk(root):
            for f in files:
                seen += 1
                if seen > max_files:
                    break
                low = f.lower()
                if low.endswith(FIRMWARE_EXTENSIONS) and any(t in low.replace("-", "").replace("_", "") for t in tokens):
                    score = (0 if "fx2lafw" in low else 1 if "dso6022" in low else 2) + (0 if low.endswith((".fw", ".hex", ".ihx")) else 5)
                    found.append((score, os.path.join(dirpath, f)))
    found.sort()
    out: List[str] = []
    for _s, p in found:
        if p not in out:
            out.append(p)
    return out
