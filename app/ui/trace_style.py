"""Per-trace appearance of a chart: the clickable legend and the dialog that edits colour, line width and line style."""
from __future__ import annotations

from typing import Dict, List, Tuple

from PyQt6 import QtCore, QtWidgets

from . import theme
from .colorpick import SWATCHES, SwatchPicker

Qt = QtCore.Qt

LINE_STYLES: List[Tuple[str, str, Qt.PenStyle]] = [
    ("solid", "Solid", Qt.PenStyle.SolidLine),
    ("dash", "Dashed", Qt.PenStyle.DashLine),
    ("dot", "Dotted", Qt.PenStyle.DotLine),
    ("dashdot", "Dash-dot", Qt.PenStyle.DashDotLine),
]
DEFAULT_WIDTH = 1.3


def pen_style(key: str) -> Qt.PenStyle:
    return next((s for k, _label, s in LINE_STYLES if k == key), Qt.PenStyle.SolidLine)


class Legend(QtWidgets.QWidget):
    """Colour squares with trace names, laid over the chart's top right. Clicking a square asks for that trace's style."""

    swatch_clicked = QtCore.pyqtSignal(object)           # the trace reference

    def __init__(self, parent: QtWidgets.QWidget) -> None:
        super().__init__(parent)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground, True)
        self._lay = QtWidgets.QHBoxLayout(self)
        self._lay.setContentsMargins(0, 0, 0, 0)
        self._lay.setSpacing(14)

    def set_entries(self, entries: List[Tuple[object, str, str, bool]]) -> None:
        """``entries``: (reference, colour, name, visible-line)."""
        while self._lay.count():
            item = self._lay.takeAt(0)
            cell = item.widget()
            if cell is not None:
                cell.setParent(None)                         # gone from findChildren at once; freed by the event loop
                cell.deleteLater()
        for ref, color, name, _line in entries:
            cell = QtWidgets.QWidget()
            row = QtWidgets.QHBoxLayout(cell)
            row.setContentsMargins(0, 0, 0, 0)
            row.setSpacing(5)
            sq = QtWidgets.QPushButton()
            sq.setFixedSize(13, 13)
            sq.setCursor(Qt.CursorShape.PointingHandCursor)
            sq.setToolTip("Click to change this trace's colour and line style")
            sq.setStyleSheet(f"QPushButton{{background:{color}; border:1px solid #ffffff55; border-radius:3px;}}"
                             f"QPushButton:hover{{border-color:#ffffff;}}")
            sq.clicked.connect(lambda _=False, r=ref: self.swatch_clicked.emit(r))
            label = QtWidgets.QLabel(name)
            label.setStyleSheet(f"color:{theme.TEXT}; background:transparent;")
            label.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents, True)
            row.addWidget(sq)
            row.addWidget(label)
            self._lay.addWidget(cell)
            cell.show()                                      # (a widget added to a visible parent is not shown until the event loop runs)
        self._lay.activate()
        self.adjustSize()


class TraceStyleDialog(QtWidgets.QDialog):
    """Colour, line width, line style and the min / max band of one trace. Changes are reported as they are made (so the
    chart shows them at once); Cancel restores the style the dialog was opened with."""

    changed = QtCore.pyqtSignal(dict)

    def __init__(self, parent, name: str, style: Dict, device_color: str) -> None:
        super().__init__(parent)
        self.setWindowTitle(f"Trace style - {name}")
        self.setMinimumWidth(420)
        self._start = dict(style)
        self._device_color = device_color
        form = QtWidgets.QFormLayout()
        self.color = SwatchPicker(style["color"], SWATCHES[:16])
        self.color.changed.connect(lambda _c: self._emit())
        form.addRow("Colour", self.color)
        self.line_width = QtWidgets.QDoubleSpinBox()
        self.line_width.setRange(0.5, 6.0)
        self.line_width.setSingleStep(0.5)
        self.line_width.setDecimals(1)
        self.line_width.setSuffix(" px")
        self.line_width.setValue(float(style["width"]))
        self.line_width.valueChanged.connect(lambda _v: self._emit())
        form.addRow("Line width", self.line_width)
        self.dash = QtWidgets.QComboBox()
        for key, label, _s in LINE_STYLES:
            self.dash.addItem(label, key)
        self.dash.setCurrentIndex(max(0, self.dash.findData(style["dash"])))
        self.dash.currentIndexChanged.connect(lambda _i: self._emit())
        form.addRow("Line style", self.dash)
        self.band = QtWidgets.QCheckBox("Show the min / max envelope")
        self.band.setToolTip("The faint band behind the line: the lowest and highest sample of every pixel column")
        self.band.setChecked(bool(style["band"]))
        self.band.toggled.connect(lambda _on: self._emit())
        form.addRow("", self.band)
        reset = QtWidgets.QPushButton("Device colour")
        reset.setToolTip("Use the colour of the device again")
        reset.clicked.connect(self._reset_color)
        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.addButton(reset, QtWidgets.QDialogButtonBox.ButtonRole.ResetRole)
        bb.accepted.connect(self.accept)
        bb.rejected.connect(self._cancel)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addLayout(form)
        lay.addWidget(bb)

    def values(self) -> Dict:
        return {"color": self.color.color, "width": self.line_width.value(), "dash": self.dash.currentData(), "band": self.band.isChecked()}

    def _emit(self) -> None:
        self.changed.emit(self.values())

    def _reset_color(self) -> None:
        self.color.set_color(self._device_color)
        self._emit()

    def _cancel(self) -> None:
        self.changed.emit(dict(self._start))
        self.reject()
