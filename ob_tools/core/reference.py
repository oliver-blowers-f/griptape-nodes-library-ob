"""Read a reference EXR (e.g. the shot's original plate) to match its frame numbering and metadata."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from fractions import Fraction
from pathlib import Path

import numpy as np
import OpenEXR

# Attributes the writer owns or recomputes per frame; everything else is copied from the reference.
_NOT_COPIED = {
    "channels",
    "chunkCount",
    "compression",
    "dataWindow",
    "displayWindow",
    "lineOrder",
    "screenWindowCenter",
    "screenWindowWidth",
    "tiles",
    "type",
    "version",
    "name",
    "view",
    "timeCode",
    "framesPerSecond",
    "colorspace",
    "chromaticities",
    "frame",
    "software",
}

# Frame tokens Griptape and the DCCs use: ####, %04d, @@@@, $F4.
_TOKEN = re.compile(r"#+|%0?(\d*)d|@+|\$F(\d*)")
_FRAME_IN_NAME = re.compile(r"^(.*?)(\d+)(\.exr)$", re.IGNORECASE)

_COMPRESSION_NAMES = {
    OpenEXR.ZIP_COMPRESSION: "ZIP",
    OpenEXR.ZIPS_COMPRESSION: "ZIPS",
    OpenEXR.PIZ_COMPRESSION: "PIZ",
    OpenEXR.DWAA_COMPRESSION: "DWAA",
    OpenEXR.DWAB_COMPRESSION: "DWAB",
    OpenEXR.NO_COMPRESSION: "NONE",
}


class ReferenceError(ValueError):
    """The reference EXR path matches nothing or can't be read."""


@dataclass(frozen=True)
class ReferenceInfo:
    path: str  # the frame the metadata was read from (the first one found)
    first_frame: int | None
    last_frame: int | None
    frame_count: int
    width: int
    height: int
    compression: str | None  # one of exr.COMPRESSION_CHOICES, or None if not one we write
    pixel_type: str | None  # HALF or FLOAT
    timecode: str  # HH:MM:SS:FF of the first frame, "" if absent
    frame_rate: Fraction | None
    colorspace: str
    extra_header: dict = field(default_factory=dict)
    # ((xmin, ymin), (xmax, ymax)), inclusive, as stored in the file.
    data_window: tuple[tuple[int, int], tuple[int, int]] = ((0, 0), (0, 0))
    display_window: tuple[tuple[int, int], tuple[int, int]] = ((0, 0), (0, 0))

    @property
    def data_size(self) -> tuple[int, int]:
        """Width and height of the pixels actually stored (the data window)."""
        (x0, y0), (x1, y1) = self.data_window
        return x1 - x0 + 1, y1 - y0 + 1

    def describe(self) -> str:
        frames = f"{self.first_frame}-{self.last_frame}" if self.first_frame is not None else "single file"
        return f"{Path(self.path).name} ({frames}, {self.frame_count} frame(s), {self.width}x{self.height})"


def frames_on_disk(raw: str) -> list[tuple[int, Path]]:
    """Find the frames of the sequence a path or pattern names, sorted by frame number."""
    path = Path(raw).expanduser()
    name = path.name
    token = _TOKEN.search(name)
    if token:
        prefix, suffix = name[: token.start()], name[token.end() :]
        width = len(token[0]) if token[0][0] in "#@" else int(token[1] or token[2] or 0)
        digits = rf"\d{{{width}}}" if width else r"\d+"
    else:
        m = _FRAME_IN_NAME.match(name)
        if not m:
            return [(None, path)] if path.is_file() else []  # type: ignore[list-item]
        prefix, suffix, digits = m[1], m[3], rf"\d{{{len(m[2])}}}"
    pattern = re.compile(rf"^{re.escape(prefix)}({digits}){re.escape(suffix)}$")
    if not path.parent.is_dir():
        return []
    found = []
    for entry in path.parent.iterdir():
        m = pattern.match(entry.name)
        if m and entry.is_file():
            found.append((int(m[1]), entry))
    if not found and path.is_file():
        return [(None, path)]  # type: ignore[list-item]
    return sorted(found, key=lambda item: item[0])


def _timecode_text(tc: object) -> str:
    try:
        sep = ";" if getattr(tc, "dropFrame", False) else ":"
        return f"{tc.hours:02d}:{tc.minutes:02d}:{tc.seconds:02d}{sep}{tc.frame:02d}"  # type: ignore[attr-defined]
    except AttributeError:
        return ""


def _rational(value: object) -> Fraction | None:
    """framesPerSecond reads back as a Fraction, a (num, den) pair or a 2-element array."""
    if value is None:
        return None
    try:
        if isinstance(value, Fraction):
            rate = value
        elif np.ndim(value) == 1 and len(value) == 2:  # type: ignore[arg-type]
            num, den = (int(v) for v in value)  # type: ignore[union-attr]
            rate = Fraction(num, den) if den else Fraction(0)
        else:
            rate = Fraction(float(value)).limit_denominator(100000)  # type: ignore[arg-type]
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return rate if rate > 0 else None


def _pixel_type(channels: dict) -> str | None:
    for channel in channels.values():
        dtype = np.asarray(channel.pixels).dtype
        if dtype == np.float16:
            return "HALF"
        if dtype == np.float32:
            return "FLOAT"
    return None


def read_reference(raw: str) -> ReferenceInfo:
    """Read frame range and metadata from a reference EXR path, frame or `####` pattern."""
    raw = (raw or "").strip()
    if not raw:
        raise ReferenceError("No reference EXR path given.")
    frames = frames_on_disk(raw)
    if not frames:
        raise ReferenceError(f"No EXR files match the reference path '{raw}'.")
    first_number, first_path = frames[0]
    try:
        # Reads pixels too: header-only reads don't report the channels' pixel type.
        exr_file = OpenEXR.File(str(first_path), separate_channels=True)
    except Exception as e:
        raise ReferenceError(f"Could not read reference EXR '{first_path}': {e}") from e
    header = exr_file.header()

    def _window(key: str) -> tuple[tuple[int, int], tuple[int, int]]:
        (a, b), (c, d) = (tuple(int(v) for v in corner) for corner in header[key])
        return (a, b), (c, d)

    display_window = _window("displayWindow")
    data_window = _window("dataWindow") if "dataWindow" in header else display_window
    (x0, y0), (x1, y1) = display_window
    frame_rate = _rational(header.get("framesPerSecond"))

    extra = {k: v for k, v in header.items() if k not in _NOT_COPIED}

    return ReferenceInfo(
        path=str(first_path),
        first_frame=first_number,
        last_frame=frames[-1][0],
        frame_count=len(frames),
        width=x1 - x0 + 1,
        height=y1 - y0 + 1,
        compression=_COMPRESSION_NAMES.get(header.get("compression")),
        pixel_type=_pixel_type(exr_file.channels()),
        timecode=_timecode_text(header["timeCode"]) if "timeCode" in header else "",
        frame_rate=frame_rate,
        colorspace=str(header.get("colorspace") or ""),
        extra_header=extra,
        data_window=data_window,
        display_window=display_window,
    )
