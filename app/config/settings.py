"""Persisted application settings (JSON, versioned, written atomically).

Stored in the user's config directory (``%APPDATA%\\ippk`` on Windows,
``~/.config/ippk`` elsewhere; override with the ``IPPK_CONFIG_DIR`` environment
variable):

    sources      saved device configurations (PPK2 / UART / simulated)
    profiles     named acquisition profiles: {name: {"sources": [...], "rules": [...]}}
    workspaces   named workspace presets: {name: <workspace state>}
    workspace    the layout open when the app last exited (restored on startup)
    rules        UART pattern rules
    sync_groups  {name: {"link_range": bool, "link_cursor": bool, "link_selection": bool}}
    prefs        retention, refresh rate, recording folder, ...
"""
from __future__ import annotations

import copy
import json
import os
import sys
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

from ..analysis.capture_rules import CaptureRule
from ..analysis.rules import PatternRule
from ..devices.specs import SourceSpec

SCHEMA_VERSION = 1

DEFAULT_PREFS: Dict[str, Any] = {
    "retention_s": 120.0,          # live raw buffer per PPK2 (seconds)
    "max_log_lines": 500_000,      # live UART lines kept in memory
    "refresh_hz": 30,
    "recordings_dir": "",          # empty = default under Documents
    "restore_workspace": True,
    "chart_points_per_px": 1.0,
    "live_window_s": 60.0,         # how much recent data live charts show
    "display_downsample": 1.0,     # 1 = automatic (about one min/max column per pixel); N = N-times coarser
}

DEFAULT_SYNC = {name: {"link_range": True, "link_cursor": True, "link_selection": True} for name in "ABCD"}


def config_dir() -> Path:
    env = os.environ.get("IPPK_CONFIG_DIR")
    if env:
        return Path(env)
    if sys.platform == "win32":
        return Path(os.environ.get("APPDATA", str(Path.home()))) / "ippk"
    return Path(os.environ.get("XDG_CONFIG_HOME", str(Path.home() / ".config"))) / "ippk"


def default_recordings_dir() -> Path:
    docs = Path.home() / "Documents"
    return (docs if docs.exists() else Path.home()) / "IPPK Recordings"


class Settings:
    def __init__(self, path: Optional[Path] = None) -> None:
        self.path = Path(path) if path else config_dir() / "settings.json"
        self.data: Dict[str, Any] = self._defaults()
        self.load_warning = ""

    @staticmethod
    def _defaults() -> Dict[str, Any]:
        return {
            "schema_version": SCHEMA_VERSION, "sources": [], "profiles": {}, "workspaces": {}, "workspace": None,
            "rules": [], "capture_rules": [], "automations": [], "sync_groups": copy.deepcopy(DEFAULT_SYNC), "prefs": dict(DEFAULT_PREFS),
        }

    # ------------------------------------------------------------------ io
    def load(self) -> None:
        if not self.path.exists():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                raise ValueError("settings root must be an object")
        except (ValueError, OSError) as exc:
            bak = self.path.with_suffix(f".corrupt-{int(time.time())}.json")
            try:
                os.replace(self.path, bak)
            except OSError:
                pass
            self.load_warning = f"Settings file was unreadable ({exc}); defaults were loaded. A copy was kept as {bak.name}."
            return
        raw = self._migrate(raw)
        merged = self._defaults()
        for k, v in raw.items():
            if k == "prefs" and isinstance(v, dict):
                merged["prefs"].update(v)
            elif k == "sync_groups" and isinstance(v, dict):
                merged["sync_groups"].update(v)
            elif k in ("prefs", "sync_groups", "profiles", "workspaces", "sources", "rules", "capture_rules", "automations")                     and not isinstance(v, type(merged[k])):
                continue                               # wrong container type in a hand-edited file: keep the default
            else:
                merged[k] = v
        self.data = merged

    def _migrate(self, raw: dict) -> dict:
        try:
            v = int(raw.get("schema_version", 0))
        except (TypeError, ValueError):
            v = 0
        if v > SCHEMA_VERSION:
            self.load_warning = ("Settings were written by a newer version of the application; "
                                 "unknown fields are preserved but may be ignored.")
        raw["schema_version"] = max(v, SCHEMA_VERSION) if v <= SCHEMA_VERSION else v
        return raw

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2), encoding="utf-8")
        os.replace(tmp, self.path)

    # ------------------------------------------------------------ accessors
    @property
    def prefs(self) -> Dict[str, Any]:
        return self.data["prefs"]

    def recordings_dir(self) -> Path:
        p = self.prefs.get("recordings_dir") or ""
        return Path(p) if p else default_recordings_dir()

    def get_sources(self) -> List[SourceSpec]:
        out = []
        for d in self.data.get("sources", []):
            try:
                out.append(SourceSpec.from_dict(d))
            except TypeError:
                continue
        return out

    def set_sources(self, specs: List[SourceSpec]) -> None:
        self.data["sources"] = [s.to_dict() for s in specs]

    def get_rules(self) -> List[PatternRule]:
        out = []
        for d in self.data.get("rules", []):
            try:
                out.append(PatternRule.from_dict(d))
            except TypeError:
                continue
        return out

    def set_rules(self, rules: List[PatternRule]) -> None:
        self.data["rules"] = [r.to_dict() for r in rules]

    def get_capture_rules(self) -> List[CaptureRule]:
        out = []
        for d in self.data.get("capture_rules", []):
            try:
                out.append(CaptureRule.from_dict(d))
            except (TypeError, AttributeError):
                continue
        return out

    def set_capture_rules(self, rules: List[CaptureRule]) -> None:
        self.data["capture_rules"] = [r.to_dict() for r in rules]

    # profiles ------------------------------------------------------------
    def profile_names(self) -> List[str]:
        return sorted(self.data["profiles"])

    def save_profile(self, name: str, specs: List[SourceSpec], rules: List[PatternRule]) -> None:
        self.data["profiles"][name] = {"sources": [s.to_dict() for s in specs], "rules": [r.to_dict() for r in rules]}

    def load_profile(self, name: str):
        p = self.data["profiles"][name]
        specs = [SourceSpec.from_dict(d) for d in p.get("sources", [])]
        rules = [PatternRule.from_dict(d) for d in p.get("rules", [])]
        return specs, rules

    def delete_profile(self, name: str) -> None:
        self.data["profiles"].pop(name, None)

    # workspaces ----------------------------------------------------------
    def workspace_names(self) -> List[str]:
        return sorted(self.data["workspaces"])

    def save_workspace(self, name: str, state: dict) -> None:
        self.data["workspaces"][name] = state

    def delete_workspace(self, name: str) -> None:
        self.data["workspaces"].pop(name, None)
