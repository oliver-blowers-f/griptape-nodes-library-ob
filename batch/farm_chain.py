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
  output, as in Flow where those tasks depend on Lens, not on each other. An agent-built task after one gets the
  element EXR itself, whose RGB is the whole picture with the elements in it. Compositing is never before it.
* comp: upstream_outputs = this chain's element outputs in merge order and plate_path = the first of them,
  as flow_bridge.build_plan does with upstream_elements().
* <task>_output: the spec's output_template (run_batch fills {shot}, {task}, v### and ####).

When a task doesn't finish ok, the tasks that need its result are "blocked" (not run, nothing spent) and the others still
run; comp and agent-built tasks need every task before them. At the end it writes <show>/supervisor/chain/<shot>_<stamp>.json
with each task's status, output, log and Griptape Cloud cost (read from the log, when there is any).

A task with "then_comp" made the whole picture: the chain ends there with status "waiting_approval" (or "to_comp" when its
workflow is a promoted one) and `ob_tools.agents.supervise <show> --resume` starts the comp.

It also stops after a look that needs a person's approval (the Flow config's "autopilot_wait", empty by
default), when there are tasks left to run: the report then says "waiting_approval" and holds the rest
of the job. `ob_tools.agents.supervise <show> --resume` queues that once the look is approved in Flow. Cleanup
Look doesn't wait, and with no Flow config nothing does (there is nowhere to approve it).

Before each paid step it checks the show's spend caps in <show>/project.json: spend_cap_project (Kickoff
Project) and the shot's spend_cap_shot ("Cap $" in the shot list). Blank or 0 means no limit. Once what was
spent reaches a cap the chain stops there with status "over_cap"; free steps never stop. A step that starts
under the cap may end over it, because its price is only known afterwards.

A workflow draft built by the Artist agent (ob_tools/agents/draft.py) brings its own settings in the task's
"entry" and runs in two steps. "gate": "single_frame" makes only its test frame, reports that to Flow and stops
with "waiting_approval"; the task's "full" version (the whole shot, reusing the approved frame) is queued by
--resume once that task is approved. Paid drafts never run without a budget: here a blank cap means no.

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


# what each task works on (Kickoff's FLOW_TASKS); a task that isn't here (comp, agent-built ones) needs all before it
NEEDS = {"denoise": (), "lens_distortion": ("denoise",), **{t: ("lens_distortion",) for t in ("cleanup", "cleanup_look", "replace_look", "key", "roto")},
         "cleanup_paint": ("cleanup_look",), "replace": ("replace_look",)}
PAID_TASKS = ("cleanup", "cleanup_look", "cleanup_paint", "replace_look", "replace")  # flow_bridge.CLOUD_TASKS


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


def blocker(tid: str, failed: list[str], new: bool = False) -> str:
    """The failed task that `tid` can't do without, or ''."""
    needs = failed if new or tid not in NEEDS else NEEDS[tid]
    return next((t for t in needs if t in failed), "") or next((b for t in needs if t in NEEDS and (b := blocker(t, failed))), "")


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
    before = set(runs.glob("*"))
    proc = subprocess.run(cmd)
    # only a folder this call made: a resumed or repeated shot numbers its steps from 01 again, so by name an older
    # 03_<task> would win and its old result be reported as this one's
    run_dirs = sorted(p for p in runs.glob("*") if p not in before and (p / "results.json").exists())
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
    if entry.get("tasks_file"):
        cmd += ["--tasks-file", entry["tasks_file"]]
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


def progress_path(spec_path: Path, spec: dict[str, Any]) -> Path:
    """<show>/supervisor/progress/<job spec name>.json, beside the spec's own jobs/ folder (farmq reads it)."""
    return Path(spec_path).parent.parent / "progress" / f"{Path(spec_path).stem}.json"


class Progress:
    """How far the chain is, for the farm page. Written as each task starts and ends; never fails the chain."""

    def __init__(self, path: Path | None, shot: str, tasks: list[dict[str, Any]]) -> None:
        self.path = path
        self.data: dict[str, Any] = {"shot": shot, "status": "running",
                                     "tasks": [{"task": t["task"], "status": "waiting"} for t in tasks]}

    def task(self, i: int, **info: Any) -> None:
        self.data["tasks"][i].update(info)
        self.save()

    def save(self, status: str = "running") -> None:
        if not self.path:
            return
        self.data.update(status=status, updated=time.time())
        back = [(b, a) for a, b in path_map()]  # this worker's paths -> studio paths, which the page can read
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(f".{self.path.name}.{os.getpid()}.tmp")
            tmp.write_text(json.dumps(map_paths(self.data, back), indent=2, default=str))
            os.replace(tmp, self.path)
        except OSError as e:
            print(f"progress not written: {e}", flush=True)


def spent(show: Path, now: dict[str, Any] | None = None) -> dict[str, float]:
    """USD spent per shot on this show. Each run counts once, though it can be in the Flow reports' ledger, a
    chain report and a progress file (the only one left by a chain that crashed). `now` = the running chain."""
    runs: dict[tuple[str, str], float] = {}

    def add(shot: str, run: str, usd: Any) -> None:
        try:
            if run and usd:
                runs[(shot, run)] = float(usd)
        except (TypeError, ValueError):
            pass

    try:
        with (show / "runs" / "costs.csv").open(newline="") as f:
            for r in csv.DictReader(f):
                add(r.get("shot") or "", r.get("run") or "", r.get("usd"))
    except OSError:
        pass
    reports = []
    for folder in ("progress", "chain"):
        for path in sorted((show / "supervisor" / folder).glob("*.json")):
            try:
                reports.append(json.loads(path.read_text()))
            except (OSError, ValueError):
                continue
    for rep in [*reports, *([now] if now else [])]:
        for t in rep.get("tasks") or []:
            cost = t.get("cost")
            # <run folder>/logs/<task>.log
            run = t.get("run") or Path(t.get("run_dir") or "").name or Path(t.get("log") or "").parent.parent.name
            add(rep.get("shot") or "", run, cost.get("usd") if isinstance(cost, dict) else cost)
    out: dict[str, float] = {}
    for (shot, _), usd in runs.items():
        out[shot] = out.get(shot, 0.0) + usd
    return out


def over_cap(show: Path, shot: str, tid: str, now: dict[str, Any] | None = None, draft: bool = False,
             planned: float = 0.0, paid: bool = False) -> str:
    """Why a paid step must not start because a spend cap is reached; '' when it may. The caps are read every
    time, so a change counts for a chain that is already running. A paid `draft` also needs a budget to be set,
    and its estimate (`planned`) must fit in what is left."""
    if tid not in PAID_TASKS and not draft and not paid:
        return ""
    try:
        project = json.loads((show / "project.json").read_text())
        cap = float(project.get("spend_cap_project") or 0)
        mine = next((s for s in project.get("shots") or [] if s.get("shot") == shot), {})
        shot_cap = float(mine.get("spend_cap_shot") or 0)
    except FileNotFoundError:
        return "no budget is set, and an agent-built workflow needs one" if draft else ""
    except (OSError, ValueError, TypeError, AttributeError) as e:
        return f"the spend caps can't be read from {show / 'project.json'}, so no paid step was started ({e})"
    if not cap and not shot_cap:
        return "no budget is set, and an agent-built workflow needs one" if draft else ""
    so_far = spent(show, now)
    if cap and sum(so_far.values()) >= cap:
        return f"project spend cap ${cap:.2f} reached (${sum(so_far.values()):.2f} spent)"
    if shot_cap and so_far.get(shot, 0.0) >= shot_cap:
        return f"shot spend cap ${shot_cap:.2f} reached (${so_far.get(shot, 0.0):.2f} spent)"
    for what, limit, used in (("project", cap, sum(so_far.values())), ("shot", shot_cap, so_far.get(shot, 0.0))):
        if limit and used + planned > limit:
            return f"this step is estimated at ${planned:.2f}, over what is left of the {what} spend cap ${limit:.2f} (${used:.2f} spent)"
    return ""


def wait_tasks(flow_config: str) -> list[str]:
    """Batch tasks that need a person's approval in Flow before the next one, as in the bridge."""
    if not flow_config:
        return []
    try:
        return list(json.loads(Path(flow_config).read_text()).get("autopilot_wait", []))
    except (OSError, ValueError):
        return []


def draft_tasks_file(path: Path, base: Path, tid: str, entry: dict[str, Any]) -> Path:
    """tasks.json plus a draft's own entry, for this run only. Written here because a worker's paths are its own."""
    data = json.loads(Path(base).read_text())
    for t in data["tasks"].values():
        if t.get("workflow"):
            t["workflow"] = str((Path(base).parent / os.path.expanduser(t["workflow"])).resolve())
    data["tasks"][tid] = entry
    path.write_text(json.dumps(data, indent=2))
    return path


def run_chain(spec: dict[str, Any], tasks_file: Path = TASKS_FILE, extra: list[str] | None = None,
              runner=run_batch, cost=task_cost, flow_config: str = "", reporter=flow_report,
              progress: Path | None = None) -> dict[str, Any]:
    studio_spec = spec  # its paths work on every studio machine
    spec = map_paths(spec, path_map())  # on the Mac GPU worker: /mnt/studio -> the mounted share
    flow_config = map_paths(flow_config, path_map()) or spec.get("flow") or ""
    waits = wait_tasks(flow_config)
    show = Path(spec["show_dir"])
    shot = spec["shot"]
    runs = show / "supervisor" / "batch_runs" / safe_name(shot)
    stamp = time.strftime("%Y%m%dT%H%M%S")
    work = runs / f"chain_{stamp}"
    work.mkdir(parents=True, exist_ok=True)
    plate = str(spec["plate"])
    # (task, output) of every task that finished ok, starting with those from before an approval stop
    done: list[tuple[str, str]] = [(t, o) for t, o in spec.get("done") or []]
    report: dict[str, Any] = {"shot": shot, "spec": spec, "started": stamp, "tasks": [], "ok": False,
                              "path_map": [list(p) for p in path_map()]}
    tasks = spec.get("tasks") or []
    prog = Progress(progress, shot, tasks)
    failed: list[str] = list(spec.get("failed") or [])  # from before an approval stop, too
    for i, task in enumerate(tasks):
        tid = task["task"]
        if failed and (by := blocker(tid, failed, bool(task.get("entry")))):
            message = f"Waiting for {by}, which didn't finish."
            report["tasks"].append({"task": tid, "status": "blocked", "blocked_by": by, "plate": "", "upstream_outputs": [], "output": "",
                                    "output_file": "", "files": "", "log": "", "message": message, "run_dir": "", "csv": "", "seconds": 0, "cost": None})
            prog.task(i, status="blocked", message=message)
            print(f"[{shot}] {tid}: {message}", flush=True)
            continue
        elements: list[str] = []
        task_plate = plate
        if tid in MULTI_INPUT_TASKS:
            elements = upstream_elements(done)
            if elements:
                task_plate = elements[0]
        elif task.get("entry") and (made := upstream_elements(done)):
            task_plate = made[-1]  # a new task works on the cleaned picture: an element EXR's RGB is the whole frame
        row = task_row(spec, task, task_plate, elements)
        own_tasks = None
        if task.get("entry"):
            made_up = (task.get("then_comp") or {}).get("kind") == "generate"  # an edit has to stay exactly on its plate
            own_tasks = draft_tasks_file(work / f"{i + 1:02d}_{safe_name(tid)}_tasks.json", tasks_file, tid, {**task["entry"], **({"borders": True} if made_up else {})})
        then = task.get("then_comp") or {}
        told = {k: v for k, v in (("flow_task", task.get("flow_task")),
                                  ("remark", "\n".join(x for x in (task.get("remark"), then.get("note")) if x))) if v}
        csv_path = work / f"{i + 1:02d}_{safe_name(tid)}.csv"
        write_csv(csv_path, [row])
        agents = bool(own_tasks or task.get("revise"))  # started by the Artist agent: needs a budget, and must fit in it
        why = over_cap(show, shot, tid, report, draft=agents and bool(task.get("paid") or task.get("estimate_usd")),
                       planned=float(task.get("estimate_usd") or 0) if agents or task.get("paid") else 0.0, paid=bool(task.get("paid")))
        if agents and task.get("unpriced") and not why:
            why = f"there is no price for {', '.join(task['unpriced'])}, so it can't be checked against the spend cap"
        if why:
            message = f"Not started: {why}. Raise the cap in Kickoff Project, then run Hand to Supervisor with resubmit on."
            run_dir = runs / f"{i + 1:02d}_{safe_name(tid)}_over_cap_{stamp}"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "results.json").write_text(json.dumps([{"task": tid, "status": "failed", "message": message}]))
            entry = {"task": tid, "status": "over_cap", "plate": task_plate, "upstream_outputs": elements, "output": "",
                     "output_file": "", "files": "", "log": "", "message": message, "run_dir": str(run_dir),
                     "csv": str(csv_path), "seconds": 0, "cost": None}
            if own_tasks:
                entry["tasks_file"] = str(own_tasks)
            print(f"[{shot}] {tid}: {message}", flush=True)
            if flow_config:
                entry["flow"] = reporter(flow_config, shot, entry, **told)
            report["tasks"].append(entry)
            report.update(status="over_cap", stopped_at=tid)
            prog.task(i, status="over_cap", message=message)
            break
        started = time.time()
        began = time.strftime("%Y%m%dT%H%M%S")
        prog.task(i, status="running", started=started)
        rc, results, run_dir = runner(csv_path, runs, tid, own_tasks or tasks_file, list(extra or []))
        r = next((x for x in results if x.get("task") == tid), None)
        dry = "--dry-run" in (extra or [])
        if dry and r is None and rc == 0:
            r = {"task": tid, "status": "planned",
                 "message": "dry run: checked and planned; later tasks need this task's output on disk, so the chain stops here"}
        status = (r or {}).get("status") or "failed"
        if r is None and not run_dir:  # it stopped before its own report: leave one, so that Flow hears of it too
            run_dir = runs / f"{i + 1:02d}_{safe_name(tid)}_not_run_{began}"
            run_dir.mkdir(parents=True, exist_ok=True)
            (run_dir / "results.json").write_text(json.dumps([{"task": tid, "status": "failed",
                                                              "message": f"run_batch stopped before running (exit {rc})"}]))
        entry = {
            "task": tid, "status": status, "plate": task_plate, "upstream_outputs": elements,
            "output": (r or {}).get("output") or "", "output_file": (r or {}).get("output_file") or "",
            "files": (r or {}).get("files") or "", "log": (r or {}).get("log") or "",
            "message": (r or {}).get("message") or ("" if r else f"run_batch stopped before running (exit {rc})"),
            "run_dir": str(run_dir or ""), "csv": str(csv_path), "seconds": round(time.time() - started, 1),
            "cost": cost((r or {}).get("log") or ""),
        }
        if own_tasks:
            entry["tasks_file"] = str(own_tasks)
            # a draft can use models whose price we can't read back: then count its estimate, so the caps still hold
            got = entry["cost"] or {}
            if task.get("estimate_usd") and (got.get("unknown") or got.get("error")):
                entry["cost"] = {**got, "usd": max(float(got.get("usd") or 0), float(task["estimate_usd"])), "estimated": True}
        if flow_config and status in ("ok", "failed"):
            entry["flow"] = reporter(flow_config, shot, entry, **told)
            if not entry["flow"].get("ok"):
                print(f"[{shot}] {tid}: Flow not updated: {entry['flow'].get('error') or entry['flow'].get('skipped')}", flush=True)
        report["tasks"].append(entry)
        prog.task(i, **{k: entry[k] for k in ("status", "seconds", "output", "log", "message")},
                  cost=(entry["cost"] or {}).get("usd"), run=Path(entry["run_dir"]).name)
        if status != "ok":
            report.setdefault("stopped_at", tid)
            if status != "failed":
                break  # a dry run: what follows needs real files
            failed.append(tid)
            continue
        out = entry["output"] or entry["output_file"]
        if task.get("gate"):  # one frame is done: the shot itself waits for a person, and its plate stays the plate
            studio_task = studio_spec["tasks"][i]
            back = [(b, a) for a, b in path_map()]
            report.update(status="waiting_approval", waiting_on=tid, keep_plate=True, flow_task=task.get("flow_task") or "",
                          path_map=[list(p) for p in path_map()],
                          resume_spec={**studio_spec, "plate": map_paths(plate, back),
                                       "failed": failed,
                                       "tasks": [studio_task["full"], *studio_spec["tasks"][i + 1:]],
                                       "done": [list(d) for d in done]})
            break
        if then:  # the whole picture: comp follows, after a person approved it unless the workflow is a promoted one
            report.update(status="to_comp" if then.get("auto") else "waiting_approval", waiting_on=tid, flow_task=task.get("flow_task") or "",
                          comp=then, path_map=[list(p) for p in path_map()], resume_spec={})
            break
        done.append((tid, out))
        if tid not in ELEMENT_TASKS and tid not in MULTI_INPUT_TASKS:
            plate = out
        if tid in waits and tasks[i + 1:]:
            report.update(status="waiting_approval", waiting_on=tid, path_map=[list(p) for p in path_map()],
                          resume_spec={**studio_spec, "failed": failed, "tasks": studio_spec["tasks"][i + 1:],
                                       "done": [list(d) for d in done]})
            break
    else:
        report["ok"] = bool(report["tasks"]) and not failed
    report["failed"] = failed
    report.setdefault("status", "done" if report["ok"] else "stopped")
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
    prog.data["report"] = path.name
    prog.save(report["status"])
    return report


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("spec", type=Path, help="job spec JSON from ob_tools.agents.supervise")
    ap.add_argument("--tasks-file", type=Path, default=TASKS_FILE)
    ap.add_argument("--dry-run", action="store_true", help="pass --dry-run to run_batch (runs nothing)")
    ap.add_argument("--flow-config", default="", help="report each task to Flow (default: the spec's 'flow')")
    a = ap.parse_args(argv)
    spec = json.loads(a.spec.read_text())
    spec.setdefault("origin", a.spec.name)  # the Supervisor's job this run belongs to, also after an approval
    rep = run_chain(spec, a.tasks_file, ["--dry-run"] if a.dry_run else [],
                    flow_config="" if a.dry_run else a.flow_config,
                    progress=None if a.dry_run else progress_path(a.spec, spec))
    for t in rep["tasks"]:
        print(f"[{rep['shot']}] {t['task']}: {t['status']} {t['output'] or t['message']}")
    if rep["status"] == "waiting_approval":
        left = ", ".join(t["task"] for t in rep["resume_spec"].get("tasks") or []) or "comp"
        print(f"waiting for {rep['waiting_on']} to be approved in Flow, then: {left}. {rep['report']}")
        return 0
    if rep["status"] == "to_comp":
        print(f"{rep['waiting_on']} is done, comp is next. {rep['report']}")
        return 0
    print(f"chain {'ok' if rep['ok'] else 'stopped'}: {rep['report']}")
    return 0 if rep["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
