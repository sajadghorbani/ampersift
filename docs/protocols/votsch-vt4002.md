# Vötsch VT 4002 climate chamber

**Link:** RS-232 serial port, 9600 baud, 8 data bits, 1 stop bit, no parity (the controller's default; changeable on the chamber, see its
controller manual). The chamber is a **slave**: it answers only a request, one reply per frame, and never speaks unasked.
**Modules:** `devices/vt4002.py: Vt4002Link`, `Vt4002` (simulated: `SimVt4002Link`), `devices/temperature_program.py` (programs).
**Sources:** Vötsch "Operating instructions VT 4002, VT 4004, VT 7004" (05.1996), Appendix A *ASCII protocol*; the community drivers
[Embida/pyVT4002](https://github.com/Embida/pyVT4002) and [t2ft/VTSimple](https://github.com/t2ft/VTSimple) (the latter written against a
real VT 4002).

## Frame format

```
$ <address> <command> <fields> <CR>          request  (address: 2 digits, "00" unless changed; <CR> = 0x0D, no line feed)
<reply> <CR>                                  reply
```

Numbers are 6 characters with one decimal: `0010.0`, `-005.2`. The link waits at least 100 ms between frames, clears the input
buffer before a request and waits up to 2 s for a reply ending in `<CR>`.

## Commands used

| Request | Reply | Meaning |
|---|---|---|
| `$00I<CR>` | `<nominal> <actual>` pairs, a space, the digital bits | read the chamber |
| `$00E <nominal 0> ... <nominal n-1> <digital bits><CR>` | `0` | write setpoint and outputs |
| `$00F<CR>` | `<error number> <text>` | read the active error (when the alarm bit is set) |
| `$00Q<CR>` | error counter | quit the active error |

The manual also defines `$00U` (gradient up / down speed of the temperature; its unit is not stated, so it is **not used**) and
`$00P<nnnn>` (start the chamber's own automatic program `nnnn`, `0000` stops it; not used: programs run in this application).

### The read reply

Pairs of `<nominal> <actual>` for the analog channels (channel 0 = temperature, then Pt100 1-4 in the manual's example), then the digital
bits. The manual's example (`$00I`):

```
0010.0 0011.2 0000.0 0011.2 0000.0 0011.2 0000.0 0011.2 0000.0 0011.2 0101010101010100<CR>
```

Digital bits of the manual's configuration (16): 0 on (not used), **1 start**, **2 AL-ERROR** (input), **3 Temper**, 4 add. dehumidification,
5 CO2 cooling, 6 free out 1, 7 free out 2, 8-10 free in 1-3 (inputs), 11-13 AdjTempHi / AdjTempUn / AdjTempSp, 14-15 fill.

The layout depends on the chamber's configuration: the VTSimple driver sees a **130 character** reply on a real VT 4002 (7 analog pairs
and 32 bits), the pyVT4002 driver an 11 field reply. The application therefore parses generically: whitespace separated tokens; the last
token, made only of `0` / `1` and at least 16 characters long, is the digital block; the other tokens are numbers taken in pairs;
pair 0 is the chamber temperature (nominal, actual); *running* is bit 1, *alarm* is bit 2. A reply that does not fit is a protocol
error that quotes the raw reply.

### The write frame

One nominal per analog pair of the read reply, then the digital block. The manual: *if you set a nominal value you must switch on the
digital output with the same name* (Temper, bit 3), unused channels are filled with `0000.0`, and the input bits are not writable. The
frame is built from the **last read state** so that nothing else changes:

* the first nominal is the new setpoint (or the nominal as read when only the start bit changes), the other nominals are `0000.0`;
* the digital block is the one just read, with the input bits (2, 8, 9, 10) set to 0 and Temper (bit 3) set to 1;
* the **start bit (1) is left as read**; only an explicit start / stop request sets or clears it.

The digital block of a write has the **same length as the one read** (bit 0 included), as in the VTSimple driver's frame (7 nominals
and 32 bits on a real VT 4002). The manual's printed write example (`$00E 0010.0 0000.0 0000.0 0000.0 0000.0 101010100010100`) shows only
15 bits - exactly bits 1-15 of its own table - so it leaves out the unused bit 0; the chamber's reaction to a frame with 15 bits is not known.

Example for the manual's configuration, setpoint 25 °C, chamber stopped with all other outputs off: `$00E 0025.0 0000.0 0000.0 0000.0 0000.0 0001000000000000<CR>`
followed by the check that the reply is `0`.

## Sequences

* **Open:** one `$00I`. **Nothing is written** - connecting never starts the chamber or changes its setpoint. If the alarm bit is set the
  error text (`$00F`) is shown as the device's warning.
* **Poll:** `$00I` every `poll_s` (default 2 s) gives the actual temperature (`T`) and the nominal (`Tset`); the error text is refreshed
  while the alarm stays set.
* **Control (user actions only):** a setpoint change and Start / Stop each send one `E` frame built as above, followed by a read; the
  setpoint is limited to the range configured for the source (default -40 to 180 °C, 0.1 °C resolution). The first Start per device and
  session asks for confirmation. A Temperature Chamber Control program sets setpoints on schedule; it never starts the chamber (only its
  end action *stop chamber* ever switches it off). An error is quit (`$00Q`) only by an explicit user action.

## Status

Not tried on a real chamber. The frames follow the manual's appendix and the two community drivers; exercised against `SimVt4002Link`
(both reply layouts) and the manual's example frames (`tests/test_chamber.py`). Unverified: the frame layout of this chamber's
controller (the generic parser and the `0` acknowledgement check are the safeguards: a different layout ends in a clear error, not a
silent write), whether Temper (bit 3) must be set on this configuration, the reply to `$00F` / `$00Q`. Check it first with
`python tools/hw_instruments.py --chamber COMx --show-frames`, which only reads.
