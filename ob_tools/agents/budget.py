"""Plans and budgets on a note's thread in Flow: the agents propose, people decide, and only then something starts.

Plans. The agent answers notes with a plan and its price, and waits. A clear go-ahead in a reply ("go", "yes",
"approved", "option 2") starts it. Any other reply is a correction: the agent posts a new plan and waits again, as
often as needed. Doubt never starts anything.

Budgets. The caps are the Shot field "CS Cap" and the Project field "CS Project Cap" (USD). Kickoff fills them when they are
empty; after that people change them in Flow, and agents only read them. Each pass of the show's watcher copies them
into <show>/project.json, which every cost check reads, so the last known caps still hold when Flow can't be reached.
A blank field leaves the cap from Kickoff as it is. What doesn't fit goes to Needs Budget with the prices. A plan then needs both
the go-ahead and the higher cap; work a person had already started or approved (a farm job stopped at its cap) goes on
when the cap is raised, with the option they replied, or else the cheapest that fits.

Each request starts once. They are kept in <show>/supervisor/budget.json.
"""

from __future__ import annotations

import json
import re
import time
from pathlib import Path
from typing import Any, Callable

from . import orders
from .resume import _batch_imports, _read, _write, run_command, studio_path

NEEDS = "csb"  # the status "Needs Budget" on tasks and Versions
REVIEW, GOING = "rev", "ip"
SHOT_CAP, PROJECT_CAP = "sg_cs_spend_cap", "sg_cs_project_cap"  # shown as CS Cap and CS Project Cap


def _state(show: Path) -> tuple[Path, dict[str, Any]]:
    path = show / "supervisor" / "budget.json"
    return path, {"since": "", "parked": {}, **_read(path)}


def pull_caps(show: Path, sg: Any) -> dict[str, float]:
    """Copy the caps set in Flow into project.json. Returns shot -> the cap in force (0 = none)."""
    path = show / "project.json"
    local = _read(path)
    name = json.loads((show / "flow_config.json").read_text())["projects"][0]
    was = json.dumps(local)
    found: dict[str, Any] = {}
    try:
        found = {r["code"]: r.get(SHOT_CAP) for r in sg.find("Shot", [["project.Project.name", "is", name]], ["code", SHOT_CAP])}
        found[""] = next((r.get(PROJECT_CAP) for r in sg.find("Project", [["name", "is", name]], ["name", PROJECT_CAP])), None)
    except Exception:  # noqa: BLE001, S110 - the site has no cap fields, or is away: the last known caps hold
        pass
    records = {s.get("shot"): s for s in local.get("shots") or []}
    for shot, cap in found.items():
        if cap is None:
            continue
        if shot == "":
            local["spend_cap_project"] = float(cap)
        elif shot in records:
            records[shot]["spend_cap_shot"] = float(cap)
    if local and json.dumps(local) != was:
        _write(path, local)
    return {s: float(r.get("spend_cap_shot") or 0) for s, r in records.items()}


def left(show: Path, shot: str) -> tuple[float, float, float | None]:
    """(shot cap, spent on the shot, what is left under both caps or None for no limit)."""
    _batch_imports()
    import farm_chain as fc  # noqa: PLC0415

    project = _read(show / "project.json")
    mine = next((s for s in project.get("shots") or [] if s.get("shot") == shot), {})
    cap, whole, used = float(mine.get("spend_cap_shot") or 0), float(project.get("spend_cap_project") or 0), fc.spent(show)
    room = [c - u for c, u in ((cap, used.get(shot, 0.0)), (whole, sum(used.values()))) if c]
    return cap, used.get(shot, 0.0), min(room) if room else None


def fits(show: Path, shot: str, usd: float) -> bool:
    """Free work always fits; paid work needs a cap, and room under it."""
    room = left(show, shot)[2]
    return usd <= 0 or (room is not None and usd <= room + 1e-9)


_GO = {"go", "yes", "yep", "yeah", "yea", "y", "approved", "approve", "proceed", "ok", "okay", "sure", "start", "run", "lgtm", "agreed", "\U0001f44d", "\u2705"}
_POLITE = set("ahead please do it that this the plan and for with now then thanks thank you sounds looks good great perfect nice cool happy "
              "lets let's let us i'm im i am to one option number excellent lovely brilliant all first sent your".split())
_NO = {"no", "nope", "stop", "wait", "hold", "cancel", "leave", "don't", "dont", "not", "nothing", "later"}


def verdict(text: str, options: list[dict[str, Any]]) -> tuple[str, int | None]:
    """What a reply means: ("go", option or None), ("wait", None), or ("change", None) for anything that says more."""
    said = re.sub(r"[\U0001f3fb-\U0001f3ff\ufe0f]", "", text.lower().replace("\u2019", "'"))
    words = re.findall(r"[a-z']+|\d+p?|[\U0001f44d\u2705]", said)
    if not words:
        return "wait", None
    if "?" not in said:
        choice = picked(text, options)
        names = set().union(*(re.findall(r"[a-z]+|\d+p?", o["label"].lower()) for o in options)) if options else set()
        rest = [w for w in words if w not in _GO | _POLITE and not (choice is not None and (w in names or w == str(choice + 1)))]
        if not rest and (choice is not None or _GO & set(words) or {"sounds", "good"} <= set(words) or {"looks", "good"} <= set(words)):
            return "go", choice
        if not rest or set(rest) <= _NO | {"yet", "off", "for", "on"}:
            return "wait", None
    return "change", None


def message(show: Path, shot: str, why: str, options: list[dict[str, Any]], plan: bool = False) -> str:
    """`why` and the priced options; for a `plan`, how to answer it."""
    if plan:
        return _plan_message(show, shot, why, options)
    cap, used, room = left(show, shot)
    lines = [why, "", f"This needs a budget: {shot} has ${max(room or 0.0, 0.0):.2f} left"
             + (f" (${used:.2f} spent of its ${cap:.2f} cap)." if cap else " (no cap is set).")]
    lines += [f"{i + 1}. {o['label']}: ${o['usd']:.2f} (CS Cap of at least ${used + o['usd']:.2f})" for i, o in enumerate(options)]
    pick = " Reply with the number of the option you want; without a reply I take the cheapest one that fits." if len(options) > 1 else ""
    return "\n".join([*lines, "", f"To go ahead, raise CS Cap on the shot.{pick}"])


def _plan_message(show: Path, shot: str, why: str, options: list[dict[str, Any]]) -> str:
    cap, used, room = left(show, shot)
    lines = [why]
    if not options:
        return why + "\n\nReply here with your answer and I'll make a plan. Nothing runs until you say go."
    if len(options) > 1:
        lines += ["", *(f"{i + 1}. {o['label']}: ${o['usd']:.2f}" for i, o in enumerate(options))]
    else:
        lines += ["", f"Cost: ${options[0]['usd']:.2f}" + (f" (${max(room, 0.0):.2f} left under the cap)." if room is not None else ".")]
    short = [o for o in options if not fits(show, shot, o["usd"])]
    if short:
        lines.append(f"This needs a budget: raise CS Cap on the shot to at least ${used + min(o['usd'] for o in short):.2f}"
                     + (f" (now ${cap:.2f}, ${used:.2f} spent)." if cap else " (no cap is set)."))
    pick = " (or the number of the option; 'go' means 1)" if len(options) > 1 else ""
    return "\n".join([*lines, "", f"Nothing has started. Reply 'go'{pick} to start it, or tell me what to change and I'll make a new plan."])


def _set_status(sg: Any, task_id: int, version_id: int | None, status: str, otherwise: str = "") -> None:
    try:
        sg.update("Task", task_id, {"sg_status_list": status})
        if version_id:
            sg.update("Version", version_id, {"sg_status_list": status})
    except Exception:  # noqa: BLE001 - shotgun_api3.Fault: the status isn't in this site's list
        if not otherwise:
            raise
        sg.update("Task", task_id, {"sg_status_list": otherwise})


def park(show: Path, sg: Any, key: str, job: dict[str, Any]) -> None:
    """Keep a job until a person says go (`needs_go`) and there is budget. `job`: shot, task_id, version_id, note_id, options,
    and what resumes it: a revise order's `body`, or a farm job's `spec`."""
    path, state = _state(show)
    state["parked"][key] = {**job, "cap": left(show, job["shot"])[0], "project_cap": float(_read(show / "project.json").get("spend_cap_project") or 0),
                            "when": time.strftime("%Y-%m-%dT%H:%M:%S"), "resumed": ""}
    _write(path, state)
    if job.get("keep_status"):
        pass
    elif job.get("needs_go") and (not job["options"] or any(fits(show, job["shot"], o["usd"]) for o in job["options"])):
        sg.update("Task", job["task_id"], {"sg_status_list": REVIEW})  # waiting for an answer, not for money
    else:
        _set_status(sg, job["task_id"], job.get("version_id"), NEEDS, REVIEW)


def picked(text: str, options: list[dict[str, Any]]) -> int | None:
    """Which option a reply names: its number on its own or after "option", its label, or a word only it has."""
    said = " ".join(text.lower().split()).strip(" .!")
    m = re.fullmatch(r"#?(\d)(?:[.)]?)(?: please)?", said) or re.search(r"\b(?:option|number|no\.?|#) ?(\d)\b", said)
    if m and 1 <= int(m[1]) <= len(options):
        return int(m[1]) - 1
    words = [set(re.findall(r"[a-z0-9]+", o["label"].lower())) for o in options]
    heard = set(re.findall(r"[a-z0-9]+", said))
    hits = [i for i, w in enumerate(words) if (w - set().union(*(x for j, x in enumerate(words) if j != i))) & heard]
    return hits[0] if len(hits) == 1 and len(options) > 1 else None


def _replies(sg: Any, job: dict[str, Any]) -> list[str]:
    rows = sg.find("Reply", [["entity", "is", {"type": "Note", "id": job["note_id"]}]], ["content", "user"], order=[{"field_name": "id", "direction": "asc"}])
    return [r["content"] for r in rows if r["id"] > job.get("after", 0) and (r.get("user") or {}).get("type") == "HumanUser" and (r.get("content") or "").strip()]


def _order(show: Path, root: Path, job: dict[str, Any], body: dict[str, Any]) -> None:
    """The artist's next order in this thread; feedback.py posts its answer on the same note."""
    oid = orders.send(root, "supervisor", "artist", "revise_task", body)
    path = show / "supervisor" / "feedback.json"
    fb = {"notes": [], "orders": {}, **_read(path)}
    fb["orders"][oid] = {**job["order"], "when": time.strftime("%Y-%m-%dT%H:%M:%S")}
    _write(path, fb)


def supersede(show: Path, task_id: int, body: dict[str, Any]) -> dict[str, Any]:
    """New notes arrived while a plan for the same task was waiting: that plan is off, and its notes join the new order."""
    path, state = _state(show)
    for job in state["parked"].values():
        if job["task_id"] != task_id or job["resumed"] or not job.get("body"):
            continue
        job.update(resumed=time.strftime("%Y-%m-%dT%H:%M:%S"), took="replaced by new notes")
        body = {**body, "notes": [*(job["body"].get("notes") or []), *body["notes"]],
                "talk": [*(job["body"].get("talk") or []), {"plan": job.get("plan", ""), "answer": "(see the newer notes)"}]}
    _write(path, state)
    return body


def price_in(text: str) -> float | None:
    """A price in a reply: "$0.50", "0.5 usd", "1.20 dollars", or nothing but the number."""
    m = re.search(r"\$\s*(\d+(?:\.\d+)?)|(\d+(?:\.\d+)?)\s*(?:\$|usd\b|dollars?\b)", text, re.I) or re.fullmatch(r"\s*(\d+(?:\.\d+)?)()\s*", text)
    return float(m[1] or m[2]) if m else None


def _priced(show: Path, sg: Any, job: dict[str, Any], usd: float, save: Callable[[], None]) -> str:
    """The missing price was given: the plan now has a total, and waits for a go like any other."""
    ask = job["ask_price"]
    total = round(ask["usd"] + usd, 2)
    task = ask["spec"]["tasks"][-1]
    task.pop("unpriced", None)
    task.update(paid=True, estimate_usd=total)
    job["options"] = [{"label": "the whole shot", "usd": total, "choice": None}]
    made = sg.create("Reply", {"entity": {"type": "Note", "id": job["note_id"]}, "content":
                               message(show, job["shot"], f"Thanks, I count ${usd:.2f} for that.", job["options"], plan=True)})
    job["after"] = (made or {}).get("id") or job.get("after", 0)
    save()
    return f"{job['shot']}: got the missing price, ${total:.2f} in total"


def _talk(show: Path, root: Path, sg: Any, job: dict[str, Any], save: Callable[[], None]) -> str:
    """A waiting plan and the replies to it: start it, send the corrections back, or keep waiting."""
    texts = _replies(sg, job)
    if not texts:
        return ""
    if job.get("ask_price") and not job["options"] and (usd := next((p for t in reversed(texts) if (p := price_in(t)) is not None), None)) is not None:
        return _priced(show, sg, job, usd, save)
    heard = [verdict(t, job["options"]) for t in texts]
    changes = [t for t, (v, _) in zip(texts, heard) if v == "change" or (v == "go" and job.get("keep_status") and not job["options"])]
    if changes:
        from . import stuck  # noqa: PLC0415 - stuck uses this module

        if job.get("rest") and stuck.on_farm(root, job["rest"]):
            return ""  # the shot's other steps are still running; the new try starts from their result
        job.update(resumed=time.strftime("%Y-%m-%dT%H:%M:%S"), took="corrected")
        save()  # before the order goes out: one reply never becomes two plans
        body = {k: v for k, v in job["body"].items() if k != "choice"}
        if job.get("kind") in ("build_task", "comp_task"):  # a new shot's workflow: built again with the answer
            orders.send(root, "supervisor", "artist", job["kind"], {
                **(stuck.trim(show, body) if job["kind"] == "build_task" else body), "answers": [*(body.get("answers") or []), {"question": job.get("plan", ""), "answer": " / ".join(changes)}]})
        else:
            _order(show, root, job, {**body, "talk": [*(body.get("talk") or []), {"plan": job.get("plan", ""), "answer": " / ".join(changes)}]})
        sg.update("Task", job["task_id"], {"sg_status_list": GOING})
        return f"{job['shot']}: the plan was corrected, making a new one"
    said, choice = heard[-1]
    if said != "go" or not job["options"]:
        return ""
    option = job["options"][choice or 0]
    if not fits(show, job["shot"], option["usd"]):
        if not job.get("told"):
            job["told"] = True
            save()
            used = left(show, job["shot"])[1]
            sg.create("Reply", {"entity": {"type": "Note", "id": job["note_id"]}, "content":
                                f"Thanks. It starts as soon as CS Cap on the shot is at least ${used + option['usd']:.2f}."})
            _set_status(sg, job["task_id"], job.get("version_id"), NEEDS, REVIEW)
        return ""
    job.update(resumed=time.strftime("%Y-%m-%dT%H:%M:%S"), took=option["label"])
    save()  # before anything is sent: one request never pays twice
    if job.get("ask_price"):
        _submit(show, f"{job['shot']}_{job['after']}", {"shot": job["shot"], "spec": job["ask_price"]["spec"]}, run_command)
    else:
        _order(show, root, job, {**job["body"], "choice": option["choice"]})
    sg.update("Task", job["task_id"], {"sg_status_list": GOING})
    return f"{job['shot']}: go-ahead for {option['label']} (${option['usd']:.2f})"


def _new_stops(show: Path, sg: Any, state: dict[str, Any]) -> list[str]:
    """Farm jobs that stopped at the cap since the last pass."""
    said = []
    for p in sorted((show / "supervisor" / "chain").glob("*.json")):
        rep = _read_report(p)
        if rep.get("status") != "over_cap" or p.name in state["parked"] or str(rep.get("started", "")) < state["since"]:
            continue
        spec, at = {**rep["spec"], "failed": rep.get("failed") or []}, len(rep["tasks"]) - 1
        stopped = rep["tasks"][at]
        task_id = (stopped.get("flow") or {}).get("flow_task_id")
        if not task_id:
            continue
        pairs = rep.get("path_map") or []
        rest = _studio({**spec, "plate": stopped.get("plate") or spec["plate"], "tasks": spec["tasks"][at:],
                        "done": [*(spec.get("done") or []), *([t["task"], t.get("output") or ""] for t in rep["tasks"][:at])]}, pairs)
        if spec["tasks"][at].get("entry"):
            rest["plate"] = _studio(spec["plate"], pairs)
        usd = round(sum(float(t.get("estimate_usd") or 0) for t in rest["tasks"]), 2)
        options = [{"label": "Carry on with " + ", ".join(t["task"] for t in rest["tasks"]), "usd": usd}]
        text = message(show, rep["shot"], f"The farm job stopped before {stopped['task']}: {stopped.get('message') or 'it does not fit the cap'}", options)
        task = sg.find("Task", [["id", "is", task_id]], ["project", "entity"])[0]
        note = sg.create("Note", {"project": task.get("project"), "subject": f"{rep['shot']}: needs budget", "content": text,
                                  "note_links": [task["entity"]] if task.get("entity") else [], "tasks": [{"type": "Task", "id": task_id}]})
        park(show, sg, p.name, {"shot": rep["shot"], "task_id": task_id, "note_id": note["id"], "after": 0, "options": options, "spec": rest})
        said.append(f"{rep['shot']}: {stopped['task']} needs a budget of ${usd:.2f}")
    return said


def _agent_stops(show: Path, root: Path, sg: Any, state: dict[str, Any]) -> list[str]:
    """New shots and comps the artist prepared, but that don't fit the caps or have a step without a price."""
    said = []
    for p in sorted(orders.inbox(root, "artist", "done").glob("*.json")):
        if p.stem in state["parked"]:
            continue
        order = _read_report(p)
        # by when it was finished: the orders of a new show are sent just before its watcher starts
        if (re.sub(r"[-:]", "", str(order.get("finished") or "")) or p.stem) < state["since"]:
            continue
        body, result = order.get("body") or {}, order.get("result") or {}
        go, ask = result.get("ask_go"), result.get("ask_price")
        options = result.get("needs_budget") or ([{"label": "the whole shot", "usd": go["usd"], "choice": None}] if go else [])
        if order.get("kind") not in ("build_task", "comp_task") or body.get("show_dir") != str(show) or not (ask or options):
            continue
        name = body.get("flow_task") or str(body.get("task") or "").replace("_", " ").title()
        rows = sg.find("Task", [["project.Project.name", "is", _read(show / "flow_config.json").get("projects", [""])[0]], ["content", "is", name]],
                       ["project", "entity"])
        task = next((t for t in rows if (t.get("entity") or {}).get("name") == body["shot"]), None)
        if not task:
            said.append(f"{body['shot']}: {result.get('reason')} (Flow has no task '{name}' to say so on)")
            continue
        text = str(result.get("reason") or "")
        note = sg.create("Note", {"project": task.get("project"), "subject": f"{body['shot']}: {'needs a price' if ask else 'a plan to check' if go else 'needs budget'}",
                                  "content": text + "\n\nNothing has started." if ask else message(show, body["shot"], text, options, plan=bool(go)),
                                  "note_links": [task["entity"]], "tasks": [{"type": "Task", "id": task["id"]}]})
        job = {"shot": body["shot"], "task_id": task["id"], "note_id": note["id"], "after": 0, "options": options, "plan": text}
        if ask or go:
            job.update(needs_go=True, ask_price=ask or go, body=body, kind=order["kind"])
        elif order["kind"] == "comp_task":
            job["comp"] = result["comp"]
        else:
            job["spec"] = result["spec"]
        park(show, sg, p.stem, job)
        said.append(f"{body['shot']}: {name} {'needs a price' if ask else 'waits for a go' if go else 'needs a budget'}")
    return said


def _read_report(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return {}


def _studio(value: Any, pairs: list[list[str]]) -> Any:
    if isinstance(value, dict):
        return {k: _studio(v, pairs) for k, v in value.items()}
    if isinstance(value, list):
        return [_studio(v, pairs) for v in value]
    return studio_path(value, pairs) if isinstance(value, str) else value


def poll(show: Path, root: Path, sg: Any, submit: Callable = run_command) -> list[str]:
    """One pass: the caps from Flow, newly stopped farm jobs, then the parked ones that have their budget now."""
    pull_caps(show, sg)
    path, state = _state(show)
    if not state["since"]:  # jobs stopped before this existed stay as they are
        state["since"] = time.strftime("%Y%m%dT%H%M%S")
        _write(path, state)
    said = _new_stops(show, sg, state) + _agent_stops(show, root, sg, state)
    path, state = _state(show)

    def save() -> None:
        _write(path, state)

    open_tasks = sorted({j["task_id"] for j in state["parked"].values() if not j["resumed"] and j.get("task_id")})
    theirs = {t["id"] for t in (sg.find("Task", [["id", "in", open_tasks]], ["sg_status_list", "task_assignees"]) if open_tasks else [])
              if t.get("sg_status_list") == GOING and any(a.get("type") in ("HumanUser", "Group") for a in t.get("task_assignees") or [])}
    for key, job in state["parked"].items():
        if job["resumed"]:
            continue
        if job.get("task_id") in theirs:  # In Progress with an artist: the agent's plan is off
            job.update(resumed=time.strftime("%Y-%m-%dT%H:%M:%S"), took="an artist has the task")
            save()
            said.append(f"{job['shot']}: an artist has the task, so the agent's plan for it is off")
            continue
        if job.get("needs_go"):
            if line := _talk(show, root, sg, job, save):
                said.append(line)
            continue
        whole = float(_read(show / "project.json").get("spend_cap_project") or 0)
        if not (left(show, job["shot"])[0] > job["cap"] or whole > job["project_cap"]):
            continue
        wants = [p for t in _replies(sg, job) if (p := picked(t, job["options"])) is not None]
        ready = [i for i, o in enumerate(job["options"]) if fits(show, job["shot"], o["usd"]) and (not wants or i == wants[-1])]
        if not ready:
            continue
        option = job["options"][min(ready, key=lambda i: job["options"][i]["usd"])]
        job.update(resumed=time.strftime("%Y-%m-%dT%H:%M:%S"), took=option["label"])
        save()  # before anything is sent: one request never pays twice
        if job.get("comp"):  # an approved shot's comp: the artist prepares it for the option that was taken
            orders.send(root, "supervisor", "artist", "comp_task", {**job["comp"], **option.get("choice", {})})
        else:
            _submit(show, key, job, submit)
        sg.update("Task", job["task_id"], {"sg_status_list": GOING})
        said.append(f"{job['shot']}: the cap was raised, going on with {option['label']} (${option['usd']:.2f})")
    return said


def _submit(show: Path, key: str, job: dict[str, Any], submit: Callable) -> None:
    from . import supervise as sv  # noqa: PLC0415 - supervise imports the watcher

    jobs = show / "supervisor" / "jobs"
    jobs.mkdir(parents=True, exist_ok=True)
    path = jobs / f"{Path(key).stem}_funded.json"
    path.write_text(json.dumps(job["spec"], indent=2))
    rc, text = submit(sv.farmq_command(path, job["spec"], name=path.stem))
    if rc:
        raise RuntimeError(f"{job['shot']}: the cap was raised, but farmq refused the job: {text}")
