"""Compositing is always the last task (QC checks it): also when a shot needs something the studio has no workflow for."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

from ob_tools.agents import draft, orders, resume, supervise
from ob_tools.core.kickoff import editor, memory as km, plan as kp

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "batch"))
import farm_chain as fc  # noqa: E402

GRADE = {"name": "night_grade", "why": "a night look", "kind": "edit"}


def _plan(*missing, **kw):  # test03_001_0040
    base = dict(shot="s_0040", tasks=["denoise", "lens_distortion", "cleanup", "comp"], cleanup=["railway_track: metal railway track"],
                frame_count=10, confidence="high", approved=True, missing_workflows=[dict(m) for m in missing or (GRADE,)])
    return kp.Plan(**{**base, **kw})


def _flow(plan):
    return {t["name"]: t["upstream"] for t in kp.flow_tasks(plan)}


def test_a_grade_after_a_cleanup_goes_before_compositing():
    tasks = _flow(_plan())
    assert list(tasks) == ["Denoise", "Lens", "Cleanup Look", "Cleanup Paint", "Night Grade", "Compositing", "QC"]
    assert tasks["Night Grade"] == ["Cleanup Paint"] and tasks["Compositing"] == ["Cleanup Paint", "Night Grade"] and tasks["QC"] == ["Compositing"]


@pytest.mark.parametrize("plan", [
    _plan(), _plan(GRADE, {"name": "sky_replace"}), _plan({"name": "key"}), _plan({"name": "key"}, GRADE), _plan({"name": "genai_full_shot"}),
    _plan(tasks=["denoise", "lens_distortion"], cleanup=[]), _plan(GRADE, {"name": "retime"}, tasks=["denoise", "lens_distortion"], cleanup=[]),
    _plan(frame_count=300), kp.Plan(shot="s", tasks=["denoise", "lens_distortion", "cleanup", "comp"], cleanup=["a: b c"])])
def test_compositing_is_last_and_waits_for_everything(plan):
    tasks = _flow(plan)
    assert list(tasks)[-2:] == ["Compositing", "QC"]
    below, todo = set(), ["Compositing"]
    while todo:
        ups = tasks[todo.pop()]
        below |= set(ups)
        todo += ups
    assert below == set(tasks) - {"Compositing", "QC"}
    if plan.missing_workflows:
        assert "comp" not in kp.run_tasks(plan)


def test_the_planners_own_order_never_puts_a_task_after_compositing():
    reply = {"tasks": ["denoise", "comp", "grade"], "cleanup": ["a: red cup"], "missing_workflows": []}
    plan = kp.read_plan(json.dumps(reply), "s", {"denoise", "lens_distortion", "cleanup", "comp", "grade"})
    assert plan.tasks == ["denoise", "lens_distortion", "cleanup", "grade", "comp"]
    assert editor._apply_card(plan, {"tasks": plan.tasks, "cleanup": plan.cleanup}).tasks[-1] == "comp"


def _show(tmp_path, plan):
    show = tmp_path / "shows" / "s"
    (show / "plans").mkdir(parents=True)
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": plan.shot, "plate": "/p/p.####.exr", "brief": "b", "spend_cap_shot": 5}]}))
    kp.save_plan(plan, show / "plans" / f"{plan.shot}.plan.json")
    return show


def _sent(root):
    out = [json.loads(p.read_text()) for p in sorted(orders.inbox(root, "artist", "pending").glob("*.json"))]
    for p in orders.inbox(root, "artist", "pending").glob("*.json"):
        p.unlink()
    return [(o["kind"], o["body"]) for o in out]


def test_the_farm_runs_the_cleanup_then_the_grade_on_the_cleaned_picture(tmp_path):
    show = _show(tmp_path, _plan())
    supervise.supervise(show, tmp_path)
    ((kind, body),) = _sent(tmp_path)
    assert kind == "build_task" and body["then_comp"]["kind"] == "edit"
    g = draft.Graph(nodes={"Start Flow": draft.Node("Start Flow", "StartFlow", params=list(draft.START_NEEDS))})
    spec = draft.straight_through(draft.gate_spec(body, tmp_path / "w.py", g), (0, 0))
    spec["tasks"][-1]["then_comp"] = body["then_comp"]
    assert [t["task"] for t in spec["tasks"]] == ["denoise", "lens_distortion", "cleanup_look", "cleanup_paint", "night_grade"]
    assert "metal railway track" in spec["tasks"][2]["description"] and "metal railway track" in spec["tasks"][3]["description"]
    rep = fc.run_chain(spec, runner=lambda c, r, tid, *a: (0, [{"task": tid, "status": "ok", "output": f"/o/{tid}.####.exr"}], Path(r)), cost=lambda log: None)
    assert [t["status"] for t in rep["tasks"]] == ["ok"] * 5 and rep["status"] == "waiting_approval"
    assert rep["tasks"][-1]["plate"] == "/o/cleanup_paint.####.exr"


def test_two_new_tasks_run_one_after_the_other_then_compositing(tmp_path, monkeypatch):
    monkeypatch.setenv("CSSTUDIO_ROOT", str(tmp_path))
    show = _show(tmp_path, _plan({"name": "sky_replace"}, GRADE))
    supervise.supervise(show, tmp_path)
    ((_, first),) = _sent(tmp_path)  # only one order: the cleanup is paid for once
    assert first["task"] == "sky_replace"

    def approve(body, name):
        made = f"/o/v001/{body['task']}.####.exr"
        rep = {"shot": body["shot"], "status": "waiting_approval", "waiting_on": body["task"], "comp": body["then_comp"], "spec": {}, "resume_spec": {},
               "tasks": [{"task": body["task"], "output": made, "plate": body["plate"], "flow": {"ok": True}}]}
        (show / "supervisor" / "chain").mkdir(exist_ok=True)
        (show / "supervisor" / "chain" / name).write_text(json.dumps(rep))
        resume.resume_once(show, lambda *a: {"status": "apr", "approved": True, "path": made, "next_status": "wtg", "busy": False}, exists=lambda p: True)
        return made, _sent(tmp_path)

    made, ((kind, second),) = approve(first, "a.json")
    assert kind == "build_task" and second["task"] == "night_grade" and second["plate"] == made and not second["plan_tasks"]
    made, ((kind, comp),) = approve(second, "b.json")
    assert kind == "comp_task" and comp["current"] == made and comp["kind"] == "edit"


def test_the_rule_is_in_the_memory_and_the_planners_instructions(tmp_path):
    km.seed_studio(tmp_path)
    assert "Compositing is always the last task" in km.read_memory(tmp_path, None)
    assert "ALWAYS the last task" in kp.instructions("s", "b", [1], 10, 10, 1, [])
