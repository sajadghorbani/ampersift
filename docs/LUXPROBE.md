# LuxProbe

LuxProbe is a device that **reads physical indicators with a camera**: the digits of a multimeter or a power supply, a status lamp, a pressure
gauge, an LCD line, a mechanical counter, an analog clock. It turns each of them into a **property** of the device - a number, a state, a text,
with a confidence - and the properties go where every other measurement of the application goes: cards, charts, recordings, scripts, the control
API, Prometheus and MQTT. Use it for equipment that has no interface, or to check what a device *shows* against what it *reports*.

* [What it reads](#what-it-reads) · [Quick start](#quick-start) · [The card: DEFINE and RUN](#the-card-define-and-run) · [The profile](#the-profile)
* [The decoders](#the-decoders) · [How a picture becomes a value](#how-a-picture-becomes-a-value) · [Device properties](#device-properties)
* [Cameras](#cameras) · [Scripting](#scripting) · [Writing a decoder](#writing-a-decoder) · [Limits](#limits-and-what-is-not-verified) · [Files](#files)

## What it reads

| Decoder (`kind`) | Reads | Publishes (`<region>` = the region's name) |
|---|---|---|
| `seven_segment` | 7-segment digits, with decimal points, a minus sign, optionally letters (`A b C d E F h n o r t u y`) | `<region>` (number), `<region>.text` |
| `fourteen_segment` | 14- / 16-segment letters and digits | `<region>` (text), `<region>.number` |
| `lcd_text` | text on a character LCD, a graphic LCD or an OLED (taught characters; Tesseract or an ONNX model when installed) | `<region>` (number), `<region>.text` |
| `led` | a lamp: off, on or blinking; its colour, brightness and blink rate | `<region>` (`off` / `on` / `blink`), `.color`, `.blink_hz`, `.level` |
| `rolling_counter` | mechanical digit wheels (odometer, utility meter), also wheels caught between two digits | `<region>` (number), `<region>.text` |
| `dial` | a needle over a scale: pressure gauge, voltmeter, thermometer dial (linear or logarithmic scale, or taught marks) | `<region>` (value), `<region>.angle` |
| `clock` | an analog clock face, with or without a second hand | `<region>` (`HH:MM:SS`), `<region>.seconds` |
| `neural_digits` | digits with **nothing to set up or teach**: 7-segment, LED, LCD, printed, with decimal point and minus sign, or the wheels of a counter (a built-in neural network; a `.onnx` / `.tflite` model of yours can replace it) | `<region>` (number), `<region>.text` |
| `neural_dials` | the pointer dials of a water / gas meter, read by a `.onnx` / `.tflite` pointer model you provide (the analog models of AI-on-the-edge-device work) | `<region>` (number), `<region>.text` |

More decoders are [a small plugin](#writing-a-decoder) away.

## Quick start

1. *Add > LuxProbe (camera)…* (the sidebar's Add button or *Acquisition ▸ Add source*). The settings dialog is where the **camera is chosen**:
   *Camera (Qt)* (any camera the system lists, no extra package), *Camera (OpenCV)* (needs `opencv-python-headless`; also network streams), or
   *Picture or video file* (define the regions on a photograph without the hardware). The simulated probe photographs a virtual panel: nothing to
   plug in.
2. Connect it, then *Tools ▸ LuxProbe…* (or the device's menu: *Open LuxProbe*): the LuxProbe tab, a card and a chart of the numbers.
3. **Define:** *Set corners*, drag the four numbered handles onto the corners of the front of the hardware, switch to *Straightened*, drag a
   rectangle around each display or lamp, choose its decoder, teach it where it needs teaching (see below).
4. **Run:** the live picture with every region's outline and value painted over it, and the table of properties.

The values are channels of the device from the first picture: add a *Digital Readout* or *Multi-Channel Plot* card, record, or `ap.luxprobe().value("display")`.

## The card: DEFINE and RUN

The card has two modes (the switch in its top bar). Its options - the device, *Freeze the picture*, profile files, the picture with the values saved
as a PNG, Undo / Redo - are in the card's title-bar menu.

**DEFINE** is the calibration interface.

* **Camera view:** the picture as the camera sees it. *Set corners* puts four numbered handles on it (top-left, top-right, bottom-right, bottom-left);
  drag them onto the corners of the hardware's front. That is the **4-point perspective warp**: the plane is straightened so that regions are plain
  rectangles, whatever the camera's angle. *Whole picture* removes the warp.
* **Straightened view:** the hardware's front seen straight on. Drag on empty space to draw a region; drag a region to move it, a handle to resize it
  (arrow keys nudge the selected one, Delete removes it). A camera cannot know the proportions of a tilted panel: set the *plane size* (width x height in
  pixels, in the real proportions of the front) - a round dial must come out round - or leave *Size from the corners* on for a camera looking straight at it.
* **Regions:** the list, *Add*, *Duplicate*, *Delete*. The inspector of the selected region is built from its decoder's own description: the settings
  of the decoder, a fold-out *Picture processing* group (polarity, threshold, contrast, accumulation, smoothing, events) and the **Teach** buttons of the
  decoders that learn. *What the decoder sees* shows the region cut out of the plane, the foreground after the lighting is taken away, the reading, and
  (green / red dots on the picture) where the segments are looked at.
* Every change is applied **at once** to the running probe and saved with the source; Undo / Redo (Ctrl+Z / Ctrl+Shift+Z) step through the changes.

**RUN** processes the live feed and **paints the decoded values over the main video feed at 60 % opacity** (`luxprobe.OVERLAY_OPACITY`): each
region's outline and a chip with its name and value, red and dashed when the newest picture could not be read. The side table lists every property with
its value, confidence and age. Clicking a region selects its row.

## The profile

The profile says where the plane is and what is read. It is stored in the source's settings (`LuxProbeParams.probe`) and written as a
`.luxprobe.json` file by *Save profile…* / `device.save_profile()`; it is plain data and the same for the card, scripts and the control API.

```json
{"luxprobe": 1,
 "quad": [[0.07, 0.10], [0.93, 0.17], [0.94, 0.93], [0.05, 0.88]],
 "plane": [640, 400],
 "process_hz": 15.0,
 "rois": [{"name": "display", "rect": [0.04, 0.07, 0.40, 0.26], "decoder": "seven_segment", "params": {"digits": 4}, "unit": "V"}]}
```

* `quad` - the plane's corners as shares of the camera picture (top-left, top-right, bottom-right, bottom-left); `null` is the whole picture. `plane` -
  its size in pixels; `null` takes it from the corners. `process_hz` - how many pictures a second are analysed (the video shows every picture).
* A region (`rois[]`): `name` (letters, digits, `_` and `-`; unique), `rect` `[x, y, w, h]` in 0..1 of the plane, `decoder`, `params` (the decoder's
  settings, checked against its description), `unit`, `scale` / `offset` (`value x scale + offset` for the primary number), `polarity`
  (`auto` / `bright` / `dark`), `threshold` (`auto`, `plane`, `sauvola`, `otsu`, `fixed`; see below), `level`, `min_contrast`, `accumulate`, `window_s`, `smoothing`,
  `smooth_n`, `on_change` (a timeline event when the reading changes), `enabled`.
* A profile that cannot be used is refused with the region and the setting named (`ConfigError`); the running probe keeps the last good one.

## The decoders

**`seven_segment`** - `digits` (characters in the region, equal width), `decimals` (-1 reads the lit decimal points; 0 or more fixes the point),
`charset` (`digits`, `hex`, `all`), `slant` (degrees, italic displays), margins and the `lit` level (advanced). A blank display is reported as blank
(not as all eights). A segment is looked at in the middle of its length, so draw the region tight around the digits.

**`fourteen_segment`** - `chars`, `charset` (`digits` or `alnum`), `slant`, margins, `trim`. `0` and `O`, `5` and `S` look alike: a digit wins.

**`lcd_text`** - `engine`: `template` (built in) learns the display's own characters: put the text on the display, type it in *Teach the text shown*;
each character is stored, a second teaching of the same character is averaged in. `chars` fixes the number of characters (fixed-pitch displays), 0 cuts
them out where the picture has gaps (`gap`). `tesseract` and `onnx` are used when their packages are installed (`pip install pytesseract` and the
Tesseract program; `pip install onnxruntime` and a CTC text recogniser model: `model`, `model_charset`, `model_blank`, `model_height`); a region that
asks for one that is missing says so.

**`led`** - the lamp is compared with its surroundings: draw the region around it with a little margin. *Lamp is ON / OFF now* teach the two levels
(without teaching, `contrast` is used), a colour name can be taught with the ON state. `detect_blink` reports `blink` and its rate when the lamp switched
on and off within `blink_window` seconds.

**`rolling_counter`** - `wheels`, `decimals` (red wheels), `coupling` (`step`: an odometer's wheels move only when the one below carries; `continuous`),
`interpolate` (fraction of the last wheel). The window of every wheel is matched against the *drum* made of the taught digits 0-9 under each other, so a
wheel half-way between two digits is read, and the carries decide which digit a rolling wheel is leaving (`4.7 | 9.7` is 49.7). Teach it at readings that
show every digit 0-9 on some wheel (the wheels at rest). Draw the region just around the wheel windows (no bezel above or below), or set `pitch`.

**`dial`** - `min_angle` / `max_angle` (degrees clockwise from straight up) with `min_value` / `max_value`, `scale` (`linear` / `log`), `center`,
`radius`, or `points` (taught marks for a scale that is not linear). The needle is the line that starts at the centre; ticks and numbers that do not touch
it are ignored. *Needle is at the minimum / maximum / Add a mark* teach the end stops from the picture.

**`clock`** - `seconds` (has a second hand), `center`, `radius`, `rotation`. The hour, minute and second hands are told apart by length and thickness
and checked against each other (the hour hand must be where the time says); hands lying on top of each other (12:00:00) are resolved by that check.

**`neural_digits`** - digits read with **nothing to set up and nothing to teach**: put a region around a display or printed digits and choose this decoder. It finds the digits, the
decimal point and a minus sign in the region (italic digits are straightened first) and recognises every digit with a small neural network that comes with LuxProbe
(`app/luxprobe/models/digits11.npz`, half a megabyte, run with numpy alone: nothing to install or choose). The network was trained here from drawn digits only - the fonts of the
training computer, 7- and 14-segment, dot-matrix and rolling-wheel pictures in LED, LCD and printed colours, bent, blurred, noised, lit unevenly and given the edges of their
neighbours (`python tools/train_digit_model.py` makes it again) - not from a photograph and not from anyone else's model, so no licence comes with it. It reads a drawn
7-segment display of any colour and slant, scanned or steady, with its point and minus sign (the tests: every picture of a sweep over 5 colours, 2 slants and 10 numbers, and the
panel through the whole pipeline), and 76 of 80 printed numbers in eight fonts. **It has never seen a real display or a photograph**: how well it reads yours is for you to find
out (the card outlines the digits it cut out of the region), and a display it cannot read says so (`digit 3 is unclear`, `not recognised`) instead of guessing. Settings:
`cells` (0: find the digits; **set it to the number of wheels for a mechanical counter**, whose wheels touch each other and have no gap to find; digits that touch are otherwise cut
by their width), `decimals` (with a fixed `cells`), `min_confidence`. A `.onnx` / `.tflite` model of your own can replace the built-in one (`model`, below).

**`neural_dials`** - the pointer dials of a water or gas meter, each one tenth of the one before it. It needs a model of pointers (there is none built in; the ordinary
[`dial`](#the-decoders) decoder reads one gauge from a taught needle): `model` is a `.onnx` file (run with `onnxruntime`) or a `.tflite` file (run with `ai-edge-litert`,
`tflite-runtime` or TensorFlow, whichever is installed: `pip install ai-edge-litert`); the card has a *...* button to choose the file. The region is cut into `cells` equal dials,
each is resized to the model's input and classified, and the positions are combined with the carries of the wheels (as in `rolling_counter`: `4.7 | 9.7` is 49.7); the value is all
decimals (`[1.234, 2.34, 3.4, 4.0]` on four dials is 0.1234). The same `model` setting of `neural_digits` takes a digit model file. `model_type` says what a model returns, `auto`
takes it from the number of values:

| `model_type` | values per picture | meaning | AI-on-the-edge-device name |
|---|---|---|---|
| `class11` | 11 | the digits 0-9 and N (not a number: the reading is invalid and says which cell) | `dig-class11` |
| `class100` | 100 | the position 0.0-9.9 on the wheel or dial | `dig-class100`, `ana-class100` |
| `digit_cont` | 10 | the digits 0-9; a position between two digits is the weighted mean of the two neighbouring neurons | `dig-cont` |
| `analog_cont` | 2 | sine and cosine of the pointer's angle (0 is straight up, clockwise) | `ana-cont` |

`min_confidence` is how sure the model must be of every cell (a reading that is not says which cell is unclear). The advanced settings `color_order` (`rgb` / `bgr`), `input_range`
(`raw` 0..255, `unit` 0..1, `signed` -1..1) and `swap_sincos` must match how a model file was trained. `ampersift.vision.model_info(path)` shows what a model file asks for and gives
(`"builtin"` is the built-in digit model), and which kinds of model file can be run on this computer.

*Using the models of AI-on-the-edge-device.* [AI-on-the-edge-device](https://github.com/jomjol/AI-on-the-edge-device) reads utility meters with such networks and is under its own
"Dual Use License" (its `Licence.md`; as it read when this was written: commercial use needs a separate licence from its author, and safety-relevant use is excluded - read the
current text). LuxProbe contains none of its code or models and only follows the input and output shapes its documentation describes, so whether you may use its models in a product
is for you to settle with its author. The input scaling of its models (0..255), the colour order (RGB), which output of `ana-cont` is the sine, and the reading of `dig-cont` are
assumptions that were not checked against a real model: set `input_range`, `color_order` and `swap_sincos` if a model reads wrongly.

## How a picture becomes a value

For every region and every analysed picture (`luxprobe.Pipeline`):

1. **Warp** - only the region's rectangle is sampled from the camera picture through the homography of the plane (bilinear), so the cost follows the
   regions, not the picture.
2. **Polarity** - lit segments (`bright`) or dark ink (`dark`): `auto` finds out from which minority of pixels stands out, and keeps the decision.
3. **Accumulation** - a multiplexed display shows only some digits in any one camera picture; holding the **brightest** (lit displays) or **darkest** pixels
   of the last `window_s` seconds puts the whole display back. In `auto` the window stretches over one whole beat of a flickering display (found from
   the brightness history), moving things (needles, hands, wheels, lamps, LCD text) are not accumulated, and a region gives no reading until its window has
   filled. Settable per region: `none`, `max`, `min`, `mean`, `decay`.
4. **Lighting and thresholding** - `auto` takes the lighting away with a morphological opening / closing (a glare, a vignette, any smooth gradient;
   strokes thinner than 40 % of the region survive), then splits foreground from background with Otsu's method; `plane` fits a plane instead, `sauvola`
   is a local threshold, `otsu` global, `fixed` a grey `level`. A **contrast gate** (`min_contrast`, 16 grey levels) comes first: a blank display or noise
   alone has no foreground. On a dark-ink display a saturated reflection is filled in with the background and lowers the confidence.
5. **Decode** - the region's decoder reads the prepared patch and returns the values, a confidence and, when it cannot, the reason.
6. **Smoothing** - a median of the last `smooth_n` numbers, a majority vote for texts and states, or `hysteresis` (change only when a new value repeats);
   readings that are not valid are not fed in, the last good value stays and is marked not valid.

## Device properties

* A region's primary output is the property `<region>`; the other outputs are `<region>.<output>` (`fault_led.color`). A property has a value, text,
  unit, type (`number`, `text`, `bool`, `enum`), confidence 0..1, `valid` (the newest picture gave a usable reading), the time of the last good reading
  (`age`) and a `message` saying why it is not valid.
* **Numeric properties are channels** of the device (a number, a bool as 0 / 1, an enumeration as its index - a lamp's `off` / `on` / `blink` are 0 / 1 / 2;
  NaN while a region cannot be read): `ampersift.channels()`, every widget card, the Instrument Chart, recordings, `ampersift.export.csv`, sweeps,
  Prometheus and MQTT see them like an instrument's readings. Text properties (`display.text`, `lcd.text`, `power_led.color`, the clock's `HH:MM:SS`) are in
  `device.properties()`, the sidebar card's tooltip and the Run table.
* Changing the set of regions renames the channels, or starts a new series when their number changes.
* A region with `on_change` adds an event ("fault_led: BLINK") to the timeline whenever its reading changes.
* The sidebar card says where the pictures come from and how many regions it reads; the readings are in its tooltip.
* The control API ([CONTROL_API.md](CONTROL_API.md)) serves `luxprobe(...)` handles and `vision.*`; a read-only connection may look
  (`properties`, `regions`, `profile`, `value`, `wait_for`, `frame`, `status`).

## Cameras

| Source (`backend`) | Needs | Notes |
|---|---|---|
| `qt` - Camera (Qt) | PyQt6 (Qt Multimedia; no extra package) | the camera list is read from Qt without opening any camera; the camera runs in the application's GUI thread |
| `opencv` - Camera (OpenCV) | `pip install opencv-python-headless` | a device index, a stream address (`rtsp://…`), or a video file; also makes the warp and blur faster (`luxprobe.imageops.use_opencv()`) |
| `file` - Picture or video file | Qt (pictures), OpenCV (video) | a photograph, a folder of pictures shown in turn, a video; define a profile without the hardware |
| `synthetic` - Simulated panel | nothing | the virtual panel; chosen by *Simulated LuxProbe* |

The portable `Ampersift.exe` includes Qt Multimedia (`tools/build_exe.py` no longer leaves it out), so the Qt camera is there too - the exe was not rebuilt and tried with a camera.
A camera is opened only when the probe is connected. `lock_exposure` / `exposure` ask the camera to fix exposure (and, with Qt, white balance): a display
that scans, or a lamp, looks different every time the camera adjusts. The camera's own driver decides how much of this it honours.

## Scripting

```python
import ampersift as ap

lp = ap.add_device("luxprobe", simulated=True, connect=True)            # or ap.luxprobe("My probe")
lp.add_region("current", [0.05, 0.1, 0.3, 0.2], "seven_segment", {"digits": 4, "decimals": 3}, unit="A")
print(lp.wait_for("power_led", "on")["text"], lp.value("display"), lp.properties()["fault_led.color"]["text"])
lp.teach("power_led", state="on", color="green")
lp.snapshot("panel.png", overlay=True)

result = ap.vision.analyse(picture_array_or_path, lp.profile())          # a picture without any device
info = ap.vision.model_info("digits.tflite")                            # what a neural model file asks for and gives ("builtin": the digit network; no argument: which model files can be run here)
```

The reference is in [SCRIPTING.md](SCRIPTING.md) (`LuxProbe`, `ap.vision`).

## Writing a decoder

A decoder is a subclass of `luxprobe.Decoder` with a registry key, a schema of settings, the values it publishes and `decode()`:

```python
from app.luxprobe import Decoder, Output, Param, Reading, register_decoder

@register_decoder
class Brightness(Decoder):
    kind = "brightness"
    label = "Mean brightness"
    params = (Param("gain", "float", 1.0, "Gain", min=0, max=100),)
    outputs = (Output("", "number", "lux"),)

    def decode(self, patch):                                              # patch.gray, .signal, .active, .rgb, .mean_rgb, .history ... of one region
        return Reading(values={"": float(patch.gray.mean()) * self.params["gain"]}, confidence=1.0, valid=True)
```

Save it as `~/.ampersift/luxprobe/brightness.py` (loaded when the application starts, before the saved sources are read - `AMPERSIFT_LUXPROBE_PLUGINS=0` skips it - and by `ap.vision.plugins()`) or ship it in a package that declares the entry point
group `ampersift.luxprobe.decoders`. The panel builds its form from `params` and the scripts check against it, so there is no interface code. Optional:
`teach()` (learn from the picture and return parameter updates) with `teach_actions` (the buttons of the card), `debug_shapes()` (points and lines DEFINE
mode draws), `polarity_hint`, `default_accumulate`, `needs_history`. A frame source is the same idea (`luxprobe.FrameSource`, `@register_source`).

## Limits and what is not verified

* **Real cameras and real displays are untested.** Everything was exercised on synthetic scenes (a virtual panel through a tilted, noisy, lit-unevenly
  camera, with a reflection and a scanned display) and fake camera back ends. The Qt camera path is tested up to the picture conversion, the OpenCV path
  against a stand-in module, Tesseract and ONNX only for their absence and the CTC decoding. `tools/hw_luxprobe.py` is the read-only check to run with
  your own camera.
* The decoders find what is drawn like their descriptions; real displays vary (segment geometry, fonts, glass, colour casts). Draw the region tight, use
  the preview and the sample dots, and teach what can be taught. A strong reflection that looks like a lit segment cannot be told from one.
* A camera never knows the proportions of a tilted panel: the plane size is part of the profile.
* **The built-in digit network has never seen a real display or photograph** (it was trained on drawn digits; the tests are drawn displays and the virtual panel), and model files
  of other networks are untested: the tests use tiny hand-made template-matching `.onnx` and `.tflite` files with the input and output shapes of the AI-on-the-edge-device
  models, which prove the loading, the preparation of the pictures, the reading of the scores and the combination of the wheels - not the accuracy of a trained network. Its own consistency checks (the previous value, the maximum rate, no negative values) are not reproduced: use the region's smoothing and the properties' validity.
* The video is not recorded, only the values.
* Analysis speed: about 40 ms for seven regions on a 640 x 400 picture (numpy only); `process_hz` limits the rate.

## Files

| | |
|---|---|
| `app/luxprobe/` | the headless core, numpy only, never imports Qt: `config`, `geometry`, `imageops`, `accumulate`, `smoothing`, `pipeline`, `sources`, `synthetic`, `neural` (the model loader and the built-in digit network), `models/digits11.npz` (its weights, made by `tools/train_digit_model.py`), `decoders/` |
| `app/devices/luxprobe.py`, `luxprobe_sources.py` | the device (driver, worker, series) and the Qt / OpenCV / file camera sources |
| `app/ui/panels/luxprobe*.py`, `app/ui/luxprobe_overlay.py` | the card, its canvas and forms, the overlay painting |
| `app/scripting/devices.py` (`LuxProbe`), `app/scripting/vision.py` | scripting |
| `tools/hw_luxprobe.py` | a read-only check with a real camera |
| `tests/test_luxprobe_*.py` | core, decoders, pipeline, device, scripting, interface |
