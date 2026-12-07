"""Scripting: Python scripts that run inside the application and drive it through ``import ampersift``.

* ``runtime`` - the thread a script runs on, its stop token, its output, the ``Host`` it acts on (Qt-free);
* ``api`` and the modules it gathers (``devices``, ``channels``, ``events``, ``sweep``, ``recording``, ``export``, ``workspace``) - the
  ``ampersift`` module, a thin stable facade over ``SourceManager``, ``AppContext`` and the storage layer (Qt-free: the GUI is reached
  only through ``Host.call_gui``);
* ``host`` - the Qt side of the ``Host``: it marshals calls onto the GUI thread and finds the main window;
* ``coverage`` - which facade call covers which feature (a test fails when a feature has none);
* ``examples`` - the sample scripts of the editor.

Rule for contributors (docs/SCRIPTING.md): every feature of the application is also exposed to scripting, with documentation and a test.
"""
from __future__ import annotations

API_VERSION = "1.0"

__all__ = ["API_VERSION", "install_module"]


def install_module():
    """Make ``import ampersift`` (and ``ampersift.<submodule>``) resolve to the facade; returns the module. Idempotent."""
    import sys
    from . import api
    for name in api.SUBMODULES:
        sys.modules.setdefault(f"ampersift.{name}", getattr(api, name))
    sys.modules["ampersift"] = api
    return api
