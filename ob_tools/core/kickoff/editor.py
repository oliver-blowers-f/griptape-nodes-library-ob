"""Data for the Kickoff widgets: the shot CSV editor and the plan review cards.

The widgets only show and edit plain dicts; the nodes turn them into files with these helpers.
Stdlib only.
"""

from __future__ import annotations

import csv
import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any, Callable

from ob_tools.core.kickoff import plan as kp
from ob_tools.core.kickoff import references as kr
from ob_tools.core.kickoff import shots as ks
from ob_tools.core.kickoff.workdir import Workdir

CSV_COLUMNS = ["plate_path", "brief", "elements", "shot", "first_frame", "last_frame", "colourspace", "spend_cap_shot"]
TASK_LABELS = {t: v[0] for t, v in kp.FLOW_TASKS.items()}
OPTIONAL_TASKS = ("cleanup", "replace")  # the review card can switch these on and off


# --------------------------------------------------------------------------- shot CSV


def load_csv_rows(path: str) -> list[dict[str, str]]:
    """The CSV as editor rows (known columns only, aliases resolved). [] if the file is missing."""
    p = Path(os.path.expanduser(path or ""))
    if not path or not p.is_file():
        return []
    with p.open(newline="", encoding="utf-8-sig") as fh:
        reader = csv.DictReader(fh)
        keys = {f: ks._key(f) for f in (reader.fieldnames or [])}  # noqa: SLF001 - same alias rules
        out = []
        for raw in reader:
            rec = {keys[k]: (v or "").strip() for k, v in raw.items() if k in keys and keys[k] in CSV_COLUMNS}
            if any(rec.values()):
                out.append({c: rec.get(c, "") for c in CSV_COLUMNS})
    return out


def clean_rows(rows: Any) -> list[dict[str, str]]:
    out = []
    for r in rows or []:
        if not isinstance(r, dict):
            continue
        rec = {c: str(r.get(c) if r.get(c) is not None else "").strip() for c in CSV_COLUMNS}
        if any(rec.values()):
            out.append(rec)
    return out


def save_csv_rows(path: str, rows: list[dict[str, str]]) -> Path:
    """Write editor rows as the shot CSV. Columns nobody filled in are left out."""
    p = Path(os.path.expanduser(path))
    p.parent.mkdir(parents=True, exist_ok=True)
    rows = clean_rows(rows)
    cols = [c for c in CSV_COLUMNS if c in ("plate_path", "brief") or any(r.get(c) for r in rows)]
    tmp = p.with_suffix(p.suffix + ".tmp")
    with tmp.open("w", newline="", encoding="utf-8") as fh:
        w = csv.DictWriter(fh, fieldnames=cols, extrasaction="ignore")
        w.writeheader()
        w.writerows(rows)
    tmp.replace(p)
    return p


def preview_rows(rows: list[dict[str, str]], project_name: str, check_files: bool = True) -> list[dict[str, Any]]:
    """What Kickoff will make of each row: shot name, where the name came from, frames, problems."""
    rows = clean_rows(rows)
    if not rows:
        return []
    import tempfile  # noqa: PLC0415

    with tempfile.TemporaryDirectory() as d:
        tmp = save_csv_rows(str(Path(d) / "preview.csv"), rows)
        try:
            parsed = ks.read_rows(tmp)
        except ks.ShotCsvError as e:
            return [{"row": i + 1, "shot": "", "ok": False, "problems": [str(e)]} for i in range(len(rows))]
    problems: dict[int, list[str]] = {}
    if check_files:
        for r in parsed:
            if not ks.plate_exists(r.plate_path):
                problems.setdefault(r.row, []).append("plate not found")
    try:
        named = ks.plan_rows(parsed, project_name or "show", check_files=False)
    except ks.ShotCsvError as e:
        return [{"row": r.row, "shot": "", "ok": False, "problems": [str(e)]} for r in parsed]
    out = []
    for r in named:
        probs = problems.get(r.row, []) + list(r.warnings)
        if not r.brief:
            probs.append("no brief: only Denoise, Lens and Compositing")
        out.append({"row": r.row, "shot": r.shot, "source": r.shot_source, "scene": r.scene,
                    "elements": len(r.elements), "ok": not problems.get(r.row), "problems": probs})
    return out


# --------------------------------------------------------------------------- plan review


def stamp(plan: kp.Plan) -> str:
    """A short hash of what the planner wrote, so stale edits from an older plan are never applied."""
    d = plan.to_dict()
    d.pop("approved", None)
    for k in ("references", "missing_inputs", "delivery", "answers"):  # plans from before these existed keep their stamp
        if not d.get(k):
            d.pop(k, None)
    return hashlib.sha1(json.dumps(d, sort_keys=True).encode()).hexdigest()[:12]


def question_boxes(plan: kp.Plan) -> list[dict[str, str]]:
    """Every question with its reply, the answered ones the planner no longer asks included."""
    out = [{"question": a["question"], "answer": a["answer"]} for a in plan.answers]
    return out + [{"question": q, "answer": ""} for q in kr.open_questions(plan.questions, plan.answers)]


def plans_value(wd: Workdir) -> dict[str, Any]:
    """The review widget's value: one card per saved plan."""
    shots = {s.get("shot"): s for s in wd.read_project().get("shots", [])}
    cards = []
    for p in sorted(wd.plans.glob("*.plan.json")):
        plan = kp.load_plan(p)
        rec = shots.get(plan.shot, {})
        cards.append({
            "shot": plan.shot, "stamp": stamp(plan), "summary": plan.summary, "brief": rec.get("brief", ""),
            "frames": rec.get("frames"), "first_frame": rec.get("first_frame"), "last_frame": rec.get("last_frame"),
            "tasks": list(plan.tasks), "cleanup": list(plan.cleanup), "replace": list(plan.replace),
            "missing": [str(m.get("name")) for m in plan.missing_workflows], "confidence": plan.confidence,
            "questions": list(plan.questions), "warnings": list(plan.warnings), "approved": plan.approved,
            "references": [{"mention": r.get("mention", ""), "name": r.get("shot") or Path(str(r.get("path", ""))).name,
                            "path": r.get("path", "")} for r in plan.references],
            "inputs": [{k: m.get(k, "") for k in ("mention", "kind", "why", "required", "answer", "status", "detail")}
                       for m in plan.missing_inputs],
            "delivery": kr.delivery_text(plan.delivery),
            "qa": question_boxes(plan),
        })
    return {"plans": cards, "labels": TASK_LABELS, "order": list(kp.ORDER), "optional": list(OPTIONAL_TASKS),
            "project": wd.read_project().get("name", "")}


def _apply_card(plan: kp.Plan, card: dict[str, Any]) -> kp.Plan:
    lines = lambda v: [str(x).strip() for x in (v or []) if str(x).strip()]  # noqa: E731
    plan.cleanup = lines(card.get("cleanup"))
    plan.replace = lines(card.get("replace"))
    wanted = set(card.get("tasks") or plan.tasks) | set(kp.ALWAYS)
    if "replace" in wanted or "replace_look" in wanted:
        wanted |= {"replace", "replace_look"}
    if not plan.cleanup:
        wanted.discard("cleanup")
    if not plan.replace:
        wanted -= {"replace", "replace_look"}
    if not wanted & set(kp.ELEMENT_TASKS):
        wanted.discard("comp")
    known = set(plan.tasks) | {"cleanup", "replace", "replace_look"} | set(kp.ALWAYS)
    plan.tasks = kp.in_order([*(t for t in wanted if t in kp.ORDER and t in known), *(t for t in plan.tasks if t not in kp.ORDER)])
    plan.approved = bool(card.get("approved"))
    return plan


def apply_plans_value(wd: Workdir, value: Any, approve_all: bool = False, hold: set[str] | None = None,
                      size_of: Callable[[str], tuple[int, int]] | None = None) -> list[str]:
    """Save the widget's edits and approvals into the plan files. A card is only applied when its
    stamp matches the plan on disk (a replanned shot keeps its new plan). Every plan then has its
    references looked up again, so plans made before that existed, and shots added to the CSV since,
    are picked up without planning again. Returns notes."""
    project = wd.read_project()
    shots = [s for s in project.get("shots", []) if s.get("shot")]
    recs = {s["shot"]: s for s in shots}
    frames = int(project.get("test_frames") or 0) or None
    cards = {c.get("shot"): c for c in (value or {}).get("plans", []) if isinstance(c, dict)}
    hold = hold or set()
    notes = []
    for p in sorted(wd.plans.glob("*.plan.json")):
        plan = kp.load_plan(p)
        card = cards.get(plan.shot)
        if card and card.get("stamp") == stamp(plan):
            before = (plan.tasks, plan.cleanup, plan.replace)
            plan = _apply_card(plan, card)
            if (plan.tasks, plan.cleanup, plan.replace) != before:
                notes.append(f"{plan.shot}: edited in review")
            answers = {str(m.get("mention")): str(m.get("answer") or "") for m in card.get("inputs") or []}
            notes += kr.apply_answers(wd, plan, answers, shots, frames)
            replies = {str(q.get("question")): str(q.get("answer") or "") for q in card.get("qa") or []}
            if kr.apply_replies(plan, replies, time.strftime("%Y-%m-%dT%H:%M:%S")):
                notes.append(f"{plan.shot}: {len(plan.answers)} answer(s) saved")
                if plan.shot in recs:  # kept with the shot, so a new plan follows them too
                    recs[plan.shot]["answers"] = [dict(a) for a in plan.answers]
                    wd.update_project(shots=project["shots"])
        elif card:
            notes.append(f"{plan.shot}: plan changed since the review card was made; card ignored")
        rec = recs.get(plan.shot)
        if rec:
            known = (plan.delivery.get("plate") or [0, 0]) if plan.delivery else [0, 0]
            size = tuple(known) if all(known) else (size_of(rec["plate"]) if size_of and rec.get("plate") else (0, 0))
            kr.complete(plan, rec, shots, size)
        if approve_all and plan.shot not in hold:
            plan.approved = True
        if plan.shot in hold:
            plan.approved = False
        kp.save_plan(plan, p)
    return notes
