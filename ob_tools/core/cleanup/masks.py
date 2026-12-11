"""Mask helpers for cleanup: grow, soften, find the object's box across the shot, crop and paste.

Pure NumPy, so they run anywhere the engine does. Masks are float32 (H, W) in 0-1.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True)
class Box:
    """Pixel box, x0/y0 inclusive, x1/y1 exclusive, in array coordinates (top row = 0)."""

    x0: int
    y0: int
    x1: int
    y1: int

    @property
    def width(self) -> int:
        return self.x1 - self.x0

    @property
    def height(self) -> int:
        return self.y1 - self.y0

    @property
    def empty(self) -> bool:
        return self.width <= 0 or self.height <= 0

    def slices(self) -> tuple[slice, slice]:
        return slice(self.y0, self.y1), slice(self.x0, self.x1)


def _box_sum(mask: np.ndarray, radius: int) -> np.ndarray:
    """Sum of each (2r+1)^2 neighbourhood, via an integral image (edges treated as zero)."""
    h, w = mask.shape
    padded = np.pad(mask.astype(np.float64), radius + 1)
    integral = padded.cumsum(0).cumsum(1)
    k = 2 * radius + 1
    return integral[k : k + h, k : k + w] - integral[0:h, k : k + w] - integral[k : k + h, 0:w] + integral[0:h, 0:w]


def dilate(mask: np.ndarray, radius: int) -> np.ndarray:
    """Grow a mask by `radius` pixels (square kernel). Soft masks are thresholded at 0.5 first."""
    binary = (np.asarray(mask) >= 0.5).astype(np.float32)
    if radius <= 0:
        return binary
    return (_box_sum(binary, radius) > 0.5).astype(np.float32)


def blur(image: np.ndarray, radius: int) -> np.ndarray:
    """Blur a 2D float array over about `radius` pixels (three box blurs, close to a Gaussian). Not clipped."""
    out = np.asarray(image, dtype=np.float32)
    if radius <= 0:
        return out.copy()
    r = max(1, radius // 3)
    area = float((2 * r + 1) ** 2)
    for _ in range(3):
        out = (_box_sum(out, r) / area).astype(np.float32)
    return out


def feather(mask: np.ndarray, radius: int) -> np.ndarray:
    """Soften a mask's edge over about `radius` pixels (three box blurs, close to a Gaussian)."""
    return np.clip(blur(mask, radius), 0.0, 1.0)


def erode(mask: np.ndarray, radius: int) -> np.ndarray:
    """Shrink a mask by `radius` pixels (square kernel). Soft masks are thresholded at 0.5 first."""
    binary = (np.asarray(mask) >= 0.5).astype(np.float32)
    if radius <= 0:
        return binary
    return 1.0 - dilate(1.0 - binary, radius)


def open_close(mask: np.ndarray, open_radius: int, close_radius: int) -> np.ndarray:
    """Morphological open (drops specks and threads thinner than 2 x open_radius) then close (fills
    holes and gaps up to 2 x close_radius). Bool result."""
    m = np.asarray(mask) >= 0.5
    if open_radius > 0:
        m = dilate(erode(m, open_radius), open_radius) >= 0.5
    if close_radius > 0:
        m = erode(dilate(m, close_radius), close_radius) >= 0.5
    return m


def _step(m: np.ndarray, diagonal: bool) -> np.ndarray:
    """Grow a bool mask by one pixel: 4-neighbours, plus the diagonals if `diagonal`."""
    p = np.pad(m, 1)
    g = m | p[:-2, 1:-1] | p[2:, 1:-1] | p[1:-1, :-2] | p[1:-1, 2:]
    if diagonal:
        g |= p[:-2, :-2] | p[:-2, 2:] | p[2:, :-2] | p[2:, 2:]
    return g


def dilate_round(mask: np.ndarray, radius: int) -> np.ndarray:
    """Grow a mask by `radius` pixels with a round (octagonal) kernel, so a blob stays blob-shaped.

    `dilate` uses a square kernel, which turns a round object grown by tens of pixels into a rounded
    rectangle. This alternates 8- and 4-neighbour steps, the usual cheap octagon. Bool result.
    Works only around the mask, so it is quick for a small object in a big crop.
    """
    m = np.asarray(mask) >= 0.5
    if radius <= 0 or not m.any():
        return m.copy()
    ys, xs = np.nonzero(m)
    h, w = m.shape
    y0, y1 = max(0, ys.min() - radius), min(h, ys.max() + radius + 1)
    x0, x1 = max(0, xs.min() - radius), min(w, xs.max() + radius + 1)
    out = m[y0:y1, x0:x1].copy()
    for step in range(radius):
        out = _step(out, step % 2 == 0)
    full = np.zeros_like(m)
    full[y0:y1, x0:x1] = out
    return full


def reconstruct(region: np.ndarray, seed: np.ndarray, *, step: int = 2, max_steps: int = 4000) -> np.ndarray:
    """The parts of `region` connected to `seed` (geodesic reconstruction).

    Grows the seed inside the region `step` pixels at a time until it stops changing, so gaps in the
    region narrower than about `step` pixels are bridged. Bool result.
    """
    region = np.asarray(region) >= 0.5
    kept = region & (np.asarray(seed) >= 0.5)
    if not kept.any():
        return kept
    for _ in range(max_steps):
        grown = (dilate(kept, step) >= 0.5) & region
        if np.array_equal(grown, kept):
            break
        kept = grown
    return kept


def nearer_zone(this: np.ndarray, others: np.ndarray, radius: int) -> np.ndarray:
    """Pixels within `radius` of `this` that are strictly nearer to `this` than to `others`.

    Both grow one (octagonal) step at a time and a pixel belongs to whichever reaches it first, so a
    neighbouring object's surroundings are never claimed. Bool result.
    """
    mine = np.asarray(this) >= 0.5
    theirs = (np.asarray(others) >= 0.5) & ~mine
    if not theirs.any():
        return dilate_round(mine, radius)
    for step in range(max(0, radius)):
        taken = mine | theirs
        diagonal = step % 2 == 0
        new_mine = _step(mine, diagonal) & ~taken
        new_theirs = _step(theirs, diagonal) & ~taken
        mine = mine | (new_mine & ~new_theirs)
        theirs = theirs | new_theirs
    return mine


def components(mask: np.ndarray) -> list[np.ndarray]:
    """Separate blobs of a mask (8-connected), as bool masks the size of `mask`, largest first.

    Pure NumPy: labels spread to their neighbours until nothing changes, inside the mask's box only,
    so it is quick for the few small blobs a cleanup mask has.
    """
    fg = np.asarray(mask) >= 0.5
    ys, xs = np.nonzero(fg)
    if ys.size == 0:
        return []
    y0, y1, x0, x1 = ys.min(), ys.max() + 1, xs.min(), xs.max() + 1
    sub = fg[y0:y1, x0:x1]
    lab = np.where(sub, np.arange(1, sub.size + 1).reshape(sub.shape), 0)
    while True:
        p = np.pad(lab, 1)
        grown = lab.copy()
        for dy in (-1, 0, 1):
            for dx in (-1, 0, 1):
                if dy or dx:
                    np.maximum(grown, p[1 + dy : 1 + dy + sub.shape[0], 1 + dx : 1 + dx + sub.shape[1]], out=grown)
        grown = np.where(sub, grown, 0)
        if np.array_equal(grown, lab):
            break
        lab = grown
    out = []
    for value in np.unique(lab[sub]):
        full = np.zeros(fg.shape, bool)
        full[y0:y1, x0:x1] = lab == value
        out.append(full)
    return sorted(out, key=lambda m: -int(m.sum()))


def bounding_box(masks: list[np.ndarray] | np.ndarray, threshold: float = 0.5) -> Box:
    """Box around every pixel above `threshold` in any of the masks. Empty Box if there are none."""
    stack = np.asarray(masks)
    if stack.ndim == 2:
        stack = stack[None]
    hit = (stack >= threshold).any(axis=0)
    ys, xs = np.nonzero(hit)
    if ys.size == 0:
        return Box(0, 0, 0, 0)
    return Box(int(xs.min()), int(ys.min()), int(xs.max()) + 1, int(ys.max()) + 1)


def crop_box(box: Box, width: int, height: int, *, padding: float = 0.5, multiple: int = 32, minimum: int = 256) -> Box:
    """Grow `box` by `padding` (fraction of its size) for context, round up to `multiple`, clamp to the frame.

    Video models want sizes divisible by 32 and enough surrounding plate to know what the background
    looks like. The result is at most the frame size and keeps the object centred where it can.
    """
    if box.empty:
        raise ValueError("The object's mask is empty on every frame, so there is nothing to crop around.")
    cx, cy = (box.x0 + box.x1) / 2, (box.y0 + box.y1) / 2
    want_w = max(minimum, box.width * (1 + 2 * padding))
    want_h = max(minimum, box.height * (1 + 2 * padding))

    def _fit(want: float, limit: int) -> int:
        size = int(np.ceil(want / multiple) * multiple)
        if size > limit:
            size = (limit // multiple) * multiple or limit
        return size

    w, h = _fit(want_w, width), _fit(want_h, height)
    x0 = int(round(cx - w / 2))
    y0 = int(round(cy - h / 2))
    x0 = min(max(0, x0), width - w)
    y0 = min(max(0, y0), height - h)
    return Box(x0, y0, x0 + w, y0 + h)


def crop(image: np.ndarray, box: Box) -> np.ndarray:
    return np.ascontiguousarray(image[box.slices()])


def paste(full: np.ndarray, patch: np.ndarray, box: Box) -> np.ndarray:
    """Copy of `full` with `patch` written into `box`."""
    out = np.array(full, copy=True)
    out[box.slices()] = patch
    return out


def hero_frame(masks: list[np.ndarray] | np.ndarray, threshold: float = 0.5, *, min_share: float = 0.25,
               edge: int = 2) -> int:
    """Index of the frame to make the look still from: the FIRST frame where the object is fully in view.

    Fully in view = its mask stays clear of the frame edge (by `edge` px) and covers at least
    `min_share` of its biggest area in the shot (so a half-hidden or half-found object isn't used).
    Usually that is the first frame. An object that never leaves the edge uses its first big-enough
    frame; an empty stack uses the middle frame. The crop around the object keeps the still sharp,
    so the biggest frame isn't needed, and an early keyframe avoids a jitter mid-shot.
    """
    stack = np.asarray(masks) >= threshold
    n = len(stack)
    areas = stack.reshape(n, -1).sum(axis=1)
    if not areas.any():
        return n // 2
    big = areas >= min_share * areas.max()
    e = max(int(edge), 1)
    clear = ~(stack[:, :e, :].any(axis=(1, 2)) | stack[:, -e:, :].any(axis=(1, 2))
              | stack[:, :, :e].any(axis=(1, 2)) | stack[:, :, -e:].any(axis=(1, 2)))
    for pick in (big & clear, big):
        if pick.any():
            return int(np.argmax(pick))
    return int(np.argmax(areas))


def element_rgba(patch_rgb: np.ndarray, matte: np.ndarray, *, premultiply: bool = False) -> np.ndarray:
    """RGBA cleanup element: alpha is the matte; RGB is the whole clean patch (unpremultiplied, the
    default, so an artist can re-matte it) or the patch times the matte (premultiply=True)."""
    matte = np.clip(np.asarray(matte, dtype=np.float32), 0.0, 1.0)
    rgba = np.empty((*matte.shape, 4), dtype=np.float32)
    rgba[..., :3] = np.asarray(patch_rgb, dtype=np.float32)[..., :3]
    if premultiply:
        rgba[..., :3] *= matte[..., None]
    rgba[..., 3] = matte
    return rgba
