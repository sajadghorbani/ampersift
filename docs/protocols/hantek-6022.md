# Hantek 6022BE / 6022BL oscilloscope

A two-channel, 8-bit USB oscilloscope without a display of its own. Unlike the OWON, **it is driven natively**: this application talks
to it over USB itself (no vendor package, no `pyusb`). **Modules:** `devices/hantek6022.py: Hantek6022Device` (the driver),
`devices/fx2.py` (the firmware loader), `devices/usbnative.py` (WinUSB through `ctypes` on Windows, libusb-1.0 elsewhere), the hardware
profile `devices/specs.py: HANTEK_6022_HW`; simulated: `devices/scope.py: SimScope(model="hantek6022be")`. The worker, the store and
the Oscilloscope card are the same as for the OWON (see [owon-vds1022.md](owon-vds1022.md) for what is shared).

> **Verified on a real 6022BE (2026-10-20; see [HARDWARE_VALIDATION.md](HARDWARE_VALIDATION.md)).** Everything below was
> exercised on one physical scope: the two-identity WinUSB setup (see
> [HANTEK_WINUSB_SETUP.md](HANTEK_WINUSB_SETUP.md)), firmware load, all sample rates from 16 MSa/s to 1 kSa/s, the decimated
> rates (verified at 100 Sa/s: error-correct 50 s frame from a 100 kSa/s stream), all six ranges, both channels, probes,
> rise/fall triggers, sweeps auto / normal / once, force trigger (with a fix, below), roll mode with continuous chunks,
> autoset and the zero calibration. `tools/hw_hantek.py` reports 30 of 30 frames at 500 kSa/s. **One protocol difference from
> this document: the sigrok `<fx2lafw>` firmware refuses `0xA2` (EEPROM) with a STALL** - the driver reports it as
> "this firmware does not give access to the EEPROM". Reading the EEPROM needs Hantek's own or an OpenHantek firmware.

## What the scope needs

* **Its firmware, at every power-up.** The FX2 chip has no non-volatile program: the host loads it into RAM (`fx2.py`: CPU held in
  reset through CPUCS 0xE600, image written with request 0xA0 in 4 kB chunks and read back for verification, reset released). The
  scope then leaves the USB bus and returns with the instrument's ids. **The sigrok project's firmware comes with the application**
  (`app/assets/firmware/hantek`: `fx2lafw-hantek-6022be.fw` and `fx2lafw-hantek-6022bl.fw` from sigrok-firmware-fx2lafw-bin-0.1.7, GPL-2+; the
  licence texts and the source offer are in that folder) and is what the *Firmware* field starts with. Choose another file, or a folder, in the
  scope's settings (an OpenHantek6022 `.hex`, Hantek's own); an empty stored setting means the bundled one, and the search also covers the usual
  install folders (`%APPDATA%\ippk\firmware`, `Program Files\OpenHantek6022`, `...\sigrok`, `...\PulseView`). Intel HEX (by content) and raw images (loaded at address 0) are accepted; data outside the 16 kB the chip lets the
  host write is refused.
* **The WinUSB driver, for both identities.** On Windows install WinUSB with Zadig (<https://zadig.akeo.ie>) for the scope **without**
  firmware (`04B4:6022` BE / `04B4:602A` BL) **and** after it has loaded (`04B5:6022` / `04B5:602A`; `1D50:608E` with sigrok's
  firmware, where the model is told by the device version). After the first upload the second identity appears: bind WinUSB to it
  too - **this one cannot be pre-installed, it only exists on the bus after the first firmware upload**. The full walk-through with
  the registry state and the troubleshooting table is in [HANTEK_WINUSB_SETUP.md](HANTEK_WINUSB_SETUP.md).
  Linux: libusb-1.0 and a udev rule. Only one program can use the scope: close OpenHantek and PulseView.
* **The right firmware family.** The two families use different sample-rate codes (below), so *Firmware family* in the settings says
  which one the file is: *sigrok* (also Hantek's own firmware) or *OpenHantek6022*; *Detect from the file name* reads `fx2lafw` /
  `sigrok` as sigrok and `dso6022` / `openhantek` as OpenHantek, and treats anything else as sigrok.

## Protocol

All requests are vendor requests on the control endpoint, with `wValue = wIndex = 0` and a one-byte payload.

| Request | Meaning | Payload |
|---|---|---|
| `0xA0` | FX2 boot loader: write / read RAM at `wValue`; CPUCS at 0xE600 | image data / 1 (reset) / 0 (run) |
| `0xE0`, `0xE1` | gain of CH1, CH2 | 1, 2, 5 or 10 = ADC span ±5, ±2.5, ±1, ±0.5 V |
| `0xE2` | sample-rate code | firmware family dependent, see below |
| `0xE3` | start (1) / stop (0) sampling | |
| `0xA2` | read the EEPROM (calibration values and serial number), 256 bytes; never written | |

Never sent: the channel-count and coupling registers (`0xE4`, `0xE5`): both channels are always sampled and the scope is DC only.

Samples arrive on bulk endpoint `0x86`, both channels interleaved (CH1, CH2, CH1, CH2, ...) as offset-binary bytes (128 = 0 V), as
fast as the host reads them. The first 1024 bytes after a start are discarded.

### Sample-rate codes

| Rate | sigrok / stock firmware | OpenHantek6022 firmware |
|---|---|---|
| 16, 8, 4 MSa/s | code 16, 8, 4 | 15 MSa/s (code 15) and 10 MSa/s (code 10) stand in for 16 and 8 |
| 2 MSa/s | 4 MSa/s averaged by 2 | 10 MSa/s averaged by 5 |
| 1 MSa/s | code 1 | 10 MSa/s averaged by 10 |
| 500, 200, 100 kSa/s | codes 50, 20, 10 | 10 MSa/s averaged by 20, 50, 100 |
| 50, 20, 10 kSa/s | 100 kSa/s (code 10) averaged by 2, 5, 10 | 5, 2, 1 MSa/s (codes 5, 2, 1) averaged by 100 |
| 5 kSa/s and below, to 10 Sa/s | 100 kSa/s (code 10) averaged by 20 ... 10000 | 1 MSa/s (code 1) averaged by 200 for 5 kSa/s, then the kSa/s codes 140 ... 102 (400 ... 20 kSa/s) averaged by 200 ... 2000 |

A rate the chosen firmware cannot make exactly is replaced by the nearest one it can, and the scope's info notes say so; every frame
carries the rate it really has. These tables are my reading of the two projects' public sources and are the part most likely to need
a correction on real hardware. Averaging is an integer decimation in software and also reduces noise.

## What the driver does

* **A reader thread** drains endpoint `0x86` into a ring buffer continuously: the FX2 has only a few kilobytes of FIFO, so a host that
  stops reading loses samples. A scope that sends nothing for four read timeouts in a row is reported as disconnected.
* **Software trigger.** There is no hardware trigger. The newest samples are searched for an edge (rising or falling, with hysteresis,
  on CH1 or CH2, at the set level); the frame of 5000 samples is cut so that the trigger point sits at the set position. Sweeps: *auto*
  (a free-running frame after a couple of frame times without a trigger, flagged untriggered), *normal* (waits), *single* (one frame,
  re-armed by applying settings), *force*. Trigger holdoff and pulse / slope modes do not exist.
* **Roll mode** for slow timebases delivers the stream as it is, in chunks that follow each other exactly.
* **Ranges.** The ADC has four spans; the ranges 5 V and 10 V full screen use ±2.5 V and ±5 V spans, 2 V uses ±1 V, and 1 V, 0.5 V and
  0.2 V all use the ±0.5 V span (the two smallest zoomed in software, so they show coarser steps). Probe ratios multiply the ranges.
* **Clipping** is flagged per frame when a channel sits at the ADC's limits.
* **Zero.** Volts are computed from the nominal zero (code 128) and the nominal gain. *Measure zero offset…* (Acquisition tab, Device
  Control) measures the zero of both inputs at every gain with the inputs shorted, and keeps it while the scope is connected. The
  factory values in the EEPROM are **not** used and the gain is not calibrated: expect an error of a few percent on the amplitude.

## Limits

| | |
|---|---|
| Channels | CH1, CH2; no external trigger input, **no MULTI port** |
| ADC | 8 bit |
| Frame | 5000 samples per channel |
| Sample rate | 10 Sa/s ... 16 MSa/s (sigrok) / 15 MSa/s (OpenHantek); two channels at 16 MSa/s need about 32 MB/s, near what USB 2.0 carries: a rate the USB link cannot carry is refused with a hint to lengthen the timebase |
| Ranges (full screen, x1 probe) | 0.2, 0.5, 1, 2, 5, 10 V (the figures printed on the scope are per division: 20 mV ... 1 V) |
| Coupling | DC only (AC coupling needs a hardware modification of the scope) |
| Trigger | edge, rising / falling, CH1 or CH2, in software |
| Peak detect, MULTI, slope / pulse trigger, holdoff | not available (refused with the reason, never ignored) |
| Highest input | 35 V with a x1 probe (check the printing on your scope) |

## What can go wrong

| Message | Meaning |
|---|---|
| *No Hantek 6022BE found on USB* | not connected, no WinUSB driver bound (the hint explains Zadig), or another program holds it; a 6022BL is named when that is what is connected |
| *is bound to the '...' driver, not WinUSB* | install WinUSB with Zadig for that USB id |
| *needs its firmware and none was found* | give the firmware file or folder in the settings |
| *firmware cannot be used* | not Intel HEX / not a raw image / larger than the chip's RAM |
| *did not come back after the firmware was loaded* | wrong firmware for this model, or WinUSB is missing for the id the scope has *after* the upload |
| *refused request 0xE2* | the firmware does not know that sample-rate code: set *Firmware family* correctly |
| *stopped sending samples* | the scope was unplugged or crashed; reconnect |

## Trying it on a real scope

`python tools/hw_hantek.py --list` only looks: it lists the Hantek scopes on USB and which driver each is bound to. Then
`python tools/hw_hantek.py --model hantek6022be --firmware <file or folder> --save-eeprom eeprom.bin` opens the scope (loading the
firmware when needed), fetches frames with safe settings (both inputs DC, the 10 V range) and prints min / max / mean / frequency per
channel; `--zero` measures the zero offset (asks first: short the inputs). `--simulate` runs the same script against the simulated chip.
Please report what a real 6022 does differently (the rate codes and the first-kilobyte flush are the most likely to need a change).

## Tests

`tests/test_hantek.py` (44 tests) covers the USB error mapping, the HEX / raw firmware loader and the upload, the hardware profile and the
refusals, both rate tables, the gain registers, opening (cold, warm, every failure), triggered frames, sweeps, slow rates, roll mode,
clipping, unplugging, autoset, zero measurement, the EEPROM read, and a worker and manager run, all against `tests/hantek_fake.py`.
`tests/test_hantek_ui.py` checks the dialog, the settings tabs and the Device Control page. None of this proves that a real 6022 behaves
the same way.
