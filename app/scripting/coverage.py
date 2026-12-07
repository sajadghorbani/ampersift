"""Which ``ampersift`` call exposes which feature of the application.

The rule of the project (docs/SCRIPTING.md): every feature is also exposed to scripting, with documentation and a test. This file is
how that is kept: ``tests/test_scripting_coverage.py`` fails when a public method of ``SourceManager`` or ``AppContext``, a scope
command or a kind of source has no entry here, when an entry names a call that does not exist, or when ``docs/SCRIPTING.md`` does not
mention a public name. An entry is a dotted path into the ``ampersift`` module (``"Scope.run"``, ``"sweep.run"``), several of them in a
tuple, or a string starting with ``"internal:"`` / ``"not scripted:"`` and the reason - a decision a reviewer can see and question.
"""
from __future__ import annotations

from typing import Dict, Tuple, Union

Entry = Union[str, Tuple[str, ...]]

#: public methods of ``devices.manager.SourceManager``
MANAGER: Dict[str, Entry] = {
    "add": "add_device",
    "update_spec": "Device.configure",
    "remove": "Device.remove",
    "connect": "Device.connect",
    "disconnect": "Device.disconnect",
    "reconnect": "Device.reconnect",
    "connect_all": "connect_all",
    "disconnect_all": "disconnect_all",
    "is_active": "Device.connected",
    "snapshot": "Device.info",
    "set_rules": "rules.add",
    "set_source_voltage": ("PowerSource.set_voltage", "PowerSupply.set_voltage"),
    "set_dut_power": ("PowerSource.power", "PowerSupply.output"),
    "instrument_command": ("Meter.set_function", "Meter.set_speed", "Chamber.quit_error"),
    "instrument_state": ("PowerSupply.status", "Attenuator.status", "Chamber.status"),
    "set_attenuation": ("Attenuator.set", "Attenuator.set_all"),
    "set_attenuations": "Attenuator.set_many",
    "set_current_limit": "PowerSupply.set_current_limit",
    "set_chamber": ("Chamber.start", "Chamber.stop"),
    "set_funcgen": ("FuncGen.set", "FuncGen.output", "FuncGen.outputs_off"),
    "set_funcgen_system": ("FuncGen.system", "FuncGen.counter"),
    "reset_funcgen": "FuncGen.reset",
    "set_chamber_setpoint": "Chamber.set_setpoint",
    "scope_command": ("Scope.set", "Scope.run"),
    "scope_state": "Scope.status",
    "luxprobe_command": ("LuxProbe.set_profile", "LuxProbe.add_region", "LuxProbe.teach", "LuxProbe.set_controls"),
    "luxprobe_state": ("LuxProbe.status", "LuxProbe.properties"),
    "luxprobe_view": ("LuxProbe.frame", "LuxProbe.snapshot"),
    "shutdown": "internal: the application's own shutdown",
}

#: public methods of ``ui.context.AppContext``
CONTEXT: Dict[str, Entry] = {
    "session": "context", "stream": "context", "series": "context", "all_power_refs": "channels", "all_series_refs": "channels",
    "source_name": "Device.name", "source_color": "Device.color",
    "display_s": "internal: conversion between session time and the display's offset (ampersift times are session seconds)",
    "session_ns": "internal: conversion between session time and the display's offset (ampersift times are session seconds)",
    "add_session": "recording.open", "close_session": "recording.close",
    "start_recording": "recording.start", "recording_state": "recording.state",
    "set_rules": "rules.add",
    "set_display_paused": "workspace.pause_display", "set_live_window": "workspace.live_window",
    "set_display_factor": "workspace.downsample", "set_focus_source": "workspace.focus",
    "set_selection": "not scripted: the window a chart selects with the mouse; exports take explicit t0 / t1",
    "update_view_selection": "not scripted: the window a chart selects with the mouse; exports take explicit t0 / t1",
    "save_settings": "internal: done by the calls that change settings",
    "shutdown": "internal: the application's own shutdown",
}

#: the commands of ``SourceManager.scope_command`` (``devices.manager.SCOPE_COMMANDS``)
SCOPE_COMMANDS: Dict[str, Entry] = {
    "set_settings": ("Scope.set", "Scope.channel_settings", "Scope.timebase", "Scope.trigger"),
    "run": "Scope.run", "stop": "Scope.stop", "single": "Scope.single", "force": "Scope.force", "autoset": "Scope.autoset",
    "calibrate": "Scope.calibrate", "set_multi": ("Scope.multi", "Scope.reference_output"), "read_flash": "Scope.read_flash",
    "measure": "Scope.measure",
}

#: features that are not one method of the manager or the context
FEATURES: Dict[str, Entry] = {
    "sources of every kind (PPK2, Otii Arc, UART, multimeter, supply, attenuator, chamber, oscilloscope, function generator, LuxProbe)": ("add_device", "devices"),
    "function generator (UNI-T UTG932E): waveforms, modulation and sweep, outputs, limits, frequency counter, factory settings (the Function Generator card)": (
        "FuncGen.set", "FuncGen.channel", "FuncGen.output", "FuncGen.outputs_off", "FuncGen.system", "FuncGen.counter", "FuncGen.reset",
        "funcgen", "funcgen_settings"),
    "writing arbitrary waveforms into a function generator, reading its screen": "not scripted: the generator's file format for arbitrary waves is not in its programming manual and the screen dump is binary; planned",
    "LuxProbe: reading displays, lamps, dials, counters and clocks from a camera (properties, regions, teaching, pictures, decoders without a device)": (
        "LuxProbe.properties", "LuxProbe.add_region", "LuxProbe.teach", "LuxProbe.snapshot", "vision.analyse", "vision.decoders", "vision.model_info"),
    "LuxProbe panel: DEFINE mode (the four corners, drawing regions, choosing decoders) and RUN mode (the live overlay)": "not scripted: the panel's modes and its mouse tools are interactive; a script edits the same profile with set_corners / add_region / set_profile",
    "connecting devices from a script (on use, explicitly, strict mode)": ("auto_connect", "Device.connect", "connect_all"),
    "channels of every source and the numbers in UART lines": ("channels", "Channel.latest"),
    "sweep of a voltage, current limit, attenuation or temperature": ("sweep.targets", "sweep.run", "sweep.parse"),
    "recording, pausing, stopping, opening a recording": ("recording.start", "recording.stop", "recording.open"),
    "markers, annotations and the event list": ("marker", "annotate", "events", "wait_event"),
    "UART log: reading lines, waiting for a pattern": ("Uart.lines", "Uart.wait_for"),
    "UART event rules": ("rules.add", "rules.remove"),
    "capture rules (capture the scope when a channel leaves a window or an event happens)": ("captures.add", "captures.remove", "captures.fire", "captures.history"),
    "publishing the numbers to Prometheus (a scrape endpoint) and MQTT (--metrics, --mqtt)": ("publish.prometheus", "publish.mqtt", "publish.stop", "publish.all"),
    "unattended running: a recording that rolls over and prunes itself, reconnecting failed sources (--serve --record --reconnect)": (
        "unattended.record", "unattended.reconnect", "unattended.stop", "unattended.status"),
    "test results for CI (cases, measured values, JUnit XML / JSON, --run --report)": ("report.case", "report.metric", "report.cases", "report.write"),
    "oscilloscope automation: limit tests with pass / fail, measurement statistics, sweeps of a setting, logging (the Scope Limit Test card)": (
        "scopetest.check", "scopetest.stats", "scopetest.sweep", "scopetest.log", "scopetest.make_mask", "scopetest.mask_check",
        "scopetest.save_mask", "scopetest.load_mask", "scopetest.sequence", "scopetest.write_report"),
    "power states, energy per state, battery life, what-if and A / B comparison (the Power States card)": ("power.states", "power.battery_life", "power.what_if", "power.event_energy", "power.cycle", "power.battery_models",
                                                                                                        "power.battery_runtime",
                                                                                                        "power.compare"),
    "export: CSV of a source, the log, a scope frame, analysis JSON, a window as a recording": (
        "export.csv", "export.log", "export.frame", "export.analysis", "export.window_recording"),
    "statistics, peaks and sleep / active analysis of a PPK2 / Arc": ("PowerSource.stats", "PowerSource.peaks", "PowerSource.activity"),
    "oscilloscope frames and measurements": ("Scope.frame", "Scope.wait_frame", "Scope.measure"),
    "tabs, cards, ready-made layouts, pictures": ("workspace.open_tab", "workspace.add_panel", "workspace.screenshot"),
    "a tab as a window of its own (tab menu > Standalone)": "workspace.standalone",
    "moving a card to another tab (card menu > Move to tab)": "workspace.move_panel",
    "the window in the system tray (the header's tray button)": ("workspace.hide_to_tray", "workspace.show_window"),
    "a tab and its cards that a script finds again at its next run instead of adding them once more": ("workspace.tab", "workspace.panel"),
    "a tab's layout as a script, and placing cards by rectangles (tab menu > Export layout as script)": ("workspace.layout_script", "workspace.layout", "workspace.arrange"),
    "the arranged layout of a tab written back into the script that builds it (Scripts card > Layout > Save the tab's layout into this script)": ("workspace.layout_into", "workspace.layout_into_file"),
    "the window selected on a chart (Shift+drag) with its statistics, on every chart and plot card; the entries of a card's menu": (
        "workspace.select", "workspace.selection", "workspace.clear_selection", "workspace.card_menu", "workspace.Plot.select", "workspace.Plot.selection",
        "workspace.Plot.clear_selection", "Channel.stats_between"),
    "plots of data a script computes or captures (the Script Plot card)": ("workspace.plot", "workspace.Plot.line", "workspace.Plot.frame"),
    "numbers a script publishes as channels for the widget cards (gauges, readouts, plots ...)": ("signal", "Signal.set", "signals"),
    "eye diagrams of oscilloscope frames (the Eye Diagram card, ampersift.eye, scope.eye)": ("eye", "Eye.metrics", "Scope.eye", "workspace.eye",
                                                                                       "workspace.eye_metrics"),
    "eye mask test (the Mask menu of the Eye Diagram card)": ("Eye.mask_test", "workspace.eye"),
    "saved workspaces": ("workspace.save_layout", "workspace.load_layout"),
    "acquisition profiles": ("profiles.save", "profiles.load"),
    "the Scripts tab itself": "workspace.open_tab",
    "the first-run checklist (Help > Getting started)": "workspace.getting_started",
    "battery simulation (Battery Simulation tab)": "not scripted: running a simulation on a supply is the controller (reachable through context()); the models and the runtime estimate are ampersift.power",
    "automation buttons (the sidebar's shell commands)": "not scripted: a script can run commands with subprocess",
    "logic inputs D0-D7 of a PPK2, logic edge detection": "not scripted: planned (the samples carry them; PowerStream.iter_raw)",
    "compare windows, histograms, correlation": "not scripted: planned; the analysis modules are plain Python (app.analysis)",
    "importing external events (CSV, UDP)": "not scripted: planned; the importers are plain Python in app.analysis.external",
    "browser view (--web)": "not scripted: a startup option of the application",
}


def paths(entry: Entry):
    """The dotted paths an entry names (none for a waiver)."""
    if isinstance(entry, str):
        return [] if is_waiver(entry) else [entry]
    return list(entry)


def is_waiver(entry: Entry) -> bool:
    return isinstance(entry, str) and entry.startswith(("internal:", "not scripted:"))


def resolve(module, path: str):
    """The object ``path`` names inside the ``ampersift`` module (``"Scope.run"``, ``"sweep.run"``); ``AttributeError`` when absent."""
    obj = module
    for part in path.split("."):
        obj = getattr(obj, part)
    return obj
