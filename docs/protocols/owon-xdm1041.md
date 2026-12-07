# OWON XDM1041 multimeter

**Link:** USB serial port (shown as a COM port), 115200 baud, 8N1; every command ends with `\n`, every reply is one line ending with
`\n` (`SerialScpi`, 1.5 s reply timeout). **Module:** `devices/instruments.py: Xdm1041` (simulated: `SimXdmLink`).
**Source:** OWON "XDM1041 & XDM2041 Digital Multimeter Programming Manual".

## Commands used

| Command | Meaning |
|---|---|
| `*IDN?` | identification, `OWON,XDM1041,<serial>,<firmware>,...`; the reply must contain `XDM`, otherwise the port belongs to another device |
| `CONF:VOLT:DC [range]`, `CONF:VOLT:AC`, `CONF:CURR:DC`, `CONF:CURR:AC`, `CONF:RES`, `CONF:FRES`, `CONF:CAP` | select the function; the optional argument is a range in base units (`0.5`, `5`, `50`, `0.0005`, `5E6`) or `AUTO` |
| `CONF:FREQ`, `CONF:PER`, `CONF:DIOD`, `CONF:CONT` | functions without a range |
| `CONF:TEMP:RTD`, then `TEMP:RTD:UNIT C` | RTD temperature in °C |
| `RATE F`, `RATE M`, `RATE L` | fast / middle / slow reading speed |
| `FUNC?` | the active function (`"VOLT"`, `"VOLT AC"`, `"CURR"`, `"CURR AC"`, `"RES"`, `"FRES"`, `"FREQ"`, `"PER"`, `"CAP"`, `"TEMP"`, `"DIOD"`, `"CONT"`) |
| `MEAS1?` | one reading, a number in scientific notation (`+3.300000E+00`) |

Ranges offered (from the manual): DC / AC voltage 0.5, 5, 50, 500 V and 1000 V (DC) / 750 V (AC); DC / AC current 500 µA, 5 mA,
50 mA, 500 mA, 5 A, 10 A; resistance 500 Ω to 50 MΩ (four-wire up to 50 kΩ); capacitance 50 nF to 50 mF.

## Sequences

* **Open:** `*IDN?`, then the stored configuration: `CONF:<function> <range>` and `RATE <speed>`.
* **Poll:** `MEAS1?` per reading (the interval is `poll_s` and the meter's speed); every 8th reading `FUNC?` first, so a function
  chosen on the front panel is followed (the unit of the trace changes from that reading on). An overload is a huge number or text
  and is stored as NaN (a gap in the trace).
* **User commands:** function, range and speed changes send the commands above.

## Status

Not tried on a real XDM1041; exercised against `SimXdmLink` (`tests/test_instruments.py`). Unverified: reading speed per `RATE`,
overload values, the exact `FUNC?` spellings.
