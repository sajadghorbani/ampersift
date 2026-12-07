# OWON VDS1022 / VDS1022I oscilloscope

A two-channel USB oscilloscope without a display of its own (the PC shows the waveforms). The application drives it in one of two ways,
chosen by *Connection* in the scope's settings (`ScopeParams.link`):

* **Native USB** (`link = "native"`, the default): the application talks to the scope itself, over WinUSB (Windows, through `ctypes`) or
  libusb-1.0, with no Python package. **Module:** `devices/owon_native.py: OwonNativeDevice`, described in *Native connection* below.
* **The `vds1022` package** (`link = "package"`): the Python package of florentbr (<https://github.com/florentbr/OWON-VDS1022>, folder
  `api/python`) talks to the scope over USB (pyusb + libusb) and uploads its FPGA firmware. **Module:** `devices/scope.py: Vds1022Device`.

Simulated: `SimScope`. The worker is `devices/workers.py: ScopeWorker`, the data store `storage/scope_store.py: ScopeStore`.

The package is an **optional dependency the user installs**, like `otii-tcp-client` for the Otii: it is imported when a scope connects
(only with `link = "package"`) and is not shipped with the application. Its repository has no licence, so none of its code is copied
here; the package link calls only its public API (the calls listed below), and the tests use a stand-in module with the same calls.

```
pip install "git+https://github.com/florentbr/OWON-VDS1022.git#subdirectory=api/python"
```

## Native connection

> **Not tried on a real scope.** The protocol below was read out of the package's source through a summarising tool (the source was
> never copied or run) and the driver was checked against a simulated scope built from the same reading (`tests/owon_fake.py`). Where
> the reading is a guess it is marked *inferred*. `python tools/hw_owon.py --list`, then `python tools/hw_owon.py --raw`, is the way to
> check it on a real VDS1022: please report the numbers it prints.

**Needs:** the **WinUSB driver** bound to USB `5345:1234` (install it with Zadig; this replaces OWON's libusb0 driver, which only OWON's
own software and the package can use), and no other program using the scope. The **FPGA firmware comes with the application**
(`app/assets/firmware/owon`, see its `NOTICE.txt`): the setting *FPGA firmware* starts with that folder and an empty stored value means
"the bundled one"; another file or folder (holding `VDS1022_FPGAV<n>_*.bin`) can be chosen.

**Opening.** The list of USB devices is searched for `5345:1234`; the first bulk OUT and bulk IN endpoints of interface 0 are taken from
the configuration descriptor; `GET_MACHINE` must answer 1 (a VDS2052 answers 3 and is refused); the 2002-byte flash is read; the hardware
version in it selects the FPGA generation (`V2.7.0` -> 3, `V2.6.0` / `V2.4.623` -> 2, other `V1.` / `V2.` -> 1, `V<n>.` -> n); if
`QUERY_FPGA` does not report 1 the image `VDS1022_FPGAV<n>_*.bin` is sent with `LOAD_FPGA` (the image size; the scope answers the frame
size) in numbered chunks of `frame size - 4` bytes, each preceded by its index and acknowledged with `S` and the same index; then the
start-up registers are written. A thread sends `SET_RUNSTOP 1` every 3 s while the link is idle (as the package does).

**Packets.** A command is `<I address><B size><value>` (little endian, size 1, 2 or 4) answered by `<B status><I value>`. Exceptions:
`READ_FLASH` (answered by the 2002 flash bytes), the FPGA chunks, and `GET_DATA` (below).

| Command | Address | Value |
|---|---|---|
| `SET_CHANNEL` CH1 / CH2 | `0x0111` / `0x0110` | `attenuator << 1 \| coupling << 5 \| on << 7`; attenuator in for range index 6 (5 V full screen) and up; coupling AC 0, DC 1, GND 2 (the package's constants; its own comment says the opposite for AC / DC) |
| `SET_ZERO_OFF` CH1 / CH2 | `0x010A` / `0x0108` | `flash compensation - offset codes x flash amplitude / 100`, clipped to 0 ... 4095 |
| `SET_VOLT_GAIN` CH1 / CH2 | `0x0116` / `0x0114` | the flash gain of the range |
| `SET_TIMEBASE` | `0x52` | prescaler = 100 MSa/s divided by the sample rate |
| `SET_ROLLMODE`, `SET_DEEPMEMORY`, `SET_PEAKMODE` | `0x0A`, `0x5C`, `0x09` | roll 0 / 1; memory 5100 (+3 in roll mode); peak 0 / 1 |
| `SET_PRE_TRG`, `SET_SUF_TRG` | `0x5A`, `0x56` | `2550 -+ position offset - 11`, `2550 +- position offset + 11` (5000 x (0.5 - position) samples) |
| `SET_EDGE_LEVEL`, `SET_FREQREF` | `0x2E` / `0x30`, `0x4A` / `0x4B` | level codes (`level / range + offset`) x 250: edge level as two bytes (level, level - 10; fall adds 10), reference level - 5 |
| `SET_SLOPE_THRED` | `0x10` / `0x12` | the two slope levels as two bytes |
| `SET_TRG_HOLDOFF` | `0x26` / `0x2A` | holdoff as mantissa (up to 1023) and decimal exponent, byte-swapped |
| pulse / slope width | `0x42`, `0x44` (FPGA 3+), `0x32`, `0x36`, `0x3A`, `0x3E` (FPGA 1, 2) | width in 10 ns steps (two words), or mantissa / exponent with a +-5 % window for "equal" |
| `SET_TRIGGER` | `0x24` | source (EXT) bit 0, edge direction bit 12, channel bit 13, mode bits 8 and 13, sweep bits 10-11 (auto 0, normal 1, once 2), pulse / slope condition bits 5-7 |
| `SET_MULTI` | `0x06` | 0 trigger out, 1 + (state << 8) fixed output, 2 trigger in (source EXT) |
| `GET_TRIGGERED`, `GET_DATAFINISHED`, `SET_FORCETRG` | `0x01`, `0x7A`, `0x0C` | channel mask of the trigger; non-zero when the frame is complete; 3 forces both channels |
| `GET_DATA` | `0x1000` | `0x04` (off) or `0x05` (on) per channel, CH1 in the low byte |

**Data.** `GET_DATA` is answered by one block of 5211 bytes per enabled channel (or 5 bytes starting with `E`: not ready, ask again
after 60 ms): an 11-byte header `<B channel><I time_sum><I period_num><H cursor>`, a 100-byte trigger buffer and 5100 signed 8-bit
samples (-125 ... +125 over the full screen height: 250 codes), `50` before, `5000` shown and `50` after the trigger. Volts =
`code / 250 x range - offset x range` (range at the probe tip, offset -0.5 ... +0.5).

**Inferred, not known:**

* *Frame alignment.* The 5000 shown samples start at buffer sample `50 + fine`, where `fine = 5000 - clip(cursor, 0, 5000)`, and the
  trigger is at index `5000 x position - fine`.
* *Roll mode.* The circular memory of 5120 samples is the last 5120 bytes of the block, the header cursor is the write index into it,
  and new samples are those between the previous and the present cursor.
* *The byte order of the two-level registers* (first value in the high byte), *what `GET_DATAFINISHED` returns when ready* (non-zero),
  *the 16-bit width of the "equal" pulse window* (the mantissa is limited to 975 so that it fits), *peak mode* (the samples are passed
  on as they come, odd = max, even = min).
* *Zero.* The registers get the scope's own flash calibration; *Calibrate* additionally measures the mean code of every range with the
  inputs **coupled to ground inside the scope** (no probe handling) and keeps it while the scope is open. The scope's flash is never
  written (`WRITE_FLASH` is never sent).

## What the scope needs (package link)

* **FPGA firmware at every power-up.** The scope forgets its FPGA image when unplugged; the package uploads it when it connects
  (`VDS1022(firmware=...)`). The application brings a set (`app/assets/firmware/owon`) and passes that folder when the setting is empty; others come from OWON's installer
  (`OWON_VDS_C2_Setup`, folder `fpga\vds1022\`, files `VDS1022_FPGAV<n>_*.bin`) or from the top-level `fwr` folder of the GitHub
  repository. In the scope's settings choose the file, or a folder: the package then picks the `VDS1022_FPGAV<n>_*.bin` that matches
  the FPGA version stored in the scope's flash. An empty setting means the bundled folder.
* **A libusb-compatible driver** (USB `5345:1234`). On Windows: OWON's libusb0 driver from its installer, or WinUSB installed with
  Zadig. Linux: access rights to the USB device (a udev rule).
* **One program at a time.** Close OWON's software. The package drives one scope per process (`VDS1022` is a singleton), so the
  application refuses a second connected VDS1022 source.

## Hardware limits

| | |
|---|---|
| Channels | CH1, CH2; EXT = the MULTI port as trigger input (TTL) |
| ADC | 8 bit, 250 steps over the screen height (-125 ... +125) |
| Frame | 5000 samples per channel |
| Sample rate | 100 MSa/s divided by an integer, 2.5 Sa/s ... 100 MSa/s (timebase 5 µs/div ... 200 s/div, 10 divisions per frame) |
| Ranges (full screen = 10 divisions, x1 probe) | 50 mV, 100 mV, 200 mV, 500 mV, 1, 2, 5, 10, 20, 50 V; multiplied by the probe ratio |
| Probe ratio | x1, x10, x100 (the package also accepts x20, x50, x500) |
| Coupling | DC, AC, GND |
| Offset | position of 0 V on the screen height, 0 ... 1 |
| Input voltage | **VDS1022: 40 V with a x1 probe; VDS1022I (isolated inputs): 400 V** |

The two models have the same electronics apart from the isolation; the model only changes the limits the application states.
After connecting, the serial number read from the scope (it starts with `VDS1022I` on the isolated model) is compared with the model
chosen in the settings; a scope whose serial does not match is flagged with a health note `warning` (in particular a scope set up as
VDS1022I that is not isolated).

## Calls used

| Step | Package call |
|---|---|
| connect | `VDS1022(firmware=<file or folder> or None)`; read `serial`, `version`, `vfpga` |
| channel on | `set_channel(CH1/CH2, range=V at the probe tip, offset=0..1, probe=ratio, coupling=AC/DC/GND)` |
| channel off | `on[channel] = False` (the package has no call for it; frames then leave the channel out) |
| timebase | `set_sampling(rate, roll=bool, peak=bool)`; the rate in force is read back from `sampling_rate` |
| trigger | `set_trigger(source, mode=EDGE/SLOPE/PULSE, condition=..., position=0..1, level=V or (high, low), width=s, holdoff=s, sweep=AUTO/NORMAL/ONCE)` |
| MULTI as output | `set_multi(0 / 1)` (TTL low / high) |
| frame | `fetch()` -> `Frames`; per channel `Frame.y()` (volts), `Frame.xlim` (time of the first sample relative to the trigger), `Frame.clipped()`; `Frames.clock` (perf counter, s) or `Frames.time()` (epoch, s) |
| trigger state | `get_triggered()` (auto sweep: was the frame triggered) |
| roll data | `read_iter()` (a generator of continuous `Frames` chunks) |
| force | `force_trigger()` |
| autoset | `autoset()`, then `on`, `probe`, `voltrange`, `voltoffset`, `sampling_rate` are read back |
| calibrate | `calibrate()` |
| flash backup | `read_flash()` |
| abort / close | `stop()`, `dispose()` |

Condition mapping: edge rise / fall -> `RISE` / `FALL`; pulse and slope -> `RISE_SUP` / `RISE_EQU` / `RISE_INF` (width >, =, <) and the
`FALL_*` equivalents. A pulse trigger with condition *rise* means a positive pulse; a slope *rise* is the time from the low to the high
level. The EXT input triggers on edges only.

**The flash memory is only read.** `write_flash` and `sync_flash` can destroy the factory calibration and are never called; the
"Save flash backup" action stores what `read_flash()` returns.

## How frames are read

* `fetch()` returns one frame per enabled channel. With *normal* / *once* sweep (and *Single*) the package waits inside `fetch()`
  until the scope has triggered; the application gives up after a short timeout by calling `stop()` (which ends the package's wait)
  and sends the settings again before the next frame, because `stop()` drops the package's queued commands. So *Stop*, setting changes
  and disconnecting work while the scope waits for a trigger.
* The time of a frame on the session clock comes from `Frames.clock` (the package's `time.perf_counter()` at the read, the same
  timeline as the session clock) or, without it, from `Frames.time()` (epoch) and the session's wall-clock anchor. The read marks the
  end of the frame; the trigger point is placed `(5000 - trigger index) / rate` before it. The time is therefore accurate to the
  USB read latency (milliseconds), not to a sample.
* The trigger index is `-xlim[0] * rate` (the package's frames have the trigger at time 0).
* With *auto* sweep `get_triggered()` tells whether the frame was triggered (status "Trig'd") or free-running ("Auto").
* *Invert* is applied by the application to the acquired samples; the trigger acts on the input signal before inversion.

## Roll mode

At slow timebases a bench scope shows a continuous trace. The application uses roll mode when the user chooses it or, with *auto*,
at 2.5 kSa/s and below (frames of 2 s and longer): `set_sampling(..., roll=True)` and then `read_iter()`, which yields the samples
acquired since the previous read. Consecutive chunks are joined on the session clock (a chunk that starts within 0.25 s of where the
previous one ended continues it exactly). The package documents roll reading up to about 100 kSa/s and raises an error when samples
were missed; three such errors in a row reconnect the scope.

## Autoset and calibration

* **Autoset** runs the package's `autoset()` (it switches both channels on and chooses range, offset and sample rate), reads the
  result back, sets an edge trigger on the first channel with the level half way between the minimum and maximum of a frame, and
  applies it.
* **Calibrate** runs the package's `calibrate()`: zero offset and zero amplitude of every range (not the gain), with **the probes
  disconnected**. The package saves the result as `<serial>-cals.json` next to its own module and uses it from then on; it does not
  write the flash. It takes up to a few minutes; the scope's settings are applied again afterwards.

## MULTI port

The MULTI connector is the trigger output while a channel is the trigger source (the package's default), the trigger input while
EXT is the source, or a TTL output set low / high (`set_multi`, the package's pass / fail mode) when the user chooses *out low* /
*out high*. Switching it high puts 5 V TTL on the connector; it is the only output the application can switch on this scope.

## Simulated scope

`SimScope` implements the same interface without hardware: CH1 a 1 kHz 0-3.3 V square wave with finite edges, ringing and noise, CH2 a
1 kHz sine of 1.8 Vpp, EXT a 1 kHz TTL pulse. It triggers on the selected source with edge / pulse-width / slope-time conditions,
position and holdoff, honours auto / normal / once sweep, roll mode, peak detect, coupling, probe ratio and range (8-bit quantisation
and clipping at the screen edges), and delivers frames in real time on the session clock.

## Status

**Not tried on a real scope.** Exercised against `SimScope` and a stand-in for the package (`tests/test_scope_core.py`). Unverified:
the frame timing from `Frames.clock`, the abort of a waiting `fetch()` with `stop()`, the channel switch-off through `on`, roll reading
speed and its error behaviour, the sample rate the package chooses at the slowest timebases (it computes the divider from at least
3 Sa/s), how `get_triggered()` reports a free-running frame, autoset and calibration results, the pass / fail output levels, and the
firmware upload with each firmware file.
