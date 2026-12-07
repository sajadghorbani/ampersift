"""Which device a card shows is chosen in the card's title-bar menu (``fill_card_menu``), not by a selector inside the card."""
import pytest

pytest.importorskip("PyQt6")

from PyQt6 import QtWidgets  # noqa: E402

from ui_harness import get_app, make_ctx, pump  # noqa: E402
from app.devices.specs import KIND_PPK2, KIND_UART  # noqa: E402
from app.ui.workspace import create_panel  # noqa: E402


@pytest.fixture(scope="module")
def app():
    return get_app()


@pytest.fixture
def ctx(app, tmp_path):
    c = make_ctx(tmp_path, n_ppk=2, n_uart=2, connect=True)
    pump(app, 0.8)
    yield c
    c.shutdown()


_alive = []                                                              # (the menus must outlive the dictionaries of their actions)


def menu_of(panel):
    menu = QtWidgets.QMenu()
    _alive.append(menu)
    panel.fill_card_menu(menu)
    return {a.text(): a for a in menu.actions()}


def pick(submenu_action, index):
    submenu_action.menu().actions()[index].trigger()


def ppk_ids(ctx):
    return [s.id for s in ctx.manager.specs.values() if s.kind == KIND_PPK2]


def test_device_control_has_no_selector_or_dropped_samples_line_and_chooses_its_device_in_the_menu(app, ctx):
    p = create_panel(ctx, "devicectl")
    p.show()
    pump(app, 0.3, [p])
    assert not p.combo.isVisible() and not hasattr(p, "drop_lbl")
    assert "Dropped" not in " ".join(l.text() for l in p.findChildren(QtWidgets.QLabel))
    specs = list(ctx.manager.specs.values())
    entries = menu_of(p)
    assert "Device" in entries
    names = [a.text() for a in entries["Device"].menu().actions()]
    assert names == [s.name for s in specs]
    pick(entries["Device"], 1)
    assert p.source_id == specs[1].id and p.title == f"{specs[1].name} - Control"
    assert [a.isChecked() for a in menu_of(p)["Device"].menu().actions()] == [False, True, False, False]
    p.cleanup()


@pytest.mark.parametrize("kind", ["stats", "timesel"])
def test_statistics_and_time_selection_choose_their_device_in_the_menu(app, ctx, kind):
    p = create_panel(ctx, kind)
    pump(app, 0.2, [p])
    assert not p.combo.isVisible()
    first = p.ref
    entries = menu_of(p)
    assert "Device" in entries
    pick(entries["Device"], 1)
    assert p.ref != first and p.title.startswith(ctx.source_name(p.ref) + " - ")
    p.cleanup()


def test_sweep_chooses_its_target_in_the_menu_and_locks_while_a_program_runs(app, ctx):
    p = create_panel(ctx, "sweep")
    pump(app, 0.2, [p])
    ids = ppk_ids(ctx)
    names = [ctx.manager.specs[i].name for i in ids]
    sub = menu_of(p)["Device"].menu()
    items = [a for a in sub.actions() if a.isCheckable()]
    assert [a.text() for a in items] == names                                           # (a PPK2 has one thing to sweep: its own name)
    items[1].trigger()
    assert p.source_id == ids[1] and p.title == f"{names[1]} - Sweep"
    assert [a.isChecked() for a in menu_of(p)["Device"].menu().actions() if a.isCheckable()] == [False, True]

    class Running:
        active = True
    p.runner = Running()
    locked = [a for a in menu_of(p)["Device"].menu().actions() if a.isCheckable() and not a.isChecked()]
    assert locked and not any(a.isEnabled() for a in locked)           # a run belongs to its target
    p.runner = None
    p.cleanup()


def test_histogram_log_and_logic_cards_have_their_selection_in_the_menu_and_not_in_a_toolbar(app, ctx):
    hist = create_panel(ctx, "histogram")
    assert not hasattr(hist, "dev_btn") and "Device" in menu_of(hist)
    refs = ctx.all_power_refs()
    pick(menu_of(hist)["Device"], 1)
    assert hist.ref == refs[1]
    hist.cleanup()
    log = create_panel(ctx, "uart_log")
    assert not hasattr(log, "src_btn")
    sources = [a for a in menu_of(log) if a.startswith("Sources")]
    assert sources == ["Sources (all)"]
    log.cleanup()
    logic = create_panel(ctx, "logic")
    assert "Lanes" in menu_of(logic) and not any(b.text().startswith("Lanes") for b in logic.header.findChildren(QtWidgets.QToolButton))
    logic.cleanup()
    chart = create_panel(ctx, "power_chart")
    assert "Devices shown" in menu_of(chart) and not any(b.text().startswith("Traces") for b in chart.header.findChildren(QtWidgets.QToolButton))
    chart.cleanup()
    assert KIND_UART                                                    # (the UART sources are what the log menu lists)


def test_a_device_card_is_titled_with_its_device_and_a_typed_title_is_kept(app, ctx):
    p = create_panel(ctx, "devicectl")
    names = [s.name for s in ctx.manager.specs.values()]
    assert p.title == f"{names[0]} - Control"
    pick(menu_of(p)["Device"], 2)
    assert p.title == f"{names[2]} - Control"
    p.apply_config({"title": "PPKB - Control", "source": ctx.manager.specs and list(ctx.manager.specs)[1]})    # a stored, stale title
    assert p.title == f"{names[1]} - Control"
    p.set_title("Bench supply")                                             # the user's own name stays
    pick(menu_of(p)["Device"], 0)
    assert p.title == "Bench supply"
    p.cleanup()


def test_device_control_needs_no_scrollbar_at_the_size_of_a_small_card_and_the_sync_selector_is_complete(app, ctx):
    from app.ui.workspace import PanelDock
    p = create_panel(ctx, "devicectl")
    dock = PanelDock(p)
    dock.resize(420, 320)
    dock.show()
    pump(app, 0.4, [p])
    bar = p.findChildren(QtWidgets.QScrollArea)[0].verticalScrollBar()
    assert not bar.isVisible(), (bar.maximum(), p.height())
    btn = dock.title_bar.sync_btn
    p.set_sync_group("")
    pump(app, 0.2)
    assert btn.text() == "" and btn.toolTip().startswith("Independent") and not p.sync_combo.isVisible()
    p.set_sync_group("A")
    pump(app, 0.2)
    assert btn.text() == "A" and btn.toolTip().startswith("Sync group A")
    bar = dock.title_bar
    assert not btn.isVisible() and bar.menu_btn.geometry().right() <= bar.width()    # the sync button lives in the options menu; nothing is clipped
    menu = btn.menu()
    menu.aboutToShow.emit()
    labels = [a.text() for a in menu.actions()]
    assert labels[0] == "Independent" and "Sync · A" in labels and [a.isChecked() for a in menu.actions()][labels.index("Sync · A")]
    menu.actions()[0].trigger()                                                 # choosing "Independent" leaves the group
    assert p.sync_group == ""
    dock.close()
    p.cleanup()
