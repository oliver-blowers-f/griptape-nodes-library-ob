"""Confidence routing for the Supervisor: farm, artist, or a question for the real supervisor.

Hard gates decide, not the model's own confidence:
  farm   - every planned task has a promoted workflow (it's in plan.tasks, which Kickoff filters to tasks
           with a workflow on disk), nothing is missing, and the plan isn't low confidence.
  artist - the brief is understood (confidence medium/high) but something needs a workflow that doesn't
           exist yet (plan.missing_workflows). The artist builds it in Griptape or gives up.
  supe   - low confidence: the brief isn't understood; questions go to the real supervisor first.
Questions on farm/artist shots are passed to the real supervisor too, without holding the shot.
`score` (history x confidence) is reported for learning; it only blocks the farm once history exists.
Pure Python.
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field

CPU_TASKS = {"lens_distortion", "comp"}  # run on the CPU farm; everything else wants the Mac GPU pool
CONF = {"high": 1.0, "medium": 0.6, "low": 0.2}
DESCRIBED = {"cleanup": "cleanup", "cleanup_look": "cleanup", "cleanup_paint": "cleanup",
             "replace_look": "replace", "replace": "replace"}


@dataclass
class Route:
    shot: str
    route: str  # farm | artist | supe
    reasons: list[str] = field(default_factory=list)
    tasks: list[str] = field(default_factory=list)
    pool: str = "cpu"
    missing: list[dict] = field(default_factory=list)
    questions: list[str] = field(default_factory=list)
    score: float = 0.0

    def to_dict(self) -> dict:
        return asdict(self)


def task_history_rate(history: dict, task: str) -> float | None:
    h = (history or {}).get(task) or {}
    n = int(h.get("done", 0)) + int(h.get("failed", 0)) + int(h.get("gave_up", 0))
    return int(h.get("done", 0)) / n if n >= 3 else None  # under 3 runs = no history yet


def route_plan(plan: dict, history: dict | None = None, threshold: float = 0.5) -> Route:
    shot = plan.get("shot", "")
    tasks = list(plan.get("tasks") or [])
    missing = list(plan.get("missing_workflows") or [])
    conf = str(plan.get("confidence") or "medium").lower()
    answered = {a.get("question") for a in plan.get("answers") or []}
    questions = [str(q) for q in plan.get("questions") or [] if q not in answered]
    rates = [r for r in (task_history_rate(history or {}, t) for t in tasks) if r is not None]
    hist = min(rates) if rates else None
    score = round(CONF.get(conf, 0.6) * (hist if hist is not None else 1.0), 2)
    pool = "cpu" if set(tasks) <= CPU_TASKS else "gpu"
    r = Route(shot, "farm", tasks=tasks, pool=pool, missing=missing, questions=questions, score=score)
    if conf == "low":
        r.route = "supe"
        r.reasons.append("planner's confidence is low: the brief needs the supervisor's answer first")
    elif missing and all(m.get("promoted") for m in missing):
        r.route = "artist"
        r.reasons.append("promoted workflow: the artist only writes this shot's prompts, then it runs through to comp")
    elif missing:
        r.route = "artist"
        names = ", ".join(str(m.get("name") or m) for m in missing)
        r.reasons.append(f"brief understood but no workflow exists for: {names}")
    elif not tasks:
        r.route = "supe"
        r.reasons.append("plan has no tasks")
    elif hist is not None and score < threshold:
        r.route = "artist"
        r.reasons.append(f"history for these tasks is weak (score {score} < {threshold})")
    else:
        r.reasons.append("all planned tasks have promoted workflows")
    if questions and r.route != "supe":
        r.reasons.append(f"{len(questions)} question(s) sent to the supervisor; the shot is not held")
    return r


def task_description(plan: dict, task: str) -> str:
    """The text a task's workflow reads as task_description: its object lines from the plan."""
    kind = DESCRIBED.get(task)
    return "\n".join(plan.get(kind) or []) if kind else ""
