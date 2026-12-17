#!/usr/bin/env python3
"""Report one finished farm-chain task to Flow with the bridge's own report_job: review Version
(Path to Frames, proxy movie, .nk pick-up script), publish copy, cost note, task -> Pending Review
(or failed, with the log), CS Output.

Runs in the Python that has shotgun_api3 and the Flow key (the Mac's ~/.csstudio-flow-venv);
batch/farm_chain.py calls it after each task when the job names a Flow config.

    farm_flow_report.py --config <show>/flow_config.json --shot SHOT --task TASK \
        --run-dir <run_batch run folder> --csv <the task's one-row CSV> [--flow-task "Cleanup Paint"] \
        [--remark TEXT] [--dry-run]

Prints one JSON line: {"ok": true, "outcome": "done"|"failed", "flow_task_id": ...} or {"ok": false, "error": ...}.
"""

from __future__ import annotations

import argparse
import csv
import json
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

import flow_bridge as fb  # noqa: E402


def load_config(path: Path, tasks_file: Path | None = None) -> fb.FlowConfig:
    """The show's Flow config, its studio paths mapped for this machine (FARM_PATH_MAP, set by the farm
    worker), and tasks.json from this checkout when the config's own copy isn't here (a container path).
    tasks_file: the job's own, when it runs a workflow draft that tasks.json doesn't know."""
    import os
    import tempfile

    raw = json.loads(path.read_text())
    pairs = []
    for part in os.environ.get("FARM_PATH_MAP", "").split(";"):
        a, sep, b = part.partition("=")
        if sep and a.strip():
            pairs.append((a.strip().rstrip("/"), os.path.expanduser(b.strip()).rstrip("/")))

    def m(v: Any) -> Any:
        if isinstance(v, str):
            for a, b in pairs:
                if v == a or v.startswith(a + "/"):
                    return b + v[len(a):]
        return v

    raw = {k: m(v) for k, v in raw.items()}
    tf = os.path.expanduser(str(raw.get("tasks_file") or "tasks.json"))
    if not os.path.isabs(tf) or not os.path.isfile(tf):
        raw["tasks_file"] = str(HERE / "tasks.json")
    if tasks_file:
        raw["tasks_file"] = str(tasks_file)
    with tempfile.NamedTemporaryFile("w", suffix=".json", delete=False) as f:
        json.dump(raw, f)
    try:
        return fb.load_flow_config(Path(f.name))
    finally:
        os.unlink(f.name)


def find_task(flow: fb.Flow, config: Any, shot: dict[str, Any], batch_task: str, name: str = "") -> dict[str, Any]:
    rows = flow.sg.find("Task", [["entity", "is", {"type": "Shot", "id": shot["id"]}]],
                        ["content", "step.Step.code", "sg_status_list"])
    for t in rows:
        if name and (t.get("content") or "").strip().lower() == name.strip().lower():
            return t
        if not name and fb.map_task(t, flow.cfg, config) == batch_task:
            return t
    raise fb.BridgeError(f"{shot.get('code')}: no Flow task for {name or batch_task}")


def report(flow: fb.Flow, shot_code: str, batch_task: str, run_dir: Path, row: dict[str, str],
           flow_task: str = "", remark: str = "") -> dict[str, Any]:
    cfg = flow.cfg
    config = fb.batch_config(cfg)
    if not cfg.projects:
        raise fb.BridgeError("the Flow config names no project")
    project = flow.sg.find_one("Project", [["name", "is", cfg.projects[0]]], ["name"])
    if not project:
        raise fb.BridgeError(f"Flow project {cfg.projects[0]!r} not found")
    shot = flow.sg.find_one("Shot", [["project", "is", {"type": "Project", "id": project["id"]}],
                                     ["code", "is", shot_code]], ["code"])
    if not shot:
        raise fb.BridgeError(f"shot {shot_code} not found in {project['name']}")
    task = find_task(flow, config, shot, batch_task, flow_task)
    job = fb.Job(task["id"], task.get("content") or "", batch_task, shot_code, {"type": "Shot", "id": shot["id"]},
                 {"type": "Project", "id": project["id"], "name": project.get("name")}, row, remark)
    results = json.loads((run_dir / "results.json").read_text())
    outcome = fb.report_job(flow, config, job, results, run_dir)
    return {"ok": True, "outcome": outcome, "flow_task_id": task["id"], "flow_task": task.get("content"),
            "warnings": flow.warnings, "proxy_problem": flow.last_proxy_problem}


def main(argv: list[str] | None = None, sg: Any = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", type=Path, required=True)
    ap.add_argument("--shot", required=True)
    ap.add_argument("--task", required=True, help="batch task id (tasks.json)")
    ap.add_argument("--run-dir", type=Path, required=True)
    ap.add_argument("--csv", type=Path, required=True)
    ap.add_argument("--flow-task", default="", help="Flow task name, when it isn't the batch task's own")
    ap.add_argument("--tasks-file", type=Path, default=None, help="this job's tasks.json, when it has its own")
    ap.add_argument("--remark", default="")
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args(argv)
    try:
        with a.csv.open(newline="") as f:
            row = next(csv.DictReader(f))
        cfg = load_config(a.config, a.tasks_file)
        flow = fb.Flow(sg if sg is not None else fb.connect(cfg), cfg, dry_run=a.dry_run)
        out = report(flow, a.shot, a.task, a.run_dir, row, a.flow_task, a.remark)
    except Exception as e:  # noqa: BLE001 - the caller logs it and carries on
        out = {"ok": False, "error": f"{type(e).__name__}: {e}"}
    print(json.dumps(out, default=str))
    return 0 if out.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
