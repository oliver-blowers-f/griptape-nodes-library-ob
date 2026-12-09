"""Cleanup nodes: remove one or more objects from a plate with SAM 3 and a video edit model.

A cleanup workflow wires them like this:

    Cleanup Prep ── proxy_video ─────────────┐
         │ objects                            ▼
         └─► For Each ─► Cleanup Object ─► Video Mask (SAM 3) ─► Cleanup Crop
                                                                            │ video, edit_prompt
                              Retry ┌─────────────────────────────────────────┘
                                    ▼
                              FLUX Video Edit ─► Cleanup Element
    (loop done) ─► Cleanup Merge ─► layered EXR + Nuke script

Every node takes the `job` path from Cleanup Prep, so they share one work folder and the order of
objects never has to be matched up by hand.
"""

from __future__ import annotations

import logging
import tempfile
from pathlib import Path
from typing import Any

from griptape.artifacts.image_url_artifact import ImageUrlArtifact
from griptape.artifacts.video_url_artifact import VideoUrlArtifact
from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_float import ParameterFloat
from griptape_nodes.exe_types.param_types.parameter_image import ParameterImage
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.exe_types.param_types.parameter_video import ParameterVideo
from griptape_nodes.files.file import File
from griptape_nodes.traits.file_system_picker import FileSystemPicker
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core import colour
from ob_tools.core.cleanup import brief
from ob_tools.core.cleanup import job as cj
from ob_tools.core.cleanup.objects import detector_prompt
from ob_tools.core.paths import coerce_path

logger = logging.getLogger("griptape_nodes")

_IN = {ParameterMode.INPUT, ParameterMode.PROPERTY}
_OUT = {ParameterMode.OUTPUT}


def _ffmpeg() -> tuple[str, str]:
    # static_ffmpeg is installed by the library loader from the manifest's pip dependencies.
    from static_ffmpeg import run  # type: ignore[import-untyped]  # noqa: PLC0415

    return run.get_or_fetch_platform_executables_else_raise()


def _local_file(value: Any, suffix: str = ".mp4") -> str:
    """A local path for a video input (path, artifact, dict, URL). Downloads it if it isn't on disk."""
    raw = coerce_path(value)
    if not raw:
        return ""
    if Path(raw).expanduser().is_file():
        return str(Path(raw).expanduser())
    try:
        resolved = File(raw).resolve()
        if resolved and Path(resolved).is_file():
            return resolved
    except Exception:  # noqa: BLE001 - fall through to reading the bytes
        logger.debug("Could not resolve %s to a local file", raw, exc_info=True)
    data = File(raw).read_bytes()
    tmp = tempfile.NamedTemporaryFile(prefix="ob_cleanup_", suffix=suffix, delete=False)  # noqa: SIM115
    tmp.write(data)
    tmp.close()
    return tmp.name


def _video_list(value: Any) -> list[str]:
    if value is None or value == "":
        return []
    items = value if isinstance(value, list | tuple) else [value]
    return [p for p in (_local_file(v) for v in items) if p]


def _float_or(value: object, default: float) -> float:
    """The value as a float, or `default` when it is unset (0 is kept: it means no limit)."""
    return default if value is None or value == "" else float(value)


class _CleanupNode(SuccessFailureNode):
    """Shared bits: the job input, status handling, plain str outputs."""

    def _add_job_input(self) -> None:
        self._job_param = ParameterString(
            name="job",
            default_value="",
            tooltip="The job from Cleanup Prep (path to its job.json). Optional when 'item' comes from Cleanup Prep's objects.",
            allowed_modes=_IN,
        )
        self.add_parameter(self._job_param)

    def _add_status(self, what: str) -> None:
        self._create_status_parameters(
            result_details_tooltip=f"Details about the {what}",
            result_details_placeholder=f"{what.capitalize()} details will appear here.",
            parameter_group_initially_collapsed=True,
        )

    def _job(self) -> cj.Job:
        path = str(self.get_parameter_value("job") or "").strip()
        if not path and self.get_parameter_by_name("item") is not None:
            path = str(cj.item_dict(self.get_parameter_value("item")).get("job") or "")
        return cj.load_job(path)

    def _out(self, name: str, value: Any) -> None:
        self.parameter_output_values[name] = value
        self.publish_update_to_parameter(name, value)

    def _fail(self, details: str) -> None:
        self._set_status_results(was_successful=False, result_details=details)
        logger.error("%s: %s", self.name, details)

    def _ok(self, details: str) -> None:
        self._set_status_results(was_successful=True, result_details=details)
        logger.info("%s: %s", self.name, details)

    def _str(self, name: str) -> str:
        value = self.get_parameter_value(name)
        return "" if value is None else str(value).strip()


# ----------------------------------------------------------------------------------- Brief


class CleanupBrief(_CleanupNode):
    """Get client notes ready for a vision agent: a reference image of the plate and the agent's prompt.

    Wire it Start Flow -> Cleanup Brief -> Describe Image (Claude; image + prompt) -> Cleanup Brief
    Check -> Cleanup Prep. The agent turns "please remove the buoys" into the 'name: prompt' lines
    the detector and the video edit model work with.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterString(
                name="plate",
                default_value="",
                tooltip="The plate to clean: an EXR #### sequence (the same one Cleanup Prep gets).",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(
            ParameterString(
                name="notes",
                default_value="",
                multiline=True,
                tooltip="The client's notes, as written, e.g. 'Please remove the buoys and their ropes'.",
                placeholder_text="Please remove the buoys and the ropes.",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(ParameterString(name="shot", default_value="", tooltip="Shot name.", allowed_modes=_IN))
        self.add_parameter(
            ParameterString(
                name="output_file",
                default_value="",
                tooltip="The cleanup EXR path given to Cleanup Prep; the reference image goes in its work folder.",
                allowed_modes=_IN,
            )
        )
        with ParameterGroup(name="Settings", ui_options={"collapsed": True}) as settings:
            ParameterString(name="input_colorspace", default_value=cj.djob.AUTO, allowed_modes=_IN)
            ParameterInt(name="start_frame", default_value=0, min_val=0, allowed_modes=_IN)
            ParameterInt(name="max_frames", default_value=0, min_val=0, allowed_modes=_IN)
            ParameterString(
                name="instructions",
                default_value=brief.INSTRUCTIONS,
                multiline=True,
                tooltip="The agent's prompt. {notes}, {shot} and {frames} are filled in. Left as it is, mode 'replace' uses the object replacement prompt instead.",
                allowed_modes=_IN,
            )
            ParameterString(
                name="mode",
                default_value="cleanup",
                tooltip="cleanup: remove objects. replace: object replacement (change an object's look; lines are 'name: prompt | change').",
                allowed_modes=_IN,
                traits={Options(choices=["cleanup", "replace"])},
            )
        self.add_node_element(settings)
        self.add_parameter(
            ParameterImage(
                name="reference_image",
                tooltip="First, middle and last frame of the plate, for the agent to look at.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(
            ParameterString(
                name="prompt", default_value="", multiline=True, tooltip="The agent's prompt.", allowed_modes=_OUT
            )
        )
        self._add_status("brief")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        plate = coerce_path(self.get_parameter_value("plate"))
        notes = self._str("notes")
        try:
            if not plate:
                raise brief.BriefError("No plate. Enter an EXR #### sequence path or connect one.")
            if not notes:
                raise brief.BriefError("No client notes. Put what to remove in the task's description in Flow.")
            _, work = cj.output_and_work_dir(
                plate, coerce_path(self.get_parameter_value("output_file")), self._str("shot")
            )
            sheet, frames = await to_thread(
                brief.reference_sheet,
                plate,
                work / "brief.jpg",
                input_colorspace=self._str("input_colorspace") or cj.djob.AUTO,
                start_frame=int(self.get_parameter_value("start_frame") or 0),
                max_frames=int(self.get_parameter_value("max_frames") or 0),
            )
            template = self._str("instructions") or brief.INSTRUCTIONS
            if template.strip() == brief.INSTRUCTIONS.strip():
                template = brief.MODES.get(self._str("mode") or "cleanup", brief.INSTRUCTIONS)
            prompt = template.replace("{notes}", notes).replace("{shot}", self._str("shot") or "this shot")
            prompt = prompt.replace("{frames}", ", ".join(str(f) for f in frames))
        except (brief.BriefError, cj.CleanupError, ValueError, OSError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Cleanup Brief failed")
            self._fail(f"Cleanup Brief failed: {e}")
            return
        self._out("reference_image", ImageUrlArtifact(value=str(sheet), name=sheet.name))
        self._out("prompt", prompt)
        self._ok(f"Reference image of frames {', '.join(map(str, frames))}: {sheet}\nNotes: {notes}")


class CleanupBriefCheck(_CleanupNode):
    """Read the agent's reply: keep its 'name: prompt' lines for Cleanup Prep, list what it skipped."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterString(
                name="reply",
                default_value="",
                multiline=True,
                tooltip="The agent's reply (Describe Image output).",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(
            ParameterString(
                name="mode",
                default_value="cleanup",
                tooltip="cleanup: remove objects. replace: object replacement (change an object's look; lines are 'name: prompt | change').",
                allowed_modes=_IN,
                traits={Options(choices=["cleanup", "replace"])},
            )
        )
        self.add_parameter(
            ParameterString(
                name="task_description",
                default_value="",
                multiline=True,
                tooltip="The objects to remove, one 'name: prompt' per line. Connect to Cleanup Prep.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(
            ParameterString(
                name="skipped",
                default_value="",
                multiline=True,
                tooltip="Notes the agent didn't turn into a removal, and why.",
                allowed_modes=_OUT,
            )
        )
        self._add_status("check")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        reply = self.get_parameter_value("reply")
        try:
            description, skipped = brief.read_reply(str(reply or ""))
            cj.parse_objects(description)  # the same check Cleanup Prep makes
            if self._str("mode") == "replace":
                brief.check_changes(description)
        except (brief.BriefError, ValueError) as e:
            self._fail(str(e))
            return
        self._out("task_description", description)
        self._out("skipped", "\n".join(skipped))
        lines = "\n".join(f"  {d}" for d in description.splitlines())
        self._ok(f"Objects:\n{lines}" + (f"\nSkipped: {'; '.join(skipped)}" if skipped else ""))


# ------------------------------------------------------------------------------------ Prep


class CleanupPrep(_CleanupNode):
    """Read the objects to remove and make a proxy of the plate for SAM 3.

    task_description takes one object per line or separated by ';'. Name an object with
    'name: prompt' (e.g. 'boom_mic: boom microphone'); the name becomes its EXR layer.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        with ParameterGroup(name="Input") as group:
            self._plate = ParameterString(
                name="plate",
                display_name="Plate (EXR sequence)",
                default_value="",
                tooltip="The plate to clean: an EXR #### sequence, usually the undistorted denoised plate.",
                allowed_modes=_IN,
            )
            self._plate.add_trait(FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".exr"]))
            ParameterString(
                name="task_description",
                default_value="",
                multiline=True,
                tooltip="What to remove: one object per line or ';'. Optional 'name: prompt', e.g. 'boom_mic: boom microphone'.",
                placeholder_text="boom_mic: boom microphone top left; tracking markers on the wall",
                allowed_modes=_IN,
            )
            ParameterString(
                name="input_colorspace",
                default_value=cj.djob.AUTO,
                tooltip="The plate's colourspace. 'auto' reads the EXR's colorspace tag, else assumes ACEScg.",
                allowed_modes=_IN,
                traits={
                    Options(choices=[cj.djob.AUTO, colour.DEFAULT_OUTPUT, "ACEScct", "ACES2065-1"], allow_custom=True)
                },
            )
            ParameterInt(
                name="start_frame",
                default_value=0,
                min_val=0,
                tooltip="Skip this many frames (from 0).",
                allowed_modes=_IN,
            )
            ParameterInt(
                name="max_frames", default_value=0, min_val=0, tooltip="Frames to clean. 0 = all.", allowed_modes=_IN
            )
            ParameterString(
                name="shot",
                default_value="",
                tooltip="Shot name, used in file names and the Nuke script.",
                allowed_modes=_IN,
            )
        self.add_node_element(group)

        with ParameterGroup(name="Settings", ui_options={"collapsed": True}) as settings:
            ParameterInt(
                name="proxy_width",
                default_value=1280,
                min_val=256,
                max_val=4096,
                tooltip="Width of the proxy video SAM 3 sees. Smaller is faster; 1280 is plenty for most objects.",
                allowed_modes=_IN,
            )
            ParameterString(
                name="edit_prompt",
                default_value=cj.DEFAULT_EDIT_PROMPT,
                multiline=True,
                tooltip="Instruction for the video edit model. {prompt} becomes each object's description.",
                allowed_modes=_IN,
            )
            ParameterString(
                name="redistort_stmap",
                default_value="",
                tooltip="Optional redistort STMap from Lens Undistort. The Nuke script then also puts the comp back through the lens.",
                allowed_modes=_IN,
            )
            ParameterString(
                name="pixel_type", default_value="HALF", allowed_modes=_IN, traits={Options(choices=["HALF", "FLOAT"])}
            )
            ParameterString(
                name="compression",
                default_value="ZIP",
                allowed_modes=_IN,
                traits={Options(choices=list(cj.combine.COMPRESSION))},
            )
            ParameterString(
                name="mode",
                default_value="cleanup",
                tooltip="cleanup: remove objects. replace: object replacement (change an object's look; lines are 'name: prompt | change').",
                allowed_modes=_IN,
                traits={Options(choices=["cleanup", "replace"])},
            )
            ParameterBool(
                name="redo_all",
                default_value=False,
                tooltip=(
                    "Off: running again on the same output keeps objects that already finished and only redoes "
                    "the rest (failed ones, or ones whose prompt changed). On: redo every object."
                ),
                allowed_modes=_IN,
            )
        self.add_node_element(settings)

        self.add_parameter(
            ParameterString(
                name="output_file",
                default_value="",
                tooltip=(
                    "Where the cleanup EXR goes: an absolute #### path. Blank writes ../cleanup/<shot>_cleanup.####.exr "
                    "next to the plate's folder. The work folder (proxy, crops, elements) sits beside it."
                ),
                allowed_modes=_IN,
            )
        )

        self.add_parameter(
            ParameterVideo(name="proxy_video", tooltip="Proxy of the plate for SAM 3.", allowed_modes=_OUT)
        )
        self.add_parameter(
            Parameter(
                name="objects",
                type="list",
                output_type="list",
                default_value=[],
                tooltip="One item per object (name, prompt, edit_prompt). Feed it to a For Each.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(
            ParameterString(
                name="job",
                default_value="",
                tooltip="Path to job.json. Connect it to every other cleanup node.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(ParameterInt(name="object_count", default_value=0, allowed_modes=_OUT))
        self.add_parameter(
            ParameterString(
                name="output_path",
                default_value="",
                tooltip="Where the cleanup EXR will be written.",
                allowed_modes=_OUT,
            )
        )
        self._add_status("cleanup prep")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        plate = coerce_path(self.get_parameter_value("plate"))
        if not plate:
            self._fail("No plate. Enter an EXR #### sequence path or connect one.")
            return
        try:
            ffmpeg, _ = await to_thread(_ffmpeg)
            job = await to_thread(
                cj.prepare,
                plate=File(plate).resolve() if "://" in plate else plate,
                description=self._str("task_description"),
                ffmpeg=ffmpeg,
                output_pattern=coerce_path(self.get_parameter_value("output_file")),
                input_colorspace=self._str("input_colorspace") or cj.djob.AUTO,
                start_frame=int(self.get_parameter_value("start_frame") or 0),
                max_frames=int(self.get_parameter_value("max_frames") or 0),
                proxy_width=int(self.get_parameter_value("proxy_width") or 1280),
                shot=self._str("shot"),
                redistort_stmap=coerce_path(self.get_parameter_value("redistort_stmap")),
                edit_prompt=(
                    ""
                    if self._str("mode") == "replace" and self._str("edit_prompt") == cj.DEFAULT_EDIT_PROMPT.strip()
                    else self._str("edit_prompt")
                ),
                mode=self._str("mode") or "cleanup",
                pixel_type=self._str("pixel_type") or "HALF",
                compression=self._str("compression") or "ZIP",
            )
        except (cj.CleanupError, ValueError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Cleanup Prep failed")
            self._fail(f"Cleanup Prep failed: {e}")
            return
        self._out("proxy_video", VideoUrlArtifact(value=job.proxy_video, name=Path(job.proxy_video).name))
        redo = bool(self.get_parameter_value("redo_all"))
        if redo:
            for o in job.objects:
                marker = job.object_dir(o["name"]) / "element.json"
                if marker.is_file():
                    marker.unlink()
        items = job.items(pending_only=True)
        self._out("objects", items)
        self._out("job", job.job_path)
        self._out("object_count", len(job.objects))
        self._out("output_path", job.output_pattern)
        todo = {i["name"] for i in items}
        listing = "\n".join(
            f"  {o.describe()}" + ("" if o.name in todo else "  (done in an earlier run, kept)")
            for o in job.cleanup_objects()
        )
        self._ok(
            f"{len(job.objects)} object(s) to remove from {len(job.frames)} frame(s):\n{listing}\n"
            f"Proxy {job.proxy_size[0]}x{job.proxy_size[1]}; {'; '.join(job.notes)}.\nOutput: {job.output_pattern}"
        )


# ---------------------------------------------------------------------------------- Object


class CleanupObject(_CleanupNode):
    """Unpack one For Each item from Cleanup Prep: the object's prompt for the mask node, the plate proxy, the job."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="item",
                type="any",
                input_types=["any"],
                default_value=None,
                tooltip="The For Each current_item from Cleanup Prep's objects.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            ParameterString(
                name="prompt",
                default_value="",
                tooltip="What to segment, for the mask node: lower case and ending in '.', as Grounding DINO expects.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(
            ParameterVideo(name="proxy_video", tooltip="The plate proxy, for the mask node.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterString(
                name="name", default_value="", tooltip="The object's name (its EXR layer).", allowed_modes=_OUT
            )
        )
        self.add_parameter(ParameterString(name="edit_prompt", default_value="", allowed_modes=_OUT))
        self.add_parameter(ParameterString(name="job_path", default_value="", allowed_modes=_OUT))
        self._add_status("object")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        item = cj.item_dict(self.get_parameter_value("item"))
        if not item.get("name") or not item.get("job"):
            self._fail("'item' isn't an object from Cleanup Prep. Connect the For Each current_item.")
            return
        proxy = str(item.get("proxy_video") or "")
        self._out("prompt", detector_prompt(str(item.get("prompt") or "")))
        self._out("proxy_video", VideoUrlArtifact(value=proxy, name=Path(proxy).name))
        self._out("name", str(item["name"]))
        self._out("edit_prompt", str(item.get("edit_prompt") or ""))
        self._out("job_path", str(item["job"]))
        self._ok(f"{item['name']}: {item.get('prompt')}")


# ------------------------------------------------------------------------------------ Crop


class CleanupCrop(_CleanupNode):
    """Join SAM 3's masks for one object and cut a padded box of the plate around it as an MP4.

    The MP4 goes to the video edit model (e.g. FLUX Video Edit) together with edit_prompt.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_job_input()
        self.add_parameter(
            Parameter(
                name="item",
                type="any",
                input_types=["any"],
                default_value=None,
                tooltip="The For Each current_item from Cleanup Prep's objects (or an object name).",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            Parameter(
                name="masks",
                type="list",
                input_types=["list", "list[VideoUrlArtifact]", "VideoUrlArtifact", "str"],
                default_value=[],
                tooltip="SAM3 Segment Video's output_masks for this object. Several masks (e.g. many markers) are joined.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        with ParameterGroup(name="Settings", ui_options={"collapsed": True}) as settings:
            ParameterFloat(
                name="padding",
                default_value=0.5,
                min_val=0.0,
                max_val=3.0,
                tooltip="Extra plate around the object, as a fraction of its size, so the model sees the background.",
                allowed_modes=_IN,
            )
            ParameterInt(
                name="max_edit_size",
                default_value=1920,
                min_val=256,
                max_val=4096,
                tooltip="Longest side of the clip sent to the edit model. Bigger crops are scaled down.",
                allowed_modes=_IN,
            )
            ParameterFloat(
                name="max_seconds",
                default_value=15.0,
                min_val=1.0,
                max_val=120.0,
                tooltip="Longest clip the edit model takes (FLUX Video Edit: 15 s). Longer shots are played faster to fit.",
                allowed_modes=_IN,
            )
            ParameterFloat(
                name="max_mask_fraction",
                default_value=0.25,
                min_val=0.0,
                max_val=1.0,
                tooltip="Refuse an object whose mask covers more than this fraction of the frame on a typical frame: the prompt has probably found the background (e.g. the water). 0 = no limit.",
                allowed_modes=_IN,
            )
            ParameterInt(
                name="max_tiles",
                default_value=1,
                min_val=1,
                max_val=4,
                tooltip="Split a big crop (one the edit model would shrink, e.g. a long track) into up to this many overlapping tiles, each edited at full resolution and joined again in Cleanup Element. Sharper fill on wide crops. Each tile is its own paid edit. 1 = off.",
                allowed_modes=_IN,
            )
        self.add_node_element(settings)
        self.add_parameter(
            ParameterVideo(name="video", tooltip="Cropped plate clip for the edit model.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterVideo(
                name="mask_video",
                tooltip="The object's mask over the same crop (white on black): to check the crop, or for an inpainting model.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(
            ParameterString(
                name="edit_prompt", default_value="", tooltip="Instruction for the edit model.", allowed_modes=_OUT
            )
        )
        self.add_parameter(
            ParameterString(
                name="name", default_value="", tooltip="The object's name (its EXR layer).", allowed_modes=_OUT
            )
        )
        self.add_parameter(
            ParameterString(
                name="job_path", default_value="", tooltip="The job, passed on to Cleanup Element.", allowed_modes=_OUT
            )
        )
        self._add_status("crop")

    def _note_failed(self, reason: str) -> None:
        """Leave the reason in the object's folder for Cleanup Ready (keeps the mask node's, if any)."""
        try:
            name = cj.item_name(self.get_parameter_value("item"))
            if name:
                cj.mark_failed(self._job(), name, reason)
        except Exception:  # noqa: BLE001 - only a note
            logger.debug("Could not record the crop failure", exc_info=True)

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            job = await to_thread(self._job)
            name = cj.item_name(self.get_parameter_value("item"))
            if not name:
                raise cj.CleanupError("No object. Connect the For Each current_item to 'item'.")
            videos = await to_thread(_video_list, self.get_parameter_value("masks"))
            ffmpeg, _ = await to_thread(_ffmpeg)
            crop = await to_thread(
                cj.crop_object,
                job,
                name,
                videos,
                ffmpeg,
                padding=float(self.get_parameter_value("padding") or 0.5),
                max_edit_size=int(self.get_parameter_value("max_edit_size") or 1920),
                max_seconds=float(self.get_parameter_value("max_seconds") or 15.0),
                max_mask_fraction=_float_or(self.get_parameter_value("max_mask_fraction"), 0.25),
                max_tiles=int(self.get_parameter_value("max_tiles") or 1),
            )
        except (cj.CleanupError, ValueError) as e:
            self._fail(str(e))
            self._note_failed(str(e))
            return
        except Exception as e:
            logger.exception("Cleanup Crop failed")
            self._fail(f"Cleanup Crop failed: {e}")
            self._note_failed(f"Cleanup Crop failed: {e}")
            return
        self._out("video", VideoUrlArtifact(value=crop.video, name=Path(crop.video).name))
        if crop.mask_video:
            self._out("mask_video", VideoUrlArtifact(value=crop.mask_video, name=Path(crop.mask_video).name))
        self._out("edit_prompt", crop.edit_prompt)
        self._out("name", crop.name)
        self._out("job_path", job.job_path)
        x0, y0, x1, y1 = crop.box
        details = (
            f"{crop.name}: {len(videos)} mask video(s) joined; box {x1 - x0}x{y1 - y0} at {x0},{y0}, "
            f"sent at {crop.encode_size[0]}x{crop.encode_size[1]}, {crop.frames} frames @ {crop.fps} fps."
        )
        self._ok(details + (f"\n{crop.note}" if crop.note else ""))


# ----------------------------------------------------------------------------------- Ready


class CleanupReady(_CleanupNode):
    """Between the two loops: the objects that got a mask and a crop go on to the edit loop.

    Masking and cropping run in one For Each, editing in a second, so an object SAM 3 can't find
    is dropped here (with why) and never reaches the paid edit model or stops the run.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="objects",
                type="list",
                input_types=["list", "any"],
                default_value=[],
                tooltip="Cleanup Prep's objects (the same list the mask + crop loop ran over).",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            Parameter(
                name="wait_for",
                type="any",
                input_types=["any"],
                default_value=None,
                tooltip="Connect the mask + crop loop's results so this runs after it.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            Parameter(
                name="ready",
                type="list",
                output_type="list",
                default_value=[],
                tooltip="Objects with a crop, for the edit loop's For Each.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(ParameterInt(name="ready_count", default_value=0, allowed_modes=_OUT))
        self.add_parameter(
            ParameterString(
                name="failed",
                default_value="",
                multiline=True,
                tooltip="Objects that got no mask or crop, one 'name: why' per line.",
                allowed_modes=_OUT,
            )
        )
        self._add_status("ready")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        items = self.get_parameter_value("objects") or []
        if not isinstance(items, list):
            items = [items]
        try:
            job_path = next((str(cj.item_dict(i).get("job") or "") for i in items if cj.item_dict(i).get("job")), "")
            if not job_path:
                raise cj.CleanupError("No objects from Cleanup Prep. Connect its objects output.")
            job = await to_thread(cj.load_job, job_path)
            ready, failed = await to_thread(cj.edit_items, job, items)
        except (cj.CleanupError, ValueError) as e:
            self._fail(str(e))
            return
        failed_text = "\n".join(f"{n}: {why}" for n, why in failed)
        self._out("ready", ready)
        self._out("ready_count", len(ready))
        self._out("failed", failed_text)
        if not ready:
            self._fail("No object got a mask and a crop, so nothing was edited:\n" + failed_text)
            return
        names = ", ".join(i["name"] for i in ready)
        self._ok(f"Ready to edit: {names}." + (f"\nDropped:\n{failed_text}" if failed else ""))


class CleanupEditItem(_CleanupNode):
    """Unpack one object in the edit loop: its crop clip and edit prompt for the edit model."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            Parameter(
                name="item",
                type="any",
                input_types=["any"],
                default_value=None,
                tooltip="The edit loop's For Each current_item (from Cleanup Ready).",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(ParameterVideo(name="video", tooltip="The crop clip to edit.", allowed_modes=_OUT))
        self.add_parameter(
            ParameterVideo(name="mask_video", tooltip="The object's mask over the crop.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterString(
                name="edit_prompt", default_value="", tooltip="Instruction for the edit model.", allowed_modes=_OUT
            )
        )
        self.add_parameter(ParameterString(name="name", default_value="", allowed_modes=_OUT))
        self.add_parameter(ParameterString(name="job_path", default_value="", allowed_modes=_OUT))
        self.add_parameter(
            Parameter(
                name="item_out",
                type="any",
                output_type="any",
                default_value=None,
                tooltip="The whole item, for Cleanup Element's 'item' (it says which tile an edit is).",
                allowed_modes=_OUT,
            )
        )
        with ParameterGroup(name="Object replacement", ui_options={"collapsed": True}) as group:
            ParameterImage(
                name="still",
                tooltip="Object replacement: the still to edit (the crop at the frame where the object is biggest).",
                allowed_modes=_OUT,
            )
            ParameterString(
                name="aspect_ratio",
                default_value="",
                tooltip="The crop's aspect ratio, for the image model (e.g. 16:9).",
                allowed_modes=_OUT,
            )
            ParameterImage(
                name="look_image",
                tooltip="The approved look still, for LTX Shot Edit's keyframe image.",
                allowed_modes=_OUT,
            )
            ParameterFloat(
                name="keyframe_time",
                default_value=0.0,
                tooltip="When the still is in the clip (seconds), for LTX Shot Edit's keyframe time.",
                allowed_modes=_OUT,
            )
        self.add_node_element(group)
        self._add_status("edit item")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        item = cj.item_dict(self.get_parameter_value("item"))
        video = str(item.get("crop_video") or "")
        if not item.get("name") or not video:
            self._fail("'item' isn't an object from Cleanup Ready. Connect the edit loop's current_item.")
            return
        mask = str(item.get("crop_mask_video") or "")
        self._out("video", VideoUrlArtifact(value=video, name=Path(video).name))
        if mask:
            self._out("mask_video", VideoUrlArtifact(value=mask, name=Path(mask).name))
        self._out("edit_prompt", str(item.get("edit_prompt") or ""))
        self._out("name", str(item["name"]))
        self._out("job_path", str(item.get("job") or ""))
        self._out("item_out", item)
        still = str(item.get("still") or "")
        if still:
            self._out("still", ImageUrlArtifact(value=still, name=Path(still).name))
            self._out("aspect_ratio", str(item.get("aspect") or ""))
            self._out("keyframe_time", float(item.get("keyframe_time") or 0.0))
        look = str(item.get("look_still") or "")
        if look:
            self._out("look_image", ImageUrlArtifact(value=look, name=Path(look).name))
        tile = f" (tile {int(item['tile']) + 1} of {item.get('tiles')})" if item.get("tile") is not None else ""
        self._ok(f"{item['name']}{tile}: {item.get('edit_prompt')}")


# --------------------------------------------------------------------------------- Element


class CleanupElement(_CleanupNode):
    """Turn the edited clip into this object's cleanup element: linear, inside the matte, colour-matched."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_job_input()
        self.add_parameter(
            Parameter(
                name="item",
                type="any",
                input_types=["any"],
                default_value=None,
                tooltip="The For Each current_item, or Cleanup Crop's 'name'.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            ParameterVideo(
                name="edited_video",
                tooltip="The edit model's result for this object's crop (e.g. FLUX Video Edit's video_url).",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        with ParameterGroup(name="Matte", ui_options={"collapsed": True}) as group:
            ParameterInt(
                name="grow",
                default_value=16,
                min_val=0,
                max_val=200,
                tooltip="Grow the SAM matte by this many pixels.",
                allowed_modes=_IN,
            )
            ParameterInt(
                name="softness",
                default_value=40,
                min_val=0,
                max_val=200,
                tooltip="Soften the matte edge over about this many pixels.",
                allowed_modes=_IN,
            )
            ParameterBool(
                name="colour_match",
                default_value=True,
                tooltip="Match the edit's colour to the plate around the matte, locally (fixes colour shifts from the model, including ones that differ across the crop).",
                allowed_modes=_IN,
            )
            ParameterFloat(
                name="min_change",
                default_value=0.04,
                min_val=0.0,
                max_val=1.0,
                tooltip="When the mask has several separate parts (e.g. it found both buoys), keep only parts the edit changed by at least this much (display 0-1). 0 keeps every part.",
                allowed_modes=_IN,
            )
            ParameterBool(
                name="scene_locked_matte",
                default_value=True,
                tooltip="Tie the matte to the background: track the background around the object through the shot and use the object's whole footprint on the scene, so the matte edge doesn't slide as the camera moves or the object moves over a still surface. Off: a matte from each frame's mask. Used for cleanup and object replacement.",
                allowed_modes=_IN,
            )
            ParameterBool(
                name="align_patch",
                default_value=True,
                tooltip="Line each edited frame up with the plate on the unchanged background around the object before it is used: video edit models drift a few pixels and run a frame early or late around their keyframe, so the patch jumps against the plate. Off: the edit as the model made it.",
                allowed_modes=_IN,
            )
            ParameterBool(
                name="edge_blend",
                default_value=True,
                tooltip="Match the patch's fine detail to the plate's (video edit models give back softer ground) and blend its soft edge band by band: colour fades over the whole edge, fine texture switches over a narrow line, so the seam isn't a band of doubled, blurry texture. Off: a plain crossfade of the edit as made.",
                allowed_modes=_IN,
            )
            ParameterBool(
                name="extend_to_changes",
                default_value=True,
                tooltip="Also take what the edit changed right next to the object that the mask missed (reflections, clips, rope ends). Only colour changes connected to the object count, so regenerated texture such as water is left alone.",
                allowed_modes=_IN,
            )
            ParameterInt(
                name="reach",
                default_value=0,
                min_val=0,
                max_val=2000,
                tooltip="How far (pixels) from the object the matte may extend to changes. 0 = 15% of the crop's diagonal, at most 96.",
                allowed_modes=_IN,
            )
            ParameterFloat(
                name="change_threshold",
                default_value=0.035,
                min_val=0.0,
                max_val=1.0,
                tooltip="How much the edit must change a pixel's colour (display 0-1) to count as a change. Lower takes more; raise it if the matte spreads into areas that should stay plate.",
                allowed_modes=_IN,
            )
        self.add_node_element(group)
        self.add_parameter(
            ParameterString(
                name="output_path", default_value="", tooltip="The element's EXR #### sequence.", allowed_modes=_OUT
            )
        )
        self.add_parameter(ParameterString(name="name", default_value="", allowed_modes=_OUT))
        self._add_status("element")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            job = await to_thread(self._job)
            name = cj.item_name(self.get_parameter_value("item"))
            if not name:
                raise cj.CleanupError(
                    "No object. Connect the For Each current_item (or Cleanup Crop's name) to 'item'."
                )
            edited = await to_thread(_local_file, self.get_parameter_value("edited_video"))
            if not edited:
                raise cj.CleanupError(f"No edited video for '{name}'. Connect the edit model's video output.")
            ffmpeg, ffprobe = await to_thread(_ffmpeg)
            item = cj.item_dict(self.get_parameter_value("item"))
            tile_note = ""
            if item.get("tile") is not None:
                tile = int(item["tile"])
                ready, missing = await to_thread(cj.add_tile_edit, job, name, tile, edited)
                if not ready:
                    self._out("name", name)
                    self._ok(
                        f"{name}: tile {tile + 1} of {item.get('tiles')} saved; the element is made after "
                        f"the last tile (still to come: {', '.join(str(k + 1) for k in missing)})."
                    )
                    return
                edited, tile_note = await to_thread(cj.stitch_tiles, job, name, ffmpeg, ffprobe)
            pattern, note = await to_thread(
                cj.make_element,
                job,
                name,
                edited,
                ffmpeg,
                ffprobe,
                grow=int(self.get_parameter_value("grow") or 0),
                softness=int(self.get_parameter_value("softness") or 0),
                colour_match=bool(self.get_parameter_value("colour_match")),
                min_change=float(self.get_parameter_value("min_change") or 0.0),
                extend_to_changes=bool(self.get_parameter_value("extend_to_changes")),
                reach=int(self.get_parameter_value("reach") or 0),
                change_threshold=float(self.get_parameter_value("change_threshold") or 0.0),
                scene_locked=self.get_parameter_value("scene_locked_matte") is not False,
                align_patch=self.get_parameter_value("align_patch") is not False,
                edge_blend=self.get_parameter_value("edge_blend") is not False,
            )
        except (cj.CleanupError, ValueError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Cleanup Element failed")
            self._fail(f"Cleanup Element failed: {e}")
            return
        note = "; ".join(x for x in (tile_note, note) if x)
        self._out("output_path", pattern)
        self._out("name", name)
        self._ok(f"{name}: element written to {pattern}" + (f" ({note})" if note else ""))


# ----------------------------------------------------------------------------------- Merge


class CleanupMerge(_CleanupNode):
    """Write the layered cleanup EXR (comp, PLATE, one RGBA layer per object) and a Nuke script.

    Objects whose element failed are left out and listed. Name objects in 'drop' to rebuild the comp
    without them.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_job_input()
        self.add_parameter(
            Parameter(
                name="wait_for",
                type="any",
                input_types=["any"],
                default_value=None,
                tooltip="Optional: connect the For Each results so this runs after every object is done.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        self.add_parameter(
            ParameterString(
                name="drop",
                default_value="",
                tooltip="Objects to leave out of the comp, comma-separated, e.g. 'boom_mic'. Blank uses every finished object.",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(
            ParameterString(
                name="output_path",
                default_value="",
                tooltip="The layered cleanup EXR #### sequence.",
                allowed_modes=_OUT,
            )
        )
        self.add_parameter(
            ParameterString(name="nuke_script", default_value="", tooltip="The .nk script.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterString(
                name="elements", default_value="", tooltip="Objects in the comp, comma-separated.", allowed_modes=_OUT
            )
        )
        self.add_parameter(
            ParameterString(
                name="missing",
                default_value="",
                tooltip="Objects with no element (failed), comma-separated.",
                allowed_modes=_OUT,
            )
        )
        self._add_status("merge")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            job = await to_thread(self._job)
            drop = [d.strip() for d in self._str("drop").replace(";", ",").split(",") if d.strip()]
            result = await to_thread(cj.merge, job, drop=drop)
        except (cj.CleanupError, ValueError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Cleanup Merge failed")
            self._fail(f"Cleanup Merge failed: {e}")
            return
        self._out("output_path", result.output_pattern)
        self._out("nuke_script", result.nuke_script)
        self._out("elements", ",".join(result.used))
        self._out("missing", ",".join(result.missing))
        details = f"Wrote {len(job.frames)} frame(s) with {', '.join(result.used)} to {result.output_pattern}; Nuke script {result.nuke_script}."
        if result.missing:
            details += f"\nNo element (failed or not run): {', '.join(result.missing)}."
        if result.dropped:
            details += f"\nLeft out on request: {', '.join(result.dropped)}."
        self._ok(details)
