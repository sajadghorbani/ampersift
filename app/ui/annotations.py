"""Drawn chart annotations: text notes, arrows and rulers (Δt / ΔI) that live on the time axis.

Each annotation is a persisted ``KIND_ANNOTATION`` event with ``data["shape"]`` ("text" | "arrow" | "ruler"), so it is
saved with the recording, shows up in the Events panel, follows the data when zooming/panning and is part of exported
chart images. Positions are stored as session time (ns) and linear current (µA) - never as pixels - so they stay on
the right sample in log-Y mode and when the display scale changes.
"""
from __future__ import annotations

import math
from typing import Dict, List, Optional, Tuple

import pyqtgraph as pg
from PyQt6 import QtCore, QtGui, QtWidgets

from ..core.events import KIND_ANNOTATION, Event
from ..core.units import format_quantity
from . import theme
from .colorpick import SWATCHES, SwatchPicker

Qt = QtCore.Qt
SHAPES = ("text", "arrow", "ruler")
TOOL_LABELS = {"text": "Text note", "arrow": "Arrow", "ruler": "Ruler (Δt / ΔI)"}
TOOL_HINTS = {"text": "click where the note belongs", "arrow": "drag from the tail to the head",
              "ruler": "drag between two points to measure Δt and ΔI"}
COLORS = [("Yellow", "#ffd23f"), ("Green", "#5ad17a"), ("Red", "#ff5d73"), ("Cyan", "#22d3ee"),
          ("Orange", "#ff9f43"), ("White", "#ffffff")]
LOG_FLOOR_UA = 1e-3
HIT_PX = 12.0


SPAN_COLOR = "#5ad17a"
SPAN_COLORS = [("Green", "#5ad17a"), ("Blue", "#4aa3ff"), ("Yellow", "#ffd23f"), ("Orange", "#ff9f43"), ("Red", "#ff5d73"),
               ("Purple", "#a78bfa"), ("Cyan", "#22d3ee"), ("Pink", "#f472b6"), ("White", "#ffffff")]


class SpanNoteDialog(QtWidgets.QDialog):
    """Text + colour of an annotated selection (a shaded time span with a name). Colours are swatches or a #rrggbb."""

    def __init__(self, parent, text: str = "", color: str = SPAN_COLOR, title: str = "Annotate selection") -> None:
        super().__init__(parent)
        self.setWindowTitle(title)
        self.setMinimumWidth(420)
        form = QtWidgets.QFormLayout()
        self.text = QtWidgets.QLineEdit(text)
        self.text.setPlaceholderText("e.g. radio TX")
        form.addRow("Note", self.text)
        self.picker = SwatchPicker(color, SWATCHES[:16])
        form.addRow("Colour", self.picker)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self.reject)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(bb)
        self.text.setFocus()

    def values(self) -> Tuple[str, str]:
        return self.text.text().strip(), self.picker.color


class ShapeItem(pg.GraphicsObject):
    """One annotation, painted in *scene* units (logical pixels) so arrow heads and text keep their size when the chart
    is zoomed and also when the chart is rendered at 2x for an exported image."""

    def __init__(self, shape: str, p0: Tuple[float, float], p1: Optional[Tuple[float, float]], text: str, color: str,
                 detail: str = "") -> None:
        super().__init__()
        # ``kind``, not ``shape``: QGraphicsItem.shape() is a method that pyqtgraph calls when hit-testing clicks
        self.kind, self.p0, self.p1, self.text, self.detail = shape, p0, p1, text, detail
        self.color = QtGui.QColor(color)
        self.setZValue(45)
        self._font = QtGui.QFont(theme.FONT)
        self._font.setPointSizeF(9.0)

    def set_geometry(self, p0, p1, detail: str = "") -> None:
        self.prepareGeometryChange()
        self.p0, self.p1, self.detail = p0, p1, detail
        self.update()

    # -- geometry helpers --------------------------------------------------------------------------
    def _scene_points(self) -> List[QtCore.QPointF]:
        tr = self.sceneTransform()
        pts = [tr.map(QtCore.QPointF(*self.p0))]
        if self.p1 is not None:
            pts.append(tr.map(QtCore.QPointF(*self.p1)))
        return pts

    def scene_points(self) -> List[QtCore.QPointF]:
        return self._scene_points()

    def _label(self) -> str:
        if self.kind == "ruler":
            return self.detail if not self.text else f"{self.text}  ·  {self.detail}"
        return self.text

    def _box_size(self) -> QtCore.QSizeF:
        fm = QtGui.QFontMetricsF(self._font)
        lines = self._label().split("\n") or [""]
        w = max(fm.horizontalAdvance(s) for s in lines) + 14
        return QtCore.QSizeF(min(w, 360.0), fm.height() * len(lines) + 8)

    def boundingRect(self) -> QtCore.QRectF:
        inv, ok = self.sceneTransform().inverted()
        pts = self._scene_points()
        if not ok or not pts:
            return QtCore.QRectF()
        box = self._box_size()
        r = QtCore.QRectF(pts[0], pts[-1]).normalized()
        r.adjust(-box.width() - 40, -box.height() - 60, box.width() + 40, box.height() + 40)
        return inv.mapRect(r)

    # -- painting ------------------------------------------------------------------------------------
    def paint(self, p: QtGui.QPainter, *_a) -> None:
        pts = self._scene_points()
        if not pts or any(not (math.isfinite(q.x()) and math.isfinite(q.y())) for q in pts):
            return
        inv, ok = self.sceneTransform().inverted()
        if not ok:
            return
        p.save()
        p.setTransform(inv, True)                       # from here on: scene units
        p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
        col = QtGui.QColor(self.color)
        pen = QtGui.QPen(col, 1.8)
        pen.setCosmetic(True)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        if self.kind == "text":
            self._paint_text(p, pts[0], col)
        elif self.kind == "arrow" and len(pts) == 2:
            self._paint_arrow(p, pts[0], pts[1], col)
        elif self.kind == "ruler" and len(pts) == 2:
            self._paint_ruler(p, pts[0], pts[1], col)
        p.restore()

    def _plot_rect(self) -> Optional[QtCore.QRectF]:
        """The plot area in scene units, so a note can be kept inside it (None when the item is not on a chart)."""
        vb = self.getViewBox()
        return vb.sceneBoundingRect() if vb is not None else None

    def _paint_box(self, p: QtGui.QPainter, anchor: QtCore.QPointF, col: QtGui.QColor, below: bool = False) -> None:
        box = self._box_size()
        x, y = anchor.x(), anchor.y()
        rect = QtCore.QRectF(x - box.width() / 2, y + 8 if below else y - box.height() - 8, box.width(), box.height())
        area = self._plot_rect()
        if area is not None and area.width() > box.width() and area.height() > box.height():
            # never outside the plot: a note near the top edge slides down, one near a side edge slides inwards
            rect.moveLeft(min(max(rect.left(), area.left() + 2), area.right() - box.width() - 2))
            rect.moveTop(min(max(rect.top(), area.top() + 2), area.bottom() - box.height() - 2))
        p.setPen(QtGui.QPen(col, 1.2))
        p.setBrush(QtGui.QColor(14, 26, 49, 225))
        p.drawRoundedRect(rect, 5, 5)
        p.setFont(self._font)
        p.setPen(col)
        p.drawText(rect.adjusted(7, 4, -7, -4), int(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter), self._label())

    def _paint_text(self, p: QtGui.QPainter, a: QtCore.QPointF, col: QtGui.QColor) -> None:
        p.setPen(QtGui.QPen(col, 1.2))
        p.drawLine(a, QtCore.QPointF(a.x(), a.y() - 8))              # leader from the note to the point
        p.setBrush(col)
        p.drawEllipse(a, 3.2, 3.2)
        self._paint_box(p, a, col)

    @staticmethod
    def _head(p: QtGui.QPainter, tail: QtCore.QPointF, tip: QtCore.QPointF, col: QtGui.QColor, size: float = 11.0) -> None:
        ang = math.atan2(tip.y() - tail.y(), tip.x() - tail.x())
        a1, a2 = ang + math.radians(155), ang - math.radians(155)
        poly = QtGui.QPolygonF([tip, QtCore.QPointF(tip.x() + size * math.cos(a1), tip.y() + size * math.sin(a1)),
                                QtCore.QPointF(tip.x() + size * math.cos(a2), tip.y() + size * math.sin(a2))])
        p.setBrush(col)
        p.drawPolygon(poly)

    def _paint_arrow(self, p: QtGui.QPainter, a: QtCore.QPointF, b: QtCore.QPointF, col: QtGui.QColor) -> None:
        p.drawLine(a, b)
        self._head(p, a, b, col)
        if self.text:
            self._paint_box(p, a, col)

    def _paint_ruler(self, p: QtGui.QPainter, a: QtCore.QPointF, b: QtCore.QPointF, col: QtGui.QColor) -> None:
        dash = QtGui.QPen(col, 1.4, Qt.PenStyle.DashLine)
        p.setPen(dash)
        corner = QtCore.QPointF(b.x(), a.y())
        p.drawLine(a, corner)                                         # Δt leg
        p.drawLine(corner, b)                                         # ΔI leg
        p.setPen(QtGui.QPen(col, 1.8))
        p.drawLine(a, b)
        p.setBrush(col)
        for q in (a, b):
            p.drawEllipse(q, 3.4, 3.4)
        mid = QtCore.QPointF((a.x() + b.x()) / 2, min(a.y(), b.y()))             # (scene y grows downwards: min = the higher corner)
        self._paint_box(p, mid, col)                                          # the readout sits on top of the measured area


class AnnotationLayer(QtCore.QObject):
    """Owns the annotation tools and items of one chart."""

    tool_changed = QtCore.pyqtSignal(str)

    def __init__(self, chart) -> None:
        super().__init__(chart)
        self.chart = chart
        self.tool = ""
        self.color = COLORS[0][1]
        self._items: Dict[Tuple[str, int], ShapeItem] = {}
        self._sig = None
        self._preview: Optional[ShapeItem] = None

    # ------------------------------------------------------------------ coordinates
    def _to_ua(self, y_view: float) -> float:
        return 10.0 ** y_view if self.chart.log_y else y_view

    def _to_view(self, ua: float) -> float:
        return math.log10(max(ua, LOG_FLOOR_UA)) if self.chart.log_y else ua

    def _session_id(self) -> str:
        c = self.chart
        return c.traces[0][0] if c.traces else "live"

    def _detail(self, t0: float, y0: float, t1: float, y1: float) -> str:
        dt, di = t1 - t0, y1 - y0
        s = f"Δt {format_quantity(abs(dt), 's', 4)}  ΔI {'+' if di >= 0 else '−'}{format_quantity(abs(di), 'uA', 3)}"
        return s

    # ---------------------------------------------------------------------- tools
    def set_tool(self, tool: str) -> None:
        tool = tool if tool in SHAPES else ""
        if tool == self.tool:
            return
        self.tool = tool
        self.chart.vb.tool = tool
        self.chart.glw.setCursor(Qt.CursorShape.CrossCursor if tool else Qt.CursorShape.ArrowCursor)
        self._clear_preview()
        if tool:
            self.chart.ctx.status_message.emit(f"Annotate · {TOOL_LABELS[tool]}: {TOOL_HINTS[tool]}  (Esc to finish)")
        self.tool_changed.emit(tool)

    def cancel(self) -> bool:
        """Leave the annotation tool; True when one was active (so Esc does not also clear the selection)."""
        if not self.tool:
            return False
        self.set_tool("")
        return True

    def _clear_preview(self) -> None:
        if self._preview is not None:
            self.chart.plot.removeItem(self._preview)
            self._preview = None

    def drag(self, t0: float, y0: float, t1: float, y1: float, finished: bool) -> None:
        """Arrow / ruler gesture from the view box."""
        if self.tool not in ("arrow", "ruler"):
            return
        detail = self._detail(t0, self._to_ua(y0), t1, self._to_ua(y1)) if self.tool == "ruler" else ""
        if self._preview is None:
            self._preview = ShapeItem(self.tool, (t0, y0), (t1, y1), "", self.color, detail)
            self.chart.plot.addItem(self._preview, ignoreBounds=True)
        self._preview.set_geometry((t0, y0), (t1, y1), detail)
        if finished:
            self._clear_preview()
            if abs(t1 - t0) < 1e-9 and abs(y1 - y0) < 1e-12:
                return
            label = ""
            if self.tool == "arrow":
                label, ok = QtWidgets.QInputDialog.getText(self.chart, "Arrow annotation", "Note (optional):")
                if not ok:
                    return
            self._add(self.tool, t0, y0, t1, y1, label)

    def click(self, t: float, y: float) -> bool:
        """Text tool: place a note. Returns True when the click was consumed."""
        if self.tool != "text":
            return False
        text, ok = QtWidgets.QInputDialog.getMultiLineText(self.chart, "Text annotation", "Note:")
        if ok and text.strip():
            self._add("text", t, y, None, None, text.strip())
        return True

    # ------------------------------------------------------------------ persistence
    def _add(self, shape: str, t0: float, y0_view: float, t1: Optional[float], y1_view: Optional[float], text: str) -> Event:
        sid = self._session_id()
        sess = self.chart.ctx.session(sid) or self.chart.ctx.live
        data = {"shape": shape, "y": self._to_ua(y0_view)}
        if t1 is not None:
            data["t2_ns"] = int(self.chart.ctx.session_ns(sid, t1))
            data["y2"] = self._to_ua(y1_view)
        ev = sess.events.add(Event(t_ns=int(self.chart.ctx.session_ns(sid, t0)), kind=KIND_ANNOTATION, label=text,
                                   color=self.color, data=data))
        self.rebuild(force=True)
        self.chart._last_sig = None
        return ev

    def add_programmatic(self, shape: str, t0: float, ua0: float, t1: Optional[float] = None, ua1: Optional[float] = None,
                         text: str = "", color: Optional[str] = None) -> Event:
        """API used by tests and scripts: times in display seconds, currents in µA."""
        if color:
            self.color = color
        return self._add(shape, t0, self._to_view(ua0), t1, None if ua1 is None else self._to_view(ua1), text)

    def _sessions(self) -> List[str]:
        return sorted({r[0] for r in self.chart.traces} or {"live"})

    def shapes(self) -> List[Tuple[str, Event]]:
        out = []
        for sid in self._sessions():
            sess = self.chart.ctx.session(sid)
            if sess is None:
                continue
            for ev in sess.events.all((KIND_ANNOTATION,)):
                if ev.data.get("shape") in SHAPES:
                    out.append((sid, ev))
        return out

    # ---------------------------------------------------------------------- drawing
    def rebuild(self, force: bool = False) -> None:
        if KIND_ANNOTATION not in self.chart.event_kinds:
            for it in self._items.values():
                self.chart.plot.removeItem(it)
            self._items.clear()
            self._sig = None
            return
        ctx = self.chart.ctx
        sig = (self.chart.log_y, tuple((s, ctx.session(s).events.version, ctx.session(s).time_offset_ns)
                                       for s in self._sessions() if ctx.session(s)))
        if sig == self._sig and not force:
            return
        self._sig = sig
        wanted = {}
        for sid, ev in self.shapes():
            wanted[(sid, ev.id)] = ev
        for key in [k for k in self._items if k not in wanted]:
            self.chart.plot.removeItem(self._items.pop(key))
        for (sid, eid), ev in wanted.items():
            d = ev.data
            p0 = (ctx.display_s(sid, ev.t_ns), self._to_view(float(d.get("y", 0.0))))
            p1 = None
            detail = ""
            if "t2_ns" in d:
                p1 = (ctx.display_s(sid, d["t2_ns"]), self._to_view(float(d.get("y2", 0.0))))
            if d["shape"] == "ruler" and p1 is not None:
                detail = self._detail(p0[0], float(d.get("y", 0.0)), p1[0], float(d.get("y2", 0.0)))
            it = self._items.get((sid, eid))
            if it is None:
                it = ShapeItem(d["shape"], p0, p1, ev.label, ev.color or self.color, detail)
                self.chart.plot.addItem(it, ignoreBounds=True)
                self._items[(sid, eid)] = it
            else:
                it.text, it.color = ev.label, QtGui.QColor(ev.color or self.color)
                it.set_geometry(p0, p1, detail)
            it.setToolTip(f"{d['shape']}: {ev.label}".strip(": "))

    # ----------------------------------------------------------------------- editing
    def hit(self, scene_pos: QtCore.QPointF) -> Optional[Tuple[str, Event]]:
        """The annotation closest to a scene position (within HIT_PX), or None."""
        best, best_d = None, HIT_PX
        for (sid, eid), it in self._items.items():
            pts = it.scene_points()
            if not pts:
                continue
            ds = [math.hypot(q.x() - scene_pos.x(), q.y() - scene_pos.y()) for q in pts]
            if len(pts) == 2:
                ds.append(_seg_dist(scene_pos, pts[0], pts[1]))
            d = min(ds)
            if d < best_d:
                ev = next((e for e in self.chart.ctx.session(sid).events.all((KIND_ANNOTATION,)) if e.id == eid), None)
                if ev is not None:
                    best, best_d = (sid, ev), d
        return best

    def edit_text(self, sid: str, ev: Event) -> None:
        text, ok = QtWidgets.QInputDialog.getMultiLineText(self.chart, "Edit annotation", "Note:", ev.label)
        if ok:
            self.chart.ctx.session(sid).events.update(ev.id, label=text.strip())
            self.rebuild(force=True)

    def set_color(self, sid: str, ev: Event, color: str) -> None:
        self.chart.ctx.session(sid).events.update(ev.id, color=color)
        self.rebuild(force=True)

    def delete(self, sid: str, ev: Event) -> None:
        self.chart.ctx.session(sid).events.remove(ev.id)
        self.rebuild(force=True)
        self.chart._last_sig = None

    def clear_all(self) -> int:
        n = 0
        for sid, ev in self.shapes():
            self.chart.ctx.session(sid).events.remove(ev.id)
            n += 1
        self.rebuild(force=True)
        self.chart._last_sig = None
        return n

    def fill_menu(self, menu: QtWidgets.QMenu) -> None:
        """Tool picker + colour + clear (used by the title-bar button and the context menu)."""
        grp = QtGui.QActionGroup(menu)
        off = menu.addAction("Off - normal pan / select")
        off.setCheckable(True)
        off.setChecked(not self.tool)
        off.triggered.connect(lambda: self.set_tool(""))
        grp.addAction(off)
        for key in SHAPES:
            a = menu.addAction({"text": "Text note   (T)", "arrow": "Arrow   (A)", "ruler": "Ruler Δt / ΔI   (R)"}[key])
            a.setCheckable(True)
            a.setChecked(self.tool == key)
            a.triggered.connect(lambda _=False, k=key: self.set_tool(k))
            grp.addAction(a)
        cm = menu.addMenu("Colour")
        for name, hexv in COLORS:
            a = cm.addAction(name)
            a.setIcon(theme.dot_icon(hexv))
            a.setCheckable(True)
            a.setChecked(self.color == hexv)
            a.triggered.connect(lambda _=False, h=hexv: setattr(self, "color", h))
        menu.addSeparator()
        n = len(self._items)
        c = menu.addAction(f"Remove all drawn annotations ({n})")
        c.setEnabled(n > 0)
        c.triggered.connect(self.clear_all)

    def cleanup(self) -> None:
        self._clear_preview()


def _seg_dist(p: QtCore.QPointF, a: QtCore.QPointF, b: QtCore.QPointF) -> float:
    ax, ay, bx, by = a.x(), a.y(), b.x(), b.y()
    dx, dy = bx - ax, by - ay
    L = dx * dx + dy * dy
    u = 0.0 if L == 0 else max(0.0, min(1.0, ((p.x() - ax) * dx + (p.y() - ay) * dy) / L))
    return math.hypot(p.x() - (ax + u * dx), p.y() - (ay + u * dy))
