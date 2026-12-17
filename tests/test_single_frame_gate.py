"""A draft workflow's first farm run stops at one frame; the full shot waits for approval in Flow and a budget."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import farm_chain as fc  # noqa: E402
import farm_flow_report as ffr  # noqa: E402
import run_batch as rb  # noqa: E402

from ob_tools.agents import resume  # noqa: E402

FULL = {"task": "gen", "description": "pan up", "paid": True, "flow_task": "Gen",
        "entry": {"label": "Gen (agent draft)", "workflow": "/w/gen-tested.py", "inputs": {}, "publish": {"gen_exr": "End Flow.output_path"}}}
GATE = {**FULL, "gate": "single_frame", "remark": "Single-frame test", "full": FULL,
        "entry": {**FULL["entry"], "workflow": "/w/gen.py", "stop_at": "End Flow.test_frame", "save_locked": "/w/gen-tested.py",
                  "publish": {"gen_test_frame": "End Flow.test_frame"}}}


@pytest.fixture
def show(tmp_path):
    s = tmp_path / "show"
    (s / "supervisor").mkdir(parents=True)
    (s / "flow_config.json").write_text("{}")
    _caps(s, shot=5)
    return s


def _caps(show, project=0, shot=None):
    (show / "project.json").write_text(json.dumps({"spend_cap_project": project, "shots": [{"shot": "sh010", "spend_cap_shot": shot}]}))


def _run(show, tasks, flow_ok=True):
    ran, told = [], []

    def runner(csv_path, runs, tid, tasks_file, extra):
        ran.append((tid, json.loads(Path(tasks_file).read_text())["tasks"][tid]["workflow"]))
        d = runs / f"r{len(list(runs.glob('r*')))}_{tid}"
        d.mkdir(parents=True)
        return 0, [{"task": tid, "status": "ok", "output": f"/{tid}.exr", "log": ""}], d

    def reporter(cfg, shot, entry, flow_task="", remark=""):
        told.append((entry["task"], flow_task, remark, bool(entry.get("tasks_file"))))
        return {"ok": flow_ok}

    spec = {"shot": "sh010", "show_dir": str(show), "plate": "/p.exr", "output_template": "/o/{shot}.exr", "tasks": tasks, "pool": "gpu",
            "flow": str(show / "flow_config.json")}
    return ran, told, fc.run_chain(spec, runner=runner, cost=lambda log: None, reporter=reporter)


def test_the_first_run_stops_at_the_test_frame(show):
    ran, told, rep = _run(show, [{"task": "denoise"}, GATE])
    assert [t for t, _ in ran] == ["denoise", "gen"] and ran[1][1] == "/w/gen.py"
    assert rep["status"] == "waiting_approval" and rep["waiting_on"] == "gen" and rep["flow_task"] == "Gen"
    assert told[1] == ("gen", "Gen", "Single-frame test", True)
    assert rep["resume_spec"]["tasks"] == [FULL]
    assert rep["resume_spec"]["plate"] == "/denoise.exr"  # the shot's plate, not the test frame


@pytest.mark.parametrize("project,shot", [(0, None), ("", 0)])
def test_no_budget_means_no_paid_draft_run(show, project, shot):
    _caps(show, project, shot)
    ran, _, rep = _run(show, [{"task": "denoise"}, GATE])
    assert [t for t, _ in ran] == ["denoise"]
    assert rep["status"] == "over_cap" and "budget" in rep["tasks"][-1]["message"]


def test_a_missing_project_file_also_means_no_paid_draft_run(show):
    (show / "project.json").unlink()
    assert _run(show, [GATE])[0] == []


def _resume(show, answer):
    asked, sent = [], []

    def lookup(shot, look, following, name=""):
        asked.append((shot, look, following, name))
        return {"status": "rev", "approved": False, "path": "", "next_status": None, "busy": False, **answer}

    def submit(cmd):
        sent.append(json.loads(Path(cmd[-1]).read_text()))
        return 0, "ok"

    said = resume.resume_once(show, lookup, submit, exists=lambda p: True)
    return asked, sent, said


def test_only_an_approval_starts_the_full_shot_and_only_once(show):
    _run(show, [{"task": "denoise"}, GATE])
    asked, sent, _ = _resume(show, {})
    assert asked == [("sh010", "gen", "gen", "Gen")] and sent == []
    yes = {"status": "apr", "approved": True, "path": "/gen.exr", "next_status": "apr"}
    _, sent, _ = _resume(show, yes)
    assert sent[0]["tasks"] == [FULL] and sent[0]["plate"] == "/denoise.exr"
    assert _resume(show, yes)[1] == []
    ran, _, rep = _run(show, sent[0]["tasks"])
    assert ran == [("gen", "/w/gen-tested.py")] and rep["status"] == "done"


def test_the_full_shot_still_stops_at_the_cap(show):
    _caps(show, shot=1)
    (show / "runs").mkdir()
    (show / "runs" / "costs.csv").write_text("run,shot,usd\nr,sh010,1.0\n")
    assert _run(show, [FULL])[0] == []


def test_run_batch_passes_the_stop_on(tmp_path):
    f = tmp_path / "tasks.json"
    f.write_text(json.dumps({"tasks": {"gen": GATE["entry"]}}))
    t = rb.load_config(f).tasks["gen"]
    assert t.stop_at == "End Flow.test_frame" and t.save_locked == "/w/gen-tested.py"


def test_flow_report_knows_the_draft_task(tmp_path, monkeypatch):
    tasks = tmp_path / "tasks.json"
    tasks.write_text(json.dumps({"tasks": {"gen": FULL["entry"]}}))
    show = tmp_path / "flow_config.json"
    show.write_text(json.dumps({"tasks_file": "/nowhere.json"}))
    monkeypatch.setattr(ffr.fb, "load_flow_config", lambda p: json.loads(p.read_text()))
    assert ffr.load_config(show, tasks)["tasks_file"] == str(tasks)
    assert ffr.load_config(show)["tasks_file"].endswith("batch/tasks.json")


def test_a_draft_that_would_go_over_the_cap_does_not_start(show):
    _caps(show, shot=1)
    ran, _, rep = _run(show, [{**FULL, "estimate_usd": 1.14}])
    assert ran == [] and "$1.14" in rep["tasks"][-1]["message"]
    assert _run(show, [{**FULL, "estimate_usd": 0.5}])[0]


def test_a_price_that_cant_be_read_counts_as_the_estimate(show):
    def runner(csv_path, runs, tid, tasks_file, extra):
        d = runs / "r_x"
        d.mkdir(parents=True)
        return 0, [{"task": tid, "status": "ok", "output": "/x.exr", "log": "l"}], d

    spec = {"shot": "sh010", "show_dir": str(show), "plate": "/p", "output_template": "/o", "pool": "gpu",
            "tasks": [{**FULL, "estimate_usd": 1.14}]}
    rep = fc.run_chain(spec, runner=runner, cost=lambda log: {"usd": 0.0, "unknown": 1}, reporter=lambda *a, **k: {"ok": True})
    assert rep["tasks"][0]["cost"]["usd"] == 1.14 and fc.spent(show)["sh010"] == 1.14


YES = {"status": "apr", "approved": True, "path": "/gen.exr", "next_status": "apr"}


def test_a_draft_is_resumed_even_if_the_shot_has_another_farm_job(show):
    _run(show, [GATE])
    path = next((show / "supervisor" / "chain").glob("*.json"))
    rep = json.loads(path.read_text())
    rep["resume_spec"]["origin"] = "sh010_gen-draft-v001.json"
    path.write_text(json.dumps(rep))
    (show / "supervisor" / "handed.json").write_text(json.dumps({"farm:sh010": {"spec": "/x/sh010.json"}}))
    assert len(_resume(show, YES)[1]) == 1


def _two_tests(show):
    """The same task tested twice: v001's frame and a newer draft's v002."""
    _run(show, [GATE])
    chain = show / "supervisor" / "chain"
    first = next(chain.glob("*.json"))
    old = json.loads(first.read_text())
    old["tasks"][-1]["output"] = "/work/gen/v001/a.1001.exr"
    old["resume_spec"]["plate"] = "/old.exr"
    first.write_text(json.dumps(old))
    new = json.loads(first.read_text())
    new["tasks"][-1]["output"] = "/work/gen/v002/a.1001.exr"
    new["resume_spec"]["plate"] = "/new.exr"
    (chain / "sh010_99990101T000000.json").write_text(json.dumps(new))


@pytest.mark.parametrize("approved,plates", [("v001", ["/old.exr"]), ("v002", ["/new.exr"]), ("v003", [])])
def test_the_approved_version_picks_which_test_goes_on(show, approved, plates):
    _two_tests(show)
    answer = {**YES, "path": f"/publish/gen/{approved}/a.1001.exr"}
    sent = _resume(show, answer)[1]
    assert [s["plate"] for s in sent] == plates
    assert _resume(show, answer)[1] == []  # and never the other one afterwards


def test_a_draft_test_that_never_reached_flow_holds_and_says_what_to_do(show):
    _run(show, [GATE], flow_ok=False)
    _, sent, said = _resume(show, YES)
    assert sent == [] and "one-frame test" in said[0]


def test_an_agents_step_with_an_unknown_price_does_not_start(show):
    ran, _, rep = _run(show, [{**FULL, "estimate_usd": 0.0, "unpriced": ["HDR"]}])
    assert ran == [] and "HDR" in rep["tasks"][-1]["message"] and "price" in rep["tasks"][-1]["message"]
