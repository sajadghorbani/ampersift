"""Launch modes (one tab or one card only), the option parsing and the headless script runner (``python -m app --run``). The runner is tried in real
subprocesses; the window modes against a simulated context. Simulated sources only: nothing here touches an instrument."""
import os
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

pytest.importorskip("PyQt6")

from ui_harness import get_app, make_ctx  # noqa: E402
from app import launch, main  # noqa: E402
from app.devices.specs import KIND_SCOPE, SourceSpec  # noqa: E402
from app.ui.main_window import MainWindow  # noqa: E402
from app.ui.workspace import PANEL_TYPES, PRESETS  # noqa: E402

ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def app():
    return get_app()


def parse(*argv):
    return main.parse_args(list(argv))


# ================================================================================================= the options
def test_settings_are_read_as_json_and_else_as_text():
    got = launch.parse_settings(["channel=CH2", "bit_rate=1e6", "ui_span=3", "pinned=true", 'keys=["a","b"]', "title=Eye of CH1", "x=null"])
    assert got == {"channel": "CH2", "bit_rate": 1e6, "ui_span": 3, "pinned": True, "keys": ["a", "b"], "title": "Eye of CH1", "x": None}
    assert launch.parse_settings(None) == {} and launch.parse_settings(["a=b=c"]) == {"a": "b=c"}
    for bad in ("novalue", "=x"):
        with pytest.raises(ValueError, match="KEY=VALUE"):
            launch.parse_settings([bad])


def test_the_options_that_cannot_go_together_are_named():
    assert launch.problems(parse()) == [] and launch.problems(parse("--panel", "eye", "--set", "channel=CH2", "--device", "X")) == []
    assert launch.problems(parse("--tab", "scope", "--sidebar")) == [] and launch.problems(parse("--timeout", "5", "--run", "x.py", "a", "b")) == []
    cases = (
        (("--tab", "scope", "--panel", "eye"), "--tab and --panel cannot be used together"),
        (("--set", "a=1"), "--set sets the options of the card of --panel"),
        (("--sidebar",), "--sidebar shows the device list in a --tab or --panel window"),
        (("--tab", "scope", "--run", "x.py"), "--run has no window"),
        (("--panel", "eye", "--run", "x.py"), "--run has no window"),
        (("--web", "--run", "x.py"), "--run has no window"),
        (("--timeout", "0", "--run", "x.py"), "--timeout is a number of seconds above 0"),
        (("--timeout", "5"), "--timeout belongs to --run"),
    )
    for argv, text in cases:
        assert any(text in line for line in launch.problems(parse(*argv))), (argv, launch.problems(parse(*argv)))


def test_the_arguments_after_the_script_belong_to_the_script():
    assert parse("--run=s.py", "--simulate").script_args == ["--simulate"] and parse("--run=s.py").run == "s.py"
    a = parse("--simulate", "--run", "s.py", "--simulate", "-x", "two words")                  # (what follows the script is not ours)
    assert a.run == "s.py" and a.simulate and a.script_args == ["--simulate", "-x", "two words"]
    assert parse("--run", "s.py", "--timeout", "3").script_args == ["--timeout", "3"]
    b = parse("--timeout", "3", "--run", "s.py")
    assert b.timeout == 3.0 and b.script_args == []


def test_a_device_is_found_by_name_or_id_or_a_case_insensitive_name(tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=2, n_uart=1, connect=False)
    ids = {s.name: s.id for s in ctx.manager.specs.values()}
    assert launch.find_device(ctx.manager.specs, "PPK A").id == ids["PPK A"]
    assert launch.find_device(ctx.manager.specs, ids["UART A"]).name == "UART A"
    assert launch.find_device(ctx.manager.specs, "ppk b").name == "PPK B"
    assert launch.find_device(ctx.manager.specs, "nothing") is None
    ctx.shutdown()


# ================================================================================================= a window with one tab or one card
@pytest.fixture
def window(app, tmp_path):
    ctx = make_ctx(tmp_path, n_ppk=0, n_uart=0, connect=False)
    sid = ctx.manager.add(SourceSpec.new(KIND_SCOPE, "Sim Scope", simulated=True)).id
    ctx.sources_changed.emit()
    win = MainWindow(ctx, restore_workspace=False, start_blank=True)
    yield ctx, win, sid
    win.close()
    ctx.shutdown()


def test_a_blank_window_has_no_tabs_until_a_focus_is_chosen(app, window):
    ctx, win, sid = window
    assert win.tabs.count() == 0


def test_one_card_fills_the_window_and_nothing_else_is_shown(app, window):
    ctx, win, sid = window
    ctx.set_focus_source(sid)
    tab = win.show_focus(panel="eye", config={"channel": "CH2", "bit_rate": 2000})
    win.show()
    assert win.tabs.count() == 1 and [p.panel_type for p in tab.panels()] == ["eye"] and win.tabs.currentWidget() is tab
    card = tab.panels()[0]
    assert card.opts["channel"] == "CH2" and card.opts["bit_rate"] == 2000.0 and card.ref == ("live", sid)      # (the card follows the focused device)
    assert win.tabs.tabBar().isHidden() and not win.sources_dock.isVisible() and win.windowTitle().endswith("Eye Diagram")
    with pytest.raises(ValueError, match="unknown card type 'nonsense'; the types are power_chart"):
        win.show_focus(panel="nonsense")
    with pytest.raises(KeyError):
        win.show_focus(panel="eye", config={"channel": "CH1"}) and card.set_option("colour", 1)


def test_the_sidebar_stays_when_it_is_asked_for_and_an_old_card_name_still_works(app, window):
    ctx, win, sid = window
    tab = win.show_focus(panel="w_gauge", sidebar=True)
    win.show()
    assert win.sources_dock.isVisible() and win.tabs.tabBar().isHidden() and [p.panel_type for p in tab.panels()] == ["w_gauge"]
    tab = win.show_focus(panel="voltage")                                                       # (the old name of the Sweep card)
    assert [p.panel_type for p in tab.panels()] == ["sweep"] and not win.sources_dock.isVisible()


def test_a_ready_made_tab_is_the_only_one(app, window):
    ctx, win, sid = window
    ctx.set_focus_source(sid)
    tab = win.show_focus(tab="scope")
    assert win.tabs.count() == 1 and tab.preset == "scope" and win.tabs.tabBar().isHidden() and tab.panels()
    assert "scope" in [p.panel_type for p in tab.panels()] and not win.sources_dock.isVisible()
    tab = win.show_focus(tab="widgets")
    assert win.tabs.count() == 1 and tab.preset == "widgets" and len(tab.panels()) > 3
    with pytest.raises(ValueError, match="no tab 'nonsense'; the ready-made tabs are dashboard"):
        win.show_focus(tab="nonsense")


def test_a_tab_of_the_saved_layout_is_found_by_name_and_the_others_are_closed(app, window):
    ctx, win, sid = window
    win.show_focus(panel="w_readout")                                                           # (a layout with two tabs, saved in the settings)
    win.tabs.new_tab("Mine", preset="empty")
    win.tabs.new_tab("Other", preset="empty")
    ctx.settings.data["workspace"] = win.tabs.state()
    tab = win.show_focus(tab="mine")
    assert win.tabs.count() == 1 and tab.name == "Mine" and win.tabs.tabBar().isHidden()
    with pytest.raises(ValueError, match="the saved layout has 'Digital Readout', 'Mine', 'Other'"):
        win.show_focus(tab="missing")


def test_every_ready_made_tab_and_card_type_can_be_the_focus(app, window):
    ctx, win, sid = window
    for key in PRESETS:
        if key == "scripts":                                                                    # (it asks before it is closed again: not here)
            continue
        win.show_focus(tab=key)
        assert win.tabs.count() == 1
    for key in PANEL_TYPES:
        if key in ("scripts",):
            continue
        tab = win.show_focus(panel=key)
        assert win.tabs.count() == 1 and len(tab.panels()) == 1
    win.show_focus(panel="scripts")
    assert win.tabs.count() == 1


# ================================================================================================= the headless runner
def run_app(tmp_path, script_text, *script_args, opts=(), name="script.py", timeout=120):
    script = tmp_path / name
    script.write_text(textwrap.dedent(script_text), encoding="utf-8")
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), *opts, "--run", str(script), *script_args],
                       cwd=str(ROOT), env=env, capture_output=True, text=True, timeout=timeout)
    return p


def test_a_script_runs_without_a_window_gets_its_arguments_and_ends_with_exit_code_0(tmp_path):
    p = run_app(tmp_path, """
        import ampersift as ap
        print("args", ap.args()[1:])
        print("script", ap.script_dir() != "", ap.args()[0].endswith("script.py"))
        ap.log("hello from the runner")
    """, "one", "two words", "--simulate")                                  # (even something that looks like an option goes to the script)
    assert p.returncode == 0, p.stderr
    assert "args ['one', 'two words', '--simulate']" in p.stdout and "script True True" in p.stdout and "hello from the runner" in p.stdout
    assert "devices" not in p.stdout and p.stderr.strip() == ""


def test_simulate_adds_the_demo_sources_a_script_can_use(tmp_path):
    p = run_app(tmp_path, """
        import ampersift as ap
        print(sorted(d.name for d in ap.devices()))
        print("mean", ap.ppk2("Sim PPK A").stats(seconds=1)["mean"] > 0)
    """, opts=("--simulate",))
    assert p.returncode == 0, p.stderr
    assert "['Sim PPK A', 'Sim PPK B', 'Sim UART A', 'Sim UART B']" in p.stdout and "mean True" in p.stdout


def test_a_script_that_raises_prints_its_traceback_and_ends_with_exit_code_1(tmp_path):
    p = run_app(tmp_path, """
        import ampersift as ap
        print("before")
        raise RuntimeError("boom")
    """)
    assert p.returncode == 1 and "before" in p.stdout
    assert "Traceback" in p.stderr and 'script.py", line 4' in p.stderr and "RuntimeError: boom" in p.stderr


def test_a_timeout_stops_the_script_and_ends_with_exit_code_124(tmp_path):
    p = run_app(tmp_path, """
        import ampersift as ap
        print("started", flush=True)
        while True:
            ap.sleep(0.1)
    """, opts=("--timeout", "2"))
    assert p.returncode == 124 and "started" in p.stdout and "--timeout of 2 s reached" in p.stderr


def test_the_window_calls_say_there_is_no_window_and_the_run_fails(tmp_path):
    p = run_app(tmp_path, """
        import ampersift as ap
        ap.workspace.tabs()
    """)
    assert p.returncode == 1 and "There is no application window" in p.stderr


def test_a_script_that_exits_by_itself_with_a_code_ends_the_run_normally(tmp_path):
    p = run_app(tmp_path, """
        import sys
        print("done early")
        sys.exit(0)
    """)
    assert p.returncode == 0 and "done early" in p.stdout


def test_a_missing_or_broken_script_and_bad_options_end_with_exit_code_2(tmp_path):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")

    def code(*argv):
        return subprocess.run([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), *argv], cwd=str(ROOT), env=env,
                              capture_output=True, text=True, timeout=120)
    missing = code("--run", str(tmp_path / "nothing.py"))
    assert missing.returncode == 2 and "cannot read the script" in missing.stderr
    broken = tmp_path / "broken.py"
    broken.write_text("def f(:\n    pass\n", encoding="utf-8")
    p = code("--run", str(broken))
    assert p.returncode == 2 and "line 1" in p.stderr
    p = code("--tab", "scope", "--run", str(broken))
    assert p.returncode == 2 and "--run has no window" in p.stderr
    p = code("--tab", "scope", "--panel", "eye")
    assert p.returncode == 2 and "cannot be used together" in p.stderr
    p = code("--panel", "eye", "--set", "oops")
    assert p.returncode == 2 and "KEY=VALUE" in p.stderr
    p = code("--panel", "eye", "--device", "no such device")
    assert p.returncode == 2 and "no source called 'no such device'" in p.stderr


def test_list_prints_the_tabs_the_cards_and_the_saved_sources(tmp_path):
    env = dict(os.environ, PYTHONIOENCODING="utf-8")
    p = subprocess.run([sys.executable, "-m", "app", "--config-dir", str(tmp_path / "cfg"), "--list"], cwd=str(ROOT), env=env, capture_output=True,
                       text=True, timeout=120)
    assert p.returncode == 0 and "Tabs (--tab):" in p.stdout and "scope" in p.stdout and "Cards (--panel):" in p.stdout
    assert "eye            Eye Diagram" in p.stdout and "Saved sources (--device):" in p.stdout and "(none)" in p.stdout
