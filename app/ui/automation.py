"""Automation buttons: user-defined buttons (caption, colour, shell command) in the sidebar.

Each button runs its command in the background (``QProcess``: the UI never blocks), collects the output, and reports the
exit status. Clicking a running button stops it. The commands are the user's own configuration, stored in the settings
file (``automations``); nothing is ever run automatically.

Environment given to every command (all optional, empty when not applicable):

``IPPK_RECORDINGS_DIR``   folder new recordings are written to
``IPPK_RECORDING_PATH``   the recording in progress
``IPPK_SELECTION_START_S`` / ``IPPK_SELECTION_END_S``   the selected window, seconds on the session timeline
``IPPK_DEVICES``          comma separated names of the configured PPK2 / UART sources
"""
from __future__ import annotations

import os
import shutil
import time
import uuid
from pathlib import Path
from typing import Dict, List, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme
from .context import AppContext
from .colorpick import SWATCHES, TEXT_SWATCHES, SwatchPicker
from .widgets import section

Qt = QtCore.Qt
MAX_OUTPUT_CHARS = 400_000
SHELLS = (("bash", "bash"), ("powershell", "PowerShell"), ("cmd", "cmd.exe"))
PALETTE = ["#2f7bff", "#21c07a", "#ff9f43", "#ff5d73", "#a78bfa", "#22d3ee", "#ffd23f", "#64748b"]


def find_bash() -> Optional[str]:
    """Git for Windows' bash first (the WSL launcher in System32 / WindowsApps behaves differently), then PATH."""
    cands: List[str] = []
    git = shutil.which("git")
    if git:
        g = Path(git).resolve()
        for up in (g.parent.parent, g.parent.parent.parent):          # ...\Git\cmd\git.exe, ...\Git\mingw64\bin\git.exe
            cands += [str(up / "bin" / "bash.exe"), str(up / "usr" / "bin" / "bash.exe")]
    for root in (os.environ.get("ProgramFiles", r"C:\Program Files"), os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")):
        cands += [str(Path(root) / "Git" / "bin" / "bash.exe"), str(Path(root) / "Git" / "usr" / "bin" / "bash.exe")]
    for c in cands:
        if os.path.isfile(c):
            return c
    found = shutil.which("bash")
    if found:
        low = found.lower()
        if "windowsapps" not in low and not low.endswith(r"system32\bash.exe"):
            return found
    return found                                                          # (may be the WSL launcher: better than nothing)


def contrast_text(hex_color: str) -> str:
    c = QtGui.QColor(hex_color)
    lum = 0.299 * c.red() + 0.587 * c.green() + 0.114 * c.blue()
    return "#0b1220" if lum > 150 else "#ffffff"


def new_automation(caption: str = "", color: Optional[str] = None, command: str = "") -> Dict:
    return {"id": uuid.uuid4().hex[:8], "caption": caption, "color": color or PALETTE[0], "text_color": "", "command": command,
            "shell": "bash", "cwd": "", "confirm": False, "show_output": False}


def text_color_of(cfg: Dict) -> str:
    """The chosen text colour, or black / white picked for contrast against the button colour."""
    return cfg.get("text_color") or contrast_text(cfg.get("color", PALETTE[0]))


# ---------------------------------------------------------------------------------------------------- runner
class AutomationRunner(QtCore.QObject):
    started = QtCore.pyqtSignal(str)
    output = QtCore.pyqtSignal(str, str)                  # id, text
    finished = QtCore.pyqtSignal(str, int, float)         # id, exit code (-1: failed to start / killed), seconds

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self._procs: Dict[str, QtCore.QProcess] = {}
        self._t0: Dict[str, float] = {}
        self._out: Dict[str, str] = {}

    def is_running(self, aid: str) -> bool:
        return aid in self._procs

    def last_output(self, aid: str) -> str:
        return self._out.get(aid, "")

    def environment(self) -> QtCore.QProcessEnvironment:
        env = QtCore.QProcessEnvironment.systemEnvironment()
        ctx = self.ctx
        rec = getattr(ctx.recorder, "path", None) if ctx.recorder is not None else None
        env.insert("IPPK_RECORDINGS_DIR", str(ctx.settings.recordings_dir()))
        env.insert("IPPK_RECORDING_PATH", str(rec) if rec else "")
        sel = ctx.selection
        env.insert("IPPK_SELECTION_START_S", f"{sel.t0_s:.6f}" if sel else "")
        env.insert("IPPK_SELECTION_END_S", f"{sel.t1_s:.6f}" if sel else "")
        env.insert("IPPK_DEVICES", ",".join(s.name for s in ctx.manager.specs.values()))
        return env

    def _command_line(self, cfg: Dict):
        cmd, shell = cfg.get("command", ""), cfg.get("shell", "bash")
        if shell == "bash":
            exe = find_bash()
            if not exe:
                return None, ("bash was not found.\nInstall Git for Windows (it brings Git Bash) or WSL, or pick "
                              "PowerShell / cmd.exe for this button.")
            return exe, ["-c", cmd]
        if shell == "powershell":
            exe = shutil.which("pwsh") or shutil.which("powershell") or "powershell"
            return exe, ["-NoProfile", "-NonInteractive", "-Command", cmd]
        return os.environ.get("COMSPEC", "cmd.exe"), ["/c", cmd]

    def run(self, cfg: Dict) -> bool:
        aid = cfg["id"]
        if aid in self._procs:
            return False
        self._out[aid] = ""
        exe, args = self._command_line(cfg)
        if exe is None:
            self._out[aid] = args + "\n"
            self.output.emit(aid, self._out[aid])
            self.finished.emit(aid, -1, 0.0)
            return False
        proc = QtCore.QProcess(self)
        proc.setProcessEnvironment(self.environment())
        cwd = cfg.get("cwd") or ""
        if cwd and os.path.isdir(cwd):
            proc.setWorkingDirectory(cwd)
        proc.setProcessChannelMode(QtCore.QProcess.ProcessChannelMode.MergedChannels)
        proc.readyReadStandardOutput.connect(lambda a=aid, p=proc: self._read(a, p))
        proc.finished.connect(lambda code, status, a=aid: self._done(a, code, status))
        proc.errorOccurred.connect(lambda err, a=aid: self._error(a, err))
        self._procs[aid] = proc
        self._t0[aid] = time.perf_counter()
        proc.start(exe, args)
        self.started.emit(aid)
        return True

    def stop(self, aid: str) -> None:
        proc = self._procs.get(aid)
        if proc is None:
            return
        proc.terminate()
        QtCore.QTimer.singleShot(1500, lambda p=proc: p.kill() if p.state() != QtCore.QProcess.ProcessState.NotRunning else None)

    def stop_all(self) -> None:
        for aid, proc in list(self._procs.items()):
            proc.kill()
            proc.waitForFinished(500)

    def _append(self, aid: str, text: str) -> None:
        cur = self._out.get(aid, "") + text
        self._out[aid] = cur[-MAX_OUTPUT_CHARS:]
        self.output.emit(aid, text)

    def _read(self, aid: str, proc: QtCore.QProcess) -> None:
        data = bytes(proc.readAllStandardOutput())
        if data:
            self._append(aid, data.decode("utf-8", errors="replace"))

    def _done(self, aid: str, code: int, status) -> None:
        proc = self._procs.pop(aid, None)
        if proc is not None:
            self._read(aid, proc)
            proc.deleteLater()
        secs = time.perf_counter() - self._t0.pop(aid, time.perf_counter())
        crashed = status == QtCore.QProcess.ExitStatus.CrashExit
        self.finished.emit(aid, -1 if crashed else int(code), secs)

    def _error(self, aid: str, err) -> None:
        if err == QtCore.QProcess.ProcessError.FailedToStart:
            proc = self._procs.pop(aid, None)
            self._append(aid, f"Could not start the shell: {proc.errorString() if proc else err}\n")
            if proc is not None:
                proc.deleteLater()
            self._t0.pop(aid, None)
            self.finished.emit(aid, -1, 0.0)


# ---------------------------------------------------------------------------------------------------- dialogs
class AutomationDialog(QtWidgets.QDialog):
    def __init__(self, parent, cfg: Dict) -> None:
        super().__init__(parent)
        self.setWindowTitle("Automation button")
        self.setMinimumWidth(520)
        self.cfg = dict(cfg)
        form = QtWidgets.QFormLayout()
        self.caption = QtWidgets.QLineEdit(cfg.get("caption", ""))
        self.caption.setPlaceholderText("e.g. Flash firmware")
        form.addRow("Caption", self.caption)
        # both colours are chosen the same way: swatches (or a #rrggbb) - no colour-picker dialog
        self.color = SwatchPicker(cfg.get("color", PALETTE[0]), SWATCHES[:16])
        self.color.changed.connect(lambda _c: self._refresh_preview())
        form.addRow("Button colour", self.color)
        self.text_color = SwatchPicker(cfg.get("text_color") or contrast_text(cfg.get("color", PALETTE[0])), TEXT_SWATCHES)
        self._auto_text = not cfg.get("text_color")
        self.text_color.changed.connect(lambda _c: self.auto_text.setChecked(False))       # choosing a colour ends "automatic"
        self.auto_text = QtWidgets.QCheckBox("Automatic")
        self.auto_text.setToolTip("Black or white text, whichever reads best on the button colour")
        self.auto_text.setChecked(self._auto_text)
        self.auto_text.toggled.connect(self._auto_text_toggled)
        self.preview = QtWidgets.QLabel("Preview")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.preview.setFixedHeight(28)
        form.addRow("Text colour", self.text_color)
        trow = QtWidgets.QHBoxLayout()
        trow.addWidget(self.auto_text, 1)
        trow.addWidget(self.preview)
        form.addRow("", trow)
        self.caption.textChanged.connect(self._refresh_preview)
        self.shell = QtWidgets.QComboBox()
        for key, label in SHELLS:
            self.shell.addItem(label, key)
        self.shell.setCurrentIndex(max(0, self.shell.findData(cfg.get("shell", "bash"))))
        form.addRow("Shell", self.shell)
        self.command = QtWidgets.QPlainTextEdit(cfg.get("command", ""))
        self.command.setFont(theme.mono_font(9))
        self.command.setMinimumHeight(110)
        self.command.setPlaceholderText("west flash && echo done")
        env_tip = ("Environment variables available to the command:\n"
                   "  IPPK_RECORDINGS_DIR, IPPK_RECORDING_PATH,\n"
                   "  IPPK_SELECTION_START_S, IPPK_SELECTION_END_S, IPPK_DEVICES\n\n"
                   "The output window always opens when a command fails.\nClicking a running button stops it.")
        self.command.setToolTip(env_tip)
        form.addRow("Command", self.command)
        form.labelForField(self.command).setToolTip(env_tip)
        self.cwd = QtWidgets.QLineEdit(cfg.get("cwd", ""))
        self.cwd.setPlaceholderText("(empty = the application's folder)")
        browse = QtWidgets.QPushButton("Browse")
        browse.clicked.connect(self._browse)
        crow = QtWidgets.QHBoxLayout()
        crow.addWidget(self.cwd, 1)
        crow.addWidget(browse)
        form.addRow("Working folder", crow)
        self.confirm = QtWidgets.QCheckBox("Ask before running")
        self.confirm.setToolTip("Show a confirmation each time the button is clicked")
        self.confirm.setChecked(bool(cfg.get("confirm")))
        self.show_output = QtWidgets.QCheckBox("Show output while running")
        self.show_output.setToolTip("Open the output window when the command starts (it always opens when the command fails)")
        self.show_output.setChecked(bool(cfg.get("show_output")))
        form.addRow("", self.confirm)
        form.addRow("", self.show_output)
        self.error = QtWidgets.QLabel("")
        self.error.setStyleSheet(f"color:{theme.ERR};")
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._accept)
        bb.rejected.connect(self.reject)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(self.error)
        lay.addWidget(bb)
        self._refresh_preview()

    def _set_color(self, h: str) -> None:
        self.color.set_color(h)
        self._refresh_preview()

    def _auto_text_toggled(self, on: bool) -> None:
        self._auto_text = on
        self._refresh_preview()

    def _chosen_text_color(self) -> str:
        return contrast_text(self.color.color) if self._auto_text else self.text_color.color

    def _refresh_preview(self, *_a) -> None:
        if self._auto_text:
            self.text_color.set_color(contrast_text(self.color.color))
        self.preview.setText(self.caption.text().strip() or "Preview")
        self.preview.setStyleSheet(f"background:{self.color.color}; color:{self._chosen_text_color()}; border-radius:6px; "
                                   f"padding:2px 12px; font-weight:600;")

    def _browse(self) -> None:
        d = QtWidgets.QFileDialog.getExistingDirectory(self, "Working folder", self.cwd.text() or str(Path.home()))
        if d:
            self.cwd.setText(d)

    def _accept(self) -> None:
        if not self.caption.text().strip():
            self.error.setText("Give the button a caption.")
            return
        if not self.command.toPlainText().strip():
            self.error.setText("Enter the command to run.")
            return
        if self.cwd.text().strip() and not os.path.isdir(self.cwd.text().strip()):
            self.error.setText("The working folder does not exist.")
            return
        self.accept()

    def result_cfg(self) -> Dict:
        c = dict(self.cfg)
        c.update(caption=self.caption.text().strip(), color=self.color.color,
                 text_color="" if self._auto_text else self.text_color.color, command=self.command.toPlainText().rstrip(),
                 shell=self.shell.currentData(), cwd=self.cwd.text().strip(), confirm=self.confirm.isChecked(),
                 show_output=self.show_output.isChecked())
        return c


class OutputDialog(QtWidgets.QDialog):
    """Live output of one automation (non-modal)."""

    def __init__(self, parent, runner: AutomationRunner, cfg: Dict) -> None:
        super().__init__(parent)
        self.runner, self.aid = runner, cfg["id"]
        self.setWindowTitle(f"Output - {cfg.get('caption', '')}")
        self.resize(720, 420)
        self.text = QtWidgets.QPlainTextEdit()
        self.text.setReadOnly(True)
        self.text.setFont(theme.mono_font(9))
        self.text.setMaximumBlockCount(20000)
        self.text.setPlainText(runner.last_output(self.aid))
        self.status = QtWidgets.QLabel("")
        self.status.setProperty("dim", True)
        self.stop_btn = QtWidgets.QPushButton("Stop")
        self.stop_btn.clicked.connect(lambda: runner.stop(self.aid))
        copy = QtWidgets.QPushButton("Copy")
        copy.clicked.connect(lambda: QtWidgets.QApplication.clipboard().setText(self.text.toPlainText()))
        row = QtWidgets.QHBoxLayout()
        row.addWidget(self.status, 1)
        row.addWidget(copy)
        row.addWidget(self.stop_btn)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(self.text, 1)
        lay.addLayout(row)
        runner.output.connect(self._on_output)
        runner.started.connect(self._refresh)
        runner.finished.connect(self._on_finished)
        self._refresh()

    def _on_output(self, aid: str, text: str) -> None:
        if aid == self.aid:
            self.text.moveCursor(QtGui.QTextCursor.MoveOperation.End)
            self.text.insertPlainText(text)
            self.text.moveCursor(QtGui.QTextCursor.MoveOperation.End)

    def _on_finished(self, aid: str, code: int, secs: float) -> None:
        if aid == self.aid:
            self.status.setText(f"finished - exit code {code}, {secs:.1f} s" if code >= 0 else "failed or stopped")
            self._refresh()

    def _refresh(self, *_a) -> None:
        running = self.runner.is_running(self.aid)
        self.stop_btn.setEnabled(running)
        if running:
            self.status.setText("running …")

    def closeEvent(self, ev) -> None:
        for sig, slot in ((self.runner.output, self._on_output), (self.runner.started, self._refresh),
                          (self.runner.finished, self._on_finished)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        super().closeEvent(ev)


# ---------------------------------------------------------------------------------------------------- layout + panel
class FlowLayout(QtWidgets.QLayout):
    """Left-to-right layout that wraps onto new rows (the automation buttons)."""

    def __init__(self, parent=None, spacing: int = 6) -> None:
        super().__init__(parent)
        self._items: list = []
        self._sp = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item) -> None:
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, i):
        return self._items[i] if 0 <= i < len(self._items) else None

    def takeAt(self, i):
        return self._items.pop(i) if 0 <= i < len(self._items) else None

    def hasHeightForWidth(self) -> bool:
        return True

    def heightForWidth(self, w: int) -> int:
        return self._do(QtCore.QRect(0, 0, w, 0), True)

    def setGeometry(self, rect) -> None:
        super().setGeometry(rect)
        self._do(rect, False)

    def sizeHint(self) -> QtCore.QSize:
        return self.minimumSize()

    def minimumSize(self) -> QtCore.QSize:
        s = QtCore.QSize(0, 0)
        for it in self._items:
            s = s.expandedTo(it.minimumSize())
        m = self.contentsMargins()
        return s + QtCore.QSize(m.left() + m.right(), m.top() + m.bottom())

    def _do(self, rect, test: bool) -> int:
        m = self.contentsMargins()
        r = rect.adjusted(m.left(), m.top(), -m.right(), -m.bottom())
        x, y, row_h = r.x(), r.y(), 0
        for it in self._items:
            hint = it.sizeHint()
            w = min(hint.width(), r.width())
            if x + w > r.right() + 1 and row_h > 0:
                x, y, row_h = r.x(), y + row_h + self._sp, 0
            if not test:
                it.setGeometry(QtCore.QRect(QtCore.QPoint(x, y), QtCore.QSize(w, hint.height())))
            x += w + self._sp
            row_h = max(row_h, hint.height())
        return y + row_h - rect.y() + m.bottom()


MIME = "application/x-ampersift-automation"
EDGE_PX = 7
MIN_W, MIN_H, MAX_H, AUTO_H = 56, 24, 96, 30


class AutomationButton(QtWidgets.QPushButton):
    """A coloured button. Drag its right / bottom edge to resize it (double-click the right edge: automatic width),
    drag the button itself to move it to another place."""

    resized = QtCore.pyqtSignal(str)             # id, after the user finished resizing

    def __init__(self, cfg: Dict) -> None:
        super().__init__()
        self.cfg = cfg
        self.state = ""                          # "", "running", "ok", "fail"
        self.setMouseTracking(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        # Preferred (not Minimum): with Minimum Qt treats sizeHint() as the smallest size, and a "full width" hint of 100000
        # would then force the whole sidebar to that width.
        self.setSizePolicy(QtWidgets.QSizePolicy.Policy.Preferred, QtWidgets.QSizePolicy.Policy.Fixed)
        self.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._press: Optional[QtCore.QPoint] = None
        self._mode = ""
        self._start = QtCore.QSize()
        self._resizing = False
        self.refresh()

    # ---- size
    def sizeHint(self) -> QtCore.QSize:
        fm = self.fontMetrics()
        auto_w = min(fm.horizontalAdvance(self._label()) + 30, 300)
        if self.cfg.get("full"):
            w = 100_000                          # the flow layout clamps this to the row width
        else:
            w = int(self.cfg.get("w") or 0) or auto_w
        return QtCore.QSize(max(MIN_W, w), int(self.cfg.get("h") or 0) or AUTO_H)

    def minimumSizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(MIN_W, MIN_H)

    def _label(self) -> str:
        mark = {"running": "⏵ ", "ok": "✓ ", "fail": "✗ "}.get(self.state, "")
        return mark + self.cfg.get("caption", "")

    def refresh(self, cfg: Optional[Dict] = None) -> None:
        if cfg is not None:
            self.cfg = cfg
        col = self.cfg.get("color", PALETTE[0])
        fg = text_color_of(self.cfg)
        border = {"running": "#ffffff", "ok": "#35d07f", "fail": "#ff5d73"}.get(self.state, "transparent")
        self.setText(self._label())
        self.setStyleSheet(f"QPushButton{{background:{col}; color:{fg}; border:2px solid {border}; border-radius:7px;"
                           f" padding:2px 8px; font-weight:600;}}"
                           f"QPushButton:hover{{border-color:#ffffff;}} QPushButton:pressed{{padding-top:4px;}}")
        cmd = self.cfg.get("command", "")
        self.setToolTip(f"{self.cfg.get('caption', '')}\n[{self.cfg.get('shell', 'bash')}] {cmd[:300]}"
                        + ("\nClick again to stop." if self.state == "running" else "")
                        + "\nDrag the edge to resize, drag the button to move it.")
        self.updateGeometry()

    # ---- mouse: edges resize, a drag elsewhere reorders
    def _edge(self, pos: QtCore.QPoint) -> str:
        m = ""
        if pos.x() >= self.width() - EDGE_PX:
            m += "r"
        if pos.y() >= self.height() - EDGE_PX:
            m += "b"
        return m

    def mousePressEvent(self, ev) -> None:
        if ev.button() == Qt.MouseButton.LeftButton:
            self._press = ev.position().toPoint()
            self._mode = self._edge(self._press)
            self._start = self.size()
            self._resizing = False
            if self._mode:
                ev.accept()                       # an edge press resizes, it never "clicks"
                return
        super().mousePressEvent(ev)

    def mouseMoveEvent(self, ev) -> None:
        pos = ev.position().toPoint()
        if not (ev.buttons() & Qt.MouseButton.LeftButton) or self._press is None:
            e = self._edge(pos)
            self.setCursor({"r": Qt.CursorShape.SizeHorCursor, "b": Qt.CursorShape.SizeVerCursor,
                            "rb": Qt.CursorShape.SizeFDiagCursor}.get(e, Qt.CursorShape.PointingHandCursor))
            return super().mouseMoveEvent(ev)
        d = pos - self._press
        if self._mode:
            self._resizing = True
            if "r" in self._mode:
                limit = max(MIN_W, (self.parentWidget().width() if self.parentWidget() else 400) - 2)
                self.cfg["w"] = int(max(MIN_W, min(limit, self._start.width() + d.x())))
                self.cfg.pop("full", None)
            if "b" in self._mode:
                self.cfg["h"] = int(max(MIN_H, min(MAX_H, self._start.height() + d.y())))
            self.updateGeometry()
            lay = self.parentWidget().layout() if self.parentWidget() else None
            if lay is not None:
                lay.invalidate()
                lay.activate()
            return
        if d.manhattanLength() > 8 and not self._resizing:
            self._start_drag(pos)

    def mouseReleaseEvent(self, ev) -> None:
        was = self._resizing
        self._press, self._mode, self._resizing = None, "", False
        if was:
            self.resized.emit(self.cfg["id"])
            ev.accept()
            return
        super().mouseReleaseEvent(ev)

    def mouseDoubleClickEvent(self, ev) -> None:
        if self._edge(ev.position().toPoint()) == "r":
            self.cfg.pop("w", None)
            self.cfg.pop("full", None)
            self.updateGeometry()
            self.resized.emit(self.cfg["id"])
            ev.accept()
            return
        super().mouseDoubleClickEvent(ev)

    def _start_drag(self, pos: QtCore.QPoint) -> None:
        self.setDown(False)
        drag = QtGui.QDrag(self)
        mime = QtCore.QMimeData()
        mime.setData(MIME, self.cfg["id"].encode())
        drag.setMimeData(mime)
        drag.setPixmap(self.grab())
        drag.setHotSpot(pos)
        self._press = None
        drag.exec(Qt.DropAction.MoveAction)


class FlowHost(QtWidgets.QWidget):
    """Container of the buttons: accepts a dragged button and shows where it will land."""

    moved = QtCore.pyqtSignal(str, int)          # id, new index

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self._bar = QtWidgets.QFrame(self)
        self._bar.setStyleSheet(f"background:{theme.ACCENT}; border-radius:1px;")
        self._bar.hide()

    def buttons(self) -> list:
        lay = self.layout()
        return [lay.itemAt(i).widget() for i in range(lay.count()) if lay.itemAt(i).widget() is not None] if lay else []

    def index_at(self, pos: QtCore.QPoint) -> int:
        for i, b in enumerate(self.buttons()):
            r = b.geometry()
            if pos.y() < r.top():
                return i
            if pos.y() <= r.bottom() and pos.x() < r.center().x():
                return i
        return len(self.buttons())

    def _show_bar(self, idx: int) -> None:
        btns = self.buttons()
        if not btns:
            return
        if idx < len(btns):
            r = btns[idx].geometry()
            x, y, h = r.left() - 4, r.top(), r.height()
        else:
            r = btns[-1].geometry()
            x, y, h = r.right() + 2, r.top(), r.height()
        self._bar.setGeometry(max(0, x), y, 3, h)
        self._bar.show()
        self._bar.raise_()

    def dragEnterEvent(self, ev) -> None:
        if ev.mimeData().hasFormat(MIME):
            ev.acceptProposedAction()

    def dragMoveEvent(self, ev) -> None:
        if ev.mimeData().hasFormat(MIME):
            ev.acceptProposedAction()
            self._show_bar(self.index_at(ev.position().toPoint()))

    def dragLeaveEvent(self, ev) -> None:
        self._bar.hide()

    def dropEvent(self, ev) -> None:
        self._bar.hide()
        if ev.mimeData().hasFormat(MIME):
            aid = bytes(ev.mimeData().data(MIME)).decode()
            ev.acceptProposedAction()
            self.moved.emit(aid, self.index_at(ev.position().toPoint()))


class AutomationPanel(QtWidgets.QWidget):
    """The sidebar's lower part: a header with + and the wrapped list of automation buttons."""

    def __init__(self, ctx: AppContext) -> None:
        super().__init__()
        self.ctx = ctx
        self.runner = AutomationRunner(ctx)
        self._buttons: Dict[str, AutomationButton] = {}
        self._dialogs: Dict[str, OutputDialog] = {}
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(10, 0, 14, 6)
        outer.setSpacing(2)
        outer.addWidget(section("Automation", "bolt", ("Add", self.add, "Add an automation button")))
        self.scroll = QtWidgets.QScrollArea()
        self.scroll.setWidgetResizable(True)
        self.scroll.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        self.scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.body = FlowHost()
        self.flow = FlowLayout(self.body)
        self.body.moved.connect(self._dropped)
        self.hint = QtWidgets.QLabel("No buttons yet - press Add")
        self.hint.setToolTip("An automation button runs a shell command with one click (flash the board, start a test script ...)")
        self.hint.setWordWrap(True)
        self.hint.setProperty("dim", True)
        self.hint.setStyleSheet("font-size:8.5pt;")
        wrap = QtWidgets.QVBoxLayout()
        wrap.setContentsMargins(0, 0, 4, 0)
        host = QtWidgets.QWidget()
        wrap.addWidget(self.hint)
        wrap.addWidget(self.body)
        wrap.addStretch(1)
        host.setLayout(wrap)
        self.scroll.setWidget(host)
        outer.addWidget(self.scroll, 1)
        self.runner.started.connect(lambda aid: self._set_state(aid, "running"))
        self.runner.finished.connect(self._finished)
        self.rebuild()

    # ------------------------------------------------------------------ data
    def items(self) -> List[Dict]:
        return self.ctx.settings.data.setdefault("automations", [])

    def _save(self) -> None:
        self.ctx.save_settings()

    def rebuild(self) -> None:
        for b in self._buttons.values():
            self.flow.removeWidget(b)
            b.deleteLater()
        self._buttons.clear()
        for cfg in self.items():
            b = AutomationButton(cfg)
            b.clicked.connect(lambda _=False, a=cfg["id"]: self.trigger(a))
            b.resized.connect(lambda _a: self._save())
            b.customContextMenuRequested.connect(lambda pos, a=cfg["id"], w=b: self._menu(a, w.mapToGlobal(pos)))
            self._buttons[cfg["id"]] = b
            self.flow.addWidget(b)
            if self.runner.is_running(cfg["id"]):
                b.state = "running"
                b.refresh()
        self.hint.setVisible(not self.items())
        self.body.updateGeometry()

    def _cfg(self, aid: str) -> Optional[Dict]:
        return next((c for c in self.items() if c["id"] == aid), None)

    # ------------------------------------------------------------------ actions
    def add(self) -> None:
        used = {c.get("color") for c in self.items()}
        color = next((c for c in PALETTE if c not in used), PALETTE[len(self.items()) % len(PALETTE)])
        dlg = AutomationDialog(self, new_automation(color=color))
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self.items().append(dlg.result_cfg())
            self._save()
            self.rebuild()

    def edit(self, aid: str) -> None:
        cfg = self._cfg(aid)
        if cfg is None:
            return
        dlg = AutomationDialog(self, cfg)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            cfg.update(dlg.result_cfg())
            self._save()
            self.rebuild()

    def duplicate(self, aid: str) -> None:
        cfg = self._cfg(aid)
        if cfg is not None:
            c = dict(cfg, id=uuid.uuid4().hex[:8], caption=cfg["caption"] + " (copy)")
            self.items().insert(self.items().index(cfg) + 1, c)
            self._save()
            self.rebuild()

    def delete(self, aid: str) -> None:
        cfg = self._cfg(aid)
        if cfg is None:
            return
        self.runner.stop(aid)
        self.items().remove(cfg)
        self._save()
        self.rebuild()

    def move(self, aid: str, delta: int) -> None:
        items = self.items()
        cfg = self._cfg(aid)
        if cfg is None:
            return
        i = items.index(cfg)
        j = max(0, min(len(items) - 1, i + delta))
        items.insert(j, items.pop(i))
        self._save()
        self.rebuild()

    def _dropped(self, aid: str, index: int) -> None:
        """A button was dragged to ``index`` (position in the list before the move)."""
        items = self.items()
        cfg = self._cfg(aid)
        if cfg is None:
            return
        old = items.index(cfg)
        items.pop(old)
        items.insert(index - 1 if old < index else index, cfg)
        self._save()
        self.rebuild()

    def set_size(self, aid: str, mode: str) -> None:
        cfg = self._cfg(aid)
        if cfg is None:
            return
        if mode == "auto":
            cfg.pop("w", None)
            cfg.pop("full", None)
        elif mode == "full":
            cfg["full"] = True
            cfg.pop("w", None)
        elif mode == "half":
            cfg.pop("full", None)
            cfg["w"] = max(MIN_W, (self.body.width() - self.flow._sp) // 2)
        elif mode == "reset_h":
            cfg.pop("h", None)
        self._save()
        self.rebuild()

    def trigger(self, aid: str) -> None:
        cfg = self._cfg(aid)
        if cfg is None:
            return
        if self.runner.is_running(aid):
            self.runner.stop(aid)
            return
        if cfg.get("confirm"):
            r = QtWidgets.QMessageBox.question(self, cfg["caption"], f"Run “{cfg['caption']}”?\n\n{cfg['command'][:400]}")
            if r != QtWidgets.QMessageBox.StandardButton.Yes:
                return
        if cfg.get("show_output"):
            self.show_output(aid)
        self.runner.run(cfg)

    def show_output(self, aid: str) -> None:
        cfg = self._cfg(aid)
        if cfg is None:
            return
        dlg = self._dialogs.get(aid)
        if dlg is None or not dlg.isVisible():
            dlg = OutputDialog(self.window(), self.runner, cfg)
            dlg.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose, True)
            dlg.destroyed.connect(lambda _=None, a=aid: self._dialogs.pop(a, None))
            self._dialogs[aid] = dlg
        dlg.show()
        dlg.raise_()

    def _set_state(self, aid: str, state: str) -> None:
        b = self._buttons.get(aid)
        if b is not None:
            b.state = state
            b.refresh()

    def _clear_ok(self, aid: str) -> None:
        b = self._buttons.get(aid)
        if b is not None and b.state == "ok":
            b.state = ""
            b.refresh()

    def _finished(self, aid: str, code: int, secs: float) -> None:
        cfg = self._cfg(aid)
        name = cfg["caption"] if cfg else aid
        ok = code == 0
        self._set_state(aid, "ok" if ok else "fail")
        if ok:                                                       # a success mark fades; a failure stays until the next run
            QtCore.QTimer.singleShot(4000, lambda a=aid: self._clear_ok(a))
        self.ctx.status_message.emit(f"Automation “{name}” " + (f"finished ({secs:.1f} s)" if ok else
                                     f"failed (exit code {code})" if code >= 0 else "failed or was stopped"))
        if not ok and cfg is not None and self.runner.last_output(aid) and aid not in self._dialogs:
            self.show_output(aid)

    def _menu(self, aid: str, pos: QtCore.QPoint) -> None:
        m = QtWidgets.QMenu(self)
        running = self.runner.is_running(aid)
        m.addAction("Stop" if running else "Run", lambda: self.trigger(aid))
        m.addAction("Show output…", lambda: self.show_output(aid))
        m.addSeparator()
        m.addAction("Edit…", lambda: self.edit(aid))
        m.addAction("Duplicate", lambda: self.duplicate(aid))
        m.addAction("Move earlier", lambda: self.move(aid, -1))
        m.addAction("Move later", lambda: self.move(aid, 1))
        sz = m.addMenu("Size")
        sz.addAction("Automatic width", lambda: self.set_size(aid, "auto"))
        sz.addAction("Half width", lambda: self.set_size(aid, "half"))
        sz.addAction("Full width", lambda: self.set_size(aid, "full"))
        sz.addAction("Automatic height", lambda: self.set_size(aid, "reset_h"))
        m.addSeparator()
        m.addAction("Delete", lambda: self.delete(aid))
        m.exec(pos)

    def shutdown(self) -> None:
        self.runner.stop_all()
