# Nordic Power Profiler Kit II (PPK2)

**Link:** USB CDC serial port (Nordic VID `0x1915`; Windows names it "nRF Connect USB CDC ACM"). Driven through the `ppk2-api`
package (`ppk2_api.PPK2_API`, tested with 0.9.2); the port is opened at 9600 baud, which the device ignores (USB CDC).
**Modules:** `devices/transports.py: Ppk2Transport`, `devices/ppk2_decode.py` (sample decoder).

## Commands

A command is a few raw bytes (the first is the opcode); there are no line terminators. Opcodes used:

| Bytes | Opcode | Used for |
|---|---|---|
| `19` | `GET_META_DATA` | read the calibration text (`R0..R4`, `GS0..4`, `GI0..4`, `O0..4`, `S0..4`, `I0..4`, `UG0..4`, `HW`, ..., ends with `END`) |
| `11 02` / `11 01` | `SET_POWER_MODE` | source meter (`02`) / ampere meter (`01`) |
| `0d hi lo` | `REGULATOR_SET` | source voltage: `diff = mV - 800 + 32`, `hi = 3 + diff // 256`, `lo = diff % 256`; 800-5000 mV |
| `0c 01` / `0c 00` | `DEVICE_RUNNING_SET` | switch the DUT supply on / off (source mode) |
| `06` / `07` | `AVERAGE_START` / `AVERAGE_STOP` | start / stop the continuous measurement stream |

## Opening

1. `AVERAGE_STOP`, wait 150 ms, discard everything on the line until it has been quiet for 150 ms (a previous session may still be
   streaming; binary samples would corrupt the text metadata).
2. `GET_META_DATA` (up to five attempts): without calibration data the connection is refused, because uncalibrated currents would
   be wrong.
3. Source mode: `SET_POWER_MODE` source, `REGULATOR_SET` to the configured voltage, optionally DUT power on. Ampere mode:
   `SET_POWER_MODE` ampere, `REGULATOR_SET` to the reference voltage.
4. `AVERAGE_START`.

Closing sends `AVERAGE_STOP` and, in source mode with the option set, DUT power off.

## Sample stream

100 000 samples per second as little-endian `uint32` frames:

| Bits | Content |
|---|---|
| 0-13 | ADC value (times 4 gives counts) |
| 14-16 | measurement range 0-4 (larger values are clamped to 4) |
| 18-23 | 6-bit rolling sample counter |
| 24-31 | logic inputs D0-D7 |

Current per sample, with the range `r`: `rwg = (adc*4 - O[r]) * (adc_mult / R[r])`,
`I = UG[r] * (rwg * (GS[r]*rwg + GI[r]) + S[r]*(Vdd/1000) + I[r])`, `adc_mult = 1.8 / 163840`; `Vdd` is the source voltage
(updated with every `REGULATOR_SET`). A calibration value that is missing, `-nan` or zero falls back to the factory default
(`R = 1031.64, 101.65, 10.15, 0.94, 0.043`). The spike filter of the library (IIR filters with alpha 0.18 / 0.06 around range
changes, 3 samples) is reproduced vectorised and verified sample by sample against the library.

The sample counter is trusted only after it was seen to increase by exactly one between consecutive samples; then jumps are
reported as lost samples, otherwise loss detection falls back to timing.

## Status

Verified on a real PPK2 in ampere mode, read-only: opening and calibration, the 100 kSa/s stream, the decoder against the
library's, the sample counter (see [HARDWARE_VALIDATION](../HARDWARE_VALIDATION.md)). Not tried on hardware: source mode, the
`REGULATOR_SET` and `DEVICE_RUNNING_SET` commands, range switching under load.
