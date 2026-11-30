"""MovToEXR node: decode a MOV (or any ffmpeg-readable video) into an OCIO-managed EXR sequence."""

from __future__ import annotations

import asyncio
import logging
import re
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_components.project_file_sequence_parameter import ProjectFileSequenceParameter
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_float import ParameterFloat
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.exe_types.param_types.parameter_video import ParameterVideo
from griptape_nodes.files.file import File
from griptape_nodes.traits.file_system_picker import FileSystemPicker
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

# static_ffmpeg is installed by the library loader from the manifest's pip dependencies.
from static_ffmpeg import run  # type: ignore[import-untyped]

from ob_tools.core import colour, exr, reference, video
from ob_tools.core.paths import PatternDestination, coerce_path

logger = logging.getLogger("griptape_nodes")

_DEFAULT_FIRST_FRAME = 1001
_REFORMAT_OFF = "off"
_DEFAULT_THREADS = 4
_LOG_INTERVAL_PCT = 10
_FRAME_DIGITS = re.compile(r"(\d+)(\.exr)$", re.IGNORECASE)


def _config_choices() -> tuple[list[str], list[str], dict[str, list[str]]]:
    """Colourspace, display and view names from the default config, for the dropdowns.

    Falls back to the ACES defaults if the config can't be read, so the node always builds.
    """
    try:
        cfg = colour.load_config(colour.config_source())
        displays = colour.display_names(cfg)
        return colour.colourspace_names(cfg), displays, {d: colour.view_names(cfg, d) for d in displays}
    except Exception:  # noqa: BLE001 - a broken $OCIO is reported at run time instead
        logger.warning("MOV to EXR: could not read the OCIO config for dropdowns", exc_info=True)
        return (
            [colour.DEFAULT_REC709_INPUT, colour.DEFAULT_OUTPUT],
            [colour.DEFAULT_DISPLAY],
            {colour.DEFAULT_DISPLAY: [colour.DEFAULT_VIEW]},
        )


def sequence_pattern(first_path: str | Path, padding: int = 4) -> str:
    """Turn the first frame's path into a `####` pattern that Read EXR accepts."""
    path = Path(first_path)
    match = _FRAME_DIGITS.search(path.name)
    if not match:
        return str(path)
    digits = max(len(match[1]), padding)
    return str(path.with_name(path.name[: match.start(1)] + "#" * digits + match[2]))


class MovToEXR(SuccessFailureNode):
    """Convert a MOV into an EXR image sequence, colour-managed with OpenColorIO.

    Frames are decoded by ffmpeg at 16 bits per channel, converted from the input
    colourspace to the output colourspace (ACEScg by default) and written as half or
    float EXRs in a versioned project folder. Frame writing runs on a thread pool.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)

        colourspaces, displays, views = _config_choices()
        self._views_by_display = views

        # --- Input ---
        self._video_param = ParameterVideo(
            name="video",
            tooltip="Video to convert: a MOV, MP4 or anything ffmpeg reads. Accepts a file path too.",
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )
        self.add_parameter(self._video_param)

        # --- Frame range ---
        with ParameterGroup(name="Frame range") as range_group:
            self._reference_param = ParameterString(
                name="reference_exr",
                default_value="",
                tooltip=(
                    "Optional reference EXR: a frame or #### pattern of the shot's plate. When set, the "
                    "first frame number, timecode, frame rate, compression, pixel type, colourspace and "
                    "other header metadata come from its first frame, overriding the settings below, "
                    "and the frames are reformatted to its resolution (see reformat)."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._reference_param.add_trait(
                FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".exr"])
            )
            self._reformat_param = ParameterString(
                name="reformat",
                default_value=video.FIT_WIDTH,
                tooltip=(
                    "How to match the reference EXR's resolution, like Nuke's Reformat resize type. "
                    "width: scale to its width, crop or pad the height (Nuke's default). "
                    "height: scale to its height. fit: whole image inside, padded. fill: fill it, cropped. "
                    "distort: stretch both axes. off: keep the video's size. "
                    "The data and display windows are copied from the reference. Ignored without a reference."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._reformat_param.add_trait(Options(choices=[*video.FIT_CHOICES, _REFORMAT_OFF]))
            self._start_frame_param = ParameterInt(
                name="start_frame",
                default_value=0,
                min_val=0,
                tooltip="First frame of the video to convert, counted from 0.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._frame_count_in_param = ParameterInt(
                name="max_frames",
                default_value=0,
                min_val=0,
                tooltip="How many frames to convert from start_frame. 0 converts to the end of the video.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._first_number_param = ParameterInt(
                name="first_frame_number",
                default_value=_DEFAULT_FIRST_FRAME,
                min_val=0,
                tooltip="Frame number of the first EXR written for a video (VFX convention: 1001). Image sequences keep their own numbers.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(range_group)

        # --- Colour ---
        with ParameterGroup(name="Colour") as colour_group:
            self._ocio_config_param = Parameter(
                name="ocio_config",
                type="OCIOConfigArtifact",
                input_types=["OCIOConfigArtifact"],
                default_value=None,
                tooltip=(
                    "Optional config from Load OCIO Config. Without it the node uses $OCIO, "
                    "or the ACES studio config built into OpenColorIO when $OCIO is not set."
                ),
                allowed_modes={ParameterMode.INPUT},
            )
            self._mode_param = ParameterString(
                name="color_mode",
                default_value=colour.MODE_COLORSPACE,
                tooltip=(
                    f"'{colour.MODE_COLORSPACE}': convert input_colorspace to output_colorspace. "
                    f"'{colour.MODE_INVERSE_VIEW}': undo a display/view (e.g. an ACES output transform baked "
                    f"into an editorial MOV) to get back to output_colorspace. "
                    f"'{colour.MODE_NONE}': write the decoded values untouched."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._mode_param.add_trait(Options(choices=colour.MODE_CHOICES))

            self._input_cs_param = ParameterString(
                name="input_colorspace",
                default_value=colour.INPUT_AUTO,
                tooltip=(
                    "Colourspace the video was encoded in. 'auto' reads the file's colour tags and "
                    f"assumes '{colour.DEFAULT_REC709_INPUT}' when it is untagged. Camera log MOVs need "
                    "the camera's space picked here (e.g. 'ARRI LogC4', 'S-Log3 S-Gamut3.Cine')."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._input_cs_param.add_trait(Options(choices=[colour.INPUT_AUTO, *colourspaces], allow_custom=True))

            self._display_param = ParameterString(
                name="display",
                default_value=colour.DEFAULT_DISPLAY if colour.DEFAULT_DISPLAY in displays else displays[0],
                tooltip="Display the MOV was rendered for (inverse display/view mode).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
                hide=True,
            )
            self._display_param.add_trait(Options(choices=displays, allow_custom=True))

            default_display = self._display_param.default_value
            view_choices = views.get(default_display) or [colour.DEFAULT_VIEW]
            self._view_param = ParameterString(
                name="view",
                default_value=colour.DEFAULT_VIEW if colour.DEFAULT_VIEW in view_choices else view_choices[0],
                tooltip="View transform baked into the MOV (inverse display/view mode).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
                hide=True,
            )
            self._view_param.add_trait(Options(choices=view_choices, allow_custom=True))

            self._output_cs_param = ParameterString(
                name="output_colorspace",
                default_value=colour.DEFAULT_OUTPUT,
                tooltip="Colourspace of the EXRs. ACEScg (scene-linear AP1) is the usual working space.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._output_cs_param.add_trait(Options(choices=colourspaces, allow_custom=True))
        self.add_node_element(colour_group)

        # --- EXR ---
        with ParameterGroup(name="EXR") as exr_group:
            self._pixel_type_param = ParameterString(
                name="pixel_type",
                default_value=exr.PIXEL_HALF,
                tooltip="HALF (16-bit float) is plenty for video sources; FLOAT doubles the file size.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._pixel_type_param.add_trait(Options(choices=exr.PIXEL_CHOICES))
            self._compression_param = ParameterString(
                name="compression",
                default_value="ZIP",
                tooltip=(
                    "ZIP, ZIPS and PIZ are lossless (PIZ suits grainy plates). "
                    "DWAA and DWAB are lossy but much smaller. NONE writes uncompressed."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._compression_param.add_trait(Options(choices=exr.COMPRESSION_CHOICES))
            self._alpha_param = ParameterBool(
                name="keep_alpha",
                default_value=True,
                tooltip="Write an A channel when the video has alpha (e.g. ProRes 4444). Colour is premultiplied by it.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(exr_group)

        # --- Advanced ---
        with ParameterGroup(name="Advanced", ui_options={"collapsed": True}) as advanced_group:
            self._matrix_param = ParameterString(
                name="yuv_matrix",
                default_value=video.MATRIX_AUTO,
                tooltip="YUV to RGB matrix. 'auto' uses the file's tag, else BT.709 for HD and up.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._matrix_param.add_trait(Options(choices=video.MATRIX_CHOICES))
            self._range_param = ParameterString(
                name="yuv_range",
                default_value=video.RANGE_AUTO,
                tooltip="Code range. 'auto' uses the file's tag, else limited (video) range.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._range_param.add_trait(Options(choices=video.RANGE_CHOICES))
            self._resize_filter_param = ParameterString(
                name="resize_filter",
                default_value="lanczos",
                tooltip="Filter used when reformatting to the reference EXR's resolution.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._resize_filter_param.add_trait(Options(choices=video.RESIZE_FILTERS))
            self._threads_param = ParameterInt(
                name="threads",
                default_value=_DEFAULT_THREADS,
                min_val=1,
                max_val=16,
                tooltip="Frames converted and written at once (1-16).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(advanced_group)

        # --- Outputs ---
        self._output_path_param = ParameterString(
            name="output_path",
            display_name="Output File Path",
            default_value="",
            tooltip=(
                "Path of the written EXR sequence as a #### pattern, e.g. /.../plate_v001/plate.####.exr. "
                "Plug it into End Flow or Read EXR's path."
            ),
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
            tooltip="EXR frames written so far, updated during the run.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._frames_written_param)
        self._frame_rate_param = ParameterFloat(
            name="frame_rate",
            default_value=0.0,
            tooltip="Frame rate of the source video.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._frame_rate_param)

        self._output_sequence = ProjectFileSequenceParameter(
            node=self,
            name="output_sequence",
            default_filename="plate.exr",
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
            result_details_tooltip="Details about the conversion",
            result_details_placeholder="Conversion details will appear here.",
            parameter_group_initially_collapsed=True,
        )

    # ------------------------------------------------------------------ UI

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        if parameter.name == self._mode_param.name:
            inverse = value == colour.MODE_INVERSE_VIEW
            raw = value == colour.MODE_NONE
            for p, show in (
                (self._display_param, inverse),
                (self._view_param, inverse),
                (self._input_cs_param, not inverse and not raw),
                (self._output_cs_param, not raw),
            ):
                (self.show_parameter_by_name if show else self.hide_parameter_by_name)(p.name)
        elif parameter.name == self._display_param.name:
            views = self._views_by_display.get(str(value))
            if views:
                current = self.get_parameter_value(self._view_param.name)
                default = current if current in views else views[0]
                self._update_option_choices(self._view_param.name, views, default)

    # ------------------------------------------------------------- helpers

    def _on_fail(self, details: str) -> None:
        self._set_status_results(was_successful=False, result_details=details)
        logger.error("%s: %s", self.name, details)

    def _str(self, param: Parameter) -> str:
        value = self.get_parameter_value(param.name)
        return "" if value is None else str(value)

    def _int(self, param: Parameter) -> int:
        return int(self.get_parameter_value(param.name) or 0)

    def _video_location(self) -> str | None:
        value = self.get_parameter_value(self._video_param.name)
        location = coerce_path(value)
        if not location:
            return None
        return File(location).resolve()

    def _config_from_input(self) -> tuple[str, dict[str, str]]:
        artifact = self.get_parameter_value(self._ocio_config_param.name)
        if artifact is None:
            return colour.config_source(), {}
        if isinstance(artifact, dict):
            path, ctx = artifact.get("file_path"), artifact.get("context_vars") or {}
        else:
            path, ctx = getattr(artifact, "file_path", None), getattr(artifact, "context_vars", None) or {}
        return colour.config_source(path), {str(k): str(v) for k, v in dict(ctx).items()}

    # ------------------------------------------------------------- process

    async def aprocess(self) -> None:  # noqa: C901, PLR0911, PLR0912, PLR0915
        self._clear_execution_status()
        for param, empty in (
            (self._output_path_param, ""),
            (self._first_frame_path_param, ""),
            (self._frames_written_param, 0),
        ):
            self.parameter_output_values[param.name] = empty

        source = self._video_location()
        if not source:
            self._on_fail("No video provided. Connect a video or enter a file path.")
            return

        try:
            ffmpeg, ffprobe = await to_thread(run.get_or_fetch_platform_executables_else_raise)
        except Exception as e:
            self._on_fail(f"ffmpeg not found: {e}")
            return

        try:
            info = await to_thread(video.probe, ffprobe, source)
        except video.VideoError as e:
            self._on_fail(str(e))
            return

        # --- Reference EXR ---
        ref: reference.ReferenceInfo | None = None
        ref_path = coerce_path(self.get_parameter_value(self._reference_param.name))
        if ref_path:
            try:
                ref = await to_thread(reference.read_reference, File(ref_path).resolve())
            except reference.ReferenceError as e:
                self._on_fail(str(e))
                return

        # --- Colour ---
        config_src, context_vars = self._config_from_input()
        output_cs = self._str(self._output_cs_param)
        notes: list[str] = []
        try:
            config = await to_thread(colour.load_config, config_src)
            if ref is not None and ref.colorspace:
                if config.getColorSpace(ref.colorspace) is not None:
                    output_cs = ref.colorspace
                else:
                    notes.append(
                        f"reference colorspace '{ref.colorspace}' is not in the OCIO config, kept '{output_cs}'"
                    )
            plan = colour.plan_transform(
                config,
                info,
                mode=self._str(self._mode_param),
                input_colorspace=self._str(self._input_cs_param),
                output_colorspace=output_cs,
                display=self._str(self._display_param),
                view=self._str(self._view_param),
            )
            processor = colour.build_processor(config, plan, context_vars)
        except colour.ColourError as e:
            self._on_fail(str(e))
            return

        # --- Range and format ---
        start_frame = self._int(self._start_frame_param)
        max_frames = self._int(self._frame_count_in_param)
        first_number = self._int(self._first_number_param)
        if info.first_frame is not None:
            first_number = info.first_frame + start_frame  # image sequences keep their frame numbers
        threads = max(1, min(16, self._int(self._threads_param) or _DEFAULT_THREADS))
        with_alpha = info.has_alpha and bool(self.get_parameter_value(self._alpha_param.name))
        pixel_type = self._str(self._pixel_type_param) or exr.PIXEL_HALF
        compression = self._str(self._compression_param) or "ZIP"
        if pixel_type not in exr.PIXEL_CHOICES:
            self._on_fail(f"Unknown pixel_type '{pixel_type}'.")
            return
        timecode, tc_from_ref, header_fps, extra_header = info.timecode, False, info.frame_rate, {}
        reformat: video.Reformat | None = None
        if ref is not None:
            if ref.first_frame is not None:
                first_number = ref.first_frame
            pixel_type = ref.pixel_type or pixel_type
            compression = ref.compression or compression
            if ref.timecode:
                timecode, tc_from_ref = ref.timecode, True
            header_fps = ref.frame_rate or info.frame_rate
            extra_header = dict(ref.extra_header)
            extra_header["prepbuddy/reference"] = ref.path
            fit = self._str(self._reformat_param) or video.FIT_WIDTH
            ref_w, ref_h = ref.data_size
            if fit != _REFORMAT_OFF:
                if fit not in video.FIT_CHOICES:
                    self._on_fail(
                        f"Unknown reformat '{fit}'. Use one of {', '.join([*video.FIT_CHOICES, _REFORMAT_OFF])}."
                    )
                    return
                reformat = video.Reformat(
                    width=ref_w, height=ref_h, fit=fit, filter=self._str(self._resize_filter_param) or "lanczos"
                )
                # Same pixel grid as the plate, so Merge/Shuffle line up frame for frame.
                extra_header["dataWindow"] = ref.data_window
                extra_header["displayWindow"] = ref.display_window
                if (ref_w, ref_h) != (info.width, info.height):
                    notes.append(f"reformatted {info.width}x{info.height} to {ref_w}x{ref_h} ({fit})")
                    src_aspect, ref_aspect = info.width / info.height, ref_w / ref_h
                    if abs(src_aspect / ref_aspect - 1) > 0.01:  # noqa: PLR2004
                        notes.append(
                            f"aspect ratios differ ({src_aspect:.3f} vs {ref_aspect:.3f}), "
                            f"so the '{fit}' reformat {'stretched' if fit == video.FIT_STRETCH else 'cropped or padded'} it"
                        )
            elif (ref_w, ref_h) != (info.width, info.height):
                notes.append(f"video is {info.width}x{info.height} but the reference is {ref_w}x{ref_h} (reformat off)")
            if ref.frame_rate and abs(float(ref.frame_rate) - float(info.frame_rate)) > 0.01:
                notes.append(
                    f"video is {float(info.frame_rate):.3f} fps but the reference is {float(ref.frame_rate):.3f}"
                )
        if compression not in exr.COMPRESSION:
            self._on_fail(f"Unknown compression '{compression}'.")
            return
        if info.frame_count is not None and start_frame >= info.frame_count:
            self._on_fail(f"start_frame {start_frame} is past the end of the video ({info.frame_count} frames).")
            return

        expected = info.frame_count
        if expected is not None:
            expected -= start_frame
            if max_frames:
                expected = min(expected, max_frames)
        frame_rate = float(info.frame_rate)
        self.parameter_output_values[self._frame_rate_param.name] = frame_rate

        settings = exr.FrameSettings(
            processor=processor,
            pixel_type=pixel_type,
            compression=compression,
            premultiply=True,
            header=exr.base_header(
                plan=plan, frame_rate=header_fps, source=source, config_source=config_src, extra=extra_header
            ),
            source_timecode=timecode,
            frame_rate=header_fps,
        )
        try:
            cmd = video.decode_command(
                ffmpeg,
                source,
                info,
                start_frame=start_frame,
                frame_count=max_frames,
                with_alpha=with_alpha,
                matrix=self._str(self._matrix_param) or video.MATRIX_AUTO,
                yuv_range=self._str(self._range_param) or video.RANGE_AUTO,
                reformat=reformat,
            )
        except video.VideoError as e:
            self._on_fail(str(e))
            return
        out_w, out_h = (reformat.width, reformat.height) if reformat else (info.width, info.height)

        try:
            output_file = coerce_path(self.get_parameter_value(self._output_file_param.name))
            destination = PatternDestination(output_file) if output_file else self._output_sequence.build_sequence()
        except Exception as e:
            self._on_fail(f"Could not set up the output folder: {e}")
            return

        logger.info(
            "%s: converting '%s' (%dx%d %s, %s fps, %s frames) with %s",
            self.name,
            source,
            info.width,
            info.height,
            info.pix_fmt,
            f"{frame_rate:.3f}",
            expected if expected is not None else "?",
            plan.describe(),
        )

        # --- Decode on one thread, convert and write on a pool ---
        loop = asyncio.get_running_loop()
        written = 0
        first_path = ""
        error: str | None = None
        log_step = max(1, (expected or 100) * _LOG_INTERVAL_PCT // 100)

        def _write(index: int, path: Path, pixels: Any) -> str:
            exr.write_frame(
                path, pixels, settings, source_index=start_frame + index, timecode_index=index if tc_from_ref else None
            )
            return str(path)

        reader = video.FrameReader(cmd, out_w, out_h, 4 if with_alpha else 3)
        try:
            with reader, ThreadPoolExecutor(max_workers=threads) as pool:
                pending: set[asyncio.Future[str]] = set()

                async def _drain(wait_all: bool) -> None:
                    nonlocal pending, written, error
                    if not pending:
                        return
                    done, pending = await asyncio.wait(
                        pending, return_when=asyncio.ALL_COMPLETED if wait_all else asyncio.FIRST_COMPLETED
                    )
                    for fut in done:
                        exc = fut.exception()
                        if exc is not None:
                            error = error or f"Failed to write a frame: {exc}"
                            continue
                        written += 1
                        self.parameter_output_values[self._frames_written_param.name] = written
                        if written % log_step == 0:
                            self.publish_update_to_parameter(self._frames_written_param.name, written)

                index = 0
                while error is None:
                    pixels = await to_thread(reader.read)
                    if pixels is None:
                        break
                    # Resolve on the event loop, where the node's workflow is bound.
                    path = Path(destination.entry(first_number + index).resolve())
                    fut = loop.run_in_executor(pool, _write, index, path, pixels)
                    if index == 0:
                        first_path = await fut
                        written = 1
                        self.parameter_output_values[self._frames_written_param.name] = written
                    else:
                        pending.add(fut)
                    index += 1
                    # Keep only a few decoded frames in memory at once.
                    if len(pending) > threads:
                        await _drain(wait_all=False)
                await _drain(wait_all=True)
                if error is None:
                    await to_thread(reader.finish)
        except (video.VideoError, OSError, RuntimeError, ValueError) as e:
            error = error or str(e)

        self.publish_update_to_parameter(self._frames_written_param.name, written)
        if error is not None:
            self._on_fail(f"{error} ({written} frame(s) written before it stopped)")
            return
        if written == 0:
            self._on_fail(f"No frames decoded. ffmpeg said: {reader.stderr_text() or 'nothing'}")
            return

        pattern = sequence_pattern(first_path)
        self.parameter_output_values[self._output_path_param.name] = pattern
        self.parameter_output_values[self._first_frame_path_param.name] = first_path
        self.publish_update_to_parameter(self._output_path_param.name, pattern)
        self.publish_update_to_parameter(self._first_frame_path_param.name, first_path)

        last = first_number + written - 1

        details = (
            f"Wrote {written} frames ({first_number}-{last}) at {frame_rate:.3f} fps to {pattern}; "
            f"{out_w}x{out_h}, {pixel_type} {compression}"
            f"{', RGBA' if with_alpha else ''}; colour: {plan.describe()}; OCIO config: {config_src}"
        )
        if ref is not None:
            details += f"; matched reference {ref.describe()}"
            if ref.first_frame is not None and ref.frame_count and written != ref.frame_count:
                notes.append(f"wrote {written} frames but the reference has {ref.frame_count}")
        if expected is not None and written != expected:
            notes.append(f"ffprobe expected {expected} frames")
        if notes:
            details += ". Note: " + "; ".join(notes)
        self._set_status_results(was_successful=True, result_details=details)
        logger.info("%s: %s", self.name, details)
