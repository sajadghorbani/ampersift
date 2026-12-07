# Korad KD3005P power supply

**Link:** USB serial port, 9600 baud, 8N1 (the rate reported for KA-series units in the community notes; not confirmed for this unit).
**Modules:** `devices/korad.py: KoradLink`, `Kd3005p` (simulated: `SimKoradLink`). Limits: 0-30 V, 0-5 A.
**Source:** the KA-series remote syntax ("Korad KA3005P I/O commands" notes; Korad's KD3000/6000P manual refers to the same syntax).

## Framing

ASCII **without line terminators**: a command is sent as it is, a reply is whatever the supply sends within a few tens of
milliseconds. The link waits 60 ms after every command (the supply needs about 50 ms between commands), clears the input buffer
before a query, and treats a reply as complete when nothing arrived for 40 ms (at most 0.7 s). Replies are decoded as Latin-1.

## Commands used

| Command | Reply | Meaning |
|---|---|---|
| `*IDN?` | text with the model name and `SN:<serial>` | must contain `KORAD`, `KD3`, `KA3` or `RND` |
| `VSET1?`, `ISET1?` | number as text | voltage setpoint, current limit |
| `VOUT1?`, `IOUT1?` | number as text | measured voltage, current |
| `STATUS?` | one byte | bit 6 = output on (bit 0 = constant-voltage mode) |
| `VSET1:<v>` (2 decimals), `ISET1:<a>` (3 decimals) | none | set voltage / current limit, only inside 0-30 V / 0-5 A |
| `OUT1`, `OUT0` | none | output on / off |

## Sequences

* **Open:** `*IDN?`, `VSET1?`, `ISET1?`, `STATUS?`. **Nothing is written.**
* **Poll:** `VOUT1?`, `IOUT1?` (P = V * I); every third cycle `VSET1?`, `ISET1?`, `STATUS?`. Channels `V`, `I`, `P`, `Vset`.
* **Control:** only on a user action, with the same confirmation rule for the first output-ON as the other supplies.

## Status

Not tried on a real KD3005P; exercised against `SimKoradLink` (`tests/test_instruments_more.py`). Unverified: the baud rate, the
reply formats, whether this firmware answers `*IDN?`.
