"""Write one converted frame as a scanline EXR."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np
import OpenEXR
import PyOpenColorIO as ocio

from ob_tools.core import colour

PIXEL_HALF = "HALF"
PIXEL_FLOAT = "FLOAT"
PIXEL_CHOICES = [PIXEL_HALF, PIXEL_FLOAT]

# Lossless first; DWAA/DWAB are lossy but much smaller.
COMPRESSION = {
    "ZIP": OpenEXR.ZIP_COMPRESSION,
    "ZIPS": OpenEXR.ZIPS_COMPRESSION,
    "PIZ": OpenEXR.PIZ_COMPRESSION,
    "DWAA": OpenEXR.DWAA_COMPRESSION,
    "DWAB": OpenEXR.DWAB_COMPRESSION,
    "NONE": OpenEXR.NO_COMPRESSION,
}
COMPRESSION_CHOICES = list(COMPRESSION)

_HALF_MAX = 65504.0
_TIMECODE = re.compile(r"^(\d{1,2})[:;.](\d{2})[:;.](\d{2})([:;.])(\d{2})$")


@dataclass(frozen=True)
class FrameSettings:
    """Everything a worker needs to turn one decoded frame into an EXR file."""

    processor: ocio.CPUProcessor | None
    pixel_type: str = PIXEL_HALF
    compression: str = "ZIP"
    premultiply: bool = True
    header: dict = field(default_factory=dict)
    source_timecode: str = ""
    frame_rate: Fraction = Fraction(0)


def parse_timecode(text: str) -> tuple[int, int, int, int, bool] | None:
    """Parse 'HH:MM:SS:FF' (';' marks drop frame). Returns None if it doesn't parse."""
    m = _TIMECODE.match(text.strip())
    if not m:
        return None
    return int(m[1]), int(m[2]), int(m[3]), int(m[5]), m[4] == ";"


def timecode_at(start: str, offset: int, frame_rate: Fraction) -> OpenEXR.TimeCode | None:
    """EXR TimeCode for `offset` frames after `start`, non-drop counting at the nominal rate."""
    parsed = parse_timecode(start)
    nominal = round(float(frame_rate)) if frame_rate else 0
    if parsed is None or nominal <= 0:
        return None
    h, m, s, f, drop = parsed
    total = (((h * 60 + m) * 60 + s) * nominal + f + offset) % (24 * 3600 * nominal)
    tc = OpenEXR.TimeCode()
    tc.hours, rem = divmod(total, 3600 * nominal)
    tc.minutes, rem = divmod(rem, 60 * nominal)
    tc.seconds, tc.frame = divmod(rem, nominal)
    tc.dropFrame = drop
    return tc


def base_header(
    *,
    plan: colour.ColourPlan,
    frame_rate: Fraction,
    source: str,
    config_source: str,
    extra: dict | None = None,
) -> dict:
    """Header attributes shared by every frame. `extra` (e.g. copied from a reference EXR) goes first."""
    header: dict = dict(extra or {})
    header |= {
        "type": OpenEXR.scanlineimage,
        "software": "Prep Buddy MOV to EXR (Griptape Nodes)",
        "prepbuddy/source": source,
        "prepbuddy/colourTransform": plan.describe(),
        "prepbuddy/ocioConfig": config_source,
    }
    if plan.output_colorspace:
        # `colorspace` is read by OIIO-based tools; Nuke users set the Read's colourspace to match.
        header["colorspace"] = plan.output_colorspace
        chroma = colour.chromaticities_for(plan.output_colorspace)
        if chroma is not None:
            header["chromaticities"] = chroma
    if frame_rate:
        header["framesPerSecond"] = Fraction(frame_rate).limit_denominator(100000)
    return header


def convert_frame(pixels: np.ndarray, settings: FrameSettings) -> dict[str, np.ndarray]:
    """Colour-convert a decoded (H, W, 3|4) float32 frame into EXR channel arrays."""
    rgb = np.ascontiguousarray(pixels[..., :3], dtype=np.float32)
    colour.apply(settings.processor, rgb)

    alpha = pixels[..., 3] if pixels.shape[-1] == 4 else None
    if alpha is not None and settings.premultiply:
        rgb *= alpha[..., None]

    if settings.pixel_type == PIXEL_HALF:
        dtype = np.float16
        np.clip(rgb, -_HALF_MAX, _HALF_MAX, out=rgb)
    else:
        dtype = np.float32

    if alpha is None:
        return {"RGB": rgb.astype(dtype)}
    rgba = np.empty((*rgb.shape[:2], 4), dtype=dtype)
    rgba[..., :3] = rgb
    rgba[..., 3] = alpha
    return {"RGBA": rgba}


def write_frame(
    path: Path, pixels: np.ndarray, settings: FrameSettings, *, source_index: int, timecode_index: int | None = None
) -> Path:
    """Convert and write one frame.

    `source_index` is the frame's 0-based position in the video. `timecode_index` counts from
    `settings.source_timecode` and defaults to `source_index`; pass the output index when the
    timecode comes from a reference EXR's first frame instead of the video.
    """
    channels = convert_frame(pixels, settings)
    header = dict(settings.header)
    header["compression"] = COMPRESSION[settings.compression]
    header["prepbuddy/sourceFrame"] = source_index
    if settings.source_timecode:
        offset = source_index if timecode_index is None else timecode_index
        tc = timecode_at(settings.source_timecode, offset, settings.frame_rate)
        if tc is not None:
            header["timeCode"] = tc
    path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File(header, channels).write(str(path))
    return path
