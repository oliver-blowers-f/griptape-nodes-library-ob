#!/usr/bin/env python3
"""CS Studio Flow bridge: run the batch runner on tasks queued in Autodesk Flow Production Tracking.

Someone sets Key / Roto / Cleanup tasks in Flow to the "CS Queued" status. This script finds them,
writes the shots CSV that run_batch.py reads (plate path, colourspace, frame range, task names,
task description), marks the tasks "CS Running", runs the batch, then sets each task to
"CS Done" or "CS Failed" and adds a note with the output path and log.

    python3 batch/flow_bridge.py check              # test the connection and the Flow setup, change nothing
    python3 batch/flow_bridge.py run --dry-run      # show what would run, change nothing in Flow
    python3 batch/flow_bridge.py run                # do one pass: claim, run, report
    python3 batch/flow_bridge.py watch --every 300  # keep doing passes every 5 minutes
    python3 batch/flow_bridge.py report RUN_FOLDER  # send a finished run's results to Flow again

Settings are in flow_config.json next to this file (see batch/FLOW_GUIDE.md). The API key is read
from $CSSTUDIO_FLOW_KEY or the file named by "api_key_file"; it is never written anywhere.
Needs shotgun_api3 (pip install shotgun_api3) in the Python that runs this script.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import subprocess
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import run_batch as rb  # noqa: E402

DEFAULT_CONFIG = HERE / "flow_config.json"
RESULT_COLUMNS = ["shot", "plate_path", "colourspace", "first_frame", "last_frame", "tasks", "task_description", "notes"]


class BridgeError(Exception):
    """A setup problem (config, connection, missing status or field) reported before anything changes."""


# --------------------------------------------------------------------------- config


@dataclass
class FlowConfig:
    site: str
    script_name: str
    api_key_env: str = "CSSTUDIO_FLOW_KEY"
    api_key_file: str = "~/.config/csstudio/flow_key"
    projects: list[Any] = field(default_factory=list)  # project names or ids; empty = all active projects
    statuses: dict[str, str] = field(
        default_factory=lambda: {"queued": "csq", "running": "csr", "done": "csd", "failed": "csf"}
    )
    task_map: dict[str, str] = field(default_factory=dict)  # Flow task name or step -> batch task id
    add_tasks: list[str] = field(default_factory=list)  # batch tasks added to every shot (e.g. lens_distortion)
    task_description_field: str = "sg_description"
    plate: dict[str, Any] = field(default_factory=lambda: {"source": "shot_field", "field": "sg_cs_plate_path"})
    colourspace_field: str = "sg_cs_colourspace"
    first_frame_field: str = "sg_head_in"
    last_frame_field: str = "sg_tail_out"
    output_field: str = "sg_cs_output"
    output_columns: dict[str, str] = field(default_factory=dict)  # batch task id -> Shot field with an output path
    post_notes: bool = True
    create_versions: bool = False
    work_dir: str = "~/CSStudio/flow_runs"
    tasks_file: str = "tasks.json"
    batch_args: list[str] = field(default_factory=list)

    @property
    def work_path(self) -> Path:
        return Path(os.path.expanduser(self.work_dir))


def load_flow_config(path: Path) -> FlowConfig:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError as e:
        raise BridgeError(f"config not found: {path} (copy flow_config.example.json to flow_config.json)") from e
    except json.JSONDecodeError as e:
        raise BridgeError(f"{path} is not valid JSON: {e}") from e
    raw = {k: v for k, v in raw.items() if not k.startswith("_")}
    known = set(FlowConfig.__dataclass_fields__)
    unknown = set(raw) - known
    if unknown:
        raise BridgeError(f"{path}: unknown setting(s) {', '.join(sorted(unknown))}")
    for need in ("site", "script_name"):
        if not raw.get(need) or "YOUR" in str(raw.get(need)):
            raise BridgeError(f"{path}: set '{need}'")
    cfg = FlowConfig(**raw)
    for key in ("queued", "running", "done", "failed"):
        if not cfg.statuses.get(key):
            raise BridgeError(f"{path}: statuses.{key} is missing")
    return cfg


def read_api_key(cfg: FlowConfig) -> str:
    key = os.environ.get(cfg.api_key_env, "").strip()
    if key:
        return key
    p = Path(os.path.expanduser(cfg.api_key_file))
    if p.is_file():
        return p.read_text().strip()
    raise BridgeError(f"no API key: set ${cfg.api_key_env} or put the key in {p} (see FLOW_GUIDE.md, step 4)")


def connect(cfg: FlowConfig) -> Any:
    try:
        import shotgun_api3  # type: ignore
    except ImportError as e:
        raise BridgeError(f"shotgun_api3 is not installed for {sys.executable}: run  {sys.executable} -m pip install shotgun_api3") from e
    try:
        return shotgun_api3.Shotgun(cfg.site, script_name=cfg.script_name, api_key=read_api_key(cfg))
    except Exception as e:  # noqa: BLE001 - surface any login problem plainly
        raise BridgeError(f"could not connect to {cfg.site} as script '{cfg.script_name}': {e}") from e


# --------------------------------------------------------------------------- Flow helpers


class Flow:
    """Thin wrapper over a shotgun_api3.Shotgun connection (or a test fake) with schema caching."""

    def __init__(self, sg: Any, cfg: FlowConfig, dry_run: bool = False) -> None:
        self.sg = sg
        self.cfg = cfg
        self.dry_run = dry_run
        self._fields: dict[str, set[str]] = {}
        self.warnings: list[str] = []

    def fields(self, entity: str) -> set[str]:
        if entity not in self._fields:
            self._fields[entity] = set(self.sg.schema_field_read(entity))
        return self._fields[entity]

    def has(self, entity: str, name: str) -> bool:
        return bool(name) and name in self.fields(entity)

    def status_values(self) -> list[str]:
        schema = self.sg.schema_field_read("Task", "sg_status_list")["sg_status_list"]
        return list(schema["properties"]["valid_values"]["value"])

    def project_filter(self) -> list[Any]:
        if not self.cfg.projects:
            return []
        ids = [p for p in self.cfg.projects if isinstance(p, int)]
        names = [p for p in self.cfg.projects if isinstance(p, str)]
        clauses: list[Any] = []
        if ids:
            clauses.append(["project.Project.id", "in", ids])
        if names:
            clauses.append(["project.Project.name", "in", names])
        return [{"filter_operator": "any", "filters": clauses}]

    def shot_fields(self) -> list[str]:
        """Linked Shot fields to read with each task; optional ones missing from the site are dropped."""
        wanted = [self.cfg.colourspace_field, self.cfg.first_frame_field, self.cfg.last_frame_field]
        if self.cfg.plate.get("source", "shot_field") == "shot_field":
            wanted.append(self.cfg.plate.get("field", ""))
        wanted += list(self.cfg.output_columns.values())
        out = []
        for name in wanted:
            if not name:
                continue
            if self.has("Shot", name):
                out.append(f"entity.Shot.{name}")
            else:
                self.warn(f"Shot field '{name}' doesn't exist on this site, ignoring it")
        return out

    def warn(self, text: str) -> None:
        if text not in self.warnings:
            self.warnings.append(text)
            print(f"warning: {text}", file=sys.stderr)

    def queued_tasks(self) -> list[dict[str, Any]]:
        fields = ["content", "step.Step.code", "entity", "entity.Shot.code", "project", "sg_status_list"]
        if self.has("Task", self.cfg.task_description_field):
            fields.append(self.cfg.task_description_field)
        elif self.cfg.task_description_field:
            self.warn(f"Task field '{self.cfg.task_description_field}' doesn't exist, task descriptions will be blank")
        fields += self.shot_fields()
        filters = [
            ["sg_status_list", "is", self.cfg.statuses["queued"]],
            ["entity", "type_is", "Shot"],
            *self.project_filter(),
        ]
        return self.sg.find("Task", filters, fields, order=[{"field_name": "id", "direction": "asc"}])

    def set_status(self, task_ids: list[int], status: str, extra: dict[int, dict[str, Any]] | None = None) -> None:
        if not task_ids or self.dry_run:
            return
        reqs = []
        for tid in task_ids:
            data = {"sg_status_list": status, **((extra or {}).get(tid, {}))}
            reqs.append({"request_type": "update", "entity_type": "Task", "entity_id": tid, "data": data})
        self.sg.batch(reqs)

    def note(self, project: dict, shot: dict, task_id: int, subject: str, body: str) -> None:
        if self.dry_run or not self.cfg.post_notes:
            return
        self.sg.create(
            "Note",
            {
                "project": project,
                "subject": subject,
                "content": body,
                "note_links": [shot],
                "tasks": [{"type": "Task", "id": task_id}],
            },
        )

    def version(self, project: dict, shot: dict, task_id: int, code: str, path: str, body: str) -> None:
        if self.dry_run or not self.cfg.create_versions or not path:
            return
        data: dict[str, Any] = {
            "project": project,
            "code": code,
            "entity": shot,
            "sg_task": {"type": "Task", "id": task_id},
            "description": body,
        }
        if self.has("Version", "sg_path_to_frames"):
            data["sg_path_to_frames"] = path
        self.sg.create("Version", data)


def local_path(value: Any) -> str:
    """A path from a text field, or from a file/link field (dict with local_path_* keys)."""
    if not value:
        return ""
    if isinstance(value, str):
        return value.strip()
    if isinstance(value, dict):
        plat = {"darwin": "local_path_mac", "win32": "local_path_windows"}.get(sys.platform, "local_path_linux")
        for key in (plat, "local_path"):
            if value.get(key):
                return str(value[key])
    return ""


def resolve_plate(flow: Flow, shot: dict[str, Any], row: dict[str, Any]) -> tuple[str, int | None, int | None]:
    """(plate path, first, last) for a shot. first/last only come from a plate Version, if any."""
    spec = flow.cfg.plate
    source = spec.get("source", "shot_field")
    if source == "shot_field":
        return local_path(row.get(f"entity.Shot.{spec.get('field', '')}")), None, None
    if source == "version":
        filters: list[Any] = [["entity", "is", shot], *spec.get("filters", [])]
        if spec.get("name_contains"):
            filters.append(["code", "contains", spec["name_contains"]])
        v = flow.sg.find_one(
            "Version",
            filters,
            ["sg_path_to_frames", "sg_first_frame", "sg_last_frame", "code"],
            order=[{"field_name": "created_at", "direction": "desc"}],
        )
        if not v:
            return "", None, None
        return local_path(v.get("sg_path_to_frames")), v.get("sg_first_frame"), v.get("sg_last_frame")
    if source == "published_file":
        filters = [["entity", "is", shot], *spec.get("filters", [])]
        types = spec.get("types") or ["Plate"]
        filters.append(["published_file_type.PublishedFileType.code", "in", types])
        pf = flow.sg.find_one(
            "PublishedFile",
            filters,
            ["path", "code", "version_number"],
            order=[{"field_name": "version_number", "direction": "desc"}, {"field_name": "created_at", "direction": "desc"}],
        )
        return (local_path(pf.get("path")) if pf else ""), None, None
    raise BridgeError(f"plate.source must be shot_field, version or published_file (got '{source}')")


# --------------------------------------------------------------------------- claim -> CSV


@dataclass
class Claimed:
    """A Flow task that will be run: its id, shot, and the batch task it maps to."""

    flow_task_id: int
    flow_task_name: str
    batch_task: str
    shot: str
    shot_entity: dict[str, Any]
    project: dict[str, Any]


@dataclass
class Plan:
    rows: list[dict[str, str]]
    claimed: list[Claimed]
    rejected: list[tuple[dict[str, Any], str]]  # (task row, why) -> set failed with this message
    ignored: list[tuple[dict[str, Any], str]]  # queued but not ours to run (unknown task name)


def map_task(row: dict[str, Any], cfg: FlowConfig, config: rb.Config) -> str | None:
    """Batch task id for a Flow task: task_map first (by name, then step), then tasks.json names/aliases."""
    names = [row.get("content") or "", row.get("step.Step.code") or ""]
    mapped = {rb._norm(k): v for k, v in cfg.task_map.items()}
    for n in names:
        if n and rb._norm(n) in mapped:
            return mapped[rb._norm(n)]
    for n in names:
        if n:
            tid = config.resolve_task(n)
            if tid:
                return tid
    return None


def _int(value: Any) -> str:
    if value in (None, ""):
        return ""
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return ""


def build_plan(flow: Flow, config: rb.Config, tasks: list[dict[str, Any]]) -> Plan:
    cfg = flow.cfg
    by_shot: dict[int, list[tuple[dict[str, Any], str]]] = {}
    ignored: list[tuple[dict[str, Any], str]] = []
    for t in tasks:
        tid = map_task(t, cfg, config)
        if tid is None:
            ignored.append((t, f"no batch task matches '{t.get('content')}' (step '{t.get('step.Step.code')}')"))
            continue
        by_shot.setdefault(t["entity"]["id"], []).append((t, tid))

    codes: dict[str, int] = {}
    for items in by_shot.values():
        code = items[0][0].get("entity.Shot.code") or items[0][0]["entity"].get("name") or ""
        codes[code] = codes.get(code, 0) + 1

    rows: list[dict[str, str]] = []
    claimed: list[Claimed] = []
    rejected: list[tuple[dict[str, Any], str]] = []
    for shot_id, items in by_shot.items():
        first = items[0][0]
        shot_entity = {"type": "Shot", "id": shot_id}
        code = first.get("entity.Shot.code") or first["entity"].get("name") or f"shot{shot_id}"
        name = code if codes.get(code, 0) <= 1 else f"{code}_{shot_id}"
        plate, v_first, v_last = resolve_plate(flow, shot_entity, first)
        why = ""
        if not plate:
            why = "no plate path found in Flow for this shot"
        elif not rb.plate_exists(os.path.expanduser(plate)):
            why = f"plate not found on disk: {plate}"
        if why:
            rejected += [(t, why) for t, _ in items]
            continue
        batch_tasks: list[str] = []
        for t, tid in items:
            if tid not in batch_tasks:
                batch_tasks.append(tid)
        extra = [t for t in cfg.add_tasks if t not in batch_tasks]
        ordered = [t for t in config.tasks if t in set(batch_tasks) | set(extra)]
        descs = []
        for t, tid in items:
            d = (t.get(cfg.task_description_field) or "").strip()
            if d and d not in descs:
                descs.append(d)
        cleanup_desc = [
            (t.get(cfg.task_description_field) or "").strip() for t, tid in items if tid == "cleanup"
        ]
        description = next((d for d in cleanup_desc if d), "") or "; ".join(descs)
        row = {
            "shot": name,
            "plate_path": plate,
            "colourspace": (first.get(f"entity.Shot.{cfg.colourspace_field}") or "").strip() or "auto",
            "first_frame": _int(first.get(f"entity.Shot.{cfg.first_frame_field}")) or _int(v_first),
            "last_frame": _int(first.get(f"entity.Shot.{cfg.last_frame_field}")) or _int(v_last),
            "tasks": ";".join(config.tasks[t].label for t in ordered),
            "task_description": description,
            "notes": f"Flow shot {shot_id}, tasks {', '.join(str(t['id']) for t, _ in items)}",
        }
        for btask, sfield in cfg.output_columns.items():
            value = local_path(first.get(f"entity.Shot.{sfield}"))
            if value:
                row[f"{btask}_output"] = value
        rows.append(row)
        for t, tid in items:
            claimed.append(Claimed(t["id"], t.get("content") or "", tid, name, shot_entity, t["project"]))
    return Plan(rows, claimed, rejected, ignored)


def write_csv(path: Path, rows: list[dict[str, str]]) -> None:
    columns = list(RESULT_COLUMNS)
    for r in rows:
        for k in r:
            if k not in columns:
                columns.append(k)
    with path.open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=columns)
        w.writeheader()
        w.writerows(rows)


# --------------------------------------------------------------------------- results -> Flow


def summarise(results: list[dict[str, Any]], shot: str, config: rb.Config) -> str:
    lines = []
    for r in results:
        if r["shot"] != shot:
            continue
        label = config.tasks[r["task"]].label if r["task"] in config.tasks else r["task"]
        line = f"{label}: {r['status'].upper()}"
        if r.get("seconds"):
            line += f" ({r['seconds']}s)"
        if r.get("output"):
            line += f"\n  output: {r['output']}"
        if r.get("files"):
            line += f"\n  files: {r['files']}"
        if r.get("message") and r["status"] != "ok":
            line += f"\n  {r['message']}"
        if r.get("log") and r["status"] == "failed":
            line += f"\n  log: {r['log']}"
        lines.append(line)
    return "\n".join(lines)


def report(flow: Flow, config: rb.Config, claimed: list[Claimed], results: list[dict[str, Any]], run_dir: Path) -> dict[str, int]:
    """Set each claimed Flow task to done/failed from results.json, with a note (and Version if enabled)."""
    st = flow.cfg.statuses
    by_key = {(r["shot"], r["task"]): r for r in results}
    done, failed = [], []
    extra: dict[int, dict[str, Any]] = {}
    output_ok = flow.has("Task", flow.cfg.output_field)
    for c in claimed:
        r = by_key.get((c.shot, c.batch_task))
        status = r["status"] if r else "missing"
        label = config.tasks[c.batch_task].label if c.batch_task in config.tasks else c.batch_task
        body = f"CS Studio batch run {run_dir.name}\n\n{summarise(results, c.shot, config)}"
        if status == "ok":
            done.append(c.flow_task_id)
            if output_ok:
                extra[c.flow_task_id] = {flow.cfg.output_field: r.get("output") or r.get("output_file", "")}
            subject = f"CS Studio: {label} done for {c.shot}"
        else:
            failed.append(c.flow_task_id)
            if not r:
                body += f"\n\n{label} did not run (no result recorded). Run folder: {run_dir}"
            subject = f"CS Studio: {label} {'skipped' if status == 'skipped' else 'failed'} for {c.shot}"
        flow.note(c.project, c.shot_entity, c.flow_task_id, subject, body)
        if status == "ok":
            flow.version(
                c.project, c.shot_entity, c.flow_task_id, f"{c.shot}_{c.batch_task}_csstudio_{run_dir.name[-15:]}",
                r.get("output") or "", body,
            )
    flow.set_status(done, st["done"], extra)
    flow.set_status(failed, st["failed"])
    return {"done": len(done), "failed": len(failed)}


# --------------------------------------------------------------------------- commands


def batch_config(cfg: FlowConfig) -> rb.Config:
    return rb.load_config((HERE / os.path.expanduser(cfg.tasks_file)).resolve())


def cmd_check(cfg: FlowConfig, flow: Flow) -> int:
    config = batch_config(cfg)
    ok = True
    print(f"Connected to {cfg.site} as script '{cfg.script_name}'.")
    have = flow.status_values()
    for key, code in cfg.statuses.items():
        mark = "ok" if code in have else "MISSING"
        ok &= code in have
        print(f"  task status {key:<8} '{code}': {mark}")
    checks = [("Task", cfg.task_description_field, "task description"), ("Task", cfg.output_field, "output path")]
    if cfg.plate.get("source", "shot_field") == "shot_field":
        checks.append(("Shot", cfg.plate.get("field", ""), "plate path"))
    checks += [
        ("Shot", cfg.colourspace_field, "colourspace"),
        ("Shot", cfg.first_frame_field, "first frame"),
        ("Shot", cfg.last_frame_field, "last frame"),
    ]
    for entity, name, what in checks:
        if not name:
            continue
        present = flow.has(entity, name)
        required = what == "plate path"
        ok &= present or not required
        print(f"  {entity}.{name:<22} ({what}): {'ok' if present else ('MISSING' if required else 'missing, optional')}")
    for b in cfg.add_tasks:
        if b not in config.tasks:
            ok = False
            print(f"  add_tasks: unknown batch task '{b}'")
    for k, v in cfg.task_map.items():
        if v not in config.tasks:
            ok = False
            print(f"  task_map: '{k}' -> unknown batch task '{v}'")
    if ok:
        tasks = flow.queued_tasks()
        plan = build_plan(flow, config, tasks)
        print(f"\n{len(tasks)} task(s) queued now: {len(plan.claimed)} would run, {len(plan.rejected)} have a problem, "
              f"{len(plan.ignored)} aren't CS Studio tasks.")
        for t, why in plan.rejected + plan.ignored:
            print(f"  {t.get('entity.Shot.code')} / {t.get('content')}: {why}")
    print("\nAll set." if ok else "\nFix the items marked MISSING (FLOW_GUIDE.md shows how).")
    return 0 if ok else 2


def cmd_run(cfg: FlowConfig, flow: Flow, extra_args: list[str]) -> int:
    config = batch_config(cfg)
    tasks = flow.queued_tasks()
    if not tasks:
        print("Nothing queued.")
        return 0
    plan = build_plan(flow, config, tasks)
    for t, why in plan.ignored:
        print(f"ignoring {t.get('entity.Shot.code')} / {t.get('content')}: {why}")
    if not plan.rows and not plan.rejected:
        return 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    work = cfg.work_path / (f"dryrun_{stamp}" if flow.dry_run else stamp)
    work.mkdir(parents=True, exist_ok=True)
    csv_path = work / "shots.csv"
    write_csv(csv_path, plan.rows)
    (work / "flow_tasks.json").write_text(json.dumps([c.__dict__ for c in plan.claimed], indent=2))
    print(f"{len(plan.rows)} shot(s), {len(plan.claimed)} Flow task(s) -> {csv_path}")

    # Problems found before running (no plate, plate missing) fail straight away, with the reason.
    for t, why in plan.rejected:
        print(f"  {t.get('entity.Shot.code')} / {t.get('content')}: FAILED, {why}")
        flow.note(t["project"], t["entity"], t["id"], f"CS Studio: could not start {t.get('content')}", why)
    flow.set_status([t["id"] for t, _ in plan.rejected], cfg.statuses["failed"])
    if not plan.rows:
        return 1

    flow.set_status([c.flow_task_id for c in plan.claimed], cfg.statuses["running"])
    runs = work / "batch_runs"
    cmd = [sys.executable, str(HERE / "run_batch.py"), str(csv_path), "--tasks-file",
           str((HERE / cfg.tasks_file).resolve()), "--runs-dir", str(runs), "--force", *cfg.batch_args, *extra_args]
    if flow.dry_run:
        cmd.append("--dry-run")
    print("Running:", " ".join(cmd), flush=True)
    try:
        proc = subprocess.run(cmd)
        code = proc.returncode
    except BaseException:
        # Don't leave tasks stuck in "running" if the batch can't start or is interrupted.
        flow.set_status([c.flow_task_id for c in plan.claimed], cfg.statuses["failed"])
        raise
    if flow.dry_run:
        print(f"\nDry run: nothing changed in Flow. CSV: {csv_path}")
        return code
    run_dirs = sorted(p for p in runs.glob("*") if (p / "results.json").exists()) if runs.exists() else []
    if not run_dirs:
        msg = f"the batch stopped before running anything (exit code {code}); see the terminal output"
        for c in plan.claimed:
            flow.note(c.project, c.shot_entity, c.flow_task_id, "CS Studio: batch did not start", msg)
        flow.set_status([c.flow_task_id for c in plan.claimed], cfg.statuses["failed"])
        print(f"error: {msg}", file=sys.stderr)
        return 1
    run_dir = run_dirs[-1]
    results = json.loads((run_dir / "results.json").read_text())
    counts = report(flow, config, plan.claimed, results, run_dir)
    print(f"Flow updated: {counts['done']} done, {counts['failed']} failed. Run folder: {run_dir}")
    return 1 if counts["failed"] else 0


def cmd_report(cfg: FlowConfig, flow: Flow, run_dir: Path) -> int:
    """Re-send a finished run's results (e.g. after the network dropped while reporting)."""
    run_dir = run_dir.resolve()
    work = run_dir.parent.parent if run_dir.parent.name == "batch_runs" else run_dir
    tasks_json = work / "flow_tasks.json"
    if not tasks_json.exists():
        raise BridgeError(f"no flow_tasks.json in {work}")
    claimed = [Claimed(**c) for c in json.loads(tasks_json.read_text())]
    if run_dir == work:
        dirs = sorted(p for p in (work / "batch_runs").glob("*") if (p / "results.json").exists())
        if not dirs:
            raise BridgeError(f"no results.json under {work / 'batch_runs'}")
        run_dir = dirs[-1]
    results = json.loads((run_dir / "results.json").read_text())
    counts = report(flow, batch_config(cfg), claimed, results, run_dir)
    print(f"Flow updated: {counts['done']} done, {counts['failed']} failed.")
    return 0


class Lock:
    """One bridge pass at a time (a pass can take hours; watch/launchd must not start a second)."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.f: Any = None

    def __enter__(self) -> bool:
        import fcntl

        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.f = self.path.open("w")
        try:
            fcntl.flock(self.f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            return False
        self.f.write(str(os.getpid()))
        self.f.flush()
        return True

    def __exit__(self, *exc: Any) -> None:
        self.f.close()


def main(argv: list[str] | None = None, sg: Any = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--config", type=Path, default=DEFAULT_CONFIG, help="flow_config.json")
    sub = ap.add_subparsers(dest="cmd", required=True)
    sub.add_parser("check", help="test the connection and Flow setup; changes nothing")
    p_run = sub.add_parser("run", help="one pass: claim queued tasks, run the batch, report back")
    p_run.add_argument("--dry-run", action="store_true", help="build the CSV and show the plan; change nothing in Flow")
    p_watch = sub.add_parser("watch", help="do a pass every N seconds until stopped (Ctrl+C)")
    p_watch.add_argument("--every", type=float, default=300, help="seconds between passes (default 300)")
    p_rep = sub.add_parser("report", help="send a finished run's results to Flow again")
    p_rep.add_argument("run_dir", type=Path)
    args, extra = ap.parse_known_args(argv)
    if extra and args.cmd not in ("run", "watch"):
        ap.error(f"unrecognised arguments: {' '.join(extra)}")

    try:
        cfg = load_flow_config(args.config)
        conn = sg if sg is not None else connect(cfg)
        flow = Flow(conn, cfg, dry_run=getattr(args, "dry_run", False))
        if args.cmd == "check":
            return cmd_check(cfg, flow)
        if args.cmd == "report":
            return cmd_report(cfg, flow, args.run_dir)
        lock = Lock(cfg.work_path / ".bridge.lock")
        while True:
            with lock as got:
                if not got:
                    print("Another bridge pass is still running; skipping this one.")
                    code = 0
                elif args.cmd == "run":
                    code = cmd_run(cfg, flow, extra)
                else:
                    try:
                        code = cmd_run(cfg, flow, extra)
                    except (BridgeError, rb.BatchError, KeyboardInterrupt):
                        raise
                    except Exception as e:  # noqa: BLE001 - a network blip shouldn't stop the watcher
                        print(f"pass failed, will retry: {type(e).__name__}: {e}", file=sys.stderr)
                        code = 1
            if args.cmd == "run":
                return code
            print(f"Next check in {int(args.every)}s ({datetime.now():%H:%M:%S}). Ctrl+C to stop.", flush=True)
            time.sleep(args.every)
    except BridgeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except rb.BatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130


if __name__ == "__main__":
    sys.exit(main())
