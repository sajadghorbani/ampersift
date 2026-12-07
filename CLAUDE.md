# Notes for coding agents

Read [CONTRIBUTING.md](CONTRIBUTING.md) first (set-up, tests, guidelines) and [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) for the structure. Two rules are enforced by tests:
every new feature is also exposed to scripting ([docs/SCRIPTING.md](docs/SCRIPTING.md), `app/scripting/coverage.py`), and the documents describe the current behaviour.

## Menus of instruments

**One entry per kind of instrument, the model is chosen in its dialog.** The *Add source* menus (the sidebar's *Add* buttons and *Acquisition ▸ Add source*) list a kind once -
*Multimeter (OWON, Keithley)…*, *Power supply (OWON, Korad, East Tester)…*, *Oscilloscope (OWON, Hantek, Tektronix DPO4034)…*, *RF attenuator…*, *Function generator (UNI-T UTG932E)…*, *LuxProbe (camera)…* - and the settings dialog has a
*Model* box with every model of it. A new model is a new item of that box (`METER_MODELS` / `PSU_MODELS` / `SCOPE_MODELS` in `app/devices/specs.py`), never a new menu entry. Add the
brand to the entry's text in brackets. Both menus (`app/ui/sidebar.py: device_menu`, `app/ui/main_window.py`) and the tests that list them (`tests/test_sidebar_layout.py`,
`tests/test_instrument_ui.py`, `tests/test_models_ui.py`) change together.
