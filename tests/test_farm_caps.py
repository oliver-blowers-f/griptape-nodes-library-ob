"""Spend caps on the farm: a paid step doesn't start once the show's or the shot's cap is reached."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import farm_chain as fc  # noqa: E402
import flow_bridge as fb  # noqa: E402

TASKS = ["denoise", "cleanup_look", "cleanup_paint", "comp"]
LEDGER = "time,run,project,shot,flow_task_id,task,status,seconds,generations,credits,usd,models,log\n"


@pytest.fixture
def show(tmp_path):
    s = tmp_path / "show"
    (s / "supervisor").mkdir(parents=True)
    return s


def _caps(show, project=0, shot=None):
    (show / "project.json").write_text(json.dumps({"spend_cap_project": project,
                                                   "shots": [{"shot": "sh010", "spend_cap_shot": shot}, {"shot": "sh020"}]}))


def _run(show, tasks=TASKS, usd=0.13, shot="sh010", **kw):
    ran, n = [], len(list((show / "supervisor").glob("**/r*")))

    def runner(csv_path, runs, tid, tasks_file, extra):
        ran.append(tid)
        d = runs / f"r{n}_{len(ran)}_{tid}"
        d.mkdir(parents=True)
        return 0, [{"task": tid, "status": "ok", "output": f"/{tid}.exr", "log": tid}], d

    spec = {"shot": shot, "show_dir": str(show), "plate": "/p.exr", "output_template": "/o/{shot}.exr",
            "tasks": [{"task": t} for t in tasks]}
    rep = fc.run_chain(spec, runner=runner, cost=lambda log: {"usd": usd} if log in fc.PAID_TASKS else None, **kw)
    return ran, rep


def test_paid_tasks_match_the_bridge():
    assert set(fc.PAID_TASKS) == set(fb.CLOUD_TASKS)


def test_blank_caps_mean_no_limit(show):
    assert _run(show)[0] == TASKS  # no project.json
    _caps(show)
    assert _run(show, usd=500)[0] == TASKS


def test_shot_cap_stops_before_the_next_paid_step(show):
    _caps(show, shot=0.10)
    ran, rep = _run(show)
    assert ran == ["denoise", "cleanup_look"]
    assert rep["status"] == "over_cap" and rep["ok"] is False and rep["stopped_at"] == "cleanup_paint"
    last = rep["tasks"][-1]
    assert last["status"] == "over_cap" and "shot" in last["message"] and "$0.10" in last["message"] and "$0.13" in last["message"]


def test_free_steps_run_even_over_the_cap(show):
    _caps(show, shot=0.10)
    _run(show)
    assert _run(show, ["denoise", "lens_distortion", "comp"])[0] == ["denoise", "lens_distortion", "comp"]


def test_project_cap_counts_other_shots(show):
    _caps(show, project=0.25)
    assert _run(show, shot="sh020")[0] == TASKS  # $0.26, the second step began under the cap
    ran, rep = _run(show)
    assert ran == ["denoise"] and "project" in rep["tasks"][-1]["message"]


def test_shot_cap_ignores_other_shots(show):
    _caps(show, shot=0.20)
    _run(show, shot="sh020")
    assert _run(show)[0] == TASKS


def test_ledger_and_chain_reports_are_not_counted_twice(show):
    _run(show, ["cleanup_look"], usd=0.134)
    run = next((show / "supervisor/batch_runs/sh010").glob("r*")).name
    (show / "runs").mkdir()
    (show / "runs/costs.csv").write_text(LEDGER + f"t,{run},p,sh010,9,cleanup_look,ok,1,1,0,0.13,m,l\n"
                                         "t,made_by_the_bridge,p,sh010,9,cleanup,ok,1,1,0,1.00,m,l\n")
    assert fc.spent(show)["sh010"] == pytest.approx(1.134)


def test_crashed_run_still_counts(show):  # no chain report, but its progress file has the cost
    p = show / "supervisor/progress"
    p.mkdir()
    (p / "sh010.json").write_text(json.dumps({"shot": "sh010", "tasks": [{"task": "cleanup_look", "run": "r9", "cost": 0.4}]}))
    assert fc.spent(show)["sh010"] == pytest.approx(0.4)


def test_progress_and_report_of_one_run_count_once(show):
    _run(show, ["cleanup_look"], progress=show / "supervisor/progress/sh010.json")
    assert fc.spent(show)["sh010"] == pytest.approx(0.13)


def test_cap_raised_while_running_is_used(show):
    _caps(show, shot=0.10)
    real = fc.over_cap

    def raised(*a, **k):
        _caps(show, shot=5)
        return real(*a, **k)

    fc.over_cap, keep = raised, real
    try:
        assert _run(show)[0] == TASKS
    finally:
        fc.over_cap = keep


def test_unreadable_caps_stop_paid_steps(show):  # can't tell whether there is a limit: don't spend
    (show / "project.json").write_text("{half")
    ran, rep = _run(show)
    assert ran == ["denoise"] and "project.json" in rep["tasks"][-1]["message"]


def test_cap_stop_is_reported_to_flow_as_failed_with_the_reason(show):
    _caps(show, shot=0.10)
    (show / "flow.json").write_text(json.dumps({"autopilot_wait": []}))
    sent = []

    def reporter(cfg, shot, entry):
        sent.append((entry["task"], json.loads((Path(entry["run_dir"]) / "results.json").read_text()) if
                     (Path(entry["run_dir"]) / "results.json").exists() else None, Path(entry["csv"]).is_file()))
        return {"ok": True}

    _run(show, flow_config=str(show / "flow.json"), reporter=reporter)
    task, results, has_csv = sent[-1]
    assert task == "cleanup_paint" and has_csv
    assert results[0]["status"] == "failed" and "spend cap" in results[0]["message"]


def test_farm_page_shows_the_cap_stop(show):
    import importlib.util

    _s = importlib.util.spec_from_file_location("farmq_caps", BATCH.parent / "studio-sim/farmq/farmq.py")
    farmq = importlib.util.module_from_spec(_s)
    _s.loader.exec_module(farmq)
    _caps(show, shot=0.10)
    jobs = show / "supervisor/jobs"
    jobs.mkdir()
    (jobs / "sh010.json").write_text(json.dumps({"shot": "sh010"}))
    _run(show, progress=show / "supervisor/progress/sh010.json")
    p = farmq.progress({"argv": ["py", "/x/farm_chain.py", str(jobs / "sh010.json")], "state": "failed"})
    assert p["status"] == "over_cap" and p["failed"] == "cleanup_paint" and p["done"] == 2


def test_changed_cap_is_taken_for_a_shot_already_in_the_show(tmp_path):
    from ob_tools.core.kickoff import ingest as ki
    from ob_tools.core.kickoff.shots import ShotRow
    from ob_tools.core.kickoff.workdir import Workdir

    wd = Workdir.at(tmp_path)
    wd.update_project(shots=[{"shot": "a", "brief": "b", "spend_cap_shot": 1.0}, {"shot": "b", "spend_cap_shot": 2.0},
                             {"shot": "c", "spend_cap_shot": 3.0}])

    def row(shot, cap):
        return ShotRow(row=2, shot=shot, plate_path="/p", brief="b", spend_cap_shot=cap, shot_source="existing")

    notes = ki.update_caps(wd, [row("a", 5.0), row("b", None), row("c", 0.0)])
    caps = {s["shot"]: s["spend_cap_shot"] for s in wd.read_project()["shots"]}
    assert caps == {"a": 5.0, "b": 2.0, "c": 0.0}  # a blank never drops a limit; 0 does
    assert len(notes) == 2 and "$5.00" in notes[0] and "no limit" in notes[1]
    assert ki.update_caps(wd, [row("a", 5.0)]) == []
