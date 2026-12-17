"""Lens Undistort node: estimate lens distortion with AnyCalib, write an undistorted plate, STMaps and a Nuke script."""

from __future__ import annotations

import logging
import re
from pathlib import Path
from typing import Any

from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_components.project_file_sequence_parameter import ProjectFileSequenceParameter
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.traits.file_system_picker import FileSystemPicker
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core import colour, exr, lens, lens_job, nafnet
from ob_tools.core import denoise_job as job
from ob_tools.core import nukescript as nks
from ob_tools.core.paths import PatternDestination, coerce_path
from ob_tools.nodes.mov_to_exr import _config_choices, sequence_pattern

logger = logging.getLogger("griptape_nodes")

_DEFAULT_FIRST_FRAME = 1001
_PIXEL_CHOICES = [job.SAME_AS_INPUT, *exr.PIXEL_CHOICES]
_COMPRESSION_CHOICES = [job.SAME_AS_INPUT, *exr.COMPRESSION_CHOICES]
_FRAME_PART = re.compile(r"[._]?(#+|%0\d+d|@+|\d+)(\.[A-Za-z0-9]+)$")


def _stem(first_path: str) -> str:
    """'/out/sh010_lens.1001.exr' -> 'sh010_lens'."""
    name = Path(first_path).name
    m = _FRAME_PART.search(name)
    return name[: m.start()] if m else Path(name).stem


class LensUndistort(SuccessFailureNode):
    """Estimate a plate's lens distortion with AnyCalib and undistort it.

    A few frames spread over the shot are analysed and the median lens is used for the whole shot
    (fixed lenses; zooms that change during the shot aren't handled). Writes the undistorted EXR
    sequence with overscan, 32-bit undistort and redistort STMaps for Nuke, the lens as JSON
    (OpenCV-compatible) and a .nk script wiring it together.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        colourspaces, _, _ = _config_choices()

        # --- Input ---
        with ParameterGroup(name="Input") as input_group:
            self._input_param = ParameterString(
                name="input",
                display_name="Input (EXR sequence)",
                default_value="",
                tooltip="An EXR frame or #### sequence path, e.g. the denoised plate from Denoise (NAFNet).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._input_param.add_trait(
                FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".exr"])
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
                tooltip="Frames to undistort. 0 does the whole sequence. The lens is still estimated from the frames chosen here.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(input_group)

        # --- Lens ---
        with ParameterGroup(name="Lens") as lens_group:
            self._lens_file_param = ParameterString(
                name="lens_file",
                default_value="",
                tooltip=(
                    "Optional lens JSON written by this node for another shot with the same lens. "
                    "When set, no estimation is done and that lens is used."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._lens_file_param.add_trait(
                FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".json"])
            )
            self._camera_model_param = ParameterString(
                name="camera_model",
                default_value=lens.DEFAULT_CAMERA_MODEL,
                tooltip=(
                    "Distortion model fitted (Brown-Conrady radial). simple_radial:N = one focal length and N radial "
                    "terms (k1..kN); radial:N = separate x and y focal lengths. simple_radial:1 (default) was by far "
                    "the steadiest in tests; k2 and up are often fitted wildly from a single image."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._camera_model_param.add_trait(Options(choices=lens.CAMERA_MODELS))
            self._samples_param = ParameterInt(
                name="sample_frames",
                default_value=5,
                min_val=1,
                max_val=50,
                tooltip="Frames analysed, spread over the shot. The median of their estimates is used.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._centred_param = ParameterBool(
                name="centred_lens",
                default_value=True,
                tooltip="Keep the lens centre at the middle of the frame (steadier). Turn off for off-centre or cropped plates.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(lens_group)

        # --- Output options ---
        with ParameterGroup(name="Output") as out_group:
            self._write_plate_param = ParameterBool(
                name="write_undistorted",
                default_value=True,
                tooltip="Write the undistorted EXR sequence. Off writes only the STMaps, lens JSON and Nuke script.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._overscan_param = ParameterBool(
                name="overscan",
                default_value=True,
                tooltip=(
                    "Keep the parts of the image that move outside the frame when undistorting, as EXR overscan "
                    "(data window beyond the format). Off crops to the plate's format."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._pixel_type_param = ParameterString(
                name="pixel_type",
                default_value=job.SAME_AS_INPUT,
                tooltip="Undistorted plate's pixel type. STMaps are always 32-bit float.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._pixel_type_param.add_trait(Options(choices=_PIXEL_CHOICES))
            self._compression_param = ParameterString(
                name="compression",
                default_value=job.SAME_AS_INPUT,
                tooltip="Undistorted plate's compression.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._compression_param.add_trait(Options(choices=_COMPRESSION_CHOICES))
        self.add_node_element(out_group)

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
                    "The plate's colourspace, used only to show AnyCalib a normal-looking image. "
                    "'auto' reads the EXR's colorspace attribute, else assumes ACEScg. Pixels are never colour converted."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._input_cs_param.add_trait(Options(choices=[job.AUTO, *colourspaces], allow_custom=True))
        self.add_node_element(colour_group)

        # --- Model ---
        with ParameterGroup(name="Model", ui_options={"collapsed": True}) as model_group:
            self._model_param = ParameterString(
                name="model",
                default_value=lens.DEFAULT_MODEL,
                tooltip=(
                    "anycalib_dist (default): trained on distorted images, measured slightly more accurate on "
                    "distorted plates. anycalib_gen: also trained on undistorted photos."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._model_param.add_trait(Options(choices=lens.MODEL_CHOICES))
            spec = lens.MODELS[lens.DEFAULT_MODEL]
            self._weights_param = ParameterString(
                name="weights_path",
                default_value="",
                tooltip=(
                    f"Optional local AnyCalib .pt file. Empty downloads the chosen model once "
                    f"({spec.size_bytes / 1e9:.1f} GB) to {nafnet.models_dir()}."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._weights_param.add_trait(
                FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".pt"])
            )
            self._device_param = ParameterString(
                name="device",
                default_value=nafnet.DEVICE_AUTO,
                tooltip="auto picks CUDA, then Apple Metal (mps), then CPU. Falls back to CPU if a step isn't supported.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._device_param.add_trait(Options(choices=nafnet.DEVICE_CHOICES))
        self.add_node_element(model_group)

        # --- Outputs ---
        def _out(name: str, tooltip: str, display: str | None = None) -> ParameterString:
            p = ParameterString(
                name=name,
                display_name=display or name,
                default_value="",
                tooltip=tooltip,
                allowed_modes={ParameterMode.OUTPUT},
            )
            self.add_parameter(p)
            return p

        self._output_path_param = _out(
            "output_path",
            "The undistorted EXR sequence as a #### pattern (empty if write_undistorted is off).",
            "Output File Path",
        )
        self._undistort_stmap_param = _out(
            "undistort_stmap", "32-bit STMap: plate -> undistorted (Nuke STMap, uv = rgb)."
        )
        self._redistort_stmap_param = _out("redistort_stmap", "32-bit STMap: undistorted -> back to the plate's lens.")
        self._lens_json_param = _out("lens_json", "The lens as JSON, incl. OpenCV camera matrix and distCoeffs.")
        self._nuke_script_param = _out(
            "nuke_script",
            "A .nk script: the plate undistorted and redistorted with STMaps and with Nuke LensDistortion nodes.",
        )
        self._lens_summary_param = _out("lens_summary", "One-line description of the estimated lens.")
        self._frames_written_param = ParameterInt(
            name="frames_written",
            default_value=0,
            tooltip="Frames undistorted so far, updated during the run.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._frames_written_param)

        self._output_sequence = ProjectFileSequenceParameter(
            node=self, name="output_sequence", default_filename="lens_undistort.exr"
        )
        self._output_sequence.add_parameter()
        self._output_file_param = ParameterString(
            name="output_file",
            default_value="",
            tooltip=(
                "Optional absolute #### path for the undistorted frames, e.g. /shots/sh010/prep/lens/v001/"
                "sh010_undistort.####.exr. STMaps, JSON and .nk go in the same folder. Empty writes a new versioned "
                "folder in the project's outputs. The batch runner sets this."
            ),
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )
        self.add_parameter(self._output_file_param)

        self._create_status_parameters(
            result_details_tooltip="Details about the lens estimate and undistortion",
            result_details_placeholder="Lens details will appear here.",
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

    def _bool(self, param: Parameter) -> bool:
        value = self.get_parameter_value(param.name)
        return bool(param.default_value if value is None else value)

    def _config_from_input(self) -> tuple[str, dict[str, str]]:
        artifact = self.get_parameter_value(self._ocio_config_param.name)
        if artifact is None:
            return colour.config_source(), {}
        if isinstance(artifact, dict):
            path, ctx = artifact.get("file_path"), artifact.get("context_vars") or {}
        else:
            path, ctx = getattr(artifact, "file_path", None), getattr(artifact, "context_vars", None) or {}
        return colour.config_source(path), {str(k): str(v) for k, v in dict(ctx).items()}

    def _set_output(self, param: Parameter, value: Any) -> None:
        self.parameter_output_values[param.name] = value
        self.publish_update_to_parameter(param.name, value)

    # ------------------------------------------------------------- process

    async def aprocess(self) -> None:  # noqa: C901, PLR0911, PLR0912, PLR0915
        self._clear_execution_status()
        outs = (
            self._output_path_param,
            self._undistort_stmap_param,
            self._redistort_stmap_param,
            self._lens_json_param,
            self._nuke_script_param,
            self._lens_summary_param,
        )
        for p in outs:
            self.parameter_output_values[p.name] = ""
        self.parameter_output_values[self._frames_written_param.name] = 0

        source = coerce_path(self.get_parameter_value(self._input_param.name))
        if not source:
            self._on_fail("No input. Enter an EXR sequence path (####), e.g. the denoised plate.")
            return
        if not job.is_exr_input(source):
            self._on_fail(f"'{source}' is not an EXR. Convert video with MOV to EXR first.")
            return
        try:
            frames = job.exr_frames(source, self._int(self._start_frame_param), self._int(self._max_frames_param))
            width, height, _data, _display = await to_thread(lens_job.plate_format, frames[0][1])
        except (job.DenoiseJobError, lens.LensError, OSError, RuntimeError) as e:
            self._on_fail(str(e))
            return

        # --- Output locations ---
        try:
            output_file = coerce_path(self.get_parameter_value(self._output_file_param.name))
            destination = PatternDestination(output_file) if output_file else self._output_sequence.build_sequence()
            first_number = frames[0][0] if frames[0][0] is not None else _DEFAULT_FIRST_FRAME
            first_out = Path(destination.entry(first_number).resolve())
        except Exception as e:  # noqa: BLE001
            self._on_fail(f"Could not set up the output folder: {e}")
            return
        out_dir, stem = first_out.parent, _stem(str(first_out))

        # --- Lens ---
        lens_file = coerce_path(self.get_parameter_value(self._lens_file_param.name)).strip()
        camera_model = self._str(self._camera_model_param) or lens.DEFAULT_CAMERA_MODEL
        if lens_file:
            try:
                the_lens = lens.read_lens_json(Path(lens_file).expanduser())
            except lens.LensError as e:
                self._on_fail(str(e))
                return
            if (the_lens.width, the_lens.height) != (width, height):
                self._on_fail(
                    f"The lens file is for {the_lens.width}x{the_lens.height} but the plate is {width}x{height}."
                )
                return
            how = f"lens from {lens_file}"
        else:
            try:
                the_lens, how = await self._estimate(frames, width, height, camera_model)
            except (lens.LensError, nafnet.ModelError, colour.ColourError, job.DenoiseJobError) as e:
                self._on_fail(str(e))
                return
        self._set_output(self._lens_summary_param, the_lens.describe())

        # --- STMaps, JSON ---
        window = lens.undistorted_window(the_lens, overscan=self._bool(self._overscan_param))
        try:
            und_path, red_path, unreachable = await to_thread(
                lens_job.write_stmaps,
                the_lens,
                window,
                out_dir / f"{stem}_undistort_stmap.exr",
                out_dir / f"{stem}_redistort_stmap.exr",
            )
            json_path = await to_thread(lens.write_lens_json, the_lens, out_dir / f"{stem}_lens.json")
        except Exception as e:  # noqa: BLE001
            self._on_fail(f"Could not write the STMaps / lens file: {e}")
            return
        self._set_output(self._undistort_stmap_param, str(und_path))
        self._set_output(self._redistort_stmap_param, str(red_path))
        self._set_output(self._lens_json_param, str(json_path))

        # --- Undistorted plate ---
        written, pattern = 0, ""
        if self._bool(self._write_plate_param):
            plan = lens_job.plan_undistort(
                the_lens, window, {"prepbuddy/lens": the_lens.describe(), "software": "OB TOOLING Lens Undistort"}
            )
            pixel_type = self._str(self._pixel_type_param) or job.SAME_AS_INPUT
            compression = self._str(self._compression_param) or job.SAME_AS_INPUT
            first_path = ""
            for offset, (number, src_path) in enumerate(frames):
                out_number = number if number is not None else _DEFAULT_FIRST_FRAME + offset
                out_path = Path(destination.entry(out_number).resolve())
                try:
                    path = await to_thread(lens_job.undistort_frame, src_path, out_path, plan, pixel_type, compression)
                except Exception as e:  # noqa: BLE001 - say which frame
                    self._on_fail(f"Frame {src_path.name} failed: {e} ({written} frame(s) written before it stopped)")
                    return
                first_path = first_path or str(path)
                written += 1
                self._set_output(self._frames_written_param, written)
            pattern = sequence_pattern(first_path)
            self._set_output(self._output_path_param, pattern)

        # --- Nuke script ---
        last_number = first_number + len(frames) - 1
        nk_path = out_dir / f"{stem}_lens.nk"
        try:
            nks.save(
                nk_path,
                lens.nuke_script(
                    plate=sequence_pattern(str(frames[0][1])) if frames[0][0] is not None else str(frames[0][1]),
                    first=first_number,
                    last=last_number,
                    undistort_stmap=str(und_path),
                    redistort_stmap=str(red_path),
                    undistorted=pattern or sequence_pattern(str(first_out)),
                    lens=the_lens,
                    width=width,
                    height=height,
                )
            )
        except OSError as e:
            self._on_fail(f"Could not write the Nuke script: {e}")
            return
        self._set_output(self._nuke_script_param, str(nk_path))

        overscan_text = (
            f"overscan data window {window.x0},{window.y0} to {window.x1},{window.y1}"
            if (window.x0, window.y0, window.x1, window.y1) != (0, 0, width - 1, height - 1)
            else "no overscan needed"
        )
        warn = (
            f" Warning: {unreachable:.1%} of plate pixels fold over in this lens model and are black in the redistort map."
            if unreachable > 0.001
            else ""
        )
        plate_text = f"Undistorted {written} frame(s) to {pattern}" if written else "Undistorted plate not written"
        text = f"{plate_text}; {the_lens.describe()}; {how}; {overscan_text}.{warn}"
        self._set_status_results(was_successful=True, result_details=text)
        logger.info("%s: %s", self.name, text)

    async def _estimate(self, frames, width: int, height: int, camera_model: str) -> tuple[lens.Lens, str]:
        model_id = self._str(self._model_param) or lens.DEFAULT_MODEL
        device = nafnet.pick_device(self._str(self._device_param) or nafnet.DEVICE_AUTO)
        weights = await to_thread(lens.ensure_weights, model_id, self._str(self._weights_param).strip())
        model = await to_thread(lens.load_model, weights, device)

        config_src, context_vars = self._config_from_input()
        config = await to_thread(colour.load_config, config_src)
        first_header, _ = await to_thread(job.read_exr, frames[0][1])
        src_cs, note = lens_job.input_colourspace(config, first_header, self._str(self._input_cs_param))
        processor = lens_job.analysis_processor(config, src_cs, context_vars)

        picks = lens.sample_indices(len(frames), max(1, self._int(self._samples_param) or 5))
        centred = self._bool(self._centred_param)
        samples, numbers = [], []
        for i in picks:
            number, path = frames[i]
            rgb = await to_thread(lens_job.analysis_rgb, path, processor)
            try:
                est = await to_thread(lens.estimate_frame, model, rgb, device, camera_model, centred)
            except Exception as e:  # noqa: BLE001 - some MPS builds lack an op AnyCalib uses
                if device.type == "cpu":
                    raise lens.LensError(f"AnyCalib failed on {path.name}: {e}") from e
                logger.warning("%s: AnyCalib failed on %s (%s); retrying on CPU", self.name, device, e)
                device = nafnet.pick_device("cpu")
                model = await to_thread(lens.load_model, weights, device)
                est = await to_thread(lens.estimate_frame, model, rgb, device, camera_model, centred)
            samples.append(est)
            numbers.append(number)
        the_lens = lens.lens_from_intrinsics(
            samples, width, height, camera_model, source=str(frames[0][1]), frames=numbers
        )
        spread = ""
        if len(samples) > 1:
            k1s = [s[3 if camera_model.startswith("simple_") else 4] for s in samples]
            spread = f", k1 range {min(k1s):+.4f} to {max(k1s):+.4f}"
        how = (
            f"AnyCalib {model_id} on {device}, {len(samples)} frame(s){spread}; analysed through the "
            f"'{src_cs}' display view" + (f" ({note})" if note else "")
        )
        return the_lens, how
