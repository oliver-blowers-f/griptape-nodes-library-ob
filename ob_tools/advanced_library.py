"""OB TOOLING advanced library hook: registers the "CS Studio Farm" publish target when a farm is reachable.

Never raises during library load; on machines with no farm (e.g. the Mac without the studio share) it
registers nothing, so the Publish menu is unchanged there.
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

from griptape_nodes.node_library.advanced_node_library import AdvancedNodeLibrary

_LIB_ROOT = str(Path(__file__).resolve().parents[1])
if _LIB_ROOT not in sys.path:
    sys.path.insert(0, _LIB_ROOT)

from ob_tools.publishers import farm  # noqa: E402

logger = logging.getLogger("griptape_nodes")


def _publish_options(request):
    from griptape_nodes.retained_mode.events.workflow_events import (
        GetPublishOptionsResultSuccess,
        PublishFieldType,
        PublishOptionField,
    )

    fields = [
        PublishOptionField(**{**f, "field_type": PublishFieldType(f["field_type"])})
        for f in farm.options(request.workflow_name, request.current_selections)
    ]
    return GetPublishOptionsResultSuccess(
        fields=fields, title="Send to CS Studio Farm", button_label="Send to farm", loading_label="Queuing",
        result_details="Farm publish options.")


def _publish(request):
    from griptape_nodes.node_library.workflow_registry import WorkflowRegistry
    from griptape_nodes.retained_mode.events.workflow_events import (
        PublishWorkflowResultFailure,
        PublishWorkflowResultSuccess,
    )

    try:
        wf = WorkflowRegistry.get_workflow_by_name(request.workflow_name)
        if wf.file_path is None:
            raise ValueError("Save the workflow before sending it to the farm.")
        path = WorkflowRegistry.get_complete_file_path(wf.file_path)
        job = farm.submit(request.workflow_name, path, request.metadata)
    except Exception as e:  # noqa: BLE001 - shown to the user in the publish dialog
        logger.warning("CS Studio Farm publish failed: %s", e)
        return PublishWorkflowResultFailure(result_details=f"CS Studio Farm: {e}")
    msg = farm.success_message(job)
    logger.info(msg)
    return PublishWorkflowResultSuccess(
        published_workflow_file_path=str(path), metadata={"farm_job_id": job["id"]},
        skip_published_workflow_registration=True, result_details=msg)


def _start_farm_watcher() -> None:
    """Farm results come back into this engine's open graph (ob_tools/farm_watcher.py). Never raises."""
    try:
        import asyncio

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            loop = None
        from ob_tools import farm_watcher

        farm_watcher.start(loop)
    except Exception as e:  # noqa: BLE001 - never break library load
        logger.warning("OB TOOLING: farm watcher not started: %s", e)


class OBToolingAdvancedLibrary(AdvancedNodeLibrary):
    def after_library_nodes_loaded(self, library_data, library) -> None:  # noqa: ARG002
        try:
            if not farm.available():
                return
            _start_farm_watcher()
            from griptape_nodes.retained_mode.events.workflow_events import (
                PublishWorkflowRegisteredEventData,
                PublishWorkflowRequest,
            )
            from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes

            GriptapeNodes.LibraryManager().on_register_event_handler(
                request_type=PublishWorkflowRequest,
                handler=_publish,
                library_data=library_data,
                event_data=PublishWorkflowRegisteredEventData(
                    start_flow_node_type="StartFlow",
                    start_flow_node_library_name="Griptape Nodes Library",
                    end_flow_node_type="EndFlow",
                    end_flow_node_library_name="Griptape Nodes Library",
                    get_publish_options=_publish_options,
                    display_name="CS Studio Farm",
                    description="Queue this saved workflow on the studio render farm (cpu or gpu pool).",
                    icon="server",
                ),
            )
        except Exception as e:  # noqa: BLE001 - never break library load
            logger.warning("OB TOOLING: CS Studio Farm publisher not registered: %s", e)
