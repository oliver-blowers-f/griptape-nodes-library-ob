"""Compositing node: the prep elements back over the plate, through the lens, regrained.

    Start Flow (elements, output_file, shot, task_description) -> Comp Regrain -> End Flow

Does what a compositor's recomp does in Nuke (Shuffle each element out, Premult, Merge, LensDistortion
redistort, Merge over the denoised plate, DasGrain) without the manual steps: DasGrain's Analyze is
done over 10 frames spread through the shot, and the grain sample box is picked automatically (the
flattest area the comp doesn't touch). See ob_tools.core.recomp and ob_tools.core.regrain.
"""

from __future__ import annotations

import logging
import re
from typing import Any

from griptape_nodes.exe_types.core_types import ParameterGroup, ParameterMode
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.exe_types.param_types.parameter_video import ParameterVideo
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core import recomp
from ob_tools.core import regrain as rg
from ob_tools.core.paths import coerce_path
from ob_tools.nodes.cleanup import _IN, _OUT, _CleanupNode, _ffmpeg, _local_file

logger = logging.getLogger("griptape_nodes")


def split_patterns(value: Any) -> list[str]:
    """Element EXR patterns from one string ('a.####.exr; b.####.exr', or one per line) or a list."""
    if isinstance(value, list | tuple):
        return [p for v in value for p in split_patterns(v)]
    text = "" if value is None else str(value)
    if ";" in text or "\n" in text:
        return [coerce_path(p) for p in re.split(r"[;\n]", text) if p.strip()]
    one = coerce_path(value)
    return [one] if one else []


class CompRegrain(_CleanupNode):
    """Merge the element EXRs over the denoised plate, redistort them and put the plate's grain back."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterString(
                name="elements",
                default_value="",
                tooltip="Element EXRs to comp (Cleanup, Object Replacement outputs), separated by ';' or one per "
                "line. The first goes under the others. Each frame's header names its plate, denoised plate "
                "and Lens output, so nothing else is needed. Leave empty to regrain a finished comp instead.",
                allowed_modes=_IN,
            )
        )
        for pname, tip in (
            ("plate", "Optional: the original plate (EXR #### pattern), where the grain comes from. Overrides "
             "the one the element EXRs name. Needed with 'comp'."),
            ("denoised", "Optional: the denoised plate (EXR #### pattern). Overrides the one the element EXRs "
             "name. Plate minus denoised is the grain; without it no grain is put back."),
            ("comp", "Optional: a finished comp (EXR #### pattern) to regrain as it is, instead of merging "
             "elements, e.g. one from Nuke. Needs 'plate' and 'denoised'."),
        ):  # fmt: skip
            self.add_parameter(ParameterString(name=pname, default_value="", tooltip=tip, allowed_modes=_IN))
        self.add_parameter(
            ParameterString(
                name="output_file",
                default_value="",
                tooltip="Where to write the comp: an EXR #### pattern.",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(ParameterString(name="shot", default_value="", tooltip="Shot name.", allowed_modes=_IN))
        self.add_parameter(
            ParameterString(
                name="task_description",
                default_value="",
                tooltip="Optional. 'grain box: x y r t @ frame' (DasGrain's box knob, in Nuke's y-up pixels) "
                "sets the grain sample box; otherwise it is picked automatically at run time (the flattest "
                "area the comp doesn't touch, over 10 frames) and given in grain_box.",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(
            ParameterInt(
                name="cell_size",
                default_value=rg.CELL_SIZE,
                tooltip="Size of the cells the sample grain is scattered in (DasGrain's 'cell size').",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(
            ParameterBool(
                name="keep_plate",
                default_value=True,
                tooltip="Where the comp didn't change anything, output the original plate's pixels exactly.",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(
            ParameterVideo(
                name="mask",
                tooltip="Optional: a mask video (white = change, e.g. Video Mask (SAM 3)'s masks) that limits the comp "
                "to where it is white. Outside it the original plate is kept. Frame 1 of the mask is the comp's "
                "first frame.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        with ParameterGroup(name="Mask", ui_options={"collapsed": True}) as group:
            ParameterInt(
                name="mask_grow",
                default_value=8,
                min_val=0,
                max_val=200,
                tooltip="Grow the mask by this many pixels, so the change covers the object's edge.",
                allowed_modes=_IN,
            )
            ParameterInt(
                name="mask_softness",
                default_value=12,
                min_val=0,
                max_val=200,
                tooltip="Soften the mask's edge over about this many pixels.",
                allowed_modes=_IN,
            )
        self.add_node_element(group)
        self.add_parameter(
            ParameterString(
                name="pixel_type",
                default_value="HALF",
                tooltip="EXR pixel type of the output.",
                allowed_modes=_IN,
                traits={Options(choices=["HALF", "FLOAT"])},
            )
        )
        self.add_parameter(
            ParameterString(name="output_path", default_value="", tooltip="The comp EXR pattern.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterString(name="nuke_script", default_value="", tooltip="The .nk script.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterString(
                name="grain_box",
                default_value="",
                tooltip="The grain sample box used, as DasGrain's box knob (x y r t, y up) @ frame.",
                allowed_modes=_OUT,
            )
        )
        self._add_status("comp")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        elements = split_patterns(self.get_parameter_value("elements"))
        out = coerce_path(self.get_parameter_value("output_file"))

        def progress(done: int, total: int, text: str) -> None:
            if done == total or done % 10 == 0:
                logger.info("Comp Regrain: %d/%d %s", done, total, text)

        try:
            if not out:
                raise recomp.CompError("No output_file. Give an EXR #### pattern to write the comp to.")
            limit = None
            mask_value = self.get_parameter_value("mask")
            if mask_value:
                mask_path = await to_thread(_local_file, mask_value)
                ffmpeg, _ = await to_thread(_ffmpeg)
                limit = recomp.LimitMask(
                    path=mask_path,
                    ffmpeg=ffmpeg,
                    grow=int(self.get_parameter_value("mask_grow") or 0),
                    softness=int(self.get_parameter_value("mask_softness") or 0),
                )
            result = await to_thread(
                recomp.run,
                elements,
                out,
                plate=coerce_path(self.get_parameter_value("plate")),
                denoised=coerce_path(self.get_parameter_value("denoised")),
                comp=coerce_path(self.get_parameter_value("comp")),
                shot=self._str("shot"),
                box_override=self._str("task_description"),
                cell_size=int(self.get_parameter_value("cell_size") or rg.CELL_SIZE),
                keep_plate=bool(self.get_parameter_value("keep_plate")),
                limit=limit,
                pixel_type=self._str("pixel_type") or "HALF",
                progress=progress,
            )
        except (recomp.CompError, rg.RegrainError, ValueError, OSError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Comp Regrain failed")
            self._fail(f"Comp Regrain failed: {e}")
            return
        self._out("output_path", result.output_pattern)
        self._out("nuke_script", result.nuke_script)
        self._out("grain_box", result.grain_box)
        self._ok(
            f"Wrote {result.frames} frame(s) to {result.output_pattern}; Nuke script {result.nuke_script}.\n"
            + "\n".join(result.notes)
        )
