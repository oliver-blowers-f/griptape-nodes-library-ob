"""Farm chains waiting for a look approval: carry on once Flow says approved.

batch/farm_chain.py stops after a look that needs a person (the show config's "autopilot_wait":
Replacement Look) and leaves a report in <show>/supervisor/chain/ with status "waiting_approval" and the
rest of the job. Here the look's Flow task is checked; once it is Approved or Final, the remaining tasks
are queued on the farm, starting from the newest approved Version. Any other status does nothing here.
The watcher also sends tasks set to "Revise In Griptape" back to the Artist agent (feedback.py).

    python -m ob_tools.agents.supervise <show> --resume            one check
    python -m ob_tools.agents.supervise <show> --resume --watch    check every 60 s (one per show)
    python -m ob_tools.agents.supervise <show> --resume --start    start the watcher in the background

Runs in the Python that has shotgun_api3. Only reads Flow. What was sent is kept in
<show>/supervisor/resume.json, written before the job is queued, so one approval never pays twice.
"""

from __future__ import annotations

import fcntl
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any, Callable

REPO = Path(__file__).resolve().parents[2]
BATCH = REPO / "batch"
EVERY = 60.0


def _batch_imports() -> None:
    for p in (str(REPO), str(BATCH)):
        if p not in sys.path:
            sys.path.insert(0, p)


def _read(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text()) if path.is_file() else {}


def _write(path: Path, data: dict[str, Any]) -> None:
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(json.dumps(data, indent=2))
    os.replace(tmp, path)


def studio_path(value: str, pairs: list[list[str]]) -> str:
    """A path as the farm worker wrote it (the Mac's share) -> the studio path. The reverse of FARM_PATH_MAP."""
    for studio, local in pairs or []:
        if value == local or value.startswith(local + "/"):
            return studio + value[len(local):]
    return value


def frames_exist(path: str) -> bool:
    _batch_imports()
    import run_batch as rb  # noqa: PLC0415

    return bool(rb.plate_exists(path))


def run_command(cmd: list[str]) -> tuple[int, str]:
    p = subprocess.run(cmd, capture_output=True, text=True)
    return p.returncode, (p.stdout + p.stderr).strip()[-500:]


def flow_lookup(config: Path, sg: Any = None) -> Callable[[str, str, str], dict[str, Any]]:
    """(shot, look task, next task) -> the look's status and approved output in Flow. Reads only."""
    _batch_imports()
    import farm_flow_report as ffr  # noqa: PLC0415
    import flow_bridge as fb  # noqa: PLC0415

    cfg = ffr.load_config(config)
    flow = fb.Flow(sg if sg is not None else fb.connect(cfg), cfg, dry_run=True)
    tasks = fb.batch_config(cfg)
    project = flow.sg.find_one("Project", [["name", "is", cfg.projects[0]]], ["name"])
    if not project:
        raise fb.BridgeError(f"Flow project {cfg.projects[0]!r} not found")

    def lookup(shot_code: str, look: str, following: str, name: str = "") -> dict[str, Any]:
        shot = flow.sg.find_one("Shot", [["project", "is", {"type": "Project", "id": project["id"]}],
                                         ["code", "is", shot_code]], ["code"])
        if not shot:
            raise fb.BridgeError(f"shot {shot_code} not found in {project['name']}")
        task = ffr.find_task(flow, tasks, shot, look, name)
        signed = task.get("sg_status_list") in cfg.approved_statuses
        if not signed and task.get("sg_status_list") == cfg.statuses["done"]:  # in review: approving its newest Version is enough
            rows = flow.sg.find("Version", [["sg_task", "is", {"type": "Task", "id": task["id"]}]], ["sg_status_list"], order=[{"field_name": "id", "direction": "asc"}])
            signed = bool(rows) and rows[-1].get("sg_status_list") in cfg.approved_statuses
        out = {"status": task.get("sg_status_list"), "approved": signed,
               "path": "", "next_status": None, "busy": False}
        if out["approved"]:
            row = flow.get_tasks([task["id"]])[task["id"]]  # its output = the newest approved Version, as in the bridge
            out["path"] = fb.local_path(row.get(cfg.output_field))
            try:
                out["next_status"] = ffr.find_task(flow, tasks, shot, following, name if following == look else "").get("sg_status_list")
            except fb.BridgeError:
                if following != "comp":
                    raise
                out["no_next"] = True  # planned before shots like this had a comp
            out["busy"] = out["next_status"] in (cfg.statuses["queued"], cfg.statuses["running"])
        return out

    return lookup


def waiting(show: Path) -> list[tuple[str, dict[str, Any]]]:
    """The chain reports still waiting for an approval: not sent on yet, and not replaced by a resubmit."""
    sup = show / "supervisor"
    sent = _read(sup / "resume.json")
    handed = _read(sup / "handed.json")
    out = []
    for path in sorted((sup / "chain").glob("*.json")):
        try:
            rep = json.loads(path.read_text())
        except (OSError, json.JSONDecodeError):
            continue  # being written: the next pass reads it
        if rep.get("status") not in ("waiting_approval", "to_comp") or path.name in sent:
            continue
        if rep.get("comp") or rep.get("keep_plate"):  # a workflow draft's test: its own job, not the one Hand to Supervisor made
            out.append((path.name, rep))
            continue
        latest = Path((handed.get(f"farm:{rep['shot']}") or {}).get("spec") or "").name
        origin = rep["resume_spec"].get("origin")
        if latest and origin and latest != origin:
            continue
        out.append((path.name, rep))
    return out


def to_comp(show: Path, name: str, rep: dict[str, Any], lookup: Callable | None, exists: Callable[[str], bool]) -> str:
    """The whole picture is made: once it is approved (a promoted workflow's doesn't wait), the artist builds the shot's next
    new task on it, or prepares the comp when there is none."""
    shot, task, made = rep["shot"], rep["waiting_on"], rep["tasks"][-1]
    pairs = rep.get("path_map") or []
    current = studio_path(made.get("output") or "", pairs)
    label = rep.get("flow_task") or task
    if rep["status"] == "waiting_approval":
        if not (made.get("flow") or {}).get("ok"):
            return f"{shot}: holding, {label} could not be reported to Flow, so there is nothing to approve there"
        got = lookup(shot, task, "comp", rep.get("flow_task") or "")
        if not got["approved"]:
            return f"{shot}: {label} is '{got['status']}' in Flow, waiting for Approved"
        approved = studio_path(got["path"], pairs)
        theirs = ""
        if got["path"] and Path(approved).parts[-2:] != Path(current).parts[-2:]:
            from . import by_hand, feedback  # noqa: PLC0415 - both use this module

            theirs = "" if feedback.find_job(show, shot, approved) else by_hand.sequence(got["path"], pairs)  # an artist's Version
        if theirs:
            approved = theirs
        elif Path(approved).parts[-2:] != Path(current).parts[-2:]:
            return f"{shot}: {label} is approved, but for {'/'.join(Path(approved).parts[-2:])}, not {'/'.join(Path(current).parts[-2:])}"
        if got.get("no_next"):
            return f"{shot}: {label} is approved, but Flow has no Compositing task for it. Run Kickoff for this shot again to add it"
        current = approved
    following = rep["comp"].get("next") or ""
    if not exists(current):
        return f"{shot}: {label} is ready for {following or 'comp'}, but its frames aren't on disk: {current or 'no path'}"
    state_path = show / "supervisor" / "resume.json"
    state = _read(state_path)
    _write(state_path, {**state, name: {"shot": shot, "state": following or "comp", "when": time.strftime("%Y-%m-%dT%H:%M:%S"), "approved": current}})
    ready = "approved" if rep["status"] == "waiting_approval" else "done"
    then = go_on(show, shot, task, label, current, studio_path(made.get("plate") or "", pairs), rep["comp"], (rep.get("spec") or {}).get("brief") or "")
    return f"{shot}: {label} is {ready}, {then}"


def go_on(show: Path, shot: str, task: str, label: str, current: str, undistorted: str, then: dict[str, Any], brief: str = "") -> str:
    """The whole picture `current` is approved: the artist gets the shot's next new task, or the comp. Says which."""
    from . import comp, orders, roles  # noqa: PLC0415

    if following := then.get("next"):
        from . import supervise as sv  # noqa: PLC0415 - supervise imports this module's command line

        project, plans = sv.load_show(show)
        rec = next(r for r in project["shots"] if r.get("shot") == shot)
        body = sv.build_body(show, rec, plans[shot], next(m for m in plans[shot]["missing_workflows"] if m.get("name") == following), task, current)
        Path(body["work_dir"]).mkdir(parents=True, exist_ok=True)
        orders.send(roles.studio_root(), "supervisor", "artist", "build_task", body)
        return f"the artist builds {following} on it"
    orders.send(roles.studio_root(), "supervisor", "artist", "comp_task", {
        "summary": f"Comp {shot} from {label}", "show_dir": str(show), "shot": shot, "task": "comp", "flow_task": comp.FLOW_TASK,
        "work_dir": str(show / "work" / shot / "comp"), "current": current, "after": label, "undistorted": undistorted,
        "brief": brief, **{k: then[k] for k in ("kind", "delivery") if k in then}})
    return "the artist prepares the comp"


def resume_once(show: Path, lookup: Callable | None = None, submit: Callable = run_command,
                exists: Callable[[str], bool] = frames_exist) -> list[str]:
    """One pass; returns what there is to say about each waiting shot."""
    said: list[str] = []
    for name, rep in waiting(show):
        try:
            lookup = _resume_one(show, name, rep, lookup, submit, exists, said)
        except Exception as e:  # noqa: BLE001 - one shot's trouble doesn't hold up the others
            said.append(f"{rep.get('shot')}: check failed, trying again: {type(e).__name__}: {e}")
    return said


def _resume_one(show: Path, name: str, rep: dict[str, Any], lookup: Callable | None, submit: Callable, exists: Callable[[str], bool],
                said: list[str]) -> Callable | None:
    """One waiting shot; adds what there is to say to `said` and returns the Flow connection for the next one."""
    from . import supervise as sv  # noqa: PLC0415

    if rep.get("comp"):
        if lookup is None and rep["status"] == "waiting_approval":
            lookup = flow_lookup(show / "flow_config.json")
        said.append(to_comp(show, name, rep, lookup, exists))
        return lookup
    shot, look, spec = rep["shot"], rep["waiting_on"], dict(rep["resume_spec"])
    following = spec["tasks"][0]["task"]
    if not (rep["tasks"][-1].get("flow") or {}).get("ok"):
        if rep.get("keep_plate"):
            said.append(f"{shot}: holding, the one-frame test of {look} could not be reported to Flow, so there is "
                        "nothing to approve there. Run the one-frame test again (costs again).")
            return lookup
        said.append(f"{shot}: holding, {look} could not be reported to Flow, so there is no new look to approve "
                    "there. Run Hand to Supervisor with resubmit on (costs again).")
        return lookup
    if lookup is None:
        lookup = flow_lookup(show / "flow_config.json")
    # a draft's Flow task is found by name: tasks.json doesn't know it
    got = lookup(shot, look, following, *([rep["flow_task"]] if rep.get("flow_task") else []))
    if not got["approved"]:
        said.append(f"{shot}: {look} is '{got['status']}' in Flow, waiting for Approved")
        return lookup
    if got["busy"]:
        said.append(f"{shot}: {look} is approved, but Flow shows {following} already queued or running "
                    f"('{got['next_status']}'), so it isn't started again")
        return lookup
    plate = studio_path(got["path"], rep.get("path_map") or [])
    if not plate or not exists(plate):
        said.append(f"{shot}: {look} is approved, but its frames aren't on disk: {plate or 'no path in Flow'}")
        return lookup
    # a draft can have been tested more than once: only the test whose frame was approved goes on. The
    # publish copy Flow points at keeps the version folder and file name of the work one.
    mine = Path(rep["tasks"][-1].get("output") or "")
    if rep.get("keep_plate") and Path(plate).parts[-2:] != mine.parts[-2:]:
        said.append(f"{shot}: {look} is approved, but for {'/'.join(Path(plate).parts[-2:])}, not this test's "
                    f"{'/'.join(mine.parts[-2:])}, so this one isn't run")
        return lookup
    if not rep.get("keep_plate"):  # a draft's test frame is approved, but the shot still starts from its own plate
        spec["plate"] = plate
    jobs = show / "supervisor" / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    spec_path = jobs / f"{Path(name).stem}_after_{look}.json"
    spec_path.write_text(json.dumps(spec, indent=2))
    state_path = show / "supervisor" / "resume.json"
    state = _read(state_path)
    entry = {"shot": shot, "state": "submitting", "when": time.strftime("%Y-%m-%dT%H:%M:%S"),
             "approved": plate, "spec": str(spec_path)}
    _write(state_path, {**state, name: entry})
    rc, text = submit(sv.farmq_command(spec_path, spec, name=spec_path.stem))
    if rc:
        _write(state_path, state)  # farmq refused it, so nothing was queued: try again next pass
        said.append(f"{shot}: {look} is approved, but farmq failed: {text}")
        return lookup
    _write(state_path, {**state, name: {**entry, "state": "submitted", "farmq": text}})
    said.append(f"{shot}: {look} approved in Flow, queued {', '.join(t['task'] for t in spec['tasks'])} from {plate}")
    return lookup


class Lock:
    """One resume process per show."""

    def __init__(self, show: Path) -> None:
        self.path = show / "supervisor" / "resume.lock"

    def __enter__(self) -> bool:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = self.path.open("a")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        return True

    def __exit__(self, *exc: Any) -> None:
        self.f.close()


def feedback_once(show: Path) -> list[str]:
    """Tasks set to "Revise In Griptape", and the agent's answers to them."""
    from . import feedback, roles  # noqa: PLC0415 - feedback uses this module

    return feedback.poll(show, roles.studio_root())


def watch(show: Path, every: float = EVERY, passes: int | None = None, lookup: Callable | None = None) -> None:
    """Check again and again. A line is printed only when there is something new to say."""
    before: list[str] = []
    n = 0
    while passes is None or n < passes:
        n += 1
        try:
            said = resume_once(show, lookup)
        except Exception as e:  # noqa: BLE001 - Flow or the share can be away for a while
            said = [f"check failed, trying again: {type(e).__name__}: {e}"]
        try:
            said += feedback_once(show)
        except Exception as e:  # noqa: BLE001 - approvals go on without it
            said.append(f"feedback check failed, trying again: {type(e).__name__}: {e}")
        for line in said:
            if line not in before:
                print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} {line}", flush=True)
        before = said
        time.sleep(every)


def flow_python() -> str:
    for p in (os.environ.get("CSSTUDIO_FLOW_PYTHON"), os.environ.get("FLOW_PYTHON"), "~/.csstudio-flow-venv/bin/python"):
        if p and Path(os.path.expanduser(p)).is_file():
            return os.path.expanduser(p)
    return sys.executable


def start(show: Path, python: str = "") -> str:
    """Start the show's watcher in the background, on its own (it outlives the Griptape app). A second one
    for the same show exits at once. Returns what went wrong, or ''."""
    cmd = [python or flow_python(), "-m", "ob_tools.agents.supervise", str(show), "--resume", "--start"]
    try:
        p = subprocess.run(cmd, cwd=str(REPO), capture_output=True, text=True, timeout=60)
    except (OSError, subprocess.TimeoutExpired) as e:
        return f"{type(e).__name__}: {e}"
    return "" if p.returncode == 0 else (p.stdout + p.stderr).strip()[-500:]


def main(show: Path, watching: bool = False, starting: bool = False, every: float = EVERY) -> int:
    log = show / "supervisor" / "resume.log"
    if starting:
        log.parent.mkdir(parents=True, exist_ok=True)
        with log.open("a") as f:
            subprocess.Popen([sys.executable, "-m", "ob_tools.agents.supervise", str(show), "--resume", "--watch",
                              "--every", str(every)], cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=f,
                             stderr=subprocess.STDOUT, start_new_session=True)
        return 0
    with Lock(show) as mine:
        if not mine:
            if not watching:
                print("this show's approvals are already being watched; see supervisor/resume.log")
            return 0
        if watching:
            print(f"{time.strftime('%Y-%m-%d %H:%M:%S')} watching for look approvals every {every:g} s", flush=True)
            watch(show, every)
        for line in resume_once(show):
            print(line)
    return 0
