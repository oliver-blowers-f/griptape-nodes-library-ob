"""Promote a workflow the Artist agent built: offered in Flow after its picture was approved, done only when a person says so.

    poll(show, root, sg)     offer each approved new workflow once, and promote the ones answered with "promote"
    write_prompts(...)       a promoted workflow on a new shot: the local Qwen writes that shot's prompts, nothing is built

Promoting copies the workflow to the studio's library (ob_tools/core/kickoff/library.py). It never happens by itself.
"""

from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path
from typing import Any, Callable

from ob_tools.core.kickoff import library

from . import draft
from .resume import _read, _write, studio_path

NOT_A_WORKFLOW = ("shot_edit", "from_before", "finish")  # revisions made by another workflow than the shot's own


def _approved(show: Path) -> list[tuple[str, dict[str, Any]]]:
    """(report name, report) of each whole picture that was approved and went on to comp."""
    out = []
    for name, was in _read(show / "supervisor" / "resume.json").items():
        if was.get("state") != "comp":
            continue
        rep = _read(show / "supervisor" / "chain" / name)
        if rep.get("comp") and not rep["comp"].get("auto"):
            out.append((name, rep))
    return out


def add(root: Path, rep: dict[str, Any], by: str) -> dict[str, Any]:
    """Copy the report's workflow into the library as its next version."""
    task = rep["tasks"][-1]["task"]
    made = next(t for t in rep["spec"]["tasks"] if t["task"] == task)
    src = Path(studio_path(made["entry"]["workflow"], rep.get("path_map") or []))
    home = library.folder(root) / task
    home.mkdir(parents=True, exist_ok=True)
    n = 1
    while (dst := home / f"workflow-v{n:03d}.py").exists():
        n += 1
    shutil.copyfile(src, dst)
    entry = {"name": task, "kind": rep["comp"]["kind"], "does": str(rep["spec"].get("brief") or "")[:600], "workflow": dst.name,
             "set": (made.get("revise") or {}).get("set") or {}, "estimate_usd": made.get("estimate_usd") or 0, "from": f"{rep['shot']} ({src.name})",
             "by": by, "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
    _write(home / "entry.json", entry)
    return entry


def poll(show: Path, root: Path, sg: Any) -> list[str]:
    path = show / "supervisor" / "promote.json"
    state, said = _read(path), []
    for name, rep in _approved(show):
        task = rep["tasks"][-1]
        task_id = (task.get("flow") or {}).get("flow_task_id")
        made = next((t for t in rep["spec"]["tasks"] if t["task"] == task["task"]), {})
        if name in state or not task_id or not made.get("entry") or (made.get("revise") or {}).get("fix") in NOT_A_WORKFLOW:
            continue
        state[name] = {"offered": time.strftime("%Y-%m-%dT%H:%M:%S")}
        _write(path, state)  # before Flow: one offer per approved version
        row = sg.find("Task", [["id", "is", task_id]], ["project", "entity"])[0]
        note = sg.create("Note", {
            "project": row.get("project"), "subject": f"{rep['shot']}: use this workflow for other shots?", "tasks": [{"type": "Task", "id": task_id}],
            "note_links": [row["entity"]] if row.get("entity") else [],
            "content": f"This shot was made with a new workflow, '{draft.flow_name(task['task'])}', and you approved its picture. Reply 'promote' to keep it in the "
                       "studio library. Similar shots then use it with their own prompts and go straight on to Compositing. Nothing changes until you reply."})
        state[name].update(note=note["id"], shot=rep["shot"])
        _write(path, state)
        said.append(f"{rep['shot']}: offered to promote {task['task']}")
    for name, s in state.items():
        if s.get("done") or not s.get("note"):
            continue
        rows = sg.find("Reply", [["entity", "is", {"type": "Note", "id": s["note"]}]], ["content", "user"], order=[{"field_name": "id", "direction": "asc"}])
        yes = next((r for r in rows if (r.get("user") or {}).get("type") == "HumanUser"
                    and re.fullmatch(r"\W*(yes\W+)?(please\W+)?promote(\W+(it|please|this))*\W*", (r.get("content") or "").lower())), None)
        if not yes:
            continue
        s["done"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write(path, state)
        entry = add(root, _read(show / "supervisor" / "chain" / name), (yes["user"] or {}).get("name", ""))
        sg.create("Reply", {"entity": {"type": "Note", "id": s["note"]}, "content": f"Done. '{draft.flow_name(entry['name'])}' is in the studio library; the "
                            "planner offers it for similar shots from now on."})
        said.append(f"{s['shot']}: {entry['name']} was promoted")
    return said


def write_prompts(body: dict[str, Any], g: draft.Graph, old: dict[str, Any], ask: Callable[[str, dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
    """New prompts for every prompt node, for this shot's brief: {node: {"prompt": ...}}. Raises when the model leaves one out."""
    from . import revise  # noqa: PLC0415

    now = revise.prompt_nodes(g, old)
    text = (f"You are the artist on VFX shot {body['shot']}. The workflow below already works; it was made for another shot. Write its prompts again for this "
            f"shot, in the same style and detail. Describe what is seen, and mention nothing of the old shot.\n\nThis shot's order:\n{body.get('summary')}\n\n"
            f"The prompts of the old shot: {json.dumps(now, indent=1)}\n\nAnswer in JSON: prompts = the complete new prompt for every node, with the exact node "
            "names as above.")
    for _ in range(3):
        got = {p.get("node"): revise._text(p.get("prompt") or "") for p in ask(text, revise.FIELDS["reprompt"]).get("prompts") or []}  # noqa: SLF001
        if set(got) == set(now) and all(got.values()):
            return {k: {**old.get(k, {}), "prompt": v} for k, v in got.items()}
    raise ValueError(f"I couldn't write prompts for all of: {', '.join(now)}")
