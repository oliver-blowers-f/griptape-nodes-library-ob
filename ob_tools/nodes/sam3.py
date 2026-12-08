"""Video Mask (SAM 3): text-prompted video segmentation that runs on the Mac (MPS).

Takes a video and a short noun phrase, finds and tracks every matching instance with Meta's SAM 3
(through Hugging Face transformers, so no CUDA needed), and outputs:

- masks: a white-on-black MP4 of all kept instances, ready for Cleanup Crop
- preview: the video with the mask tinted red and outlined, to check in the graph
- instances / summary: how many instances it kept and how sure it was

Inside a cleanup loop, connect Cleanup Object's proxy_video, prompt and name; the mask and preview
are then written to that object's work folder.
"""

from __future__ import annotations

import logging
import tempfile
import time
from pathlib import Path
from typing import Any

from griptape.artifacts.video_url_artifact import VideoUrlArtifact
from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_float import ParameterFloat
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.exe_types.param_types.parameter_video import ParameterVideo
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core import sam3
from ob_tools.core.cleanup import job as cj
from ob_tools.nodes.cleanup import _ffmpeg, _local_file

logger = logging.getLogger("griptape_nodes")

_IN = {ParameterMode.INPUT, ParameterMode.PROPERTY}
_OUT = {ParameterMode.OUTPUT}


def _float(value: object, default: float) -> float:
    return default if value is None or value == "" else float(value)


def _hf_token() -> str | None:
    """Griptape's HF_TOKEN, asked for only when the weights still have to be downloaded."""
    if sam3.is_cached():
        return None
    try:
        from griptape_nodes.retained_mode.events.secrets_events import (  # noqa: PLC0415
            GetSecretValueRequest,
            GetSecretValueResultSuccess,
        )
        from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes  # noqa: PLC0415

        result = GriptapeNodes.handle_request(GetSecretValueRequest(key="HF_TOKEN", should_error_on_not_found=False))
        return (result.value or None) if isinstance(result, GetSecretValueResultSuccess) else None
    except Exception:  # noqa: BLE001 - without it, a gated download fails with a clear message later
        return None


class Sam3VideoMask(SuccessFailureNode):
    """Segment and track a text prompt through a video with SAM 3 (runs on Apple Silicon)."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterVideo(
                name="input_video",
                tooltip="The video to segment (in a cleanup loop: Cleanup Object's proxy_video).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            ParameterString(
                name="prompt",
                default_value="",
                tooltip="What to find: a short noun phrase, e.g. 'left orange buoy'. Add parts of the same structure that look different with '+': 'metal camera dolly track + wooden block' (parts are kept only where they touch the main mask).",
                placeholder_text="left orange buoy",
                allowed_modes=_IN,
            )
        )
        self.add_parameter(
            Parameter(
                name="item",
                type="any",
                input_types=["any", "str"],
                default_value=None,
                tooltip="Optional: the object (Cleanup Object's name, or the For Each item). The mask and preview are written to its work folder.",
                allowed_modes={ParameterMode.INPUT},
            )
        )
        with ParameterGroup(name="Settings", ui_options={"collapsed": True}) as settings:
            ParameterFloat(
                name="score_threshold",
                default_value=0.5,
                min_val=0.0,
                max_val=1.0,
                tooltip="Keep instances SAM 3 scores at least this high. Lower finds more (and more wrong things).",
                allowed_modes=_IN,
            )
            ParameterFloat(
                name="fallback_threshold",
                default_value=0.3,
                min_val=0.0,
                max_val=1.0,
                tooltip="If nothing reaches score_threshold, keep instances scoring at least this (noted in the results). Set equal to score_threshold to turn off.",
                allowed_modes=_IN,
            )
            ParameterBool(
                name="by_position",
                default_value=True,
                tooltip="When the prompt names a position ('left orange buoy') and several instances match, keep only the one furthest that way.",
                allowed_modes=_IN,
            )
            ParameterBool(
                name="despeckle",
                default_value=True,
                tooltip="Remove stray specks SAM 3 adds away from the object for a frame or two (they make the cleanup flicker). Thin objects and parts that are tracked steadily are kept.",
                allowed_modes=_IN,
            )
            ParameterBool(
                name="refine",
                default_value=False,
                tooltip="Look again close up: crop to the object, run SAM 3 a second time and add what it finds touching the mask (thin parts the first pass missed). Never removes mask. About doubles the SAM 3 time; no cost. Skipped when the object fills most of the frame.",
                allowed_modes=_IN,
            )
            ParameterInt(
                name="smooth_frames",
                default_value=0,
                min_val=0,
                max_val=3,
                tooltip="Steady the mask over time: each pixel takes the majority over this many frames either side, so holes or extra bits lasting a frame or so go. 0 = off. Frames where the object moves fast keep their own mask.",
                allowed_modes=_IN,
            )
            ParameterInt(
                name="max_instances",
                default_value=0,
                min_val=0,
                tooltip="Keep only the best-scoring N instances. 0 = all of them (e.g. every marker).",
                allowed_modes=_IN,
            )
            ParameterString(
                name="precision",
                default_value="bf16",
                tooltip="bf16 is about twice as fast as fp32 on Apple Silicon with the same masks in practice.",
                allowed_modes=_IN,
                traits={Options(choices=list(sam3.PRECISIONS))},
            )
            ParameterString(
                name="device",
                default_value="auto",
                tooltip="auto = cuda, else Apple GPU (mps), else cpu.",
                allowed_modes=_IN,
                traits={Options(choices=["auto", "mps", "cuda", "cpu"])},
            )
        self.add_node_element(settings)
        self.add_parameter(
            ParameterVideo(
                name="masks", tooltip="White-on-black mask video. Connect to Cleanup Crop's masks.", allowed_modes=_OUT
            )
        )
        self.add_parameter(
            ParameterVideo(
                name="preview", tooltip="The video with the mask tinted red, to check it.", allowed_modes=_OUT
            )
        )
        self.add_parameter(
            ParameterInt(name="instances", default_value=0, tooltip="Instances kept.", allowed_modes=_OUT)
        )
        self.add_parameter(
            ParameterString(name="name", default_value="", tooltip="The object's name, passed on.", allowed_modes=_OUT)
        )
        self._create_status_parameters(
            result_details_tooltip="What SAM 3 found",
            result_details_placeholder="SAM 3 results will appear here.",
            parameter_group_initially_collapsed=True,
        )

    def _out(self, name: str, value: Any) -> None:
        self.parameter_output_values[name] = value
        self.publish_update_to_parameter(name, value)

    def _out_dir(self, video: str) -> tuple[Path, str]:
        """(folder, file stem) for the outputs: the object's work folder when the item names one."""
        item = self.get_parameter_value("item")
        name = cj.item_name(item) if item not in (None, "") else ""
        job_path = str(cj.item_dict(item).get("job") or "")
        if name and job_path:
            try:
                return cj.load_job(job_path).object_dir(name), f"{name}_sam3"
            except Exception:  # noqa: BLE001 - fall back to a temp folder
                logger.debug("No job folder for %s", name, exc_info=True)
        if name and Path(video).parent.name.startswith("_work_"):
            return Path(video).parent / name, f"{name}_sam3"
        stem = name or Path(video).stem
        return Path(tempfile.mkdtemp(prefix="ob_sam3_")), f"{stem}_sam3"

    def _object(self) -> tuple[cj.Job | None, str]:
        """The cleanup job and object name, when 'item' is a For Each item from Cleanup Prep."""
        item = self.get_parameter_value("item")
        name = cj.item_name(item) if item not in (None, "") else ""
        job_path = str(cj.item_dict(item).get("job") or "")
        if not (name and job_path):
            return None, name
        try:
            return cj.load_job(job_path), name
        except Exception:  # noqa: BLE001
            return None, name

    def _failed(self, reason: str) -> None:
        self._set_status_results(was_successful=False, result_details=reason)
        logger.error("%s: %s", self.name, reason)
        job, name = self._object()
        if job is not None:
            try:
                cj.mark_failed(job, name, reason, overwrite=True)
            except OSError:
                logger.debug("Could not record the mask failure", exc_info=True)

    async def aprocess(self) -> None:
        self._clear_execution_status()
        job, obj_name = self._object()
        if job is not None:
            await to_thread(cj.reset_object, job, obj_name)
        try:
            video = await to_thread(_local_file, self.get_parameter_value("input_video"))
            if not video:
                raise sam3.Sam3Error("No video. Connect input_video (Cleanup Object's proxy_video).")
            prompt = sam3.text_prompt(str(self.get_parameter_value("prompt") or ""))
            if not prompt:
                raise sam3.Sam3Error("No prompt. Say what to find, e.g. 'left orange buoy'.")
            ffmpeg, ffprobe = await to_thread(_ffmpeg)
            frames, fps = await to_thread(sam3.read_video, ffmpeg, ffprobe, video)
            started = time.time()
            last = [0.0]

            def progress(done: int, total: int) -> None:
                if time.time() - last[0] > 20 or done == total:
                    last[0] = time.time()
                    logger.info("%s: SAM 3 '%s' frame %d/%d", self.name, prompt, done, total)

            sam_args = {
                "score_threshold": float(self.get_parameter_value("score_threshold") or 0.0),
                "fallback_threshold": _float(self.get_parameter_value("fallback_threshold"), 0.3),
                "by_position": bool(self.get_parameter_value("by_position")),
                "max_instances": int(self.get_parameter_value("max_instances") or 0),
                "device": str(self.get_parameter_value("device") or "auto"),
                "precision": str(self.get_parameter_value("precision") or "bf16"),
                "token": _hf_token(),
                "progress": progress,
            }
            seg = await to_thread(sam3.segment_parts, frames, prompt, **sam_args)
            asked = prompt
            for simpler in sam3.simpler_prompts(prompt) if not seg.object_ids else []:
                logger.info("%s: SAM 3 found nothing for '%s'; trying '%s'", self.name, prompt, simpler)
                prompt = simpler
                seg = await to_thread(sam3.segment_parts, frames, prompt, **sam_args)
                if seg.object_ids:
                    found = f"found nothing for '{asked}', so used the simpler '{prompt}'"
                    seg.note = f"{seg.note}; {found}" if seg.note else found
                    break
            if self.get_parameter_value("refine") and seg.object_ids:
                seg.masks, refined = await to_thread(sam3.refine, frames, seg, prompt, **sam_args)
                seg.note = f"{seg.note}; {refined}" if seg.note else refined
            if self.get_parameter_value("despeckle") is not False:
                cleaned, specks = await to_thread(sam3.despeckle, seg.masks)
                if specks:
                    frames_hit = int((seg.masks != cleaned).reshape(seg.frames, -1).any(axis=1).sum())
                    seg.masks = cleaned
                    removed = f"removed {specks} stray speck(s) on {frames_hit} frame(s)"
                    seg.note = f"{seg.note}; {removed}" if seg.note else removed
            radius = int(self.get_parameter_value("smooth_frames") or 0)
            if radius > 0 and seg.object_ids:
                seg.masks, steadied = await to_thread(sam3.smooth, seg.masks, radius)
                text = f"smoothed over \u00b1{radius} frame(s): {steadied} frame(s) changed"
                seg.note = f"{seg.note}; {text}" if seg.note else text
            seconds = time.time() - started
            folder, stem = self._out_dir(video)
            folder.mkdir(parents=True, exist_ok=True)
            mask_path = await to_thread(sam3.write_mask_video, ffmpeg, folder / f"{stem}_mask.mp4", seg.masks, fps)
            preview_path = await to_thread(
                sam3.write_overlay_video, ffmpeg, folder / f"{stem}_preview.mp4", frames, seg.masks, fps
            )
        except sam3.Sam3Error as e:
            self._failed(str(e))
            return
        except Exception as e:
            logger.exception("Video Mask (SAM 3) failed")
            self._failed(f"SAM 3 failed: {e}")
            return

        item = self.get_parameter_value("item")
        name = cj.item_name(item) if item not in (None, "") else ""
        self._out("masks", VideoUrlArtifact(value=str(mask_path), name=Path(mask_path).name))
        self._out("preview", VideoUrlArtifact(value=str(preview_path), name=Path(preview_path).name))
        self._out("instances", len(seg.object_ids))
        self._out("name", name)
        details = f"'{prompt}': {seg.summary()}. {seg.frames} frames in {seconds:.0f}s.\nMask: {mask_path}"
        if not seg.object_ids:
            self._failed(
                f"SAM 3 found nothing for '{asked}'"
                + (f" or simpler versions of it (down to '{prompt}')" if prompt != asked else "")
                + " (score threshold "
                f"{float(self.get_parameter_value('score_threshold') or 0):.2f}, fallback "
                f"{_float(self.get_parameter_value('fallback_threshold'), 0.3):.2f}). Try a simpler noun, or lower the threshold."
            )
            return
        self._set_status_results(was_successful=True, result_details=details)
        logger.info("%s: %s", self.name, details)
