"""The QC agent: looks at a comp once a person approved it.

    qc_order(order, root)   a `qc_task` order, on the artist machine: measures every frame, and Qwen looks at some of them
    poll(show, root, sg)    the show's watcher: sends those orders, and posts what they found on the QC task in Flow

Measured faults decide pass or fail. What Qwen sees is only passed on as "worth a look": a small local model is wrong too often
to fail a shot. A failed QC also puts a note on Compositing, and that thread works like any other (budget.py): nothing is made
again until a person says go. All of it is free.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from . import budget, comp, orders, roles
from .resume import _batch_imports, _read, _write, studio_path

LOOK = ("I see nothing wrong in the frames I looked at.", "Worth a look (my eyes can be wrong): ")
HOLD = ("hld", "rev")  # a failed QC waits for a person: On Hold where the site has it


def _pictures(current: str, wanted: list[int], folder: Path) -> list[tuple[int, Path]]:
    from . import revise  # noqa: PLC0415

    out = []
    for number, img in revise._view(current, set(wanted)):  # noqa: SLF001
        img.thumbnail((1280, 1280))
        path = folder / f"qc_{number}.jpg"
        img.save(path, quality=88)
        out.append((number, path))
    return out


def _look(ask: Callable, brief: str, shown: list[tuple[int, Path]]) -> list[dict[str, Any]]:
    fields = {"faults": {"type": "array", "items": {"type": "object", "required": ["frame", "fault"], "properties": {
        "frame": {"type": "integer"}, "fault": {"type": "string"}}}}}
    got = ask("You do quality control on a finished VFX shot. The pictures are frames " + ", ".join(str(n) for n, _ in shown)
              + f" of it, in that order. The brief: {brief or '(none)'}\nList only clear technical faults a viewer would notice: warped or melted objects, "
              "doubled edges, seams, smears, text or watermarks, borders, a part of the picture missing. Don't comment on style, grain, or whether the brief is "
              "met. An empty list is the normal answer.\nAnswer in JSON: faults = a list of {frame, fault (under 12 words)}.", fields)
    real = {n for n, _ in shown}
    return [f for f in got.get("faults") or [] if f.get("frame") in real and str(f.get("fault") or "").strip()][:5]


def qc_order(order: dict[str, Any], root: Path, ask: Callable | None = None) -> dict[str, Any]:
    from ob_tools.core import qc  # noqa: PLC0415

    from . import revise  # noqa: PLC0415

    body = order["body"]
    folder = Path(body["work_dir"]) / f"{time.strftime('%Y%m%dT%H%M%S')}_{order['id'][-6:]}"
    folder.mkdir(parents=True)
    pairs, current = body.get("path_map") or [], body["current"]
    rows = qc.check(current, length=int(body.get("length") or 0), size=tuple(body["size"]) if body.get("size") else None, plate=body.get("plate") or "",
                    clean=body.get("clean") or "", grain=body.get("grain") or "medium", local=lambda p: studio_path(p, pairs),
                    scripts=sorted(Path(current).parent.glob("*.nk")))
    numbers = revise.frame_numbers(current)
    flagged = [n for r in rows if r["ok"] is False for n in r["frames"] if n in numbers]
    shown, faults, eyes = [], [], ""
    try:
        wanted = [*dict.fromkeys([*flagged[:4], *([numbers[0], numbers[len(numbers) // 2], numbers[-1]] if numbers else [])])]
        shown = _pictures(current, wanted, folder)
        cfg = roles.load("artist", root)
        ask = ask or (lambda q, fields: revise._qwen(cfg, q, [p for _, p in shown], fields))  # noqa: SLF001
        faults = _look(ask, body.get("brief") or "", shown)
    except Exception as e:  # noqa: BLE001 - the measurements stand without it
        eyes = f"The picture check didn't run ({type(e).__name__})."
    keep = {*flagged, *(f["frame"] for f in faults)}
    failed = [r for r in rows if r["ok"] is False]
    result = {"passed": not failed, "checks": rows, "faults": faults, "eyes": eyes, "pictures": [str(p) for n, p in shown if n in keep][:6]}
    (folder / "qc.json").write_text(json.dumps(result, indent=2))
    return {"status": "done", "summary": f"QC {'passed' if not failed else 'found ' + ', '.join(r['name'].lower() for r in failed)}", "qc": result}


# ------------------------------------------------------------------ Flow
def report(q: dict[str, Any], version: str) -> str:
    mark = {True: "PASS", False: "FAIL", None: "LOOK"}
    faults = [r for r in q["checks"] if r["ok"] is False]
    lines = [f"QC {'passed' if q['passed'] else 'failed'}: {version}", "", *(f"{mark[r['ok']]}  {r['name']}: {r['said']}" for r in q["checks"]), ""]
    seen = "; ".join(f"frame {f['frame']}: {f['fault']}" for f in q["faults"])
    lines.append(q["eyes"] or (LOOK[1] + seen if seen else LOOK[0]))
    if faults:
        lines += ["", "The plan for a fix is in my note on Compositing. Nothing is made again until you say go there."]
    return "\n".join(lines)


def plan(q: dict[str, Any]) -> tuple[str, list[dict[str, Any]]]:
    """(what I'd do about the faults, the free options that can start on a go)."""
    bad = [r for r in q["checks"] if r["ok"] is False]
    found = "QC found: " + "; ".join(f"{r['name'].lower()}: {r['said']}" for r in bad) + "."
    if [r["name"] for r in bad] == ["Grain"]:
        return found + " My plan: put the plate's own grain on again. The picture and its HDR stay as they are.", [
            {"label": "new grain", "usd": 0.0, "choice": {"fix": "finish", "hdr": False, "grain": "medium", "understood": "QC found the wrong amount of grain.",
                                                           "why": "Only the grain is off."}}]
    return found + " Tell me what you'd like, or reply 'go' and I'll work out a plan with its price.", []


def _status(sg: Any, task_id: int, wanted: tuple[str, ...]) -> None:
    for s in wanted:
        try:
            sg.update("Task", task_id, {"sg_status_list": s})
            return
        except Exception:  # noqa: BLE001 - not every site has every status
            continue


def _flow(show: Path) -> tuple[str, list[str]]:
    cfg = json.loads((show / "flow_config.json").read_text())
    return cfg["projects"][0], list(cfg.get("approved_statuses") or ["apr", "fin"])


def poll(show: Path, root: Path, sg: Any) -> list[str]:
    from .feedback import find_job, path_pairs  # noqa: PLC0415 - feedback uses this module

    _batch_imports()
    import flow_bridge as fb  # noqa: PLC0415

    project, approved = _flow(show)
    path = show / "supervisor" / "qc.json"
    state, said = _read(path), []
    said += _answers(show, root, sg, state, path)
    tasks: dict[str, dict[str, Any]] = {}
    for t in sg.find("Task", [["project.Project.name", "is", project], ["content", "in", ["QC", comp.FLOW_TASK]]], ["content", "entity", "sg_status_list", "project"]):
        if (t.get("entity") or {}).get("name"):
            tasks.setdefault(t["entity"]["name"], {})[t["content"]] = t
    pairs = path_pairs(show)
    for shot, pair in tasks.items():
        done, mine = pair.get(comp.FLOW_TASK), pair.get("QC")
        if not done or not mine or done["sg_status_list"] not in approved or mine["sg_status_list"] == "omt":
            continue
        versions = sg.find("Version", [["sg_task", "is", {"type": "Task", "id": done["id"]}]], ["code", "sg_path_to_frames", "sg_status_list"],
                           order=[{"field_name": "id", "direction": "asc"}])
        chosen = ([v for v in versions if v.get("sg_status_list") in approved] or versions)[-1:]
        if not chosen:
            continue
        current = studio_path(fb.local_path(chosen[0].get("sg_path_to_frames")), pairs)
        if not current or (state.get(shot) or {}).get("path") == current:
            continue
        made = find_job(show, shot, current)
        job = next((t for t in made[0]["spec"]["tasks"] if t["task"] == made[1]["task"]), {}) if made else {}
        own = job.get("comp") or {}
        size = own.get("delivery") or {}
        rec = next((r for r in _read(show / "project.json").get("shots") or [] if r.get("shot") == shot), {})
        from .supervise import plate_frames  # noqa: PLC0415 - supervise uses the watcher

        length = int((job.get("entry") or {}).get("frames") or 0) or plate_frames(rec)
        body = {"summary": f"QC {shot}", "show_dir": str(show), "shot": shot, "task": "qc", "work_dir": str(show / "work" / shot / "qc"), "current": current,
                "length": length, "size": [size["width"], size["height"]] if size.get("width") and size.get("height") else None, "plate": rec.get("plate") or "",
                "clean": comp.denoised(show, shot), "grain": own.get("grain") or "medium", "path_map": pairs, "brief": rec.get("brief") or ""}
        oid = orders.send(root, "supervisor", "artist", "qc_task", body)
        state[shot] = {"path": current, "order": oid, "qc_task": mine["id"], "comp_task": done["id"], "version": chosen[0]["code"], "version_id": chosen[0]["id"]}
        _write(path, state)
        sg.update("Task", mine["id"], {"sg_status_list": budget.GOING})
        said.append(f"{shot}: {chosen[0]['code']} is approved, QC is checking it")
    return said


def _answers(show: Path, root: Path, sg: Any, state: dict[str, Any], path: Path) -> list[str]:
    said = []
    for shot, s in state.items():
        order = _read(orders.inbox(root, "artist", "done") / f"{s.get('order')}.json")
        if s.get("posted") or not order:
            continue
        s["posted"] = time.strftime("%Y-%m-%dT%H:%M:%S")
        _write(path, state)  # before Flow: a report is never posted twice
        row = sg.find("Task", [["id", "is", s["qc_task"]]], ["project", "entity"])[0]
        base = {"project": row.get("project"), "note_links": [row["entity"]] if row.get("entity") else []}
        q = (order.get("result") or {}).get("qc")
        if not q:
            sg.create("Note", {**base, "subject": f"{shot}: QC couldn't run", "tasks": [{"type": "Task", "id": s["qc_task"]}],
                               "content": f"QC couldn't check {s['version']}: {(order.get('result') or {}).get('summary') or 'the agent stopped early'}."})
            _status(sg, s["qc_task"], HOLD)
            said.append(f"{shot}: QC couldn't run")
            continue
        note = sg.create("Note", {**base, "subject": f"{shot}: QC {'passed' if q['passed'] else 'failed'}", "content": report(q, s["version"]),
                                  "tasks": [{"type": "Task", "id": s["qc_task"]}]})
        for p in q["pictures"]:
            try:
                sg.upload("Note", note["id"], p, field_name="attachments")
            except Exception as e:  # noqa: BLE001 - the report stands without them
                said.append(f"{shot}: a QC picture couldn't be uploaded ({type(e).__name__})")
        _status(sg, s["qc_task"], ("rev",) if q["passed"] else HOLD)
        said.append(f"{shot}: QC {'passed' if q['passed'] else 'failed'}")
        if not q["passed"]:
            _propose(show, sg, shot, s, q, base)
    return said


def _propose(show: Path, sg: Any, shot: str, s: dict[str, Any], q: dict[str, Any], base: dict[str, Any]) -> None:
    """A note on Compositing with what I'd do; its thread is the one every plan has (budget.py)."""
    text, options = plan(q)
    body = {"summary": f"Revise {shot} {comp.FLOW_TASK} after QC", "show_dir": str(show), "shot": shot, "task": "comp", "flow_task": comp.FLOW_TASK,
            "work_dir": str(show / "work" / shot / "comp"), "version": s["version"], "current": s["path"],
            "notes": [{"id": 0, "by": "QC", "text": re.sub(r" (My plan|Tell me).*", "", text), "version": s["version"], "drawings": []}]}
    content = budget.message(show, shot, text, options, plan=True) if options else text + " Nothing runs until then."
    note = sg.create("Note", {**base, "subject": f"{shot}: QC found something in {s['version']}", "content": content,
                              "tasks": [{"type": "Task", "id": s["comp_task"]}]})
    body["notes"][0]["id"] = note["id"]
    budget.park(show, sg, f"qc_{s['order']}", {
        "needs_go": True, "keep_status": True, "plan": text, "shot": shot, "task_id": s["comp_task"], "version_id": s["version_id"], "note_id": note["id"], "after": 0,
        "options": options, "body": body, "order": {"task_id": s["comp_task"], "version_id": s["version_id"], "task": comp.FLOW_TASK, "shot": shot, "notes": [note["id"]]}})
