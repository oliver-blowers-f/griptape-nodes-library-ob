"""EXR side of the Lens Undistort node: read frames for analysis, write undistorted frames and STMaps.

Kept free of Griptape so the batch runner and tests can use it directly.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import OpenEXR
import PyOpenColorIO as ocio

from ob_tools.core import colour, exr
from ob_tools.core import denoise_job as job
from ob_tools.core.lens import Lens, LensError, Window, redistort_map, remap, to_stmap, undistort_map

STMAP_CHANNELS = ("R", "G", "B")


def analysis_processor(
    config: ocio.Config, src: str, context_vars: dict[str, str] | None = None
) -> ocio.CPUProcessor | None:
    """Scene-linear `src` -> a display image (0-1) for AnyCalib, via the config's ACES SDR view.

    AnyCalib was trained on ordinary photos, so it should see the plate as a person would.
    Falls back to the config's default display/view if the ACES ones aren't there.
    """
    displays = colour.display_names(config)
    display = colour.DEFAULT_DISPLAY if colour.DEFAULT_DISPLAY in displays else config.getDefaultDisplay()
    views = colour.view_names(config, display)
    view = colour.DEFAULT_VIEW if colour.DEFAULT_VIEW in views else config.getDefaultView(display)
    context = config.getCurrentContext()
    if context_vars:
        context = context.createEditableCopy()
        for key, value in context_vars.items():
            context[key] = str(value)
    try:
        transform = ocio.DisplayViewTransform(src=src, display=display, view=view)
        return config.getProcessor(context, transform, ocio.TRANSFORM_DIR_FORWARD).getDefaultCPUProcessor()
    except Exception as e:
        raise LensError(f"OCIO can't build the '{src}' -> '{display}/{view}' view for analysis: {e}") from e


def input_colourspace(config: ocio.Config, header: dict, choice: str) -> tuple[str, str]:
    """The plate's colourspace and a note on where it came from (same rules as the denoise node)."""
    if choice and choice not in (job.AUTO, colour.INPUT_AUTO):
        return job._need(config, choice, "input_colorspace"), ""
    tagged = str(header.get("colorspace") or "")
    if tagged and config.getColorSpace(tagged) is not None:
        return config.getColorSpace(tagged).getName(), "from the EXR's colorspace attribute"
    name = job._need(config, job.FALLBACK_EXR_SPACE, "input_colorspace")
    return name, f"no usable colorspace attribute, assumed {job.FALLBACK_EXR_SPACE}"


def _windows(header: dict) -> tuple[Window, Window]:
    (dx0, dy0), (dx1, dy1) = header["dataWindow"]
    (fx0, fy0), (fx1, fy1) = header.get("displayWindow", header["dataWindow"])
    return Window(int(dx0), int(dy0), int(dx1), int(dy1)), Window(int(fx0), int(fy0), int(fx1), int(fy1))


def plate_format(path: Path) -> tuple[int, int, Window, Window]:
    """(format width, height, data window, display window) of an EXR frame."""
    header = OpenEXR.File(str(path), header_only=True).header()
    data, display = _windows(header)
    if display.x0 != 0 or display.y0 != 0:
        raise LensError(f"{path.name} has a display window that doesn't start at 0,0 ({display}); not supported.")
    return display.width, display.height, data, display


def analysis_rgb(path: Path, processor: ocio.CPUProcessor | None) -> np.ndarray:
    """The frame's RGB as a 0-1 display image covering its display window (black outside the data window)."""
    header, channels = job.read_exr(path)
    names = job.rgb_names(channels, path)
    data, display = _windows(header)
    rgb = job.apply_rgb(processor, np.stack([channels[n] for n in names], axis=-1))
    if data == display:
        return np.clip(rgb, 0.0, 1.0)
    out = np.zeros((display.height, display.width, 3), dtype=np.float32)
    x0, y0 = max(data.x0, 0), max(data.y0, 0)
    x1, y1 = min(data.x1, display.x1), min(data.y1, display.y1)
    if x1 >= x0 and y1 >= y0:
        out[y0 : y1 + 1, x0 : x1 + 1] = rgb[y0 - data.y0 : y1 - data.y0 + 1, x0 - data.x0 : x1 - data.x0 + 1]
    return np.clip(out, 0.0, 1.0)


@dataclass
class UndistortPlan:
    """Maps shared by every frame of a shot (computed once)."""

    lens: Lens
    window: Window
    map_x: np.ndarray  # plate pixel coords (corner origin, display-window space) per undistorted pixel
    map_y: np.ndarray
    extra_header: dict = field(default_factory=dict)


def plan_undistort(lens: Lens, window: Window, extra_header: dict | None = None) -> UndistortPlan:
    mx, my = undistort_map(lens, window)
    return UndistortPlan(lens, window, mx.astype(np.float32), my.astype(np.float32), dict(extra_header or {}))


def undistort_frame(src_path: Path, out_path: Path, plan: UndistortPlan, pixel_type: str, compression: str) -> Path:
    """Undistort every channel of an EXR frame into `out_path` (data window = plan.window, header kept)."""
    header, channels = job.read_exr(src_path)
    data, _display = _windows(header)
    names = [n for n, v in channels.items() if v.dtype != np.uint32]
    if not names:
        raise LensError(f"{src_path.name} has no float channels to undistort.")
    stack = np.stack([channels[n].astype(np.float32) for n in names], axis=-1)
    # maps are in display-window pixels; the array starts at the data window's origin
    warped = remap(stack, plan.map_x - data.x0, plan.map_y - data.y0)
    out: dict[str, np.ndarray] = {}
    for i, name in enumerate(names):
        dtype = job._dtype(pixel_type, channels[name].dtype)
        out[name] = np.ascontiguousarray(warped[..., i]).astype(dtype)
    hdr = {k: v for k, v in header.items() if k not in job._WRITER_OWNED}
    hdr |= plan.extra_header
    hdr["dataWindow"] = plan.window.exr()
    hdr["prepbuddy/lensSource"] = str(src_path)
    comp = (
        header.get("compression", OpenEXR.ZIP_COMPRESSION)
        if compression in ("", job.SAME_AS_INPUT)
        else exr.COMPRESSION[compression]
    )
    return job._write(out_path, hdr, out, comp)


def _stmap_header(lens: Lens, window: Window, kind: str) -> dict:
    return {
        "dataWindow": window.exr(),
        "displayWindow": Window(0, 0, lens.width - 1, lens.height - 1).exr(),
        "software": "OB TOOLING Lens Undistort (AnyCalib)",
        "prepbuddy/stmap": kind,
        "prepbuddy/lens": lens.describe(),
    }


def _stmap_channels(st: np.ndarray) -> dict[str, np.ndarray]:
    return {n: np.ascontiguousarray(st[..., i]) for i, n in enumerate(STMAP_CHANNELS)}


def write_stmaps(lens: Lens, window: Window, undistort_path: Path, redistort_path: Path) -> tuple[Path, Path, float]:
    """Write both 32-bit STMaps. Returns their paths and the fraction of plate pixels the redistort map can't reach."""
    mx, my = undistort_map(lens, window)
    st = to_stmap(mx, my, lens.width, lens.height)
    job._write(undistort_path, _stmap_header(lens, window, "undistort"), _stmap_channels(st), OpenEXR.ZIP_COMPRESSION)

    rx, ry, ok = redistort_map(lens)
    st = to_stmap(rx, ry, lens.width, lens.height)
    st[~ok] = 0.0
    fmt = Window(0, 0, lens.width - 1, lens.height - 1)
    job._write(redistort_path, _stmap_header(lens, fmt, "redistort"), _stmap_channels(st), OpenEXR.ZIP_COMPRESSION)
    return undistort_path, redistort_path, float((~ok).mean())
