# Recording format, version 1

A recording is a **directory** (a "session folder") of append-only files. Everything needed to read it is
recoverable from the files themselves, so a recording interrupted by a crash, power loss or full disk opens
with all data that reached the disk.

```
<YYYYmmdd_HHMMSS>_<name>/
  manifest.json                    versioned header, source configuration
  power/
    <id>.f32                       float32 little-endian microamperes, one value per sample; NaN = lost sample
    <id>.logic.u8                  one byte per sample: logic inputs D0..D7 (bit n = Dn)   [optional]
    <id>.anchors                   24-byte records: int64 idx, int64 t_ns, int32 run, int32 pad   (time map)
    <id>.runs.jsonl                {"run","first_idx","t_ns","reason"} per run
    <id>.losses.jsonl              {"t_start_ns","t_end_ns","n_samples","exact","reason"} per loss interval
    <id>.pyr.json + <id>.L<k>.<field>.bin   pyramid cache (see below) - rebuilt if missing or stale
  uart/
    <id>.log                       records: uint32 payload_len, int64 t_ns, uint8 flags, UTF-8 payload
    <id>.idx                       cache: 16-byte records (int64 t_ns, int64 byte_offset) - rebuilt from .log if short
  series/
    <id>.bin                       readings of a multimeter / power supply: records of int64 t_ns + one float64 per channel
  scope/
    <id>.frames                    oscilloscope frames: magic line + records (uint32 header length, header JSON, float32 samples)
    <id>.roll                      oscilloscope roll-mode chunks, same record format
  events.jsonl                     journal: {"op":"add"|"upd"|"del", "event":{...} | "id":n}
  errors.jsonl                     one acquisition message per line (t_ns, source_id, level, code, message, hint)
```

## Time

All timestamps are **integer nanoseconds on the session timeline**: `time.perf_counter_ns()` at the moment the
session clock was created, subtracted out. `manifest.clock.t0_wall_ns` records the matching wall-clock instant
(`time.time_ns()`), so wall-clock times can be reconstructed (`wall = t0_wall_ns + t_ns`). Monotonic time is used
for ordering and correlation; wall time is metadata only.

### Sample time map

Samples are numbered `0,1,2,…` in file order. A **run** is a stretch with one continuous time map (a run begins at
every (re)connect, after an uncertain-timing loss, and when a paused recording resumes). Within a run, sample `i`
is at `t(i)` obtained by linear interpolation through that run's `(idx, t_ns)` anchors, and with the nominal
sample period `1e9 / rate_hz` before the first / after the last anchor. Anchors are sparse (a new one is written
only when the time map deviates by more than 20 µs or once per second) and come from the device-clock model, which
tracks drift against the host clock. Between runs there is a time gap; it is not filled.

Lost samples with a known count are written as `NaN` so the index↔time grid stays uniform; losses whose position is
only known approximately (inferred from timing) are listed in `losses.jsonl` with `exact: false`.

## manifest.json

```json
{
  "format": "ippk-recording",
  "format_version": 1,
  "app_version": "2.0.0",
  "name": "session",
  "status": "recording | complete",
  "created_wall_ns": 0,
  "clock": {"t0_wall_ns": 0, "t0_perf_ns": 0, "unit": "ns since session start"},
  "segments": [{"start_ns": 0, "end_ns": 123}],        // intervals actually recorded (pause/resume)
  "sources": [{"id": "ppk2-ab12cd", "kind": "ppk2|uart", "name": "…", "color": "#4aa3ff",
               "config": { /* the full source configuration: port, mode, baud, simulated, … */ },
               "power": {"rate_hz": 100000.0, "with_logic": true, "voltage_mv": 3300.0,
                         "voltage_basis": "set|assumed|null", "meta": {}, "samples_flushed": 0}}],
  "rules": [ /* UART pattern rules active at the time */ ],
  "summaries": {"<id>": {"samples": 0, "runs": 1}},
  "error": ""
}
```

`status` is `recording` while the file is open and is rewritten as `complete` on a clean stop; a manifest that still
says `recording` marks an interrupted recording. **The files, not the manifest counters, are authoritative**:
sample count = `size(.f32) // 4` (further limited by the `.logic.u8` length), anchors beyond that are ignored, a
trailing partial UART record is discarded.

A source of kind `otii` (Qoitech Otii Arc / Arc Pro) is stored like a PPK2: `power/<id>.f32`, anchors, runs and the pyramid, with
`with_logic: false` (no `.logic.u8`), the sample rate the Arc recorded at, and the output voltage as `voltage_mv` with basis `set`.

## Instrument readings (`series/`)

A source of kind `meter` (multimeter), `psu` (power supply), `attenuator` (RF attenuator) or `chamber` (climate chamber) is a series of timestamped readings, not a sample train. Its
manifest entry has a `series` block:

```json
"series": {"channels": [{"name": "DCV", "unit": "V"}],          // channels at the start of the recording
           "channel_history": [{"t_ns": 123, "channels": [{"name": "DCA", "unit": "A"}]}],   // a meter changed function
           "meta": {"kind": "meter", "simulated": false}, "rows_flushed": 0}
```

`series/<id>.bin` holds fixed-size little-endian records `(int64 t_ns, float64 × channels)`, `t_ns` on the session timeline, in
time order; `NaN` is a reading without a value (overload). A power supply has the channels `V`, `I`, `P`, `Vset`; an attenuator
the channels `CH1` ... `CH4` in dB (the attenuation set, polled about once a second; each change made by the application is an
`external` event labelled like `CH2 33.25 dB`). A climate chamber has the channels `T` (actual temperature) and `Tset` (its setpoint),
both in °C, polled about every 2 s; setpoint changes and starts / stops made by the application are `external` events (`Setpoint 85.0 °C`
with `data.chamber.setpoint_c`, `Chamber started` / `Chamber stopped` with `data.chamber.run`). A trailing partial
record (interrupted write) is ignored. Readings made while a recording is paused are not written. The unit of a reading is the one in
force at its time: the last `channel_history` entry at or before it, otherwise `channels`. Output switching and programmed
voltage steps of a supply are `external` events (`data.output`, `data.voltage_step` / `voltage_mv`).

## Oscilloscope frames (`scope/`)

A source of kind `scope` stores waveform frames. Its manifest entry has a `scope` block:

```json
"scope": {"meta": {"kind": "scope", "model": "vds1022", "simulated": false, "record_frames": true, "record_fps": 5.0},
          "frames_flushed": 0, "roll_samples_flushed": 0}
```

`scope/<id>.frames` and `scope/<id>.roll` both start with the 10 bytes `AMPSCOPE1\n`, followed by records:

```
uint32 LE  header length in bytes
header     UTF-8 JSON: {"seq": 12, "t_ns": 123456789, "rate": 1000000.0, "trig": 2500,
                        "channels": ["CH1", "CH2"], "lens": [5000, 5000], "clipped": [false, true],
                        "triggered": true, "roll": false, "peak": false, "settings": {...}}
samples    float32 LE volts at the probe tip: lens[0] values of channels[0], then lens[1] values of channels[1] ...
```

`t_ns` (session timeline) is the time of sample `trig`; sample `i` is at `t_ns + (i - trig) * 1e9 / rate`. A roll chunk has
`trig` 0 (its first sample) and `roll: true`; consecutive chunks are contiguous unless the time says otherwise. `triggered` is false
for a free-running or forced frame. With `peak` the samples are (min, max) pairs. Inverted channels are stored inverted.
`settings` (the `ScopeSettings` dictionary: channels with coupling, probe, range, offset, invert, label; `timebase_s`, roll, peak,
trigger, multi, run state) is written only in the first record and when it changes; a record without it uses the last one before
it. `.frames` holds at most `record_fps` frames per second (none when `record_frames` is false); `.roll` holds every roll sample
acquired while recording. A truncated last record (interrupted write) is ignored. Run / Stop / Single / Autoset / Calibrated and the
MULTI output (`MULTI high` / `MULTI low`) are `external` events with `data.scope`.

## Pyramid cache (display and analysis)

For each stream five levels summarise blocks of 64, 512, 4096, 32768 and 262144 samples. Per block: `mn`,`mx`
(float32; NaN-aware), `n` (uint32, valid samples), `mean`, `m2` (float64; sum of squared deviations - combined with
Chan's parallel algorithm), and for logic streams `lo`,`hi` (uint8; AND / OR of the logic bytes). Files are
`<id>.L<level>.<field>.bin` (raw little-endian arrays). Statistics over any window are exact up to the two partial
edge blocks, which are read from raw samples. `<id>.pyr.json` stores `{raw_samples, with_logic, levels[]}`; if the
numbers disagree with the files (crash, truncation) the cache is rebuilt from the raw samples on open.

## Compatibility rules

* A reader must reject `format_version` greater than it supports, with a clear message.
* A reader ignores the files of a source kind it does not know instead of failing.
* Unknown manifest keys and unknown JSONL keys must be ignored.
* Files may be appended to (e.g. annotations added while viewing are appended to `events.jsonl`).
* Drawn chart annotations are `annotation` events whose `data` holds `shape` (`text` / `arrow` / `ruler`), `y` (µA at the
  event time `t_ns`) and, for arrows and rulers, `t2_ns` / `y2` (the second point). Readers that do not know `shape` can
  treat them as point notes.
* Supply-voltage changes made by a Sweep program (formerly Voltage Control) are `external` events with the PPK2 as `source_id` and `data` `{"voltage_step": true, "voltage_mv": mV}`; the
  source's `power` entry stores `voltage_initial_mv`. A reader rebuilds the voltage-over-time steps from them (energy is
  integrated piece by piece). Readers that do not know them can treat them as notes.
* Other sweeps and manual changes are `external` events too, with the instrument as `source_id`: an attenuator channel `CH2 12.5 dB` / `all 20 dB` /
  `CH1 10, CH3 20 dB` (`data` `{"attenuation_db": <dB or {channel: dB}>, "channel": <n or null>}`), a supply's current limit `Limit 0.500 A`
  (`{"current_limit_a": A}`), a chamber's setpoint `Setpoint 30.0 °C` (`{"chamber": {"setpoint_c": °C}}`). The steps of a ramp are not all marked.
* Version 1 files will stay readable; a future version bumps `format_version` and keeps a reader for 1.
