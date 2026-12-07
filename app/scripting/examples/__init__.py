"""The sample scripts of the editor (Examples menu), in categories. Each one adds the simulated devices it needs, so it runs without hardware
(the read-only ones use your own device when the sidebar has one); ``tests/test_scripting.py`` runs every one of them and
``docs/SCRIPTING.md`` lists them. A category is a module with ``EXAMPLES`` (title -> source), ``UNTIL_STOPPED`` (the titles that run until
Stop is pressed) and ``NEEDS_WINDOW`` (the titles that use the application window, so they run from the Scripts tab only)."""
from __future__ import annotations

from typing import Dict, List

from . import bench, data, luxprobe, power, recipes, recording, scope, start, sweep, uart, ultrasonic, window

NEW_SCRIPT = '''import ampersift as ap

'''

_MODULES = (
    ("Getting started", start),
    ("PPK2 and Otii Arc", power),
    ("UART logs", uart),
    ("Oscilloscopes", scope),
    ("Supplies, meters, attenuator, chamber", bench),
    ("Sweeps", sweep),
    ("Recording and events", recording),
    ("Channels, data and export", data),
    ("Window", window),
    ("LuxProbe", luxprobe),
    ("Ultrasonic sensor", ultrasonic),
    ("Recipes", recipes),
)

#: category -> its titles, in menu order
CATEGORIES: Dict[str, List[str]] = {name: list(mod.EXAMPLES) for name, mod in _MODULES}
#: title -> source (titles are unique)
EXAMPLES: Dict[str, str] = {}
CATEGORY_OF: Dict[str, str] = {}
for _name, _mod in _MODULES:
    for _title, _source in _mod.EXAMPLES.items():
        if _title in EXAMPLES:
            raise ValueError(f"two examples are called {_title!r}")
        EXAMPLES[_title] = _source
        CATEGORY_OF[_title] = _name
UNTIL_STOPPED = frozenset().union(*(mod.UNTIL_STOPPED for _n, mod in _MODULES))
NEEDS_WINDOW = frozenset().union(*(mod.NEEDS_WINDOW for _n, mod in _MODULES))

__all__ = ["NEW_SCRIPT", "EXAMPLES", "CATEGORIES", "CATEGORY_OF", "UNTIL_STOPPED", "NEEDS_WINDOW"]
