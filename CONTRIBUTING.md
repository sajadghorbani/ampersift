# Contributing

## Set up

```bash
pip install -r requirements.txt
python -m app --simulate          # the application with simulated PPK2s and UARTs - no hardware needed
```

## Tests

```bash
python -m pytest                                  # the full suite (~20 min; memory and UI tests run real-time simulations)
python -m pytest tests/test_analysis.py           # a fast subset
python -m pytest tests/test_scripting.py tests/test_scripting_ui.py tests/test_scripting_coverage.py   # scripting
```

`python -m pyflakes app tests tools` must report nothing (CI runs it).

Set `QT_QPA_PLATFORM=offscreen` on machines without a display. The suite needs no hardware. Hardware checks are separate
scripts (`tools/hw_validate.py`, `tools/hw_app_check.py`, `tools/hw_ui_check.py`); see `docs/HARDWARE_VALIDATION.md` for what
they cover.

## Layout

`app/core`, `app/devices`, `app/storage`, `app/analysis` and `app/config` do not import Qt and are tested without a display;
`app/ui` (PyQt6 + pyqtgraph) reads from them through bounded queries; `app/web` is the browser view. The structure, data flow
and extension points are in [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md); the on-disk format is in
[docs/RECORDING_FORMAT.md](docs/RECORDING_FORMAT.md).

## Guidelines

* **Hardware claims**: say what was tested on which device. Anything not run on real hardware is described as covered by
  simulation and unit tests only.
* **Docs and comments describe the current implementation.** No change history, no "was / now / no longer", no decision
  narrative - the pull request carries that. A comment explains a non-obvious constraint of the code as it is.
* New behaviour has a test; a bug fix has a test that fails without it.
* **Scripting**: every new feature must also be exposed to scripting - through the `ampersift` module (`app/scripting/`), with documentation
  in [docs/SCRIPTING.md](docs/SCRIPTING.md), an entry in `app/scripting/coverage.py` and a test in `tests/test_scripting*.py`. A new device,
  `SourceManager` / `AppContext` method, scope command or setting is not done until a script can use it;
  `tests/test_scripting_coverage.py` fails until it is covered or waived with a reason.
* UI: explanations belong in tooltips, not in permanent text blocks; dialogs and cards must not clip or overflow at their
  minimum size. The *Add source* menus have one entry per kind of instrument and the model is chosen in its dialog (see [CLAUDE.md](CLAUDE.md)).
* Recording format changes bump `format_version` and keep a reader for the older versions.
* Keep `README.md`, `docs/` and `--help` in step with the behaviour you change.

## Pull requests

Describe what changes and why, how you verified it (tests, simulator, real hardware) and use the pull-request template.
Releases are made by pushing a tag `vX.Y.Z` equal to `app.__version__`: the release workflow builds `Ampersift.exe`.
