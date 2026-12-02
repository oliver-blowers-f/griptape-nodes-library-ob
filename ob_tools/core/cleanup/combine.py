"""Multilayer cleanup EXR: comp, plate and one layer per removed object.

Layout of each frame:
    R G B A                  the comp: every element merged over the plate (A = 1)
    PLATE.R/G/B              the plate the cleanup was made on
    <name>.R/G/B/A           each cleanup element: RGB is the whole clean patch, unpremultiplied
                             (so it can be re-matted in Nuke); A is the object's matte

`mattes` can still add MATTES.<name> channels for callers that want them; the cleanup job doesn't.

`rebuild_frame` remakes the comp from the layers already in a file, leaving out any element that
didn't work, so a bad object never means redoing the others.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from pathlib import Path

import numpy as np
import OpenEXR

from ob_tools.core.cleanup.objects import RESERVED

PLATE_LAYER = "PLATE"
MATTES_LAYER = "MATTES"
ELEMENTS_ATTR = "prepbuddy/cleanupElements"  # comma-separated element names, in merge order
PREMULT_ATTR = (
    "prepbuddy/elementsPremultiplied"  # "0" for unpremultiplied elements; missing = premultiplied (old files)
)

COMPRESSION = {
    "ZIP": OpenEXR.ZIP_COMPRESSION,
    "PIZ": OpenEXR.PIZ_COMPRESSION,
    "DWAA": OpenEXR.DWAA_COMPRESSION,
    "DWAB": OpenEXR.DWAB_COMPRESSION,
    "NONE": OpenEXR.NO_COMPRESSION,
}
_DTYPES = {"HALF": np.float16, "FLOAT": np.float32}
_WRITER_OWNED = {"channels", "chunkCount", "compression", "lineOrder", "tiles", "type", "version", "name", "view"}


class CombineError(ValueError):
    """Layers that can't be combined: wrong shapes, bad names, missing layers."""


def merge_over(plate_rgb: np.ndarray, elements: Iterable[np.ndarray], *, premultiplied: bool = False) -> np.ndarray:
    """'Over' of each RGBA element onto the plate, in order (later elements on top).

    Elements are unpremultiplied unless `premultiplied` (older cleanup files).
    """
    comp = np.array(plate_rgb[..., :3], dtype=np.float32, copy=True)
    for rgba in elements:
        rgba = np.asarray(rgba, dtype=np.float32)
        a = rgba[..., 3:4]
        fg = rgba[..., :3] if premultiplied else rgba[..., :3] * a
        comp = fg + comp * (1.0 - a)
    return comp


def _check_name(name: str) -> None:
    if not name or not name.replace("_", "").isalnum() or not name[0].isalpha() or name.lower() in RESERVED:
        raise CombineError(
            f"'{name}' can't be used as a layer name. Use letters, digits and _, starting with a letter."
        )


def build_channels(
    plate_rgb: np.ndarray,
    elements: Mapping[str, np.ndarray],
    mattes: Mapping[str, np.ndarray] | None = None,
    *,
    pixel_type: str = "HALF",
) -> dict[str, np.ndarray]:
    """EXR channel dict for one frame. `elements` keeps its order; that is the merge order."""
    plate_rgb = np.asarray(plate_rgb, dtype=np.float32)
    if plate_rgb.ndim != 3 or plate_rgb.shape[-1] < 3:
        raise CombineError(f"The plate must be (H, W, 3) or (H, W, 4), got {plate_rgb.shape}.")
    shape = plate_rgb.shape[:2]
    for name, rgba in elements.items():
        _check_name(name)
        if np.shape(rgba) != (*shape, 4):
            raise CombineError(f"Element '{name}' is {np.shape(rgba)}, the plate needs {(*shape, 4)}.")
    for name, matte in (mattes or {}).items():
        _check_name(name)
        if np.shape(matte) != shape:
            raise CombineError(f"Matte '{name}' is {np.shape(matte)}, the plate needs {shape}.")

    dtype = _DTYPES[pixel_type]
    comp = merge_over(plate_rgb, elements.values())
    channels: dict[str, np.ndarray] = {}
    for i, c in enumerate("RGB"):
        channels[c] = comp[..., i].astype(dtype)
        channels[f"{PLATE_LAYER}.{c}"] = plate_rgb[..., i].astype(dtype)
    channels["A"] = np.ones(shape, dtype=dtype)
    for name, matte in (mattes or {}).items():
        channels[f"{MATTES_LAYER}.{name}"] = np.asarray(matte, dtype=np.float32).astype(dtype)
    for name, rgba in elements.items():
        rgba = np.asarray(rgba, dtype=np.float32)
        for i, c in enumerate("RGBA"):
            channels[f"{name}.{c}"] = rgba[..., i].astype(dtype)
    return channels


def write_frame(
    path: Path,
    plate_rgb: np.ndarray,
    elements: Mapping[str, np.ndarray],
    mattes: Mapping[str, np.ndarray] | None = None,
    *,
    header: Mapping | None = None,
    pixel_type: str = "HALF",
    compression: str = "ZIP",
) -> Path:
    """Write one multilayer cleanup frame. `header` (e.g. the plate's) keeps windows and metadata."""
    channels = build_channels(plate_rgb, elements, mattes, pixel_type=pixel_type)
    out_header = {k: v for k, v in (header or {}).items() if k not in _WRITER_OWNED}
    out_header["type"] = OpenEXR.scanlineimage
    out_header["compression"] = COMPRESSION[compression]
    out_header[ELEMENTS_ATTR] = ",".join(elements)
    out_header[PREMULT_ATTR] = "0"
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File(out_header, channels).write(str(path))
    return path


def element_names(header: Mapping, channels: Iterable[str]) -> list[str]:
    """Element layers in a cleanup EXR, in merge order (from the header, else from the channels)."""
    channels = set(channels)
    listed = [n for n in str(header.get(ELEMENTS_ATTR, "") or "").split(",") if n]
    if listed:
        return [n for n in listed if f"{n}.A" in channels]
    layers = {c.rsplit(".", 1)[0] for c in channels if c.endswith(".A") and "." in c}
    return sorted(layers - {PLATE_LAYER, MATTES_LAYER})


def rebuild_frame(src: Path, dst: Path, *, drop: Iterable[str] = (), keep_dropped_layers: bool = True) -> list[str]:
    """Remake `src`'s comp without the elements in `drop` and write it to `dst`. Returns the elements used.

    Dropped layers stay in the file by default (so they can be put back later); the header's element
    list only names the ones in the comp.
    """
    exr = OpenEXR.File(str(src), separate_channels=True)
    header = exr.header()
    pixels = {name: ch.pixels for name, ch in exr.channels().items()}
    missing_plate = [c for c in "RGB" if f"{PLATE_LAYER}.{c}" not in pixels]
    if missing_plate:
        raise CombineError(f"{Path(src).name} has no {PLATE_LAYER} layer, so its comp can't be rebuilt.")
    drop = set(drop)
    names = element_names(header, pixels)
    unknown = drop - set(names)
    if unknown:
        raise CombineError(
            f"No element named {', '.join(sorted(unknown))} in {Path(src).name}. It has: {', '.join(names)}."
        )
    used = [n for n in names if n not in drop]
    plate = np.stack([pixels[f"{PLATE_LAYER}.{c}"].astype(np.float32) for c in "RGB"], axis=-1)
    elements = [np.stack([pixels[f"{n}.{c}"].astype(np.float32) for c in "RGBA"], axis=-1) for n in used]
    comp = merge_over(plate, elements, premultiplied=str(header.get(PREMULT_ATTR, "1")) != "0")
    dtype = pixels["R"].dtype
    for i, c in enumerate("RGB"):
        pixels[c] = comp[..., i].astype(dtype)
    if not keep_dropped_layers:
        for n in drop:
            for c in "RGBA":
                pixels.pop(f"{n}.{c}", None)
            pixels.pop(f"{MATTES_LAYER}.{n}", None)
    out_header = {k: v for k, v in header.items() if k not in _WRITER_OWNED}
    out_header["type"] = OpenEXR.scanlineimage
    out_header["compression"] = header.get("compression", OpenEXR.ZIP_COMPRESSION)
    out_header[ELEMENTS_ATTR] = ",".join(used)
    Path(dst).parent.mkdir(parents=True, exist_ok=True)
    OpenEXR.File(out_header, pixels).write(str(dst))
    return used
