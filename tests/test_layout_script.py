"""A tab as a script: the cuts that give cards their places (pure), the script that is written, and a real tab arranged and exported."""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.scripting.layouts import arrange_keys, script_tab_name, store_layout, tab_script, unique_titles  # noqa: E402
from app.ui import arrangement  # noqa: E402

# the PGA460 tab: a wide plot over a row of four cards
ROWS = {"echo": (0.0, 0.0, 1.0, 0.6), "trend": (0.0, 0.6, 0.3, 0.4), "near1": (0.3, 0.6, 0.25, 0.2), "near2": (0.3, 0.8, 0.25, 0.2),
        "live": (0.55, 0.6, 0.45, 0.4)}


def test_a_wide_card_over_a_row_is_one_cut_then_columns():
    tree = arrangement.cut_tree(ROWS)
    assert tree[0] == "rows" and tree[1] == "echo" and tree[2][0] == "cols"
    assert sorted(arrangement.leaves(tree)) == sorted(ROWS) and arrangement.first_leaf(tree) == "echo"
    first = arrangement.splits(tree, ROWS)[0]
    assert first[0] == ["echo", "trend"] and first[1] == "rows" and first[2] == pytest.approx([0.6, 0.4])
    row = arrangement.splits(tree, ROWS)[1]                                                  # the four cards below: one row, set in one go
    assert row[0] == ["trend", "near1", "live"] and row[1] == "cols" and row[2] == pytest.approx([0.3 / 1.0, 0.25 / 1.0, 0.45 / 1.0])


def test_a_column_of_two_next_to_one_is_columns_then_rows():
    rects = {"a": (0, 0, 0.5, 1), "b": (0.5, 0, 0.5, 0.5), "c": (0.5, 0.5, 0.5, 0.5)}
    tree = arrangement.cut_tree(rects)
    assert tree == ("cols", "a", ("rows", "b", "c"))
    assert [s[1] for s in arrangement.splits(tree, rects)] == ["cols", "rows"]


def test_cards_with_gaps_and_cards_that_overlap_still_get_a_layout():
    gap = {"a": (0, 0, 0.49, 1), "b": (0.51, 0, 0.49, 1)}
    assert arrangement.cut_tree(gap) == ("cols", "a", "b")
    tabbed = {"a": (0, 0, 1, 1), "b": (0, 0, 1, 1), "c": (0, 0, 1, 1)}                        # tabbed docks: one cell, no cut
    assert sorted(arrangement.leaves(arrangement.cut_tree(tabbed))) == ["a", "b", "c"]
    with pytest.raises(ValueError):
        arrangement.cut_tree({})


def test_pixels_become_shares_of_the_area_the_cards_fill():
    shares = arrangement.to_shares({"a": (10, 20, 100, 50), "b": (110, 20, 100, 150)})
    assert shares == {"a": (0.0, 0.0, 0.5, 0.333), "b": (0.5, 0.0, 0.5, 1.0)}
    assert arrangement.to_shares({}) == {}


PANELS = [{"id": "script_plot-1", "type": "script_plot", "config": {"title": "Echo", "x_label": "distance (m)", "sync_group": "", "script_tag": "Echo"}},
          {"id": "w_readout-2", "type": "w_readout", "config": {"title": "Echo", "keys": ["Script · Near"], "window_s": 30, "weird key": 1}},
          {"id": "scripts-3", "type": "scripts", "config": {"title": "Scripts", "text": "print(1)"}},
          {"id": "w_gauge-4", "type": "w_gauge", "config": {"keys": [], "tab": "clash", "cb": object()}}]


def test_the_script_has_a_call_per_card_and_the_arrangement():
    rects = {"script_plot-1": (0, 0, 1, 0.6), "w_readout-2": (0, 0.6, 0.5, 0.4), "w_gauge-4": (0.5, 0.6, 0.5, 0.4)}
    text = tab_script("My tab", PANELS, rects, {"w_gauge": "Gauge"}, today="2026-11-05")
    compile(text, "exported", "exec")
    assert text.startswith('"""The tab \'My tab\': 3 cards, exported from Ampersift on 2026-11-05') and "TAB = 'My tab'" in text
    assert "add('script_plot', tab=tab, title='Echo', x_label='distance (m)', sync_group='')" in text
    assert "add('w_readout', tab=tab, title='Echo 2', keys=['Script · Near'], window_s=30, **{'weird key': 1})" in text
    assert "add('w_gauge', tab=tab, title='Gauge', keys=[], **{'tab': 'clash'})" in text and "# not exported (not plain data or too long): cb" in text
    assert "1 Scripts card" in text and "print(1)" not in text and "script_tag" not in text.split('"""')[2]
    assert "    'Echo': (0, 0, 1, 0.6)," in text and "    'Echo 2': (0, 0.6, 0.5, 0.4)," in text and "    'Gauge': (0.5, 0.6, 0.5, 0.4)," in text


def test_the_script_without_measurements_says_so_and_titles_are_unique():
    text = tab_script("T", PANELS[:2], None, {})
    compile(text, "exported", "exec")
    assert "\nap.workspace.arrange(tab, {" not in text and "no arrangement was written" in text
    assert unique_titles(PANELS[:2], {}) == ["Echo", "Echo 2"] and unique_titles([{"type": "w_live", "config": {}}], {"w_live": "All"}) == ["All"]


def test_a_long_call_is_wrapped_and_the_text_runs_through_python():
    panel = {"id": "x", "type": "w_plot", "config": {"title": "T", "keys": [f"Script · channel number {i}" for i in range(12)]}}
    text = tab_script("T", [panel], {"x": (0, 0, 1, 1)}, {})
    compile(text, "exported", "exec")
    assert "add('w_plot',\n    tab=tab,\n    title='T',\n    keys=[" in text and "\n)\n" in text


def test_the_scripts_card_keeps_its_place_in_the_arrangement_without_being_rebuilt():
    rects = {"script_plot-1": (0, 0, 1, 0.6), "w_readout-2": (0, 0.6, 0.3, 0.4), "scripts-3": (0.3, 0.6, 0.4, 0.4), "w_gauge-4": (0.7, 0.6, 0.3, 0.4)}
    text = tab_script("My tab", PANELS, rects, {"w_gauge": "Gauge"}, today="2026-11-05")
    compile(text, "exported", "exec")
    assert text.count("add(") == 3 and "scripts', tab=tab" not in text                      # (the Scripts card is not rebuilt: one call for each of the other three)
    assert "    'scripts': (0.3, 0.6, 0.4, 0.4)," in text and '\n}, missing="ignore")' in text
    plain = tab_script("My tab", PANELS, {k: v for k, v in rects.items() if k != "scripts-3"}, {"w_gauge": "Gauge"})
    assert "missing=" not in plain and "'scripts'" not in plain.split("ap.workspace.arrange")[1]



# ---- the layout of a script: the dict of its arrange call
SCRIPT = """import ampersift as ap
TAB = "Demo"                  # a tab
tab = ap.workspace.tab(TAB)
ap.workspace.arrange(tab, {
    "Plot": (0, 0, 1, 0.5),          # the top
    "Gauge ä": (0, 0.5, 0.5, 0.5),
    'scripts': (0.5, 0.5, 0.5, 0.5),
}, missing="ignore")
while True:
    ap.sleep(1)
"""
NEW = [("Plot", (0, 0, 0.4, 1)), ("Gauge ä", (0.4, 0, 0.6, 0.3333333)), ("scripts", (0.4, 0.3, 0.6, 0.7))]


def test_the_dict_of_the_arrange_call_is_replaced_and_the_rest_of_the_script_stays():
    new, how = store_layout(SCRIPT, NEW)
    assert how == "updated" and new.startswith(SCRIPT.split("ap.workspace.arrange")[0])
    assert new.endswith('}, missing="ignore")\nwhile True:\n    ap.sleep(1)\n')
    assert '    "Plot": (0, 0, 0.4, 1),\n    "Gauge ä": (0.4, 0, 0.6, 0.333),\n    "scripts": (0.4, 0.3, 0.6, 0.7),\n}' in new
    compile(new, "x", "exec")
    assert arrange_keys(new) == ["Plot", "Gauge ä", "scripts"] and "# the top" not in new
    again, _ = store_layout(new, NEW)
    assert again == new                                                         # writing the same layout again changes nothing


def test_a_script_keeps_the_quotes_and_the_indentation_it_has():
    single = "import ampersift as ap\nap.workspace.arrange(tab, {\n        'A': (0, 0, 1, 1),\n})\n"
    new, _ = store_layout(single, [("A", (0, 0, 0.5, 1)), ("B", (0.5, 0, 0.5, 1))])
    assert "{\n        'A': (0, 0, 0.5, 1),\n        'B': (0.5, 0, 0.5, 1),\n})" in new
    one_line = "import ampersift as ampy\nampy.workspace.arrange(tab, {'A': (0, 0, 1, 1)})\n"
    new, how = store_layout(one_line, [("A", (0, 0, 0.5, 1))])
    assert how == "updated" and "ampy.workspace.arrange(tab, {\n    'A': (0, 0, 0.5, 1),\n})\n" in new                     # (a one-line dict gets one line a card)
    compile(new, "x", "exec")
    keyword = "import ampersift as ap\nap.workspace.arrange(tab, layout={\n    'A': (0, 0, 1, 1),\n})\n"
    new, _ = store_layout(keyword, [("A", (0, 0, 0.5, 1))])
    assert "layout={\n    'A': (0, 0, 0.5, 1),\n})" in new


def test_a_script_without_an_arrange_call_gets_one_before_its_first_loop_or_at_the_end():
    loop = "import ampersift as ap\ntab = ap.workspace.tab('T')\nfor i in range(3):\n    ap.sleep(1)\n"
    new, how = store_layout(loop, [("A", (0, 0, 1, 1))])
    assert how == "added" and new.index("ap.workspace.arrange(tab, {") < new.index("for i in range") and 'missing="ignore")' in new
    compile(new, "x", "exec")
    plain = "import ampersift as ap\nprint(1)"
    new, _ = store_layout(plain, [("A", (0, 0, 1, 1))], "My tab")
    assert new.rstrip().endswith('missing="ignore")') and "ap.workspace.tab('My tab')" in new
    compile(new, "x", "exec")
    named, _ = store_layout("import ampersift as ap\nTAB = 'X'\n", [("A", (0, 0, 1, 1))])
    assert "ap.workspace.tab(TAB)" in named
    with pytest.raises(ValueError):
        store_layout(plain, [])


def test_the_tab_a_script_builds_and_the_cards_it_arranges_are_read_from_its_text():
    assert script_tab_name(SCRIPT) == "Demo"
    assert script_tab_name("import ampersift as ap\nt = ap.workspace.tab('Other')\n") == "Other"
    assert script_tab_name("TAB = ''\n") == "" and script_tab_name("print(1)\n") is None
    assert arrange_keys("print(1)\n") == [] and arrange_keys("import ampersift as ap\nap.workspace.arrange(t, layout)\n") == []
    assert arrange_keys("import ampersift as ap\nap.workspace.arrange(t, {k: (0, 0, 1, 1), 'B': (0, 0, 1, 1)})\n") == [None, "B"]
    with pytest.raises(ValueError, match="syntax error at line 1"):
        store_layout("def (:\n", [("A", (0, 0, 1, 1))])
