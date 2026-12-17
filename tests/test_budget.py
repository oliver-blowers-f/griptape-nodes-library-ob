"""Caps come from Flow; a job that doesn't fit is parked as Needs Budget and goes on once when a person raises the cap."""

from __future__ import annotations

import json

import pytest

from ob_tools.agents import budget, feedback, orders
from tests.test_feedback import FakeFlow, show  # noqa: F401 - the fixture

OPTIONS = [{"label": "HDR at 1440p", "usd": 3.36, "choice": {"fix": "finish", "hdr": True, "grain": "light", "hdr_size": "1440p"}},
           {"label": "HDR at 1080p", "usd": 1.68, "choice": {"fix": "finish", "hdr": True, "grain": "light", "hdr_size": "1080p"}}]


class Flow(FakeFlow):
    def __init__(self, cap=2.0, project_cap=None):
        super().__init__()
        self.cap, self.project_cap, self.replied, self.wrote = cap, project_cap, [], []

    def find(self, entity, filters, fields, order=None):
        if entity == "Shot":
            return [{"id": 1, "code": "sh1", budget.SHOT_CAP: self.cap}]
        if entity == "Project":
            return [{"id": 3, "name": "s", budget.PROJECT_CAP: self.project_cap}]
        if entity == "Reply":
            return list(self.replied)
        return super().find(entity, filters, fields, order)

    def create(self, entity, data):
        if entity == "Note":
            self.notes.append({"id": 90, "made": data})
            return {"id": 90}
        super().create(entity, data)
        return {"id": 500 + len(self.replies)}

    def update(self, entity, i, data):
        self.wrote.append((entity, data))
        super().update(entity, i, data)


def _caps(show, shot=2.0, spent=1.0):  # noqa: F811
    (show / "project.json").write_text(json.dumps({"spend_cap_project": 0, "shots": [{"shot": "sh1", "spend_cap_shot": shot}]}))
    (show / "runs").mkdir(exist_ok=True)
    (show / "runs" / "costs.csv").write_text(f"run,shot,usd\nr,sh1,{spent}\n")


def _pending(root):
    return [json.loads(p.read_text()) for p in sorted(orders.inbox(root, "artist", "pending").glob("*.json"))]


def _answer(root, **result):
    """The artist finishes its one pending order with `result`."""
    (path,) = orders.inbox(root, "artist", "pending").glob("*.json")
    done = {**json.loads(path.read_text()), "status": "done", "result": result}
    path.unlink()
    orders.inbox(root, "artist", "done").mkdir(parents=True, exist_ok=True)
    (orders.inbox(root, "artist", "done") / path.name).write_text(json.dumps(done))


def _park(show, root, sg, options=OPTIONS):  # noqa: F811
    """A send-back, answered with a plan."""
    _caps(show)
    feedback.poll(show, root, sg)
    _answer(root, summary="My plan: HDR.", options=options)
    return feedback.poll(show, root, sg)


def _say(sg, *texts):
    for t in texts:
        sg.replied.append({"id": 600 + len(sg.replied), "content": t, "user": {"type": "HumanUser"}})


CHEAP = [{"label": "new prompts", "usd": 0.5, "choice": {"fix": "reprompt"}}]


def test_a_plan_waits_for_go_and_starts_once(show, tmp_path):  # noqa: F811
    sg = Flow()
    _park(show, tmp_path, sg, CHEAP)
    assert "Cost: $0.50" in sg.replies[0][1] and "Nothing has started" in sg.replies[0][1] and sg.task["sg_status_list"] == "rev"
    _say(sg, "thanks")
    feedback.poll(show, tmp_path, sg)
    assert _pending(tmp_path) == []
    _say(sg, "Yes, go ahead please")
    feedback.poll(show, tmp_path, sg)
    feedback.poll(show, tmp_path, sg)
    (order,) = _pending(tmp_path)
    assert order["body"]["choice"] == {"fix": "reprompt"} and sg.task["sg_status_list"] == "ip"


def test_a_correction_makes_a_new_plan_as_often_as_needed(show, tmp_path):  # noqa: F811
    class Thread(Flow):
        def create(self, entity, data):  # the agent's replies and people's are numbered in one row, as in Flow
            super().create(entity, data)
            self.replied.append({"id": 600 + len(self.replied), "content": data["content"], "user": {"type": "ApiUser"}})
            return {"id": self.replied[-1]["id"]}

    sg = Thread()
    _park(show, tmp_path, sg, CHEAP)
    for n in range(3):
        _say(sg, f"Yes but {n} trees")
        feedback.poll(show, tmp_path, sg)
        (order,) = _pending(tmp_path)
        talk = order["body"]["talk"]
        assert len(talk) == n + 1 and talk[-1] == {"plan": "My plan: HDR.", "answer": f"Yes but {n} trees"} and "choice" not in order["body"]
        _answer(tmp_path, summary="My plan: HDR.", options=CHEAP)
        feedback.poll(show, tmp_path, sg)
        assert _pending(tmp_path) == [] and sg.task["sg_status_list"] == "rev"


def test_an_answer_to_a_question_goes_back_to_the_agent(show, tmp_path):  # noqa: F811
    sg = Flow()
    _caps(show)
    feedback.poll(show, tmp_path, sg)
    _answer(tmp_path, reason="Which island?", options=[])
    feedback.poll(show, tmp_path, sg)
    _say(sg, "go")
    feedback.poll(show, tmp_path, sg)
    assert _pending(tmp_path) == []  # there is no plan to start
    _say(sg, "The left one")
    feedback.poll(show, tmp_path, sg)
    assert _pending(tmp_path)[0]["body"]["talk"][0]["answer"] == "The left one"


def test_new_notes_replace_a_waiting_plan(show, tmp_path):  # noqa: F811
    sg = Flow()
    _park(show, tmp_path, sg, CHEAP)
    sg.notes.append(sg.note(3, "HumanUser", "And calmer water"))
    sg.task["sg_status_list"] = "csv"
    feedback.poll(show, tmp_path, sg)
    (order,) = _pending(tmp_path)
    assert [n["id"] for n in order["body"]["notes"]] == [2, 3]
    _say(sg, "go")
    feedback.poll(show, tmp_path, sg)
    assert len(_pending(tmp_path)) == 1


def test_over_the_cap_it_needs_both_the_cap_and_the_go(show, tmp_path):  # noqa: F811
    sg = Flow()
    _park(show, tmp_path, sg)
    assert sg.task["sg_status_list"] == budget.NEEDS and sg.versions[0]["sg_status_list"] == budget.NEEDS
    assert all(x in sg.replies[0][1] for x in ("1. HDR at 1440p: $3.36", "2. HDR at 1080p: $1.68", "CS Cap", "$2.68"))
    sg.cap = 10.0
    feedback.poll(show, tmp_path, sg)
    assert _pending(tmp_path) == []
    _say(sg, "option 2")
    feedback.poll(show, tmp_path, sg)
    feedback.poll(show, tmp_path, sg)
    assert _pending(tmp_path)[0]["body"]["choice"]["hdr_size"] == "1080p"
    assert json.loads((show / "project.json").read_text())["shots"][0]["spend_cap_shot"] == 10.0


def test_go_before_the_cap_is_raised_waits_for_it(show, tmp_path):  # noqa: F811
    sg = Flow()
    _park(show, tmp_path, sg)
    _say(sg, "go")
    feedback.poll(show, tmp_path, sg)
    feedback.poll(show, tmp_path, sg)
    assert _pending(tmp_path) == [] and len(sg.replies) == 2 and "$4.36" in sg.replies[1][1]
    sg.cap = 4.5
    feedback.poll(show, tmp_path, sg)
    assert _pending(tmp_path)[0]["body"]["choice"]["hdr_size"] == "1440p"


@pytest.mark.parametrize(("text", "want"), [
    ("go", "go"), ("Go!", "go"), ("yes", "go"), ("Yes please, go ahead", "go"), ("Approved", "go"), ("\U0001f44d", "go"), ("\U0001f44d\U0001f3fd", "go"),
    ("Sounds good, thanks", "go"), ("Looks good", "go"), ("ok", "go"), ("option 2", "go"), ("1080p please", "go"), ("Yes, option 1", "go"),
    ("no", "wait"), ("not yet", "wait"), ("don't go", "wait"), ("thanks", "wait"), ("wait", "wait"),
    ("yes but darker", "change"), ("go?", "change"), ("maybe", "change"), ("make the island smaller", "change"), ("Go with 100 frames", "change"),
    ("should this go?", "change"), ("ok, but keep the waves", "change"), ("option 2 but darker", "change")])
def test_only_a_clear_yes_starts_anything(text, want):
    assert budget.verdict(text, OPTIONS)[0] == want


def test_agents_never_write_a_cap(show, tmp_path):  # noqa: F811
    sg = Flow()
    _park(show, tmp_path, sg)
    sg.cap = 10.0
    _say(sg, "go")
    feedback.poll(show, tmp_path, sg)
    assert not [d for _, d in sg.wrote if budget.SHOT_CAP in d or budget.PROJECT_CAP in d]


def test_a_cap_in_flow_wins_and_a_blank_one_leaves_the_local_one(show):  # noqa: F811
    _caps(show, shot=6)
    def local():
        d = json.loads((show / "project.json").read_text())
        return d["shots"][0]["spend_cap_shot"], d["spend_cap_project"]
    budget.pull_caps(show, Flow(cap=None))
    assert local() == (6, 0)
    budget.pull_caps(show, Flow(cap=8.0, project_cap=40.0))
    assert local() == (8.0, 40.0)


def test_without_the_new_status_it_goes_to_review(show, tmp_path):  # noqa: F811
    class Old(Flow):
        def update(self, entity, i, data):
            if data.get("sg_status_list") == budget.NEEDS:
                raise RuntimeError("invalid status")
            super().update(entity, i, data)

    sg = Old()
    _park(show, tmp_path, sg)
    assert sg.task["sg_status_list"] == "rev" and len(sg.replies) == 1


def test_a_farm_job_stopped_at_the_cap_is_parked_and_goes_on_from_there(show, tmp_path):  # noqa: F811
    _caps(show)
    sg = Flow()
    sg.task["sg_status_list"] = "csf"
    budget.poll(show, tmp_path, sg, submit=lambda cmd: (0, "x"))  # from now on
    spec = {"shot": "sh1", "show_dir": str(show), "plate": "/p", "pool": "gpu", "tasks": [
        {"task": "denoise"}, {"task": "look", "estimate_usd": 3.0, "flow_task": "Look"}, {"task": "comp"}]}
    (show / "supervisor/chain/z.json").write_text(json.dumps({
        "shot": "sh1", "status": "over_cap", "stopped_at": "look", "started": "99991231T000000", "spec": spec, "path_map": [],
        "tasks": [{"task": "denoise", "status": "ok", "output": "/d"}, {"task": "look", "status": "over_cap", "plate": "/d", "flow": {"flow_task_id": 7}}]}))
    sent = []
    budget.poll(show, tmp_path, sg, submit=lambda cmd: sent.append(cmd) or (0, "job"))
    assert sg.task["sg_status_list"] == budget.NEEDS and not sent and "$3.00" in sg.notes[-1]["made"]["content"]
    sg.cap = 9.0
    for _ in range(2):
        budget.poll(show, tmp_path, sg, submit=lambda cmd: sent.append(cmd) or (0, "job"))
    assert len(sent) == 1
    (path,) = (show / "supervisor/jobs").glob("*.json")
    new = json.loads(path.read_text())
    assert [t["task"] for t in new["tasks"]] == ["look", "comp"] and new["plate"] == "/d" and new["done"] == [["denoise", "/d"]]


@pytest.mark.parametrize(("text", "want"), [("1", 0), ("option 2 please", 1), ("1080p", 1), ("go with HDR at 1440p", 0), ("thanks!", None), ("raised it to 10", None)])
def test_reading_the_answer(text, want):
    assert budget.picked(text, OPTIONS) == want


def test_without_flows_cap_fields_the_local_caps_count(show, tmp_path):  # noqa: F811
    class Old(Flow):
        def find(self, entity, filters, fields, order=None):
            if entity in ("Shot", "Project"):
                raise RuntimeError("field doesn't exist")
            return super().find(entity, filters, fields, order)

    sg = Old()
    _park(show, tmp_path, sg)
    d = json.loads((show / "project.json").read_text())
    d["shots"][0]["spend_cap_shot"] = 10  # raised in Kickoff instead
    (show / "project.json").write_text(json.dumps(d))
    _say(sg, "go")
    feedback.poll(show, tmp_path, sg)
    assert len(_pending(tmp_path)) == 1


@pytest.mark.parametrize("finished_after", [True, False])
def test_an_order_sent_just_before_the_watcher_started_is_asked_about(show, tmp_path, finished_after):  # noqa: F811
    """test03: Kickoff sent three orders one second before its watcher started, and no budget request reached Flow."""
    _caps(show, shot=0)
    sg = Flow(cap=None)
    made = orders.send(tmp_path, "supervisor", "artist", "build_task", {"show_dir": str(show), "shot": "sh1", "task": "genai_shot", "flow_task": sg.task["content"]})
    path, state = budget._state(show)
    state["since"] = "20990101T000001"
    budget._write(path, state)
    orders.claim(tmp_path, "artist")
    done = orders.finish(tmp_path, "artist", made, "done", {"reason": "built", "needs_budget": [{"label": "Make it", "usd": 1.15}], "spec": {"tasks": []}})
    order = json.loads(done.read_text())
    done.write_text(json.dumps({**order, "finished": "2099-01-01T00:00:09" if finished_after else "2098-01-01T00:00:00"}))
    budget.poll(show, tmp_path, sg)
    assert (made in budget._state(show)[1]["parked"]) is finished_after


@pytest.mark.parametrize("reply", ["go", "track the zoom instead"])
def test_a_workflow_that_waits_for_a_go_starts_on_go_and_is_built_again_on_a_correction(show, tmp_path, monkeypatch, reply):  # noqa: F811
    sg = Flow(cap=None)
    _caps(show, shot=0)
    budget.poll(show, tmp_path, sg)
    made = orders.send(tmp_path, "supervisor", "artist", "build_task", {"show_dir": str(show), "shot": "sh1", "task": "x", "flow_task": sg.task["content"], "ask_first": True})
    orders.claim(tmp_path, "artist")
    orders.finish(tmp_path, "artist", made, "done", {"reason": "It runs code.", "ask_go": {"spec": {"tasks": [{"task": "x"}]}, "usd": 0.0}})
    queued = []
    monkeypatch.setattr(budget, "_submit", lambda show, key, job, submit: queued.append(job["spec"]))
    budget.poll(show, tmp_path, sg)
    assert "Reply 'go'" in sg.notes[-1]["made"]["content"] and not queued
    _say(sg, reply)
    budget.poll(show, tmp_path, sg)
    budget.poll(show, tmp_path, sg)
    if reply == "go":
        assert len(queued) == 1
    else:
        (again,) = _pending(tmp_path)
        assert not queued and again["kind"] == "build_task" and again["body"]["ask_first"] and again["body"]["answers"][-1]["answer"] == reply


def test_a_go_that_names_the_plan_is_a_go():
    one = [{"label": "make the shot again with new prompts", "usd": 1.15}]
    for text in ("Go to the first plan you sent.", "Go with your first plan", "Yes, your plan please"):
        assert budget.verdict(text, one)[0] == "go", text
    assert budget.verdict("Go to the first plan but keep the sky", one)[0] == "change"


def test_a_task_given_to_an_artist_is_left_alone(show, tmp_path):  # noqa: F811
    """In Progress and assigned to a person: the agent's waiting plan is off, whatever is replied there."""
    sg = Flow()
    _park(show, tmp_path, sg, CHEAP)
    sg.task.update(sg_status_list="ip", task_assignees=[{"type": "HumanUser", "id": 9, "name": "Ann"}])
    _say(sg, "yes")
    feedback.poll(show, tmp_path, sg)
    sg.task["sg_status_list"] = "rev"  # their Version is in review
    feedback.poll(show, tmp_path, sg)
    assert not _pending(tmp_path)


def test_an_assigned_task_still_in_review_takes_a_go(show, tmp_path):  # noqa: F811
    sg = Flow()
    _park(show, tmp_path, sg, CHEAP)
    sg.task["task_assignees"] = [{"type": "HumanUser", "id": 9, "name": "Ann"}]
    _say(sg, "go")
    feedback.poll(show, tmp_path, sg)
    assert len(_pending(tmp_path)) == 1
