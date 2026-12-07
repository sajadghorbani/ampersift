"""Battery Datasheet Import: a guided modal from a PDF to an approved battery model (Tools > Battery datasheet import).

1. **Datasheet** - drop or open the PDF. Its text and vector graphs are read on this computer; the dialog shows what was found and,
   before anything is sent anywhere, exactly what an LLM would receive.
2. **Interpret** - an LLM says which sentence is which parameter and what each curve is: the Anthropic API (after an explicit consent),
   any other LLM through a copied prompt, or an interpretation file. The numbers on the curves are *measured from the PDF's own
   drawing coordinates* (``app/battery/ai_import.py``), never read off by the model, and every claim is checked.
3. **Review** - every value with its datasheet quote and a provenance dot, grouped like the model panel; curves can be left out; the
   digitised curves can be drawn back **on the datasheet's own chart** to see that they sit on the lines; checks simulate the model against
   its own curves. Nothing is approved without the user ticking that they reviewed it.
"""
from __future__ import annotations

import json
import os
from typing import Dict, List, Optional

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ...battery import ai_import, pdf_extract as pe, summary
from ...battery.checks import check_model
from ...battery.model import KIND_MANUAL, PARAM_BY_KEY, BatteryModel
from .. import theme
from ..battery_ctl import controller
from ..context import AppContext
from ..workers import run_task
from .battery import CURVE_COLORS
from .battery_common import CONFIDENCE_COLORS, KIND_COLORS, KIND_TIPS, LEVEL_COLORS, Card, Chip, CollapsibleSection, battery_glyph, kind_text, style_plot

Qt = QtCore.Qt
RECENT_KEY = "battery_recent_pdfs"
LLM_MODELS = (ai_import.DEFAULT_LLM_MODEL, "claude-opus-5-5", "claude-fable-5-1", "claude-haiku-5-5")
STEPS = ("Datasheet", "Interpret", "Review")
GROUPS = (
    ("Electrical", ("capacity_mah", "capacity_ref_ma", "capacity_ref_temp_c", "v_nominal", "v_ocv_fresh", "cutoff_v", "r_internal_ohm")),
    ("Temperature and current limits", ("t_min_c", "t_max_c", "max_continuous_ma", "max_pulse_ma", "pulse_on_s", "pulse_off_s", "self_discharge_pct_year")),
    ("Dynamics (usually estimated)", ("r_inst_fraction", "tau_relax_s", "rate_window_s")),
)


def open_import(parent: QtWidgets.QWidget, ctx: AppContext, pdf: str = "") -> "BatteryImportDialog":
    d = BatteryImportDialog(ctx, parent, pdf)
    d.exec()
    return d


# ================================================================================================= small widgets
class Stepper(QtWidgets.QWidget):
    """1 - 2 - 3 with the finished steps ticked."""

    def __init__(self, steps) -> None:
        super().__init__()
        self.steps = list(steps)
        self.current = 0
        self.setFixedHeight(44)

    def set_step(self, i: int) -> None:
        self.current = i
        self.update()

    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        n = len(self.steps)
        f = QtGui.QFont("Segoe UI")
        f.setPixelSize(13)
        p.setFont(f)
        fm = QtGui.QFontMetrics(f)
        widths = [24 + 8 + fm.horizontalAdvance(s) for s in self.steps]
        gap = 46
        x = (self.width() - (sum(widths) + gap * (n - 1))) / 2
        cy = self.height() / 2
        for i, (s, w) in enumerate(zip(self.steps, widths)):
            done, cur = i < self.current, i == self.current
            col = QtGui.QColor(theme.GREEN if done else theme.ACCENT if cur else theme.TEXT_DIM)
            p.setPen(QtGui.QPen(col, 1.6))
            p.setBrush(QtGui.QBrush(col) if (done or cur) else Qt.BrushStyle.NoBrush)
            p.drawEllipse(QtCore.QRectF(x, cy - 12, 24, 24))
            p.setPen(QtGui.QColor("#ffffff") if (done or cur) else col)
            p.drawText(QtCore.QRectF(x, cy - 12, 24, 24), Qt.AlignmentFlag.AlignCenter, "✓" if done else str(i + 1))
            p.setPen(QtGui.QColor(theme.TEXT if (cur or done) else theme.TEXT_DIM))
            p.drawText(QtCore.QPointF(x + 32, cy + 5), s)
            x += w
            if i < n - 1:
                p.setPen(QtGui.QPen(QtGui.QColor(theme.GREEN if done else theme.BORDER_HI), 1.6))
                p.drawLine(QtCore.QPointF(x + 12, cy), QtCore.QPointF(x + gap - 12, cy))
                x += gap


class DropZone(QtWidgets.QFrame):
    """A big dashed target for the datasheet PDF."""
    picked = QtCore.pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setAcceptDrops(True)
        self.setObjectName("dropZone")
        self._style(False)
        lay = QtWidgets.QVBoxLayout(self)
        lay.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.setSpacing(8)
        icon = QtWidgets.QLabel()
        icon.setPixmap(self._doc_icon())
        icon.setAlignment(Qt.AlignmentFlag.AlignCenter)
        t = QtWidgets.QLabel("Drop a battery datasheet (PDF) here")
        t.setStyleSheet("font-size:13pt; font-weight:600;")
        t.setAlignment(Qt.AlignmentFlag.AlignCenter)
        s = QtWidgets.QLabel("Its text and graphs are read on this computer. Nothing is sent anywhere until you choose to.")
        s.setProperty("dim", True)
        s.setAlignment(Qt.AlignmentFlag.AlignCenter)
        b = QtWidgets.QPushButton("Browse for a PDF…")
        b.setProperty("kind", "start")
        b.clicked.connect(self.browse)
        for w in (icon, t, s):
            lay.addWidget(w)
        lay.addWidget(b, 0, Qt.AlignmentFlag.AlignCenter)
        self.recent_row = QtWidgets.QHBoxLayout()
        self.recent_row.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addSpacing(6)
        self.recent_title = QtWidgets.QLabel("Recent datasheets")
        self.recent_title.setProperty("dim", True)
        self.recent_title.setAlignment(Qt.AlignmentFlag.AlignCenter)
        lay.addWidget(self.recent_title)
        lay.addLayout(self.recent_row)

    @staticmethod
    def _doc_icon() -> QtGui.QPixmap:
        pm = QtGui.QPixmap(112, 112)
        pm.setDevicePixelRatio(2)
        pm.fill(Qt.GlobalColor.transparent)
        p = QtGui.QPainter(pm)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        p.setPen(QtGui.QPen(QtGui.QColor(theme.ACCENT), 2))
        p.setBrush(QtGui.QColor(47, 123, 255, 30))
        p.drawRoundedRect(QtCore.QRectF(14, 6, 30, 40), 4, 4)
        p.setPen(QtGui.QPen(QtGui.QColor(theme.TEXT_DIM), 1.6))
        for k in range(4):
            p.drawLine(QtCore.QPointF(20, 16 + k * 7), QtCore.QPointF(38 - (k == 3) * 8, 16 + k * 7))
        p.end()
        return pm

    def _style(self, hot: bool) -> None:
        col = theme.ACCENT if hot else theme.BORDER_HI
        self.setStyleSheet(f"QFrame#dropZone{{border:2px dashed {col}; border-radius:14px; background:{'rgba(47,123,255,25)' if hot else theme.PANEL_ALT};}}"
                           "QFrame#dropZone QLabel{background:transparent; border:none;}")

    def browse(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open battery datasheet", "", "PDF datasheet (*.pdf)")
        if path:
            self.picked.emit(path)

    def set_recent(self, paths: List[str]) -> None:
        while self.recent_row.count():
            it = self.recent_row.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        self.recent_title.setVisible(bool(paths))
        for p in paths:
            b = QtWidgets.QPushButton(os.path.basename(p))
            b.setToolTip(p)
            b.setStyleSheet(f"QPushButton{{border:1px solid {theme.BORDER_HI}; border-radius:12px; padding:3px 12px; background:{theme.PANEL};}}")
            b.clicked.connect(lambda _=False, q=p: self.picked.emit(q))
            self.recent_row.addWidget(b)

    def dragEnterEvent(self, ev) -> None:
        if ev.mimeData().hasUrls() and any(u.toLocalFile().lower().endswith(".pdf") for u in ev.mimeData().urls()):
            ev.acceptProposedAction()
            self._style(True)

    def dragLeaveEvent(self, ev) -> None:
        self._style(False)

    def dropEvent(self, ev) -> None:
        self._style(False)
        for u in ev.mimeData().urls():
            if u.toLocalFile().lower().endswith(".pdf"):
                self.picked.emit(u.toLocalFile())
                break


class MethodCard(QtWidgets.QPushButton):
    """A selectable card: title and one line of description."""

    def __init__(self, title: str, text: str, tag: str = "") -> None:
        super().__init__()
        self.setCheckable(True)
        self.setAutoExclusive(True)
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.setMinimumHeight(74)
        self.setStyleSheet(f"QPushButton{{text-align:left; border:1px solid {theme.BORDER}; border-radius:10px; background:{theme.PANEL_ALT}; padding:0;}}"
                           f"QPushButton:hover{{border-color:{theme.BORDER_HI};}}"
                           f"QPushButton:checked{{border:2px solid {theme.ACCENT}; background:rgba(47,123,255,28);}}")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setContentsMargins(14, 8, 12, 8)
        lay.setSpacing(2)
        head = QtWidgets.QHBoxLayout()
        a = QtWidgets.QLabel(title)
        a.setStyleSheet("font-weight:700; font-size:10.5pt; background:transparent; border:none;")
        head.addWidget(a)
        if tag:
            head.addWidget(Chip(tag, theme.ACCENT))
        head.addStretch(1)
        b = QtWidgets.QLabel(text)
        b.setWordWrap(True)
        b.setStyleSheet(f"color:{theme.TEXT_DIM}; font-size:8.5pt; background:transparent; border:none;")
        lay.addLayout(head)
        lay.addWidget(b)
        for w in self.findChildren(QtWidgets.QLabel):
            w.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)


class ParamRow(QtWidgets.QWidget):
    """label | editable value | unit | provenance dot | source quote."""
    edited = QtCore.pyqtSignal(str, str)                 # key, text

    def __init__(self, key: str) -> None:
        super().__init__()
        self.key = key
        spec = PARAM_BY_KEY[key]
        lay = QtWidgets.QHBoxLayout(self)
        lay.setContentsMargins(0, 1, 0, 1)
        lay.setSpacing(8)
        self.label = QtWidgets.QLabel(spec.label + (" *" if spec.required else ""))
        self.label.setMinimumWidth(190)
        self.label.setToolTip(spec.help or spec.label)
        self.edit = QtWidgets.QLineEdit()
        self.edit.setFixedWidth(88)
        self.edit.setAlignment(Qt.AlignmentFlag.AlignRight)
        self.unit = QtWidgets.QLabel(spec.unit)
        self.unit.setProperty("dim", True)
        self.unit.setFixedWidth(46)
        self.kind = QtWidgets.QLabel("")
        self.kind.setFixedWidth(104)
        self.source = QtWidgets.QLabel("")
        self.source.setProperty("dim", True)
        self.source.setStyleSheet("font-size:8.5pt;")
        self.source.setSizePolicy(QtWidgets.QSizePolicy.Policy.Ignored, QtWidgets.QSizePolicy.Policy.Preferred)
        for w in (self.label, self.edit, self.unit, self.kind):
            lay.addWidget(w)
        lay.addWidget(self.source, 1)
        self.edit.editingFinished.connect(lambda: self.edited.emit(self.key, self.edit.text()))

    def show_value(self, v) -> None:
        self.edit.blockSignals(True)
        self.edit.setText("" if v is None else f"{v.value:g}")
        self.edit.blockSignals(False)
        spec = PARAM_BY_KEY[self.key]
        missing = v is None and spec.required
        self.edit.setStyleSheet(f"border:1px solid {theme.ERR};" if missing else "")
        self.edit.setPlaceholderText("required" if missing else "—")
        kind = v.kind if v is not None else ""
        col = KIND_COLORS.get(kind, theme.TEXT_DIM)
        self.kind.setText(f'<span style="color:{col};">●</span>&nbsp;{kind_text(kind)}' if kind else "")
        self.kind.setTextFormat(Qt.TextFormat.RichText)
        self.kind.setToolTip(KIND_TIPS.get(kind, ""))
        src = "" if v is None else v.source + (f" — {v.note}" if v.note else "")
        self.source.setText(src)
        self.source.setToolTip(src)


# ================================================================================================= the dialog
class BatteryImportDialog(QtWidgets.QDialog):
    def __init__(self, ctx: AppContext, parent: Optional[QtWidgets.QWidget] = None, pdf: str = "") -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.ctl = controller(ctx)
        self.setWindowTitle("Import battery datasheet")
        self.setAcceptDrops(True)
        self.setMinimumSize(980, 660)
        self.resize(1180, 800)
        self.ictx: Optional[ai_import.ImportContext] = None
        self.path = ""
        self.interp: Optional[dict] = None
        self.draft: Optional[BatteryModel] = None
        self.issues: List[ai_import.Issue] = []
        self.check_issues: List[ai_import.Issue] = []
        self._excluded: set = set()
        self._busy = False
        self._call_id = 0
        self._loading = False
        self._prompt_cache = None
        self.saved_model: Optional[BatteryModel] = None

        root = QtWidgets.QVBoxLayout(self)
        root.setContentsMargins(20, 14, 20, 14)
        root.setSpacing(8)
        title = QtWidgets.QLabel("Import a battery datasheet")
        title.setStyleSheet("font-size:15pt; font-weight:700;")
        sub = QtWidgets.QLabel("Turn a manufacturer's datasheet into a battery model you can simulate. Every number keeps its source, and nothing is "
                               "approved until you have checked it.")
        sub.setProperty("dim", True)
        sub.setWordWrap(True)
        root.addWidget(title)
        root.addWidget(sub)
        self.stepper = Stepper(STEPS)
        root.addWidget(self.stepper)
        self.stack = QtWidgets.QStackedWidget()
        root.addWidget(self.stack, 1)
        self.stack.addWidget(self._page_datasheet())
        self.stack.addWidget(self._page_interpret())
        self.stack.addWidget(self._page_review())

        foot = QtWidgets.QHBoxLayout()
        self.b_cancel = QtWidgets.QPushButton("Cancel")
        self.b_cancel.clicked.connect(self.reject)
        self.footer_note = QtWidgets.QLabel("")
        self.footer_note.setProperty("dim", True)
        self.reviewed = QtWidgets.QCheckBox("I checked these values and curves against the datasheet")
        self.reviewed.toggled.connect(self._update_save)
        self.b_back = QtWidgets.QPushButton("‹  Back")
        self.b_back.clicked.connect(lambda: self._go(self.stack.currentIndex() - 1))
        self.b_next = QtWidgets.QPushButton("Next  ›")
        self.b_next.setProperty("kind", "start")
        self.b_next.clicked.connect(lambda: self._go(self.stack.currentIndex() + 1))
        self.b_draft = QtWidgets.QPushButton("Save as draft")
        self.b_draft.setToolTip("Keep it in the library without approving it")
        self.b_draft.clicked.connect(lambda: self._save(False))
        self.b_approve = QtWidgets.QPushButton("Approve and add to library")
        self.b_approve.setProperty("kind", "start")
        self.b_approve.clicked.connect(lambda: self._save(True))
        for w in (self.b_cancel,):
            foot.addWidget(w)
        foot.addWidget(self.footer_note, 1)
        for w in (self.reviewed, self.b_back, self.b_next, self.b_draft, self.b_approve):
            foot.addWidget(w)
        root.addLayout(foot)
        self._go(0)
        if pdf:
            QtCore.QTimer.singleShot(0, lambda: self.load_pdf(pdf))

    # ------------------------------------------------------------------ navigation
    def _go(self, i: int) -> None:
        i = max(0, min(2, i))
        self.stack.setCurrentIndex(i)
        self.stepper.set_step(i)
        review = i == 2
        self.b_back.setVisible(i > 0)
        self.b_next.setVisible(i < 2)
        self.b_draft.setVisible(review)
        self.b_approve.setVisible(review)
        self.reviewed.setVisible(review)
        self.b_next.setEnabled(i == 0 and self.ictx is not None and not self.ictx.scanned or i == 1 and self.draft is not None)
        self.b_next.setText("Next  ›" if i == 0 else "Review  ›")
        self.footer_note.setText({0: "Step 1 of 3: choose the datasheet", 1: "Step 2 of 3: have it interpreted", 2: "Step 3 of 3: review and approve"}[i])
        if review:
            self._update_save()

    def resizeEvent(self, ev) -> None:
        super().resizeEvent(ev)
        if self.stack.currentIndex() == 2 and self.view.currentData() == "verify":
            QtCore.QTimer.singleShot(0, self._draw)

    def dragEnterEvent(self, ev) -> None:
        if self.stack.currentIndex() == 0 and ev.mimeData().hasUrls():
            ev.acceptProposedAction()

    def dropEvent(self, ev) -> None:
        for u in ev.mimeData().urls():
            if u.toLocalFile().lower().endswith(".pdf"):
                self.load_pdf(u.toLocalFile())
                break

    # ================================================================== step 1
    def _page_datasheet(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(0, 6, 0, 0)
        self.s1 = QtWidgets.QStackedWidget()
        lay.addWidget(self.s1, 1)
        self.drop = DropZone()
        self.drop.picked.connect(self.load_pdf)
        self.drop.set_recent(self._recent())
        self.s1.addWidget(self.drop)

        res = QtWidgets.QWidget()
        rl = QtWidgets.QHBoxLayout(res)
        rl.setContentsMargins(0, 0, 0, 0)
        rl.setSpacing(12)
        left = QtWidgets.QVBoxLayout()
        left.setSpacing(8)
        self.file_card = Card()
        self.file_name = QtWidgets.QLabel("")
        self.file_name.setStyleSheet("font-size:11pt; font-weight:700;")
        self.file_name.setWordWrap(True)
        self.file_meta = QtWidgets.QLabel("")
        self.file_meta.setProperty("dim", True)
        self.file_meta.setWordWrap(True)
        self.chips = QtWidgets.QHBoxLayout()
        self.file_card.lay.addWidget(self.file_name)
        self.file_card.lay.addWidget(self.file_meta)
        self.file_card.lay.addLayout(self.chips)
        self.b_other = QtWidgets.QPushButton("Choose another datasheet…")
        self.b_other.clicked.connect(self.drop.browse)
        self.file_card.lay.addWidget(self.b_other)
        left.addWidget(self.file_card)
        gl = QtWidgets.QLabel("Graphs found")
        gl.setStyleSheet("font-weight:600;")
        left.addWidget(gl)
        self.charts = QtWidgets.QListWidget()
        self.charts.setIconSize(QtCore.QSize(64, 44))
        self.charts.currentRowChanged.connect(self._chart_selected)
        left.addWidget(self.charts, 1)
        self.warn1 = QtWidgets.QLabel("")
        self.warn1.setWordWrap(True)
        left.addWidget(self.warn1)
        lw = QtWidgets.QWidget()
        lw.setLayout(left)
        lw.setFixedWidth(330)
        rl.addWidget(lw)
        self.preview_tabs = QtWidgets.QTabWidget()
        self.preview = QtWidgets.QLabel("")
        self.preview.setAlignment(Qt.AlignmentFlag.AlignCenter)
        sc = QtWidgets.QScrollArea()
        sc.setWidgetResizable(True)
        sc.setWidget(self.preview)
        self.preview_tabs.addTab(sc, "Graph")
        self.page_text = QtWidgets.QPlainTextEdit()
        self.page_text.setReadOnly(True)
        self.preview_tabs.addTab(self.page_text, "Datasheet text")
        self.sent_text = QtWidgets.QPlainTextEdit()
        self.sent_text.setReadOnly(True)
        self.preview_tabs.addTab(self.sent_text, "What an LLM would receive")
        rl.addWidget(self.preview_tabs, 1)
        self.s1.addWidget(res)
        return w

    def _recent(self) -> List[str]:
        return [p for p in self.ctx.settings.data.get(RECENT_KEY, []) if isinstance(p, str) and os.path.isfile(p)][:5]

    def _remember(self, path: str) -> None:
        lst = [path] + [p for p in self.ctx.settings.data.get(RECENT_KEY, []) if p != path]
        self.ctx.settings.data[RECENT_KEY] = lst[:8]
        try:
            self.ctx.settings.save()
        except OSError:
            pass

    def load_pdf(self, path: str) -> None:
        """Read the datasheet in the background; the result fills step 1."""
        self.path = path
        self.s1.setCurrentIndex(1)
        self.file_name.setText(os.path.basename(path))
        self.file_meta.setText("Reading the datasheet…")
        self.warn1.setText("")
        self.charts.clear()
        self.preview.clear()
        self.page_text.clear()
        self.sent_text.clear()
        self.ictx = None
        self.draft = None
        self._prompt_cache = None
        self._go(0)
        run_task(lambda c, p: ai_import.build_context(path), on_done=self._analysed, on_fail=self._analyse_failed)

    def _analyse_failed(self, msg: str) -> None:
        self.ictx = None
        hint = " Install it with:  pip install pypdf" if "pypdf" in msg else ""
        self.file_meta.setText("")
        self.warn1.setText(f"✗ Cannot read this PDF: {msg}.{hint}")
        self.warn1.setStyleSheet(f"color:{theme.ERR};")
        self._go(0)

    def _analysed(self, ictx: ai_import.ImportContext) -> None:
        self.ictx = ictx
        self._remember(self.path)
        chars = sum(len(p.plain_text) for p in ictx.pages)
        try:
            size = os.path.getsize(self.path) / 1024
        except OSError:
            size = 0
        self.file_meta.setText(f"{size:,.0f} kB · SHA-256 {ictx.sha256[:12]}…")
        while self.chips.count():
            it = self.chips.takeAt(0)
            if it.widget() is not None:
                it.widget().deleteLater()
        for text, col in ((f"{len(ictx.pages)} page(s)", theme.BLUE), (f"{chars:,} characters of text", theme.GREEN if chars else theme.ORANGE),
                          (f"{len(ictx.charts)} graph(s)", theme.GREEN if ictx.charts else theme.ORANGE)):
            self.chips.addWidget(Chip(text, col))
        self.chips.addStretch(1)
        self.warn1.setStyleSheet("")
        if ictx.scanned:
            self.warn1.setText("This PDF looks like a scan (no text, no vector graphs), so it cannot be read automatically. Enter the battery by hand "
                               "in the battery model library.")
            self.warn1.setStyleSheet(f"color:{theme.ORANGE};")
        elif not ictx.charts:
            self.warn1.setText("No vector graphs were found: only the parameters can be extracted; curves can be added by hand later.")
            self.warn1.setStyleSheet(f"color:{theme.ORANGE};")
        for c in ictx.charts:
            it = QtWidgets.QListWidgetItem(f"{c.id}  ·  page {c.page}\n{len(c.series)} series · {len(c.xlines)}×{len(c.ylines)} grid lines")
            try:
                pm = QtGui.QPixmap()
                pm.loadFromData(pe.render_png(ictx.page(c.page), pe.chart_region(c), 0.8, chart=None, tag_lines=False))
                it.setIcon(QtGui.QIcon(pm))
            except Exception:
                pass
            self.charts.addItem(it)
        self.page_text.setPlainText(ictx.text())
        if ictx.charts:
            self.charts.setCurrentRow(0)
        self._update_sent()
        self._go(0)

    def _chart_selected(self, row: int) -> None:
        if self.ictx is None or not 0 <= row < len(self.ictx.charts):
            return
        c = self.ictx.charts[row]
        try:
            png = pe.render_png(self.ictx.page(c.page), pe.chart_region(c), 2.0, chart=c)
        except Exception as exc:
            self.preview.setText(f"(no preview: {exc})")
            return
        pm = QtGui.QPixmap()
        pm.loadFromData(png)
        self.preview.setPixmap(pm)

    def _prompt(self):
        if self.ictx is None:
            return None
        if self._prompt_cache is None:
            self._prompt_cache = ai_import.make_prompt(self.ictx)
        return self._prompt_cache

    def _update_sent(self) -> None:
        pr = self._prompt()
        if pr is None:
            return
        system, user, images = pr
        kb = (len(system) + len(user) + sum(len(b) for _c, b in images)) / 1024
        self.sent_text.setPlainText(f"[ {len(images)} chart image(s), about {kb:,.0f} kB in total ]\n\n--- instructions ---\n{system}\n\n--- message ---\n{user}")

    # ================================================================== step 2
    def _page_interpret(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QHBoxLayout(w)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(14)
        left = QtWidgets.QVBoxLayout()
        left.setSpacing(8)
        self.m_ai = MethodCard("Ask Claude", "Sends the datasheet text and the chart images to the Anthropic API and reads back the interpretation.", "Fastest")
        self.m_paste = MethodCard("Use another LLM", "Copy a ready-made prompt into any LLM, then paste its JSON answer here.")
        self.m_file = MethodCard("Open an interpretation file", "A JSON interpretation saved earlier or written by hand.")
        self.m_empty = MethodCard("Start with an empty model", "Skip the interpretation and type every value yourself in the review step.")
        for m in (self.m_ai, self.m_paste, self.m_file, self.m_empty):
            left.addWidget(m)
        left.addStretch(1)
        lw = QtWidgets.QWidget()
        lw.setLayout(left)
        lw.setFixedWidth(330)
        lay.addWidget(lw)

        right = QtWidgets.QVBoxLayout()
        self.forms = QtWidgets.QStackedWidget()
        right.addWidget(self.forms, 1)
        self.busy = QtWidgets.QProgressBar()
        self.busy.setRange(0, 0)
        self.busy.setFixedHeight(4)
        self.busy.setTextVisible(False)
        self.busy.hide()
        self.status2 = QtWidgets.QLabel("")
        self.status2.setWordWrap(True)
        right.addWidget(self.busy)
        right.addWidget(self.status2)
        lay.addLayout(right, 1)

        # -- Claude
        f = Card(margins=(16, 14, 16, 14), spacing=10)
        h = QtWidgets.QLabel("Ask Claude (Anthropic API)")
        h.setStyleSheet("font-size:11pt; font-weight:700;")
        f.lay.addWidget(h)
        form = QtWidgets.QFormLayout()
        form.setVerticalSpacing(8)
        self.key = QtWidgets.QLineEdit(ai_import.api_key_from_env())
        self.key.setEchoMode(QtWidgets.QLineEdit.EchoMode.Password)
        self.key.setPlaceholderText("API key (or set ANTHROPIC_API_KEY): never saved")
        show = QtWidgets.QCheckBox("Show")
        show.toggled.connect(lambda on: self.key.setEchoMode(QtWidgets.QLineEdit.EchoMode.Normal if on else QtWidgets.QLineEdit.EchoMode.Password))
        kr = QtWidgets.QHBoxLayout()
        kr.addWidget(self.key, 1)
        kr.addWidget(show)
        self.llm = QtWidgets.QComboBox()
        self.llm.setEditable(True)
        self.llm.addItems(LLM_MODELS)
        form.addRow("API key", kr)
        form.addRow("Model", self.llm)
        f.lay.addLayout(form)
        self.consent = QtWidgets.QCheckBox("I agree to send this datasheet's text and the chart images to the Anthropic API")
        f.lay.addWidget(self.consent)
        row = QtWidgets.QHBoxLayout()
        b_prev = QtWidgets.QPushButton("Preview what will be sent")
        b_prev.clicked.connect(self._show_sent)
        self.b_ai = QtWidgets.QPushButton("Extract with Claude")
        self.b_ai.setProperty("kind", "start")
        self.b_ai.clicked.connect(self._run_ai)
        row.addWidget(b_prev)
        row.addStretch(1)
        row.addWidget(self.b_ai)
        f.lay.addLayout(row)
        n = QtWidgets.QLabel("The model only says what each thing is; the curve values are measured from the PDF, and every claim is checked "
                             "against the datasheet text before you see it.")
        n.setWordWrap(True)
        n.setProperty("dim", True)
        n.setStyleSheet("font-size:8.5pt;")
        f.lay.addWidget(n)
        f.lay.addStretch(1)
        self.forms.addWidget(f)

        # -- paste
        f = Card(margins=(16, 14, 16, 14), spacing=10)
        h = QtWidgets.QLabel("Use another LLM")
        h.setStyleSheet("font-size:11pt; font-weight:700;")
        f.lay.addWidget(h)
        row = QtWidgets.QHBoxLayout()
        self.b_copy = QtWidgets.QPushButton("1.  Copy prompt")
        self.b_copy.clicked.connect(self._copy_prompt)
        self.b_images = QtWidgets.QPushButton("2.  Save chart images…")
        self.b_images.setToolTip("Rendered charts with their grid lines tagged x0, x1 … / y0, y1 …: attach them to the prompt")
        self.b_images.clicked.connect(self._save_images)
        row.addWidget(self.b_copy)
        row.addWidget(self.b_images)
        row.addStretch(1)
        f.lay.addLayout(row)
        self.answer = QtWidgets.QPlainTextEdit()
        self.answer.setPlaceholderText("3.  Paste the LLM's JSON answer here")
        f.lay.addWidget(self.answer, 1)
        self.b_use = QtWidgets.QPushButton("Use pasted answer")
        self.b_use.setProperty("kind", "start")
        self.b_use.clicked.connect(self._use_answer)
        f.lay.addWidget(self.b_use, 0, Qt.AlignmentFlag.AlignRight)
        self.forms.addWidget(f)

        # -- file
        f = Card(margins=(16, 14, 16, 14), spacing=10)
        h = QtWidgets.QLabel("Open an interpretation file")
        h.setStyleSheet("font-size:11pt; font-weight:700;")
        t = QtWidgets.QLabel("An interpretation names the parameters (with a quote from the datasheet each) and says what every curve is; see the "
                             "prompt in step 1 for the structure.")
        t.setWordWrap(True)
        t.setProperty("dim", True)
        self.b_file = QtWidgets.QPushButton("Open interpretation file…")
        self.b_file.setProperty("kind", "start")
        self.b_file.clicked.connect(self._open_interp)
        f.lay.addWidget(h)
        f.lay.addWidget(t)
        f.lay.addWidget(self.b_file, 0, Qt.AlignmentFlag.AlignLeft)
        f.lay.addStretch(1)
        self.forms.addWidget(f)

        # -- empty
        f = Card(margins=(16, 14, 16, 14), spacing=10)
        h = QtWidgets.QLabel("Start with an empty model")
        h.setStyleSheet("font-size:11pt; font-weight:700;")
        t = QtWidgets.QLabel("You type the values in the review step, with the datasheet beside you. Nothing is read from the PDF, so no "
                             "values or curves are filled in.")
        t.setWordWrap(True)
        t.setProperty("dim", True)
        self.b_empty = QtWidgets.QPushButton("Continue with an empty model")
        self.b_empty.setProperty("kind", "start")
        self.b_empty.clicked.connect(self._empty_model)
        f.lay.addWidget(h)
        f.lay.addWidget(t)
        f.lay.addWidget(self.b_empty, 0, Qt.AlignmentFlag.AlignLeft)
        f.lay.addStretch(1)
        self.forms.addWidget(f)
        for i, m in enumerate((self.m_ai, self.m_paste, self.m_file, self.m_empty)):
            m.clicked.connect(lambda _=False, k=i: self.forms.setCurrentIndex(k))
        self.m_ai.setChecked(True)
        return w

    def _set_status(self, text: str, error: bool = False) -> None:
        self.status2.setText(text)
        self.status2.setStyleSheet(f"color:{theme.ERR};" if error else "")

    def _set_busy(self, on: bool) -> None:
        self._busy = on
        self.busy.setVisible(on)
        for b in (self.b_ai, self.b_use, self.b_file, self.b_copy, self.b_images, self.b_empty):
            b.setEnabled(not on)

    def _show_sent(self) -> None:
        self._update_sent()
        self.preview_tabs.setCurrentIndex(2)
        d = QtWidgets.QDialog(self)
        d.setWindowTitle("What will be sent to the Anthropic API")
        d.resize(820, 600)
        lay = QtWidgets.QVBoxLayout(d)
        e = QtWidgets.QPlainTextEdit(self.sent_text.toPlainText())
        e.setReadOnly(True)
        lay.addWidget(e)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close)
        bb.rejected.connect(d.reject)
        bb.accepted.connect(d.accept)
        lay.addWidget(bb)
        d.exec()

    def _run_ai(self) -> None:
        if self.ictx is None or self._busy:
            return
        if not self.consent.isChecked():
            self._set_status("Tick the box to confirm that the datasheet's text and chart images may be sent to the Anthropic API.", True)
            return
        key = self.key.text().strip()
        if not key:
            self._set_status("Enter an API key (or set the ANTHROPIC_API_KEY environment variable).", True)
            return
        system, user, images = self._prompt()
        model = self.llm.currentText().strip() or ai_import.DEFAULT_LLM_MODEL
        self._call_id += 1
        call = self._call_id
        self._set_busy(True)
        self._set_status(f"Asking {model}… this takes up to a minute.")
        run_task(lambda c, p: ai_import.call_anthropic(key, system, user, images, model=model),
                 on_done=lambda text, c=call: self._got_answer(text, c), on_fail=lambda msg, c=call: self._ai_failed(msg, c))

    def _ai_failed(self, msg: str, call: int) -> None:
        if call != self._call_id:
            return
        self._set_busy(False)
        self._set_status(msg, True)

    def _got_answer(self, text: str, call: int = -1) -> None:
        if call not in (-1, self._call_id):
            return                                                   # the dialog moved on (another datasheet, cancelled)
        self._set_busy(False)
        try:
            self._apply(ai_import.parse_response(text), True)
        except ai_import.AiError as exc:
            self.forms.setCurrentIndex(1)
            self.m_paste.setChecked(True)
            self.answer.setPlainText(text)
            self._set_status(f"{exc} The raw answer is in the box: correct it and use it.", True)

    def _copy_prompt(self) -> None:
        pr = self._prompt()
        if pr is None:
            return
        QtWidgets.QApplication.clipboard().setText(pr[0] + "\n\n" + pr[1])
        self._set_status("Prompt copied. Paste it into the LLM (attach the chart images), then paste its JSON answer below.")

    def _save_images(self) -> None:
        pr = self._prompt()
        if pr is None:
            return
        folder = QtWidgets.QFileDialog.getExistingDirectory(self, "Save the chart images in…")
        if not folder:
            return
        for caption, png in pr[2]:
            with open(os.path.join(folder, caption.replace(" ", "_") + ".png"), "wb") as fh:
                fh.write(png)
        self._set_status(f"Saved {len(pr[2])} image(s) in {folder}.")

    def _use_answer(self) -> None:
        try:
            self._apply(ai_import.parse_response(self.answer.toPlainText()), True)
        except ai_import.AiError as exc:
            self._set_status(str(exc), True)

    def _open_interp(self) -> None:
        path, _ = QtWidgets.QFileDialog.getOpenFileName(self, "Open interpretation", "", "Interpretation (*.json)")
        if not path:
            return
        try:
            with open(path, "r", encoding="utf-8") as fh:
                self._apply(ai_import.parse_response(fh.read()), False)
        except (OSError, ai_import.AiError) as exc:
            self._set_status(str(exc), True)

    def _empty_model(self) -> None:
        name = os.path.splitext(os.path.basename(self.path))[0] or "New battery"
        self._apply({"battery": {"name": name}, "parameters": [], "charts": [], "notes": ["Entered by hand beside the datasheet."]}, False)

    def _apply(self, interp: dict, ai: bool) -> None:
        if self.ictx is None:
            return
        try:
            model, issues = ai_import.apply_interpretation(self.ictx, interp, existing_ids=self.ctl.library.models.keys(),
                                                           source_name=os.path.basename(self.ictx.path), ai_assisted=ai)
        except Exception as exc:                                      # a malformed interpretation must not take the dialog down
            self._set_status(f"The interpretation could not be applied: {type(exc).__name__}: {exc}", True)
            return
        self.interp, self.draft, self.issues = interp, model, issues
        self.check_issues = []
        self._excluded = set()
        self.reviewed.setChecked(False)
        self._set_status("")
        self._fill_review()
        self._go(2)

    # ================================================================== step 3
    def _page_review(self) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(w)
        lay.setContentsMargins(0, 6, 0, 0)
        lay.setSpacing(8)
        top = Card(margins=(14, 10, 14, 10))
        row = QtWidgets.QHBoxLayout()
        self.glyph = QtWidgets.QLabel()
        self.glyph.setFixedSize(60, 60)
        row.addWidget(self.glyph)
        col = QtWidgets.QVBoxLayout()
        col.setSpacing(4)
        h = QtWidgets.QHBoxLayout()
        self.name = QtWidgets.QLineEdit()
        self.name.setStyleSheet("font-size:12pt; font-weight:700;")
        self.chip_state = Chip("Draft", theme.ORANGE)
        self.chip_ai = Chip("AI-assisted", theme.PURPLE)
        self.chip_conf = Chip("", theme.GREEN)
        h.addWidget(self.name, 1)
        for c in (self.chip_state, self.chip_ai, self.chip_conf):
            h.addWidget(c)
        col.addLayout(h)
        meta = QtWidgets.QHBoxLayout()
        self.maker, self.part, self.chem = QtWidgets.QLineEdit(), QtWidgets.QLineEdit(), QtWidgets.QLineEdit()
        for lab, ed in (("Maker", self.maker), ("Part", self.part), ("Chemistry", self.chem)):
            ed.editingFinished.connect(self._meta_edited)
            l = QtWidgets.QLabel(lab)
            l.setProperty("dim", True)
            meta.addWidget(l)
            meta.addWidget(ed, 1)
        col.addLayout(meta)
        row.addLayout(col, 1)
        top.lay.addLayout(row)
        lay.addWidget(top)

        split = QtWidgets.QSplitter(Qt.Orientation.Horizontal)
        self.tabs = QtWidgets.QTabWidget()
        split.addWidget(self.tabs)
        # parameters
        body = QtWidgets.QWidget()
        bl = QtWidgets.QVBoxLayout(body)
        bl.setContentsMargins(4, 4, 4, 4)
        self.rows: Dict[str, ParamRow] = {}
        for title, keys in GROUPS:
            sec = CollapsibleSection(title, expanded=title != GROUPS[2][0])
            for k in keys:
                r = ParamRow(k)
                r.edited.connect(self._param_edited)
                self.rows[k] = r
                sec.body_lay.addWidget(r)
            bl.addWidget(sec)
        bl.addStretch(1)
        sa = QtWidgets.QScrollArea()
        sa.setWidgetResizable(True)
        sa.setFrameShape(QtWidgets.QFrame.Shape.NoFrame)
        sa.setWidget(body)
        self.tabs.addTab(sa, "Parameters")
        # curves
        self.curves = QtWidgets.QTableWidget(0, 6)
        self.curves.setHorizontalHeaderLabels(["Use", "Curve", "Current (mA)", "Temp (°C)", "Points", "Source"])
        self.curves.verticalHeader().setVisible(False)
        self.curves.horizontalHeader().setStretchLastSection(True)
        self.curves.setColumnWidth(0, 40)
        self.curves.setColumnWidth(1, 150)
        self.curves.itemChanged.connect(self._curve_toggled)
        self.tabs.addTab(self.curves, "Curves")
        # issues
        self.issue_list = QtWidgets.QListWidget()
        self.tabs.addTab(self.issue_list, "Issues")
        # checks
        cw = QtWidgets.QWidget()
        cl = QtWidgets.QVBoxLayout(cw)
        self.b_checks = QtWidgets.QPushButton("Run checks")
        self.b_checks.setToolTip("Simulate the draft against its own curves and the nominal capacity")
        self.b_checks.clicked.connect(self._run_checks)
        self.check_list = QtWidgets.QListWidget()
        cl.addWidget(self.b_checks, 0, Qt.AlignmentFlag.AlignLeft)
        cl.addWidget(self.check_list, 1)
        self.tabs.addTab(cw, "Checks")

        right = Card(margins=(10, 8, 10, 8))
        self.view = QtWidgets.QComboBox()
        self.view.addItem("Digitised curves", "curves")
        self.view.addItem("Voltage vs. temperature", "temp")
        self.view.addItem("Verify on the datasheet", "verify")
        self.view.currentIndexChanged.connect(self._draw)
        right.lay.addWidget(self.view)
        self.vstack = QtWidgets.QStackedWidget()
        self.plot = pg.PlotWidget()
        style_plot(self.plot, "Voltage (V)", "Capacity (mAh)")
        self.vstack.addWidget(self.plot)
        self.verify = QtWidgets.QLabel("")
        self.verify.setAlignment(Qt.AlignmentFlag.AlignCenter)
        vs = QtWidgets.QScrollArea()
        vs.setWidgetResizable(True)
        vs.setWidget(self.verify)
        self.vstack.addWidget(vs)
        right.lay.addWidget(self.vstack, 1)
        self.vnote = QtWidgets.QLabel("")
        self.vnote.setWordWrap(True)
        self.vnote.setProperty("dim", True)
        self.vnote.setStyleSheet("font-size:8.5pt;")
        right.lay.addWidget(self.vnote)
        split.addWidget(right)
        split.setSizes([700, 440])
        lay.addWidget(split, 1)
        self.b_save_interp = QtWidgets.QPushButton("Save interpretation…")
        self.b_save_interp.setToolTip("Keep the interpretation (JSON) for the record or to apply again later")
        self.b_save_interp.setProperty("kind", "ghost")
        self.b_save_interp.clicked.connect(self._save_interp)
        lay.addWidget(self.b_save_interp, 0, Qt.AlignmentFlag.AlignLeft)
        self.tabs.currentChanged.connect(lambda i: self._run_checks() if i == 3 and not self.check_issues else None)
        return w

    def _final_model(self) -> Optional[BatteryModel]:
        """The draft without the curves the user switched off, with the header fields."""
        if self.draft is None:
            return None
        m = self.draft.copy(self.draft.id, self.name.text().strip() or self.draft.name)
        m.manufacturer, m.part_number, m.chemistry = self.maker.text().strip(), self.part.text().strip(), self.chem.text().strip()
        m.discharge_curves = [c for i, c in enumerate(self.draft.discharge_curves) if ("d", i) not in self._excluded]
        m.voltage_vs_temp = [c for i, c in enumerate(self.draft.voltage_vs_temp) if ("t", i) not in self._excluded]
        return m

    def _fill_review(self) -> None:
        d = self.draft
        if d is None:
            return
        self._loading = True
        self.name.setText(d.name)
        self.maker.setText(d.manufacturer)
        self.part.setText(d.part_number)
        self.chem.setText(d.chemistry)
        self.glyph.setPixmap(battery_glyph(56, d.chemistry))
        self.chip_ai.setVisible(d.ai_assisted)
        eff = d.effective_params()
        for k, r in self.rows.items():
            r.show_value(eff.get(k))
        rows = [("d", i, c) for i, c in enumerate(d.discharge_curves)] + [("t", i, c) for i, c in enumerate(d.voltage_vs_temp)]
        self.curves.setRowCount(len(rows))
        for r, (k, i, c) in enumerate(rows):
            use = QtWidgets.QTableWidgetItem("")
            use.setFlags(use.flags() | Qt.ItemFlag.ItemIsUserCheckable)
            use.setCheckState(Qt.CheckState.Unchecked if (k, i) in self._excluded else Qt.CheckState.Checked)
            use.setData(Qt.ItemDataRole.UserRole, (k, i))
            npts = len(c.capacity_mah) if k == "d" else len(c.temp_c)
            vals = ["discharge" if k == "d" else "voltage vs temperature", f"{c.current_ma:g}", f"{c.temp_c:g}" if k == "d" else "—", str(npts), c.source]
            self.curves.setItem(r, 0, use)
            for j, v in enumerate(vals):
                it = QtWidgets.QTableWidgetItem(v)
                it.setFlags(it.flags() & ~Qt.ItemFlag.ItemIsEditable)
                it.setToolTip(v)
                self.curves.setItem(r, j + 1, it)
        self._fill_issues()
        self.check_list.clear()
        self._loading = False
        self._draw()
        self._update_chips()
        self._update_save()

    def _fill_issues(self) -> None:
        self.issue_list.clear()
        order = {"error": 0, "warning": 1, "info": 2}
        shown = [i for i in self.issues if i.level != "info"]
        for i in sorted(shown, key=lambda i: order.get(i.level, 3)):
            it = QtWidgets.QListWidgetItem(("✗ " if i.level == "error" else "⚠ ") + f"{i.where}: {i.text}")
            it.setForeground(QtGui.QBrush(QtGui.QColor(LEVEL_COLORS.get(i.level, theme.TEXT))))
            it.setToolTip(i.text)
            self.issue_list.addItem(it)
        if not shown:
            self.issue_list.addItem("✓ Nothing to report: every quote was found in the datasheet and every curve could be digitised.")
        n_err = sum(1 for i in shown if i.level == "error")
        n_warn = len(shown) - n_err
        self.tabs.setTabText(2, "Issues" + (f"  ({n_err} ✗ {n_warn} ⚠)" if shown else "  ✓"))

    def _update_chips(self) -> None:
        m = self._final_model()
        if m is None:
            return
        try:
            label, sigma = summary.confidence(m)
        except Exception:
            label, sigma = "low", 1.0
        self.chip_conf.set(f"{label.capitalize()} confidence · ± {sigma * 100:.0f} %", CONFIDENCE_COLORS.get(label, theme.TEXT),
                           "Relative uncertainty of the runtime estimate at the model's reference load")
        self.chip_state.set("Draft", theme.ORANGE, "Becomes approved when you approve it")

    def _meta_edited(self) -> None:
        if not self._loading:
            self._draw()

    def _param_edited(self, key: str, text: str) -> None:
        if self._loading or self.draft is None:
            return
        text = text.strip().replace(",", ".")
        if text == "":
            self.draft.params.pop(key, None)
        else:
            try:
                value = float(text)
            except ValueError:
                QtWidgets.QMessageBox.warning(self, "Battery import", f"“{text}” is not a number.")
                self._fill_review()
                return
            old = self.draft.params.get(key)
            self.draft.set(key, value, kind=KIND_MANUAL, source="edited by user", note=f"was {old.value:g} ({old.kind}: {old.source})" if old else "")
        self._fill_review()

    def _curve_toggled(self, item: QtWidgets.QTableWidgetItem) -> None:
        if self._loading or item.column() != 0:
            return
        key = item.data(Qt.ItemDataRole.UserRole)
        if item.checkState() == Qt.CheckState.Checked:
            self._excluded.discard(key)
        else:
            self._excluded.add(key)
        self._draw()
        self._update_chips()
        self._update_save()

    # ------------------------------------------------------------------ drawing
    def _draw(self, *_a) -> None:
        mode = self.view.currentData()
        self.vstack.setCurrentIndex(1 if mode == "verify" else 0)
        m = self._final_model()
        if m is None:
            return
        if mode == "verify":
            self._draw_verify(m)
            return
        self.plot.clear()
        cur = sorted({c.current_ma for c in m.discharge_curves} | {c.current_ma for c in m.voltage_vs_temp})
        if mode == "curves":
            self.plot.setLabel("left", "Voltage (V)")
            self.plot.setLabel("bottom", "Capacity (mAh)")
            for c in m.discharge_curves:
                self.plot.plot(c.capacity_mah, c.voltage_v, pen=pg.mkPen(CURVE_COLORS[cur.index(c.current_ma) % len(CURVE_COLORS)], width=2))
            cut = m.get("cutoff_v")
            if cut is not None:
                self.plot.addItem(pg.InfiniteLine(cut, angle=0, movable=False, pen=pg.mkPen(theme.ERR, width=1, style=Qt.PenStyle.DashLine)))
            self.vnote.setText("  ".join(f'<span style="color:{CURVE_COLORS[k % len(CURVE_COLORS)]};">●</span> {c:g} mA' for k, c in enumerate(cur)))
            self.vnote.setTextFormat(Qt.TextFormat.RichText)
        else:
            self.plot.setLabel("left", "Stable-phase voltage (V)")
            self.plot.setLabel("bottom", "Temperature (°C)")
            for c in m.voltage_vs_temp:
                self.plot.plot(c.temp_c, c.voltage_v, pen=pg.mkPen(CURVE_COLORS[cur.index(c.current_ma) % len(CURVE_COLORS)], width=2))
            self.vnote.setText("" if m.voltage_vs_temp else "No voltage-against-temperature curve in this draft.")

    def _draw_verify(self, m: BatteryModel) -> None:
        """The datasheet's chart with the digitised points drawn back on it: they must sit on the lines."""
        if self.ictx is None or self.draft is None:
            return
        indexed = ([("d", i, c) for i, c in enumerate(self.draft.discharge_curves)] +
                   [("t", i, c) for i, c in enumerate(self.draft.voltage_vs_temp)])
        live = [(c, self.ictx.traces[c.source]) for k, i, c in indexed if (k, i) not in self._excluded and c.source in self.ictx.traces]
        if not live:
            self.verify.setText("Nothing to verify: no curve was digitised from the datasheet.")
            self.vnote.setText("")
            return
        cid = live[0][1]["chart"]
        chart = self.ictx.chart(cid)
        region = pe.chart_region(chart)
        scale = 2.2
        pm = QtGui.QPixmap()
        pm.loadFromData(pe.render_png(self.ictx.page(chart.page), region, scale, chart=None, tag_lines=False))
        p = QtGui.QPainter(pm)
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
        p.setPen(QtGui.QPen(QtGui.QColor("#ff2bd6"), 1))
        p.setBrush(QtGui.QColor(255, 43, 214, 200))
        n = 0
        for _c, tr in live:
            if tr["chart"] != cid:
                continue
            ax, bx, ay, by = tr["calibration"]
            for x, y in tr["points"]:
                X, Y = (x - bx) / ax, (y - by) / ay                       # back to PDF points through the axis calibration
                p.drawEllipse(QtCore.QPointF((X - region[0]) * scale, (region[3] - Y) * scale), 3.0, 3.0)
                n += 1
        p.end()
        pm = pm.scaledToWidth(max(320, self.vstack.width() - 36), Qt.TransformationMode.SmoothTransformation)
        self.verify.setPixmap(pm)
        self.vnote.setText(f"Chart {cid}: {n} digitised points (magenta) drawn back through the axis calibration. They should sit on the "
                           "datasheet's lines; points off the lines mean a wrong grid-line labelling or a swapped curve.")

    # ------------------------------------------------------------------ checks, saving
    def _run_checks(self) -> None:
        m = self._final_model()
        if m is None:
            return
        self.check_issues = check_model(m)
        self.check_list.clear()
        for i in self.check_issues:
            good = i.level == "info" and "apart" in i.text and float(i.text.split("(")[-1].split("%")[0]) <= 5.0
            mark, col = ("✓ ", theme.GREEN) if good else ("• ", theme.TEXT_DIM) if i.level == "info" else ("⚠ ", theme.ORANGE) if i.level == "warning" else ("✗ ", theme.ERR)
            it = QtWidgets.QListWidgetItem(f"{mark}{i.where}: {i.text}")
            it.setForeground(QtGui.QBrush(QtGui.QColor(col)))
            self.check_list.addItem(it)
        if not self.check_issues:
            self.check_list.addItem("No checks could be run.")

    def _update_save(self) -> None:
        m = self._final_model()
        problems = m.problems() if m is not None else ["no draft"]
        self.b_approve.setEnabled(not problems and self.reviewed.isChecked())
        self.b_approve.setToolTip("; ".join(problems) if problems else "" if self.reviewed.isChecked() else "Tick the review box first")
        self.b_draft.setEnabled(m is not None)

    def _save_interp(self) -> None:
        if self.interp is None:
            return
        path, _ = QtWidgets.QFileDialog.getSaveFileName(self, "Save interpretation", "interpretation.json", "Interpretation (*.json)")
        if path:
            with open(path, "w", encoding="utf-8") as fh:
                json.dump(self.interp, fh, indent=1, ensure_ascii=False)

    def _save(self, approve: bool) -> None:
        m = self._final_model()
        if m is None:
            return
        if approve and (m.problems() or not self.reviewed.isChecked()):
            return
        m.approved = bool(approve)
        m.notes.append(f"Imported from {m.source_file} ({'approved' if approve else 'draft'}).")
        saved = self.ctl.library.save(m)
        self.ctl.library_changed()
        self.saved_model = saved
        self.ctx.status_message.emit(f"Battery model “{saved.name}” {'added to the library' if approve else 'saved as a draft'}")
        if approve and self.ctl.model() is not None and not self.ctl.running and QtWidgets.QMessageBox.question(
                self, "Battery model", f"“{saved.name}” was added to the library.\n\nUse it for the simulation now?") == QtWidgets.QMessageBox.StandardButton.Yes:
            self.ctl.select_model(saved.id)
        self.accept()
