"""Train the built-in digit classifier of LuxProbe (``app/luxprobe/models/digits11.npz``) from drawn digits - no photograph and no third-party model is used.

    python tools/train_digit_model.py            # ~5-10 minutes on a GPU; writes the model and prints the accuracy on fonts it never saw

The model reads one digit picture (32 x 20, RGB, any colours, light on dark or dark on light) and says 0-9 or N (not a digit: blank, a decimal point, a bezel edge). The training
pictures are drawn here: the fonts installed on this computer (some held back to measure how well unseen fonts are read), the 7- and 14-segment, dot-matrix and rolling-wheel
renderers of ``app/luxprobe/synthetic.py``, in LED, LCD and printed colours, then bent, blurred, lit unevenly, noised and given the edge of the neighbouring digits.
It needs torch and Pillow (development only: the application itself runs the finished model with numpy).
"""
from __future__ import annotations

import argparse
import json
import math
import sys
import time
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

H, W = 32, 20                                              # the model's input
BH, BW = 48, 30                                            # the base pictures (the glyph fills ~0.85 of the height)
FONT_DIR = Path(r"C:\Windows\Fonts")
FONT_WORDS = ("arial", "calibri", "consola", "cour", "georgia", "verdana", "tahoma", "times", "trebuc", "segoeui", "comic", "impact", "lucon", "cambria", "candara",
              "constan", "corbel", "framd", "bahnschrift", "cascadia", "malgun", "seguisb", "segoeuib", "pala", "l_10646", "ebrima", "gadugi", "sitka", "arialbd")
HOLDOUT = ("tahoma", "georgia", "corbel", "comic")         # fonts the training never sees
SKIP = ("icons", "symbol", "emoji", "marlett", "webdings", "wingdings", "holomdl", "himalaya", "mmrtext")


def find_fonts():
    out = []
    for p in sorted(FONT_DIR.glob("*.[to]tf")):
        n = p.stem.lower()
        if any(s in n for s in SKIP) or not any(w in n for w in FONT_WORDS):
            continue
        out.append(p)
    return out


# ---------------------------------------------------------------------------------------------------------------------------------- drawing
def palette(rng):
    """``(foreground, background)`` colours: printed, LED, LCD, on a dark panel."""
    k = rng.integers(0, 4)
    jitter = lambda c, s: tuple(float(np.clip(v + rng.normal(0, s), 0, 255)) for v in c)         # noqa: E731
    if k == 0:                                                                                      # dark ink on a light ground
        bg = jitter((rng.uniform(170, 250),) * 3, 8)
        return jitter((rng.uniform(0, 70),) * 3, 8), bg
    if k == 1:                                                                                      # light on dark
        return jitter((rng.uniform(190, 255),) * 3, 8), jitter((rng.uniform(0, 60),) * 3, 8)
    if k == 2:                                                                                      # LED colours on near black
        fg = [(255, 40, 30), (60, 255, 90), (255, 170, 20), (40, 120, 255), (255, 255, 255), (0, 220, 255), (255, 80, 0)][rng.integers(0, 7)]
        return jitter(fg, 12), jitter((rng.uniform(0, 25),) * 3, 5)
    bg = jitter((rng.uniform(120, 190), rng.uniform(150, 200), rng.uniform(90, 150)), 8)              # an LCD
    return jitter((rng.uniform(10, 50), rng.uniform(15, 55), rng.uniform(10, 45)), 6), bg


def compose(mask, fg, bg):
    m = mask[:, :, None].astype(np.float32)
    return np.asarray(bg, np.float32) * (1 - m) + np.asarray(fg, np.float32) * m


def draw_font_digit(rng, font_path, digit):
    from PIL import Image, ImageDraw, ImageFont
    size = int(rng.integers(60, 110))
    font = ImageFont.truetype(str(font_path), size)
    img = Image.new("L", (size * 2, size * 2), 0)
    ImageDraw.Draw(img).text((size // 2, size // 4), str(digit), fill=255, font=font, stroke_width=int(rng.integers(0, 2)) * max(1, size // 40))
    a = np.asarray(img)
    ys, xs = np.nonzero(a > 40)
    if len(ys) == 0:
        return None
    a = a[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
    frac = rng.uniform(0.74, 0.92)
    th = max(8, int(round(frac * BH)))
    tw = max(3, int(round(a.shape[1] * th / a.shape[0])))
    if tw > BW - 2:
        tw, th = BW - 2, max(8, int(round(a.shape[0] * (BW - 2) / a.shape[1])))
    m = np.asarray(Image.fromarray(a).resize((tw, th), Image.LANCZOS), np.float32) / 255.0
    mask = np.zeros((BH, BW), np.float32)
    y0, x0 = (BH - th) // 2 + int(rng.integers(-2, 3)), (BW - tw) // 2 + int(rng.integers(-2, 3))
    y0, x0 = int(np.clip(y0, 0, BH - th)), int(np.clip(x0, 0, BW - tw))
    mask[y0:y0 + th, x0:x0 + tw] = m
    fg, bg = palette(rng)
    return compose(mask, fg, bg)


def draw_synthetic(rng, kind, digit):
    from app.luxprobe import imageops, synthetic as S
    w, h = int(rng.integers(50, 90)), 96
    fg, bg = palette(rng)
    if kind == "seven":
        img = S.seven_segment_image(str(digit), 1, (w, h), fg, bg, ghost=float(rng.uniform(0, 0.15)), slant=float(rng.uniform(-12, 12)))
    elif kind == "fourteen":
        img = S.fourteen_segment_image(str(digit), 1, (w, h), fg, bg, ghost=float(rng.uniform(0, 0.15)))
    elif kind == "dots":
        img = S.lcd_text_image(str(digit), 1, (w, h), fg, bg, dot_gap=float(rng.uniform(0, 2.5)))
    else:                                                                                             # a rolling wheel, nearly at rest: the whole cell, as the decoder cuts wheels
        return imageops.resize(S.counter_image([digit + float(rng.uniform(-0.06, 0.06))], (w, h), fg, bg).astype(np.float32), BH, BW)
    return imageops.resize(cut_like_the_decoder(img.astype(np.float32)), BH, BW)


def cut_like_the_decoder(img):
    """The picture of a glyph as the decoder cuts it out of a display: centred on the ink, a little taller than the glyph, as wide as a digit picture is for its height."""
    from app.luxprobe.decoders.neural_meter import crop
    border = np.concatenate([img[0], img[-1], img[:, 0], img[:, -1]])
    diff = np.abs(img - np.median(border, axis=0)).max(axis=2)
    ys, xs = np.nonzero(diff > 0.35 * max(float(diff.max()), 1.0))
    if len(ys) == 0:
        return img
    return crop(img, int(xs.min()), int(ys.min()), int(xs.max()), int(ys.max()))


def draw_none(rng):
    """A picture that is not a digit: blank, a decimal point, a piece of stroke, the edge of a bezel."""
    fg, bg = palette(rng)
    mask = np.zeros((BH, BW), np.float32)
    k = rng.integers(0, 5)
    yy, xx = np.mgrid[0:BH, 0:BW]
    if k == 1:                                                                                        # a decimal point or a colon
        r = rng.uniform(1.5, 3.5)
        cy, cx = rng.uniform(34, 44), rng.uniform(4, 26)
        mask = np.clip(r + 0.5 - np.hypot(yy - cy, xx - cx), 0, 1)
    elif k == 2:                                                                                      # a piece of a stroke
        x0, w = rng.uniform(0, 26), rng.uniform(2, 5)
        y0, y1 = rng.uniform(0, 30), rng.uniform(15, 48)
        mask = ((xx >= x0) & (xx < x0 + w) & (yy >= min(y0, y1 - 4)) & (yy < y1)).astype(np.float32)
    elif k == 3:                                                                                      # an edge
        mask = (xx > rng.uniform(2, 28)).astype(np.float32) if rng.random() < 0.5 else (yy > rng.uniform(4, 44)).astype(np.float32)
    elif k == 4:                                                                                      # a horizontal bar (a minus sign)
        y, h2 = rng.uniform(16, 32), rng.uniform(2, 4)
        mask = ((yy >= y) & (yy < y + h2) & (xx > 5) & (xx < 25)).astype(np.float32)
    return compose(mask, fg, bg)


def make_base(rng, n_per_class, fonts, kinds_weights):
    """``(images uint8 (n, BH, BW, 3), labels)``: ``n_per_class`` pictures of each digit and as many of "not a digit" (label 10)."""
    imgs, labels = [], []
    kinds = list(kinds_weights)
    probs = np.array([kinds_weights[k] for k in kinds], float)
    probs /= probs.sum()
    for label in range(11):
        got = 0
        while got < n_per_class:
            if label == 10:
                img = draw_none(rng)
            else:
                kind = kinds[rng.choice(len(kinds), p=probs)]
                img = draw_font_digit(rng, fonts[rng.integers(0, len(fonts))], label) if kind == "font" else draw_synthetic(rng, kind, label)
            if img is None:
                continue
            imgs.append(np.clip(img + 0.5, 0, 255).astype(np.uint8))
            labels.append(label)
            got += 1
    return np.stack(imgs), np.array(labels, np.int64)


# -------------------------------------------------------------------------------------------------------------------------- augmentation
def augment(torch, base, dev, gen):
    """Pictures ``(B, BH, BW, 3)`` uint8 -> float ``(B, 3, H, W)`` in 0..255: neighbours' edges, an affine bend, blur, uneven light, noise, inversion."""
    F = torch.nn.functional
    B = base.shape[0]
    x = base.permute(0, 3, 1, 2).float()

    def rnd(*shape):
        return torch.rand(*shape, device=dev, generator=gen)

    border = torch.cat([x[:, :, 0, :], x[:, :, -1, :], x[:, :, :, 0], x[:, :, :, -1]], dim=2)
    bg = border.median(dim=2).values[:, :, None, None]
    sig = x - bg
    amp = sig.abs().mean(dim=(1, 2, 3), keepdim=True) + 1e-3
    pol = torch.sign(sig.mean(dim=(1, 2, 3), keepdim=True))
    pol = torch.where(pol == 0, torch.ones_like(pol), pol)
    sides = []
    for _ in range(2):                                                                                 # the digits of the next cells, on the same ground and with the same polarity
        perm = torch.randperm(B, device=dev, generator=gen)
        nb = sig[perm] * (pol / pol[perm]) * (amp / amp[perm])
        nb = torch.roll(nb, int(torch.randint(-7, 8, (1,), device=dev, generator=gen)), dims=3)           # (how far the next digit is varies with the font and the display)
        sides.append(nb * (rnd(B, 1, 1, 1) < 0.6).float())
    canvas = torch.cat([sides[0], sig, sides[1]], dim=3) + bg                                          # (B, 3, BH, 3 * BW): neighbour, digit, neighbour
    ang = (rnd(B) - 0.5) * 2 * math.radians(7)
    sx, sy = 0.8 + rnd(B) * 0.4, 0.82 + rnd(B) * 0.36
    sh = (rnd(B) - 0.5) * 0.6
    tx, ty = (rnd(B) - 0.5) * 0.16, (rnd(B) - 0.5) * 0.12
    cos, sin = torch.cos(ang), torch.sin(ang)
    r00, r01, r10, r11 = cos / sx, (-sin + sh * cos) / sx, sin / sy, cos / sy
    theta = torch.stack([torch.stack([r00 / 3, r01 / 3, tx / 3], 1), torch.stack([r10, r11, ty], 1)], 1)
    grid = F.affine_grid(theta, (B, 3, H, W), align_corners=False)
    y = F.grid_sample(canvas, grid, mode="bilinear", padding_mode="border", align_corners=False)
    y = torch.where(rnd(B, 1, 1, 1) < 0.4, F.avg_pool2d(F.pad(y, (1, 1, 1, 1), mode="replicate"), 3, 1), y)
    y = torch.where(rnd(B, 1, 1, 1) < 0.25, y.mean(dim=1, keepdim=True).expand_as(y), y)
    y = torch.where(rnd(B, 1, 1, 1) < 0.3, 255.0 - y, y)
    y = y * (0.55 + rnd(B, 1, 1, 1) * 0.65) * (0.9 + 0.2 * rnd(B, 3, 1, 1))
    light = (torch.linspace(-1, 1, W, device=dev)[None, None, None, :] * (rnd(B, 1, 1, 1) - 0.5) * 80
             + torch.linspace(-1, 1, H, device=dev)[None, None, :, None] * (rnd(B, 1, 1, 1) - 0.5) * 60)
    y = y + light + (rnd(B, 1, 1, 1) - 0.5) * 40
    y = y + torch.randn(y.shape, device=dev, generator=gen) * (rnd(B, 1, 1, 1) * 10)
    return y.clamp(0, 255)


# ---------------------------------------------------------------------------------------------------------------------------------- model
def build_net(torch):
    nn = torch.nn

    class Net(nn.Module):
        def __init__(self):
            super().__init__()
            self.c1 = nn.Conv2d(3, 16, 3, padding=1)
            self.c2 = nn.Conv2d(16, 32, 3, padding=1)
            self.f1 = nn.Linear(32 * (H // 4) * (W // 4), 96)
            self.f2 = nn.Linear(96, 11)

        def forward(self, x):                                                                          # x: (B, 3, H, W) in 0..255
            m = x.mean(dim=(1, 2, 3), keepdim=True)
            s = x.std(dim=(1, 2, 3), keepdim=True, unbiased=False) + 4.0
            x = (x - m) / s
            x = nn.functional.max_pool2d(torch.relu(self.c1(x)), 2)
            x = nn.functional.max_pool2d(torch.relu(self.c2(x)), 2)
            return self.f2(torch.relu(self.f1(x.flatten(1))))
    return Net()


def save_model(net, path, meta):
    sd = {k: v.detach().cpu().numpy().astype(np.float32) for k, v in net.state_dict().items()}
    np.savez_compressed(path, c1w=sd["c1.weight"], c1b=sd["c1.bias"], c2w=sd["c2.weight"], c2b=sd["c2.bias"], f1w=sd["f1.weight"], f1b=sd["f1.bias"],
                        f2w=sd["f2.weight"], f2b=sd["f2.bias"], meta=np.array(json.dumps(meta)))


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--per-class", type=int, default=7000)
    ap.add_argument("--steps", type=int, default=6000)
    ap.add_argument("--batch", type=int, default=512)
    ap.add_argument("--seed", type=int, default=7)
    ap.add_argument("--out", default=str(ROOT / "app" / "luxprobe" / "models" / "digits11.npz"))
    args = ap.parse_args(argv)
    import torch

    rng = np.random.default_rng(args.seed)
    fonts = find_fonts()
    train_fonts = [f for f in fonts if not any(h in f.stem.lower() for h in HOLDOUT)]
    test_fonts = [f for f in fonts if any(h in f.stem.lower() for h in HOLDOUT)]
    print(f"{len(train_fonts)} training fonts, {len(test_fonts)} held-out fonts")
    t0 = time.time()
    weights = {"font": 0.5, "seven": 0.18, "fourteen": 0.06, "dots": 0.12, "wheel": 0.14}
    base, labels = make_base(rng, args.per_class, train_fonts, weights)
    vbase, vlabels = make_base(np.random.default_rng(args.seed + 1), 600, test_fonts, {"font": 1.0})
    sbase, slabels = make_base(np.random.default_rng(args.seed + 2), 600, train_fonts, {"seven": 0.4, "fourteen": 0.2, "dots": 0.2, "wheel": 0.2})
    print(f"drawn {len(base)} + {len(vbase)} + {len(sbase)} pictures in {time.time() - t0:.0f} s")
    dev = torch.device("cuda" if torch.cuda.is_available() else "cpu")
    gen = torch.Generator(device=dev)
    gen.manual_seed(args.seed)
    tb, tl = torch.from_numpy(base).to(dev), torch.from_numpy(labels).to(dev)
    net = build_net(torch).to(dev)
    opt = torch.optim.AdamW(net.parameters(), lr=2e-3, weight_decay=1e-4)
    sched = torch.optim.lr_scheduler.OneCycleLR(opt, max_lr=3e-3, total_steps=args.steps, pct_start=0.15)
    loss_fn = torch.nn.CrossEntropyLoss(label_smoothing=0.05)

    def evaluate(b, l):
        net.eval()
        with torch.no_grad():
            g = torch.Generator(device=dev)
            g.manual_seed(123)
            bt, lt = torch.from_numpy(b).to(dev), torch.from_numpy(l).to(dev)
            correct = 0
            for i in range(0, len(bt), 1024):
                correct += (net(augment(torch, bt[i:i + 1024], dev, g)).argmax(1) == lt[i:i + 1024]).sum().item()
        net.train()
        return correct / len(bt)

    t0 = time.time()
    for step in range(1, args.steps + 1):
        idx = torch.randint(0, len(tb), (args.batch,), device=dev, generator=gen)
        loss = loss_fn(net(augment(torch, tb[idx], dev, gen)), tl[idx])
        opt.zero_grad()
        loss.backward()
        opt.step()
        sched.step()
        if step % 500 == 0 or step == args.steps:
            print(f"step {step}/{args.steps} loss {loss.item():.3f}  unseen fonts {evaluate(vbase, vlabels) * 100:.1f} %  segments/dots/wheels {evaluate(sbase, slabels) * 100:.1f} %  ({time.time() - t0:.0f} s)")
    acc_fonts, acc_other = evaluate(vbase, vlabels), evaluate(sbase, slabels)
    Path(args.out).parent.mkdir(parents=True, exist_ok=True)
    save_model(net, args.out, {"input": [H, W, 3], "classes": "0123456789N", "range": "0-255 (standardised inside)", "unseen_fonts_accuracy": round(acc_fonts, 4),
                               "drawn_styles_accuracy": round(acc_other, 4), "fonts_held_out": list(HOLDOUT), "steps": args.steps, "seed": args.seed})
    print("saved", args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
