"""Tools > Capture on event: the capture rules (analysis/capture_rules.py) and what they did."""
from __future__ import annotations

import time
from typing import List, Optional

from PyQt6 import QtGui, QtWidgets
from PyQt6.QtCore import Qt

from ..analysis.capture_rules import ARM, KIND_NAMES, MAX_FRAMES, CaptureRule
from ..devices.specs import SCOPE_KINDS
from .channels import list_channels

ARM_TEXT = {"next": "the next frame the scope delivers", "single": "a single trigger of the scope itself", "force": "a forced trigger"}
STATE_COLOR = {"done": "#2ecc71", "error": "#ff6b6b", "skipped": "#ffd23f", "capturing": "#4da3ff"}


def _number(text: str, what: str) -> Optional[float]:
    text = text.strip()
    if not text:
        return None
    try:
        return float(text)
    except ValueError:
        raise ValueError(f"{what}: {text!r} is not a number") from None


class CaptureRuleDialog(QtWidgets.QDialog):
    """One rule: what it watches, what it captures and where the files go."""

    def __init__(self, parent, ctx, rule: CaptureRule) -> None:
        super().__init__(parent)
        self.ctx, self._rule = ctx, rule
        self.setWindowTitle("Capture rule")
        self.resize(520, 560)
        lay = QtWidgets.QVBoxLayout(self)
        form = QtWidgets.QFormLayout()
        lay.addLayout(form)
        self.name = QtWidgets.QLineEdit(rule.name)
        form.addRow("Name", self.name)
        self.when = QtWidgets.QComboBox()
        self.when.addItem("A channel leaves a window", "channel")
        self.when.addItem("An event happens", "event")
        self.when.addItem("A message the scope decodes", "decode")
        self.when.setCurrentIndex(max(0, self.when.findData(rule.when)))
        form.addRow("When", self.when)

        self.channel_box = QtWidgets.QGroupBox("Channel")
        cf = QtWidgets.QFormLayout(self.channel_box)
        self.channel = QtWidgets.QComboBox()
        self.channel.setEditable(True)
        labels = [i.label for i in list_channels(ctx) if i.session == "live"]
        self.channel.addItems(labels)
        self.channel.setCurrentText(self._label_of(rule.channel) if rule.channel else (labels[0] if labels else ""))
        cf.addRow("Channel", self.channel)
        self.above = QtWidgets.QLineEdit("" if rule.above is None else f"{rule.above:g}")
        self.above.setPlaceholderText("no upper limit")
        self.above.setToolTip("Fires when the value goes above this (the unit of the channel: amperes for a current).")
        self.below = QtWidgets.QLineEdit("" if rule.below is None else f"{rule.below:g}")
        self.below.setPlaceholderText("no lower limit")
        self.below.setToolTip("Fires when the value goes below this.")
        self.hold = QtWidgets.QLineEdit(f"{rule.hold_s:g}")
        self.hold.setToolTip("How many seconds the value has to stay out of the window before the rule fires (0: at the first reading).")
        cf.addRow("Above", self.above)
        cf.addRow("Below", self.below)
        cf.addRow("Stays out for (s)", self.hold)
        lay.addWidget(self.channel_box)

        self.event_box = QtWidgets.QGroupBox("Event")
        ef = QtWidgets.QFormLayout(self.event_box)
        self.event = QtWidgets.QLineEdit(rule.event)
        self.event.setPlaceholderText("any label")
        self.event.setToolTip("The label of the event contains this text (a UART line that matched a UART event rule has that rule's name).")
        self.regex = QtWidgets.QCheckBox("Regular expression")
        self.regex.setChecked(rule.regex)
        ef.addRow("Label contains", self.event)
        ef.addRow("", self.regex)
        kinds = QtWidgets.QHBoxLayout()
        self.kinds = {}
        for k in KIND_NAMES:
            box = QtWidgets.QCheckBox(k)
            box.setChecked(k in rule.kinds)
            self.kinds[k] = box
            kinds.addWidget(box)
        ef.addRow("Kinds", kinds)
        lay.addWidget(self.event_box)

        self.decode_box = QtWidgets.QGroupBox("Decoded message")
        df = QtWidgets.QFormLayout(self.decode_box)
        self.protocol = QtWidgets.QComboBox()
        self.protocol.addItem("UART (asynchronous serial)", "uart")
        self.protocol.addItem("I2C", "i2c")
        self.protocol.setCurrentIndex(max(0, self.protocol.findData(rule.protocol)))
        df.addRow("Protocol", self.protocol)
        names = ["CH1", "CH2"]
        self.d_channel = QtWidgets.QComboBox()
        self.d_channel.setEditable(True)
        self.d_channel.addItems(names)
        self.d_channel.setCurrentText(rule.channel if rule.when == "decode" and rule.channel else "CH1")
        self.d_channel_label = QtWidgets.QLabel("Channel")
        df.addRow(self.d_channel_label, self.d_channel)
        self.d_channel2 = QtWidgets.QComboBox()
        self.d_channel2.setEditable(True)
        self.d_channel2.addItems(names)
        self.d_channel2.setCurrentText(rule.channel2 or "CH2")
        self.d_channel2_label = QtWidgets.QLabel("SDA channel")
        df.addRow(self.d_channel2_label, self.d_channel2)
        self.baud = QtWidgets.QLineEdit("" if not rule.baud else f"{rule.baud:g}")
        self.baud.setPlaceholderText("e.g. 115200")
        self.baud.setToolTip("The scope needs at least 4 samples per bit: a timebase that is not too long for this rate.")
        self.bits = QtWidgets.QSpinBox()
        self.bits.setRange(5, 9)
        self.bits.setValue(int(rule.bits))
        self.parity = QtWidgets.QComboBox()
        for p in "NEOMS":
            self.parity.addItem(p, p)
        self.parity.setCurrentIndex(max(0, self.parity.findData(rule.parity)))
        self.stop = QtWidgets.QComboBox()
        for s in (1.0, 1.5, 2.0):
            self.stop.addItem(f"{s:g}", s)
        self.stop.setCurrentIndex(max(0, self.stop.findData(float(rule.stop))))
        self.idle_high = QtWidgets.QCheckBox("Idle level is high (TTL); off for RS-232")
        self.idle_high.setChecked(rule.idle_high)
        self.msb_first = QtWidgets.QCheckBox("Most significant bit first")
        self.msb_first.setChecked(rule.msb_first)
        self.uart_rows = [(QtWidgets.QLabel("Baud rate"), self.baud), (QtWidgets.QLabel("Data bits"), self.bits), (QtWidgets.QLabel("Parity"), self.parity),
                          (QtWidgets.QLabel("Stop bits"), self.stop), (None, self.idle_high), (None, self.msb_first)]
        for label, widget in self.uart_rows:
            df.addRow(label, widget) if label is not None else df.addRow(widget)
        self.d_event = QtWidgets.QLineEdit(rule.event if rule.when == "decode" else "")
        self.d_event.setPlaceholderText("any message")
        self.d_event.setToolTip("The message contains this text. A UART message is its characters; an I2C message reads like START ADDR 0x50 W ACK DATA 0x12 ACK STOP "
                                "(NACK when not acknowledged). The frame that held it is the first one captured.")
        self.d_regex = QtWidgets.QCheckBox("Regular expression")
        self.d_regex.setChecked(rule.regex if rule.when == "decode" else False)
        df.addRow("Message contains", self.d_event)
        df.addRow("", self.d_regex)
        lay.addWidget(self.decode_box)

        cap = QtWidgets.QGroupBox("Capture")
        pf = QtWidgets.QFormLayout(cap)
        self.scope = QtWidgets.QComboBox()
        self.scope.addItem("The first oscilloscope", "")
        for spec in ctx.manager.specs.values():
            if spec.kind in SCOPE_KINDS:
                self.scope.addItem(spec.name, spec.id)
        at = self.scope.findData(rule.scope)
        self.scope.setCurrentIndex(max(0, at))
        pf.addRow("Oscilloscope", self.scope)
        self.arm = QtWidgets.QComboBox()
        for a in ARM:
            self.arm.addItem(ARM_TEXT[a], a)
        self.arm.setCurrentIndex(ARM.index(rule.arm) if rule.arm in ARM else 0)
        self.arm.setToolTip("The capture starts when the application sees the event (within about 50 ms). For the signal before it, use "
                            "the scope's own trigger (a single trigger) or a recording.")
        pf.addRow("Take", self.arm)
        self.frames = QtWidgets.QSpinBox()
        self.frames.setRange(1, MAX_FRAMES)
        self.frames.setValue(max(1, min(MAX_FRAMES, int(rule.frames))))
        pf.addRow("Frames", self.frames)
        folder = QtWidgets.QHBoxLayout()
        self.folder = QtWidgets.QLineEdit(rule.folder)
        self.folder.setPlaceholderText("captures folder next to the recordings")
        browse = QtWidgets.QPushButton("Browse…")
        browse.clicked.connect(self._browse)
        folder.addWidget(self.folder, 1)
        folder.addWidget(browse)
        pf.addRow("Save CSV to", folder)
        self.marker = QtWidgets.QCheckBox("Put a marker on the timeline")
        self.marker.setChecked(rule.marker)
        pf.addRow("", self.marker)
        self.holdoff = QtWidgets.QDoubleSpinBox()
        self.holdoff.setRange(0.0, 86400.0)
        self.holdoff.setDecimals(2)
        self.holdoff.setSuffix(" s")
        self.holdoff.setValue(rule.holdoff_s)
        self.holdoff.setToolTip("After a capture the rule ignores what happens for this long.")
        pf.addRow("Hold off", self.holdoff)
        self.max_fires = QtWidgets.QSpinBox()
        self.max_fires.setRange(0, 1_000_000)
        self.max_fires.setSpecialValueText("no limit")
        self.max_fires.setValue(rule.max_fires)
        pf.addRow("Stop after", self.max_fires)
        lay.addWidget(cap)

        bb = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Ok | QtWidgets.QDialogButtonBox.StandardButton.Cancel)
        bb.accepted.connect(self._ok)
        bb.rejected.connect(self.reject)
        lay.addWidget(bb)
        self.when.currentIndexChanged.connect(self._sync)
        self.protocol.currentIndexChanged.connect(self._sync)
        self._sync()

    def _label_of(self, key: str) -> str:
        for i in list_channels(self.ctx):
            if key in (i.key, i.label):
                return i.label
        return key

    def _sync(self) -> None:
        mode = self.when.currentData()
        self.channel_box.setVisible(mode == "channel")
        self.event_box.setVisible(mode == "event")
        self.decode_box.setVisible(mode == "decode")
        uart = self.protocol.currentData() == "uart"
        for label, widget in self.uart_rows:
            widget.setVisible(uart)
            if label is not None:
                label.setVisible(uart)
        self.d_channel_label.setText("Data channel" if uart else "SCL channel")
        self.d_channel2.setVisible(not uart)
        self.d_channel2_label.setVisible(not uart)

    def _browse(self) -> None:
        path = QtWidgets.QFileDialog.getExistingDirectory(self, "Folder for the captured frames", self.folder.text())
        if path:
            self.folder.setText(path)

    def _ok(self) -> None:
        try:
            rule = self.result_rule()
        except ValueError as exc:
            QtWidgets.QMessageBox.warning(self, "Capture rule", str(exc))
            return
        problems = rule.problems()
        if problems:
            QtWidgets.QMessageBox.warning(self, "Capture rule", "The rule cannot work yet:\n\n- " + "\n- ".join(problems))
            return
        self.accept()

    def result_rule(self) -> CaptureRule:
        """The rule as the dialog shows it (``ValueError`` for a number that is not one); it keeps the id of the rule it started from."""
        mode = self.when.currentData()
        channel = self.channel.currentText().strip()
        for i in list_channels(self.ctx):
            if channel in (i.key, i.label):
                channel = i.key
                break
        if mode == "decode":
            return CaptureRule(
                name=self.name.text().strip(), when="decode", channel=self.d_channel.currentText().strip(), channel2=self.d_channel2.currentText().strip()
                if self.protocol.currentData() == "i2c" else "", protocol=self.protocol.currentData(), baud=_number(self.baud.text(), "Baud rate") or 0.0,
                bits=self.bits.value(), parity=self.parity.currentData(), stop=float(self.stop.currentData()), idle_high=self.idle_high.isChecked(),
                msb_first=self.msb_first.isChecked(), event=self.d_event.text().strip(), regex=self.d_regex.isChecked(), scope=self.scope.currentData() or "",
                arm=self.arm.currentData(), frames=self.frames.value(), folder=self.folder.text().strip(), marker=self.marker.isChecked(),
                holdoff_s=self.holdoff.value(), max_fires=self.max_fires.value(), enabled=self._rule.enabled, id=self._rule.id)
        return CaptureRule(
            name=self.name.text().strip(), when=self.when.currentData(), channel=channel,
            above=_number(self.above.text(), "Above"), below=_number(self.below.text(), "Below"), hold_s=_number(self.hold.text(), "Stays out for") or 0.0,
            event=self.event.text().strip(), regex=self.regex.isChecked(), kinds=[k for k, b in self.kinds.items() if b.isChecked()],
            scope=self.scope.currentData() or "", arm=self.arm.currentData(), frames=self.frames.value(), folder=self.folder.text().strip(),
            marker=self.marker.isChecked(), holdoff_s=self.holdoff.value(), max_fires=self.max_fires.value(), enabled=self._rule.enabled, id=self._rule.id)


class CaptureRulesDialog(QtWidgets.QDialog):
    """The rules (add / edit / remove / switch on and off / try one now) over the history of what they captured; changes apply at once."""

    def __init__(self, parent, ctx) -> None:
        super().__init__(parent)
        self.ctx = ctx
        self.setWindowTitle("Capture on event")
        self.resize(760, 560)
        lay = QtWidgets.QVBoxLayout(self)
        lay.addWidget(QtWidgets.QLabel("When a channel leaves its window or an event happens, capture frames of an oscilloscope, save them as CSV and "
                                       "put a marker on the timeline. Rules work while the application runs, without a script."))
        self.table = QtWidgets.QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels(["On", "Name", "When", "Oscilloscope", "Fired"])
        self.table.horizontalHeader().setStretchLastSection(True)
        self.table.setSelectionBehavior(QtWidgets.QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.verticalHeader().setVisible(False)
        self.table.itemChanged.connect(self._toggled)
        self.table.doubleClicked.connect(lambda *_: self._edit())
        lay.addWidget(self.table, 2)
        row = QtWidgets.QHBoxLayout()
        self.buttons = {}
        for text, fn in (("Add…", self._add), ("Edit…", self._edit), ("Remove", self._remove), ("Capture now", self._now), ("Reset counters", self._reset)):
            b = QtWidgets.QPushButton(text)
            b.clicked.connect(lambda _=False, f=fn: f())
            row.addWidget(b)
            self.buttons[text] = b
        row.addStretch(1)
        lay.addLayout(row)
        lay.addWidget(QtWidgets.QLabel("What they captured"))
        self.history = QtWidgets.QTableWidget(0, 5)
        self.history.setHorizontalHeaderLabels(["Time", "Rule", "Cause", "State", "Files"])
        self.history.horizontalHeader().setStretchLastSection(True)
        self.history.setEditTriggers(QtWidgets.QAbstractItemView.EditTrigger.NoEditTriggers)
        self.history.verticalHeader().setVisible(False)
        lay.addWidget(self.history, 2)
        close = QtWidgets.QDialogButtonBox(QtWidgets.QDialogButtonBox.StandardButton.Close)
        close.rejected.connect(self.reject)
        close.accepted.connect(self.accept)
        lay.addWidget(close)
        self.rules: List[CaptureRule] = []
        ctx.captures.changed.connect(self._fill)
        ctx.captures.firing.connect(self._fill_history)
        self._fill()
        self._fill_history()

    def done(self, code) -> None:
        for sig, slot in ((self.ctx.captures.changed, self._fill), (self.ctx.captures.firing, self._fill_history)):
            try:
                sig.disconnect(slot)
            except TypeError:
                pass
        super().done(code)

    # ---------------------------------------------------------------- the table of rules
    def _scope_name(self, rule: CaptureRule) -> str:
        spec = self.ctx.manager.specs.get(rule.scope) if rule.scope else None
        return spec.name if spec is not None else ("first one" if not rule.scope else f"{rule.scope} (gone)")

    def _fill(self, *_) -> None:
        keep = self.table.currentRow()
        self.rules = self.ctx.captures.rules
        labels = {i.key: i.label for i in list_channels(self.ctx)}
        self.table.blockSignals(True)
        self.table.setRowCount(len(self.rules))
        for i, r in enumerate(self.rules):
            chk = QtWidgets.QTableWidgetItem()
            chk.setFlags(Qt.ItemFlag.ItemIsUserCheckable | Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable)
            chk.setCheckState(Qt.CheckState.Checked if r.enabled else Qt.CheckState.Unchecked)
            self.table.setItem(i, 0, chk)
            problems = r.problems()
            name = QtWidgets.QTableWidgetItem(r.name)
            if problems:
                name.setToolTip("This rule cannot work: " + "; ".join(problems))
                name.setForeground(QtGui.QBrush(QtGui.QColor(STATE_COLOR["error"])))
            self.table.setItem(i, 1, name)
            self.table.setItem(i, 2, QtWidgets.QTableWidgetItem(r.describe(labels.get(r.channel, ""))))
            self.table.setItem(i, 3, QtWidgets.QTableWidgetItem(self._scope_name(r)))
            self.table.setItem(i, 4, QtWidgets.QTableWidgetItem(str(self.ctx.captures.fires(r.id))))
        self.table.blockSignals(False)
        if 0 <= keep < len(self.rules):
            self.table.selectRow(keep)

    def _selected(self) -> Optional[CaptureRule]:
        i = self.table.currentRow()
        return self.rules[i] if 0 <= i < len(self.rules) else None

    def _apply(self, rules: List[CaptureRule]) -> None:
        self.ctx.captures.set_rules(rules)
        self.ctx.save_settings()

    def _toggled(self, item) -> None:
        if item.column() == 0 and 0 <= item.row() < len(self.rules):
            rules = self.ctx.captures.rules
            rules[item.row()].enabled = item.checkState() == Qt.CheckState.Checked
            self._apply(rules)

    def _add(self) -> None:
        dlg = CaptureRuleDialog(self, self.ctx, CaptureRule("Capture", above=None))
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            self._apply(self.ctx.captures.rules + [dlg.result_rule()])

    def _edit(self) -> None:
        rule = self._selected()
        if rule is None:
            return
        dlg = CaptureRuleDialog(self, self.ctx, rule)
        if dlg.exec() == QtWidgets.QDialog.DialogCode.Accepted:
            new = dlg.result_rule()
            self._apply([new if r.id == rule.id else r for r in self.ctx.captures.rules])

    def _remove(self) -> None:
        rule = self._selected()
        if rule is not None:
            self._apply([r for r in self.ctx.captures.rules if r.id != rule.id])

    def _now(self) -> None:
        rule = self._selected()
        if rule is not None:
            self.ctx.captures.fire_now(rule.id)

    def _reset(self) -> None:
        self.ctx.captures.reset()

    # ---------------------------------------------------------------- the history
    def _fill_history(self, *_) -> None:
        entries = self.ctx.captures.history(100)
        self.history.setRowCount(len(entries))
        for i, h in enumerate(reversed(entries)):                          # (the newest on top)
            files = h["files"][0] + (f"  (+{len(h['files']) - 1} more)" if len(h["files"]) > 1 else "") if h["files"] else h["error"]
            cells = (time.strftime("%H:%M:%S", time.localtime(h["wall"])), h["name"], h["cause"], h["state"], files)
            for c, text in enumerate(cells):
                item = QtWidgets.QTableWidgetItem(text)
                if c == 3:
                    item.setForeground(QtGui.QBrush(QtGui.QColor(STATE_COLOR.get(h["state"], "#aaaaaa"))))
                if c == 4:
                    item.setToolTip("\n".join(h["files"]) or h["error"])
                self.history.setItem(i, c, item)
