"""Agent-built workflow drafts: reading the saved graph, the studio contract, paid nodes, the single-frame job."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ob_tools.agents import draft

REPO = Path(__file__).resolve().parents[1]
PAID = {"GoogleImageGeneration": True, "LTXImageToVideoGeneration": True}


def node(name, type_, **values):
    return draft.Node(name, type_, "lib", values=values)


def graph(test_from="Still EXR", extra=()):
    g = draft.Graph()
    start, end = node("Start Flow", "StartFlow"), node("End Flow", "EndFlow")
    start.params = ["plate", "output_file", "shot", "task_description"]
    end.params = ["output_path", "test_frame"]
    for n in (start, end, node("Still", "GoogleImageGeneration", image_size="2K"), node("Still EXR", "MovToEXR", color_mode="inverse display/view"),
              node("Video", "LTXImageToVideoGeneration", duration=6), node("Video EXR", "MovToEXR", color_mode="inverse display/view"), *extra):
        g.nodes[n.name] = n
    g.links = [("Start Flow", "task_description", "Still", "prompt"), ("Still", "image", "Still EXR", "video"),
               ("Start Flow", "plate", "Still EXR", "reference_exr"), ("Start Flow", "plate", "Video EXR", "reference_exr"), ("Start Flow", "output_file", "Still EXR", "output_file"),
               ("Still", "image", "Video", "image"), ("Video", "video_url", "Video EXR", "video"),
               ("Start Flow", "output_file", "Video EXR", "output_file"),
               (test_from, "output_path", "End Flow", "test_frame"), ("Video EXR", "output_path", "End Flow", "output_path")]
    return g


def test_reads_a_saved_workflow_with_loops_and_values():
    g = draft.read(REPO / "workflows" / "replace-workflow-v001.py")
    assert g.nodes["Start Flow"].params[:1] == ["plate"]
    assert any(n.type == "LTXVideoShotEdit" for n in g.nodes.values())
    assert all(a in g.nodes and c in g.nodes for a, _, c, _ in g.links)
    text = draft.describe(g)
    assert "LTXVideoShotEdit" in text and "->" in text and len(text) < 20000


def test_a_good_draft_has_no_problems():
    assert draft.check(graph(), PAID) == []


def test_the_test_frame_must_not_need_a_video():
    assert any("test_frame" in p and "Video" in p for p in draft.check(graph("Video EXR"), PAID))


def test_missing_contract_parts_are_named():
    g = graph()
    g.nodes["Start Flow"].params.remove("output_file")
    g.nodes["End Flow"].params.remove("test_frame")
    g.links = [k for k in g.links if k[3] not in ("test_frame", "output_file")]
    said = " ".join(draft.check(g, PAID))
    assert "output_file" in said and "test_frame" in said


def test_an_unconnected_node_and_a_node_that_failed_to_load_are_problems():
    said = " ".join(draft.check(graph(extra=[node("Loose", "MovToEXR"), node("Bad", "ErrorProxyNode")]), PAID))
    assert "Loose" in said and "Bad" in said


def test_cost_of_the_test_frame_and_of_the_shot():
    one, full = draft.estimate(graph(), PAID, test=True), draft.estimate(graph(), PAID)
    assert [x["node"] for x in one["items"]] == ["Still"]
    assert one["usd"] == pytest.approx(0.134)
    assert [x["node"] for x in full["items"]] == ["Video"]  # the approved still is kept, not made again
    assert full["unknown"] == ["Video"]  # no list price: never shown as free


def test_next_draft_is_a_new_version(tmp_path):
    a = draft.next_draft(tmp_path, "genai_full_shot")
    assert a == tmp_path / "workflows" / "genai_full_shot-draft-v001.py"
    a.parent.mkdir()
    a.write_text("x")
    assert draft.next_draft(tmp_path, "genai_full_shot").name == "genai_full_shot-draft-v002.py"


def test_gate_job_runs_one_frame_then_the_rest_from_the_locked_copy(tmp_path):
    show = tmp_path / "show"
    (show / "supervisor").mkdir(parents=True)
    (show / "flow_config.json").write_text("{}")
    wf = show / "work" / "sh010" / "t" / "workflows" / "t-draft-v001.py"
    wf.parent.mkdir(parents=True)
    wf.write_text("")
    body = {"show_dir": str(show), "shot": "sh010", "task": "t", "plate": "/p.####.exr", "plan_tasks": ["denoise", "lens_distortion"],
            "references": [{"mention": "shot 20", "path": "/ref.####.exr"}], "summary": "s"}
    spec = draft.gate_spec(body, wf, graph(), stamp="S", brief="pan up")
    last = spec["tasks"][-1]
    assert [t["task"] for t in spec["tasks"]] == ["denoise", "lens_distortion", "t"]
    assert last["gate"] == "single_frame" and last["paid"] and last["flow_task"] == "T"
    one, full = last["entry"], last["full"]["entry"]
    assert one["workflow"] == str(wf) and one["stop_at"] == "End Flow.test_frame"
    assert one["publish"] == {"t_test_frame": "End Flow.test_frame"}
    assert full["workflow"] == one["save_locked"] and "stop_at" not in full
    assert full["publish"] == {"t_exr": "End Flow.output_path"}
    assert "gate" not in last["full"] and last["full"]["paid"]


def test_examples_dont_carry_old_paths():
    text = draft.describe(draft.read(REPO / "workflows" / "replace-look-workflow-v001.py"))
    assert "/Users/" not in text and "gemini-3-pro-image" in text


def test_ltx_video_is_priced_by_model_size_and_length():
    n = node("V", "LTXImageToVideoGeneration", model="LTX 2.5 Fast", resolution="2560x1440", duration=6)
    assert draft.price(n) == pytest.approx(1.14)
    n.values.update(model="ltx-2-3-pro", duration=8)
    assert draft.price(n) == pytest.approx(1.28)
    n.values["model"] = "something new"
    assert draft.price(n) is None


def test_people_see_the_whole_prompt():
    g = graph()
    g.nodes["Still"].values["prompt"] = "x" * 900
    assert "x" * 900 in draft.describe(g, longest=4000) and "x" * 900 not in draft.describe(g)


def test_delivery_exrs_must_be_matched_to_the_plate():
    g = graph()
    g.links = [k for k in g.links if k[3] != "reference_exr"]
    said = " ".join(draft.check(g, PAID))
    assert "'Still EXR'" in said and "'Video EXR'" in said and "reference_exr" in said


def test_a_paid_result_must_reach_the_shot():
    """Night grade of test03_001_0040: the paid video was made and never reached the EXR writer, so the run failed after the bill."""
    g = graph()
    g.links = [x for x in g.links if not (x[0] == "Video" and x[3] == "video")]
    said = " ".join(draft.check(g, PAID))
    assert "has no video" in said and "'Video' costs money but nothing uses what it makes" in said


def test_a_generated_picture_is_written_with_the_look_people_see():
    """test03_001_0040 v002: written as plain video colour, it came out far darker in review than the clip the model made."""
    g = graph()
    g.nodes["Video EXR"].values["color_mode"] = "colorspace"
    said = draft.check(g, PAID)
    assert len(said) == 1 and "'Video EXR'" in said[0] and "inverse display/view" in said[0]
