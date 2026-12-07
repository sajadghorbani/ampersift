"""The label of an annotated selection (a time span) stays at the top of the plot while zooming and panning."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtCore, QtWidgets  # noqa: E402
from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.core.events import KIND_ANNOTATION, Event  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


def test_span_label_stays_at_the_top_of_the_view(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=True)
    chart = create_panel(ctx, "power_chart")
    chart.resize(900, 400)
    chart.show()
    pump(app, 1.5, [chart])
    a, b = chart.vb.viewRange()[0]
    sid = chart.traces[0][0]
    sess = ctx.session(sid)
    t = (a + b) / 2
    off = ctx.session_ns(sid, 0.0)
    sess.events.add(Event(t_ns=int(t * 1e9) - off, t_end_ns=int((t + 0.5) * 1e9) - off, kind=KIND_ANNOTATION,
                          label="sending", color="#5ad17a"))
    chart._last_sig = None
    pump(app, 1.0, [chart])
    spans = [its for its in chart._event_items.values() if len(its) == 2]
    assert spans, "the span should have been drawn"
    reg, txt = spans[0]

    def top():
        return chart.vb.viewRange()[1][1]
    assert txt.pos().y() == pytest.approx(top())
    chart.vb.setRange(yRange=(0, 90_000), padding=0)                  # zoom the current axis: still at the top
    pump(app, 0.2, [chart])
    assert txt.pos().y() == pytest.approx(top())
    r0, r1 = reg.getRegion()
    chart.vb.setRange(xRange=((r0 + r1) / 2, (r0 + r1) / 2 + 0.2), padding=0)   # span starts left of the view: label at its edge
    chart._pin_event_labels()                                         # (the live chart keeps re-ranging itself; check at once)
    assert txt.pos().x() == pytest.approx(chart.vb.viewRange()[0][0], abs=1e-6) and txt.pos().y() == pytest.approx(top())
    chart.cleanup()
    ctx.shutdown()


def test_annotated_selection_can_be_recoloured_and_found_by_time(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=True)
    chart = create_panel(ctx, "power_chart")
    chart.resize(900, 400)
    chart.show()
    pump(app, 1.5, [chart])
    a, b = chart.vb.viewRange()[0]
    sid = chart.traces[0][0]
    sess = ctx.session(sid)
    t = (a + b) / 2
    off = ctx.session_ns(sid, 0.0)
    sess.events.add(Event(t_ns=int(t * 1e9) - off, t_end_ns=int((t + 0.5) * 1e9) - off, kind=KIND_ANNOTATION,
                          label="sending", color="#5ad17a"))
    chart._last_sig = None
    pump(app, 1.0, [chart])
    found = chart._span_near(t + 0.1)
    assert found is not None and found[1].label == "sending"
    assert chart._span_near(t + 5.0) is None
    reg = next(its[0] for its in chart._event_items.values() if len(its) == 2)
    assert reg.lines[0].pen.color().name() == "#5ad17a"
    chart._recolor_span(found[0], found[1], "#ff5d73")
    pump(app, 1.0, [chart])
    assert found[1].color == "#ff5d73"
    reg = next(its[0] for its in chart._event_items.values() if len(its) == 2)
    assert reg.lines[0].pen.color().name() == "#ff5d73"                 # redrawn in the new colour
    chart.cleanup()
    ctx.shutdown()


def test_context_menu_on_an_annotated_selection_offers_edit_colour_and_delete(app, tmp_path, monkeypatch):
    ctx = make_ctx(tmp_path, n_ppk=1, n_uart=0, connect=True)
    chart = create_panel(ctx, "power_chart")
    chart.resize(900, 400)
    chart.show()
    pump(app, 1.5, [chart])
    a, b = chart.vb.viewRange()[0]
    sid = chart.traces[0][0]
    t = (a + b) / 2
    off = ctx.session_ns(sid, 0.0)
    ctx.session(sid).events.add(Event(t_ns=int(t * 1e9) - off, t_end_ns=int((t + 0.5) * 1e9) - off, kind=KIND_ANNOTATION,
                                      label="sending", color="#5ad17a"))
    shown = {}
    monkeypatch.setattr(QtWidgets.QMenu, "exec", lambda self, *a, **k: shown.setdefault("menu", self))
    point = chart.vb.mapViewToScene(QtCore.QPointF(t + 0.1, 0.0))

    class Event_:
        def accept(self):
            pass

        def scenePos(self):
            return point

        def screenPos(self):
            return QtCore.QPointF(0, 0)
    chart._context_menu(Event_())
    actions = {x.text(): x for x in shown["menu"].actions()}
    assert "Edit text and colour…" in actions and "Delete annotated selection" in actions
    assert any(x.startswith("Annotated selection") for x in actions)
    names = [x.text() for x in actions["Colour"].menu().actions()]
    assert "Green" in names and "Red" in names
    chart.cleanup()
    ctx.shutdown()
