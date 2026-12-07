# Device protocols

One file per device or protocol: how the application talks to it, which commands it sends, how it reads the answers, and what has
and has not been tried on real hardware. The code is the authority; each file names the module that implements it.

| File | Device / protocol | Link | Module | Tried on real hardware |
|---|---|---|---|---|
| [ppk2.md](ppk2.md) | Nordic Power Profiler Kit II | USB serial, binary stream | `devices/transports.py`, `devices/ppk2_decode.py` | ampere-mode read path yes; source-mode commands no (see [HARDWARE_VALIDATION](../HARDWARE_VALIDATION.md)) |
| [uart.md](uart.md) | UART log sources | serial, text lines | `devices/transports.py`, `devices/uart_lines.py` | no |
| [owon-xdm1041.md](owon-xdm1041.md) | OWON XDM1041 multimeter | USB serial, SCPI | `devices/instruments.py` | no |
| [owon-spe6053.md](owon-spe6053.md) | OWON SPE6053 power supply | USB serial, SCPI | `devices/instruments.py` | no |
| [korad-kd3005p.md](korad-kd3005p.md) | Korad KD3005P power supply | USB serial, KA-series ASCII | `devices/korad.py` | no |
| [east-tester-etp3005a.md](east-tester-etp3005a.md) | East Tester ETP3005A power supply (ETP3000A series, no output switch) | RS-232 (USB-RS232 adapter), SCPI-like | `devices/east_tester.py` | no |
| [keithley-dmm6500.md](keithley-dmm6500.md) | Keithley DMM6500 multimeter | LAN socket or VISA, SCPI | `devices/keithley.py` | no |
| [unit-utg932e.md](unit-utg932e.md) | UNI-T UTG932E function / arbitrary waveform generator (2 channels) | USB (serial / VISA), LAN | `devices/utg900e.py` | no |
| [minicircuits-rc4dat.md](minicircuits-rc4dat.md) | Mini-Circuits RC4DAT / RC8DAT attenuators (4 / 8 channels) | Ethernet, HTTP | `devices/attenuator.py` | no |
| [qoitech-otii-arc.md](qoitech-otii-arc.md) | Qoitech Otii Arc / Arc Pro | Otii application, TCP | `devices/otii.py` | no |
| [qoitech-otii-arc-serial.md](qoitech-otii-arc-serial.md) | Qoitech Otii Arc over its serial port (native Otii 2 connection) | USB serial, text lines | `devices/otii_native/arc_serial.py`, `devices/otii_direct.py` | no (driver from a community project; traffic captured from a real Arc) |
| [qoitech-otii3-core.md](qoitech-otii3-core.md) | Qoitech Otii 3 Arc / Ace through `otii_core.exe` (native Otii 3 connection) | `otii_core.exe` console JSON over TCP | `devices/otii_native/core.py`, `devices/otii_direct.py` | no |
| [votsch-vt4002.md](votsch-vt4002.md) | Vötsch VT 4002 climate chamber | RS-232, ASCII | `devices/vt4002.py` | no |
| [owon-vds1022.md](owon-vds1022.md) | OWON VDS1022 / VDS1022I oscilloscope | USB, native (WinUSB through `ctypes` / libusb-1.0) or through the user-installed `vds1022` package | `devices/owon_native.py`, `devices/scope.py` | no |
| [tektronix-dpo4034.md](tektronix-dpo4034.md) | Tektronix DPO4034 (MSO / DPO4000 series) oscilloscope | PyVISA, USB-TMC or Ethernet VXI-11 | `devices/tek_dpo4000.py` | no |
| [hantek-6022.md](hantek-6022.md) | Hantek 6022BE / 6022BL oscilloscope | USB, native (WinUSB through `ctypes` / libusb-1.0), FX2 firmware loaded by the application | `devices/hantek6022.py`, `devices/fx2.py`, `devices/usbnative.py` | yes - 2026-10-20 ([HARDWARE_VALIDATION](../HARDWARE_VALIDATION.md)) |
| [usbscope50.md](usbscope50.md) | Elan Digital Systems USBscope50 oscilloscope | USB serial (CP210x VCP @ 921600), opaque binary - protocol recovered from the vendor DLL and live-confirmed | `devices/usbscope50.py` (driver shipped 2026-10-22: free-running untriggered DC-coupled frames, byte-compared with the vendor DLL; hardware trigger, AC/GND coupling and the start-up zero calibration still open, none of it run on the real scope since the cross-check) | yes |

## Adding a device: the checklist

1. The driver and its simulated link, behind the interface of its kind (below, and `docs/ARCHITECTURE.md`); one protocol file here and a
   row in the table above.
2. **Every new feature must also be exposed to scripting** ([../SCRIPTING.md](../SCRIPTING.md)): a new kind of source needs its handle class
   in `app/scripting/devices.py` (`CLASS_FOR_KIND`, `PARAMS_CLASS`, `DEFAULT_NAMES`); a new model of an existing kind is reached through
   `ampersift.add_device(kind, model=...)` and the typed accessors - check that the calls of its class (`Scope.reference_output`,
   `PowerSupply.output` ...) refuse what the model cannot do with the manager's reason; a new manager command needs its entry in
   `app/scripting/coverage.py`, its documentation and a test in `tests/test_scripting.py` against the simulated device.
3. Tests for the driver, the worker and the UI as for the devices above; say what was and was not tried on the real device.

## Common structure of the instrument drivers

The bench instruments (multimeters, supplies, attenuator, chamber) share one layering:

* A **link** (`devices/scpi_links.py`, plus the Korad, East Tester and Vötsch links in their own modules) carries one command per call:
  `write(cmd)` sends, `query(cmd)` sends and returns the reply. Links are `SerialScpi` (LF-terminated lines), `TcpScpi` (raw socket,
  LF), `VisaScpi` (`pyvisa`), `HttpLink` (HTTP GET, the body is the reply), `KoradLink` (no terminators), `EtpLink` (LF lines, 0.2 s between commands) and `Vt4002Link` (CR frames).
* A **driver** turns commands into readings: `open()` identifies the instrument and reads its state, `read()` returns one tuple of
  channel values, the other methods are user commands. Only the worker thread of a source touches a driver.
* **Opening never changes an output.** Connecting identifies and reads; supplies, the attenuator and the chamber change only on an
  explicit user action (or a running Voltage / Temperature Chamber Control program).
* Every instrument has a **simulated link** that answers in the instrument's format, so the parsing and command sequences are
  tested without hardware (`Sim...Link` in the same module).
* Errors are `DeviceOpenError` (cannot open), `DeviceDisconnected` (the link broke) and `DeviceProtocolError` (unexpected or missing
  answer); each carries a hint that is shown to the user.
