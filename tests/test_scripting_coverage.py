"""The rule of the project: every feature of the application is also exposed to scripting (the ``ampersift`` module), with documentation
and a test. This file keeps it: a public method of the source manager or the context, a scope command, a kind of source, a card type or
a public name of the module that is not covered, waived with a reason, or documented fails here - the message says what to do."""
import inspect
import re
from pathlib import Path

import pytest

pytest.importorskip("PyQt6")

from app.devices.manager import SCOPE_COMMANDS, SourceManager  # noqa: E402
from app.devices.specs import KIND_LABELS, SCOPE_MODELS  # noqa: E402
from app.scripting import coverage, devices as sdev, install_module  # noqa: E402
from app.ui.context import AppContext  # noqa: E402

ap = install_module()
ROOT = Path(__file__).resolve().parent.parent
DOCS = (ROOT / "docs" / "SCRIPTING.md").read_text(encoding="utf-8")
HOW = ("Every new feature must also be exposed to scripting: through the `ampersift` module (`app/scripting`), with documentation in "
       "docs/SCRIPTING.md, an entry in `app/scripting/coverage.py` and a test.")


def public_methods(cls):
    return sorted(n for n, v in vars(cls).items() if inspect.isfunction(v) and not n.startswith("_"))


def test_every_public_method_of_the_manager_and_the_context_is_scripted_or_waived():
    for cls, table in ((SourceManager, coverage.MANAGER), (AppContext, coverage.CONTEXT)):
        names = public_methods(cls)
        missing = [n for n in names if n not in table]
        assert not missing, f"{cls.__name__}.{missing[0]} has no entry in scripting/coverage.py. {HOW}"
        stale = [n for n in table if n not in names]
        assert not stale, f"scripting/coverage.py names {cls.__name__}.{stale[0]}, which does not exist (any more)"


def test_every_scope_command_is_scripted():
    missing = [c for c in SCOPE_COMMANDS if c not in coverage.SCOPE_COMMANDS]
    assert not missing, f"the scope command {missing[0]!r} has no entry in scripting/coverage.py. {HOW}"
    assert not [c for c in coverage.SCOPE_COMMANDS if c not in SCOPE_COMMANDS]


def test_every_kind_of_source_has_a_device_class_and_every_scope_model_can_be_added():
    assert set(sdev.CLASS_FOR_KIND) == set(KIND_LABELS), f"a kind of source without a class in scripting/devices.py. {HOW}"
    for kind in KIND_LABELS:
        assert sdev.PARAMS_CLASS[kind] and sdev.DEFAULT_NAMES[kind], f"{kind}: scripting/devices.py needs its settings class and default name"
    for cls in set(sdev.CLASS_FOR_KIND.values()):
        assert getattr(ap, cls.__name__) is cls, f"{cls.__name__} is not exported by ampersift"
    assert len(SCOPE_MODELS) >= 5


def test_every_device_method_decides_whether_it_connects_the_device():
    classes = (sdev.Device, sdev.PowerSource, sdev.Uart, sdev.Meter, sdev.PowerSupply, sdev.Attenuator, sdev.Chamber, sdev.Scope, sdev.LuxProbe)
    seen = set()
    for cls in classes:
        for name, member in inspect.getmembers(cls, inspect.isfunction):
            if name.startswith("_"):
                continue
            q = member.__qualname__
            seen.add(q)
            connects = bool(getattr(member, "_needs_connection", False))
            assert connects or q in sdev.NEVER_CONNECTS or q in sdev.DELEGATES, (
                f"{q} does not say whether it connects the device: decorate it with @needs_connection (it needs the device running), or "
                f"add it to NEVER_CONNECTS (it looks at what is known / saves settings) or DELEGATES (it calls one that does) in "
                f"scripting/devices.py, and describe it in the Connections section of docs/SCRIPTING.md")
            assert not (connects and (q in sdev.NEVER_CONNECTS or q in sdev.DELEGATES)), f"{q} is listed twice"
    stale = [q for q in set(sdev.NEVER_CONNECTS) | set(sdev.DELEGATES) if q not in seen]
    assert not stale, f"scripting/devices.py lists {stale[0]}, which is not a public method (any more)"
    assert "needs_connection" in DOCS and "Connections" in DOCS and "auto_connect" in DOCS


def test_every_entry_names_a_call_that_exists():
    for table in (coverage.MANAGER, coverage.CONTEXT, coverage.SCOPE_COMMANDS, coverage.FEATURES):
        for key, entry in table.items():
            if coverage.is_waiver(entry):
                assert len(entry.split(":", 1)[1].strip()) > 15, f"{key}: give the reason for the waiver"
                continue
            assert coverage.paths(entry), key
            for path in coverage.paths(entry):
                try:
                    obj = coverage.resolve(ap, path)
                except AttributeError:
                    pytest.fail(f"scripting/coverage.py: {key!r} names ampersift.{path}, which does not exist")
                assert callable(obj) or isinstance(obj, property), path


def _public_functions(mod):
    return sorted(n for n, v in vars(mod).items() if inspect.isfunction(v) and not n.startswith("_") and v.__module__ == mod.__name__)


def test_the_documentation_mentions_every_public_name():
    missing = []
    for name in ap.__all__:
        if name.startswith("__"):
            continue
        if not re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", DOCS):
            missing.append(name)
    for ns in ap.SUBMODULES:
        mod = getattr(ap, ns)
        for fn in _public_functions(mod):
            if f"{ns}.{fn}" not in DOCS:
                missing.append(f"{ns}.{fn}")
    for cls in (sdev.Device, sdev.PowerSource, sdev.Uart, sdev.Meter, sdev.PowerSupply, sdev.Attenuator, sdev.Chamber, sdev.Scope, sdev.LuxProbe, sdev.FuncGen,
                ap.Channel, ap.Signal, ap.Eye, ap.sweep.SweepRun, ap.workspace.Plot):
        for name, member in vars(cls).items():
            if name.startswith("_") or not (inspect.isfunction(member) or isinstance(member, property)):
                continue
            if not re.search(rf"(?<![\w]){re.escape(name)}(?![\w])", DOCS):
                missing.append(f"{cls.__name__}.{name}")
    assert not missing, f"docs/SCRIPTING.md does not mention {', '.join(missing)}. {HOW}"


def test_every_public_function_of_the_module_is_exported():
    undocumented = [n for n in _public_functions(ap) if n not in ap.__all__]
    assert not undocumented, f"ampersift has public functions that are not in __all__ (so not documented): {undocumented}"
    for name in ap.__all__:
        assert hasattr(ap, name), name


@pytest.mark.parametrize("path", ["docs/SCRIPTING.md", "docs/ARCHITECTURE.md", "CONTRIBUTING.md", "docs/WIDGETS.md", "docs/SWEEP.md",
                                  "docs/protocols/README.md", "README.md"])
def test_the_scripting_rule_is_stated_where_features_are_described(path):
    text = (ROOT / path).read_text(encoding="utf-8")
    assert "SCRIPTING.md" in text or path.endswith("SCRIPTING.md"), f"{path} does not link docs/SCRIPTING.md"
    if path != "README.md":
        assert re.search(r"exposed to scripting", text, re.I), f"{path} does not state the rule: {HOW}"


def test_the_rule_is_prominent_in_the_scripting_reference():
    head = DOCS[:2500]
    assert "exposed to scripting" in head and "coverage.py" in DOCS and "test" in head


def test_the_examples_are_categorised_listed_in_the_documentation_and_compile():
    from app.scripting.examples import CATEGORIES, CATEGORY_OF, EXAMPLES, NEEDS_WINDOW, UNTIL_STOPPED
    assert len(EXAMPLES) >= 60 and len(CATEGORIES) >= 8 and all(CATEGORIES.values())
    assert sorted(t for ts in CATEGORIES.values() for t in ts) == sorted(EXAMPLES) and set(CATEGORY_OF) == set(EXAMPLES)
    assert UNTIL_STOPPED <= set(EXAMPLES) and NEEDS_WINDOW <= set(EXAMPLES) and not UNTIL_STOPPED & NEEDS_WINDOW
    missing = [t for t in EXAMPLES if t not in DOCS]
    assert not missing, f"docs/SCRIPTING.md does not list the example {missing[0]!r} (its Examples table is made from the category modules)"
    for title, source in EXAMPLES.items():
        compile(source, title, "exec")
        assert source.startswith(("import ampersift as ap", "import ")) and "ampersift" in source and source.endswith("\n"), title
