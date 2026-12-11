"""The shot planner: turn a brief (plus the plate and its elements) into a task plan.

A vision agent (a Griptape Describe Image or Agent node with Claude) gets `instructions(...)` and a
contact sheet of the plate, and replies with one JSON object. `read_plan` checks that reply and
fills in what is always true (Denoise, Lens, Compositing; task order). `flow_tasks` turns a plan
into the Flow tasks the bridge runs, with the same names, steps and dependencies as the Pine
templates, and the plan's object lines as each task's Description.

Stdlib only.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

ALWAYS = ("denoise", "lens_distortion", "comp")
ORDER = ("denoise", "lens_distortion", "cleanup", "replace_look", "replace", "key", "roto", "comp")

# batch task id -> (Flow task name, Flow step, upstream batch task ids)
FLOW_TASKS: dict[str, tuple[str, str, tuple[str, ...]]] = {
    "denoise": ("Denoise", "Denoise", ()),
    "lens_distortion": ("Lens", "Lens", ("denoise",)),
    "cleanup": ("Cleanup", "Cleanup", ("lens_distortion",)),
    "replace_look": ("Replacement Look", "Replacement Look", ("lens_distortion",)),
    "replace": ("Object Replacement", "Object Replacement", ("replace_look",)),
    # Cleanup runs on the replacement workflows (Nano Banana still -> LTX); not creative, so no wait
    "cleanup_look": ("Cleanup Look", "Cleanup", ("lens_distortion",)),
    "cleanup_paint": ("Cleanup Paint", "Cleanup", ("cleanup_look",)),
    "key": ("Key", "Key", ("lens_distortion",)),
    "roto": ("Roto", "Roto", ("lens_distortion",)),
    "comp": ("Compositing", "Comp", ()),  # upstream = every element task in the plan
}
ELEMENT_TASKS = ("cleanup", "cleanup_paint", "replace", "key", "roto")
LTX_MAX_FRAMES = 241
MODERATION_SWAPS = {
    r"\bblood(y)?\b": "red stain", r"\bgore\b": "red stain", r"\bwound\b": "mark", r"\bcorpse\b": "figure",
    r"\bgun\b": "prop", r"\bweapon\b": "prop", r"\bknife\b": "blade prop", r"\bkill(ed|ing)?\b": "",
}

INSTRUCTIONS = """\
You are the VFX prep supervisor planning shot {shot} for CS Studio's automatic prep pipeline. \
Decide which tasks this shot needs, and write the exact object lines the task tools run on.

The image shows frames {frames} of the plate (first, middle and last, top to bottom). \
The plate is {width}x{height}, {frame_count} frames.

BRIEF (from the client or producer):
<<<
{brief}
>>>

ELEMENTS supplied with this shot (extra files: clean plates, replacement skies or objects, \
references, witness cameras):
{elements}

TASKS available (id: what it does):
- denoise: always run first. Removes grain for the later steps.
- lens_distortion: always run. Undistorts the plate; Compositing redistorts at the end.
- cleanup: REMOVES objects and fills in behind them (a hero still with the objects removed, carried \
through the shot by LTX; no approval needed). Lines: "name: prompt".
- replace_look: first half of object REPLACEMENT: changes an object's look on one hero still, for \
approval. Lines: "name: prompt | change". Always paired with replace.
- replace: second half of object replacement: carries the approved look through the shot \
(LTX video edit). Same lines as replace_look. Only for shots of at most {ltx_max} frames and \
at most 1920x1080 after resizing.
- comp: run last whenever there is an element (cleanup, replacement, key, roto). Comps every element back over the plate, redistorts and regrains. A prep-only shot (no element) ends at lens_distortion.
{extra_tasks}
PROJECT MEMORY (house rules and lessons from earlier shots; follow them):
<<<
{memory}
>>>

Rules for object lines:
- name: lower case snake_case, 1-3 words, unique in the shot.
- prompt: 2-4 plain everyday words naming the visible thing as it looks (colour, material, shape), \
plus left/right/top/bottom when there are several alike. Never describe one object by another, \
never mention its surroundings ("in the water"), no verbs.
- One connected structure is one object, named as the whole thing ("railway track", "light stand").
- Never use violent or graphic words (blood, gore, weapon): describe by look ("red stain", "prop").
- change (replace lines only): one sentence describing the result as a photographer would: the \
material, colour, finish and surface detail the brief implies (worn, matte, glossy, natural creases), \
so it reads as real, not plastic. Stay inside the brief: add nothing it didn't ask for.
- Use an element when the brief points to it: say how in "elements" (e.g. "sky_v002.exr: \
replacement sky for the comp"). An element you can't place goes in "questions".

If the brief needs work none of the available tasks does (a sky replacement, a key, a roto, a \
retime, a grade), add it to "missing_workflows" with a short build spec, and still plan the tasks \
that do apply.

Reply with ONLY one JSON object, no code fence, exactly these keys:
{{
  "shot": "{shot}",
  "summary": "one sentence: what will be done to this shot",
  "tasks": ["denoise", "lens_distortion", ..., "comp"],
  "cleanup": ["name: prompt", ...],
  "replace": ["name: prompt | change", ...],
  "elements": {{"<file name>": "how it is used"}},
  "missing_workflows": [{{"name": "sky_replace", "why": "...", "inputs": ["plate", "sky element"], \
"outputs": ["sky layer EXR"], "nodes": ["nodes you expect it needs"]}}],
  "confidence": "high" | "medium" | "low",
  "questions": ["anything unclear in the brief"]
}}\
"""


class PlanError(ValueError):
    pass


@dataclass
class Plan:
    shot: str
    summary: str = ""
    tasks: list[str] = field(default_factory=list)
    cleanup: list[str] = field(default_factory=list)
    replace: list[str] = field(default_factory=list)
    elements: dict[str, str] = field(default_factory=dict)
    missing_workflows: list[dict[str, Any]] = field(default_factory=list)
    confidence: str = "medium"
    questions: list[str] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    approved: bool = False
    frame_count: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {k: getattr(self, k) for k in self.__dataclass_fields__}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Plan":
        known = {k: data[k] for k in cls.__dataclass_fields__ if k in data}
        return cls(**known)


def instructions(shot: str, brief: str, frames: list[int], width: int, height: int, frame_count: int,
                 elements: list[str], memory: str = "", extra_tasks: dict[str, str] | None = None,
                 template: str = INSTRUCTIONS) -> str:
    el = "\n".join(f"- {Path(e).name}" for e in elements) or "(none)"
    extra = "".join(f"- {k}: {v}\n" for k, v in (extra_tasks or {}).items())
    return template.format(
        shot=shot, brief=brief.strip() or "(no brief: plan only denoise and lens_distortion)",
        frames=", ".join(str(f) for f in frames), width=width, height=height, frame_count=frame_count,
        elements=el, extra_tasks=extra, memory=memory.strip() or "(none yet)", ltx_max=LTX_MAX_FRAMES,
    )


def _json_block(text: str) -> dict[str, Any]:
    t = (text or "").strip()
    t = re.sub(r"^```(?:json)?\s*|\s*```$", "", t, flags=re.IGNORECASE | re.MULTILINE).strip()
    start, end = t.find("{"), t.rfind("}")
    if start < 0 or end <= start:
        raise PlanError("the planner's reply has no JSON object")
    try:
        data = json.loads(t[start: end + 1])
    except json.JSONDecodeError as e:
        raise PlanError(f"the planner's reply is not valid JSON: {e}") from e
    if not isinstance(data, dict):
        raise PlanError("the planner's reply is not a JSON object")
    return data


def safe_words(line: str) -> tuple[str, bool]:
    """Swap words Griptape Cloud moderation refuses. Returns (line, changed)."""
    out = line
    for pat, rep in MODERATION_SWAPS.items():
        out = re.sub(pat, rep, out, flags=re.IGNORECASE)
    out = re.sub(r"\s{2,}", " ", out).strip()
    return out, out != line


_LINE = re.compile(r"^\s*([a-z][a-z0-9_]{0,40})\s*:\s*(.+?)\s*$")


def _lines(values: Any, need_change: bool, what: str, warnings: list[str]) -> list[str]:
    if isinstance(values, str):
        values = [v for v in values.splitlines() if v.strip()]
    out: list[str] = []
    seen: set[str] = set()
    for raw in values or []:
        line, changed = safe_words(str(raw))
        if changed:
            warnings.append(f"{what}: reworded for moderation: '{raw}' -> '{line}'")
        m = _LINE.match(line)
        if not m:
            raise PlanError(f"{what} line '{raw}' is not 'name: prompt'")
        name, rest = m.group(1), m.group(2)
        if need_change and "|" not in rest:
            raise PlanError(f"{what} line '{raw}' needs '| change' after the prompt")
        if name in seen:
            raise PlanError(f"{what}: name '{name}' is used twice")
        seen.add(name)
        out.append(f"{name}: {rest}")
    return out


def read_plan(text: str, shot: str, available: set[str], frame_count: int | None = None,
              size: tuple[int, int] | None = None) -> Plan:
    """Check the planner's reply and complete it.

    `available` = batch task ids that have a workflow. Tasks the plan asks for that don't exist are
    moved to missing_workflows. Always-tasks are added, order fixed, replace_look/replace kept as a
    pair, replacement refused (with a warning) for shots LTX can't take.
    """
    data = _json_block(text)
    warnings: list[str] = []
    plan = Plan(shot=shot, frame_count=frame_count)
    plan.summary = str(data.get("summary") or "").strip()
    plan.cleanup = _lines(data.get("cleanup"), False, "cleanup", warnings)
    plan.replace = _lines(data.get("replace"), True, "replace", warnings)
    plan.elements = {str(k): str(v) for k, v in (data.get("elements") or {}).items()}
    plan.missing_workflows = [m if isinstance(m, dict) else {"name": str(m)} for m in data.get("missing_workflows") or []]
    plan.confidence = str(data.get("confidence") or "medium").lower()
    if plan.confidence not in ("high", "medium", "low"):
        plan.confidence = "medium"
    plan.questions = [str(q) for q in data.get("questions") or [] if str(q).strip()]

    wanted = {str(t).strip().lower() for t in data.get("tasks") or []}
    wanted |= set(ALWAYS)
    if plan.cleanup:
        wanted.add("cleanup")
    if plan.replace:
        wanted |= {"replace_look", "replace"}
    if wanted & {"replace", "replace_look"}:
        wanted |= {"replace_look", "replace"}
    if "cleanup" in wanted and not plan.cleanup:
        warnings.append("cleanup was planned with no object lines; dropped")
        wanted.discard("cleanup")
    if {"replace", "replace_look"} & wanted and not plan.replace:
        warnings.append("replacement was planned with no object lines; dropped")
        wanted -= {"replace", "replace_look"}
    if "replace" in wanted and frame_count and frame_count > LTX_MAX_FRAMES:
        warnings.append(f"object replacement refused: {frame_count} frames is over LTX's {LTX_MAX_FRAMES}")
        wanted -= {"replace", "replace_look"}
        plan.questions.append(f"Replacement asked for, but the shot is {frame_count} frames (LTX takes {LTX_MAX_FRAMES}).")
    missing_names = {m.get("name") for m in plan.missing_workflows}
    for t in sorted(wanted - available):
        if t not in FLOW_TASKS and t not in missing_names:
            plan.missing_workflows.append({"name": t, "why": "asked for in the plan; no workflow yet"})
        elif t in FLOW_TASKS and t not in missing_names:
            plan.missing_workflows.append({"name": t, "why": "this task has no workflow yet"})
    if not wanted & set(ELEMENT_TASKS) - {"replace_look"}:
        wanted.discard("comp")  # nothing to comp: a prep-only shot ends at Lens
    plan.tasks = [t for t in ORDER if t in wanted and t in available] + sorted(
        t for t in wanted if t in available and t not in ORDER)
    plan.warnings = warnings
    if plan.questions and plan.confidence == "high":
        plan.confidence = "medium"
    return plan


def removal_line(line: str) -> str:
    """A cleanup line ('bug: small dark beetle') as a replacement line that removes the object."""
    name, _, prompt = line.partition(":")
    prompt = prompt.split("|")[0].strip()
    return f"{name.strip()}: {prompt} | remove the {prompt} and fill in the background where it was"


def cleanup_on_ltx(plan: Plan) -> bool:
    """Cleanup runs on the replacement workflows (Cleanup Look -> Cleanup Paint) when LTX can take
    the shot; longer shots keep the older FLUX Cleanup workflow."""
    return not plan.frame_count or plan.frame_count <= LTX_MAX_FRAMES


def run_tasks(plan: Plan) -> list[str]:
    """The plan's batch tasks as they run in Flow. Cleanup becomes Cleanup Look -> Cleanup Paint (no
    approval wait); with a replacement in the same shot the removals join the replacement instead,
    so one LTX pass (chained, removals first) does both and the look is approved once."""
    planned = [t for t in plan.tasks if t in FLOW_TASKS]
    if "cleanup" not in planned or not cleanup_on_ltx(plan):
        return planned
    out: list[str] = []
    for t in planned:
        if t != "cleanup":
            out.append(t)
        elif "replace" not in planned:
            out += ["cleanup_look", "cleanup_paint"]
    return out


def flow_tasks(plan: Plan, descriptions_field: str = "sg_description") -> list[dict[str, Any]]:
    """The Flow tasks for a plan, in run order: name, step, upstream names, description, first status."""
    out: list[dict[str, Any]] = []
    planned = run_tasks(plan)
    folded = "cleanup" in plan.tasks and "cleanup" not in planned and "replace" in planned
    for t in planned:
        name, step, ups = FLOW_TASKS[t]
        if t == "comp":
            ups = tuple(u for u in planned if u in ELEMENT_TASKS) or ("lens_distortion",)
        desc = ""
        if t == "cleanup":
            desc = "\n".join(plan.cleanup)
        elif t in ("cleanup_look", "cleanup_paint"):
            desc = "\n".join(removal_line(c) for c in plan.cleanup)
        elif t in ("replace_look", "replace"):
            desc = "\n".join([*(removal_line(c) for c in plan.cleanup if folded), *plan.replace])
        out.append({
            "batch_task": t, "name": name, "step": step,
            "upstream": [FLOW_TASKS[u][0] for u in ups if u in planned],
            descriptions_field: desc,
            "status": "csq" if t == "denoise" else "wtg",
        })
    for m in plan.missing_workflows:
        out.append({"batch_task": m.get("name", ""), "name": str(m.get("name", "")).replace("_", " ").title(),
                    "step": "", "upstream": ["Lens"], descriptions_field: m.get("why", ""), "status": "wtg",
                    "missing_workflow": True})
    return out


def save_plan(plan: Plan, path: Path) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(plan.to_dict(), indent=2) + "\n")
    return path


def load_plan(path: Path) -> Plan:
    return Plan.from_dict(json.loads(Path(path).read_text()))


def review_table(plans: list[Plan]) -> str:
    """A Markdown table of all plans for the Review Plans node."""
    rows = ["| Shot | Tasks | Objects | Missing | Confidence | Questions |", "| --- | --- | --- | --- | --- | --- |"]
    for p in plans:
        objs = "; ".join(p.cleanup + p.replace) or "-"
        miss = ", ".join(str(m.get("name")) for m in p.missing_workflows) or "-"
        tasks = ", ".join(FLOW_TASKS[t][0] if t in FLOW_TASKS else t for t in run_tasks(p))
        rows.append(f"| {p.shot} | {tasks} | {objs} | {miss} | {p.confidence} | {' / '.join(p.questions) or '-'} |")
    return "\n".join(rows)
