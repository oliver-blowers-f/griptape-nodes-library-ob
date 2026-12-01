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


def feather(mask: np.ndarray, radius: int) -> np.ndarray:
    """Soften a mask's edge over about `radius` pixels (three box blurs, close to a Gaussian)."""
    out = np.asarray(mask, dtype=np.float32)
    if radius <= 0:
        return out.copy()
    r = max(1, radius // 3)
    area = float((2 * r + 1) ** 2)
    for _ in range(3):
        out = (_box_sum(out, r) / area).astype(np.float32)
    return np.clip(out, 0.0, 1.0)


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


def hero_frame(masks: list[np.ndarray] | np.ndarray, threshold: float = 0.5) -> int:
    """Index of the frame where the object covers the most pixels (most to paint, best to anchor)."""
    stack = np.asarray(masks)
    areas = (stack >= threshold).reshape(len(stack), -1).sum(axis=1)
    return int(np.argmax(areas)) if areas.any() else len(stack) // 2


def element_rgba(patch_rgb: np.ndarray, matte: np.ndarray) -> np.ndarray:
    """Premultiplied RGBA cleanup element: the clean patch where the matte is, transparent elsewhere."""
    matte = np.clip(np.asarray(matte, dtype=np.float32), 0.0, 1.0)
    rgba = np.empty((*matte.shape, 4), dtype=np.float32)
    rgba[..., :3] = np.asarray(patch_rgb, dtype=np.float32)[..., :3] * matte[..., None]
    rgba[..., 3] = matte
    return rgba
