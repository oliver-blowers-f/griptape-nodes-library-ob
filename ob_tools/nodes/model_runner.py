"""Model Runner: run any model that has a descriptor in models/ on an EXR sequence.

Picking a model rebuilds the "Model settings" group from the descriptor's params. Those
parameters are created as user-defined so a saved workflow keeps them (with their sliders and
choices) and Griptape can remove them, and their wires, cleanly when you pick another model.
"""

from __future__ import annotations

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
from griptape_nodes.traits.options import Options
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core import colour
from ob_tools.core import denoise_job as job
from ob_tools.core.model_runner import descriptor as dsc
from ob_tools.core.model_runner import runtime
from ob_tools.core.nafnet import DEVICE_CHOICES
from ob_tools.core.paths import PatternDestination, coerce_path
from ob_tools.nodes.mov_to_exr import _config_choices, sequence_pattern

logger = logging.getLogger("griptape_nodes")

NO_MODEL = "none"
SETTINGS_GROUP = "Model settings"
_DEFAULT_FIRST_FRAME = 1001


def _choices(catalogue: dsc.Catalogue) -> list[str]:
    return [NO_MODEL, *sorted(catalogue.models)]


def build_parameter(spec: dsc.ParamSpec) -> Parameter:
    """The node parameter for one descriptor param."""
    common: dict[str, Any] = {
        "name": spec.node_name,
        "display_name": spec.label or spec.name.replace("_", " "),
        "tooltip": spec.help or spec.name,
        "allowed_modes": {ParameterMode.INPUT, ParameterMode.PROPERTY},
        "user_defined": True,
    }
    ranged = spec.min is not None and spec.max is not None
    if spec.type == "float":
        param: Parameter = ParameterFloat(
            default_value=float(spec.default),
            slider=ranged,
            min_val=spec.min,
            max_val=spec.max,
            **common,
        )
    elif spec.type == "int":
        param = ParameterInt(
            default_value=int(spec.default),
            slider=ranged,
            min_val=None if spec.min is None else int(spec.min),
            max_val=None if spec.max is None else int(spec.max),
            **common,
        )
    elif spec.type == "bool":
        param = ParameterBool(default_value=bool(spec.default), **common)
    else:
        param = ParameterString(default_value=str(spec.default), **common)
        if spec.type == "choice":
            param.add_trait(Options(choices=list(spec.choices)))
    param.parent_element_name = SETTINGS_GROUP
    return param


def _write(out_path: Path, header: dict, channels: dict[str, np.ndarray], extra_header: dict) -> Path:
    hdr = {k: v for k, v in header.items() if k not in job._WRITER_OWNED} | extra_header  # noqa: SLF001
    compression = header.get("compression", job.OpenEXR.ZIP_COMPRESSION)
    return job._write(out_path, hdr, channels, compression)  # noqa: SLF001


class ModelRunner(SuccessFailureNode):
    """Run a model described in models/*.yaml on an EXR sequence.

    image_to_image models (denoise, restore) replace RGB; image_to_matte models (roto) write a
    matte layer. Every other channel and the header are kept, and frame numbers stay the same.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        catalogue = dsc.scan()
        colourspaces, _, _ = _config_choices()

        self._model_param = ParameterString(
            name="model",
            default_value=NO_MODEL,
            tooltip=(
                "The model to run, from the descriptors in the library's models/ folder. Picking one "
                "rebuilds the Model settings below."
            ),
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )
        self._model_param.add_trait(Options(choices=_choices(catalogue)))
        self.add_parameter(self._model_param)
        self._info_param = ParameterString(
            name="model_info",
            default_value=self._catalogue_note(catalogue),
            multiline=True,
            tooltip="What the chosen model is, its licence and where its weights come from.",
            allowed_modes={ParameterMode.PROPERTY},
        )
        self.add_parameter(self._info_param)

        with ParameterGroup(name="Input") as input_group:
            self._input_param = ParameterString(
                name="input",
                display_name="Input (EXR sequence)",
                default_value="",
                tooltip="An EXR frame or #### sequence path, e.g. MOV to EXR's or Denoise's output_path.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._input_cs_param = ParameterString(
                name="input_colorspace",
                default_value=job.AUTO,
                tooltip="The EXRs' colourspace. auto reads the EXR's colorspace attribute, else assumes ACEScg.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._input_cs_param.add_trait(Options(choices=[job.AUTO, *colourspaces], allow_custom=True))
            self._start_param = ParameterInt(
                name="start_frame",
                default_value=0,
                tooltip="Frames to skip at the start of the sequence.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._max_param = ParameterInt(
                name="max_frames",
                default_value=0,
                tooltip="Frames to process. 0 = all.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(input_group)

        with ParameterGroup(name="Run") as run_group:
            self._device_param = ParameterString(
                name="device",
                default_value="auto",
                tooltip="auto picks CUDA, then Apple Metal (MPS), then CPU, within what the model supports.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._device_param.add_trait(Options(choices=DEVICE_CHOICES))
            self._mix_param = ParameterFloat(
                name="mix",
                default_value=1.0,
                slider=True,
                min_val=0.0,
                max_val=1.0,
                tooltip="Image models: blend between the source (0) and the model's result (1).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._alpha_param = ParameterBool(
                name="matte_to_alpha",
                default_value=False,
                tooltip="Matte models: also write the matte into the main A channel.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(run_group)

        self.add_node_element(ParameterGroup(name=SETTINGS_GROUP))

        self._output_path_param = ParameterString(
            name="output_path",
            display_name="Output File Path",
            default_value="",
            tooltip="The written EXR sequence as a #### pattern. Plug it into End Flow, EXR Shuffle or another node.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._output_path_param)
        self._frames_written_param = ParameterInt(
            name="frames_written",
            default_value=0,
            tooltip="Frames done so far, updated during the run.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._frames_written_param)
        self._output_sequence = ProjectFileSequenceParameter(
            node=self, name="output_sequence", default_filename="model.exr"
        )
        self._output_sequence.add_parameter()
        self._output_file_param = ParameterString(
            name="output_file",
            default_value="",
            tooltip=(
                "Optional absolute #### path to write the frames to exactly. Empty writes a new versioned "
                "folder in the project's outputs, named by output_sequence. The batch runner sets this."
            ),
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )
        self.add_parameter(self._output_file_param)
        self._create_status_parameters(
            result_details_tooltip="Details about the run",
            result_details_placeholder="Run details will appear here.",
            parameter_group_initially_collapsed=True,
        )
        self._show_for(None)

    # ------------------------------------------------------------- model switching

    @staticmethod
    def _catalogue_note(catalogue: dsc.Catalogue) -> str:
        if not catalogue.broken:
            return "Pick a model."
        lines = ["Pick a model. These descriptors couldn't be read:"]
        lines += [f"- {name}: {why}" for name, why in catalogue.broken.items()]
        return "\n".join(lines)

    def _model_parameters(self) -> list[Parameter]:
        return [p for p in self.parameters if p.name.startswith(dsc.PARAM_PREFIX)]

    def _remove(self, param: Parameter) -> None:
        """Remove through the engine so wires into the parameter go too; directly if not in a flow."""
        try:
            from griptape_nodes.retained_mode.events.parameter_events import (
                RemoveParameterFromNodeRequest,
                RemoveParameterFromNodeResultSuccess,
            )
            from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

            result = GriptapeNodes.handle_request(
                RemoveParameterFromNodeRequest(parameter_name=param.name, node_name=self.name)
            )
            if isinstance(result, RemoveParameterFromNodeResultSuccess):
                return
        except Exception:  # noqa: BLE001,S110 - fall back below
            pass
        if self.get_parameter_by_name(param.name) is not None:
            self.remove_parameter_element(param)

    def _show_for(self, desc: dsc.Descriptor | None) -> None:
        kind = desc.io.kind if desc else ""
        (self.show_parameter_by_name if kind == "image_to_image" else self.hide_parameter_by_name)("mix")
        (self.show_parameter_by_name if kind == "image_to_matte" else self.hide_parameter_by_name)("matte_to_alpha")

    def _set_info(self, text: str) -> None:
        self.set_parameter_value(self._info_param.name, text)

    def select_model(self, model_id: str) -> None:
        """Rebuild the Model settings group for `model_id`."""
        for param in self._model_parameters():
            self._remove(param)
        if not model_id or model_id == NO_MODEL:
            self._show_for(None)
            self._set_info("Pick a model.")
            return
        catalogue = dsc.scan()
        options = self._model_param.find_elements_by_type(Options)
        if options:
            options[0].choices = _choices(catalogue)
        desc = catalogue.models.get(model_id)
        if desc is None:
            why = next((v for k, v in catalogue.broken.items() if model_id in k), "no descriptor has that id")
            self._show_for(None)
            self._set_info(f"Can't use '{model_id}': {why}")
            return
        for spec in desc.params:
            self.add_parameter(build_parameter(spec))
        self._show_for(desc)
        info = desc.summary()
        if desc.warnings:
            info += "\n" + "\n".join(f"Warning: {w}" for w in desc.warnings)
        self._set_info(info)

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        if parameter.name == self._model_param.name:
            self.select_model(str(value or NO_MODEL))
        return super().after_value_set(parameter, value)

    # ------------------------------------------------------------- helpers

    def _on_fail(self, details: str) -> None:
        self._set_status_results(was_successful=False, result_details=details)
        logger.error("%s: %s", self.name, details)

    def _str(self, name: str) -> str:
        value = self.get_parameter_value(name)
        return "" if value is None else str(value)

    def _progress(self, written: int) -> None:
        self.parameter_output_values[self._frames_written_param.name] = written
        self.publish_update_to_parameter(self._frames_written_param.name, written)

    def model_params(self, desc: dsc.Descriptor) -> dict[str, Any]:
        """Current values of the model's settings, by descriptor name (defaults where missing)."""
        values = {}
        for spec in desc.params:
            value = self.get_parameter_value(spec.node_name) if self.get_parameter_by_name(spec.node_name) else None
            if value is None:
                value = spec.default
            if spec.type == "float":
                value = float(value)
            elif spec.type == "int":
                value = int(value)
            elif spec.type == "bool":
                value = bool(value)
            else:
                value = str(value)
            if spec.type in ("float", "int"):
                if spec.min is not None:
                    value = max(value, type(value)(spec.min))
                if spec.max is not None:
                    value = min(value, type(value)(spec.max))
            values[spec.name] = value
        return values

    # ------------------------------------------------------------- process

    async def aprocess(self) -> None:  # noqa: C901, PLR0911, PLR0912, PLR0915
        self._clear_execution_status()
        self.parameter_output_values[self._output_path_param.name] = ""
        self.parameter_output_values[self._frames_written_param.name] = 0

        model_id = self._str(self._model_param.name)
        if not model_id or model_id == NO_MODEL:
            self._on_fail("No model chosen.")
            return
        catalogue = await to_thread(dsc.scan)
        desc = catalogue.models.get(model_id)
        if desc is None:
            self._on_fail(f"No usable descriptor for '{model_id}': {catalogue.broken or 'not found in models/'}")
            return
        params = self.model_params(desc)

        raw_input = coerce_path(self.get_parameter_value(self._input_param.name))
        if not raw_input:
            self._on_fail("No input. Enter an EXR #### sequence path.")
            return
        if not job.is_exr_input(raw_input):
            self._on_fail("Model Runner reads EXR sequences. Convert videos with MOV to EXR Sequence first.")
            return

        try:
            config = await to_thread(colour.load_config, colour.config_source())
        except colour.ColourError as e:
            self._on_fail(str(e))
            return
        try:
            frames = job.exr_frames(raw_input, int(self.get_parameter_value("start_frame") or 0),
                                    int(self.get_parameter_value("max_frames") or 0))  # fmt: skip
            first_header, _ = await to_thread(job.read_exr, frames[0][1])
            plan = job.plan_exr(config, first_header, self._str("input_colorspace"), desc.io.colourspace, {})
        except (job.DenoiseJobError, OSError, RuntimeError) as e:
            self._on_fail(str(e))
            return

        try:
            output_file = coerce_path(self.get_parameter_value(self._output_file_param.name))
            destination = PatternDestination(output_file) if output_file else self._output_sequence.build_sequence()
        except Exception as e:  # noqa: BLE001
            self._on_fail(f"Could not set up the output folder: {e}")
            return

        try:
            device = runtime.pick_device(desc, self._str("device"))
            fn = await to_thread(runtime.load_model, desc, device)
        except runtime.RunError as e:
            self._on_fail(str(e))
            return

        mix = min(
            1.0,
            max(0.0, float(self.get_parameter_value("mix") if self.get_parameter_value("mix") is not None else 1.0)),
        )
        to_alpha = bool(self.get_parameter_value("matte_to_alpha"))
        extra_header = {
            "prepbuddy/model": desc.id,
            "prepbuddy/modelSettings": ", ".join(f"{k}={v}" for k, v in params.items()),
        }
        layer = desc.io.output_layer

        def _one(src_path: Path, out_path: Path) -> str:
            header, channels = job.read_exr(src_path)
            names = job.rgb_names(channels, src_path)
            dtype = channels[names[0]].dtype
            src_rgb = np.stack([channels[n] for n in names], axis=-1).astype(np.float32)
            work = job.apply_rgb(plan.to_working, src_rgb.copy())
            result = runtime.run_frame(desc, fn, work, params)
            out = dict(channels)
            if desc.io.kind == "image_to_image":
                result = work + (result - work) * mix
                out_rgb = job.apply_rgb(plan.from_working, result)
                for i, n in enumerate(names):
                    out[n] = out_rgb[..., i].astype(dtype)
            else:
                out[f"{layer}.A"] = result.astype(dtype)
                if to_alpha:
                    out["rgba.A" if names[0].startswith("rgba.") else "A"] = result.astype(dtype)
            _write(out_path, header, out, extra_header | {"prepbuddy/modelSource": str(src_path)})
            return str(out_path)

        written, first_path = 0, ""
        try:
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
        finally:
            runtime.free_memory(device)

        pattern = sequence_pattern(first_path)
        self.parameter_output_values[self._output_path_param.name] = pattern
        self.publish_update_to_parameter(self._output_path_param.name, pattern)
        what = "RGB replaced" if desc.io.kind == "image_to_image" else f"matte in layer '{layer}'"
        text = (
            f"{desc.name} on {device}: {written} frame(s) to {pattern} ({what}). Colour: "
            f"'{plan.input_colorspace}' run in '{plan.working_space}'"
            + (f" ({plan.note})" if plan.note else "")
            + f". Settings: {extra_header['prepbuddy/modelSettings'] or 'none'}"
        )
        self._set_status_results(was_successful=True, result_details=text)
        logger.info("%s: %s", self.name, text)
