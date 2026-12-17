# /// script
# dependencies = []
# 
# [tool.griptape-nodes]
# name = "finish-hdr1-grain-workflow-v002"
# schema_version = "0.21.0"
# engine_version_created_with = "0.117.0"
# node_libraries_referenced = [["OB TOOLING", "0.9.7"], ["Griptape Nodes Library", "0.94.0"]]
# node_types_used = [["Griptape Nodes Library", "EndFlow"], ["Griptape Nodes Library", "LTXVideoToVideoHDR"], ["Griptape Nodes Library", "StartFlow"], ["OB TOOLING", "FinishHDRGrain"]]
# is_griptape_provided = false
# is_internal = false
# creation_date = 2026-12-16T10:47:36.928709Z
# last_modified_date = 2026-12-16T10:47:36.967176Z
# workflow_shape = "{\"inputs\":{\"Start Flow\":{\"exec_out\":{\"name\":\"exec_out\",\"tooltip\":\"Connection to the next node in the execution chain\",\"type\":\"parametercontroltype\",\"input_types\":[\"parametercontroltype\"],\"output_type\":\"parametercontroltype\",\"default_value\":null,\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":false,\"mode_allowed_output\":true,\"ui_options\":{\"parameter_render_location\":\"top\",\"display_name\":\"Flow Out\"},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"plate\":{\"name\":\"plate\",\"tooltip\":\"Version being finished: EXR #### pattern (size, frame numbers, overscan, level)\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"output_file\":{\"name\":\"output_file\",\"tooltip\":\"EXR #### pattern to write\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"shot\":{\"name\":\"shot\",\"tooltip\":\"Shot name\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"task_description\":{\"name\":\"task_description\",\"tooltip\":\"The brief\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"grain\":{\"name\":\"grain\",\"tooltip\":\"Grain: none, light, medium (as the plate) or heavy\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"grain_plate\":{\"name\":\"grain_plate\",\"tooltip\":\"Plate whose grain to use\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"grain_clean\":{\"name\":\"grain_clean\",\"tooltip\":\"That plate, denoised\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"stmap\":{\"name\":\"stmap\",\"tooltip\":\"Redistort STMap of the Lens task\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"delivery_size\":{\"name\":\"delivery_size\",\"tooltip\":\"Delivery size, e.g. 2560x1440\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"clip_1\":{\"name\":\"clip_1\",\"tooltip\":\"Part 1 of the version, as a video for LTX HDR\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"clip_seconds\":{\"name\":\"clip_seconds\",\"tooltip\":\"Length of each clip, with commas: what the HDR is billed by\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"clip_size\":{\"name\":\"clip_size\",\"tooltip\":\"Size of the clips, e.g. 2560x1440\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\" \",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":true,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null}}},\"outputs\":{\"End Flow\":{\"exec_in\":{\"name\":\"exec_in\",\"tooltip\":\"Control path when the flow completed successfully\",\"type\":\"parametercontroltype\",\"input_types\":[\"parametercontroltype\"],\"output_type\":\"parametercontroltype\",\"default_value\":null,\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":true,\"mode_allowed_property\":false,\"mode_allowed_output\":false,\"ui_options\":{\"parameter_render_location\":\"top\",\"display_name\":\"Succeeded\"},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"failed\":{\"name\":\"failed\",\"tooltip\":\"Control path when the flow failed\",\"type\":\"parametercontroltype\",\"input_types\":[\"parametercontroltype\"],\"output_type\":\"parametercontroltype\",\"default_value\":null,\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":true,\"mode_allowed_property\":false,\"mode_allowed_output\":false,\"ui_options\":{\"parameter_render_location\":\"top\",\"display_name\":\"Failed\"},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"was_successful\":{\"name\":\"was_successful\",\"tooltip\":\"Indicates whether it completed without errors.\",\"type\":\"bool\",\"input_types\":[\"bool\"],\"output_type\":\"bool\",\"default_value\":false,\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":false,\"mode_allowed_property\":true,\"mode_allowed_output\":false,\"ui_options\":{},\"settable\":false,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":\"Status\"},\"result_details\":{\"name\":\"result_details\",\"tooltip\":\"Details about the operation result\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":null,\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":true,\"mode_allowed_property\":false,\"mode_allowed_output\":false,\"ui_options\":{\"multiline\":true,\"placeholder_text\":\"Details about the completion or failure will be shown here.\"},\"settable\":false,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":\"Status\"},\"test_frame\":{\"name\":\"test_frame\",\"tooltip\":\"test_frame\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\"\",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":true,\"mode_allowed_property\":true,\"mode_allowed_output\":false,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null},\"output_path\":{\"name\":\"output_path\",\"tooltip\":\"output_path\",\"type\":\"str\",\"input_types\":[\"str\"],\"output_type\":\"str\",\"default_value\":\"\",\"tooltip_as_input\":null,\"tooltip_as_property\":null,\"tooltip_as_output\":null,\"mode_allowed_input\":true,\"mode_allowed_property\":true,\"mode_allowed_output\":false,\"ui_options\":{},\"settable\":true,\"is_user_defined\":true,\"private\":false,\"parent_container_name\":null,\"parent_element_name\":null}}}}"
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
    await GriptapeNodes.ahandle_request(RegisterLibraryFromFileRequest(library_name='OB TOOLING', perform_discovery_if_not_found=True))
    await GriptapeNodes.ahandle_request(RegisterLibraryFromFileRequest(library_name='Griptape Nodes Library', perform_discovery_if_not_found=True))
    # Every unique parameter value, stored once and keyed by a hash of its content.
    # Values that aren't plain data carry a '$type' naming their class; decode_value rebuilds them.
    top_level_unique_values_dict = {'52109349dabf69106e04ec2f493fb8b6': ' ', 'fcbcf165908dd18a9e49f7ff27810176': False, 'bdc5d8a48c23897906b09a9a3680bd2e': 900, '904df8889fb0e5f6f923444587ef2a14': 'ltx-hdr-2', '8f1fe71bc58c11e46a931521ce3d83b3': 'acescg', 'f137e62ece4687708e00dd2c6690677d': 'ltx_video_to_video_hdr.zip', '9b6e252c6899a60750ae0386bb7c2d03': 'ltx_video_to_video_hdr.mp4', '3e084227c13392a1c2d49e8b50195187': 'ltx.exr', '12ae32cb1ec02d01eda3581b127c1fee': '', '30a0924a3360be687d1df9fcbbfdff62': 'none'}
    # Create the Flow, then do work within it as context.
    flow0_name = (await GriptapeNodes.ahandle_request(CreateFlowRequest(parent_flow_name=None, flow_name='ControlFlow_1', metadata={}))).flow_name
    with GriptapeNodes.ContextManager().flow(flow0_name):
        node0_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='StartFlow', specific_library_name='Griptape Nodes Library', node_name='Start Flow', metadata={'library_node_metadata': {'category': 'workflows', 'description': 'Define the start of a workflow and pass parameters into the flow', 'display_name': 'Start Flow', 'tags': ['workflow', 'execution'], 'icon': None, 'color': None, 'group': 'create', 'deprecation': None, 'is_node_group': None, 'hidden_from_library': None, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'StartFlow', 'showaddparameter': True, 'position': {'x': 0.0, 'y': 0.0}}, initial_setup=True))).node_name
        with GriptapeNodes.ContextManager().node(node0_name):
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='plate', default_value=' ', tooltip='Version being finished: EXR #### pattern (size, frame numbers, overscan, level)', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='output_file', default_value=' ', tooltip='EXR #### pattern to write', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='shot', default_value=' ', tooltip='Shot name', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='task_description', default_value=' ', tooltip='The brief', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='grain', default_value=' ', tooltip='Grain: none, light, medium (as the plate) or heavy', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='grain_plate', default_value=' ', tooltip='Plate whose grain to use', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='grain_clean', default_value=' ', tooltip='That plate, denoised', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='stmap', default_value=' ', tooltip='Redistort STMap of the Lens task', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='delivery_size', default_value=' ', tooltip='Delivery size, e.g. 2560x1440', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='clip_1', default_value=' ', tooltip='Part 1 of the version, as a video for LTX HDR', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='clip_seconds', default_value=' ', tooltip='Length of each clip, with commas: what the HDR is billed by', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='clip_size', default_value=' ', tooltip='Size of the clips, e.g. 2560x1440', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_input=False, traits=[], initial_setup=True))
        node1_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='LTXVideoToVideoHDR', specific_library_name='Griptape Nodes Library', node_name='LTX HDR', metadata={'library_node_metadata': {'category': 'video', 'description': 'Upgrade an SDR video to HDR using LTX AI via Griptape Cloud model proxy; returns a ZIP of per-frame EXR images.', 'display_name': 'LTX Video to Video HDR', 'tags': ['video', 'hdr', 'upscale', 'ai', 'api', 'ltx'], 'icon': 'Sparkles', 'color': None, 'group': 'edit', 'deprecation': None, 'is_node_group': None, 'hidden_from_library': None, 'declarations': [{'type': 'model_usage', 'model_ids': ['gtc_ltx_hdr_2', 'gtc_ltx_2_3_pro']}]}, 'library': 'Griptape Nodes Library', 'node_type': 'LTXVideoToVideoHDR', 'size': {'width': 400, 'height': 400}, 'position': {'x': 650.0, 'y': 0.0}}, initial_setup=True))).node_name
        node2_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='FinishHDRGrain', specific_library_name='OB TOOLING', node_name='Finish HDR + Grain', metadata={'library_node_metadata': {'category': 'prepbuddy', 'description': "Join LTX HDR parts without a seam at the shot's own level, and add film grain", 'display_name': 'Finish HDR + Grain', 'tags': None, 'icon': 'sparkles', 'color': None, 'group': 'finish', 'deprecation': None, 'is_node_group': None, 'hidden_from_library': None, 'declarations': []}, 'library': 'OB TOOLING', 'node_type': 'FinishHDRGrain', 'position': {'x': 1300.0, 'y': 0.0}}, initial_setup=True))).node_name
        node3_name = (await GriptapeNodes.ahandle_request(CreateNodeRequest(node_type='EndFlow', specific_library_name='Griptape Nodes Library', node_name='End Flow', metadata={'library_node_metadata': {'category': 'workflows', 'description': 'Define the end of a workflow and return parameters from the flow', 'display_name': 'End Flow', 'tags': ['workflow', 'execution'], 'icon': None, 'color': None, 'group': 'create', 'deprecation': None, 'is_node_group': None, 'hidden_from_library': None, 'declarations': []}, 'library': 'Griptape Nodes Library', 'node_type': 'EndFlow', 'showaddparameter': True, 'position': {'x': 1950.0, 'y': 0.0}}, initial_setup=True))).node_name
        with GriptapeNodes.ContextManager().node(node3_name):
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='test_frame', default_value='', tooltip='test_frame', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_output=False, traits=[], initial_setup=True))
            await GriptapeNodes.ahandle_request(AddParameterToNodeRequest(parameter_name='output_path', default_value='', tooltip='output_path', type='str', input_types=['str'], output_type='str', ui_options={}, mode_allowed_output=False, traits=[], initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='plate', target_node_name=node2_name, target_parameter_name='source_exr', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='output_file', target_node_name=node2_name, target_parameter_name='output_file', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='grain', target_node_name=node2_name, target_parameter_name='grain', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='grain_plate', target_node_name=node2_name, target_parameter_name='grain_plate', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='grain_clean', target_node_name=node2_name, target_parameter_name='grain_clean', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='stmap', target_node_name=node2_name, target_parameter_name='redistort_stmap', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='delivery_size', target_node_name=node2_name, target_parameter_name='delivery_size', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node2_name, source_parameter_name='output_path', target_node_name=node3_name, target_parameter_name='output_path', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node2_name, source_parameter_name='failure', target_node_name=node3_name, target_parameter_name='failed', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='clip_1', target_node_name=node1_name, target_parameter_name='video', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='exr_sequence', target_node_name=node2_name, target_parameter_name='hdr_part_1', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='failure', target_node_name=node3_name, target_parameter_name='failed', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node0_name, source_parameter_name='exec_out', target_node_name=node1_name, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node1_name, source_parameter_name='exec_out', target_node_name=node2_name, target_parameter_name='exec_in', initial_setup=True))
        await GriptapeNodes.ahandle_request(CreateConnectionRequest(source_node_name=node2_name, source_parameter_name='exec_out', target_node_name=node3_name, target_parameter_name='exec_in', initial_setup=True))
        with GriptapeNodes.ContextManager().node(node0_name):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='plate', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='output_file', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='shot', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='task_description', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='grain', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='grain_plate', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='grain_clean', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='stmap', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='delivery_size', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='clip_1', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='clip_seconds', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='clip_size', node_name=node0_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(node1_name):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='api_key_provider', node_name=node1_name, value=decode_value(top_level_unique_values_dict['fcbcf165908dd18a9e49f7ff27810176']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='timeout', node_name=node1_name, value=decode_value(top_level_unique_values_dict['bdc5d8a48c23897906b09a9a3680bd2e']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='direct_download', node_name=node1_name, value=decode_value(top_level_unique_values_dict['fcbcf165908dd18a9e49f7ff27810176']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='model', node_name=node1_name, value=decode_value(top_level_unique_values_dict['904df8889fb0e5f6f923444587ef2a14']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='output_colorspace', node_name=node1_name, value=decode_value(top_level_unique_values_dict['8f1fe71bc58c11e46a931521ce3d83b3']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='video', node_name=node1_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='output_file', node_name=node1_name, value=decode_value(top_level_unique_values_dict['f137e62ece4687708e00dd2c6690677d']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='preview_video_file', node_name=node1_name, value=decode_value(top_level_unique_values_dict['9b6e252c6899a60750ae0386bb7c2d03']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='exr_frames', node_name=node1_name, value=decode_value(top_level_unique_values_dict['3e084227c13392a1c2d49e8b50195187']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='was_successful', node_name=node1_name, value=decode_value(top_level_unique_values_dict['fcbcf165908dd18a9e49f7ff27810176']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='generation_id', node_name=node1_name, value=decode_value(top_level_unique_values_dict['12ae32cb1ec02d01eda3581b127c1fee']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='generation_status', node_name=node1_name, value=decode_value(top_level_unique_values_dict['12ae32cb1ec02d01eda3581b127c1fee']), initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(node2_name):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='source_exr', node_name=node2_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='grain', node_name=node2_name, value=decode_value(top_level_unique_values_dict['30a0924a3360be687d1df9fcbbfdff62']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='grain_plate', node_name=node2_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='grain_clean', node_name=node2_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='redistort_stmap', node_name=node2_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='delivery_size', node_name=node2_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='output_file', node_name=node2_name, value=decode_value(top_level_unique_values_dict['52109349dabf69106e04ec2f493fb8b6']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='output_path', node_name=node2_name, value=decode_value(top_level_unique_values_dict['12ae32cb1ec02d01eda3581b127c1fee']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='was_successful', node_name=node2_name, value=decode_value(top_level_unique_values_dict['fcbcf165908dd18a9e49f7ff27810176']), initial_setup=True, is_output=False))
        with GriptapeNodes.ContextManager().node(node3_name):
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='was_successful', node_name=node3_name, value=decode_value(top_level_unique_values_dict['fcbcf165908dd18a9e49f7ff27810176']), initial_setup=True, is_output=False))
            await GriptapeNodes.ahandle_request(SetParameterValueRequest(parameter_name='test_frame', node_name=node3_name, value=decode_value(top_level_unique_values_dict['12ae32cb1ec02d01eda3581b127c1fee']), initial_setup=True, is_output=False))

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
    parser.add_argument('--plate', dest='plate', default=None, help='Version being finished: EXR #### pattern (size, frame numbers, overscan, level)')
    parser.add_argument('--output_file', dest='output_file', default=None, help='EXR #### pattern to write')
    parser.add_argument('--shot', dest='shot', default=None, help='Shot name')
    parser.add_argument('--task_description', dest='task_description', default=None, help='The brief')
    parser.add_argument('--grain', dest='grain', default=None, help='Grain: none, light, medium (as the plate) or heavy')
    parser.add_argument('--grain_plate', dest='grain_plate', default=None, help='Plate whose grain to use')
    parser.add_argument('--grain_clean', dest='grain_clean', default=None, help='That plate, denoised')
    parser.add_argument('--stmap', dest='stmap', default=None, help='Redistort STMap of the Lens task')
    parser.add_argument('--delivery_size', dest='delivery_size', default=None, help='Delivery size, e.g. 2560x1440')
    parser.add_argument('--clip_1', dest='clip_1', default=None, help='Part 1 of the version, as a video for LTX HDR')
    parser.add_argument('--clip_seconds', dest='clip_seconds', default=None, help='Length of each clip, with commas: what the HDR is billed by')
    parser.add_argument('--clip_size', dest='clip_size', default=None, help='Size of the clips, e.g. 2560x1440')
    args = parser.parse_args()
    flow_input = {}
    if args.json_input is not None:
        flow_input = json.loads(args.json_input)
    if args.json_input is None:
        if 'Start Flow' not in flow_input:
            flow_input['Start Flow'] = {}
        if args.exec_out is not None:
            flow_input['Start Flow']['exec_out'] = args.exec_out
        if args.plate is not None:
            flow_input['Start Flow']['plate'] = args.plate
        if args.output_file is not None:
            flow_input['Start Flow']['output_file'] = args.output_file
        if args.shot is not None:
            flow_input['Start Flow']['shot'] = args.shot
        if args.task_description is not None:
            flow_input['Start Flow']['task_description'] = args.task_description
        if args.grain is not None:
            flow_input['Start Flow']['grain'] = args.grain
        if args.grain_plate is not None:
            flow_input['Start Flow']['grain_plate'] = args.grain_plate
        if args.grain_clean is not None:
            flow_input['Start Flow']['grain_clean'] = args.grain_clean
        if args.stmap is not None:
            flow_input['Start Flow']['stmap'] = args.stmap
        if args.delivery_size is not None:
            flow_input['Start Flow']['delivery_size'] = args.delivery_size
        if args.clip_1 is not None:
            flow_input['Start Flow']['clip_1'] = args.clip_1
        if args.clip_seconds is not None:
            flow_input['Start Flow']['clip_seconds'] = args.clip_seconds
        if args.clip_size is not None:
            flow_input['Start Flow']['clip_size'] = args.clip_size
    executor = LocalWorkflowExecutor.from_cli_args(args, skip_library_loading=True, workflows_to_register=[__file__])
    workflow_output = execute_workflow(input=flow_input, workflow_executor=executor)
    print(workflow_output)
