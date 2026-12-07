# East Tester ETP3005A power supply (ETP3000A series)

**Link:** RS-232 (DB9 female on the back of the supply; a USB-RS232 adapter on a PC), **9600 baud, 8 data bits, 1 stop bit, no parity**.
**Modules:** `devices/east_tester.py: EtpLink`, `EtpSupply` (simulated: `SimEtpLink`). Models of the series (`specs.PSU_MODELS`, all with the
same protocol): ETP1503A (15 V / 3 A), ETP1506A (15 V / 6 A), ETP3003A (30 V / 3 A), **ETP3005A (30 V / 5 A)**, ETP3010A (30 V / 10 A),
ETP6003A (60 V / 3 A), ETP6005A (60 V / 5 A).
**Sources:** the manufacturer's "Programmable DC power supply SCPI communication protocol documentation" and the ETP3000A series user
manual. **Not tried on a real supply.** The protocol document gives no example of any reply, no units for the numbers and does not say
whether a set command is answered; everything about replies below is an assumption that the driver checks instead of trusting.

## Framing

USB / RS-232 frames have no header, no checksum, and end with LF (`0x0A`) or CRLF. The link sends `<command>\n` and reads one reply
line (up to LF; CR / LF are stripped), with a 2 s timeout. It keeps at least 0.2 s between two commands (East Tester's note for its
other instruments says more than 200 ms; unverified for this supply) and discards whatever is in the input buffer before every query,
so an answer to a set command is never taken for the answer to the next query. A missing answer to a query is a
`DeviceProtocolError` with the hint "Check the cable (RS-232 DB9: a USB-RS232 adapter), 9600 baud, and that the supply is switched on".

## Commands used

| Command | Reply | Meaning |
|---|---|---|
| `*IDN?` | text | any non-empty answer is accepted; if it contains none of `ETP`, `EAST`, `ZHONGCHUANG` the source gets the note "the answer does not look like an East Tester ETP supply" |
| `SOUR:VOLT?`, `SOUR:CURR?` | number | voltage setpoint, current limit |
| `READ:ALL?` | two numbers | measured voltage and current (P = V * I) |
| `READ:SPEV?`, `READ:SPEI?` | number | rated voltage / current (compared with the model's limits; more than 5 % apart is a warning) |
| `SOUR:VOLT <v>` (2 decimals), `SOUR:CURR <a>` (3 decimals) | none expected | set voltage / current limit, only inside 0 .. the model's limit |

Never sent: `*RST` (factory settings), `SOUR:M1` / `M2` / `M3` and `SOUR:APPLY` (stored settings), `READ:REV?` / `READ:REI?` /
`READ:REP?` (not needed: `READ:ALL?` has both values).

## Reply parsing

A reply is parsed tolerantly: the first numbers in the line are taken (`[-+]?\d+(\.\d+)?([eE][-+]?\d+)?`), whatever separates them and
whatever labels or units surround them. `12.34,1.234`, `12.34V,1.234A`, `12.34 V  1.234 A`, `V=12.34 I=1.234` and `+1.234E+01;1.234`
all give 12.34 V / 1.234 A; a unit with the SI prefix `m` (`12340mV`, `1234mA`) is converted. `READ:ALL?` needs two numbers, a single-value
query one. Anything else (no number, one number where two are needed, `ERR 05`) is a `DeviceProtocolError` that quotes the raw reply. A
value more than twice the model's rating (for example a supply that reports millivolts without a unit) is refused as implausible
instead of being recorded. Connecting with a rating that cannot be read still works; the failure is shown as the source's `warning`.
`tools/hw_instruments.py --etp COMx --show-frames` prints every command and reply, which is what to send along when a reply is rejected.

## No output switch

The front panel has a power button, V-Set, I-Set, OK, M1 and a knob - no output on/off button - and the protocol has no output command:
**the output is live whenever the supply is powered.** In the application:

* `state()["output"]` is always `True` while connected; `EtpSupply.set_output(...)` raises "The ETP supplies have no output switch: the
  output is on while the supply is powered. Use its power button." for on and for off, and `SourceManager.set_dut_power` refuses with
  the same message without touching the supply (also while it is not connected).
* The Device Control page shows a disabled button "Output: always on" (tooltip with the reason), asks for no confirmation and its
  status line does not mention an output state. The sidebar card shows no ON / OFF pill.
* Sweep programs run as on any supply (set-voltage steps); the end action "Switch the output off" is greyed out and a program
  that asks for it ("then off") is refused with the reason.

## Sequences

* **Open:** `*IDN?`, `SOUR:VOLT?`, `SOUR:CURR?`, `READ:SPEV?`, `READ:SPEI?`. **Nothing is written.**
* **Poll:** `READ:ALL?`; every third cycle `SOUR:VOLT?` and `SOUR:CURR?`. Channels `V`, `I`, `P`, `Vset`. With 0.2 s between commands about
  three readings per second are the most to expect.
* **Control:** only on a user action or a Sweep step: `SOUR:VOLT`, `SOUR:CURR`.

## Status

Not tried on a real ETP supply; exercised against `SimEtpLink` (two reply layouts: plain numbers and unit-suffixed numbers) and a fake
serial port (`tests/test_etp.py`). Unverified: the reply formats and units, whether set commands are answered, the 0.2 s gap, whether a
USB-RS232 adapter needs a null-modem (the manual only says pins 2, 3 and 5 are used), the `*IDN?` text.
