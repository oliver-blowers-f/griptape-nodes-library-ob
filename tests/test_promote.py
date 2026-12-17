"""An approved new workflow is offered to the library, and only goes there when a person says so."""

from __future__ import annotations

import json

import pytest

from ob_tools.agents import build_workflow as bw
from ob_tools.agents import promote, revise
from ob_tools.core.kickoff import library
from ob_tools.core.kickoff import plan as kp

BASE = revise.SHOT_EDIT


class Flow:
    def __init__(self):
        self.made, self.replies = [], []

    def find(self, entity, *a, **k):
        return self.replies if entity == "Reply" else [{"id": 9, "project": {"id": 1}, "entity": {"type": "Shot", "id": 2}}]

    def create(self, entity, data):
        self.made.append((entity, data))
        return {"id": 50 + len(self.made)}


@pytest.fixture
def show(tmp_path, monkeypatch):
    monkeypatch.setenv("CSSTUDIO_ROOT", str(tmp_path))
    s = tmp_path / "shows" / "s"
    (s / "supervisor" / "chain").mkdir(parents=True)
    (s / "supervisor" / "resume.json").write_text(json.dumps({"a.json": {"state": "comp"}}))
    (s / "supervisor" / "chain" / "a.json").write_text(json.dumps({
        "shot": "sh1", "comp": {"kind": "generate"}, "tasks": [{"task": "gen_pan", "flow": {"flow_task_id": 9}}],
        "spec": {"brief": "A pan up", "tasks": [{"task": "gen_pan", "estimate_usd": 0.5, "entry": {"workflow": str(BASE)}}]}}))
    return s


def _say(sg, text, kind="HumanUser"):
    sg.replies.append({"id": len(sg.replies), "content": text, "user": {"type": kind, "name": "O"}})


def test_offered_once_and_promoted_only_on_the_word(show, tmp_path):
    sg = Flow()
    promote.poll(show, tmp_path, sg)
    promote.poll(show, tmp_path, sg)
    assert [e for e, _ in sg.made] == ["Note"] and "Reply 'promote'" in sg.made[0][1]["content"]
    for text in ("don't promote this", "promote?  maybe later", "nice"):
        _say(sg, text)
    _say(sg, "promote", "ApiUser")
    promote.poll(show, tmp_path, sg)
    assert library.promoted() == {}
    _say(sg, "Yes, promote it please!")
    promote.poll(show, tmp_path, sg)
    promote.poll(show, tmp_path, sg)
    entry = library.promoted()["gen_pan"]
    assert entry["kind"] == "generate" and entry["by"] == "O" and entry["workflow"].endswith("workflow-v001.py") and len(sg.made) == 2


def test_a_one_frame_fix_is_not_offered_as_a_workflow(show, tmp_path):
    p = show / "supervisor/chain/a.json"
    rep = json.loads(p.read_text())
    rep["spec"]["tasks"][0]["revise"] = {"fix": "shot_edit"}
    p.write_text(json.dumps(rep))
    sg = Flow()
    promote.poll(show, tmp_path, sg)
    assert sg.made == []


def test_the_planner_knows_it_and_the_shot_gets_its_own_prompts(show, tmp_path):
    promote.add(tmp_path, json.loads((show / "supervisor/chain/a.json").read_text()), "O")
    assert "- gen_pan: A pan up" in kp.instructions("s", "b", [1], 10, 10, 10, [])
    plan = kp.read_plan(json.dumps({"summary": "pan", "tasks": ["denoise", "gen_pan"]}), "s", {"denoise", "lens_distortion", "comp"})
    assert kp.full_picture(plan)["promoted"] and [t["name"] for t in kp.flow_tasks(plan)] == ["Denoise", "Gen Pan", "Compositing", "QC"]
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "sh2", "spend_cap_shot": 5}]}))
    sent = []

    def ask(text, fields):
        assert "A lake at dawn" in text
        return {"prompts": [{"node": n, "prompt": f"Lake {n}"} for n in (revise.STILL_NODE, revise.EDIT_NODE)]}

    body = {"show_dir": str(show), "shot": "sh2", "task": "gen_pan", "work_dir": str(show / "work/sh2/gen_pan"), "plate": "/p.####.exr", "summary": "A lake at dawn",
            "plan_tasks": ["denoise"], "promoted": library.promoted()["gen_pan"], "then_comp": {"kind": "generate", "auto": True, "note": ""}, "frames": 10}
    got = bw.promoted_order({"id": "1_abcdef", "body": body}, tmp_path, show / "work/sh2/gen_pan/workflows/gen_pan-draft-v001.py",
                            lambda spec, path: sent.append(spec) or "j", ask=ask)
    if "ask_price" in got:  # LTX Shot Edit is billed by the second, which this graph doesn't hold
        spec = got["ask_price"]["spec"]
    else:
        (spec,) = sent
    task = spec["tasks"][-1]
    assert task["entry"]["set"][revise.STILL_NODE]["prompt"] == f"Lake {revise.STILL_NODE}" and task["then_comp"]["auto"] and spec["tasks"][0]["task"] == "denoise"
