"""Work the Artist agent couldn't finish: Flow says that the task needs a human artist, and the rest goes on.

The show's watcher runs this on every pass, for new shots and comps (notes and QC answer in their own threads). For each order
that ended as gave_up or failed, once:

  1. the task becomes Griptape Failed, with a note: why, what was tried, and which tasks wait for it (they stay Waiting to
     Start, and carry the note too);
  2. the shot's planned steps that don't need it (Denoise, Lens, Cleanup) are queued if they haven't run yet: they were
     part of the job the agent never got to hand in;
  3. it is written down in <show>/supervisor/needs_artist.md, and the agent's report in the supervisor's inbox is closed.

The agent doesn't try again unless a person answers on the note (budget.py).
"""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from . import budget, orders, qc
from .resume import _batch_imports, _read, _write, run_command, studio_path

KINDS = ("build_task", "comp_task")


def made(show: Path, shot: str, plate: str) -> dict[str, str]:
    """The shot's standard steps that are done on this plate: task -> output. Work from an older plate doesn't count."""
    _batch_imports()
    import farm_chain as fc  # noqa: PLC0415

    out: dict[str, str] = {}
    for p in sorted((show / "supervisor" / "chain").glob("*.json")):
        rep = budget._read_report(p)
        pairs = rep.get("path_map") or []
        for t in rep.get("tasks") or [] if rep.get("shot") == shot else []:
            if t.get("status") == "ok" and t["task"] in fc.NEEDS and t.get("output") and studio_path(t.get("plate") or "", pairs) in (plate, *out.values()):
                out[t["task"]] = studio_path(t["output"], pairs)
    return out


def trim(show: Path, body: dict[str, Any]) -> dict[str, Any]:
    """A build order without the steps that are done by now, starting from their result."""
    _batch_imports()
    import farm_chain as fc  # noqa: PLC0415

    ready = made(show, body["shot"], body.get("plate") or "")
    ready = {t: o for t, o in ready.items() if t in (body.get("plan_tasks") or [])}
    if not ready:
        return body
    elements = fc.upstream_elements(list(ready.items()))
    plates = [ready[t] for t in ("denoise", "lens_distortion") if t in ready]
    return {**body, "plate": [*plates, *elements][-1], "plan_tasks": [t for t in body["plan_tasks"] if t not in ready],
            "plan_steps": [s for s in body.get("plan_steps") or [] if s["task"] not in ready]}


def on_farm(root: Path, job_id: str) -> bool:
    return any((root / "_farm" / "queue" / s / f"{job_id}.json").is_file() for s in ("pending", "running"))


def _rest(show: Path, order: dict[str, Any], submit: Any) -> tuple[list[str], str]:
    """Queue the shot's own steps that the agent's job would have run. Returns their names and the farm job's id."""
    from . import supervise as sv  # noqa: PLC0415 - supervise imports the watcher
    from .route import route_plan  # noqa: PLC0415

    body = order["body"]
    if order["kind"] != "build_task" or not (left := trim(show, body)).get("plan_steps"):
        return [], ""
    project, plans = sv.load_show(show)
    rec = next((r for r in project.get("shots") or [] if r.get("shot") == body["shot"]), None)
    if not rec or body["shot"] not in plans:
        return [], ""
    spec = sv.job_spec(show, rec, plans[body["shot"]], route_plan(plans[body["shot"]]))
    ready = made(show, body["shot"], body.get("plate") or "")
    plates = [ready[t] for t in ("denoise", "lens_distortion") if t in ready]
    spec.update(tasks=left["plan_steps"], plate=[spec["plate"], *plates][-1], done=[list(x) for x in ready.items()])
    path = sv._new(show / "supervisor" / "jobs" / f"{body['shot']}_rest.json")
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(spec, indent=2))
    rc, text = submit(sv.farmq_command(path, spec, name=path.stem))
    if rc:
        raise RuntimeError(f"farmq refused the other steps: {text}")
    return [s["task"] for s in spec["tasks"]], (text.split() or [""])[-1]


def _latest(root: Path) -> dict[tuple[str, str, str], str]:
    """(show, shot, task) -> its newest order: a later one took over from a failed one."""
    out: dict[tuple[str, str, str], str] = {}
    for state in ("pending", "claimed", "done"):
        for p in orders.inbox(root, "artist", state).glob("*.json"):
            o = budget._read_report(p)
            b = o.get("body") or {}
            key = (str(b.get("show_dir")), str(b.get("shot")), str(b.get("task")))
            out[key] = max(out.get(key, ""), p.stem)
    return out


def _told(name: str, result: dict[str, Any], waits: list[str], rest: list[str], trouble: str, kind: str) -> str:
    tried = str(result.get("tried") or "").strip()
    lines = [f"{name} needs a human artist: I couldn't finish it.", "", f"Why: {result.get('reason') or result.get('summary') or 'the agent stopped early'}"]
    lines += [f"Tried: {tried[:900]}"] if tried else []
    lines += [f"Waiting for it: {', '.join(waits)}."] if waits else []
    lines += [f"Still running for this shot: {', '.join(t.replace('_', ' ').title() for t in rest)}."] if rest else []
    lines += [f"The shot's other steps could not be started: {trouble}"] if trouble else []
    how = "with what I should do differently, or 'go' for another try as it is" if kind == "build_task" else "'go' for another try"
    return "\n".join([*lines, "", f"I won't try again by myself. Reply here {how}."])


def poll(show: Path, root: Path, sg: Any, submit: Any = run_command) -> list[str]:
    path = show / "supervisor" / "stuck.json"
    state, since = _read(path), budget._state(show)[1]["since"]
    said: list[str] = []
    newest = None
    for p in sorted(orders.inbox(root, "artist", "done").glob("*.json")):
        if p.stem in state:
            continue
        order = budget._read_report(p)
        body, result = order.get("body") or {}, order.get("result") or {}
        when = str(order.get("finished") or "").replace("-", "").replace(":", "")
        if order.get("status") not in ("gave_up", "failed") or order.get("kind") not in KINDS or body.get("show_dir") != str(show) or not since or when < since:
            continue
        newest = newest if newest is not None else _latest(root)
        if newest.get((str(show), str(body.get("shot")), str(body.get("task")))) != p.stem:
            continue
        shot, name = body["shot"], body.get("flow_task") or str(body.get("task") or "").replace("_", " ").title()
        project = _read(show / "flow_config.json").get("projects", [""])[0]
        tasks = [t for t in sg.find("Task", [["project.Project.name", "is", project], ["entity.Shot.code", "is", shot]],
                                    ["content", "project", "entity", "upstream_tasks"]) if (t.get("entity") or {}).get("name") == shot]
        task = next((t for t in tasks if t["content"] == name), None)
        state[p.stem] = {"shot": shot, "task": name, "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
        _write(path, state)  # before anything is queued or posted: never twice
        rest, job_id, trouble = [], "", ""
        try:
            rest, job_id = _rest(show, order, submit)
        except Exception as e:  # noqa: BLE001 - the person still has to hear of it
            trouble = f"{type(e).__name__}: {e}"
        blocked: list[dict[str, Any]] = []
        for _ in tasks if task else []:  # what waits for it, and what waits for that
            ids = {task["id"], *(b["id"] for b in blocked)}
            blocked += [t for t in tasks if t["id"] not in ids and ids & {u["id"] for u in t.get("upstream_tasks") or []}]
        text = _told(name, result, [t["content"] for t in blocked], rest, trouble, order["kind"])
        with (show / "supervisor" / "needs_artist.md").open("a") as f:
            f.write(f"## {shot}: {name} ({time.strftime('%Y-%m-%d %H:%M')})\n\n{text}\n\nReport: {result.get('report') or '(none)'}\n\n")
        if task:
            note = sg.create("Note", {"project": task.get("project"), "subject": f"{shot}: {name} needs a human artist", "content": text,
                                      "note_links": [task["entity"]], "tasks": [{"type": "Task", "id": t["id"]} for t in (task, *blocked)]})
            budget.park(show, sg, p.stem, {"needs_go": True, "keep_status": True, "plan": f"This could not be finished: {result.get('reason') or ''}", "shot": shot,
                                           "task_id": task["id"], "note_id": note["id"], "after": 0, "options": [], "kind": order["kind"], "rest": job_id,
                                           "body": {**body, "ask_first": True}})
            qc._status(sg, task["id"], ("csf", "rev"))
        said.append(f"{shot}: {name} needs a human artist" + (f", going on with {', '.join(rest)}" if rest else "") + (f" ({trouble})" if trouble else ""))
    _close_reports(root, state)
    return said


def _close_reports(root: Path, state: dict[str, Any]) -> None:
    for p in sorted(orders.inbox(root, "supervisor", "pending").glob("*.json")):
        o = budget._read_report(p)
        if o.get("kind") == "gave_up" and (o.get("body") or {}).get("parent_order") in state and orders.claim(root, "supervisor", only=p.stem):
            orders.finish(root, "supervisor", p.stem, "done", {"summary": "in needs_artist.md and on the task in Flow"})
