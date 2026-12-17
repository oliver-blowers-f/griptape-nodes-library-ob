"""Technical checks on a finished comp (numpy and OpenEXR, no engine, no model).

    check(comp, ...) -> [{"name", "ok", "said", "frames"}]

`ok` is True, False (a fault), or None (couldn't be checked, or only worth a look). `frames` are the ones to look at.
"""

from __future__ import annotations

import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import numpy as np

from ob_tools.core.finish import grain_level
from ob_tools.core.recomp import read_exr, rgb
from ob_tools.core.reference import frames_on_disk

ACESCG = (0.713, 0.293, 0.165, 0.830, 0.128, 0.044, 0.32168, 0.33767)
JUMP = 0.25  # stops between neighbouring frames, when that is also far from how this shot moves
CLIPPED = 0.005  # share of a frame at its own brightest value


@dataclass
class Frame:
    number: int
    size: tuple[int, int] = (0, 0)
    error: str = ""
    bad: int = 0  # NaN or infinite values
    mean: float = 0.0
    spread: float = 0.0
    clipped: float = 0.0
    grain: float = -1.0  # mean |grain| against the mean level; -1: the comp has no GRAIN layer
    small: np.ndarray | None = None
    primaries: tuple[float, ...] = ()


def measure(number: int, path: str) -> Frame:
    try:
        header, channels, _ = read_exr(path)
        image = rgb(channels)
    except Exception as e:  # noqa: BLE001 - any frame that can't be read is a finding
        return Frame(number, error=str(e).splitlines()[0][:120])
    f = Frame(number, (image.shape[1], image.shape[0]), bad=int((~np.isfinite(image)).sum()))
    image = np.nan_to_num(image, nan=0.0, posinf=0.0, neginf=0.0)
    f.mean, f.spread = float(image.mean()), float(image.std())
    top = float(image.max())
    f.clipped = float((image.max(-1) >= top * 0.9999).mean()) if top > 0 else 0.0
    clean = image
    if "GRAIN.R" in channels:
        clean = image - np.dstack([np.asarray(channels[f"GRAIN.{c}"], np.float32) for c in "RGB"])
        f.grain = grain_level(image, clean)
    step = max(1, image.shape[1] // 160)
    f.small = clean[::step, ::step].astype(np.float32)
    f.primaries = tuple(float(x) for x in np.ravel(header["chromaticities"])) if "chromaticities" in header else ()
    return f


def _list(numbers: list[int], most: int = 8) -> str:
    return ", ".join(map(str, numbers[:most])) + (f" and {len(numbers) - most} more" if len(numbers) > most else "")


def _row(name: str, ok: bool | None, said: str, frames: list[int] | None = None) -> dict[str, Any]:
    return {"name": name, "ok": ok, "said": said, "frames": list(frames or [])}


def jumps(means: list[float]) -> list[int]:
    """Where brightness jumps between two frames far more than the shot's own movement does."""
    steps = np.abs(np.diff(np.log2(np.maximum(np.asarray(means, np.float64), 1e-5))))
    if not len(steps):
        return []
    usual = float(np.median(steps))
    return [i + 1 for i, s in enumerate(steps) if s > JUMP and s > 6 * max(usual, 1e-3)]


def plate_grain(plate: str, clean: str) -> float | None:
    a, b = ({n: str(p) for n, p in frames_on_disk(x)} if x else {} for x in (plate, clean))
    both = sorted(set(a) & set(b))
    if not both:
        return None
    return float(np.median([grain_level(rgb(read_exr(a[n])[1]), rgb(read_exr(b[n])[1])) for n in {both[0], both[len(both) // 2], both[-1]}]))


def script_files(nk: Path) -> list[str]:
    """The files a Nuke script reads (its Write nodes don't count)."""
    out = []
    for kind, body in re.findall(r"^\s*(\w+) \{\n(.*?)^\s*\}", nk.read_text(errors="replace"), re.M | re.S):
        if kind != "Write":
            out += [a or b for a, b in re.findall(r"^\s*(?:file|vfield_file) (?:\"([^\"]+)\"|(\S+))", body, re.M)]
    return [os.path.normpath(nk.parent / x) if not os.path.isabs(x) else x for x in out]


def check(comp: str, *, length: int = 0, size: tuple[int, int] | None = None, plate: str = "", clean: str = "",  # noqa: PLR0913
          grain: str = "medium", scripts: list[Path] | None = None, local: Callable[[str], str] = str, threads: int = 4) -> list[dict[str, Any]]:
    files = [(n, p) for n, p in frames_on_disk(comp) if n is not None]
    if not files:
        return [_row("Frames", False, f"no frames found: {comp}")]
    with ThreadPoolExecutor(threads) as pool:
        frames = list(pool.map(lambda f: measure(f[0], str(f[1])), files))
    numbers, rows = [f.number for f in frames], []
    gaps = sorted(set(range(numbers[0], numbers[-1] + 1)) - set(numbers))
    if gaps:
        rows.append(_row("Frames", False, f"frames are missing: {_list(gaps)}", gaps))
    else:
        wrong = length and len(numbers) != length
        rows.append(_row("Frames", not wrong, f"{len(numbers)} frames, {numbers[0]}-{numbers[-1]}" + (f", but the shot needs {length}" if wrong else "")))
    if broken := [f for f in frames if f.error]:
        rows.append(_row("Readable", False, f"can't be read: {_list([f.number for f in broken])} ({broken[0].error})", [f.number for f in broken]))
    good = [f for f in frames if not f.error]
    if not good:
        return rows
    sizes = {f.size for f in good}
    want = size or good[0].size
    off = [f.number for f in good if f.size != tuple(want)]
    rows.append(_row("Resolution", not off, f"{want[0]}x{want[1]}" if not off else
                     f"should be {want[0]}x{want[1]}, found {', '.join(f'{w}x{h}' for w, h in sorted(sizes))}", off))
    nan = [f.number for f in good if f.bad]
    rows.append(_row("Broken pixels", not nan, "none" if not nan else f"NaN or infinite values in {_list(nan)}", nan))
    empty = [f.number for f in good if f.mean < 1e-4 or f.spread < 1e-5]
    rows.append(_row("Black or empty frames", not empty, "none" if not empty else _list(empty), empty))
    clipped = [f.number for f in good if f.clipped > CLIPPED and f.number not in empty]
    rows.append(_row("Highlights", not clipped, "not clipped" if not clipped else
                     f"flat, clipped highlights (up to {100 * max(f.clipped for f in good):.1f}% of the picture) in {_list(clipped)}", clipped))
    jump = [good[i].number for i in jumps([f.mean for f in good]) if good[i].number not in empty and good[i - 1].number not in empty]
    rows.append(_row("Flicker and jumps", not jump, "none" if not jump else f"brightness jumps at {_list(jump)}", jump))
    moves = [float(np.abs(a.small - b.small).mean()) if a.small.shape == b.small.shape else 1.0 for a, b in zip(good, good[1:])]
    if all(f.grain >= 0 for f in good) and moves and max(moves) > 1e-4:
        held = [b.number for m, b in zip(moves, good[1:], strict=True) if m < 1e-6]
        rows.append(_row("Held frames", None if held else True, "none" if not held else f"the picture stands still at {_list(held)}", held))
    mine, theirs = [f.grain for f in good if f.grain >= 0], plate_grain(plate, clean)
    amount = {"none": 0.0, "light": 0.6, "heavy": 1.6}.get(grain, 1.0)
    if not mine or theirs is None or not amount:
        rows.append(_row("Grain", None, "not measured: " + ("no grain was asked for" if not amount else "the comp has no GRAIN layer" if not mine else "no plate to compare with")))
    else:
        ratio = float(np.median(mine)) / max(theirs * amount, 1e-6)
        rows.append(_row("Grain", 0.5 <= ratio <= 2.0, f"{ratio:.1f} times the {'amount asked for' if amount != 1 else 'plate'}"))  # noqa: PLR2004
    tagged = [f.number for f in good if f.primaries and np.allclose(f.primaries, ACESCG, atol=0.002)]
    rows.append(_row("Colourspace", True, "ACEScg") if len(tagged) == len(good) else
                _row("Colourspace", False, "not marked as ACEScg", [f.number for f in good if f.number not in tagged]))
    if scripts:
        gone = [f"{nk.name}: {x}" for nk in scripts for x in script_files(nk) if not frames_on_disk(local(x))]
        rows.append(_row("Nuke script", not gone, "every file it reads is there" if not gone else f"files not found: {'; '.join(gone[:3])}"))
    else:
        rows.append(_row("Nuke script", None, "there is none beside the frames"))
    return rows
