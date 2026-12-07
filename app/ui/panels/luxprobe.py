"""The LuxProbe card: a camera picture with the regions of the hardware that are read, in two modes.

DEFINE - set the profile up: drag the four corners of the hardware plane in the camera view (the picture is straightened by a perspective warp),
switch to the straightened view and draw regions on it, give every region a decoder and its settings, teach it what a lamp, a needle or a font looks
like. Every change is applied at once to the running probe and saved with the source; Undo / Redo step through the changes.

RUN - the live picture with the outline of every region and the value it read painted over it at 60 % opacity, and the table of properties (value, unit,
confidence, age) the probe publishes to the rest of the application.

The vision is ``app/luxprobe`` (no Qt) and the device ``app/devices/luxprobe.py``; this card is only the interface. Scripts reach the same profile through
``ampersift.luxprobe(...)`` (``add_region``, ``set_corners``, ``teach``, ``snapshot``).
"""
from __future__ import annotations

import json
import time
from typing import Any, Dict, List, Optional

import numpy as np
from PyQt6 import QtCore, QtGui, QtWidgets

from ...core.errors import AcquisitionError
from ...devices.luxprobe import probe_config
from ...devices.specs import KIND_LUXPROBE
from ...luxprobe import ConfigError, FrameResult, ParamError, Pipeline, ProbeConfig, Roi, decoder_class, decoder_infos, slug
from ..luxprobe_overlay import render_picture, to_qimage
from ..chartkit import fill_device_menu
from ..theme import ERR, GREEN, TEXT_DIM
from ..widgets import SegmentedControl
from .base import Panel
from .luxprobe_canvas import LuxCanvas
from .luxprobe_forms import ParamForm, TeachBox

Qt = QtCore.Qt
PROPERTY_EVERY = 3                                     # the property table is refreshed on every n-th refresh
PREVIEW_EVERY_S = 0.2                                  # the preview of the selected region is made at most this often
UNDO_LIMIT = 60
DEFAULT_QUAD = [[0.15, 0.15], [0.85, 0.15], [0.85, 0.85], [0.15, 0.85]]
DEFAULT_RECT = [0.30, 0.35, 0.40, 0.22]
POLARITY_LABELS = (("auto", "Automatic"), ("bright", "Lit segments are brighter"), ("dark", "Dark ink on light"))
THRESHOLD_LABELS = (("auto", "Automatic (take the lighting away, then split)"), ("plane", "Plane fit (a straight gradient of light)"),
                    ("sauvola", "Local (strong uneven glare)"), ("otsu", "Global (Otsu)"), ("fixed", "Fixed grey level"))
ACCUMULATE_LABELS = (("auto", "Automatic"), ("none", "None (newest picture)"), ("max", "Brightest of the window"), ("min", "Darkest of the window"),
                     ("mean", "Average of the window"), ("decay", "Held peak that fades"))
SMOOTHING_LABELS = (("auto", "Automatic"), ("none", "None"), ("median", "Median"), ("mode", "Majority vote"), ("hysteresis", "Change only when repeated"))


def _combo(items, current: str) -> QtWidgets.QComboBox:
    c = QtWidgets.QComboBox()
    for key, label in items:
        c.addItem(label, key)
    c.setCurrentIndex(max(0, c.findData(current)))
    return c


class LuxProbePanel(Panel):
    panel_type = "luxprobe"
    default_title = "LuxProbe"
    has_header = False                                  # the card is the picture and its side column: the options are in the title bar's menu

    def __init__(self, ctx, panel_id: Optional[str] = None) -> None:
        super().__init__(ctx, panel_id)
        self.sid = ""
        self.pinned = False
        self._pending = ""
        self.mode = ""                                  # "define" | "run" (chosen from the profile at the first refresh when not saved)
        self.view = "camera"
        self.cfg = ProbeConfig()
        self._good = json.dumps(self.cfg.to_dict(), sort_keys=True)          # the profile as last committed (undo goes back to it)
        self._seen_probe = ""
        self._undo: List[str] = []
        self._redo: List[str] = []
        self.frame: Optional[np.ndarray] = None
        self.frame_seq = -1
        self.result: Optional[FrameResult] = None
        self.frozen = False
        self._geo = Pipeline()
        self._pv: Optional[Pipeline] = None
        self._pv_key = ""
        self._pv_t = 0.0
        self._ticks = 0
        self._last_decoder = "seven_segment"
        self._building = False
        self._param_timer = QtCore.QTimer(self)
        self._param_timer.setSingleShot(True)
        self._param_timer.setInterval(300)
        self._param_timer.timeout.connect(self._params_edited)
        self._form: Optional[ParamForm] = None
        self._detail: Dict[str, Any] = {}
        self._alive = [True]                              # (a list widget empties itself while the card is destroyed and tells its slot: the slots look here first)
        alive = self._alive
        self.destroyed.connect(lambda: alive.__setitem__(0, False))              # (no parameter: the signal's object is half destroyed and must not be wrapped)

        root = self._root
        # ---- the bar over the picture
        bar = QtWidgets.QHBoxLayout()
        bar.setContentsMargins(8, 6, 8, 4)
        bar.setSpacing(8)
        self.mode_seg = SegmentedControl([("define", "Define"), ("run", "Run")])
        self.mode_seg.changed.connect(self.set_mode)
        bar.addWidget(self.mode_seg)
        self.view_seg = SegmentedControl([("camera", "Camera"), ("plane", "Straightened")])
        self.view_seg.changed.connect(self.set_view)
        self.view_seg.setToolTip("Camera: the picture as the camera sees it (set the four corners here).\nStraightened: the hardware plane as seen straight on (draw the regions here).")
        bar.addWidget(self.view_seg)
        self.undo_btn = QtWidgets.QToolButton()
        self.undo_btn.setText("Undo")
        self.undo_btn.clicked.connect(self.undo)
        self.redo_btn = QtWidgets.QToolButton()
        self.redo_btn.setText("Redo")
        self.redo_btn.clicked.connect(self.redo)
        bar.addWidget(self.undo_btn)
        bar.addWidget(self.redo_btn)
        bar.addStretch(1)
        self.status = QtWidgets.QLabel("")
        self.status.setProperty("dim", True)
        bar.addWidget(self.status)
        root.addLayout(bar)

        # ---- the picture and the side column
        self.split = QtWidgets.QSplitter(Qt.Orientation.Horizontal)
        self.split.setChildrenCollapsible(False)
        self.canvas = LuxCanvas()
        self.canvas.cfg = self.cfg
        self.canvas.cornersEdited.connect(self._corners_edited)
        self.canvas.regionEdited.connect(lambda _id: self._commit())
        self.canvas.regionDrawn.connect(self._draw_region)
        self.canvas.regionSelected.connect(self._select)
        self.canvas.regionDeleteRequested.connect(self._delete_region)
        self.split.addWidget(self.canvas)
        self.stack = QtWidgets.QStackedWidget()
        self.stack.setMinimumWidth(250)
        self.stack.addWidget(self.scroll_body(self._build_define()))
        self.stack.addWidget(self.scroll_body(self._build_run()))
        self.split.addWidget(self.stack)
        self.split.setStretchFactor(0, 3)
        self.split.setStretchFactor(1, 1)
        self.split.setSizes([620, 420])
        root.addWidget(self.split, 1)

        for key, fn in (("Ctrl+Z", self.undo), ("Ctrl+Shift+Z", self.redo), ("Ctrl+Y", self.redo)):
            QtGui.QShortcut(QtGui.QKeySequence(key), self, activated=fn, context=Qt.ShortcutContext.WidgetWithChildrenShortcut)
        ctx.sources_changed.connect(self._pick_default)
        ctx.focus_source_changed.connect(self._focus_changed)
        self._pick_default()
        self._update_buttons()

    # ================================================================== the two pages of the side column
    def _build_define(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(8, 4, 8, 8)
        lay.setSpacing(8)
        plane = QtWidgets.QGroupBox("Hardware plane")
        pl = QtWidgets.QVBoxLayout(plane)
        row = QtWidgets.QHBoxLayout()
        self.corners_btn = QtWidgets.QPushButton("Set corners")
        self.corners_btn.setToolTip("Mark the four corners of the front of the hardware in the camera picture (drag the numbered handles: top-left, top-right, bottom-right,\n"
                                    "bottom-left). The picture is straightened by a perspective warp so that the regions can be drawn on it.")
        self.corners_btn.clicked.connect(self._set_corners)
        self.whole_btn = QtWidgets.QPushButton("Whole picture")
        self.whole_btn.setToolTip("No warp: the plane is the whole camera picture.")
        self.whole_btn.clicked.connect(self._whole_picture)
        row.addWidget(self.corners_btn)
        row.addWidget(self.whole_btn)
        pl.addLayout(row)
        size = QtWidgets.QHBoxLayout()
        self.plane_auto = QtWidgets.QCheckBox("Size from the corners")
        self.plane_auto.toggled.connect(self._plane_edited)
        self.plane_w = QtWidgets.QSpinBox()
        self.plane_h = QtWidgets.QSpinBox()
        for s in (self.plane_w, self.plane_h):
            s.setRange(8, 8192)
            s.editingFinished.connect(self._plane_edited)
        size.addWidget(self.plane_auto)
        size.addWidget(self.plane_w)
        size.addWidget(QtWidgets.QLabel("x"))
        size.addWidget(self.plane_h)
        pl.addLayout(size)
        tip = ("The straightened plane's size in pixels. A camera cannot tell the proportions of the front panel from a tilted picture: give its real "
               "proportions (a round dial must come out round).")
        self.plane_w.setToolTip(tip)
        self.plane_h.setToolTip(tip)
        self.plane_auto.setToolTip("Take the size from the corners in the picture (right for a camera looking straight at the hardware).")
        lay.addWidget(plane)

        regions = QtWidgets.QGroupBox("Regions")
        rl = QtWidgets.QVBoxLayout(regions)
        self.region_list = QtWidgets.QListWidget()
        self.region_list.setMaximumHeight(130)
        self.region_list.currentRowChanged.connect(self._list_selected)
        rl.addWidget(self.region_list)
        btns = QtWidgets.QHBoxLayout()
        for text, fn, tip_text in (("Add", self._add_region, "Add a region (or drag a rectangle on the straightened view)."),
                                   ("Duplicate", self._duplicate_region, "Copy the selected region."), ("Delete", self._delete_selected, "Delete the selected region (Delete key).")):
            b = QtWidgets.QPushButton(text)
            b.setToolTip(tip_text)
            b.clicked.connect(lambda _=False, f=fn: f())
            btns.addWidget(b)
        rl.addLayout(btns)
        lay.addWidget(regions)

        self.detail_box = QtWidgets.QGroupBox("Region")
        self.detail_lay = QtWidgets.QVBoxLayout(self.detail_box)
        lay.addWidget(self.detail_box)
        lay.addStretch(1)
        return page

    def _build_run(self) -> QtWidgets.QWidget:
        page = QtWidgets.QWidget()
        lay = QtWidgets.QVBoxLayout(page)
        lay.setContentsMargins(8, 4, 8, 8)
        self.props = QtWidgets.QTableWidget(0, 4)
        self.props.setHorizontalHeaderLabels(["Property", "Value", "Conf.", "Age"])
        self.props.verticalHeader().setVisible(False)
        self.props.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.props.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.props.horizontalHeader().setSectionResizeMode(0, QtWidgets.QHeaderView.ResizeMode.Stretch)
        self.props.horizontalHeader().setSectionResizeMode(1, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.props.horizontalHeader().setSectionResizeMode(2, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.props.horizontalHeader().setSectionResizeMode(3, QtWidgets.QHeaderView.ResizeMode.ResizeToContents)
        self.props.setToolTip("Every property the probe publishes. The numeric ones are channels of the device (charts, widgets, recordings, scripts);\n"
                              "a value shown in red was not readable in the newest picture (the last good value is kept).")
        lay.addWidget(self.props, 1)
        self.run_info = QtWidgets.QLabel("")
        self.run_info.setProperty("dim", True)
        self.run_info.setWordWrap(True)
        lay.addWidget(self.run_info)
        snap = QtWidgets.QPushButton("Save picture with values…")
        snap.setToolTip("Save the newest picture with the regions and the values drawn over it, as in this view.")
        snap.clicked.connect(self.save_snapshot)
        lay.addWidget(snap)
        return page

    # ================================================================== the device
    def _sources(self) -> List[str]:
        return [s.id for s in self.ctx.manager.specs.values() if s.kind == KIND_LUXPROBE]

    def spec(self):
        return self.ctx.manager.specs.get(self.sid)

    def _pick_default(self, *_a) -> None:
        ids = self._sources()
        if self._pending:                                                       # (a probe a saved layout or a script named: this card waits for it)
            if self._pending in ids:
                self.set_source(self._pending)
                self._pending = ""
            else:
                self.sid = ""
        elif self.sid not in ids:
            focus = self.ctx.focus_source
            self.set_source(focus if focus in ids else (ids[0] if ids else ""))
        self._retitle()

    def _focus_changed(self, source_id: str) -> None:
        if not self.pinned and source_id in self._sources() and source_id != self.sid:
            self.set_source(source_id)

    def set_source(self, sid: str, pin: bool = False) -> None:
        if pin:
            self.pinned = True
        if sid == self.sid and self.spec() is not None:
            return
        self.sid = sid
        self.frame, self.frame_seq, self.result = None, -1, None
        self._load_profile()
        self._retitle()

    def _retitle(self) -> None:
        spec = self.spec()
        self.auto_title("LuxProbe", spec.name if spec is not None else "")

    def _load_profile(self) -> None:
        """Take the profile from the source's settings (the first time, and when a script or another card changed it)."""
        spec = self.spec()
        try:
            self.cfg = probe_config(spec) if spec is not None else ProbeConfig()
        except ConfigError as exc:
            self.cfg = ProbeConfig()
            self.ctx.status_message.emit(f"The LuxProbe's profile cannot be used: {exc}")
        self.canvas.cfg = self.cfg
        self._good = json.dumps(self.cfg.to_dict(), sort_keys=True)
        self._seen_probe = json.dumps(spec.params.get("probe") if spec is not None else None, sort_keys=True)
        if self.canvas.selected and self.cfg.find(self.canvas.selected) is None:
            self.canvas.selected = ""
        self._geo_config()
        self._fill_plane()
        self._fill_regions()
        self._build_detail()

    def _geo_config(self) -> None:
        try:
            self._geo.set_config(self.cfg.copy())
        except ConfigError:
            pass

    # ================================================================== editing
    def _commit(self, undo: bool = True) -> None:
        """Validate the profile as edited, send it to the probe and remember the step for Undo."""
        try:
            self.cfg.validate()
        except (ConfigError, ParamError) as exc:
            self.ctx.status_message.emit(f"Not applied: {exc}")
            self._revert()
            return
        now = json.dumps(self.cfg.to_dict(), sort_keys=True)
        if now == self._good:
            return
        if undo:
            self._undo.append(self._good)
            del self._undo[:-UNDO_LIMIT]
            self._redo.clear()
        self._good = now
        self._push()
        self._update_buttons()

    def _push(self) -> None:
        if self.spec() is None:
            return                                                           # (no probe to send it to: the profile stays on the card)
        try:
            self.ctx.manager.luxprobe_command(self.sid, "set_config", self.cfg.to_dict())
        except AcquisitionError as exc:
            self.ctx.status_message.emit(str(exc))
            return
        spec = self.spec()
        self._seen_probe = json.dumps(spec.params.get("probe") if spec is not None else None, sort_keys=True)
        self.ctx.save_settings()
        self._geo_config()
        self._pv_key = ""
        self.canvas.update()

    def _revert(self) -> None:
        self.cfg = ProbeConfig.from_dict(json.loads(self._good))
        self.canvas.cfg = self.cfg
        self._geo_config()
        self._fill_plane()
        self._fill_regions()
        self._build_detail()

    def _restore(self, text: str) -> None:
        self.cfg = ProbeConfig.from_dict(json.loads(text))
        self.canvas.cfg = self.cfg
        self._good = text
        self._push()
        self._fill_plane()
        self._fill_regions()
        self._build_detail()
        self._update_buttons()

    def undo(self) -> None:
        if self._undo:
            self._redo.append(self._good)
            self._restore(self._undo.pop())

    def redo(self) -> None:
        if self._redo:
            self._undo.append(self._good)
            self._restore(self._redo.pop())

    def _update_buttons(self) -> None:
        self.undo_btn.setEnabled(bool(self._undo))
        self.redo_btn.setEnabled(bool(self._redo))
        define = self.mode == "define"
        for w in (self.undo_btn, self.redo_btn):
            w.setVisible(define)
        self.view_seg.setVisible(True)

    # ---- the plane
    def _set_corners(self) -> None:
        if self.cfg.quad is None:
            self.cfg.quad = [list(p) for p in DEFAULT_QUAD]
            self._commit()
        self.set_view("camera")
        self.ctx.status_message.emit("Drag the four numbered corners onto the corners of the front of the hardware, then switch to the straightened view.")

    def _whole_picture(self) -> None:
        self.cfg.quad = None
        self._commit()

    def _corners_edited(self) -> None:
        self._commit()
        self._fill_plane()

    def _fill_plane(self) -> None:
        self._building = True
        try:
            w, h = self.cfg.plane_size(*(self.canvas.frame_size if self.canvas.frame_size[0] else (1280, 720)))
            auto = self.cfg.plane is None
            self.plane_auto.setChecked(auto)
            self.plane_w.setValue(int(w))
            self.plane_h.setValue(int(h))
            self.plane_w.setEnabled(not auto)
            self.plane_h.setEnabled(not auto)
        except (ConfigError, ValueError):
            pass
        finally:
            self._building = False

    def _plane_edited(self, *_a) -> None:
        if self._building:
            return
        self.cfg.plane = None if self.plane_auto.isChecked() else [int(self.plane_w.value()), int(self.plane_h.value())]
        self.plane_w.setEnabled(self.cfg.plane is not None)
        self.plane_h.setEnabled(self.cfg.plane is not None)
        self._commit()

    # ---- the regions
    def _fill_regions(self) -> None:
        self.region_list.blockSignals(True)
        self.region_list.clear()
        for r in self.cfg.rois:
            item = QtWidgets.QListWidgetItem(f"{r.name}   -   {decoder_class(r.decoder).label}")
            item.setData(Qt.ItemDataRole.UserRole, r.id)
            item.setForeground(QtGui.QColor(r.color or "#ffffff"))
            self.region_list.addItem(item)
            if r.id == self.canvas.selected:
                self.region_list.setCurrentItem(item)
        self.region_list.blockSignals(False)

    def _selected(self) -> Optional[Roi]:
        return next((r for r in self.cfg.rois if r.id == self.canvas.selected), None)

    def _select(self, rid: str) -> None:
        self.canvas.selected = rid
        self._fill_regions()
        self._build_detail()
        self._pv_key = ""
        self.canvas.set_shapes([], (1, 1))
        self.canvas.update()

    def _list_selected(self, row: int) -> None:
        if not self._alive[0]:
            return
        item = self.region_list.item(row)
        self._select(item.data(Qt.ItemDataRole.UserRole) if item is not None else "")

    def _draw_region(self, rect: list) -> None:
        self._new_region(rect)

    def _add_region(self) -> None:
        self._new_region(list(DEFAULT_RECT))

    def _new_region(self, rect: list) -> None:
        try:
            roi = self.cfg.add_roi(self.cfg.unique_name("Region"), rect, self._last_decoder)
        except (ConfigError, ParamError) as exc:
            self.ctx.status_message.emit(str(exc))
            return
        self.canvas.selected = roi.id
        self._commit()
        self._fill_regions()
        self._build_detail()
        if self.view != "plane":
            self.set_view("plane")

    def _duplicate_region(self) -> None:
        roi = self._selected()
        if roi is None:
            return
        d = roi.to_dict()
        d.pop("id")
        d["name"] = self.cfg.unique_name(roi.name)
        x, y, w, h = d["rect"]
        d["rect"] = [min(x + 0.02, 1.0 - w), min(y + 0.02, 1.0 - h), w, h]
        new = Roi.from_dict(d)
        self.cfg.rois.append(new)
        self.canvas.selected = new.id
        self._commit()
        self._fill_regions()
        self._build_detail()

    def _delete_selected(self) -> None:
        self._delete_region(self.canvas.selected)

    def _delete_region(self, rid: str) -> None:
        roi = next((r for r in self.cfg.rois if r.id == rid), None)
        if roi is None:
            return
        self.cfg.rois.remove(roi)
        self.canvas.selected = ""
        self._commit()
        self._fill_regions()
        self._build_detail()
        self.canvas.update()

    # ---- the inspector of the selected region
    @staticmethod
    def _silence(w: QtCore.QObject) -> None:
        """Stop a widget and its children from emitting signals: a combo box or a list tells its slot that it emptied itself while it is being destroyed."""
        w.blockSignals(True)
        for c in w.findChildren(QtCore.QObject):
            c.blockSignals(True)

    @classmethod
    def _clear_layout(cls, layout: QtWidgets.QLayout) -> None:
        while layout.count():
            it = layout.takeAt(0)
            w, sub = it.widget(), it.layout()
            if w is not None:
                cls._silence(w)
                w.setParent(None)
                w.deleteLater()
            elif sub is not None:
                cls._clear_layout(sub)

    def _clear_detail(self) -> None:
        self._form = None
        self._clear_layout(self.detail_lay)

    def _build_detail(self) -> None:
        if not self._alive[0]:
            return
        self._clear_detail()
        roi = self._selected()
        self.detail_box.setTitle("Region" if roi is None else f"Region: {roi.name}")
        if roi is None:
            hint = QtWidgets.QLabel("Select a region, or drag a rectangle on the straightened view to make one.")
            hint.setWordWrap(True)
            hint.setProperty("dim", True)
            self.detail_lay.addWidget(hint)
            return
        cls = decoder_class(roi.decoder)
        form = QtWidgets.QFormLayout()
        form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        name = QtWidgets.QLineEdit(roi.name)
        name.editingFinished.connect(lambda: self._rename(name.text()))
        form.addRow("Name", name)
        decoder = QtWidgets.QComboBox()
        for info in decoder_infos():
            decoder.addItem(info["label"] + ("" if info["available"] else " (not installed)"), info["kind"])
        decoder.setCurrentIndex(max(0, decoder.findData(roi.decoder)))
        decoder.currentIndexChanged.connect(lambda _i: self._change_decoder(decoder.currentData()))
        decoder.setToolTip(cls.description)
        form.addRow("Decoder", decoder)
        unit = QtWidgets.QLineEdit(roi.unit)
        unit.editingFinished.connect(lambda: self._set_roi_field("unit", unit.text()))
        scale = QtWidgets.QDoubleSpinBox()
        scale.setRange(-1e9, 1e9)
        scale.setDecimals(6)
        scale.setValue(roi.scale)
        scale.editingFinished.connect(lambda: self._set_roi_field("scale", scale.value()))
        offset = QtWidgets.QDoubleSpinBox()
        offset.setRange(-1e9, 1e9)
        offset.setDecimals(6)
        offset.setValue(roi.offset)
        offset.editingFinished.connect(lambda: self._set_roi_field("offset", offset.value()))
        form.addRow("Unit", unit)
        form.addRow("Scale / offset", self._pair(scale, offset))
        scale.setToolTip("The primary number is shown as value x scale + offset (engineering units).")
        self.detail_lay.addLayout(form)
        self._form = ParamForm(cls.schema(), roi.params)
        self._form.changed.connect(self._param_timer.start)
        self.detail_lay.addWidget(self._form)
        self.detail_lay.addWidget(self._processing_box(roi))
        if cls.teaches and cls.teach_actions:
            teach = TeachBox(cls.teach_actions)
            teach.taught.connect(self._teach)
            self.detail_lay.addWidget(teach)
        self.detail_lay.addWidget(self._preview_box())
        self._update_preview(force=True)

    @staticmethod
    def _pair(a: QtWidgets.QWidget, b: QtWidgets.QWidget) -> QtWidgets.QWidget:
        w = QtWidgets.QWidget()
        row = QtWidgets.QHBoxLayout(w)
        row.setContentsMargins(0, 0, 0, 0)
        row.addWidget(a)
        row.addWidget(b)
        return w

    def _processing_box(self, roi: Roi) -> QtWidgets.QGroupBox:
        box = QtWidgets.QGroupBox("Picture processing")
        box.setCheckable(True)
        box.setChecked(False)
        inner = QtWidgets.QWidget()
        f = QtWidgets.QFormLayout(inner)
        f.setContentsMargins(0, 0, 0, 0)
        f.setLabelAlignment(Qt.AlignmentFlag.AlignRight)
        QtWidgets.QVBoxLayout(box).addWidget(inner)
        inner.setVisible(False)
        box.toggled.connect(inner.setVisible)

        def add(label: str, w: QtWidgets.QWidget, tip: str) -> None:
            w.setToolTip(tip)
            f.addRow(label, w)
        pol = _combo(POLARITY_LABELS, roi.polarity)
        pol.currentIndexChanged.connect(lambda _i: self._set_roi_field("polarity", pol.currentData()))
        add("Polarity", pol, "Whether the foreground is lit (brighter than its surroundings) or ink (darker). Automatic finds out and keeps it.")
        thr = _combo(THRESHOLD_LABELS, roi.threshold)
        thr.currentIndexChanged.connect(lambda _i: self._set_roi_field("threshold", thr.currentData()))
        add("Threshold", thr, "Automatic flattens a gradient of light and splits foreground from background; Local copes with strong uneven glare.")
        level = QtWidgets.QDoubleSpinBox()
        level.setRange(0, 255)
        level.setValue(roi.level)
        level.editingFinished.connect(lambda: self._set_roi_field("level", level.value()))
        add("Fixed level", level, "The grey level of the fixed threshold (0-255).")
        contrast = QtWidgets.QDoubleSpinBox()
        contrast.setRange(1, 200)
        contrast.setValue(roi.min_contrast)
        contrast.editingFinished.connect(lambda: self._set_roi_field("min_contrast", contrast.value()))
        add("Least contrast", contrast, "Grey levels the foreground must stand out by; with less the region is blank (no segment lit, no needle).")
        acc = _combo(ACCUMULATE_LABELS, roi.accumulate)
        acc.currentIndexChanged.connect(lambda _i: self._set_roi_field("accumulate", acc.currentData()))
        add("Accumulate", acc, "Hold the brightest (or darkest) of the last window of pictures: a scanned display shows only some digits in each picture, a camera sees "
                               "a reflection move. Automatic holds the brightest for lit displays and does not smear moving needles, hands, wheels or lamps.")
        window = QtWidgets.QDoubleSpinBox()
        window.setRange(0.0, 30.0)
        window.setDecimals(2)
        window.setSuffix(" s")
        window.setValue(roi.window_s)
        window.editingFinished.connect(lambda: self._set_roi_field("window_s", window.value()))
        add("Window", window, "How many seconds of pictures are accumulated (a flickering display makes it longer by itself in automatic mode).")
        smooth = _combo(SMOOTHING_LABELS, roi.smoothing)
        smooth.currentIndexChanged.connect(lambda _i: self._set_roi_field("smoothing", smooth.currentData()))
        add("Smoothing", smooth, "What is done with a reading that is wrong now and then: a median of the last values, a vote, or changing only when a new value repeats.")
        n = QtWidgets.QSpinBox()
        n.setRange(1, 99)
        n.setValue(roi.smooth_n)
        n.editingFinished.connect(lambda: self._set_roi_field("smooth_n", n.value()))
        add("Smoothing length", n, "How many readings the smoothing looks at.")
        ev = QtWidgets.QCheckBox("Add an event when the reading changes")
        ev.setChecked(roi.on_change)
        ev.toggled.connect(lambda on: self._set_roi_field("on_change", bool(on)))
        f.addRow("", ev)
        on = QtWidgets.QCheckBox("Region is read")
        on.setChecked(roi.enabled)
        on.toggled.connect(lambda v: self._set_roi_field("enabled", bool(v)))
        f.addRow("", on)
        return box

    def _preview_box(self) -> QtWidgets.QGroupBox:
        box = QtWidgets.QGroupBox("What the decoder sees")
        lay = QtWidgets.QVBoxLayout(box)
        self._detail = {"crop": QtWidgets.QLabel(), "mask": QtWidgets.QLabel(), "reading": QtWidgets.QLabel()}
        for k in ("crop", "mask"):
            self._detail[k].setAlignment(Qt.AlignmentFlag.AlignLeft)
            self._detail[k].setMinimumHeight(10)
            lay.addWidget(self._detail[k])
        self._detail["reading"].setWordWrap(True)
        lay.addWidget(self._detail["reading"])
        box.setToolTip("Top: the region cut out of the straightened picture. Bottom: what the decoder takes as foreground after the lighting is flattened and the threshold applied.\n"
                       "The green and red dots on the picture are where the segments are looked at.")
        return box

    def _rename(self, text: str) -> None:
        roi = self._selected()
        text = text.strip()
        if roi is None or not text or text == roi.name:
            return
        if any(r is not roi and r.key == slug(text) for r in self.cfg.rois):
            self.ctx.status_message.emit(f"There is already a region called {text!r}.")
            self._build_detail()
            return
        roi.name = text
        self._commit()
        self._fill_regions()
        self.detail_box.setTitle(f"Region: {roi.name}")

    def _set_roi_field(self, key: str, value: Any) -> None:
        roi = self._selected()
        if roi is None or getattr(roi, key) == value:
            return
        setattr(roi, key, value)
        self._commit()

    def _change_decoder(self, kind: str) -> None:
        roi = self._selected()
        if roi is None or kind == roi.decoder:
            return
        roi.decoder = kind
        roi.params = decoder_class(kind).resolve_params({})
        self._last_decoder = kind
        self._commit()
        self._fill_regions()
        self._build_detail()

    def _params_edited(self) -> None:
        roi = self._selected()
        if roi is None or self._form is None:
            return
        try:
            roi.params = decoder_class(roi.decoder).resolve_params(self._form.values())
        except ParamError as exc:
            self.ctx.status_message.emit(str(exc))
            return
        self._commit()

    def _teach(self, hint: dict) -> None:
        roi = self._selected()
        if roi is None:
            return
        try:
            updates = self.ctx.manager.luxprobe_command(self.sid, "teach", roi.id, hint)
        except AcquisitionError as exc:
            QtWidgets.QMessageBox.warning(self, "Teach", f"{exc}\n\n{getattr(exc, 'hint', '')}".strip())
            return
        self._load_profile()
        self._undo.clear()
        self._redo.clear()
        self._update_buttons()
        self.ctx.save_settings()
        what = ", ".join(f"{k}" for k in updates) or "nothing new"
        self.ctx.status_message.emit(f"{roi.name}: learnt {what}")

    # ---- the preview of the selected region (one picture, in this thread)
    def _update_preview(self, force: bool = False) -> None:
        roi = self._selected()
        if roi is None or self.frame is None or "crop" not in self._detail or self.mode != "define":
            return
        now = time.monotonic()
        key = f"{self.frame_seq}:{json.dumps(roi.to_dict(), sort_keys=True)}:{json.dumps(self.cfg.quad)}:{self.cfg.plane}"
        if not force and (key == self._pv_key or now - self._pv_t < PREVIEW_EVERY_S):
            return
        self._pv_key, self._pv_t = key, now
        try:
            cfg = ProbeConfig.from_dict({"quad": self.cfg.quad, "plane": self.cfg.plane, "rois": [roi.to_dict()], "patch_max_px": 300})
            self._pv = Pipeline(cfg)
            self._pv.warmup = False
            res = self._pv.process(self.frame, debug=True)
        except (ConfigError, ParamError, ValueError):
            return
        rr = next(iter(res.results.values()), None)
        if rr is None or rr.patch is None:
            return
        p = rr.patch
        crop = to_qimage(p.rgb).scaledToWidth(min(300, max(120, p.rgb.shape[1] * 2)), Qt.TransformationMode.SmoothTransformation)
        mask = to_qimage(np.repeat((p.active.astype(np.uint8) * 255)[:, :, None], 3, axis=2)).scaledToWidth(crop.width(), Qt.TransformationMode.FastTransformation)
        self._detail["crop"].setPixmap(QtGui.QPixmap.fromImage(crop))
        self._detail["mask"].setPixmap(QtGui.QPixmap.fromImage(mask))
        rd = rr.reading
        text = rd.text or "(nothing)"
        line = f"{text}  -  confidence {rd.confidence * 100:.0f}%  -  contrast {p.contrast:.0f}"
        if rd.message:
            line += f"\n{rd.message}"
        self._detail["reading"].setText(line)
        self._detail["reading"].setStyleSheet(f"color:{GREEN if rd.valid else ERR};")
        self.canvas.set_shapes(rr.shapes, rr.patch_size)

    # ================================================================== modes and views
    def set_mode(self, mode: str) -> None:
        if mode not in ("define", "run"):
            return
        self.mode = mode
        self.mode_seg.set_current(mode)
        self.canvas.mode = mode
        self.stack.setCurrentIndex(0 if mode == "define" else 1)
        if mode == "run":
            self.canvas.set_shapes([], (1, 1))
        self._update_buttons()
        self._paint_picture(force=True)
        self.canvas.update()

    def set_view(self, view: str) -> None:
        if view not in ("camera", "plane"):
            return
        self.view = view
        self.view_seg.set_current(view)
        self._geo_config()
        self._paint_picture(force=True)

    def _paint_picture(self, force: bool = False) -> None:
        """Give the canvas the picture of the current view."""
        if self.frame is None:
            self.canvas.message = ("Connect the LuxProbe to see the camera's picture." if self.sid else "No LuxProbe yet: add one with Add > LuxProbe (camera) in the Devices list.")
            self.canvas.set_picture(None, (0, 0), (0, 0), self.view)
            return
        fh, fw = self.frame.shape[:2]
        try:
            pw, ph = self.cfg.plane_size(fw, fh)
        except (ConfigError, ValueError):
            pw, ph = fw, fh
        if self.view == "plane":
            try:
                img = to_qimage(self._geo.plane_image(self.frame, 1000))
            except Exception:                                                  # (corners that make no plane: show the camera picture)
                img = to_qimage(self.frame)
                self.canvas.set_picture(img, (fw, fh), (pw, ph), "camera")
                return
            self.canvas.set_picture(img, (fw, fh), (pw, ph), "plane")
        else:
            self.canvas.set_picture(to_qimage(self.frame), (fw, fh), (pw, ph), "camera")

    # ================================================================== the refresh
    def refresh(self) -> None:
        spec = self.spec()
        if spec is None:
            self._pick_default()
            spec = self.spec()
        if spec is None:
            self.status.setText("")
            self._paint_picture()
            return
        mgr = self.ctx.manager
        probe_now = json.dumps(spec.params.get("probe"), sort_keys=True)
        if probe_now != self._seen_probe and self.canvas._drag is None:         # (a script or the settings dialog changed the profile)
            self._load_profile()
        if not self.mode:
            self.set_mode("run" if self.cfg.rois else "define")
        latest, result = mgr.luxprobe_view(self.sid)
        changed = False
        if latest is not None and not self.frozen and latest[0] != self.frame_seq:
            self.frame, self.frame_seq = latest[1], latest[0]
            changed = True
        if result is not None and not self.frozen:
            self.result = result
            self.canvas.result = result
        if changed or self.canvas.image is None:
            self._paint_picture()
            if changed and self.canvas.frame_size[0] and (self.plane_auto.isChecked() or self.cfg.plane is None):
                self._fill_plane()
        if self.mode == "define" and changed:
            self._update_preview()
        self._ticks += 1
        st = mgr.luxprobe_state(self.sid)
        if st.get("connected"):
            self.status.setText(f"{st.get('fps', 0):.0f} fps   -   {st.get('latency_ms', 0):.0f} ms   -   {len(self.cfg.rois)} regions"
                                + ("   -   frozen" if self.frozen else ""))
        else:
            self.status.setText("not connected" + (f"   -   {len(self.cfg.rois)} regions" if self.cfg.rois else ""))
        if self.mode == "run" and self._ticks % PROPERTY_EVERY == 0:
            self._fill_properties(st)
        if self.mode == "run":
            self.canvas.update()
        elif changed and self.result is not None:
            self.canvas.update()

    def _fill_properties(self, st: dict) -> None:
        props = st.get("properties") or {}
        names = list(props)
        if self.props.rowCount() != len(names):
            self.props.setRowCount(len(names))
        now = self.ctx.manager.clock.now() / 1e9
        for r, name in enumerate(names):
            p = props[name]
            age = now - p["t"] if p.get("t") else float("inf")
            cells = (name, (f"{p['text']} {p['unit']}".strip() if p["type"] == "number" else p["text"]) or "--", f"{p['confidence'] * 100:.0f}%" if p["valid"] else "--",
                     "--" if age == float("inf") else f"{age:.1f} s")
            for c, text in enumerate(cells):
                item = self.props.item(r, c)
                if item is None:
                    item = QtWidgets.QTableWidgetItem()
                    self.props.setItem(r, c, item)
                item.setText(text)
                item.setForeground(QtGui.QColor(TEXT_DIM if c == 3 else (ERR if not p["valid"] else "#e6edf7")))
                if c > 0:
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        self.run_info.setText(f"Source: {(st.get('source') or {}).get('camera', '-')}   -   picture {st.get('frame') and 'x'.join(str(v) for v in st['frame']) or '-'}"
                              f"   -   {st.get('analysed', 0)} analysed, {st.get('dropped', 0)} skipped")

    # ================================================================== the card's menu
    def fill_card_menu(self, menu: QtWidgets.QMenu) -> None:
        fill_device_menu(menu.addMenu("Device"), self._sources(), self.sid, lambda s: self.ctx.manager.specs[s].name,
                         lambda s: self.set_source(s, pin=True), "(no LuxProbe)")
        menu.addSeparator()
        freeze = menu.addAction("Freeze the picture")
        freeze.setCheckable(True)
        freeze.setChecked(self.frozen)
        freeze.toggled.connect(self._set_frozen)
        menu.addAction("Save profile…", self.save_profile)
        menu.addAction("Load profile…", self.load_profile)
        menu.addAction("Save picture with values…", self.save_snapshot)
        menu.addSeparator()
        menu.addAction("Undo", self.undo).setEnabled(bool(self._undo))
        menu.addAction("Redo", self.redo).setEnabled(bool(self._redo))

    def _set_frozen(self, on: bool) -> None:
        self.frozen = bool(on)

    def save_profile(self) -> None:
        path, _f = QtWidgets.QFileDialog.getSaveFileName(self, "Save LuxProbe profile", "profile.luxprobe.json", "LuxProbe profile (*.luxprobe.json *.json)")
        if path:
            self.cfg.save(path)
            self.ctx.status_message.emit(f"Saved {path}")

    def load_profile(self) -> None:
        path, _f = QtWidgets.QFileDialog.getOpenFileName(self, "Load LuxProbe profile", "", "LuxProbe profile (*.luxprobe.json *.json);;All files (*)")
        if not path:
            return
        try:
            new = ProbeConfig.load(path)
        except ConfigError as exc:
            QtWidgets.QMessageBox.warning(self, "Load profile", str(exc))
            return
        self.cfg = new
        self.canvas.cfg = new
        self.canvas.selected = ""
        self._commit()
        self._fill_plane()
        self._fill_regions()
        self._build_detail()

    def save_snapshot(self) -> None:
        if self.frame is None:
            self.ctx.status_message.emit("There is no picture to save yet.")
            return
        path, _f = QtWidgets.QFileDialog.getSaveFileName(self, "Save picture", "luxprobe.png", "PNG picture (*.png)")
        if path:
            render_picture(self.frame, self.result, self.cfg, True).save(path, "PNG")
            self.ctx.status_message.emit(f"Saved {path}")

    # ================================================================== state
    def to_config(self) -> Dict:
        cfg = super().to_config()
        cfg.update(source=self.sid or self._pending, pinned=self.pinned, mode=self.mode, view=self.view)
        return cfg

    def apply_config(self, cfg: Dict) -> None:
        super().apply_config(cfg)
        self.pinned = bool(cfg.get("pinned", self.pinned))
        if cfg.get("source"):
            self._pending = str(cfg["source"])
            self.pinned = True
        self._pick_default()
        if cfg.get("view") in ("camera", "plane"):
            self.view = cfg["view"]
            self.view_seg.set_current(self.view)
        if cfg.get("mode") in ("define", "run"):
            self.set_mode(cfg["mode"])

    def closeEvent(self, ev) -> None:
        self._alive[0] = False
        self._silence(self)
        super().closeEvent(ev)

    def cleanup(self) -> None:
        self._alive[0] = False
        self._silence(self)
        super().cleanup()
        for sig, slot in ((self.ctx.sources_changed, self._pick_default), (self.ctx.focus_source_changed, self._focus_changed)):
            try:
                sig.disconnect(slot)
            except (TypeError, RuntimeError):
                pass

