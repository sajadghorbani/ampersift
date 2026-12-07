"""Clicking an annotation selects it through pyqtgraph's scene hit-testing without raising; no plot item shadows a QGraphicsItem method."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtGui  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402


class FakeClick:
    """What pyqtgraph's scene hands to itemsNearEvent: only scenePos() is needed."""

    def __init__(self, pos):
        self._p = pos

    def scenePos(self):
        return self._p


@pytest.fixture(scope="module")
def app():
    return get_app()


def test_clicking_on_annotations_does_not_crash_the_scene_hit_test(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=True)
    chart = create_panel(ctx, "power_chart")
    chart.resize(900, 400)
    chart.show()
    pump(app, 1.5, [chart])
    a, b = chart.vb.viewRange()[0]
    t = (a + b) / 2
    layer = chart.annotations
    layer.add_programmatic("text", t, 500.0, text="wake")
    layer.add_programmatic("arrow", t - 1, 800.0, t, 200.0, text="ramp")
    layer.add_programmatic("ruler", t - 2, 100.0, t - 1, 400.0)
    pump(app, 0.3, [chart])
    scene = chart.plot.scene()
    items = list(layer._items.values())
    assert len(items) == 3
    for it in items:
        assert callable(it.shape) and isinstance(it.shape(), QtGui.QPainterPath)      # the QGraphicsItem method is intact
        assert it.kind in ("text", "arrow", "ruler")
        near = list(scene.itemsNearEvent(FakeClick(it.scene_points()[0])))             # exactly what a mouse click does
        assert it in near
    # every item of the chart answers shape() - nothing else shadows it either
    for it in scene.items():
        if isinstance(it, QtGui.QGraphicsItem if hasattr(QtGui, "QGraphicsItem") else object):
            assert callable(getattr(it, "shape", None))
    # a real click delivered through the viewbox selects through the normal path without raising
    sp = items[0].scene_points()[0]
    chart._mouse_clicked(type("E", (), {"button": lambda s: QtCore.Qt.MouseButton.LeftButton, "scenePos": lambda s: sp,
                                        "double": lambda s: False})())
    chart.cleanup()
    ctx.shutdown()


@pytest.mark.parametrize("ptype", ["power_chart", "histogram", "logic", "sweep"])
def test_no_graphics_item_in_any_plot_shadows_a_qgraphicsitem_method(app, tmp_path, ptype):
    """pyqtgraph calls shape() / boundingRect() / zValue() ... on every item under the mouse, so every item keeps those
    QGraphicsItem methods callable."""
    from PyQt6 import QtWidgets
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=1, connect=True)
    p = create_panel(ctx, ptype)
    p.resize(700, 400)
    p.show()
    pump(app, 1.2, [p])
    scene = (p.plot.scene() if hasattr(p, "plot") and not hasattr(p, "glw") else p.glw.scene())
    n = 0
    for it in scene.items():
        if isinstance(it, QtWidgets.QGraphicsItem):
            n += 1
            for name in ("shape", "boundingRect", "zValue", "pos", "isVisible", "scene", "parentItem", "sceneBoundingRect"):
                assert callable(getattr(it, name)), (ptype, type(it).__name__, name)
            assert isinstance(it.shape(), QtGui.QPainterPath)
    assert n > 3
    p.cleanup()
    ctx.shutdown()
