"""Where the bundled data files are (the oscilloscope firmware in ``app/assets/firmware``), in the source tree and in a frozen build."""
from __future__ import annotations

import sys
from pathlib import Path
from typing import Optional


def assets_dir() -> Path:
    """``app/assets``: next to the package, or inside the PyInstaller bundle."""
    frozen = getattr(sys, "_MEIPASS", None)
    if frozen:
        return Path(frozen) / "app" / "assets"
    return Path(__file__).resolve().parent.parent / "assets"


def firmware_dir(kind: str) -> Path:
    """The folder of the bundled firmware of a scope family: ``"hantek"`` (Cypress FX2 images) or ``"owon"`` (FPGA images)."""
    return assets_dir() / "firmware" / kind


def default_firmware(family: str) -> str:
    """The folder to offer as the firmware location of a scope family ("" when this installation does not have it)."""
    d = firmware_dir("hantek" if family == "hantek" else "owon")
    return str(d) if d.is_dir() else ""


def resolve_firmware_location(setting: str, family: str) -> Optional[str]:
    """The firmware file or folder to use: what the user set, else the bundled one (None when neither exists)."""
    s = (setting or "").strip()
    return s or default_firmware(family) or None
