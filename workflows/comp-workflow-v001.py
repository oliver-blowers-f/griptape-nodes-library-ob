# /// script
# dependencies = []
# 
# [tool.griptape-nodes]
# name = "comp-workflow-v001"
# schema_version = "0.21.0"
# engine_version_created_with = "0.113.0"
# node_libraries_referenced = [["Griptape Nodes Library", "0.92.0"], ["OB TOOLING", "0.7.0"]]
# node_types_used = [["Griptape Nodes Library", "EndFlow"], ["Griptape Nodes Library", "StartFlow"], ["OB TOOLING", "CompRegrain"]]
# description = "Compositing: merges the prep elements over the denoised plate, redistorts them through the Lens STMap and regrains (DasGrain-style, automatic analyse and sample box)"
# is_griptape_provided = false
# is_template = true
# is_internal = false
# creation_date = 2026-12-07T15:00:00.000000Z
# last_modified_date = 2026-12-07T15:00:00.000000Z
# workflow_shape = "{\"inputs\": {\"Start Flow\": {\"exec_out\": {\"name\": \"exec_out\", \"tooltip\": \"Connection to the next node in the execution chain\", \"type\": \"parametercontroltype\", \"input_types\": [\"parametercontroltype\"], \"output_type\": \"parametercontroltype\", \"default_value\": null, \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": false, \"mode_allowed_property\": false, \"mode_allowed_output\": true, \"ui_options\": {\"parameter_render_location\": \"top\", \"display_name\": \"Flow Out\"}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": null, \"parent_element_name\": null}, \"elements\": {\"name\": \"elements\", \"tooltip\": \"Element EXRs to comp (Cleanup / Object Replacement outputs), separated by ';'\", \"type\": \"str\", \"input_types\": [\"str\"], \"output_type\": \"str\", \"default_value\": \"\", \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": true, \"mode_allowed_output\": true, \"ui_options\": {\"is_custom\": true, \"is_user_added\": true}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": \"\", \"parent_element_name\": null}, \"output_file\": {\"name\": \"output_file\", \"tooltip\": \"Where to write the comp: an EXR #### pattern\", \"type\": \"str\", \"input_types\": [\"str\"], \"output_type\": \"str\", \"default_value\": \"\", \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": true, \"mode_allowed_output\": true, \"ui_options\": {\"is_custom\": true, \"is_user_added\": true}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": \"\", \"parent_element_name\": null}, \"shot\": {\"name\": \"shot\", \"tooltip\": \"Shot name\", \"type\": \"str\", \"input_types\": [\"str\"], \"output_type\": \"str\", \"default_value\": \"\", \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": true, \"mode_allowed_output\": true, \"ui_options\": {\"is_custom\": true, \"is_user_added\": true}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": \"\", \"parent_element_name\": null}}}, \"outputs\": {\"End Flow\": {\"exec_in\": {\"name\": \"exec_in\", \"tooltip\": \"Control path when the flow completed successfully\", \"type\": \"parametercontroltype\", \"input_types\": [\"parametercontroltype\"], \"output_type\": \"parametercontroltype\", \"default_value\": null, \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": false, \"mode_allowed_output\": false, \"ui_options\": {\"parameter_render_location\": \"top\", \"display_name\": \"Succeeded\"}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": null, \"parent_element_name\": null}, \"failed\": {\"name\": \"failed\", \"tooltip\": \"Control path when the flow failed\", \"type\": \"parametercontroltype\", \"input_types\": [\"parametercontroltype\"], \"output_type\": \"parametercontroltype\", \"default_value\": null, \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": false, \"mode_allowed_output\": false, \"ui_options\": {\"parameter_render_location\": \"top\", \"display_name\": \"Failed\"}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": null, \"parent_element_name\": null}, \"was_successful\": {\"name\": \"was_successful\", \"tooltip\": \"Indicates whether it completed without errors.\", \"type\": \"bool\", \"input_types\": [\"bool\"], \"output_type\": \"bool\", \"default_value\": false, \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": false, \"mode_allowed_property\": true, \"mode_allowed_output\": false, \"ui_options\": {}, \"settable\": false, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": null, \"parent_element_name\": \"Status\"}, \"result_details\": {\"name\": \"result_details\", \"tooltip\": \"Details about the operation result\", \"type\": \"str\", \"input_types\": [\"str\"], \"output_type\": \"str\", \"default_value\": null, \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": false, \"mode_allowed_output\": false, \"ui_options\": {\"multiline\": true, \"placeholder_text\": \"Details about the completion or failure will be shown here.\"}, \"settable\": false, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": null, \"parent_element_name\": \"Status\"}, \"output_path\": {\"name\": \"output_path\", \"tooltip\": \"The comp EXR sequence (#### pattern)\", \"type\": \"str\", \"input_types\": [\"str\"], \"output_type\": \"str\", \"default_value\": \"\", \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": true, \"mode_allowed_output\": true, \"ui_options\": {\"is_custom\": true, \"is_user_added\": true}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": \"\", \"parent_element_name\": null}, \"nuke_script\": {\"name\": \"nuke_script\", \"tooltip\": \"The .nk script\", \"type\": \"str\", \"input_types\": [\"str\"], \"output_type\": \"str\", \"default_value\": \"\", \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": true, \"mode_allowed_output\": true, \"ui_options\": {\"is_custom\": true, \"is_user_added\": true}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": \"\", \"parent_element_name\": null}, \"grain_box\": {\"name\": \"grain_box\", \"tooltip\": \"The grain sample box used (DasGrain box knob, y up) @ frame\", \"type\": \"str\", \"input_types\": [\"str\"], \"output_type\": \"str\", \"default_value\": \"\", \"tooltip_as_input\": null, \"tooltip_as_property\": null, \"tooltip_as_output\": null, \"mode_allowed_input\": true, \"mode_allowed_property\": true, \"mode_allowed_output\": true, \"ui_options\": {\"is_custom\": true, \"is_user_added\": true}, \"settable\": true, \"is_user_defined\": true, \"private\": false, \"parent_container_name\": \"\", \"parent_element_name\": null}}}}"
# 
# ///

import argparse
import asyncio
import json
import logging
from griptape_nodes.bootstrap.workflow_executors.local_workflow_executor import LocalWorkflowExecutor
from griptape_nodes.bootstrap.workflow_executors.workflow_executor import WorkflowExecutor
from griptape_nodes.node_library.library_registry import IconVariant, NodeDeprecationMetadata, NodeMetadata
from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest
from griptape_nodes.retained_mode.events.library_events import RegisterLibraryFromFileRequest
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest
from griptape_nodes.retained_mode.events.parameter_events import AddParameterToNodeRequest, AlterParameterDetailsRequest, SetParameterValueRequest
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from griptape_nodes.serialization.values import decode_value
from typing import Any

async def build_workflow() -> None:
    await GriptapeNodes.ahandle_request(RegisterLibraryFromFileRequest(library_name='Griptape Nodes Library', perform_discovery_if_not_found=True))
    await GriptapeNodes.ahandle_request(RegisterLibraryFromFileRequest(library_name='OB TOOLING', perform_discovery_if_not_found=True))
    flow0_name = (await GriptapeNodes.ahandle_request(CreateFlowRequest(parent_flow_name=None, flow_name='ControlFlow_1', metadata={}))).flow_name
    with GriptapeNodes.ContextManager().flow(flow0_name):
        node0_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='StartFlow', specific_library_name='Griptape Nodes Library', node_name='Start Flow', metadata={'position': {'x': 0, 'y': 0}, 'library_node_metadata': {'category': 'workflows', 'description': 'Define the start of a workflow and pass parameters into the flow', 'display_name': 'Start Flow', 'tags': ['workflow', 'execution'], 'icon': None, 'color': None, 'group': 'create', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'StartFlow', 'showaddparameter': True}, initial_setup=True))).node_name
        with GriptapeNodes.ContextManager().node(node0_name):
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='elements', default_value='', tooltip="Element EXRs to comp (Cleanup / Object Replacement outputs), separated by ';'", type='str', input_types=['str'], output_type='str', ui_options={'is_custom': True, 'is_user_added': True}, parent_container_name='', traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='output_file', default_value='', tooltip='Where to write the comp: an EXR #### pattern', type='str', input_types=['str'], output_type='str', ui_options={'is_custom': True, 'is_user_added': True}, parent_container_name='', traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='shot', default_value='', tooltip='Shot name', type='str', input_types=['str'], output_type='str', ui_options={'is_custom': True, 'is_user_added': True}, parent_container_name='', traits=[], initial_setup=True))
        node1_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='CompRegrain', specific_library_name='OB TOOLING', node_name='Comp Regrain', metadata={'position': {'x': 800, 'y': 0}, 'library_node_metadata': {'category': 'prepbuddy', 'description': "Merge the prep elements over the denoised plate, redistort them through the Lens STMap and put the plate's grain back (automatic DasGrain)", 'display_name': 'Comp Regrain', 'tags': None, 'icon': 'layers', 'color': None, 'group': 'cleanup', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'CompRegrain'}, initial_setup=True))).node_name
        node2_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='EndFlow', specific_library_name='Griptape Nodes Library', node_name='End Flow', metadata={'position': {'x': 1600, 'y': 0}, 'library_node_metadata': {'category': 'workflows', 'description': 'Define the end of a workflow and return parameters from the flow', 'display_name': 'End Flow', 'tags': ['workflow', 'execution'], 'icon': None, 'color': None, 'group': 'create', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'EndFlow', 'showaddparameter': True}, initial_setup=True))).node_name
        with GriptapeNodes.ContextManager().node(node2_name):
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='output_path', default_value='', tooltip='The comp EXR sequence (#### pattern)', type='str', input_types=['str'], output_type='str', ui_options={'is_custom': True, 'is_user_added': True}, parent_container_name='', traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='nuke_script', default_value='', tooltip='The .nk script', type='str', input_types=['str'], output_type='str', ui_options={'is_custom': True, 'is_user_added': True}, parent_container_name='', traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='grain_box', default_value='', tooltip='The grain sample box used (DasGrain box knob, y up) @ frame', type='str', input_types=['str'], output_type='str', ui_options={'is_custom': True, 'is_user_added': True}, parent_container_name='', traits=[], initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='exec_out', target_node_name=node1_name, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='elements', target_node_name=node1_name, target_parameter_name='elements', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='output_file', target_node_name=node1_name, target_parameter_name='output_file', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='shot', target_node_name=node1_name, target_parameter_name='shot', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='exec_out', target_node_name=node2_name, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='failure', target_node_name=node2_name, target_parameter_name='failed', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='output_path', target_node_name=node2_name, target_parameter_name='output_path', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='nuke_script', target_node_name=node2_name, target_parameter_name='nuke_script', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='grain_box', target_node_name=node2_name, target_parameter_name='grain_box', initial_setup=True))

def execute_workflow(input: dict, *, workflow_executor: WorkflowExecutor | None=None, **kwargs: Any) -> dict | None:
    return asyncio.run(aexecute_workflow(input=input, workflow_executor=workflow_executor, **kwargs))

async def aexecute_workflow(input: dict, *, workflow_executor: WorkflowExecutor | None=None, **kwargs: Any) -> dict | None:
    if workflow_executor is None:
        workflow_executor = LocalWorkflowExecutor(skip_library_loading=True, workflows_to_register=[__file__], **kwargs)
    async with workflow_executor as executor:
        GriptapeNodes.ContextManager().push_workflow(file_path=__file__)
        await build_workflow()
        await executor.arun(flow_input=input, **kwargs)
    return executor.output

if __name__ == '__main__':
    logging.basicConfig(level=logging.INFO)
    parser = argparse.ArgumentParser()
    LocalWorkflowExecutor.add_cli_arguments(parser)
    parser.add_argument('--json-input', default=None, help='JSON string containing parameter values. Takes precedence over individual parameter arguments if provided.')
    parser.add_argument('--exec_out', dest='exec_out', default=None, help='Connection to the next node in the execution chain')
    parser.add_argument('--elements', dest='elements', default=None, help="Element EXRs to comp (Cleanup / Object Replacement outputs), separated by ';'")
    parser.add_argument('--output_file', dest='output_file', default=None, help='Where to write the comp: an EXR #### pattern')
    parser.add_argument('--shot', dest='shot', default=None, help='Shot name')
    args = parser.parse_args()
    flow_input = {}
    if args.json_input is not None:
        flow_input = json.loads(args.json_input)
    if args.json_input is None:
        if 'Start Flow' not in flow_input:
            flow_input['Start Flow'] = {}
        if args.exec_out is not None:
            flow_input['Start Flow']['exec_out'] = args.exec_out
        if args.elements is not None:
            flow_input['Start Flow']['elements'] = args.elements
        if args.output_file is not None:
            flow_input['Start Flow']['output_file'] = args.output_file
        if args.shot is not None:
            flow_input['Start Flow']['shot'] = args.shot
    executor = LocalWorkflowExecutor.from_cli_args(args, skip_library_loading=True, workflows_to_register=[__file__])
    workflow_output = execute_workflow(input=flow_input, workflow_executor=executor)
    print(workflow_output)
