"""A test report as one self-contained HTML page: the verdict, the steps with their limits, mask and statistics, and the waveform of each step as an inline
SVG with its mask band. Built from the plain dict ``scopetest.sequence`` returns - no files besides the page, no scripts, nothing to install on the reader's
computer; every text that came from a user is escaped. Pure: no Qt, no NumPy needed beyond what the dict holds."""
from __future__ import annotations

import html
import math
import time
from typing import Any, Dict, List, Optional, Sequence

OK_COLOUR, BAD_COLOUR, DIM = "#1e8e3e", "#d93025", "#6b7280"
STYLE = """
body{font-family:Segoe UI,Arial,sans-serif;margin:24px auto;max-width:960px;color:#1f2937;padding:0 16px}
h1{margin:0 0 4px 0;font-size:26px} h2{font-size:18px;margin:28px 0 6px 0;border-bottom:1px solid #d1d5db;padding-bottom:4px}
.badge{display:inline-block;padding:2px 14px;border-radius:6px;color:#fff;font-weight:700;font-size:20px;vertical-align:middle;margin-left:12px}
.pass{background:#1e8e3e}.fail{background:#d93025}.none{background:#6b7280}
table{border-collapse:collapse;width:100%;margin:8px 0;font-size:13px}
th,td{border:1px solid #d1d5db;padding:4px 8px;text-align:left}th{background:#f3f4f6}td.n{text-align:right;font-variant-numeric:tabular-nums}
td.pass{color:#1e8e3e;font-weight:700;background:none}td.fail{color:#d93025;font-weight:700;background:none}
.meta{color:#6b7280;font-size:13px}.err{color:#d93025;white-space:pre-wrap}.note{background:#f9fafb;border-left:3px solid #d1d5db;padding:6px 10px;margin:8px 0}
svg{background:#fff;border:1px solid #d1d5db;width:100%;height:auto;margin:6px 0}
footer{margin-top:32px;color:#9ca3af;font-size:12px}
"""


def _e(x: Any) -> str:
    return html.escape("" if x is None else str(x))


def eng(value: Optional[float], unit: str = "") -> str:
    """``eng(0.00123, "s")`` -> ``"1.23 ms"``: four significant digits and an SI prefix; ``"-"`` for no value."""
    if value is None or not isinstance(value, (int, float)) or not math.isfinite(value):
        return "-"
    if value == 0:
        return f"0 {unit}".strip()
    for scale, prefix in ((1e9, "G"), (1e6, "M"), (1e3, "k"), (1.0, ""), (1e-3, "m"), (1e-6, "µ"), (1e-9, "n")):
        if abs(value) >= scale * 0.99995:
            return f"{value / scale:.4g} {prefix}{unit}".strip()
    return f"{value / 1e-12:.4g} p{unit}".strip()


def _badge(passed: Optional[bool]) -> str:
    return f'<span class="badge {"pass" if passed else "fail" if passed is False else "none"}">{"PASS" if passed else "FAIL" if passed is False else "-"}</span>'


def _cell(passed: Optional[bool]) -> str:
    return '<td class="pass">PASS</td>' if passed else '<td class="fail">FAIL</td>' if passed is False else "<td>-</td>"


def svg_plot(points: Sequence[Sequence[float]], band: Optional[Dict[str, Any]] = None, width: int = 760, height: int = 200, unit: str = "V") -> str:
    """The waveform ``points`` ``[(t, volts), ...]`` as an SVG polyline with the mask band (``{"t": [...], "upper": [...], "lower": [...]}``, None: no limit) drawn behind
    it. ``""`` without points."""
    pts = [(float(t), float(v)) for t, v in points if math.isfinite(t) and math.isfinite(v)]
    if len(pts) < 2:
        return ""
    ts, vs = [p[0] for p in pts], [p[1] for p in pts]
    lows, highs = list(vs), list(vs)
    if band and band.get("t"):
        lows += [x for x in band["lower"] if x is not None and math.isfinite(x)]
        highs += [x for x in band["upper"] if x is not None and math.isfinite(x)]
    t0, t1, v0, v1 = min(ts), max(ts), min(lows), max(highs)
    span_v = (v1 - v0) or 1.0
    v0, v1 = v0 - 0.05 * span_v, v1 + 0.05 * span_v
    left, bottom, top, right = 58, 24, 8, 8
    w, h = width - left - right, height - top - bottom

    def x(t: float) -> float:
        return left + (t - t0) / ((t1 - t0) or 1.0) * w

    def y(v: float) -> float:
        return top + (v1 - v) / ((v1 - v0) or 1.0) * h
    out = [f'<svg viewBox="0 0 {width} {height}" xmlns="http://www.w3.org/2000/svg" role="img">']
    if band and band.get("t"):
        up = [(x(t), y(u)) for t, u in zip(band["t"], band["upper"]) if u is not None and math.isfinite(u)]
        lo = [(x(t), y(l)) for t, l in zip(band["t"], band["lower"]) if l is not None and math.isfinite(l)]
        if up and lo and len(up) == len(lo):
            poly = up + lo[::-1]
            out.append(f'<polygon points="{" ".join(f"{a:.1f},{b:.1f}" for a, b in poly)}" fill="#fde68a" fill-opacity="0.55" stroke="#d97706" stroke-width="1"/>')
        else:
            for line in (up, lo):
                if len(line) >= 2:
                    out.append(f'<polyline points="{" ".join(f"{a:.1f},{b:.1f}" for a, b in line)}" fill="none" stroke="#d97706" stroke-width="1.5"/>')
    for frac in (0.0, 0.5, 1.0):
        v = v0 + frac * (v1 - v0)
        out.append(f'<line x1="{left}" y1="{y(v):.1f}" x2="{left + w}" y2="{y(v):.1f}" stroke="#e5e7eb"/>')
        out.append(f'<text x="{left - 4}" y="{y(v) + 4:.1f}" font-size="10" text-anchor="end" fill="#6b7280">{_e(eng(v, unit))}</text>')
    for frac in (0.0, 0.5, 1.0):
        t = t0 + frac * (t1 - t0)
        out.append(f'<text x="{x(t):.1f}" y="{height - 6}" font-size="10" text-anchor="{"start" if frac == 0 else "end" if frac == 1 else "middle"}" fill="#6b7280">{_e(eng(t, "s"))}</text>')
    out.append(f'<polyline points="{" ".join(f"{x(t):.1f},{y(v):.1f}" for t, v in pts)}" fill="none" stroke="#2563eb" stroke-width="1.4"/>')
    out.append("</svg>")
    return "".join(out)


def _limits_table(check: Dict[str, Any]) -> str:
    rows = []
    for r in check.get("results", []):
        bounds = " .. ".join(eng(b, r.get("unit", "")) for b in (r.get("low"), r.get("high")) if b is not None) if r.get("low") is not None and r.get("high") is not None \
            else (f">= {eng(r['low'], r.get('unit', ''))}" if r.get("low") is not None else f"<= {eng(r.get('high'), r.get('unit', ''))}")
        rows.append(f'<tr><td>{_e(r["label"])}</td><td>{_e(bounds)}</td><td class="n">{_e(eng(r.get("value"), r.get("unit", "")))}</td>'
                    f'<td class="n">{_e(eng(r.get("min"), r.get("unit", "")))} .. {_e(eng(r.get("max"), r.get("unit", "")))}</td><td class="n">{_e(eng(r.get("margin"), r.get("unit", "")))}</td>'
                    f'<td class="n">{r.get("fails", 0)}</td>{_cell(r.get("passed"))}</tr>' + (f'<tr><td colspan="7" class="err">{_e(r["reason"])}</td></tr>' if r.get("reason") else ""))
    return ('<table><tr><th>Measurement</th><th>Limits</th><th>Mean</th><th>Min .. max</th><th>Margin</th><th>Frames out</th><th>Result</th></tr>' + "".join(rows) + "</table>") if rows else ""


def _stats_table(stats: Dict[str, Dict[str, Any]]) -> str:
    rows = "".join(f'<tr><td>{_e(k)}</td><td class="n">{s["n"]}</td><td class="n">{_e(eng(s.get("mean"), s.get("unit", "")))}</td><td class="n">{_e(eng(s.get("std"), s.get("unit", "")))}</td>'
                   f'<td class="n">{_e(eng(s.get("min"), s.get("unit", "")))}</td><td class="n">{_e(eng(s.get("max"), s.get("unit", "")))}</td></tr>' for k, s in stats.items())
    return f'<table><tr><th>Measurement</th><th>Frames</th><th>Mean</th><th>Std</th><th>Min</th><th>Max</th></tr>{rows}</table>' if rows else ""


def render(result: Dict[str, Any]) -> str:
    """The page for a ``scopetest.sequence`` result."""
    steps: List[Dict[str, Any]] = result.get("steps", [])
    started = result.get("started")
    when = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(started)) if isinstance(started, (int, float)) else ""
    head = [f"<!doctype html><html lang=\"en\"><head><meta charset=\"utf-8\"><title>{_e(result.get('title', 'Test report'))}</title><style>{STYLE}</style></head><body>",
            f"<h1>{_e(result.get('title', 'Test report'))}{_badge(result.get('passed'))}</h1>",
            f'<div class="meta">{_e(when)} &middot; {_e(eng(result.get("duration"), "s"))} &middot; {_e(result.get("scope", ""))}'
            + (f' &middot; operator {_e(result["operator"])}' if result.get("operator") else "") + "</div>"]
    if result.get("notes"):
        head.append(f'<div class="note">{_e(result["notes"])}</div>')
    n_pass = sum(1 for s in steps if s.get("passed"))
    head.append(f'<p>{len(steps)} step{"s" if len(steps) != 1 else ""}: {n_pass} passed, {sum(1 for s in steps if s.get("passed") is False)} failed'
                + (f', {sum(1 for s in steps if s.get("skipped"))} not run' if any(s.get("skipped") for s in steps) else "") + ".</p>")
    rows = []
    for i, s in enumerate(steps, 1):
        what = "; ".join(s.get("failed", [])) or (s.get("error") or "")
        rows.append(f'<tr><td class="n">{i}</td><td><a href="#step{i}">{_e(s.get("name", ""))}</a></td>{_cell(s.get("passed"))}<td>{_e(what)}</td><td class="n">{_e(eng(s.get("duration"), "s"))}</td></tr>')
    head.append('<table><tr><th>#</th><th>Step</th><th>Result</th><th>What failed</th><th>Time</th></tr>' + "".join(rows) + "</table>")
    body = []
    for i, s in enumerate(steps, 1):
        body.append(f'<h2 id="step{i}">{i}. {_e(s.get("name", ""))}{_badge(s.get("passed"))}</h2>')
        if s.get("skipped"):
            body.append(f'<div class="meta">not run: {_e(s["skipped"])}</div>')
            continue
        applied = s.get("settings") or {}
        if applied:
            body.append('<div class="meta">settings: ' + _e(", ".join(f"{k} = {v}" for k, v in applied.items())) + "</div>")
        if s.get("error"):
            body.append(f'<div class="err">{_e(s["error"])}</div>')
        if s.get("check"):
            body.append(_limits_table(s["check"]))
        m = s.get("mask")
        if m:
            body.append(f'<table><tr><th>Waveform mask</th><th>Frames out</th><th>Samples outside</th><th>Worst excess</th><th>Nearest approach</th><th>Result</th></tr>'
                        f'<tr><td>{_e(m.get("name", "mask"))}</td><td class="n">{m.get("failed", 0)} of {m.get("frames", 0)}</td><td class="n">{m.get("violations", 0)}</td>'
                        f'<td class="n">{_e(eng(m.get("worst_excess"), "V"))}</td><td class="n">{_e(eng(m.get("min_margin"), "V"))}</td>{_cell(m.get("passed"))}</tr></table>')
        if s.get("stats"):
            body.append(_stats_table(s["stats"]))
        if s.get("plot"):
            body.append(svg_plot(s["plot"], s.get("band")))
    foot = f'<footer>Generated by Ampersift {_e(result.get("version", ""))} &middot; {_e(when)}</footer></body></html>'
    return "".join(head + body) + foot
