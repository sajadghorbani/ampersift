"""UART log panel: virtualised, searchable, multi-source, time-synchronised."""
from __future__ import annotations

from typing import Dict, List, Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from ...core.events import KIND_MARKER, Event
from ...storage.export import export_log_csv
from ...storage.log_store import LogView
from ..context import AppContext
from ..log_model import COL_LEVEL, COL_SOURCE, COL_TIME, LogTableModel
from ..theme import ERR
from ..workers import run_task
from ..widgets import LeaveFilter
from .base import Panel

Qt = QtCore.Qt


class UartLogPanel(Panel):
    panel_type = "uart_log"
    default_title = "UART Logs"

    def __init__(self, ctx: AppContext, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.session_id = "live"
        self.sources: Optional[List[str]] = None      # None = all UART sources
        self.pattern, self.regex, self.case = "", False, False
        self.follow = True
        self._programmatic = False
        self._filter_task = None
        self._status_tick = 0

        # ---- header: search | sources | severity | entry count | options
        self.dataset_combo = QtWidgets.QComboBox()
        self.dataset_combo.setToolTip("Dataset whose UART log is shown (live acquisition or an opened recording)")
        self.header.addWidget(self.dataset_combo)
        self.search = QtWidgets.QLineEdit()
        self.search.setPlaceholderText("Search logs…   (Ctrl+F)")
        self.search.setClearButtonEnabled(True)
        self.search.setMinimumWidth(140)
        self.header.addWidget(self.search)
        self.level_combo = QtWidgets.QComboBox()
        for label, lv in (("All Levels", 0), ("Debug+", 2), ("Info+", 3), ("Warnings+", 4), ("Errors", 5)):
            self.level_combo.addItem(label, lv)
        self.level_combo.setToolTip("Minimum severity (parsed from <inf>, [WARN], ERROR:, E (123) … prefixes); "
                                    "lines without a severity marker only appear under All Levels")
        self.header.addWidget(self.level_combo)
        self.count_lbl = QtWidgets.QLabel("")
        self.count_lbl.setProperty("dim", True)
        self.header.addWidget(self.count_lbl)
        self.act_regex = self.add_toggle(".*", "Regular expression", False, self._opts_changed)
        self.act_case = self.add_toggle("Aa", "Case sensitive", False, self._opts_changed)
        self.act_follow = self.add_toggle("Follow", "Keep the newest line in view (live) / follow playback", True, self._follow_toggled,
                                          menu_text="Follow live")
        self.add_menu_button("Time ▾", self._build_time_menu, "Time column format")
        self.add_action("Export…", "Export the rows currently shown to CSV", self.export_csv)
        self.level = 0

        # ---- table
        self.table = QtWidgets.QTableView()
        self.table.setMouseTracking(True)
        self.table.entered.connect(self._row_hovered)
        self._leave = LeaveFilter(self.table.viewport(), self._row_left)
        self.table.setVerticalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.verticalHeader().setVisible(False)
        self.table.verticalHeader().setDefaultSectionSize(17)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setSelectionMode(QtWidgets.QAbstractItemView.SelectionMode.ExtendedSelection)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setHorizontalScrollMode(QtWidgets.QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.table.customContextMenuRequested.connect(self._context_menu)
        self._root.addWidget(self.table, 1)
        self.status = QtWidgets.QLabel("")
        self.status.setProperty("dim", True)
        self.status.setContentsMargins(6, 1, 6, 1)
        self._root.addWidget(self.status)

        self._build_model()
        self.search_timer = QtCore.QTimer(self)
        self.search_timer.setSingleShot(True)
        self.search_timer.setInterval(250)
        self.search_timer.timeout.connect(self._apply_filter)
        self.search.textChanged.connect(lambda _t: self.search_timer.start())
        self.dataset_combo.currentIndexChanged.connect(self._dataset_changed)
        self.level_combo.currentIndexChanged.connect(self._level_changed)
        self.table.verticalScrollBar().actionTriggered.connect(self._user_scrolled)
        self.table.clicked.connect(self._row_clicked)
        ctx.bus.time_selected.connect(self._on_time_selected)
        ctx.navigate.connect(self._on_navigate)
        QtGui.QShortcut(QtGui.QKeySequence("Ctrl+F"), self, activated=lambda: (self.search.setFocus(), self.search.selectAll()),
                        context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        QtGui.QShortcut(QtGui.QKeySequence("F3"), self, activated=lambda: self.find_pattern(True),
                        context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        QtGui.QShortcut(QtGui.QKeySequence("Shift+F3"), self, activated=lambda: self.find_pattern(False),
                        context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        self._fill_datasets()

    # -------------------------------------------------------------- data binding
    @property
    def session(self):
        return self.ctx.session(self.session_id)

    def _build_model(self) -> None:
        if self._filter_task is not None:           # a filter of the previous dataset must not land on this one
            self._filter_task.cancel()
        sess = self.session
        if sess is None or sess.log is None:
            sess = self.ctx.live
            self.session_id = "live"
        self.view = LogView(sess.log)
        self.view.configure(self.sources, self.pattern, self.regex, self.case, self.level)
        if not self.view.identity:
            self.view.rebuild()
        self.model = LogTableModel(self.view, sess, self.ctx.manager.rule_engine)
        self.table.setModel(self.model)
        self.table.setColumnWidth(COL_TIME, 112)
        self.table.setColumnWidth(COL_SOURCE, 118)
        self.table.setColumnWidth(COL_LEVEL, 64)
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.selectionModel().currentRowChanged.connect(self._current_changed)
        self._update_title()

    def _fill_datasets(self) -> None:
        self.dataset_combo.blockSignals(True)
        self.dataset_combo.clear()
        for sid, s in self.ctx.sessions.items():
            if s.log is not None and (s.kind == "live" or len(s.uart_ids())):
                self.dataset_combo.addItem("Live" if s.kind == "live" else f"▶ {s.name}", sid)
        i = self.dataset_combo.findData(self.session_id)
        self.dataset_combo.setCurrentIndex(max(0, i))
        self.dataset_combo.blockSignals(False)
        self.dataset_combo.setVisible(self.dataset_combo.count() > 1)

    def on_sessions_changed(self) -> None:
        if self.session_id not in self.ctx.sessions:
            self.session_id, self.sources = "live", None
            self._build_model()
        self._fill_datasets()

    def bind_session(self, sid: str) -> None:
        """Show another dataset's log (live or an opened recording)."""
        self.session_id, self.sources = sid, None
        self._build_model()
        self._fill_datasets()

    def _dataset_changed(self) -> None:
        sid = self.dataset_combo.currentData()
        if sid and sid != self.session_id:
            self.session_id, self.sources = sid, None
            self._build_model()

    def _update_title(self) -> None:
        sess = self.session
        self.set_title("UART Logs" if sess is None or sess.kind == "live" else f"UART Logs · {sess.name}")

    # ------------------------------------------------------------------ filtering
    def _build_sources_menu(self, menu: QtWidgets.QMenu) -> None:
        sess = self.session
        ids = sess.uart_ids() if sess else []
        if not ids:
            menu.addAction("(no UART sources)").setEnabled(False)
            return
        for sid in ids:
            act = menu.addAction(sess.source_name(sid))
            act.setCheckable(True)
            act.setChecked(self.sources is None or sid in self.sources)
            act.toggled.connect(lambda on, s=sid: self._toggle_source(s, on))
        menu.addSeparator()
        menu.addAction("Show all", lambda: self._set_sources(None))

    def _toggle_source(self, sid: str, on: bool) -> None:
        ids = self.session.uart_ids()
        cur = set(ids if self.sources is None else self.sources)
        cur.add(sid) if on else cur.discard(sid)
        self._set_sources(None if cur == set(ids) else [s for s in ids if s in cur])

    def _set_sources(self, sources: Optional[List[str]]) -> None:
        self.sources = sources
        self._apply_filter()

    def _level_changed(self) -> None:
        self.level = int(self.level_combo.currentData())
        self._apply_filter()

    def _sources_label(self) -> str:
        ids = self.session.uart_ids() if self.session else []
        if self.sources is None or set(self.sources) == set(ids):
            return "all"
        if len(self.sources) == 1:
            return self.session.source_name(self.sources[0])
        return f"{len(self.sources)}"

    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        """The card's title-bar menu chooses which UART sources the log shows."""
        self._build_sources_menu(menu.addMenu(f"Sources ({self._sources_label()})"))

    def _opts_changed(self, _=None) -> None:
        self.regex, self.case = self.act_regex.isChecked(), self.act_case.isChecked()
        self._apply_filter()

    def _apply_filter(self) -> None:
        self.pattern = self.search.text()
        sess = self.session
        if sess is None or sess.log is None:
            return
        if self._filter_task is not None:
            self._filter_task.cancel()
        view = LogView(sess.log)
        view.configure(self.sources, self.pattern, self.regex, self.case, self.level)
        if view.error:
            self.status.setText(f'<span style="color:{ERR}">{view.error}</span>')
            return
        if view.identity or len(sess.log) <= 30_000:
            if not view.identity:
                view.rebuild()
            self._swap_view(view)
            return
        self.status.setText("Filtering…")
        holder: list = []                        # the task that produced the view: a stale result must never replace a newer one

        def done(v, holder=holder):
            if holder and holder[0] is self._filter_task and not holder[0].cancelled:
                self._swap_view(v)
        task = run_task(lambda cancel, prog: (view.rebuild(cancel), view)[1], on_done=done)
        holder.append(task)
        self._filter_task = task

    def _swap_view(self, view: LogView) -> None:
        self.view = view
        self.model.set_view(view)
        if self.follow:
            self.table.scrollToBottom()

    # ------------------------------------------------------------------ refresh
    def refresh(self) -> None:
        if self.session is None:
            return
        if self.ctx.display_paused and self.session_id == "live":
            return                                   # paused monitoring: the table holds still; lines keep arriving
        added = self.model.refresh()
        sess = self.session
        if (self.follow and self.ctx.playback_session == self.session_id and self.ctx.playhead_s is not None):
            self.select_nearest(self.ctx.playhead_s, emit=False, center=True)
        elif added and self.follow:
            self.table.scrollToBottom()
        self._status_tick += 1
        if self._status_tick % 10 == 0:
            n, total = len(self.view), len(sess.log)
            self.count_lbl.setText(f"{n:,} entries" if self.view.identity else f"{n:,} of {total:,}")
            txt = ""
            if sess.kind == "live" and getattr(sess.log, "max_lines", 0) and total >= sess.log.max_lines:
                txt = f"oldest lines dropped (keeping the last {sess.log.max_lines:,}; record to keep everything)"
            self.status.setText(txt)

    # -------------------------------------------------------------------- follow
    def _follow_toggled(self, on: bool) -> None:
        self.follow = on
        if on:
            self.table.scrollToBottom()

    def _user_scrolled(self, _action) -> None:
        bar = self.table.verticalScrollBar()
        if self.follow and bar.value() < bar.maximum() - 2 and self.ctx.playback_session != self.session_id:
            self.follow = False
            self.act_follow.blockSignals(True)
            self.act_follow.setChecked(False)
            self.act_follow.blockSignals(False)

    # ----------------------------------------------------------------- selection
    def _row_t_display(self, row: int) -> Optional[float]:
        t = self.model.data(self.model.index(row, 0), Qt.ItemDataRole.UserRole + 1)
        return None if t is None else self.ctx.display_s(self.session_id, t)

    def _row_hovered(self, index: QtCore.QModelIndex) -> None:
        t = self._row_t_display(index.row()) if index.isValid() else None
        if t is not None and self.sync_group:
            self.ctx.bus.emit_cursor(self.sync_group, t, self)

    def _row_left(self) -> None:
        if self.sync_group:
            self.ctx.bus.emit_cursor(self.sync_group, float("nan"), self)

    def _row_clicked(self, index: QtCore.QModelIndex) -> None:
        self._emit_row(index.row())

    def _current_changed(self, cur: QtCore.QModelIndex, _prev) -> None:
        if not self._programmatic and cur.isValid():
            self._emit_row(cur.row())

    def _emit_row(self, row: int) -> None:
        t = self._row_t_display(row)
        if t is not None and self.sync_group:
            self.ctx.bus.emit_time(self.sync_group, t, self)
        if t is not None:
            self.ctx.status_message.emit(f"Selected log line at t = {t:.6f} s")

    def select_nearest(self, t_s: float, emit: bool = False, center: bool = True) -> None:
        if len(self.view) == 0:
            return
        row = self.view.nearest_row(self.ctx.session_ns(self.session_id, t_s))
        if row < 0:
            return
        self._programmatic = True
        try:
            idx = self.model.index(row, 0)
            self.table.selectionModel().setCurrentIndex(
                idx, QtCore.QItemSelectionModel.SelectionFlag.ClearAndSelect | QtCore.QItemSelectionModel.SelectionFlag.Rows)
            self.table.scrollTo(idx, QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter if center
                                else QtWidgets.QAbstractItemView.ScrollHint.EnsureVisible)
        finally:
            self._programmatic = False
        if emit:
            self._emit_row(row)

    def _on_time_selected(self, group: str, t_s: float, origin) -> None:
        if origin is self or not self.in_group(group):
            return
        self.follow = False
        self.act_follow.blockSignals(True)
        self.act_follow.setChecked(False)
        self.act_follow.blockSignals(False)
        self.select_nearest(t_s)

    def _on_navigate(self, t_s: float, session_id: str) -> None:
        if session_id == self.session_id:
            self.follow = False
            self.act_follow.blockSignals(True)
            self.act_follow.setChecked(False)
            self.act_follow.blockSignals(False)
            self.select_nearest(t_s)

    # -------------------------------------------------------------------- find
    def find_pattern(self, forward: bool) -> None:
        """Jump to the next/previous row matching the filter text, starting from the selected row."""
        if not self.pattern or len(self.view) == 0:
            return
        cur = self.table.currentIndex().row()
        cur = cur if cur >= 0 else (0 if forward else len(self.view) - 1)
        store = self.view.store
        seq = self.view.seq_at(cur)
        a, b = (seq + 1, store.end) if forward else (store.start, seq)
        hits = store.search(self.pattern, regex=self.regex, case=self.case, source_ids=self.sources, a=a, b=b)
        if len(hits):
            target = int(hits[0] if forward else hits[-1])
            row = self.view.row_of_seq(target)
            if row >= 0:
                self.table.selectRow(row)
                self.table.scrollTo(self.model.index(row, 0), QtWidgets.QAbstractItemView.ScrollHint.PositionAtCenter)

    # ---------------------------------------------------------------- menus/export
    def _build_time_menu(self, menu: QtWidgets.QMenu) -> None:
        grp = QtGui.QActionGroup(menu)
        for key, label in (("session", "Session seconds"), ("wall", "Wall clock (hh:mm:ss.mmm)"),
                           ("delta", "Δ to previous line")):
            a = menu.addAction(label)
            a.setCheckable(True)
            a.setChecked(self.model.time_mode == key)
            grp.addAction(a)
            a.triggered.connect(lambda _=False, k=key: self.model.set_time_mode(k))

    def _selected_rows(self) -> List[int]:
        return sorted({i.row() for i in self.table.selectionModel().selectedRows()})

    def _context_menu(self, pos: QtCore.QPoint) -> None:
        idx = self.table.indexAt(pos)
        rows = self._selected_rows()
        if idx.isValid() and idx.row() not in rows:
            self.table.selectRow(idx.row())
            rows = [idx.row()]
        menu = QtWidgets.QMenu(self)
        menu.addAction("Copy", lambda: self._copy(rows, False)).setEnabled(bool(rows))
        menu.addAction("Copy with timestamps", lambda: self._copy(rows, True)).setEnabled(bool(rows))
        menu.addSeparator()
        if rows:
            menu.addAction("Select this time on synced charts", lambda: self._emit_row(rows[0]))
            menu.addAction("Add marker at this line", lambda: self._add_marker(rows[0]))
            menu.addAction("Create pattern rule from this line…", lambda: self._rule_from_row(rows[0]))
            row = self.model._row(rows[0])
            if row is not None:
                menu.addAction(f"Only show “{self.session.source_name(row.source_id)}”",
                               lambda s=row.source_id: self._set_sources([s]))
        menu.addSeparator()
        menu.addAction("Export shown rows to CSV…", self.export_csv)
        menu.exec(self.table.viewport().mapToGlobal(pos))

    def _copy(self, rows: List[int], with_time: bool) -> None:
        lines = []
        for r in rows[:100_000]:
            row = self.model._row(r)
            if row is None:
                continue
            lines.append((f"{row.t_ns / 1e9:.6f}\t{self.session.source_name(row.source_id)}\t" if with_time else "") + row.text)
        QtWidgets.QApplication.clipboard().setText("\n".join(lines))

    def _add_marker(self, row: int) -> None:
        r = self.model._row(row)
        if r is not None:
            self.session.events.add(Event(t_ns=r.t_ns, kind=KIND_MARKER, label=r.text[:40], source_id=r.source_id,
                                          color=self.session.source_color(r.source_id)))

    def _rule_from_row(self, row: int) -> None:
        from ..dialogs import edit_rule_dialog
        from ...analysis.rules import PatternRule
        r = self.model._row(row)
        if r is None:
            return
        import re
        rule = PatternRule(name=r.text[:24], pattern=re.escape(r.text[:60]), regex=True)
        rule = edit_rule_dialog(self, rule, self.session.uart_ids(), self.session)
        if rule is not None:
            self.ctx.set_rules(self.ctx.rules + [rule])

    def export_csv(self) -> None:
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Export UART rows", "uart_log.csv", "CSV (*.csv)")
        if not path:
            return
        sess, view = self.session, self.view
        names = {s: sess.source_name(s) for s in sess.uart_ids()}
        self.status.setText("Exporting…")
        run_task(lambda cancel, prog: export_log_csv(sess.log, path, view=view, names=names, cancel=cancel),
                 on_done=lambda n: self.status.setText(f"Exported {n:,} rows to {path}"),
                 on_fail=lambda e: QtWidgets.QMessageBox.warning(self, "Export failed", e))

    # --------------------------------------------------------------- persistence
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(session=self.session_id if self.session_id == "live" else "live", sources=self.sources,
                   pattern=self.pattern, regex=self.regex, case=self.case, follow=self.follow,
                   time_mode=self.model.time_mode, level=self.level, toolbar=self.header.isVisible())
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.sources = cfg.get("sources")
        self.regex, self.case = bool(cfg.get("regex")), bool(cfg.get("case"))
        self.act_regex.blockSignals(True), self.act_case.blockSignals(True)
        self.act_regex.setChecked(self.regex)
        self.act_case.setChecked(self.case)
        self.act_regex.blockSignals(False), self.act_case.blockSignals(False)
        self.search.blockSignals(True)
        self.search.setText(cfg.get("pattern", ""))
        self.search.blockSignals(False)
        self.follow = bool(cfg.get("follow", True))
        self.act_follow.blockSignals(True)
        self.act_follow.setChecked(self.follow)
        self.act_follow.blockSignals(False)
        self.level = int(cfg.get("level", 0))
        self.level_combo.blockSignals(True)
        self.level_combo.setCurrentIndex(max(0, self.level_combo.findData(self.level)))
        self.level_combo.blockSignals(False)
        self.header.setVisible(bool(cfg.get("toolbar", True)))
        self._apply_filter()
        self.model.set_time_mode(cfg.get("time_mode", "wall"))

    def cleanup(self) -> None:
        super().cleanup()
        for sig, slot in ((self.ctx.bus.time_selected, self._on_time_selected), (self.ctx.navigate, self._on_navigate)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass
        if self._filter_task is not None:
            self._filter_task.cancel()
