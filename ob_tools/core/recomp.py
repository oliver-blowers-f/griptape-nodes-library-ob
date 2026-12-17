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

from ob_tools.core import nukescript as nks
from ob_tools.core import regrain as rg
from ob_tools.core.cleanup import masks as mk
from ob_tools.core.cleanup import media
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
    comp: str = ""  # a finished comp frame to regrain as it is (no elements to merge)


@dataclass
class Plan:
    frames: list[FrameSources]
    layers: list[tuple[str, int, str]] = field(default_factory=list)  # (output layer, element EXR index, its layer)

    @property
    def stmap(self) -> str:
        return self.frames[0].stmap if self.frames else ""


@dataclass
class LimitMask:
    """A mask video that limits the comp to where it is white (e.g. SAM 3's masks): outside it the
    result is the denoised plate, so the regrain keeps the original plate there. Frame i of the video
    goes with the i-th frame of the comp; past its end the last frame is used."""

    path: str = ""
    ffmpeg: str = ""
    grow: int = 0  # pixels
    softness: int = 0  # pixels
    frames: np.ndarray | None = None  # (n, h, w) uint8; read from `path` at the plate's size on first use

    def frame(self, index: int, shape: tuple[int, int]) -> np.ndarray:
        """The (grown, softened) mask for the index-th comp frame, 0-1 float at `shape` (h, w)."""
        if self.frames is None or self.frames.shape[1:] != tuple(shape):
            if not (self.path and self.ffmpeg):
                raise CompError("The mask has no frames at the plate's size and no video to read them from.")
            h, w = shape
            got = [
                (np.clip(f, 0.0, 1.0) * 255.0 + 0.5).astype(np.uint8)
                for f in media.read_frames(self.ffmpeg, self.path, w, h, gray=True)
            ]
            if not got:
                raise CompError(f"No frames in the mask video {Path(self.path).name}.")
            self.frames = np.stack(got)
        m = self.frames[min(index, len(self.frames) - 1)].astype(np.float32) / 255.0
        if self.grow > 0:
            m = mk.dilate_round(m, self.grow).astype(np.float32)
        if self.softness > 0:
            m = mk.feather(m, self.softness)
        return m

    @property
    def count(self) -> int:
        return 0 if self.frames is None else len(self.frames)


def _header(path: str) -> dict:
    return OpenEXR.File(str(path), header_only=True).header()


def _stmap_for(lens_frame: str) -> str:
    """The redistort STMap the Lens task wrote next to its output, or ''."""
    p = Path(lens_frame)
    m = _FRAME_PART.search(p.name)
    stem = p.name[: m.start()] if m else p.stem
    candidate = p.parent / f"{stem}{STMAP_SUFFIX}"
    return str(candidate) if candidate.is_file() else ""


def _frames_of(pattern: str, what: str) -> dict[int, str]:
    frames = {n: str(f) for n, f in frames_on_disk(pattern) if n is not None}
    if not frames:
        raise CompError(f"No frames found for the {what} {pattern}.")
    return frames


def plan(element_patterns: list[str], *, plate: str = "", denoised: str = "", comp: str = "") -> Plan:
    """Frames and sources for the comp. Frames are those the first element EXR has (and the others share).

    `plate` and `denoised` (EXR #### patterns), when given, are used instead of the sources the
    element EXRs' headers name. With `comp` instead of elements, that finished comp is regrained as
    it is: it then needs `plate` (and `denoised` for the grain)."""
    pats = [p for p in element_patterns if p]
    if comp and pats:
        raise CompError("Give either the element EXRs or a finished comp, not both.")
    plates = _frames_of(plate, "plate") if plate else {}
    denoise = _frames_of(denoised, "denoised plate") if denoised else {}
    if comp:
        if not plate:
            raise CompError("Regraining a finished comp needs the original plate (plate).")
        comps = _frames_of(comp, "comp")
        numbers = sorted(n for n in comps if n in plates and (not denoised or n in denoise))
        if not numbers:
            raise CompError("The comp, plate and denoised plate share no frame numbers.")
        return Plan([FrameSources(n, [], plates[n], denoise.get(n, ""), comp=comps[n]) for n in numbers])
    if not pats:
        raise CompError("No element EXR to comp. Connect a Cleanup or Object Replacement output, or a finished comp.")
    on_disk = [dict(frames_on_disk(p)) for p in pats]
    for p, frames in zip(pats, on_disk, strict=True):
        if not frames:
            raise CompError(f"No frames found for {p}.")
    numbers = sorted(
        n
        for n in on_disk[0]
        if n is not None
        and all(n in f for f in on_disk[1:])
        and (not plates or n in plates)
        and (not denoise or n in denoise)
    )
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
        plate = plates.get(n, plate)
        degrained = denoise.get(n, degrained)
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
    if fs.comp:
        h, ch, origin = read_exr(fs.comp)
        image = rgb(ch)
        plate_h, plate_ch, plate_origin = read_exr(fs.plate)
        ph, pw = rgb(plate_ch).shape[:2]
        if image.shape[:2] != (ph, pw):  # e.g. overscan: cut it to the plate's window
            y0, x0 = plate_origin[1] - origin[1], plate_origin[0] - origin[0]
            if y0 < 0 or x0 < 0 or y0 + ph > image.shape[0] or x0 + pw > image.shape[1]:
                raise CompError(f"{Path(fs.comp).name} doesn't cover the plate's {pw}x{ph} frame.")
            image = image[y0 : y0 + ph, x0 : x0 + pw]
        alpha = ch.get("A", np.ones(image.shape[:2], np.float32))[: image.shape[0], : image.shape[1]]
        return plate_h, image.astype(np.float32), alpha, {}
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
    plate: str = "",
    denoised: str = "",
    comp: str = "",
    shot: str = "",
    box_override: str = "",
    cell_size: int = rg.CELL_SIZE,
    keep_plate: bool = True,
    limit: LimitMask | None = None,
    pixel_type: str = "HALF",
    progress=None,  # noqa: ANN001 - callable(done, total, text) or None
) -> Result:
    """Comp every frame, regrain it and write the final EXR sequence and its Nuke script."""
    p = plan(element_patterns, plate=plate, denoised=denoised, comp=comp)
    redistort = Redistort(p.stmap) if p.stmap else None
    notes: list[str] = []
    n = len(p.frames)
    grain = all(f.degrained for f in p.frames)
    index = {fs.number: i for i, fs in enumerate(p.frames)}

    def comp_of(fs: FrameSources) -> tuple[dict, np.ndarray, dict[str, np.ndarray], np.ndarray | None]:
        """(plate header, comp RGB, element layers, limit mask or None), the comp limited to the mask."""
        plate_h, image, _, layers = comp_frame(fs, p, redistort)
        if limit is None:
            return plate_h, image, layers, None
        m = limit.frame(index[fs.number], image.shape[:2])
        base = rgb(read_exr(fs.degrained or fs.plate)[1])
        return plate_h, (image * m[..., None] + base * (1.0 - m[..., None])).astype(np.float32), layers, m

    response, box, sample_frame, sample_grain, curves = None, None, None, None, None
    if grain:
        picks = rg.sample_frames(n)
        plates, degr, masks, numbers = [], [], [], []
        for k, idx in enumerate(picks):
            fs = p.frames[idx]
            _, comp, _, _ = comp_of(fs)
            d = rgb(read_exr(fs.degrained)[1])
            plates.append(rgb(read_exr(fs.plate)[1]))
            degr.append(d)
            masks.append(rg.change_mask(comp, d))
            numbers.append(fs.number)
            if progress:
                progress(k + 1, len(picks) + n, f"analysing grain, frame {fs.number}")
        steps = len(picks)
        clean = float(np.mean([(m < 0.01).mean() for m in masks]))  # noqa: PLR2004
        try:
            response = rg.analyse(plates, degr, masks)
        except rg.RegrainError:
            # The comp changes (almost) the whole frame, e.g. a regenerated or regraded plate. The
            # grain is a property of the plate (plate - degrained), so measure it everywhere instead.
            response = rg.analyse(plates, degr, None)
            notes.append(
                f"the comp changes almost the whole frame ({100 * clean:.1f}% untouched), so the grain was "
                "measured on the whole plate and scattered grain is laid over all of it"
            )
        notes.append(response.describe() + f" (from {len(picks)} frames)")
        curves = _dasgrain_curves(plates, degr, p.frames[0].plate)
        height = degr[0].shape[0]
        override = parse_box(box_override)
        if override:
            (x, y, r, t), f_ = override
            box = (x, height - t, r, height - y)  # DasGrain's box is y-up
            sample_frame = f_ if f_ in [f.number for f in p.frames] else numbers[len(numbers) // 2]
            notes.append(f"grain sample box {x} {y} {r} {t} (Nuke) at frame {sample_frame}, from the task description")
        else:
            try:
                box, sample_frame, score = rg.find_sample_box(degr, masks, numbers)
            except rg.RegrainError:
                # No box clear of the changes: the plate's own grain is still clean, so take the flattest box anywhere.
                box, sample_frame, score = rg.find_sample_box(degr, [np.zeros_like(m) for m in masks], numbers)
                notes.append("no sample box clear of the changes, so the flattest area of the plate was used")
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
        plate_h, comp, layers, limit_mask = comp_of(fs)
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
        if limit_mask is not None:
            ch["LIMIT.mask"] = limit_mask
        for label, rgba in layers.items():
            ch |= {f"{label}.{c}": rgba[..., i] for i, c in enumerate("RGBA")}
        hdr = dict(_header(fs.plate))
        hdr["prepbuddy/compSources"] = "; ".join(fs.elements or [fs.comp])
        hdr[ELEMENTS_ATTR] = ",".join(layers)
        hdr[PREMULT_ATTR] = "0"
        if box is not None:
            hdr["prepbuddy/grainBox"] = f"{box} @ {sample_frame} (x0 y0 x1 y1, y down)"
        _write(Path(frame_path(output_pattern, fs.number)), hdr, ch, pixel_type)
        if progress:
            progress(steps + k + 1, steps + n, f"frame {fs.number}")
    if limit is not None:
        notes.append(
            f"limited to the mask {Path(limit.path).name or '(given)'} (grown {limit.grow}px, softened "
            f"{limit.softness}px; {limit.count} mask frames for {n} comp frames)"
        )
    notes.append(f"{n} frames; the comp changed up to {100 * changed:.1f}% of a frame")
    script = write_nuke_script(
        p, output_pattern, shot=shot, box=box, sample_frame=sample_frame, curves=curves, cell_size=cell_size,
        limit=limit,
    )  # fmt: skip
    record = {"plan": asdict(p), "output": output_pattern, "notes": notes, "box": box, "sample_frame": sample_frame}
    (Path(output_pattern).parent / "comp.json").write_text(json.dumps(record, indent=2, default=str))
    nuke_box = ""
    if box is not None:
        nuke_box = f"{box[0]} {height - box[3]} {box[2]} {height - box[1]} @ {sample_frame}"
    return Result(output_pattern, script, n, notes, box, sample_frame, nuke_box)


def _dasgrain_curves(plates: list[np.ndarray], degr: list[np.ndarray], plate_frame: str) -> list | None:
    """DasGrain's analysis of these frames, as Nuke sees them (files read in their colourspace into
    the ACEScg working space). None when the plate's colourspace isn't one that maps simply."""
    cs = nks.exr_colorspace(plate_frame)
    if cs == "ACES2065-1":
        to_working = rg.AP0_TO_AP1
    elif cs in ("ACEScg", ""):
        to_working = None
    else:
        return None
    return rg.dasgrain_curves(plates, degr, to_working)


_FRAME_NUMBER = re.compile(r"(\d+)(\.[A-Za-z0-9]+)$")


def _pattern_of(frame: str) -> str:
    """'/a/b.001001.exr' -> '/a/b.######.exr' (for Nuke Reads)."""
    m = _FRAME_NUMBER.search(frame)
    return frame if not m else frame[: m.start(1)] + "#" * len(m.group(1)) + frame[m.end(1) :]


def write_nuke_script(  # noqa: PLR0913, PLR0915
    p: Plan,
    output_pattern: str,
    *,
    shot: str = "",
    box=None,  # noqa: ANN001 - (x0, y0, x1, y1), y down, or None
    sample_frame: int | None = None,
    curves: list[list[tuple[float, float]]] | None = None,
    cell_size: int = rg.CELL_SIZE,
    dasgrain: str | None = None,
    limit: LimitMask | None = None,
) -> str:
    """The comp as a Nuke script, laid out as a compositor's recomp: each element Shuffled out,
    Premulted and merged (A over B), redistorted, over the denoised plate (elements as A), the
    regrain mask (Difference, x100, Blur 5) and DasGrain set up with the same sample box and grain
    analysis Griptape used, so it renders as it is. Its Write points at the next comp version.
    `dasgrain`: the DasGrain ToolSet to paste (None: look for it; '': leave it out)."""
    first, last = p.frames[0].number, p.frames[-1].number
    fs0 = p.frames[0]
    width, height = _plate_size(fs0.plate)
    s = nks.Script(first, last, width, height)
    plate_cs = nks.exr_colorspace(_pattern_of(fs0.plate))
    base = fs0.degrained or fs0.plate
    base_label = "denoised plate" if fs0.degrained else "plate (not denoised)"
    col = 170  # column spacing

    # elements: one Read per EXR, a Shuffle + Premult per layer, merged down the trunk (column 0)
    el_nodes, lens_nodes = [], []
    if fs0.comp:
        comp_in = nks.read(s, "Comp", _pattern_of(fs0.comp), x=0, y=0, label="finished comp\n(regrained as it is)")
        el_nodes.append(comp_in)
        k_count = 1
    else:
        first_layer = {}
        for k, (_, i, _) in enumerate(p.layers):
            first_layer.setdefault(i, k)
        reads, buses = {}, {}
        for i, path in enumerate(fs0.elements):
            x = col * first_layer.get(i, i)
            reads[i] = nks.read(s, f"Elements{i + 1}", _pattern_of(path), x=x, y=0, label=_task_label(path))
            buses[i] = nks.dot(s, f"Dot_elements{i + 1}", reads[i], x=x, y=140)
            el_nodes += [reads[i], buses[i]]
        trunk = None
        k_count = len(p.layers)
        for k, (label, i, layer) in enumerate(p.layers):
            x = col * k
            src = buses[i]
            if x != col * first_layer[i]:  # carry the EXR's bus across to this column
                src = nks.dot(s, f"Dot_{label}_in", buses[i], x=x, y=140)
                buses[i] = src
                el_nodes.append(src)
            sh = nks.shuffle_out(s, f"Shuffle_{label}", src, layer, x=x, y=200, label=label)
            pm = s.node("Premult", f"Premult_{label}", [sh], x=x, y=240)
            el_nodes += [sh, pm]
            if trunk is None:
                trunk = nks.dot(s, f"Dot_{label}", pm, x=0, y=320)
            else:
                y = 320 + 70 * k
                a = nks.dot(s, f"Dot_{label}", pm, x=x, y=y + 7)
                trunk = nks.merge_over(s, f"Over_{label}", trunk, a, x=0, y=y, label=f"{label} over the elements below")
                el_nodes.append(a)
            el_nodes.append(trunk)
        comp_in = trunk
    y = 320 + 70 * max(k_count - 1, 0) + 230
    if p.stmap and not fs0.comp:
        rmap = nks.read(s, "RedistortSTMap", p.stmap, x=-col * 2, y=y - 27, raw=True, label="Lens task's redistort STMap")
        comp_in = s.node("STMap", "Redistort", [comp_in, rmap], x=0, y=y, uv="rgb", label="back to the plate's lens")
        lens_nodes += [rmap, comp_in]
        y += 100

    # over the denoised plate: B = denoised (down its own column), A = the elements (from the left)
    xd = max(col * k_count, 2 * col) + 2 * col
    xm, xp = xd + col + 40, xd + 2 * col + 80
    den = nks.read(s, "Denoised", _pattern_of(base), x=xd, y=0, label=base_label)
    plate = nks.read(s, "Plate", _pattern_of(fs0.plate), x=xp, y=0, label="original plate (grain source)")
    ym = y + 40
    den_dot = nks.dot(s, "Dot_denoised", den, x=xd, y=ym - 120)
    if fs0.comp:
        comp = nks.dot(s, "Dot_comp", comp_in, x=0, y=ym + 7)
        merge_nodes = [comp]
    else:
        a = nks.dot(s, "Dot_elements_out", comp_in, x=0, y=ym + 7, label="ELEMENTS")
        comp = nks.merge_over(s, "Elements_over_Denoised", den_dot, a, x=xd, y=ym, label="elements over the denoised plate")
        merge_nodes = [a, comp]
    if limit is not None:  # the comp only where the mask is white, the denoised plate elsewhere
        mask_knobs: dict[str, object] = {"file": nks.q(nks.nuke_path(limit.path)), "raw": True,
                                         "frame_mode": nks.q("start at"), "frame": first}  # fmt: skip
        if limit.count:
            mask_knobs |= {"first": 1, "last": limit.count, "origfirst": 1, "origlast": limit.count, "origset": True}
        mread = s.node("Read", "Mask", [], x=xd - col, y=ym - 60, label="limit mask (white = keep the comp)",
                       **mask_knobs)  # fmt: skip
        mnode = mread
        if limit.grow > 0:
            mnode = s.node("Dilate", "Mask_grow", [mnode], x=xd - col, y=ym + 20, channels="rgb", size=limit.grow)
        if limit.softness > 0:
            mnode = s.node("Blur", "Mask_soften", [mnode], x=xd - col, y=ym + 60, channels="rgb", size=limit.softness)
        comp = s.node("Keymix", "Limit_to_mask", [den_dot, comp, mnode], x=xd, y=ym + 100,
                      maskChannel="rgba.red", label="comp only inside the mask")  # fmt: skip
        merge_nodes += [m for m in (mread, mnode, comp) if m not in merge_nodes]
    reg_nodes, notes = [], []
    if fs0.degrained:
        den_dot2 = nks.dot(s, "Dot_denoised_mask", den_dot, x=xm, y=ym - 120)
        diff = s.node("Difference", "Difference_mask", [den_dot2, comp], x=xm, y=ym, label="where the comp changed")
        grade = s.node("Grade", "Grade_mask", [diff], x=xm, y=ym + 40, channels="alpha", multiply=100, white_clamp=True)
        blur = s.node("Blur", "Blur_mask", [grade], x=xm, y=ym + 80, size=5)
        plate_dot = nks.dot(s, "Dot_plate", plate, x=xp, y=ym - 120)
        comp_dot = nks.dot(s, "Dot_comp_to_regrain", comp, x=xd, y=ym + 200 + 7)
        toolset = nks.find_dasgrain() if dasgrain is None else dasgrain
        reg_nodes = [den_dot2, diff, grade, blur]
        out_src = comp_dot
        if toolset:
            nk_box = None if box is None else (box[0], height - box[3], box[2], height - box[1])
            group, notes = nks.dasgrain_group(
                Path(toolset).read_text(), name="DasGrain", x=xp, y=ym + 200, box=nk_box,
                sample_frame=sample_frame, cell_size=cell_size, curves=curves,
            )  # fmt: skip
            out_src = s.paste("DasGrain", group, [comp_dot, plate_dot, den_dot2, blur], x=xp, y=ym + 200)
        else:
            notes.append("DasGrain isn't installed as a ToolSet (~/.nuke/ToolSets/DasGrain.nk), so the comp isn't regrained in this script")
        reg_nodes += [plate_dot, comp_dot, out_src]
    else:
        out_src = comp
        notes.append("no denoised plate, so nothing to regrain")
    out_dot = nks.dot(s, "COMP_OUT", out_src, x=xp, y=ym + 380, label="COMP OUT")
    write_to = nks.next_version(output_pattern)
    wr = nks.write(
        s, "Write_comp", out_dot, write_to, x=xp, y=ym + 440, colorspace=plate_cs,
        label="renders to " + Path(write_to).parent.name,
    )  # fmt: skip
    griptape = nks.read(s, "Griptape_render", output_pattern, x=xp + col + 60, y=ym + 413,
                        label=f"what Griptape rendered ({Path(output_pattern).parent.name})")  # fmt: skip
    viewer = s.node("Viewer", "Viewer1", [out_dot, griptape], x=xp, y=ym + 560, frame_range=f"{first}-{last}")

    info = [f"CS Studio comp {shot}".strip()]
    if fs0.comp:
        info.append("Regrains a finished comp.")
    else:
        info.append("Elements, bottom to top: " + ", ".join(lab for lab, _, _ in p.layers))
    if box is not None:
        x0, y0, x1, y1 = box
        info.append(f"Grain sample box {x0} {height - y1} {x1} {height - y0} at frame {sample_frame} (DasGrain's box)")
    if curves is not None and not notes:
        info.append("DasGrain is already analysed: no need to press Analyze.")
    info += notes
    info.append(f"Write_comp renders to {nks.short_path(write_to)}")
    note = s.sticky("CompInfo", "\n".join(info), x=xp + col + 60, y=-40)

    s.backdrop("Elements" if not fs0.comp else "Comp", el_nodes, nks.TEAL)
    s.backdrop("Lens", lens_nodes, nks.OLIVE)
    merge_nodes = [m for m in merge_nodes if not m.startswith("Dot_elements_out")]
    s.backdrop("Over the denoised plate, regrain", [den, den_dot, *merge_nodes, plate, *reg_nodes], nks.PURPLE)
    s.backdrop("Render", [out_dot, wr, griptape, viewer], nks.RED)
    del note
    path = Path(output_pattern).parent / (_FRAME_PART.sub("", Path(output_pattern).name) + ".nk")
    nks.save(path, s.text("Compositing"))
    return str(path)


def _task_label(path: str) -> str:
    """'cleanup v009' from .../prep/cleanup/v009/x.1001.exr."""
    parent = Path(path).parent
    return f"{parent.parent.name} {parent.name}"


def _plate_size(path: str) -> tuple[int, int]:
    dw = _header(path).get("displayWindow")
    if dw is None:
        return 1920, 1080
    return int(dw[1][0] - dw[0][0] + 1), int(dw[1][1] - dw[0][1] + 1)
