# Qoitech Otii 3 Arc / Ace through `otii_core.exe`

The *Native - Otii 3 core* connection drives an **Otii 3**-generation Arc / Ace (firmware 3.x) without the Otii desktop application.
Qoitech's own headless console **`otii_core.exe`** owns the device's unpublished binary USB packet transport and exposes a line-based
**console JSON** protocol over TCP; this application speaks that protocol through the vendored client.

**Modules:** `devices/otii_direct.py: CoreTransport` (the transport), `devices/otii_native/core.py` (the vendored console client) and
`devices/otii_native/OTII3_PROTOCOL.md` (the full wire reference). The adapter is the only place that knows the worker's interface;
`core.py` is kept as close to upstream as possible.

## Why not direct USB?

In the Otii 3 generation the Arc / Ace USB link is a **binary packet transport** (version / feature-bits handshake, checksums,
transaction-id matching) that Qoitech has not published; only the console layer above it (what `otii_core.exe`, the desktop UI and the
bundled `otii_server.exe` speak) is documented by observation. The core is therefore the native path for fw 3.x, and its console does
expose the recorded sample train (see *Live samples* below). The Otii 2 generation, whose serial protocol **is** known, is driven directly instead
(see [qoitech-otii-arc-serial.md](qoitech-otii-arc-serial.md)).

## How the core is started

`devices/otii_native/core.py: launch_core` starts one process per connection:

```text
otii_core.exe --init save --project <dir> --listen-port <free> --listen-addr 127.0.0.1 [--simulators n] --disable-undo-redo
```

* The executable is found by `devices/otii_direct.py: find_core_exe`: the source's *otii_core.exe* field, then the `OTII_CORE_EXE`
  environment variable, then the vendored driver's own hints / the usual install locations
  (`C:\Program Files\Qoitech\Otii 3\resources\otii_core.exe`, ...). It is part of every Otii 3 installation.
* A **fresh temporary project folder** is used per connection unless the source sets one; `--init save` restores project state across
  runs, and `--simulators n` can add the core's own simulators. The default project path deliberately **does not exist yet**, because
  `--init save` only creates a project for a directory that is missing: pointed at an existing empty directory the core answers
  *"missing versions dir / incomplete/corrupt project directory"* and never starts listening. The core's stdout is drained to a
  `console.log` next to it (an undrained pipe eventually stalls the core), and both paths are shown in the device's Info tab.
* No desktop application and no *Automation Toolbox* licence are needed for the verbs used here.

## Console verbs used

The client (see `OTII3_PROTOCOL.md` for the complete set) opens with the renderer's handshake (`version`, `session listen state|monitor|
alerts`, `monitor rate`, `session binary`, the two selections, `viewport auto`) and then:

| Step | Verbs |
|---|---|
| pick a device | reads the `devices` broadcast; `device add <hw_id>` |
| set the supply | `device <id> set_float mainvolt <V>`, `set_float maxcur <A>`, `set_bool highrange on\|off`, optionally `set_bool main on` |
| measurement | `measurement add <id> <channel> attributes: measurement.visible <bool>`, `measurement <id> arm`, `measurement <id> set_sample_rate <Hz>` |
| recording | `recording start attributes: recording.colorIndex <n> recording.name "<name>" recording.visible true` |
| live samples | `session show_only <rec> <meas>`, `dataview <rec> <meas> samples`, then a moving `viewport fixed <from_us> <to_us>` |
| control later | the same `device <id> set_*` verbs |

Commands may be prefixed `transaction <n> ` when an acknowledgement is needed (`transaction_done` / `transaction_failed`).

### Connect latency

A connect is a handful of transactions (`device add`, the `device <id> set_*` properties, `measurement add` ×2 with the
power companion, `arm`, `set_sample_rate`, `recording start`), each acknowledged in a few tens of milliseconds. The
vendored client used to follow several of them with a fixed `wait_state` / `_wait_project` sleep (up to 3 s after
`device add`, 2.5 s per measurement, 1 s after `recording start`) for a `state_complete` the core does **not** emit for
those verbs, so the setup burned ~10 s. It now waits for the concrete condition instead - the device is visible, the new
measurement is listed in the project, the recording's range is published, the recording reports stopped - and a connect
takes **~1.3 s**, with the first samples ~0.15 s later. These changes are marked `# ampersift:` in
`devices/otii_native/core.py`.

## Live samples

The core is a *renderer*: against the whole recording it pushes a decimated `minmax_view` for the screen, so viewing "everything"
(`viewport auto`) gives only a coarse, rarely updated trace. The exact sample train is read the way the Otii 3 renderer reads statistics:

1. `session show_only <rec> <meas>` — create/advertise the view for this measurement (it hides the other channels).
2. `dataview <rec> <meas> samples` — bind a *samples* data view to that recording/measurement pair. (`dataview` needs the recording id
   it was created for; a selection name or an unknown pair answers *"could not find data view"*.)
3. `viewport fixed <from_us> <to_us>` — ask for a range; the core answers with one `samples_view` / `samples_view_binary` message holding
   **every** sample of that range.

`CoreTransport` keeps the window moving and harvests the frames. It asks for `_received_us` .. `_received_us + 200 ms` (never gating on
the outline's `range.to`, which the core only refreshes every ~100 ms) at most every 10 ms: the core returns just the samples the
recording actually holds, so a window reaching past the end simply yields the new samples and the feed is as fine as the request rate
(~90 updates/s, a steady ~12 ms cadence, against ~5 updates/s when gated on the outline end). `OtiiWorker._pump` polls a
`transport.idle_wait_s` (2 ms on the native paths) when a poll comes back empty, instead of the application path's 200 ms period.
The binary form is a JSON header followed by a
**little-endian Float32** payload (`{"data":{"position":µs,"sample_rate":Hz,"size":bytes}}`) in **SI amperes** — note `size` is the
payload's **byte** length (4× the sample count), not the sample count. The transport converts to microamperes (× 1e6), de-duplicates by
sample index (`idx0 = round(position·1e-6·rate)`) so a superseded or repeated window cannot repeat samples, and advances the window by the samples
actually received (never by the requested span end, which the core may drop when a newer window supersedes it). `interval_s` follows the
payload's `sample_rate`, so it tracks the channel's real rate (an Arc's `mc` is 4000 S/s). Data recorded before the connection finished
setup is skipped. This is a real sample train, unlike the application (TCP) path which can only poll a recording.

## UART log

The Arc's UART (the target's own serial output, on the expansion header) is not a channel of the Arc itself: the core enumerates a
companion device of `type: "Uart"` next to it, and that device's `rx` channel is a measurement of `type: "log"`. `CoreTransport` attaches it
when the source's *Capture the target's UART log* option is on (`OtiiParams.uart_log`, default off; *Otii 2* / app paths differ — see the
serial protocol doc):

```text
device <uartId> set_int baudrate <n>                         # the companion UART's baud rate
device <arcId>  set_bool uart on                             # the Arc's UART passthrough
measurement add <uartId> rx attributes: measurement.visible false
measurement arm <rxId>                                        # a log measurement must be armed to be recorded
session show <rec> <rxId>                                     # make the log measurement visible
dataview <rec> <mcId> samples                                 # ... then re-bind the samples view (see below)
logview <rec> <rxId> pos <n> / limit <n>                      # the log view; answered with `log_view` frames
log_viewport follow                                           # ... and push new events as they are recorded
```

The received events arrive as

```json
{"type": "log_view", "data": {"source": {"measurement": "<rxId>", "recording": "<rec>"},
                              "events": [{"time": <µs>, "data": "<text>"}], "total": n, "pos": n, "limit": n}}
```

`time` is the event's position on the **recording** clock — the same base as the sample frames' `position` — so the transport hands
`(time_us, bytes)` to `OtiiWorker`, which anchors it on the session clock with the last sample frame it received
(`_sync_ns + (time_us - _sync_pos_us)`). Log lines therefore line up with the current trace exactly, not with their arrival time. A core
event holds exactly one line and is taken as that line's own time, with no back-dating by the line's wire time (a serial read is
back-dated, because its arrival stamp is the chunk's *last* byte): `OtiiWorker` passes `exact_first_ns=True` to the line assembler.
`log_viewport follow` pushes new events; a `logview … pos <next>` poll every `CORE_LOG_POLL_S` (250 ms) catches up if a push is missed.

**Order matters.** A *log* measurement is a view of its own: while it is the visible one the core downgrades the viewport to the decimated
`minmax_view`, and the exact `samples_view_binary` train stops (measured: 4000 Sa/s → 0). Making the log visible and *then* re-binding the
samples view (`session show <rx>` **before** `dataview <rec> <mc> samples`) gives both at once - the full-rate train keeps flowing and the
log is served (measured: 4.0 kSa/s, no errors). This ordering is deliberate in `_setup_uart_log`; do not "tidy" it back into
`session show_only <mc>`.

An `rx`-less installation (no UART accessory, or a device without one) is not an error: the connect succeeds and the Info tab reports
*no UART device*. The companion device is matched by `hw_id` first, so an Arc and its UART that share the USB serial are paired correctly.

## Safety

Connecting sets the supply voltage, current limit and range but never switches the output on unless the source's "switch the output on
when connecting" option is ticked (default off); the same holds for switching off when disconnecting. Disconnecting stops the recording,
closes the client and kills the core process.

## Status

Not tried against real Otii 3 hardware; exercised against the **real `otii_core.exe`** (3.0, shipped with the reference toolkit) driving
its built-in Arc / Simulator devices, and against a fake console in `tests/test_otii_native.py`. Measured with the real core: connect ~1.3 s,
first samples ~0.15 s later, ~3.8-4.0 kSa/s steady. Unverified against hardware: which
`supported_sample_rates` a real Arc reports, the real sample latency, and the behaviour of the core's project folder across runs.

The UART log path is verified as far as the simulator allows: the setup (companion device, `rx` measurement, order of the view verbs) and
the fact that the 4 kSa/s train keeps flowing with the log view bound were all exercised against the real `otii_core.exe`; its simulator
emits no UART traffic, so **the `log_view` harvest itself has not seen a real event**. The decode is written from the renderer's own handler
(`app.asar`), which is authoritative for the message shape.
