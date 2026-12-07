"""Scripts panel: a Python editor with syntax highlighting, Run / Stop and a console. The script runs on a thread of its own and drives
the application through ``import ampersift`` (docs/SCRIPTING.md). The text and the file it came from are saved with the layout."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Dict, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from ...scripting import install_module, runtime
from ...scripting.examples import CATEGORIES, EXAMPLES, NEW_SCRIPT
from ...scripting.host import RunBridge, host_for
from ...scripting.paths import scripts_dir
from ..context import AppContext
from ..script_editor import CodeEditor, ConsoleView
from .base import Panel

Qt = QtCore.Qt
MAX_SAVED_CHARS = 2_000_000                       # the script text kept in the saved layout
FILE_FILTER = "Python scripts (*.py);;All files (*)"
STUCK_AFTER_MS = 6000


class ScriptsPanel(Panel):
    panel_type = "scripts"
    default_title = "Scripts"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.path = ""
        self.clear_on_run = True
        self._run: Optional[runtime.ScriptRun] = None
        self._bridge: Optional[RunBridge] = None
        self._auto = ""
        self._status = "Ready"

        # ---- toolbar
        self.add_action("New", "A new, empty script", self.new_script)
        self.add_action("Open…", "Open a script file   (Ctrl+Shift+O)", self.open_dialog)
        self.act_save = self.add_action("Save", "Save the script   (Ctrl+S)", self.save)
        self.add_action("Save as…", "Save the script under another name   (Ctrl+Shift+S)", self.save_as)
        self.header.addSeparator()
        self.run_btn = QtWidgets.QPushButton("▶ Run")
        self.run_btn.setProperty("kind", "start")
        self.run_btn.setToolTip("Run the script on its own thread   (F5)")
        self.run_btn.clicked.connect(lambda _=False: self.run())
        self.stop_btn = QtWidgets.QPushButton("■ Stop")
        self.stop_btn.setToolTip("Stop the script at its next ampersift call, sleep or wait   (Shift+F5)")
        self.stop_btn.clicked.connect(lambda _=False: self.stop())
        for b in (self.run_btn, self.stop_btn):
            b.setStyleSheet("padding:2px 10px;")
            self.header.addWidget(b)
        self.header.addSeparator()
        self.add_menu_button("Examples ▾", self._examples_menu, "Sample scripts (they add simulated devices, so they run without hardware)")
        self.add_menu_button("Layout ▾", self._layout_menu, "Keep the arrangement of the cards you moved by hand in the script that builds the tab")
        self.add_menu_button("Console ▾", self._console_menu, "Clear the console, choose whether a run clears it")

        # ---- editor | console
        self.editor = CodeEditor()
        self.console = ConsoleView()
        self.find_bar = self._build_find_bar()
        top = QtWidgets.QWidget()
        tl = QtWidgets.QVBoxLayout(top)
        tl.setContentsMargins(0, 0, 0, 0)
        tl.setSpacing(0)
        tl.addWidget(self.editor, 1)
        tl.addWidget(self.find_bar)
        self.split = QtWidgets.QSplitter(Qt.Orientation.Vertical)
        self.split.setHandleWidth(6)
        self.split.addWidget(top)
        self.split.addWidget(self.console)
        self.split.setStretchFactor(0, 3)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([620, 200])
        self.split.setChildrenCollapsible(False)
        self._root.addWidget(self.split, 1)
        bar = QtWidgets.QWidget()
        bl = QtWidgets.QHBoxLayout(bar)
        bl.setContentsMargins(10, 2, 10, 3)
        self.status_lbl = QtWidgets.QLabel(self._status)
        self.status_lbl.setProperty("dim", True)
        self.pos_lbl = QtWidgets.QLabel("Ln 1, Col 1")
        self.pos_lbl.setProperty("dim", True)
        bl.addWidget(self.status_lbl, 1)
        bl.addWidget(self.pos_lbl)
        self._root.addWidget(bar)

        self.editor.cursor_moved.connect(lambda ln, col: self.pos_lbl.setText(f"Ln {ln}, Col {col}"))
        self.editor.document().modificationChanged.connect(lambda _m: self._update_title())
        self.console.line_clicked.connect(self._console_line)
        self._tick = QtCore.QTimer(self)
        self._tick.timeout.connect(self._show_running)
        for key, fn in (("F5", self.run), ("Shift+F5", self.stop), ("Ctrl+S", self.save), ("Ctrl+Shift+S", self.save_as),
                        ("Ctrl+Shift+O", self.open_dialog), ("Ctrl+F", self.show_find)):
            QtGui.QShortcut(QtGui.QKeySequence(key), self, activated=fn, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)

        self.editor.set_text(EXAMPLES[next(iter(EXAMPLES))])
        self._update_buttons()
        self._update_title()

    # ------------------------------------------------------------------------------------------------ find bar
    def _build_find_bar(self) -> QtWidgets.QWidget:
        bar = QtWidgets.QWidget()
        lay = QtWidgets.QHBoxLayout(bar)
        lay.setContentsMargins(6, 3, 6, 3)
        self.find_edit = QtWidgets.QLineEdit()
        self.find_edit.setPlaceholderText("Find   (Enter: next, Shift+Enter: previous, Esc: close)")
        self.find_edit.setClearButtonEnabled(True)
        self.find_case = QtWidgets.QCheckBox("Aa")
        self.find_case.setToolTip("Match case")
        prev = QtWidgets.QPushButton("↑")
        nxt = QtWidgets.QPushButton("↓")
        for b in (prev, nxt):
            b.setFixedWidth(30)
        prev.setToolTip("Previous match")
        nxt.setToolTip("Next match")
        close = QtWidgets.QPushButton("✕")
        close.setProperty("kind", "ghost")
        close.setFixedWidth(26)
        for w in (self.find_edit, self.find_case, prev, nxt, close):
            lay.addWidget(w, 1 if w is self.find_edit else 0)
        self.find_edit.returnPressed.connect(lambda: self.find_next(True))
        self.find_edit.textChanged.connect(lambda _t: self.find_next(True, from_start=False))
        nxt.clicked.connect(lambda _=False: self.find_next(True))
        prev.clicked.connect(lambda _=False: self.find_next(False))
        close.clicked.connect(lambda _=False: self.hide_find())
        QtGui.QShortcut(QtGui.QKeySequence("Esc"), bar, activated=self.hide_find, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        QtGui.QShortcut(QtGui.QKeySequence("Shift+Return"), bar, activated=lambda: self.find_next(False),
                        context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        bar.hide()
        return bar

    def show_find(self) -> None:
        sel = self.editor.textCursor().selectedText()
        self.find_bar.show()
        if sel and " " not in sel:
            self.find_edit.setText(sel)
        self.find_edit.setFocus()
        self.find_edit.selectAll()

    def hide_find(self) -> None:
        self.find_bar.hide()
        self.editor.setFocus()

    def find_next(self, forward: bool = True, from_start: bool = True) -> bool:
        """Select the next (or previous) match of the find text, wrapping around; False when there is none."""
        text = self.find_edit.text()
        if not text:
            return False
        flags = QtGui.QTextDocument.FindFlag(0)
        if self.find_case.isChecked():
            flags |= QtGui.QTextDocument.FindFlag.FindCaseSensitively
        if not forward:
            flags |= QtGui.QTextDocument.FindFlag.FindBackward
        ed = self.editor
        if not from_start:                                     # (typing in the box: stay on the match under the cursor)
            cur = ed.textCursor()
            cur.setPosition(min(cur.selectionStart(), cur.position()))
            ed.setTextCursor(cur)
        if ed.find(text, flags):
            return True
        cur = ed.textCursor()
        cur.movePosition(QtGui.QTextCursor.MoveOperation.Start if forward else QtGui.QTextCursor.MoveOperation.End)
        ed.setTextCursor(cur)
        return ed.find(text, flags)

    # ----------------------------------------------------------------------------------------------- file handling
    @property
    def modified(self) -> bool:
        return self.editor.document().isModified()

    def text(self) -> str:
        return self.editor.text()

    def set_text(self, text: str, modified: bool = False, path: str = "") -> None:
        self.editor.set_text(text, modified)
        self.path = path
        self._update_title()

    def script_name(self) -> str:
        return os.path.basename(self.path) if self.path else "Untitled"

    def _update_title(self) -> None:
        new = f"Scripts - {self.script_name()}{' *' if self.modified else ''}"
        if self._title in (self.default_title, self._auto):
            self._auto = new
            self.set_title(new)

    def scripts_dir(self) -> Path:
        return scripts_dir(self.ctx)

    def _start_dir(self) -> str:
        if self.path:
            return os.path.dirname(self.path)
        d = self.scripts_dir()
        try:
            d.mkdir(parents=True, exist_ok=True)
        except OSError:
            return str(d.parent)
        return str(d)

    def _maybe_save(self) -> bool:
        """True when it is fine to replace or close the text: it is saved, or the user chose to discard it."""
        if not self.modified:
            return True
        box = QtWidgets.QMessageBox
        r = box.question(self, "Script not saved", f"Save the changes to {self.script_name()}?",
                         box.StandardButton.Save | box.StandardButton.Discard | box.StandardButton.Cancel)
        if r == box.StandardButton.Save:
            return self.save()
        return r == box.StandardButton.Discard

    def can_close(self) -> bool:
        """Asked before the card or its tab is closed: a script with unsaved changes is saved or discarded first."""
        return self._maybe_save()

    def new_script(self) -> bool:
        if not self._maybe_save():
            return False
        self.set_text(NEW_SCRIPT)
        self.editor.moveCursor(QtGui.QTextCursor.MoveOperation.End)
        return True

    def load_example(self, name: str) -> bool:
        if name not in EXAMPLES or not self._maybe_save():
            return False
        self.set_text(EXAMPLES[name])
        return True

    def open_dialog(self) -> bool:
        if not self._maybe_save():
            return False
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open script", self._start_dir(), FILE_FILTER)
        return bool(path) and self.open_file(path)

    def open_file(self, path: str) -> bool:
        """Load a file into the editor; False (and a message in the console) when it cannot be read."""
        try:
            with open(path, encoding="utf-8", errors="replace", newline=None) as fh:
                text = fh.read()
        except OSError as exc:
            self.console.append_text("stderr", f"Cannot open {path}: {exc}\n")
            return False
        self.set_text(text, False, os.path.abspath(path))
        self._set_status(f"Opened {self.script_name()}")
        return True

    def save(self) -> bool:
        return self.save_file(self.path) if self.path else self.save_as()

    def save_as(self, path: str = "") -> bool:
        if not path:
            path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save script", os.path.join(self._start_dir(), self.script_name()
                                                            if self.path else "script.py"), FILE_FILTER)
        if not path:
            return False
        if not os.path.splitext(path)[1]:
            path += ".py"
        return self.save_file(path)

    def save_file(self, path: str) -> bool:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
            with open(path, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(self.editor.text())
        except OSError as exc:
            self.console.append_text("stderr", f"Cannot save {path}: {exc}\n")
            QtWidgets.QMessageBox.warning(self, "Save script", f"Cannot save {path}:\n{exc}")
            return False
        self.path = os.path.abspath(path)
        self.editor.document().setModified(False)
        self._update_title()
        self._set_status(f"Saved {self.script_name()}")
        return True

    # ---------------------------------------------------------------------------------------------------- running
    @property
    def running(self) -> bool:
        return self._run is not None and self._run.alive

    def run(self) -> bool:
        """Run the text in the editor; False when a run is already going."""
        if self.running:
            return False
        install_module()
        if self.clear_on_run:
            self.console.clear()
        self.editor.set_error_line(None)
        bridge = RunBridge(self)
        bridge.output.connect(self.console.append_text)
        run = runtime.ScriptRun(host_for(self.ctx), self.editor.text(), self.path or "<script>", name=self.script_name(),
                                on_output=lambda stream, text: bridge.on_output(stream, text),
                                on_state=lambda state: bridge.on_state(state))
        bridge.state.connect(lambda state, r=run: self._on_state(r, state))
        old, self._bridge, self._run = self._bridge, bridge, run
        if old is not None:
            old.deleteLater()
        self.console.append_text("info", f"▶ {self.script_name()}\n")
        self._set_status("Running… 0.0 s")
        run.start()
        self._tick.start(250)
        self._update_buttons()
        return True

    def stop(self) -> None:
        run = self._run
        if run is None or not run.alive:
            return
        run.stop()
        self.console.append_text("info", "■ Stopping…\n")
        QtCore.QTimer.singleShot(STUCK_AFTER_MS, lambda r=run: self._check_stuck(r))

    def _check_stuck(self, run: runtime.ScriptRun) -> None:
        if run is self._run and run.alive:
            self.console.append_text("info", "The script is inside a call that has not returned (a device, the network, a long "
                                             "computation); it stops when the call returns.\n")

    def _on_state(self, run: runtime.ScriptRun, state: str) -> None:
        if run is not self._run:
            return
        if state == runtime.RUNNING:
            self._update_buttons()
            return
        self._tick.stop()
        secs = f"{run.elapsed_s:.1f} s"
        if state == runtime.ERROR and run.failure is not None:
            f = run.failure
            where = f" at line {f.line}" if f.line else ""
            note, status = f"■ Failed{where} after {secs}: {f.kind}\n", f"Failed{where}: {f.kind}: {f.message}"
            self.editor.set_error_line(f.line)
        elif state == runtime.STOPPED:
            note = status = f"Stopped after {secs}"
            note = f"■ {note}\n"
        else:
            note = f"■ Finished in {secs}\n"
            status = f"Finished in {secs}"
        self.console.append_text("info", note)
        self._set_status(status)
        self.ctx.status_message.emit(f"{self.script_name()}: {status}")
        self._update_buttons()

    def _show_running(self) -> None:
        if self.running:
            self._set_status(f"Running… {self._run.elapsed_s:.1f} s")

    def _set_status(self, text: str) -> None:
        self._status = text
        self.status_lbl.setText(text)
        self.status_lbl.setToolTip(text)

    def _update_buttons(self) -> None:
        running = self.running
        self.run_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)

    def _console_line(self, line: int, filename: str) -> None:
        """A click on a traceback line of this script goes to that line in the editor."""
        if filename in (self.path or "<script>", "<script>"):
            self.editor.goto_line(line)

    # -------------------------------------------------------------------------------------------------- menus
    def _examples_menu(self, menu: QtWidgets.QMenu) -> None:
        for category, titles in CATEGORIES.items():
            sub = menu.addMenu(category)
            for title in titles:
                sub.addAction(title, lambda t=title: self.load_example(t))

    def _layout_menu(self, menu: QtWidgets.QMenu) -> None:
        menu.addAction("Save the tab's layout into this script", self.store_layout)

    def _host_tabs(self):
        """``(the WorkspaceTabs this card is in, the WorkspaceTab it is in)``; ``(None, None)`` when it is not in a window."""
        from ..workspace import WorkspaceTab, WorkspaceTabs
        w, tab = self.parentWidget(), None
        while w is not None:
            if isinstance(w, WorkspaceTab) and tab is None:
                tab = w
            if isinstance(w, WorkspaceTabs):
                return w, tab
            w = w.parentWidget()
        return None, tab

    def store_layout(self) -> bool:
        """Write the arrangement of the tab the script builds (its ``TAB``; else the tab this card is in) as it is now into the script's
        ``ap.workspace.arrange`` call, so the next run puts the cards where you left them. The text changes in the editor (Ctrl+Z undoes it);
        saving the file is yours. False - with the reason in the console - when nothing could be written."""
        from ...scripting import layouts
        tabs, host = self._host_tabs()
        text = self.editor.text()
        try:
            if tabs is None or host is None:
                raise ValueError("this card is not in a tab of the window")
            name = layouts.script_tab_name(text)
            tab = next((t for t in tabs.tabs() if name and t.name == name), host if not name else None)
            if tab is None:
                raise ValueError(f"the script builds the tab {name!r}, which does not exist yet: run the script, then arrange the tab")
            new, note = tabs.store_layout(tab, text)
        except ValueError as exc:
            self.console.append_text("stderr", f"Layout not saved: {exc}\n")
            self._set_status(f"Layout not saved: {exc}")
            return False
        self._replace_text(text, new)
        where = "" if self.path else " (the script has no file yet: Save as…)"
        self.console.append_text("info", f"{note}. Save the script to keep it{where}.\n")
        self._set_status("Layout written into the script - save it to keep it")
        return True

    def _replace_text(self, old: str, new: str) -> None:
        """Change ``old`` into ``new`` in the editor by replacing only the part that differs - one undo step, the cursor and the scroll stay."""
        a = len(os.path.commonprefix([old, new]))
        b = len(os.path.commonprefix([old[a:][::-1], new[a:][::-1]]))

        def units(s: str) -> int:                                  # (a QTextDocument counts UTF-16 units)
            return len(s.encode("utf-16-le")) // 2
        cur = QtGui.QTextCursor(self.editor.document())
        cur.beginEditBlock()
        cur.setPosition(units(old[:a]))
        cur.setPosition(units(old[:len(old) - b]), QtGui.QTextCursor.MoveMode.KeepAnchor)
        cur.insertText(new[a:len(new) - b])
        cur.endEditBlock()

    def _console_menu(self, menu: QtWidgets.QMenu) -> None:
        menu.addAction("Clear console", self.console.clear)
        a = menu.addAction("Clear the console when a script starts")
        a.setCheckable(True)
        a.setChecked(self.clear_on_run)
        a.toggled.connect(lambda on: setattr(self, "clear_on_run", bool(on)))
        menu.addSeparator()
        menu.addAction("Larger text", lambda: self.editor.zoom(+1))
        menu.addAction("Smaller text", lambda: self.editor.zoom(-1))
        menu.addAction("Default text size", lambda: self.editor.set_font_size(10.0))

    # ------------------------------------------------------------------------------------------ layout persistence
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(text=self.editor.text()[:MAX_SAVED_CHARS], path=self.path, modified=self.modified,
                   font_size=self.editor.font_size, split=self.split.sizes(), clear_on_run=self.clear_on_run)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        if "text" in cfg:
            self.set_text(str(cfg["text"]), bool(cfg.get("modified", False)), str(cfg.get("path") or ""))
        if cfg.get("font_size"):
            self.editor.set_font_size(float(cfg["font_size"]))
        if isinstance(cfg.get("split"), list) and len(cfg["split"]) == 2 and all(isinstance(x, int) for x in cfg["split"]):
            self.split.setSizes(cfg["split"])
        self.clear_on_run = bool(cfg.get("clear_on_run", True))
        self._update_title()

    def cleanup(self) -> None:
        run = self._run
        if run is not None and run.alive:
            run.stop()
        self._tick.stop()
        super().cleanup()
