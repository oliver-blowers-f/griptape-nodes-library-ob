"""An order that can't be finished never holds up the next one, and Flow says that a person is needed."""

from __future__ import annotations

import json
import os
import sys
import time

import pytest

from ob_tools.agents import budget, feedback, orders, service, stuck
from tests.test_budget import Flow, _say
from tests.test_feedback import show  # noqa: F401 - the fixture


def _orders(root, n=2):
    return [orders.send(root, "supervisor", "artist", "build_task", {"shot": f"sh{i}", "task": "x", "work_dir": str(root / f"w{i}")}) for i in range(n)]


def _cmd(code):
    """A stand-in for the agent's process: claims its order, then runs `code`."""
    claim = "import sys,time,subprocess;from pathlib import Path;from ob_tools.agents import orders;r,o=Path(sys.argv[1]),sys.argv[2];orders.claim(r,'artist','h',o);"
    return lambda root, role, oid: [sys.executable, "-c", claim + code, str(root), oid]


FINE = "orders.finish(r,'artist',o,'done',{})"


def _done(root, oid):
    return json.loads((orders.inbox(root, "artist", "done") / f"{oid}.json").read_text())


@pytest.mark.parametrize(("code", "status", "why"), [
    ("time.sleep(60)", "gave_up", "minutes"), ("sys.exit(3)", "failed", "exit 3"), ("import os;os.kill(os.getpid(),9)", "failed", "stopped early")])
def test_the_next_order_runs_after_one_that_hangs_or_dies(tmp_path, code, status, why):
    _orders(tmp_path)
    first, second = sorted(p.stem for p in orders.inbox(tmp_path, "artist", "pending").glob("*.json"))
    started = time.time()
    assert service.run_next(tmp_path, "artist", "h", limit=4, cmd=_cmd(code))["status"] == status
    assert time.time() - started < 15 and why in _done(tmp_path, first)["result"]["reason"]
    assert service.run_next(tmp_path, "artist", "h", limit=20, cmd=_cmd(FINE)) == {"order": second, "status": "done"}
    assert service.run_next(tmp_path, "artist", "h") is None  # the failed one isn't taken again
    (back,) = orders.inbox(tmp_path, "supervisor", "pending").glob("*.json")
    assert json.loads(back.read_text())["body"]["parent_order"] == first


def test_a_stopped_order_takes_what_it_started_with_it(tmp_path):
    _orders(tmp_path, 1)
    pid = tmp_path / "pid"
    code = f"p=subprocess.Popen(['sleep','60']);Path({str(pid)!r}).write_text(str(p.pid));time.sleep(60)"
    service.run_next(tmp_path, "artist", "h", limit=4, cmd=_cmd(code))
    time.sleep(0.5)
    with pytest.raises(ProcessLookupError):
        os.kill(int(pid.read_text()), 0)


def test_an_agent_that_cannot_start_loses_no_orders(tmp_path, monkeypatch):
    monkeypatch.setattr(service, "_skip", set())
    _orders(tmp_path)
    broken = lambda root, role, oid: [sys.executable, "-c", "raise SystemExit(1)"]  # noqa: E731
    assert [service.run_next(tmp_path, "artist", "h", cmd=broken)["status"] for _ in range(2)] == ["not taken"] * 2
    assert service.run_next(tmp_path, "artist", "h", cmd=broken) is None
    assert len(list(orders.inbox(tmp_path, "artist", "pending").glob("*.json"))) == 2


def test_a_restart_closes_what_it_was_doing_and_a_broken_file_is_set_aside(tmp_path):
    _orders(tmp_path, 1)
    taken = orders.claim(tmp_path, "artist", "h")["id"]
    (orders.inbox(tmp_path, "artist", "claimed") / "bad.json").write_text("{")
    (orders.inbox(tmp_path, "artist", "pending") / "worse.json").write_text("{")
    service.recover(tmp_path, "artist", "h")
    orders.park_stale(tmp_path, "artist")
    assert _done(tmp_path, taken)["status"] == "failed" and not list(orders.inbox(tmp_path, "artist", "claimed").glob("*.json"))
    assert {p.name for p in orders.inbox(tmp_path, "artist", "parked").iterdir()} == {"bad.json", "worse.json"}


class StuckFlow(Flow):
    def __init__(self):
        super().__init__(cap=None)
        shot = self.task["entity"]
        self.task.update(content="Night Grade", sg_status_list="wtg", upstream_tasks=[], project={"type": "Project", "id": 3})
        self.others = [{"type": "Task", "id": 8, "content": "Compositing", "entity": shot, "sg_status_list": "wtg", "upstream_tasks": [{"id": 7}]},
                       {"type": "Task", "id": 9, "content": "QC", "entity": shot, "sg_status_list": "wtg", "upstream_tasks": [{"id": 8}]},
                       {"type": "Task", "id": 6, "content": "Denoise", "entity": shot, "sg_status_list": "csq", "upstream_tasks": []}]

    def find(self, entity, filters, fields, order=None):
        if entity == "Task" and ["entity.Shot.code", "is", "sh1"] in filters:
            return [self.task, *self.others]
        if entity == "Note":
            return []
        return super().find(entity, filters, fields, order)


STEPS = [{"task": "denoise", "description": ""}, {"task": "lens_distortion", "description": ""}]


def _given_up(show, root, status="gave_up", **more):  # noqa: F811
    (show / "plans").mkdir(exist_ok=True)
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "sh1", "plate": "/p/sh1.####.exr"}]}))
    (show / "plans" / "sh1.plan.json").write_text(json.dumps({"shot": "sh1", "tasks": ["denoise", "lens_distortion"], "approved": True,
                                                              "missing_workflows": [{"name": "night_grade", "kind": "edit"}]}))
    oid = orders.send(root, "supervisor", "artist", "build_task", {
        "show_dir": str(show), "shot": "sh1", "task": "night_grade", "plate": "/p/sh1.####.exr", "work_dir": str(show / "work/sh1/night_grade"),
        "plan_tasks": [s["task"] for s in STEPS], "plan_steps": STEPS, **more})
    from ob_tools.agents.agent import close

    close("artist", orders.claim(root, "artist", only=oid), root, {"status": status, "reason": "no tracker node", "tried": "a freeze frame"})
    return oid


@pytest.mark.parametrize("status", ["gave_up", "failed"])
def test_flow_says_a_person_is_needed_and_the_other_steps_run(show, tmp_path, status):  # noqa: F811
    sg, queued = StuckFlow(), []
    feedback.poll(show, tmp_path, sg)
    oid = _given_up(show, tmp_path, status)

    def submit(cmd):
        queued.append(json.loads(open(cmd[-1]).read()))
        return 0, "job1\n"

    (said,) = stuck.poll(show, tmp_path, sg, submit)
    assert "needs a human artist" in said and stuck.poll(show, tmp_path, sg, submit) == []
    note = sg.notes[-1]["made"]
    assert "no tracker node" in note["content"] and "a freeze frame" in note["content"] and "Waiting for it: Compositing, QC" in note["content"]
    assert [t["id"] for t in note["tasks"]] == [7, 8, 9] and sg.task["sg_status_list"] == "csf"
    assert [t["sg_status_list"] for t in sg.others] == ["wtg", "wtg", "csq"]  # waiting, not failed
    assert len(queued) == 1 and [t["task"] for t in queued[0]["tasks"]] == ["denoise", "lens_distortion"]
    assert "no tracker node" in (show / "supervisor" / "needs_artist.md").read_text()
    assert not list(orders.inbox(tmp_path, "supervisor", "pending").glob("*.json")) and budget._state(show)[1]["parked"][oid]["rest"] == "job1"


def test_it_is_only_tried_again_when_a_person_says_so_and_from_the_finished_steps(show, tmp_path):  # noqa: F811
    sg = StuckFlow()
    feedback.poll(show, tmp_path, sg)
    _given_up(show, tmp_path)
    stuck.poll(show, tmp_path, sg, lambda cmd: (0, "job1\n"))
    running = tmp_path / "_farm" / "queue" / "running"
    running.mkdir(parents=True)
    (running / "job1.json").write_text("{}")
    pending = orders.inbox(tmp_path, "artist", "pending")
    budget.poll(show, tmp_path, sg)
    assert not list(pending.glob("*.json"))
    _say(sg, "go")
    budget.poll(show, tmp_path, sg)
    assert not list(pending.glob("*.json"))  # Denoise and Lens are still running
    (running / "job1.json").unlink()
    (show / "supervisor" / "chain" / "z.json").write_text(json.dumps({"shot": "sh1", "path_map": [["/p", "/mac"]], "tasks": [
        {"task": "denoise", "status": "ok", "plate": "/mac/sh1.####.exr", "output": "/mac/dn.####.exr"},
        {"task": "lens_distortion", "status": "ok", "plate": "/mac/dn.####.exr", "output": "/mac/lens.####.exr"}]}))
    budget.poll(show, tmp_path, sg)
    budget.poll(show, tmp_path, sg)
    (again,) = pending.glob("*.json")
    body = json.loads(again.read_text())["body"]
    assert body["ask_first"] and body["plate"] == "/p/lens.####.exr" and body["plan_steps"] == body["plan_tasks"] == []


def test_an_older_failure_that_a_later_order_replaced_is_left_alone(show, tmp_path):  # noqa: F811
    sg = StuckFlow()
    feedback.poll(show, tmp_path, sg)
    old = _given_up(show, tmp_path)
    time.sleep(1.1)
    new = orders.send(tmp_path, "supervisor", "artist", "build_task", {"show_dir": str(show), "shot": "sh1", "task": "night_grade"})
    assert new > old and stuck.poll(show, tmp_path, sg) == []
