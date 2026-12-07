"""A second, independent reading of how Nordic's own Power Profiler app turns PPK2 bytes into current.

Written from the behaviour of ``src/device/serialDevice.ts`` and ``abstractDevice.ts`` in
https://github.com/NordicSemiconductor/pc-nrfconnect-ppk (read on 2026-10-14) - deliberately NOT a line-by-line copy of that
code (it carries Nordic's own licence); it re-implements the arithmetic and the metadata rules so the application's decoder
can be compared against them sample by sample. It exists only for the tests.

What it models (the parts that decide the *value* of a sample):

* frame: little-endian uint32; ADC bits 0-13 (times 4), range bits 14-16, counter bits 18-23, logic bits 24-31;
* calibration:  r = (adc - O) * (adcMult / R);   I = UG * (r * (GS * r + GI) + (S * Vdd/1000 + I));   value = I * 1e6 [uA];
* ``Math.min(range, modifiers.r.length)`` = 5, so a corrupt range field of 5..7 indexes a missing modifier -> NaN sample;
* range-switch spike filter: two exponential averages (alpha 0.18, and alpha5 0.06 for range 4), 3 samples after a switch,
  the "previous average during the first two samples of range 4" rule, reset when measuring starts;
* metadata text: lower-cased, ``-nan`` -> null, JSON object; every modifier is ``meta[key+index] || default`` (null, NaN and 0
  fall back to the default);
* ``currentVdd`` is the last voltage given to the regulator command.
"""
import json
import math

import numpy as np

DEFAULTS = {"r": [1031.64, 101.65, 10.15, 0.94, 0.043], "gs": [1] * 5, "gi": [1] * 5, "o": [0] * 5, "s": [0] * 5,
            "i": [0] * 5, "ug": [1] * 5}
ADC_MULT = 1.8 / 163840
ALPHA, ALPHA5, SAMPLES_AFTER = 0.18, 0.06, 3


class NordicReference:
    def __init__(self, metadata_text: str = "", vdd_mv: float = 3300.0) -> None:
        self.mod = {k: list(map(float, v)) for k, v in DEFAULTS.items()}
        if metadata_text:
            self.parse_meta(metadata_text)
        self.vdd = float(vdd_mv)
        self.avg = self.avg4 = self.prev_range = None
        self.after = 0
        self.consecutive = 0

    # ------------------------------------------------------------------ metadata
    def parse_meta(self, text: str) -> dict:
        body = text.replace("END", "").strip().lower().replace("-nan", "null").replace("\n", ',\n"').replace(": ", '": ')
        meta = json.loads('{"' + body + "}")
        for key, arr in self.mod.items():
            for i, default in enumerate(arr):
                arr[i] = meta.get(f"{key}{i}") or default                  # JavaScript `||`: null, NaN and 0 fall back
        return meta

    def start_measuring(self) -> None:
        self.avg = self.avg4 = self.prev_range = None
        self.after = self.consecutive = 0

    def set_vdd(self, mv: float) -> None:
        self.vdd = float(mv)

    # ------------------------------------------------------------------ one sample
    def _adc_result(self, rng: int, adc: float) -> float:
        m = self.mod
        if rng >= 5:                                                       # modifiers[5] is undefined in JavaScript
            return math.nan
        rwg = (adc - m["o"][rng]) * (ADC_MULT / m["r"][rng])
        value = m["ug"][rng] * (rwg * (m["gs"][rng] * rwg + m["gi"][rng]) + (m["s"][rng] * (self.vdd / 1000.0) + m["i"][rng]))
        prev, prev4 = self.avg, self.avg4
        self.avg = value if self.avg is None else ALPHA * value + (1 - ALPHA) * self.avg
        self.avg4 = value if self.avg4 is None else ALPHA5 * value + (1 - ALPHA5) * self.avg4
        if self.prev_range is None:
            self.prev_range = rng
        if self.prev_range != rng or self.after > 0:
            if self.prev_range != rng:
                self.consecutive = 0
                self.after = SAMPLES_AFTER
            else:
                self.consecutive += 1
            if rng == 4:
                if self.consecutive < 2:
                    self.avg4, self.avg = prev4, prev
                value = self.avg4
            else:
                value = self.avg
            self.after -= 1
        self.prev_range = rng
        return value

    def sample(self, word: int):
        """-> (value uA, logic byte, counter, range)"""
        rng = min((word >> 14) & 0x7, 5)
        adc = (word & 0x3FFF) * 4
        return self._adc_result(rng, adc) * 1e6, (word >> 24) & 0xFF, (word >> 18) & 0x3F, rng

    def decode(self, words: np.ndarray):
        vals = np.empty(len(words))
        for k, w in enumerate(words.tolist()):
            vals[k] = self.sample(int(w))[0]
        return vals
