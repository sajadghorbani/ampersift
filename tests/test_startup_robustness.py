"""Things that must hold while the application starts: the wall-clock axis copes with any view range, and every toolbar is
named so that a workspace can be saved."""
import math

import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui.axes import TimeAxis  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


def test_wall_clock_axis_labels_any_range_without_raising(app):
    axis = TimeAxis()
    axis.set_clock("wall", 0.0)                                  # no data yet: the view starts around session second 0
    labels = axis.tickStrings([-55.0, -1.0, 0.0, 5.0, 1e13, float("nan"), float("inf")], 1.0, 1.0)
    assert len(labels) == 7
    assert labels[4] == "" and labels[5] == "" and labels[6] == ""
    axis.set_clock("wall", 1_760_000_000.0)
    assert [len(s) for s in axis.tickStrings([0.0, 1.0], 1.0, 1.0)] == [8, 8]          # HH:MM:SS
    assert all(math.isfinite(v) for _s, vals in axis.tickValues(-60.0, 0.0, 800) for v in vals)


def test_every_toolbar_has_an_object_name(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0)
    win = MainWindow(ctx, restore_workspace=False)
    win.resize(1500, 900)
    win.show()
    pump(app, 0.5, [win.tabs])
    windows = [win] + win.findChildren(QtWidgets.QMainWindow)           # the main window and every workspace tab
    bars = [b for w in windows for b in w.findChildren(QtWidgets.QToolBar, options=QtCore.Qt.FindChildOption.FindDirectChildrenOnly)]
    assert bars and all(b.objectName() for b in bars)                    # (what QMainWindow.saveState requires)
    for w in windows:
        names = [b.objectName() for b in w.findChildren(QtWidgets.QToolBar, options=QtCore.Qt.FindChildOption.FindDirectChildrenOnly)]
        assert len(set(names)) == len(names)
    win.close()
    ctx.shutdown()
