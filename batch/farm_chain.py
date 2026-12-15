#!/usr/bin/env python3
"""Run one shot's planned tasks in order on the farm, each through run_batch.py, the way the Flow bridge
runs one Flow task, but with no Flow at all.

    python3 batch/farm_chain.py <show>/supervisor/jobs/<shot>.json [--dry-run]

The job spec is written by ob_tools/agents/supervise.py:

    {"shot": "...", "show_dir": "/mnt/studio/shows/<show>", "plate": "/.../plate.####.exr",
     "colourspace": "auto", "first_frame": 1001, "last_frame": 1024, "pool": "cpu",
     "output_template": "<show>/work/{shot}/{task}/v###/{shot}_{task}.####.exr",
     "tasks": [{"task": "denoise", "description": ""}, ...], "brief": "..."}

For each task, in order, it writes a one-row shots CSV and runs
`run_batch.py shots.csv --tasks-file batch/tasks.json --runs-dir <show>/supervisor/batch_runs/<shot> --tasks <task>`
(flow_bridge.py's run loop), with:

* plate_path: the previous task's output (the spec's plate for the first task). Element tasks (cleanup,
  cleanup_paint, replace) make elements, not plates: the task after one gets the last plate-making task's
  output, as in Flow where those tasks depend on Lens, not on each other.
* comp: upstream_outputs = this chain's element outputs in merge order and plate_path = the first of them,
  as flow_bridge.build_plan does with upstream_elements().
* <task>_output: the spec's output_template (run_batch fills {shot}, {task}, v### and ####).

It stops at the first task that doesn't finish ok and writes <show>/supervisor/chain/<shot>_<stamp>.json
with each task's status, output, log and Griptape Cloud cost (read from the log, when there is any).

Flow (optional): with --flow-config, or "flow" in the spec (supervise.py adds the show's flow_config.json),
each finished task is reported by batch/farm_flow_report.py, which runs flow_bridge.report_job in the Flow
Python ($FLOW_PYTHON, else ~/.csstudio-flow-venv/bin/python): Version, proxy, .nk, publish copy, cost note,
Pending Review (or failed with the log). Only the Mac has that Python and the Flow key; elsewhere, or when
Flow can't be reached, the report says why and the chain carries on (results stay on disk).
Only the standard library (and batch/cloud_cost.py) is needed.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
RUN_BATCH = HERE / "run_batch.py"
TASKS_FILE = HERE / "tasks.json"

# Same as flow_bridge.py (kept here so the farm runner doesn't import the Flow API).
RESULT_COLUMNS = ["shot", "plate_path", "colourspace", "first_frame", "last_frame", "tasks", "task_description", "notes"]
ELEMENT_TASKS = ("cleanup", "cleanup_paint", "replace")  # outputs are element EXRs, in comp merge order
MULTI_INPUT_TASKS = ("comp",)  # take every upstream element output


def safe_name(text: str) -> str:
    import re

    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "shot"


def _int(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return ""


def upstream_elements(outs: list[tuple[str, str]]) -> list[str]:
    """(task, output) pairs -> the element outputs, in merge order (flow_bridge.upstream_elements)."""
    found = [(ELEMENT_TASKS.index(t), o) for t, o in outs if t in ELEMENT_TASKS and o]
    return [o for _, o in sorted(found, key=lambda x: x[0])]


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    columns = list(RESULT_COLUMNS)
    for r in rows:
        for k in r:
            if k not in columns:
                columns.append(k)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        w.writerows(rows)


def task_row(spec: dict[str, Any], task: dict[str, Any], plate: str, elements: list[str]) -> dict[str, str]:
    tid = task["task"]
    return {
        "shot": spec["shot"],
        "plate_path": plate,
        "colourspace": str(spec.get("colourspace") or "").strip() or "auto",
        "first_frame": _int(spec.get("first_frame")),
        "last_frame": _int(spec.get("last_frame")),
        "tasks": tid,
        "task_description": str(task.get("description") or "").strip(),
        "notes": f"farm chain {spec['shot']}",
        "upstream_outputs": ";".join(elements),
        f"{tid}_output": spec["output_template"],
    }


def run_batch(csv_path: Path, runs: Path, tid: str, tasks_file: Path, extra: list[str]) -> tuple[int, list[dict], Path | None]:
    """One run_batch.py call for one task; returns (exit code, results.json rows, run folder)."""
    cmd = [sys.executable, str(RUN_BATCH), str(csv_path), "--tasks-file", str(tasks_file),
           "--runs-dir", str(runs), "--tasks", tid, *extra]
    proc = subprocess.run(cmd)
    run_dirs = sorted(p for p in runs.glob("*") if (p / "results.json").exists()) if runs.exists() else []
    if not run_dirs:
        return proc.returncode, [], None
    return proc.returncode, json.loads((run_dirs[-1] / "results.json").read_text()), run_dirs[-1]


def task_cost(log: str) -> dict[str, Any] | None:
    """Griptape Cloud spend found in the task's log (None when the log has no paid generations)."""
    if not log or not os.path.exists(log):
        return None
    try:
        sys.path.insert(0, str(HERE))
        import cloud_cost

        text = Path(log).read_text(errors="replace")
        if not cloud_cost.generations_in_log(text):
            return None
        c = cloud_cost.job_cost(log)
        return {"usd": c.usd, "credits": c.credits, "unknown": c.unknown, "summary": c.summary()}
    except Exception as e:  # noqa: BLE001 - cost is a report, never a failure
        return {"error": f"{type(e).__name__}: {e}"}


def flow_python() -> str:
    """The Python with shotgun_api3 (and so the Flow key): $FLOW_PYTHON, else the Mac's Flow venv."""
    py = os.environ.get("FLOW_PYTHON") or os.path.expanduser("~/.csstudio-flow-venv/bin/python")
    return py if os.path.isfile(py) and os.access(py, os.X_OK) else ""


def flow_report(flow_config: str, shot: str, entry: dict[str, Any], flow_task: str = "", remark: str = "") -> dict[str, Any]:
    """Report one task to Flow in the Flow Python. Never raises: what went wrong is returned."""
    py = flow_python()
    if not py:
        return {"ok": False, "skipped": "no Flow Python on this machine (Flow reporting runs on the Mac, where the key is)"}
    if not entry.get("run_dir"):
        return {"ok": False, "skipped": "no run folder with results.json to report"}
    cmd = [py, str(HERE / "farm_flow_report.py"), "--config", flow_config, "--shot", shot, "--task", entry["task"],
           "--run-dir", entry["run_dir"], "--csv", entry["csv"]]
    if flow_task:
        cmd += ["--flow-task", flow_task]
    if remark:
        cmd += ["--remark", remark]
    try:
        p = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    except (OSError, subprocess.TimeoutExpired) as e:
        return {"ok": False, "error": f"{type(e).__name__}: {e}"}
    last = (p.stdout.strip().splitlines() or [""])[-1]
    try:
        return json.loads(last)
    except json.JSONDecodeError:
        return {"ok": False, "error": f"exit {p.returncode}: {(p.stdout + p.stderr)[-800:]}"}


def path_map(env: dict | None = None) -> list[tuple[str, str]]:
    """FARM_PATH_MAP="/mnt/studio=/Users/me/CSStudio/share;/a=/b" (set by a farm worker) -> pairs."""
    raw = (env if env is not None else os.environ).get("FARM_PATH_MAP", "")
    pairs = []
    for part in raw.split(";"):
        a, sep, b = part.partition("=")
        if sep and a.strip():
            pairs.append((a.strip().rstrip("/"), os.path.expanduser(b.strip()).rstrip("/")))
    return pairs


def map_paths(value: Any, pairs: list[tuple[str, str]]) -> Any:
    """Studio paths in a spec -> this machine's (whole path prefixes only), as farmq does for workflow jobs."""
    if isinstance(value, str):
        for a, b in pairs:
            if value == a or value.startswith(a + "/"):
                return b + value[len(a):]
        return value
    if isinstance(value, list):
        return [map_paths(v, pairs) for v in value]
    if isinstance(value, dict):
        return {k: map_paths(v, pairs) for k, v in value.items()}
    return value


def run_chain(spec: dict[str, Any], tasks_file: Path = TASKS_FILE, extra: list[str] | None = None,
              runner=run_batch, cost=task_cost, flow_config: str = "", reporter=flow_report) -> dict[str, Any]:
    spec = map_paths(spec, path_map())  # on the Mac GPU worker: /mnt/studio -> the mounted share
    flow_config = map_paths(flow_config, path_map()) or spec.get("flow") or ""
    show = Path(spec["show_dir"])
    shot = spec["shot"]
    runs = show / "supervisor" / "batch_runs" / safe_name(shot)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    work = runs / f"chain_{stamp}"
    work.mkdir(parents=True, exist_ok=True)
    plate = str(spec["plate"])
    done: list[tuple[str, str]] = []  # (task, output) of every task that finished ok
    report: dict[str, Any] = {"shot": shot, "spec": spec, "started": stamp, "tasks": [], "ok": False}
    for i, task in enumerate(spec.get("tasks") or []):
        tid = task["task"]
        elements: list[str] = []
        task_plate = plate
        if tid in MULTI_INPUT_TASKS:
            elements = upstream_elements(done)
            if elements:
                task_plate = elements[0]
        row = task_row(spec, task, task_plate, elements)
        csv_path = work / f"{i + 1:02d}_{safe_name(tid)}.csv"
        write_csv(csv_path, [row])
        started = time.time()
        rc, results, run_dir = runner(csv_path, runs, tid, tasks_file, list(extra or []))
        r = next((x for x in results if x.get("task") == tid), None)
        dry = "--dry-run" in (extra or [])
        if dry and r is None and rc == 0:
            r = {"task": tid, "status": "planned",
                 "message": "dry run: checked and planned; later tasks need this task's output on disk, so the chain stops here"}
        status = (r or {}).get("status") or "failed"
        entry = {
            "task": tid, "status": status, "plate": task_plate, "upstream_outputs": elements,
            "output": (r or {}).get("output") or "", "output_file": (r or {}).get("output_file") or "",
            "files": (r or {}).get("files") or "", "log": (r or {}).get("log") or "",
            "message": (r or {}).get("message") or ("" if r else f"run_batch stopped before running (exit {rc})"),
            "run_dir": str(run_dir or ""), "csv": str(csv_path), "seconds": round(time.time() - started, 1),
            "cost": cost((r or {}).get("log") or ""),
        }
        if flow_config and status in ("ok", "failed"):
            entry["flow"] = reporter(flow_config, shot, entry)
            if not entry["flow"].get("ok"):
                print(f"[{shot}] {tid}: Flow not updated: {entry['flow'].get('error') or entry['flow'].get('skipped')}", flush=True)
        report["tasks"].append(entry)
        if status != "ok":
            report["stopped_at"] = tid
            break
        out = entry["output"] or entry["output_file"]
        done.append((tid, out))
        if tid not in ELEMENT_TASKS and tid not in MULTI_INPUT_TASKS:
            plate = out
    else:
        report["ok"] = bool(report["tasks"])
    report["finished"] = time.strftime("%Y%m%dT%H%M%S")
    out_dir = show / "supervisor" / "chain"
    out_dir.mkdir(parents=True, exist_ok=True)
    path = out_dir / f"{safe_name(shot)}_{stamp}.json"
    n = 1
    while path.exists():
        n += 1
        path = out_dir / f"{safe_name(shot)}_{stamp}_{n}.json"
    path.write_text(json.dumps(report, indent=2, default=str))
    report["report"] = str(path)
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("spec", type=Path, help="job spec JSON from ob_tools.agents.supervise")
    ap.add_argument("--tasks-file", type=Path, default=TASKS_FILE)
    ap.add_argument("--dry-run", action="store_true", help="pass --dry-run to run_batch (runs nothing)")
    ap.add_argument("--flow-config", default="", help="report each task to Flow (default: the spec's 'flow')")
    a = ap.parse_args(argv)
    spec = json.loads(a.spec.read_text())
    rep = run_chain(spec, a.tasks_file, ["--dry-run"] if a.dry_run else [],
                    flow_config="" if a.dry_run else a.flow_config)
    for t in rep["tasks"]:
        print(f"[{rep['shot']}] {t['task']}: {t['status']} {t['output'] or t['message']}")
    print(f"chain {'ok' if rep['ok'] else 'stopped'}: {rep['report']}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
