# Mini-Circuits RC4DAT / RC8DAT multi-channel attenuators

The whole RC4DAT / RC8DAT family: four (RC4DAT) or eight (RC8DAT) independent channels, 0-30 ... 0-120 dB in 0.25 dB (0.05 dB) steps.
**Link:** Ethernet; every command is an **HTTP GET** whose path is the command and whose response body is the reply (`HttpLink`:
`GET /:ATT?` on port 80, 3 s timeout, a new connection per command, status 200 expected). **Modules:** `devices/attenuator.py: Rc4dat`
(simulated: `SimAttLink`), `devices/scpi_links.py: HttpLink`, `devices/specs.py: ATT_MODELS` / `att_model()`. **Source:** Mini-Circuits
"Test Solutions - Programming Manual, Programmable Attenuators" (10-Aug-21), section 2.4 *SCPI - RC4DAT & RC8DAT (Multi-Channel)
Attenuation Functions*; the same strings work over Telnet. The device's IP address is set with Mini-Circuits' own software; a password is only
needed when one was enabled on the device (not supported). The single-channel RCDAT models (`:SETATT=<dB>`, one value) are not supported.

## Models

| Key (`AttParams.model`) | Model | Channels | Range | Step | Frequency |
|---|---|---|---|---|---|
| `rc4dat-6g-30` | RC4DAT-6G-30 | 4 | 0-30 dB | 0.25 dB | 1-6000 MHz |
| `rc4dat-6g-60` (default) | RC4DAT-6G-60 | 4 | 0-63 dB | 0.25 dB | 1-6000 MHz |
| `rc4dat-6g-95` | RC4DAT-6G-95 | 4 | 0-95 dB | 0.25 dB | 1-6000 MHz |
| `rc4dat-8g-95` | RC4DAT-8G-95 | 4 | 0-95 dB | 0.25 dB | 1-8000 MHz |
| `rc4dat-8g-120h` | RC4DAT-8G-120H | 4 | 0-120 dB | 0.05 dB up to 105 dB, 0.10 dB above | 200-8000 MHz |
| `rc8dat-8g-95` | RC8DAT-8G-95 | 8 | 0-95 dB | 0.25 dB | 1-8000 MHz |

The model is chosen in the source's settings (*Model*): it decides how many channels are recorded (`CH1` ... `CH4` / `CH8`) and, until the
device is connected, the range and step. When the device is connected the range and step come from the model it reports (`:MN?`); a device
with another **number of channels** than the source is set up for is refused with a message that names both (the recorded channels depend on
the model). A model of the family that is not in the table is read from its name (`RC4DAT-8G-65H`: 4 channels, 65 dB, fine step), anything else
keeps the configured model's limits and says so in the device's *Info* tab.

## Commands used

| Command (path of the GET) | Reply | Meaning |
|---|---|---|
| `:MN?` | `MN=RC4DAT-6G-60` | model name; must contain `DAT` |
| `:SN?` | `SN=<serial>` | serial number |
| `:ATT?` | `15.0 25.25 10.0 57.75` | attenuation of every channel in dB, separated by spaces (4 or 8 values) |
| `:CHAN:<n>:SETATT:<dB>` | `1` / `0` | set channel `n`; `1` = done, `0` = failed or invalid value |
| `:CHAN:1:2:3:4:SETATT:<dB>` | `1` / `0` | several channels to one value (channel numbers separated by `:`) |
| `:SetAttPerChan:1:10_2:20.5` | `1` / `0` | several channels to different values (`channel:dB` pairs joined by `_`); a device that answers `0` gets one command per channel instead |

The value is limited to the model's range and rounded to its step before it is sent (`15.75`, `10`, `110.1` on the 120H).

## Sequences

* **Open:** `:MN?`, `:SN?`, `:ATT?`. **Nothing is written.**
* **Poll:** `:ATT?` once per `poll_s` (default 1 s). The values are recorded as channels `CH1` ... (dB).
* **Control:** `:CHAN:<n>:SETATT:<dB>` for one channel, all channels in one command, or a group with different values in one command; the
  application records every change as an event (`CH2 33.25 dB`). Nothing is powered by the attenuator, so no confirmation is asked.
  The card applies every edit by itself (typing, arrows, slider); its channel switch is a view-side lock (the attenuator has no channel switch).
  A Sweep can drive one channel or all of them (see [../SWEEP.md](../SWEEP.md)).

## Status

Not tried on a real RC4DAT / RC8DAT; exercised against `SimAttLink` for every model of the table (`tests/test_attenuator_family.py`,
`tests/test_instruments_more.py`). Unverified: the exact reply formats, the models' reported names, behaviour with a password set, whether the
firmware of each model answers `:SetAttPerChan`, timing of several commands in a row.
