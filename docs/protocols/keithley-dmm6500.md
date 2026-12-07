# Keithley DMM6500 multimeter

**Link:** the meter has no serial port. Either **LAN**, a raw TCP socket to port 5025 (`TcpScpi`: commands end with `\n`, replies are
read up to `\n`, 3 s timeout), or **VISA** (`VisaScpi` with `pyvisa`; a USB-TMC or LAN resource such as
`USB0::0x05E6::0x6500::<serial>::INSTR`, termination `\n`, 3 s timeout). **Modules:** `devices/keithley.py: Dmm6500`
(simulated: `SimDmmLink`), `devices/scpi_links.py`. **Source:** public documentation of the DMM6500 SCPI command set; the TSP commands were checked on a real meter.

The meter has two **command sets** (front panel: MENU > System > Settings > Command Set; a change needs a reboot) and is delivered with
**TSP**. The driver asks `*LANG?` at open and speaks the one that answers (the `command set` note of the source says which): a TSP meter
rejects the SCPI commands below with a syntax error, so earlier versions, which only spoke SCPI, ended the connection and retried it
forever (the source cycled between *Connecting* and *Reconnecting*).

## Commands used

| Command | Meaning |
|---|---|
| `*IDN?` | `KEITHLEY INSTRUMENTS,MODEL DMM6500,<serial>,<firmware>`; must contain `6500` or `KEITHLEY` |
| `*LANG?` | active command set |
| `:SENS:FUNC "<function>"` | `VOLT:DC`, `VOLT:AC`, `CURR:DC`, `CURR:AC`, `RES`, `FRES`, `FREQ`, `PER`, `CAP`, `TEMP`, `DIOD`, `CONT` |
| `:SENS:<fn>:RANG:AUTO ON`, `:SENS:<fn>:RANG <value>` | auto range / fixed range in base units (functions with a range) |
| `:SENS:<fn>:NPLC <n>` | integration time in power-line cycles (DC voltage, DC current, resistance, four-wire resistance): speed F = 0.01, M = 1, L = 10 |
| `:SENS:FUNC?` | active function (read every 8th reading, so the front panel's choice is followed) |
| `:READ?` | one reading |
| `:SYST:ERR?` | error queue (up to 8 entries are read after the configuration) |

`<fn>` is the function's settings path: `VOLT`, `VOLT:AC`, `CURR`, `CURR:AC`, `RES`, `FRES`, `CAP`.

The same steps in the **TSP** command set (replies of `print(...)` end with a newline; everything else is a write):

| Command | Meaning |
|---|---|
| `dmm.measure.func = dmm.FUNC_DC_VOLTAGE` | the function: `FUNC_DC_VOLTAGE`, `FUNC_AC_VOLTAGE`, `FUNC_DC_CURRENT`, `FUNC_AC_CURRENT`, `FUNC_RESISTANCE`, `FUNC_4W_RESISTANCE`, `FUNC_ACV_FREQUENCY`, `FUNC_ACV_PERIOD`, `FUNC_CAPACITANCE`, `FUNC_TEMPERATURE`, `FUNC_DIODE`, `FUNC_CONTINUITY` (`TSP_FUNCTIONS`) |
| `dmm.measure.autorange = dmm.ON`, `dmm.measure.range = <value>` | auto range / fixed range in base units |
| `dmm.measure.nplc = <n>` | integration time (F = 0.01, M = 1, L = 10) |
| `print(dmm.measure.func)` | the active function, `dmm.FUNC_...` (every 8th reading) |
| `print(dmm.measure.read())` | one reading, e.g. `3.8275890589e-11` |
| `print(errorqueue.next())` | `code<TAB>message<TAB>severity<TAB>node ...`; `0<TAB>No error` when empty. Only entries with a negative code are reported (the queue also holds notices such as `4917 Reading buffer defbuffer1 is 0% filled`) |

Ranges offered: DC voltage 100 mV to 1000 V, AC voltage 100 mV to 750 V, DC current 10 µA to 10 A, AC current 100 µA to 10 A,
resistance 10 Ω to 100 MΩ (four-wire up to 10 MΩ), capacitance 1 nF to 1 mF.

## Sequences

* **Open:** `*IDN?`, `*LANG?`, then the stored configuration (`:SENS:FUNC`, range, NPLC - in TSP `dmm.measure.*`), then the error queue until it is empty.
  A setting the meter rejects does not end the connection: the errors are shown as the device's `warning` note.
* **Poll:** `:READ?` (TSP: `print(dmm.measure.read())`).

## Status

Tried on one real DMM6500 (firmware 1.7.11b, LAN, TSP command set): open, DC current with auto range and NPLC 1, 24 readings in 0.6 s, the error
queue, and the whole source staying connected. Exercised against `SimDmmLink` (SCPI and TSP), a fake socket and a fake `pyvisa`
(`tests/test_instruments_more.py`).
Unverified: the SCPI command set on a real meter, VISA, the TSP spellings of the functions other than DC current, the range lists, four-wire ranges,
reading speeds above NPLC 1.
