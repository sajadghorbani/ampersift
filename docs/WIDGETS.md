# Widget library

A collection of 28 dashboard cards - indicators, plots, analysis and monitors - that show **any number the application receives**:
the current of a PPK2 / Otii Arc, the channels of a bench instrument (a multimeter's reading, a supply's V / I / P, the attenuator's
channels, a chamber's temperature) and the **numbers found in the lines of a UART**. Add one from *View ▸ Add panel* (four
*Widgets - …* groups), or open the **Widgets** tab for a ready-made dashboard (readouts, gauge, radial meter, channel status, a
multi-channel plot, an FFT, the UART log, a histogram, an XY plot, decoded messages, live data and a data log).

Code: `app/ui/channels.py` (the channel layer, Qt-light), `app/ui/panels/w_base.py` (the shared card), `w_indicators.py`, `w_plots.py`,
`w_analysis.py`, `w_monitors.py`; tests `tests/test_widgets.py`.

## Channels

| Kind | Key | What | Unit |
|---|---|---|---|
| `p` | `p\|live\|<source>\|I` | the current of a PPK2 / Arc, read through the envelope pyramid (the full 100 kSa/s for spectra) | A |
| `s` | `s\|live\|<source>\|<channel>` | a channel of a bench instrument | its own |
| `u` | `u\|live\|<uart>\|<field>` | a number found in the lines of a UART | none |
| `v` | `v\|live\|script\|<name>` | a number a script publishes (`ampersift.signal`; menu group *Script*); live only, not recorded; the unit `%` gives gauges a fixed 0 - 100 scale | its own |

A card keeps its choice in the saved layout (`keys`, `window_s`, `options`). **Until you choose, it shows the first channels there are**
(those of the device selected in the sidebar first), so a new card is never empty when something is connected. Windows are relative to
*now*: the last 2 s ... 15 min.

### Numbers in UART lines

Every line a UART source receives is scanned (about 7 times a second, once for all cards):

| Looks like | Type | Fields |
|---|---|---|
| `temp=23.5 hum:41` | KV | `temp`, `hum` |
| `{"t": 23.5, "v": {"a": 1}}` | JSON | `t`, `v.a` (arrays: `x[1]`, `x[2]`) |
| `1.2, 3.4 5.6` | CSV | `v1`, `v2`, `v3` |
| `OK:MEAS,3.286,124.5,32.4` | CSV (a label, then numbers) | `MEAS.1`, `MEAS.2`, `MEAS.3` |
| `CH1,24.5,CH2,13.2` | CSV (name, number pairs) | `CH1`, `CH2` |
| `0xAA 0x55 0x01 0x0A` | HEX | none (bytes) |
| `<inf> APP: wake #3` | TEXT | none |

Each field is a channel (20 000 readings kept). The first look reads the last 4 000 lines; later ones only the new lines.

## The cards

Every card has the same `⋮` menu: **Channels** (grouped by device) or **Channel** (one at a time), **Window**, and its own options.

**Indicators**

| Card | Shows | Options |
|---|---|---|
| Digital Readout (`w_readout`) | a tile per channel: name, the value in large type, a bar between the ends of its range | range bar, **large numerical display**, reset ranges |
| Analog Gauge (`w_gauge`) | a gauge per channel | arc 270° / semicircle / needle dial, green-amber-red zones |
| Radial Meter (`w_radial`) | a ring filled to the channel's place in its range, the value in the middle | percent of the range |
| Level Indicator / Progress Bars (`w_level`) | vertical tanks | horizontal progress bars |
| Channel Status (`w_status`) | OK / STALE / OVERLOAD / NO DATA and the value, per channel | |

A range follows what was seen (round numbers, it only widens); percentages are 0-100.

**Plots** - the last *Window* seconds, newest at the right (a plot of one unit has the unit and an SI prefix on its axis; channels of
different units are drawn *normalised*, each to 0 - 1)

| Card | Shows |
|---|---|
| Multi-Channel Plot (`w_plot`) | lines, a legend column, a min / max band for a PPK2; style line / step / scatter / area, normalise |
| Step Plot (`w_step`), Scatter Plot (`w_scatter`), Area Chart (`w_area`, stacked) | the same card with another default look |
| Strip Chart (`w_strip`) | a lane per channel on one time axis |
| Waveform Display (`w_waveform`) | a sweeping trace that starts over at the left, like a scope or an ECG monitor |
| XY Plot (`w_xy`) | one channel against another, the trail fading with age; X and Y chosen in the menu |
| Bar Chart (`w_bar`) | the newest value (or the window's mean) of each channel |
| Stacked Bars (`w_stacked`) | buckets of the window, each stacking the channels' means |
| Pie Chart (`w_pie`) | the share of each channel, as a pie or a donut |
| Heatmap (`w_heatmap`) | channels against time, coloured by value (each row to its own range, or one scale) |
| Correlation Matrix (`w_corr`) | the Pearson correlation of every pair, -1 to +1 |

**Analysis**

| Card | Shows | Options |
|---|---|---|
| FFT Spectrum (`w_fft`) | the one-sided amplitude spectrum of one channel; the strongest peak named | size 256-32768, window function, averaging, dB / linear, log frequency, remove DC |
| Spectrogram (`w_spectrogram`), Waterfall Plot (`w_waterfall`) | the spectrum over time (colour image / stacked lines) | size, window function |
| Value Histogram (`w_hist`) | how often each value occurred (channels of one unit overlaid) | bins, mean and ± 1 σ, normal curve |
| Peak Detection (`w_peaks`) | the signal with its peaks marked and a table of the last peaks (when, height, interval) | threshold (mean + k σ), closest two peaks |
| Signal Statistics (`w_signal`) | last, min, max, mean, σ, RMS, peak to peak, median, rate, count | |

A PPK2 is analysed from its raw samples at the sample rate; an instrument or a UART field is interpolated onto an even time grid.

**Monitors**

| Card | Shows |
|---|---|
| Live Data (`w_live`) | channel, value, min, max, mean of the window |
| Data Log (`w_datalog`) | a timestamped row per reading of the first channel, the other channels as they were then; follow, export CSV |
| Hex Viewer (`w_hex`) | the received lines as bytes: offset, hex and text; bytes per row, encoding |
| Decoded Messages (`w_decoded`) | every line decoded: time, source, type, the fields found, and whether a hex packet's checksum is right |
| Packet Inspector (`w_packets`) | the same with a detail pane: the text, the bytes, the fields, the checksum (sum8 / xor8 / CRC-16 Modbus) |

The serial terminal is the existing *UART Logs* card.

## Selecting a window

Shift+drag on the line, step, scatter, area and strip plots selects a window (the band slides left with the data and goes when it has left the plot)
and a line under the plot gives the minimum, mean, maximum, standard deviation and peak to peak of every channel in it; *Selection ▸ Statistics
of the selection* in the card menu switches it off. The sweeping waveform display wraps time, so it has nothing to select.

## Scripting

Every new feature must also be exposed to scripting ([SCRIPTING.md](SCRIPTING.md)). For this library that is automatic when the checklist
is followed: a new card is a `PANEL_TYPES` entry, and `ampersift.workspace.add_panel("<type>", ...)` adds every type with the options its
`to_config` holds (`ampersift.workspace.panel_types()` lists them); a new source of numbers is a channel in `ui/channels.py: list_channels`,
which `ampersift.channels()` returns, and a new *kind* of channel needs its name in `scripting/channels.py: KIND_NAMES`. The numbers a card
shows are what a script reads with `ampersift.channels()` / `Channel.window()` / `Channel.stats()`. Add the type to the test that adds every card from a script
(`tests/test_scripting_ui.py`) if it needs options of its own. What a script computes is shown by these cards through *signals*
(`ampersift.signal(name, unit)`, kind `v`: `ScriptSignals` in `ui/channels.py`), so a gauge or a readout can show a measurement a script made; what a
script captures (a scope frame, a spectrum) is not a channel: the *Script Plot* card (`panels/script_plot.py`, `ampersift.workspace.plot`) draws arrays the
script gives it in the look of these plots.

## Status

Verified against simulated devices and synthetic UART lines (`tests/test_widgets.py`: parsing, the channel layer, the spectrum and
peak maths, every card on live data, the interesting options, saved layouts, the Widgets tab). Not tried with a real device.
