"""Render widgets (charts, tables, whole cards) to images: clipboard and PNG files."""
from __future__ import annotations

from typing import Optional

from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme

CAPTION_H = 24


def paint_graphics_layout(p: QtGui.QPainter, glw, scale: float, overlays=()) -> None:
    """Paint a pyqtgraph GraphicsLayoutWidget at ``scale`` x. ``QWidget.render`` mishandles scaled QGraphicsViews (it paints
    only part of the scene), so the scene is rendered directly and the widgets laid over it (legend, tooltip) after it."""
    src = glw.mapToScene(glw.viewport().rect()).boundingRect()
    glw.scene().render(p, QtCore.QRectF(0, 0, glw.width() * scale, glw.height() * scale), src)
    for w in overlays:
        if w.isVisible():
            p.save()
            p.translate(w.x() * scale, w.y() * scale)
            p.scale(scale, scale)
            w.render(p)
            p.restore()


def render_image(widget: QtWidgets.QWidget, scale: float = 2.0, caption: str = "", body=None) -> QtGui.QImage:
    """Render ``widget`` (with its overlays, legends and annotations) at ``scale`` x its on-screen size.
    ``caption`` adds a one-line title band on top (card title and the time range shown). ``body(painter, scale)`` replaces
    the default widget rendering (used for graphics views)."""
    size = widget.size()
    band = CAPTION_H if caption else 0
    img = QtGui.QImage(max(1, int(size.width() * scale)), max(1, int((size.height() + band) * scale)),
                       QtGui.QImage.Format.Format_ARGB32)
    img.fill(QtGui.QColor(theme.PANEL))
    p = QtGui.QPainter(img)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    p.setRenderHint(QtGui.QPainter.RenderHint.TextAntialiasing)
    if caption:
        p.save()
        p.scale(scale, scale)
        f = QtGui.QFont(theme.FONT)
        f.setPointSizeF(9.5)
        f.setBold(True)
        p.setFont(f)
        p.setPen(QtGui.QColor(theme.TEXT))
        p.drawText(QtCore.QRectF(10, 0, size.width() - 20, band), int(QtCore.Qt.AlignmentFlag.AlignVCenter), caption)
        p.restore()
        p.translate(0, band * scale)
    if body is not None:
        body(p, scale)
    else:
        p.scale(scale, scale)
        widget.render(p)
    p.end()
    return img


def copy_widget_image(widget: QtWidgets.QWidget, scale: float = 2.0, caption: str = "", body=None) -> QtGui.QImage:
    img = render_image(widget, scale, caption, body)
    QtWidgets.QApplication.clipboard().setImage(img)
    return img


def save_widget_image(parent: Optional[QtWidgets.QWidget], widget: QtWidgets.QWidget, default_name: str = "chart.png",
                      scale: float = 2.0, caption: str = "", body=None) -> Optional[str]:
    path, _ = QtWidgets.QFileDialog.getSaveFileName(parent, "Save image", default_name, "PNG image (*.png)")
    if not path:
        return None
    if not render_image(widget, scale, caption, body).save(path, "PNG"):
        QtWidgets.QMessageBox.warning(parent, "Save image", f"Could not write {path}")
        return None
    return path
