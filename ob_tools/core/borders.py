"""Black borders a video model drew itself: rounded corners and dark lines along the edge, as on an old film frame.

`measure` finds them, `crop` enlarges the whole picture just enough to push them out. Only for pictures made from nothing: an edit of a
plate has to stay exactly on the plate (and an undistorted plate has black edges of its own).

    python -m ob_tools.core.borders <frames.####.exr> [--crop]      prints BORDERS_RESULT {...}
"""

from __future__ import annotations

import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import numpy as np

from ob_tools.core.recomp import _write, read_exr
from ob_tools.core.reference import frames_on_disk

DEEPEST = 0.03  # of the width or height per side: anything deeper is more likely the picture itself
BLACK, DARK = 0.15, 0.85  # against the picture just inside: what starts a border, and what still belongs to it
LIT = 0.01  # linear light: a night shot that is black inside as well has no border to find
SAFETY = 2  # pixels more than was found
SAMPLES = 24


def _light(path: Path) -> np.ndarray:
    channels = read_exr(str(path))[1]
    return np.nan_to_num(np.max([np.asarray(channels[c], np.float32) for c in "RGB"], axis=0), nan=0.0, posinf=65504.0, neginf=0.0)


def _depth(light: np.ndarray) -> int:
    """How many pixels of a line that runs inwards from the edge are border: 0 unless it starts black and the picture inside is lit."""
    inside = float(np.median(light[len(light) // 2:]))
    if inside < LIT or light[0] > BLACK * inside:
        return 0
    return int(np.argmax(light >= DARK * inside)) if (light >= DARK * inside).any() else len(light)


def measure(pattern: str, samples: int = SAMPLES) -> float:
    """The border as a fraction of the picture on each side, 0.0 when there is none."""
    files = [p for _, p in frames_on_disk(pattern)]
    if not files:
        raise ValueError(f"no frames on disk for {pattern}")
    picks = [files[i] for i in sorted({round(x) for x in np.linspace(0, len(files) - 1, min(samples, len(files)))})]
    with ThreadPoolExecutor(6) as pool:
        still = np.median(np.stack(list(pool.map(_light, picks))), axis=0)  # what moves averages out, a border stays
    h, w = still.shape
    found = 0.0
    for turned, size in ((still, h), (still[::-1], h), (still.T, w), (still.T[::-1], w)):
        n, a = max(8, round(2 * DEEPEST * size)), turned.shape[1] // 10
        found = max(found, _depth(np.median(turned[:n, a:-a], axis=1)) / size)
    steps = np.arange(max(8, round(2 * DEEPEST * w)))
    rows, corners = np.minimum(np.round(steps * h / w).astype(int), h - 1), []
    for turned in (still, still[::-1], still[:, ::-1], still[::-1, ::-1]):
        corners.append(_depth(turned[rows, steps]) / w)
    if sum(c > 0 for c in corners) >= 3:  # noqa: PLR2004 - one dark corner is a thing in the picture
        found = max(found, *corners)
    return found + SAFETY / h if found else 0.0


def crop(pattern: str, inset: float, threads: int = 6) -> None:
    """Enlarge every frame so that `inset` of each side falls outside. Same size, names and header."""
    from PIL import Image  # noqa: PLC0415

    def one(path: Path) -> None:
        header, channels, _ = read_exr(str(path))
        out = {}
        for name, data in channels.items():
            a = np.clip(np.nan_to_num(np.asarray(data, np.float32), nan=0.0, posinf=65504.0, neginf=0.0), -65504.0, 65504.0)
            h, w = a.shape
            big = np.asarray(Image.fromarray(a).resize((w, h), Image.Resampling.BICUBIC, box=(inset * w, inset * h, w - inset * w, h - inset * h)))
            out[name] = np.clip(big, a.min(), a.max())
        part = path.with_name(f".{path.name}.part.exr")
        _write(part, {**header, "prepbuddy/borders": f"enlarged {1 / (1 - 2 * inset):.4f}x to remove a black border"}, out, "HALF")
        part.replace(path)

    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(one, [p for _, p in frames_on_disk(pattern)]))


def clean(pattern: str, fix: bool = True) -> dict:
    """{"found": inset, "said": one line for the note or ""}. A border that is too deep, or comes back, is only told."""
    inset = measure(pattern)
    if not inset:
        return {"found": 0.0, "said": ""}
    if not fix or inset > DEEPEST:
        return {"found": inset, "said": f"CHECK THE EDGES: the video model drew a black border of about {inset:.1%} on each side."}
    crop(pattern, inset)
    left = measure(pattern)
    return {"found": inset, "left": left, "said": f"The video model drew a thin black border. The picture was enlarged {1 / (1 - 2 * inset) - 1:.1%} to remove it."
            + (" CHECK THE EDGES: some of it is still there." if left else "")}


if __name__ == "__main__":
    print("BORDERS_RESULT " + json.dumps(clean(sys.argv[1], "--crop" in sys.argv[2:])))
