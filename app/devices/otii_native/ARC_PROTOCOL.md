# Otii Arc serial protocol — integration reference

*Companion driver: `otii_arc.py` (this directory) — self-contained, no
third-party runtime beyond `pyserial`; offline check:
`python -m otii_arc --self-test`.*

**Scope.** This document specifies the serial text protocol spoken by Otii
Arc hardware running the Otii 2 firmware generation (as shipped with
hardware 1.0–1.3; firmware 1.1.6 with hardware 1.3 in the reference build).
It covers the transport, every host→device command, the unsolicited data
streams, persistence semantics, and the session patterns used by the Otii 2
desktop application (the reference client for this protocol).

**Audience.** Integration partners implementing tools, test rigs and data
-collection front-ends on top of an Arc.

**Document status.** The command existence, framing and unit behaviour in
the tables below were confirmed against traffic captured from real hardware
(hardware 1.3, firmware 1.1.6) and against the reference desktop
application. Entries marked *inferred* are plausible but were not directly
exercised on hardware; unknown spelling/units are called out in the *open
items* section so they can be closed during integration testing.

## Transport and framing

* USB CDC, vendor VID `0x0FCE`, product PID `0xD1E6`; bulk OUT `0x02`
  (host→device), bulk IN `0x81` (device→host). On open: DTR, then DTR+RTS.
* 115200 8N1, as configured by the reference client.
* Text lines. Host→device lines end with bare `\n` (LF).
* Replies follow `<command>:ok[:<values>]` or `<command>:badarg`.
* Unsolicited device→host lines: `update:`, `m:`, `d:`, `alert:`.
* Longest accepted command line: `getmaxcmdlen:ok:255` — the driver enforces
  this limit.

## Command set

The reference client's Arc command set is complete and contiguous, including
several commands that device captures never exercised: `led`, `intres`,
`uart`, `uartbaud`, `writetx`, `writetxhex`, `calsense`, `setname`, `4wire`,
`download`, `reset`, and the `binary` chunk marker of the firmware-upgrade
sequence. All are listed below.

### Host → device commands

| Command | Argument(s) | Reply(s) | Status | Notes |
|---|---|---|---|---|
| `init` | — | `init:ok` | observed | start a session; sent first |
| `getuid` | — | `getuid:ok:<32 hex>` | observed | hex-encoded identity ASCII; unit-dependent |
| `getname` | — | `getname:ok:<name>` | observed | one unit answered `Arc1,3` — the trailing `,3` is unexplained |
| `setname` | `<name>` | `setname:ok` | reference client | not observed on hardware; exact format to be confirmed |
| `version` | — | `version:ok:<hw>:<fw>` | observed | `1.3:1.1.6`; known hardware revisions: 1.0/1.1/1.2/1.3/3.0 |
| `main` | `on`\|`off` | `main:ok` | observed | output switch; `start` is sent before `main on` |
| `getmain` | — | `getmain:ok:off` | observed | |
| `mainvolt` | `<mV>` | `mainvolt:ok` | observed | **millivolts** (`mainvolt 1870` → ~1872 read-back) |
| `getmainvolt` | — | `getmainvolt:ok:<mV>` | observed | persisted by `commit` |
| `setmaxcur` | `<n>` | `setmaxcur:ok` | inferred | unit presumably mA (values persisted verbatim) |
| `getmaxcur` | — | `getmaxcur:ok:<n>` | observed | same unit as `setmaxcur` |
| `range` | `low`\|`high` | `range:ok` | observed | `high` was set and undone before any stream; high-range stream not captured |
| `getreqrange` | — | `getreqrange:ok:low` | observed | relation to `range` not established |
| `expvolt` | `<mV>` | `expvolt:ok` | observed | expansion-pin voltage, mV |
| `getexpvolt` | — | `getexpvolt:ok:<mV>` | observed | |
| `adcres` | `<n>` | `adcres:ok` | observed | interpreted as sense resistor in µΩ (inferred) — the reference automation layer calls `set_adc_resistor(0.01)` (= 10 000 µΩ) while captures show 1000/20000 values; both fit µΩ-equivalents |
| `getadcres` | — | `getadcres:ok:<n>` | observed | persisted by `commit` |
| `intres` | `<n>` | `intres:ok` | reference client | second resistance-valued setter; no Arc getter; unit/meaning unknown |
| `srccurlimit` | `on`\|`off` | `srccurlimit:ok` | observed | a following `commit` answered `Nothing to commit` → not persisted |
| `getsrccurlimit` | — | `getsrccurlimit:ok:off` | observed | |
| `gpo1` / `gpo2` | `on`\|`off` | `gpoN:ok` | observed | expansion outputs |
| `getgpo1` / `getgpo2` | — | `...:ok:on\|off` | observed | |
| `enable5v` | `on`\|`off` | `enable5v:ok` | observed | auxiliary 5 V rail |
| `get5v` | — | `get5v:ok:on\|off` | observed | |
| `4wire` | `<state>` | `4wire:ok` | reference client | four-wire (Kelvin) mode; argument form not established (observed default: `get4wire:ok:disabled`) |
| `get4wire` | — | `get4wire:ok:disabled` | observed | |
| `uart` | `<state>` | `uart:ok` | reference client | UART passthrough enable; argument `on/off` is inferred; the reference layer calls `enable_uart(true)` before use |
| `uartbaud` | `<baud>` | `uartbaud:ok` | reference client | setter; observed default value 230400 via the getter |
| `getuartbaud` | — | `getuartbaud:ok:230400` | observed | |
| `writetx` | `<text>` | `writetx:ok` | reference client | UART TX payload as ASCII; length-limited by `getmaxcmdlen`, so the application chunks |
| `writetxhex` | `<hex>` | `writetxhex:ok` | reference client | same, hex-encoded |
| `setch` | `<ch>` | `setch:ok` | observed | include a channel in streams; not persisted by `commit` |
| `clrch` | `<ch>` | `clrch:ok` | observed | remove a channel from streams |
| `getchgain` | `<ch>` | `getchgain:ok:<gain>:<ch>` / `badarg` | observed | the reply echoes the channel |
| `getsupplylimits` | — | `getsupplylimits:ok:500:3750:4200` | observed | first two = observed calibration sweep bounds (500 .. 3748 mV) |
| `getoclimits` | — | `getoclimits:ok:1:5000` | observed | meaning not established |
| `getcaltime` | — | `getcaltime:ok:4000` | observed | meaning not established |
| `getcalstatus` | — | `getcalstatus:ok:<n>:0:0:false` | observed | fields unexplained; first field ≠ counter age in one capture |
| `getmaxcmdlen` | — | `getmaxcmdlen:ok:255` | observed | |
| `commit` | — | `commit:ok:<text>` | observed | text: `N page(s) updated` / `Nothing to commit` |
| `monitor` | `on`\|`off` | `monitor:ok` | observed | ~200 ms `m:` cadence; runs during streaming/calibration |
| `start` | — | `start:ok` | observed | begins 1000 lines/s `d:` stream; device counters restart |
| `stop` | — | `stop:ok` | observed | |
| `download` | `<args>` | `download:ok` / `download:badarg` | observed | firmware upgrade path (bare form answered `badarg`) |
| `reset` | — | `reset:ok` | reference client | used inside the upgrade sequence ("Restarting to upgrade, be right back!") |
| `calibrate` | — | `calibrate:ok` after ~3.7 s | observed | blocks; sweeps output 500→3748 mV; DUT briefly disconnected; streamed `mv` reads 0 meanwhile |
| `calsense` | `<args>` | `calsense:ok` (presumed) | reference client | not observed; the reference layer names a companion `calibrate_sense` |
| `led` | `0`\|`1`\|`<on>:<off>` | `led:ok` | observed | default argument literal `500:500` |

### Device → host unsolicited lines

* `d:<n>:<key>=<v>:...` — 1000 per second after `start`; the module's
  `DataSample` parses them and implements the standard current-decode rule
  `flag=="L" ? 4 low-range samples / gain : high-range × 4`.
* `m:<mscounter>:...` — 5 Hz monitor line; see module `MonitorSample`.
* `alert:<kind>` — full kind set below (kinds observed on hardware are
  listed as such):

| kind | Application message |
|---|---|
| `over-current` | Over-current detected, main power switched off. |
| `over-voltage` | Over-voltage detected, main power switched off. |
| `high-temperature` | High temperature detected, main power switched off. |
| `high-vdc` | Input over-voltage detected, disabling external DC jack. |
| `low-vbus` | USB under-voltage detected, main power switched off. |
| `voltcal-fail` | Voltage calibration failed. |

  Unknown kinds render as `ALERT: <kind>` in the reference client; only
  `low-vbus`/`over-current` were actually observed on the wire.

* `update:<key>[:<value>]` — `4wire:disabled` observed; `main:off`/`main:on`
  are emitted by the over-current protection path; a `cal_invalid` update
  kind also exists (wire shape not yet established).

## What `commit` persists

Persisted by `commit`: `mainvolt`, `setmaxcur`, `expvolt`, `adcres`,
calibration results (2 pages). Not persisted: `srccurlimit`, `range`,
`setch`, `led`, and the output switches. Committed values survive a
power-cycle / re-session.

## Session patterns used by the reference application

1. Open serial; DTR, then DTR+RTS.
2. `init` → getters (`getuid getname version getsupplylimits getcaltime
   getmain getmainvolt getreqrange getexpvolt getuartbaud getadcres
   getoclimits get4wire getcalstatus get5v getgpo1 getgpo2 getsrccurlimit
   getmaxcmdlen getchgain×19 getmaxcur`) in ~1 ms steps.
3. Recording runs: `setch`… → `led 500:500` → `commit` → `led 0` →
   `start` → `main on` → … → `stop` → `main off` → `commit?` →
   `monitor off` → `clrch`….
4. Firmware-upgrade sequence (wire detail still an open item): `download` …
   `binary` data … `reset`; the device re-enumerates in *firmware-upgrade
   mode*.

## Reference-client API mapping

The reference client's automation layer exposes the same command surface at
a higher level. Mappings marked *inferred* are plausible but not proven:

| Automation API (reference client) | Serial token | Confidence |
|---|---|---|
| `open_device`, `get_devices`, `get_version` | `init`/`version` flow | clear |
| `enable_main` | `main on/off` | clear |
| `set_main_voltage` / `get_main_voltage` | `mainvolt` / `getmainvolt` | clear |
| `set_exp_voltage` / `get_exp_voltage` | `expvolt` / `getexpvolt` | clear |
| `set_max_current` / `get_max_current` | `setmaxcur` / `getmaxcur` | clear |
| `src_cur_limit_enable` / `get_src_cur_limit_enabled` | `srccurlimit` / `getsrccurlimit` | clear |
| `set_gpo` / `get_gpi` | `gpo1`/`gpo2` setters + the `i1`/`i2` channels | clear |
| `enable_5v` | `enable5v` | clear |
| `enable_channel` | `setch` (and `clrch` on deselect) | clear |
| `set_uart_baudrate` / `get_uart_baudrate` | `uartbaud` / `getuartbaud` | clear |
| `write_tx` / `set_tx` | `writetx` / `writetxhex` | clear |
| `enable_uart` | `uart on` (with `expvolt`, `enable5v` first) | inferred |
| `get_rx` / `read_rx` | *(no Arc token in the command set)* | open item |
| `calibrate_sense` | `calsense` | clear |
| `get_calibration` | likely `getcalstatus` | inferred |
| `get_range` / `set_range` | `getreqrange`? / `range` | inferred |
| `enable_4wire` / `get_4wire` | `4wire` / `get4wire` | clear |
| `set_adc_resistor` / `get_adc_resistor` | `adcres` / `getadcres` (unit Ω↔µΩ) | inferred (unit) |
| `send_command` | raw passthrough | clear |
| `get_sample`, `get_channel_data`, project ops | application-side recording API, not serial | n/a |
| `batstart`, `batstop`, `setbatprof`, `getcal`, `setcal`, `setpidc`, `setpidv`, `pwrreg`, `step`, `getintres`, `getgpi`, `getrange`, `getrx`, `readrx`, `gettemp`, `maincur` | **not Arc serial commands** — these belong to the separate Power-Box device family; the battery-profiling examples in the reference bundles drive that device | clear |

## Open items

Units of `sn/sp/ac/av`, high-range semantics, and `i1/i2` behaviour under
real signals are to be confirmed during integration. Remaining unknowns:

* `intres` — semantics, unit, and why only a setter is present for the Arc.
* `calsense` — argument format and reply shape.
* `uart` / received-data path (`get_rx`/`read_rx` implementation state for
  the Arc).
* `4wire` — accepted argument spelling.
* Upgrade framing: role of `binary`, `download` argument grammar.
* `getname`'s `,3` suffix; whether `setname` feeds it.
* Hardware revision 3.0 support.
* The Ω↔`adcres` µΩ scaling (1000 default / 20000 reference value both fit;
  no hardware differential test performed yet).

## Hardware validation workflow

Run with debug logging (`--log-level DEBUG` on the module) and record the
raw lines. Any answer that differs from the tables above — especially
`badarg` answers for the inferred arguments (`uart on`, `4wire on`,
`intres`, bare `calsense`) — should be appended to the tables with the
hardware/firmware version it was observed on.

---

# Appendix: this protocol in the Otii 3 generation

Otii 3 replaces the Arc **serial text** host protocol entirely.
`otii_core.exe` classifies old-firmware units as a distinct device type
**`ArcText`** driven through a new **binary packet** transport (version and
feature-bits handshake, checksummed packets, txn-id-matched transactions —
error texts `Incorrect checksum received`, `No pending command matching
txnid`). The console layer issues `device <id> ...` verbs which the core
translates into that transport. The classic text tokens of this document
(`batstart`, `battest`, `multi volt`, `calibrationlightoutputs`, `sensorcard`,
`writetxhex`, `calsense`, `getcalstatus`) are not part of the Otii 3
command surface — they remain specific to the Otii 2 generation and its
desktop application.

For the full Otii 3 stack (console JSON protocol, `otii_server.exe` TCP API,
battery profiler/script/simulator/IV-simulator activity layer, new binary
device transport, firmware packages `Qoitech <Type> firmware package`,
downgrade via the `Arc_1.1.6-from-binary.bin` ArcText package) see
[`OTII3_PROTOCOL.md`](OTII3_PROTOCOL.md) and the `otii3` Python package.

What stays true across generations — worth knowing when bridging:

| Concept | Otii 2 serial | Otii 3 |
|---|---|---|
| output switch | `main on/off` + `start` | `device <id> set_bool main on` |
| set output voltage | `mainvolt <mV>` | `device <id> set_float mainvolt <V>` (SI) |
| current limit | `setmaxcur <mA>` | `device <id> set_float maxcur <A>` |
| range/resistor | `range`, `adcres` µΩ | `adcres`, `highrange`, `4wire` (SI, auto-monitored) |
| calibration | `calsense` | `device <id> calibrate` |
| current data | `d:` stream, nanoamp-grid | samples channels (`mc/mv/mp`, 1–50 kS/s) |
| averages | host-side (`measure_average_current`) | `energies:` / activity statistics |
| battery profiling | Power-Box family only (`batstart`...) | `battery_profiler`/`battery_script`/`battery_simulator` activities |
| firmware update | `download` + `binary` chunks | `device <id> upgrade_firmware <package>` |

Units moved from device convenience values (mV, nA grid) to strict SI —
the classic driver's millivolts become plain volts, and hosts must scale.
Recordings moved from page/commit flash storage to live sample storage with
`recording start/stop` and `project save` (the Otii 2 `commit` persistence
semantics effectively dissolve).
