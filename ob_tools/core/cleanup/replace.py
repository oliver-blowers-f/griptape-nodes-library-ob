"""Object replacement: the sizes and limits of the models it uses, free of Griptape and of the job.

The replacement crop is edited in two steps: Nano Banana Pro edits one still of it, then LTX Shot
Edit carries that still across the clip. So the crop must suit both:

- Nano Banana Pro only returns a few aspect ratios (`ASPECTS`), so the crop box is grown to the
  nearest of them (`snap_box`); its result then has the crop's shape and needs no stretching.
- LTX Shot Edit takes clips up to 1920x1080, at 20-30 fps, up to 241 frames, and keyframe stills
  within 1% of the clip's aspect. `ltx_size` picks the clip size (multiples of 32, as close to the
  box's aspect as those allow), `clip_fps` the frame rate, and `fit_still` makes the edited still
  exactly the clip's size.
"""

from __future__ import annotations

from fractions import Fraction
from pathlib import Path

import numpy as np

# Nano Banana Pro (gemini-3-pro-image) output aspect ratios.
ASPECTS: dict[str, tuple[int, int]] = {
    "1:1": (1, 1),
    "5:4": (5, 4),
    "4:5": (4, 5),
    "4:3": (4, 3),
    "3:4": (3, 4),
    "3:2": (3, 2),
    "2:3": (2, 3),
    "16:9": (16, 9),
    "9:16": (9, 16),
    "21:9": (21, 9),
}

# LTX Shot Edit (Griptape Cloud) input limits.
MAX_FRAMES = 241
MIN_FPS, MAX_FPS = 20, 30
MAX_LONG, MAX_SHORT = 1920, 1080
STEP = 32
MIN_SHORT = 576  # smaller crops are scaled up to this (up to 2x) so the models get enough pixels


class ReplaceError(ValueError):
    """The shot or object doesn't fit what the replacement models take."""


def check_shot(frames: int, fps: float) -> None:
    """Refuse shots LTX Shot Edit can't take in one go."""
    if frames > MAX_FRAMES:
        raise ReplaceError(
            f"Object replacement takes at most {MAX_FRAMES} frames (LTX Shot Edit's limit); this shot has {frames}. "
            "Set a shorter Head In / Tail Out on the shot, or split it."
        )
    if fps <= 0:
        raise ReplaceError("The plate has no frame rate.")


def clip_fps(fps: float | Fraction) -> Fraction:
    """The edit clip's frame rate: the plate's, held inside 20-30 fps. Frames map one to one either way."""
    rate = Fraction(fps).limit_denominator(1001)
    return min(max(rate, Fraction(MIN_FPS)), Fraction(MAX_FPS))


def snap_box(x0: int, y0: int, x1: int, y1: int, frame_w: int, frame_h: int) -> tuple[tuple[int, int, int, int], str]:
    """Grow a box (x0, y0, x1, y1) to the nearest Nano Banana aspect ratio that fits in the frame,
    keeping it centred where it can. Returns (box, aspect name). The aspect needing the least extra
    area wins; if none fits (the box is near the frame's size), the box becomes the largest one of
    the aspect closest to the frame's that fits."""
    bw, bh = max(2, x1 - x0), max(2, y1 - y0)
    cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
    best = None
    for name, (a, b) in ASPECTS.items():
        r = a / b
        w, h = (bw, bw / r) if bw / bh >= r else (bh * r, bh)
        w, h = int(np.ceil(w / 2) * 2), int(np.ceil(h / 2) * 2)
        if w <= frame_w and h <= frame_h and (best is None or w * h < best[0]):
            best = (w * h, w, h, name)
    if best is None:
        fr = frame_w / frame_h
        name = min(ASPECTS, key=lambda k: abs(np.log((ASPECTS[k][0] / ASPECTS[k][1]) / fr)))
        a, b = ASPECTS[name]
        w, h = (frame_w, frame_w * b / a) if frame_w * b / a <= frame_h else (frame_h * a / b, frame_h)
        best = (0, int(w // 2 * 2), int(h // 2 * 2), name)
    _, w, h, name = best
    bx0 = min(max(0, int(round(cx - w / 2))), frame_w - w)
    by0 = min(max(0, int(round(cy - h / 2))), frame_h - h)
    return (bx0, by0, bx0 + w, by0 + h), name


def ltx_size(width: int, height: int) -> tuple[int, int]:
    """The clip size for a crop: multiples of 32, within 1920x1080 (either way round), as close to the
    crop's aspect as possible (within 0.5% where it can be), and as big as useful: the crop's own size,
    scaled up to a short side of 576 (at most 2x) when it is smaller."""
    ratio = width / height
    wide = width >= height
    short, long = (height, width) if wide else (width, height)
    target = min(MAX_SHORT, max(short, min(MIN_SHORT, 2 * short)))
    best = None
    for s in range(int(target) // STEP * STEP, STEP - 1, -STEP):
        lng = int(round(s * max(ratio, 1 / ratio) / STEP)) * STEP
        if lng > MAX_LONG or lng < STEP:
            continue
        w, h = (lng, s) if wide else (s, lng)
        err = abs((w / h) / ratio - 1)
        if err <= 0.005:  # noqa: PLR2004
            return w, h
        if best is None or err < best[0] - 1e-9:
            best = (err, w, h)
    if best is None:
        raise ReplaceError(f"Can't fit a {width}x{height} crop into LTX's {MAX_LONG}x{MAX_SHORT} limit.")
    return best[1], best[2]


def fit_still(src: str | Path, size: tuple[int, int], out: str | Path) -> tuple[Path, str]:
    """Make an edited still exactly `size` (the clip's) for LTX: centre-crop it to that aspect if it
    differs by more than 1%, then resize. Returns (path, note)."""
    from PIL import Image  # noqa: PLC0415

    w, h = size
    img = Image.open(src).convert("RGB")
    note = ""
    r_img, r = img.width / img.height, w / h
    if abs(r_img / r - 1) > 0.01:  # noqa: PLR2004
        if r_img > r:
            cw = int(round(img.height * r))
            box = ((img.width - cw) // 2, 0, (img.width - cw) // 2 + cw, img.height)
        else:
            ch = int(round(img.width / r))
            box = (0, (img.height - ch) // 2, img.width, (img.height - ch) // 2 + ch)
        img = img.crop(box)
        note = f"the edited still was {r_img:.3f}:1 for a {r:.3f}:1 clip, so it was centre-cropped"
    img = img.resize((w, h), Image.Resampling.LANCZOS)
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    img.save(path)
    return path, note
