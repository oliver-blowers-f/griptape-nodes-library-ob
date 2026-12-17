"""The Artist agent's workflow builder: no keys in its engine, nothing may run, drafts are checked, orders wait."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from ob_tools.agents import agent, build_workflow as bw, orders
from tests.test_draft import PAID, graph


@pytest.fixture
def studio(tmp_path):
    show = tmp_path / "shows" / "s1"
    (show / "supervisor").mkdir(parents=True)
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "sh010"}]}))
    return tmp_path


def _order(studio, show="s1", **body):
    d = studio / "shows" / show
    body = {"summary": "Build 'gen'. Brief: 'pan up'.", "show_dir": str(d), "shot": "sh010", "task": "gen",
            "work_dir": str(d / "work" / "sh010" / "gen"), "plate": "/p.####.exr", "plan_tasks": ["denoise"],
            "references": [{"mention": "shot 20", "path": "/ref.####.exr"}], "delivery": {"width": 2560, "height": 1440}, **body}
    return orders.send(studio, "supervisor", "artist", "build_task", body)


def _engine(g=None, problems=(), **more):
    """Stands in for the engine process: writes a 'saved workflow' and says what it found."""
    def run(job):
        Path(job["save_to"]).parent.mkdir(parents=True, exist_ok=True)
        Path(job["save_to"]).write_text("# draft")
        run.job = job
        return {"ok": not problems, "problems": list(problems), "paid": PAID, "notes": "built it", "refused": [], **more}
    run.graph = g or graph()
    return run


def _build(studio, engine, monkeypatch):
    monkeypatch.setattr(bw.draft, "read", lambda p: engine.graph)
    _order(studio)
    return bw.build_order(orders.claim(studio, "artist"), studio, engine=engine)


def test_the_engine_gets_no_keys():
    env = bw.engine_env(Path("/b"), {"PATH": "/bin", "GT_CLOUD_API_KEY": "x", "OPENAI_API_KEY": "x", "FLOW_SECRET": "x",
                                     "HF_TOKEN": "x", "HOME": "/config", "XDG_CONFIG_HOME": "/real"})
    assert env["GT_CLOUD_API_KEY"] == "" and env["XDG_CONFIG_HOME"] == "/b/conf"
    assert not [k for k in env if k != "GT_CLOUD_API_KEY" and any(w in k for w in ("KEY", "TOKEN", "SECRET"))]


def test_every_request_to_run_or_touch_files_is_refused():
    calls = [{"tool_call_id": "1", "tool_name": "GriptapeNodes_StartFlowRequest"}, {"tool_call_id": "2", "tool_name": "x"}]
    assert bw.decide(calls) == [("1", "deny"), ("2", "deny")]
    assert {"SaveWorkflowRequest", "RegisterSandboxNodeFromSourceRequest", "OpenWorkflowRequest"} <= set(bw.ASK_FIRST)


def test_the_brief_holds_the_order_the_contract_and_the_references():
    text = bw.prompt({"summary": "Build 'gen'", "shot": "sh010", "task": "gen", "references": [{"mention": "shot 20", "use": "look"}],
                      "delivery": {"width": 2560, "height": 1440}, "answers": [{"question": "q?", "answer": "yes"}],
                      "workflow_spec": {"nodes": ["LTX"]}})
    for word in ("test_frame", "output_path", "task_description", "shot 20", "2560", "q?", "cs-studio-workflow-builder"):
        assert word in text


def test_the_brief_gives_exact_example_paths_that_exist(tmp_path):
    bw.prepare(tmp_path, tmp_path)
    text = bw.prompt({"shot": "sh010", "task": "gen"})
    for name in bw.EXAMPLES:
        path = f"cs-studio-workflow-builder/references/{Path(name).stem}.md"
        assert path in text and (tmp_path / "ws" / ".agents" / "skills" / path).is_file()


def test_the_brief_says_how_long_the_plate_is(tmp_path):
    for f in range(1001, 1011):
        (tmp_path / f"p.{f:06d}.exr").write_text("")
    assert "10 frames (1001-1010)" in bw.prompt({"plate": str(tmp_path / "p.######.exr")})
    assert "frames (" not in bw.prompt({"plate": str(tmp_path / "gone.####.exr")})


def _cap(studio, usd):
    (studio / "shows/s1/project.json").write_text(json.dumps({"shots": [{"shot": "sh010", "spend_cap_shot": usd}]}))


def _priced():
    engine = _engine()
    engine.graph.nodes["Video"].values.update(model="LTX 2.5 Fast", resolution="1920x1080")
    return engine


def _order_out(studio, monkeypatch, engine, sent, **body):
    _order(studio)
    order = orders.claim(studio, "artist")
    order["body"].update(body)
    monkeypatch.setattr(bw.draft, "read", lambda p: engine.graph)
    return bw.build_order(order, studio, engine=engine, submit=lambda spec, path: sent.append(spec) or "j1")


def test_a_new_workflow_runs_the_whole_shot_at_once_when_it_fits(studio, monkeypatch):
    _cap(studio, 2)
    sent = []
    out = _order_out(studio, monkeypatch, _priced(), sent, frames=10, then_comp={"kind": "generate", "note": "PROXY"})
    task = sent[0]["tasks"][-1]
    assert out["farmq"] == "j1" and len(sent) == 1
    assert "gate" not in task and "stop_at" not in task["entry"] and task["entry"]["frames"] == 10 and task["then_comp"]["note"] == "PROXY"
    assert task["estimate_usd"] == pytest.approx(out["cost_usd"], abs=0.01) and out["cost_usd"] > 0.13  # the still and the video together


def test_a_new_workflow_over_the_cap_says_what_it_needs(studio, monkeypatch):
    for usd in (0, 0.2):
        _cap(studio, usd)
        sent = []
        out = _order_out(studio, monkeypatch, _priced(), sent)
        assert out["status"] == "done" and not sent and out["needs_budget"][0]["usd"] == out["cost_usd"] and out["spec"]["tasks"]


def test_a_step_without_a_price_is_a_question(studio, monkeypatch):
    _cap(studio, 50)
    sent, engine = [], _priced()
    engine.graph.nodes["X"] = bw.draft.Node("X", "SomethingNew")
    out = _order_out(studio, monkeypatch, _Paid(engine, "SomethingNew"), sent)
    assert not sent and out["ask_price"]["usd"] == out["cost_usd"] and "X" in out["reason"] and "price" in out["reason"]


class _Paid:
    """The engine, with one more node type that costs money."""

    def __init__(self, engine, kind):
        self.engine, self.kind, self.graph = engine, kind, engine.graph

    def __call__(self, job):
        got = self.engine(job)
        return {**got, "paid": {**got["paid"], self.kind: True}}


def test_the_brief_says_what_comp_does_later_and_how_long_the_shot_is():
    text = bw.prompt({"shot": "s", "task": "g", "frames": 10, "then_comp": {"kind": "generate"}})
    assert "needs 10 frames" in text and "Leave out HDR" in text
    assert "lens distortion: Compositing" in bw.prompt({"shot": "s", "task": "g", "then_comp": {"kind": "edit"}})



def test_a_good_draft_is_saved_with_a_report_and_a_job(studio, monkeypatch):
    out = _build(studio, _engine(), monkeypatch)
    assert out["status"] == "done"
    wf, report, job = (Path(x) for x in out["outputs"])
    assert wf.name == "gen-draft-v001.py" and wf.parent == studio / "shows/s1/work/sh010/gen/workflows"
    assert "$0.13" in report.read_text() and "Video" in report.read_text() and json.loads(job.read_text())["tasks"]
    assert not (studio / "_farm").exists()



def test_a_draft_with_problems_is_given_up_not_handed_on(studio, monkeypatch):
    out = _build(studio, _engine(problems=["End Flow has no text parameter 'test_frame'."]), monkeypatch)
    assert out["status"] == "gave_up" and "test_frame" in out["reason"]
    assert not list((studio / "shows/s1/supervisor").glob("jobs/*"))


def test_build_orders_go_to_the_builder(studio, monkeypatch):
    seen = []
    monkeypatch.setattr(bw, "build_order", lambda o, r: seen.append(o["id"]) or {"status": "done", "summary": "ok"})
    _order(studio)
    done = agent.run_order("artist", orders.claim(studio, "artist"), studio)
    assert seen and done["status"] == "done"


def test_paused_until_someone_says_so(studio):
    assert bw.paused(studio)
    bw.set_paused(studio, False)
    assert not bw.paused(studio)
    (studio / "_agents" / "artist.json").write_text("not json")
    assert bw.paused(studio)


def test_orders_for_a_show_that_is_gone_are_parked_with_a_note(studio):
    old, new = _order(studio, show="gone"), _order(studio)
    assert orders.park_stale(studio, "artist") == [old]
    parked = json.loads((orders.inbox(studio, "artist", "parked") / f"{old}.json").read_text())
    assert "gone" in parked["parked"]["why"]
    assert orders.claim(studio, "artist")["id"] == new
    assert orders.park_stale(studio, "artist") == []


def test_one_named_order_can_be_taken(studio):
    _order(studio)
    second = _order(studio)
    assert orders.claim(studio, "artist", only=second)["id"] == second


def test_a_workflow_with_the_agents_own_code_waits_for_a_go(studio, monkeypatch):
    for kind, first, waits in (("ExecutePython", False, True), ("Grade", False, False), ("Grade", True, True)):
        _cap(studio, 0)
        sent, engine = [], _engine()
        for n in list(engine.graph.nodes.values()):
            if n.type not in ("StartFlow", "EndFlow"):
                n.type = kind
        out = _order_out(studio, monkeypatch, engine, sent, ask_first=first)
        assert bool(out.get("ask_go")) is waits and bool(sent) is not waits
        task = (sent[0] if sent else out["ask_go"]["spec"])["tasks"][-1]
        assert task["paid"] is False and ("code the agent wrote" in out.get("reason", "")) is (kind == "ExecutePython")
