## What and why

<!-- What does this change, and what problem does it solve? -->

## How it was verified

- [ ] `python -m pytest` (or the relevant subset: say which)
- [ ] Tried in the application (simulator: `python -m app --simulate`)
- [ ] Tried with real hardware (PPK2 / UART): <!-- which device, mode, firmware; or "not applicable" -->

<!-- Do not claim hardware behaviour that was not tested on hardware. -->

## Checklist

- [ ] New behaviour has a test
- [ ] A new feature is also exposed to scripting (`ampersift` module, `app/scripting/coverage.py`, `docs/SCRIPTING.md`, a test) - or not applicable
- [ ] README / `docs/` describe the current behaviour (no history or decision narrative)
- [ ] Comments explain the current code only
- [ ] Recording-format changes bump `format_version` and keep the reader for older versions (`docs/RECORDING_FORMAT.md`)
