"""Forms of the LuxProbe card built from the decoders' own descriptions: a decoder declares its settings (``Param``) and what can be taught
(``teach_actions``), so a decoder that is added needs no interface code here.
"""
from __future__ import annotations

from typing import Any, Callable, Dict, List, Sequence, Tuple

from PyQt6 import QtCore, QtWidgets

from ...luxprobe import Param

Qt = QtCore.Qt


def _range(p: Param, default_lo: float, default_hi: float) -> Tuple[float, float]:
    return (p.min if p.min is not None else default_lo), (p.max if p.max is not None else default_hi)


def make_editor(p: Param, value: Any, changed: Callable[[], None]) -> Tuple[QtWidgets.QWidget, Callable[[], Any]]:
    """``(widget, getter)`` for one setting; ``changed`` is called when the user edits it."""
    t = p.type
    if t == "int":
        w: QtWidgets.QWidget = QtWidgets.QSpinBox()
        lo, hi = _range(p, -1_000_000, 1_000_000)
        w.setRange(int(lo), int(hi))
        w.setValue(int(value))
        if p.unit:
            w.setSuffix(f" {p.unit}")
        w.valueChanged.connect(lambda _v: changed())
        get = w.value
    elif t == "float":
        w = QtWidgets.QDoubleSpinBox()
        lo, hi = _range(p, -1e9, 1e9)
        w.setRange(lo, hi)
        w.setDecimals(3 if (hi - lo) <= 1000 else 2)
        w.setSingleStep(max((hi - lo) / 200.0, 0.001) if (hi - lo) <= 100 else 1.0)
        w.setValue(float(value))
        if p.unit:
            w.setSuffix(f" {p.unit}")
        w.valueChanged.connect(lambda _v: changed())
        get = w.value
    elif t == "bool":
        w = QtWidgets.QCheckBox()
        w.setChecked(bool(value))
        w.toggled.connect(lambda _v: changed())
        get = w.isChecked
    elif t == "choice":
        w = QtWidgets.QComboBox()
        for c in p.choices:
            w.addItem(c, c)
        w.setCurrentIndex(max(0, w.findData(value)))
        w.currentIndexChanged.connect(lambda _i: changed())
        get = w.currentData
    elif t == "point":
        w = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        xs, ys = QtWidgets.QDoubleSpinBox(), QtWidgets.QDoubleSpinBox()
        for s, v in ((xs, value[0]), (ys, value[1])):
            s.setRange(0.0, 1.0)
            s.setDecimals(3)
            s.setSingleStep(0.01)
            s.setValue(float(v))
            s.valueChanged.connect(lambda _v: changed())
            row.addWidget(s)
        get = lambda: [xs.value(), ys.value()]                                           # noqa: E731
    elif t == "list":
        w = QtWidgets.QLineEdit(", ".join(f"{x:g}" for x in value))
        w.editingFinished.connect(changed)

        def get_list() -> List[float]:
            try:
                return [float(x) for x in w.text().replace(";", ",").split(",") if x.strip()]
            except ValueError:
                return list(value)
        get = get_list
    elif t == "path":
        w = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        edit = QtWidgets.QLineEdit(str(value))
        edit.editingFinished.connect(changed)
        browse = QtWidgets.QToolButton()
        browse.setText("\u2026")
        browse.setToolTip("Choose the file")

        def pick() -> None:
            what = p.label or p.name.replace("_", " ").capitalize()
            name, _flt = QtWidgets.QFileDialog.getOpenFileName(w, what, edit.text(), f"{what} ({' '.join(p.choices) or '*'});;All files (*)")
            if name:
                edit.setText(name)
                changed()
        browse.clicked.connect(pick)
        row.addWidget(edit, 1)
        row.addWidget(browse)
        get = edit.text
    else:                                                                                  # text
        w = QtWidgets.QLineEdit(str(value))
        w.editingFinished.connect(changed)
        get = w.text
    if p.help:
        w.setToolTip(p.help)
    return w, get


class ParamForm(QtWidgets.QWidget):
    """The settings of a decoder as a form (the ones marked ``advanced`` in a fold-out group, the opaque ``json`` ones not shown); ``values()`` gives them back."""

    changed = QtCore.pyqtSignal()

    def __init__(self, params: Sequence[Param], values: Dict[str, Any]) -> None:
        super().__init__()
        self._getters: Dict[str, Callable[[], Any]] = {}
        self._keep = {p.name: values[p.name] for p in params if p.type == "json" and p.name in values}
        outer = QtWidgets.QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(4)
        basic = QtWidgets.QFormLayout()
        basic.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        basic.setContentsMargins(0, 0, 0, 0)
        outer.addLayout(basic)
        advanced = [p for p in params if p.advanced and p.type != "json"]
        for p in params:
            if p.type == "json" or p.advanced:
                continue
            self._add(basic, p, values.get(p.name, p.default))
        if advanced:
            box = QtWidgets.QGroupBox("More settings")
            box.setCheckable(True)
            box.setChecked(False)
            body = QtWidgets.QWidget()
            more = QtWidgets.QFormLayout(body)
            more.setContentsMargins(0, 0, 0, 0)
            more.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
            for p in advanced:
                self._add(more, p, values.get(p.name, p.default))
            QtWidgets.QVBoxLayout(box).addWidget(body)
            body.setVisible(False)
            box.toggled.connect(body.setVisible)
            outer.addWidget(box)

    def _add(self, form: QtWidgets.QFormLayout, p: Param, value: Any) -> None:
        w, get = make_editor(p, value, self.changed.emit)
        self._getters[p.name] = get
        form.addRow(p.label or p.name.replace("_", " ").capitalize(), w)
        label = form.labelForField(w)
        if label is not None and p.help:
            label.setToolTip(p.help)

    def values(self) -> Dict[str, Any]:
        out = {name: get() for name, get in self._getters.items()}
        out.update(self._keep)
        return out


class TeachBox(QtWidgets.QGroupBox):
    """The teaching of a decoder: a row for every action it offers (inputs for what is on the hardware now, and a button); ``taught`` carries the hint."""

    taught = QtCore.pyqtSignal(dict)

    def __init__(self, actions: Sequence[Dict[str, Any]]) -> None:
        super().__init__("Teach")
        lay = QtWidgets.QVBoxLayout(self)
        lay.setSpacing(4)
        hint = QtWidgets.QLabel("Put the hardware in the state named on the button, then press it.")
        hint.setWordWrap(True)
        hint.setProperty("dim", True)
        lay.addWidget(hint)
        for action in actions:
            row = QtWidgets.QHBoxLayout()
            getters: List[Tuple[str, Callable[[], Any]]] = []
            for p in action.get("inputs", ()):
                w, get = make_editor(p, p.default, lambda: None)
                w.setPlaceholderText(p.label) if isinstance(w, QtWidgets.QLineEdit) else None
                getters.append((p.name, get))
                row.addWidget(w, 1)
            btn = QtWidgets.QPushButton(action["label"])
            btn.clicked.connect(lambda _=False, a=action, g=getters: self.taught.emit({**a.get("hint", {}), **{n: f() for n, f in g}}))
            row.addWidget(btn)
            lay.addLayout(row)
