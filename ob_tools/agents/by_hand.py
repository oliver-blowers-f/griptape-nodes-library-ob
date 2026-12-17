"""A task Griptape couldn't finish, made by a human artist: once their Version is approved in Flow, the shot goes on from it.

The show's watcher runs this on every pass. It looks after the tasks the agent gave up on (stuck.py) and the farm steps that failed
since it was first run:

  1. once the picture the task starts from is ready, it writes a Nuke script (<work>/<shot>/<task>/<shot>_<task>_artist.nk: the input,
     a place to work, a Write to the next version folder) and posts how to hand the result in on the task's note;
  2. an approved Version that no farm job made is the task's result. Approved on the task itself counts when the task has one Version;
     with more, the Version has to be approved. The newest approved one wins, as in flow_bridge.py;
  3. what waits for the task starts from it: the next new task, Compositing, or the farm steps that were blocked. The spend caps
     hold as always, and QC follows once Compositing is approved.

Each approved Version is used once. Kept in <show>/supervisor/by_hand.json. Never approves anything.
"""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from . import budget, orders, stuck
from .resume import _batch_imports, _read, _write, frames_exist, go_on, run_command, studio_path


def sequence(path: str, pairs: list[list[str]]) -> str:
    """A path as a person types it -> the studio's #### pattern: a %0Nd, one frame or the folder will do. '' when no EXR is there."""
    path = studio_path(re.sub(r"^file://", "", path.strip()).rstrip("/"), pairs)
    if os.path.isdir(path):
        names = sorted(n for n in os.listdir(path) if re.search(r"\d+\.exr$", n) and not n.startswith("."))
        starts = {re.sub(r"\d+\.exr$", "", n) for n in names}
        if len(starts) != 1:
            return ""  # nothing, or more than one sequence
        path = os.path.join(path, names[0])
    folder, name = os.path.split(path)
    name = re.sub(r"%0(\d+)d(?=\.exr$)", lambda m: "#" * int(m[1]), name)
    name = re.sub(r"\d+(?=\.exr$)", lambda m: "#" * len(m[0]), name)
    path = os.path.join(folder, name)
    return path if re.search(r"#\.exr$", name) and frames_exist(path) else ""


def _write_script(show: Path, shot: str, task: str, plate: str) -> tuple[str, str]:
    """(the artist's Nuke script, the sequence it renders)."""
    _batch_imports()
    import flow_bridge as fb  # noqa: PLC0415
    import run_batch as rb  # noqa: PLC0415

    nks = fb.nks
    first, last, _ = fb.frames_on_disk(plate)
    digits = re.search(r"#+(?=\.exr$)", plate)
    work = show / "work" / shot / task
    out = rb.next_version(str(work / "v###" / f"{shot}_{task}.{digits[0] if digits else '####'}.exr"))
    cs = nks.exr_colorspace(plate) or None
    s = nks.Script(first, last, *fb._display_size(plate))
    src = nks.read(s, "Read_INPUT", fb._nuke_seq(plate), x=0, y=0, colorspace=cs, label="INPUT\n" + Path(plate).parent.parent.name)
    dot = nks.dot(s, "WORK", src, x=0, y=220, label="ARTIST WORK HERE")
    wr = nks.write(s, "Write_artist", dot, fb._nuke_seq(out), x=0, y=320, channels="all", colorspace=cs, label="renders to " + Path(out).parent.name)
    s.backdrop(f"{task.replace('_', ' ').title()}: artist version", [src, dot, wr], nks.TEAL)
    path = work / f"{shot}_{task}_artist.nk"
    work.mkdir(parents=True, exist_ok=True)
    nks.save(str(path), s.text("artist"))
    return str(path), out


def _how(show: Path, name: str, script: str, out: str, waits: str, element: bool) -> str:
    def short(p: str) -> str:
        return str(Path(p).relative_to(show.parent)) if Path(p).is_relative_to(show.parent) else p

    return "\n".join([
        f"To do {name} by hand:",
        f"1. Open shows/{short(script)} in Nuke, work on the WORK dot and render the Write." + (" Render RGBA, with your change inside its alpha." if element else ""),
        f"2. In Flow, add a Version to this task with Path to Frames:\n{out}",
        f"3. Set that Version to Approved. {waits} then starts by itself.",
        "Keep the plate's frame numbers and size. No grain and no lens distortion: Compositing adds them."])


def _when(job: dict[str, Any] | None) -> str:
    return (job or {}).get("when", "")


def _kept(job: dict[str, Any] | None) -> dict[str, Any]:
    """A task that failed again: the Versions that were used before don't count again."""
    return {k: list((job or {}).get(k) or []) for k in ("used", "seen")}


def _orders(show: Path, root: Path, found: dict[str, Any]) -> None:
    """The tasks stuck.py told Flow about."""
    parked = budget._state(show)[1]["parked"]
    for oid, s in _read(show / "supervisor" / "stuck.json").items():
        order = budget._read_report(orders.inbox(root, "artist", "done") / f"{oid}.json")
        body, job = order.get("body") or {}, parked.get(oid) or {}
        key = f"{s['shot']}/{body.get('task')}"
        if order.get("kind") != "build_task" or not job.get("task_id") or _when(found.get(key)) >= oid[:15]:
            continue  # a comp made by hand needs nothing from here: QC looks for an approved Version itself
        found[key] = {"shot": s["shot"], "task": body["task"], "name": s["task"], "task_id": job["task_id"], "note_id": job["note_id"], "from": oid, "when": oid[:15],
                      **_kept(found.get(key))}


def _farm(show: Path, found: dict[str, Any], since: str) -> None:
    """Farm steps that failed. Only the newest run of a step counts."""
    newest: dict[str, tuple[str, dict[str, Any], dict[str, Any]]] = {}
    for p in sorted((show / "supervisor" / "chain").glob("*.json")):
        rep = budget._read_report(p)
        for t in rep.get("tasks") or []:
            if t.get("status") in ("ok", "failed"):
                newest[f"{rep.get('shot')}/{t['task']}"] = (p.name, rep, t)
    for key, (name, rep, t) in newest.items():
        started = str(rep.get("started") or "")
        if t["status"] == "ok" and key in found:
            found[key]["redone"] = started > _when(found[key])  # made since: its approval is resume.py's
        if t["status"] != "failed" or started < since or _when(found.get(key)) >= started:
            continue
        task_id = (t.get("flow") or {}).get("flow_task_id")
        if task_id and t["task"] != "comp":
            spec = next((x for x in rep["spec"]["tasks"] if x["task"] == t["task"]), {})
            found[key] = {"shot": rep["shot"], "task": t["task"], "name": spec.get("flow_task") or "", "task_id": task_id, "note_id": 0, "from": name, "when": started, **_kept(found.get(key)),
                          "input": studio_path(t.get("plate") or "", rep.get("path_map") or [])}


def _input(show: Path, root: Path, job: dict[str, Any]) -> str:
    """The picture the task starts from, or '' while the steps before it are still to come."""
    if "input" in job:
        return job["input"]
    if (rest := (budget._state(show)[1]["parked"].get(job["from"]) or {}).get("rest")) and stuck.on_farm(root, rest):
        return ""
    body = budget._read_report(orders.inbox(root, "artist", "done") / f"{job['from']}.json")["body"]
    return stuck.trim(show, body).get("plate") or ""


def _start(show: Path, root: Path, job: dict[str, Any], path: str, jobs: dict[str, Any], submit: Any) -> str:
    """Start what waits for the task, from the artist's `path`. Returns what started, or '' when another failed step must be done first."""
    from . import supervise as sv  # noqa: PLC0415 - supervise imports the watcher

    shot, task = job["shot"], job["task"]
    project, plans = sv.load_show(show)
    plan, rec = plans.get(shot) or {}, next((r for r in project.get("shots") or [] if r.get("shot") == shot), {})
    if any(m.get("name") == task for m in plan.get("missing_workflows") or []):
        then = {k: v for k, v in sv.whole_picture(plan, rec, task)["then_comp"].items() if k not in ("auto", "note")}
        return go_on(show, shot, task, job["name"] or task, path, job.get("input") or job.get("started_from") or "", then, rec.get("brief") or "")
    _batch_imports()
    import farm_chain as fc  # noqa: PLC0415

    rep = budget._read_report(show / "supervisor" / "chain" / job["from"])
    pairs = rep.get("path_map") or []
    spec, made = budget._studio(rep["spec"], pairs), {t["task"]: t for t in rep["tasks"]}
    mine = {task: path}
    for t in (x for x in rep.get("failed") or [task] if x != task):
        other = jobs.get(f"{shot}/{t}") or {}
        if not other.get("used"):
            return ""
        mine[t] = other["used"][-1]
    left = [t for t in spec["tasks"] if (made.get(t["task"]) or {"status": "blocked"})["status"] == "blocked"]
    if not left:
        return "nothing was waiting for it"
    ready = [*(tuple(d) for d in spec.get("done") or []),
             *((t["task"], mine.get(t["task"]) or studio_path(made[t["task"]].get("output") or "", pairs)) for t in spec["tasks"] if made.get(t["task"], {}).get("status") in ("ok", "failed"))]
    plates = [o for t, o in ready if t not in fc.ELEMENT_TASKS and t not in fc.MULTI_INPUT_TASKS]
    spec.update(tasks=left, done=[list(d) for d in ready], plate=[spec["plate"], *plates][-1], failed=[])
    file = sv._new(show / "supervisor" / "jobs" / f"{Path(job['from']).stem}_by_hand.json")
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(spec, indent=2))
    rc, text = submit(sv.farmq_command(file, spec, name=file.stem))
    if rc:
        raise RuntimeError(f"farmq refused it: {text}")
    return f"{', '.join(t['task'].replace('_', ' ') for t in left)} queued on the farm"


def _waits(show: Path, job: dict[str, Any]) -> str:
    """What follows the task, for the note."""
    from . import supervise as sv  # noqa: PLC0415

    project, plans = sv.load_show(show)
    plan = plans.get(job["shot"]) or {}
    if not any(m.get("name") == job["task"] for m in plan.get("missing_workflows") or []):
        return "What waits for it"
    then = sv.whole_picture(plan, next((r for r in project.get("shots") or [] if r.get("shot") == job["shot"]), {}), job["task"])["then_comp"]
    return then["next"].replace("_", " ").title() if then.get("next") else "Compositing"


def _note(sg: Any, job: dict[str, Any], text: str) -> None:
    if job["note_id"]:
        sg.create("Reply", {"entity": {"type": "Note", "id": job["note_id"]}, "content": text})
        return
    row = sg.find("Task", [["id", "is", job["task_id"]]], ["project", "entity"])[0]
    note = sg.create("Note", {"project": row.get("project"), "subject": f"{job['shot']}: {job['name'] or job['task'].replace('_', ' ').title()} by hand", "content": text,
                              "note_links": [row["entity"]] if row.get("entity") else [], "tasks": [{"type": "Task", "id": job["task_id"]}]})
    job["note_id"] = note["id"]


def poll(show: Path, root: Path, sg: Any, submit: Any = run_command) -> list[str]:
    from .feedback import find_job, path_pairs  # noqa: PLC0415 - feedback uses this module

    _batch_imports()
    import farm_chain as fc  # noqa: PLC0415
    import flow_bridge as fb  # noqa: PLC0415

    state_path = show / "supervisor" / "by_hand.json"
    state = {"since": time.strftime("%Y%m%dT%H%M%S"), "tasks": {}, **_read(state_path)}
    jobs, said = state["tasks"], []
    _orders(show, root, jobs)
    _farm(show, jobs, state["since"])
    _write(state_path, state)
    if not jobs:
        return said
    approved = list(_read(show / "flow_config.json").get("approved_statuses") or ["apr", "fin"])
    ids = [{"type": "Task", "id": j["task_id"]} for j in jobs.values()]
    signed = {t["id"] for t in sg.find("Task", [["id", "in", [i["id"] for i in ids]]], ["sg_status_list"]) if t.get("sg_status_list") in approved}
    versions: dict[int, list[dict[str, Any]]] = {}
    for v in sg.find("Version", [["sg_task", "in", ids]], ["code", "sg_task", "sg_status_list", "sg_path_to_frames"], order=[{"field_name": "id", "direction": "asc"}]):
        versions.setdefault((v.get("sg_task") or {}).get("id"), []).append(v)
    pairs = path_pairs(show)
    for job in jobs.values():
        if job.get("redone"):
            continue
        label = job["name"] or job["task"].replace("_", " ")
        try:
            if "script" not in job and (plate := _input(show, root, job)) and frames_exist(plate):
                job["script"], out = _write_script(show, job["shot"], job["task"], plate)
                job["started_from"] = plate
                _write(state_path, state)
                _note(sg, job, _how(show, label, job["script"], out, _waits(show, job), job["task"] in fc.ELEMENT_TASKS))
                _write(state_path, state)
                said.append(f"{job['shot']}: {label} can be made by hand, the script is ready")
            mine = [v for v in versions.get(job["task_id"], []) if not find_job(show, job["shot"], fb.local_path(v.get("sg_path_to_frames")) or "/")]
            ok = [v for v in mine if v.get("sg_status_list") in approved] or (mine if len(mine) == 1 and job["task_id"] in signed else [])
            if not ok or ok[-1]["id"] in job["seen"]:
                continue
            version = ok[-1]
            typed = fb.local_path(version.get("sg_path_to_frames"))
            path = sequence(typed, pairs) if typed else ""
            if not path:
                if job.get("told") != [version["id"], typed]:
                    job["told"] = [version["id"], typed]
                    _write(state_path, state)
                    _note(sg, job, f"{version['code']} is approved, but I can't find its EXR frames: {typed or 'Path to Frames is empty'}. "
                                   "Put them on the studio share and correct Path to Frames; I look again every minute.")
                    said.append(f"{job['shot']}: {version['code']} is approved, but its frames can't be found")
                continue
            job["seen"].append(version["id"])
            job["used"].append(path)
            _write(state_path, state)  # before anything starts: one approval never runs twice
            _leave_agent(show, job)
            try:
                started = _start(show, root, job, path, jobs, submit)
            except Exception as e:  # noqa: BLE001 - the person has to hear that nothing follows
                started = f"but what comes next could not be started ({type(e).__name__}: {e})"
            text = f"{version['code']} is approved: " + (started or "the shot goes on once its other failed step is done too") + "."
            _note(sg, job, text)
            said.append(f"{job['shot']}: {text}")
        except Exception as e:  # noqa: BLE001 - one task's trouble doesn't hold up the others
            said.append(f"{job['shot']}: {label} by hand: {type(e).__name__}: {e}")
    _write(state_path, state)
    return said


def _leave_agent(show: Path, job: dict[str, Any]) -> None:
    """The agent's own thread about this task is over: a later reply there must not build it again."""
    path, state = budget._state(show)
    parked = state["parked"].get(job["from"])
    if parked and not parked["resumed"]:
        parked.update(resumed=time.strftime("%Y-%m-%dT%H:%M:%S"), took="made by hand")
        _write(path, state)
