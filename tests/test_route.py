"""Routing + supervisor pass (pure Python, no Ollama, no farm)."""

import json
from pathlib import Path

from ob_tools.agents import route, supervise


def plan(shot, tasks, conf="medium", missing=None, questions=None, **kw):
    return {"shot": shot, "tasks": tasks, "confidence": conf, "missing_workflows": missing or [],
            "questions": questions or [], **kw}


def test_farm_when_all_workflows_exist():
    r = route.route_plan(plan("s10", ["denoise", "lens_distortion", "cleanup", "comp"]))
    assert r.route == "farm" and r.pool == "gpu"


def test_cpu_pool_only_for_cpu_tasks():
    assert route.route_plan(plan("s", ["lens_distortion", "comp"])).pool == "cpu"


def test_missing_workflow_goes_to_artist_and_questions_dont_hold():
    r = route.route_plan(plan("s", ["denoise"], missing=[{"name": "static_conversion"}], questions=["zoom?"]))
    assert r.route == "artist" and "static_conversion" in r.reasons[0] and r.questions == ["zoom?"]


def test_low_confidence_goes_to_supe_even_with_missing():
    assert route.route_plan(plan("s", ["denoise"], conf="low", missing=[{"name": "x"}])).route == "supe"


def test_no_tasks_goes_to_supe():
    assert route.route_plan(plan("s", [])).route == "supe"


def test_weak_history_sends_to_artist_but_few_runs_dont_count():
    weak = {"cleanup": {"done": 1, "failed": 3}}
    assert route.route_plan(plan("s", ["cleanup"]), weak).route == "artist"
    few = {"cleanup": {"done": 0, "failed": 2}}
    assert route.route_plan(plan("s", ["cleanup"]), few).route == "farm"


def test_task_description_maps_object_lines():
    p = plan("s", ["cleanup", "replace_look"], cleanup=["buoys: orange buoy"], replace=["beetle: emerald"])
    assert route.task_description(p, "cleanup_paint") == "buoys: orange buoy"
    assert route.task_description(p, "replace") == "beetle: emerald"
    assert route.task_description(p, "denoise") == ""


def make_show(tmp: Path) -> Path:
    show = tmp / "shows" / "t"
    (show / "plans").mkdir(parents=True)
    shots = []
    for shot, p in {
        "t_0010": plan("t_0010", ["denoise"], missing=[{"name": "genai_shot_replace", "why": "new shot"}]),
        "t_0020": plan("t_0020", ["denoise", "cleanup", "comp"], cleanup=["buoys: orange buoy"], approved=True),
        "t_0030": plan("t_0030", ["denoise"], conf="low", questions=["what?"]),
    }.items():
        (show / "plans" / f"{shot}.plan.json").write_text(json.dumps(p))
        shots.append({"shot": shot, "plate": f"/p/{shot}.####.exr", "brief": "b", "spend_cap_shot": 5})
    (show / "project.json").write_text(json.dumps({"project_name": "t", "shots": shots}))
    return show


def test_supervise_dry_all(tmp_path):
    show = make_show(tmp_path)
    res = supervise.supervise(show, tmp_path, routed_all=True)
    got = {r["shot"]: r["route"] for r in res["routes"]}
    assert got == {"t_0010": "artist", "t_0020": "farm", "t_0030": "supe"}
    spec = json.loads((show / "supervisor" / "jobs" / "t_0020.json").read_text())
    # cleanup runs as Cleanup Look -> Cleanup Paint (Nano Banana + LTX), as Flow gets it from Kickoff
    assert [t["task"] for t in spec["tasks"]] == ["denoise", "cleanup_look", "cleanup_paint", "comp"]
    assert spec["tasks"][1]["description"].startswith("buoys: orange buoy | remove the orange buoy")
    assert spec["tasks"][2]["description"] == spec["tasks"][1]["description"]
    assert spec["output_template"].startswith(str(show) + "/work/")
    art = list((tmp_path / "_agents" / "inbox" / "artist" / "pending").glob("*.json"))
    hum = list((tmp_path / "_agents" / "inbox" / "human" / "pending").glob("*.json"))
    assert len(art) == 1 and len(hum) == 1
    body = json.loads(art[0].read_text())
    assert "genai_shot_replace" in json.dumps(body) and "5" in json.dumps(body)
    assert (show / "supervisor" / "questions.md").is_file() and res["submitted"] == []


def test_supervise_only_approved_and_never_overwrites(tmp_path):
    show = make_show(tmp_path)
    res = supervise.supervise(show, tmp_path)
    assert [r["shot"] for r in res["routes"]] == ["t_0020"]
    supervise.supervise(show, tmp_path)
    assert len(list((show / "supervisor").glob("routes*.json"))) == 2
    assert len(list((show / "supervisor" / "jobs").glob("t_0020*.json"))) == 2


def test_farmq_command(tmp_path):
    cmd = supervise.farmq_command(tmp_path / "j.json", {"pool": "gpu", "shot": "s", "show_dir": "/x"})
    assert cmd[1:5] == ["submit", "--pool", "gpu", "--name"] and cmd[-1].endswith("j.json")
