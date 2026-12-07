"""Text on LCD / OLED screens: the characters are cut out, then read by an engine.

Engines: ``template`` (built in: characters taught from the display itself - fixed fonts, dot matrix, character LCDs; no extra package),
``tesseract`` (the Tesseract program through ``pytesseract``, for fonts that are not taught) and ``onnx`` (a text recogniser model
you provide, run with ``onnxruntime``: a CTC model that takes a grey image of fixed height and returns scores per step and character).
The two optional engines are only used when their packages are installed; a region that asks for one that is missing is invalid and
says so.
"""
from __future__ import annotations

import importlib.util
import re
import shutil
from typing import Any, Dict, List, Optional, Sequence, Tuple

import numpy as np

from .. import imageops
from .base import NUMBER, TEXT, Decoder, Output, Param, Patch, Reading, Shape, TeachError, register_decoder
from .glyphs import GLYPH_H, GLYPH_W, TemplateSet, equal_cells, glyph_canvas, line_rows, split_columns

NUMBER_RE = re.compile(r"[-+]?\d+(?:\.\d+)?|[-+]?\.\d+")


def parse_number(text: str) -> Optional[float]:
    """The first number in a text (``"12.5 V"`` -> 12.5), None when there is none."""
    m = NUMBER_RE.search(text.replace(" ", "") if re.fullmatch(r"[\d\s.+-]+", text) else text)
    return float(m.group(0)) if m else None


def ctc_greedy(scores: np.ndarray, charset: str, blank: str = "first") -> Tuple[str, float]:
    """Greedy CTC decoding of ``(steps, classes)`` scores: ``(text, mean confidence of the kept steps)``. With ``blank`` "first" class 0 is
    the blank and class ``i`` is ``charset[i - 1]``; with "last" the blank is the last class and class ``i`` is ``charset[i]``."""
    s = np.asarray(scores, dtype=np.float64)
    if s.ndim == 3:
        s = s[0]
    e = np.exp(s - s.max(axis=1, keepdims=True))
    probs = e / e.sum(axis=1, keepdims=True)
    idx = probs.argmax(axis=1)
    blank_idx = 0 if blank == "first" else s.shape[1] - 1
    out: List[str] = []
    confs: List[float] = []
    prev = -1
    for t, k in enumerate(idx):
        if k != prev and k != blank_idx:
            pos = k - 1 if blank == "first" else k
            if 0 <= pos < len(charset):
                out.append(charset[pos])
                confs.append(float(probs[t, k]))
        prev = k
    return "".join(out), float(np.mean(confs)) if confs else 0.0


def engines_available() -> Dict[str, Tuple[bool, str]]:
    """``{engine: (usable, why not)}``."""
    res: Dict[str, Tuple[bool, str]] = {"template": (True, "")}
    if importlib.util.find_spec("pytesseract") is None or importlib.util.find_spec("PIL") is None:
        res["tesseract"] = (False, "install pytesseract (and Pillow) and the Tesseract program")
    elif shutil.which("tesseract") is None:
        res["tesseract"] = (False, "the tesseract program is not installed (or not on PATH)")
    else:
        res["tesseract"] = (True, "")
    res["onnx"] = (True, "") if importlib.util.find_spec("onnxruntime") is not None else (False, "install onnxruntime")
    return res


@register_decoder
class LcdText(Decoder):
    kind = "lcd_text"
    label = "LCD / OLED text"
    description = ("Text on a character LCD, a graphic LCD or an OLED. The built-in engine learns the characters from the display itself "
                   "(Teach with the text it shows); Tesseract or an ONNX text model can be used instead when installed.")
    params = (
        Param("engine", "choice", "template", "Engine", "template: learns the display's own characters (Teach). tesseract / onnx: need the package.",
              choices=("template", "tesseract", "onnx")),
        Param("chars", "int", 0, "Characters", "How many characters are in the region at equal spacing (fixed-pitch displays); 0 cuts them out where the "
                                               "picture has gaps.", min=0, max=64),
        Param("gap", "float", 0.12, "Gap", "Without a fixed count: the empty width, as a share of the line's height, that separates two characters. "
                                          "Dot matrix fonts need a wider gap than the dots.", min=0.0, max=1.0, advanced=True),
        Param("accept", "float", 0.12, "Accept below", "A taught character is recognised when the picture differs from it by less than this (0..1).",
              min=0.02, max=0.5, advanced=True),
        Param("whitelist", "text", "", "Allowed characters", "Only these characters are returned (Tesseract / template); empty allows all."),
        Param("model", "text", "", "ONNX model", "Path of the text recogniser (.onnx) for the onnx engine."),
        Param("model_charset", "text", "", "ONNX characters", "The characters of the model's output classes, in order.", advanced=True),
        Param("model_blank", "choice", "first", "ONNX blank class", "Which class is the CTC blank.", choices=("first", "last"), advanced=True),
        Param("model_height", "int", 32, "ONNX input height", "Height in pixels the model's input is resized to.", min=8, max=256, advanced=True),
        Param("templates", "json", {}, "Taught characters", "The characters taught with Teach (packed images).", advanced=True),
    )
    outputs = (Output("", NUMBER), Output("text", TEXT, label="Text"))
    teaches = True
    teach_actions = ({"label": "Teach the text shown", "hint": {}, "inputs": (Param("text", "text", "", "Text on the display now", "Every character of it is learnt (spaces for blanks)."),)},)
    default_accumulate = "none"

    def __init__(self, **params) -> None:
        super().__init__(**params)
        self._ts = TemplateSet(self.params["templates"], (GLYPH_H, GLYPH_W))

    # ---- cutting
    def _cells(self, patch: Patch) -> List[Tuple[int, int]]:
        p = self.params
        if p["chars"] > 0:
            return equal_cells(patch.shape[1], p["chars"])
        y0, y1 = line_rows(patch.active)
        return split_columns(patch.active, max(1, int(round(p["gap"] * (y1 - y0 + 1)))))

    def _glyphs(self, patch: Patch) -> List[np.ndarray]:
        y0, y1 = line_rows(patch.active)
        return [glyph_canvas(patch.active, x0, x1, y0, y1) for x0, x1 in self._cells(patch)]

    # ---- engines
    def _read_template(self, patch: Patch) -> Tuple[str, float, str]:
        p = self.params
        ts = self._ts
        if not len(ts):
            return "", 0.0, "no characters taught yet: show the display and use Teach with the text it shows"
        allowed = list(p["whitelist"]) + [" "] if p["whitelist"] else None
        out: List[str] = []
        confs: List[float] = []
        for img in self._glyphs(patch):
            if not img.any():
                out.append(" ")
                continue
            ch, d1, d2 = ts.classify(img, allowed)
            if d1 > p["accept"]:
                out.append("?")
                confs.append(0.0)
            else:
                out.append(ch)
                confs.append(float(np.clip(1.0 - d1 / p["accept"], 0.0, 1.0)) * float(np.clip((d2 - d1) / max(d1, 0.02) / 2.0, 0.3, 1.0)))
        return "".join(out), (float(np.mean(confs)) if confs else 0.0), ""

    def _line_image(self, patch: Patch) -> np.ndarray:
        """The line of text as dark characters on a light ground, 0..1 (what recognisers expect)."""
        y0, y1 = line_rows(patch.active)
        g = patch.gray[y0:y1 + 1].astype(np.float32)
        lo, hi = float(g.min()), float(g.max())
        n = (g - lo) / max(hi - lo, 1.0)
        return 1.0 - n if patch.polarity == "bright" else n

    def _read_tesseract(self, patch: Patch) -> Tuple[str, float, str]:
        ok, why = engines_available()["tesseract"]
        if not ok:
            return "", 0.0, f"the tesseract engine is not available: {why}"
        import pytesseract                                                   # type: ignore[import-not-found]
        from PIL import Image                                                # type: ignore[import-not-found]
        img = (np.clip(self._line_image(patch), 0, 1) * 255).astype(np.uint8)
        img = np.pad(img, 8, constant_values=255)
        wl = self.params["whitelist"]
        cfg = "--psm 7" + (f" -c tessedit_char_whitelist={wl}" if wl else "")
        data = pytesseract.image_to_data(Image.fromarray(img), config=cfg, output_type=pytesseract.Output.DICT)
        words = [(t, float(c)) for t, c in zip(data["text"], data["conf"]) if str(t).strip() and float(c) >= 0]
        return " ".join(t for t, _c in words), (float(np.mean([c for _t, c in words])) / 100.0 if words else 0.0), ""

    def _read_onnx(self, patch: Patch) -> Tuple[str, float, str]:
        p = self.params
        ok, why = engines_available()["onnx"]
        if not ok:
            return "", 0.0, f"the onnx engine is not available: {why}"
        if not p["model"] or not p["model_charset"]:
            return "", 0.0, "the onnx engine needs the model path and its characters"
        sess = getattr(self, "_session", None)
        if sess is None or getattr(self, "_session_path", "") != p["model"]:
            import onnxruntime as ort                                        # type: ignore[import-not-found]
            try:
                sess = ort.InferenceSession(p["model"], providers=["CPUExecutionProvider"])
            except Exception as exc:                                         # (a bad path or file: the region says so)
                return "", 0.0, f"cannot open the model: {exc}"
            self._session, self._session_path = sess, p["model"]
        line = self._line_image(patch)
        h = p["model_height"]
        w = max(8, int(round(line.shape[1] * h / max(line.shape[0], 1))))
        x = (imageops.resize(line, h, w) - 0.5) / 0.5
        out = sess.run(None, {sess.get_inputs()[0].name: x[None, None].astype(np.float32)})[0]
        text, conf = ctc_greedy(out, p["model_charset"], p["model_blank"])
        return text, conf, ""

    def decode(self, patch: Patch) -> Reading:
        p = self.params
        if not patch.active.any():
            return Reading(values={"": None, "text": ""}, text="", confidence=0.0, valid=False, message="the display is blank")
        text, conf, why = {"template": self._read_template, "tesseract": self._read_tesseract, "onnx": self._read_onnx}[p["engine"]](patch)
        if why:
            return Reading.invalid(why)
        text = text.strip()
        number = parse_number(text)
        ok = bool(text) and "?" not in text and conf >= 0.3
        return Reading(values={"": number, "text": text}, text=text, confidence=conf, valid=ok,
                       message="" if ok else ("a character was not recognised" if "?" in text else f"the text is unclear (confidence {conf:.2f})"))

    def teach(self, patches: Sequence[Patch], **hint: Any) -> Dict[str, Any]:
        """``teach(patches, text="12.34")``: learn every character of the text the display shows now. With a fixed character count the text has
        that many characters (spaces for blanks); otherwise its non-blank characters are matched to the pieces found, left to right."""
        text = str(hint.get("text", ""))
        if not text.strip():
            raise TeachError("say what the display shows: teach(patches, text='12.34')")
        if not patches:
            raise TeachError("no picture to learn from")
        p = self.params
        ts = TemplateSet(p["templates"], (GLYPH_H, GLYPH_W))
        for patch in patches:
            glyphs = self._glyphs(patch)
            if p["chars"] > 0:
                if len(text) != p["chars"]:
                    raise TeachError(f"the region has {p['chars']} characters; the text {text!r} has {len(text)} (use spaces for blanks)")
                pairs = [(c, g) for c, g in zip(text, glyphs) if c != " "]
            else:
                want = text.replace(" ", "")
                if len(glyphs) != len(want):
                    raise TeachError(f"found {len(glyphs)} character(s) in the picture but the text {want!r} has {len(want)}: "
                                     "adjust the region, the threshold or the gap")
                pairs = list(zip(want, glyphs))
            for c, g in pairs:
                ts.add(c, g)
        return {"templates": ts.to_dict()}

    def debug_shapes(self, patch: Patch, reading: Optional[Reading] = None) -> List[Shape]:
        y0, y1 = line_rows(patch.active)
        return [Shape("rect", (float(x0), float(y0), float(x1 - x0 + 1), float(y1 - y0 + 1)), "#35d07f") for x0, x1 in self._cells(patch)]
