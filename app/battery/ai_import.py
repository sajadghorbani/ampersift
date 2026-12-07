"""Datasheet import: an LLM *interprets*, deterministic code *measures and checks*.

The split is deliberate. A language model is good at reading a datasheet - which sentence is the nominal capacity, which colour
is the 300 mA curve, which grid line carries which tick label - and bad at reading a number off a curve to three digits. So:

1. ``build_context`` reads the PDF (text with positions, vector graphs; see ``pdf_extract``).
2. ``make_prompt`` gives the model the page text, the detected charts (grid lines named ``x0``, ``x1`` ...; series by colour)
   and rendered images of them, and asks for a JSON *interpretation*: parameters with a verbatim quote, and for each chart
   what it shows, the value at each labelled grid line and what each coloured series is.
3. ``apply_interpretation`` turns that into a ``BatteryModel``: parameter values keep the quote they came from, curve points are
   digitised from the PDF's own coordinates, and every claim is checked (the quote must occur in the datasheet text and contain
   the value; the grid labelling must fit the geometry). Anything that fails is reported as an ``Issue`` for the review step
   instead of being accepted silently.

The same interpretation JSON can come from the built-in Anthropic client, from any other LLM the user pastes into (``make_prompt``
text + ``parse_response``), or be written by hand - the review step does not care where it came from.
"""
from __future__ import annotations

import base64
import json
import os
import re
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

from . import pdf_extract as pe
from .model import KIND_DATASHEET, KIND_ESTIMATED, KIND_GRAPH, PARAM_BY_KEY, PARAM_SPECS, BatteryModel, CapacityPoint, DischargeCurve, TempCurve, Value, make_id, now_stamp, sha256_of

API_URL = "https://api.anthropic.com/v1/messages"
API_VERSION = "2023-06-01"
DEFAULT_LLM_MODEL = "claude-sonnet-5-5"
MAX_PROMPT_TEXT = 24000

CHART_USES = ("discharge_vs_capacity", "voltage_vs_temperature", "capacity_vs_temperature", "ignore")
X_QUANTITIES = ("capacity_mah", "time_h", "time_min", "time_s", "percent_of_rated")


class AiError(RuntimeError):
    """The LLM call failed (no key, no network, an error answer)."""


@dataclass
class Issue:
    level: str                    # "error" (the item was dropped) | "warning" (kept, needs a look) | "info"
    where: str
    text: str


@dataclass
class ImportContext:
    path: str
    sha256: str
    pages: List[pe.PageData]
    charts: List[pe.ChartCandidate]
    traces: Dict[str, dict] = field(default_factory=dict)     # curve source text -> {chart, color, calibration}: lets a review draw the result back

    def page(self, n: int) -> Optional[pe.PageData]:
        return next((p for p in self.pages if p.number == n), None)

    def chart(self, cid: str) -> Optional[pe.ChartCandidate]:
        return next((c for c in self.charts if c.id == cid), None)

    def text(self) -> str:
        return "\n\n".join(f"=== PAGE {p.number} ===\n{p.plain_text.strip()}" for p in self.pages)

    @property
    def vector_charts(self) -> int:
        return len(self.charts)

    @property
    def scanned(self) -> bool:
        """No text and no vector graphs: the PDF is a picture; only a vision model (or manual entry) can use it."""
        return not any(p.plain_text.strip() for p in self.pages) and not self.charts


def build_context(path: str) -> ImportContext:
    pages = pe.load_pdf(path)
    return ImportContext(path, sha256_of(path), pages, pe.find_charts(pages))


# ------------------------------------------------------------------------------------------------ the prompt
SYSTEM_PROMPT = (
    "You read battery datasheets for a battery simulator. You do not invent data: you only report what the datasheet text "
    "states, and you identify what its graphs show. A separate program measures the curves from the PDF's drawing commands, so "
    "you never estimate curve values yourself - you say which grid line carries which tick label and what each series is. "
    "Answer with one JSON object and nothing else."
)

SCHEMA_TEXT = """\
Return exactly this JSON structure (omit anything the datasheet does not give; never guess a value):
{
  "battery": {"name": str, "manufacturer": str, "part_number": str, "chemistry": str, "rechargeable": bool},
  "parameters": [
    {"key": <key>, "value": number, "unit": str, "page": int, "quote": "<text copied verbatim from the datasheet that contains the value>"}
  ],
  "charts": [
    {"chart": "<chart id from the list>",
     "use": "discharge_vs_capacity" | "voltage_vs_temperature" | "capacity_vs_temperature" | "ignore",
     "x_quantity": "capacity_mah" | "time_h" | "time_min" | "time_s" | "percent_of_rated",   (for the x axis of discharge_vs_capacity)
     "x_values": {"x0": number-or-null, "x1": ...},    (the number printed at each x grid line; null where nothing is printed)
     "y_values": {"y0": number-or-null, "y1": ...},    (same for the y grid lines; volts for the voltage charts)
     "series": [{"color": "#rrggbb as listed", "label": str, "current_ma": number, "temp_c": number}],
     "note": str}
  ],
  "notes": [str]
}
Keys for "parameters": %s.
Rules:
- "use": discharge_vs_capacity = terminal voltage against delivered capacity (or time) at a constant current; every series needs
  current_ma and temp_c (the temperature the graph states; 23 or 25 if it says "room temperature"). voltage_vs_temperature = stable-phase
  voltage against temperature (x axis temperature in °C), one series per current (current_ma). capacity_vs_temperature = capacity
  against temperature, y in mAh or percent (say which in "unit" of the series). Anything else (storage, dimensions) = ignore.
- Grid line names (x0, x1, ... / y0, y1, ...) are given per chart with their positions; map each printed tick label to the line it sits
  on. Positions grow to the right for x and upwards for y (PDF points). Give at least two labelled lines per axis.
- A series colour must be one of the colours listed for the chart. Ignore tiny marker series.
- Series order is not the legend order: identify a series from the labels near its end (positions are given) and from physics (a higher
  current delivers less capacity and a lower voltage).
- "quote" must be copied exactly from the PAGE text so it can be found again. Currents in mA, capacities in mAh, voltages in V,
  temperatures in °C, times in s. If the datasheet gives Ah or A, convert and say so in the quote's context only through "unit".
""" % ", ".join(p.key for p in PARAM_SPECS)


def make_prompt(ctx: ImportContext, with_images: bool = True) -> Tuple[str, str, List[Tuple[str, bytes]]]:
    """(system, user text, images) for any LLM. ``images`` are (caption, PNG) of each detected chart with its grid lines tagged."""
    text = ctx.text()
    if len(text) > MAX_PROMPT_TEXT:
        text = text[:MAX_PROMPT_TEXT] + "\n[text cut]"
    parts = [SCHEMA_TEXT, "DATASHEET TEXT:\n" + text]
    if ctx.charts:
        parts.append("DETECTED CHARTS (positions in PDF points):\n" + json.dumps([c.describe() for c in ctx.charts], indent=1))
    else:
        parts.append("No vector charts were detected in this PDF. Report only the parameters.")
    images: List[Tuple[str, bytes]] = []
    if with_images:
        for c in ctx.charts:
            page = ctx.page(c.page)
            if page is None:
                continue
            try:
                images.append((f"chart {c.id}", pe.render_png(page, pe.chart_region(c), 3.0, chart=c)))
            except Exception:                                    # no Qt (headless tests): the numbers in the prompt still stand
                break
    return SYSTEM_PROMPT, "\n\n".join(parts), images


def parse_response(text: str) -> dict:
    """The JSON object in an LLM answer (it may come in a code fence or with a sentence around it)."""
    t = text.strip()
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", t, re.S)
    if m:
        t = m.group(1)
    else:
        a, b = t.find("{"), t.rfind("}")
        if a < 0 or b <= a:
            raise AiError("The answer contains no JSON object.")
        t = t[a:b + 1]
    try:
        data = json.loads(t)
    except json.JSONDecodeError as exc:
        raise AiError(f"The answer is not valid JSON ({exc}).") from exc
    if not isinstance(data, dict):
        raise AiError("The answer is not a JSON object.")
    return data


# ------------------------------------------------------------------------------------------------ the LLM call
def api_key_from_env() -> str:
    return os.environ.get("ANTHROPIC_API_KEY", "").strip()


def call_anthropic(api_key: str, system: str, user_text: str, images: Sequence[Tuple[str, bytes]] = (),
                   model: str = DEFAULT_LLM_MODEL, max_tokens: int = 8000, timeout: float = 180.0) -> str:
    """One Messages API call (standard library only). Raises ``AiError`` with a readable reason."""
    if not api_key:
        raise AiError("No API key: set ANTHROPIC_API_KEY or enter a key in the import dialog.")
    content: List[dict] = []
    for caption, png in images:
        content.append({"type": "text", "text": f"Image: {caption}"})
        content.append({"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": base64.b64encode(png).decode()}})
    content.append({"type": "text", "text": user_text})
    body = json.dumps({"model": model, "max_tokens": int(max_tokens), "system": system,
                       "messages": [{"role": "user", "content": content}]}).encode("utf-8")
    req = urllib.request.Request(API_URL, data=body, method="POST", headers={
        "content-type": "application/json", "x-api-key": api_key, "anthropic-version": API_VERSION})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", {}).get("message", "")
        except Exception:
            detail = ""
        raise AiError(f"The API answered {exc.code}: {detail or exc.reason}") from exc
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        raise AiError(f"Cannot reach the API: {exc}") from exc
    return "".join(b.get("text", "") for b in data.get("content", []) if b.get("type") == "text")


# ------------------------------------------------------------------------------------------------ interpretation -> model
def _compact(s: str) -> str:
    return re.sub(r"[^0-9a-z.%+\-]", "", s.lower().replace("℃", "c").replace("°", "").replace(",", "."))


_NUM = re.compile(r"[-+]?\d+(?:[.,]\d+)?")


def _numbers(s: str) -> List[float]:
    out = []
    for m in _NUM.finditer(s):
        try:
            out.append(float(m.group(0).replace(",", ".")))
        except ValueError:
            pass
    return out


def _quote_in_page(quote: str, page: Optional[pe.PageData], ctx: ImportContext) -> bool:
    q = _compact(quote)
    if not q:
        return False
    pages = [page] if page is not None else ctx.pages
    return any(q in _compact(p.plain_text) for p in pages) or any(q in _compact(" ".join(t.text for t in p.texts)) for p in pages)


def _value_in_quote(value: float, quote: str) -> bool:
    for n in _numbers(quote):
        for factor in (1.0, 1000.0, 0.001, 100.0, 0.01):       # Ah vs mAh, A vs mA, fraction vs percent
            if abs(n * factor - value) <= 1e-6 * max(1.0, abs(value)):
                return True
    return False


def apply_interpretation(ctx: ImportContext, interp: dict, existing_ids: Sequence[str] = (), source_name: str = "",
                         max_points: int = 80, ai_assisted: bool = True) -> Tuple[BatteryModel, List[Issue]]:
    """Build a model from an interpretation and check every claim in it; see the module docstring."""
    issues: List[Issue] = []
    b = interp.get("battery") or {}
    name = str(b.get("name") or b.get("part_number") or os.path.splitext(os.path.basename(ctx.path))[0])
    model = BatteryModel(id=make_id(name, existing_ids), name=name, manufacturer=str(b.get("manufacturer", "")),
                         part_number=str(b.get("part_number", "")), chemistry=str(b.get("chemistry", "")),
                         rechargeable=bool(b.get("rechargeable", False)), source_file=source_name or os.path.basename(ctx.path),
                         source_sha256=ctx.sha256, created=now_stamp(), ai_assisted=bool(ai_assisted), notes=[str(n) for n in interp.get("notes", [])])
    for p in interp.get("parameters", []):
        _apply_param(ctx, model, p, issues)
    for c in interp.get("charts", []):
        _apply_chart(ctx, model, c, issues, max_points)
    if "capacity_mah" not in model.params:
        issues.append(Issue("warning", "capacity", "No nominal capacity was found: enter it in the review step."))
    for msg in model.problems():
        issues.append(Issue("error", "model", msg))
    return model, issues


def _apply_param(ctx: ImportContext, model: BatteryModel, p: dict, issues: List[Issue]) -> None:
    key = str(p.get("key", ""))
    spec = PARAM_BY_KEY.get(key)
    if spec is None:
        issues.append(Issue("warning", key or "parameter", f"Unknown parameter key {key!r}: ignored."))
        return
    try:
        value = float(p["value"])
    except (KeyError, TypeError, ValueError):
        issues.append(Issue("error", spec.label, "The value is not a number: ignored."))
        return
    if not spec.lo <= value <= spec.hi:
        issues.append(Issue("error", spec.label, f"{value:g} is outside {spec.lo:g} to {spec.hi:g} {spec.unit}: ignored."))
        return
    page_no = int(p.get("page", 0) or 0)
    quote = str(p.get("quote", "")).strip()
    kind = KIND_DATASHEET
    src = f"page {page_no}: “{quote}”" if quote else f"page {page_no}"
    if not quote:
        kind = KIND_ESTIMATED
        issues.append(Issue("warning", spec.label, "No quote from the datasheet was given, so the value is treated as an estimate."))
    elif not _quote_in_page(quote, ctx.page(page_no), ctx):
        kind = KIND_ESTIMATED
        issues.append(Issue("warning", spec.label, f"The quote “{quote}” was not found in the datasheet text; the value is treated as an estimate."))
    elif not _value_in_quote(value, quote):
        issues.append(Issue("warning", spec.label, f"The value {value:g} does not appear in its quote “{quote}”; please check it."))
    model.params[key] = Value(value, spec.unit, kind, src, str(p.get("note", "")))


def _x_to_capacity(x: List[float], quantity: str, current_ma: float, nominal_mah: Optional[float], issues: List[Issue], where: str):
    if quantity == "capacity_mah":
        return x
    if quantity in ("time_h", "time_min", "time_s"):
        f = {"time_h": 1.0, "time_min": 1 / 60.0, "time_s": 1 / 3600.0}[quantity]
        return [v * f * current_ma for v in x]                    # mAh = mA x h
    if quantity == "percent_of_rated":
        if not nominal_mah:
            issues.append(Issue("error", where, "The x axis is a percentage of rated capacity but no nominal capacity is known."))
            return None
        return [v / 100.0 * nominal_mah for v in x]
    issues.append(Issue("error", where, f"Unknown x quantity {quantity!r}."))
    return None


def _apply_chart(ctx: ImportContext, model: BatteryModel, c: dict, issues: List[Issue], max_points: int) -> None:
    cid = str(c.get("chart", ""))
    use = str(c.get("use", "ignore"))
    chart = ctx.chart(cid)
    if use == "ignore":
        return
    if use not in CHART_USES:
        issues.append(Issue("warning", cid, f"Unknown chart use {use!r}: ignored."))
        return
    if chart is None:
        issues.append(Issue("error", cid or "chart", "The chart does not exist in this PDF: ignored."))
        return
    xv = {k: v for k, v in (c.get("x_values") or {}).items() if isinstance(v, (int, float))}
    yv = {k: v for k, v in (c.get("y_values") or {}).items() if isinstance(v, (int, float))}
    for s in c.get("series", []):
        label = str(s.get("label") or s.get("color"))
        where = f"{cid} {label}"
        try:
            pts, calib = pe.digitize_with_calibration(chart, str(s.get("color", "")), xv, yv, max_points)
        except pe.CalibrationError as exc:
            issues.append(Issue("error", where, f"Cannot digitise: {exc}"))
            continue
        src = f"page {chart.page}, chart {cid}, series {label} ({s.get('color')})"
        ctx.traces[src] = {"chart": cid, "color": str(s.get("color", "")), "calibration": calib, "use": use, "points": pts}
        try:
            current = float(s["current_ma"])
        except (KeyError, TypeError, ValueError):
            current = 0.0
        if use == "discharge_vs_capacity":
            if current <= 0:
                issues.append(Issue("error", where, "The series has no discharge current: ignored."))
                continue
            temp = float(s.get("temp_c", 23.0))
            cap = _x_to_capacity([p[0] for p in pts], str(c.get("x_quantity", "capacity_mah")), current, model.get("capacity_mah"), issues, where)
            if cap is None:
                continue
            pairs = sorted(zip(cap, [p[1] for p in pts]))
            pairs = _monotone_capacity(pairs)
            model.discharge_curves.append(DischargeCurve(current, temp, [p[0] for p in pairs], [p[1] for p in pairs], KIND_GRAPH, src))
        elif use == "voltage_vs_temperature":
            if current <= 0:
                issues.append(Issue("error", where, "The series has no discharge current: ignored."))
                continue
            pairs = sorted(pts)
            model.voltage_vs_temp.append(TempCurve(current, [p[0] for p in pairs], [p[1] for p in pairs], KIND_GRAPH, src))
        elif use == "capacity_vs_temperature":
            nominal = model.get("capacity_mah")
            unit = str(s.get("unit", "mAh")).lower()
            if unit.startswith("%") or unit.startswith("percent"):
                factors = [(p[0], p[1] / 100.0) for p in pts]
            elif nominal:
                factors = [(p[0], p[1] / nominal) for p in pts]
            else:
                issues.append(Issue("error", where, "Capacity against temperature needs the nominal capacity to turn mAh into a fraction."))
                continue
            model.capacity_vs_temp = [CapacityPoint(t, f, KIND_GRAPH, src) for t, f in sorted(factors)]
    if use == "discharge_vs_capacity":
        _check_curve_family(model, cid, issues)


def _monotone_capacity(pairs: List[Tuple[float, float]]) -> List[Tuple[float, float]]:
    out: List[Tuple[float, float]] = []
    for x, v in pairs:
        if out and x < out[-1][0]:
            x = out[-1][0]
        if out and x == out[-1][0] and abs(v - out[-1][1]) < 1e-9:
            continue
        out.append((max(0.0, x), v))
    return out


def _check_curve_family(model: BatteryModel, cid: str, issues: List[Issue]) -> None:
    """Sanity checks that a swapped series colour would break: more current must not give more capacity or a higher voltage."""
    by_t: Dict[float, List[DischargeCurve]] = {}
    for c in model.discharge_curves:
        by_t.setdefault(c.temp_c, []).append(c)
    for t, cs in by_t.items():
        cs.sort(key=lambda c: c.current_ma)
        for a, b in zip(cs, cs[1:]):
            if b.end_capacity() > a.end_capacity() * 1.02:
                issues.append(Issue("warning", cid, f"The {b.current_ma:g} mA curve delivers more capacity than the {a.current_ma:g} mA curve "
                                                     f"at {t:g} °C: the series may be assigned to the wrong current."))
            mid = lambda c: _voltage_at_fraction(c, 0.5)
            if mid(b) > mid(a) + 0.02:
                issues.append(Issue("warning", cid, f"The {b.current_ma:g} mA curve is above the {a.current_ma:g} mA curve at mid-discharge: "
                                                     "the series may be assigned to the wrong current."))


def _voltage_at_fraction(c: DischargeCurve, f: float) -> float:
    import numpy as np
    return float(np.interp(f * c.end_capacity(), c.capacity_mah, c.voltage_v))
