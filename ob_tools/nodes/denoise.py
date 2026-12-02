"""Denoise node: NAFNet denoising of an EXR sequence or a video, with frequency wrap and edge protection."""

from __future__ import annotations

import dataclasses
import logging
from pathlib import Path
from typing import Any

import numpy as np
from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_components.project_file_sequence_parameter import ProjectFileSequenceParameter
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_float import ParameterFloat
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.files.file import File
from griptape_nodes.traits.file_system_picker import FileSystemPicker
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core import colour, denoise, exr, nafnet, video
from ob_tools.core import denoise_job as job
from ob_tools.core.paths import PatternDestination, coerce_path
from ob_tools.nodes.mov_to_exr import _config_choices, sequence_pattern

logger = logging.getLogger("griptape_nodes")

_DEFAULT_FIRST_FRAME = 1001
_VIDEO_EXTENSIONS = [".mov", ".mp4", ".mxf", ".m4v", ".avi", ".mkv", ".webm"]
_PIXEL_CHOICES = [job.SAME_AS_INPUT, *exr.PIXEL_CHOICES]
_COMPRESSION_CHOICES = [job.SAME_AS_INPUT, *exr.COMPRESSION_CHOICES]


def _ffmpeg() -> tuple[str, str]:
    from static_ffmpeg import run  # type: ignore[import-untyped]

    return run.get_or_fetch_platform_executables_else_raise()


class DenoiseNAFNet(SuccessFailureNode):
    """Denoise an EXR sequence or a video with NAFNet.

    NAFNet (SIDD real-noise weights) does the denoising. Low frequencies are always taken from the
    source (frequency wrap), so colour and soft gradients don't shift, and an edge detector puts
    some of the source's fine detail back along strong edges so they don't go soft.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        colourspaces, _, _ = _config_choices()

        # --- Input ---
        with ParameterGroup(name="Input") as input_group:
            self._input_param = ParameterString(
                name="input",
                display_name="Input (EXR or video)",
                default_value="",
                tooltip=(
                    "An EXR frame or #### sequence path (e.g. MOV to EXR's output_path), or a video file. "
                    "EXR frames keep their numbers, channels and header."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._input_param.add_trait(
                FileSystemPicker(
                    allow_files=True, allow_directories=False, file_extensions=[".exr", *_VIDEO_EXTENSIONS]
                )
            )
            self._start_frame_param = ParameterInt(
                name="start_frame",
                default_value=0,
                min_val=0,
                tooltip="Skip this many frames from the start (counted from 0).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._max_frames_param = ParameterInt(
                name="max_frames",
                default_value=0,
                min_val=0,
                tooltip="Frames to denoise. 0 does the whole input. Set 1 to test settings on one frame.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._first_number_param = ParameterInt(
                name="first_frame_number",
                default_value=_DEFAULT_FIRST_FRAME,
                min_val=0,
                tooltip="Number of the first EXR written for a video input. EXR inputs keep their own numbers.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(input_group)

        # --- Denoise ---
        with ParameterGroup(name="Denoise") as denoise_group:
            self._strength_param = ParameterFloat(
                name="strength",
                default_value=1.0,
                min_val=0.0,
                max_val=1.0,
                step=0.05,
                slider=True,
                tooltip="Mix between the source (0) and the full denoise (1).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._freq_param = ParameterFloat(
                name="frequency_blur",
                default_value=6.0,
                min_val=0.0,
                max_val=100.0,
                step=0.5,
                tooltip=(
                    "Frequency wrap: Gaussian blur size in pixels that splits low from high frequencies. "
                    "Everything below it (colour, soft gradients) comes from the source; only the detail above "
                    "it comes from NAFNet. Larger keeps less of the source. 0 turns the wrap off."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._edge_detail_param = ParameterFloat(
                name="edge_detail",
                default_value=0.5,
                min_val=0.0,
                max_val=1.0,
                step=0.05,
                slider=True,
                tooltip=(
                    "How much of the source's fine detail is kept on detected edges and high-contrast detail. "
                    "0 = NAFNet everywhere, 1 = the original detail on edges (noise included)."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._edge_threshold_param = ParameterFloat(
                name="edge_threshold",
                default_value=0.02,
                min_val=0.0,
                max_val=1.0,
                step=0.005,
                tooltip=(
                    "Edge strength (change per pixel, in the denoise colourspace) where protection starts. "
                    "Lower protects more. Turn on write_edge_mask to see what is detected."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._edge_softness_param = ParameterFloat(
                name="edge_softness",
                default_value=0.04,
                min_val=0.001,
                max_val=1.0,
                step=0.005,
                tooltip="Range above edge_threshold over which protection ramps up to full.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(denoise_group)

        # --- Colour ---
        with ParameterGroup(name="Colour", ui_options={"collapsed": True}) as colour_group:
            self._ocio_config_param = Parameter(
                name="ocio_config",
                type="OCIOConfigArtifact",
                input_types=["OCIOConfigArtifact"],
                default_value=None,
                tooltip="Optional config from Load OCIO Config. Otherwise $OCIO, or the built-in ACES studio config.",
                allowed_modes={ParameterMode.INPUT},
            )
            self._input_cs_param = ParameterString(
                name="input_colorspace",
                default_value=job.AUTO,
                tooltip=(
                    "EXR input: its colourspace. 'auto' reads the EXR's colorspace attribute (MOV to EXR writes it), "
                    "else assumes ACEScg. Video input: as MOV to EXR, 'auto' reads the file's tags."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._input_cs_param.add_trait(Options(choices=[job.AUTO, *colourspaces], allow_custom=True))
            self._working_cs_param = ParameterString(
                name="denoise_colorspace",
                default_value=job.AUTO,
                tooltip=(
                    "Space NAFNet works in. NAFNet was trained on display-referred images, so linear EXRs are "
                    f"converted to a log space first. 'auto' = {job.DEFAULT_WORKING_SPACE} for EXRs, and the "
                    "video's own encoded values for video."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._working_cs_param.add_trait(Options(choices=[job.AUTO, *colourspaces], allow_custom=True))
            self._output_cs_param = ParameterString(
                name="output_colorspace",
                default_value=colour.DEFAULT_OUTPUT,
                tooltip="Video input only: colourspace of the EXRs written. EXR input keeps its own colourspace.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._output_cs_param.add_trait(Options(choices=colourspaces, allow_custom=True))
        self.add_node_element(colour_group)

        # --- Model ---
        with ParameterGroup(name="Model", ui_options={"collapsed": True}) as model_group:
            self._weights_param = ParameterString(
                name="weights_path",
                default_value="",
                tooltip=(
                    f"Optional local {nafnet.SIDD_WIDTH64.filename}. Empty downloads it once "
                    f"({nafnet.SIDD_WIDTH64.size_bytes / 1e6:.0f} MB) to {nafnet.models_dir()}."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._weights_param.add_trait(
                FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".pth"])
            )
            self._device_param = ParameterString(
                name="device",
                default_value=nafnet.DEVICE_AUTO,
                tooltip="auto picks CUDA, then Apple Metal (mps), then CPU.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._device_param.add_trait(Options(choices=nafnet.DEVICE_CHOICES))
            self._tile_param = ParameterInt(
                name="tile_size",
                default_value=512,
                min_val=128,
                max_val=4096,
                tooltip="Frames are denoised in tiles this big. Lower it if you run out of memory.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._overlap_param = ParameterInt(
                name="tile_overlap",
                default_value=32,
                min_val=0,
                max_val=256,
                tooltip="Pixels tiles overlap and blend over, so seams don't show.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(model_group)

        # --- EXR ---
        with ParameterGroup(name="EXR") as exr_group:
            self._pixel_type_param = ParameterString(
                name="pixel_type",
                default_value=job.SAME_AS_INPUT,
                tooltip="'same as input' keeps the EXR's type (HALF for video input).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._pixel_type_param.add_trait(Options(choices=_PIXEL_CHOICES))
            self._compression_param = ParameterString(
                name="compression",
                default_value=job.SAME_AS_INPUT,
                tooltip="'same as input' keeps the EXR's compression (ZIP for video input).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._compression_param.add_trait(Options(choices=_COMPRESSION_CHOICES))
            self._grain_param = ParameterBool(
                name="write_grain",
                default_value=False,
                tooltip="Also write the removed noise as grain.R/G/B (source minus result), for regraining later.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._edges_param = ParameterBool(
                name="write_edge_mask",
                default_value=False,
                tooltip=f"Also write the edge protection mask as {job.EDGE_CHANNEL}, to tune the edge settings.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(exr_group)

        # --- Outputs ---
        self._output_path_param = ParameterString(
            name="output_path",
            display_name="Output File Path",
            default_value="",
            tooltip="The denoised EXR sequence as a #### pattern. Plug it into End Flow, EXR Shuffle or Read EXR.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._output_path_param)
        self._first_frame_path_param = ParameterString(
            name="first_frame_path",
            default_value="",
            tooltip="Path of the first EXR written.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._first_frame_path_param)
        self._frames_written_param = ParameterInt(
            name="frames_written",
            default_value=0,
            tooltip="Frames denoised so far, updated during the run.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._frames_written_param)

        self._output_sequence = ProjectFileSequenceParameter(
            node=self, name="output_sequence", default_filename="denoise.exr"
        )
        self._output_sequence.add_parameter()
        self._output_file_param = ParameterString(
            name="output_file",
            default_value="",
            tooltip=(
                "Optional absolute #### path to write the frames to exactly, e.g. /shots/sh010/prep/denoise/v001/"
                "sh010_denoise.####.exr (existing frames are overwritten). Empty writes a new versioned folder in "
                "the project's outputs, named by output_sequence. The batch runner sets this."
            ),
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )
        self.add_parameter(self._output_file_param)

        self._create_status_parameters(
            result_details_tooltip="Details about the denoise",
            result_details_placeholder="Denoise details will appear here.",
            parameter_group_initially_collapsed=True,
        )

    # ------------------------------------------------------------- helpers

    def _on_fail(self, details: str) -> None:
        self._set_status_results(was_successful=False, result_details=details)
        logger.error("%s: %s", self.name, details)

    def _str(self, param: Parameter) -> str:
        value = self.get_parameter_value(param.name)
        return "" if value is None else str(value)

    def _int(self, param: Parameter) -> int:
        return int(self.get_parameter_value(param.name) or 0)

    def _float(self, param: Parameter) -> float:
        value = self.get_parameter_value(param.name)
        return float(param.default_value if value is None else value)

    def _config_from_input(self) -> tuple[str, dict[str, str]]:
        artifact = self.get_parameter_value(self._ocio_config_param.name)
        if artifact is None:
            return colour.config_source(), {}
        if isinstance(artifact, dict):
            path, ctx = artifact.get("file_path"), artifact.get("context_vars") or {}
        else:
            path, ctx = getattr(artifact, "file_path", None), getattr(artifact, "context_vars", None) or {}
        return colour.config_source(path), {str(k): str(v) for k, v in dict(ctx).items()}

    def _progress(self, written: int) -> None:
        self.parameter_output_values[self._frames_written_param.name] = written
        self.publish_update_to_parameter(self._frames_written_param.name, written)

    # ------------------------------------------------------------- process

    async def aprocess(self) -> None:  # noqa: C901, PLR0911, PLR0912, PLR0915
        self._clear_execution_status()
        for param, empty in (
            (self._output_path_param, ""),
            (self._first_frame_path_param, ""),
            (self._frames_written_param, 0),
        ):
            self.parameter_output_values[param.name] = empty

        raw_input = coerce_path(self.get_parameter_value(self._input_param.name))
        if not raw_input:
            self._on_fail("No input. Enter an EXR sequence path (####) or a video file.")
            return
        source = File(raw_input).resolve() if not ("#" in raw_input or "%" in raw_input) else raw_input
        is_exr = job.is_exr_input(source)

        settings = denoise.DenoiseSettings(
            frequency_blur=max(0.0, self._float(self._freq_param)),
            edge_detail=min(1.0, max(0.0, self._float(self._edge_detail_param))),
            edge_threshold=max(0.0, self._float(self._edge_threshold_param)),
            edge_softness=max(1e-3, self._float(self._edge_softness_param)),
            strength=min(1.0, max(0.0, self._float(self._strength_param))),
            tile=max(128, self._int(self._tile_param) or 512),
            tile_overlap=max(0, self._int(self._overlap_param)),
        )
        output = job.OutputSettings(
            pixel_type=self._str(self._pixel_type_param) or job.SAME_AS_INPUT,
            compression=self._str(self._compression_param) or job.SAME_AS_INPUT,
            write_grain=bool(self.get_parameter_value(self._grain_param.name)),
            write_edges=bool(self.get_parameter_value(self._edges_param.name)),
            extra_header={
                "prepbuddy/denoise": (
                    f"{nafnet.DEFAULT_MODEL}; strength {settings.strength:g}; frequency_blur {settings.frequency_blur:g}; "
                    f"edge_detail {settings.edge_detail:g}; edge_threshold {settings.edge_threshold:g}; "
                    f"edge_softness {settings.edge_softness:g}"
                ),
            },
        )
        if output.compression != job.SAME_AS_INPUT and output.compression not in exr.COMPRESSION:
            self._on_fail(f"Unknown compression '{output.compression}'.")
            return

        # --- Model ---
        spec = nafnet.MODELS[nafnet.DEFAULT_MODEL]
        try:
            device = nafnet.pick_device(self._str(self._device_param) or nafnet.DEVICE_AUTO)
            weights = await to_thread(nafnet.ensure_weights, spec, self._str(self._weights_param).strip())
            model = await to_thread(nafnet.load, spec, weights, device)
        except nafnet.ModelError as e:
            self._on_fail(str(e))
            return

        # --- Colour ---
        config_src, context_vars = self._config_from_input()
        try:
            config = await to_thread(colour.load_config, config_src)
        except colour.ColourError as e:
            self._on_fail(str(e))
            return

        try:
            output_file = coerce_path(self.get_parameter_value(self._output_file_param.name))
            destination = PatternDestination(output_file) if output_file else self._output_sequence.build_sequence()
        except Exception as e:
            self._on_fail(f"Could not set up the output folder: {e}")
            return

        start_frame = self._int(self._start_frame_param)
        max_frames = self._int(self._max_frames_param)
        if is_exr:
            await self._run_exr(
                source,
                start_frame,
                max_frames,
                config,
                context_vars,
                config_src,
                settings,
                output,
                model,
                device,
                destination,
            )
        else:
            await self._run_video(
                source,
                start_frame,
                max_frames,
                config,
                context_vars,
                config_src,
                settings,
                output,
                model,
                device,
                destination,
            )

    def _finish(self, written: int, first_path: str, first_number: int, details: str) -> None:
        pattern = sequence_pattern(first_path)
        for param, value in (
            (self._output_path_param, pattern),
            (self._first_frame_path_param, first_path),
        ):
            self.parameter_output_values[param.name] = value
            self.publish_update_to_parameter(param.name, value)
        self._progress(written)
        text = f"Denoised {written} frame(s) ({first_number}-{first_number + written - 1}) to {pattern}; {details}"
        self._set_status_results(was_successful=True, result_details=text)
        logger.info("%s: %s", self.name, text)

    def _describe(self, settings: denoise.DenoiseSettings, device: Any, colour_text: str, config_src: str) -> str:
        return (
            f"{nafnet.DEFAULT_MODEL} on {device}; strength {settings.strength:g}, frequency_blur "
            f"{settings.frequency_blur:g}px, edge_detail {settings.edge_detail:g}; network input "
            f"{settings.network_low:.3f}-{settings.network_high:.3f}{', guarded' if settings.guard else ''}; colour: {colour_text}; "
            f"OCIO config: {config_src}"
        )

    async def _run_exr(  # noqa: PLR0913
        self,
        source,
        start_frame,
        max_frames,
        config,
        context_vars,
        config_src,
        settings,
        output,
        model,
        device,
        destination,
    ) -> None:
        try:
            frames = job.exr_frames(source, start_frame, max_frames)
            first_header, _ = await to_thread(job.read_exr, frames[0][1])
            plan = job.plan_exr(
                config, first_header, self._str(self._input_cs_param), self._str(self._working_cs_param), context_vars
            )
        except (job.DenoiseJobError, OSError, RuntimeError) as e:
            self._on_fail(str(e))
            return
        low, high = job.network_range(plan.to_working)
        settings = dataclasses.replace(settings, network_low=low, network_high=high)

        def _one(src_path: Path, out_path: Path) -> str:
            header, channels = job.read_exr(src_path)
            names = job.rgb_names(channels, src_path)
            src_rgb = job.apply_rgb(None, np.stack([channels[n] for n in names], axis=-1))
            work = job.apply_rgb(plan.to_working, src_rgb.copy())
            result, edges = denoise.denoise(model, work, settings, device)
            out_rgb = job.apply_rgb(plan.from_working, result)
            job.write_exr_frame(src_path, out_path, header, channels, names, src_rgb, out_rgb, edges, output)
            return str(out_path)

        written, first_path = 0, ""
        for offset, (number, src_path) in enumerate(frames):
            out_number = number if number is not None else _DEFAULT_FIRST_FRAME + offset
            out_path = Path(destination.entry(out_number).resolve())
            try:
                path = await to_thread(_one, src_path, out_path)
            except Exception as e:  # noqa: BLE001 - report which frame failed
                self._on_fail(f"Frame {src_path.name} failed: {e} ({written} frame(s) written before it stopped)")
                return
            first_path = first_path or path
            written += 1
            self._progress(written)

        first_number = frames[0][0] if frames[0][0] is not None else _DEFAULT_FIRST_FRAME
        colour_text = (
            f"'{plan.input_colorspace}' ({plan.note}) denoised in '{plan.working_space}'"
            if plan.note
            else (f"'{plan.input_colorspace}' denoised in '{plan.working_space}'")
        )
        self._finish(written, first_path, first_number, self._describe(settings, device, colour_text, config_src))

    async def _run_video(  # noqa: PLR0913, C901
        self,
        source,
        start_frame,
        max_frames,
        config,
        context_vars,
        config_src,
        settings,
        output,
        model,
        device,
        destination,
    ) -> None:
        try:
            ffmpeg, ffprobe = await to_thread(_ffmpeg)
        except Exception as e:  # noqa: BLE001
            self._on_fail(f"ffmpeg not found: {e}")
            return
        try:
            info = await to_thread(video.probe, ffprobe, source)
            input_choice = self._str(self._input_cs_param)
            plan = colour.plan_transform(
                config,
                info,
                mode=colour.MODE_COLORSPACE,
                input_colorspace=colour.INPUT_AUTO if input_choice in ("", job.AUTO) else input_choice,
                output_colorspace=self._str(self._output_cs_param) or colour.DEFAULT_OUTPUT,
            )
            to_output = colour.build_processor(config, plan, context_vars)
            working_choice = self._str(self._working_cs_param)
            to_working = from_working = None
            working_text = "the video's encoded values"
            if working_choice and working_choice != job.AUTO:
                ws = job.resolve_working_space(config, working_choice)
                to_working = job.processor(config, plan.input_colorspace, ws, context_vars)
                from_working = job.processor(config, ws, plan.input_colorspace, context_vars)
                working_text = f"'{ws}'"
            low, high = job.network_range(to_working, top=1.0)
            settings = dataclasses.replace(settings, network_low=low, network_high=high)
        except (video.VideoError, colour.ColourError, job.DenoiseJobError) as e:
            self._on_fail(str(e))
            return

        with_alpha = info.has_alpha
        cmd = video.decode_command(
            ffmpeg, source, info, start_frame=start_frame, frame_count=max_frames, with_alpha=with_alpha
        )
        header = exr.base_header(plan=plan, frame_rate=info.frame_rate, source=source, config_source=config_src)
        first_number = self._int(self._first_number_param)
        if info.first_frame is not None:
            first_number = info.first_frame + start_frame  # image sequences keep their frame numbers

        def _one(pixels: Any, out_path: Path, index: int) -> str:
            code = job.apply_rgb(None, pixels[..., :3])
            alpha = pixels[..., 3].copy() if pixels.shape[-1] == 4 else None  # noqa: PLR2004
            work = job.apply_rgb(to_working, code.copy())
            result, edges = denoise.denoise(model, work, settings, device)
            result = job.apply_rgb(from_working, result)
            src_lin = job.apply_rgb(to_output, code.copy())
            out_lin = job.apply_rgb(to_output, result)
            job.write_video_frame(
                out_path,
                src_lin,
                out_lin,
                alpha,
                edges,
                header,
                output,
                source_timecode=info.timecode,
                frame_rate=info.frame_rate,
                timecode_index=start_frame + index,
            )
            return str(out_path)

        written, first_path = 0, ""
        reader = video.FrameReader(cmd, info.width, info.height, 4 if with_alpha else 3)
        try:
            with reader:
                while True:
                    pixels = await to_thread(reader.read)
                    if pixels is None:
                        break
                    out_path = Path(destination.entry(first_number + written).resolve())
                    path = await to_thread(_one, pixels, out_path, written)
                    first_path = first_path or path
                    written += 1
                    self._progress(written)
                await to_thread(reader.finish)
        except Exception as e:  # noqa: BLE001
            self._on_fail(f"{e} ({written} frame(s) written before it stopped)")
            return
        if written == 0:
            self._on_fail(f"No frames decoded. ffmpeg said: {reader.stderr_text() or 'nothing'}")
            return
        colour_text = f"{plan.describe()}, denoised in {working_text}"
        self._finish(written, first_path, first_number, self._describe(settings, device, colour_text, config_src))
