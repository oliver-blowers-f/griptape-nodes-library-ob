# /// script
# dependencies = []
# 
# [tool.griptape-nodes]
# name = "kickoff-workflow-v001"
# schema_version = "0.21.0"
# engine_version_created_with = "0.113.0"
# node_libraries_referenced = [["Griptape Nodes Library", "0.92.0"], ["OB TOOLING", "0.9.0"]]
# node_types_used = [["Griptape Nodes Library", "DescribeImage"], ["Griptape Nodes Library", "ForEachGroupNode"], ["Griptape Nodes Library", "Group"], ["Griptape Nodes Library", "StartFlow"], ["OB TOOLING", "KickoffProject"], ["OB TOOLING", "KickoffShotBrief"], ["OB TOOLING", "KickoffWritePlan"], ["OB TOOLING", "KickoffReviewPlans"], ["OB TOOLING", "KickoffProvisionFlow"], ["OB TOOLING", "KickoffStartBridge"], ["OB TOOLING", "KickoffProgress"]]
# description = "CS Studio Kickoff: a CSV of plates and briefs in; working directory, 10-frame test ingest, a Claude plan per shot, one review, then a new Flow project with its shots and tasks and the bridge running Denoise, Lens, task(s) and Compositing on autopilot"
# is_griptape_provided = false
# is_template = true
# is_internal = false
# creation_date = 2026-12-10T13:30:00.000000Z
# last_modified_date = 2026-12-10T13:30:00.000000Z
# workflow_shape = "{\"inputs\": {\"Start Flow\": {}}, \"outputs\": {}}"
# 
# ///

import argparse
import asyncio
import json
import logging
from griptape_nodes.bootstrap.workflow_executors.local_workflow_executor import LocalWorkflowExecutor
from griptape_nodes.bootstrap.workflow_executors.workflow_executor import WorkflowExecutor
from griptape_nodes.retained_mode.events.connection_events import CreateConnectionRequest
from griptape_nodes.retained_mode.events.flow_events import CreateFlowRequest
from griptape_nodes.retained_mode.events.library_events import RegisterLibraryFromFileRequest
from griptape_nodes.retained_mode.events.node_events import CreateNodeRequest
from griptape_nodes.retained_mode.events.parameter_events import AddParameterToNodeRequest, SetParameterValueRequest
from griptape_nodes.retained_mode.griptape_nodes import GriptapeNodes
from typing import Any

async def build_workflow() -> None:
    await GriptapeNodes.ahandle_request(RegisterLibraryFromFileRequest(library_name='Griptape Nodes Library', perform_discovery_if_not_found=True))
    await GriptapeNodes.ahandle_request(RegisterLibraryFromFileRequest(library_name='OB TOOLING', perform_discovery_if_not_found=True))
    flow0_name = (await GriptapeNodes.ahandle_request(CreateFlowRequest(parent_flow_name=None, flow_name='ControlFlow_1', metadata={}))).flow_name
    with GriptapeNodes.ContextManager().flow(flow0_name):
        start = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='StartFlow', specific_library_name='Griptape Nodes Library', node_name='Start Flow', metadata={'position': {'x': 100, 'y': 200}, 'library_node_metadata': {'category': 'workflows', 'description': 'Define the start of a workflow and pass parameters into the flow', 'display_name': 'Start Flow', 'tags': None, 'icon': None, 'color': None, 'group': 'create', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'StartFlow', 'size': {'width': 400, 'height': 200}}, initial_setup=True))).node_name
        proj = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='KickoffProject', specific_library_name='OB TOOLING', node_name='Kickoff Project', metadata={'position': {'x': 600, 'y': 200}, 'library_node_metadata': {'category': 'prepbuddy', 'description': 'Read the shot CSV, set up the working directory (publish/work), copy the plates in (10 test frames by default) and seed the memory', 'display_name': 'Kickoff Project', 'tags': None, 'icon': 'folder-plus', 'color': None, 'group': 'kickoff', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'KickoffProject', 'size': {'width': 600, 'height': 1300}}, initial_setup=True))).node_name
        review = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='KickoffReviewPlans', specific_library_name='OB TOOLING', node_name='Kickoff Review Plans', metadata={'position': {'x': 100, 'y': 200}, 'library_node_metadata': {'category': 'prepbuddy', 'description': 'All shot plans as one table; tick approve to release them to Flow', 'display_name': 'Kickoff Review Plans', 'tags': None, 'icon': 'clipboard-check', 'color': None, 'group': 'kickoff', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'KickoffReviewPlans', 'size': {'width': 800, 'height': 1300}}, initial_setup=True))).node_name
        prov = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='KickoffProvisionFlow', specific_library_name='OB TOOLING', node_name='Kickoff Provision Flow', metadata={'position': {'x': 100, 'y': 200}, 'library_node_metadata': {'category': 'prepbuddy', 'description': 'Make the Flow project from the CS Studio Template, sequences, shots and tasks', 'display_name': 'Kickoff Provision Flow', 'tags': None, 'icon': 'cloud-upload', 'color': None, 'group': 'kickoff', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'KickoffProvisionFlow', 'size': {'width': 600, 'height': 900}}, initial_setup=True))).node_name
        bridge = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='KickoffStartBridge', specific_library_name='OB TOOLING', node_name='Kickoff Start Bridge', metadata={'position': {'x': 800, 'y': 200}, 'library_node_metadata': {'category': 'prepbuddy', 'description': "Start or stop the project's Flow bridge (autopilot)", 'display_name': 'Kickoff Start Bridge', 'tags': None, 'icon': 'play', 'color': None, 'group': 'kickoff', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'KickoffStartBridge', 'size': {'width': 600, 'height': 900}}, initial_setup=True))).node_name
        prog = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='KickoffProgress', specific_library_name='OB TOOLING', node_name='Kickoff Progress', metadata={'position': {'x': 1500, 'y': 200}, 'library_node_metadata': {'category': 'prepbuddy', 'description': 'Task status per shot from Flow, and the cost so far', 'display_name': 'Kickoff Progress', 'tags': None, 'icon': 'activity', 'color': None, 'group': 'kickoff', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'KickoffProgress', 'size': {'width': 700, 'height': 900}}, initial_setup=True))).node_name
        g1 = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='Group', specific_library_name='Griptape Nodes Library', node_name='1. Project and ingest', metadata={'position': {'x': 0, 'y': 0}, 'size': {'width': 1300, 'height': 1600}, 'expanded_dimensions': {'width': 1300, 'height': 1600}, 'color': '#10b981', 'library_node_metadata': {'category': 'misc', 'description': 'Create a group node to organize your workflow', 'display_name': 'Group', 'tags': ['workflow', 'organization', 'group'], 'icon': 'group', 'color': None, 'group': 'create', 'deprecation': None, 'is_node_group': True, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'Group', 'is_node_group': True, 'executable': False, 'hideaddparameter': True, 'showConnectionsCollapsed': True, 'group_settings_params': ['description']}, node_names_to_add=[start, proj], initial_setup=True))).node_name
        g3 = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='Group', specific_library_name='Griptape Nodes Library', node_name='3. Review plans', metadata={'position': {'x': 4200, 'y': 0}, 'size': {'width': 1000, 'height': 1600}, 'expanded_dimensions': {'width': 1000, 'height': 1600}, 'color': '#f59e0b', 'library_node_metadata': {'category': 'misc', 'description': 'Create a group node to organize your workflow', 'display_name': 'Group', 'tags': ['workflow', 'organization', 'group'], 'icon': 'group', 'color': None, 'group': 'create', 'deprecation': None, 'is_node_group': True, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'Group', 'is_node_group': True, 'executable': False, 'hideaddparameter': True, 'showConnectionsCollapsed': True, 'group_settings_params': ['description']}, node_names_to_add=[review], initial_setup=True))).node_name
        g4 = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='Group', specific_library_name='Griptape Nodes Library', node_name='4. Launch and progress', metadata={'position': {'x': 5400, 'y': 0}, 'size': {'width': 2300, 'height': 1600}, 'expanded_dimensions': {'width': 2300, 'height': 1600}, 'color': '#ef4444', 'library_node_metadata': {'category': 'misc', 'description': 'Create a group node to organize your workflow', 'display_name': 'Group', 'tags': ['workflow', 'organization', 'group'], 'icon': 'group', 'color': None, 'group': 'create', 'deprecation': None, 'is_node_group': True, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'Group', 'is_node_group': True, 'executable': False, 'hideaddparameter': True, 'showConnectionsCollapsed': True, 'group_settings_params': ['description']}, node_names_to_add=[prov, bridge, prog], initial_setup=True))).node_name
        flow1_name = (await GriptapeNodes.ahandle_request(CreateFlowRequest(parent_flow_name=flow0_name, flow_name='For Each Shot_subflow', metadata={'flow_type': 'NodeGroupFlow'}))).flow_name
        with GriptapeNodes.ContextManager().flow(flow1_name):
            brief = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='KickoffShotBrief', specific_library_name='OB TOOLING', node_name='Kickoff Shot Brief', metadata={'position': {'x': 100, 'y': 250}, 'library_node_metadata': {'category': 'prepbuddy', 'description': "For one shot: a contact sheet of the plate and the planner's prompt", 'display_name': 'Kickoff Shot Brief', 'tags': None, 'icon': 'clapperboard', 'color': None, 'group': 'kickoff', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'KickoffShotBrief', 'size': {'width': 600, 'height': 1000}}, resolution='resolved', initial_setup=True))).node_name
            agent = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='DescribeImage', specific_library_name='Griptape Nodes Library', node_name='Plan Shot (Claude)', metadata={'position': {'x': 800, 'y': 250}, 'library_node_metadata': {'category': 'image', 'description': 'Can be used to describe an image', 'display_name': 'Describe Image', 'tags': ['image', 'text', 'ai', 'vision'], 'icon': None, 'color': None, 'group': 'describe', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'DescribeImage', 'size': {'width': 600, 'height': 1000}}, resolution='resolved', initial_setup=True))).node_name
            with GriptapeNodes.ContextManager().node(agent):
                await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='images_ParameterListUniqueParamID_5b1f0c3e9a7d4e2fb8c6d1a0e4f7b293', tooltip='The image(s) to be described', type='ImageUrlArtifact', input_types=['ImageUrlArtifact', 'ImageArtifact', 'str'], output_type='ImageUrlArtifact', ui_options={'display_name': 'image(s)', 'collapsed': True}, mode_allowed_output=False, parent_container_name='images', traits=[], initial_setup=True))
            write = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='KickoffWritePlan', specific_library_name='OB TOOLING', node_name='Kickoff Write Plan', metadata={'position': {'x': 1500, 'y': 250}, 'library_node_metadata': {'category': 'prepbuddy', 'description': "Check the planner's reply and save the shot's plan", 'display_name': 'Kickoff Write Plan', 'tags': None, 'icon': 'list-checks', 'color': None, 'group': 'kickoff', 'deprecation': None, 'is_node_group': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'KickoffWritePlan', 'size': {'width': 600, 'height': 1000}}, resolution='resolved', initial_setup=True))).node_name
        foreach = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='ForEachGroupNode', specific_library_name='Griptape Nodes Library', node_name='2. Plan each shot', metadata={'position': {'x': 1500, 'y': 0}, 'expanded_dimensions': {'width': 2400, 'height': 1600}, 'color': '#3b82f6', 'size': {'width': 2400, 'height': 1600}, 'library_node_metadata': {'category': 'execution_flow', 'description': 'Group node that iterates over a list or dictionary, executing child nodes for each item', 'display_name': 'ForEach Group', 'tags': ['workflow', 'execution', 'loop'], 'icon': 'repeat', 'color': None, 'group': 'iteration', 'deprecation': None, 'is_node_group': True, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'ForEachGroupNode', 'is_node_group': True, 'executable': True, 'left_parameters': ['exec_in', 'on_each', 'index', 'items', 'current_item'], 'right_parameters': ['exec_out', 'loop_complete', 'new_item_to_add', 'skip_iteration', 'break_loop', 'results'], 'execution_environment': {'Griptape Nodes Library': {'start_flow_node': 'StartFlow', 'parameter_names': []}}, 'group_settings_params': ['flatten_results', 'flatten_depth', 'execution_mode', 'testing_mode', 'test_item_index'], 'subflow_name': 'For Each Shot_subflow'}, node_names_to_add=[brief, agent, write], subflow_name=flow1_name, initial_setup=True))).node_name
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=start, source_parameter_name='exec_out', target_node_name=proj, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=proj, source_parameter_name='exec_out', target_node_name=foreach, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=proj, source_parameter_name='shots', target_node_name=foreach, target_parameter_name='items', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=foreach, source_parameter_name='on_each', target_node_name=brief, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=foreach, source_parameter_name='current_item', target_node_name=brief, target_parameter_name='item', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=foreach, source_parameter_name='current_item', target_node_name=write, target_parameter_name='item', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=brief, source_parameter_name='exec_out', target_node_name=agent, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=brief, source_parameter_name='reference_image', target_node_name=agent, target_parameter_name='images_ParameterListUniqueParamID_5b1f0c3e9a7d4e2fb8c6d1a0e4f7b293', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=brief, source_parameter_name='prompt', target_node_name=agent, target_parameter_name='prompt', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=agent, source_parameter_name='exec_out', target_node_name=write, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=agent, source_parameter_name='output', target_node_name=write, target_parameter_name='reply', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=write, source_parameter_name='exec_out', target_node_name=foreach, target_parameter_name='loop_complete', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=brief, source_parameter_name='failure', target_node_name=foreach, target_parameter_name='skip_iteration', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=write, source_parameter_name='failure', target_node_name=foreach, target_parameter_name='skip_iteration', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=foreach, source_parameter_name='exec_out', target_node_name=review, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=foreach, source_parameter_name='results', target_node_name=review, target_parameter_name='wait_for', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=proj, source_parameter_name='working_dir_out', target_node_name=review, target_parameter_name='working_dir', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=proj, source_parameter_name='working_dir_out', target_node_name=prov, target_parameter_name='working_dir', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=proj, source_parameter_name='working_dir_out', target_node_name=bridge, target_parameter_name='working_dir', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=proj, source_parameter_name='working_dir_out', target_node_name=prog, target_parameter_name='working_dir', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=review, source_parameter_name='exec_out', target_node_name=prov, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=review, source_parameter_name='approved', target_node_name=prov, target_parameter_name='approved', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=prov, source_parameter_name='exec_out', target_node_name=bridge, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=bridge, source_parameter_name='exec_out', target_node_name=prog, target_parameter_name='exec_in', initial_setup=True))
        with GriptapeNodes.ContextManager().node(proj):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='test_frames', node_name=proj, value=10, initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(proj):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='flow_template', node_name=proj, value='CS Studio Template', initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(proj):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='studio_memory', node_name=proj, value='~/CSStudio/memory', initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().flow(flow1_name):
            with GriptapeNodes.ContextManager().node(agent):
                await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='model_provider', node_name=agent, value='griptape_cloud', initial_setup=True, is_output=False))
            with GriptapeNodes.ContextManager().node(agent):
                await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='model', node_name=agent, value='claude-sonnet-5-5', initial_setup=True, is_output=False))
            with GriptapeNodes.ContextManager().node(agent):
                await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='description_only', node_name=agent, value=False, initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(review):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='approve', node_name=review, value=False, initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(bridge):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='every_seconds', node_name=bridge, value=60, initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(foreach):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='execution_mode', node_name=foreach, value='Run Group Items One at a Time', initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(foreach):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='execution_environment', node_name=foreach, value='Local Execution', initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(foreach):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='run_in_order', node_name=foreach, value=True, initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(foreach):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='flatten_results', node_name=foreach, value=False, initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(foreach):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='testing_mode', node_name=foreach, value=False, initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(g1):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='description', node_name=g1, value='**1. Project**: set project name, shot CSV (plate_path, brief; optional elements, shot, colourspace, first_frame, last_frame, spend_cap_shot), working directory, test frames (10), optional project spend cap and show notes. Plates are copied into publish/ read-only. Shots already copied are kept on later runs. **2. Plan**: per shot, Claude looks at a contact sheet with the brief, the elements and the studio + show memory, and replies with a plan (tasks, object lines, missing workflows). Saved plans are kept on later runs; tick replan on Kickoff Write Plan to redo one.', initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(g3):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='description', node_name=g3, value='**3. Review**: read the table. Edit any plans/<shot>.plan.json if needed. Tick approve (hold_shots to keep some back) and run the canvas again. Without approval the run stops here.', initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(g4):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='description', node_name=g4, value="**4. Launch**: makes the Flow project from CS Studio Template (pages included), the shots and tasks, writes the project's bridge config and starts the bridge. Denoise starts at once; every step queues the next without approval except Replacement Look, which waits for its approval in Flow. Run Kickoff Progress any time to see where each shot is.", initial_setup=True, is_output=False))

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
    parser.add_argument('--json-input', default=None, help='JSON string containing parameter values.')
    args = parser.parse_args()
    flow_input = json.loads(args.json_input) if args.json_input else {}
    executor = LocalWorkflowExecutor.from_cli_args(args, skip_library_loading=True, workflows_to_register=[__file__])
    print(execute_workflow(input=flow_input, workflow_executor=executor))
