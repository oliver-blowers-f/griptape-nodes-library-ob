"""Read an EXR sequence or a video, denoise each frame in a working space, write EXRs.

EXR input: RGB is converted from the file's colourspace to the denoise working space (ACEScct by
default, a log space that suits NAFNet's display-referred training), denoised, converted back and
written with every other channel and the header kept. Frame numbers are kept.

Video input: the decoded code values (Rec.709/sRGB/log as encoded) are denoised directly, then
converted to the output colourspace (ACEScg by default) like MOV to EXR does.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np
import OpenEXR
import PyOpenColorIO as ocio

from ob_tools.core import colour, exr
from ob_tools.core.reference import frames_on_disk

EXR_SUFFIXES = {".exr"}
AUTO = "auto"
SAME_AS_INPUT = "same as input"
DEFAULT_WORKING_SPACE = "ACEScct"
FALLBACK_EXR_SPACE = "ACEScg"

GRAIN_LAYER = "grain"
EDGE_CHANNEL = "denoise_edges.Y"

_WRITER_OWNED = {"channels", "chunkCount", "compression", "lineOrder", "tiles", "type", "version", "name", "view"}
_RGB_NAMES = (("R", "G", "B"), ("rgba.R", "rgba.G", "rgba.B"))


class DenoiseJobError(ValueError):
    """Input or settings that can't be denoised."""


def is_exr_input(path: str) -> bool:
    name = Path(path).name.lower()
    return name.endswith(".exr")


# --- Colour ----------------------------------------------------------------------------------


def processor(config: ocio.Config, src: str, dst: str, context_vars: dict[str, str] | None):
    if not src or not dst or src == dst:
        return None
    context = config.getCurrentContext()
    if context_vars:
        context = context.createEditableCopy()
        for key, value in context_vars.items():
            context[key] = str(value)
    try:
        return config.getProcessor(
            context, ocio.ColorSpaceTransform(src=src, dst=dst), ocio.TRANSFORM_DIR_FORWARD
        ).getDefaultCPUProcessor()
    except Exception as e:
        raise DenoiseJobError(f"OCIO can't convert '{src}' to '{dst}': {e}") from e


def _need(config: ocio.Config, name: str, label: str) -> str:
    cs = config.getColorSpace(name)
    if cs is None:
        raise DenoiseJobError(f"{label} '{name}' is not in the OCIO config.")
    return cs.getName()


def resolve_working_space(config: ocio.Config, choice: str) -> str:
    if not choice or choice == AUTO:
        cs = config.getColorSpace(DEFAULT_WORKING_SPACE)
        if cs is None:
            raise DenoiseJobError(
                f"The OCIO config has no '{DEFAULT_WORKING_SPACE}'. Pick a log or display space for denoise_colorspace."
            )
        return cs.getName()
    return _need(config, choice, "denoise_colorspace")


# --- EXR frames ------------------------------------------------------------------------------


def read_exr(path: Path) -> tuple[dict, dict[str, np.ndarray]]:
    f = OpenEXR.File(str(path), separate_channels=True)
    return f.header(), {name: np.asarray(ch.pixels) for name, ch in f.channels().items()}


def rgb_names(channels: dict[str, np.ndarray], path: Path) -> tuple[str, str, str]:
    for names in _RGB_NAMES:
        if all(n in channels for n in names):
            return names
    raise DenoiseJobError(f"{path.name} has no R, G, B channels. It has: {', '.join(sorted(channels))}.")


@dataclass(frozen=True)
class ExrPlan:
    input_colorspace: str
    working_space: str
    to_working: object  # ocio.CPUProcessor | None
    from_working: object
    note: str = ""


def plan_exr(
    config: ocio.Config, header: dict, input_choice: str, working_choice: str, context_vars: dict[str, str]
) -> ExrPlan:
    note = ""
    if input_choice and input_choice not in (AUTO, colour.INPUT_AUTO):
        src = _need(config, input_choice, "input_colorspace")
    else:
        tagged = str(header.get("colorspace") or "")
        if tagged and config.getColorSpace(tagged) is not None:
            src = config.getColorSpace(tagged).getName()
            note = "from the EXR's colorspace attribute"
        else:
            src = _need(config, FALLBACK_EXR_SPACE, "input_colorspace")
            note = f"no usable colorspace attribute, assumed {FALLBACK_EXR_SPACE}"
    ws = resolve_working_space(config, working_choice)
    return ExrPlan(
        input_colorspace=src,
        working_space=ws,
        to_working=processor(config, src, ws, context_vars),
        from_working=processor(config, ws, src, context_vars),
        note=note,
    )


NETWORK_LINEAR_TOP = 4.0  # scene-linear value shown to NAFNet as 1 (brighter highlights pass through)


def network_range(to_working, top: float = NETWORK_LINEAR_TOP) -> tuple[float, float]:  # noqa: ANN001 - ocio.CPUProcessor | None
    """(working value of 0, working value of `top`) in the input's encoding, for NAFNet's 0-1.

    EXRs pass top=4 (scene-linear 0-4, about 0.073-0.67 in ACEScct); encoded video passes top=1.
    Falls back to (0, 1) when the working space doesn't spread those apart (or there is none).
    """
    if to_working is None:
        return 0.0, 1.0
    px = np.array([[[0.0, 0.0, 0.0], [top, top, top]]], np.float32)
    lo, hi = (float(v) for v in apply_rgb(to_working, px)[0].mean(axis=-1))
    if not (np.isfinite(lo) and np.isfinite(hi)) or hi - lo < 0.05:  # noqa: PLR2004
        return 0.0, 1.0
    return lo, hi


def apply_rgb(processor, rgb: np.ndarray) -> np.ndarray:
    rgb = np.ascontiguousarray(rgb, dtype=np.float32)
    if processor is not None:
        processor.applyRGB(rgb)
    return rgb


@dataclass(frozen=True)
class OutputSettings:
    pixel_type: str = SAME_AS_INPUT  # or HALF / FLOAT
    compression: str = SAME_AS_INPUT  # or a key of exr.COMPRESSION
    write_grain: bool = False
    write_edges: bool = False
    extra_header: dict = field(default_factory=dict)


def _dtype(choice: str, fallback: np.dtype) -> np.dtype:
    if choice == exr.PIXEL_HALF:
        return np.dtype(np.float16)
    if choice == exr.PIXEL_FLOAT:
        return np.dtype(np.float32)
    return fallback if fallback in (np.float16, np.float32) else np.dtype(np.float16)


def _write(path: Path, header: dict, channels: dict[str, np.ndarray], compression) -> Path:
    header = dict(header)
    header["type"] = OpenEXR.scanlineimage
    header["compression"] = compression
    path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File(header, channels).write(str(path))
    return path


def _extras(
    channels: dict[str, np.ndarray],
    settings: OutputSettings,
    src_rgb: np.ndarray,
    out_rgb: np.ndarray,
    edges: np.ndarray,
    dtype: np.dtype,
) -> None:
    if settings.write_grain:
        grain = src_rgb - out_rgb  # in the output space: plate = denoised + grain
        for i, s in enumerate("RGB"):
            channels[f"{GRAIN_LAYER}.{s}"] = grain[..., i].astype(dtype)
    if settings.write_edges:
        channels[EDGE_CHANNEL] = edges.astype(dtype)


def write_exr_frame(
    src_path: Path,
    out_path: Path,
    header: dict,
    channels: dict[str, np.ndarray],
    names: tuple[str, str, str],
    src_rgb: np.ndarray,
    out_rgb: np.ndarray,
    edges: np.ndarray,
    settings: OutputSettings,
) -> Path:
    """Write a denoised EXR frame: input channels kept, RGB replaced, header kept."""
    dtype = _dtype(settings.pixel_type, channels[names[0]].dtype)
    out = {}
    for name, data in channels.items():
        out[name] = data if data.dtype == np.uint32 or settings.pixel_type == SAME_AS_INPUT else data.astype(dtype)
    for i, name in enumerate(names):
        out[name] = out_rgb[..., i].astype(dtype)
    _extras(out, settings, src_rgb, out_rgb, edges, dtype)
    hdr = {k: v for k, v in header.items() if k not in _WRITER_OWNED}
    hdr |= settings.extra_header
    hdr["prepbuddy/denoiseSource"] = str(src_path)
    compression = (
        header.get("compression", OpenEXR.ZIP_COMPRESSION)
        if settings.compression == SAME_AS_INPUT
        else exr.COMPRESSION[settings.compression]
    )
    return _write(out_path, hdr, out, compression)


def exr_frames(pattern: str, start_frame: int = 0, max_frames: int = 0) -> list[tuple[int | None, Path]]:
    frames = frames_on_disk(pattern)
    if not frames:
        raise DenoiseJobError(f"No EXR files match '{pattern}'.")
    frames = frames[start_frame:]
    if max_frames > 0:
        frames = frames[:max_frames]
    if not frames:
        raise DenoiseJobError(f"start_frame {start_frame} is past the end of the sequence.")
    return frames


# --- Video frames ----------------------------------------------------------------------------


def write_video_frame(
    out_path: Path,
    src_lin: np.ndarray,
    out_lin: np.ndarray,
    alpha: np.ndarray | None,
    edges: np.ndarray,
    header: dict,
    settings: OutputSettings,
    *,
    source_timecode: str,
    frame_rate: Fraction,
    timecode_index: int,
) -> Path:
    """Write a denoised video frame (already in the output colourspace) as an EXR."""
    dtype = _dtype(settings.pixel_type if settings.pixel_type != SAME_AS_INPUT else exr.PIXEL_HALF, np.float16)
    rgb = out_lin
    channels: dict[str, np.ndarray] = {}
    if alpha is not None:
        rgb = rgb * alpha[..., None]  # premultiply, as MOV to EXR does
        src_lin = src_lin * alpha[..., None]
    if dtype == np.float16:
        rgb = np.clip(rgb, -65504, 65504)
    for i, s in enumerate("RGB"):
        channels[s] = rgb[..., i].astype(dtype)
    if alpha is not None:
        channels["A"] = alpha.astype(dtype)
    _extras(channels, settings, src_lin, rgb, edges, dtype)
    hdr = dict(header) | settings.extra_header
    if source_timecode:
        tc = exr.timecode_at(source_timecode, timecode_index, frame_rate)
        if tc is not None:
            hdr["timeCode"] = tc
    compression = exr.COMPRESSION["ZIP" if settings.compression == SAME_AS_INPUT else settings.compression]
    return _write(out_path, hdr, channels, compression)
