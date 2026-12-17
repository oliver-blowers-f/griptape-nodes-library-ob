"""Build a Kickoff project in Flow: Project (copied from a template), Sequences, Shots, Tasks.

Every step finds before it creates, so running it again only adds what is missing. `dry_run`
lists what would be made and changes nothing. Works with a shotgun_api3.Shotgun connection (or a
test fake with find / find_one / create / update).

The new Project copies its pages, task templates, statuses and field layout from the template
project (`layout_project`). The Flow API can't lay out pages, so the pages Oliver wants on every
project (CS Studio Shots, Review, CS Studio Costs) live on the template.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from ob_tools.core.kickoff import plan as kp

SHOT_FIELDS = {
    "plate": "sg_cs_plate_path",
    "colourspace": "sg_cs_colourspace",
    "first": "sg_head_in",
    "last": "sg_tail_out",
    "cap": "sg_cs_spend_cap",
}


PROJECT_CAP = "sg_cs_project_cap"


class ProvisionError(RuntimeError):
    pass


@dataclass
class Provisioner:
    sg: Any
    dry_run: bool = False
    actions: list[str] = field(default_factory=list)
    _fields: dict[str, set[str]] = field(default_factory=dict)
    _steps: dict[str, dict[str, Any]] | None = None
    _next_fake_id: int = -1

    # ---- helpers
    def has(self, entity: str, name: str) -> bool:
        if entity not in self._fields:
            self._fields[entity] = set(self.sg.schema_field_read(entity))
        return name in self._fields[entity]

    def _create(self, entity: str, data: dict[str, Any], label: str) -> dict[str, Any]:
        self.actions.append(f"create {entity} {label}")
        if self.dry_run:
            self._next_fake_id -= 1
            return {"type": entity, "id": self._next_fake_id, **data}
        made = self.sg.create(entity, data)
        return {"type": entity, "id": made["id"]}

    def _update(self, entity: str, eid: int, data: dict[str, Any], label: str) -> None:
        if not data:
            return
        self.actions.append(f"update {entity} {label}: {', '.join(sorted(data))}")
        if not self.dry_run and eid > 0:
            self.sg.update(entity, eid, data)

    def steps(self) -> dict[str, dict[str, Any]]:
        if self._steps is None:
            found = self.sg.find("Step", [["entity_type", "is", "Shot"]], ["code", "short_name"])
            self._steps = {}
            for s in found:
                for key in (s.get("code"), s.get("short_name")):
                    if key:
                        self._steps[key.lower()] = {"type": "Step", "id": s["id"]}
        return self._steps

    # ---- project
    def project(self, name: str, template: str = "", cap: float = 0.0) -> dict[str, Any]:
        """Find the project by name, or create it from the template project. `cap` fills an empty CS Project Cap."""
        mine = {PROJECT_CAP: float(cap)} if cap and self.has("Project", PROJECT_CAP) else {}
        found = self.sg.find_one("Project", [["name", "is", name]], ["name", *mine])
        if found:
            self.actions.append(f"found Project {name}")
            if mine and found.get(PROJECT_CAP) in (None, ""):
                self._update("Project", found["id"], mine, f"{name} spend cap")
            return {"type": "Project", "id": found["id"], "name": name}
        data: dict[str, Any] = {"name": name, **mine}
        if template:
            tpl = self.sg.find_one("Project", [["name", "is", template]], ["name"])
            if not tpl:
                raise ProvisionError(f"template project '{template}' not found in Flow")
            data["layout_project"] = {"type": "Project", "id": tpl["id"]}
        made = self._create("Project", data, f"{name}" + (f" (from {template})" if template else ""))
        return {"type": "Project", "id": made["id"], "name": name}

    def sequence(self, project: dict[str, Any], code: str, description: str = "") -> dict[str, Any]:
        found = self.sg.find_one("Sequence", [["project", "is", _ref(project)], ["code", "is", code]], ["code"])
        if found:
            return {"type": "Sequence", "id": found["id"]}
        return self._create("Sequence", {"project": _ref(project), "code": code, "description": description}, code)

    def shot(self, project: dict[str, Any], sequence: dict[str, Any], code: str, values: dict[str, Any],
             description: str = "") -> dict[str, Any]:
        """Find or create the Shot and set its CS Studio fields (only fields the site has)."""
        data = {SHOT_FIELDS[k]: v for k, v in values.items() if v not in (None, "") and self.has("Shot", SHOT_FIELDS[k])}
        found = self.sg.find_one("Shot", [["project", "is", _ref(project)], ["code", "is", code]],
                                 ["code", "description", *data])
        rebrief = False
        if found and description and (found.get("description") or "") != description:
            # the client changed the brief (or the shot had none): the Shot shows the new one
            rebrief = bool(found.get("description"))
            self._update("Shot", found["id"], {"description": description},
                         f"{code} {'new' if rebrief else 'filled'} brief")
        if found:  # an existing shot keeps what it has: only empty fields are filled in
            plate = SHOT_FIELDS["plate"]
            if found.get(plate) and data.get(plate) and found[plate] != data[plate]:
                # a new plate version (Kickoff published it beside the old one): point the shot at it
                new = {k: v for k, v in data.items() if k in (plate, SHOT_FIELDS["first"], SHOT_FIELDS["last"])
                       or found.get(k) in (None, "")}
                self._update("Shot", found["id"], new, f"{code} new plate {data[plate]}")
                return {"type": "Shot", "id": found["id"], "code": code, "new_plate": True, "new_brief": rebrief}
            fill = {k: v for k, v in data.items() if found.get(k) in (None, "")}
            if fill:
                self._update("Shot", found["id"], fill, code)
            else:
                self.actions.append(f"found Shot {code}")
            return {"type": "Shot", "id": found["id"], "code": code, "new_brief": rebrief}
        base = {"project": _ref(project), "code": code, "sg_sequence": _ref(sequence), "description": description}
        made = self._create("Shot", {**base, **data}, code)
        return {"type": "Shot", "id": made["id"], "code": code}

    def tasks(self, project: dict[str, Any], shot: dict[str, Any], wanted: list[dict[str, Any]],
              description_field: str = "sg_description") -> dict[str, dict[str, Any]]:
        """Find or create the shot's tasks, then link each to its upstream tasks. Returns name -> Task."""
        existing = {t["content"]: t for t in self.sg.find(
            "Task", [["entity", "is", _ref(shot)]], ["content", "upstream_tasks", "sg_status_list", description_field]
        )} if shot["id"] > 0 else {}
        made: dict[str, dict[str, Any]] = {}
        self.rebriefed: list[str] = []
        steps = self.steps()
        for w in wanted:
            name = w["name"]
            if name in existing:
                made[name] = {"type": "Task", "id": existing[name]["id"]}
                desc = w.get(description_field, "")
                old = existing[name].get(description_field) or ""
                if desc and self.has("Task", description_field) and _lines(old) != _lines(desc):
                    # a changed brief gives this task new instructions: it runs again (see rebrief)
                    self._update("Task", existing[name]["id"], {description_field: desc},
                                 f"{shot.get('code', '')} / {name} new description")
                    self.rebriefed.append(name)
                continue
            data: dict[str, Any] = {"project": _ref(project), "entity": _ref(shot), "content": name,
                                    "sg_status_list": w.get("status", "wtg")}
            step = steps.get((w.get("step") or "").lower())
            if step:
                data["step"] = step
            elif w.get("step"):
                self.actions.append(f"note: no Flow pipeline step '{w['step']}' (task {name} made without one)")
            desc = w.get(description_field, "")
            if desc and self.has("Task", description_field):
                data[description_field] = desc
            made[name] = self._create("Task", data, f"{shot.get('code', '')} / {name}")
        for w in wanted:
            ups = [made[u] for u in w.get("upstream", []) if u in made]
            if ups and w["name"] not in existing:
                self._update("Task", made[w["name"]]["id"], {"upstream_tasks": [_ref(u) for u in ups]},
                             f"{shot.get('code', '')} / {w['name']} after {', '.join(w.get('upstream', []))}")
        return made

    def rerun(self, shot: dict[str, Any], tasks: dict[str, dict[str, Any]]) -> None:
        """A new plate version: run the shot's chain again. The first task is queued, the rest wait
        and follow it; every run writes the next version, so nothing earlier is overwritten. Old
        approvals stay in Flow, but the bridge ignores approved Versions older than the plate."""
        rows = self.sg.find("Task", [["entity", "is", _ref(shot)]], ["content", "sg_status_list", "upstream_tasks"])
        busy = [t["content"] for t in rows if t.get("sg_status_list") == "csr"]
        if busy:
            self.actions.append(f"note: {shot.get('code')}: {', '.join(busy)} still running on the old plate; "
                                "re-queue it by hand when it finishes")
        for t in rows:
            if t.get("sg_status_list") == "csr" or t["content"] not in tasks:
                continue
            status = "wtg" if t.get("upstream_tasks") else "csq"
            if t.get("sg_status_list") != status:
                self._update("Task", t["id"], {"sg_status_list": status},
                             f"{shot.get('code', '')} / {t['content']} -> {status} (new plate)")


    def rebrief(self, shot: dict[str, Any], changed: list[str]) -> None:
        """The client changed the brief: the tasks whose instructions changed run again into new versions,
        and every task after them waits for their new approval. Tasks no longer in the plan are left
        as they are (listed, never deleted); a running task is left alone and reported."""
        rows = self.sg.find("Task", [["entity", "is", _ref(shot)]], ["content", "sg_status_list", "upstream_tasks"])
        by_id = {t["id"]: t for t in rows}
        redo = {t["id"] for t in rows if t["content"] in changed}
        grew = True
        while grew:  # everything downstream of a changed task
            more = {t["id"] for t in rows if t["id"] not in redo
                    and any(u.get("id") in redo for u in t.get("upstream_tasks") or [])}
            grew, redo = bool(more), redo | more
        for tid in sorted(redo, key=lambda i: by_id[i]["content"]):
            t = by_id[tid]
            if t.get("sg_status_list") == "csr":
                self.actions.append(f"note: {shot.get('code')}: {t['content']} is running on the old brief; "
                                    "re-queue it by hand when it finishes")
                continue
            ups = [by_id.get(u.get("id"), {}) for u in t.get("upstream_tasks") or []]
            # Kickoff projects run on autopilot: a finished upstream step (Pending Review) counts as passed
            ready = all(u.get("sg_status_list") in ("apr", "fin", "rev") and u.get("id") not in redo for u in ups)
            status = "csq" if ready else "wtg"
            if t.get("sg_status_list") != status:
                self._update("Task", tid, {"sg_status_list": status},
                             f"{shot.get('code', '')} / {t['content']} -> {status} (new brief)")


def _lines(text: str) -> set[str]:
    """A Description as a set of object lines: the same objects in another order is not a change."""
    return {" ".join(line.split()).lower() for line in (text or "").splitlines() if line.strip()}


def _ref(e: dict[str, Any]) -> dict[str, Any]:
    return {"type": e["type"], "id": e["id"]}


def provision(sg: Any, project_name: str, template: str, shots: list[dict[str, Any]], plans: dict[str, kp.Plan],
              dry_run: bool = False, description_field: str = "sg_description", cap: float = 0.0) -> tuple[dict[str, Any], list[str]]:
    """Make the whole project. `shots` are project.json shot records (shot, scene, plate, first/last,
    colourspace, brief, spend_cap_shot). Only shots with an approved plan get tasks.
    Returns (project, actions)."""
    p = Provisioner(sg, dry_run=dry_run)
    project = p.project(project_name, template, cap)
    seqs: dict[str, dict[str, Any]] = {}
    for s in shots:
        plan = plans.get(s["shot"])
        if plan is None or not plan.approved:
            p.actions.append(f"waiting for approval: {s['shot']} (provisioned on a later run once approved)")
            continue
        scene = s.get("scene") or "001"
        seq_code = s["shot"].rsplit("_", 1)[0]
        if seq_code not in seqs:
            seqs[seq_code] = p.sequence(project, seq_code, f"Scene {scene}")
        shot = p.shot(project, seqs[seq_code], s["shot"], {
            "plate": s.get("plate"), "colourspace": s.get("colourspace") or "auto",
            "first": s.get("first_frame"), "last": s.get("last_frame"), "cap": s.get("spend_cap_shot"),
        }, description=s.get("brief", ""))
        tasks = p.tasks(project, shot, kp.flow_tasks(plan, description_field), description_field)
        if shot.get("new_plate"):
            p.rerun(shot, tasks)
        elif p.rebriefed:
            p.rebrief(shot, p.rebriefed)
    return project, p.actions
