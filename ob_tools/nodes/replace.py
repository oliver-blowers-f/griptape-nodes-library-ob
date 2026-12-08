"""Object replacement nodes: keep the edited look, write the look for approval, start the video pass.

Replacement Look workflow (edit loop): Cleanup Edit Item -> Nano Banana (still + change) -> Replace
Look (keeps the still, sized for LTX); then Replace Look Merge writes the look EXR to approve.

Object Replacement workflow: Replace Video Prep (reads the approved look) -> For Each: Cleanup Edit
Item -> LTX Shot Edit -> Cleanup Element; then Cleanup Merge, as for cleanup.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Any

from griptape.artifacts.image_url_artifact import ImageUrlArtifact
from griptape_nodes.exe_types.core_types import Parameter, ParameterMode
from griptape_nodes.exe_types.param_types.parameter_image import ParameterImage
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core.cleanup import job as cj
from ob_tools.core.cleanup import look as lk
from ob_tools.core.paths import coerce_path
from ob_tools.nodes.cleanup import _IN, _OUT, _CleanupNode, _local_file

logger = logging.getLogger("griptape_nodes")


class ReplaceLook(_CleanupNode):
    """Keep one object's edited still (its new look), made exactly its clip's size for LTX."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="item",
                type="any",
                input_types=["any"],
                default_value=None,
                tooltip="Cleanup Edit Item's item_out.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            ParameterImage(
                name="edited_image",
                tooltip="The image model's edited still (e.g. Nano Banana's image).",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            ParameterImage(name="look", tooltip="The look still, at the clip's size.", allowed_modes=_OUT)
        )
        self.add_parameter(ParameterString(name="name", default_value="", allowed_modes=_OUT))
        self._add_status("look")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            item = self.get_parameter_value("item")
            job = await to_thread(cj.load_job, str(cj.item_dict(item).get("job") or ""))
            name = cj.item_name(item)
            if not name:
                raise cj.CleanupError("No object. Connect Cleanup Edit Item's item_out to 'item'.")
            edited = await to_thread(_local_file, self.get_parameter_value("edited_image"), ".png")
            if not edited:
                raise cj.CleanupError(
                    f"No edited still for '{name}': the image model gave none. It may have refused the change "
                    "(its error is in the log just above, e.g. content moderation); otherwise connect the image "
                    "model's image here."
                )
            path, note = await to_thread(lk.save_look, job, name, edited)
        except (cj.CleanupError, lk.LookError, ValueError, OSError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Replace Look failed")
            self._fail(f"Replace Look failed: {e}")
            return
        self._out("look", ImageUrlArtifact(value=path, name=Path(path).name))
        self._out("name", name)
        self._ok(f"{name}: look saved to {path}" + (f" ({note})" if note else ""))


class ReplaceLookMerge(_CleanupNode):
    """Write the looks for approval: each object's edited still comped over its plate frame (full frame,
    linear, layers like cleanup) at the task's output, with look.json beside it for the video pass."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_job_input()
        self.add_parameter(
            Parameter(
                name="wait_for",
                type="any",
                input_types=["any"],
                default_value=None,
                tooltip="Connect the look loop's results so this runs after it.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            ParameterString(name="output_path", default_value="", tooltip="The look EXR sequence.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterString(name="elements", default_value="", tooltip="Objects with a look.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterString(name="missing", default_value="", tooltip="Objects with no look.", allowed_modes=_OUT)
        )
        self._add_status("look merge")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            job = await to_thread(self._job)
            names = [o["name"] for o in job.objects]
            pattern, notes, missing = await to_thread(lk.write_look, job, job.output_pattern, names)
        except (cj.CleanupError, lk.LookError, ValueError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Replace Look Merge failed")
            self._fail(f"Replace Look Merge failed: {e}")
            return
        used = [n for n in [o["name"] for o in job.objects] if n not in missing]
        self._out("output_path", pattern)
        self._out("elements", ",".join(used))
        self._out("missing", ",".join(missing))
        self._ok(f"Look written to {pattern}:\n" + "\n".join(f"  {n}" for n in notes))


class ReplaceVideoPrep(_CleanupNode):
    """Start the video pass from an approved look: the look's job, set to write this task's output,
    and one item per object (crop clip, look still, keyframe time, change) for the edit loop."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterString(
                name="look",
                default_value="",
                tooltip="The approved Replacement Look output (its EXR path; look.json sits beside it).",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(ParameterString(name="shot", default_value="", tooltip="Shot name.", allowed_modes=_IN))
        self.add_parameter(
            ParameterString(
                name="output_file",
                default_value="",
                tooltip="Where the replacement EXR goes (#### path). Blank: ../replace/<shot>_replace.####.exr beside the plate.",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(
            Parameter(
                name="ready",
                type="list",
                output_type="list",
                default_value=[],
                tooltip="One item per object with an approved look, for the edit loop's For Each.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(ParameterInt(name="ready_count", default_value=0, allowed_modes=_OUT))
        self.add_parameter(
            ParameterString(
                name="job", default_value="", tooltip="Path to job.json, for Cleanup Merge.", allowed_modes=_OUT
            )
        )
        self.add_parameter(
            ParameterString(
                name="failed",
                default_value="",
                multiline=True,
                tooltip="Objects left out, and why.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(
            ParameterString(
                name="output_path", default_value="", tooltip="Where the EXR will be written.", allowed_modes=_OUT
            )
        )
        self._add_status("video prep")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            look = coerce_path(self.get_parameter_value("look"))
            if not look:
                raise lk.LookError("No look. Connect the approved Replacement Look output.")
            job, ready, failed = await to_thread(
                lk.video_items, look, coerce_path(self.get_parameter_value("output_file")), self._str("shot")
            )
        except (cj.CleanupError, lk.LookError, ValueError, OSError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Replace Video Prep failed")
            self._fail(f"Replace Video Prep failed: {e}")
            return
        for i in ready:  # LTX Shot Edit bills per second of clip; the Flow bridge prices it from these lines
            logger.info("Replace Video Prep: %s clip_seconds=%.3f", i["name"], i["clip_seconds"])
        failed_text = "\n".join(f"{n}: {why}" for n, why in failed)
        self._out("ready", ready)
        self._out("ready_count", len(ready))
        self._out("job", job.job_path)
        self._out("failed", failed_text)
        self._out("output_path", job.output_pattern)
        if not ready:
            self._fail("No object has an approved look, so nothing was edited:\n" + failed_text)
            return
        listing = "\n".join(f"  {i['name']}: {i['edit_prompt']} (still at {i['keyframe_time']}s)" for i in ready)
        self._ok(f"Objects to carry through the shot:\n{listing}" + (f"\nLeft out:\n{failed_text}" if failed else ""))
