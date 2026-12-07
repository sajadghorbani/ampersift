# Tektronix DPO4034 oscilloscope (MSO / DPO4000 series)

A 350 MHz, four-channel digital phosphor oscilloscope with up to 2.5 GSa/s and record lengths from 1 k to 10 M points, controlled through
**PyVISA** over USB (USBTMC) or Ethernet (VXI-11). **Modules:** `devices/tek_dpo4000.py: TekDpo4000Device` (the driver), the hardware
profile `devices/specs.py: TEK_DPO4000_HW`; simulated: `devices/scope.py: SimScope(model="dpo4034")`. The worker, the store and the
Oscilloscope card are the same as for the other scopes ([owon-vds1022.md](owon-vds1022.md) describes what is shared).

> **Only connecting has been tried on a real scope.** The driver was written from the *MSO4000 and DPO4000 Series Programmer Manual*
> (077-0248-01, the exact commands below are the ones in it) and checked against a simulated instrument and a simulated `pyvisa`
> (`tests/tek_fake.py`) that follow the manual's syntax. A real DPO4034 (firmware v2.62) was opened over Ethernet (VXI-11, pyvisa-py) on
> 2026-10-23: `*IDN?`, the set-up commands `*CLS` / `HEADer OFF` / `VERBose ON` / `DATa:ENCdg SRIbinary`, `ACQuire:MAXSamplerate?` (2.5 GSa/s)
> and `*ESR?` (0) went through. Applying settings, the waveform transfer, triggers and the scope's own measurements are still open until
> someone runs them: start with `python tools/hw_tek.py --list` (it only looks), then `python tools/hw_tek.py --trace` (this one writes the
> acquisition settings).

## What it needs

* **PyVISA and a VISA backend**: `pip install pyvisa pyvisa-py` (pyvisa-py needs `pyusb` and a libusb library for USB-TMC), or NI-VISA /
  Keysight IO Libraries. The driver uses the default VISA library and falls back to `@py` (pyvisa-py).
* The scope connected by **USB** (resource `USB0::0x0699::0x0410::<serial>::INSTR`; Windows needs a USBTMC driver for it - TekVISA, NI-VISA or
  Keysight IO Libraries - or WinUSB with pyusb and libusb for pyvisa-py) or **Ethernet** (`TCPIP0::<host>::INSTR`, VXI-11: pyvisa-py alone
  is enough, no driver), not held by another program (close TekVISA's OpenChoice). The scope's settings (and the dialog that adds the
  scope) have a **Connection** choice: *Ethernet* shows an *IP address* field (on the scope: Utility > Utility Page > I/O > Ethernet
  Network Settings; it builds `TCPIP0::<address>::INSTR`), *USB or another VISA resource* shows the *VISA resource* field, and *Automatic*
  (the default) shows neither. *Test* (next to either field) asks the scope for its `*IDN?`; scripts pass
  `resource="TCPIP0::<address>::INSTR"`. The *VISA resource* can be typed, picked with *Detect…* (which
  lists the USB instruments and what each answers to `*IDN?`; VXI-11 has no discovery) or left empty: the driver then looks through
  `ResourceManager.list_resources()` (USB and LAN `INSTR` only; Tektronix vendor id `0x0699` first, serial ports never probed) and takes
  the first instrument that answers `TEKTRONIX,DPO4xxx` / `MSO4xxx`.
* **Timeout**: the setting defaults to 10 s and is never used below 10 s; while a waveform is transferred it is raised further with the
  size of the record (`10 s + bytes / 400 kB/s`).

## What the application does

The application's frame is **10 horizontal divisions of `record_length` points** around the trigger point and **10 vertical divisions**
per channel (the DPO4000's ADC spans ±5 divisions), so:

| Application | Scope |
|---|---|
| channel on / off | `SELect:CH<x> ON/OFF` |
| range (full screen) = 10 × volts/div at the probe tip | `CH<x>:SCAle` = range / 10 |
| offset (0 V position on the screen, 0 ... 1) | `CH<x>:POSition` = (offset - 0.5) × 10 divisions, `CH<x>:OFFSet 0` |
| coupling DC / AC / GND | `CH<x>:COUPling` |
| bandwidth full / 250 MHz / 20 MHz | `CH<x>:BANdwidth FULl / TWOfifty / TWEnty` |
| probe ratio | `CH<x>:PRObe:GAIN` = 1 / ratio, written only when it differs from what the probe reports (a TekVPI probe keeps its own) |
| invert | done in software by the application (`CH<x>:INVert` stays OFF) |
| record length 1 k ... 10 M | `HORizontal:RECOrdlength` (set before the scale: it limits it) |
| timebase (frame / 10) | `HORizontal:SCAle` |
| trigger position 0 ... 1 | `HORizontal:DELay:MODe OFF`, `HORizontal:POSition` in percent |
| acquisition mode | `ACQuire:MODe SAMple / PEAKdetect / HIRes / AVErage / ENVelope`, `ACQuire:NUMAVg` (2 ... 512, powers of two) |
| trigger *edge* | `TRIGger:A:TYPe EDGe`, `:EDGE:SOUrce`, `:EDGE:SLOpe RISe/FALL`, `:LEVel:CH<x>` |
| trigger *pulse* (width) | `TYPe PULSe`, `:PULse:CLAss WIDth`, `:PULSEWidth:SOUrce / POLarity / WHEn MOREthan\|LESSthan\|EQual / WIDth`, `:LEVel:CH<x>` |
| trigger *slope* (rise / fall time) | `TYPe PULSe`, `:PULse:CLAss TRANsition`, `:TRANsition:SOUrce / POLarity / WHEn SLOWer\|FASTer\|EQual / DELTatime`, `:UPPerthreshold:CH<x>`, `:LOWerthreshold:CH<x>` |
| sweep auto / normal | `TRIGger:A:MODe AUTO / NORMal` (single is `ACQuire:STOPAfter SEQuence`) |
| holdoff | `TRIGger:A:HOLDoff:TIMe` |
| Run / Stop / Single | `ACQuire:STOPAfter RUNSTop`/`SEQuence` and `ACQuire:STATE RUN`/`STOP` |
| Force | `TRIGger FORCe` |
| Autoset | `AUTOSet EXECute`, then `*OPC?` and a read-back of everything it changed |

Runt, logic, video, bus and the other trigger types, the serial analysis modules, Wave Inspector search, the scope's own math and zoom
are **not** controlled (they stay available on the scope's front panel).

**What the scope really has.** The scope rounds what it is told: scale steps, the timebase limit set by the record length
(2.5 GSa/s), what its probe is. After every `apply` the driver reads the state back (`effective`) and the worker adopts it, so the
controls, the saved settings and the screen show the scope's values (`ScopeWorker._adopt_effective`). A probe the scope will not
change is reported in the scope's info notes.

## Waveform transfer

The sequence of the manual: `DATa:SOUrce CH<x>`, `DATa:ENCdg SRIbinary`, `WFMOutpre:BYT_Nr 1` (2 in the Hi-res and Average modes, which
have the extra bits), `DATa:STARt 1`, `DATa:STOP <record length>`, the preamble in **one message**
`WFMOutpre:XINcr?;XZEro?;YMUlt?;YOFf?;YZEro?;NR_Pt?;PT_Fmt?`, then `CURVe?`, read as an IEEE 488.2 definite-length block
(`#<n><length><data>`; the encoding is signed, least significant byte first, so NumPy reads it directly) in 1 MB chunks. Then

* volts = `(code - YOFf) * YMUlt + YZEro`; time of point n = `XZEro + XINcr * n`, so the **trigger index** is `-XZEro / XINcr`, the
  sample rate `1 / XINcr`;
* in the Envelope mode (`PT_Fmt ENV`) the record holds (max, min) pairs; they are delivered as (min, max) pairs with the frame marked
  `peak`;
* the frame is read only when `ACQuire:NUMACq?` shows a new acquisition (so a *normal* sweep with no trigger waits, and a single
  sequence is read once it has finished); in continuous running the counter is checked again after a **quick** transfer (under 30 ms) and the
  read is repeated (twice at most) when another acquisition completed meanwhile, so that all channels come from one acquisition. A slow
  transfer (a long record, Ethernet) is not repeated: a free-running scope always completes another acquisition meanwhile, so it would be
  read three times over; its channels may then come from neighbouring acquisitions;
* a frame whose `TRIGger:STATE?` is `AUTO` is marked untriggered; a channel at the ends of the ADC range is marked clipped;
* the **header (preamble) is read once** and kept while the answer of one cheap query still holds - `HORizontal:SCAle?;POSition?;RECOrdlength?;
  DELay:MODe?`, `ACQuire:MODe?` and `CH<x>:SCAle?;POSition?;OFFSet?` of the channels read (about 8 ms) - so a change on the scope's front panel
  or from the application is picked up by the next frame; `BYT_Nr`, `DATa:STARt` and `DATa:STOP` are written (in one message) only when they
  change;
* the event queue is read about once a second (`*ESR?`, `ALLEv?` when an error bit is set) and kept in the info as `last_error`; errors
  while applying settings are raised as protocol errors with the scope's messages.

Records of 1 M to 10 M points take seconds over USB: raise the stall timeout of the source (default 5 s) if the watchdog complains.

**Speed over Ethernet (measured on a real DPO4034, firmware v2.62, pyvisa-py, 100 Mbit LAN, 2026-10-23).** A short query takes 2.3 to 2.6 ms and
a write 0.5 ms, so the dozen or so round trips of a frame cost about 40 ms. The waveform is what costs: the scope's VXI-11 server hands out
`CURVe?` in **4096-byte pieces** and each full piece took 35 to 75 ms to arrive (the 1.8 kB tail took 1 ms), so 10 000 points of one channel
took 90 to 140 ms (about 100 kB/s) and the scope, which has to be read between acquisitions, completed about 15 acquisitions a second. Two
channels at 10 000 points are therefore about 3 frames a second, however fast the LAN is. What helps: a record length of 1 k (a reply under 4 kB
is one small piece), only the channels in use, or USB (USBTMC) where the transfer is not cut into pieces by the VXI-11 server. The scope's raw
socket (port 4000) did not answer while its *Socket Server* (Utility > I/O) was probably off; it was not tried further.

**What the first driver did with it, and what it does now.** Measured with the driver itself (two channels, 10 000 points): **0.5 frames a
second**, 1.95 s per frame. Every `WFMOutpre` query costs 29 ms *inside the scope* (a short ordinary query 2.5 ms), so the 7-part preamble
cost 192 ms per channel *per frame*; `*ESR?` cost 22 ms per frame; and because a frame took longer than an acquisition, the "read it again for
a coherent set" rule fired every time and read the whole frame three times. The driver now reads the header once, the event queue about once a
second, each frame once when transfers are slow, and sets `SIO_TCP_SET_ACK_FREQUENCY` on the pyvisa-py socket (Windows delays the
acknowledgement of each 4 kB piece by up to 40 ms; with immediate acknowledgements 10 000 points of `CURVe?` took 44 ms steady instead of
94 ms, 81 to 123). The same arithmetic gives about 105 ms per frame (9 frames a second) for two channels at 10 000 points. *That figure is
a calculation from the measured pieces, not yet a measurement of the new driver on the scope.*

## Measurements

*Measurements ▸ By the scope* (the choice next to *Whole frame*) reads the scope's own measurement engine about once a second:
`MEASUrement:IMMed:SOUrce1 CH<x>`, `:TYPe <kind>`, `:VALue?`, `:UNIts?` for each selected parameter and enabled channel; 9.9E37
(the scope's "cannot measure") shows as "—". The kinds: frequency, period, peak-to-peak, amplitude, mean, RMS, max, min, high (top),
low (base), rise, fall, +width, -width, +duty, -duty, overshoot, cycle mean, cycle RMS. Programmatically:
`manager.scope_command(source_id, "measure", "CH1", ["freq", "pk2pk"])` -> `{"freq": (1000.0, "Hz"), ...}`.

## Limits of this integration

| | |
|---|---|
| Channels | CH1 ... CH4; no EXT / AUX trigger input, no MULTI port, no roll mode (the scope's own roll display is not read) |
| Coupling | DC, AC, GND; termination stays at 1 MΩ |
| Record lengths | 1 k, 10 k, 100 k, 1 M, 5 M, 10 M |
| Timebase | 1-2-4 steps from 400 ps/div (the list offers the 1-2-5 values too; the scope rounds to its own) |
| Ranges (full screen, x1 probe) | 10 mV ... 100 V (1 mV/div ... 10 V/div) |
| Calibrate, flash backup | not offered (the signal path compensation is run from the scope's own menu) |
| Highest input | 300 V RMS CAT II (check your probe's rating) |

## Tests

`tests/test_tek_dpo4000.py` (40 tests) covers identification, detection (USB, LAN, explicit, other instruments, no PyVISA, the `@py` fallback),
the profile and four-channel settings, the commands written for channels, horizontal, acquisition and the three trigger kinds, the
read-back and adoption, binary transfer and scaling (8 and 16 bit, envelope, clipping, 1 M points, long timeouts), acquisition states,
measurements, autoset, failures, and a worker / manager run; `tests/test_tek_ui.py` the dialog, the four-channel card, the new controls
and the scope-made measurements. All against `tests/tek_fake.py`, which is built from the manual and shows the driver follows it, not that
a real DPO4034 behaves the same.
