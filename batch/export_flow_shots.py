#!/usr/bin/env python3
"""Export a Flow project's shots to a run_batch CSV: plate path, colourspace, frame range, tasks,
task descriptions and the notes people left on those tasks. Read-only: changes nothing in Flow.

    ~/.csstudio-flow-venv/bin/python batch/export_flow_shots.py Pine -o pine_shots.csv

Also writes <out>_tasks.csv with one row per task (shot, task, step, status, description, notes).
Notes posted by API scripts (the bridge's own job reports) are left out unless --all-notes.
"""

from __future__ import annotations

import argparse
import csv
import sys
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import flow_bridge as fb  # noqa: E402

TASK_ORDER = ["denoise", "lens", "key", "roto", "cleanup", "comp"]


def task_rank(name: str) -> int:
    n = (name or "").lower()
    return next((i for i, k in enumerate(TASK_ORDER) if k in n), len(TASK_ORDER))


def one_line(text: str) -> str:
    return " ".join((text or "").split())


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("project", help="Flow project name or id")
    ap.add_argument("-o", "--out", default="flow_shots.csv")
    ap.add_argument("--config", default=str(fb.DEFAULT_CONFIG))
    ap.add_argument("--all-notes", action="store_true", help="include notes posted by API scripts too")
    args = ap.parse_args()

    cfg = fb.load_flow_config(Path(args.config))
    flow = fb.Flow(fb.connect(cfg), cfg, dry_run=True)
    sg = flow.sg
    proj = int(args.project) if args.project.isdigit() else args.project
    pfilter = ["project.Project.id", "is", proj] if isinstance(proj, int) else ["project.Project.name", "is", proj]

    shot_fields = ["code", "description"] + [
        f for f in (cfg.plate.get("field", ""), cfg.colourspace_field, cfg.first_frame_field, cfg.last_frame_field)
        if f and flow.has("Shot", f)
    ]
    shots = sg.find("Shot", [pfilter], shot_fields, order=[{"field_name": "code", "direction": "asc"}])

    desc_field = cfg.task_description_field if flow.has("Task", cfg.task_description_field) else ""
    tasks = sg.find("Task", [pfilter, ["entity", "type_is", "Shot"]],
                    ["content", "step.Step.code", "entity", "sg_status_list", *([desc_field] if desc_field else [])])

    notes_by_task: dict[int, list[str]] = defaultdict(list)
    if tasks:
        notes = sg.find("Note", [["tasks", "in", [{"type": "Task", "id": t["id"]} for t in tasks]]],
                        ["subject", "content", "tasks", "created_by", "created_at"],
                        order=[{"field_name": "created_at", "direction": "asc"}])
        for n in notes:
            by = n.get("created_by") or {}
            if not args.all_notes and by.get("type") == "ApiUser":
                continue
            text = one_line(" - ".join(x for x in (n.get("subject"), n.get("content")) if x))
            stamp = n["created_at"].strftime("%Y-%m-%d") if n.get("created_at") else ""
            entry = f"[{stamp} {by.get('name', '')}] {text}".strip()
            for t in n.get("tasks") or []:
                notes_by_task[t["id"]].append(entry)

    tasks_by_shot: dict[int, list[dict]] = defaultdict(list)
    for t in tasks:
        tasks_by_shot[(t.get("entity") or {}).get("id")].append(t)

    out = Path(args.out).expanduser()
    task_out = out.with_name(out.stem + "_tasks.csv")
    with out.open("w", newline="") as f, task_out.open("w", newline="") as tf:
        w = csv.DictWriter(f, fieldnames=fb.RESULT_COLUMNS)
        tw = csv.writer(tf)
        w.writeheader()
        tw.writerow(["shot", "plate_path", "task", "step", "status", "task_description", "notes"])
        for s in shots:
            plate = fb.local_path(s.get(cfg.plate.get("field", "")))
            ts = sorted(tasks_by_shot.get(s["id"], []), key=lambda t: (task_rank(t.get("content")), t["content"] or ""))
            descs, notes = [], []
            for t in ts:
                d = one_line(t.get(desc_field) or "") if desc_field else ""
                if d:
                    descs.append(f"{t['content']}: {d}")
                notes += [f"{t['content']}: {n}" for n in notes_by_task.get(t["id"], [])]
                tw.writerow([s["code"], plate, t["content"], t.get("step.Step.code") or "", t.get("sg_status_list") or "",
                             d, " | ".join(notes_by_task.get(t["id"], []))])
            w.writerow({
                "shot": s["code"],
                "plate_path": plate,
                "colourspace": s.get(cfg.colourspace_field) or "auto",
                "first_frame": s.get(cfg.first_frame_field) or "",
                "last_frame": s.get(cfg.last_frame_field) or "",
                "tasks": ";".join(t["content"] for t in ts),
                "task_description": " | ".join(descs),
                "notes": " | ".join(notes),
            })
    print(f"{len(shots)} shots, {len(tasks)} tasks -> {out} and {task_out}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except fb.BridgeError as e:
        print(f"error: {e}", file=sys.stderr)
        sys.exit(1)
