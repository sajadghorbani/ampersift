# Otii 3 platform — automation & integration reference

*Companion: the `otii3/` Python package (`core.py`, `firmware.py`, `battery.py`,
`server.py`, `emulator.py`). Reference builds: `otii_core.exe` 3.5.5 and
`otii_server.exe` 3.5.5 (`version.api = 5`, `version.project = 14`).*

**Scope.** This document is the protocol companion for third-party integrations
of the Otii 3 automation interface. It covers the bundled core-console JSON
protocol, the TCP server JSON API, the battery-tool activity layer, and the
firmware-package format, together with the operational rules an integration
must follow (export semantics, transaction classes, device life-cycle during
firmware updates).

**Audience.** Integration partners and automation engineers implementing
client drivers, CI test rigs, or data-pipeline front-ends on top of Otii 3.

**Document status.** Sections marked *verified* were checked against running
`otii_core` / `otii_server` builds; hardware-related statements were checked
with an Arc (hw 1.3, fw 3.1.3). Items that still require dedicated hardware
*open item*.

**Conventions used.**

| Label | Meaning |
|---|---|
| *verified* | behaviour reproduced against a running Otii 3 build (simulator or hardware) |
| *reference client* | behaviour of the Otii 3 desktop application — the canonical console client |
| *open item* | not yet reproducible here (dedicated hardware ) |

---

## 1. Starting a core for automation (`headless` path)

The core is a console program; it hosts the desktop UI or runs stand-alone.
For Python automation, spawn it directly:

```
otii_core.exe --init save --project <dir> --listen-port <N> --listen-addr 127.0.0.1
              [--disable-undo-redo] [--simulators <n>]
```

Verified launch behaviour:

* `--init save|restore|continue` + nonexistent `<dir>` = **fresh project**.
  An existing `<dir>` restores the previous state (integrations should
  therefore generate a unique project directory per run).
* `--disable-undo-redo` — desktop-app flag; harmless headless; undo is not
  used by the console API.
* `--simulators <n>` — instantiate `<n>` simulated test devices (no hardware
  needed).
* stdout log lines `<ms> <LEVEL> <sub>: <msg>` are the **primary debug
  channel**: every command is logged (`INFO  api: recording start`), errors
  are explicit (`ERROR main: change project failed`,
  `ERROR main: could not find <devid>`).
* TCP listen on `127.0.0.1:<port>`; several clients may connect; the newest
  client controls the viewport (older clients run at monitor rate 25).
* Version handshake message:
  `{"type":"version","data":{"project":14,"api":5,"build":"3.5.5"}}`.
* The desktop client's own variant uses `--listen-socket com.qoitech.otii`
  (a named pipe), which is also what `otii_server.exe` uses internally.

Launch parameters recognised by `otii_core.exe`: `--project, --init,
--listen-port, --listen-addr, --listen-socket, --simulators,
--disable-undo-redo, --import-otii2 <path>, --version`
(`--import-otii2` also exists on the server).

## 2. Console framing

* **Everything is line-delimited JSON** (UTF-8, `\n`).
* A command is either
  * raw: `<verb line>\n` (fire-and-forget), or
  * transactional: `transaction <n> <verb line>\n`.
* The core replies to transactions with (first successful frame wins):
  `{"type":"transaction_done","transaction":<n>}` or
  `{"type":"transaction_failed","transaction":<n>,"failed":"<error text>"}`.
  Validation errors arrive as failed transactions (e.g.
  `project export` without `energies:` → *failed to change project*).
* Unsolicited message types (*verified*): `devices, status, outline, preview,
  project, activities, monitor, alerts, client_data, state_complete,
  transaction_done, transaction_failed, version, actions, energy,
  machine (map, static)`.
* **Ack classification** (*verified on the console*; the reference client
  marks its transactional verbs, and every class below agrees live):

| Transactional (acked) | Fire-and-forget (never acks) |
|---|---|
| `version` (harmless as raw too) | `session *`, `monitor rate`, `viewport *` |
| `project <n>` / `project <uuid>` | `selection add/rm`, `selection <name> project/range/viewport` |
| `device add/rm/assign/attach` | `recording start/stop` — acked *transactionally only when sent transactional*; also usable listener-driven; safest transactional |
| `measurement add/arm/unarm/rm`, `measurement <id> set_sample_rate` | `device <id> set_float/set_bool/set_string/set_int(...)` (transactional send times out) |
| `project export ...` (on success) | `battery_profiler add/rm/set_script/start/stop`, `battery_script set/add_device/remove_device/start/stop` |
| `battery_profiler <agentId> export "<dir>"` (on success) | `battery_simulator <actid> set_profile/set_soc/set_used_capacity/set_mode/config/update_profile` (logged `INFO api:`; activity id `<devid>-battery-sim`, see §9) |
| `battery_simulator <actid> start/stop` | `iv_simulator <id> start/stop/profile/table/config` |
| `device <id> upgrade_firmware <abs path>` | `recording <id> offset`, various view-positioning verbs |

Rule of thumb mirroring the reference client: verbs the desktop application
sends transactional are the ones that ack; everything else is raw. The
`otii3` package encodes this: `client.txn()` waits for the ack, `client.raw()`
never blocks. A transactional send to a fire-and-forget verb **times out**
(this is not an error — the verb still executes; the reference client itself
does this for `recording stop`).

## 3. Connection handshake (the reference client's session setup)

```
version                                    # raw also fine
session listen state|monitor|alerts        # subscribe the state stream
monitor rate <Hz>                          # desktop default 2, 25 with other clients
session visibility filter [auto_update]    # empty = show all channels
session name <name>                        # client display name
session binary                             # marks binary-capable client
selection add mainselection                # interactive view selection
selection add projectselection             # whole-project selection
selection projectselection project         # ...scoped to the full project
viewport auto                              # follow the active recording
```

All handshake lines are fire-and-forget.

State arrives in this order after connect (*verified*): `actions`,
`attributes`, `devices`, `status`, `activities`, `client_data`, machine map,
then `state_complete`.

## 4. Devices, channels, properties

The `devices` message gives JSON per device:
`type (Arc|Ace|Simulator|Uart|ArcText|ArcDfu), id (uuid), hw_id, hw_path,
capabilities, settings{properties,attributes}, state{properties,attributes},
channels{inputs,outputs}, status (unassigned|attached|active|detached), ...`.

* Simulator channel names (*verified*): `mc id0 / mv id1 / mp id2` (group 1),
  `ec id3 / ev id4 / ep id5` (group 2), `gpi1 id8 / gpi2 id9` (digital);
  the UART exposes `rx/tx` log channels.
* Real Arc on fw 3.1.3 (*verified*): current channels `mc` (4000 S/s) and
  `mc1/mc2/mc3`, voltage `mv` (1000 S/s), power `mp` (4000 S/s), aux `ac av
  ap` (1000 S/s), sense rails `sn sp`, `vb` (VBUS), `vj` (DC jack),
  `tp` (temperature), `gpi1..gpi6`, plus the `4ws` companion.
* Sample rates per channel are reported in `supported_sample_rates`
  (Simulator: `[1000, 5000, 50000]`).
* `settings.properties` = writable set-points in **SI units**
  (V, A, Ω): `name, mainvolt, maxcur, adcres, expvolt, mainsrccurrmode,
  baudrate, 4wire, highrange, ...`; `settings.attributes` holds per-property
  metadata (`range{min,max}` or `enum{values}`) (*verified*).
  On Arc fw 3.1.3: `mainvolt` range 0–5 V (`highrange` saturates at 3.75 V
  when disabled — *verified* 0–3.75 in the default state).
* `state.properties` = run state (e.g. `main` bool, `fwversion`).
* Real Arc capabilities (*verified*): `battery_profiler`, `battery_simulator`,
  `ols`. Old-firmware units appear as device type **`ArcText`** with an empty
  capability list — see §11 and `ARC_PROTOCOL.md`.
* Device commands:
  `device add <hw_id>` (`device is already assigned` = idempotent success),
  `device <id> set_float <prop> <v>` / `set_bool <prop> on|off` /
  `set_string <prop> "<v>"` / `set_int <prop> <n>` / `set_string ols "<b64>"`
  / `calibrate` / `upgrade_firmware <path>` / `open` / `commit` /
  `write_byte_vec tx [bytes]`.
* Power regulation: Arc/Ace fw 3.x expose the device state property
  `pwrreg` with enum `voltage | current | off` (*verified*; the desktop
  "Power Box" mode is `voltage`).
* Monitor: `{"type":"monitor","data":{"device_id":...,"channels":[id, on,
  id_off?, value, ...]}}` histogram pairs (*verified*). Integrations should
  treat monitor values as advisory snapshots; the definitive data are the
  recorded channels. Baseline reference values for an unpowered real Arc:
  `mc ≈ ±0.15 µA`, `vb ≈ 4.9 V`, `tp ≈ 27–31 °C` — i.e. loads read as
  negative current on the Simulator convention, so generators must apply the
  sign convention documented in §15.

## 5. Measurements and recordings

```
measurement add <devid> <channel> attributes: measurement.visible true|false
measurement arm <meas-uuid> | unarm <meas-uuid> | rm <meas-uuid>
measurement <meas-uuid> set_sample_rate <Hz>
recording start [attributes: recording.colorIndex <n> recording.name "<n>" recording.visible true]
recording stop
recording <id> offset <seconds>
```

* The measurement channel token is the 2-letter channel name (`mc`, `mv`, ...).
  `mc`/`ac` automatically produce a *power companion* (`mp`/`ap`) in the
  reference client, created **invisible** (`measurement.visible false`).
  A *visible* `mp` measurement in an export breaks `project export`
  (*failed to change project*) — rule (*verified*): companions are created
  invisible and never listed in `measurements:`.
* Recordings appear live in `outline.recordings` (µs `range {from,to}`),
  and after stop they move into `project.recordings` with `measurements[]`
  (each with `source` = full sample-source id).
  The `length` field stays `0` until the project is saved (cosmetic).
* Auto arming: adding a measurement arms it into the project state
  (`project.armed`); measurements are per-source and re-add automatically
  on re-add.

## 6. CSV export (verified)

Grammar:

```
project export <selection-name> "<folder>" columns: <col> ... recordings: <rec-ids>
             measurements: "<meas-uuid>:<display name>" ... energies: "<meas-uuid>:<display name>" ...
```

Verified rules:

* `<selection-name>` must exist (`could not find selection <name>` otherwise).
  The reference client creates two selections at connect: `mainselection`
  (interactive range — scope with `selection mainselection range <from_us>
  <to_us>` or `... viewport`/`... project`) and `projectselection` scoped
  `selection projectselection project` → **export everything**.
  Exporting with a *project-scoped mainselection* fails; use
  `projectselection` for whole-project exports (the reference
  "Export all").
* Each pair's **display name becomes the CSV file name**
  (`Main current - default simulator.csv`). The reference client builds
  `<Channel map name> - <device name>`: `mc Main current, mv Main voltage,
  mp Main power, ac ADC current, av ADC voltage, ap ADC power,
  sn Sense- voltage, sp Sense+ voltage, vb VBUS, vj DC-jack,
  tp Temperature, tm Temperature MCU, gpi1 GPI 1, gpi2 GPI 2, rx UART log`.
* Power companions (`mp`/`ap`) must go through **`energies:`**
  (display name `power` → `energy`), never `measurements:`
  (core answers *failed to change project*).
* `columns: relative` is what the reference client uses (relative seconds);
  the file header is `"Timestamp",(s)"Value"`, 20 µs rows at 50 kS/s.
* The folder must be empty/non-existent (pre-clean it in the integration).
* `energies:` token is mandatory even when empty (validation).

## 7. Selection and viewport (view plumbing)

```
selection add <name> | rm <name>
selection <name> project | viewport | range <from_us> <to_us>
viewport auto | all | follow <ms> | fixed <from_us> <to_us> | width <n> | max_rate
```

All fire-and-forget. Selections surface as `preview` messages with
`{id, type:'selection', range, name, items, progress}`.

## 8. Battery profiler / battery script

Battery **profiler** script (schema, also used by `set_script` echo and the
export database):

```json
{"id":0,"type":"script",
 "steps":[{"id":1,"type":"discharge|charge|sleep",
           "data":{"type":"current|voltage|power|resistance","value":<A|V|W|ohm>},
           "exit":[{"id":0,"type":"duration|cutoff|cutoff_v|cutoff_soc|...","data":{"value":<s|V|0..1>}}]},
          ...],
 "exit":[{"id":0,"type":"cutoff","data":{"type":"ocv|voltage","value":<V>}},
         {"id":1,"type":"cutoff","data":{"type":"voltage","value":<V>}}]}
```

The core assigns missing ids (steps 1,2,3..., exits 0,1,2...).

Verbs (fire-and-forget): `battery_profiler add <devid>` / `rm <devid>` /
`set_script <json>` / `start [record attributes: recording.colorIndex <n>
recording.name "<n>" recording.visible true]` / `stop`.
Transactional: `battery_profiler <agentId> export "<folder>"` — the agent id
arrives via the `activities` message (`type=="battery_profiler"`, one per
device). Exported artifacts land in
`<project>/data/project/<activity-uuid>/battery_profile.db`
(SQLite; `exit_info` carries `reason, iterations, ocv, voltage`).
The export answers *failed to export battery profile* →
no folder is written (open item for hardware validation).

Battery **script**: same step schema; verbs
`battery_script set <json>` / `add_device <devid>` /
`remove_device <devid>` / `start [record ...]` / `stop`, plus per-device
`updates` in the activity (status per iteration).
Device support: script *execution* requires the core Simulator device — it
is the only device exposing the `battery_script_data` source channel.
On real Arc/Ace fw 3.x the `start` answers
`ERROR main: missing source device channel: battery_script_data`
(the device capability list has `battery_profiler`, `battery_simulator`,
`ols` but no `battery_script`).
`set`/`add_device`/`remove_device` are accepted uniformly on both.

## 9. Battery simulator ("battery emulator")

Live-verified end to end on real Arc fw 3.1.3 hardware and on the Simulator
device (core 3.5.5).  Every statement below marked *verified* was observed on
the console protocol without any interactive session.

### 9.1 Task creation and id form

The core creates one battery-simulator activity per assigned device.  The
skeleton appears in the `activities` broadcast as soon as `device add` /
`device_add` attaches the device (no panel open needed):

    id   = <device-id>-battery-sim          # e.g. "5dbcb814-...-battery-sim"
    type = "battery_simulator"
    data = {profile, profile_id, capacity, soc, mode, series, parallel}
    devices = [{device, status, data:{capacity, soc}}]

**All verbs of this family take the activity id, not the bare device id.**
A bare device id produces `ERROR main: could not find <devid>` and no state
change (§14 quirk 11).  Everything else resolves by the suffix form above.

### 9.2 Verbs

```
battery_simulator <actid> set_profile "<path>"           # raw; quoted file path
battery_simulator <actid> update_profile "<path>" keep_soc|reset   # raw
battery_simulator <actid> config series <n> parallel <n>  # raw
battery_simulator <actid> set_soc <0..100>                # raw; PERCENT
battery_simulator <actid> set_used_capacity <x>           # raw; see 9.4
battery_simulator <actid> set_mode follow|fixed           # raw
battery_simulator <actid> start                           # transactional
battery_simulator <actid> stop                            # transactional
```

* `set_profile` takes a **quoted file path** to a battery profile JSON —
  the same files the reference application indexes from
  `<user-data>\batteryprofiles` (verified: the path is echoed in the
  activity's `profile` field and logged as
  `INFO api: battery simulator profile_set <actid> profile = <path>`).
* `set_soc` is **0..100 percent** (`battery simulator set soc = <x>` in the
  log).  The per-device `data.soc` echoes the raw argument, so keep sending
  percent to stay display-consistent (verified: 100 -> table-top OCV,
  50 -> mid-curve value, 1 -> near-cutoff).
* `set_mode follow` = the simulator's output continues to follow the profile
  while SoC changes are driven by load/drain or capacity verbs;
  `set_mode fixed` holds the profile position until a verb changes it
  (the reference application's "SoC tracking" toggle maps to this).
* `config series <n> parallel <n>` scales the per-cell profile into a stack
  before `start`.
* Only `start`/`stop` answer a transaction; the remaining verbs are
  fire-and-forget — even wrapped in `transaction`, no ack is produced.

### 9.3 Reference startup sequence (verified)

The reference application's automation handler performs this sequence
verbatim; it is the recommended console order:

```
set_profile "<profile.json>"      # load BEFORE anything else
config series 1 parallel 1        # (optional; defaults 1/1)
set_used_capacity 0               # or a single set_soc <percent>
set_mode follow                   # (soc-tracking true -> follow, else fixed)
start                             # if not already running
```

Loading a profile first is mandatory: without one, `set_soc` /
`set_used_capacity` log `ERROR main: battery profile is empty`, and a running
driver ticks `WARN battery_simulator_driver: battery profile out-of-range`
until a profile is loaded.

### 9.4 Observed while running (verified)

* On `start` the driver takes over the device's main output: `mainvolt` in
  the device settings is rewritten to the simulated OCV and `mv` tracks it.
  At full SoC the output reproduces the profile's table-top voltage
  (CR123A profile: 3.213 *table* -> `mv` 3.2119 V; synthetic 3.000 table ->
  2.999 V).
* `set_used_capacity <x>` moves both state and output.  The activity's SoC
  is computed against the simulator's internal capacity unit (mAs):
  `soc% = (1 - x / (3.6 * capacity_mAh)) * 100`.  Verified exactly for the
  CR123A profile (x=1616 -> 72.2239 %) and a synthetic profile
  (x=161 of 161 mAh -> 72.2222 %).  Treat `x` as the same unit the reference
  application sends (consumed-capacity in the profile's internal scale).
* The per-device `data.capacity` echoes the last `set_used_capacity` value;
  `activity.data.capacity` additionally reflects internal bookkeeping.
* `set_soc <percent>` applies immediately while running and re-derives the
  profile position (verified: 100 -> table top; 50 -> mid-curve voltage;
  0.5 -> near-cutoff ~2.05 V).
* `stop` is immediate; the driver leaves the last simulated OCV as the
  `mainvolt` setpoint — a client that wants a specific resting voltage
  writes `set_float mainvolt` afterwards.

* Discharge integration under a real DUT load (`mc` > 0 in `follow` mode)
  was not exercised in the verification environment (open terminals);
  SoC-hold with no load is verified.  The fixed-mode hold and the
  percent-based `set_soc` control are fully deterministic.

### 9.5 Bundled profiles

`resources\batteryprofiles\*.json` (identical files are installed to the
reference application's user-data area at application start-up):
`battery{manufacturer,model,capacity mAh, cutoffvoltage, minimum and maximum
temperature, nominal voltage, units}, dischargetables[]{id, current,
currentunit, dischargeprofile[], table[]{voltage, capacity, resistance}}`.
The profile *name* shown in the reference application is the JSON file
name; the wire protocol accepts the *path* to that file (§9.2).

## 10. IV simulator ("energy harvesting simulator")

```
iv_simulator <devid> profile <iv-curve json>
iv_simulator <devid> table <intensity> [<temperature>]
iv_simulator <devid> start|stop                        # like battery_simulator
iv_simulator <devid> config series <n> parallel <n>
```

Profile object = the "IV curve" object of the 
`energy-harvesting-simulator` feature (created from a Qoitech account):
`{id, product_id, version, created, user_id, public, manufacturer, model,
tables:[{entries, temperatures}], unit}`; `entries`/`temperatures` are the
intensity/temperature grid keys (duplicate grid keys answer
`found duplicate iv table key`).: *open item* in this environment.

## 11. Firmware upgrade / downgrade

`device <id> upgrade_firmware <abs package path>` — accepts a
**dependent core-package path**; the core validates the container, reflashes
the device over USB, and restarts it.

Verified on a real Arc (hw 1.3, fw 1.1.6 → 3.1.3):

* **Send the path bare.** Surrounding quote characters break the core's
  file-size precheck (`WARN  async: post failed - file_size: unknown error:
  "\"...bin\""`) after which the transaction is never answered. Paths
  without spaces were verified; for paths with spaces stage the package at a
  space-free location first.
* **The upgrade transaction never completes.** Send the verb raw, or treat a
  transactional timeout as success and track the device list instead.
* **Wall-cycle time:** a 0.1 MB package reflashes and reboots in under 60 s.
* **Device identity changes with the firmware generation**: an old-firmware
  Arc enumerates as `ArcText` and, after the upgrade, as type `Arc` (fw 3.x)
  with a companion device of type `Uart`. During the in-flight upgrade a
  running session may list the stale `ArcText` entry alongside the new
  `Arc`+`Uart` entries; a fresh session enumerates cleanly. Track devices by
  `hw_id` (`otii3.wait_device_gone` / `wait_device_back` do this).
* A downgrade is prepared the same way with the
  `Arc_1.1.6-from-binary.bin` package (type `ArcText` in `versions.json`).

Firmware-package container (`Qoitech <Type> firmware package`; format of all
shipped packages resolved):

```
magic: 28 bytes ASCII ("Qoitech Arc firmware package" / "Qoitech Ace firmware package")
u32    member count
stride repeated 64 B per member: u32 size, char name[28], u8 sha256[32]
+ trailing 32-byte hash over everything
+ member payloads back-to-back
```

`versions.json` (`resources\firmware\`): entries `{type, version, download,
package, description}`; `architecture=="arc"` for Arc, `"ace"` for Ace, and
`type=="ArcText"` for the downgrade package to the old serial protocol
(`Arc_1.1.6-from-binary.bin`) — Otii 3 exposes old-firmware units as the
separate device type `ArcText` (they still speak the Otii 2 serial protocol;
see `otii_arc.py` / `ARC_PROTOCOL.md`). Out-of-band rescue for a bricked Arc
is available with `bossac.exe` (BOSSA 1.9.1 in `resources\`), which flashes
the unpacked raw Cortex-M image in SAM-BA mode; helper
`otii3.bossac_flash`.

## 12. `otii_server.exe` TCP JSON API

`otii_server.exe` is the automation server; it spawns a core child with
`--listen-socket com.qoitech.otii` and serves plain TCP JSON on
`127.0.0.1:1905` (port configurable via `-c <config file>` with
`{"tcpserver":{"host","port"}}`; `-v` verbose).

Framing (verified):

```
S-> {"type":"information","message":"connected","data":{otii_version,
      protocol_version:"0.1", server:"otii-server"}}\n
C-> {"type":"request","cmd":"<cmd>","trans_id":<n>,"data":{...}}\n
S-> {"type":"response","cmd":...,"trans_id":n,"data":{...}}\n
S-> {"type":"error","errorcode":"","cmd":...,"trans_id":n,"data":{}|"<msg>"}\n
S-> {"type":"progress",...} during long operations
```

Command groups: `otii_*` (get_devices, get_device_id, get_active_project,
login/logout, shutdown,
get_battery_profiles/profile_info, create_project, project_*/recording_*),
`arc_*` (get/set main voltage / current / max_current / adc_resistor /
4wire / channel_samplerate / exp_voltage / property / property_range / gpi /
gpo, enable main / 5v / channel / exp_port / uart, calibrate,
firmware_upgrade, get/set main, get_rx / set_tx / write_tx, get_value /
get_version / is_connected, set_power_regulation /
set_supply_battery_emulator / set_supply_power_box, set_uart_baudrate,
get_supply_mode, src_cur_limit_enabled, add_to_project),
`battery_emulator_*` (get/set_soc, get/set_used_capacity, update_profile,
get/set_spectrum), `battery_simulator`/`battery_script`/`iv_simulator`
literal groups, plus `attributes`/`monitor` per-device verbs.


answer; everything else returns
`{"type":"error","errorcode":""}`. Feature names include
`tcp-server` (the API itself), `battery-simulator`, `battery-emulator`,
`energy-harvesting-simulator`, `unlimited-recording-length`.

The Otii 2 battery serial verbs (`batstart`, `setpid`, ...) do not exist in
Otii 3 — battery management lives in the activity layer of §8/§9.

## 13. Python mapping (`otii3` package)

| Wire | Python |
|---|---|
| spawn + connect | `otii3.launch_core(simulators=1, project_dir=...)` → `(CoreClient, Popen, info)` |
| handshake | `CoreClient.connect()` (performs §3) |
| `transaction n` | `client.txn("recording stop")` |
| raw line | `client.raw("selection add x")` |
| message stream | `client.on_message` / `client.wait_state()` / `client.activities` |
| §5 | `MeasurementSession.add_measurements/start/stop/recordings` |
| §6 | `session.export_csv("<folder>")` |
| §8/9/10 | `client.battery_profiler(dev)`, `client.battery_script(dev)`, `client.battery_simulator(dev)`, `client.iv_simulator(dev)` |
| firmware | `otii3.verify_package(...)`, `dev.upgrade_firmware(path)`, `otii3.wait_device_gone/back` |
| §12 | `otii3.launch_server()` + `ServerClient.request()` |

## 14. Known quirks and workarounds (observed on shipped builds)

1. `measurement add ... mp/ap` as *visible* → later `project export` fails
   with *failed to change project*; power companions belong in `energies:`.
2. `selection <name> project` on `mainselection` + exporting it → same
   failure; export with `projectselection`.
3. `battery_profiler start` etc. never ack; a *transactional* send times
   out (verb still executed). Profiler statuses appear only in activities,
   not transaction replies.
4. `battery_simulator <actid> start`/`stop` are the only transactional verbs
    in the family; everything else is raw and effective on emulator-capable
    devices (fw 3.x task exists per assigned device, §9).
5. The recording `length` stays 0 until `project save`; use
   `outline.recordings[].range` for the real duration.
6. Simulator `mp` monitor value stays `None`; current/voltage always
   monitor. The simulated current comes from the `generator` property
   (`fancy|sin|square`), not `mainvolt`. With `main` ON the Simulator becomes
   a *powered* device: monitor reports `mc = +9.9918 A`,
   `mv = 3.7` (its own generator's battery voltage, not the commanded
   `mainvolt` — the property readback still tracks the command).
7. Port reuse: spawn with a fresh free port every run; the core binds its
   port strictly.
8. Project directories are sticky: `--project <existing dir>` + `--init save`
   restores old devices/measurements (device re-add answers *already
   assigned*, measurement re-add *failed to change project*).
9. `upgrade_firmware` never completes its transaction; quote characters in
   the package path break the file-size precheck (§11).
10. Decimal voltage readback broadcasts lag one write: after
    `device <id> set_float mainvolt <V>` the next property readback can show
    the previous value; confirm via polling (tolerance 0.02 V) or accept the
    lag on the state stream.
11. `battery_simulator` verbs accept the bare device id without error but
    resolve nothing: every verb needs the *activity id*
    `<device-id>-battery-sim` from the `activities` broadcast; a bare id
    logs `ERROR main: could not find <devid>` and the activity stays at its
    defaults (§9.1).  With the correct id the whole family is live-verified:
    `set_profile` (file path), `set_soc` (percent), `set_used_capacity`,
    `set_mode follow|fixed`, `config`, `start`/`stop`.  Also note the verbs
    silently no-op when they are sent before a profile has been loaded
    (`ERROR main: battery profile is empty`).
12. `battery_script start` on real Arc/Ace fw 3.x fails with
    `ERROR main: missing source device channel: battery_script_data` —
    script execution needs the core Simulator device's `battery_script_data`
    channel (§8).  The set/add_device/remove_device verbs are accepted; do
    not schedule scripted battery sequences against physical devices.

## 15. Battery emulator extension (`otii3.emulator`, companion software)

`otii3.emulator` is a software battery emulation layer shipped with this
driver package, independent of the device-side battery simulator. It reuses
the documented surface only (§4 `set_float`/`set_bool`, `monitor` values,
and the §9 battery-profile JSON format) and implements the battery model,
state machine and control loop itself:

**Model** (Thevenin/Rint family):

```
profile discharge table (may be recorded at I_t = 0) -> master curves
    ocv(u) = v_k + I_t * r_k  (I·R peeled; rows with r <= 0 / v <= cutoff dropped)
    r(u)   = averaged dynamic resistance over the same used-fraction u
pack:  v_pack = s * ocv(u) - I_load * (s/p) * r(u),   capacity = p * cell
state: used_mAh += I * dt (coulomb counting), optional Peukert k and a
       linear 0.3 %/K temperature derate; charge restores at η = 0.95
loop:  command mainvolt = v_pack each cycle; stop at cutoff-voltage or
       empty SoC (engine seconds compressed by `speed` for live tests)
```

**Sockets** (loop interface: `set_voltage(v)`, `read_current(dt)` — the
adapter owns the wire conventions; the emulator convention is
*positive = discharging*):

| Socket | Generation | Voltage command | Current source |
|---|---|---|---|
| `ConsoleSupply` | Otii 3 core | `device <id> set_float mainvolt <V>`, `set_bool main` | `monitor` `mc` (sign flip configurable; loads read negative on the core Simulator) or a model feed for the Simulator (it is a *powered* device when `main` is on, §14 quirk 6) |
| `ArcSerialSupply` | Otii 2 serial | `mainvolt <mV>` | `d:`-stream samples / channel gain |
| `VirtualSupply` | none | records commanded v | load-model callable, optional brown-out |

Verified live: an 8000×-compressed closed loop through the core Simulator
walks `mainvolt` down the profile's OCV curve (LiPo 4.2040 → 3.0314 V at
`cutoff_soc`, coulomb count 207.78/207.07 mAh) and the device property
readback converges to the final command. Headless virtual runs reach
`cutoff_soc` with exact counting (993 mAh AAA) and `cutoff_voltage` exactly
at the profile cutoff.

Open item: real Arc/Ace monitor-sign verification for device-backed loops
(device-side emulation through the §9 battery simulator is verified live on
Arc 3.1.3; this open item concerns this package's own `ConsoleSupply` loop).
