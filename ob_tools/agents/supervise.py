"""Supervisor pass over a Kickoff show: route every planned shot and hand it on.

    python -m ob_tools.agents.supervise /mnt/studio/shows/<show> [--all] [--submit]

Reads <show>/project.json + plans/<shot>.plan.json (Kickoff's output). By default only approved plans
are routed (--all routes every plan, for dry runs). Writes <show>/supervisor/:
  routes.json, report.md     what went where and why
  jobs/<shot>.json            farm job spec (tasks in order + per-task object lines) for batch/farm_chain.py
  questions.md                questions for the real supervisor
and sends work orders: artist build_task orders (one per missing workflow) and supervisor->human
questions. --resume carries on farm jobs that stopped for a look approval (resume.py). --submit also queues each farm job with farmq. Nothing is ever deleted or overwritten:
routes and reports get a timestamped name when one exists.
"""

from __future__ import annotations

import argparse
import json
import os
import shlex
import shutil
import subprocess
import sys
import time
from pathlib import Path

from . import orders, resume, roles
from .route import route_plan, task_description

try:  # Kickoff's own Flow task list (cleanup -> Cleanup Look + Cleanup Paint, removals folded into replace)
    from ob_tools.core.kickoff import library
    from ob_tools.core.kickoff import plan as kplan
    from ob_tools.core.kickoff.references import DELIVERY_RULE
except Exception:  # noqa: BLE001 - keep routing usable without the kickoff package
    kplan = None
    DELIVERY_RULE = "Deliver at the plate's resolution unless the brief names another."

OUTPUT_TEMPLATE = "{show}/work/{shot}/{task}/v###/{shot}_{task}.####.exr"


def _new(path: Path) -> Path:
    if not path.exists():
        return path
    return path.with_name(f"{path.stem}_{time.strftime('%Y%m%dT%H%M%S')}{path.suffix}")


def load_show(show: Path) -> tuple[dict, dict[str, dict]]:
    project = json.loads((show / "project.json").read_text())
    plans = {}
    for rec in project.get("shots", []):
        p = show / "plans" / f"{rec.get('shot')}.plan.json"
        if p.is_file():
            plans[rec["shot"]] = json.loads(p.read_text())
    return project, plans


def run_tasks(plan: dict) -> list[dict]:
    """The tasks the farm runs, in order, with descriptions, as Flow gets them from Kickoff
    (plan.flow_tasks): cleanup becomes cleanup_look -> cleanup_paint (Nano Banana + LTX) unless the shot is
    over LTX's 241 frames (legacy FLUX cleanup), and removals join the replace pair when there is one."""
    if kplan is not None:
        out = []
        for t in kplan.flow_tasks(kplan.Plan.from_dict(plan), descriptions_field="description"):
            if not t.get("missing_workflow") and not t.get("after_approval"):
                out.append({"task": t["batch_task"], "description": t.get("description") or "", **t.get("job", {})})
        return out
    return [{"task": t, "description": task_description(plan, t)} for t in plan.get("tasks") or []]


def whole_picture(plan: dict, rec: dict, name: str = "") -> dict:
    """For a new task that makes the whole picture: what follows it (the next new task, or comp), and how long it must be."""
    if kplan is None or not (whole := kplan.full_picture(kplan.Plan.from_dict(plan), name)):
        return {}
    generate = whole["kind"] == "generate"
    same_length = generate or not any(w in whole["name"].lower() for w in ("retime", "speed", "slow", "extend", "trim"))
    frames = int(whole.get("frames") or (plate_frames(rec) if same_length else 0) or 0)
    note = kplan.middle_note(kplan.Plan.from_dict(plan), name)
    if generate and frames and not whole["next"]:
        from . import comp  # noqa: PLC0415

        note += comp.price_hint(frames, plan.get("delivery") or {})
    then = {"kind": whole["kind"], "delivery": plan.get("delivery") or {}, "note": note, **({"next": whole["next"]} if whole["next"] else {})}
    ready = library.promoted().get(whole["name"]) if whole.get("promoted") else None
    if ready:  # made and approved before: this shot goes all the way to comp without a stop
        then.update(auto=True, note="")
    return {"then_comp": then, **({"frames": frames} if frames else {}), **({"promoted": ready} if ready else {})}


def plate_frames(rec: dict) -> int:
    """The plate's length: the frames on disk in the shot's range (a test plate has only its test frames)."""
    from ob_tools.core.reference import frames_on_disk  # noqa: PLC0415

    numbers = [n for n, _ in frames_on_disk(str(rec.get("plate") or "/nowhere/x.####.exr")) if n is not None]
    first, last = (int(rec.get(k) or 0) for k in ("first_frame", "last_frame"))
    return len([n for n in numbers if (not first or n >= first) and (not last or n <= last)]) or int(rec.get("frames") or 0)


def plan_inputs(plan: dict) -> dict:
    """What the plan found, was told, and still lacks: goes with every job and work order."""
    asked = plan.get("missing_inputs") or []
    return {
        "references": plan.get("references") or [],
        "notes": [{"mention": m["mention"], "note": m["answer"]} for m in asked if m.get("status") == "note"],
        "still_missing": [{"mention": m["mention"], "why": m.get("detail") or m.get("why", "")} for m in asked
                          if m.get("required", True) and m.get("status") not in ("found", "note")],
        "delivery": plan.get("delivery") or {},
        # For people and agents. Not added to a farm task's description: those tools read every line there
        # as an object to remove or replace.
        "answers": [{"question": a["question"], "answer": a["answer"]} for a in plan.get("answers") or []],
    }


def build_body(show: Path, rec: dict, plan: dict, m: dict, after: str = "", plate: str = "") -> dict:
    """The artist's build_task order for the new task `m`. `after` and `plate`: the new task before it and its approved picture."""
    shot, name, inputs = rec["shot"], str(m.get("name") or "new_task"), plan_inputs(plan)
    steps = [] if after else run_tasks(plan)  # the steps before it were done for the first new task
    return {
        "summary": (f"Build a Griptape workflow '{name}' for {shot}. Brief: {rec.get('brief', '')!r}. Why it's needed: {m.get('why', '')}. "
                    "Save workflows and renders as new versions in your work folder; give up with a "
                    "report if it can't be done within budget. " + DELIVERY_RULE
                    + (" The supervisor has answered questions about this shot: follow 'answers' below as "
                       "part of the brief." if inputs["answers"] else "")),
        **inputs, **whole_picture(plan, rec, name),
        "show_dir": str(show), "shot": shot, "task": name,
        "work_dir": str(show / "work" / shot / name),
        "plate": plate or rec.get("plate"), "plan_tasks": [s["task"] for s in steps], "plan_steps": steps, "workflow_spec": m,
        "budget_usd": rec.get("spend_cap_shot") or None, **({"follows": after} if after else {}),
    }


def job_spec(show: Path, rec: dict, plan: dict, route) -> dict:
    return {
        **plan_inputs(plan),
        "shot": rec["shot"], "show_dir": str(show), "plate": rec.get("plate"),
        "colourspace": rec.get("colourspace") or "auto",
        "first_frame": rec.get("first_frame") or "", "last_frame": rec.get("last_frame") or "",
        "pool": route.pool,
        "output_template": OUTPUT_TEMPLATE.replace("{show}", str(show)),
        "tasks": run_tasks(plan),
        "brief": rec.get("brief", ""),
        # Kickoff's Provision step writes the show's Flow config; farm_chain reports each task there.
        "flow": str(show / "flow_config.json") if (show / "flow_config.json").is_file() else "",
    }


def farmq_command(spec_path: Path, spec: dict, name: str = "") -> list[str]:
    farmq = os.environ.get("FARMQ") or shutil.which("farmq") or "/opt/csstudio/bin/farmq"
    runner = os.environ.get("FARM_CHAIN", "/opt/ob-tools/batch/farm_chain.py")
    py = os.environ.get("FARM_PYTHON", "/opt/csstudio/venv/bin/python")
    # one attempt: a failed chain may already have paid for generations, so never re-run it unasked
    attempts = os.environ.get("FARM_CHAIN_ATTEMPTS", "1")
    return [*shlex.split(farmq), "submit", "--pool", spec["pool"], "--name", name or f"{spec['shot']}_chain",
            "--attempts", attempts,
            "--cwd", spec["show_dir"], "--", py, runner, str(spec_path)]


def supervise(show: Path, root: Path, routed_all: bool = False, submit: bool = False,
              history: dict | None = None, resubmit: bool = False) -> dict:
    """Route the show's (approved) plans. What was handed on before (a farm job queued, an artist order or a
    question sent) is remembered in supervisor/handed.json and not sent again unless `resubmit`, so running
    the Kickoff canvas again after approving one more shot only hands on that shot."""
    project, plans = load_show(show)
    out = show / "supervisor"
    (out / "jobs").mkdir(parents=True, exist_ok=True)
    handed_path = out / "handed.json"
    handed = json.loads(handed_path.read_text()) if handed_path.is_file() else {}
    skipped: list[str] = []

    def done_before(key: str) -> bool:
        if key in handed and not resubmit:
            skipped.append(f"{key} (handed on {handed[key].get('when', '')})")
            return True
        return False

    def mark(key: str, **info) -> None:
        handed[key] = {"when": time.strftime("%Y-%m-%dT%H:%M:%S"), **info}
    recs = {r["shot"]: r for r in project.get("shots", []) if r.get("shot")}
    routes, questions, sent, submitted = [], [], [], []
    for shot, plan in sorted(plans.items()):
        if not routed_all and not plan.get("approved"):
            continue
        rec = recs.get(shot, {"shot": shot})
        r = route_plan(plan, history)
        r.tasks = [t["task"] for t in run_tasks(plan)]  # as they run (Flow's task list)
        inputs = plan_inputs(plan)
        for m in inputs["still_missing"]:
            r.questions.append(f"Still needed: '{m['mention']}' ({m['why']}). Fill it in on the shot's card in Review Plans.")
            r.reasons.append(f"approved without '{m['mention']}'")
        routes.append(r.to_dict())
        for q in r.questions:
            questions.append(f"- **{shot}**: {q}")
        if r.route == "farm":
            if submit and done_before(f"farm:{shot}"):
                continue
            spec = job_spec(show, rec, plan, r)
            spec_path = _new(out / "jobs" / f"{shot}.json")
            spec_path.write_text(json.dumps(spec, indent=2))
            if submit:
                cmd = farmq_command(spec_path, spec)
                p = subprocess.run(cmd, capture_output=True, text=True)
                submitted.append({"shot": shot, "cmd": cmd, "rc": p.returncode, "out": (p.stdout + p.stderr)[-500:]})
                if p.returncode == 0:
                    mark(f"farm:{shot}", spec=str(spec_path), farmq=(p.stdout or "").strip()[-200:])
        elif r.route == "artist":
            # new tasks that each make the whole picture run one after the other: resume.py sends the next one
            for m in r.missing[:1] if whole_picture(plan, rec) else r.missing:
                name = str(m.get("name") or "new_task")
                if done_before(f"artist:{shot}:{name}"):
                    continue
                body = build_body(show, rec, plan, m)
                Path(body["work_dir"]).mkdir(parents=True, exist_ok=True)
                sent.append(orders.send(root, "supervisor", "artist", "build_task", body))
                mark(f"artist:{shot}:{name}", order=str(sent[-1]))
        else:  # supe
            if done_before(f"human:{shot}"):
                continue
            sent.append(orders.send(root, "supervisor", "human", "question", {
                "summary": f"{shot}: the plan needs your answer before anything runs.",
                "show_dir": str(show), "shot": shot, "questions": r.questions, "reasons": r.reasons}))
            mark(f"human:{shot}", order=str(sent[-1]))
    handed_path.write_text(json.dumps(handed, indent=2))
    stamp = time.strftime("%Y-%m-%d %H:%M")
    _new(out / "routes.json").write_text(json.dumps({"when": stamp, "routes": routes, "orders": sent,
                                                     "submitted": submitted}, indent=2))
    if questions:
        _new(out / "questions.md").write_text(f"# Questions for the supervisor ({stamp})\n\n" + "\n".join(questions) + "\n")
    lines = [f"# Supervisor routing, {project.get('project_name') or show.name} ({stamp})", "",
             "| Shot | Route | Pool | Tasks | Why | Score |", "| --- | --- | --- | --- | --- | --- |"]
    for r in routes:
        lines.append(f"| {r['shot']} | {r['route']} | {r['pool'] if r['route'] == 'farm' else ''} | "
                     f"{', '.join(r['tasks'])} | {'; '.join(r['reasons'])} | {r['score']} |")
    _new(out / "report.md").write_text("\n".join(lines) + "\n")
    return {"routes": routes, "orders": sent, "submitted": submitted, "out": str(out), "skipped": skipped}


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(prog="csstudio-supervise")
    ap.add_argument("show")
    ap.add_argument("--root", default=None)
    ap.add_argument("--all", action="store_true", help="route unapproved plans too (dry runs)")
    ap.add_argument("--submit", action="store_true", help="queue farm jobs with farmq")
    ap.add_argument("--resubmit", action="store_true", help="hand on shots again that were handed on before")
    ap.add_argument("--resume", action="store_true", help="queue the rest of farm jobs whose look is approved in Flow")
    ap.add_argument("--watch", action="store_true", help="with --resume: keep checking")
    ap.add_argument("--start", action="store_true", help="with --resume: start the watcher in the background")
    ap.add_argument("--every", type=float, default=resume.EVERY, help="with --watch: seconds between checks")
    a = ap.parse_args(argv)
    if a.resume:
        return resume.main(Path(a.show), a.watch, a.start, a.every)
    root = Path(a.root) if a.root else roles.studio_root()
    res = supervise(Path(a.show), root, a.all, a.submit, resubmit=a.resubmit)
    for k in res["skipped"]:
        print(f"already handed on, skipped: {k}")
    for r in res["routes"]:
        print(f"{r['shot']}: {r['route']} ({'; '.join(r['reasons'])})")
    print(f"orders: {len(res['orders'])}, farm jobs queued: {len(res['submitted'])}, files: {res['out']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
