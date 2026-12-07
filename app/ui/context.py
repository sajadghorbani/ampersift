"""AppContext: shared state for every panel (datasets, sync bus, selection, recorder)."""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from PyQt6 import QtCore

from ..analysis.rules import PatternRule
from ..config.settings import Settings
from ..devices.manager import SourceManager
from ..storage.power_stream import PowerStream
from ..storage.recording import Recorder, STATE_IDLE
from ..storage.series_stream import SeriesStream
from ..storage.session import Session
from .capture import CaptureRunner
from .channels import ScriptSignals, UartFields
from .sync import SyncBus

SourceRef = Tuple[str, str]          # (session_id, source_id)


@dataclass
class Selection:
    """What the Analysis panel works on: traces over a time window (display seconds)."""
    traces: List[SourceRef]
    t0_s: float
    t1_s: float
    explicit: bool = False           # True: user selected a window; False: the chart's visible range
    origin: object = None


class AppContext(QtCore.QObject):
    sessions_changed = QtCore.pyqtSignal()
    sources_changed = QtCore.pyqtSignal()
    selection_changed = QtCore.pyqtSignal()
    peaks_changed = QtCore.pyqtSignal()
    playhead_changed = QtCore.pyqtSignal()
    navigate = QtCore.pyqtSignal(float, str)             # t_s, session_id -> recenter views
    recording_changed = QtCore.pyqtSignal()
    status_message = QtCore.pyqtSignal(str)
    mode_changed = QtCore.pyqtSignal()                   # live <-> paused monitoring
    focus_source_changed = QtCore.pyqtSignal(str)        # device chosen in the sidebar (source id)
    live_window_changed = QtCore.pyqtSignal(float)

    simulate = False                                     # --simulate: the UI offers simulated sources (set before the window is built)

    def __init__(self, settings: Settings) -> None:
        super().__init__()
        self.settings = settings
        prefs = settings.prefs
        self.live = Session("Live", retention_s=float(prefs["retention_s"]), max_log_lines=int(prefs["max_log_lines"]),
                            session_id="live")
        self.rules: List[PatternRule] = settings.get_rules()
        self.manager = SourceManager(self.live, self.rules)
        self.uart_fields = UartFields(self)                  # numbers found in UART lines (the widget panels' "field" channels)
        self.script_signals = ScriptSignals()                # numbers scripts publish (the widget panels' "script" channels)
        self.sessions: Dict[str, Session] = {"live": self.live}
        self.bus = SyncBus(settings.data.get("sync_groups"))
        self.recorder: Optional[Recorder] = None
        self.selection: Optional[Selection] = None
        self.peaks: Dict[SourceRef, list] = {}
        self.playhead_s: Optional[float] = None
        self.playback_session: Optional[str] = None
        self.active_chart = None                 # chart panel the user touched last (feeds the Analysis panel)
        self.display_paused = False              # "paused monitoring": live displays freeze, acquisition continues
        self.focus_source: str = ""
        self.live_window_s: float = float(prefs.get("live_window_s", 60.0))
        self.display_factor: float = float(prefs.get("display_downsample", 1.0))   # 1 = auto (<= 1 column / pixel)
        self.active_profile: str = settings.data.get("active_profile", "")
        self.follow_hz = int(prefs.get("refresh_hz", 30))
        for spec in settings.get_sources():
            try:
                self.manager.add(spec)
            except ValueError:
                pass
        self.captures = CaptureRunner(self)                  # "when this happens, capture the scope" (analysis/capture_rules.py)

    # ------------------------------------------------------------- datasets
    def session(self, sid: str) -> Optional[Session]:
        return self.sessions.get(sid)

    def stream(self, ref: SourceRef) -> Optional[PowerStream]:
        s = self.sessions.get(ref[0])
        return s.streams.get(ref[1]) if s else None

    def series(self, ref: SourceRef) -> Optional[SeriesStream]:
        """The readings of a bench instrument (multimeter, power supply) of the live session or an opened recording."""
        s = self.sessions.get(ref[0])
        return s.series.get(ref[1]) if s else None

    def source_name(self, ref: SourceRef) -> str:
        s = self.sessions.get(ref[0])
        if not s:
            return ref[1]
        name = s.source_name(ref[1])
        return name if s.kind == "live" else f"{name} [{s.name}]"

    def source_color(self, ref: SourceRef) -> str:
        s = self.sessions.get(ref[0])
        return s.source_color(ref[1]) if s else "#aaaaaa"

    def display_s(self, session_id: str, t_ns: float) -> float:
        s = self.sessions.get(session_id)
        return (t_ns + (s.time_offset_ns if s else 0)) / 1e9

    def session_ns(self, session_id: str, t_s: float) -> float:
        s = self.sessions.get(session_id)
        return t_s * 1e9 - (s.time_offset_ns if s else 0)

    def all_power_refs(self) -> List[SourceRef]:
        out = []
        for sid, s in self.sessions.items():
            out.extend((sid, src) for src in s.stream_ids())
        return out

    def all_series_refs(self) -> List[SourceRef]:
        out = []
        for sid, s in self.sessions.items():
            out.extend((sid, src) for src in s.series_ids())
        return out

    def add_session(self, sess: Session) -> None:
        self.sessions[sess.id] = sess
        self.sessions_changed.emit()

    def close_session(self, sid: str) -> None:
        if sid == "live":
            return
        s = self.sessions.pop(sid, None)
        if s is not None:
            s.close()
        if self.playback_session == sid:
            self.playback_session, self.playhead_s = None, None
        self.peaks = {k: v for k, v in self.peaks.items() if k[0] != sid}
        if self.selection and any(t[0] == sid for t in self.selection.traces):
            self.selection = None
            self.selection_changed.emit()
        self.sessions_changed.emit()

    # ------------------------------------------------------------ selection
    def set_selection(self, sel: Optional[Selection]) -> None:
        self.selection = sel
        self.selection_changed.emit()

    def set_display_paused(self, paused: bool) -> None:
        if paused != self.display_paused:
            self.display_paused = paused
            self.mode_changed.emit()

    def set_focus_source(self, source_id: str) -> None:
        self.focus_source = source_id
        self.focus_source_changed.emit(source_id)

    def set_live_window(self, seconds: float) -> None:
        self.live_window_s = float(seconds)
        self.settings.prefs["live_window_s"] = self.live_window_s
        self.live_window_changed.emit(self.live_window_s)

    def set_display_factor(self, factor: float) -> None:
        self.display_factor = max(1.0, float(factor))
        self.settings.prefs["display_downsample"] = self.display_factor

    def update_view_selection(self, sel: Selection) -> None:
        """Silent update (no signal) used while a chart scrolls: consumers poll ``ctx.selection``."""
        cur = self.selection
        if cur is not None and cur.explicit and cur.origin is sel.origin:
            return                      # an explicit window on this chart wins over its visible range
        self.selection = sel

    def set_rules(self, rules: List[PatternRule]) -> None:
        self.rules = rules
        self.manager.set_rules(rules)
        self.settings.set_rules(rules)

    # ------------------------------------------------------------ recording
    def start_recording(self, name: str = "") -> Path:
        if self.recorder and self.recorder.state in ("recording", "paused"):
            raise RuntimeError("already recording")
        if self.recorder and self.recorder.state == "error":
            self.recorder.stop()                  # finish the failed one (flusher thread, manifest) before a new one
        root = self.settings.recordings_dir()
        root.mkdir(parents=True, exist_ok=True)
        self.recorder = Recorder(
            self.live, root, name or "session",
            sources_config=lambda: [s.to_dict() for s in self.manager.specs.values()],
            rules=lambda: [r.to_dict() for r in self.rules], hub=self.manager.hub)
        path = self.recorder.start()
        self.recording_changed.emit()
        return path

    def recording_state(self) -> str:
        return self.recorder.state if self.recorder else STATE_IDLE

    def save_settings(self) -> None:
        self.settings.set_sources(list(self.manager.specs.values()))
        self.settings.data["sync_groups"] = self.bus.to_dict()
        self.settings.data["active_profile"] = self.active_profile
        self.settings.set_rules(self.rules)
        self.settings.set_capture_rules(self.captures.rules)
        try:
            self.settings.save()
        except OSError as exc:
            self.status_message.emit(f"Could not save settings: {exc}")

    def shutdown(self) -> None:
        from ..publish import stop_all
        stop_all(self)
        if getattr(self, "unattended", None) is not None:
            self.unattended.shutdown()
        self.captures.shutdown()
        if self.recorder and self.recorder.state in ("recording", "paused", "error"):
            self.recorder.stop()
        self.manager.shutdown()
        for s in list(self.sessions.values()):
            s.close()
