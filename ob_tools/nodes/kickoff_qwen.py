"""Kickoff Plan Shot (Qwen): the planner step of the Kickoff canvas on a local Qwen via Ollama.

Drop-in for the Describe Image (Claude) node: reference_image + prompt from Kickoff Shot Brief in,
reply out to Kickoff Write Plan. No per-token cost; the plate never leaves the machine.
"""

from __future__ import annotations

import logging
from typing import Any

from griptape_nodes.exe_types.param_types.parameter_image import ParameterImage
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core.kickoff import qwen
from ob_tools.nodes.cleanup import _IN, _OUT
from ob_tools.nodes.kickoff import _KickoffNode

logger = logging.getLogger("ob_tools")


class KickoffPlanQwen(_KickoffNode):
    """Send the contact sheet and the planner's prompt to a local Qwen and output its reply."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(ParameterImage(name="reference_image", tooltip="Contact sheet from Kickoff Shot Brief.",
                                          allowed_modes=_IN))
        self.add_parameter(ParameterString(name="prompt", default_value="", tooltip="Planner prompt from Kickoff "
                                           "Shot Brief.", allowed_modes=_IN, ui_options={"multiline": True}))
        self.add_parameter(ParameterString(name="model", default_value=qwen.DEFAULT_MODEL,
                                           tooltip="Ollama model tag.", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="host", default_value="", tooltip="Ollama URL. Blank: "
                                           "CSSTUDIO_OLLAMA_HOST or http://localhost:11434.", allowed_modes=_IN))
        self.add_parameter(ParameterInt(name="context_tokens", default_value=32768, tooltip="Model context size.",
                                        allowed_modes=_IN))
        self.add_parameter(ParameterString(name="reply", default_value="", tooltip="The planner's reply (JSON).",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self._add_status("plan")

    def _run(self) -> dict:
        prompt = self._str("prompt")
        if not prompt:
            raise ValueError("No prompt: connect Kickoff Shot Brief's prompt.")
        img = self.get_parameter_value("reference_image")
        images = [qwen.image_bytes(img)] if img else []
        return qwen.chat(prompt, images, model=self._str("model") or qwen.DEFAULT_MODEL,
                         host=self._str("host") or None,
                         num_ctx=int(self.get_parameter_value("context_tokens") or 32768))

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            r = await to_thread(self._run)
        except Exception as e:  # noqa: BLE001 - shown on the node
            logger.exception("Kickoff Plan Shot (Qwen) failed")
            self._fail(f"Qwen planner failed: {e}. Is Ollama running with the model pulled?")
            return
        self._out("reply", r["text"])
        self._ok(f"Qwen replied in {r['seconds']} s ({r['output_tokens']} tokens, {r['tokens_per_s']} tok/s)")
