"""The Scripts tab: Tools > Scripts, the editor (syntax colours, indentation, comments, brackets, zoom), the console, Run / Stop, errors that
mark their line, save / open / unsaved changes, the layout that keeps the script, and scripts that drive the window. Simulated devices only."""
import ast
import json
import os
import re
import time

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtGui, QtWidgets  # noqa: E402
from PyQt6.QtTest import QTest  # noqa: E402

from ui_harness import get_app, make_ctx  # noqa: E402
import numpy as np  # noqa: E402
from app.devices.scope import ScopeFrame  # noqa: E402
from app.scripting import runtime  # noqa: E402
from app.scripting.examples import CATEGORIES, EXAMPLES, NEEDS_WINDOW, NEW_SCRIPT  # noqa: E402
from app.ui import theme, workspace  # noqa: E402
from app.ui.channels import resolve  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.panels.w_indicators import GaugePanel, LevelPanel, RadialPanel, ReadoutPanel  # noqa: E402
from app.ui.panels.script_plot import ScriptPlotPanel  # noqa: E402
from app.ui.panels.scripts import ScriptsPanel  # noqa: E402
from app.ui.script_editor import CodeEditor, ConsoleView, PythonHighlighter, tokenize_line  # noqa: E402

Qt = QtCore.Qt
Box = QtWidgets.QMessageBox.StandardButton


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def win(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    yield w
    runtime.stop_all(3.0)
    w.ctx.manager.disconnect_all()
    w.close()


def pump(app, cond, timeout=10.0):
    end = time.time() + timeout
    while time.time() < end:
        app.processEvents()
        if cond():
            return True
        time.sleep(0.01)
    return False


def tools_menu(win):
    return next(a.menu() for a in win.menubar.actions() if a.text().replace("&", "") == "Tools")


def example_text(name: str) -> str:
    """An example as the tests run it: a default ``PORT = "COM6"`` in the file is blanked, so that no real port is opened."""
    return re.sub(r'^PORT = "[^"]+"', 'PORT = ""', EXAMPLES[name], count=1, flags=re.M)


def scripts_panel(win) -> ScriptsPanel:
    tab = win.open_scripts_tab()
    QtWidgets.QApplication.processEvents()
    return next(p for p in tab.panels() if isinstance(p, ScriptsPanel))


def run_and_wait(app, panel, timeout=30.0):
    assert panel.run()
    assert pump(app, lambda: not panel.running, timeout)
    app.processEvents()


def answer(monkeypatch, button):
    asked = []

    def fake(parent, title, text, buttons=None, *a):
        asked.append((title, text))
        return button
    monkeypatch.setattr(QtWidgets.QMessageBox, "question", staticmethod(fake))
    return asked


# ================================================================================================== the menu and the tab
def test_tools_menu_scripts_opens_the_scripts_tab(app, win):
    menu = tools_menu(win)
    first = menu.actions()[0]
    assert first.text() == "Scripts" and "import ampersift" in first.toolTip()
    assert menu.actions()[1] is win.a_api and menu.actions()[2].isSeparator()               # (Remote control, the control API, follows)
    n = win.tabs.count()
    first.trigger()
    tab = win.tabs.current_tab()
    assert win.tabs.count() == n + 1 and tab.name == "Scripts" and tab.preset == "scripts"
    assert [p.panel_type for p in tab.panels()] == ["scripts"] and isinstance(tab.panels()[0], ScriptsPanel)
    first.trigger()                                                                   # the open tab is shown, not a second one
    assert win.tabs.count() == n + 1 and win.tabs.current_tab() is tab


def test_the_scripts_tab_is_in_the_other_menus_and_the_registry(app, win):
    assert "scripts" in workspace.PANEL_TYPES and workspace.PANEL_TYPES["scripts"][1] is ScriptsPanel
    assert "scripts" in workspace.PRESETS and "scripts" in workspace.TAB_PRESETS and workspace.TAB_NAMES["scripts"] == "Scripts"
    assert ("Scripting", [("scripts", "Scripts"), ("script_plot", "Script Plot")]) in workspace.panel_menu_groups()
    win._fill_tabs_menu()
    texts = [a.text() for a in win.menu_tabs.actions()]
    assert "Open tab" in texts
    open_tab = next(a.menu() for a in win.menu_tabs.actions() if a.text() == "Open tab")
    assert "Scripts" in [a.text() for a in open_tab.actions()]
    view = next(a.menu() for a in win.menubar.actions() if a.text().replace("&", "") == "View")
    add = next(a.menu() for a in view.actions() if a.text() == "Add panel to this tab")
    scripting = next(a.menu() for a in add.actions() if a.text() == "Scripting")
    tab = win.tabs.new_tab(preset="empty")
    next(a for a in scripting.actions() if a.text() == "Scripts").trigger()
    assert [p.panel_type for p in tab.panels()] == ["scripts"] and tab.panels()[0].sync_group == ""
    tab.apply_preset("scripts")
    assert [p.panel_type for p in tab.panels()] == ["scripts"]


# =============================================================================================== highlighting
def kinds(line, state=0):
    spans, st = tokenize_line(line, state)
    return {line[a:a + n]: k for a, n, k in spans}, st


def test_the_tokenizer_classifies_python(app):
    k, _ = kinds("import ampersift as ap")
    assert k == {"import": "keyword", "ampersift": "module", "as": "keyword"}
    k, _ = kinds("def run(self, n=3):")
    assert k["def"] == "keyword" and k["run"] == "function" and k["self"] == "self" and k["3"] == "number" and k["="] == "operator"
    assert kinds("class Probe(Base):")[0]["Probe"] == "class"
    k, _ = kinds("x = len(items) if True else None  # why")
    assert k["len"] == "builtin" and k["True"] == "constant" and k["None"] == "constant" and k["# why"] == "comment" and k["if"] == "keyword"
    assert kinds("@staticmethod")[0] == {"@staticmethod": "decorator"}
    k, _ = kinds("a = 0x1F + 1_000 + 2.5e-3 + .5")
    assert [w for w, kind in k.items() if kind == "number"] == ["0x1F", "1_000", "2.5e-3", ".5"]
    k, _ = kinds('s = "a # not a comment" + \'it\\\'s\' + rb"raw"')
    assert k['"a # not a comment"'] == "string" and "'it\\'s'" in k and k['rb"raw"'] == "string" and not any(v == "comment" for v in k.values())
    k, _ = kinds('msg = f"{name} is {n:>3} {{literal}}"')
    assert k['f"{name} is {n:>3} {{literal}}"'] == "string" and k["{name}"] == "interp" and k["{n:>3}"] == "interp" and "{literal}" not in k
    assert kinds("obj.print(1)")[0].get("print") is None and kinds("print(1)")[0]["print"] == "builtin"        # (an attribute is not a builtin)
    assert kinds("x = y  # " + "é")[0]["# é"] == "comment"


def test_triple_quoted_strings_carry_over_lines(app):
    k, st = kinds('doc = """first line')
    assert k['"""first line'] == "string" and st == 2
    k, st = kinds("still inside # not a comment", st)
    assert k == {"still inside # not a comment": "string"} and st == 2
    k, st = kinds('end""" + 1  # done', st)
    assert k['end"""'] == "string" and k["1"] == "number" and k["# done"] == "comment" and st == 0
    assert kinds("s = '''a", 0)[1] == 1 and kinds("a''' + b", 1)[1] == 0
    assert kinds('"""one line""" + x')[1] == 0


def test_the_highlighter_applies_the_theme_colours(app):
    ed = CodeEditor()
    ed.set_text('import ampersift\nx = 42  # hi\ns = "str"\ndef f(): return None\n"""open\nstill\n"""\n')
    ed.highlighter.rehighlight()
    doc = ed.document()

    def colours(line):
        block = doc.findBlockByNumber(line)
        return {block.text()[r.start:r.start + r.length]: r.format.foreground().color().name() for r in block.layout().formats()}
    c = colours(0)
    assert c["import"] == theme.SYN["keyword"] and c["ampersift"] == theme.SYN["module"]
    c = colours(1)
    assert c["42"] == theme.SYN["number"] and c["# hi"] == theme.SYN["comment"] and c["="] == theme.SYN["operator"]
    assert colours(2)['"str"'] == theme.SYN["string"]
    c = colours(3)
    assert c["f"] == theme.SYN["function"] and c["None"] == theme.SYN["constant"] and c["return"] == theme.SYN["keyword"]
    assert colours(5)["still"] == theme.SYN["string"] and doc.findBlockByNumber(5).userState() == 2
    assert isinstance(ed.highlighter, PythonHighlighter) and ed.highlighter.document() is doc
    ed.set_text("x = 1")                                                              # (a new text is highlighted again)
    assert colours(0)["1"] == theme.SYN["number"]


def test_the_editor_is_monospace_dark_and_has_line_numbers(app, win):
    panel = scripts_panel(win)
    ed = panel.editor
    fm = ed.fontMetrics()
    from app.ui.script_editor import mono_family
    assert mono_family() and ed.isVisible()
    if QtGui.QFontDatabase.isFixedPitch(mono_family()):                              # (a machine with no monospace font at all keeps its own)
        assert fm.horizontalAdvance("i") == fm.horizontalAdvance("W")
    assert theme.INPUT in ed.styleSheet() and theme.MONO_TEXT in ed.styleSheet()
    assert ed._gutter.isVisible() and ed._gutter.width() == ed.gutter_width() > 20 and ed.viewportMargins().left() == ed.gutter_width()
    ed.set_text("\n".join(str(i) for i in range(1200)))
    assert ed.gutter_width() > fm.horizontalAdvance("9") * 4
    pix = ed._gutter.grab().toImage()
    assert pix.pixelColor(2, pix.height() - 2).name() == theme.SYN_GUTTER.lower()
    assert isinstance(panel.console, ConsoleView) and theme.SYN_GUTTER in panel.console.styleSheet()


# ===================================================================================================== editing
def type_keys(ed, *keys):
    for k in keys:
        if isinstance(k, str):
            QTest.keyClicks(ed, k)
        else:
            QTest.keyClick(ed, *k) if isinstance(k, tuple) else QTest.keyClick(ed, k)


def test_return_keeps_the_indent_and_indents_after_a_colon(app):
    ed = CodeEditor()
    ed.show()
    type_keys(ed, "if x:", Qt.Key.Key_Return, "y = 1", Qt.Key.Key_Return, "z = 2")
    assert ed.text() == "if x:\n    y = 1\n    z = 2"
    ed.set_text("")
    type_keys(ed, "    a = 1", Qt.Key.Key_Return)
    assert ed.text() == "    a = 1\n    "


def test_tab_backtab_backspace_and_comment_toggle(app):
    ed = CodeEditor()
    ed.show()
    type_keys(ed, "a", Qt.Key.Key_Tab)
    assert ed.text() == "a   "                                                         # (to the next multiple of four)
    ed.set_text("one\ntwo\nthree\n")
    ed.selectAll()
    type_keys(ed, Qt.Key.Key_Tab)
    assert ed.text() == "    one\n    two\n    three\n"
    type_keys(ed, Qt.Key.Key_Backtab)
    assert ed.text() == "one\ntwo\nthree\n"
    ed.set_text("        x")
    ed.moveCursor(QtGui.QTextCursor.MoveOperation.StartOfLine)
    cur = ed.textCursor()
    cur.movePosition(QtGui.QTextCursor.MoveOperation.Right, QtGui.QTextCursor.MoveMode.MoveAnchor, 8)
    ed.setTextCursor(cur)
    type_keys(ed, Qt.Key.Key_Backspace)
    assert ed.text() == "    x"                                                         # (one indent level, not one space)
    ed.set_text("a = 1\n\n    b = 2\n")
    ed.selectAll()
    type_keys(ed, (Qt.Key.Key_Slash, Qt.KeyboardModifier.ControlModifier))
    assert ed.text() == "# a = 1\n\n#     b = 2\n"
    type_keys(ed, (Qt.Key.Key_Slash, Qt.KeyboardModifier.ControlModifier))
    assert ed.text() == "a = 1\n\n    b = 2\n"
    ed.set_text("def f():\n    pass\n")
    ed.moveCursor(QtGui.QTextCursor.MoveOperation.Start)
    type_keys(ed, (Qt.Key.Key_Slash, Qt.KeyboardModifier.ControlModifier))
    assert ed.text() == "# def f():\n    pass\n"


def test_the_matching_bracket_and_the_current_line_are_highlighted(app):
    ed = CodeEditor()
    ed.set_text("f(a, [b, (c)])\nnext")
    cur = ed.textCursor()
    cur.setPosition(1)                                                               # before the first (
    ed.setTextCursor(cur)
    sels = ed.extraSelections()
    spans = sorted((s.cursor.selectionStart(), s.cursor.selectionEnd()) for s in sels if s.cursor.hasSelection())
    assert spans == [(1, 2), (13, 14)]
    assert any(s.format.background().color().name() == theme.SYN_LINE.lower() for s in sels)
    cur.setPosition(14)                                                              # after the last )
    ed.setTextCursor(cur)
    assert sorted((s.cursor.selectionStart(), s.cursor.selectionEnd()) for s in ed.extraSelections() if s.cursor.hasSelection()) == [(1, 2), (13, 14)]
    cur.setPosition(3)
    ed.setTextCursor(cur)
    assert not [s for s in ed.extraSelections() if s.cursor.hasSelection()]


def test_zoom_goto_and_the_error_line(app):
    ed = CodeEditor()
    ed.show()
    sizes = []
    ed.zoomed.connect(sizes.append)
    ed.zoom(+2)
    assert ed.font_size == 12.0 and "12pt" in ed.styleSheet() and sizes == [12.0]
    type_keys(ed, (Qt.Key.Key_Minus, Qt.KeyboardModifier.ControlModifier), (Qt.Key.Key_Equal, Qt.KeyboardModifier.ControlModifier),
              (Qt.Key.Key_Equal, Qt.KeyboardModifier.ControlModifier))
    assert ed.font_size == 13.0
    type_keys(ed, (Qt.Key.Key_0, Qt.KeyboardModifier.ControlModifier))
    assert ed.font_size == 10.0
    ed.set_font_size(1000)
    assert ed.font_size == CodeEditor.MAX_SIZE
    ed.set_text("a\nb\nc\nd\n")
    moves = []
    ed.cursor_moved.connect(lambda ln, col: moves.append((ln, col)))
    ed.goto_line(3, 1)
    assert moves[-1] == (3, 1) and ed.textCursor().blockNumber() == 2
    ed.set_error_line(2)
    assert ed.error_line == 2 and any(s.format.background().color().name() == theme.SYN_ERROR_LINE.lower() for s in ed.extraSelections())
    ed.set_error_line(None)
    assert ed.error_line == 0
    ed.set_error_line(4)
    type_keys(ed, "x")                                                                # an edit clears the mark
    assert ed.error_line == 0


# ===================================================================================== running, stopping, errors
def test_run_prints_to_the_console_and_reports(app, win):
    panel = scripts_panel(win)
    panel.set_text('import ampersift as ap\nprint("hello", 1 + 2)\nap.log("logged")\nap.sleep(0.5)\n')
    assert panel.run_btn.isEnabled() and not panel.stop_btn.isEnabled()
    assert panel.run()
    assert not panel.run_btn.isEnabled() and panel.stop_btn.isEnabled() and not panel.run() and panel.status_lbl.text().startswith("Running")
    assert pump(app, lambda: not panel.running)
    app.processEvents()
    out = panel.console.text()
    assert "▶ Untitled" in out and "hello 3" in out and "logged" in out and "■ Finished in" in out
    assert panel.status_lbl.text().startswith("Finished in") and panel.run_btn.isEnabled() and not panel.stop_btn.isEnabled()
    run_and_wait(app, panel)
    assert out.count("hello") == panel.console.text().count("hello") == 1                  # (a run starts with a clean console)
    panel.clear_on_run = False
    run_and_wait(app, panel)
    assert panel.console.text().count("hello") == 2
    # stderr is red and the application's own notes dim
    panel.console.clear()
    panel.console.append_text("stderr", "bad\n")
    panel.console.append_text("info", "note\n")
    panel.console.append_text("stdout", "fine\n")
    doc = panel.console.document()
    col = {doc.findBlockByNumber(i).text(): doc.findBlockByNumber(i).begin().fragment().charFormat().foreground().color().name() for i in range(3)}
    assert col == {"bad": theme.ERR.lower(), "note": theme.TEXT_DIM.lower(), "fine": theme.MONO_TEXT.lower()}


def test_a_failing_script_marks_its_line_and_the_console_jumps_to_it(app, win):
    panel = scripts_panel(win)
    panel.set_text("import ampersift as ap\nx = 1\nprint(x)\ny = nothing_here + x\nprint('never')\n")
    run_and_wait(app, panel)
    out = panel.console.text()
    assert "Traceback" in out and 'File "<script>", line 4' in out and "NameError" in out and "never" not in out
    assert "■ Failed at line 4 after" in out and panel.status_lbl.text().startswith("Failed at line 4: NameError")
    assert panel.editor.error_line == 4
    # a click on the traceback line goes to that line of the script
    panel.editor.goto_line(1)
    doc = panel.console.document()
    block = next(doc.findBlockByNumber(i) for i in range(doc.blockCount()) if 'line 4' in doc.findBlockByNumber(i).text())
    cur = QtGui.QTextCursor(block)
    rect = panel.console.cursorRect(cur)
    QTest.mouseClick(panel.console.viewport(), Qt.MouseButton.LeftButton, Qt.KeyboardModifier.NoModifier, rect.center())
    assert panel.editor.textCursor().blockNumber() == 3
    panel.set_text("x = = 1\n")
    run_and_wait(app, panel)
    assert panel.editor.error_line == 1 and "SyntaxError" in panel.console.text()
    panel.set_text("print('fine')\n")
    run_and_wait(app, panel)
    assert panel.editor.error_line == 0


def test_stop_ends_a_running_script_and_a_stuck_one(app, win):
    panel = scripts_panel(win)
    panel.set_text("import ampersift as ap\nprint('start')\nwhile True:\n    ap.sleep(0.05)\n")
    assert panel.run()
    assert pump(app, lambda: "start" in panel.console.text())
    assert panel.status_lbl.text().startswith("Running")
    panel.stop()
    assert pump(app, lambda: not panel.running, 5)
    app.processEvents()
    assert "■ Stopping…" in panel.console.text() and "■ Stopped after" in panel.console.text() and panel.status_lbl.text().startswith("Stopped")
    assert panel.editor.error_line == 0 and panel.run_btn.isEnabled()
    panel.set_text("n = 0\nwhile True:\n    n += 1\n")                                  # (calls nothing: interrupted from outside)
    assert panel.run()
    time.sleep(0.2)
    panel._run.stop_grace_s = 0.2
    panel.stop()
    assert pump(app, lambda: not panel.running, 6)
    assert pump(app, lambda: "Stopped after" in panel.console.text(), 3)


def test_the_stuck_note_appears_when_a_call_does_not_return(app, win, monkeypatch):
    panel = scripts_panel(win)
    monkeypatch.setattr("app.ui.panels.scripts.STUCK_AFTER_MS", 100)
    panel.set_text("import time\ntime.sleep(1.5)\n")
    panel.run()
    time.sleep(0.1)
    panel._run.stop_grace_s = 5.0
    panel.stop()
    assert pump(app, lambda: "has not returned" in panel.console.text(), 3)
    assert pump(app, lambda: not panel.running, 5)


def test_every_example_is_in_the_menu_and_loads(app, win, monkeypatch):
    panel = scripts_panel(win)
    menu = QtWidgets.QMenu()
    panel._examples_menu(menu)
    assert [a.text() for a in menu.actions()] == list(CATEGORIES) and all(a.menu() is not None for a in menu.actions())
    answer(monkeypatch, Box.Discard)
    seen = []
    for cat_action in menu.actions():
        assert [a.text() for a in cat_action.menu().actions()] == CATEGORIES[cat_action.text()]
        for a in cat_action.menu().actions():
            a.trigger()
            seen.append(a.text())
            assert panel.text() == EXAMPLES[a.text()] and not panel.modified and panel.path == ""
    assert seen == list(EXAMPLES) and len(seen) >= 60
    assert not panel.load_example("nonsense")
    console_menu = QtWidgets.QMenu()
    panel._console_menu(console_menu)
    assert [a.text() for a in console_menu.actions() if a.text()][:2] == ["Clear console", "Clear the console when a script starts"]
    clear = console_menu.actions()[1]
    clear.setChecked(False)
    assert panel.clear_on_run is False


def test_an_example_runs_from_the_panel_and_the_workspace_example_drives_the_window(app, win, tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    panel = scripts_panel(win)
    n_tabs = win.tabs.count()
    panel.set_text(EXAMPLES["Workspace - open tabs, add a card, take a picture"])
    run_and_wait(app, panel, 60)
    out = panel.console.text()
    assert "■ Finished" in out and "tabs:" in out and "Scripts" in out and "Sweep" in out
    assert (tmp_path / "ampersift_script.png").stat().st_size > 1000
    assert win.tabs.count() == n_tabs + 1 and win.tabs.currentWidget().name == "Sweep"
    assert not any(p.title == "Gauge from a script" for p in win.tabs.current_tab().panels())          # (the example removed its card)


def test_scripts_use_every_workspace_call(app, win, tmp_path):
    panel = scripts_panel(win)
    pic = str(tmp_path / "win.png").replace("\\", "/")
    panel.set_text(
        "import ampersift as ap\n"
        "w = ap.workspace\n"
        "print(w.tabs()[-1], w.current_tab())\n"
        "name = w.new_tab('Mine', 'empty')\n"
        "card = w.add_panel('w_readout', title='Reading')\n"
        "print(name, [p.type for p in w.panels()], card.tab, card.title)\n"
        "w.select_tab(0)\n"
        "print(w.current_tab() == w.tabs()[0])\n"
        "w.select_tab('Mine')\n"
        f"w.screenshot('{pic}')\n"
        "w.remove_panel(card)\n"
        "print(len(w.panels()))\n"
        "w.close_tab('Mine')\n"
        "print('Mine' in w.tabs())\n"
        "w.save_layout('saved by script')\n"
        "print(w.layouts())\n"
        "w.open_tab('scripts')\n"
        "print(w.current_tab())\n")
    run_and_wait(app, panel, 60)
    out = panel.console.text()
    assert "■ Finished" in out, out
    assert "Mine ['w_readout'] Mine Reading" in out and "True\n" in out and "['saved by script']" in out and "False\n" in out
    assert os.path.getsize(tmp_path / "win.png") > 1000
    assert "Mine" not in [t.name for t in win.tabs.tabs()]
    assert "saved by script" in win.ctx.settings.data["workspaces"]
    for bad, msg in (("w.open_tab('nope')", "unknown layout"), ("w.add_panel('nope')", "unknown card type"), ("w.select_tab('zz')", "no tab named"),
                     ("w.select_tab(99)", "no tab number"), ("w.remove_panel('x')", "no card"), ("w.load_layout('zz')", "no saved workspace")):
        panel.set_text(f"import ampersift as ap\nw = ap.workspace\n{bad}\n")
        run_and_wait(app, panel)
        assert msg in panel.console.text(), (bad, panel.console.text())


# ================================================================================================ files and layout
def test_save_open_round_trip_and_the_title_follows(app, win, tmp_path):
    panel = scripts_panel(win)
    assert panel.title == "Scripts - Untitled" and not panel.modified
    panel.set_text("print('a')\nprint('é')\n")
    type_keys(panel.editor, "x")
    assert panel.modified and panel.title == "Scripts - Untitled *"
    path = str(tmp_path / "sub" / "demo")
    assert panel.save_as(path)
    assert panel.path == str(tmp_path / "sub" / "demo.py") and not panel.modified and panel.title == "Scripts - demo.py"
    with open(panel.path, encoding="utf-8", newline="") as fh:
        assert fh.read() == panel.text() and "\r" not in panel.text()
    panel.editor.moveCursor(QtGui.QTextCursor.MoveOperation.End)
    type_keys(panel.editor, "y")
    assert panel.modified and panel.title.endswith("demo.py *")
    assert panel.save() and not panel.modified
    other = tmp_path / "other.py"
    other.write_bytes(b"print('other')\r\nprint(2)\r\n")
    assert panel.open_file(str(other))
    assert panel.text() == "print('other')\nprint(2)\n" and panel.path == str(other) and panel.title == "Scripts - other.py" and not panel.modified
    run_and_wait(app, panel)
    assert "▶ other.py" in panel.console.text() and "other" in panel.console.text()
    assert not panel.open_file(str(tmp_path / "missing.py")) and "Cannot open" in panel.console.text()
    assert panel.save_file(str(other)) and other.read_text(encoding="utf-8") == "print('other')\nprint(2)\n"
    assert panel.scripts_dir() == tmp_path / "scripts"


def test_a_saved_script_reports_its_file_in_a_traceback_and_imports_its_neighbours(app, win, tmp_path):
    (tmp_path / "helper.py").write_text("def twice(x):\n    return x * 2\n", encoding="utf-8")
    panel = scripts_panel(win)
    panel.set_text("import helper\nprint(helper.twice(21))\nhelper.nothing()\n")
    assert panel.save_as(str(tmp_path / "main.py"))
    run_and_wait(app, panel)
    out = panel.console.text()
    assert "42" in out and f'File "{tmp_path / "main.py"}", line 3' in out and "AttributeError" in out
    assert panel.editor.error_line == 3


def test_dialogs_choose_the_files(app, win, tmp_path, monkeypatch):
    panel = scripts_panel(win)
    assert panel._start_dir() == str(tmp_path / "scripts") and (tmp_path / "scripts").is_dir()          # (where the dialogs start)
    target = str(tmp_path / "chosen.py")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (target, "")))
    panel.set_text("print(1)\n")
    panel.act_save.trigger()                                                          # (never saved: asks where)
    assert panel.path == target
    src = tmp_path / "from_dialog.py"
    src.write_text("print('dialog')\n", encoding="utf-8")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getOpenFileName", staticmethod(lambda *a, **k: (str(src), "")))
    assert panel.open_dialog() and panel.text() == "print('dialog')\n"
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: ("", "")))
    assert not panel.save_as() and panel.path == str(src)


def test_unsaved_changes_are_asked_about_before_anything_replaces_or_closes_them(app, win, tmp_path, monkeypatch):
    panel = scripts_panel(win)
    type_keys(panel.editor, "x")
    asked = answer(monkeypatch, Box.Cancel)
    assert not panel.new_script() and not panel.load_example(next(iter(EXAMPLES))) and not panel.can_close() and panel.modified
    assert len(asked) == 3 and "Untitled" in asked[0][1]
    answer(monkeypatch, Box.Discard)
    assert panel.new_script() and panel.text() == NEW_SCRIPT and not panel.modified and panel.can_close()
    type_keys(panel.editor, "z")
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a, **k: (str(tmp_path / "kept.py"), "")))
    answer(monkeypatch, Box.Save)
    assert panel.can_close() and (tmp_path / "kept.py").read_text(encoding="utf-8").endswith("z") and not panel.modified


def test_closing_a_card_or_a_tab_with_unsaved_work_asks_first(app, win, monkeypatch):
    panel = scripts_panel(win)
    tab = win.tabs.current_tab()
    n = win.tabs.count()
    type_keys(panel.editor, "x")
    answer(monkeypatch, Box.Cancel)
    win.tabs.close_tab(win.tabs.indexOf(tab))
    assert win.tabs.count() == n and tab.panels() == [panel]
    tab.docks[panel.panel_id].request_close()
    assert tab.panels() == [panel]
    win._apply_preset("dashboard")                                                    # (View > Layout preset would replace the card)
    assert tab.panels() == [panel]
    answer(monkeypatch, Box.Discard)
    tab.docks[panel.panel_id].request_close()
    assert tab.panels() == []
    panel2 = scripts_panel(win)
    type_keys(panel2.editor, "y")
    win.tabs.close_tab(win.tabs.indexOf(win.tabs.current_tab()))
    assert win.tabs.count() == n - 1                                                  # (discarded: the tab is gone)


def test_layout_calls_replace_the_tabs(app, win):
    from app.scripting import install_module
    from app.scripting.host import host_for
    ap = install_module()
    runtime.bind_host(host_for(win.ctx))
    try:
        ap.workspace.save_layout("one")
        names = ap.workspace.tabs()
        win.tabs.new_tab("Extra", "empty")
        assert ap.workspace.tabs() == names + ["Extra"]
        ap.workspace.load_layout("one")
        assert ap.workspace.tabs() == names and ap.workspace.layouts() == ["one"]
        ap.workspace.delete_layout("one")
        assert ap.workspace.layouts() == []
        ap.workspace.reset_layout()
        assert ap.workspace.tabs() == ["Main Analysis", "Battery Test", "Wakeup Analysis"]
    finally:
        runtime.bind_host(None)


def test_the_script_and_its_file_are_saved_with_the_layout(app, win, tmp_path):
    panel = scripts_panel(win)
    panel.set_text("print('kept')\n# é\n")
    assert panel.save_as(str(tmp_path / "kept.py"))
    panel.editor.moveCursor(QtGui.QTextCursor.MoveOperation.End)
    type_keys(panel.editor, "! unsaved")
    panel.editor.set_font_size(13)
    panel.clear_on_run = False
    panel.split.setSizes([500, 300])
    cfg = panel.to_config()
    assert cfg["path"] == str(tmp_path / "kept.py") and cfg["modified"] is True and cfg["font_size"] == 13.0 and cfg["clear_on_run"] is False
    assert cfg["text"].endswith("! unsaved") and cfg["split"][0] > cfg["split"][1] and cfg["title"].startswith("Scripts - kept.py")
    state = json.loads(json.dumps(win.tabs.state()))                                  # (settings.json holds it as JSON)
    tab_state = next(t for t in state["tabs"] if t["preset"] == "scripts")
    assert tab_state["panels"][0]["type"] == "scripts" and tab_state["panels"][0]["config"]["path"] == str(tmp_path / "kept.py")
    ctx2 = make_ctx(tmp_path / "second", n_ppk=0, n_uart=0, connect=False)
    ctx2.settings.data["workspace"] = state
    win2 = MainWindow(ctx2, restore_workspace=True)
    win2.show()
    try:
        win2.tabs.flush_pending()
        restored = next(p for t in win2.tabs.tabs() for p in t.panels() if isinstance(p, ScriptsPanel))
        assert restored.text() == panel.text() and restored.path == str(tmp_path / "kept.py") and restored.modified
        assert restored.editor.font_size == 13.0 and restored.clear_on_run is False and restored.title.startswith("Scripts - kept.py")
        assert restored.panel_id == panel.panel_id and restored.split.sizes()[0] > restored.split.sizes()[1]
        run_and_wait(app, restored)
        assert "kept" in restored.console.text()
    finally:
        runtime.stop_all(2.0)
        win2.close()
    other = make_ctx(tmp_path / "third", n_ppk=0, n_uart=0, connect=False)           # a panel config from the future or the past is tolerated
    p = ScriptsPanel(other)
    p.apply_config({"text": 5, "split": "bad", "font_size": 0})
    assert p.text() == "5" and p.editor.font_size >= CodeEditor.MIN_SIZE
    other.shutdown()


def test_closing_the_window_stops_running_scripts(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    w = MainWindow(ctx, restore_workspace=False)
    w.show()
    panel = scripts_panel(w)
    panel.set_text("import ampersift as ap\nprint('go')\nwhile True:\n    ap.sleep(0.05)\n")
    assert panel.run()
    assert pump(app, lambda: "go" in panel.console.text())
    run = panel._run
    w.close()
    assert not run.alive and run.state == runtime.STOPPED and ctx.script_host.closed


def test_a_script_changes_devices_the_sidebar_shows(app, win):
    panel = scripts_panel(win)
    panel.set_text("import ampersift as ap\nap.add_device('psu', name='From script', simulated=True, connect=True)\nprint(ap.devices())\n")
    run_and_wait(app, panel)
    assert "■ Finished" in panel.console.text()
    assert "From script" in [s.name for s in win.ctx.manager.specs.values()]
    assert pump(app, lambda: win.ctx.manager.snapshot()[next(iter(win.ctx.manager.specs))].state.value == "running")
    texts = [w.text() for w in win.sidebar.body.findChildren(QtWidgets.QLabel)]
    assert any("From script" in t for t in texts)


def test_every_card_type_can_be_added_removed_and_listed_from_a_script_call(app, win):
    from app.scripting import install_module
    from app.scripting.host import host_for
    ap = install_module()
    runtime.bind_host(host_for(win.ctx))
    try:
        types = ap.workspace.panel_types()
        assert set(types) == set(workspace.PANEL_TYPES) and types["scripts"] == "Scripts"
        tab = ap.workspace.new_tab("All cards", "empty")
        added = [ap.workspace.add_panel(t, tab=tab) for t in types]
        assert [p.type for p in added] == list(types) and {p.tab for p in added} == {tab}
        assert [p.id for p in ap.workspace.panels(tab)] == [p.id for p in added]
        app.processEvents()
        for p in added:
            ap.workspace.remove_panel(p)
        assert ap.workspace.panels(tab) == []
        voltage = ap.workspace.add_panel("voltage", tab=tab)                      # (the old name of the Sweep card still works)
        assert voltage.type == "sweep"
        ap.workspace.close_tab(tab)
    finally:
        runtime.bind_host(None)


def test_a_screenshot_makes_its_folder_and_resolves_a_relative_path_from_the_script(app, win, tmp_path):
    panel = scripts_panel(win)
    panel.set_text("import ampersift as ap\n"
                   "p = ap.workspace.screenshot('pics/deep/win.png')\n"
                   "print(p)\n"
                   "ap.workspace.screenshot(str(p.parent / 'tab.png'), tab=0)\n"
                   "ap.workspace.screenshot('pics/win.xyz')\n")
    assert panel.save_as(str(tmp_path / "proj" / "shots.py"))
    run_and_wait(app, panel, 60)
    out = panel.console.text()
    shot = tmp_path / "proj" / "pics" / "deep" / "win.png"
    assert shot.stat().st_size > 1000 and (shot.parent / "tab.png").stat().st_size > 1000
    assert str(shot) in out and f"wrote {shot}" in out                                 # (printed by the script, and noted by the application)
    assert "cannot write" in out and "win.xyz" in out and "name it .png" in out and panel.editor.error_line == 5
    assert "FileNotFoundError" not in out


@pytest.mark.parametrize("name", sorted(NEEDS_WINDOW - {"Workspace - open tabs, add a card, take a picture"}))
def test_the_examples_that_use_the_window_run_in_the_scripts_tab(app, win, name, tmp_path, monkeypatch):
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    panel = scripts_panel(win)
    panel.set_text(example_text(name))
    run_and_wait(app, panel, 90)
    out = panel.console.text()
    assert "■ Finished" in out and "Traceback" not in out, out
    assert panel.editor.error_line == 0
    if "picture of every tab" in name:
        assert len(list((tmp_path / "scripts" / "tabs").glob("*.png"))) >= 3
    if "a dashboard for one device" in name:
        assert "PSU dashboard" in [t.name for t in win.tabs.tabs()]
    if name.startswith("Plot - "):
        cards = [p for t in win.tabs.tabs() for p in t.panels() if isinstance(p, ScriptPlotPanel)]
        assert len(cards) == 1 and cards[0].trace_names() and max(len(i.xData) for i in cards[0]._traces.values()) > 10
        assert cards[0].plot.isVisibleTo(cards[0]) and cards[0].legend.isVisibleTo(cards[0])
    if name.startswith("Oscilloscope - the live display"):
        assert "Oscilloscope" in [t.name for t in win.tabs.tabs()] and (tmp_path / "scripts" / "scope" / "live_display.png").stat().st_size > 1000
    if name.startswith(("Gauge - ", "Widgets - a dashboard", "Plot - ", "Workspace - a dashboard", "Real scope - ", "Eye diagram - ")):
        census = lambda: ([t.name for t in win.tabs.tabs()], [p.panel_id for t in win.tabs.tabs() for p in t.panels()])  # noqa: E731
        before = census()
        run_and_wait(app, panel, 90)                                                 # run it again: the same tab and cards, none added
        assert "Traceback" not in panel.console.text() and panel.editor.error_line == 0 and census() == before
    if name.startswith("Eye diagram - "):
        tab = next(t for t in win.tabs.tabs() if t.name == "Eye diagram")
        card = next(p for p in tab.panels() if p.panel_type == "eye")
        assert [p.panel_type for p in tab.panels()] == ["eye"] and card.acc.frames >= 3 and "frames:" in out
        assert card.metrics()["bit_rate"] == pytest.approx(2000.0, rel=0.03) and card.metrics()["clock"] == 0.0 and card.opts["ui_span"] == 2 and card.opts["persistence"] == 200
    if name.startswith("Real scope - "):
        tab = next(t for t in win.tabs.tabs() if t.name == "Real scope")
        assert sorted(p.panel_type for p in tab.panels()) == ["script_plot", "w_gauge", "w_readout"]
        plot = next(p for p in tab.panels() if isinstance(p, ScriptPlotPanel))
        assert plot.trace_names() == ["CH1", "CH2"] and "40 frames shown in the 'Real scope' tab" in out
    if name.startswith(("Gauge - ", "Widgets - a dashboard", "Real scope - ")):
        sigs = win.ctx.script_signals
        assert sigs.names() and all(sigs.last(n) is not None for n in sigs.names())
        cards = [p for t in win.tabs.tabs() for p in t.panels() if p.panel_type.startswith("w_") and p.keys]
        assert cards and all(resolve(win.ctx, k) is not None for p in cards for k in p.keys)
        for p in cards:
            p.update_now()
            assert p.content.isVisibleTo(p) and not p.empty_lbl.isVisibleTo(p), p.panel_type
    if name == "Gauge - a battery level in percent on a radial meter":
        radial = next(p for t in win.tabs.tabs() for p in t.panels() if isinstance(p, RadialPanel))
        tile = radial.tiles.items[0]
        assert tile.percent and tile.unit == "%" and 0.0 < tile.frac < 1.0 and 0.0 <= win.ctx.script_signals.last("Battery")[1] < 100.0


SCOPE_EXAMPLES = sorted(n for n in NEEDS_WINDOW if 'SCOPE = ""' in EXAMPLES[n])


def test_the_window_examples_that_use_a_scope_let_you_choose_it():
    assert len(SCOPE_EXAMPLES) == 8 and all("ap.scope(SCOPE) if SCOPE else" in EXAMPLES[n] for n in SCOPE_EXAMPLES)


@pytest.mark.parametrize("name", SCOPE_EXAMPLES)
def test_a_scope_example_runs_on_a_one_channel_scope_chosen_by_name(app, win, name, tmp_path, monkeypatch):
    """The user's own instrument stands in as a simulated USBscope50 (one channel, no CH2): never the real unit."""
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))
    ap = _with_window_host(win)
    try:
        ap.add_device("scope", name="USBscope50", model="usbscope50", simulated=True)
    finally:
        runtime.bind_host(None)
    panel = scripts_panel(win)
    panel.set_text(EXAMPLES[name].replace('SCOPE = ""', 'SCOPE = "USBscope50"', 1))
    run_and_wait(app, panel, 90)
    out = panel.console.text()
    assert "■ Finished" in out and "Traceback" not in out, out
    assert [s.name for s in win.ctx.manager.specs.values()] == ["USBscope50"]                 # (no simulated scope was made on the side)


WANTED = {"Plot": (0, 0, 1, 0.6), "A": (0, 0.6, 0.25, 0.4), "B": (0.25, 0.6, 0.25, 0.4), "C": (0.5, 0.6, 0.5, 0.4)}


def _close(a, b, tol=0.05):
    return all(abs(x - y) <= tol for x, y in zip(a, b))


def _settled(app, ap, tab, wanted):
    """Wait until the cards of ``tab`` sit where ``wanted`` says (the sizes are applied after the layout has run)."""
    got = {}

    def ok():
        got.clear()
        got.update(ap.workspace.layout(tab))
        return set(got) == set(wanted) and all(_close(got[k], wanted[k]) for k in wanted)
    return pump(app, ok, 8), got


def _demo_tab(ap, name="Layout demo"):
    tab = ap.workspace.tab(name)
    ap.workspace.plot("Plot", tab=tab, x_label="x", y_label="y")
    ap.workspace.panel("w_readout", tab=tab, title="A", keys=["Script · a"], window_s=30)
    ap.workspace.panel("w_gauge", tab=tab, title="B")
    ap.workspace.panel("w_live", tab=tab, title="C")
    return tab


def test_arrange_places_the_cards_by_rectangles_and_layout_reads_them_back(app, win):
    ap = _with_window_host(win)
    try:
        tab = _demo_tab(ap)
        ap.workspace.arrange(tab, WANTED)
        ok, got = _settled(app, ap, tab, WANTED)
        assert ok, got
        assert all(len(r) == 4 for r in got.values())
        with pytest.raises(ap.ScriptError, match="has no card 'Nope'"):
            ap.workspace.arrange(tab, {"Nope": (0, 0, 1, 1)})
        with pytest.raises(ap.ScriptError, match="empty or outside"):
            ap.workspace.arrange(tab, {"A": (0, 0, 0, 1)})
        ap.workspace.arrange(tab, {"Plot": (0, 0, 1, 0.5)})                              # the cards that are not named go in a row below
        assert set(ap.workspace.layout(tab)) == set(WANTED)
    finally:
        runtime.bind_host(None)


def test_a_column_inside_a_row_keeps_the_height_of_the_card_above(app, win):
    """A wide plot over [a card | two cards stacked]: setting the sizes of the stacked pair must not move the plot's height (it came back 12 % short)."""
    ap = _with_window_host(win)
    nested = {"Plot": (0, 0, 1, 0.407), "A": (0, 0.414, 0.546, 0.586), "B": (0.55, 0.414, 0.45, 0.28), "C": (0.55, 0.702, 0.45, 0.298)}
    try:
        win.resize(1500, 900)
        tab = _demo_tab(ap, "Nested demo")
        ap.workspace.arrange(tab, nested)
        ok, got = _settled(app, ap, tab, nested)
        assert ok, got
        ap.workspace.arrange(tab, nested)                                                # again, from the arrangement it made
        ok, got = _settled(app, ap, tab, nested)
        assert ok, got
        pump(app, lambda: False, 0.5)
        assert _close(ap.workspace.layout(tab)["Plot"], nested["Plot"], 0.02), ap.workspace.layout(tab)
    finally:
        runtime.bind_host(None)


HAND = {"Echo data dump, preset 2": (0, 0, 1, 0.3), "Nearest object per round": (0, 0.3, 0.5, 0.7),
        "Nearest object, preset 2": (0.5, 0.3, 0.5, 0.35), "PGA460 readings": (0.5, 0.65, 0.5, 0.35)}


def _by_title(tab):
    return {p.title: p.panel_id for p in tab.panels()}


def _arrange_literal(text):
    """The dict of the first ``arrange`` call of a script, evaluated."""
    from app.scripting.layouts import _arrange_dict, _parse
    return ast.literal_eval(_arrange_dict(_parse(text))[1])


def test_the_scripts_card_saves_the_layout_you_made_by_hand_into_the_script(app, win):
    panel = scripts_panel(win)
    original = _pga460_text()
    panel.set_text(original)
    run_and_wait(app, panel, 90)
    tab, _plots = _pga460_cards(win)
    ids = _by_title(tab)
    tab.arrange_panels({ids[t]: r for t, r in HAND.items()})                         # the user moves the cards
    assert pump(app, lambda: all(_close(win.tabs.layout_rects(tab)[ids[t]], r) for t, r in HAND.items()), 8)
    assert not panel.modified
    assert panel.store_layout()
    assert panel.modified and panel.text() != original and "left out: scripts" in panel.console.text()      # (the Scripts card is in another tab)
    saved = _arrange_literal(panel.text())
    assert set(saved) == set(HAND) and all(_close(saved[t], r, 0.05) for t, r in HAND.items()), saved
    compile(panel.text(), "script", "exec")
    assert panel.text().split("ap.workspace.arrange")[0] == original.split("ap.workspace.arrange")[0]         # nothing else changed
    new_text = panel.text()
    panel.editor.undo()                                                              # one step brings the old arrangement back
    assert panel.text() == original
    panel.editor.redo()
    assert panel.text() == new_text
    tab.arrange_panels({ids[t]: (k / 4, 0, 0.25, 1) for k, t in enumerate(HAND)})    # a different arrangement ...
    pump(app, lambda: False, 0.5)
    run_and_wait(app, panel, 90)                                                     # ... and the next run puts the cards where they were saved
    ids = _by_title(tab)
    assert pump(app, lambda: all(_close(win.tabs.layout_rects(tab)[ids[t]], r) for t, r in HAND.items()), 8), win.tabs.layout_rects(tab)


def test_saving_the_layout_says_why_it_cannot(app, win):
    panel = scripts_panel(win)
    panel.set_text(_pga460_text())                                                   # its tab is not there before the first run
    assert not panel.store_layout() and "does not exist yet" in panel.console.text() and not panel.modified
    panel.set_text("def (:\n")
    assert not panel.store_layout() and "syntax error at line 1" in panel.console.text()
    panel.set_text("import ampersift as ap\nTAB = ''\nap.sleep(0.01)\n")             # the tab the script is in: the Scripts tab, one card
    assert panel.store_layout() and "ap.workspace.arrange(ap.workspace.tab(TAB), {" in panel.text() and '"scripts": (0, 0, 1, 1),' in panel.text()


def test_layout_into_and_layout_into_file_give_a_script_the_arrangement_of_a_tab(app, win, tmp_path):
    ap = _with_window_host(win)
    try:
        tab = _demo_tab(ap)
        ap.workspace.arrange(tab, WANTED)
        ok, got = _settled(app, ap, tab, WANTED)
        assert ok, got
        script = 'import ampersift as ap\ntab = ap.workspace.tab("Layout demo")\nap.workspace.arrange(tab, {"Plot": (0, 0, 1, 1)})\n'
        text = ap.workspace.layout_into(script, tab)
        saved = _arrange_literal(text)
        assert set(saved) == set(WANTED) and all(_close(saved[k], WANTED[k]) for k in WANTED), saved
        path = tmp_path / "mine.py"
        path.write_text(script, encoding="utf-8")
        assert ap.workspace.layout_into_file(path, tab) == path.read_text(encoding="utf-8")
        assert _arrange_literal(path.read_text(encoding="utf-8")).keys() == saved.keys()
        with pytest.raises(ap.ScriptError, match="syntax error"):
            ap.workspace.layout_into("def (:", tab)
        with pytest.raises(ap.ScriptError, match="cannot read"):
            ap.workspace.layout_into_file(tmp_path / "none.py", tab)
    finally:
        runtime.bind_host(None)


def test_an_exported_layout_script_builds_the_same_tab_again(app, win, tmp_path, monkeypatch):
    ap = _with_window_host(win)
    try:
        tab = _demo_tab(ap)
        ap.workspace.arrange(tab, WANTED)
        assert _settled(app, ap, tab, WANTED)[0]
        text = ap.workspace.layout_script(tab, path=tmp_path / "out" / "layout.py")
        assert (tmp_path / "out" / "layout.py").read_text(encoding="utf-8") == text
        compile(text, "layout.py", "exec")
        assert "TAB = 'Layout demo'" in text and "add('w_readout', tab=tab, title='A'" in text and "keys=['Script · a']" in text
        assert text.count("add('") == 4 and "ap.workspace.arrange(tab, {" in text

        ap.workspace.close_tab(tab)
        assert tab not in ap.workspace.tabs()
        exec(compile(text, "layout.py", "exec"), {"__name__": "exported"})                # the exported script, run
        assert tab in ap.workspace.tabs()
        ok, got = _settled(app, ap, tab, WANTED)
        assert ok, got
        before = [p.id for p in ap.workspace.panels(tab)]
        exec(compile(text, "layout.py", "exec"), {"__name__": "exported"})                # and again: the cards are found, none added
        assert sorted(p.id for p in ap.workspace.panels(tab)) == sorted(before)
    finally:
        runtime.bind_host(None)


def test_an_exported_layout_runs_again_in_a_tab_that_holds_the_scripts_card(app, win):
    """The tab a script runs in has the Scripts card: it keeps its place when the exported layout is run again there (it used to be pushed below
    the others), and the same script builds the tab in a new one that has no Scripts card."""
    ap = _with_window_host(win)
    try:
        tab = _demo_tab(ap)
        ap.workspace.add_panel("scripts", tab=tab)
        t = next(x for x in win.tabs.tabs() if x.name == tab)
        title = next(p.title for p in t.panels() if p.panel_type == "scripts")
        wanted = {"Plot": (0, 0, 1, 0.55), "A": (0, 0.55, 0.15, 0.45), "B": (0.15, 0.55, 0.3, 0.45), title: (0.45, 0.55, 0.35, 0.45), "C": (0.8, 0.55, 0.2, 0.45)}
        ap.workspace.arrange(tab, wanted)
        ok, got = _settled(app, ap, tab, wanted)
        assert ok, got
        text = ap.workspace.layout_script(tab)
        assert "'scripts': (" in text and 'missing="ignore"' in text and text.count("add('") == 4
        exec(compile(text, "layout.py", "exec"), {"__name__": "exported"})                  # in the tab that has the Scripts card
        ok, got = _settled(app, ap, tab, wanted)
        assert ok, got
        for p in list(t.panels()):                                                         # and in a tab without one
            if p.panel_type == "scripts":
                t.remove_panel(p)
        ap.workspace.close_tab(tab)
        exec(compile(text, "layout.py", "exec"), {"__name__": "exported"})
        expected = {k: v for k, v in wanted.items() if k != title}
        assert set(ap.workspace.layout(tab)) == set(expected)
        assert pump(app, lambda: set(ap.workspace.layout(tab)) == set(expected) and abs(ap.workspace.layout(tab)["Plot"][3] - 0.55 / 1.0) < 0.2, 8)
    finally:
        runtime.bind_host(None)


def test_the_tab_menu_exports_the_layout_as_a_script(app, win, tmp_path, monkeypatch):
    ap = _with_window_host(win)
    try:
        tab = _demo_tab(ap)
        ap.workspace.arrange(tab, WANTED)
        assert _settled(app, ap, tab, WANTED)[0]
    finally:
        runtime.bind_host(None)
    tabs = win.tabs
    index = next(i for i in range(tabs.count()) if tabs.widget(i).name == "Layout demo")
    target = tmp_path / "chosen" / "demo_layout.py"
    asked = []
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName",
                        staticmethod(lambda parent, title, start, filt: (asked.append((title, start, filt)) or str(target), "")))
    messages = []
    win.ctx.status_message.connect(messages.append)
    target.parent.mkdir()
    assert tabs.export_layout_script(index) == str(target)
    text = target.read_text(encoding="utf-8")
    compile(text, "demo_layout.py", "exec")
    assert asked[0][0] == "Export layout as script" and asked[0][1].endswith("Layout_demo_layout.py") and "scripts" in asked[0][1]
    assert "ap.workspace.arrange(tab, {" in text and "'A': (0" in text and any("demo_layout.py" in m for m in messages)
    assert tabs.currentIndex() in (index, tabs.currentIndex())
    monkeypatch.setattr(QtWidgets.QFileDialog, "getSaveFileName", staticmethod(lambda *a: ("", "")))      # cancelled: nothing written
    assert tabs.export_layout_script(index) is None
    menu_actions = []
    monkeypatch.setattr(QtWidgets.QMenu, "exec", lambda self, *a: menu_actions.extend(x.text() for x in self.actions()))
    tabs._tab_menu(tabs.tabBar().tabRect(index).center())
    assert "Export layout as script…" in menu_actions and menu_actions.index("Export layout as script…") < menu_actions.index("Close")


PGA460 = "PGA460 - nearest object and echo dump from the debug UART"


def _pga460_text():
    return example_text(PGA460)


def _pga460_cards(win):
    tab = next(t for t in win.tabs.tabs() if t.name == "PGA460")
    plots = {p.script_tag: p for p in tab.panels() if isinstance(p, ScriptPlotPanel)}
    return tab, plots


def test_the_pga460_example_charts_the_sample_log_and_finds_its_cards_again(app, win):
    panel = scripts_panel(win)
    panel.set_text(_pga460_text())
    run_and_wait(app, panel, 90)
    out = panel.console.text()
    assert "■ Finished" in out and "Traceback" not in out and "14 rounds; the charts are in the 'PGA460' tab" in out, out
    assert "round 1: preset 1 0.55 m, preset 2 0.55 m, 23.5 C, noise 11, 58.0 kHz, 100 mA, 16 pulses" in out
    tab, plots = _pga460_cards(win)
    assert sorted(p.panel_type for p in tab.panels()) == ["script_plot", "script_plot", "w_live", "w_readout"]
    echo, trend = plots["Echo data dump, preset 2"], plots["Nearest object per round"]
    assert trend.trace_names() == ["Preset 1", "Preset 2"] and len(trend._traces["Preset 1"].xData) == 14
    names = echo.trace_names()
    assert "echo dump" in names and any(n.startswith("object ") for n in names)
    assert max(echo._traces["echo dump"].xData) <= 2.0 and len(echo._traces["echo dump"].xData) > 20
    sigs = win.ctx.script_signals
    assert sigs.last("Nearest object, preset 2") is not None and sigs.last("PGA460 temperature") is not None
    census = lambda: ([t.name for t in win.tabs.tabs()], [p.panel_id for t in win.tabs.tabs() for p in t.panels()])  # noqa: E731
    before = census()
    run_and_wait(app, panel, 90)                                                         # again: the same tab and cards, none added
    assert "Traceback" not in panel.console.text() and census() == before


def _pga460_sample(without_objects=False):
    namespace: dict = {}
    exec(compile(EXAMPLES[PGA460].split("# The source:")[0], "prefix", "exec"), namespace)
    lines = namespace["sample_log"](6).splitlines()
    return [ln for ln in lines if not (without_objects and ln.strip().startswith("object "))]


def test_the_pga460_example_charts_rounds_without_any_object(app, win, tmp_path):
    text = "\n".join(_pga460_sample(without_objects=True)) + "\n"
    log = tmp_path / "none.txt"
    log.write_text(text, encoding="ascii")
    panel = scripts_panel(win)
    panel.set_text(_pga460_text().replace('LOG = ""', f'LOG = {log.as_posix()!r}', 1))
    run_and_wait(app, panel, 90)
    out = panel.console.text()
    assert "■ Finished" in out and "Traceback" not in out and "6 rounds;" in out, out
    _tab, plots = _pga460_cards(win)
    assert "echo dump" in plots["Echo data dump, preset 2"].trace_names() and len(plots["Nearest object per round"]._traces["Preset 2"].xData) == 6


def test_the_pga460_example_follows_a_uart_live(app, win):
    import threading
    import time
    ap = _with_window_host(win)
    try:
        uart = ap.add_device("uart", name="PGA460 bench", simulated=True)
        prefix = EXAMPLES[PGA460].split("# The source:")[0]
        namespace: dict = {}
        exec(compile(prefix, "prefix", "exec"), namespace)                               # the example's own parser and sample text
        lines = namespace["sample_log"](8).splitlines()
    finally:
        runtime.bind_host(None)

    def feed():                                                                          # the board: lines arrive after the script has started
        time.sleep(2.0)                                                                  # (the script takes its mark in the first moments)
        for text in lines:
            win.ctx.live.log.append(time.monotonic_ns(), uart.id, text)
            time.sleep(0.001)
    panel = scripts_panel(win)
    panel.set_text(_pga460_text().replace('UART = ""', 'UART = "PGA460 bench"', 1).replace("ROUNDS = 0", "ROUNDS = 5", 1))
    assert panel.run()
    threading.Thread(target=feed, daemon=True).start()
    assert pump(app, lambda: not panel.running, 90)
    app.processEvents()
    out = panel.console.text()
    assert "■ Finished" in out and "Traceback" not in out and "live view of PGA460 bench" in out and "5 rounds;" in out, out
    _tab, plots = _pga460_cards(win)
    assert len(plots["Nearest object per round"]._traces["Preset 2"].xData) == 5


def _frame(n=5000, trigger=2500, rate=1e6):
    t = (np.arange(n) - trigger) / rate
    return ScopeFrame(t_ns=1_000_000, sample_rate=rate, trigger_index=trigger,
                      channels={"CH1": (t > 0) * 3.3, "CH2": np.sin(2 * np.pi * 1000 * t)})


def _with_window_host(win):
    from app.scripting import install_module
    from app.scripting.host import host_for
    ap = install_module()
    runtime.bind_host(host_for(win.ctx))
    return ap


def _card(win):
    return next(p for t in win.tabs.tabs() for p in t.panels() if isinstance(p, ScriptPlotPanel))


def test_the_script_plot_card_draws_what_a_script_gives_it(app, win, tmp_path):
    from app.ui.channels import WIDGET_COLORS
    ap = _with_window_host(win)
    try:
        plot = ap.workspace.plot("My plot", x_label="time (s)", y_label="volts", log_x=False)
        card = _card(win)
        assert card.title == "My plot" and card.x_label == "time (s)" and card.y_label == "volts" and plot.traces() == []
        plot.line("a", [1, 2, 3], [4, 5, 6])
        plot.line("b", [10, 20, 30, 40])                                               # y only: against 0, 1, 2 ...
        assert plot.traces() == ["a", "b"] and card.trace_names() == ["a", "b"]
        assert list(card._traces["a"].xData) == [1, 2, 3] and list(card._traces["a"].yData) == [4, 5, 6]
        assert list(card._traces["b"].xData) == [0, 1, 2, 3] and list(card._traces["b"].yData) == [10, 20, 30, 40]
        assert card._colors == {"a": WIDGET_COLORS[0], "b": WIDGET_COLORS[1]}          # the widget library's colours, in order
        assert [n for n, _c in sorted(card.legend._sig)] == ["a", "b"]
        plot.line("a", [1, 2], [9, 8])                                                  # drawing a name again replaces it
        assert list(card._traces["a"].yData) == [9, 8] and plot.traces() == ["a", "b"] and card._colors["a"] == WIDGET_COLORS[0]
        plot.line("pts", [0, 1], [0, 1], color="#ff0000", width=0, symbols=True)
        assert card._colors["pts"] == "#ff0000" and card._traces["pts"].opts["symbol"] == "o" and card._traces["pts"].opts["pen"] is None
        data = np.arange(5.0)
        plot.line("copy", data, data)
        data[:] = -1                                                                   # the script's array is not what is drawn from
        assert list(card._traces["copy"].yData) == [0, 1, 2, 3, 4]
        assert plot.remove("copy") and not plot.remove("copy") and "copy" not in plot.traces()
        with pytest.raises(ap.ScriptError, match="x has 2 values and y has 3"):
            plot.line("bad", [1, 2], [1, 2, 3])
        with pytest.raises(ap.ScriptError, match="y must be numbers"):
            plot.line("bad", [1, 2], ["a", "b"])
        with pytest.raises(ap.ScriptError, match="one-dimensional"):
            plot.line("bad", [[1, 2], [3, 4]])
        plot.labels(title="Renamed", y="amps")
        assert card.title == "Renamed" and card.y_label == "amps" and card.x_label == "time (s)"
        plot.labels(x="seconds", only_empty=True)                                      # already set: kept
        assert card.x_label == "time (s)"
        plot.log_axes(y=True)
        assert card.log_y and not card.log_x and card.act_log_y.isChecked() and card.plot.plotItem.ctrl.logYCheck.isChecked()
        plot.log_axes(x=False, y=False)
        plot.fit()
        assert card.auto_fit
        plot.clear()
        assert plot.traces() == [] and card.legend._sig == ()
    finally:
        runtime.bind_host(None)


def test_a_plot_draws_an_oscilloscope_frame_and_a_live_display_replaces_it(app, win, tmp_path):
    ap = _with_window_host(win)
    try:
        plot = ap.workspace.plot()
        card = _card(win)
        assert card.title == "Script Plot"
        frame = _frame()
        plot.frame(frame)
        assert plot.traces() == ["CH1", "CH2"] and card._colors["CH1"] == "#ffd23f" and card._colors["CH2"] == "#22d3ee"
        x = card._traces["CH1"].xData
        assert x[0] == pytest.approx(-2.5) and x[-1] == pytest.approx(2.4990) and len(x) == 5000 and list(card._traces["CH1"].yData[-3:]) == [3.3] * 3
        assert card.x_label == "time from the trigger (ms)" and card.y_label == "volts"
        lo, hi = card.plot.viewRange()[0]
        assert lo <= x[0] and hi >= x[-1]                                              # the view shows the whole frame (it fits the data, not the old view)
        plot.labels(x="my axis")
        plot.frame(_frame(n=2000, trigger=1000), channels=["CH2"], unit="us")           # replaces CH2, leaves CH1, keeps my axis title
        assert len(card._traces["CH2"].xData) == 2000 and len(card._traces["CH1"].xData) == 5000
        assert card._traces["CH2"].xData[0] == pytest.approx(-1000.0) and card.x_label == "my axis"
        with pytest.raises(ap.ScriptError, match="unit is"):
            plot.frame(frame, unit="min")
        with pytest.raises(ap.ScriptError, match="no channel 'CH4'"):
            plot.frame(frame, channels=["CH4"])
        with pytest.raises(ap.ScriptError, match="takes a frame"):
            plot.frame([1, 2, 3])
    finally:
        runtime.bind_host(None)


def test_the_plot_is_drawn_and_can_be_photographed(app, win, tmp_path):
    ap = _with_window_host(win)
    try:
        plot = ap.workspace.plot("Red line")
        card = _card(win)
        card.resize(600, 400)
        win.tabs.current_tab().maximize_panel(card)
        pump(app, lambda: False, 0.3)
        plot.line("red", [0, 1], [0, 1], color="#ff0000", width=5)
        pump(app, lambda: False, 0.3)
        out = plot.screenshot("shots/plot.png")                                        # relative: next to the config dir's scripts folder
        assert out == tmp_path / "scripts" / "shots" / "plot.png" and out.stat().st_size > 1000
        img = QtGui.QImage(str(out))
        reds = sum(1 for x in range(0, img.width(), 2) for y in range(0, img.height(), 2)
                   if img.pixelColor(x, y).red() > 200 and img.pixelColor(x, y).green() < 60 and img.pixelColor(x, y).blue() < 60)
        assert reds > 50                                                               # the trace is on the picture
        win.tabs.current_tab().restore_layout()
    finally:
        runtime.bind_host(None)


def test_a_closed_plot_card_is_reported_and_the_titles_are_saved_with_the_layout(app, win, tmp_path):
    ap = _with_window_host(win)
    try:
        tab = ap.workspace.new_tab("Plots", "empty")
        plot = ap.workspace.plot("Saved", tab=tab, x_label="X axis", y_label="Y axis", log_x=True, log_y=True)
        plot.line("t", [1, 10, 100], [1, 2, 3])
        card = _card(win)
        assert card.log_x and card.log_y and card.plot.plotItem.ctrl.logXCheck.isChecked()
        state = json.loads(json.dumps(win.tabs.state()))
        entry = next(p for t in state["tabs"] if t["name"] == "Plots" for p in t["panels"])
        assert entry["type"] == "script_plot" and entry["config"]["x_label"] == "X axis" and entry["config"]["log_y"] is True
        ctx2 = make_ctx(tmp_path / "second", n_ppk=0, n_uart=0, connect=False)
        ctx2.settings.data["workspace"] = state
        win2 = MainWindow(ctx2, restore_workspace=True)
        win2.show()
        try:
            win2.tabs.flush_pending()
            restored = next(p for t in win2.tabs.tabs() for p in t.panels() if isinstance(p, ScriptPlotPanel))
            assert restored.title == "Saved" and restored.x_label == "X axis" and restored.y_label == "Y axis" and restored.log_x and restored.log_y
            assert restored.trace_names() == [] and restored.act_log_x.isChecked()       # (what was drawn is not saved)
        finally:
            win2.close()
        plot.close()
        with pytest.raises(ap.ScriptError, match="the plot card was closed"):
            plot.line("t", [1], [1])
        with pytest.raises(ap.ScriptError, match="the plot card was closed"):
            plot.traces()
    finally:
        runtime.bind_host(None)


def _first(win, cls):
    return next(p for t in win.tabs.tabs() for p in t.panels() if isinstance(p, cls))


def test_the_widget_cards_show_the_numbers_a_script_published(app, win):
    ap = _with_window_host(win)
    try:
        level, swing = ap.signal("Battery", unit="%"), ap.signal("Swing", unit="V")
        level.set(37.0)
        swing.set(2.0)
        tab = ap.workspace.new_tab("Signals", "empty")
        for ptype, keys in (("w_radial", [level.key]), ("w_gauge", [swing.key]), ("w_readout", [swing.key, level.key]),
                            ("w_level", [level.key])):
            ap.workspace.add_panel(ptype, tab=tab, keys=keys)
        radial, gauge, readout, bar = (_first(win, c) for c in (RadialPanel, GaugePanel, ReadoutPanel, LevelPanel))
        for card in (radial, gauge, readout, bar):
            card.update_now()
            assert card.content.isVisibleTo(card) and not card.empty_lbl.isVisibleTo(card)
        tile = radial.tiles.items[0]
        assert tile.percent and abs(tile.frac - 0.37) < 1e-6 and tile.number == "37.0" and tile.unit == "%"      # (% is a fixed 0 .. 100 scale)
        g = gauge.tiles.items[0]
        assert float(g.number) == 2.0 and g.unit == "V" and g.title == "Script · Swing"
        r0, r1 = readout.tiles.items
        assert r0.title.text() == "Script · Swing" and r1.title.text() == "Script · Battery" and r1.number.text() == "37.0"
        assert abs(bar.tiles.items[0].frac - 0.37) < 1e-6
        level.set(80.0)                                                                     # the next reading is what the cards show
        radial.update_now()
        assert abs(radial.tiles.items[0].frac - 0.80) < 1e-6 and radial.tiles.items[0].number == "80.0"
        assert gauge.to_config()["keys"] == [swing.key] and json.loads(json.dumps(win.tabs.state()))
        menu = QtWidgets.QMenu()
        gauge.fill_card_menu(menu)
        sub = menu.actions()[0].menu()
        texts = [a.text() for a in sub.actions()]
        assert "Script" in texts and "Swing [V]" in texts and "Battery [%]" in texts
        assert next(a for a in sub.actions() if a.text() == "Swing [V]").isChecked()
        swing.remove()                                                                      # a card whose signal is gone says so
        gauge.update_now()
        assert gauge.channels() == [] and gauge.empty_lbl.isVisibleTo(gauge) and not gauge.content.isVisibleTo(gauge)
    finally:
        runtime.bind_host(None)


def test_the_window_is_looked_up_on_the_gui_thread_never_from_the_scripts_thread(app, win, monkeypatch):
    import threading
    from app.scripting import host as host_module
    seen, real = [], host_module.find_window
    monkeypatch.setattr(host_module, "find_window", lambda ctx: (seen.append(threading.get_ident()), real(ctx))[1])
    panel = scripts_panel(win)
    panel.set_text("import ampersift as ap\nap.workspace.tabs()\nap.workspace.tab('')\nap.workspace.panels()\nprint('done')\n")
    run_and_wait(app, panel)
    assert "done" in panel.console.text() and seen and set(seen) == {threading.get_ident()}       # (Qt's widget list is not for other threads)


def test_a_script_adds_the_eye_card_of_a_scope_finds_it_again_and_reads_what_it_measures(app, win):
    ap = _with_window_host(win)
    try:
        scope = ap.add_device("scope", simulated=True, connect=True)
        scope.run()
        tab = ap.workspace.tab("Eyes")
        info = ap.workspace.eye(scope, channel="CH1", bit_rate=2000, tab=tab, ui=3, persistence=50, intensity="log")
        card = next(p for t in win.tabs.tabs() for p in t.panels() if p.panel_type == "eye")
        assert info.type == "eye" and card.ref == ("live", scope.id) and card.pinned
        assert card.opts == {"channel": "CH1", "bit_rate": 2000.0, "ui_span": 3, "persistence": 50, "intensity": "log", "mask": "", "mask_scale": 1.0}
        assert ap.workspace.eye_metrics(info) == {}                                           # (nothing folded yet)
        end = time.time() + 20
        m = {}
        while time.time() < end and not m:
            app.processEvents()
            time.sleep(0.05)
            m = card.metrics()
        assert m and m["bit_rate"] == pytest.approx(2000.0, rel=0.03)
        assert ap.workspace.eye_metrics(info)["frames"] >= 1 and ap.workspace.eye_metrics(info.id)["bit_rate"] == pytest.approx(2000.0, rel=0.03)
        again = ap.workspace.eye(scope, channel="CH2", tab=tab)                               # found again, given the new options
        assert again.id == info.id and len(ap.workspace.panels(tab)) == 1 and card.opts["channel"] == "CH2" and card.opts["bit_rate"] == 0.0
        assert card.opts["ui_span"] == 2 and card.opts["persistence"] == 200
        ap.workspace.eye(scope, channel="CH1", tab=tab, mask="hexagon", mask_scale=0.8)             # the mask is an option of the card too
        assert card.opts["mask"] == "hexagon" and card.opts["mask_scale"] == 0.8 and card.opts["channel"] == "CH1"
        end = time.time() + 20
        while time.time() < end and "mask_pass" not in card.metrics():
            app.processEvents()
            time.sleep(0.05)
        verdict = ap.workspace.eye_metrics(info)
        assert verdict["mask_pass"] in (0.0, 1.0) and "mask_margin_pct" in verdict and "mask_hit_ratio" in verdict
        with pytest.raises(ap.ScriptError, match="unknown eye mask 'oval'"):
            ap.workspace.eye(scope, tab=tab, mask="oval")
        with pytest.raises(ap.ScriptError, match="mask_scale is a number above 0"):
            ap.workspace.eye(scope, tab=tab, mask="hexagon", mask_scale=0)
        other = ap.workspace.add_panel("w_gauge", tab=tab)
        with pytest.raises(ap.ScriptError, match="is not an eye diagram"):
            ap.workspace.eye_metrics(other)
        with pytest.raises(ap.ScriptError, match="there is no card 'nope'"):
            ap.workspace.eye_metrics("nope")
        with pytest.raises(ap.DeviceError, match="no oscilloscope named|There is no"):
            ap.workspace.eye("nothing", tab=tab)
        scope.stop()
        ap.workspace.close_tab(tab)
    finally:
        runtime.bind_host(None)


def test_a_script_run_again_finds_its_tab_and_cards_instead_of_adding_them(app, win):
    ap = _with_window_host(win)
    try:
        start, n = ap.workspace.current_tab(), len(ap.workspace.tabs())
        assert ap.workspace.tab("") == start and len(ap.workspace.tabs()) == n                  # "" is the tab the script is in
        tab = ap.workspace.tab("Mine")
        assert tab == "Mine" and len(ap.workspace.tabs()) == n + 1 and ap.workspace.current_tab() == "Mine"      # made, and shown
        ap.workspace.select_tab(start)
        assert ap.workspace.tab("Mine") == "Mine" and len(ap.workspace.tabs()) == n + 1 and ap.workspace.current_tab() == start
        with pytest.raises(ap.ScriptError, match="unknown layout"):
            ap.workspace.tab("Other", "nope")
        a = ap.workspace.panel("w_gauge", tab=tab, title="Amp", keys=["s|live|x|a"], window_s=30)
        gauge = _first(win, GaugePanel)
        gauge.set_option("style", "needle")                                                     # (the user's own choice)
        b = ap.workspace.panel("w_gauge", tab=tab, title="Amp", keys=["s|live|x|b"])
        assert a.id == b.id and len(ap.workspace.panels(tab)) == 1
        assert gauge.keys == ["s|live|x|b"] and gauge.window_s == 30.0 and gauge.options["style"] == "needle" and gauge.title == "Amp"
        gauge.set_title("Renamed")                                                              # (by the user, or by the script)
        again = ap.workspace.panel("w_gauge", tab=tab, title="Amp")
        assert again.id == a.id and gauge.title == "Amp" and gauge.to_config()["script_tag"] == "Amp"      # (found by the name it was given)
        entry = next(p for t in json.loads(json.dumps(win.tabs.state()))["tabs"] if t["name"] == "Mine" for p in t["panels"])
        assert entry["id"] == a.id and entry["config"]["script_tag"] == "Amp"                   # (and the name is saved with the layout)
        other = ap.workspace.panel("w_gauge", tab=tab, title="Other")
        plain = ap.workspace.panel("w_gauge", tab=tab)
        assert len({a.id, other.id, plain.id}) == 3 and plain.title == GaugePanel.default_title
        assert ap.workspace.panel("w_gauge", tab=tab).id == plain.id and ap.workspace.panel("w_gauge", tab=tab, title="Other").id == other.id
        assert ap.workspace.add_panel("w_gauge", tab=tab, title="Amp").id not in {a.id, other.id, plain.id}          # (add_panel always adds)
        assert ap.workspace.panel("w_readout", tab=tab, title="Amp").id != a.id                    # (the type counts as well as the title)
        assert len(ap.workspace.panels(tab)) == 5
        ap.workspace.close_tab(tab)
    finally:
        runtime.bind_host(None)


def test_a_plot_card_is_found_again_emptied_and_keeps_what_the_user_set(app, win):
    ap = _with_window_host(win)
    try:
        tab = ap.workspace.tab("Plots again")
        first = ap.workspace.plot("Cap", tab=tab, x_label="time (ms)")
        first.line("a", [1, 2, 3], [4, 5, 6])
        card = _first(win, ScriptPlotPanel)
        card.set_log(None, True)                                                                # (the user's own choice)
        card.labels(title="CH1 1000 Hz, 3.5 Vpp")                                               # (the script retitles its plot)
        again = ap.workspace.plot("Cap", tab=tab)
        assert again.id == first.id and again.traces() == [] and len(ap.workspace.panels(tab)) == 1 and card.title == "Cap"
        assert card.x_label == "time (ms)" and card.log_y and not card.log_x                  # (nothing given, nothing changed)
        again.line("b", [1, 2], [1, 2])
        ap.workspace.plot("Cap", tab=tab, y_label="volts", log_x=True)
        assert card.y_label == "volts" and card.log_x and card.log_y and card.trace_names() == []
        other = ap.workspace.plot("Cap", tab=tab, reuse=False)                                  # a second card of the same title
        assert other.id != first.id and len(ap.workspace.panels(tab)) == 2
        assert ap.workspace.plot("Another", tab=tab).id not in (first.id, other.id) and len(ap.workspace.panels(tab)) == 3
        ap.workspace.close_tab(tab)
    finally:
        runtime.bind_host(None)


def test_a_new_card_shows_the_published_numbers_when_nothing_else_is_there(app, win):
    ap = _with_window_host(win)
    try:
        ap.signal("Only", unit="Hz").set(50.0)
        tab = ap.workspace.new_tab("Defaults", "empty")
        ap.workspace.add_panel("w_readout", tab=tab)
        card = _first(win, ReadoutPanel)
        card.update_now()
        assert [c.label for c in card.channels()] == ["Script · Only"] and card.tiles.items[0].number.text() == "50.00"
    finally:
        runtime.bind_host(None)


def test_a_script_selects_a_window_on_a_plot_and_reads_its_statistics(app, win):
    ap = _with_window_host(win)
    try:
        plot = ap.workspace.plot("Sel plot")
        plot.line("ramp", [0, 1, 2, 3, 4, 5], [0, 10, 20, 30, 40, 50])
        assert plot.selection() == {"window": None, "statistics": {}}
        plot.select(1, 3)
        got = plot.selection()
        assert got["window"] == [1.0, 3.0] and list(got["statistics"]) == ["ramp"]
        assert "min 10 ·" in got["statistics"]["ramp"] and "max 30 ·" in got["statistics"]["ramp"] and _card(win).stats_bar.rows
        plot.clear_selection()
        assert plot.selection()["window"] is None and _card(win).stats_bar.isHidden()
        info = ap.workspace.panel("series", title="Sel chart")
        ap.workspace.select(info, 0.0, 1.0)                                              # (any chart card, by name)
        assert ap.workspace.selection("Sel chart")["window"] == [0.0, 1.0]
        ap.workspace.clear_selection(info)
        assert ap.workspace.selection(info)["window"] is None
        gauge = ap.workspace.panel("w_gauge", title="Gauge")
        with pytest.raises(ap.ScriptError, match="cannot do that"):
            ap.workspace.select(gauge, 0, 1)
        with pytest.raises(ap.ScriptError, match="no card"):
            ap.workspace.selection("nope")
    finally:
        runtime.bind_host(None)


def test_a_script_lists_the_menu_of_a_card_and_reads_channel_statistics_between_two_times(app, win):
    ap = _with_window_host(win)
    try:
        chart = ap.workspace.panel("series", title="Menu chart")
        names = ap.workspace.card_menu(chart)
        for want in ("Device", "Channels", "Follow live", "Window", "Time axis", "Selection", "Fit"):
            assert want in names, names
        assert "Statistics" not in " ".join(names)
        meter = ap.add_device("meter", simulated=True, connect=True)
        ap.sleep(2.5)
        ch = ap.channel(meter, "DCV")
        whole, part = ch.stats(2.0), ch.stats_between(-2.0, -1.0)
        assert whole["n"] >= part["n"] > 0 and ap.channel(meter, "DCV").stats_between(100.0, 101.0) is None
    finally:
        runtime.bind_host(None)
