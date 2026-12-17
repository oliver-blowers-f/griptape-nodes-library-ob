"""Notes in Flow -> one revise order for the artist -> the agent's answer back on the note. Flow is faked."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from ob_tools.agents import feedback, orders

OUT = "/mac/shows/s/publish/sh1/look/v003/sh1_look.####.exr"


class FakeFlow:
    def __init__(self) -> None:
        self.task = {"type": "Task", "id": 7, "content": "Look", "entity": {"type": "Shot", "id": 1, "name": "sh1"}, "sg_status_list": "csv"}
        self.versions = [{"id": 30, "code": "sh1_look_v003", "sg_path_to_frames": OUT, "sg_first_frame": 1001, "sg_last_frame": 1201}]
        self.notes = [self.note(1, "ApiUser", "CS Studio run ok"), self.note(2, "HumanUser", "Island should be dark pines", [
            {"id": 5, "name": "annot_version_30.201.png"}])]
        self.replies, self.filters = [], []

    @staticmethod
    def note(i, kind, text, files=()):
        return {"id": i, "content": text, "created_by": {"type": kind, "name": "O"}, "attachments": list(files),
                "note_links": [{"type": "Version", "id": 30}]}

    def find(self, entity, filters, fields, order=None):
        back = ["sg_status_list", "is", "csv"] in filters
        if entity == "Task" and ["sg_status_list", "is", "rev"] in filters:
            return [self.task] if self.task["sg_status_list"] == "rev" else []
        if entity == "Task":
            return [self.task] if not back or self.task["sg_status_list"] == "csv" else []
        if entity == "Note":
            return list(self.notes)  # Flow links a Version's note to its task too, so the task finds them all
        return [v for v in self.versions if not back or v.get("sg_status_list") == "csv"]

    def update(self, entity, i, data):
        next(x for x in ([self.task] if entity == "Task" else self.versions) if x["id"] == i).update(data)

    def create(self, entity, data):
        assert entity == "Reply"
        self.replies.append((data["entity"]["id"], data["content"]))

    def download_attachment(self, attachment, file_path):
        Path(file_path).write_bytes(b"png")


@pytest.fixture
def show(tmp_path):
    s = tmp_path / "shows" / "s"
    (s / "supervisor" / "chain").mkdir(parents=True)
    (s / "flow_config.json").write_text(json.dumps({"projects": ["s"]}))
    (s / "supervisor" / "chain" / "a.json").write_text(json.dumps({
        "shot": "sh1", "path_map": [[str(tmp_path), "/mac"]],
        "tasks": [{"task": "look", "output": OUT.replace("publish", "work")}]}))
    return s


def _pending(root):
    return [json.loads(p.read_text()) for p in sorted(orders.inbox(root, "artist", "pending").glob("*.json"))]


def test_a_sent_back_task_becomes_one_order_with_the_peoples_notes_and_drawings(show, tmp_path):
    sg = FakeFlow()
    assert "sent to the artist" in feedback.poll(show, tmp_path, sg)[0]
    (order,) = _pending(tmp_path)
    body = order["body"]
    assert order["kind"] == "revise_task" and body["task"] == "look" and body["current"] == f"{tmp_path}/shows/s/publish/sh1/look/v003/sh1_look.####.exr"
    (note,) = body["notes"]
    assert note["text"] == "Island should be dark pines" and note["drawings"][0]["frame"] == 1201 and Path(note["drawings"][0]["path"]).is_file()
    assert sg.task["sg_status_list"] == "ip" and not sg.replies
    sg.task["sg_status_list"] = "csv"  # sent back again before the answer: no second order
    feedback.poll(show, tmp_path, sg)
    assert len(_pending(tmp_path)) == 1


def test_other_statuses_do_nothing(show, tmp_path):
    sg = FakeFlow()
    for status in ("ip", "rev", "apr"):
        sg.task["sg_status_list"] = status
        assert feedback.poll(show, tmp_path, sg) == [] and sg.task["sg_status_list"] == status
    assert not _pending(tmp_path)


def test_without_a_new_note_the_task_goes_back_to_review(show, tmp_path):
    sg = FakeFlow()
    sg.notes = sg.notes[:1]
    assert "no new note" in feedback.poll(show, tmp_path, sg)[0]
    assert sg.task["sg_status_list"] == "rev" and not _pending(tmp_path)


@pytest.mark.parametrize("status,result,after,says", [
    ("done", {"summary": "I'll edit the shot, about $0.94", "farmq": "job1"}, "ip", "I'll edit the shot"),
    ("gave_up", {"reason": "Which island?"}, "rev", "haven't started anything. Which island?"),
    ("failed", {"summary": "Boom"}, "rev", "haven't started anything. Boom"),
])
def test_the_answer_goes_on_the_note_once(show, tmp_path, status, result, after, says):
    sg = FakeFlow()
    feedback.poll(show, tmp_path, sg)
    order = orders.claim(tmp_path, "artist")
    orders.finish(tmp_path, "artist", order["id"], status, result)
    feedback.poll(show, tmp_path, sg)
    feedback.poll(show, tmp_path, sg)
    assert len(sg.replies) == 1 and sg.replies[0][0] == 2 and says in sg.replies[0][1] and sg.task["sg_status_list"] == after


@pytest.mark.parametrize("name,frame", [("annot_version_30.1150.png", 1150), ("annot_version_30.188.jpg", 1189), ("ref.png", None)])
def test_the_frame_a_drawing_is_on(name, frame):
    assert feedback.drawn_frame(name, 1001, 1201) == frame


def test_a_version_sent_back_is_the_one_that_gets_fixed(show, tmp_path):
    sg = FakeFlow()
    sg.task["sg_status_list"] = "rev"
    old = {**sg.versions[0], "sg_status_list": "csv", "sg_task": {"type": "Task", "id": 7}}
    sg.versions = [old, {**old, "id": 31, "code": "sh1_look_v004", "sg_status_list": "rev"}]
    sg.notes.append({**sg.note(3, "HumanUser", "about the newer one"), "note_links": [{"type": "Version", "id": 31}]})
    feedback.poll(show, tmp_path, sg)
    (order,) = _pending(tmp_path)
    assert order["body"]["version"] == "sh1_look_v003" and [n["id"] for n in order["body"]["notes"]] == [2]
    assert old["sg_status_list"] == "vwd" and sg.task["sg_status_list"] == "ip"
    assert feedback.poll(show, tmp_path, sg) == []


def test_a_version_sent_back_without_a_note_says_so_and_stops_asking(show, tmp_path):
    sg = FakeFlow()
    sg.task["sg_status_list"] = "rev"
    sg.notes = []
    sg.versions[0].update(sg_status_list="csv", sg_task={"type": "Task", "id": 7})
    assert "no new note" in feedback.poll(show, tmp_path, sg)[0]
    assert sg.versions[0]["sg_status_list"] == "vwd" and not _pending(tmp_path)


@pytest.mark.parametrize("task", ["rev", "ip", "apr"])
def test_a_note_alone_sends_nothing_to_the_agent(show, tmp_path, task):
    """Oliver: "if I decide to assign an artist, it won't automatically go to the agent"."""
    sg = FakeFlow()
    sg.task.update(sg_status_list=task, task_assignees=[{"type": "HumanUser", "id": 9}])
    sg.versions[0].update(sg_status_list="rev", sg_task={"type": "Task", "id": 7})
    for n in sg.notes:
        n.update(created_at=datetime.now(timezone.utc) - timedelta(minutes=30), tasks=[{"type": "Task", "id": 7}])
    (show / "supervisor" / "feedback.json").write_text(json.dumps({"since": time.time() - 3600}))  # as the first version kept it
    for _ in range(2):
        assert feedback.poll(show, tmp_path, sg) == []
    assert not _pending(tmp_path) and not sg.replies and sg.task["sg_status_list"] == task


def _artists(show, sg):
    """An artist's Version on the task the farm made v003 of."""
    (show / "supervisor" / "chain" / "a.json").write_text(json.dumps({"shot": "sh1", "tasks": [
        {"task": "look", "status": "ok", "output": OUT.replace("publish", "work"), "flow": {"flow_task_id": 7}}]}))
    folder = show / "work/sh1/look/v004"
    folder.mkdir(parents=True)
    for n in (1001, 1002):
        (folder / f"by_hand.{n}.exr").write_bytes(b"")
    sg.versions.append({"id": 31, "code": "sh1_look_v004", "sg_path_to_frames": str(folder), "sg_first_frame": 1001, "sg_last_frame": 1002})
    sg.notes[1]["note_links"] = [{"type": "Version", "id": 31}]
    return str(folder / "by_hand.####.exr")


def test_an_artists_version_can_be_sent_to_the_agent_too(show, tmp_path):
    sg = FakeFlow()
    theirs = _artists(show, sg)
    feedback.poll(show, tmp_path, sg)
    (order,) = _pending(tmp_path)
    body = order["body"]
    assert body["current"] == theirs and body["version"] == "sh1_look_v004" and body["task"] == "look"
    assert body["made_from"] == OUT.replace("publish", "work")
