"""One new GenAI shot from its approved plan to QC, with everything that costs money or needs a service replaced."""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import numpy as np

from ob_tools.agents import build_workflow as bw
from ob_tools.agents import comp, orders, qc as agent_qc, resume, revise, supervise
from ob_tools.core import finish, qc
from tests.test_build_workflow import _priced
from tests.test_comp import _plate, _write
from tests.test_qc import Flow, _frame

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import farm_chain as fc  # noqa: E402

W, H = 320, 180


def _next(root, kind):
    (path,) = orders.inbox(root, "artist", "pending").glob("*.json")
    order = json.loads(path.read_text())
    assert order["kind"] == kind
    path.unlink()
    return order


def test_a_new_genai_shot_goes_from_plan_to_qc_with_one_version_per_run(tmp_path, monkeypatch):
    monkeypatch.setenv("CSSTUDIO_ROOT", str(tmp_path))
    show = tmp_path / "shows" / "s"
    plate = _plate(show, "q_0010", frames=10, grain=0.06)
    (show / "project.json").write_text(json.dumps({"shots": [{"shot": "q_0010", "plate": plate, "brief": "pan up", "spend_cap_shot": 5.0, "first_frame": 1001, "last_frame": 1010}]}))
    (show / "flow_config.json").write_text(json.dumps({"projects": ["P"], "autopilot_wait": []}))
    (show / "plans").mkdir()
    (show / "plans" / "q_0010.plan.json").write_text(json.dumps({
        "shot": "q_0010", "approved": True, "confidence": "high", "tasks": ["denoise", "lens_distortion"], "delivery": {"width": W, "height": H},
        "missing_workflows": [{"name": "genai_full_shot", "why": "new move"}]}))
    versions, sent = [], []

    def runner(csv_path, runs, tid, *a):
        import csv

        row = next(csv.DictReader(open(csv_path, newline="")))
        out = show / "work" / "q_0010" / tid / "v009" / f"q_0010_{tid}.####.exr"
        frames = range(1001, 1011)
        if tid == "comp":  # the finishing step for real, without the paid HDR
            given = sent[-1]["tasks"][0]["entry"]["inputs"]["Start Flow"]
            size = tuple(int(x) for x in given["delivery_size"].split("x"))
            finish.run(row["plate_path"], [], str(out), given["grain"], plate=given["grain_plate"], clean=given["grain_clean"], size=size, comp=True)
        else:
            for n in frames:
                if tid == "denoise":
                    _write(Path(str(out).replace("####", str(n))), np.repeat(np.linspace(0.05, 0.8, W, dtype=np.float32)[None, :, None], H, 0).repeat(3, 2))
                else:
                    _frame(Path(str(out).replace("####", str(n))), np.linspace(0.1, 0.5, 160, dtype=np.float32)[None, :, None].repeat(90, 0).repeat(3, 2) * (1 + (n - 1000) / 100))
        return 0, [{"task": tid, "status": "ok", "output": str(out)}], Path(runs)

    def reporter(cfg, shot, entry, **told):
        versions.append((entry["task"], told.get("remark", "")))
        return {"ok": True, "flow_task_id": 1}

    def farm(spec):
        return fc.run_chain(spec, runner=runner, cost=lambda log: None, flow_config=str(show / "flow_config.json"), reporter=reporter)

    # plan -> the builder, which queues the whole shot
    supervise.supervise(show, tmp_path)
    order = _next(tmp_path, "build_task")
    assert order["body"]["frames"] == 10 and order["body"]["plan_tasks"] == ["denoise"]
    engine = _priced()
    monkeypatch.setattr(bw.draft, "read", lambda p, real=bw.draft.read: engine.graph if "genai_full_shot" in str(p) else real(p))
    got = bw.build_order(order, tmp_path, engine=engine, submit=lambda spec, path: sent.append(spec) or "j")
    assert got["farmq"] == "j"
    rep = farm(sent[-1])
    assert rep["status"] == "waiting_approval" and [v[0] for v in versions] == ["denoise", "genai_full_shot"]
    assert "PROXY" in versions[1][1] and re.search(r"about \$\d", versions[1][1])
    # approved in Flow -> comp
    picture = rep["tasks"][-1]["output"]
    resume.resume_once(show, lambda *a: {"status": "apr", "approved": True, "path": picture, "next_status": "wtg", "busy": False})
    monkeypatch.setattr(revise, "make_hdr_clips", lambda pattern, plan, folder, fps: [folder / f"clip_{i + 1}.mp4" for i in range(len(plan["parts"]))])
    assert comp.comp_order(_next(tmp_path, "comp_task"), tmp_path, lambda spec, path: sent.append(spec) or "j")["farmq"] == "j"
    rep = farm(sent[-1])
    assert rep["status"] == "done" and [v[0] for v in versions] == ["denoise", "genai_full_shot", "comp"] and "own plate" in versions[2][1]
    # approved -> QC
    sg = Flow(rep["tasks"][-1]["output"])
    for t in (sg.comp, sg.task):
        t["entity"]["name"] = "q_0010"
    agent_qc.poll(show, tmp_path, sg)
    order = _next(tmp_path, "qc_task")
    assert order["body"]["length"] == 10 and order["body"]["size"] == [W, H]
    q = agent_qc.qc_order(order, tmp_path, ask=lambda *a: {"faults": []})["qc"]
    assert q["passed"], [r for r in q["checks"] if r["ok"] is False]
    assert next(r for r in q["checks"] if r["name"] == "Grain")["ok"] and qc.ACESCG
