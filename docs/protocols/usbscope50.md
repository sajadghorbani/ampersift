# Elan Digital Systems USBscope50 USB oscilloscope

A single-channel 8-bit USB DSO (75 MHz, 50 MSa/s real-time, 1 GSa/s equivalent-time
sampling, 3000 points) built around a Silicon Labs **CP210x USB-to-UART bridge**
(USB `10C4:F001`): everything the host does goes over a **Virtual COM Port** as an opaque
binary serial protocol. The official software hides it behind the closed
`USBscope50Drvr_W32.DLL`. Units stack (side connector, up to 4), each with its own USB
plug, so stacked units are separate COM ports. BNC ground is galvanically isolated from
USB ground (300 V CAT II).

> **Status: SERIAL PROTOCOL CONFIRMED (2026-10-22) via the vendor DLL's own binary -
> every framing byte below was verified live against the real scope on COM12.**
> **Driver shipped**: `app/devices/usbscope50.py` delivers free-running untriggered
> frames over plain pyserial (fake-scope unit tests green; **bench-verified on the real unit, see
> [Bench with the real unit](#bench-with-the-real-unit-2026-10-22-third-pass) - the second-pass version delivered no frames at all**).
> The hardware edge trigger works (third pass, below). Remaining work: AC/GND coupling, the less/greater-than trigger types (decoded, not offered)
> and the absolute volts scale against a known DC level.
> **2026-10-22, second pass: the driver was cross-checked against Elan's own DLL and Java software, and four defects of the first
> version were found and fixed - see [Cross-check against the vendor library](#cross-check-against-the-vendor-library-2026-10-22).**

## Confirmed wire protocol (from the DLL, live-verified)

Source of truth: `USBscope50Drvr_WXX.dll` v1.0.0.3 (Elan, 2005-2008) - **both W32 and W64
files are byte-identical x64 images** (the "W32" name is misleading). Extraction tooling:
strings + PE import/export parse + capstone disassembly (` through
`%TEMP%\opencode\dll_dis.py`, sweep file `dis_text.txt`).

### Transport

| Item | Value |
|---|---|
| Device | Silicon Labs CP210x `10C4:F001` -> VCP `\\.\COMn` |
| **Baud** | **921600** (the `0xE1000` constant the open code writes is the DCB BaudRate itself) |
| Line | 8N1, no flow control; tested with DTR/RTS ignored - data flows regardless |
| Open flags | `GENERIC_READ\\|GENERIC_WRITE`, share 0, `OPEN_EXISTING` (DLL adds
  `FILE_FLAG_WRITE_THROUGH`; not needed) |
| DCB | DLL retrieves via `GetCommState` and sets flags `0xE1000` |
  (`RTS_CONTROL_TOGGLE` + `fAbortOnError`) |
| Open pulse | DLL does `EscapeCommFunction` SETBREAK, SETBREAK, CLRBREAK - **not
  required** for register I/O (verified both ways) |
| Timeouts | DLL: `ReadIntervalTimeout=50 ms`, `ReadTotalTimeoutConstant=50 ms`; a plain
  pyserial 250 ms read works fine |
| Host port | CP210x VCP through its normal COM handle - **pure pyserial confirmed
  end-to-end: `[0x6E]`->0x22, `[0x69]`->0xE4, `[0x4E]` burst -> 0x22 x8,
  write single `[0x22|..., val]` round-trip OK (2026-10-22)** |

### Register primitives (the whole protocol is these three opcodes)

A small register/ded register file in the scope MCU, addressed 1 byte at a time:

| Meaning | TX | RX |
|---|---|---|
| Write single | `[addr\|0x20, value]` (2 bytes) | none |
| Burst start  | `[addr\|0x40]` | `count` bytes |
| Read single  | `[addr\|0x60]` | 1 byte |

No headers, no checksums, no ASCII; a raw register-space UART protocol. Confirmed live:
`[0x6E]` -> controller revision 0x22, `[0x69]` -> 0xE4 (bit 7 = detect line).

### Known registers (from disassembly)

| Reg | Meaning / evidence |
|---|---|
| 0x00 | mode/demo flag (`InitScope`: `0x80` if cal flag else `0`, written first) |
| 0x02 | front end (`SetUpFrontEnd(mode, dc, gnd, ris)`): `old & 0x90 \\| (1 << mode) \\| 0x10`; **`\\|= 8` = DC coupling** (the 3rd
  argument is the software's DC option, not a probe flag; without it the input is AC coupled), `gnd`: `(v & 0xE4) \\| 4`, `ris`: `old \\| 0x20`.
  `mode` is the software's VoltageGain 0 / 1 / 2 = ±0.3 / ±3 / ±30 V. Written as `v & 0xF8`, then `v` (the pause between them is
  reads of unit 1, i.e. nothing on a solo scope) |
| 0x03 / 0x04 | DAC interface: reg 3 = latch select (1 = channel offset, `SetOffset`; 2 = trigger threshold, `SetTrigThresh`), reg 4 = the DAC byte |
| 0x05..(odd/even pairs) | 16-bit pointer pairs `2*n+5` / `2*n+6` (`SetPtr` / `GetPtr`): **n = 0 (regs 5/6) is the read pointer of the sample stream**; n = 1 (regs 7/8) is written with the post-trigger depth by the arm packet |
| 0x0F | **burst length of reg 0x0B in 2-byte units, 0 = 512 bytes** (the DLL writes `remainder / 2` before a shorter burst) |
| 0x12 / 0x13 | trigger delay (`SetTriggerDelay`), written 0 by `SetNormTrig(0)` |
| 0x14 / 0x15 | **halt pointer**: where the acquisition stopped (15 bits, little-endian); the oldest sample of the ring is at `halt + 1` |
| 0x09 | detect line; bit 7 = scope present on side connector (`GetDetectLine`) |
| 0x0C | PLL / ADC clock + decimation bits (RMW: mask `0xFC` for clock bits) |
| 0x0E | controller revision (0x22 on this unit); flushed reads in front-end switch |
| 0x10 | RIS mode (`SetRISMode` RMW `\|= ratio << 1`) |
| 0x16/0x17 | pre-trigger depth (16-bit LE, bare register bytes in the arm packet, no `0x20` flag) |
| 0x00 (written as `0x20`) | run register: bit 0 = running (**the hardware drops it when the buffer is full**), bit 1 armed, bits 2-3 arm phases, bit 4 normal trigger, bit 5 trigger enabled / free run, **bit 6 (0x40) = this unit supplies the trigger (`SetTrigMaster`), bit 7 (0x80) = master channel (`InitScope`, argument 1 for the master)**; the library keeps a shadow copy: **0xE0 in free run, 0xF0 with a normal trigger**. Without bits 7 and 6 an acquisition never finishes (below). |
| 0x0A | bits 5-6 LED mode (`SetLEDMode`, the vendor sets 1), **bit 7 = the reference (COMP) output** (`SetCalSource`, the vendor GUI's COMP button): a 1 kHz square wave (0..3 V approx at the COMP pad, per the manual) comes out of the pad while it is set, and shows at the ADC input as a ~0.19 V square. **Leave bit 4 alone: writing 0xB0 here made the controller stop answering for a while (it came back reset)** |
| `0x27 0x28` in the arm packet | not registers 0x27 / 0x28: they are regs 7 / 8 with the write flag, i.e. the post-trigger depth (16-bit LE); pre + post = 0xBF6 |

### InitScope sequence (register-application order)

1. `WriteReg(0x00, calFlag ? 0x80 : 0)`
2. `SetBaseAdcClk(0x32)` - RMW reg 0x0C clock bits
3. `SetDecimationRatio(1)` - RMW reg 0x0C
4. `CalibrateRIS`, `CalibrateOffset`, `CalibrateTrig` (DAC-heavy; not yet encoded)
5. Trigger writes for unit index **1** (stack trigger master - *no-op on a solo scope*:
   handle[1] is NULL and WriteReg silently skips)
6. `SetTrigType(0)`, `SetLEDMode(1)`
7. `SetUpFrontEnd(mode 1, ...)`
8. `SetOffset(0)`, `SetTrigThresh(0)`

Sample depth is a constant **3000** (`GetSampleDepth`), matching the hardware spec.

### Bench log (2026-10-22, plain pyserial at 921600)

* `GetTriggeredStatus` = **reg 0x09 bit 1**; `GetAcquisitionState` = **reg 0x00 bit 0**
  (both reads confirm the free-running state: 0xE4 → bit1 0, 0x00). Bit 7 of 0x09 is the
  side-connector detect line (set on the solo unit).
* The DLL's `GetBufferIncremental` (the roll-mode read, *not* what the Java software uses for a normal frame) decodes to: set the
  read pointer (regs 5/6) to `trigger pointer + start + 1` modulo 3072, write reg 0x0F = 0, 512-byte bursts from reg 0x0B, then
  reg 0x0F = remainder / 2 and one shorter burst (a 3000-point read = 5 × 512 + 440). **The burst length is set by reg 0x0F
  (2 bytes per unit, 0 = 512)**; a driver that writes 0 and then reads only 440 of a 512-byte burst leaves 72 bytes in the serial
  buffer. Samples are offset-binary bytes, 0x80 = 0 V, converted by the DLL per unit as
  `(byte − 0x80) × gain` (gain ≈ 1.0, a calibration factor; the volts scale is applied by the Java software, below).
  `GetTrigPtr` = read regs 0x18/0x19 (0x19<<8|0x18, masked 0x7FFF).
* Register writes persist across port close/open (device-side state); every write echoes
  correctly on the next single read (0x0C, 0x02 verified both directions).
* FRONT-END SWEEP at the probe-comp 3 V / 1 kHz square, clock reg left at 0xC0 from a
  previous step: reg 0x02 = 0x00 → trace pinned high (~255); **0x10 → tight band around
  code ≈ 64**; **0x11 / 0x12 → two levels: 0 and ≈ 59..71**; 0x13 / 0x14 → pinned low;
  0x90 → mixed 0..42. The mid-scale is not anchored: the InitScope DAC calibration
  (`CalibrateRIS 0x4b00` / `CalibrateOffset 0x4420` / `CalibrateTrig 0x4a10`, `SetOffset`,
  `SetTrigThresh`) had not been replicated. **Two things the cross-check below settles: the range order is bit 0 / 1 / 2 =
  ±0.3 / ±3 / ±30 V (the Java software passes VoltageGain 0 / 1 / 2 as `SetUpFrontEnd`'s mode), and every value of this sweep
  lacks bit 3 (0x08), i.e. the whole sweep ran AC coupled, so the DC levels of the probe-comp square were never measured.
  Re-run the sweep with 0x18 / 0x19 / 0x1A / 0x1C.**
* The arm packet is `0x20 (shadow|0x08)`, `0x16 lo 0x17 hi` (pre-trigger depth), `0x27 lo 0x28 hi` (post-trigger depth, = 0xBF6
  minus the pre-trigger depth), then `0x20` + `shadow|0x0C`, `shadow|0x0F`, `(shadow&0xDF)|0x0F`, `shadow|0x0F`; in free run
  (shadow 0xE0, depth 0) that is `20 e8 16 00 17 00 27 f6 28 0b 20 ec 20 ef 20 cf 20 ef` (with shadow 0x20 and no master bits it would be
  `20 28 ... 20 2f 20 0f 20 2f`, which arms but never finishes - see the third pass). The fourth run-register value is
  **0x0F** (0xCF here), not 0x00 as an earlier version of this note had it. The depth-pair bytes pass without a 0x20 prefix (bare
  `0x16/0x17`), `0x27/0x28` are regs 7/8 with the write flag; treat the packet as one atomic unit.

### Live test harness (DLL via ctypes, development-only)

`%TEMP%\opencode\dll_probe3.py` loads the DLL in 64-bit Python (it is x64!), patches
`gCOMnums[0] = 12` at module_base+`0xD108`, calls `OpenAndReset(0)` (open COM12 + break
pulse), then ReadReg sweeps. ABI quirks: some exports take `idx` in **r8** (`·environment
args 1-2 as dummies: GetControllerRev, JNI importers`), `GetPortNumber/GetHWRev return
integers by pointer (rdx)`. The C++ `Enumerate` walker crashes in a raw ctypes process
(missing CRT init) - irrelevant: we know the COM port already.

**Behavior observed**: register reads come back with the values above. Raw pyserial stays
silent at 115200 (initial-baud default) - the true transport baud is 921600 (see transport
table), empirically confirmed by a baud-sweep reply.

## Cross-check against the vendor library (2026-10-22)

Sources, all from the vendor installation (`C:\Program Files (x86)\Elan Digital Systems\USBscope50 Java Software`): the DLL, the Java
GUI `USBscope50_Software.jar` (the DLL's only client; it shows how the library is meant to be used) and `USBscope50ug.pdf`.
Method, no hardware needed: the DLL is loaded with ctypes in 64-bit Python, its KERNEL32 `WriteFile` / `ReadFile` imports are replaced
by callbacks over a fake register file, and every exported call is made and its bytes logged; the jar's constants and bytecode were
read with a small class-file parser. The first version of `usbscope50.py` was then compared with the DLL byte for byte:

| What | First version | Vendor library | Now |
|---|---|---|---|
| Coupling (reg 0x02 bit 3) | never set: **AC coupled** (3.4 Hz high-pass: DC levels read 0, the 0-3 V probe-comp square droops) although the profile says DC only | `\|= 0x08` for DC (`SetUpFrontEnd`'s 3rd argument is the GUI's DC option) | `0x18` then `0x19` / `0x1A` / `0x1C` per range, as the DLL |
| Volts per code | `range / 255` with range 0.3 / 3 / 30 = **half** the real voltage (3 V probe-comp read 1.5 V) | the Java software shows `(code − 128) × 0.3 × 10^gain / 127 × probe`; the manual lists the ranges as ±0.3 / ±3 / ±30 V | profile ranges 0.6 / 6 / 60 V (full screen peak to peak), `range / 254` |
| Reading a frame | reg 0x0F = 0, 5 × 512 + a **440-byte read of a 512-byte burst**: 72 unread bytes stay in the serial buffer and the next register read-modify-write (`apply()`: front end, clock) takes a sample for the register | the length register 0x0F is the burst length (2 B units, 0 = 512); the whole ring is read as six 512-byte bursts | six bursts, nothing left over; `apply()` also flushes |
| Which samples | read pointer left at 0 (the calibration packet zeroes regs 5-8): the ring is **rotated** by the unknown halt position, a seam in every frame | read pointer = halt pointer (regs 0x14/0x15) + 1 = the oldest sample, then 3072 samples; the first 3000 are shown | as the vendor |
| Arm and completion | the 20-byte *CalibrateOffset* packet (post-trigger depth 0, pointer 0) as the arm, then `sleep(frame time)`; reg 0 was never read, up to 24 s blocked in `acquire()` | `SetNormTrig(0)` + the 18-byte arm packet; the GUI polls reg 0x00 bit 0 (running) until it drops, then `AcquisitionEnd` (reg 0 = shadow & 0xF0), then reads | the same cycle; `acquire(timeout)` returns None while the run bit is set and does not re-arm |

Bytes of the vendor DLL that the driver now reproduces exactly (free run, +-3 V range, DC, 50 MSa/s; **the arm bytes below are those of a
fake-serial run where the library's shadow was still 0x20: on the real unit the shadow is 0xE0, see the third pass**):
`62 22 18 22 1a` (front end), `6c 2c 00` (decimation), `60 20 20 32 00 33 00` + `20 28 16 00 17 00 27 f6 28 0b 20 2c 20 2f 20 0f 20 2f`
(`SetNormTrig(0)` + arm), `20 20` (`AcquisitionEnd`), `2f 00 74 75 25 e9 26 03` + `4b` × 6 (burst length, halt pointer 1000, read
pointer 1001, six bursts). `tests/test_usbscope50.py` asserts them against a fake that follows the library's register semantics.

Still open - none of it is wrong, but it needs the bench or a decision:

* **Trigger.** Done in the third pass (edge trigger: type, level, position); the less/greater-than types and the stack trigger (`SetTrigMaster` of
  another unit) are decoded but not offered.
* **Zero level.** Done in the third pass: the driver zeroes the trace itself at connect (grounded input, offset DAC walked to code 128),
  see below. `CalibrateTrig` (the trigger-threshold DAC) is not needed in free run; the Java software also subtracts a user "offset
  nulling" value per range.
* The Java software averages each sample with its neighbour (`(s[j] + s[j+1]) / 2`) and zooms the 3000 points to 100 per division;
  neither is done here. AC / GND coupling (`SetUpFrontEnd`'s `dc`, `gnd` arguments), RIS (1 GSa/s) and the roll mode are not offered.
* Slow timebases: the frame time is about `3062 × ratio / 50 MHz` (24 s at 125 Sa/s; the manual says the display updates every
  "30 × timebase").

## Bench with the real unit (2026-10-22, third pass)

The second-pass driver (vendor arm packet with the library's shadow 0x20) opened the unit and then delivered **no frame at all**: the run
bit of reg 0x00 never dropped, in any range or timebase, and the sample memory kept the same bytes. Method: Elan's own DLL was run against
the **real scope** (its ``WriteFile`` / ``ReadFile`` imports replaced by logging wrappers that forward to the real functions, nothing but
the library's own calls reached the unit), then single registers were probed with plain pyserial. What it showed:

* **The library flow itself never finishes an acquisition on a solo unit unless the master bits are in the run register.** The Java
  software calls ``InitScope(unit, 1)`` for the master channel (that writes 0x80 into reg 0 and into the library's shadow) and
  ``SetTrigMaster`` for the trigger channel (``|= 0x40``); only then does ``SetNormTrig(0)`` leave the shadow at **0xE0** and the arm packet read
  `20 e8 16 00 17 00 27 f6 28 0b 20 ec 20 ef 20 cf 20 ef`. With 0x20 (no master bits) the arm is accepted, regs 7/8 count, but the run bit stays
  set and nothing is stored; with 0x60 (no 0x80) the samples are noise and it does not finish either. The fake-serial runs of the earlier
  passes never called ``InitScope`` with the master flag, so the shadow they recorded was wrong.
* With 0xE0 an acquisition ends by itself: the run bit drops after about `3062 x ratio / 50 MHz` (0.3 ms at 50 MSa/s, 6.4 / 12.8 / 26 / 63 ms at ratio
  100 / 200 / 400 / 1000), the halt pointer (0x14/0x15) and the trigger pointer (0x18/0x19) are set and reg 0x09 bit 1 reads 1.
* **Decimation ratios**: ``SetDecimationRatio`` maps 1, 2, 4, 10, 20, 40, 100, 200, 400, 1000, 2000, 4000, 10000, 20000, 40000, 100000, 200000, 400000
  to the codes 0, 1, 2, 4, 5, 6, **8, 9, 10**, 12, 13, 14, 16, 17, 18, 20, 21, 22. The second-pass table had a ratio 60 at code 8 and shifted
  100 / 200 by one, so a timebase was off by 1.7x / 2x. The frame durations above confirm the table.
* **Offset DAC and zero.** The unit powers up with the trace railed (0 or 255). Reg 3 = 1, reg 4 = byte moves the trace by about
  **1.6 codes per step** (byte 128 -> code 111, 160 -> 162, 192 -> 214, 224+ -> 255, 96 and below -> 0) and the grounded front end
  (reg 0x02 = 0x04) then reads a flat line (std 0.02 code), at byte 139 the grounded trace sits on code 128. With the same byte the
  zero is within ~1.5 codes on all three ranges (the 0.3 V range reads about 1.5 codes low), so one byte serves them all. Elan's own
  ``CalibrateOffset`` does the same with a binary search; its capture packet (`20 88 2f 32 25 00 ... 20 8c 20 8d 20 8d 20 80`, no trigger master
  bit) returned zeros in this state, which is why the vendor start-up on a solo unit looks like it failed.
* **The front end has relays**: after a write to reg 0x02 the trace is not stable for up to ~30 ms (a frame taken at once shows a transient of
  several codes). The driver waits 50 ms after a change. The vendor's `SetUpFrontEnd` writes ``v & 0xF8`` then ``v`` with nothing in between
  (the five reads of reg 0x0E in the second-pass driver were not needed). Values without any range bit (0x00, 0x08, 0x10, 0x18) leave the trace railed low.
* **The reference (COMP) output**: reg 0x0A bit 7 (vendor ``SetCalSource``, the GUI's COMP button) switches the 1 kHz square wave of the COMP pad on and off.
  With a Hantek 6022BE on the pad (its CH2) the 1000 Hz square is there exactly while the bit is set and flat (noise) while it is clear, repeatably
  (set / clear / set); the same signal also reaches the scope's own input as a ~0.19 V square (plateaus 0 and ~0.19 V, a one-sample spike to ~0.28 V
  at the edges). Measured through the driver at 500 kSa/s: six rising edges per 6 ms frame, 1000.0 Hz (1000.004 Hz by the application's own
  frequency measurement), and the same ~0.19 V plateau on the 0.3 V range (79 codes) and the 3 V range (8 codes) - the range scaling
  `(code - 128) x range / 127` agrees across ranges, the absolute amplitude is not specified; the plateaus are not flat: after the edge the high level
  creeps from ~0.17 to ~0.19 V and the low one sags from ~0.02 to 0 V within the half period (front end or source, not the driver). In the application it is
  the scope's **"multi" setting: ``comp_on`` / ``comp_off``** (the Reference output switch of the Acquisition tab and of the Device Control page, saved with the
  settings and applied on every connect; the USBscope50 has no MULTI port). `python tools/hw_usbscope50.py --selftest [COM12]` checks frequency and trigger with
  the output on and needs no probe (it leaves the output off).
* Bench numbers of the shipped driver: connect 0.2-0.35 s (including the calibration), 20 frames/s at the default 6 ms timebase (reading
  the 3072-byte ring takes 33 ms at 921600 baud), a 300 ms timebase frame in 300 ms.
* **The hardware trigger** (fourth pass, with a 1 kHz square wave on the BNC): reg 0x00 shadow **0xF0** (normal trigger, `SetNormTrig(1)`), reg 1 bits 0-1 =
  the type - **0 less than, 1 greater than, 2 falling edge, 3 rising edge** (level types fire as soon as the condition holds, edges need the
  signal on the other side first) - the pre-trigger depth in regs 0x16/0x17 of the arm packet (and post = 0xBF6 - pre in 0x27/0x28) and the
  threshold in the trigger DAC (**reg 3 = 2, reg 4 = byte**). The run bit drops when the trigger came and the post-trigger samples are in. Reading
  the ring as for a free-running frame (from halt + 1), the **trigger pointer (0x18/0x19) minus halt + 1, modulo 3072, is the record index of the
  trigger: pre - 1**, and the first sample past the threshold is one sample earlier (`ti - 1`), at every decimation ratio from 1 to 4000 and for
  both edge directions; repeated triggers land on the same sample (jitter 0, sometimes one sample at a level between two codes). Position 0 needs
  a minimum pre-trigger depth (the driver uses 16 samples); the trigger is not registered at all with the master bits missing.
* **Threshold DAC** (reg 3 = 2, reg 4): the vendor's `SetTrigThreshJava` says byte = offset + shift + percent / 100 x scale with (shift, scale) = (-1.885, 69.0) /
  (-2.65, 70.8) / (-3.0, 60.0) per range and a default offset of 100; **none of that fits this unit**. Measured by shifting the trace with the offset DAC (known
  codes from the ADC) and finding where "less than" starts to fire: **one threshold byte is one step of the offset DAC, 1.6 ADC codes, on every
  range** (0.623 / 0.628 bytes per code on the 0.3 V and 3 V ranges; the vendor's formula would give 0.543 / 0.557), and the byte of 0 V is the same on all three
  ranges (145, within a byte). So the driver takes byte = zero + codes / 1.6 with codes = level / half range x 127, the zero **calibrated at connect**: with the input
  grounded and the trace zeroed, the first byte at which "less than" fires on the flat trace (binary search; a flat trace fires within a frame or never) - 145 here
  (the vendor's `CalibrateTrig` left its default 100 because it ran without the trigger master bit).
* **The threshold DAC has a hysteresis of about 3 bytes that depends on the direction it was approached from**: the first firing byte of "less than" on the grounded
  trace is 145 when each byte is written after a 0 (from below) and 142 after a 255 (from above), whatever the settle time (0 to 100 ms). The driver writes a 0 before every
  threshold, so it is always approached from below, and the calibration does the same. The comparator itself has a hysteresis of about the same size, so the usable
  window for an edge trigger is the signal's swing minus ~3 bytes (~5 codes): a signal of 8 codes on the 3 V range (the 0.19 V internal source, 4.5 bytes) triggers only
  with the level within a byte of the right value, 46 bytes of swing on the 0.3 V range triggers anywhere in the middle.
* **Frames after new settings**: a trigger armed within ~0.1 s of a front-end / DAC change fired on a settling transient in 2..5 of 10 first
  frames after a connect (none when it waited 0.1 s or more; the signal levels themselves were already stable), so the first arm after an
  `apply()` waits until 0.1 s after it.
* ``GetBufferBlocks`` (halt pointer + 1 as the read pointer) returns the ring in time order; the first ~10 samples of the 3072 are older
  than the 3062 of the acquisition, all 3000 shown are valid.

## Why this is a different species from the OWON / Hantek

| | Hantek 6022 / OWON VDS1022 | USBscope50 |
|---|---|---|
| Protocol source | public (sigrok / OpenHantek / own capture) | closed DLL, nothing published |
| Endpoint | raw USB bulk/vendor transfers (this app drives USB itself) | VCP `10C4:F001`, plain serial bytes |
| Streaming | continuous (driver-side trigger / decimation) | acquisition bursts (arm → wait → 3000 bytes) |
| Firmware | host loads the FX2's RAM at every power-up | resident in the box |
| Sample rates | many rates, application-side averaging | fixed real-time rate + ETS; timebase from quantity of memory per acquisition |

Consequence: the driver produces **one acquisition per request** (like the Tektronix
profile, not like the always-streaming Hantek): arm, wait for trigger, read one 3000-point
frame. A "free run" is in practice arm-and-repeat without waiting for a hit.

## Recovering the protocol (the practical path)

1. **Get the official stack running once.** Install the vendor VCP driver, the official
   application and the SDK; confirm the COM port opens. Nothing in this step belongs in
   this application - it is only the reference instrument to record against.
2. **Capture each UI action → serial bytes.** A CP210x is a transparent pipe, so the
   capture can sit at either side:
   * easiest: **USBPcap** on the USB host - every COM transfer is visible; also shows the
     `SET_LINE_CODING` control request, which reveals the **baud rate the DLL opens**
     (CP210x emulates any baud; the MCU runs what the official software picks).
   * precise: wire a logic analyser (a hobby USB-UART sniffer or a two-channel LA at
     ≥ 2 MSa/s per direction) on the CP210x TX/RX pads - device-direction bytes too.
   * correlate: one known mapping action at a time (range → coupling → offset → trigger
     level → mode → timebase → pre-trigger → armed → probe-comp on/off), diff the
     captures. Repeated actions reveal fixed-prefix/variable-field positions.
3. **Classify the protocol from shape, not meaning.** Most likely one of:
   * fixed small commands with a header byte (`0x55`/`0xA5`-style sync byte) + opcode +
     parameters + check byte;
   * ASCII mnemonics with a terminator (a lot of UART instruments of the time);
   * packed bitfields specific to that installer (learned by diffing single-bit changes).
   The capture-diff method identifies which - look at how a one-bit UI change
   (e.g. one vertical step) moves bytes.
4. **Find the data path.** A "free run" acquisition at exactly 3000 bytes (possibly with
   a header) is the waveform: confirm with a step signal (rising edge moves only its
   tail, and a *flat* input gives a constant byte - and no huge sample flips), then
   inspect endianness / structure with a **probe-compensation output** (3 V / 1 kHz square
   wave into CH1) as the reference signal - its clean amplitude calibrates the
   code→volt scale and shows where the trigger marked point lands.
5. **Lock in command semantics** with the pyserial workbench already in the repository
   (`tools/hw_usbscope50.py`: `--discover`, `--probe`, `--send`): send a hypothesised
   command, observe the scope's response (no reply / an ack / changed behaviour), one
   variable per run. Confirm isolation does not affect it (float the USB ground while
   measuring a signal).
6. **Only now** write the driver (`app/devices/usbscope50.py`) from the confirmed table;
   the constants live next to it as a single dataclass table, as done for the Hantek.

Fallback if capture is impractical: the DLL is x86 native; opening it
in a decompiler usually reveals the command ids quickly (jump tables, immediate bytes -
this is a *labelling* aid, not a source of copied code).

## Expected command structure (to be confirmed or corrected)

UART instruments of this era that wrap a small MCU + memory typically need:

| Operation | Expected shape (hypothesis) |
|---|---|
| open / reset | a "set defaults" or status-read burst on connect (the DLL's first bytes after opening the port - they are also the fastest way to learn the framing) |
| vertical range | 1 byte for the range index (3 positions at x1: 30 mV/div, 300 mV/div, 3 V/div) + maybe probe-ratio encoding |
| coupling | 1 byte: DC / AC / GND |
| vertical offset | small signed value, probably in ADC codes (±offset programmable) |
| timebase / acquisition mode | a divider or mode byte; single 50 MSa/s and ETS (1 GSa/s) are probably separate modes, not relative rates |
| trigger: type / level / source | level as an ADC code; mode byte (rise, fall, greater-than, less-than); the capture may also reveal a trigger-source that selects the side-connector sync line for stacked units |
| pre-trigger / post-trigger | a byte before the hardware's fixed split (capture may reveal a programmable pointer) |
| arm acquisition | a start command; device answers either at trigger or reports "not ready" to a poll |
| read waveform | whether the 3000 bytes are one contiguous block (likely) or headered blocks; **check byte/s or packet framing around the burst** |
| status / error | a status byte on every reply (or an ack char), and whether syntax errors answer at all |

Unknowns that only capture resolves: **checksum / CRC policy** (if any), packet framing on
the 3000-byte burst (likely the single most important answer before any other code is worth
writing), whether commands are duplex (immediate acks), and whether ETS is a mode flag or
an extra delay/bank parameter.

## Feature → application mapping

The application supports scope models by three extending points: a label row in
`specs.py: SCOPE_MODELS`, a `specs.ScopeHardware` profile, and a device class in
`app/devices/scope.py: make_scope` (`family` dispatch). Planned additions once the
protocol exists:

```python
SCOPE_MODELS["usbscope50"] = {"label": "Elan USBscope50", "max_input_v": 30.0, "isolated": True,
                              "hw": "usbscope50", "family": "usbscope50"}

USBScope50_HW = ScopeHardware(
    key="usbscope50",
    channels=("CH1",),
    ranges=(0.6, 6.0, 60.0),                 # full screen peak to peak; the hardware ranges are +-0.3 / +-3 / +-30 V
    rates=(1e9, 50e6),                       # ETS and real-time - see note below
    tpd_list=(300e-9, 6e-6),                 # the only two real ones: 3000 pts / rate
    record_lengths=(3000,),
    adc_counts=255,
    couplings=("DC", "AC", "GND"),
    trigger_modes=("edge",),                 # greater-than / less-than: see note
    trigger_sources=("CH1", "EXT"),          # EXT only if the side-connector trigger is confirmed
    multi_modes=(),
    peak=False, has_roll=False,
    # holdoff_range: set only if the capture shows a hardware holdoff command
    has_calibrate=True,                      # host-side zero calibration like the Hantek
    has_flash=False,
    measurements=())
```

and `UsbScope50Device(ScopeDevice)` in `app/devices/usbscope50.py` implementing:

* `open()` - find the port (`serial.tools.list_ports` matching `(VID, PID) = (0x10C4, 0xF001)`
  **or** the product string `USBscope50`), open it at the captured baud (8N1, no flow
  control unless capture says otherwise), send the bootloader/status sequence and fill
  `info`; raise `DeviceOpenError` with a hint if the VCP driver is missing
  (enumerated but no port).
* `apply(settings)` - commands: range index (`range_v / 10div`), coupling, offset, the
  timebase mode byte (50 MSa/s or ETS), trigger type / level (as ADC codes) / source, the
  trigger position (pre-trigger pointer, when the captured protocol exposes one).
* `acquire(timeout)` - arm, poll / wait, read the 3000-byte acquisition and hand it up as
  it is: the profile's `record_lengths=(3000,)` keeps the application's frame at the
  device's true depth (the app supports per-device record lengths; the Hantek uses its
  fixed 5000). `roll_read()` does not exist for this hardware (no streaming roll).
* `force()` - arm with trigger disabled (a mode byte if the protocol has one; else
  trigger at a level the signal cannot reach and rely on the arm-timeout).
* `calibrate()` - host-side zero measure like `hantek6022.py`'s (each gain * coupling,
  into a dict used until close; nothing written to the unit). The known **3 V / 1 kHz**
  probe-comp square wave is the span reference to verify the scale end-to-end.
* `read_flash()` - absent for now (which is why `has_flash=False`).

Voltage conversion: raw codes → `volts = (code - zero) / 255 * range_v * probe`, with
`zero` measured per (range, coupling) in `calibrate()` and `span` = the range's ADC span;
the trigger position, the timestamp and the real applied rate ride in the user-facing
`ScopeFrame` as with every other scope.

**Stacked units** are separate COM ports = separate application sources; each gets its own
cards and settings. The side connector can share a trigger between units - depending on
what the capture shows (an explicit "use sync-line trigger" command or an
automatically-synchronized config). Within the application they can be aligned by putting
their clock in one sync group (`app/devices/clock_sync.py`; the app already aligns an
arbitrary number of scopes).

## Gotchas (the trap list)

* **The VCP driver is a custom INF.** `10C4:F001` is not the standard CP210x ids
  (`10C4:EA60`/`EA61`) - Windows lists it as "unknown device" until the vendor "USBscope50"
  CP210x INF is installed (a renamed Silabs CP210x INF - Windows has no in-box driver for
  CP210x parts; only CP2102N with a CDC descriptor gets `usbser.sys` directly). The
  adapter must detect
  this state ("VID/PID present, no COM port") and tell the user, instead of failing opaque.
* **Baud.** The MCU's UART clock is fixed; the VCP must be opened at the captured baud
  (whatever `SET_LINE_CODING` the DLL sends). Opening at a wrong baud may *look* fine on
  control commands that the MCU ignores bits-wise and then hang on data reads. The driver
  settings will not offer a baud choice; it stores it alongside the protocol.
* **CP210x latency timer** (default 2..16 ms): read bursts may be delivered in chunks -
  the reader must accumulate until the full 3000 points (or the header/logout) are in,
  not expect a single read.
* **Flow control**: if capture shows RTS/CTS or XON/XOFF, the driver must switch to it -
  a *waiting* MCU with a full 3 kB receive buffer will stop responding otherwise.
* **RIS/ETS limitations.** 1 GSa/s is **equivalent-time**: only for repetitive signals
  with a stable trigger; the image builds up from many triggered shots taken with
  increasing delays. It is blind to single-shot events and glitches, and it jitters with
  the signal. Never present 1 GSa/s as single-shot memory; the driver should label ETS
  frames as such so the UI can say what they actually are.
* **Memory depth only 3000 points at 50 MSa/s** = **6 µs per screen** (10 div) real-time;
  ETS = 300 ns per screen. Anything between (e.g. 1 µs/div) is **not available** in one
  shot - unless the capture reveals a pre/post-trigger or delay mechanism.
  Do not fake middle timebases by decimating a single shot: false consistency, and the
  app's timebase snapping refuses rates that are not in the profile anyway. A slow-rate
  mode by repeated-shot decimation *can* be offered explicitly later, at the cost of
  missing anything that happens between acquisitions.
* **The isolation boundary**: BNC ground ↔ USB ground are galvanically separated. Great,
  until someone ties them: the app can (and should) display the rating, and the driver's
  info block should say so. Test commands work while the USB side is grounded and the
  signal side is floating - the CP210x route stays transparent (the MCU handles it all).
* **Probe compensation output**: a 3 V / 1 kHz square that **must never be shorted or
  back-driven** - automation that manages sources must never drive it, and only a scope
  input (to measure the calibration edge) belongs on it.
* **Stacked units are separate USB devices.** 3000 bytes per acquisition is trivial
  bandwidth for any hub, but each unit still needs a properly enumerated COM port - a
  flaky hub is the usual reason stacked units drop out mid-session. The side connector
  carries inter-unit trigger sync only, never waveform data.
* **The "greater-than"/"less-than" trigger modes** are not present in the application's
  `ScopeTrigger.condition` (rise/fall only). Either map them to edge trigger and relax
  the hysteresis in the application, or extend `ScopeTrigger.condition` carefully - a
  profile field like `trigger_conditions=("rise", "fall", "greater", "less")` would be the
  clean way, but it touches the UI; decide after the capture confirms what the hardware
  actually does with those modes.
* **Windows-exclusive access**: like every COM port, it must not be open in a terminal
  while the scanner runs - `DeviceOpenError` (port in use) is already handled by the app
  stack.
* **No UI changes needed**: scopes already appear as a family; the *Oscilloscope* card,
  scope store and acquisitions are per-device and function with 1-channel models (the app
  supports any number of simultaneously connected scopes).

## Verification checklist (when hardware is in hand)

1. `tools/hw_usbscope50.py --discover` sees the port by VID/PID *and* by product string.
2. Open with the *captured* baud; send nothing; assert `info` shows the expected product
   version from the connect burst (if it exists).
3. Apply every command from the capture table - the probe-comp square measures as
   ≈ 1.000 kHz, with the span anchored against the **3.00 V** reference on each range; a
   step signal reproduces with the correct pre/post-trigger split.
4. Trigger: rise/fall on the probe comp output; greater/less if confirmed; force delivers
   with the trigger disabled.
5. ETS mode shows a stable image vs a repeating signal and a blank-ish image vs noise.
6. Two stacked units deliver at the same time and their frames align via a sync group.
7. `python -m pytest tests/test_usbscope50.py` passes with a fake link following the
   capture-derived command table.
