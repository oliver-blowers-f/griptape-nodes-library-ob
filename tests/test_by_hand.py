"""A task Griptape couldn't finish, made by a person: their approved Version starts what comes next, once."""

from __future__ import annotations

import json

import pytest

from ob_tools.agents import budget, by_hand, feedback, orders, stuck
from tests.test_budget import _say
from tests.test_feedback import show  # noqa: F401 - the fixture
from tests.test_stuck import StuckFlow, _given_up


class HandFlow(StuckFlow):
    def __init__(self):
        super().__init__()
        self.versions = []

    def add(self, i, path, status="rev"):
        self.versions.append({"id": i, "code": f"sh1_artist_v{i:03d}", "sg_path_to_frames": path, "sg_status_list": status, "sg_task": {"id": 7}})

    def find(self, entity, filters, fields, order=None):
        if entity == "Version" and not any("sg_task" in f for f in filters):
            return []
        return super().find(entity, filters, fields, order)


def _frames(folder, stem, digits=6):
    folder.mkdir(parents=True, exist_ok=True)
    for n in (1001, 1002):
        (folder / f"{stem}.{n:0{digits}d}.exr").write_bytes(b"")
    return str(folder / f"{stem}.{'#' * digits}.exr")


@pytest.fixture
def given_up(show, tmp_path, monkeypatch):  # noqa: F811
    monkeypatch.setenv("CSSTUDIO_ROOT", str(tmp_path))
    sg = HandFlow()
    feedback.poll(show, tmp_path, sg)
    lens = _frames(show / "work/sh1/lens_distortion/v001", "sh1_lens_distortion")
    oid = _given_up(show, tmp_path, plate=lens, plan_tasks=[], plan_steps=[])
    stuck.poll(show, tmp_path, sg, lambda cmd: (0, "x"))
    return show, tmp_path, sg, oid, lens


def _pending(root):
    return [json.loads(p.read_text()) for p in sorted(orders.inbox(root, "artist", "pending").glob("*.json"))]


def test_the_note_says_how_and_the_script_is_ready(given_up):
    show, root, sg, _, _ = given_up  # noqa: F811
    by_hand.poll(show, root, sg)
    by_hand.poll(show, root, sg)
    (said,) = [t for _, t in sg.replies if "by hand" in t]
    script = show / "work/sh1/night_grade/sh1_night_grade_artist.nk"
    assert "sh1_night_grade_artist.nk" in said and "night_grade/v001/sh1_night_grade.######.exr" in said and "Compositing then starts" in said
    assert "../lens_distortion/v001/sh1_lens_distortion.%06d.exr" in script.read_text() and "v001/sh1_night_grade.%06d.exr" in script.read_text()


@pytest.mark.parametrize("approve", ["version", "task"])
def test_an_approved_version_starts_the_comp_once_and_ends_the_agents_thread(given_up, approve):
    show, root, sg, oid, lens = given_up  # noqa: F811
    out = _frames(show / "work/sh1/night_grade/v001", "sh1_night_grade")
    sg.add(50, out.replace("######", "%06d"))
    by_hand.poll(show, root, sg)
    assert not _pending(root)  # not approved yet
    if approve == "version":
        sg.versions[0]["sg_status_list"] = "apr"
    else:
        sg.task["sg_status_list"] = "apr"
    before = dict(sg.task)
    by_hand.poll(show, root, sg)
    by_hand.poll(show, root, sg)
    (comp,) = _pending(root)
    assert comp["kind"] == "comp_task" and comp["body"]["current"] == out and comp["body"]["kind"] == "edit" and comp["body"]["undistorted"] == lens
    assert sg.task == before and budget._state(show)[1]["parked"][oid]["took"] == "made by hand"
    _say(sg, "go")
    budget.poll(show, root, sg)
    assert len(_pending(root)) == 1


def test_a_task_approval_with_several_versions_does_not_pick_one(given_up):
    show, root, sg, _, _ = given_up  # noqa: F811
    for i in (1, 2):
        sg.add(50 + i, _frames(show / f"work/sh1/night_grade/v00{i}", "sh1_night_grade"))
    sg.task["sg_status_list"] = "apr"
    by_hand.poll(show, root, sg)
    assert not _pending(root)
    sg.versions[0]["sg_status_list"] = "apr"
    by_hand.poll(show, root, sg)
    assert "/v001/" in _pending(root)[0]["body"]["current"]


def test_a_wrong_path_is_said_once_and_works_after_it_is_corrected(given_up):
    show, root, sg, _, _ = given_up  # noqa: F811
    sg.add(50, "/nowhere/x.####.exr", "apr")
    for _ in range(3):
        by_hand.poll(show, root, sg)
    assert len([t for _, t in sg.replies if "can't find" in t]) == 1 and not _pending(root)
    _frames(show / "work/sh1/night_grade/v001", "sh1_night_grade")
    sg.versions[0]["sg_path_to_frames"] = str(show / "work/sh1/night_grade/v001")  # the folder will do
    by_hand.poll(show, root, sg)
    assert len(_pending(root)) == 1


def test_a_version_the_farm_made_is_not_taken_for_hand_made(given_up):
    show, root, sg, _, _ = given_up  # noqa: F811
    out = _frames(show / "publish/sh1/night_grade/v001", "sh1_night_grade")
    (show / "supervisor/chain/b.json").write_text(json.dumps({"shot": "sh1", "tasks": [{"task": "night_grade", "status": "ok", "output": out.replace("publish", "work")}]}))
    sg.add(50, out, "apr")
    by_hand.poll(show, root, sg)
    assert not _pending(root)


def test_a_failed_farm_step_made_by_hand_queues_what_was_blocked(show, tmp_path, monkeypatch):  # noqa: F811
    sg, queued = HandFlow(), []
    sg.task.update(content="Cleanup Paint")
    monkeypatch.setenv("CSSTUDIO_ROOT", str(tmp_path))
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "sh1"}]}))
    submit = lambda cmd: queued.append(json.loads(open(cmd[-1]).read())) or (0, "job\n")  # noqa: E731
    by_hand.poll(show, tmp_path, sg, submit)
    lens = _frames(show / "work/sh1/lens_distortion/v001", "l")
    tasks = ["denoise", "lens_distortion", "cleanup_paint", "comp"]
    (show / "supervisor/chain/c.json").write_text(json.dumps({
        "shot": "sh1", "started": "20990101T000000", "status": "stopped", "failed": ["cleanup_paint"],
        "spec": {"shot": "sh1", "show_dir": str(show), "plate": "/p.####.exr", "pool": "gpu", "tasks": [{"task": t} for t in tasks]},
        "tasks": [{"task": "denoise", "status": "ok", "output": "/d.####.exr"}, {"task": "lens_distortion", "status": "ok", "output": lens},
                  {"task": "cleanup_paint", "status": "failed", "plate": lens, "flow": {"flow_task_id": 7}}, {"task": "comp", "status": "blocked"}]}))
    by_hand.poll(show, tmp_path, sg, submit)
    assert "RGBA" in sg.notes[-1]["made"]["content"] and not queued
    out = _frames(show / "work/sh1/cleanup_paint/v001", "c")
    sg.add(50, out, "apr")
    by_hand.poll(show, tmp_path, sg, submit)
    by_hand.poll(show, tmp_path, sg, submit)
    (spec,) = queued
    assert [t["task"] for t in spec["tasks"]] == ["comp"] and ["cleanup_paint", out] in spec["done"] and spec["plate"] == lens and spec["failed"] == []


def test_a_task_the_farm_made_since_is_not_started_from_here(given_up):
    """Its approval is resume.py's then: one approved Version never starts two comps."""
    show, root, sg, _, _ = given_up  # noqa: F811
    by_hand.poll(show, root, sg)
    (show / "supervisor/chain/z.json").write_text(json.dumps({"shot": "sh1", "started": "20990101T000000", "tasks": [
        {"task": "night_grade", "status": "ok", "output": "/work/sh1/night_grade/v001/a.####.exr"}]}))
    sg.add(51, _frames(show / "work/sh1/night_grade/v002", "sh1_night_grade"), "apr")
    by_hand.poll(show, root, sg)
    assert not _pending(root)
