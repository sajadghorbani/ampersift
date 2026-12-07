"""Painting for LuxProbe: a camera picture as a ``QImage``, the outline of every region and the value it read drawn over the picture.

The overlay of RUN mode is painted at ``OVERLAY_OPACITY`` (60 %): the values sit on the live picture without hiding what is under them. The same
painting serves the panel (every frame, in widget coordinates) and ``LuxProbe.snapshot(overlay=True)`` (a picture file, in picture pixels).
"""
from __future__ import annotations

from typing import Dict, List, Optional, Sequence, Tuple

import numpy as np
from PyQt6 import QtCore, QtGui

from ..luxprobe import OVERLAY_OPACITY, FrameResult, ProbeConfig, Roi, geometry
from .theme import FONT

OK_COLOR, BAD_COLOR = "#35d07f", "#ff5d73"
Polygon = List[Tuple[float, float]]


def to_qimage(rgb: np.ndarray) -> QtGui.QImage:
    """A ``QImage`` of a ``uint8`` RGB array. The array is kept alive by the image (attribute ``_keep``): do not modify it afterwards."""
    a = np.ascontiguousarray(rgb)
    h, w = a.shape[:2]
    img = QtGui.QImage(a.data, w, h, w * 3, QtGui.QImage.Format.Format_RGB888)
    img._keep = a                                                                    # type: ignore[attr-defined]
    return img


def region_polygon(cfg: ProbeConfig, roi: Roi, frame_w: int, frame_h: int, plane: Optional[Tuple[int, int]] = None) -> Polygon:
    """The four corners of a region in camera-picture pixels (through the homography of the plane: a tilted panel gives a tilted outline)."""
    pw, ph = plane or cfg.plane_size(frame_w, frame_h)
    h_mat = cfg.homography(frame_w, frame_h)
    x, y, w, h = cfg.roi_plane_rect(roi, pw, ph)
    xs, ys = geometry.apply(h_mat, np.array([x, x + w, x + w, x]), np.array([y, y, y + h, y + h]))
    return [(float(a), float(b)) for a, b in zip(xs, ys)]


def quad_polygon(cfg: ProbeConfig, frame_w: int, frame_h: int) -> Polygon:
    return [(float(x), float(y)) for x, y in cfg.quad_px(frame_w, frame_h)]


def chip_text(roi: Roi, result: Optional[FrameResult]) -> Tuple[str, bool]:
    """``(text, usable)``: what a region's chip says - its primary reading with the unit, or ``--`` when there is none."""
    if result is None:
        return "", False
    prop = result.properties.get(roi.key)
    if prop is None:
        return "", False
    if not prop.valid:
        return ("-- " + prop.text if prop.text else "--"), False
    text = prop.text
    if prop.type == "number" and len(text) > 6:
        try:
            text = f"{float(text):.4g}"                                   # (a computed number: four digits are enough to read on a picture)
        except ValueError:
            pass
    return (f"{text} {prop.unit}".strip() if prop.type == "number" else text), True


def _qcolor(c: str, alpha: Optional[float] = None) -> QtGui.QColor:
    q = QtGui.QColor(c)
    if alpha is not None:
        q.setAlphaF(alpha)
    return q


def _place_chip(rect: QtCore.QRectF, top: float, bottom: float, placed: List[QtCore.QRectF], bounds: Optional[QtCore.QRectF]) -> QtCore.QRectF:
    """Where a chip goes: above its region, else inside its top, else below it - the first place that is inside ``bounds`` and free of the chips already placed."""
    tries = []
    for y in (top - rect.height() - 2, top + 2, bottom + 2):
        r = QtCore.QRectF(rect)
        r.moveTop(y)
        if bounds is not None:
            r.moveLeft(min(max(r.left(), bounds.left()), max(bounds.left(), bounds.right() - r.width())))
            r.moveTop(min(max(r.top(), bounds.top()), max(bounds.top(), bounds.bottom() - r.height())))
        tries.append(r)
    for r in tries:
        if not any(r.intersects(q) for q in placed):
            return r
    return tries[0]


def paint_overlay(p: QtGui.QPainter, polygons: Dict[str, Polygon], cfg: ProbeConfig, result: Optional[FrameResult], opacity: float = OVERLAY_OPACITY,
                  selected: str = "", values: bool = True, font_px: float = 0.0, bounds: Optional[QtCore.QRectF] = None) -> None:
    """Draw every region's outline and, with ``values``, a chip with its reading above it, at ``opacity``. ``polygons`` are the regions' corners in
    the painter's coordinates (region id -> four points). The region ``selected`` is drawn thicker; chips are kept inside ``bounds`` and apart from each other."""
    placed: List[QtCore.QRectF] = []
    p.save()
    p.setOpacity(opacity)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)
    for roi in cfg.rois:
        poly = polygons.get(roi.id)
        if poly is None or not roi.enabled:
            continue
        text, usable = chip_text(roi, result)
        show_state = result is not None and bool(result.properties)
        col = roi.color or OK_COLOR
        pen = QtGui.QPen(_qcolor(col if (usable or not show_state) else BAD_COLOR))
        pen.setWidthF(3.0 if roi.id == selected else 1.8)
        if show_state and not usable:
            pen.setStyle(QtCore.Qt.PenStyle.DashLine)
        p.setPen(pen)
        p.setBrush(QtCore.Qt.BrushStyle.NoBrush)
        p.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(x, y) for x, y in poly]))
        if not values:
            continue
        label = f"{roi.name}  {text}".strip() if text else roi.name
        xs, ys = [q[0] for q in poly], [q[1] for q in poly]
        left, top, height = min(xs), min(ys), max(ys) - min(ys)
        font = QtGui.QFont(FONT)
        font.setPixelSize(int(font_px or max(11.0, min(22.0, height * 0.30))))
        font.setBold(True)
        p.setFont(font)
        fm = QtGui.QFontMetricsF(font)
        w = fm.horizontalAdvance(label) + 10
        h = fm.height() + 4
        rect = _place_chip(QtCore.QRectF(left, top - h - 2, w, h), top, max(ys), placed, bounds)
        placed.append(rect)
        p.setPen(QtCore.Qt.PenStyle.NoPen)
        p.setBrush(QtGui.QBrush(_qcolor("#0b1427", 0.85)))
        p.drawRoundedRect(rect, 4, 4)
        p.setBrush(QtGui.QBrush(_qcolor(col if (usable or not show_state) else BAD_COLOR)))
        p.drawRect(QtCore.QRectF(rect.left(), rect.top(), 3, rect.height()))
        p.setPen(_qcolor("#ffffff"))
        p.drawText(rect.adjusted(7, 0, -3, 0), QtCore.Qt.AlignmentFlag.AlignVCenter | QtCore.Qt.AlignmentFlag.AlignLeft, label)
    p.restore()


def render_picture(rgb: np.ndarray, result: Optional[FrameResult], cfg: ProbeConfig, overlay: bool = True) -> QtGui.QImage:
    """The picture as a ``QImage`` at its own size with, when ``overlay``, the regions and values drawn over it (the way RUN mode shows them). A profile
    whose corners make no usable plane draws the picture alone."""
    img = to_qimage(rgb).copy()
    if overlay:
        h, w = rgb.shape[:2]
        try:
            polys = {r.id: region_polygon(cfg, r, w, h) for r in cfg.rois}
        except (geometry.GeometryError, ValueError):
            return img
        p = QtGui.QPainter(img)
        paint_overlay(p, polys, cfg, result, font_px=max(12.0, h / 40.0), bounds=QtCore.QRectF(0, 0, w, h))
        p.end()
    return img


def plane_rect_polygon(roi: Roi, scale_x: float, scale_y: float, origin: Tuple[float, float] = (0.0, 0.0)) -> Polygon:
    """A region's corners in a straightened-plane view drawn ``scale_x`` / ``scale_y`` pixels per unit of the plane (0..1) from ``origin``."""
    x, y, w, h = roi.rect
    ox, oy = origin
    return [(ox + x * scale_x, oy + y * scale_y), (ox + (x + w) * scale_x, oy + y * scale_y), (ox + (x + w) * scale_x, oy + (y + h) * scale_y),
            (ox + x * scale_x, oy + (y + h) * scale_y)]


def region_polygons(rois: Sequence[Roi], fn) -> Dict[str, Polygon]:
    return {r.id: fn(r) for r in rois}
