# Vendored Otii drivers

These files are copied from the **otii-native** reference toolkit and kept as
close to upstream as possible.  The adapter that turns them into Ampersift
transports is `app/devices/otii_direct.py`.  A few local fixes are marked with
`# ampersift:` in the source:

| File | Change |
|---|---|
| `core.py` | `_dispatch` logs binary frames without json-dumping them (upstream raised on the `samples_view_binary` payload) |
| `core.py` | `device_add` / `add_measurements` / `start` / `stop` wait for the real condition (device visible, measurement in the project, recording range published, recording stopped) instead of burning upstream's fixed `wait_state` / `_wait_project` sleeps; a core connect drops from ~10 s to ~1 s |

| File | Upstream | Purpose |
|---|---|---|
| `arc_serial.py` | `otii-native/python/otii_arc.py` | Otii 2 Arc serial text protocol (direct USB CDC) |
| `core.py` | `otii-native/python/otii3/core.py` | Otii 3 console client for `otii_core.exe` (console JSON over TCP) |
| `ARC_PROTOCOL.md` | `otii-native/python/ARC_PROTOCOL.md` | Otii 2 wire protocol reference |
| `OTII3_PROTOCOL.md` | `otii-native/python/OTII3_PROTOCOL.md` | Otii 3 console / server protocol reference |

## Generation coverage

* **Otii 2 / ArcText** (hardware 1.0-1.3, firmware 1.1.x): driven directly over
  USB with `arc_serial.Arc`.
* **Otii 3** (firmware 3.x, Arc / Ace): driven through `otii_core.exe`, which
  owns the device's unpublished binary USB packet transport.  The core runs
  headless (`--simulators`, `--project`, `--listen-port`) and neither needs the
  desktop application nor an Automation Toolbox licence for the verbs used here.

## Why not direct USB for Otii 3?

The Arc/Ace USB link in the Otii 3 generation is a binary packet transport
(version/feature-bits handshake, checksums, transaction-id matching) that
Qoitech has not published; `OTII3_PROTOCOL.md` documents only the console layer
`otii_core.exe` presents above it.  `core.py` is therefore the native path, and
it still yields a full-rate sample train: `app/devices/otii_direct.py` binds a
`samples` data view (`session show_only` + `dataview … samples`) and keeps
sliding a `viewport fixed` window (a 200 ms span, requested every 10 ms) over
the recording, decoding the resulting `samples_view_binary` frames.

## UART log

Both generations can also carry the **target's own UART output** into Ampersift's UART Logs panel; neither driver needed a change for it.

* **Otii 3**: the core enumerates a companion `type: "Uart"` device whose `rx` channel is a `log` measurement.  `CoreTransport` adds and arms
  it, makes it visible, re-binds the samples view and reads it with `logview` / `log_view` (`log_viewport follow` pushes new events).  The
  exact recipe and its ordering constraint are in `docs/protocols/qoitech-otii3-core.md`.
* **Otii 2**: the received-data framing is an **open item** (`ARC_PROTOCOL.md`); `ArcSerialTransport` enables the UART (`uart on`,
  `uartbaud`, `setch rx`) and decodes the `rx` group best-effort.  See `docs/protocols/qoitech-otii-arc-serial.md`.

## Updating

Re-copy the four files from a newer `otii-native` release, then run
`tests/test_otii_native.py`.
