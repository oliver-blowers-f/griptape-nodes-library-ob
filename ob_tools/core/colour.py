"""OpenColorIO handling for MOV to EXR: config lookup, input guessing and the transform.

Colourspace names default to those in the ACES studio config that ships inside
OpenColorIO 2.2+ (`ocio://studio-config-latest`), so the node works with no
`$OCIO` set. A studio config set through `$OCIO`, a path, or a connected
OCIOConfigArtifact takes over when present.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import numpy as np
import PyOpenColorIO as ocio

from ob_tools.core.video import VideoInfo

BUILTIN_CONFIG = "ocio://studio-config-latest"

MODE_COLORSPACE = "colorspace"
MODE_INVERSE_VIEW = "inverse display/view"
MODE_NONE = "none (raw values)"
MODE_CHOICES = [MODE_COLORSPACE, MODE_INVERSE_VIEW, MODE_NONE]

INPUT_AUTO = "auto (from file tags)"

DEFAULT_OUTPUT = "ACEScg"
DEFAULT_SRGB_INPUT = "sRGB Encoded Rec.709 (sRGB)"
DEFAULT_REC709_INPUT = "Gamma 2.4 Encoded Rec.709"
DEFAULT_DISPLAY = "Rec.1886 Rec.709 - Display"
DEFAULT_VIEW = "ACES 2.0 - SDR 100 nits (Rec.709)"

# (transfer, primaries) tag pairs -> ACES studio config colourspace. "" matches anything.
_TAG_GUESSES: list[tuple[str, str, str]] = [
    ("smpte2084", "", "Rec.2100-PQ - Display"),
    ("arib-std-b67", "", "Rec.2100-HLG - Display"),
    ("linear", "bt2020", "Linear Rec.2020"),
    ("linear", "", "Linear Rec.709 (sRGB)"),
    ("iec61966-2-1", "smpte432", "sRGB Encoded P3-D65"),
    ("iec61966-2-1", "", "sRGB Encoded Rec.709 (sRGB)"),
    ("gamma22", "", "Gamma 2.2 Encoded Rec.709"),
    ("bt709", "", DEFAULT_REC709_INPUT),
    ("smpte170m", "", DEFAULT_REC709_INPUT),
    ("bt2020-10", "", DEFAULT_REC709_INPUT),
]

# CIE xy chromaticities (R, G, B, white) for the EXR `chromaticities` header attribute.
_AP0 = (0.7347, 0.2653, 0.0, 1.0, 0.0001, -0.077, 0.32168, 0.33767)
_AP1 = (0.713, 0.293, 0.165, 0.830, 0.128, 0.044, 0.32168, 0.33767)
_REC709 = (0.64, 0.33, 0.30, 0.60, 0.15, 0.06, 0.3127, 0.3290)
_P3D65 = (0.680, 0.320, 0.265, 0.690, 0.150, 0.060, 0.3127, 0.3290)
_REC2020 = (0.708, 0.292, 0.170, 0.797, 0.131, 0.046, 0.3127, 0.3290)
_CHROMATICITIES = {
    "acescg": _AP1,
    "aces2065-1": _AP0,
    "linear rec.709 (srgb)": _REC709,
    "linear p3-d65": _P3D65,
    "linear rec.2020": _REC2020,
}


class ColourError(ValueError):
    """The OCIO config or a colourspace choice is unusable."""


def config_source(explicit_path: str | None = None) -> str:
    """Return the config to load: an explicit path, else $OCIO, else the built-in ACES config."""
    if explicit_path:
        return explicit_path
    return os.environ.get("OCIO", "").strip() or BUILTIN_CONFIG


def load_config(source: str) -> ocio.Config:
    try:
        return ocio.Config.CreateFromFile(source)
    except Exception as e:
        raise ColourError(f"Could not load OCIO config '{source}': {e}") from e


def colourspace_names(config: ocio.Config) -> list[str]:
    return list(config.getColorSpaceNames())


def display_names(config: ocio.Config) -> list[str]:
    return list(config.getDisplays())


def view_names(config: ocio.Config, display: str) -> list[str]:
    return list(config.getViews(display)) if display else []


def guess_input_colourspace(info: VideoInfo, config: ocio.Config) -> tuple[str, str]:
    """Guess the input colourspace from the video's colour tags.

    Returns (colourspace, reason). Untagged video is assumed to be Rec.709 with a
    2.4 gamma, the usual editorial delivery.
    """
    known = {name.lower(): name for name in colourspace_names(config)}
    for transfer, primaries, name in _TAG_GUESSES:
        if info.color_transfer == transfer and (not primaries or info.color_primaries == primaries):
            if name.lower() in known:
                return known[name.lower()], f"tagged transfer '{transfer}'"
            break
    if info.first_frame is not None and not info.color_transfer and DEFAULT_SRGB_INPUT.lower() in known:
        # Untagged PNG/JPEG/TIFF frames (e.g. written by a Nuke Write node) are normally sRGB.
        return known[DEFAULT_SRGB_INPUT.lower()], "untagged image sequence, assumed sRGB"
    if DEFAULT_REC709_INPUT.lower() in known:
        reason = "untagged video" if not info.color_transfer else f"unmapped transfer '{info.color_transfer}'"
        return known[DEFAULT_REC709_INPUT.lower()], f"{reason}, assumed Rec.709 gamma 2.4"
    raise ColourError(
        "Could not guess the input colourspace from the file's tags with this OCIO config. "
        "Pick input_colorspace explicitly."
    )


def _require_colourspace(config: ocio.Config, name: str, label: str) -> str:
    cs = config.getColorSpace(name)
    if cs is None:
        raise ColourError(f"{label} '{name}' is not in the OCIO config.")
    return cs.getName()


@dataclass(frozen=True)
class ColourPlan:
    """A resolved transform, ready to build a CPU processor."""

    mode: str
    input_colorspace: str
    output_colorspace: str
    display: str = ""
    view: str = ""
    note: str = ""

    def describe(self) -> str:
        if self.mode == MODE_NONE:
            return "no colour transform (raw decoded values)"
        if self.mode == MODE_INVERSE_VIEW:
            return f"inverse '{self.display}' / '{self.view}' -> '{self.output_colorspace}'"
        text = f"'{self.input_colorspace}' -> '{self.output_colorspace}'"
        return f"{text} ({self.note})" if self.note else text


def plan_transform(  # noqa: PLR0913
    config: ocio.Config,
    info: VideoInfo,
    *,
    mode: str,
    input_colorspace: str,
    output_colorspace: str,
    display: str = "",
    view: str = "",
) -> ColourPlan:
    """Validate the user's choices against the config and resolve 'auto'."""
    if mode == MODE_NONE:
        return ColourPlan(mode=mode, input_colorspace="", output_colorspace="")
    if mode not in MODE_CHOICES:
        raise ColourError(f"Unknown color_mode '{mode}'. Choose one of: {', '.join(MODE_CHOICES)}.")

    out = _require_colourspace(config, output_colorspace or DEFAULT_OUTPUT, "output_colorspace")

    if mode == MODE_INVERSE_VIEW:
        if display not in display_names(config):
            raise ColourError(f"Display '{display}' is not in the OCIO config.")
        if view not in view_names(config, display):
            raise ColourError(f"View '{view}' is not available for display '{display}'.")
        return ColourPlan(mode=mode, input_colorspace="", output_colorspace=out, display=display, view=view)

    note = ""
    if not input_colorspace or input_colorspace == INPUT_AUTO:
        src, note = guess_input_colourspace(info, config)
    else:
        src = _require_colourspace(config, input_colorspace, "input_colorspace")
    return ColourPlan(mode=mode, input_colorspace=src, output_colorspace=out, note=note)


def build_processor(
    config: ocio.Config, plan: ColourPlan, context_vars: dict[str, str] | None = None
) -> ocio.CPUProcessor | None:
    """Build the CPU processor for a plan, or None when no transform is needed."""
    if plan.mode == MODE_NONE:
        return None
    if plan.mode == MODE_INVERSE_VIEW:
        transform: ocio.Transform = ocio.DisplayViewTransform(
            src=plan.output_colorspace,
            display=plan.display,
            view=plan.view,
            direction=ocio.TRANSFORM_DIR_INVERSE,
        )
    else:
        if plan.input_colorspace == plan.output_colorspace:
            return None
        transform = ocio.ColorSpaceTransform(src=plan.input_colorspace, dst=plan.output_colorspace)

    context = config.getCurrentContext()
    if context_vars:
        context = context.createEditableCopy()
        for key, value in context_vars.items():
            context[key] = str(value)
    try:
        processor = config.getProcessor(context, transform, ocio.TRANSFORM_DIR_FORWARD)
    except Exception as e:
        raise ColourError(f"OCIO could not build the transform {plan.describe()}: {e}") from e
    return processor.getDefaultCPUProcessor()


def apply(processor: ocio.CPUProcessor | None, rgb: np.ndarray) -> np.ndarray:
    """Apply the processor in place to a contiguous (H, W, 3) float32 array and return it."""
    if processor is not None:
        processor.applyRGB(rgb)
    return rgb


def chromaticities_for(colourspace: str) -> tuple[float, ...] | None:
    """EXR chromaticities for well-known linear output spaces, else None."""
    return _CHROMATICITIES.get(colourspace.lower())
