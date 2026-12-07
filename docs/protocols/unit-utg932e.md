# UNI-T UTG932E function / arbitrary waveform generator

**Link:** the generator's USB-Device port (Type-B) is what the manual means by "USB": on most units it shows up as a **serial port** (SCPI text
lines, commands end with `\n`, replies are read up to `\n`, 115200 baud, 1.5 s timeout - `SerialScpi`); a unit may instead show up as a **USB-TMC**
instrument (`VisaScpi` with `pyvisa`) and a unit with a LAN port takes a raw SCPI socket (`TcpScpi`, port 5025 unless changed). **Modules:**
`devices/utg900e.py: Utg900e` (simulated: `SimUtgLink`), `devices/scpi_links.py`. **Source:** UNI-T's "UTG Series Programmable Signal Source" programming
manual (the file UNI-T and Batronix distribute as the UTG900E programming manual).

**Not tried on a real generator.** Everything below is what the manual says; the driver is tested against `SimUtgLink`, which answers the way the manual
describes (numbers in scientific notation such as `2e+3`, switches as `0` / `1`, choices as their keyword such as `SINe`). The manual has no error
queue, so a value the instrument does not accept is not reported: the driver reads every setting back after setting it and returns what it found.
Connecting only reads - no output is switched on, no setting is changed.

## Commands used

| Command | Meaning |
|---|---|
| `*IDN?` | `UNI-T Technologies,UTG932E,<serial>,<firmware>`; must contain `UTG` or `UNI-T` |
| `*RST` | factory settings (every output off); only on the user's request |
| `:CHANnel<n>:OUTPut {ON\|OFF}` | output of channel `n` (1, 2) |
| `:CHANnel<n>:INVersion`, `:OUTPut:SYNC` | invert the signal; the SYNC connector follows this channel (one at a time) |
| `:CHANnel<n>:LIMit:ENABle`, `:LIMit:LOWer`, `:LIMit:UPPer` | keep the output between two voltages |
| `:CHANnel<n>:AMPLitude:UNIT {VPP\|VRMS\|DBM}`, `:LOAD <Ω>` | amplitude unit; output load (1 to 10000, 10000 = high impedance) |
| `:CHANnel<n>:BASE:WAVe {SINe\|SQUare\|PULSe\|RAMP\|ARB\|NOISe\|DC}` | the carrier |
| `:CHANnel<n>:BASE:FREQuency`, `:PHASe`, `:AMPLitude`, `:OFFSet`, `:HIGH`, `:LOW`, `:DUTY` | Hz, degrees (-360 to 360), in the amplitude unit, V, V, V, % |
| `:CHANnel<n>:RAMP:SYMMetry`, `:PULSe:RISe`, `:PULSe:FALL` | ramp symmetry (%), pulse edge times (s) |
| `:CHANnel<n>:ARB:INDex`, `:ARB:SOURce {INTernal\|EXTernal}` | which stored arbitrary waveform |
| `:CHANnel<n>:MODe {CONTINUE\|AM\|PM\|FM\|FSK\|Line\|Log}` | continuous, modulation, linear / logarithmic sweep |
| `:CHANnel<n>:MODulate:WAVe {SINe\|SQUare\|UPRamp\|DNRamp\|ARB\|NOISe}`, `:MODulate:FREQuency`, `:MODulate:DEPTh` | the modulating wave, its rate, the AM depth (%) |
| `:CHANnel<n>:MODulate:ARB:INDex`, `:MODulate:ARB:SOURce` | an arbitrary modulating wave |
| `:CHANnel<n>:FM:FREQuency:DEV`, `:PM:PHASe:DEV`, `:FSK:HOPPing:FREQuency` | FM deviation (Hz), PM deviation (°), FSK hop frequency |
| `:CHANnel<n>:SWEep:FREQuency:STARt`, `:STOP`, `:SWEep:TIMe` | sweep start and stop frequency, sweep time (1 ms to 500 s) |
| `:SYSTem:PHASe:MODe {INDependent\|SYNChronization}` | whether both channels start together |
| `:SYSTem:CYMometer {ON\|OFF}`, `:SYSTem:CYMometer:FREQuency?` | the frequency counter (it turns the sync output off while on) |
| `:SYSTem:LOCK`, `:SYSTem:BEEP`, `:SYSTem:BRIGhtness {10\|30\|50\|70\|90\|100}`, `:SYSTem:SLEEP:TIMe {CLOSe\|1\|5\|15\|30\|60}` | key lock, beep, backlight, screen sleep |

Every command above that takes an argument also has a query form (`?`). Not used: `:WARB<n>:CARRier` / `:MODulate` (writing an arbitrary waveform:
4096 points, the file format is not in the manual), `:DISPlay?` (a binary screen dump), `:KEY:<key>`, `:SYSTem:CONFigure`, `:SYSTem:LANGuage`,
`:SYSTem:NUMBer:FORMat`.

## How the source behaves

* **Recorded channels:** `CH1 freq` (Hz), `CH1 amp` (Vpp, only while the channel's amplitude unit is Vpp, else NaN), `CH2 freq`, `CH2 amp`, and `Counter` (Hz,
  only while the counter is on). Each poll (default 0.5 s) reads those and three more settings in turn, so a change made on the front panel shows up
  within seconds; `state()` holds every setting that matters for the waveform and mode each channel is in.
* **Setting:** a change is validated first (frequency within what the waveform allows - 30 MHz sine, 15 MHz square and pulse, 400 kHz ramp, 6 MHz arbitrary
  - amplitude of at least 1 mV, duty and symmetry 0 to 100 %, phase -360 to 360 °, ...), sent in a fixed order (unit and load, waveform and mode,
  the numbers, the output last) and read back; the answer says what the instrument took. The datasheet limits are soft: the instrument has the last word.
* **Events:** switching an output, and changing the waveform, frequency, amplitude or mode of a running channel, are events on the charts.
