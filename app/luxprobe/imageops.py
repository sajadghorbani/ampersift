"""Image operations of LuxProbe on numpy arrays.

Everything the vision pipeline needs is here, in plain numpy (the application declares no image library): grey / HSV conversion,
box blur and local statistics through cumulative sums, an exact area-average resize, Otsu / Sauvola thresholds, a robust background
plane fit that removes a glare gradient, a glare mask and a polarity-aware binarisation with a contrast gate (a blank display must not
read as "everything lit").

Images are ``uint8`` RGB ``(h, w, 3)`` or float32 grey ``(h, w)`` in 0..255. ``use_opencv()`` switches the two heavy operations (the
perspective warp in ``geometry`` and the box blur) to OpenCV when it is installed; the results are the same to within rounding.
"""
from __future__ import annotations

import functools
from typing import Dict, Optional, Tuple

import numpy as np

_cv2 = None                                       # the cv2 module while the OpenCV backend is in use


def use_opencv(enable: bool = True) -> bool:
    """Use OpenCV for the warp and the blur when it can be imported (``enable``) or numpy only (False). Returns whether OpenCV is in use."""
    global _cv2
    if not enable:
        _cv2 = None
        return False
    try:
        import cv2                                # type: ignore[import-not-found]
    except ImportError:
        _cv2 = None
        return False
    _cv2 = cv2
    return True


def backend() -> str:
    return "opencv" if _cv2 is not None else "numpy"


def opencv_module():
    """The cv2 module when the OpenCV backend is in use, else None (for the code that has an OpenCV fast path)."""
    return _cv2


# ----------------------------------------------------------------------------------------------------------------------- colour
def as_rgb(image: np.ndarray) -> np.ndarray:
    """``uint8`` RGB ``(h, w, 3)`` from grey ``(h, w)``, RGBA ``(h, w, 4)`` or float images (floats in 0..1 or 0..255)."""
    a = np.asarray(image)
    if a.ndim == 2:
        a = np.repeat(a[:, :, None], 3, axis=2)
    elif a.ndim == 3 and a.shape[2] == 1:
        a = np.repeat(a, 3, axis=2)
    elif a.ndim == 3 and a.shape[2] == 4:
        a = a[:, :, :3]
    elif a.ndim != 3 or a.shape[2] != 3:
        raise ValueError(f"an image is (h, w), (h, w, 3) or (h, w, 4); this one is {a.shape}")
    if a.dtype == np.uint8:
        return np.ascontiguousarray(a)
    if np.issubdtype(a.dtype, np.floating):
        scale = 255.0 if float(a.max(initial=0.0)) <= 1.0 else 1.0
        return np.clip(a * scale + 0.5, 0, 255).astype(np.uint8)
    return np.clip(a, 0, 255).astype(np.uint8)


def to_gray(rgb: np.ndarray) -> np.ndarray:
    """Luma of an RGB image as float32 in 0..255 (a grey image is returned as float32)."""
    a = np.asarray(rgb)
    if a.ndim == 2:
        return a.astype(np.float32)
    return (a[..., 0] * np.float32(0.299) + a[..., 1] * np.float32(0.587) + a[..., 2] * np.float32(0.114)).astype(np.float32)


def rgb_to_hsv(rgb: np.ndarray) -> Tuple[np.ndarray, np.ndarray, np.ndarray]:
    """``(hue in degrees 0..360, saturation 0..1, value 0..1)`` float32 arrays of an RGB image."""
    a = np.asarray(rgb, dtype=np.float32) / 255.0
    r, g, b = a[..., 0], a[..., 1], a[..., 2]
    mx, mn = a.max(axis=-1), a.min(axis=-1)
    d = mx - mn
    safe = np.where(d > 1e-6, d, 1.0)
    h = np.where(mx == r, ((g - b) / safe) % 6.0, np.where(mx == g, (b - r) / safe + 2.0, (r - g) / safe + 4.0)) * 60.0
    h = np.where(d > 1e-6, h, 0.0).astype(np.float32)
    s = np.where(mx > 1e-6, d / np.where(mx > 1e-6, mx, 1.0), 0.0).astype(np.float32)
    return h, s, mx.astype(np.float32)


# --------------------------------------------------------------------------------------------------------- local statistics
def _box1d(a: np.ndarray, r: int, axis: int) -> np.ndarray:
    """Mean over a window of ``2 r + 1`` along ``axis`` with the edge replicated."""
    k = 2 * r + 1
    pad = [(0, 0)] * a.ndim
    pad[axis] = (r, r)
    p = np.pad(a, pad, mode="edge")
    c = np.cumsum(p, axis=axis, dtype=np.float64)
    zero = np.zeros_like(np.take(c, [0], axis=axis))
    c = np.concatenate([zero, c], axis=axis)
    n = a.shape[axis]
    hi = np.take(c, np.arange(k, k + n), axis=axis)
    lo = np.take(c, np.arange(0, n), axis=axis)
    return (hi - lo) / k


def box_blur(img: np.ndarray, r: int) -> np.ndarray:
    """Mean over the ``(2 r + 1) x (2 r + 1)`` window around every pixel (edges replicated), float32; works for grey and colour."""
    a = np.asarray(img)
    if r <= 0:
        return a.astype(np.float32)
    if _cv2 is not None and a.ndim == 2:
        return _cv2.blur(a.astype(np.float32), (2 * r + 1, 2 * r + 1), borderType=_cv2.BORDER_REPLICATE)
    return _box1d(_box1d(a, r, 0), r, 1).astype(np.float32)


def local_mean_std(gray: np.ndarray, r: int) -> Tuple[np.ndarray, np.ndarray]:
    """Mean and standard deviation of the window of radius ``r`` around every pixel."""
    g = np.asarray(gray, dtype=np.float64)
    m = _box1d(_box1d(g, r, 0), r, 1)
    m2 = _box1d(_box1d(g * g, r, 0), r, 1)
    return m.astype(np.float32), np.sqrt(np.maximum(m2 - m * m, 0.0)).astype(np.float32)


def dilate(mask: np.ndarray, r: int) -> np.ndarray:
    """A boolean mask grown by ``r`` pixels (square element)."""
    if r <= 0:
        return mask.copy()
    return box_blur(mask.astype(np.float32), r) > 1e-4


def erode(mask: np.ndarray, r: int) -> np.ndarray:
    if r <= 0:
        return mask.copy()
    return box_blur(mask.astype(np.float32), r) > 1.0 - 1e-4


# ----------------------------------------------------------------------------------------------------------------- resizing
@functools.lru_cache(maxsize=256)
def _resample_matrix(n_in: int, n_out: int) -> np.ndarray:
    """``(n_out, n_in)`` weights: the exact area average when shrinking, linear interpolation when enlarging (cached: do not modify)."""
    w = np.zeros((n_out, n_in), dtype=np.float32)
    if n_out <= n_in:
        edges = np.linspace(0.0, n_in, n_out + 1)
        for i in range(n_out):
            lo, hi = edges[i], edges[i + 1]
            j0, j1 = int(np.floor(lo)), int(np.ceil(hi))
            for j in range(j0, min(j1, n_in)):
                w[i, j] = max(0.0, min(hi, j + 1) - max(lo, j))
            s = w[i].sum()
            if s > 0:
                w[i] /= s
        return w
    pos = (np.arange(n_out) + 0.5) * n_in / n_out - 0.5
    pos = np.clip(pos, 0, n_in - 1)
    j0 = np.floor(pos).astype(int)
    j1 = np.minimum(j0 + 1, n_in - 1)
    f = (pos - j0).astype(np.float32)
    w[np.arange(n_out), j0] += 1.0 - f
    w[np.arange(n_out), j1] += f
    return w


def resize(img: np.ndarray, h: int, w: int) -> np.ndarray:
    """Resize a grey or colour image to ``h x w`` (area average when shrinking, bilinear when enlarging); float32."""
    a = np.asarray(img, dtype=np.float32)
    h, w = max(1, int(h)), max(1, int(w))
    if a.shape[0] == h and a.shape[1] == w:
        return a.copy()
    wy, wx = _resample_matrix(a.shape[0], h), _resample_matrix(a.shape[1], w)
    if a.ndim == 2:
        return (wy @ a @ wx.T).astype(np.float32)
    return np.stack([wy @ a[:, :, c] @ wx.T for c in range(a.shape[2])], axis=2).astype(np.float32)


class SamplePlan:
    """Where to read and how to weigh four neighbours for a fixed set of sampling points in an image of a given size: the geometry of a warp
    does not change from frame to frame, so it is worked out once (``bilinear_plan``) and applied to every frame (``sample_plan``)."""
    __slots__ = ("idx", "weights", "w", "h")

    def __init__(self, idx: np.ndarray, weights: np.ndarray, w: int, h: int) -> None:
        self.idx, self.weights, self.w, self.h = idx, weights, w, h


def bilinear_plan(h: int, w: int, x: np.ndarray, y: np.ndarray) -> SamplePlan:
    """The plan for sampling an ``h x w`` image at the continuous pixel coordinates ``x``, ``y`` (pixel ``i`` covers ``[i, i + 1)``; clamped)."""
    if h < 2 or w < 2:
        raise ValueError("an image to sample needs at least 2 x 2 pixels")
    xf = np.clip(np.asarray(x, dtype=np.float32) - np.float32(0.5), 0, w - 1)
    yf = np.clip(np.asarray(y, dtype=np.float32) - np.float32(0.5), 0, h - 1)
    x0 = np.minimum(xf.astype(np.int32), w - 2)
    y0 = np.minimum(yf.astype(np.int32), h - 2)
    fx, fy = xf - x0, yf - y0
    weights = np.stack([(1 - fx) * (1 - fy), fx * (1 - fy), (1 - fx) * fy, fx * fy]).astype(np.float32)[..., None]
    return SamplePlan(y0 * w + x0, weights, w, h)


def sample_plan(img: np.ndarray, plan: SamplePlan) -> np.ndarray:
    """The image sampled as the plan says; float32 with the shape of the plan's points (plus the channels)."""
    a = np.asarray(img)
    if a.shape[0] != plan.h or a.shape[1] != plan.w:
        raise ValueError(f"the plan is for a {plan.w} x {plan.h} image, this one is {a.shape[1]} x {a.shape[0]}")
    gray = a.ndim == 2
    flat = a.reshape(plan.h * plan.w, -1)                                    # (pixels, channels): one gather per corner
    i, wt, w = plan.idx, plan.weights, plan.w
    out = flat[i] * wt[0] + flat[i + 1] * wt[1] + flat[i + w] * wt[2] + flat[i + w + 1] * wt[3]
    out = out.astype(np.float32, copy=False)
    return out[..., 0] if gray else out


def sample_bilinear(img: np.ndarray, x: np.ndarray, y: np.ndarray) -> np.ndarray:
    """Values of a grey / colour image at the continuous pixel coordinates ``x``, ``y`` (pixel ``i`` covers ``[i, i + 1)``; clamped to
    the image); float32 with the shape of ``x`` (plus the channels)."""
    a = np.asarray(img)
    return sample_plan(a, bilinear_plan(a.shape[0], a.shape[1], x, y))


# ------------------------------------------------------------------------------------------------------------------ thresholds
def otsu(values: np.ndarray, bins: int = 128) -> Tuple[float, float]:
    """``(threshold, separation)`` of Otsu's method on a set of values; separation is the difference of the two class means."""
    v = np.asarray(values, dtype=np.float64).ravel()
    if v.size < 2:
        return (float(v[0]) if v.size else 0.0), 0.0
    lo, hi = float(v.min()), float(v.max())
    if hi - lo < 1e-9:
        return lo, 0.0
    hist, edges = np.histogram(v, bins=bins, range=(lo, hi))
    centres = (edges[:-1] + edges[1:]) / 2.0
    p = hist.astype(np.float64) / hist.sum()
    w0 = np.cumsum(p)
    w1 = 1.0 - w0
    mu = np.cumsum(p * centres)
    mu_t = mu[-1]
    with np.errstate(divide="ignore", invalid="ignore"):
        m0 = mu / w0
        m1 = (mu_t - mu) / w1
        between = w0 * w1 * (m0 - m1) ** 2
    between = np.nan_to_num(between)
    best = np.flatnonzero(between >= between.max() * (1.0 - 1e-9))               # (two clean levels: every threshold in the gap is as good: take the middle of it)
    k = int(best[len(best) // 2])
    sep = float(m1[k] - m0[k]) if np.isfinite(m0[k]) and np.isfinite(m1[k]) else 0.0
    return float(centres[k]), sep


def sauvola(gray: np.ndarray, r: int, k: float = 0.3, dyn: float = 128.0) -> np.ndarray:
    """Sauvola's local threshold ``m (1 + k (s / dyn - 1))`` of every pixel (window radius ``r``)."""
    m, s = local_mean_std(gray, r)
    return m * (1.0 + k * (s / dyn - 1.0))


def _plane_coords(h: int, w: int) -> Tuple[np.ndarray, np.ndarray]:
    """Coordinates -0.5..0.5 across and down, as a row and a column (they broadcast to the image)."""
    return (np.arange(w, dtype=np.float32) / max(w - 1, 1) - 0.5)[None, :], (np.arange(h, dtype=np.float32) / max(h - 1, 1) - 0.5)[:, None]


def fit_plane(gray: np.ndarray, weight: Optional[np.ndarray] = None) -> np.ndarray:
    """Least-squares plane ``a + b x + c y`` through the grey values (weighted by a boolean mask), as an image."""
    h, w = gray.shape
    xx, yy = _plane_coords(h, w)
    sel = np.ones(gray.shape, bool) if weight is None else weight.astype(bool)
    if sel.sum() < 6:
        return np.full(gray.shape, float(np.mean(gray)), np.float32)
    xs = np.broadcast_to(xx, gray.shape)[sel]
    ys = np.broadcast_to(yy, gray.shape)[sel]
    a = np.stack([np.ones(len(xs)), xs, ys], axis=1).astype(np.float64)
    coef, *_ = np.linalg.lstsq(a, gray[sel].astype(np.float64), rcond=None)
    return (coef[0] + coef[1] * xx + coef[2] * yy).astype(np.float32)


def flatten_background(gray: np.ndarray, sign: int, iterations: int = 3, trim: float = 0.3, max_points: int = 3000) -> np.ndarray:
    """The grey image minus a plane fitted to its background (the pixels of the foreground - brighter for ``sign`` +1, darker for -1 -
    are trimmed off the fit), multiplied by ``sign``: foreground is positive, a lighting gradient or a haze of glare is gone. The fit
    looks at about ``max_points`` pixels spread over the image."""
    g = np.asarray(gray, dtype=np.float32)
    h, w = g.shape
    step = max(1, int(np.sqrt(g.size / max_points)))
    gs = g[::step, ::step]
    keep = np.ones(gs.shape, bool)
    plane = fit_plane(gs, keep)
    for _ in range(max(1, iterations)):
        res = sign * (gs - plane)
        cut = np.quantile(res[keep], 1.0 - trim) if keep.any() else 0.0
        keep = res <= cut
        plane = fit_plane(gs, keep)
    if step == 1:
        return (sign * (g - plane)).astype(np.float32)
    # the plane's coefficients were found on the decimated grid (coordinates -0.5..0.5 of that grid): evaluate the plane on the whole image
    hs, ws = gs.shape
    c = plane[0, 0], plane[0, -1], plane[-1, 0]                              # the plane at three corners of the decimated grid
    dx = (c[1] - c[0]) / max(ws - 1, 1) * 1.0
    dy = (c[2] - c[0]) / max(hs - 1, 1) * 1.0
    xs = np.arange(w, dtype=np.float32) / step
    ys = np.arange(h, dtype=np.float32) / step
    full = c[0] + dx * xs[None, :] + dy * ys[:, None]
    return (sign * (g - full)).astype(np.float32)


def _rank(a: np.ndarray, r: int, take_max: bool) -> np.ndarray:
    """Maximum (or minimum) over the window of radius ``r`` along both axes, edges replicated."""
    for axis in (0, 1):
        pad = [(0, 0), (0, 0)]
        pad[axis] = (r, r)
        w = np.lib.stride_tricks.sliding_window_view(np.pad(a, pad, mode="edge"), 2 * r + 1, axis=axis)
        a = w.max(axis=-1) if take_max else w.min(axis=-1)
    return a


def flatten_local(gray: np.ndarray, sign: int, window: float = 0.4, target: int = 48) -> np.ndarray:
    """The grey image minus an estimate of the *lighting* that follows any smooth shape - a reflection, a vignette, a gradient - found by a morphological
    opening (``sign`` +1: lit strokes thinner than the window disappear) or closing (-1: dark ink disappears) on a shrunken copy; multiplied by ``sign``,
    so the foreground is positive and the background about 0. ``window`` is the share of the smaller side of the picture that strokes are thinner than."""
    g = np.asarray(gray, dtype=np.float32)
    h, w = g.shape
    f = max(1, min(h, w) // target)
    small = resize(g, max(2, h // f), max(2, w // f)) if f > 1 else g
    r = max(2, int(round(window * min(small.shape) / 2.0)))
    if sign > 0:
        bg = _rank(_rank(small, r, False), r, True)                              # opening: erode, then dilate
    else:
        bg = _rank(_rank(small, r, True), r, False)                              # closing: dilate, then erode
    bg = box_blur(bg, max(1, r // 2))
    full = resize(bg, h, w) if bg.shape != g.shape else bg
    return (sign * (g - full)).astype(np.float32)


def glare_mask(rgb: np.ndarray, value_min: float = 0.97, saturation_max: float = 0.2, grow: int = 1) -> np.ndarray:
    """Pixels that are saturated white: a reflection of a light, not a lit segment (a lit LED / segment is coloured or part of the
    display's own white, which is why this mask only drives the confidence and a fill, see ``Pipeline``)."""
    a = np.asarray(rgb, dtype=np.float32) / 255.0
    mx, mn = a.max(axis=-1), a.min(axis=-1)
    sat = np.where(mx > 1e-6, (mx - mn) / np.where(mx > 1e-6, mx, 1.0), 0.0)
    m = (mx >= value_min) & (sat <= saturation_max)
    return dilate(m, grow) if grow and m.any() else m


def fill_masked(gray: np.ndarray, mask: np.ndarray, value: Optional[float] = None) -> np.ndarray:
    """The grey image with the masked pixels replaced by ``value`` (default: the median of the pixels outside the mask)."""
    if not mask.any():
        return gray
    out = gray.copy()
    out[mask] = float(np.median(gray[~mask])) if value is None and (~mask).any() else (0.0 if value is None else value)
    return out


# --------------------------------------------------------------------------------------------------------------- binarisation
def binarise_signal(gray: np.ndarray, polarity: str = "bright", method: str = "auto", min_contrast: float = 16.0, radius: int = 0,
                    level: Optional[float] = None) -> Tuple[np.ndarray, Dict[str, float], np.ndarray]:
    """``(active, info, signal)``: the pixels that are the foreground of a display - lit segments (``polarity`` "bright") or dark ink
    ("dark") - and the signal image (foreground positive, background about 0, in grey levels).

    Methods: ``auto`` / ``local`` take the lighting away with a morphological opening / closing (any smooth gradient or reflection), ``plane`` fits a plane to the
    background instead, and both split with Otsu's threshold; ``sauvola`` uses the local
    Sauvola threshold (strong, uneven glare); ``otsu`` splits the raw grey values; ``fixed`` uses ``level`` (a grey value). A contrast
    gate comes before all of them: when the foreground and the background are less than ``min_contrast`` grey levels apart nothing is
    foreground (a blank display, or noise only). ``info`` has ``threshold``, ``contrast`` and ``coverage`` (the share of foreground)."""
    g = np.asarray(gray, dtype=np.float32)
    sign = 1 if polarity != "dark" else -1
    info = {"threshold": 0.0, "contrast": 0.0, "coverage": 0.0}
    if method == "fixed":
        t = 127.5 if level is None else float(level)
        active = (g > t) if sign > 0 else (g < t)
        info.update(threshold=t, contrast=float(np.ptp(g)), coverage=float(active.mean()))
        return active, info, sign * (g - t)
    if method in ("auto", "local"):
        flat = flatten_local(g, sign)
    elif method in ("plane", "sauvola"):
        flat = flatten_background(g, sign)
    else:
        flat = sign * g
    if method == "sauvola":
        r = radius or max(3, int(min(g.shape) * 0.35))
        src = g if sign < 0 else 255.0 - g                                    # (Sauvola's rule is made for dark strokes on a light ground: lit segments are turned round first)
        t = sauvola(src, r)
        active = src < t
        _t, sep = otsu(flat)                                                  # (the gate looks at the flattened image)
        if sep < min_contrast:
            active = np.zeros(g.shape, bool)
        info.update(threshold=float(np.mean(t)), contrast=float(sep), coverage=float(active.mean()))
        return active, info, flat
    t, sep = otsu(flat)
    if sep < min_contrast:
        info.update(threshold=float(t), contrast=float(sep))
        return np.zeros(g.shape, bool), info, flat
    active = flat > t
    info.update(threshold=float(t), contrast=float(sep), coverage=float(active.mean()))
    return active, info, flat


def binarise(gray: np.ndarray, polarity: str = "bright", method: str = "auto", min_contrast: float = 16.0, radius: int = 0,
             level: Optional[float] = None) -> Tuple[np.ndarray, Dict[str, float]]:
    """``(active, info)`` of ``binarise_signal`` (without the signal image)."""
    active, info, _signal = binarise_signal(gray, polarity, method, min_contrast, radius, level)
    return active, info


def skew_sign(gray: np.ndarray) -> float:
    """The skewness of the grey values: positive when a minority of pixels is much brighter than the rest (lit segments on a dark
    background), negative for a minority of dark pixels (ink on a light background); about 0 when nothing stands out."""
    g = np.asarray(gray, dtype=np.float64).ravel()
    sd = g.std()
    if sd < 1e-6:
        return 0.0
    return float(np.mean(((g - g.mean()) / sd) ** 3))
