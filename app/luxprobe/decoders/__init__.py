"""The decoders of LuxProbe. Importing this package registers the built-in ones; ``load_plugins()`` adds the user's."""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from typing import List, Optional

from . import clock, counter, dial, fourteen_segment, led, neural_meter, ocr, seven_segment                       # (importing them registers the decoders)
from .base import (BOOL, ENUM, NUMBER, TEXT, Decoder, History, Output, Param, ParamError, Patch, Reading, Shape, TeachError,
                   create_decoder, decoder_class, decoder_infos, decoder_kinds, register_decoder)

__all__ = ["BOOL", "ENUM", "NUMBER", "TEXT", "Decoder", "History", "Output", "Param", "ParamError", "Patch", "Reading", "Shape", "TeachError",
           "create_decoder", "decoder_class", "decoder_infos", "decoder_kinds", "register_decoder", "load_plugins", "plugin_folder",
           "clock", "counter", "dial", "fourteen_segment", "led", "neural_meter", "ocr", "seven_segment"]

ENTRY_POINT_GROUP = "ampersift.luxprobe.decoders"


def plugin_folder() -> Path:
    """``~/.ampersift/luxprobe``: every ``*.py`` file in it is imported by ``load_plugins`` (a file that registers decoders)."""
    return Path.home() / ".ampersift" / "luxprobe"


def load_plugins(folder: Optional[Path] = None) -> List[str]:
    """Import the decoder plugins: the python files of the plugin folder and the installed packages that declare the entry point group
    ``ampersift.luxprobe.decoders``. Returns what was loaded; a plugin that fails to import is skipped and named as ``"name: error"``."""
    loaded: List[str] = []
    folder = Path(folder) if folder is not None else plugin_folder()
    if folder.is_dir():
        for path in sorted(folder.glob("*.py")):
            name = f"luxprobe_plugin_{path.stem}"
            try:
                spec = importlib.util.spec_from_file_location(name, path)
                module = importlib.util.module_from_spec(spec)                                  # type: ignore[arg-type]
                sys.modules[name] = module
                spec.loader.exec_module(module)                                                 # type: ignore[union-attr]
                loaded.append(path.name)
            except Exception as exc:                                                            # (a broken plugin must not stop the others)
                sys.modules.pop(name, None)
                loaded.append(f"{path.name}: {exc}")
    try:
        from importlib.metadata import entry_points
        for ep in entry_points(group=ENTRY_POINT_GROUP):
            try:
                ep.load()
                loaded.append(ep.name)
            except Exception as exc:
                loaded.append(f"{ep.name}: {exc}")
    except Exception:                                                                           # (no metadata on this install: nothing to load)
        pass
    return loaded
