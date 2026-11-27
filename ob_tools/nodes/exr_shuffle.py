"""EXRShuffle node: Nuke Shuffle2-style channel routing for EXR files and sequences."""

from __future__ import annotations

import asyncio
import dataclasses
import logging
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from griptape_nodes.exe_types.core_types import Parameter, ParameterGroup, ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_components.project_file_sequence_parameter import ProjectFileSequenceParameter
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_dict import ParameterDict
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.files.file import File
from griptape_nodes.traits.file_system_picker import FileSystemPicker
from griptape_nodes.traits.options import Options
from griptape_nodes.traits.widget import Widget
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core import shuffle
from ob_tools.core.paths import coerce_path
from ob_tools.nodes.mov_to_exr import sequence_pattern

logger = logging.getLogger("griptape_nodes")

_DEFAULT_THREADS = 4
_LIBRARY_NAME = "OB TOOLING"
_WIDGET_NAME = "ShuffleWidget"
_TARGETS = (("red", "A:R"), ("green", "A:G"), ("blue", "A:B"), ("alpha", shuffle.UNCHANGED))


def _resolve(raw: Any) -> str:
    """A path, #### pattern, or artifact with a path value, resolved to a local path."""
    value = coerce_path(raw)
    return File(value).resolve() if value else ""


class EXRShuffle(SuccessFailureNode):
    """Route channels from EXR inputs A and B into an output layer, like Nuke's Shuffle2.

    Every channel of A passes through. The output layer's red, green, blue and alpha are each
    filled from any channel of A or B, a constant 0 or 1, or left unchanged. Works on single
    files and on frame sequences; B's frames are matched to A's by frame number.
    """

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)

        # --- Inputs ---
        self._a_param = ParameterString(
            name="input_a",
            display_name="A",
            default_value="",
            tooltip="EXR file or #### sequence. All of its channels pass through to the output.",
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )
        self._b_param = ParameterString(
            name="input_b",
            display_name="B",
            default_value="",
            tooltip="Optional second EXR file or sequence to take channels from. A single file is used for every frame.",
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )
        for param in (self._a_param, self._b_param):
            param.add_trait(FileSystemPicker(allow_files=True, allow_directories=False, file_extensions=[".exr"]))
            self.add_parameter(param)

        # --- Routing ---
        # The Shuffle2-style editor. It reads and writes the output_layer and out_* parameters
        # below directly (synced parameters); its own value only holds the channel lists read
        # from A and B and which layers its two input blocks show.
        self._editor_param = ParameterDict(
            name="shuffle_editor",
            display_name="Shuffle",
            default_value={
                "a_channels": [],
                "b_channels": [],
                "in1": {"source": "A", "layer": "rgba"},
                "in2": {"source": "B", "layer": "none"},
            },
            tooltip="Wire input channels to output channels, like Nuke's Shuffle.",
            allowed_modes={ParameterMode.PROPERTY},
            traits={
                Widget(
                    name=_WIDGET_NAME,
                    library=_LIBRARY_NAME,
                    synced_parameters=["output_layer", *(f"out_{t}" for t, _ in _TARGETS)],
                )
            },
        )
        self.add_parameter(self._editor_param)
        self._keep_param = ParameterBool(
            name="keep_a_channels",
            default_value=True,
            tooltip="Pass all of A's other channels through (like Nuke). Off writes only the output layer.",
            allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
        )
        self.add_parameter(self._keep_param)

        choices = shuffle.dropdown_choices(["R", "G", "B", "A"], [])
        with ParameterGroup(name="Channels", ui_options={"collapsed": True}) as routing_group:
            self._layer_param = ParameterString(
                name="output_layer",
                default_value=shuffle.RGBA_LAYER,
                tooltip=(
                    "Layer to write into. 'rgba' writes R, G, B, A; any other name, e.g. 'matte', "
                    "writes matte.R, matte.G, matte.B, matte.A."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._layer_param.add_trait(Options(choices=[shuffle.RGBA_LAYER], allow_custom=True))
            self._route_params: dict[str, ParameterString] = {}
            for target, default in _TARGETS:
                param = ParameterString(
                    name=f"out_{target}",
                    display_name=target,
                    default_value=default,
                    tooltip=(
                        f"Source of the output layer's {target}: a channel of A or B, 0 (black), 1 (white), "
                        f"or {shuffle.UNCHANGED} to leave it as A has it."
                    ),
                    allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
                )
                param.add_trait(Options(choices=choices, allow_custom=True))
                self._route_params[target] = param
        self.add_node_element(routing_group)

        # --- EXR ---
        with ParameterGroup(name="EXR") as exr_group:
            self._pixel_type_param = ParameterString(
                name="pixel_type",
                default_value=shuffle.SAME_AS_A,
                tooltip="Keep each channel's type, or convert float channels to HALF or FLOAT.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._pixel_type_param.add_trait(Options(choices=[shuffle.SAME_AS_A, *shuffle.PIXEL_TYPES]))
            self._compression_param = ParameterString(
                name="compression",
                default_value=shuffle.SAME_AS_A,
                tooltip="Compression of the written files. 'same as A' copies A's.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
            self._compression_param.add_trait(Options(choices=[shuffle.SAME_AS_A, *shuffle.COMPRESSION]))
        self.add_node_element(exr_group)

        with ParameterGroup(name="Advanced", ui_options={"collapsed": True}) as advanced_group:
            self._threads_param = ParameterInt(
                name="threads",
                default_value=_DEFAULT_THREADS,
                min_val=1,
                max_val=16,
                tooltip="Frames shuffled at once (1-16).",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        self.add_node_element(advanced_group)

        # --- Outputs ---
        self._output_path_param = ParameterString(
            name="output_path",
            display_name="Output File Path",
            default_value="",
            tooltip="Path of the written EXR sequence as a #### pattern. Plug it into End Flow or another node.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._output_path_param)
        self._frames_written_param = ParameterInt(
            name="frames_written",
            default_value=0,
            tooltip="Frames written so far, updated during the run.",
            allowed_modes={ParameterMode.OUTPUT},
        )
        self.add_parameter(self._frames_written_param)

        self._output_sequence = ProjectFileSequenceParameter(
            node=self, name="output_sequence", default_filename="shuffle.exr"
        )
        self._output_sequence.add_parameter()

        self._create_status_parameters(
            result_details_tooltip="Details about the shuffle",
            result_details_placeholder="Shuffle details will appear here.",
            parameter_group_initially_collapsed=True,
        )

    # ------------------------------------------------------------------ UI

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        if parameter.name in (self._a_param.name, self._b_param.name):
            self._refresh_choices()

    def _channels_of(self, param: Parameter) -> list[str]:
        try:
            path = _resolve(self.get_parameter_value(param.name))
            return shuffle.channel_names(path) if path else []
        except Exception:  # noqa: BLE001 - a half-typed path just leaves the dropdowns as they are
            return []

    def _refresh_choices(self) -> None:
        a_channels, b_channels = self._channels_of(self._a_param), self._channels_of(self._b_param)
        editor = dict(self.get_parameter_value(self._editor_param.name) or {})
        editor["a_channels"], editor["b_channels"] = a_channels, b_channels
        self.set_parameter_value(self._editor_param.name, editor)
        if not a_channels and not b_channels:
            return
        choices = shuffle.dropdown_choices(a_channels, b_channels)
        for param in self._route_params.values():
            current = str(self.get_parameter_value(param.name) or shuffle.UNCHANGED)
            self._update_option_choices(param.name, choices if current in choices else [*choices, current], current)
        layers = [shuffle.RGBA_LAYER, *sorted({c.rsplit(".", 1)[0] for c in a_channels + b_channels if "." in c})]
        current_layer = str(self.get_parameter_value(self._layer_param.name) or shuffle.RGBA_LAYER)
        self._update_option_choices(
            self._layer_param.name, layers if current_layer in layers else [*layers, current_layer], current_layer
        )

    # ------------------------------------------------------------- process

    def _on_fail(self, details: str) -> None:
        self._set_status_results(was_successful=False, result_details=details)
        logger.error("%s: %s", self.name, details)

    def _str(self, param: Parameter) -> str:
        value = self.get_parameter_value(param.name)
        return "" if value is None else str(value)

    async def aprocess(self) -> None:  # noqa: C901
        self._clear_execution_status()
        self.parameter_output_values[self._output_path_param.name] = ""
        self.parameter_output_values[self._frames_written_param.name] = 0

        a_path = _resolve(self.get_parameter_value(self._a_param.name))
        b_path = _resolve(self.get_parameter_value(self._b_param.name))
        if not a_path:
            self._on_fail("No A input. Enter an EXR file or #### sequence path, or connect one.")
            return

        spec = shuffle.ShuffleSpec(
            layer=self._str(self._layer_param) or shuffle.RGBA_LAYER,
            red=self._str(self._route_params["red"]),
            green=self._str(self._route_params["green"]),
            blue=self._str(self._route_params["blue"]),
            alpha=self._str(self._route_params["alpha"]),
            keep_a_channels=bool(self.get_parameter_value(self._keep_param.name)),
            pixel_type=self._str(self._pixel_type_param) or shuffle.SAME_AS_A,
            compression=self._str(self._compression_param) or shuffle.SAME_AS_A,
        )
        try:
            spec.validate()
            provenance = {"prepbuddy/shuffle": spec.describe(), "prepbuddy/shuffleA": a_path}
            if b_path:
                provenance["prepbuddy/shuffleB"] = b_path
            spec = dataclasses.replace(spec, extra_header=provenance)
            if spec.uses_b() and not b_path:
                raise shuffle.ShuffleError("A channel is routed from B, but B is empty.")
            pairs = await to_thread(shuffle.pair_frames, a_path, b_path if spec.uses_b() else None)
            destination = self._output_sequence.build_sequence()
        except shuffle.ShuffleError as e:
            self._on_fail(str(e))
            return
        except Exception as e:
            self._on_fail(f"Could not set up the shuffle: {e}")
            return

        threads = max(1, min(16, int(self.get_parameter_value(self._threads_param.name) or _DEFAULT_THREADS)))
        # Resolve every output path on the event loop, where the node's workflow is bound.
        outputs = [Path(destination.entry(pair.number).resolve()) for pair in pairs]

        loop = asyncio.get_running_loop()
        written = 0
        errors: list[str] = []
        with ThreadPoolExecutor(max_workers=threads) as pool:
            futures = [
                loop.run_in_executor(pool, shuffle.shuffle_frame, pair.a, pair.b, out, spec)
                for pair, out in zip(pairs, outputs, strict=True)
            ]
            for fut in asyncio.as_completed(futures):
                try:
                    await fut
                except Exception as e:  # noqa: BLE001 - reported per frame
                    errors.append(str(e))
                    continue
                written += 1
                self.parameter_output_values[self._frames_written_param.name] = written
                if written % max(1, len(pairs) // 10) == 0:
                    self.publish_update_to_parameter(self._frames_written_param.name, written)
        self.publish_update_to_parameter(self._frames_written_param.name, written)

        if errors:
            self._on_fail(f"{len(errors)} of {len(pairs)} frame(s) failed. First error: {errors[0]}")
            return

        pattern = sequence_pattern(outputs[0])
        self.parameter_output_values[self._output_path_param.name] = pattern
        self.publish_update_to_parameter(self._output_path_param.name, pattern)
        frames = f"{pairs[0].number}-{pairs[-1].number}" if len(pairs) > 1 else str(pairs[0].number)
        details = f"Shuffled {written} frame(s) ({frames}) to {pattern}: {spec.describe()}"
        if not spec.keep_a_channels:
            details += "; only the output layer was kept"
        self._set_status_results(was_successful=True, result_details=details)
        logger.info("%s: %s", self.name, details)
