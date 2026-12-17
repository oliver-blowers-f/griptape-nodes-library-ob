"""Finish a full-frame picture (a generated or re-worked shot) in comp: HDR, lens, delivery size and grain (numpy, no engine).

LTX SDR to HDR takes a limited number of frames, so a longer shot goes through in two parts that overlap. Each part
is brought to the source's own mid-tone level first (a model run picks its own), then the overlap is blended, so
there is no step at the join. Highlights above the source, which is what HDR adds, are left alone. Frame numbers,
metadata come from the source. Then the picture goes back through the plate's lens (`stmap`, for a shot made on the undistorted
plate), loses any overscan, and is brought to the delivery size. Grain goes on last, new for every frame: the grain of a real plate
(`GrainPlate`, measured as plate minus denoised plate and scattered, see regrain.py) or, without one, a made-up film grain.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

import numpy as np

from ob_tools.core.paths import frame_path
from ob_tools.core import regrain as rg
from ob_tools.core.recomp import Redistort, _write, read_exr, rgb
from ob_tools.core.reference import frames_on_disk

# LTX SDR to HDR input limits: (long side, short side, frames), docs.ltx.io, 2026-12-15. All are 8n + 1 frames.
HDR_TIERS = ((1920, 1080, 273), (2560, 1440, 193), (3840, 2160, 65))
OVERLAP = 9
GRAIN = {"none": 0.0, "light": 0.035, "medium": 0.07, "heavy": 0.13}  # standard deviation, as a part of the pixel's value
PLATE_GRAIN = {"none": 0.0, "light": 0.6, "medium": 1.0, "heavy": 1.6}  # times the plate's own grain
MIN_GRAIN = 0.004  # mean |grain| against the mean level; the studio's plates have 0.04 to 0.08, a generated clip next to nothing
_TOE = 0.002  # a little grain in pure black too
LUMA = np.array([0.2722, 0.6741, 0.0537], np.float32)  # ACEScg


class FinishError(ValueError):
    """Frames or parts that don't line up."""


def frame_limit(width: int, height: int) -> int:
    for long, short, frames in HDR_TIERS:
        if max(width, height) <= long and min(width, height) <= short:
            return frames
    raise FinishError(f"{width}x{height} is larger than LTX HDR takes (4K).")


def padded(n: int) -> int:
    """The clip length LTX works in: 8n + 1 frames."""
    return (n + 6) // 8 * 8 + 1


def parts(n: int, limit: int) -> list[tuple[int, int]]:
    """[start, end) of each part of an n-frame shot: one, or two equal ones that overlap."""
    if n <= limit:
        return [(0, n)]
    size = padded((n + OVERLAP + 1) // 2)
    if size > limit:
        raise FinishError(f"{n} frames is too long for two HDR runs of {limit} frames.")
    return [(0, size), (n - size, n)]


def level(source: np.ndarray, image: np.ndarray) -> np.ndarray:
    """log2 gain per channel that puts image's mid tones where the source has them."""
    y = source @ LUMA
    lo, hi = np.percentile(y, (20, 70))
    pick = (y >= lo) & (y <= hi)
    return np.array([np.median(np.log2(np.maximum(source[pick, c], 1e-4))) - np.median(np.log2(np.maximum(image[pick, c], 1e-4)))
                     for c in range(3)], np.float32)


def resize(image: np.ndarray, width: int, height: int) -> np.ndarray:
    if image.shape[:2] == (height, width):
        return image
    from PIL import Image  # noqa: PLC0415

    out = [np.asarray(Image.fromarray(image[..., c]).resize((width, height), Image.Resampling.BICUBIC)) for c in range(3)]
    return np.maximum(np.stack(out, -1), min(0.0, float(image.min()))).astype(np.float32)


def grain(image: np.ndarray, frame: int, amount: str) -> np.ndarray:
    """Soft grain about a pixel and a half wide, mostly the same in all channels, in step with brightness."""
    if not GRAIN[amount]:
        return image
    rng = np.random.default_rng(frame)
    h, w = image.shape[:2]

    def field() -> np.ndarray:
        g = rng.standard_normal((h + 2, w + 2), np.float32)
        g = g[:-2] + 2 * g[1:-1] + g[2:]
        g = g[:, :-2] + 2 * g[:, 1:-1] + g[:, 2:]
        return g / 6.0  # unit standard deviation: the kernel's weights squared add up to 36

    shared = field()
    noise = np.stack([0.85 * shared + 0.527 * field() for _ in range(3)], -1)
    return image + GRAIN[amount] * noise * (np.maximum(image, 0.0) + _TOE)


@dataclass
class GrainPlate:
    """The grain of a real plate, ready to lay over any picture of any length."""

    response: rg.Response
    sample: np.ndarray  # normalised grain of the sample frame
    box: tuple[int, int, int, int]
    level: float  # mean |grain| against the mean level
    said: str

    def over(self, image: np.ndarray, frame: int, amount: str) -> np.ndarray:
        if not PLATE_GRAIN[amount]:
            return np.zeros_like(image)
        return PLATE_GRAIN[amount] * rg.scatter(self.sample, self.box, image.shape[:2], frame) * (self.response(image) / rg.TARGET)


def grain_level(plate: np.ndarray, clean: np.ndarray) -> float:
    return float(np.abs(plate - clean).mean() / max(float(np.abs(clean).mean()), 1e-6))


def grain_plate(plate: str, clean: str) -> GrainPlate:
    """Measure a plate's grain. Raises FinishError when there is none worth using."""
    on_disk, degrained = ({n: str(p) for n, p in frames_on_disk(x)} for x in (plate, clean))
    numbers = sorted(n for n in on_disk if n in degrained)
    if not numbers:
        raise FinishError(f"{plate} and its denoised version share no frames.")
    picks = [numbers[i] for i in rg.sample_frames(len(numbers), 5)]
    plates, cleans = ([rgb(read_exr(d[n])[1]) for n in picks] for d in (on_disk, degrained))
    level_ = float(np.median([grain_level(p, d) for p, d in zip(plates, cleans, strict=True)]))
    if level_ < MIN_GRAIN:
        raise FinishError(f"{Path(plate).name} has next to no grain ({100 * level_:.2f}%).")
    try:
        response = rg.analyse(plates, cleans)
        box, number, _ = rg.find_sample_box(cleans, [np.zeros(d.shape[:2], np.float32) for d in cleans], picks)
    except rg.RegrainError as e:
        raise FinishError(str(e)) from e
    k = picks.index(number)
    return GrainPlate(response, rg.normalise(plates[k] - cleans[k], cleans[k], response), box, level_,
                      f"grain of {Path(plate).name} ({100 * level_:.1f}%), sampled at frame {number}")


def to_display(image: np.ndarray, header: dict) -> np.ndarray:
    """The picture without its overscan."""
    (x0, y0), (x1, y1) = header["displayWindow"]
    ox, oy = (int(v) for v in header["dataWindow"][0])
    left, top, w, h = int(x0) - ox, int(y0) - oy, int(x1) - int(x0) + 1, int(y1) - int(y0) + 1
    if left < 0 or top < 0 or top + h > image.shape[0] or left + w > image.shape[1]:
        raise FinishError("The picture doesn't cover its own frame, so the overscan can't be cut off.")
    return image[top:top + h, left:left + w]


@dataclass
class Result:
    output_pattern: str
    frames: int
    ranges: list[tuple[int, int]]
    gains: list[list[float]]  # stops per channel, per part
    also: str = ""

    def describe(self) -> str:
        said = "; ".join(f"part {i + 1}: {' '.join(f'{g:+.2f}' for g in gain)} stops" for i, gain in enumerate(self.gains))
        return f"{self.frames} frames, {len(self.gains)} HDR part(s)" + (f", level match {said}" if said else "") + (f"; {self.also}" if self.also else "")


def run(source: str, hdr: list[str], output: str, amount: str = "light", limit: int | None = None, threads: int = 6, *,  # noqa: PLR0913
        stmap: str = "", size: tuple[int, int] | None = None, plate: str = "", clean: str = "", comp: bool = False) -> Result:
    """Write the finished frames. `hdr` holds each part's EXR pattern, in order; none means no HDR. With `comp` the result is
    the delivery picture: through the lens (`stmap`), without overscan, at `size`; else it keeps the source's own frame.
    `plate` and `clean` (its denoised version) give the grain."""
    if amount not in GRAIN:
        raise FinishError(f"grain must be one of: {', '.join(GRAIN)}")
    frames = frames_on_disk(source)
    if not frames:
        raise FinishError(f"No frames on disk for {source}")
    ranges: list[tuple[int, int]] = []
    files: list[list[Path]] = []
    if hdr:
        files = [[p for _, p in frames_on_disk(h)] for h in hdr]
        if not files[0]:
            raise FinishError(f"No frames on disk for {hdr[0]}")
        if limit is None:
            h, w = rgb(read_exr(str(files[0][0]))[1]).shape[:2]
            limit = frame_limit(w, h)
        ranges = parts(len(frames), limit)
        if len(ranges) != len(hdr):
            raise FinishError(f"{len(frames)} frames need {len(ranges)} HDR part(s), but {len(hdr)} came in.")
        for (a, b), got, name in zip(ranges, files, hdr, strict=True):
            if len(got) < b - a:
                raise FinishError(f"{name} has {len(got)} frames, {b - a} were expected.")

    redistort = Redistort(stmap) if stmap else None
    from_plate = grain_plate(plate, clean) if plate and amount != "none" else None

    def deliver(image: np.ndarray, header: dict, origin: tuple[int, int]) -> tuple[np.ndarray, dict]:
        if not comp:
            return image, header
        image = redistort(image, origin) if redistort else to_display(image, header)
        if size:
            image = resize(image, *size)
        h, w = image.shape[:2]
        window = (np.array([0, 0], np.int32), np.array([w - 1, h - 1], np.int32))
        return image, {**header, "dataWindow": window, "displayWindow": window}

    def part(k: int, i: int, shape: tuple[int, int]) -> np.ndarray:
        image = np.nan_to_num(rgb(read_exr(str(files[k][i - ranges[k][0]]))[1]), nan=0.0, posinf=65504.0, neginf=0.0)
        return resize(image, shape[1], shape[0])

    gains = []
    for k, (a, b) in enumerate(ranges):
        found = []
        for i in sorted({a, (3 * a + b) // 4, (a + b) // 2, (a + 3 * b) // 4, b - 1}):
            src = rgb(read_exr(str(frames[i][1]))[1])
            found.append(level(src, part(k, i, src.shape[:2])))
        gains.append(np.median(found, axis=0))

    def one(i: int) -> None:
        number, path = frames[i]
        header, channels, origin = read_exr(str(path))
        src = rgb(channels)
        if comp and "GRAIN.R" in channels:  # an earlier comp: its own grain comes off first, so grain never piles up
            src = src - np.dstack([np.asarray(channels[f"GRAIN.{c}"], np.float32) for c in "RGB"])
        if ranges:
            weights = [1.0] * len(ranges)
            if len(ranges) == 2:  # noqa: PLR2004
                first, last = ranges[1][0], ranges[0][1]
                t = float(np.clip((i - first + 1) / (last - first + 1), 0.0, 1.0))
                weights = [1 - t * t * (3 - 2 * t), t * t * (3 - 2 * t)]
            image = sum(w * part(k, i, src.shape[:2]) * np.exp2(gains[k]) for k, w in enumerate(weights) if w > 0)
        else:
            image = src
        image, header = deliver(np.asarray(image, np.float32), header, origin)
        seed = number if number is not None else i
        added = from_plate.over(image, seed, amount) if from_plate else grain(image, seed, amount) - image
        image = image + added
        layers = {f"GRAIN.{c}": added[..., k] for k, c in enumerate("RGB")} if comp else {}
        note = {"prepbuddy/finish": f"{'LTX SDR to HDR in ' + str(len(ranges)) + ' part(s); ' if ranges else ''}{'redistorted; ' if stmap else ''}grain {amount}{' from ' + Path(plate).name if from_plate else ''}", "prepbuddy/finishSource": str(path)}
        _write(Path(frame_path(output, number if number is not None else i)), {**header, **note},
               {**{c: np.clip(image[..., k], -65504.0, 65504.0) for k, c in enumerate("RGB")}, **layers}, "HALF")

    with ThreadPoolExecutor(threads) as pool:
        list(pool.map(one, range(len(frames))))
    also = "; ".join(x for x in ("back through the plate's lens" if stmap else "", from_plate.said if from_plate else "") if x)
    return Result(output, len(frames), ranges, [[float(x) for x in g] for g in gains], also)
