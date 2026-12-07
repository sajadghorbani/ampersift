# UART log sources

**Link:** any serial port through `pyserial` (`devices/transports.py: SerialTransport`); the settings are the user's: baud rate,
data bits 5-8, parity N/E/O/M/S, stop bits 1 / 1.5 / 2, XON/XOFF, RTS/CTS, DSR/DTR. Reads use a 20 ms timeout and take whatever is
waiting. Nothing is ever written to a UART source.

## From bytes to timestamped lines (`devices/uart_lines.py: LineAssembler`)

* Bytes are split into lines at the configured end of line: `auto` (`\r\n`, `\n` or `\r`; a `\n` right after a `\r` belongs to it),
  `lf`, `crlf` or `cr`; decoding uses the configured encoding, undecodable bytes are flagged; ANSI colour escapes are removed
  when `strip_ansi` is on.
* The timestamp of a line is the **estimated time its first byte left the target**: the arrival time of the read minus the wire time
  of the bytes that followed it in the chunk (`bits_per_char / baud` per byte). USB-serial driver buffering cannot be corrected
  (see the README on latency timers).
* A line without terminator is emitted after `partial_flush_ms` of silence (prompts) with the *partial* flag; lines longer than
  `max_line_bytes` are cut and flagged *truncated*.

## Status

Covered by simulated-source tests only; not yet checked against a real UART (serial settings, partial-line flush, adapter
latency, reconnect after unplug - `tools/hw_validate.py --uart COMx` does it; see [HARDWARE_VALIDATION](../HARDWARE_VALIDATION.md)).
