"""The script editor's widgets: a Python tokenizer and its syntax highlighter, a code editor (line numbers, auto-indent, indent / comment
shortcuts, bracket matching, zoom) and the console that shows a script's output.

Colours are the ``theme.SYN`` palette on the theme's input surface. The font is set through the widgets' own style sheets: the
application style sheet gives every widget a font of its own, which a programmatic ``setFont`` does not override.
"""
from __future__ import annotations

import builtins
import keyword
import re
from typing import List, Optional, Tuple

from PyQt6 import QtCore, QtGui, QtWidgets

from . import theme

Qt = QtCore.Qt
INDENT = "    "

KEYWORDS = frozenset(keyword.kwlist) - {"True", "False", "None"}
CONSTANTS = frozenset({"True", "False", "None", "Ellipsis", "NotImplemented"})
BUILTINS = frozenset(n for n in dir(builtins) if not n.startswith("_")) - KEYWORDS - CONSTANTS
SELF_NAMES = frozenset({"self", "cls"})
MODULE_NAME = "ampersift"
_NUMBER = re.compile(r"0[xX][0-9a-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|(?:\d[\d_]*\.?[\d_]*|\.\d[\d_]*)(?:[eE][+-]?\d+)?[jJ]?")
_IDENT = re.compile(r"[^\W\d]\w*")
_DECORATOR = re.compile(r"@[\w.]*")
_INTERP = re.compile(r"\{[^{}]*\}")
_PREFIXES = frozenset({"r", "u", "b", "f", "br", "rb", "fr", "rf"})
OPERATOR_CHARS = frozenset("+-*/%=<>!&|^~:")

Span = Tuple[int, int, str]                                  # start, length, kind


# ------------------------------------------------------------------------------------------------------ tokenizer
def _find_close(text: str, pos: int, quote3: str) -> int:
    """Index of the closing triple quote at or after ``pos`` (a backslash skips the next character), -1 when the line has none."""
    j, n = pos, len(text)
    while j < n:
        if text[j] == "\\":
            j += 2
            continue
        if text.startswith(quote3, j):
            return j
        j += 1
    return -1


def _string(text: str, start: int, qpos: int, prefix: str, spans: List[Span]) -> Tuple[int, int]:
    """Scan the string whose prefix starts at ``start`` and whose opening quote is at ``qpos``; returns (index after it, block state)."""
    q, n = text[qpos], len(text)
    state = 0
    if text.startswith(q * 3, qpos):
        close = _find_close(text, qpos + 3, q * 3)
        if close < 0:
            end, state = n, 1 if q == "'" else 2
        else:
            end = close + 3
    else:
        j = qpos + 1
        while j < n and text[j] != q:
            j += 2 if text[j] == "\\" else 1
        end = min(n, j + 1)
    spans.append((start, end - start, "string"))
    if "f" in prefix:
        for m in _INTERP.finditer(text, qpos, end):
            if m.start() == qpos or text[m.start() - 1] != "{":
                spans.append((m.start(), m.end() - m.start(), "interp"))
    return end, state


def tokenize_line(text: str, state: int = 0) -> Tuple[List[Span], int]:
    """Colour spans ``(start, length, kind)`` of one line of Python and the state to carry to the next line (0 normal, 1 inside a
    ``'''`` string, 2 inside a ``\"\"\"`` string). Kinds: keyword, builtin, constant, string, interp, number, comment, function, class,
    decorator, operator, self, module. Later spans lie over earlier ones."""
    spans: List[Span] = []
    n = len(text)
    i = 0
    if state:
        q3 = "'''" if state == 1 else '"""'
        close = _find_close(text, 0, q3)
        if close < 0:
            return ([(0, n, "string")] if n else []), state
        spans.append((0, close + 3, "string"))
        i, state = close + 3, 0
    first = len(text) - len(text.lstrip())
    expect = ""
    while i < n:
        c = text[i]
        if c == "#":
            spans.append((i, n - i, "comment"))
            break
        if c in "'\"":
            i, state = _string(text, i, i, "", spans)
            if state:
                break
            continue
        if c.isdigit() or (c == "." and i + 1 < n and text[i + 1].isdigit()):
            m = _NUMBER.match(text, i)
            spans.append((i, m.end() - i, "number"))
            i = m.end()
            continue
        if c == "@" and i == first:
            m = _DECORATOR.match(text, i)
            spans.append((i, m.end() - i, "decorator"))
            i = m.end()
            continue
        m = _IDENT.match(text, i) if (c.isalpha() or c == "_" or ord(c) > 127) else None
        if m is None:
            if c in OPERATOR_CHARS:
                spans.append((i, 1, "operator"))
            i += 1
            continue
        word, end = m.group(), m.end()
        if end < n and text[end] in "'\"" and word.lower() in _PREFIXES:
            i, state = _string(text, i, end, word.lower(), spans)
            if state:
                break
            continue
        attr = i > 0 and text[i - 1] == "."
        if expect and not attr:
            spans.append((i, end - i, expect))
            expect = ""
        elif word in KEYWORDS and not attr:
            spans.append((i, end - i, "keyword"))
            expect = {"def": "function", "class": "class"}.get(word, "")
        elif word in CONSTANTS and not attr:
            spans.append((i, end - i, "constant"))
        elif word in SELF_NAMES and not attr:
            spans.append((i, end - i, "self"))
        elif word == MODULE_NAME and not attr:
            spans.append((i, end - i, "module"))
        elif word in BUILTINS and not attr:
            spans.append((i, end - i, "builtin"))
        i = end
    return spans, state


def mono_family() -> str:
    """The first installed family of the theme's monospace list, else the system's fixed font."""
    have = set(QtGui.QFontDatabase.families())
    for fam in theme.MONO_FAMILIES:
        if fam in have:
            return fam
    return QtGui.QFontDatabase.systemFont(QtGui.QFontDatabase.SystemFont.FixedFont).family()


def kind_formats() -> dict:
    out = {}
    for kind, colour in theme.SYN.items():
        f = QtGui.QTextCharFormat()
        f.setForeground(QtGui.QColor(colour))
        if kind in ("comment", "self"):
            f.setFontItalic(True)
        if kind in ("function", "class", "module", "decorator"):
            f.setFontWeight(QtGui.QFont.Weight.DemiBold)
        out[kind] = f
    return out


class PythonHighlighter(QtGui.QSyntaxHighlighter):
    """Highlights a document as Python (``tokenize_line`` per block; triple-quoted strings carry over as the block state)."""

    def __init__(self, document: QtGui.QTextDocument) -> None:
        super().__init__(document)
        self._formats = kind_formats()

    def highlightBlock(self, text: str) -> None:
        spans, state = tokenize_line(text, max(0, self.previousBlockState()))
        for start, length, kind in spans:
            self.setFormat(start, length, self._formats[kind])
        self.setCurrentBlockState(state)


# --------------------------------------------------------------------------------------------------------- the editor
class _Gutter(QtWidgets.QWidget):
    def __init__(self, editor: "CodeEditor") -> None:
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self) -> QtCore.QSize:
        return QtCore.QSize(self._editor.gutter_width(), 0)

    def paintEvent(self, ev: QtGui.QPaintEvent) -> None:
        self._editor.paint_gutter(ev)


class CodeEditor(QtWidgets.QPlainTextEdit):
    """A Python editor: line numbers, current-line and bracket highlight, auto-indent (four spaces; Tab / Shift+Tab indent and dedent the
    selection), ``Ctrl+/`` comments, ``Ctrl+wheel`` / ``Ctrl+plus`` / ``Ctrl+minus`` zoom, a failed line marked."""

    cursor_moved = QtCore.pyqtSignal(int, int)               # line, column (both from 1)
    zoomed = QtCore.pyqtSignal(float)
    MIN_SIZE, MAX_SIZE = 6.0, 32.0

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("codeEditor")
        self.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.NoWrap)
        self.setUndoRedoEnabled(True)
        self._size = 10.0
        self._error_line = 0
        self._family = mono_family()
        self._gutter = _Gutter(self)
        self.highlighter = PythonHighlighter(self.document())
        self._apply_style()
        self.blockCountChanged.connect(self._update_margin)
        self.updateRequest.connect(self._scroll_gutter)
        self.cursorPositionChanged.connect(self._cursor_changed)
        self.textChanged.connect(lambda: self.set_error_line(None))
        self._update_margin()
        self._cursor_changed()

    # ---- look
    def _apply_style(self) -> None:
        self.setStyleSheet(
            f"QPlainTextEdit#codeEditor {{ background: {theme.INPUT}; color: {theme.MONO_TEXT}; border: none; padding: 0;"
            f" font-family: '{self._family}'; font-size: {self._size:g}pt; selection-background-color: {theme.SELECT}; }}")
        self.ensurePolished()
        self.setTabStopDistance(4 * self.fontMetrics().horizontalAdvance(" "))
        self._update_margin()
        self._gutter.update()

    @property
    def font_size(self) -> float:
        return self._size

    def set_font_size(self, size: float) -> None:
        size = min(self.MAX_SIZE, max(self.MIN_SIZE, float(size)))
        if size != self._size:
            self._size = size
            self._apply_style()
            self.zoomed.emit(size)

    def zoom(self, delta: float) -> None:
        self.set_font_size(self._size + delta)

    # ---- text
    def text(self) -> str:
        return self.toPlainText()

    def set_text(self, text: str, modified: bool = False) -> None:
        self.setPlainText(text)
        self.document().setModified(modified)
        self.moveCursor(QtGui.QTextCursor.MoveOperation.Start)

    def goto_line(self, line: int, column: int = 1) -> None:
        block = self.document().findBlockByNumber(max(0, int(line) - 1))
        if not block.isValid():
            return
        cur = self.textCursor()
        cur.setPosition(block.position() + min(max(0, column - 1), block.length() - 1))
        self.setTextCursor(cur)
        self.centerCursor()
        self.setFocus()

    def set_error_line(self, line: Optional[int]) -> None:
        line = int(line or 0)
        if line != self._error_line:
            self._error_line = line
            self._gutter.update()
            self._highlight()

    @property
    def error_line(self) -> int:
        return self._error_line

    # ---- gutter
    def gutter_width(self) -> int:
        digits = max(2, len(str(self.blockCount())))
        return 18 + self.fontMetrics().horizontalAdvance("9") * digits

    def _update_margin(self, *_a) -> None:
        self.setViewportMargins(self.gutter_width(), 0, 0, 0)

    def _scroll_gutter(self, rect: QtCore.QRect, dy: int) -> None:
        if dy:
            self._gutter.scroll(0, dy)
        else:
            self._gutter.update(0, rect.y(), self._gutter.width(), rect.height())
        if rect.contains(self.viewport().rect()):
            self._update_margin()

    def resizeEvent(self, ev: QtGui.QResizeEvent) -> None:
        super().resizeEvent(ev)
        cr = self.contentsRect()
        self._gutter.setGeometry(QtCore.QRect(cr.left(), cr.top(), self.gutter_width(), cr.height()))

    def paint_gutter(self, ev: QtGui.QPaintEvent) -> None:
        p = QtGui.QPainter(self._gutter)
        p.fillRect(ev.rect(), QtGui.QColor(theme.SYN_GUTTER))
        p.setFont(self.font())
        block = self.firstVisibleBlock()
        number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())
        current = self.textCursor().blockNumber()
        fh = self.fontMetrics().height()
        w = self._gutter.width()
        while block.isValid() and top <= ev.rect().bottom():
            if block.isVisible() and bottom >= ev.rect().top():
                failed = number + 1 == self._error_line
                p.setPen(QtGui.QColor(theme.ERR if failed else theme.TEXT if number == current else theme.TEXT_DIM))
                p.drawText(0, top, w - 8, fh, Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter, str(number + 1))
                if failed:
                    p.fillRect(0, top, 3, fh, QtGui.QColor(theme.ERR))
            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            number += 1
        p.end()

    # ---- highlights: current line, failed line, matching bracket
    def _cursor_changed(self) -> None:
        self._highlight()
        self._gutter.update()
        cur = self.textCursor()
        self.cursor_moved.emit(cur.blockNumber() + 1, cur.positionInBlock() + 1)

    def _highlight(self) -> None:
        sels = []

        def line_sel(block_no: int, colour: str) -> None:
            block = self.document().findBlockByNumber(block_no)
            if block.isValid():
                s = QtWidgets.QTextEdit.ExtraSelection()
                s.format.setBackground(QtGui.QColor(colour))
                s.format.setProperty(QtGui.QTextFormat.Property.FullWidthSelection, True)
                s.cursor = QtGui.QTextCursor(block)
                sels.append(s)
        line_sel(self.textCursor().blockNumber(), theme.SYN_LINE)
        if self._error_line:
            line_sel(self._error_line - 1, theme.SYN_ERROR_LINE)
        for pos in self._bracket_pair():
            s = QtWidgets.QTextEdit.ExtraSelection()
            s.format.setBackground(QtGui.QColor(theme.BORDER_HI))
            s.format.setForeground(QtGui.QColor(theme.TEXT))
            s.cursor = QtGui.QTextCursor(self.document())
            s.cursor.setPosition(pos)
            s.cursor.setPosition(pos + 1, QtGui.QTextCursor.MoveMode.KeepAnchor)
            sels.append(s)
        self.setExtraSelections(sels)

    def _bracket_pair(self) -> Tuple[int, ...]:
        """Positions of the bracket next to the cursor and of its partner (empty when there is none)."""
        pairs = {"(": ")", "[": "]", "{": "}"}
        closers = {v: k for k, v in pairs.items()}
        doc = self.document()
        pos = self.textCursor().position()
        for at in (pos, pos - 1):
            if at < 0 or at >= doc.characterCount() - 1:
                continue
            ch = doc.characterAt(at)
            if ch in pairs or ch in closers:
                forward = ch in pairs
                want, depth = (pairs[ch] if forward else closers[ch]), 0
                step, j, limit = (1, at, min(doc.characterCount() - 1, at + 20000)) if forward else (-1, at, max(-1, at - 20000))
                while j != limit:
                    c = doc.characterAt(j)
                    if c == ch:
                        depth += 1
                    elif c == want:
                        depth -= 1
                        if depth == 0:
                            return (at, j)
                    j += step
                return ()
        return ()

    # ---- keys
    def _selected_blocks(self) -> Tuple[int, int]:
        cur = self.textCursor()
        a, b = cur.selectionStart(), cur.selectionEnd()
        doc = self.document()
        first = doc.findBlock(a).blockNumber()
        last = doc.findBlock(b).blockNumber()
        if b > a and doc.findBlock(b).position() == b:
            last -= 1                                        # (a selection that ends at the start of a line leaves that line out)
        return first, max(first, last)

    def _indent_selection(self, direction: int) -> None:
        first, last = self._selected_blocks()
        doc = self.document()
        cur = self.textCursor()
        cur.beginEditBlock()
        for no in range(first, last + 1):
            block = doc.findBlockByNumber(no)
            c = QtGui.QTextCursor(block)
            if direction > 0:
                if block.text().strip():
                    c.insertText(INDENT)
            else:
                text = block.text()
                k = min(len(text) - len(text.lstrip(" ")), len(INDENT))
                if text.startswith("\t"):
                    k = 1
                if k:
                    c.movePosition(QtGui.QTextCursor.MoveOperation.Right, QtGui.QTextCursor.MoveMode.KeepAnchor, k)
                    c.removeSelectedText()
        cur.endEditBlock()

    def _toggle_comment(self) -> None:
        first, last = self._selected_blocks()
        doc = self.document()
        blocks = [doc.findBlockByNumber(no) for no in range(first, last + 1)]
        live = [b for b in blocks if b.text().strip()]
        if not live:
            return
        all_commented = all(b.text().lstrip().startswith("#") for b in live)
        col = min(len(b.text()) - len(b.text().lstrip()) for b in live)
        cur = self.textCursor()
        cur.beginEditBlock()
        for b in live:
            c = QtGui.QTextCursor(b)
            if all_commented:
                text = b.text()
                at = len(text) - len(text.lstrip())
                c.setPosition(b.position() + at)
                n = 2 if text[at:at + 2] == "# " else 1
                c.setPosition(b.position() + at + n, QtGui.QTextCursor.MoveMode.KeepAnchor)
                c.removeSelectedText()
            else:
                c.setPosition(b.position() + col)
                c.insertText("# ")
        cur.endEditBlock()

    def keyPressEvent(self, ev: QtGui.QKeyEvent) -> None:
        key, mods = ev.key(), ev.modifiers()
        ctrl = bool(mods & Qt.KeyboardModifier.ControlModifier)
        cur = self.textCursor()
        if key in (Qt.Key.Key_Return, Qt.Key.Key_Enter) and not ctrl:
            before = cur.block().text()[:cur.positionInBlock()]
            indent = before[:len(before) - len(before.lstrip())]
            if before.rstrip().endswith(":"):
                indent += INDENT
            cur.beginEditBlock()
            cur.removeSelectedText()
            cur.insertText("\n" + indent)
            cur.endEditBlock()
            self.setTextCursor(cur)
            self.ensureCursorVisible()
            return
        if key == Qt.Key.Key_Tab and not ctrl:
            if cur.hasSelection() and self._selected_blocks()[0] != self._selected_blocks()[1]:
                self._indent_selection(+1)
            else:
                col = cur.positionInBlock()
                cur.insertText(" " * (len(INDENT) - col % len(INDENT)))
            return
        if key == Qt.Key.Key_Backtab:
            self._indent_selection(-1)
            return
        if key == Qt.Key.Key_Backspace and not cur.hasSelection() and not mods:
            before = cur.block().text()[:cur.positionInBlock()]
            if before and not before.strip(" ") and len(before) >= 1:
                n = len(before) % len(INDENT) or len(INDENT)
                cur.movePosition(QtGui.QTextCursor.MoveOperation.Left, QtGui.QTextCursor.MoveMode.KeepAnchor, n)
                cur.removeSelectedText()
                return
        if ctrl and key == Qt.Key.Key_Slash:
            self._toggle_comment()
            return
        if ctrl and key in (Qt.Key.Key_Plus, Qt.Key.Key_Equal):
            self.zoom(+1)
            return
        if ctrl and key == Qt.Key.Key_Minus:
            self.zoom(-1)
            return
        if ctrl and key == Qt.Key.Key_0:
            self.set_font_size(10.0)
            return
        super().keyPressEvent(ev)

    def wheelEvent(self, ev: QtGui.QWheelEvent) -> None:
        if ev.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.zoom(1 if ev.angleDelta().y() > 0 else -1)
            ev.accept()
            return
        super().wheelEvent(ev)


# -------------------------------------------------------------------------------------------------------- the console
_LINE_REF = re.compile(r'File "(?P<file>[^"]*)", line (?P<line>\d+)')


class ConsoleView(QtWidgets.QPlainTextEdit):
    """Read-only output of a script: standard output, standard error (red) and the application's own notes (dim). A click on a traceback
    line (``File "...", line 12``) asks for that line (``line_clicked(line, file)``)."""

    line_clicked = QtCore.pyqtSignal(int, str)
    MAX_LINES = 20000

    def __init__(self, parent: Optional[QtWidgets.QWidget] = None) -> None:
        super().__init__(parent)
        self.setObjectName("consoleView")
        self.setReadOnly(True)
        self.setMaximumBlockCount(self.MAX_LINES)
        self.setLineWrapMode(QtWidgets.QPlainTextEdit.LineWrapMode.WidgetWidth)
        self._size = 9.0
        self._family = mono_family()
        self._formats = {}
        for stream, colour in (("stdout", theme.MONO_TEXT), ("stderr", theme.ERR), ("info", theme.TEXT_DIM)):
            f = QtGui.QTextCharFormat()
            f.setForeground(QtGui.QColor(colour))
            self._formats[stream] = f
        self._apply_style()

    def _apply_style(self) -> None:
        self.setStyleSheet(
            f"QPlainTextEdit#consoleView {{ background: {theme.SYN_GUTTER}; color: {theme.MONO_TEXT}; border: none; padding: 4px 6px;"
            f" font-family: '{self._family}'; font-size: {self._size:g}pt; selection-background-color: {theme.SELECT}; }}")

    def set_font_size(self, size: float) -> None:
        self._size = min(24.0, max(6.0, float(size)))
        self._apply_style()

    def append_text(self, stream: str, text: str) -> None:
        """Add ``text`` (``stream``: stdout / stderr / info) at the end; the view follows the end when it was at the end."""
        bar = self.verticalScrollBar()
        follow = bar.value() >= bar.maximum() - 2
        cur = QtGui.QTextCursor(self.document())
        cur.movePosition(QtGui.QTextCursor.MoveOperation.End)
        cur.insertText(text, self._formats.get(stream, self._formats["stdout"]))
        if follow:
            bar.setValue(bar.maximum())

    def text(self) -> str:
        return self.toPlainText()

    def mouseReleaseEvent(self, ev: QtGui.QMouseEvent) -> None:
        super().mouseReleaseEvent(ev)
        if ev.button() == Qt.MouseButton.LeftButton and not self.textCursor().hasSelection():
            m = _LINE_REF.search(self.cursorForPosition(ev.position().toPoint()).block().text())
            if m:
                self.line_clicked.emit(int(m.group("line")), m.group("file"))
