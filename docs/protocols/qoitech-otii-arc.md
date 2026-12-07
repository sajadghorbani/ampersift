# Qoitech Otii Arc / Arc Pro

The Arc has no documented USB protocol of its own. It is driven by the **Otii desktop application** (or its command line), which runs a
TCP server (default `127.0.0.1:1905`); Qoitech's Python client `otii-tcp-client` (Python 3.10 or newer) talks to that server.
Scripting needs an *Automation Toolbox* licence reserved by the logged-in application. **Module:** `devices/otii.py: OtiiTransport`
(simulated: `SimOtii` / `SimArc`, which implement the same client calls in Python).

## Client calls used

| Step | Calls |
|---|---|
| connect | `OtiiClient().connect(host, port, try_for_seconds=5)`, then `get_devices(timeout=5, devicefilter=["Arc"])` (older clients: filter by `type`) |
| set up the Arc | `add_to_project()`, `set_main_voltage(V)`, `set_max_current(A)`, `set_range("low" \| "high")`, `enable_channel("mc", True)`, `set_channel_samplerate("mc", Sa/s)`, optionally `set_main(True)` |
| record | `get_active_project()`, `start_recording()`, `get_last_recording()` |
| read samples | `recording.get_channel_data_count(device_id, "mc")`, `recording.get_channel_data(device_id, "mc", index, count)` -> `{"values": [...], "interval": s}` |
| control | `set_main_voltage`, `set_main(bool)`, `set_max_current`, `set_range`; state: `get_main_voltage`, `get_max_current`, `get_main`, `get_range` |
| close | `stop_recording()`, optionally `set_main(False)`, leave the connection |

Range mapping: *auto* = Otii's `"low"` (automatic ranging), *high* = `"high"` (forced high range). Source range 0.5-5 V, current limit up to 5 A.

## How the data arrives

Otii does not stream samples to a script. The application starts a recording in the Otii project and polls the channel about five
times per second, fetching what was added since the last poll (at most 20 000 samples per request; values in amperes are converted to
µA). Consequences:

* samples arrive in bursts, and their position on the session clock is only as accurate as the polling interval plus Otii's own latency;
* the samples carry their own indices, so no loss is estimated from timing;
* **every connection leaves a recording in the Otii project**.

## Safety

Connecting never switches the output on unless the option "switch the output on when connecting" is ticked (default off); the same
holds for switching off when disconnecting. The first output-ON per device and session asks for confirmation.

## Other connections

The Arc can also be driven **directly over its serial port** (Otii 2 generation firmware), without the Otii application: the application
now offers this as the *Native - Otii Arc serial (direct USB)* connection, implemented by the vendored
`devices/otii_native/arc_serial.py` through `devices/otii_direct.py: ArcSerialTransport`. Its protocol is recorded in
[qoitech-otii-arc-serial.md](qoitech-otii-arc-serial.md).

An Otii 3-generation Arc / Ace is driven through Qoitech's headless `otii_core.exe` (the *Native - Otii 3 core* connection,
`devices/otii_direct.py: CoreTransport` on the vendored `devices/otii_native/core.py`); see
[qoitech-otii3-core.md](qoitech-otii3-core.md).

## Status

The application path was not tried against a real Arc or the Otii application; it was exercised against `SimOtii` and a stand-in for
the package (`tests/test_otii.py`). The native connections were exercised against a fake Arc serial driver and a fake `otii_core.exe`
(`tests/test_otii_native.py`). Unverified for the application path: that `get_last_recording()` returns the running recording right
after `start_recording()`, that the channel-data calls serve a recording that is still running, the real delivery latency, behaviour at
1000 / 2000 Sa/s and in high range, and what happens when the output is off.
