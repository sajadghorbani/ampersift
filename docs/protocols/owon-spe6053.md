# OWON SPE6053 power supply

**Link:** USB serial port, 115200 baud, 8N1; commands end with `\n`, replies are one line (`SerialScpi`). **Module:**
`devices/instruments.py: Spe6053` (simulated: `SimSpeLink`). Limits: 0-60 V, 0-5 A (300 W).
**Source:** the command set (`VOLT`, `CURR`, `OUTP`, `MEAS:ALL?` ...) is the one reported working on the same-family SPE6103;
OWON's SP / SPE programming manual describes the family.

## Commands used

| Command | Meaning |
|---|---|
| `*IDN?` | `OWON,SPE6053,<serial>,...`; the reply must contain `SPE` or `OWON` (another SPE model is accepted with a note that the SPE6053 limits apply) |
| `VOLT?`, `CURR?`, `OUTP?` | voltage setpoint, current limit, output state (`ON` / `OFF`, `1` / `0`) |
| `MEAS:ALL?` | measured `volts,amps` |
| `VOLT <v>`, `CURR <a>` (3 decimals) | set voltage / current limit, only inside 0-60 V / 0-5 A |
| `OUTP ON`, `OUTP OFF` | switch the output |

## Sequences

* **Open:** `*IDN?`, `VOLT?`, `CURR?`, `OUTP?`. **Nothing is written**: connecting never changes the output, voltage or limit.
* **Poll:** `MEAS:ALL?` gives V and I (P = V * I); every third cycle the setpoints and the output state are read again, so changes
  made on the front panel are followed. Recorded channels: `V`, `I`, `P`, `Vset`.
* **Control:** `VOLT`, `CURR` and `OUTP` only on a user action (the control page, or a Sweep program that sets the
  voltage). The first output-ON per device and session asks for confirmation; a program never switches the output on by itself.

## Status

Not tried on a real SPE6053; exercised against `SimSpeLink` (`tests/test_instruments.py`). Unverified: the command set on this
exact model, behaviour while the output is on, serial timing.
