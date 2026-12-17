"""Finish HDR + Grain: the comp of a full-frame shot: LTX HDR parts joined, lens and delivery size, the plate's grain."""

from __future__ import annotations

import logging
import re
from typing import Any

from griptape_nodes.exe_types.core_types import Parameter, ParameterMode
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core import finish
from ob_tools.core.paths import coerce_path
from ob_tools.nodes.cleanup import _IN, _OUT, _CleanupNode

logger = logging.getLogger("griptape_nodes")


class FinishHDRGrain(_CleanupNode):
    """Write a version again in HDR and/or with film grain: same frames, size, overscan and level."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(ParameterString(name="source_exr", default_value="", allowed_modes=_IN,
                                           tooltip="The version to finish: EXR #### pattern. Gives the frame numbers, size and level."))
        for i in (1, 2):
            self.add_parameter(Parameter(name=f"hdr_part_{i}", type="any", input_types=["any"], default_value=None, allowed_modes={ParameterMode.INPUT},
                                         tooltip=f"LTX Video to Video HDR's EXR sequence, part {i}. Leave both empty for grain only."))
        grain = ParameterString(name="grain", default_value="light", tooltip="How much film grain to add.", allowed_modes=_IN)
        grain.add_trait(Options(choices=list(finish.GRAIN)))
        self.add_parameter(grain)
        for name, tip in (("grain_plate", "A plate whose grain to use: EXR #### pattern. Empty: made-up film grain."),
                          ("grain_clean", "The denoised version of that plate."),
                          ("redistort_stmap", "The Lens task's redistort STMap, when the shot was made on the undistorted plate."),
                          ("delivery_size", "Width x height of the finished comp, e.g. 2560x1440. Empty: the version keeps its own frame and overscan.")):
            self.add_parameter(ParameterString(name=name, default_value="", allowed_modes=_IN, tooltip=tip))
        self.add_parameter(ParameterString(name="output_file", default_value="", allowed_modes=_IN, tooltip="Absolute EXR #### pattern to write."))
        self.add_parameter(ParameterString(name="output_path", default_value="", allowed_modes=_OUT, tooltip="The written EXR #### pattern."))
        self._add_status("finish")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        self._out("output_path", "")
        parts = [p for p in (coerce_path(self.get_parameter_value(f"hdr_part_{i}")) for i in (1, 2)) if p]
        output, size = self._str("output_file"), re.fullmatch(r"(\d+)\s*x\s*(\d+)", self._str("delivery_size").strip())
        try:
            result = await to_thread(finish.run, coerce_path(self.get_parameter_value("source_exr")), parts, output, self._str("grain") or "none",
                                     stmap=self._str("redistort_stmap").strip(), plate=self._str("grain_plate").strip(), clean=self._str("grain_clean").strip(),
                                     size=(int(size[1]), int(size[2])) if size else None, comp=bool(size))
        except (ValueError, OSError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Finish HDR + Grain failed")
            self._fail(f"Finish HDR + Grain failed: {e}")
            return
        self._out("output_path", result.output_pattern)
        self._ok(result.describe())
