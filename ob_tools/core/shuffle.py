"""Nuke-style Shuffle for EXR files: route channels from inputs A and B into an output layer.

Works like Nuke's Shuffle2: every channel of A passes through, and the four channels of the
output layer (red, green, blue, alpha) are each filled from a channel of A or B, from a
constant 0 or 1, or left unchanged.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import OpenEXR

from ob_tools.core.reference import frames_on_disk

UNCHANGED = "(unchanged)"
BLACK = "0"
WHITE = "1"
CONSTANTS = {BLACK: 0.0, WHITE: 1.0}

SAME_AS_A = "same as A"
PIXEL_TYPES = {"HALF": np.float16, "FLOAT": np.float32}

COMPRESSION = {
    "ZIP": OpenEXR.ZIP_COMPRESSION,
    "ZIPS": OpenEXR.ZIPS_COMPRESSION,
    "PIZ": OpenEXR.PIZ_COMPRESSION,
    "DWAA": OpenEXR.DWAA_COMPRESSION,
    "DWAB": OpenEXR.DWAB_COMPRESSION,
    "NONE": OpenEXR.NO_COMPRESSION,
}

# Written by the writer; everything else in A's header (windows, timecode, colourspace, custom
# metadata) is carried to the output.
_WRITER_OWNED = {"channels", "chunkCount", "compression", "lineOrder", "tiles", "type", "version", "name", "view"}

RGBA_LAYER = "rgba"
_SUFFIXES = ("R", "G", "B", "A")


class ShuffleError(ValueError):
    """Inputs or channel choices that can't be shuffled."""


def output_channel_names(layer: str) -> tuple[str, str, str, str]:
    """EXR channel names for the output layer's red, green, blue and alpha."""
    layer = (layer or RGBA_LAYER).strip()
    if layer.lower() == RGBA_LAYER:
        return _SUFFIXES  # type: ignore[return-value]
    return tuple(f"{layer}.{s}" for s in _SUFFIXES)  # type: ignore[return-value]


def source_label(source: str, channel: str) -> str:
    """Dropdown label for a channel of input A or B, e.g. 'A:matte.R'."""
    return f"{source}:{channel}"


def parse_choice(choice: str) -> tuple[str, str] | float | None:
    """('A'|'B', channel), a constant, or None for unchanged."""
    choice = (choice or UNCHANGED).strip()
    if choice == UNCHANGED:
        return None
    if choice in CONSTANTS:
        return CONSTANTS[choice]
    source, sep, channel = choice.partition(":")
    if not sep or source.upper() not in {"A", "B"} or not channel:
        raise ShuffleError(f"'{choice}' is not a channel choice. Use A:<channel>, B:<channel>, 0, 1 or {UNCHANGED}.")
    return source.upper(), channel


def channel_names(path: str) -> list[str]:
    """Channel names in the first frame of a file or sequence (header only, fast)."""
    frames = frames_on_disk(path)
    if not frames:
        return []
    header = OpenEXR.File(str(frames[0][1]), header_only=True).header()
    return sorted(c.name for c in header["channels"])


def dropdown_choices(a_channels: list[str], b_channels: list[str]) -> list[str]:
    return [
        UNCHANGED,
        *(source_label("A", c) for c in a_channels),
        *(source_label("B", c) for c in b_channels),
        BLACK,
        WHITE,
    ]


@dataclass(frozen=True)
class ShuffleSpec:
    """Which source feeds each channel of the output layer, and how to write the result."""

    layer: str = RGBA_LAYER
    red: str = "A:R"
    green: str = "A:G"
    blue: str = "A:B"
    alpha: str = UNCHANGED
    keep_a_channels: bool = True
    pixel_type: str = SAME_AS_A
    compression: str = SAME_AS_A
    extra_header: dict = field(default_factory=dict)

    def routes(self) -> list[tuple[str, tuple[str, str] | float | None]]:
        targets = output_channel_names(self.layer)
        return [
            (t, parse_choice(c)) for t, c in zip(targets, (self.red, self.green, self.blue, self.alpha), strict=True)
        ]

    def uses_b(self) -> bool:
        return any(isinstance(src, tuple) and src[0] == "B" for _, src in self.routes())

    def validate(self) -> None:
        self.routes()  # raises on a malformed choice
        if self.pixel_type != SAME_AS_A and self.pixel_type not in PIXEL_TYPES:
            raise ShuffleError(f"Unknown pixel_type '{self.pixel_type}'.")
        if self.compression != SAME_AS_A and self.compression not in COMPRESSION:
            raise ShuffleError(f"Unknown compression '{self.compression}'.")

    def describe(self) -> str:
        names = output_channel_names(self.layer)
        parts = [
            f"{n}<-{c}"
            for n, c in zip(names, (self.red, self.green, self.blue, self.alpha), strict=True)
            if c != UNCHANGED
        ]
        return ", ".join(parts) or "no channels changed"


def _read(path: Path) -> tuple[dict, dict[str, np.ndarray]]:
    exr_file = OpenEXR.File(str(path), separate_channels=True)
    return exr_file.header(), {name: ch.pixels for name, ch in exr_file.channels().items()}


def _window(header: dict) -> tuple[int, ...]:
    lo, hi = header["dataWindow"]
    return (*(int(v) for v in lo), *(int(v) for v in hi))


def shuffle_frame(a_path: Path, b_path: Path | None, out_path: Path, spec: ShuffleSpec) -> Path:
    """Shuffle one frame of A (and B) into `out_path`."""
    a_header, a_channels = _read(a_path)
    b_channels: dict[str, np.ndarray] = {}
    if b_path is not None:
        b_header, b_channels = _read(b_path)
        if _window(b_header) != _window(a_header):
            raise ShuffleError(
                f"B's data window {_window(b_header)} doesn't match A's {_window(a_header)} "
                f"({b_path.name} vs {a_path.name})."
            )

    out: dict[str, np.ndarray] = dict(a_channels) if spec.keep_a_channels else {}
    shape = next(iter(a_channels.values())).shape
    default_dtype = a_channels.get("R", next(iter(a_channels.values()))).dtype
    if default_dtype == np.uint32:
        default_dtype = np.dtype(np.float16)

    for target, src in spec.routes():
        if src is None:
            if not spec.keep_a_channels and target in a_channels:
                out[target] = a_channels[target]
            continue
        if isinstance(src, float):
            out[target] = np.full(shape, src, dtype=default_dtype)
            continue
        source, channel = src
        pool = a_channels if source == "A" else b_channels
        if source == "B" and b_path is None:
            raise ShuffleError(f"{target} is set to B:{channel} but no B input is connected.")
        if channel not in pool:
            frame = a_path if source == "A" else b_path
            raise ShuffleError(
                f"Channel '{channel}' is not in {source} ({frame.name}). It has: {', '.join(sorted(pool))}."  # type: ignore[union-attr]
            )
        # Copy: the same source channel may feed several outputs.
        out[target] = np.array(pool[channel], copy=True)

    if not out:
        raise ShuffleError("Nothing to write: no channels kept from A and none routed.")

    if spec.pixel_type in PIXEL_TYPES:
        dtype = PIXEL_TYPES[spec.pixel_type]
        out = {k: (v if v.dtype == np.uint32 else v.astype(dtype)) for k, v in out.items()}

    header = {k: v for k, v in a_header.items() if k not in _WRITER_OWNED}
    header |= spec.extra_header
    header["type"] = OpenEXR.scanlineimage
    header["compression"] = (
        a_header.get("compression", OpenEXR.ZIP_COMPRESSION)
        if spec.compression == SAME_AS_A
        else COMPRESSION[spec.compression]
    )
    out_path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File(header, out).write(str(out_path))
    return out_path


@dataclass(frozen=True)
class FramePair:
    number: int
    a: Path
    b: Path | None


def pair_frames(a: str, b: str | None) -> list[FramePair]:
    """Match A's frames with B's by frame number. A single-file B is used for every frame of A."""
    a_frames = frames_on_disk(a)
    if not a_frames:
        raise ShuffleError(f"No EXR files match A: '{a}'.")
    if not b:
        return [FramePair(n if n is not None else 1, p, None) for n, p in a_frames]
    b_frames = frames_on_disk(b)
    if not b_frames:
        raise ShuffleError(f"No EXR files match B: '{b}'.")
    if len(b_frames) == 1:
        return [FramePair(n if n is not None else 1, p, b_frames[0][1]) for n, p in a_frames]
    by_number = dict(b_frames)
    missing = [n for n, _ in a_frames if n not in by_number]
    if missing:
        shown = ", ".join(str(n) for n in missing[:10]) + (" ..." if len(missing) > 10 else "")
        raise ShuffleError(f"B has no frame for {len(missing)} of A's frames: {shown}.")
    return [FramePair(n, p, by_number[n]) for n, p in a_frames]
