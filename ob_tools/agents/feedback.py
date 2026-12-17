"""Send a shot back from Flow: your notes and drawings become a revise order for the Artist agent.

Write your notes on a Version, the agent's or an artist's, then set it (or its task) to "Revise In Griptape" (code csv). A note alone
does nothing: the shot may be meant for an artist, who gets it by In Progress and an assignment. The show's approval watcher (resume.py) then

  1. collects the notes people left on the task and on its Versions that were not sent before, with the drawings
     made on the frames, and sends them to the artist as one `revise_task` order; the task goes to In Progress;
  2. once the agent has answered, posts its plan (what it will do and what it costs) as a reply on the note. Nothing has
     started then: budget.py waits for the go-ahead in that thread, and sends corrections back for a new plan.

Each note goes out once, kept in <show>/supervisor/feedback.json. Nothing here spends money: see budget.py and revise.py.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any

from . import budget, build_workflow, by_hand, orders, promote, qc, stuck
from .resume import _batch_imports, _read, _write, studio_path

REVISE, PICKED_UP, REVIEW = "csv", "ip", "rev"
SEEN = "vwd"  # a Version that was sent back, once its notes are with the artist: Viewed
DRAWING = re.compile(r"annot_version_\d+\.(\d+)", re.I)  # how Flow names a drawing: its Version and frame


def path_pairs(show: Path) -> list[list[str]]:
    """studio path -> the farm worker's, from the newest job that recorded them."""
    for p in sorted((show / "supervisor" / "chain").glob("*.json"), reverse=True):
        try:
            if pairs := json.loads(p.read_text()).get("path_map"):
                return pairs
        except (OSError, ValueError):
            continue
    return []


def find_job(show: Path, shot: str, output: str) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(chain report, its task) that made `output`. The publish copy keeps the work one's task/version/file name."""
    for p in sorted((show / "supervisor" / "chain").glob("*.json"), reverse=True):
        try:
            rep = json.loads(p.read_text())
        except (OSError, ValueError):
            continue
        for t in rep.get("tasks") or []:
            if rep.get("shot") == shot and t.get("output") and Path(t["output"]).parts[-3:] == Path(output).parts[-3:]:
                return rep, t
    return None


def newest_job(show: Path, shot: str, task_id: int) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """(chain report, its task) of the last time the farm made this Flow task."""
    for p in sorted((show / "supervisor" / "chain").glob("*.json"), reverse=True):
        rep = _read(p)
        for t in rep.get("tasks") or []:
            if rep.get("shot") == shot and t.get("status") == "ok" and t.get("output") and (t.get("flow") or {}).get("flow_task_id") == task_id:
                return rep, t
    return None


def drawn_frame(name: str, first: int | None, last: int | None) -> int | None:
    """The frame a drawing is on. Flow counts from 0 at the movie's first frame unless the number is in the shot's range."""
    m = DRAWING.search(name or "")
    if not m or first is None or last is None:
        return None
    n = int(m[1])
    return n if first <= n <= last else max(first, min(last, first + n))


def collect(sg: Any, task: dict[str, Any], versions: list[dict[str, Any]], sent: list[int]) -> list[dict[str, Any]]:
    """People's notes on `versions`, or on the task alone, that were not sent before, oldest first."""
    mine = {v["id"] for v in versions}

    def here(n: dict[str, Any]) -> bool:  # Flow links a Version's note to its task too
        on = {x["id"] for x in n.get("note_links") or [] if x["type"] == "Version"}
        return not on or bool(on & mine)

    links = [["tasks", "in", [{"type": "Task", "id": task["id"]}]]]
    if versions:
        links.append(["note_links", "in", [{"type": "Version", "id": v["id"]} for v in versions]])
    rows = sg.find("Note", [{"filter_operator": "any", "filters": links}],
                   ["subject", "content", "attachments", "note_links", "created_by", "created_at"],
                   order=[{"field_name": "created_at", "direction": "asc"}])
    return [n for n in rows if n["id"] not in sent and here(n) and (n.get("created_by") or {}).get("type") == "HumanUser"
            and ((n.get("content") or "").strip() or n.get("attachments"))]


def _order_body(sg: Any, show: Path, task: dict[str, Any], versions: list[dict[str, Any]], notes: list[dict[str, Any]]) -> dict[str, Any] | str:
    """The revise order for the last of `versions`, or why there can't be one."""
    import flow_bridge as fb  # noqa: PLC0415

    shot = task["entity"]["name"]
    by_id = {v["id"]: v for v in versions}
    newest = versions[-1]
    output = fb.local_path(newest.get("sg_path_to_frames"))
    pairs = path_pairs(show)
    current, made, by_hand_from = studio_path(output, pairs), find_job(show, shot, output), ""
    if not made:  # an artist's Version: its picture, and the way the agent made the task before
        made = newest_job(show, shot, task["id"])
        if not made:
            return (f"{newest['code']} was made by hand and Griptape never finished this task, so I have no workflow to change. "
                    "Assign an artist and set the task to In Progress.")
        if not (current := by_hand.sequence(output, pairs) if output else ""):
            return f"I can't find the EXR frames of {newest['code']}: {output or 'Path to Frames is empty'}. Correct Path to Frames and set it to Revise In Griptape again."
        by_hand_from = studio_path(made[1]["output"], pairs)
    rep, done = made
    work = show / "work" / shot / done["task"]
    folder = work / "revise" / time.strftime("%Y%m%dT%H%M%S")
    out = []
    for n in notes:
        on = next((by_id[x["id"]] for x in n.get("note_links") or [] if x["type"] == "Version" and x["id"] in by_id), None)
        drawings = []
        for a in n.get("attachments") or []:
            name = a.get("name") or f"attachment_{a['id']}"
            if Path(name).suffix.lower() not in (".jpg", ".jpeg", ".png"):
                continue
            folder.mkdir(parents=True, exist_ok=True)
            path = folder / f"{n['id']}_{re.sub(r'[^A-Za-z0-9._-]', '_', Path(name).name)}"
            sg.download_attachment({"type": "Attachment", "id": a["id"]}, file_path=str(path))
            drawings.append({"path": str(path), "frame": drawn_frame(name, (on or newest).get("sg_first_frame"),
                                                                     (on or newest).get("sg_last_frame"))})
        text = " ".join(x for x in ((n.get("content") or "").strip(),) if x)
        out.append({"id": n["id"], "by": (n.get("created_by") or {}).get("name", ""), "text": text,
                    "version": (on or {}).get("code", ""), "drawings": drawings})
    return {"summary": f"Revise {shot} {task['content']} from the notes on {newest['code']}", "show_dir": str(show), "shot": shot,
            "task": done["task"], "flow_task": task["content"], "work_dir": str(work), "version": newest["code"],
            "current": current, **({"made_from": by_hand_from} if by_hand_from else {}), "notes": out}


def _answer(sg: Any, show: Path, root: Path, state: dict[str, Any], save: Any) -> list[str]:
    said = []
    for oid, o in state["orders"].items():
        path = orders.inbox(root, "artist", "done") / f"{oid}.json"
        if o.get("answered") or not path.is_file():
            continue
        order = json.loads(path.read_text())
        result = order.get("result") or {}
        going = order["status"] == "done" and result.get("farmq")
        text = result.get("summary") if going else (
            "I haven't started anything. " + str(result.get("reason") or result.get("summary") or "The agent stopped early."))
        talking = not going and (result.get("options") is not None)  # a plan, or a question: the thread goes on
        options = result.get("options") or []
        if talking:
            text = budget.message(show, o["shot"], str(result.get("reason") or result.get("summary") or ""), options, plan=True)
        if not o.get("replied"):
            made = sg.create("Reply", {"entity": {"type": "Note", "id": o["notes"][-1]}, "content": text})
            o["replied"] = (made or {}).get("id") or True
            save()
        if talking:
            budget.park(show, sg, oid, {"needs_go": True, "plan": str(result.get("reason") or result.get("summary") or ""), "shot": o["shot"], "task_id": o["task_id"], "version_id": o.get("version_id"), "note_id": o["notes"][-1],
                                        "after": o["replied"] if o["replied"] is not True else 0, "options": options, "body": order["body"],
                                        **({"ask_price": result["ask_price"]} if result.get("ask_price") else {}),
                                        "order": {k: o[k] for k in ("task_id", "version_id", "task", "shot", "notes") if k in o}})
        elif not going:
            sg.update("Task", o["task_id"], {"sg_status_list": REVIEW})
        o["answered"] = True
        save()
        said.append(f"{o['shot']}: answered the note on {o['task']}: {text}")
    return said


def poll(show: Path, root: Path, sg: Any = None) -> list[str]:
    """One pass over the show's tasks in Flow."""
    _batch_imports()
    import farm_flow_report as ffr  # noqa: PLC0415
    import flow_bridge as fb  # noqa: PLC0415

    config = show / "flow_config.json"
    if sg is None:
        if not config.is_file():
            return []
        sg = fb.connect(ffr.load_config(config))
    project = json.loads(config.read_text())["projects"][0]
    state_path = show / "supervisor" / "feedback.json"
    state = {"notes": [], "orders": {}, **_read(state_path)}

    def save() -> None:
        _write(state_path, state)

    said = _answer(sg, show, root, state, save)
    fields = ["code", "sg_path_to_frames", "sg_first_frame", "sg_last_frame", "sg_status_list", "sg_task"]
    sent_back: dict[int, list[dict[str, Any]]] = {}  # task id -> the Versions that were sent back themselves
    for v in sg.find("Version", [["project.Project.name", "is", project], ["sg_status_list", "is", REVISE]], fields,
                     order=[{"field_name": "id", "direction": "asc"}]):
        if v.get("sg_task"):
            sent_back.setdefault(v["sg_task"]["id"], []).append(v)
    tasks = {t["id"]: t for t in sg.find("Task", [["project.Project.name", "is", project], ["sg_status_list", "is", REVISE]], ["content", "entity"])}
    if rest := [i for i in sent_back if i not in tasks]:
        tasks.update({t["id"]: t for t in sg.find("Task", [["id", "in", rest]], ["content", "entity"])})
    for task in tasks.values():
        shot = (task.get("entity") or {}).get("name", "")
        chosen = sent_back.get(task["id"], [])

        def seen() -> None:
            for v in chosen:
                sg.update("Version", v["id"], {"sg_status_list": SEEN})

        if any(o["task_id"] == task["id"] and not o.get("answered") for o in state["orders"].values()):
            sg.update("Task", task["id"], {"sg_status_list": PICKED_UP})  # already with the artist
            seen()
            continue
        # a Version sent back is the one that gets fixed, with its own notes; a task sent back means its newest
        versions = chosen[-1:] or sg.find("Version", [["sg_task", "is", {"type": "Task", "id": task["id"]}]], fields,
                                          order=[{"field_name": "id", "direction": "asc"}])
        notes = collect(sg, task, versions, state["notes"])
        if not notes or not versions:
            sg.update("Task", task["id"], {"sg_status_list": REVIEW})
            seen()
            said.append(f"{shot}: {task['content']} was sent back but has no {'new note' if versions else 'Version'}, so it is in review again")
            continue
        body = _order_body(sg, show, task, versions, notes)
        ids = [n["id"] for n in notes]
        if not isinstance(body, str):
            body = budget.supersede(show, task["id"], body)
        if isinstance(body, str):
            sg.create("Reply", {"entity": {"type": "Note", "id": ids[-1]}, "content": body})
            state["notes"] += ids
            save()
            sg.update("Task", task["id"], {"sg_status_list": REVIEW})
            seen()
            said.append(f"{shot}: {body}")
            continue
        oid = orders.send(root, "supervisor", "artist", "revise_task", body)
        state["notes"] += ids
        state["orders"][oid] = {"task_id": task["id"], "version_id": versions[-1]["id"], "task": task["content"], "shot": shot, "notes": ids,
                                "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
        save()  # before Flow changes: a note is never sent twice
        sg.update("Task", task["id"], {"sg_status_list": PICKED_UP})
        seen()
        said.append(f"{shot}: {len(ids)} note(s) on {task['content']} sent to the artist"
                    + (" (the artist agent is paused: it starts when you unpause it)" if build_workflow.paused(root) else ""))
    said += budget.poll(show, root, sg)
    for also in (stuck.poll, by_hand.poll, qc.poll, promote.poll):
        try:
            said += also(show, root, sg)
        except Exception as e:  # noqa: BLE001 - notes and budgets go on without them
            said.append(f"{also.__module__.rsplit('.', 1)[-1]} check failed, trying again: {type(e).__name__}: {e}")
    return said
