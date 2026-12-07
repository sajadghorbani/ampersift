"""The picture area of the LuxProbe card: the camera picture or the straightened plane, the regions over it, and (in DEFINE mode) the mouse tools -
drag the four corners of the hardware plane in the camera view; draw, move and resize regions in the plane view.
"""
from __future__ import annotations

from typing import Dict, List, Optional, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from ...luxprobe import OVERLAY_OPACITY, FrameResult, ProbeConfig, Roi, Shape, geometry
from ...luxprobe.config import MIN_ROI
from ..luxprobe_overlay import paint_overlay, plane_rect_polygon, region_polygon
from ..theme import FONT, TEXT_DIM

Qt = QtCore.Qt
HANDLE_PX = 7                                        # half the size of a handle
HIT_PX = 11                                          # how close the mouse must be to a handle to take it
MIN_DRAW = 0.012                                     # a rectangle drawn smaller than this (in 0..1 of the plane) is a click, not a region
HANDLE_CURSORS = [Qt.CursorShape.SizeFDiagCursor, Qt.CursorShape.SizeBDiagCursor, Qt.CursorShape.SizeFDiagCursor, Qt.CursorShape.SizeBDiagCursor,
                  Qt.CursorShape.SizeVerCursor, Qt.CursorShape.SizeHorCursor, Qt.CursorShape.SizeVerCursor, Qt.CursorShape.SizeHorCursor]


def handle_points(rect: List[float]) -> List[Tuple[float, float]]:
    """The eight handles of a rectangle ``[x, y, w, h]``: the corners (top-left, top-right, bottom-right, bottom-left), then the middles of the top,
    right, bottom and left edges."""
    x, y, w, h = rect
    return [(x, y), (x + w, y), (x + w, y + h), (x, y + h), (x + w / 2, y), (x + w, y + h / 2), (x + w / 2, y + h), (x, y + h / 2)]


def resize_rect(rect: List[float], handle: int, u: float, v: float) -> List[float]:
    """The rectangle after dragging ``handle`` to ``(u, v)`` (0..1 of the plane): the opposite side stays, the rectangle stays inside the plane and at least
    ``MIN_ROI`` wide and high."""
    x0, y0, x1, y1 = rect[0], rect[1], rect[0] + rect[2], rect[1] + rect[3]
    u, v = min(max(u, 0.0), 1.0), min(max(v, 0.0), 1.0)
    if handle in (0, 3, 7):
        x0 = min(u, x1 - MIN_ROI)
    if handle in (1, 2, 5):
        x1 = max(u, x0 + MIN_ROI)
    if handle in (0, 1, 4):
        y0 = min(v, y1 - MIN_ROI)
    if handle in (2, 3, 6):
        y1 = max(v, y0 + MIN_ROI)
    return [x0, y0, x1 - x0, y1 - y0]


class LuxCanvas(QtWidgets.QWidget):
    cornersEdited = QtCore.pyqtSignal()                  # a corner of the plane was dragged and let go
    regionEdited = QtCore.pyqtSignal(str)                # a region was moved or resized and let go (its id)
    regionDrawn = QtCore.pyqtSignal(list)                # a new rectangle [x, y, w, h] was drawn on the plane
    regionSelected = QtCore.pyqtSignal(str)              # a region was clicked ("" for none)
    regionDeleteRequested = QtCore.pyqtSignal(str)

    def __init__(self) -> None:
        super().__init__()
        self.setMinimumSize(260, 170)
        self.setMouseTracking(True)
        self.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        self.mode = "define"                             # "define" | "run"
        self.view = "camera"                             # "camera" | "plane"
        self.cfg: Optional[ProbeConfig] = None           # the panel's profile (edited in place while a tool is dragged)
        self.result: Optional[FrameResult] = None
        self.image: Optional[QtGui.QImage] = None
        self.frame_size = (0, 0)
        self.plane_size = (0, 0)
        self.selected = ""
        self.shapes: List[Shape] = []                    # debug geometry of the selected region, in the pixels of its patch
        self.shapes_patch = (1, 1)
        self.message = "No picture yet"
        self._scale = 1.0
        self._origin = QtCore.QPointF(0, 0)
        self._drag: Optional[dict] = None

    # ---- what is shown
    def set_picture(self, image: Optional[QtGui.QImage], frame_size: Tuple[int, int], plane_size: Tuple[int, int], view: str) -> None:
        self.image, self.frame_size, self.plane_size, self.view = image, frame_size, plane_size, view
        self.update()

    def set_shapes(self, shapes: List[Shape], patch_size: Tuple[int, int]) -> None:
        self.shapes, self.shapes_patch = shapes, patch_size
        self.update()

    # ---- geometry of the drawing
    def _fit(self) -> None:
        if self.image is None:
            return
        iw, ih = self.image.width(), self.image.height()
        m = 6.0
        self._scale = max(0.01, min((self.width() - 2 * m) / iw, (self.height() - 2 * m) / ih))
        self._origin = QtCore.QPointF((self.width() - iw * self._scale) / 2, (self.height() - ih * self._scale) / 2)

    def _to_view(self, x: float, y: float) -> QtCore.QPointF:
        return QtCore.QPointF(self._origin.x() + x * self._scale, self._origin.y() + y * self._scale)

    def _to_image(self, pos: QtCore.QPointF) -> Tuple[float, float]:
        return (pos.x() - self._origin.x()) / self._scale, (pos.y() - self._origin.y()) / self._scale

    def _plane_uv(self, pos: QtCore.QPointF) -> Tuple[float, float]:
        """Where the mouse is in 0..1 of the plane (plane view)."""
        x, y = self._to_image(pos)
        return x / max(self.image.width(), 1), y / max(self.image.height(), 1)               # type: ignore[union-attr]

    def _view_polygons(self) -> Dict[str, List[Tuple[float, float]]]:
        """The regions' corners in widget coordinates."""
        out: Dict[str, List[Tuple[float, float]]] = {}
        if self.cfg is None or self.image is None:
            return out
        fw, fh = self.frame_size
        try:
            for roi in self.cfg.rois:
                if self.view == "plane":
                    poly = plane_rect_polygon(roi, self.image.width(), self.image.height())
                else:
                    poly = region_polygon(self.cfg, roi, fw, fh, self.plane_size or None)
                out[roi.id] = [(self._to_view(x, y).x(), self._to_view(x, y).y()) for x, y in poly]
        except (geometry.GeometryError, ValueError):
            return {}
        return out

    def _corner_points(self) -> List[QtCore.QPointF]:
        fw, fh = self.frame_size
        return [self._to_view(x, y) for x, y in self.cfg.quad_px(fw, fh)] if self.cfg is not None else []

    # ---- painting
    def paintEvent(self, _ev) -> None:
        p = QtGui.QPainter(self)
        p.fillRect(self.rect(), QtGui.QColor("#070d1a"))
        if self.image is None or self.cfg is None:
            p.setPen(QtGui.QColor(TEXT_DIM))
            p.drawText(self.rect(), Qt.AlignmentFlag.AlignCenter | Qt.TextFlag.TextWordWrap, self.message)
            return
        self._fit()
        iw, ih = self.image.width(), self.image.height()
        target = QtCore.QRectF(self._origin.x(), self._origin.y(), iw * self._scale, ih * self._scale)
        p.setRenderHint(QtGui.QPainter.RenderHint.SmoothPixmapTransform, True)
        p.drawImage(target, self.image)
        polys = self._view_polygons()
        run = self.mode == "run"
        paint_overlay(p, polys, self.cfg, self.result, opacity=OVERLAY_OPACITY if run else 1.0, selected=self.selected, values=True,
                      bounds=QtCore.QRectF(target))
        if not run:
            if self.view == "camera":
                self._paint_corners(p)
            elif self.selected:
                self._paint_handles(p)
                self._paint_shapes(p)
            self._paint_rubber(p)
        p.end()

    def _paint_corners(self, p: QtGui.QPainter) -> None:
        pts = self._corner_points()
        if len(pts) != 4 or self.cfg.quad is None:                                  # type: ignore[union-attr]
            return
        pen = QtGui.QPen(QtGui.QColor("#ffd23f"))
        pen.setWidthF(1.6)
        pen.setStyle(Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.setBrush(Qt.BrushStyle.NoBrush)
        p.drawPolygon(QtGui.QPolygonF(pts))
        p.setPen(QtGui.QPen(QtGui.QColor("#0b1427"), 1.5))
        p.setBrush(QtGui.QColor("#ffd23f"))
        for i, q in enumerate(pts):
            p.drawEllipse(q, HANDLE_PX, HANDLE_PX)
        p.setPen(QtGui.QColor("#0b1427"))
        f = QtGui.QFont(FONT)
        f.setPixelSize(10)
        f.setBold(True)
        p.setFont(f)
        for q, name in zip(pts, ("1", "2", "3", "4")):
            p.drawText(QtCore.QRectF(q.x() - HANDLE_PX, q.y() - HANDLE_PX, 2 * HANDLE_PX, 2 * HANDLE_PX), Qt.AlignmentFlag.AlignCenter, name)

    def _selected_roi(self) -> Optional[Roi]:
        return next((r for r in self.cfg.rois if r.id == self.selected), None) if self.cfg is not None else None

    def _paint_handles(self, p: QtGui.QPainter) -> None:
        roi = self._selected_roi()
        if roi is None:
            return
        p.setPen(QtGui.QPen(QtGui.QColor("#0b1427"), 1.2))
        p.setBrush(QtGui.QColor(roi.color or "#ffffff"))
        for u, v in handle_points(roi.rect):
            q = self._to_view(u * self.image.width(), v * self.image.height())          # type: ignore[union-attr]
            p.drawRect(QtCore.QRectF(q.x() - HANDLE_PX / 1.4, q.y() - HANDLE_PX / 1.4, HANDLE_PX * 1.4, HANDLE_PX * 1.4))

    def _paint_shapes(self, p: QtGui.QPainter) -> None:
        """The decoder's sample points / needle over the selected region (they are in the pixels of its patch)."""
        roi = self._selected_roi()
        if roi is None or not self.shapes:
            return
        x, y, w, h = roi.rect
        pw, ph = self.shapes_patch
        iw, ih = self.image.width(), self.image.height()                                # type: ignore[union-attr]

        def pt(px: float, py: float) -> QtCore.QPointF:
            return self._to_view((x + px / max(pw, 1) * w) * iw, (y + py / max(ph, 1) * h) * ih)
        for s in self.shapes:
            pen = QtGui.QPen(QtGui.QColor(s.color), 1.6)
            p.setPen(pen)
            p.setBrush(Qt.BrushStyle.NoBrush)
            c = s.coords
            if s.kind == "point":
                p.setBrush(QtGui.QColor(s.color))
                p.drawEllipse(pt(c[0], c[1]), 2.4, 2.4)
            elif s.kind == "line":
                p.drawLine(pt(c[0], c[1]), pt(c[2], c[3]))
            elif s.kind == "rect":
                a, b = pt(c[0], c[1]), pt(c[0] + c[2], c[1] + c[3])
                p.drawRect(QtCore.QRectF(a, b))
            elif s.kind == "circle":
                r = c[2] / max(pw, 1) * w * iw * self._scale
                p.drawEllipse(pt(c[0], c[1]), r, r)

    def _paint_rubber(self, p: QtGui.QPainter) -> None:
        d = self._drag
        if d is None or d["kind"] != "draw":
            return
        a, b = d["start"], d["now"]
        pen = QtGui.QPen(QtGui.QColor("#ffffff"), 1.4, Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.setBrush(QtGui.QColor(255, 255, 255, 30))
        p.drawRect(QtCore.QRectF(QtCore.QPointF(*self._plane_to_view(*a)), QtCore.QPointF(*self._plane_to_view(*b))).normalized())

    def _plane_to_view(self, u: float, v: float) -> Tuple[float, float]:
        q = self._to_view(u * self.image.width(), v * self.image.height())                # type: ignore[union-attr]
        return q.x(), q.y()

    # ---- the mouse
    def _hit_corner(self, pos: QtCore.QPointF) -> int:
        if self.cfg is None or self.cfg.quad is None:
            return -1
        for i, q in enumerate(self._corner_points()):
            if (q - pos).manhattanLength() <= HIT_PX * 1.4:
                return i
        return -1

    def _hit_handle(self, pos: QtCore.QPointF) -> int:
        roi = self._selected_roi()
        if roi is None or self.image is None:
            return -1
        for i, (u, v) in enumerate(handle_points(roi.rect)):
            q = QtCore.QPointF(*self._plane_to_view(u, v))
            if (q - pos).manhattanLength() <= HIT_PX * 1.4:
                return i
        return -1

    def _hit_region(self, pos: QtCore.QPointF) -> Optional[Roi]:
        if self.cfg is None:
            return None
        polys = self._view_polygons()
        for roi in reversed(self.cfg.rois):                                                  # (the one drawn last is on top)
            poly = polys.get(roi.id)
            if poly and QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in poly]).containsPoint(pos, Qt.FillRule.OddEvenFill):
                return roi
        return None

    def mousePressEvent(self, ev: QtGui.QMouseEvent) -> None:
        self.setFocus()
        if self.image is None or self.cfg is None or ev.button() != Qt.MouseButton.LeftButton:
            return
        pos = ev.position()
        if self.mode == "run":
            roi = self._hit_region(pos)
            self.selected = roi.id if roi else ""
            self.regionSelected.emit(self.selected)
            self.update()
            return
        if self.view == "camera":
            i = self._hit_corner(pos)
            if i >= 0:
                self._drag = {"kind": "corner", "index": i}
            return
        h = self._hit_handle(pos)
        if h >= 0:
            self._drag = {"kind": "resize", "handle": h, "id": self.selected}
            return
        roi = self._hit_region(pos)
        if roi is not None:
            if roi.id != self.selected:
                self.selected = roi.id
                self.regionSelected.emit(roi.id)
            u, v = self._plane_uv(pos)
            self._drag = {"kind": "move", "id": roi.id, "du": u - roi.rect[0], "dv": v - roi.rect[1]}
            self.update()
            return
        if self.selected:
            self.selected = ""
            self.regionSelected.emit("")
        u, v = self._plane_uv(pos)
        if 0.0 <= u <= 1.0 and 0.0 <= v <= 1.0:
            self._drag = {"kind": "draw", "start": (u, v), "now": (u, v)}
        self.update()

    def mouseMoveEvent(self, ev: QtGui.QMouseEvent) -> None:
        pos = ev.position()
        d = self._drag
        if d is None:
            if self.mode == "define" and self.image is not None and self.cfg is not None:
                cur = Qt.CursorShape.ArrowCursor
                if self.view == "camera":
                    if self._hit_corner(pos) >= 0:
                        cur = Qt.CursorShape.SizeAllCursor
                else:
                    h = self._hit_handle(pos)
                    cur = HANDLE_CURSORS[h] if h >= 0 else (Qt.CursorShape.OpenHandCursor if self._hit_region(pos) else Qt.CursorShape.CrossCursor)
                self.setCursor(cur)
            return
        if self.cfg is None or self.image is None:
            return
        if d["kind"] == "corner":
            fw, fh = self.frame_size
            x, y = self._to_image(pos)
            quad = [list(p) for p in self.cfg.quad or []]
            quad[d["index"]] = [min(max(x / fw, 0.0), 1.0), min(max(y / fh, 0.0), 1.0)]
            self.cfg.quad = quad
        elif d["kind"] == "draw":
            u, v = self._plane_uv(pos)
            d["now"] = (min(max(u, 0.0), 1.0), min(max(v, 0.0), 1.0))
        else:
            roi = next((r for r in self.cfg.rois if r.id == d["id"]), None)
            if roi is None:
                return
            u, v = self._plane_uv(pos)
            if d["kind"] == "move":
                x = min(max(u - d["du"], 0.0), 1.0 - roi.rect[2])
                y = min(max(v - d["dv"], 0.0), 1.0 - roi.rect[3])
                roi.rect = [x, y, roi.rect[2], roi.rect[3]]
            else:
                roi.rect = resize_rect(roi.rect, d["handle"], u, v)
        self.update()

    def mouseReleaseEvent(self, ev: QtGui.QMouseEvent) -> None:
        d, self._drag = self._drag, None
        if d is None or ev.button() != Qt.MouseButton.LeftButton:
            return
        if d["kind"] == "corner":
            self.cornersEdited.emit()
        elif d["kind"] == "draw":
            (u0, v0), (u1, v1) = d["start"], d["now"]
            if abs(u1 - u0) >= MIN_DRAW and abs(v1 - v0) >= MIN_DRAW:
                self.regionDrawn.emit([min(u0, u1), min(v0, v1), abs(u1 - u0), abs(v1 - v0)])
        else:
            self.regionEdited.emit(d["id"])
        self.update()

    def keyPressEvent(self, ev: QtGui.QKeyEvent) -> None:
        if self.mode == "define" and self.selected and ev.key() in (Qt.Key.Key_Delete, Qt.Key.Key_Backspace):
            self.regionDeleteRequested.emit(self.selected)
            return
        if ev.key() == Qt.Key.Key_Escape and self.selected:
            self.selected = ""
            self.regionSelected.emit("")
            self.update()
            return
        if self.mode == "define" and self.view == "plane" and self.selected and self.cfg is not None and ev.key() in (Qt.Key.Key_Left, Qt.Key.Key_Right, Qt.Key.Key_Up, Qt.Key.Key_Down):
            roi = self._selected_roi()
            if roi is not None:
                step = 0.01 if ev.modifiers() & Qt.KeyboardModifier.ShiftModifier else 0.002
                dx = {Qt.Key.Key_Left: -step, Qt.Key.Key_Right: step}.get(ev.key(), 0.0)
                dy = {Qt.Key.Key_Up: -step, Qt.Key.Key_Down: step}.get(ev.key(), 0.0)
                roi.rect = [min(max(roi.rect[0] + dx, 0.0), 1.0 - roi.rect[2]), min(max(roi.rect[1] + dy, 0.0), 1.0 - roi.rect[3]), roi.rect[2], roi.rect[3]]
                self.regionEdited.emit(roi.id)
                self.update()
                return
        super().keyPressEvent(ev)
