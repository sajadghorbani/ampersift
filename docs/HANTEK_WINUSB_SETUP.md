# Windows driver setup for the Hantek 6022BE / 6022BL (WinUSB through Zadig)

Why a scope like this shows up twice on Windows, why the application cannot fix that by
itself, and the exact one-time procedure. This is written from an actual installation on
Windows 11 (2026-10-20); everything in *Evidence from a real PC* below was observed on the
machine it was written on. The protocol and the driver internals live in
[hantek-6022.md](protocols/hantek-6022.md); this page is only about getting the two USB
identities into a state the operating system can hand over.

## The two identities ("phase 1" and "phase 2")

The FX2 has no firmware of its own, so it appears on the bus as **a different device** from
the one it becomes when the firmware runs - with different USB ids and (on Windows) a
different driver binding. Driver bindings are per hardware id, so **WinUSB has to be bound
to both**:

| Phase | What the chip is | USB id | Appears as | Needs WinUSB |
|---|---|---|---|---|
| 1 | Blank FX2, no firmware yet | `04B4:6022` (BE) / `04B4:602A` (BL) | nameless device, no `Service`, Device Manager reports *Code 28* | yes |
| 2 | Firmware (bundled sigrok) running | `1D50:608E` | `fx2lafw`, model 6022BE/BL by device version | yes, again |

With the OpenHantek6022 firmware (`dso6022be.hex`) phase 2 is `04B5:6022` / `04B5:602A`
instead; with sigrok's `fx2lafw` it is `1D50:608E` (confirmed by the `VID_1D50&PID_608E`
descriptor inside `app/assets/firmware/hantek/fx2lafw-hantek-6022be.fw`). Phase 2 **cannot
be installed in advance on a fresh PC**: the device does not exist on the bus until
something has loaded the firmware once. It does appear after the application (or
`tools/hw_hantek.py`) first connects with phase 1 already bound - the failed phase-2
bind is then reported in the card tooltip (*last error*), and Zadig can bind it.

Both bindings are remembered by Windows. Unplug, replug, reboot, restart the application:
the firmware is re-uploaded automatically at every power-up, but the **driver step never
comes back**.

## Why it cannot be automatic

* Windows only auto-installs drivers that a vendor shipped. Hantek ships no WinUSB
  visibility package, and this application deliberately talks USB itself (no vendor SDK),
  so there is no vendor driver to piggyback on.
* Binding WinUSB to an arbitrary `VID_…&PID_…` means installing a driver package: an
  administrator elevation and a signed catalog. Zadig (libwdi) synthesizes exactly such a
  package on the fly. A portable, unsigned application cannot do that silently.
* The application surfaces the problem where it can: the source card tooltip and the
  Device Control card's *Info* tab show *"04B4:6022 is not bound to WinUSB"*, and the
  settings dialog shows the same hint. With auto-reconnect on, the source loops
  connecting → reconnecting until the driver exists - it is not a bug that it does not
  finish.

*(Concrete improvement idea: the application could detect an unbound known id and offer a
UAC-prompted "install WinUSB for this scope now" helper instead of the Zadig detour.)*

## The procedure (one-time, ~2 minutes)

1. Close the application (it would keep retrying during the install), and close
   OpenHantek / PulseView / Hantek's own software - only one program may use the scope.
2. **Phase 1:** start [Zadig](https://zadig.akeo.ie); *Options → List All Devices*; select
   the entry by USB id `04B4 6022` (the scope without firmware - its name may be blank,
   because Windows does not know it yet); driver **WinUSB** (default) → *Replace Driver*;
   wait for the finish.
3. Start the application and connect the scope. It now loads the firmware and the scope
   re-enumerates as the second identity.
4. **Phase 2:** open Zadig again (*List All Devices*), select the entry by USB id
   `1D50 608E` - it shows up as *fx2lafw* with a real name; **WinUSB** → *Replace Driver*.
5. Connect in the application again - it reaches *running*.

Caveats, all observed in practice:

* **Do not unplug the scope between step 3 and step 4.** A replug restarts the chip into
  its firmware-less phase 1 identity; the step-4 install then finds nothing. Solution:
  reconnect in the application (it re-uploads the firmware), keep it connected, and bind
  `1D50 608E` while it is on the bus.
* Select entries **by USB id, read the numbers**: the machine also has other vendor tools
  (J-Link, nRF, ...) and drivers get replaced when you click Replace Driver.
* Replacing a *working* driver of another device is what the *Replace* wording warns
  about; for a driver-less device it reads *Install Driver*.

## Evidence from a real PC (Windows 11, one 6022BE)

Enumeration through the application's own backend (`app/devices/usbnative.py`) before any
driver existed:

```
IDS      : 04B4:6022
driver   : ''                    <- no Service value: Windows cannot hand the device over
WinUSB if-path present: False    <- the open attempt fails here
```

Registry after Zadig phase 1 (the "not bound" problem is gone at that point):

```
HKLM\SYSTEM\CurrentControlSet\Enum\USB\VID_04B4&PID_6022\7&2f7dd03f&0&4
    Service    REG_SZ    WinUSB
```

After the firmware had loaded and the source reconnected once more, the second identity
existed and reported *Code 28* until phase 2 was bound:

```
HKLM\SYSTEM\CurrentControlSet\Enum\USB\VID_1D50&PID_608E\Hantek_6022BE
    DeviceDesc  REG_SZ  fx2lafw
    ConfigFlags REG_DWORD 0x40      (CONFIGFLAG_FAILEDINSTALL - no driver bound yet)
```

The driver package Zadig installed is visible in the driver store (`pnputil /enum-drivers`
→ `libwdi` provider, `USBDevice` class) - that is the catalog-sniffing mechanism libwdi
uses, and why the manual run is the reliable way rather than hand-writing an INF.

## Check scripts

* `python tools/hw_hantek.py --list` - shows every Hantek identity on the bus and whether
  each is bound to a usable driver (`driver: WinUSB  usable` is the healthy line).
* `python tools/hw_hantek.py --model hantek6022be` - the full tool: open, 10+ frames, rates.
* Out-of-the-application connect test (enumerate → firmware → open → apply → acquire):

```
Step 1/3: device: Hantek 6022BE | usb: 1D50:608E | driver: WinUSB | firmware: already running
Step 2/3: sample rate: 1e+06 Sa/s (firmware family: sigrok)
Step 3/3: frame 1..5: 1e+06 Sa/s, triggered=True, CH1 -0.04 .. 2.00 V
SUCCESS
```

A diagnosis script that lists all present USB devices with their bound driver (the same
core as `--list`, but also everything else on the bus) is useful to spot "I installed it
but for the wrong device" situations.

## Troubleshooting

| Symptom | Cause | Remedy |
|---|---|---|
| Tooltip says *not bound to WinUSB* with `04B4:6022` | phase 1 driver missing | step 2 again |
| Same but on `1D50:608E` (or `04B5:6022`) | phase 2 driver missing | step 4 again |
| *The scope did not come back after loading the firmware* | phase 2 device appeared but unbound; or the firmware file is for another model | check Zadig list for `1D50 608E` / `04B5 6022`; check the firmware family |
| *In use by another program* | OpenHantek / PulseView / another copy holds it | close the other program |
| Connecting works, then dies after replug | the chip restarted into phase 1 and the firmware was not loaded (application closed or the source disconnected) | connect in the application - the automatic firmware upload runs again |
| ADC data present, but zero offset off | the analogue zero is nominal (factory EEPROM unused by this driver) | run *Calibrate* with the inputs shorted (the Oscope card action) |
