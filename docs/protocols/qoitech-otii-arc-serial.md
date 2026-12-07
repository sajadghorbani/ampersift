# Qoitech Otii Arc over its serial port (community description)

The Arc enumerates as a USB serial device (Linux: `/dev/serial/by-id/usb-Qoitech_Arc-if00`; see also the driver notes in
[qoitech-otii-arc.md](qoitech-otii-arc.md)). A text protocol runs over it. **Qoitech has not published it.** This file has two sources, kept apart:

1. **Four USB captures** of an Arc being used by the Otii application (hardware 1.3, firmware 1.1.6), recorded by the project owner on
   their own hardware: see *Observed in a USB capture*. These are observations of real traffic.
2. **The community project** [bofh69/otii-measurement](https://github.com/bofh69/otii-measurement) (MIT licence, Rust, `src/main.rs`,
   version 0.1.1), which drives a real Arc directly. Its README states that it is not approved or supported by Qoitech, that it was **only
   tested with Otii firmware 1.1.2**, and that the author had **no access to the protocol description**.

This project uses this protocol for the *Native - Otii Arc serial (direct USB)* connection: `devices/otii_native/arc_serial.py` is the
community driver copied in (see `app/devices/otii_native/README.md`), driven by `devices/otii_direct.py: ArcSerialTransport`; the
application path (through the Otii desktop application) is in [qoitech-otii-arc.md](qoitech-otii-arc.md). The driver has not itself been
run against real Arc hardware.

## Observed in a USB capture

Recorded with USBPcap / Wireshark on one Windows 11 PC. The first capture (`otii.pcapng`: 1410 USB packets over 91 s) covers the Otii
application starting up with an Arc connected and its controls operated by hand; it has **no data streaming**. The second capture
(`recording.pcapng`: 12326 packets over 46 s) adds a short recording (see *Streaming*), the third (`calibrating.pcapng`: 1382 packets
over 53 s) a calibration (see *Calibration*), the fourth (`long.pcapng`: 112420 packets over 137 s) a long session with eight channels
(see *Long recording*). Unless a section says otherwise, the tables describe the first capture.

### USB layout

| Item | Observed |
|---|---|
| Identity | VID `0x0FCE`, PID `0xD1E6`, device class 2 (CDC), bcdDevice 1.00, USB 2.0 |
| Interface 0 | CDC communications class (class 2, subclass 2): one interrupt-in endpoint `0x83` (64 bytes, interval 16); it carried no data |
| Interface 1 | CDC data class (class 10): **bulk-in `0x81`** and **bulk-out `0x02`**, 512 bytes each |
| Host to device | bulk-out `0x02`: command lines |
| Device to host | bulk-in `0x81`: answers and periodic lines |

### Port setup

* `SET_LINE_CODING`: **115200 baud, 1 stop bit, no parity, 8 data bits** (sent repeatedly while the port is opened; the baud rate means
  nothing to a USB CDC device, but this is what the application sets).
* `SET_CONTROL_LINE_STATE` when a session opens: `0`, `1`, `3` - DTR is asserted, then **DTR and RTS** (`wValue` 3). When it closes: `2`
  (DTR dropped, RTS only). The application opened the port twice: first a short probe, then the session.

### Framing

Both directions are text lines. **Host lines end in `\n`** (no `\r`); the device's lines were split on `\n` without leftovers. A command is
`<command>` or `<command> <argument>`. Every answer is `<command>:ok[:<values>]` or `<command>:badarg`; the device also sends unsolicited
lines (`update:...`, `m:...`).

### The sequence the application used

1. **Probe** (short first session): `getuid` -> `getuid:ok:<id>` (the id is 32 hex digits, hex-encoded ASCII text; the value is not
   reproduced here). The device had sent `update:4wire:disabled` unprompted just before.
2. **Session** (about 1.8 s after the probe): `init` -> `init:ok`, then, about 1 ms apart, the commands below. Answers observed on this unit:

| Command | Answer observed | Notes |
|---|---|---|
| `init` | `init:ok` | |
| `getuid` | `getuid:ok:<id>` | same format as above |
| `getname` | `getname:ok:Arc1,3` | |
| `version` | `version:ok:1.3:1.1.6` | looks like hardware revision, then firmware version |
| `getsupplylimits` | `getsupplylimits:ok:500:3750:4200` | three numbers; meaning not stated |
| `getcaltime` | `getcaltime:ok:4000` | |
| `getmain` | `getmain:ok:off` | main (DUT) output state |
| `getmainvolt` | `getmainvolt:ok:3000` | millivolts (see `mainvolt` below) |
| `getreqrange` | `getreqrange:ok:low` | |
| `getexpvolt` | `getexpvolt:ok:3000` | |
| `getuartbaud` | `getuartbaud:ok:230400` | |
| `getadcres` | `getadcres:ok:1000` | |
| `getoclimits` | `getoclimits:ok:1:5000` | |
| `get4wire` | `get4wire:ok:disabled` | |
| `getcalstatus` | `getcalstatus:ok:304551:0:0:false` | |
| `get5v` | `get5v:ok:off` | |
| `getgpo1`, `getgpo2` | `...:ok:off` | |
| `getsrccurlimit` | `getsrccurlimit:ok:off` | |
| `getmaxcmdlen` | `getmaxcmdlen:ok:255` | presumably the longest command line the device accepts |
| `getchgain <ch>` | `getchgain:ok:<gain>:<ch>` or `getchgain:badarg` | asked for 19 channel names; see below |
| `getmaxcur` | `getmaxcur:ok:689` | |
| `monitor on` | `monitor:ok` | switches on the periodic `m:` lines |
| `download` | `download:badarg` | sent without an argument |
| `enable5v off`, `gpo1 off`, `gpo2 off` | `...:ok` | |
| `commit` | `commit:ok:1 page updated` | later also `commit:ok:Nothing to commit` |

`getchgain` was asked for these channel names: `ac ad ae at av i1 i2 in mc md me mr mv rx sn sp tp vb vj`. `ae` and `me` answered
`badarg`; the others returned a gain: `mc` and `ad` 1000000000, `ac` 10000000, `at` and `in` 1000000, `av`, `mv`, `sn`, `sp`, `vb`, `vj` 1000,
`i1`, `i2`, `md`, `mr`, `tp` 1, `rx` -1.

### Controls issued from the application (each answered `<command>:ok`)

| Time | Command | Effect seen |
|---|---|---|
| 11.1 s | `setch mc`, `setch mv` | channels selected (no stream was started) |
| 11.1 s | `led 500:500` | LED pattern; the same command family as the community tool's `led 250:250` (on:off milliseconds, inferred) |
| 25.2 s | `mainvolt 1870`, `setmaxcur 4710`, `commit`, `led 0` | the main voltage became about 1872 (`mv` field of the `m:` lines), so `mainvolt` takes **millivolts**; `setmaxcur 4710` was accepted (its unit is not shown) |
| 29.3 - 34.5 s | `main on`, `main off` (twice) | answered `main:ok` |
| 37.9 - 40.9 s | `gpo1 on` / `off`, `gpo2 on` / `off` | answered `gpo1:ok`, `gpo2:ok` |
| 42.1 - 42.9 s | `enable5v on` / `off` | answered `enable5v:ok` |
| 47.8 s | `commit` (`commit:ok:Nothing to commit`), `monitor off`, `clrch mc`, `clrch mv` | end of the session |

### Periodic monitor lines

With `monitor on`, the device sent one line about every **0.2 s** (229 lines in 46 s):

```
m:<counter>:mc=<value>,<L|H>:mv=<mV>:sn=<n>:sp=<n>:oc=<n>:vb=<n>:vj=<n>:tp=<n>
m:304778:mc=0,L:mv=3004:sn=27:sp=27:oc=26291:vb=4900:vj=0:tp=26        (first line)
m:328779:mc=0,L:mv=1872:sn=27:sp=27:oc=26291:vb=4901:vj=0:tp=26        (after mainvolt 1870 / commit)
```

* `<counter>` rises by 200 per line at 0.2 s intervals: a **millisecond counter**.
* `mv` follows the main voltage in millivolts (3004 before, 1872 after `mainvolt 1870`).
* `mc=<value>,L`: the main current (0 here, nothing was connected) and a flag that was always `L` (the community tool treats `L` as a
  low-range marker, see *Data lines*).
* `vb` stayed near 4900 (4812 - 4902 seen) and `tp` at 26. They look like the USB bus voltage in millivolts and a temperature in degrees;
  **that is a guess**, the capture does not label them. `sn`, `sp`, `oc`, `vj` did not change.

### Streaming (second capture, `recording.pcapng`)

A second capture (12326 USB packets over 46 s, same unit and firmware) was recorded while the Otii application ran a short recording with
`mc` and `mv` enabled. The startup sequence was identical to the one above. The streaming part:

| Time | Host | Device |
|---|---|---|
| 8.1 s | `setch mc`, `setch mv`, `led 500:500` | `setch:ok`, `setch:ok`, `led:ok` |
| 13.0 s, 15.5 s | `commit` | `commit:ok:Nothing to commit` |
| 15.5 s | `led 0` | `led:ok` |
| 22.49 s | **`start`** | **`start:ok`**, then `d:` lines at once |
| 24.94 s | `main on` | `main:ok` |
| 28.11 s | **`stop`** | `stop:ok` (the `d:` lines end with it) |
| 32.14 s | `main off` | `main:ok` |
| 38.4 s | `monitor off`, `clrch mc`, `clrch mv` | `...:ok` |

The application started the stream **before** switching the output on (2.45 s earlier) and stopped it before switching the output off.

#### Data lines

```
d:<n>:mc=<v1>,<v2>,<v3>,<v4>,<high>,<flag>:mv=<mV>
d:1:mc=0,0,0,0,0000,L:mv=0                                   (stream started, output off)
d:2801:mc=-199,127,37,203,-17000,L:mv=1872                    (output on, 1872 mV)
```

Observed over the 5621 lines of this recording:

* **`<n>` counts from 1 at `start`**, increases by exactly 1, and had **no gaps**. The lines arrived at **exactly 1000 per second**
  (5621 lines in 5.62 s). Each line carries **four current values** in `mc`, so the current is sampled at **4000 samples per second**.
* **Fields:** one `key=value` group per channel selected with `setch`, in the order `mc`, `mv` (the group for a channel that was not
  selected, such as `i1` / `i2` here, is absent). All 5621 lines had the same layout.
* **`mc`** has six comma-separated fields: four integers `v1`..`v4` (the four samples of that millisecond, negative values occur;
  min -2610, max 1212, mean about 32 over the whole stream), a fifth field and a last field that was **`L` on every line**.
  * Before `main on` all four values were 0 and the fifth field `0000`. From the first line after `main on` the values became noise around
    zero (nothing was connected).
  * The **fifth field** held only a few distinct values (`0000`, `-17000`, `65000`, `148000`, `-100000`, `-182000`) and changed up to every
    line once the output was on; the values are spaced about **82,500** apart. It looks like a coarse reading from the high current range;
    **what it measures and its unit are not established** (the community tool uses it, times four, only when the last field is not `L`).
  * The raw unit of the four values: the community tool divides by the `mc` gain (`getchgain mc` = 1000000000), which would make the values
    **nanoamperes**; this agrees with the size of the noise but was **not verified against a known current**.
* **`mv`** is the measured output voltage in **millivolts**, once per line: `0` while the output was off, and from the line after `main on`
  (the first non-zero value came about 2 ms later) 1871-1874, mean 1872.6, after `mainvolt 1870`.
* The `m:` monitor lines continued during streaming at their usual 0.2 s interval (28 during the 5.6 s of streaming). No `alert:` or `update:`
  line occurred.

### Calibration (third capture, `calibrating.pcapng`)

A third capture (1382 USB packets over 53 s, same unit) covers the application's calibration, started from the Otii application with the
Arc unloaded. Startup, `setch mc` / `setch mv`, `led`, `enable5v`, `gpo1` and `gpo2` were as before; the calibration part:

| Time | Host | Device |
|---|---|---|
| 36.90 s | **`calibrate`** (no argument) | nothing for 3.66 s, then **`calibrate:ok`** at 40.56 s (no values in the answer) |
| 47.43 s | `commit` | `commit:ok:Nothing to commit` |

* **`calibrate` blocks until it is finished**: the answer comes only when the calibration is done (about 3.7 s here), so a host has to wait
  longer than that for the answer (the capture does not show what timeout the application applies to it).
* **While it ran**, the `m:` lines (still sent every 0.2 s) showed the output voltage field `mv` being driven by the Arc: 2919, 1088, then
  **500 mV held for about 0.5 s**, then a ramp of roughly 0.2 s per step through 520, 964, 1093, 1429, 1666, 1892, 2239, 2356, 2812, 2921,
  3285, 3494 up to **3748 mV**, held, then a return to the configured level (1869). The span matches `getsupplylimits:ok:500:3750:4200`
  (500 and 3750 mV look like the lower and upper limit of the main output). `mc` stayed at 0, +-2 (nothing connected). The `oc` field
  changed to 26300, 33105 and 37407 on single lines while the voltage jumped, and returned to 26291.
* After the calibration the idle `mv` reading was **1869 instead of 1872** for the same set voltage (`getmainvolt` 1870), so the voltage
  read-back changed by 3 mV.
* **No `getcalstatus` was sent after the calibration**, and no `commit` was needed to keep it (`commit` had nothing to write), so whether
  and where the result is stored, and what `getcalstatus` reports afterwards, are not shown by the capture.

#### Other facts these captures establish

* **`commit` persists settings across sessions** (`commit:ok:1 page updated` writes a flash page, presumably): the first capture ended with
  `mainvolt 1870`, `setmaxcur 4710` and `commit`; in the later captures `getmainvolt` returned `1870` and `getmaxcur` returned `4710`
  (the first capture had read 3000 and 689). So `getmaxcur` uses the same unit as `setmaxcur`, and `commit:ok:Nothing to commit` means
  nothing had been changed since the last commit.
* **`m:` and `d:` report different voltages**: the `mv` field of the `m:` monitor lines stayed at the configured level (1872) whether the
  main output was on or off, while the `mv` field of the `d:` stream lines was 0 until `main on` (see *Streaming*).
* **`getcalstatus:ok:<n>:0:0:false`**: in the first two captures `<n>` was equal to the device's millisecond counter at the time of the
  answer (304551 against 304552, and 1171354 against 1171354, from the `m:` counter); in this capture it was 1687459 while the counter
  was about 495000. Its meaning (and that of the three other fields, `0`, `0`, `false`) is not established.

### Long recording (fourth capture, `long.pcapng`)

The fourth capture (112420 USB packets over 137 s, same unit) is a long session in which the Otii application changed many settings and ran
a recording of 55 s with eight channels selected. Startup was as before. Commands and answers (each answered `<command>:ok` unless noted):

| Time | Host | Notes |
|---|---|---|
| 2.8 s | `setch mc`, `setch mv`, `led 500:500` | |
| 11.2 - 30.5 s | `mainvolt 2240`; `setmaxcur 2283`, `setmaxcur 1088`; `srccurlimit on`; `expvolt 3900`, `expvolt 2200` | each followed by a `commit` (answers below) |
| 41.7 s | `setch ac`, `setch av`, `adcres 20000`, `range high`, `commit` | |
| 45.1 s | `range low`, `commit` | |
| 58.4 - 62.1 s | `setch sp`, `setch sn`, `setch i1`, `setch i2` | |
| 66.8 s | `commit`, `led 0` | |
| 68.6 s | **`start`** (`start:ok`) | `d:` lines at once, all eight channels |
| 71.9 s | `main on` | |
| 85.8 s | **`calibrate`** while streaming | `calibrate:ok` at 89.47 s (3.66 s) |
| 116.7 - 122.4 s | `enable5v on`, `gpo2 on`, `gpo1 on`, `gpo1 off`, `gpo2 off`, `enable5v off` | |
| 123.8 s | **`stop`** (`stop:ok`) | |
| 126.1 s | `main off` | |
| 130.0 s | `commit` | **`commit:ok:2 pages updated`** |
| 132.4 s | `monitor off`, `clrch mc`, `clrch mv`, `clrch ac`, `clrch av` | `clrch:ok` each (`sn`, `sp`, `i1`, `i2` were not cleared) |

#### What `commit` stores (from its answers)

| Changed before the `commit` | Answer |
|---|---|
| `mainvolt`, `setmaxcur` (twice), `expvolt` (twice) | `commit:ok:1 page updated` each time |
| `setch ac`, `setch av`, `adcres 20000`, `range high` (together) | `commit:ok:1 page updated` |
| `srccurlimit on` | `commit:ok:Nothing to commit` |
| `range low` | `commit:ok:Nothing to commit` |
| `setch sp`, `setch sn`, `setch i1`, `setch i2` | `commit:ok:Nothing to commit` |
| after the `calibrate` (and the `enable5v` / `gpo` changes) | `commit:ok:2 pages updated` |

Read together (an **inference** from the answers): `mainvolt`, `setmaxcur`, `expvolt` and `adcres` are stored by `commit`; `srccurlimit`,
`range`, `setch`, `led` and the output switches are not; and a calibration is stored by a later `commit` (two pages). The third capture
ended with a `commit` after a calibration that answered `Nothing to commit`; the difference is not explained by the captures.

#### Data lines with all channels

```
d:1:mc=0,0,0,0,0000,L:mv=0:ac=-5:av=0:sn=27:sp=27:i1=0:i2=0          (stream started, output off)
d:5319:mc=-5,260,-128,-5,45000,L:mv=2240:ac=-1:av=1:sn=27:sp=27:i1=0:i2=0   (output on, 2240 mV)
```

* **The groups always appear in the order `mc, mv, ac, av, sn, sp, i1, i2`**, not in the order the channels were selected (`sp` was selected
  before `sn`). All 55149 lines had this layout.
* Rate: the counter ran from 1 to 55180 in 55.18 s, **1000.0 values per second**; 55149 lines arrived because of **one gap** of 31
  counter values (after line 20824), at the end of the calibration.
* **`mc`**: with the output on and nothing connected the four values were noise of about **175 raw units** standard deviation (range about
  -750 to +750, mean about -1 to -9), unchanged by the calibration and by the `gpo` / `enable5v` switching. Large excursions occurred only on
  five lines: at `main on` (about +30000) and when the output came back after the calibration (as low as -347786, with the fifth field
  -367000). The **fifth field** took nine distinct values (`45000`, `-37000`, `0000`, `128000`, `-120000`, `210000`, ...) spaced about 82,500
  apart, as in the second capture. **The flag was `L` on all lines**: `range high` was set at 41.7 s but undone by `range low` at 45.1 s,
  before `start`, so a stream in the high range was not recorded.
* **`ac`**: integers between -9 and 6 (16 distinct values); **`av`**: integers between 0 and 6; **`sn`** and **`sp`**: 27 on every line
  (and in the `m:` lines); **`i1`**, **`i2`**: 0 on every line, including while `gpo1` / `gpo2` were switched on (nothing was wired between
  them). What `ac`, `av`, `sn`, `sp` measure and their units are not shown by the capture; `getchgain` gives `ac` 10000000, `av` 1000,
  `sn` and `sp` 1000, `i1` and `i2` 1.

#### Calibration while streaming and the output on

* The `calibrate` command did **not** stop the stream: `d:` lines continued, but **`mv` fell to 0 on the next line and `mc` read 0** for the
  whole calibration (3628 lines, 85.81 - 89.47 s): the main output is disconnected from the load while it runs. The `m:` lines showed the
  same sweep as in the third capture, 500 mV up to 3748 mV, because they report the internal level.
* At the end (`calibrate:ok`), the first line showed `mv=3749`, then 2705, then 2239 within three lines, i.e. the output was reconnected
  at the top of the sweep and settled back to the set voltage (2240) in about 3 ms; the counter gap of 31 values sits there.

#### Monitor lines in this capture

* `m:` continued at 0.2 s (703 lines; 276 during streaming). The **counter restarts at 0 when `start` is sent** (17320 at 17.3 s after
  `start`) and agrees with the `d:` counter afterwards; before `start` it is a free-running millisecond counter that also jumped between
  the first lines and 11 s without a visible cause.
* `mv` in `m:` followed `mainvolt`: 1869, 2139, 2239 after `mainvolt 2240` (about 0.2 s settling); it is the internal level, as above.
* `vb` stayed between 4894 and 4908 until `main on`, **dropped to about 4813 - 4815 while the output was on**, and returned to about 4900 after
  `main off`. `oc` moved only on single lines at voltage steps and at the `range low` switch (26742, 33277, 36764). `vj` was 0, `tp` 27.
* No `alert:` or `update:` line appeared in the whole capture.

### Alerts

None occurred in the captures (no `alert:` lines); the alert kinds below come from the community tool only.

## UART log capture (Ampersift's best-effort path)

The Arc's UART (the target's own serial output) is exposed as the `rx` channel: `getchgain rx` answered **-1** (`mc` answers 1000000000), so
`rx` is a *stream* channel rather than an analog one, and the Otii application's protocol wrapper reads it with `arc_get_rx` / `enable_uart`
(`sendtx` / `writetx` for the other direction). None of this was exercised by the captures: `uart`, `uartbaud`, `writetx` and any received
data never appear in them, and the fifth `mc` field with `L` / `H` remains the only high-range marker seen. **The framing of received UART
data is therefore unknown** - this is the open item.

When a source turns on *Capture the target's UART log*, `ArcSerialTransport` sends `uart on`, `uartbaud <n>` and `setch rx` (so the device
streams the `rx` group in its `d:` lines, exactly as it does for `mc`), and decodes that group through `devices/otii_direct.py: _arc_rx_bytes`.
Two shapes are accepted and a wrong guess can only show as odd text, never as a failed connect:

* a comma-separated list of decimal **byte values** (`rx=13,10`); the group itself is split on commas, so a text payload that contains one is
  rejoined before decoding;
* literal **characters** with the usual backslash escapes (`rx=hello\r\n`).

The same bytes are also accepted from an unsolicited `rx:...` line (via the driver's `on_unexpected` hook) in case the firmware pushes them
outside the `d:` stream. A device that refuses any of the setup commands just produces no log lines. `d:` lines carry no recording-relative
clock, so the transport hands the worker `(None, bytes)` and the line is stamped at its arrival time, as for the dedicated UART sources.
**This whole path is unverified against hardware** - it needs one capture with a real target printing on the Arc's UART.

## The community tool

## What the tool does

A command-line program that measures the **average current** of a device under test:

1. opens the Arc's serial port and initialises it (optionally calibrating),
2. switches the main output on,
3. optionally waits for digital input 1 and / or 2 to become high or low,
4. discards the first samples, then averages the current over a given time, and prints it in A, mA or µA,
5. switches the main output off.

Options (`clap`): `--timeout-min` (give up after N minutes, default 20), `--measurement-time` (seconds, default 1), `--wait` (seconds before
the measurement starts), `-v` / `--volt` (main voltage, default 3.3), `--dig-volt` (voltage of the digital pins, default = main voltage),
`--dev` (the serial device), `--debug <file>` (write the communication log), `-u` / `--unit` (`A`, `mA`, `uA`), `--calibrate`,
`--wait-for-GPI1 <true|false>`, `--wait-for-GPI2 <true|false>`, `--quiet` (no progress bar). Example from its README:

```sh
otii_measurement --debug output.log --calibrate --wait-for-GPI1 true --timeout 20 --measurement-time 60 --unit uA -v 3.3
```

It was written for a Raspberry Pi because the author's earlier Python script with a serial library was too slow there; the README gives the
cross-compile steps for `armv7-unknown-linux-musleabihf`. Unexpected answers (for example over- or under-voltage during calibration) are
silently ignored; PRs are welcome.

## Serial link

* 115200 baud, 8 data bits, no parity, 1 stop bit, no flow control (`SERIAL_SETTINGS`); read timeout 5 s.
* **Line based, text.** Each command is one line ending in `\n`: `<command>` or `<command> <argument>`. Every answer is one line, read with
  a buffered `read_line`.

## Answers

* An answer to a command is `<command>:ok[:<value>...]`, fields separated by `:`. The tool waits (without limit) for a line whose first
  field is the command name and expects the second field to be `ok`; anything else is a failure (`panic!`, "Wrong result for <cmd>").
  `send_and_wait` returns that second field; the commands that carry a value are noted below.
* **Unsolicited lines** arrive while measuring and are handled by their first field:
  * `d:<n>:<key>=<value>:<key>=<value>...` - a data line (see below);
  * `alert:<kind>` - kinds seen: `low-vbus` ("too low voltage"), `over-current`; any other kind is reported as unexpected. A source file
    TODO also names `update:main:off` - the main output was switched off (over-current protection) - which the tool does not handle yet.
  * Other lines are ignored.

## Commands used (in the order the tool sends them)

| Command | Argument / answer | Meaning (from the code and its comments) |
|---|---|---|
| `init` | `init:ok` | start a session |
| `getuid` | `getuid:ok...` | device id (answer not used) |
| `getname` | `getname:ok...` | device name (answer not used) |
| `version` | `version:ok...` | hardware / firmware version (answer not used) |
| `led 250:250` | | LED pattern while idle (the argument looks like on:off times in ms; not documented) |
| `calibrate` | | calibrate the Arc (only with `--calibrate`) |
| `range low` | | "measure currents up to 18 mA" (the low range) |
| `setch mc` | | enable the main-current channel (`mc`) |
| `setch i1`, `setch i2` | | enable the digital input channels (voltage channel `mv` is available but unused: "we don't use voltage measurement") |
| `setmaxcur 500` | | "at most 500 mA" |
| `expvolt <mV>` | e.g. `expvolt 3300` | voltage of the expansion / digital pins in millivolts |
| `mainvolt <mV>` | e.g. `mainvolt 3300` | main output voltage in millivolts |
| `commit` | | apply the settings above |
| `getchgain <channel>` | `getchgain:ok:<gain>:<channel>` | gain of a channel (the tool reads `mc`); the answer is accepted only when the channel in the last field matches |
| `led 1` | | LED on while measuring |
| `start` | | start streaming data lines |
| `main on` | | switch the main (DUT) output on |
| `main off` | | switch the main output off |
| `led 0` | | LED off |
| `stop` | | stop streaming |

Start of a measurement: `led 1`, `start`, `main on`. End: `main off`, `led 0`, `stop`. The values `mainvolt` and `expvolt` are sent as
integers in millivolts (`volts * 1000`, no decimals).

## Data lines

The second capture confirms this layout for `mc` and `mv` (see *Streaming* above); the points below that the capture could not check are
unchanged.

```
d:<n>:mc=<v1>,<v2>,<v3>,<v4>,<high>,<flag>:i1=<0|1>:i2=<0|1>
```

* `<n>` is a sample counter (unsigned 32 bit, expected to increase by 1 per line). The tool reports "Missed N samples" when it jumps.
* **`mc`** (main current) holds **four low-range values** (`v1`..`v4`), then a **high-range value**, then an optional marker. The tool's
  rule: if the last field is `L` it sums the four low values (and counts four samples), otherwise it uses `high * 4` (and still counts the
  four samples), so every line stands for four samples. The unit is amperes after division by the channel gain (`mc_gain`).
* `i1`, `i2` are the digital inputs, `"1"` high, `"0"` low (present because `setch i1` / `setch i2` were sent).
* **Rate:** the tool assumes **1000 data lines per second** (`SAMPLES_PER_SECOND = 1000`), i.e. four current samples each, 4000 samples
  per second.

### Averaging

1. Read the gain once: `getchgain mc`.
2. Start measuring (`led 1`, `start`, `main on`); optionally wait for the digital inputs by reading data lines until `i1` / `i2` has the
   wanted value.
3. **Discard** `500 + wait * 1000` data lines (stabilisation).
4. Read `measurement-time * 1000` data lines, summing the current values (low sum, or high * 4) and counting the samples.
5. The average is `sum / count / gain` in amperes; it is multiplied by 1000 or 1 000 000 for mA / µA and printed with two decimals.

## What is not known

* **Every capture was made with the output unloaded** (nothing connected to the main output or the digital pins): the meaning and unit
  of the fifth `mc` field, how the high range and the `H` flag appear (the flag was always `L`; no stream ran in the high range), the raw
  unit of the current values, what `ac`, `av`, `sn`, `sp` measure, and how `i1` / `i2` react to a real signal are not established. A capture
  with a known load (a resistor), a stream with `range high`, and a signal on `i1` / `i2` would settle most of this.
* The meaning of the `led` argument beyond the observed patterns, the unit of `setmaxcur` / `getmaxcur` (the community tool's comment says mA),
  the meaning of the numbers in `getsupplylimits`, `getoclimits`, `getcalstatus` and `getadcres`, the units of `adcres`, `srccurlimit` and `expvolt`
  settings beyond the observed values, and the other commands the Otii application sends (`calsense`, `uart`, `writetx` and others were not
  seen in any capture).
* What the high / low switching rule means exactly (the tool only distinguishes `L` from anything else), whether the `d` line can carry
  other channels (`mv` is enabled with `setch mv` in a commented-out line), and the timing of the samples inside a line.
* Behaviour with firmware other than 1.1.2 (data) and 1.1.6 (capture), error answers (`...:<something other than ok>`), and what the tool's `panic!` hides.
* Whether any command needs a licence or login on the device side: the tool shows none.

## Sources

* **USB captures** `otii.pcapng` (USBPcap, 1410 packets, 91 s, startup and controls), `recording.pcapng` (12326 packets, 46 s, a short recording), `calibrating.pcapng` (1382 packets, 53 s, a calibration) and `long.pcapng` (112420 packets, 137 s, a long session with eight channels) of the Otii application with an Arc (hardware 1.3, firmware 1.1.6), recorded by the project owner on their own hardware. The unit's identity string is not reproduced.
* [github.com/bofh69/otii-measurement](https://github.com/bofh69/otii-measurement) - MIT licence, Sebastian Andersson, files `README.md`,
`Cargo.toml` (`clap`, `serial`, `indicatif`, `ctrlc`), `src/main.rs`. Last pushed 2026-02-04 according to the GitHub API.
  Its commands and reply format agree with what the capture shows.
