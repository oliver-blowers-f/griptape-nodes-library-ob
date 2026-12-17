#!/usr/bin/env python3
"""Kickoff's Flow side: make the Flow project for a Kickoff working directory, write its bridge
config, start or stop its bridge, and report progress.

Runs in the Python that has shotgun_api3 (the bridge's venv, ~/.csstudio-flow-venv), so the Griptape
Kickoff nodes call it as a subprocess and read its JSON reply from stdout.

    kickoff_flow.py provision --workdir WD [--dry-run]   make project, sequences, shots, tasks
    kickoff_flow.py bridge-config --workdir WD           write WD/flow_config.json only
    kickoff_flow.py start --workdir WD [--every 60]      start the project's bridge watcher
    kickoff_flow.py stop --workdir WD                    stop it
    kickoff_flow.py progress --workdir WD                task status per shot, cost so far

The base settings (site, script, key file, statuses ...) come from batch/flow_config.json (--config).
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
REPO = HERE.parent
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

from ob_tools.core.kickoff import plan as kp  # noqa: E402  (stdlib only)
from ob_tools.core.kickoff import provision as kprov  # noqa: E402
from ob_tools.core.kickoff.workdir import Workdir  # noqa: E402

DEFAULT_BASE = HERE / "flow_config.json"
# Outputs go to the working dir's work/ tree: the plate is at WD/publish/<shot>/plate/v001/.
OUTPUT_TEMPLATE = "../../../../work/{shot}/{task}/v###/{shot}_{task}.####.exr"
BRIDGE_CONFIG = "flow_config.json"


def _reply(data: dict[str, Any], code: int = 0) -> int:
    print(json.dumps(data, indent=2, default=str))
    return code


def bridge_config(wd: Workdir, base_path: Path) -> Path:
    """WD/flow_config.json: the base config, limited to this project, autopilot on, outputs in work/."""
    raw = json.loads(base_path.read_text())
    project = wd.read_project()
    name = project.get("flow_project") or project.get("name")
    if not name:
        raise SystemExit("project.json has no project name; run Kickoff Project first")
    raw.update({
        "projects": [name],
        "work_dir": str(wd.runs),
        "autopilot": True,
        "autopilot_wait": project.get("autopilot_wait", []),
        "output_template": OUTPUT_TEMPLATE,
        "publish_outputs": True,
        "create_versions": True,
        "auto_queue_next": True,
        "spend_cap_project": float(project.get("spend_cap_project") or 0),
    })
    raw["tasks_file"] = str((HERE / raw.get("tasks_file", "tasks.json")).resolve()) if not os.path.isabs(
        os.path.expanduser(raw.get("tasks_file", "tasks.json"))) else raw["tasks_file"]
    out = wd.root / BRIDGE_CONFIG
    out.write_text(json.dumps(raw, indent=2) + "\n")
    wd.runs.mkdir(parents=True, exist_ok=True)
    return out


def _plans(wd: Workdir) -> dict[str, kp.Plan]:
    return {p.stem.replace(".plan", ""): kp.load_plan(p) for p in sorted(wd.plans.glob("*.plan.json"))}


def _connect(base_path: Path) -> Any:
    import flow_bridge as fb  # noqa: PLC0415

    return fb.connect(fb.load_flow_config(base_path))


def cmd_provision(wd: Workdir, base_path: Path, dry_run: bool, sg: Any = None) -> int:
    project = wd.read_project()
    plans = _plans(wd)
    if not any(p.approved for p in plans.values()):
        return _reply({"ok": False, "error": "no approved plans: approve them in Review Plans first"}, 1)
    conn = sg if sg is not None else _connect(base_path)
    base = json.loads(base_path.read_text())
    entity, actions = kprov.provision(
        conn, project["name"], project.get("template") or "CS Studio Template", project.get("shots", []), plans,
        dry_run=dry_run, description_field=base.get("task_description_field", "sg_description"),
        cap=float(project.get("spend_cap_project") or 0),
    )
    if not dry_run:
        wd.update_project(flow_project=project["name"], flow_project_id=entity.get("id"))
    cfg = bridge_config(wd, base_path)
    return _reply({"ok": True, "dry_run": dry_run, "project": entity, "actions": actions, "bridge_config": str(cfg)})


def _pid_file(wd: Workdir) -> Path:
    return wd.runs / "bridge.pid"


def _running(pid_file: Path) -> int | None:
    try:
        pid = int(pid_file.read_text().strip())
        os.kill(pid, 0)
        return pid
    except (OSError, ValueError):
        return None


def cmd_start(wd: Workdir, base_path: Path, every: float) -> int:
    cfg = wd.root / BRIDGE_CONFIG
    if not cfg.is_file():
        cfg = bridge_config(wd, base_path)
    pid_file = _pid_file(wd)
    pid = _running(pid_file)
    if pid:
        return _reply({"ok": True, "already_running": pid, "log": str(wd.runs / "bridge.log")})
    wd.runs.mkdir(parents=True, exist_ok=True)
    log = (wd.runs / "bridge.log").open("a")
    env = {**os.environ, "PYTHONUNBUFFERED": "1"}
    proc = subprocess.Popen(  # noqa: S603 - our own script
        [sys.executable, str(HERE / "flow_bridge.py"), "--config", str(cfg), "watch", "--every", str(every)],
        stdout=log, stderr=subprocess.STDOUT, cwd=str(HERE), env=env, start_new_session=True,
    )
    pid_file.write_text(str(proc.pid))
    return _reply({"ok": True, "started": proc.pid, "log": str(wd.runs / "bridge.log"), "every": every})


def cmd_stop(wd: Workdir) -> int:
    pid = _running(_pid_file(wd))
    if not pid:
        return _reply({"ok": True, "stopped": None, "note": "no bridge was running"})
    os.kill(pid, signal.SIGTERM)
    return _reply({"ok": True, "stopped": pid})


def cmd_progress(wd: Workdir, base_path: Path, sg: Any = None) -> int:
    project = wd.read_project()
    pid = _running(_pid_file(wd))
    conn = sg if sg is not None else _connect(base_path)
    pid_ = project.get("flow_project_id")
    flt = [["project", "is", {"type": "Project", "id": pid_}]] if pid_ else [["project.Project.name", "is", project["name"]]]
    tasks = conn.find("Task", flt, ["content", "sg_status_list", "entity", "sg_cs_cost", "sg_cs_output"]) or []
    shots: dict[str, dict[str, str]] = {}
    total = 0.0
    for t in tasks:
        shot = (t.get("entity") or {}).get("name") or "?"
        shots.setdefault(shot, {})[t.get("content") or "?"] = t.get("sg_status_list") or ""
        total += float(t.get("sg_cs_cost") or 0)
    done = sum(1 for s in shots.values() for v in s.values() if v in ("rev", "apr", "fin"))
    count = sum(len(s) for s in shots.values())
    return _reply({"ok": True, "project": project["name"], "bridge_running": bool(pid), "shots": shots,
                   "tasks_done": done, "tasks": count, "cost_usd": round(total, 2)})


def main(argv: list[str] | None = None, sg: Any = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", type=Path, default=DEFAULT_BASE, help="base flow_config.json (site, script, key)")
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name in ("provision", "bridge-config", "start", "stop", "progress"):
        p = sub.add_parser(name)
        p.add_argument("--workdir", type=Path, required=True)
        if name == "provision":
            p.add_argument("--dry-run", action="store_true")
        if name == "start":
            p.add_argument("--every", type=float, default=60)
    args = ap.parse_args(argv)
    wd = Workdir.at(args.workdir)
    try:
        if args.cmd == "provision":
            return cmd_provision(wd, args.config, args.dry_run, sg)
        if args.cmd == "bridge-config":
            return _reply({"ok": True, "bridge_config": str(bridge_config(wd, args.config))})
        if args.cmd == "start":
            return cmd_start(wd, args.config, args.every)
        if args.cmd == "stop":
            return cmd_stop(wd)
        return cmd_progress(wd, args.config, sg)
    except Exception as e:  # noqa: BLE001 - the node shows the message
        return _reply({"ok": False, "error": f"{type(e).__name__}: {e}"}, 2)


if __name__ == "__main__":
    sys.exit(main())
