"""Reading a battery datasheet PDF: text with positions, and the *vector* graphs.

Datasheets draw their discharge curves as vector paths, so the curves can be measured exactly instead of being guessed from a
picture: this module walks the page's drawing commands (``pypdf`` is the only dependency, imported on use), finds the plot
frames, the grid lines and the coloured series inside them, and converts a series to data values once someone - the user or an
LLM looking at the rendered chart - has said which grid line carries which value.

Nothing here decides what a curve *means*; that is the interpretation step (``ai_import``). What this module guarantees is
that the numbers come from the PDF's own coordinates (accurate to the line width), and where they came from (page, chart,
series colour), so a model can cite its sources.

Raster-only datasheets (a scanned PDF) have no vector paths: ``load_pdf`` reports the pages without any, and the import falls
back to the LLM reading the page images (and to manual entry).
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Sequence, Tuple

Pt = Tuple[float, float]


class PdfSupportMissing(RuntimeError):
    """``pypdf`` is not installed."""


@dataclass
class Stroke:
    pts: List[Pt]
    color: Tuple[int, int, int]
    width: float


@dataclass
class TextItem:
    x: float
    y: float
    text: str


@dataclass
class PageData:
    number: int                                  # 1-based
    width: float
    height: float
    strokes: List[Stroke]
    texts: List[TextItem]
    plain_text: str
    has_images: bool = False


@dataclass
class SeriesCandidate:
    color: str                                   # "#rrggbb"
    points: List[Pt]                             # PDF points, ascending x
    n_strokes: int

    @property
    def start(self) -> Pt:
        return self.points[0]

    @property
    def end(self) -> Pt:
        return self.points[-1]

    def bbox(self) -> Tuple[float, float, float, float]:
        xs, ys = [p[0] for p in self.points], [p[1] for p in self.points]
        return min(xs), min(ys), max(xs), max(ys)


@dataclass
class ChartCandidate:
    id: str                                      # "p2c1": page 2, chart 1 (top to bottom, then left to right)
    page: int
    frame: Tuple[float, float, float, float]     # x0, y0, x1, y1 in PDF points (y up)
    xlines: List[float]                          # x positions of the frame's left edge and vertical grid lines, ascending
    ylines: List[float]                          # y positions of the frame's bottom edge and horizontal grid lines, ascending
    series: List[SeriesCandidate] = field(default_factory=list)
    labels: List[TextItem] = field(default_factory=list)     # text in and around the frame

    def describe(self) -> dict:
        """What an LLM needs to interpret the chart (no bulky point lists)."""
        x0, y0, x1, y1 = self.frame
        return {"chart": self.id, "page": self.page, "frame": [round(v, 1) for v in self.frame],
                "x_lines": {f"x{i}": round(v, 1) for i, v in enumerate(self.xlines)},
                "y_lines": {f"y{i}": round(v, 1) for i, v in enumerate(self.ylines)},
                "series": [{"color": s.color, "n_points": len(s.points),
                            "start": [round(s.start[0], 1), round(s.start[1], 1)],
                            "end": [round(s.end[0], 1), round(s.end[1], 1)]} for s in self.series],
                "text_near_chart": [{"text": t.text, "x": round(t.x, 1), "y": round(t.y, 1)} for t in self.labels]}


# ------------------------------------------------------------------------------------------------ reading
def _pypdf():
    try:
        import pypdf
    except ImportError as exc:                                   # pragma: no cover - depends on the environment
        raise PdfSupportMissing("Reading datasheets needs the 'pypdf' package (pip install pypdf).") from exc
    return pypdf


def _mul(a: Sequence[float], b: Sequence[float]):
    return (a[0] * b[0] + a[1] * b[2], a[0] * b[1] + a[1] * b[3], a[2] * b[0] + a[3] * b[2], a[2] * b[1] + a[3] * b[3],
            a[4] * b[0] + a[5] * b[2] + b[4], a[4] * b[1] + a[5] * b[3] + b[5])


def _cmyk(c: float, m: float, y: float, k: float) -> Tuple[int, int, int]:
    return tuple(int(round(255 * (1 - min(1.0, v + k)))) for v in (c, m, y))                 # type: ignore[return-value]


def _floats(ops) -> List[float]:
    try:
        return [float(x) for x in ops]
    except (TypeError, ValueError):
        return []


def _page_strokes(reader, page) -> List[Stroke]:
    from pypdf.generic import ContentStream
    contents = page.get_contents()
    if contents is None:
        return []
    cs = ContentStream(contents, reader)
    ctm = (1.0, 0.0, 0.0, 1.0, 0.0, 0.0)
    stack: list = []
    color: Tuple[int, int, int] = (0, 0, 0)
    lw = 1.0
    sub: List[List[Pt]] = []
    strokes: List[Stroke] = []

    def tx(x: float, y: float) -> Pt:
        return (ctm[0] * x + ctm[2] * y + ctm[4], ctm[1] * x + ctm[3] * y + ctm[5])

    for ops, op in cs.operations:
        o = op.decode() if isinstance(op, bytes) else str(op)
        if o == "q":
            stack.append((ctm, color, lw))
        elif o == "Q":
            if stack:
                ctm, color, lw = stack.pop()
        elif o == "cm":
            f = _floats(ops)
            if len(f) == 6:
                ctm = _mul(f, ctm)
        elif o == "w":
            f = _floats(ops)
            lw = f[0] if f else lw
        elif o == "K":
            f = _floats(ops)
            if len(f) == 4:
                color = _cmyk(*f)
        elif o == "RG":
            f = _floats(ops)
            if len(f) == 3:
                color = tuple(int(round(255 * v)) for v in f)             # type: ignore[assignment]
        elif o == "G":
            f = _floats(ops)
            if f:
                g = int(round(255 * f[0]))
                color = (g, g, g)
        elif o == "m":
            f = _floats(ops)
            if len(f) == 2:
                sub.append([tx(*f)])
        elif o == "l":
            f = _floats(ops)
            if len(f) == 2 and sub:
                sub[-1].append(tx(*f))
        elif o in ("c", "v", "y"):
            f = _floats(ops)
            if not sub or not sub[-1]:
                continue
            p0 = sub[-1][-1]
            if o == "c" and len(f) == 6:
                p1, p2, p3 = tx(f[0], f[1]), tx(f[2], f[3]), tx(f[4], f[5])
            elif o == "v" and len(f) == 4:
                p1, p2, p3 = p0, tx(f[0], f[1]), tx(f[2], f[3])
            elif o == "y" and len(f) == 4:
                p1, p2, p3 = tx(f[0], f[1]), tx(f[2], f[3]), tx(f[2], f[3])
            else:
                continue
            for i in range(1, 9):
                t = i / 8.0
                u = 1 - t
                sub[-1].append((u ** 3 * p0[0] + 3 * u * u * t * p1[0] + 3 * u * t * t * p2[0] + t ** 3 * p3[0],
                                u ** 3 * p0[1] + 3 * u * u * t * p1[1] + 3 * u * t * t * p2[1] + t ** 3 * p3[1]))
        elif o == "re":
            f = _floats(ops)
            if len(f) == 4:
                x, y, w, h = f
                sub.append([tx(x, y), tx(x + w, y), tx(x + w, y + h), tx(x, y + h), tx(x, y)])
        elif o == "h":
            if sub and len(sub[-1]) > 1:
                sub[-1].append(sub[-1][0])
        elif o in ("S", "s", "B", "B*", "b", "b*"):
            if o in ("s", "b", "b*") and sub and len(sub[-1]) > 1:
                sub[-1].append(sub[-1][0])
            scale = math.sqrt(abs(ctm[0] * ctm[3] - ctm[1] * ctm[2])) or 1.0
            for s in sub:
                if len(s) > 1:
                    strokes.append(Stroke(s, color, lw * scale))
            sub = []
        elif o in ("f", "F", "f*", "n"):
            sub = []
    return strokes


def _page_texts(page) -> List[TextItem]:
    items: List[TextItem] = []

    def visitor(text, cm, tm, _font, _size):
        t = (text or "").strip()
        if not t:
            return
        e, f = tm[4], tm[5]
        x = e * cm[0] + f * cm[2] + cm[4]
        y = e * cm[1] + f * cm[3] + cm[5]
        items.append(TextItem(round(x, 2), round(y, 2), t))

    try:
        page.extract_text(visitor_text=visitor)
    except Exception:                                            # a font the extractor cannot decode: positions are optional
        pass
    return items


def load_pdf(path: str) -> List[PageData]:
    """Every page of the PDF with its text, positioned text and vector strokes."""
    pypdf = _pypdf()
    reader = pypdf.PdfReader(path)
    pages: List[PageData] = []
    for i, page in enumerate(reader.pages):
        box = page.mediabox
        try:
            text = page.extract_text() or ""
        except Exception:
            text = ""
        try:
            has_img = bool(len(page.images))
        except Exception:
            has_img = False
        pages.append(PageData(i + 1, float(box.width), float(box.height), _page_strokes(reader, page), _page_texts(page), text, has_img))
    return pages


# ------------------------------------------------------------------------------------------------ chart detection
def _is_gray(c: Tuple[int, int, int]) -> bool:
    return max(c) - min(c) < 30


def _hex(c: Tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % tuple(c)


def _long_lines(strokes: List[Stroke], min_len: float) -> Tuple[List[Tuple[float, float, float]], List[Tuple[float, float, float]]]:
    """Merged straight horizontal ``(y, x_lo, x_hi)`` and vertical ``(x, y_lo, y_hi)`` lines of at least ``min_len``.

    A plot frame is often drawn as several joined pieces (with the axis ticks), so collinear pieces are merged first."""
    hs: Dict[float, List[Tuple[float, float]]] = {}
    vs: Dict[float, List[Tuple[float, float]]] = {}
    for s in strokes:
        for a, b in zip(s.pts, s.pts[1:]):
            if abs(a[1] - b[1]) < 0.3 and abs(a[0] - b[0]) > 0.3:
                hs.setdefault(round(a[1] * 1.4) / 1.4, []).append((min(a[0], b[0]), max(a[0], b[0])))
            elif abs(a[0] - b[0]) < 0.3 and abs(a[1] - b[1]) > 0.3:
                vs.setdefault(round(a[0] * 1.4) / 1.4, []).append((min(a[1], b[1]), max(a[1], b[1])))

    def merge(d: Dict[float, List[Tuple[float, float]]]) -> List[Tuple[float, float, float]]:
        out = []
        for k, ivs in d.items():
            ivs.sort()
            cur = list(ivs[0])
            for lo, hi in ivs[1:]:
                if lo <= cur[1] + 1.0:
                    cur[1] = max(cur[1], hi)
                else:
                    if cur[1] - cur[0] >= min_len:
                        out.append((k, cur[0], cur[1]))
                    cur = [lo, hi]
            if cur[1] - cur[0] >= min_len:
                out.append((k, cur[0], cur[1]))
        return out

    return merge(hs), merge(vs)


def _frames(strokes: List[Stroke], min_w: float = 80.0, min_h: float = 60.0) -> List[Tuple[float, float, float, float]]:
    """Plot frames: two long horizontal and two long vertical lines forming a rectangle (closed or drawn in pieces)."""
    hl, vl = _long_lines(strokes, min(min_w, min_h))
    out: List[Tuple[float, float, float, float]] = []
    tol = 1.5
    for i, (ya, xa0, xa1) in enumerate(hl):
        for yb, xb0, xb1 in hl[i + 1:]:
            lo, hi = (ya, yb) if ya < yb else (yb, ya)
            if hi - lo < min_h or abs(xa0 - xb0) > tol or abs(xa1 - xb1) > tol or xa1 - xa0 < min_w:
                continue
            xl, xr = xa0, xa1
            left = any(abs(x - xl) <= tol and abs(y0 - lo) <= tol and abs(y1 - hi) <= tol for x, y0, y1 in vl)
            right = any(abs(x - xr) <= tol and abs(y0 - lo) <= tol and abs(y1 - hi) <= tol for x, y0, y1 in vl)
            if left and right:
                f = (xl, lo, xr, hi)
                if not any(all(abs(p - q) < 1.0 for p, q in zip(f, u)) for u in out):
                    out.append(f)
    return out


def _is_closed(pts: List[Pt]) -> bool:
    return abs(pts[0][0] - pts[-1][0]) < 0.6 and abs(pts[0][1] - pts[-1][1]) < 0.6


def _axis_frames(strokes: List[Stroke], min_w: float = 80.0, min_h: float = 60.0) -> List[Tuple[float, float, float, float]]:
    """Plots drawn without a box: a long horizontal and a long vertical axis line that meet at a corner."""
    hl, vl = _long_lines(strokes, min(min_w, min_h))
    out: List[Tuple[float, float, float, float]] = []
    for hy, hx0, hx1 in hl:
        for vx, vy0, vy1 in vl:
            if hx1 - hx0 >= min_w and vy1 - vy0 >= min_h and abs(vx - hx0) < 1.5 and abs(vy0 - hy) < 1.5:
                f = (hx0, hy, hx1, vy1)
                if not any(all(abs(p - q) < 1.0 for p, q in zip(f, u)) for u in out):
                    out.append(f)
    return out


def _segments(strokes: List[Stroke], frame: Tuple[float, float, float, float]):
    x0, y0, x1, y1 = frame
    for s in strokes:
        for a, b in zip(s.pts, s.pts[1:]):
            if min(a[0], b[0]) >= x0 - 0.6 and max(a[0], b[0]) <= x1 + 0.6 and min(a[1], b[1]) >= y0 - 0.6 and max(a[1], b[1]) <= y1 + 0.6:
                yield a, b, s


def _cluster(values_lengths: List[Tuple[float, float]], tol: float = 0.7) -> List[Tuple[float, float]]:
    """(position, summed length) clusters of nearby positions."""
    out: List[List[float]] = []
    for v, ln in sorted(values_lengths):
        if out and v - out[-1][2] <= tol:
            c = out[-1]
            c[1] += ln
            c[0] += v * ln
            c[3] += ln
            c[2] = v
        else:
            out.append([v * ln, ln, v, ln])
    return [(c[0] / c[3], c[1]) for c in out if c[3] > 0]


def _dot_lines(dots: List[Pt], axis: int, _extent: float, tol: float = 0.7) -> List[Tuple[float, float, int]]:
    """Clusters of dots sharing a coordinate: ``axis`` 0 groups by x (vertical lines), 1 by y. -> (position, spread, count)."""
    other = 1 - axis
    out: List[List[float]] = []
    for d in sorted(dots, key=lambda p: p[axis]):
        if out and d[axis] - out[-1][1] <= tol:
            c = out[-1]
            c[1] = d[axis]
            c[0] += d[axis]
            c[2] = min(c[2], d[other])
            c[3] = max(c[3], d[other])
            c[4] += 1
        else:
            out.append([d[axis], d[axis], d[other], d[other], 1])
    res = []
    for c in out:
        n = int(c[4])
        res.append((c[0] / n, c[3] - c[2], n))
    return res


def _merge_close(vals: List[float], tol: float = 1.0) -> List[float]:
    out: List[float] = []
    for v in sorted(vals):
        if out and v - out[-1] <= tol:
            continue
        out.append(round(v, 1))
    return out


def _major_ticks(strokes: List[Stroke], frame: Tuple[float, float, float, float]) -> Tuple[List[float], List[float]]:
    """Positions of the longest tick marks on the bottom (x) and left (y) edge of the frame: the labelled ones."""
    x0, y0, x1, y1 = frame
    xt: List[Tuple[float, float]] = []
    yt: List[Tuple[float, float]] = []
    for a, b, _s in _segments(strokes, frame):
        ln = math.hypot(a[0] - b[0], a[1] - b[1])
        if not 1.0 <= ln <= 15.0:
            continue
        if abs(a[0] - b[0]) < 0.3 and (abs(a[1] - y0) < 0.6 or abs(b[1] - y0) < 0.6):
            xt.append((a[0], ln))
        elif abs(a[1] - b[1]) < 0.3 and (abs(a[0] - x0) < 0.6 or abs(b[0] - x0) < 0.6):
            yt.append((a[1], ln))

    def major(ticks: List[Tuple[float, float]]) -> List[float]:
        if len(ticks) < 3:
            return []
        top = max(l for _p, l in ticks)
        sel = [p for p, l in ticks if l >= 0.9 * top]
        return sel if 3 <= len(sel) < len(ticks) else []          # all ticks equally long: they say nothing about which are labelled

    return major(xt), major(yt)


def detect_charts(page: PageData) -> List[ChartCandidate]:
    frames = _frames(page.strokes) or _axis_frames(page.strokes)
    frames.sort(key=lambda f: (-round(f[3] / 20.0), f[0]))               # top to bottom, then left to right
    charts: List[ChartCandidate] = []
    for fr in frames:
        x0, y0, x1, y1 = fr
        hz: List[Tuple[float, float]] = []
        vt: List[Tuple[float, float]] = []
        dots: List[Pt] = []                                           # dotted grid lines are rows of zero-length dashes
        for a, b, s in _segments(page.strokes, fr):
            horizontal, vertical = abs(a[1] - b[1]) < 0.3, abs(a[0] - b[0]) < 0.3
            if (horizontal or vertical) and math.hypot(a[0] - b[0], a[1] - b[1]) < 3.5:
                dots.append(((a[0] + b[0]) / 2, (a[1] + b[1]) / 2))
            elif horizontal:
                hz.append((a[1], abs(b[0] - a[0])))
            elif vertical:
                vt.append((a[0], abs(b[1] - a[1])))
        ylines = [y for y, ln in _cluster(hz) if ln >= 0.5 * (x1 - x0)]
        xlines = [x for x, ln in _cluster(vt) if ln >= 0.5 * (y1 - y0)]
        for coord, spread, n in _dot_lines(dots, 0, (y1 - y0)):
            if n >= max(20, 0.12 * (y1 - y0)) and spread >= 0.5 * (y1 - y0):
                xlines.append(coord)
        for coord, spread, n in _dot_lines(dots, 1, (x1 - x0)):
            if n >= max(20, 0.12 * (x1 - x0)) and spread >= 0.5 * (x1 - x0):
                ylines.append(coord)
        mx, my = _major_ticks(page.strokes, fr)
        xlines = _merge_close(xlines + mx)
        ylines = _merge_close(ylines + my)
        # the frame's own edges come first / last; interior grid lines in between
        xl = [x0] + [x for x in xlines if x0 + 1.5 < x < x1 - 1.5] + [x1]
        yl = [y0] + [y for y in ylines if y0 + 1.5 < y < y1 - 1.5] + [y1]
        series = _series_in(page.strokes, fr)
        pad = 45.0
        labels = [t for t in page.texts if x0 - pad <= t.x <= x1 + pad and y0 - pad <= t.y <= y1 + pad]
        if series:                                                   # a frame without a curve is a table or a drawing
            charts.append(ChartCandidate(f"p{page.number}c{len(charts) + 1}", page.number, fr, xl, yl, series, labels))
    return charts


def _series_in(strokes: List[Stroke], frame: Tuple[float, float, float, float]) -> List[SeriesCandidate]:
    x0, y0, x1, y1 = frame
    groups: Dict[str, List[Stroke]] = {}
    for s in strokes:
        if _is_gray(s.color) and (s.color[0] > 235 or s.color[0] < 90):
            continue                                                    # white / black: frame, grid, ticks, text decoration
        xs, ys = [p[0] for p in s.pts], [p[1] for p in s.pts]
        if min(xs) < x0 - 0.6 or max(xs) > x1 + 0.6 or min(ys) < y0 - 0.6 or max(ys) > y1 + 0.6:
            continue
        key = "#%02x%02x%02x" % tuple((v // 16) * 16 + 8 for v in s.color)
        groups.setdefault(key, []).append(s)
    out: List[SeriesCandidate] = []
    for key, ss in groups.items():
        pts: List[Pt] = []
        for s in ss:
            pts.extend(s.pts)
        pts = sorted(set((round(x, 2), round(y, 2)) for x, y in pts))
        if len(pts) < 2:
            continue
        w, h = pts[-1][0] - pts[0][0], max(p[1] for p in pts) - min(p[1] for p in pts)
        if math.hypot(w, h) < 6.0:
            continue                                                    # a tick or a marker, not a curve
        # the real colour of the group (the first stroke's), not the quantised key
        out.append(SeriesCandidate(_hex(ss[0].color), pts, len(ss)))
    out.sort(key=lambda s: (-s.points[0][1], s.color))
    return out


def find_charts(pages: Sequence[PageData]) -> List[ChartCandidate]:
    return [c for p in pages for c in detect_charts(p)]


# ------------------------------------------------------------------------------------------------ calibration / digitising
class CalibrationError(ValueError):
    pass


def fit_axis(positions: Sequence[float], values: Sequence[Optional[float]], tol_frac: float = 0.01) -> Tuple[float, float]:
    """Linear map ``value = a * position + b`` through the (position, value) pairs whose value is known.

    Needs at least two; the largest residual must stay below ``tol_frac`` of the value span, otherwise the labelling does not
    match the geometry of the lines (a wrong tick assignment) and the chart is rejected rather than digitised wrongly."""
    pairs = [(float(p), float(v)) for p, v in zip(positions, values) if v is not None]
    if len(pairs) < 2:
        raise CalibrationError("an axis needs at least two labelled lines")
    n = len(pairs)
    mp = sum(p for p, _ in pairs) / n
    mv = sum(v for _, v in pairs) / n
    den = sum((p - mp) ** 2 for p, _ in pairs)
    if den == 0:
        raise CalibrationError("the labelled lines are at the same position")
    a = sum((p - mp) * (v - mv) for p, v in pairs) / den
    b = mv - a * mp
    span = max(v for _, v in pairs) - min(v for _, v in pairs)
    worst = max(abs(a * p + b - v) for p, v in pairs)
    if span == 0 or worst > tol_frac * span:
        raise CalibrationError(f"the labelled lines are not evenly spaced for their values (error {worst:g} on a span of {span:g})")
    return a, b


def digitize(chart: ChartCandidate, series_color: str, x_values: Dict[str, float], y_values: Dict[str, float],
             max_points: int = 80) -> List[Pt]:
    return digitize_with_calibration(chart, series_color, x_values, y_values, max_points)[0]


def digitize_with_calibration(chart: ChartCandidate, series_color: str, x_values: Dict[str, float], y_values: Dict[str, float],
                              max_points: int = 80) -> Tuple[List[Pt], Tuple[float, float, float, float]]:
    """The series of ``chart`` with colour ``series_color`` in data units.

    ``x_values`` / ``y_values`` map line names (``x0`` ...; ``y0`` ...; see ``ChartCandidate.describe``) to the value written
    at that line."""
    series = next((s for s in chart.series if s.color.lower() == series_color.lower()), None)
    if series is None:
        raise CalibrationError(f"chart {chart.id} has no series of colour {series_color}")
    ax, bx = fit_axis(chart.xlines, [x_values.get(f"x{i}") for i in range(len(chart.xlines))])
    ay, by = fit_axis(chart.ylines, [y_values.get(f"y{i}") for i in range(len(chart.ylines))])
    pts = [(ax * x + bx, ay * y + by) for x, y in series.points]
    return reduce_points(pts, max_points), (ax, bx, ay, by)       # value = a * position + b, per axis


def reduce_points(pts: List[Pt], max_points: int) -> List[Pt]:
    """At most ``max_points`` points that keep the shape: uniform in path length, with the end points kept."""
    if len(pts) <= max_points:
        return pts
    cum = [0.0]
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    sx = (max(xs) - min(xs)) or 1.0
    sy = (max(ys) - min(ys)) or 1.0
    for a, b in zip(pts, pts[1:]):
        cum.append(cum[-1] + math.hypot((b[0] - a[0]) / sx, (b[1] - a[1]) / sy))
    total = cum[-1] or 1.0
    out: List[Pt] = []
    j = 0
    for k in range(max_points):
        target = total * k / (max_points - 1)
        while j < len(cum) - 2 and cum[j + 1] < target:
            j += 1
        seg = cum[j + 1] - cum[j]
        f = 0.0 if seg == 0 else (target - cum[j]) / seg
        out.append((pts[j][0] + (pts[j + 1][0] - pts[j][0]) * f, pts[j][1] + (pts[j + 1][1] - pts[j][1]) * f))
    return out


# ------------------------------------------------------------------------------------------------ rendering (for a human or an LLM)
def render_png(page: PageData, region: Optional[Tuple[float, float, float, float]] = None, scale: float = 3.0,
               chart: Optional[ChartCandidate] = None, tag_lines: bool = True) -> bytes:
    """A PNG of the page (or of ``region`` in PDF points) drawn from the vector paths and the positioned text.

    With ``chart``, its grid lines are tagged ``x0``, ``x1`` ... / ``y0`` ... so a reader can say which line carries which value.
    Needs Qt (the application's own toolkit; no extra dependency)."""
    from PyQt6 import QtCore, QtGui
    if QtGui.QGuiApplication.instance() is None:             # fonts need an application object; without one Qt aborts the process
        raise RuntimeError("rendering needs a running Qt application")
    x0, y0, x1, y1 = region if region else (0.0, 0.0, page.width, page.height)
    w, h = max(1, int((x1 - x0) * scale)), max(1, int((y1 - y0) * scale))
    img = QtGui.QImage(w, h, QtGui.QImage.Format.Format_RGB32)
    img.fill(QtGui.QColor("white"))
    p = QtGui.QPainter(img)
    p.setRenderHint(QtGui.QPainter.RenderHint.Antialiasing, True)

    def px(pt: Pt) -> QtCore.QPointF:
        return QtCore.QPointF((pt[0] - x0) * scale, (y1 - pt[1]) * scale)

    for s in page.strokes:
        if _is_gray(s.color) and s.color[0] > 235:
            continue
        pen = QtGui.QPen(QtGui.QColor(*s.color))
        pen.setWidthF(max(1.0, s.width * scale * 0.9))
        p.setPen(pen)
        pts = [q for q in s.pts if x0 - 5 <= q[0] <= x1 + 5 and y0 - 5 <= q[1] <= y1 + 5]
        if len(pts) > 1:
            p.drawPolyline(QtGui.QPolygonF([px(q) for q in pts]))
    font = QtGui.QFont("Arial")
    font.setPixelSize(max(8, int(7.0 * scale)))
    p.setFont(font)
    p.setPen(QtGui.QColor("#111111"))
    for t in page.texts:
        if x0 - 2 <= t.x <= x1 and y0 - 2 <= t.y <= y1:
            p.drawText(px((t.x, t.y)), t.text)
    if chart is not None and tag_lines:
        font.setBold(True)
        p.setFont(font)
        p.setPen(QtGui.QColor("#d000d0"))
        fx0, fy0, fx1, fy1 = chart.frame
        for i, x in enumerate(chart.xlines):
            p.drawText(px((x - 4, fy0 - 11)), f"x{i}")
        for i, y in enumerate(chart.ylines):
            p.drawText(px((fx0 - 22, y - 3)), f"y{i}")
    p.end()
    buf = QtCore.QBuffer()
    buf.open(QtCore.QIODevice.OpenModeFlag.WriteOnly)
    img.save(buf, "PNG")
    return bytes(buf.data())


def chart_region(chart: ChartCandidate, pad: float = 40.0) -> Tuple[float, float, float, float]:
    x0, y0, x1, y1 = chart.frame
    return (x0 - pad, y0 - pad, x1 + pad * 0.6, y1 + pad * 0.6)


def file_label(path: str) -> str:
    return os.path.basename(path)
