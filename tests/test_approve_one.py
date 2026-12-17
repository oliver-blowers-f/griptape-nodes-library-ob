"""Approving one shot is enough: Provision makes only approved shots, adds later ones on a later run, and the
Supervisor hands on approved shots only; farm chains are queued with one attempt."""

from __future__ import annotations

import json
import sys
from pathlib import Path

from ob_tools.agents import supervise
from ob_tools.core.kickoff import provision as kpv
from tests.test_kickoff import FakeSG, _approved_plan

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))
import farm_flow_report as ffr  # noqa: E402

SHOTS = [{"shot": "demo_001_0010", "scene": "001", "plate": "/w/p.####.exr", "brief": "a"},
         {"shot": "demo_001_0020", "scene": "001", "plate": "/w/q.####.exr", "brief": "b"}]


def test_second_shot_provisioned_once_approved_first_untouched():
    sg = FakeSG()
    plans = {"demo_001_0010": _approved_plan("demo_001_0010")}
    _, first = kpv.provision(sg, "Demo", "CS Studio Template", SHOTS, plans)
    assert "waiting for approval: demo_001_0020 (provisioned on a later run once approved)" in first
    tasks_before = {t["id"]: dict(t) for t in sg.db["Task"]}
    sg.updates.clear()
    plans["demo_001_0020"] = _approved_plan("demo_001_0020")
    _, second = kpv.provision(sg, "Demo", "CS Studio Template", SHOTS, plans)
    assert [s["code"] for s in sg.db["Shot"]] == ["demo_001_0010", "demo_001_0020"]
    shot1 = sg.db["Shot"][0]["id"]
    assert not [u for u in sg.updates if u[0] == "Task" and u[1] in tasks_before]  # 0010's tasks untouched
    assert all(t == tasks_before[t["id"]] for t in sg.db["Task"] if t["entity"]["id"] == shot1)
    assert not any("waiting for approval" in a for a in second)


def test_farm_chain_queued_with_one_attempt(tmp_path, monkeypatch):
    monkeypatch.delenv("FARM_CHAIN_ATTEMPTS", raising=False)
    monkeypatch.setenv("FARMQ", "farmq")
    cmd = supervise.farmq_command(tmp_path / "j.json", {"pool": "gpu", "shot": "s", "show_dir": "/x"})
    assert cmd[cmd.index("--attempts") + 1] == "1" and cmd.index("--attempts") < cmd.index("--")


def test_supervise_routes_only_approved(tmp_path):
    show = tmp_path / "shows" / "t"
    (show / "plans").mkdir(parents=True)
    base = {"tasks": ["denoise", "lens_distortion"], "confidence": "high", "frame_count": 10}
    (show / "plans" / "t_0010.plan.json").write_text(json.dumps({**base, "shot": "t_0010", "approved": True}))
    (show / "plans" / "t_0020.plan.json").write_text(json.dumps({**base, "shot": "t_0020"}))
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "t_0010", "plate": "/p"}, {"shot": "t_0020", "plate": "/q"}]}))
    (show / "flow_config.json").write_text("{}")
    res = supervise.supervise(show, tmp_path, routed_all=False)
    assert [r["shot"] for r in res["routes"]] == ["t_0010"]
    spec = json.loads((show / "supervisor" / "jobs" / "t_0010.json").read_text())
    assert spec["flow"] == str(show / "flow_config.json")


def test_reporter_maps_container_paths_in_show_config(tmp_path, monkeypatch):
    share = tmp_path / "share"
    cfg = tmp_path / "flow_config.json"
    cfg.write_text(json.dumps({"site": "https://x", "script_name": "s", "projects": ["p"],
                               "work_dir": "/mnt/studio/shows/p/runs", "tasks_file": "/config/ob-tools/batch/tasks.json"}))
    monkeypatch.setenv("FARM_PATH_MAP", f"/mnt/studio={share}")
    c = ffr.load_config(cfg)
    assert c.work_dir == f"{share}/shows/p/runs"
    assert c.tasks_file == str(BATCH / "tasks.json")  # the container's copy isn't on this machine


def test_hand_to_supervisor_summary(tmp_path):
    import pytest

    kn = pytest.importorskip("ob_tools.nodes.kickoff")
    (tmp_path / "report.md").write_text("| Shot | Route |\n| t_0010 | farm |\n")
    (tmp_path / "questions.md").write_text("- q?\n")
    res = {"out": str(tmp_path), "routes": [{"shot": "t_0010"}], "orders": [], "submitted": [{"shot": "t_0010", "rc": 0}]}
    text, ok = kn.supervisor_summary(res, True)
    assert ok and "1 approved shot(s) routed, 0 order(s) sent, 1 farm job(s) queued" in text["summary"]
    assert "t_0010 | farm" in text["routes"] and text["questions"] == "- q?\n"
    text, ok = kn.supervisor_summary({**res, "routes": [], "submitted": []}, True)
    assert not ok and "approve at least one shot" in text["summary"]
    text, ok = kn.supervisor_summary({**res, "submitted": [{"shot": "t_0010", "rc": 2, "out": "boom"}]}, True)
    assert not ok and "farmq failed for t_0010: boom" in text["summary"]


def test_rerun_does_not_hand_on_twice(tmp_path, monkeypatch):
    show = tmp_path / "shows" / "t"
    (show / "plans").mkdir(parents=True)
    base = {"tasks": ["denoise", "lens_distortion"], "confidence": "high", "frame_count": 10, "approved": True}
    (show / "plans" / "t_0010.plan.json").write_text(json.dumps({**base, "shot": "t_0010"}))
    (show / "plans" / "t_0020.plan.json").write_text(json.dumps({**base, "shot": "t_0020", "tasks": ["denoise"],
                                                               "missing_workflows": [{"name": "x", "why": "y"}]}))
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "t_0010", "plate": "/p"}, {"shot": "t_0020", "plate": "/q"}]}))
    calls = []

    class P:
        returncode, stdout, stderr = 0, "20261214T000000_abc", ""

    monkeypatch.setattr(supervise.subprocess, "run", lambda cmd, **kw: calls.append(cmd) or P())
    first = supervise.supervise(show, tmp_path, submit=True)
    assert len(calls) == 1 and len(first["orders"]) == 1 and first["skipped"] == []
    again = supervise.supervise(show, tmp_path, submit=True)
    assert len(calls) == 1 and again["orders"] == [] and len(again["skipped"]) == 2
    forced = supervise.supervise(show, tmp_path, submit=True, resubmit=True)
    assert len(calls) == 2 and len(forced["orders"]) == 1
    handed = json.loads((show / "supervisor" / "handed.json").read_text())
    assert set(handed) == {"farm:t_0010", "artist:t_0020:x"}


def test_farm_address_works_from_super_and_progress_names_the_runner(tmp_path):
    import pytest

    kn = pytest.importorskip("ob_tools.nodes.kickoff")
    res = {"out": str(tmp_path), "routes": [{"shot": "a"}], "orders": [], "submitted": [{"shot": "a", "rc": 0}]}
    assert "http://farm:8090" in kn.supervisor_summary(res, True)[0]["summary"]
    assert "on the farm" in kn.runner_text(False, True)  # no bridge is needed, so don't report it as a fault
    assert kn.runner_text(False, False) == "bridge NOT running" and kn.runner_text(True, True) == "bridge running"
