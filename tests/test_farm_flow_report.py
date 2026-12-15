"""batch/farm_flow_report.py with Flow faked: finds the shot's task and hands it to report_job."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import farm_flow_report as ffr  # noqa: E402
import flow_bridge as fb  # noqa: E402


class FakeSG:
    def __init__(self):
        self.calls = []

    def find_one(self, entity, filters, fields):
        if entity == "Project":
            return {"type": "Project", "id": 355, "name": "pine_agents_test"}
        if entity == "Shot":
            return {"type": "Shot", "id": 9, "code": filters[1][2]}
        return None

    def find(self, entity, filters, fields, **kw):
        return [{"type": "Task", "id": 1, "content": "Denoise", "step.Step.code": ""},
                {"type": "Task", "id": 2, "content": "Cleanup Look", "step.Step.code": ""},
                {"type": "Task", "id": 3, "content": "Cleanup Paint", "step.Step.code": ""}]


def _setup(tmp_path):
    cfg = tmp_path / "flow_config.json"
    cfg.write_text(json.dumps({"site": "https://x", "script_name": "s", "projects": ["pine_agents_test"],
                               "tasks_file": str(BATCH / "tasks.json"), "work_dir": str(tmp_path / "runs")}))
    run = tmp_path / "run"
    run.mkdir()
    (run / "results.json").write_text(json.dumps([{"task": "cleanup", "status": "ok", "output": "/o.####.exr"}]))
    c = tmp_path / "row.csv"
    with c.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=["shot", "plate_path"])
        w.writeheader()
        w.writerow({"shot": "sh", "plate_path": "/p.####.exr"})
    return cfg, run, c


def test_named_flow_task_and_remark(tmp_path, monkeypatch, capsys):
    cfg, run, c = _setup(tmp_path)
    seen = {}

    def fake_report(flow, config, job, results, run_dir):
        seen.update(job=job, results=results, run_dir=run_dir)
        return "done"

    monkeypatch.setattr(fb, "report_job", fake_report)
    rc = ffr.main(["--config", str(cfg), "--shot", "sh", "--task", "cleanup", "--run-dir", str(run), "--csv", str(c),
                   "--flow-task", "Cleanup Paint", "--remark", "FLUX cleanup (pre-switch) test run"], sg=FakeSG())
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 0 and out["ok"] and out["flow_task_id"] == 3 and out["outcome"] == "done"
    job = seen["job"]
    assert job.batch_task == "cleanup" and job.flow_task_name == "Cleanup Paint" and job.project["id"] == 355
    assert job.remarks == "FLUX cleanup (pre-switch) test run" and job.row["plate_path"] == "/p.####.exr"


def test_maps_batch_task_to_flow_task(tmp_path, monkeypatch, capsys):
    cfg, run, c = _setup(tmp_path)
    monkeypatch.setattr(fb, "report_job", lambda flow, config, job, results, run_dir: "done")
    ffr.main(["--config", str(cfg), "--shot", "sh", "--task", "cleanup_look", "--run-dir", str(run), "--csv", str(c)],
             sg=FakeSG())
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert out["flow_task_id"] == 2


def test_missing_task_reports_error(tmp_path, capsys):
    cfg, run, c = _setup(tmp_path)
    rc = ffr.main(["--config", str(cfg), "--shot", "sh", "--task", "comp", "--run-dir", str(run), "--csv", str(c)],
                  sg=FakeSG())
    out = json.loads(capsys.readouterr().out.strip().splitlines()[-1])
    assert rc == 1 and out["ok"] is False and "no Flow task" in out["error"]
