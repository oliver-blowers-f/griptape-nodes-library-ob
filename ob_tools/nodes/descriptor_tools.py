"""Nodes for drafting Model Runner descriptors with a Griptape Agent.

    Descriptor Prompt  ->  Agent (prompt)  ->  Validate Model Descriptor  ->  models/drafts/<id>.yaml

The agent drafts; Validate Model Descriptor looks up the real commit and hashes itself, checks
the rules and saves a draft. A person reviews it and moves it to models/ to make it runnable.
"""

from __future__ import annotations

import logging
from typing import Any

from griptape_nodes.exe_types.core_types import ParameterMode
from griptape_nodes.exe_types.node_types import SuccessFailureNode
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core.model_runner import drafting

logger = logging.getLogger("griptape_nodes")


class DescriptorPrompt(SuccessFailureNode):
    """Read a model's Hugging Face or GitHub page and build the prompt for an Agent node."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterString(
                name="model_link",
                default_value="",
                tooltip="Hugging Face model link or owner/name, or a GitHub repo link.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            ParameterString(
                name="notes",
                default_value="",
                multiline=True,
                tooltip="What you want the model for, e.g. 'roto matte of people', and anything you know about it.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            ParameterString(
                name="prompt",
                default_value="",
                multiline=True,
                tooltip="Plug this into an Agent node's prompt.",
                allowed_modes={ParameterMode.OUTPUT},
            )
        )
        self._create_status_parameters(
            result_details_tooltip="What was read from the model page",
            result_details_placeholder="Details will appear here.",
            parameter_group_initially_collapsed=True,
        )

    async def aprocess(self) -> None:
        self._clear_execution_status()
        link = str(self.get_parameter_value("model_link") or "").strip()
        if not link:
            self._set_status_results(was_successful=False, result_details="No model_link.")
            return
        page = await to_thread(drafting.fetch_page, link)
        prompt = await to_thread(drafting.build_prompt, page, str(self.get_parameter_value("notes") or ""))
        self.parameter_output_values["prompt"] = prompt
        self.publish_update_to_parameter("prompt", prompt)
        details = f"Read {page.ref} ({page.kind}): README {len(page.readme)} characters."
        if page.problems:
            details += " Problems: " + "; ".join(page.problems)
        self._set_status_results(was_successful=True, result_details=details)


class ValidateDescriptor(SuccessFailureNode):
    """Check a drafted descriptor, pin its commit and hashes, and save it to models/drafts/."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterString(
                name="descriptor_text",
                default_value="",
                multiline=True,
                tooltip="The drafted YAML, e.g. an Agent node's output. A ```yaml block inside a reply is found.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            ParameterBool(
                name="resolve_online",
                default_value=True,
                tooltip=(
                    "Look up the Hugging Face commit and download url files to hash them. Off only checks the format."
                ),
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        self.add_parameter(
            ParameterBool(
                name="save_draft",
                default_value=True,
                tooltip="Save the pinned draft to the library's models/drafts/ folder.",
                allowed_modes={ParameterMode.INPUT, ParameterMode.PROPERTY},
            )
        )
        for name, tip in (
            ("output_path", "Where the draft was saved."),
            ("descriptor_yaml", "The pinned descriptor."),
            ("report", "What was checked and pinned, and what to review."),
        ):
            self.add_parameter(
                ParameterString(
                    name=name,
                    default_value="",
                    multiline=name != "output_path",
                    tooltip=tip,
                    allowed_modes={ParameterMode.OUTPUT},
                )
            )
        self.add_parameter(
            ParameterBool(
                name="is_valid",
                default_value=False,
                tooltip="True when the draft passes every check and is pinned, ready for review.",
                allowed_modes={ParameterMode.OUTPUT},
            )
        )
        self._create_status_parameters(
            result_details_tooltip="Validation summary",
            result_details_placeholder="The validation report will appear here.",
            parameter_group_initially_collapsed=False,
        )

    def _out(self, name: str, value: Any) -> None:
        self.parameter_output_values[name] = value
        self.publish_update_to_parameter(name, value)

    async def aprocess(self) -> None:
        self._clear_execution_status()
        for name, empty in (("output_path", ""), ("descriptor_yaml", ""), ("report", ""), ("is_valid", False)):
            self.parameter_output_values[name] = empty
        text = str(self.get_parameter_value("descriptor_text") or "")
        if not text.strip():
            self._set_status_results(was_successful=False, result_details="No descriptor_text.")
            return
        online = bool(self.get_parameter_value("resolve_online"))
        data, report = await to_thread(drafting.validate, text, online=online)
        path = ""
        if data is not None:
            from ob_tools.core.model_runner.descriptor import to_yaml

            self._out("descriptor_yaml", to_yaml(data))
            if self.get_parameter_value("save_draft"):
                path = str(await to_thread(drafting.save_draft, data, report))
                self._out("output_path", path)
        report_text = report.text()
        self._out("report", report_text)
        self._out("is_valid", report.ok and online)
        if not report.ok:
            self._set_status_results(was_successful=False, result_details=report_text)
            return
        nxt = f"Saved to {path}. Review it, then move it to models/ and commit." if path else "Not saved."
        self._set_status_results(was_successful=True, result_details=f"{nxt}\n\n{report_text}")
        logger.info("%s: %s", self.name, nxt)
