"""Vector icons painted at runtime (no image files, no emoji-font dependence)."""
from __future__ import annotations

import math
from functools import lru_cache

from PyQt6 import QtCore, QtGui

from . import theme

Qt = QtCore.Qt


def _app_pixmap(size: int) -> QtGui.QPixmap:
    """The Ampersift mark: a rounded navy tile with a current-trace glyph (a flat sleep line, a wake-up spike)."""
    pm = QtGui.QPixmap(size, size)
    pm.fill(Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    s = float(size)
    tile = QtCore.QRectF(s * .04, s * .04, s * .92, s * .92)
    grad = QtGui.QLinearGradient(0, 0, s, s)
    grad.setColorAt(0.0, QtGui.QColor("#1b3a73"))
    grad.setColorAt(1.0, QtGui.QColor("#0a1328"))
    p.setPen(QtGui.QPen(QtGui.QColor("#2f7bff"), max(1.0, s * .035)))
    p.setBrush(grad)
    p.drawRoundedRect(tile, s * .22, s * .22)
    path = QtGui.QPainterPath()
    pts = [(.14, .66), (.34, .66), (.40, .30), (.47, .78), (.55, .22), (.62, .66), (.86, .66)]
    path.moveTo(s * pts[0][0], s * pts[0][1])
    for x, y in pts[1:]:
        path.lineTo(s * x, s * y)
    glow = QtGui.QPen(QtGui.QColor(47, 123, 255, 90), s * .12, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(glow)
    p.setBrush(Qt.BrushStyle.NoBrush)
    p.drawPath(path)
    line = QtGui.QPen(QtGui.QColor("#e8f1ff"), max(1.2, s * .055), Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(line)
    p.drawPath(path)
    p.end()
    return pm


@lru_cache(maxsize=1)
def app_icon() -> QtGui.QIcon:
    """One icon, many sizes - used for the taskbar / window icon, the header logo and every dialog title bar."""
    ic = QtGui.QIcon()
    for sz in (16, 20, 24, 32, 40, 48, 64, 96, 128, 256):
        ic.addPixmap(_app_pixmap(sz))
    return ic


@lru_cache(maxsize=256)
def icon(kind: str, color: str = theme.TEXT, size: int = 18) -> QtGui.QIcon:
    pm = QtGui.QPixmap(size * 2, size * 2)          # painted at 2x for crisp edges on scaled displays
    pm.fill(Qt.GlobalColor.transparent)
    p = QtGui.QPainter(pm)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing)
    s = size * 2
    pen = QtGui.QPen(QtGui.QColor(color), s * 0.09, Qt.PenStyle.SolidLine, Qt.PenCapStyle.RoundCap, Qt.PenJoinStyle.RoundJoin)
    p.setPen(pen)
    p.setBrush(Qt.BrushStyle.NoBrush)
    c = QtGui.QColor(color)
    m = s * 0.2
    if kind == "play":
        p.setBrush(c)
        p.drawPolygon(QtGui.QPolygonF([QtCore.QPointF(s * .34, m), QtCore.QPointF(s * .34, s - m), QtCore.QPointF(s * .78, s / 2)]))
    elif kind == "pause":
        p.setBrush(c)
        w = s * 0.14
        p.drawRoundedRect(QtCore.QRectF(s * .30, m, w, s - 2 * m), 2, 2)
        p.drawRoundedRect(QtCore.QRectF(s * .56, m, w, s - 2 * m), 2, 2)
    elif kind == "refresh":
        r = QtCore.QRectF(m, m, s - 2 * m, s - 2 * m)
        p.drawArc(r, 40 * 16, 280 * 16)
        a = math.radians(40)
        cx, cy, rad = s / 2, s / 2, (s - 2 * m) / 2
        tip = QtCore.QPointF(cx + rad * math.cos(a), cy - rad * math.sin(a))
        p.setBrush(c)
        p.drawPolygon(QtGui.QPolygonF([tip, QtCore.QPointF(tip.x() + s * .02, tip.y() - s * .2), QtCore.QPointF(tip.x() + s * .2, tip.y() + s * .04)]))
    elif kind == "calendar":
        p.drawRoundedRect(QtCore.QRectF(m, m + s * .06, s - 2 * m, s - 2 * m - s * .06), 3, 3)
        p.drawLine(QtCore.QPointF(m, s * .42), QtCore.QPointF(s - m, s * .42))
        p.drawLine(QtCore.QPointF(s * .36, m * .6), QtCore.QPointF(s * .36, m + s * .1))
        p.drawLine(QtCore.QPointF(s * .64, m * .6), QtCore.QPointF(s * .64, m + s * .1))
    elif kind == "gear":
        cx = cy = s / 2
        for k in range(8):
            a = math.radians(k * 45)
            p.drawLine(QtCore.QPointF(cx + s * .30 * math.cos(a), cy + s * .30 * math.sin(a)),
                       QtCore.QPointF(cx + s * .42 * math.cos(a), cy + s * .42 * math.sin(a)))
        p.drawEllipse(QtCore.QPointF(cx, cy), s * .24, s * .24)
        p.drawEllipse(QtCore.QPointF(cx, cy), s * .09, s * .09)
    elif kind == "link":
        p.drawRoundedRect(QtCore.QRectF(m * .7, s * .36, s * .42, s * .28), s * .14, s * .14)
        p.drawRoundedRect(QtCore.QRectF(s * .88 - s * .42, s * .36, s * .42, s * .28), s * .14, s * .14)
    elif kind == "unlink":                                 # two separate links and a slash: not synchronised
        p.drawRoundedRect(QtCore.QRectF(m * .5, s * .38, s * .32, s * .24), s * .12, s * .12)
        p.drawRoundedRect(QtCore.QRectF(s - m * .5 - s * .32, s * .38, s * .32, s * .24), s * .12, s * .12)
        p.drawLine(QtCore.QPointF(s * .24, s * .8), QtCore.QPointF(s * .76, s * .2))
    elif kind in ("chain", "chain_broken"):                # connected / not connected: two chain links, joined or apart
        p.translate(s / 2, s / 2)
        p.rotate(-45)
        w, h = s * .46, s * .26
        gap = s * .30 if kind == "chain_broken" else s * .12
        p.drawRoundedRect(QtCore.QRectF(-gap - w / 2 - s * .02, -h / 2, w, h), h / 2, h / 2)
        p.drawRoundedRect(QtCore.QRectF(gap - w / 2 + s * .02, -h / 2, w, h), h / 2, h / 2)
        if kind == "chain":
            p.drawLine(QtCore.QPointF(-gap * .5, 0), QtCore.QPointF(gap * .5, 0))
        else:                                              # (a short slash across the gap)
            p.drawLine(QtCore.QPointF(0, -h * .9), QtCore.QPointF(0, h * .9))
    elif kind == "plus":
        p.drawLine(QtCore.QPointF(s / 2, m), QtCore.QPointF(s / 2, s - m))
        p.drawLine(QtCore.QPointF(m, s / 2), QtCore.QPointF(s - m, s / 2))
    elif kind == "dots":
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)
        for k in range(3):
            p.drawEllipse(QtCore.QPointF(s / 2, s * (0.25 + 0.25 * k)), s * .07, s * .07)
    elif kind == "pen":
        p.drawLine(QtCore.QPointF(m, s - m), QtCore.QPointF(s * .70, s * .30))
        p.drawLine(QtCore.QPointF(s * .70, s * .30), QtCore.QPointF(s * .80, s * .20))
        p.drawLine(QtCore.QPointF(m, s - m), QtCore.QPointF(m + s * .04, s - m - s * .18))
        p.drawLine(QtCore.QPointF(m, s - m), QtCore.QPointF(m + s * .18, s - m - s * .04))
        p.drawLine(QtCore.QPointF(s * .62, s * .22), QtCore.QPointF(s * .78, s * .38))
    elif kind == "win_min":
        p.drawLine(QtCore.QPointF(s * .25, s * .55), QtCore.QPointF(s * .75, s * .55))
    elif kind == "win_max":
        p.drawRect(QtCore.QRectF(s * .27, s * .27, s * .46, s * .46))
    elif kind == "win_restore":
        p.drawRect(QtCore.QRectF(s * .27, s * .35, s * .38, s * .38))
        p.drawLine(QtCore.QPointF(s * .38, s * .35), QtCore.QPointF(s * .38, s * .25))
        p.drawLine(QtCore.QPointF(s * .38, s * .25), QtCore.QPointF(s * .73, s * .25))
        p.drawLine(QtCore.QPointF(s * .73, s * .25), QtCore.QPointF(s * .73, s * .60))
        p.drawLine(QtCore.QPointF(s * .73, s * .60), QtCore.QPointF(s * .65, s * .60))
    elif kind == "win_tray":                               # hide to the system tray: an arrow going down into a tray
        p.drawLine(QtCore.QPointF(s * .50, s * .20), QtCore.QPointF(s * .50, s * .56))
        p.drawLine(QtCore.QPointF(s * .36, s * .43), QtCore.QPointF(s * .50, s * .57))
        p.drawLine(QtCore.QPointF(s * .64, s * .43), QtCore.QPointF(s * .50, s * .57))
        p.drawLine(QtCore.QPointF(s * .24, s * .70), QtCore.QPointF(s * .76, s * .70))
        p.drawLine(QtCore.QPointF(s * .24, s * .70), QtCore.QPointF(s * .24, s * .62))
        p.drawLine(QtCore.QPointF(s * .76, s * .70), QtCore.QPointF(s * .76, s * .62))
    elif kind == "win_close":
        p.drawLine(QtCore.QPointF(s * .27, s * .27), QtCore.QPointF(s * .73, s * .73))
        p.drawLine(QtCore.QPointF(s * .73, s * .27), QtCore.QPointF(s * .27, s * .73))
    elif kind == "minimize":
        p.drawLine(QtCore.QPointF(m, s * .68), QtCore.QPointF(s - m, s * .68))
    elif kind == "maximize":
        p.drawRoundedRect(QtCore.QRectF(m, m, s - 2 * m, s - 2 * m), 2, 2)
    elif kind == "restore":
        p.drawRoundedRect(QtCore.QRectF(m, m + s * .12, s - 2 * m - s * .12, s - 2 * m - s * .12), 2, 2)
        p.drawLine(QtCore.QPointF(m + s * .12, m), QtCore.QPointF(s - m, m))
        p.drawLine(QtCore.QPointF(s - m, m), QtCore.QPointF(s - m, s - m - s * .12))
    elif kind == "copy":
        p.drawRoundedRect(QtCore.QRectF(m + s * .12, m + s * .12, s - 2 * m - s * .12, s - 2 * m - s * .12), 2, 2)
        p.drawRoundedRect(QtCore.QRectF(m, m, s - 2 * m - s * .12, s - 2 * m - s * .12), 2, 2)
    elif kind == "close":
        p.drawLine(QtCore.QPointF(m + 2, m + 2), QtCore.QPointF(s - m - 2, s - m - 2))
        p.drawLine(QtCore.QPointF(s - m - 2, m + 2), QtCore.QPointF(m + 2, s - m - 2))
    elif kind == "wave":                                   # device glyph
        path = QtGui.QPainterPath()
        path.moveTo(m * .5, s * .55)
        for x, y in ((.28, .55), (.36, .22), (.46, .82), (.56, .38), (.64, .55), (.9, .55)):
            path.lineTo(s * x, s * y)
        p.drawPath(path)
    elif kind == "chart":
        p.drawLine(QtCore.QPointF(m, m), QtCore.QPointF(m, s - m))
        p.drawLine(QtCore.QPointF(m, s - m), QtCore.QPointF(s - m, s - m))
        path = QtGui.QPainterPath()
        path.moveTo(m + 3, s * .62)
        for x, y in ((.4, .45), (.55, .6), (.8, .3)):
            path.lineTo(s * x, s * y)
        p.drawPath(path)
    elif kind == "tab":
        p.drawRoundedRect(QtCore.QRectF(m, m + s * .08, s - 2 * m, s - 2 * m - s * .08), 3, 3)
        p.drawLine(QtCore.QPointF(m, s * .38), QtCore.QPointF(s - m, s * .38))
    elif kind == "bolt":                                   # automation glyph
        path = QtGui.QPainterPath()
        path.moveTo(s * .58, m * .8)
        for x, y in ((.28, .56), (.50, .56), (.40, .95), (.74, .40), (.52, .40)):
            path.lineTo(s * x, s * y)
        path.closeSubpath()
        p.drawPath(path)
    elif kind == "uart":
        p.drawRoundedRect(QtCore.QRectF(m, s * .3, s - 2 * m, s * .4), 4, 4)
        p.drawLine(QtCore.QPointF(s * .3, s * .45), QtCore.QPointF(s * .7, s * .45))
        p.drawLine(QtCore.QPointF(s * .3, s * .58), QtCore.QPointF(s * .55, s * .58))
    elif kind == "meter":                                  # multimeter: a gauge dial with its needle
        p.drawArc(QtCore.QRectF(m * .6, m * .9, s - 2 * m * .6, s - 2 * m * .6), 20 * 16, 140 * 16)
        p.drawLine(QtCore.QPointF(s * .5, s * .62), QtCore.QPointF(s * .70, s * .34))
        p.drawLine(QtCore.QPointF(m * .6, s * .84), QtCore.QPointF(s - m * .6, s * .84))
        for a in (50, 90, 130):
            r0, r1 = s * .38, s * .46
            ca, sa = math.cos(math.radians(a)), math.sin(math.radians(a))
            p.drawLine(QtCore.QPointF(s * .5 + r0 * ca, s * .62 - r0 * sa), QtCore.QPointF(s * .5 + r1 * ca, s * .62 - r1 * sa))
    elif kind == "otii":                                   # Otii Arc: a rounded body with a waveform and a connector
        p.drawRoundedRect(QtCore.QRectF(s * .14, s * .22, s * .72, s * .48), 5, 5)
        path = QtGui.QPainterPath()
        path.moveTo(s * .24, s * .50)
        for x, y in ((.36, .50), (.43, .32), (.52, .62), (.60, .40), (.66, .50), (.76, .50)):
            path.lineTo(s * x, s * y)
        p.drawPath(path)
        p.drawLine(QtCore.QPointF(s * .40, s * .70), QtCore.QPointF(s * .40, s * .86))
        p.drawLine(QtCore.QPointF(s * .60, s * .70), QtCore.QPointF(s * .60, s * .86))
        p.drawLine(QtCore.QPointF(s * .34, s * .86), QtCore.QPointF(s * .66, s * .86))
    elif kind == "attenuator":                             # RF attenuator: three bars of falling height on a baseline
        for x, top in ((.18, .20), (.42, .42), (.66, .64)):
            p.drawRoundedRect(QtCore.QRectF(s * x, s * top, s * .16, s * (.80 - top)), 2, 2)
        p.drawLine(QtCore.QPointF(m * .6, s * .88), QtCore.QPointF(s - m * .6, s * .88))
    elif kind == "chamber":                                # climate chamber: a box with a door handle and a small thermometer
        p.drawRoundedRect(QtCore.QRectF(s * .08, s * .16, s * .60, s * .66), 3, 3)
        p.drawLine(QtCore.QPointF(s * .08, s * .34), QtCore.QPointF(s * .68, s * .34))
        p.drawLine(QtCore.QPointF(s * .56, s * .46), QtCore.QPointF(s * .56, s * .66))
        p.drawLine(QtCore.QPointF(s * .22, s * .82), QtCore.QPointF(s * .22, s * .90))
        p.drawLine(QtCore.QPointF(s * .54, s * .82), QtCore.QPointF(s * .54, s * .90))
        p.drawLine(QtCore.QPointF(s * .84, s * .20), QtCore.QPointF(s * .84, s * .60))
        p.drawEllipse(QtCore.QPointF(s * .84, s * .70), s * .075, s * .075)
    elif kind == "scope":                                  # oscilloscope: a screen with a centre cross and a sine trace, two knobs below
        p.drawRoundedRect(QtCore.QRectF(s * .08, s * .14, s * .84, s * .60), 3, 3)
        faint = QtGui.QPen(pen)
        faint.setColor(QtGui.QColor(c.red(), c.green(), c.blue(), 110))
        faint.setWidthF(pen.widthF() * .6)
        p.setPen(faint)
        p.drawLine(QtCore.QPointF(s * .50, s * .14), QtCore.QPointF(s * .50, s * .74))
        p.drawLine(QtCore.QPointF(s * .08, s * .44), QtCore.QPointF(s * .92, s * .44))
        p.setPen(pen)
        path = QtGui.QPainterPath()
        path.moveTo(s * .14, s * .44)
        for i in range(1, 25):
            t = i / 24
            path.lineTo(s * (.14 + .72 * t), s * (.44 - .20 * math.sin(2 * math.pi * 2 * t)))
        p.drawPath(path)
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)
        for x in (.30, .50, .70):
            p.drawEllipse(QtCore.QPointF(s * x, s * .87), s * .05, s * .05)
    elif kind == "funcgen":                                # function generator: a box with a sine, a square wave and output sockets
        p.drawRoundedRect(QtCore.QRectF(s * .08, s * .22, s * .84, s * .56), 3, 3)
        path = QtGui.QPainterPath()
        path.moveTo(s * .16, s * .50)
        for i in range(1, 13):
            t = i / 12
            path.lineTo(s * (.16 + .30 * t), s * (.50 - .14 * math.sin(2 * math.pi * t)))
        p.drawPath(path)
        sq = QtGui.QPainterPath()
        sq.moveTo(s * .54, s * .56)
        for x, y in ((.54, .38), (.64, .38), (.64, .56), (.74, .56), (.74, .38), (.84, .38)):
            sq.lineTo(s * x, s * y)
        p.drawPath(sq)
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)
        for x in (.28, .50, .72):
            p.drawEllipse(QtCore.QPointF(s * x, s * .88), s * .05, s * .05)
    elif kind == "luxprobe":                               # LuxProbe: a camera - a body with a viewfinder bump, a lens and a small reading
        p.drawRoundedRect(QtCore.QRectF(s * .08, s * .28, s * .84, s * .56), 4, 4)
        p.drawLine(QtCore.QPointF(s * .30, s * .28), QtCore.QPointF(s * .36, s * .16))
        p.drawLine(QtCore.QPointF(s * .36, s * .16), QtCore.QPointF(s * .60, s * .16))
        p.drawLine(QtCore.QPointF(s * .60, s * .16), QtCore.QPointF(s * .66, s * .28))
        p.drawEllipse(QtCore.QPointF(s * .50, s * .56), s * .17, s * .17)
        p.setBrush(c)
        p.setPen(Qt.PenStyle.NoPen)
        p.drawEllipse(QtCore.QPointF(s * .50, s * .56), s * .06, s * .06)
        p.drawEllipse(QtCore.QPointF(s * .80, s * .38), s * .035, s * .035)
    elif kind == "psu":                                    # power supply: a plug with a bolt
        p.drawRoundedRect(QtCore.QRectF(s * .22, s * .30, s * .56, s * .46), 4, 4)
        p.drawLine(QtCore.QPointF(s * .36, s * .30), QtCore.QPointF(s * .36, s * .14))
        p.drawLine(QtCore.QPointF(s * .64, s * .30), QtCore.QPointF(s * .64, s * .14))
        p.drawLine(QtCore.QPointF(s * .5, s * .76), QtCore.QPointF(s * .5, s * .88))
        path = QtGui.QPainterPath()
        path.moveTo(s * .54, s * .36)
        for x, y in ((.42, .54), (.52, .54), (.46, .70)):
            path.lineTo(s * x, s * y)
        p.drawPath(path)
    p.end()
    pm = pm.scaled(size, size, Qt.AspectRatioMode.KeepAspectRatio, Qt.TransformationMode.SmoothTransformation)
    return QtGui.QIcon(pm)
