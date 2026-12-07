"""Compositing: the prep elements back onto the plate, through the lens, with the grain put back.

Every CS Studio EXR (cleanup, object replacement) carries its sources in each frame's header:

    prepbuddy/source          the plate the elements were made on (usually the Lens output)
    prepbuddy/lensSource      what the Lens task undistorted (the Denoise output)
    prepbuddy/denoiseSource   what the Denoise task cleaned (the original plate)

so one element EXR is enough to find the denoised plate, the original plate and the Lens task's
redistort STMap (`<lens output stem>_redistort_stmap.exr`, next to the Lens output).

`build_comp`: per frame, each element layer (unpremultiplied RGBA, in the undistorted overscan
space) is premultiplied and merged over the others (first EXR first, its layers in their order),
redistorted with the STMap, and merged over the denoised plate. `regrain_sequence` (see
ob_tools.core.regrain) then puts the original plate's grain back and writes the final EXR:

    R G B A          the final comp (A = 1)
    PLATE.R/G/B      the original plate
    GRAIN.R/G/B      the grain that was added
    REGRAIN.mask     where the comp changed the plate (scattered grain there)
    <name>.R/G/B/A   each element, redistorted (unpremultiplied, as in the prep EXRs)
"""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path

import numpy as np
import OpenEXR

from ob_tools.core import regrain as rg
from ob_tools.core.cleanup.combine import ELEMENTS_ATTR, PREMULT_ATTR, element_names
from ob_tools.core.paths import frame_path
from ob_tools.core.reference import frames_on_disk

SOURCE, LENS_SOURCE, DENOISE_SOURCE = "prepbuddy/source", "prepbuddy/lensSource", "prepbuddy/denoiseSource"
STMAP_SUFFIX = "_redistort_stmap.exr"
_FRAME_PART = re.compile(r"[._]?(#+|%0\d+d|@+|\d+)(\.[A-Za-z0-9]+)$")  # as the Lens node names its STMaps
_WRITER_OWNED = {"channels", "chunkCount", "compression", "lineOrder", "tiles", "type", "version", "name", "view"}


class CompError(ValueError):
    """Something the artist has to fix: no element EXR, sources missing on disk, frames that don't line up."""


@dataclass
class FrameSources:
    number: int
    elements: list[str]  # one frame of each element EXR
    plate: str  # the original plate frame
    degrained: str  # the denoised plate frame ("" when the shot wasn't denoised)
    stmap: str = ""  # the redistort STMap ("" when there was no Lens step)


@dataclass
class Plan:
    frames: list[FrameSources]
    layers: list[tuple[str, int, str]] = field(default_factory=list)  # (output layer, element EXR index, its layer)

    @property
    def stmap(self) -> str:
        return self.frames[0].stmap if self.frames else ""


def _header(path: str) -> dict:
    return OpenEXR.File(str(path), header_only=True).header()


def _stmap_for(lens_frame: str) -> str:
    """The redistort STMap the Lens task wrote next to its output, or ''."""
    p = Path(lens_frame)
    m = _FRAME_PART.search(p.name)
    stem = p.name[: m.start()] if m else p.stem
    candidate = p.parent / f"{stem}{STMAP_SUFFIX}"
    return str(candidate) if candidate.is_file() else ""


def plan(element_patterns: list[str]) -> Plan:
    """Frames and sources for the comp. Frames are those the first element EXR has (and the others share)."""
    pats = [p for p in element_patterns if p]
    if not pats:
        raise CompError("No element EXR to comp. Connect a Cleanup or Object Replacement output.")
    on_disk = [dict(frames_on_disk(p)) for p in pats]
    for p, frames in zip(pats, on_disk, strict=True):
        if not frames:
            raise CompError(f"No frames found for {p}.")
    numbers = sorted(n for n in on_disk[0] if n is not None and all(n in f for f in on_disk[1:]))
    if not numbers:
        raise CompError("The element EXRs share no frame numbers: " + ", ".join(pats))
    out = Plan([])
    for n in numbers:
        paths = [str(f[n]) for f in on_disk]
        h = _header(paths[0])
        made_on = str(h.get(SOURCE, ""))
        lens_src = str(h.get(LENS_SOURCE, ""))
        plate = str(h.get(DENOISE_SOURCE, "")) or lens_src or made_on
        degrained = (lens_src or made_on) if h.get(DENOISE_SOURCE) else ""
        stmap = _stmap_for(made_on) if h.get(LENS_SOURCE) else ""
        for need, what in ((plate, "original plate"), (degrained, "denoised plate")):
            if need and not Path(need).is_file():
                raise CompError(f"Frame {n}: the {what} {need} is missing (it is named in {Path(paths[0]).name}).")
        if not plate:
            raise CompError(
                f"{Path(paths[0]).name} doesn't say which plate it was made on (no {SOURCE} in its header)."
            )
        if h.get(LENS_SOURCE) and not stmap:
            raise CompError(f"No redistort STMap next to the Lens output {made_on} (expected *{STMAP_SUFFIX}).")
        out.frames.append(FrameSources(n, paths, plate, degrained, stmap))
    seen: set[str] = set()
    for i, p in enumerate(out.frames[0].elements):
        for name in element_names(_header(p), _channel_names(p)):
            label = name if name not in seen else f"{name}_{i + 1}"
            seen.add(label)
            out.layers.append((label, i, name))
    if not out.layers:
        raise CompError("The element EXRs hold no element layers.")
    return out


def _channel_names(path: str) -> list[str]:
    return [c.name for c in _header(path).get("channels", [])]


def read_exr(path: str) -> tuple[dict, dict[str, np.ndarray], tuple[int, int]]:
    """(header, channels as float32, data window origin (x, y))."""
    f = OpenEXR.File(str(path), separate_channels=True)
    h = f.header()
    ch = {k: np.asarray(v.pixels, np.float32) for k, v in f.channels().items() if v.pixels.dtype != np.uint32}
    dw = h.get("dataWindow")
    origin = (int(dw[0][0]), int(dw[0][1])) if dw is not None else (0, 0)
    return h, ch, origin


def rgb(ch: dict[str, np.ndarray], layer: str = "") -> np.ndarray:
    pre = f"{layer}." if layer else ""
    names = [f"{pre}{c}" for c in "RGB"]
    if not all(n in ch for n in names):
        raise CompError(f"No {pre or ''}R/G/B channels.")
    return np.stack([ch[n] for n in names], axis=-1)


class Redistort:
    """Sample undistorted-space images into the plate's lens with the Lens task's STMap."""

    def __init__(self, stmap: str) -> None:
        h, ch, _ = read_exr(stmap)
        dw = h["displayWindow"]
        self.width, self.height = int(dw[1][0]) - int(dw[0][0]) + 1, int(dw[1][1]) - int(dw[0][1]) + 1
        s, t = ch["R"], ch["G"]
        self.valid = (s != 0) | (t != 0)
        self.px = s * self.width  # display-window pixel coords (corner origin, y down) in undistorted space
        self.py = (1.0 - t) * self.height

    def __call__(self, image: np.ndarray, origin: tuple[int, int]) -> np.ndarray:
        from ob_tools.core.lens import remap  # noqa: PLC0415 - torch, only when there is a lens

        out = remap(image, self.px - origin[0], self.py - origin[1])
        out[~self.valid] = 0.0
        return out


def comp_frame(
    fs: FrameSources, plan_: Plan, redistort: Redistort | None
) -> tuple[dict, np.ndarray, np.ndarray, dict[str, np.ndarray]]:
    """(plate header, comp RGB, comp alpha, redistorted unpremultiplied RGBA per layer) for one frame."""
    reads = [read_exr(p) for p in fs.elements]
    base_path = fs.degrained or fs.plate
    plate_h, plate_ch, _ = read_exr(base_path)
    base = rgb(plate_ch)
    acc = None
    layers: dict[str, np.ndarray] = {}
    for label, i, name in plan_.layers:
        h, ch, origin = reads[i]
        if f"{name}.A" not in ch:
            continue
        a = np.clip(ch[f"{name}.A"], 0.0, 1.0)[..., None]
        col = rgb(ch, name)
        pre = col if str(h.get(PREMULT_ATTR, "1")) != "0" else col * a
        rgba = np.concatenate([pre, a], axis=-1)
        if redistort is not None:
            rgba = redistort(rgba, origin)
            rgba[..., 3] = np.clip(rgba[..., 3], 0.0, 1.0)
        elif rgba.shape[:2] != base.shape[:2]:
            raise CompError(
                f"{Path(fs.elements[i]).name} is {rgba.shape[1]}x{rgba.shape[0]} but the plate is "
                f"{base.shape[1]}x{base.shape[0]}, and there is no Lens STMap to bring it back."
            )
        a2 = rgba[..., 3:4]
        acc = (
            rgba
            if acc is None
            else np.concatenate([rgba[..., :3] + acc[..., :3] * (1 - a2), a2 + acc[..., 3:] * (1 - a2)], -1)
        )
        un = np.where(a2 > 1e-6, rgba[..., :3] / np.maximum(a2, 1e-6), 0.0)
        layers[label] = np.concatenate([un, a2], axis=-1).astype(np.float32)
    if acc is None:
        return plate_h, base, np.zeros(base.shape[:2], np.float32), layers
    comp = acc[..., :3] + base * (1.0 - acc[..., 3:])
    return plate_h, comp.astype(np.float32), acc[..., 3].astype(np.float32), layers


@dataclass
class Result:
    output_pattern: str
    nuke_script: str
    frames: int
    notes: list[str]
    sample_box: tuple[int, int, int, int] | None = None
    sample_frame: int | None = None
    grain_box: str = ""  # as DasGrain's box knob: 'x y r t @ frame' (y up)


def parse_box(text: str) -> tuple[tuple[int, int, int, int], int | None] | None:
    """'grain box: 86 918 526 1304 @ 1037' (DasGrain's box knob: x y r t, y up; '@ frame' optional)."""
    m = re.search(
        r"grain\s*box\s*:?\s*(-?\d+)[\s,]+(-?\d+)[\s,]+(-?\d+)[\s,]+(-?\d+)(?:\s*@\s*(\d+))?", text or "", re.I
    )
    if not m:
        return None
    x, y, r, t = (int(m.group(i)) for i in range(1, 5))
    return (x, y, r, t), int(m.group(5)) if m.group(5) else None


def _write(path: Path, header: dict, channels: dict[str, np.ndarray], pixel_type: str) -> None:
    dtype = np.float16 if pixel_type == "HALF" else np.float32
    hdr = {k: v for k, v in header.items() if k not in _WRITER_OWNED}
    hdr["type"] = OpenEXR.scanlineimage
    hdr["compression"] = OpenEXR.ZIP_COMPRESSION
    path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File(hdr, {k: np.ascontiguousarray(v.astype(dtype)) for k, v in channels.items()}).write(str(path))


def run(  # noqa: PLR0913, PLR0915
    element_patterns: list[str],
    output_pattern: str,
    *,
    shot: str = "",
    box_override: str = "",
    cell_size: int = rg.CELL_SIZE,
    keep_plate: bool = True,
    pixel_type: str = "HALF",
    progress=None,  # noqa: ANN001 - callable(done, total, text) or None
) -> Result:
    """Comp every frame, regrain it and write the final EXR sequence and its Nuke script."""
    p = plan(element_patterns)
    redistort = Redistort(p.stmap) if p.stmap else None
    notes: list[str] = []
    n = len(p.frames)
    grain = all(f.degrained for f in p.frames)
    response, box, sample_frame, sample_grain = None, None, None, None
    if grain:
        picks = rg.sample_frames(n)
        plates, degr, masks, numbers = [], [], [], []
        for k, idx in enumerate(picks):
            fs = p.frames[idx]
            _, comp, _, _ = comp_frame(fs, p, redistort)
            d = rgb(read_exr(fs.degrained)[1])
            plates.append(rgb(read_exr(fs.plate)[1]))
            degr.append(d)
            masks.append(rg.change_mask(comp, d))
            numbers.append(fs.number)
            if progress:
                progress(k + 1, len(picks) + n, f"analysing grain, frame {fs.number}")
        steps = len(picks)
        response = rg.analyse(plates, degr, masks)
        notes.append(response.describe() + f" (from {len(picks)} frames)")
        height = degr[0].shape[0]
        override = parse_box(box_override)
        if override:
            (x, y, r, t), f_ = override
            box = (x, height - t, r, height - y)  # DasGrain's box is y-up
            sample_frame = f_ if f_ in [f.number for f in p.frames] else numbers[len(numbers) // 2]
            notes.append(f"grain sample box {x} {y} {r} {t} (Nuke) at frame {sample_frame}, from the task description")
        else:
            box, sample_frame, score = rg.find_sample_box(degr, masks, numbers)
            x0, y0, x1, y1 = box
            notes.append(
                f"grain sample box {x0} {height - y1} {x1} {height - y0} (Nuke, y up) at frame {sample_frame}, "
                f"picked automatically (flattest clean area; detail {score:.3f})"
            )
        sf = next(f for f in p.frames if f.number == sample_frame)
        sd = rgb(read_exr(sf.degrained)[1])
        sample_grain = rg.normalise(rgb(read_exr(sf.plate)[1]) - sd, sd, response)
        bw, bh = box[2] - box[0], box[3] - box[1]
        if min(bw, bh) < 3 * cell_size:
            raise CompError(f"The grain sample box ({bw}x{bh}) must be at least 3 cells ({3 * cell_size}px) each way.")
    else:
        steps = 0
        notes.append("no denoised plate, so no grain was taken out and none is put back")
    changed = 0.0
    for k, fs in enumerate(p.frames):
        plate_h, comp, _, layers = comp_frame(fs, p, redistort)
        plate_rgb = rgb(read_exr(fs.plate)[1])
        if grain:
            d = rgb(read_exr(fs.degrained)[1])
            fr = rg.regrain_frame(
                comp, plate_rgb, d, response, sample_grain, box, fs.number, cell=cell_size, keep_plate=keep_plate
            )
            image, added, mask = fr.image, fr.grain, fr.mask
        else:
            image, added = comp, np.zeros_like(comp)
            mask = rg.change_mask(comp, plate_rgb)
        changed = max(changed, float((mask > 0).mean()))
        ch = {c: image[..., i] for i, c in enumerate("RGB")}
        ch["A"] = np.ones(image.shape[:2], np.float32)
        ch |= {f"PLATE.{c}": plate_rgb[..., i] for i, c in enumerate("RGB")}
        ch |= {f"GRAIN.{c}": added[..., i] for i, c in enumerate("RGB")}
        ch["REGRAIN.mask"] = mask
        for label, rgba in layers.items():
            ch |= {f"{label}.{c}": rgba[..., i] for i, c in enumerate("RGBA")}
        hdr = dict(_header(fs.plate))
        hdr["prepbuddy/compSources"] = "; ".join(fs.elements)
        hdr[ELEMENTS_ATTR] = ",".join(layers)
        hdr[PREMULT_ATTR] = "0"
        if box is not None:
            hdr["prepbuddy/grainBox"] = f"{box} @ {sample_frame} (x0 y0 x1 y1, y down)"
        _write(Path(frame_path(output_pattern, fs.number)), hdr, ch, pixel_type)
        if progress:
            progress(steps + k + 1, steps + n, f"frame {fs.number}")
    notes.append(f"{n} frames; the comp changed up to {100 * changed:.1f}% of a frame")
    script = write_nuke_script(p, output_pattern, shot=shot, box=box, sample_frame=sample_frame)
    record = {"plan": asdict(p), "output": output_pattern, "notes": notes, "box": box, "sample_frame": sample_frame}
    (Path(output_pattern).parent / "comp.json").write_text(json.dumps(record, indent=2, default=str))
    nuke_box = ""
    if box is not None:
        nuke_box = f"{box[0]} {height - box[3]} {box[2]} {height - box[1]} @ {sample_frame}"
    return Result(output_pattern, script, n, notes, box, sample_frame, nuke_box)


_FRAME_NUMBER = re.compile(r"(\d+)(\.[A-Za-z0-9]+)$")


def _pattern_of(frame: str) -> str:
    """'/a/b.001001.exr' -> '/a/b.######.exr' (for Nuke Reads)."""
    m = _FRAME_NUMBER.search(frame)
    return frame if not m else frame[: m.start(1)] + "#" * len(m.group(1)) + frame[m.end(1) :]


def write_nuke_script(p: Plan, output_pattern: str, *, shot: str = "", box=None, sample_frame=None) -> str:  # noqa: ANN001
    """A .nk script that rebuilds the comp as a compositor would (each element Shuffled out and
    Premulted, merged, redistorted with the Lens STMap, over the denoised plate) beside a Read of the
    regrained result, so an artist can check it or take it over (e.g. with DasGrain)."""
    from ob_tools.core.cleanup.nuke import _nk_path, _shuffle2, _text  # noqa: PLC0415

    first, last = p.frames[0].number, p.frames[-1].number
    rng = f"first {first}\n last {last}\n origfirst {first}\n origlast {last}\n origset true"

    def read(path: str, name: str, x: int, y: int, label: str = "") -> str:
        return (
            f'Read {{\n inputs 0\n file "{_nk_path(path)}"\n {rng}\n raw true\n name {name}\n'
            f' label "{_text(label)}"\n xpos {x}\n ypos {y}\n}}\n'
        )

    fs0 = p.frames[0]
    note = (
        _text(f"CS Studio comp {shot}".strip())
        + "\\nElements, in merge order: "
        + ", ".join(lab for lab, _, _ in p.layers)
    )
    if box is not None:
        x0, y0, x1, y1 = box
        note += f"\\nGrain sample box (x0 y0 x1 y1, y down) {x0} {y0} {x1} {y1} at frame {sample_frame}"
    out = [
        f"""#! nuke script written by OB TOOLING Comp
version 14.0
StickyNote {{
 inputs 0
 name CompInfo
 label "{note}"
 xpos 600
 ypos -600
}}
"""
    ]
    for i, path in enumerate(fs0.elements):
        out.append(
            read(_pattern_of(path), f"Elements{i + 1}", 300 + 300 * i, -600, Path(path).parent.name)
            + f"set N_el{i} [stack 0]\n"
        )
    y = -450
    for k, (label, i, name) in enumerate(p.layers):
        x = 300 + 150 * (k % 4)
        out.append(
            f"push $N_el{i}\n"
            + _shuffle2(name, f"Element_{label}", label, x, y)
            + f"Premult {{\n name Premult_{label}\n xpos {x}\n ypos {y + 40}\n}}\n"
        )
        if k:
            out.append(f"Merge2 {{\n inputs 2\n name Over_{label}\n xpos 0\n ypos {y + 40}\n}}\n")
        y += 100
    out.append("set N_elements [stack 0]\n")
    if p.stmap:
        out.append(
            read(p.stmap, "RedistortSTMap", -250, y) + "set N_rmap [stack 0]\npush $N_rmap\npush $N_elements\n"
            f'STMap {{\n inputs 2\n uv rgb\n name Redistort\n label "back to the plate\'s lens"\n xpos 0\n ypos {y}\n}}\n'
            "set N_elements [stack 0]\n"
        )
        y += 100
    out.append(
        read(_pattern_of(fs0.degrained or fs0.plate), "Degrained", -500, y, "denoised plate")
        + f"push $N_elements\nMerge2 {{\n inputs 2\n name CompOverDegrained\n xpos 0\n ypos {y}\n}}\n"
    )
    y += 200
    out.append(read(_pattern_of(fs0.plate), "Plate", -500, y, "original plate"))
    out.append(read(output_pattern, "Regrained", 300, y, "CS Studio comp, regrained"))
    out.append(f"Viewer {{\n frame_range {first}-{last}\n name Viewer1\n xpos 300\n ypos {y + 150}\n}}\n")
    path = Path(output_pattern).parent / (_FRAME_PART.sub("", Path(output_pattern).name) + ".nk")
    path.write_text("".join(out))
    return str(path)
