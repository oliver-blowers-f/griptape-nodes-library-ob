#!/usr/bin/env python3
"""CS Studio Flow bridge: run Griptape workflows from task statuses in Autodesk Flow Production Tracking.

Each shot has one Flow task per workflow (Denoise -> Lens -> Key / Roto / Cleanup), chained with
Flow task dependencies (the "CS Studio - ..." task templates). Setting a task to "Run In Griptape"
runs that one workflow: its input is the upstream task's output (CS Output), or the shot's plate
for the first task. It goes "Running In Griptape", then "Pending Review" with its output path, or
"Griptape Failed" with a note so it can be handed to an artist. Approving a task queues the next
one (auto_queue_next).

    python3 batch/flow_bridge.py check              # test the connection and the Flow setup, change nothing
    python3 batch/flow_bridge.py run --dry-run      # show what would run, change nothing in Flow
    python3 batch/flow_bridge.py run                # do one pass: claim, run, report
    python3 batch/flow_bridge.py watch --every 300  # keep doing passes every 5 minutes
    python3 batch/flow_bridge.py report TASK_FOLDER # send one finished task's results to Flow again
    python3 batch/flow_bridge.py version TASK_FOLDER...  # make the review Version for finished task(s), nothing else

Each review Version gets a proxy movie (batch/make_proxy.py: EXR -> OCIO display -> H.264 MOV beside the
frames) set as Path to Movie and uploaded to Uploaded Movie, so it plays in Flow. A single frame, or a
sequence whose movie can't be made, gets a JPEG as thumbnail and Uploaded Movie instead.

Settings are in flow_config.json next to this file (see batch/FLOW_GUIDE.md). The API key is read
from $CSSTUDIO_FLOW_KEY or the file named by "api_key_file"; it is never written anywhere.
Needs shotgun_api3 (pip install shotgun_api3) in the Python that runs this script.
"""

from __future__ import annotations

import argparse
import csv
import json
import os
import shutil
import stat
import re
import subprocess
import sys
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import cloud_cost  # noqa: E402
import run_batch as rb  # noqa: E402

sys.path.insert(0, str(HERE.parent))
from ob_tools.core import nukescript as nks  # noqa: E402  (pure Python: no engine packages needed)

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
    ca_certs: str = ""  # CA bundle for a TLS-inspecting proxy; blank = $SSL_CERT_FILE, else Python's default
    projects: list[Any] = field(default_factory=list)  # project names or ids; empty = all active projects
    statuses: dict[str, str] = field(
        default_factory=lambda: {"queued": "csq", "running": "csr", "done": "rev", "failed": "csf"}
    )
    approved_statuses: list[str] = field(default_factory=lambda: ["apr", "fin"])  # upstream counts as signed off
    skip_statuses: list[str] = field(default_factory=lambda: ["na", "omt"])  # upstream not needed: ignored
    auto_queue_next: bool = True  # approving a task sets the downstream task(s) to "queued"
    task_map: dict[str, str] = field(default_factory=dict)  # Flow task name or step -> batch task id
    task_description_field: str = "sg_description"
    plate: dict[str, Any] = field(default_factory=lambda: {"source": "shot_field", "field": "sg_cs_plate_path"})
    colourspace_field: str = "sg_cs_colourspace"
    first_frame_field: str = "sg_head_in"
    last_frame_field: str = "sg_tail_out"
    output_field: str = "sg_cs_output"
    post_notes: bool = True
    create_versions: bool = False
    nuke_script_field: str = "sg_cs_nuke_script"  # Version field for the task's Nuke script; blank = description only
    write_nuke_script: bool = True  # task published no .nk (Denoise): write a Read-node script beside the frames
    upload_movie: bool = True  # make a proxy MOV for each review Version and upload it (warns only on failure)
    proxy_fps: float = 24.0
    proxy_python: str = ""  # Python with numpy/OpenEXR/PyOpenColorIO/Pillow; blank = the repo's .venv
    version_department: str = "CS Studio"  # Version.sg_department on bridge Versions (kept out of plate lookups)
    check_masks: bool = True  # note each masked task's mask coverage; flag a big drop against the approved run
    report_cost: bool = True  # price the job's Griptape Cloud generations: note line, Task field, ledger
    cost_field: str = "sg_cs_cost"  # Task field (Float or Currency) for the job's cloud cost in USD
    cost_usd_per_credit: float = 0.01  # provider credits -> USD (Black Forest Labs: 1 credit = $0.01)
    cost_ledger: str = "costs.csv"  # one row per job, in work_dir; blank = none
    cost_estimates: dict[str, dict[str, Any]] | None = None  # list prices for models with no reported cost; None = built in
    work_dir: str = "~/CSStudio/flow_runs"
    tasks_file: str = "tasks.json"
    batch_args: list[str] = field(default_factory=list)
    # Kickoff (autopilot) projects. All off by default, so existing projects behave as before.
    autopilot: bool = False  # a finished step (Pending Review) queues the next one without approval
    autopilot_wait: list[str] = field(default_factory=list)  # batch tasks that still wait for approval
    output_template: str = ""  # overrides tasks.json outputs; relative to the shot's plate folder
    publish_outputs: bool = False  # copy each finished .../work/... version to .../publish/..., read-only; Flow points there
    spend_cap_project: float = 0.0  # USD; 0 = no cap. Stops cloud steps once the ledger reaches it
    spend_cap_field: str = "sg_cs_spend_cap"  # Shot field with a per-shot cap (USD); blank or 0 = none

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
        ca = os.path.expanduser(cfg.ca_certs or os.environ.get("SSL_CERT_FILE", ""))
        kwargs = {"ca_certs": ca} if ca else {}
        return shotgun_api3.Shotgun(cfg.site, script_name=cfg.script_name, api_key=read_api_key(cfg), **kwargs)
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
        self.last_proxy_problem = ""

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
        return self.tasks_with_status(self.cfg.statuses["queued"])

    def tasks_with_status(self, status: str) -> list[dict[str, Any]]:
        fields = ["content", "step.Step.code", "entity", "entity.Shot.code", "project", "sg_status_list",
                  "upstream_tasks", "downstream_tasks"]
        if self.has("Task", self.cfg.output_field):
            fields.append(self.cfg.output_field)
        if self.has("Task", self.cfg.task_description_field):
            fields.append(self.cfg.task_description_field)
        elif self.cfg.task_description_field:
            self.warn(f"Task field '{self.cfg.task_description_field}' doesn't exist, task descriptions will be blank")
        fields += self.shot_fields()
        filters = [
            ["sg_status_list", "is", status],
            ["entity", "type_is", "Shot"],
            *self.project_filter(),
        ]
        return self.with_approved_output(
            self.sg.find("Task", filters, fields, order=[{"field_name": "id", "direction": "asc"}])
        )

    def with_approved_output(self, tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Point each task's output field at its approved Version: Flow is the record of what was signed off.

        The task's CS Output is only its last run, which may be a test nobody approved; downstream
        tasks (Compositing) must use the Version that was approved. With several approved, the
        newest. A task with no approved Version keeps its CS Output (approved on the task itself).
        """
        cfg = self.cfg
        ids = [t["id"] for t in tasks]
        if not ids or not self.has("Task", cfg.output_field) or not self.has("Version", "sg_path_to_frames"):
            return tasks
        versions = self.sg.find(
            "Version",
            [["sg_task", "in", [{"type": "Task", "id": i} for i in ids]], ["sg_status_list", "in", cfg.approved_statuses]],
            ["code", "sg_task", "sg_status_list", "sg_path_to_frames", "created_at"],
            order=[{"field_name": "created_at", "direction": "asc"}],
        )
        by_task: dict[int, list[dict[str, Any]]] = {}
        for v in versions:  # oldest first, so the newest approved Version wins
            if v.get("sg_task") and local_path(v.get("sg_path_to_frames")):
                by_task.setdefault(v["sg_task"]["id"], []).append(v)
        out = []
        for t in tasks:
            since = plate_time(local_path(t.get(f"entity.Shot.{cfg.plate.get('field', '')}"))) if cfg.publish_outputs else 0.0
            fresh = [v for v in by_task.get(t["id"], []) if not since or _epoch(v.get("created_at")) >= since]
            if since and len(fresh) < len(by_task.get(t["id"], [])):
                print(f"  {t.get('content') or t['id']}: approved Version(s) made before the shot's current plate "
                      "are ignored (new plate version)")
            v = fresh[-1] if fresh else None
            if v:
                path = local_path(v["sg_path_to_frames"])
                if local_path(t.get(cfg.output_field)) != path:
                    print(f"  {t.get('content') or t['id']}: using approved Version {v.get('code')} ({path}), "
                          "not the task's last run")
                t = {**t, cfg.output_field: path}
            out.append(t)
        return out

    def task_cost(self, task_id: int) -> float:
        """The cost already on a task (the cost field), 0 when blank."""
        rows = self.sg.find("Task", [["id", "in", [task_id]]], [self.cfg.cost_field])
        try:
            return float((rows[0].get(self.cfg.cost_field) if rows else 0) or 0)
        except (TypeError, ValueError):
            return 0.0

    def get_tasks(self, ids: list[int]) -> dict[int, dict[str, Any]]:
        if not ids:
            return {}
        fields = ["content", "step.Step.code", "sg_status_list", "upstream_tasks"]
        plate_field = self.cfg.plate.get("field", "") if self.cfg.plate.get("source") == "shot_field" else ""
        if plate_field and self.has("Shot", plate_field):
            fields.append(f"entity.Shot.{plate_field}")
        if self.has("Task", self.cfg.task_description_field):
            fields.append(self.cfg.task_description_field)
        if self.has("Task", self.cfg.output_field):
            fields.append(self.cfg.output_field)
        return {t["id"]: t for t in self.with_approved_output(self.sg.find("Task", [["id", "in", ids]], fields))}

    def set_status(self, task_ids: list[int], status: str, extra: dict[int, dict[str, Any]] | None = None) -> None:
        if not task_ids or self.dry_run:
            return
        reqs = []
        for tid in task_ids:
            data = {"sg_status_list": status, **((extra or {}).get(tid, {}))}
            reqs.append({"request_type": "update", "entity_type": "Task", "entity_id": tid, "data": data})
        self.sg.batch(reqs)

    def note(self, project: dict, shot: dict, task_id: int, subject: str, body: str,
             fields: dict[str, Any] | None = None) -> None:
        """Post the job's note. `fields` (the run's cost: NOTE_COST_FIELDS) are set where the Note
        entity has them, so a Flow page can graph spend per run over time."""
        if self.dry_run or not self.cfg.post_notes:
            return
        data = {
            "project": project,
            "subject": subject,
            "content": body,
            "note_links": [shot],
            "tasks": [{"type": "Task", "id": task_id}],
        }
        data |= {k: v for k, v in (fields or {}).items() if self.has("Note", k)}
        self.sg.create("Note", data)

    def version(self, project: dict, shot: dict, task_id: int, code: str, path: str, body: str,
                nuke_script: str = "", force: bool = False, colourspace: str = "") -> str:
        """Make the review Version for a finished task: Path to Frames, frame range and Nuke script.
        Returns "created", "exists" (same name already on the shot) or "skipped". A proxy movie problem
        never fails it: it is left in last_proxy_problem (and warned)."""
        self.last_proxy_problem = ""
        if self.dry_run or not path or not (self.cfg.create_versions or force):
            return "skipped"
        movie_field = "sg_uploaded_movie" if self.has("Version", "sg_uploaded_movie") else ""
        nk_field = self.cfg.nuke_script_field if self.cfg.nuke_script_field and self.has(
            "Version", self.cfg.nuke_script_field) else ""
        existing = self.sg.find_one("Version", [["entity", "is", shot], ["code", "is", code]],
                                    ["id", *([movie_field] if movie_field else []), *([nk_field] if nk_field else [])])
        if existing:  # re-sending a report must not make a duplicate; just add a missing movie / script
            if nk_field and nuke_script and (not existing.get(nk_field) or (
                    force and existing[nk_field] != nuke_script and "/publish/" in existing[nk_field].replace(os.sep, "/"))):
                # empty, or (backfill) still pointing at the read-only publish copy: link the work script
                self.sg.update("Version", existing["id"], {nk_field: nuke_script})
            if movie_field and not existing.get(movie_field) and (frames_on_disk(path)[2] or os.path.isfile(path)):
                self.last_proxy_problem = self.attach_proxy(existing["id"], path, colourspace)
            return "exists"
        data: dict[str, Any] = {
            "project": project,
            "code": code,
            "entity": shot,
            "sg_task": {"type": "Task", "id": task_id},
            "description": body,
        }
        optional: dict[str, Any] = {"sg_path_to_frames": path}
        first, last, count = frames_on_disk(path)
        if not nuke_script and self.cfg.write_nuke_script and count:
            nuke_script = write_read_script(path, first, last, colourspace)
        if count:
            optional.update(sg_first_frame=first, sg_last_frame=last, frame_range=f"{first}-{last}", frame_count=count)
        if self.cfg.version_department:
            optional["sg_department"] = self.cfg.version_department
        if nuke_script and self.cfg.nuke_script_field:
            if self.has("Version", self.cfg.nuke_script_field):
                optional[self.cfg.nuke_script_field] = nuke_script
            else:
                self.warn(f"Version field '{self.cfg.nuke_script_field}' doesn't exist; the Nuke script path is "
                          "only in the Version description")
        data.update({k: v for k, v in optional.items() if self.has("Version", k)})
        made = self.sg.create("Version", data)
        if count or os.path.isfile(path):  # a path to one frame has no ####, so it counts 0
            self.last_proxy_problem = self.attach_proxy(made["id"], path, colourspace)
        return "created"

    def attach_proxy(self, version_id: int, frames: str, colourspace: str = "") -> str:
        """Render the proxy movie and upload it to the Version. Returns '' or what went wrong.
        One frame, or a movie that can't be made: a still is uploaded, so the Version isn't blank."""
        if self.dry_run or not self.cfg.upload_movie:
            return ""
        if frames_on_disk(frames)[2] < 2:
            return self.attach_still(version_id, frames, colourspace)
        try:
            movie = make_proxy_movie(self.cfg, frames, colourspace)
            if self.has("Version", "sg_path_to_movie"):
                self.sg.update("Version", version_id, {"sg_path_to_movie": movie})
            self.sg.upload("Version", version_id, movie, field_name="sg_uploaded_movie")
        except Exception as e:  # noqa: BLE001 - a missing movie must never fail the task
            problem = f"proxy movie not uploaded: {e}"
            self.warn(problem)
            still = self.attach_still(version_id, frames, colourspace)
            return f"{problem}\n{still}" if still else problem
        return ""

    def attach_still(self, version_id: int, frames: str, colourspace: str = "") -> str:
        """Upload a JPEG of the first frame as the Version's thumbnail and as what its player shows."""
        try:
            still = make_proxy_still(self.cfg, frames, colourspace)
            self.sg.upload_thumbnail("Version", version_id, still)
            if self.has("Version", "sg_uploaded_movie"):
                self.sg.upload("Version", version_id, still, field_name="sg_uploaded_movie")
        except Exception as e:  # noqa: BLE001 - a missing picture must never fail the task
            problem = f"still not uploaded: {e}"
            self.warn(problem)
            return problem
        return ""


def proxy_python(cfg: FlowConfig) -> str:
    cand = os.path.expanduser(cfg.proxy_python) if cfg.proxy_python else str(HERE.parent / ".venv" / "bin" / "python")
    if not os.path.isfile(cand):
        raise BridgeError(f"no Python for proxy movies at {cand} (set proxy_python in flow_config.json)")
    return cand


def mask_coverage(cfg: FlowConfig, command: str, output: str) -> dict[str, Any]:
    """Run ob_tools.core.cleanup.coverage (record or approve) for a task's output, with the library's
    Python. Returns its result ({} when the check is off or fails: it only warns)."""
    if not cfg.check_masks or not output:
        return {}
    try:
        proc = subprocess.run(
            [proxy_python(cfg), "-m", "ob_tools.core.cleanup.coverage", command, output],
            capture_output=True, text=True, timeout=600, cwd=str(HERE.parent),
        )
    except (BridgeError, OSError, subprocess.TimeoutExpired) as e:
        print(f"warning: mask coverage check skipped: {e}", file=sys.stderr)
        return {}
    line = next((ln for ln in reversed(proc.stdout.splitlines()) if ln.startswith("COVERAGE_RESULT ")), "")
    if not line:
        print(f"warning: mask coverage check failed: {proc.stderr.strip()[-300:]}", file=sys.stderr)
        return {}
    return json.loads(line[len("COVERAGE_RESULT "):])


_NO_WRITE = ~(stat.S_IWUSR | stat.S_IWGRP | stat.S_IWOTH)


@contextmanager
def writable(folder: Path):
    """Open a read-only (published) folder for writing just for the block, then lock it again,
    together with every file made in it meanwhile. A writable folder is left as it is."""
    locked = folder.is_dir() and not folder.stat().st_mode & stat.S_IWUSR
    before = set(folder.iterdir()) if locked else set()
    if locked:
        folder.chmod(folder.stat().st_mode | stat.S_IWUSR)
    try:
        yield
    finally:
        if locked:
            for f in set(folder.iterdir()) - before:
                if f.is_file():
                    f.chmod(f.stat().st_mode & _NO_WRITE)
            folder.chmod(folder.stat().st_mode & _NO_WRITE)


def make_proxy_movie(cfg: FlowConfig, frames: str, colourspace: str = "") -> str:
    """Run make_proxy.py for an EXR sequence; returns the movie path."""
    return _run_proxy(cfg, frames, colourspace, ["--fps", f"{cfg.proxy_fps:g}"])


def make_proxy_still(cfg: FlowConfig, frames: str, colourspace: str = "") -> str:
    """Run make_proxy.py --still; returns the JPEG's path."""
    return _run_proxy(cfg, frames, colourspace, ["--still"])


def _run_proxy(cfg: FlowConfig, frames: str, colourspace: str, options: list[str]) -> str:
    cmd = [proxy_python(cfg), str(HERE / "make_proxy.py"), frames, *options]
    if colourspace and colourspace.lower() != "auto":
        cmd += ["--colourspace", colourspace]
    with writable(Path(frames).parent):  # a read-only publish folder (Kickoff) is opened just for the movie
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=4 * 3600)
    line = next((ln for ln in reversed(proc.stdout.splitlines()) if ln.startswith("PROXY_RESULT ")), "")
    if not line:
        raise BridgeError(f"make_proxy.py gave no result (exit {proc.returncode}): {proc.stderr.strip()[-300:]}")
    result = json.loads(line[len("PROXY_RESULT "):])
    if not result.get("ok") or not os.path.isfile(result.get("movie", "")):
        raise BridgeError(result.get("error") or "make_proxy.py made no movie")
    return result["movie"]


_FRAME_TOKEN = re.compile(r"(#+|%0(\d+)d|@+)")


def frames_on_disk(pattern: str) -> tuple[int | None, int | None, int]:
    """(first, last, count) of the frames that exist for a '####' / '%04d' sequence path."""
    folder, base = os.path.split(pattern)
    tokens = list(_FRAME_TOKEN.finditer(base))
    if not tokens or not os.path.isdir(folder or "."):
        return None, None, 0
    m = tokens[-1]
    rx = re.compile(re.escape(base[: m.start()]) + r"(-?\d+)" + re.escape(base[m.end():]) + "$")
    frames = sorted(int(f.group(1)) for f in map(rx.match, os.listdir(folder or ".")) if f)
    return (frames[0], frames[-1], len(frames)) if frames else (None, None, 0)


def write_read_script(pattern: str, first: int, last: int, colourspace: str = "") -> str:
    """A small Nuke script for a task that wrote none (e.g. Denoise): a Read of the sequence and a
    Write to the next version folder, beside the frames. Returns its path ('' if it couldn't be
    written). An existing script is left alone. The colourspace is the shot's, or with 'auto' the
    one the EXR header names."""
    folder, base = os.path.split(pattern)
    m = list(_FRAME_TOKEN.finditer(base))[-1]
    pad = int(m.group(2)) if m.group(2) else len(m.group(1))
    nuke_file = os.path.join(folder, base[: m.start()] + f"%0{pad}d" + base[m.end():]).replace(os.sep, "/")
    stem = base[: m.start()].rstrip("._-") or "frames"
    path = os.path.join(folder, f"{stem}.nk")
    cs = colourspace if colourspace and colourspace.lower() != "auto" else nks.exr_colorspace(pattern)
    s = nks.Script(first, last, *_display_size(pattern))
    rd = nks.read(s, f"Read_{stem}", nuke_file, x=0, y=0, colorspace=cs or None, label=os.path.basename(folder))
    out = nks.dot(s, "OUT", rd, x=0, y=200, label="OUT")
    write_to = nks.next_version(nuke_file)
    wr = nks.write(s, "Write", out, write_to, x=0, y=260, channels="all", colorspace=cs or None,
                   label="renders to " + Path(write_to).parent.name)
    s.backdrop(stem, [rd, out, wr], nks.TEAL)
    try:
        if not os.path.exists(path):
            nks.save(path, s.text("Flow bridge"))
    except OSError:
        return ""
    return path


def _nuke_seq(pattern: str) -> str:
    """'####' / '%04d' / '@' sequence path in Nuke's %0Nd form."""
    folder, base = os.path.split(pattern)
    tokens = list(_FRAME_TOKEN.finditer(base))
    if not tokens:
        return pattern.replace(os.sep, "/")
    m = tokens[-1]
    pad = int(m.group(2)) if m.group(2) else len(m.group(1))
    return os.path.join(folder, base[: m.start()] + f"%0{pad}d" + base[m.end():]).replace(os.sep, "/")


def write_pickup_script(output: str, input_path: str, colourspace: str = "", label: str = "",
                        reference: str = "") -> str:
    """The artist pick-up script for a task whose workflow writes none (Denoise, Replacement Look):
    the task's INPUT Read -> a WORK dot (the artist's own version goes here) -> a Write to the task's
    next version folder, plus Griptape's result as a reference Read (`reference`, e.g. its publish
    path). Written beside the output as <shot>_<task>.nk over the output's frame range, so an artist
    can take the step over if Griptape's result isn't right; once their render is a Version approved
    in Flow, the next step uses it. Returns the path, '' if it couldn't be made; an existing script
    is left alone."""
    first, last, count = frames_on_disk(output)
    if not count:
        return ""
    folder, base = os.path.split(output)
    m = list(_FRAME_TOKEN.finditer(base))
    stem = (base[: m[-1].start()] if m else Path(base).stem).rstrip("._-") or "frames"
    path = os.path.join(folder, f"{stem}.nk")
    if os.path.exists(path):
        return path
    has_input = bool(input_path) and frames_on_disk(input_path)[2] > 0
    cs = colourspace if colourspace and colourspace.lower() != "auto" else nks.exr_colorspace(
        input_path if has_input else output)
    s = nks.Script(first, last, *_display_size(input_path if has_input else output))
    what = label or "this step"
    out_nk = _nuke_seq(output)
    write_to = nks.next_version(out_nk)
    members = []
    if has_input:
        src = nks.read(s, "Read_INPUT", _nuke_seq(input_path), x=0, y=0, colorspace=cs or None,
                       label="INPUT\n" + os.path.basename(os.path.dirname(input_path)))
        members.append(src)
    else:  # input gone: start from Griptape's result instead
        src = nks.read(s, "Read_INPUT", reference or out_nk, x=0, y=0, colorspace=cs or None,
                       label="INPUT (Griptape result)")
        members.append(src)
    work = nks.dot(s, "WORK", src, x=0, y=220, label="ARTIST WORK HERE")
    wr = nks.write(s, f"Write_{tcl_task(stem)}", work, write_to, x=0, y=320, channels="all",
                   colorspace=cs or None, label="renders to " + Path(write_to).parent.name)
    s.backdrop(f"{what}: artist version", [*members, work, wr], nks.TEAL)
    ref = nks.read(s, "Read_GRIPTAPE", _nuke_seq(reference or output), x=300, y=0, colorspace=cs or None,
                   label="GRIPTAPE RESULT\n" + Path(reference or output).parent.name)
    s.backdrop("Griptape result (reference)", [ref], nks.GREY)
    s.sticky("README", f"{what}: Griptape's result is on the right for reference.\n"
             "To do it by hand: put your work on the WORK dot, render the Write,\n"
             "then publish the render as a Version in Flow and approve it.\n"
             "The next step uses the approved Version.", x=600, y=0)
    try:
        nks.save(path, s.text(f"{what} pick-up"))
    except OSError:
        return ""
    return path


def tcl_task(stem: str) -> str:
    """'pine01_001_0010_denoise' -> 'denoise' (the Write is named after the task)."""
    return stem.rsplit("_", 1)[-1] if "_" in stem else stem


def _display_size(pattern: str) -> tuple[int, int]:
    """Width and height from the first frame's EXR header (1920x1080 if it can't be read)."""
    dw = nks.exr_attributes(nks.first_frame_file(pattern), ("displayWindow",)).get("displayWindow")
    if isinstance(dw, tuple) and len(dw) == 4:
        return dw[2] - dw[0] + 1, dw[3] - dw[1] + 1
    return 1920, 1080


def plate_time(plate: str) -> float:
    """When the shot's current plate was published (its folder's time), 0 if unknown. Approved
    Versions older than this were made from an earlier plate version."""
    folder = os.path.dirname(os.path.expanduser(plate or ""))
    try:
        return os.path.getmtime(folder) if folder and os.path.isdir(folder) else 0.0
    except OSError:
        return 0.0


def _epoch(value: Any) -> float:
    """A Flow datetime (or ISO text) as seconds; +inf when unknown, so an unreadable time never hides a Version."""
    if isinstance(value, datetime):
        return value.timestamp()
    try:
        return datetime.fromisoformat(str(value)).timestamp()
    except (TypeError, ValueError):
        return float("inf")


def published_files(files: str) -> dict[str, str]:
    """run_batch's 'name=path; name=path' column as a dict."""
    out: dict[str, str] = {}
    for part in (files or "").split(";"):
        name, sep, path = part.strip().partition("=")
        if sep and path.strip():
            out[name.strip()] = path.strip()
    return out


def nuke_script_of(files: str) -> str:
    """The task's Nuke script from its published files (nuke_script, cleanup_nuke_script, any .nk)."""
    pub = published_files(files)
    for name, path in pub.items():
        if "nuke_script" in name:
            return path
    return next((p for p in pub.values() if p.lower().endswith(".nk")), "")


def version_code(shot: str, batch_task: str, output: str, run_name: str) -> str:
    """PINE_0010_denoise_v002 from the output's version folder, else a run-stamped name."""
    m = re.search(r"[\\/](v\d+)[\\/]", output or "")
    return f"{shot}_{batch_task}_{m.group(1)}" if m else f"{shot}_{batch_task}_csstudio_{run_name[-15:]}"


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
        if flow.cfg.version_department and flow.has("Version", "sg_department"):
            filters.append(["sg_department", "is_not", flow.cfg.version_department])  # not our own review Versions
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


# --------------------------------------------------------------------------- queued task -> job


@dataclass
class Job:
    """One queued Flow task to run as one batch task."""

    flow_task_id: int
    flow_task_name: str
    batch_task: str
    shot: str
    shot_entity: dict[str, Any]
    project: dict[str, Any]
    row: dict[str, str]  # the one-row shots CSV for run_batch.py
    remarks: str = ""  # for the Flow note, e.g. upstream tasks left out of a Compositing run


@dataclass
class Plan:
    jobs: list[Job]
    rejected: list[tuple[dict[str, Any], str]]  # (task, why) -> set failed with this message
    ignored: list[tuple[dict[str, Any], str]]  # queued but not a CS Studio task (unknown name)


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


def absolute_output(template: str, shot_plate: str) -> str:
    """Output template made absolute against the shot's original plate folder, so every task in the
    chain writes beside the plate (../prep/<task>/v###/) and not beside the upstream task's output."""
    text = os.path.expanduser(template.strip())
    if os.path.isabs(text):
        return text
    trailing = text.endswith(("/", os.sep))
    out = os.path.normpath(os.path.join(os.path.dirname(os.path.abspath(shot_plate)), text))
    return out + os.sep if trailing else out


# Batch tasks whose outputs are element EXRs, in the order Compositing merges them (later on top).
ELEMENT_TASKS = ("cleanup", "cleanup_paint", "replace")
MULTI_INPUT_TASKS = ("comp",)  # batch tasks that take every upstream element output


def upstream_elements(cfg: FlowConfig, config: rb.Config, outs: list[tuple[dict[str, Any], str]]) -> list[str]:
    """The upstream outputs that are element EXRs (Cleanup, Object Replacement), in merge order."""
    found = []
    for u, out in outs:
        tid = map_task(u, cfg, config)
        if tid in ELEMENT_TASKS:
            found.append((ELEMENT_TASKS.index(tid), out))
    return [out for _, out in sorted(found, key=lambda x: x[0])]


def build_plan(flow: Flow, config: rb.Config, tasks: list[dict[str, Any]]) -> Plan:
    cfg = flow.cfg
    jobs: list[Job] = []
    rejected: list[tuple[dict[str, Any], str]] = []
    ignored: list[tuple[dict[str, Any], str]] = []
    upstream_ids = sorted({u["id"] for t in tasks for u in (t.get("upstream_tasks") or [])})
    upstream = flow.get_tasks(upstream_ids)
    plates: dict[int, tuple[str, int | None, int | None]] = {}
    for t in tasks:
        tid = map_task(t, cfg, config)
        if tid is None:
            ignored.append((t, f"no batch task matches '{t.get('content')}' (step '{t.get('step.Step.code')}')"))
            continue
        if config.tasks[tid].workflow is None:
            rejected.append((t, f"{config.tasks[tid].label} has no Griptape workflow yet (tasks.json)"))
            continue
        shot_entity = {"type": "Shot", "id": t["entity"]["id"]}
        shot = t.get("entity.Shot.code") or t["entity"].get("name") or f"shot{shot_entity['id']}"
        if shot_entity["id"] not in plates:
            plates[shot_entity["id"]] = resolve_plate(flow, shot_entity, t)
        shot_plate, v_first, v_last = plates[shot_entity["id"]]
        if not shot_plate:
            rejected.append((t, "no plate path found in Flow for this shot"))
            continue

        # Input: the upstream task's output, or the shot's plate for the first task in the chain.
        ups = [upstream[u["id"]] for u in (t.get("upstream_tasks") or []) if u["id"] in upstream]
        ups = [u for u in ups if u.get("sg_status_list") not in cfg.skip_statuses]
        elements: list[str] = []
        remarks = ""
        if ups:
            outs = [(u, local_path(u.get(cfg.output_field))) for u in ups]
            missing = [u.get("content") or str(u["id"]) for u, o in outs if not o]
            if missing and tid in MULTI_INPUT_TASKS:
                # Compositing: an element task that never ran (still waiting, no output) isn't part of
                # this shot's comp; comp the elements that exist as long as there is at least one.
                unstarted = [u for u, o in outs if not o and u.get("sg_status_list") == "wtg"]
                kept = [(u, o) for u, o in outs if o]
                if unstarted and len(unstarted) == len(missing) and upstream_elements(cfg, config, kept):
                    names = ", ".join(u.get("content") or str(u["id"]) for u in unstarted)
                    remarks = f"Left out (waiting, no CS Output yet): {names}"
                    print(f"  {shot} / {t.get('content')}: {remarks}")
                    outs, missing = kept, []
            if missing:
                rejected.append((t, f"upstream task {', '.join(missing)} has no CS Output yet; run it first"))
                continue
            elements = upstream_elements(cfg, config, outs)
            plate = elements[0] if elements else outs[0][1]
        else:
            plate = shot_plate
        if not rb.plate_exists(os.path.expanduser(plate)):
            rejected.append((t, f"input not found on disk: {plate}"))
            continue

        row = {
            "shot": shot,
            "plate_path": plate,
            "colourspace": (t.get(f"entity.Shot.{cfg.colourspace_field}") or "").strip() or "auto",
            "first_frame": _int(t.get(f"entity.Shot.{cfg.first_frame_field}")) or _int(v_first),
            "last_frame": _int(t.get(f"entity.Shot.{cfg.last_frame_field}")) or _int(v_last),
            "tasks": config.tasks[tid].label,
            "task_description": (t.get(cfg.task_description_field) or "").strip(),
            "notes": f"Flow task {t['id']}",
            "upstream_outputs": ";".join(elements),
            f"{tid}_output": absolute_output(cfg.output_template or config.output_template(tid), shot_plate),
        }
        jobs.append(Job(t["id"], t.get("content") or "", tid, shot, shot_entity, t["project"], row, remarks))
    return Plan(jobs, rejected, ignored)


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


# --------------------------------------------------------------------------- approvals -> next task


APPROVED_SEEN = "approved_seen.json"


def _needs_notes(config: rb.Config | None, task: dict[str, Any]) -> bool:
    """Whether the batch task a Flow task maps to runs on the client notes (its Description)."""
    if config is None:
        return False
    tid = config.resolve_task(task.get("content") or "") or config.resolve_task(task.get("step.Step.code") or "")
    return bool(tid) and "{task_description}" in json.dumps(config.tasks[tid].inputs)


def _autopilot_waits(cfg: FlowConfig, config: rb.Config | None, task: dict[str, Any]) -> bool:
    """Whether an autopilot project still needs a person's approval on this task (Replacement Look)."""
    if config is None:
        return True
    tid = map_task(task, cfg, config)
    return tid is None or tid in cfg.autopilot_wait


def _passed(cfg: FlowConfig, config: rb.Config | None, task: dict[str, Any]) -> bool:
    """An upstream task lets its downstream run: approved, skipped, or (autopilot) finished."""
    status = task.get("sg_status_list")
    if status in (*cfg.approved_statuses, *cfg.skip_statuses):
        return True
    return cfg.autopilot and status == cfg.statuses["done"] and not _autopilot_waits(cfg, config, task)


def queue_next(flow: Flow, config: rb.Config | None = None) -> list[int]:
    """A task that has just been approved unlocks its downstream tasks: each one still waiting (wtg)
    whose upstream tasks are all approved is set to "queued". Returns the task ids queued.

    Only approvals new since the last pass count (the approved task ids are kept in
    work_dir/approved_seen.json), so a task added later under an already approved Lens, or one put
    back to waiting by hand, stays waiting until someone queues it. A task that runs on client notes
    is left waiting while its Description is empty."""
    cfg = flow.cfg
    if not cfg.auto_queue_next:
        return []
    approved: list[dict[str, Any]] = []
    for status in cfg.approved_statuses:
        approved += flow.tasks_with_status(status)
    if cfg.autopilot:  # a finished step counts as passed, except the ones that must wait for a person
        approved += [t for t in flow.tasks_with_status(cfg.statuses["done"]) if not _autopilot_waits(cfg, config, t)]
    seen_path = cfg.work_path / APPROVED_SEEN
    try:
        seen = set(json.loads(seen_path.read_text()))
    except (OSError, ValueError):
        seen = set()
    fresh = [t for t in approved if t["id"] not in seen]
    if not flow.dry_run:
        seen_path.parent.mkdir(parents=True, exist_ok=True)
        seen_path.write_text(json.dumps(sorted(t["id"] for t in approved)))
    if not flow.dry_run:  # an approved run's masks become the coverage baseline for later runs
        for t in fresh:
            if t.get("sg_status_list") not in cfg.approved_statuses:
                continue  # autopilot pass, not a person's approval
            out = local_path(t.get(cfg.output_field))
            if out:
                mask_coverage(cfg, "approve", out)
    down_ids = sorted({d["id"] for t in fresh for d in (t.get("downstream_tasks") or [])})
    down = flow.get_tasks(down_ids)
    ready: list[int] = []
    up_needed = sorted({u["id"] for d in down.values() for u in (d.get("upstream_tasks") or [])})
    ups = flow.get_tasks(up_needed)
    for did, d in down.items():
        if d.get("sg_status_list") != "wtg":
            continue
        if not all(_passed(cfg, config, ups.get(u["id"], {})) for u in d.get("upstream_tasks") or []):
            continue
        if _needs_notes(config, d) and not (d.get(cfg.task_description_field) or "").strip():
            print(f"Approved upstream, but {d.get('content')} (task {did}) has no Description (client notes): left waiting")
            continue
        ready.append(did)
    if ready:
        print(f"Approved upstream: queuing task(s) {', '.join(map(str, ready))}")
        flow.set_status(ready, cfg.statuses["queued"])
    return ready


# --------------------------------------------------------------------------- results -> Flow


def describe(r: dict[str, Any] | None, label: str) -> str:
    if not r:
        return f"{label}: did not run (no result recorded)"
    line = f"{label}: {r['status'].upper()}"
    if r.get("seconds"):
        line += f" ({r['seconds']}s)"
    if r.get("output"):
        line += f"\noutput: {r['output']}"
    if r.get("files"):
        pub = published_files(r["files"])
        notes = {k: v for k, v in pub.items() if k.endswith(("_objects", "_skipped"))}
        rest = "; ".join(f"{k}={v}" for k, v in pub.items() if k not in notes)
        if rest:
            line += f"\nfiles: {rest}"
        for k, v in notes.items():
            title = "Objects (from the client notes)" if k.endswith("_objects") else "Not removed (from the notes)"
            items = [s.strip() for s in v.replace("|", "\n").splitlines() if s.strip()]
            line += f"\n{title}:" + "".join(f"\n  {s}" for s in items)
    if r.get("message"):
        line += f"\n{r['message']}"
    if r.get("log"):
        line += f"\nlog: {r['log']}"
    return line


def job_cost(cfg: FlowConfig, r: dict[str, Any] | None) -> cloud_cost.JobCost | None:
    """The job's Griptape Cloud spend from its log, or None when cost reporting is off or there's no log."""
    if not cfg.report_cost or not r or not r.get("log"):
        return None
    return cloud_cost.job_cost(r["log"], usd_per_credit=cfg.cost_usd_per_credit, ca_certs=cfg.ca_certs,
                               estimates=cfg.cost_estimates)


LEDGER_COLUMNS = ["time", "run", "project", "shot", "flow_task_id", "task", "status", "seconds",
                  "generations", "credits", "usd", "models", "log"]


# Note fields that carry one run's cost, for graphs on a Flow page (Note: created_at is the run's
# date). Made once with `flow_bridge.py cost-fields`; each is filled only where it exists.
NOTE_COST_FIELDS = {
    "sg_cs_run_cost": ("currency", "CS Run Cost"),  # USD this run spent on Griptape Cloud
    "sg_cs_job": ("text", "CS Job"),  # the CS Studio task, e.g. Object Replacement
    "sg_cs_shot": ("text", "CS Shot"),
    "sg_cs_models": ("text", "CS Models"),  # e.g. "ltx-2-video x1; flux-kontext-pro x2"
    "sg_cs_result": ("text", "CS Result"),  # ok / failed
}


def note_cost_fields(job: Job, label: str, r: dict[str, Any] | None, cost: cloud_cost.JobCost | None) -> dict[str, Any]:
    """One run's cost for the note's NOTE_COST_FIELDS (empty with cost reporting off)."""
    if cost is None:
        return {}
    return {
        "sg_cs_run_cost": round(cost.usd, 4),
        "sg_cs_job": label,
        "sg_cs_shot": job.shot,
        "sg_cs_models": "; ".join(f"{m} x{n}" for m, (n, _) in cost.by_model().items()),
        "sg_cs_result": "ok" if r and r.get("status") == "ok" else "failed",
    }


def write_ledger(cfg: FlowConfig, job: Job, r: dict[str, Any] | None, cost: cloud_cost.JobCost, run_dir: Path) -> bool:
    """Append the job to the cost ledger (CSV in work_dir) that a producer can sort and total.
    Returns False when this run of this task is already in it (a re-sent report)."""
    if not cfg.cost_ledger:
        return True
    path = cfg.work_path / cfg.cost_ledger
    path.parent.mkdir(parents=True, exist_ok=True)
    new = not path.is_file()
    if not new:  # re-sending a report must not count the job twice
        with path.open(newline="") as f:
            if any(row.get("run") == run_dir.name and row.get("flow_task_id") == str(job.flow_task_id)
                   for row in csv.DictReader(f)):
                return False
    with path.open("a", newline="") as f:
        w = csv.DictWriter(f, fieldnames=LEDGER_COLUMNS)
        if new:
            w.writeheader()
        w.writerow({
            "time": datetime.now().isoformat(timespec="seconds"),
            "run": run_dir.name,
            "project": job.project.get("name", job.project.get("id", "")),
            "shot": job.shot,
            "flow_task_id": job.flow_task_id,
            "task": job.batch_task,
            "status": (r or {}).get("status", "not run"),
            "seconds": (r or {}).get("seconds", ""),
            "generations": len(cost.generations),
            "credits": f"{cost.credits:g}",
            "usd": f"{cost.usd:.2f}",
            "models": "; ".join(f"{m} x{n}" for m, (n, _) in cost.by_model().items()),
            "log": (r or {}).get("log", ""),
        })
    return True


# What a person should look at, per task, in the first lines of a Version's description.
CHECKS = {
    "denoise": "grain is gone, and fine detail and colour are still there",
    "lens_distortion": "straight lines are straight",
    "cleanup": "the objects are gone, without smears or flicker", "cleanup_look": "the objects are gone in this one frame",
    "cleanup_paint": "the objects are gone, without smears or flicker",
    "replace_look": "the object looks right in this one frame", "replace": "the new look holds through the whole shot",
    "comp": "edges, colour and grain sit with the plate",
}


def plain_words(label: str, job: "Job", r: dict[str, Any] | None, cost: cloud_cost.JobCost | None, out: str = "") -> str:
    """The first part of a note or Version description: what was made, why, what it cost and what to look at."""
    lines = [job.remarks.strip() or f"{label} for {job.shot}."]
    if not r or r["status"] != "ok":
        why = (r or {}).get("message") or "it stopped before it made anything"
        return "\n".join([f"{label} didn't finish: {why}", *([] if not job.remarks else ["", lines[0]])])
    first, last, count = frames_on_disk(out) if out else (None, None, 0)
    if count:
        lines.append(f"Length: {count} frames ({first}-{last}).")
    lines.append(f"Cost of this run: ${cost.usd:.2f}." if cost is not None and cost.usd else "Cost of this run: nothing.")
    if "PROXY" in job.remarks:
        lines.append("Check: the picture, the movement and the timing. Not sharpness, highlights or grain.")
    else:
        lines.append(f"Check: {CHECKS.get(job.batch_task, 'the picture, the movement and the timing')}.")
    return "\n".join(lines)


def report_job(flow: Flow, config: rb.Config, job: Job, results: list[dict[str, Any]], run_dir: Path) -> str:
    """Set the Flow task to done (Pending Review) or failed, with a note. Returns "done" or "failed".
    With report_cost, the job's Griptape Cloud spend goes in the note, the Task's cost field and the
    ledger, whether the job worked or not (a failed run may still have paid for generations)."""
    cfg = flow.cfg
    r = next((x for x in results if x["task"] == job.batch_task), None)
    label = config.tasks[job.batch_task].label
    cost = job_cost(cfg, r)
    plain = plain_words(label, job, r, cost, (r or {}).get("output") or (r or {}).get("output_file", ""))
    body = f"{plain}\n\n--- Run details ---\nCS Studio run {run_dir.name}\n{describe(r, label)}"
    run_cost = note_cost_fields(job, label, r, cost)
    cost_extra: dict[str, Any] = {}
    if cost is not None:
        body += f"\n{cost.summary()}"
        counted = flow.dry_run or write_ledger(cfg, job, r, cost, run_dir)
        if cfg.cost_field and flow.has("Task", cfg.cost_field):
            # The task's cost is cumulative: every run of it adds to it (a re-sent report doesn't).
            if counted:
                total = round(flow.task_cost(job.flow_task_id) + cost.usd, 4)
                cost_extra[cfg.cost_field] = total
                body += f"\nTask's cloud cost so far: ${total:.2f}"
        elif cfg.cost_field:
            flow.warn(f"Task field '{cfg.cost_field}' doesn't exist; the cloud cost is only in the note and ledger")
    if r and r["status"] == "ok":
        out = r.get("output") or r.get("output_file", "")
        nuke = nuke_script_of(r.get("files", ""))
        if not nuke and cfg.write_nuke_script and not flow.dry_run:  # every step gets a pick-up script
            nuke = write_pickup_script(out, job.row.get("plate_path", ""), job.row.get("colourspace", ""), label,
                                       reference=published_path(out) if cfg.publish_outputs else out)
        if cfg.publish_outputs and not flow.dry_run:
            # the publish copy (read-only) gets the .nk too, but Flow links the work/ script so an
            # artist can open it and save over it
            out = publish_output(out)
        if not flow.dry_run:
            masks = mask_coverage(cfg, "record", out).get("summary")
            if masks:
                body += f"\n{masks}"
        fields = dict(cost_extra)
        if flow.has("Task", cfg.output_field):
            fields[cfg.output_field] = out
        extra = {job.flow_task_id: fields} if fields else None
        flow.version(job.project, job.shot_entity, job.flow_task_id,
                     version_code(job.shot, job.batch_task, out, run_dir.name), out, body,
                     nuke_script=nuke, colourspace=job.row.get("colourspace", ""))
        if flow.last_proxy_problem:
            body += f"\n\n{flow.last_proxy_problem}"
        flow.note(job.project, job.shot_entity, job.flow_task_id, f"CS Studio: {label} ready for review ({job.shot})", body,
                  run_cost)
        flow.set_status([job.flow_task_id], cfg.statuses["done"], extra)
        return "done"
    flow.note(job.project, job.shot_entity, job.flow_task_id, f"CS Studio: {label} failed ({job.shot})", body, run_cost)
    flow.set_status([job.flow_task_id], cfg.statuses["failed"], {job.flow_task_id: cost_extra} if cost_extra else None)
    return "failed"


def _publish_target(out: str) -> tuple[Path, Path, Path] | None:
    """(work version folder, publish version folder, path inside it) for a .../work/<shot>/<task>/v###/
    path; None outside a work/ folder."""
    if not out:
        return None
    path = Path(out)
    parts = list(path.parts)
    if "work" not in parts:
        return None
    i = len(parts) - 1 - parts[::-1].index("work")
    version_dir = Path(*parts[: i + 4]) if len(parts) > i + 3 else path.parent
    publish_dir = Path(*parts[:i], "publish", *parts[i + 1: i + 4])
    return version_dir, publish_dir, path.relative_to(version_dir)


def published_path(out: str) -> str:
    """Where a work/ path lands once published (unchanged outside work/). Copies nothing."""
    t = _publish_target(out)
    return str(t[1] / t[2]) if t else out


def publish_output(out: str) -> str:
    """Copy a finished .../work/<shot>/<task>/v###/ folder to .../publish/<shot>/<task>/v###/, read-only,
    and return the output path inside the publish copy (what Flow and downstream tasks then use).
    Paths outside a work/ folder are returned unchanged."""
    t = _publish_target(out)
    if not t:
        return out
    version_dir, publish_dir, rel = t
    from ob_tools.core.kickoff import workdir as kwd  # stdlib only

    kwd.publish_version(version_dir, publish_dir)
    return str(publish_dir / rel)


def spent_usd(cfg: FlowConfig, project: str, shot: str | None = None) -> float:
    """Ledger total for a project (and shot), in USD."""
    path = cfg.work_path / cfg.cost_ledger if cfg.cost_ledger else None
    if not path or not path.is_file():
        return 0.0
    total = 0.0
    with path.open(newline="") as f:
        for row in csv.DictReader(f):
            if str(row.get("project")) != str(project) or (shot and row.get("shot") != shot):
                continue
            try:
                total += float(row.get("usd") or 0)
            except ValueError:
                pass
    return round(total, 4)


CLOUD_TASKS = ("cleanup", "cleanup_look", "cleanup_paint", "replace_look", "replace")  # batch tasks that spend Griptape Cloud credits


def over_cap(flow: Flow, job: "Job") -> str:
    """Why a cloud job must not start because a spend cap is reached; '' when it may."""
    cfg = flow.cfg
    if job.batch_task not in CLOUD_TASKS:
        return ""
    project = job.project.get("name", job.project.get("id", ""))
    if cfg.spend_cap_project and spent_usd(cfg, project) >= cfg.spend_cap_project:
        return f"project spend cap ${cfg.spend_cap_project:.2f} reached (${spent_usd(cfg, project):.2f} spent)"
    if cfg.spend_cap_field and flow.has("Shot", cfg.spend_cap_field):
        shot = flow.sg.find_one("Shot", [["id", "is", job.shot_entity["id"]]], [cfg.spend_cap_field]) or {}
        cap = float(shot.get(cfg.spend_cap_field) or 0)
        if cap and spent_usd(cfg, project, job.shot) >= cap:
            return f"shot spend cap ${cap:.2f} reached (${spent_usd(cfg, project, job.shot):.2f} spent)"
    return ""


# --------------------------------------------------------------------------- commands


def batch_config(cfg: FlowConfig) -> rb.Config:
    return rb.load_config((HERE / os.path.expanduser(cfg.tasks_file)).resolve())


def cmd_check(cfg: FlowConfig, flow: Flow) -> int:
    config = batch_config(cfg)
    ok = True
    print(f"Connected to {cfg.site} as script '{cfg.script_name}'.")
    have = flow.status_values()
    for key, code in [*cfg.statuses.items(), *(("approved", c) for c in cfg.approved_statuses)]:
        ok &= code in have
        print(f"  task status {key:<8} '{code}': {'ok' if code in have else 'MISSING'}")
    checks = [("Task", cfg.task_description_field, "task description"), ("Task", cfg.output_field, "output path"),
              ("Task", cfg.cost_field if cfg.report_cost else "", "cloud cost")]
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
        required = what in ("plate path", "output path")
        ok &= present or not required
        print(f"  {entity}.{name:<22} ({what}): {'ok' if present else ('MISSING' if required else 'missing, optional')}")
    for k, v in cfg.task_map.items():
        if v not in config.tasks:
            ok = False
            print(f"  task_map: '{k}' -> unknown batch task '{v}'")
    if ok:
        tasks = flow.queued_tasks()
        plan = build_plan(flow, config, tasks)
        print(f"\n{len(tasks)} task(s) set to Run In Griptape: {len(plan.jobs)} ready, "
              f"{len(plan.rejected)} have a problem, {len(plan.ignored)} aren't CS Studio tasks.")
        for j in plan.jobs:
            print(f"  {j.shot} / {j.flow_task_name}: input {j.row['plate_path']}")
        for t, why in plan.rejected + plan.ignored:
            print(f"  {t.get('entity.Shot.code')} / {t.get('content')}: {why}")
    print("\nAll set." if ok else "\nFix the items marked MISSING (FLOW_GUIDE.md shows how).")
    return 0 if ok else 2


def cmd_run(cfg: FlowConfig, flow: Flow, extra_args: list[str]) -> int:
    config = batch_config(cfg)
    queue_next(flow, config)
    tasks = flow.queued_tasks()
    if not tasks:
        print("Nothing queued.")
        return 0
    plan = build_plan(flow, config, tasks)
    capped = [(j, why) for j in plan.jobs if (why := over_cap(flow, j))]
    for j, why in capped:
        plan.jobs.remove(j)
        t = next(x for x in tasks if x["id"] == j.flow_task_id)
        plan.rejected.append((t, f"not started: {why}"))
    for t, why in plan.ignored:
        print(f"ignoring {t.get('entity.Shot.code')} / {t.get('content')}: {why}")
    for t, why in plan.rejected:
        print(f"{t.get('entity.Shot.code')} / {t.get('content')}: FAILED, {why}")
        flow.note(t["project"], t["entity"], t["id"], f"CS Studio: could not start {t.get('content')}", why)
    flow.set_status([t["id"] for t, _ in plan.rejected], cfg.statuses["failed"])
    if not plan.jobs:
        return 1 if plan.rejected else 0

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    session = cfg.work_path / (f"dryrun_{stamp}" if flow.dry_run else stamp)
    flow.set_status([j.flow_task_id for j in plan.jobs], cfg.statuses["running"])
    counts = {"done": 0, "failed": 0}
    pending = list(plan.jobs)
    try:
        while pending:
            job = pending.pop(0)
            work = session / f"{rb.safe_name(job.shot)}__{job.batch_task}__{job.flow_task_id}"
            work.mkdir(parents=True, exist_ok=True)
            csv_path = work / "shots.csv"
            write_csv(csv_path, [job.row])
            (work / "flow_task.json").write_text(json.dumps(job.__dict__, indent=2))
            runs = work / "batch_runs"
            cmd = [sys.executable, str(HERE / "run_batch.py"), str(csv_path), "--tasks-file",
                   str((HERE / cfg.tasks_file).resolve()), "--runs-dir", str(runs), "--tasks", job.batch_task,
                   *cfg.batch_args, *extra_args]
            if flow.dry_run:
                cmd.append("--dry-run")
            print(f"\n[{job.shot}] {job.flow_task_name} (Flow task {job.flow_task_id}): input {job.row['plate_path']}", flush=True)
            proc = subprocess.run(cmd)
            if flow.dry_run:
                continue
            run_dirs = sorted(p for p in runs.glob("*") if (p / "results.json").exists()) if runs.exists() else []
            if run_dirs:
                results = json.loads((run_dirs[-1] / "results.json").read_text())
                run_dir = run_dirs[-1]
            else:
                results = [{"task": job.batch_task, "status": "failed",
                            "message": f"the batch stopped before running (exit code {proc.returncode}); see {work}"}]
                run_dir = work
            outcome = report_job(flow, config, job, results, run_dir)
            counts[outcome] += 1
            print(f"[{job.shot}] {job.flow_task_name}: {'Pending Review' if outcome == 'done' else 'FAILED'}")
    except BaseException:
        # Don't leave tasks stuck in "running" if the bridge is stopped or crashes mid-pass.
        flow.set_status([j.flow_task_id for j in pending], cfg.statuses["queued"])
        raise
    if flow.dry_run:
        print(f"\nDry run: nothing changed in Flow. Files: {session}")
        return 0
    print(f"\nFlow updated: {counts['done']} ready for review, {counts['failed']} failed. Run folder: {session}")
    return 1 if counts["failed"] else 0


def cmd_report(cfg: FlowConfig, flow: Flow, work: Path) -> int:
    """Re-send one task's results (e.g. after the network dropped while reporting)."""
    job, run_dir, results = latest_results(work)
    outcome = report_job(flow, batch_config(cfg), job, results, run_dir)
    print(f"Flow updated: {job.shot} / {job.flow_task_name} -> {outcome}")
    return 0


def latest_results(work: Path) -> tuple[Job, Path, list[dict[str, Any]]]:
    work = work.resolve()
    if not (work / "flow_task.json").exists():
        raise BridgeError(f"no flow_task.json in {work} (pass a <shot>__<task>__<id> folder from the run)")
    job = Job(**json.loads((work / "flow_task.json").read_text()))
    dirs = sorted(p for p in (work / "batch_runs").glob("*") if (p / "results.json").exists())
    if not dirs:
        raise BridgeError(f"no results.json under {work / 'batch_runs'}")
    return job, dirs[-1], json.loads((dirs[-1] / "results.json").read_text())


def cmd_version(cfg: FlowConfig, flow: Flow, works: list[Path]) -> int:
    """Make the review Version for already-finished task folders. Changes no task status and posts no note."""
    config = batch_config(cfg)
    bad = 0
    for work in works:
        job, run_dir, results = latest_results(work)
        r = next((x for x in results if x["task"] == job.batch_task), None)
        if not r or r["status"] != "ok":
            print(f"{job.shot} / {job.flow_task_name}: no successful result in {run_dir}, no Version made")
            bad += 1
            continue
        out = r.get("output") or r.get("output_file", "")
        label = config.tasks[job.batch_task].label
        code = version_code(job.shot, job.batch_task, out, run_dir.name)
        nuke = nuke_script_of(r.get("files", ""))
        work_out = out
        if cfg.publish_outputs and frames_on_disk(published_path(out))[2]:  # frames: the publish copy
            out = published_path(out)
        if nuke and not os.path.exists(nuke) and os.path.exists(published_path(nuke)):
            nuke = published_path(nuke)  # the work copy is gone: the publish one is all there is
        if not nuke and cfg.write_nuke_script and not flow.dry_run:
            if work_out != out and Path(work_out).parent.is_dir():  # script in work/, a copy in publish/
                nuke = write_pickup_script(work_out, job.row.get("plate_path", ""), job.row.get("colourspace", ""),
                                           label, reference=out)
                if nuke:
                    with writable(Path(out).parent):
                        shutil.copy2(nuke, published_path(nuke))
            else:
                with writable(Path(out).parent):
                    nuke = write_pickup_script(out, job.row.get("plate_path", ""), job.row.get("colourspace", ""),
                                               label)
        what = flow.version(job.project, job.shot_entity, job.flow_task_id, code, out,
                            f"CS Studio run {run_dir.name}\n\n{describe(r, label)}",
                            nuke_script=nuke, force=True,
                            colourspace=job.row.get("colourspace", ""))
        print(f"{job.shot} / {job.flow_task_name}: Version {code} {what if not flow.dry_run else '(dry run)'}")
        if flow.last_proxy_problem:
            print(f"  {flow.last_proxy_problem}")
    return 1 if bad else 0


def cmd_cost(cfg: FlowConfig, works: list[Path]) -> int:
    """Print what finished task folders spent on Griptape Cloud. Reads Griptape Cloud only; changes nothing."""
    folders: list[Path] = []
    for w in works:  # a run folder holds <shot>__<task>__<id> folders; take those
        subs = sorted(d for d in w.glob("*/") if (d / "flow_task.json").is_file())
        folders += subs if subs and not (w / "flow_task.json").is_file() else [w]
    total = 0.0
    for work in folders:
        try:
            job, run_dir, results = latest_results(work)
        except BridgeError as e:
            print(f"{work}: {e}")
            continue
        r = next((x for x in results if x["task"] == job.batch_task), None)
        cost = cloud_cost.job_cost((r or {}).get("log", ""), usd_per_credit=cfg.cost_usd_per_credit,
                                   ca_certs=cfg.ca_certs, estimates=cfg.cost_estimates)
        total += cost.usd
        print(f"{job.shot} / {job.flow_task_name} ({run_dir.name}): {cost.summary()}")
        for g in cost.generations:
            print(f"  {g.model} {g.generation_id}: " + (f"{g.credits:g} credits" if g.credits is not None else g.problem))
    if len(folders) > 1:
        print(f"Total: ${total:.2f}")
    return 0


def cmd_cost_fields(cfg: FlowConfig, flow: Flow) -> int:
    """Make the Note fields for per-run cost (NOTE_COST_FIELDS) and fill them on the bridge's past
    notes from the cost ledger, so a Flow page can graph spend from the first run. Safe to repeat:
    existing fields are kept and a note is only written when its values differ. --dry-run changes nothing."""
    config = batch_config(cfg)
    for code, (kind, name) in NOTE_COST_FIELDS.items():
        if flow.has("Note", code):
            continue
        print(f"Note field {name} ({code}, {kind}): " + ("would create" if flow.dry_run else "creating"))
        if not flow.dry_run:
            flow.sg.schema_field_create("Note", kind, name)
            flow._fields.pop("Note", None)  # re-read the schema
    path = cfg.work_path / cfg.cost_ledger if cfg.cost_ledger else None
    if not path or not path.is_file():
        print("No cost ledger to backfill from.")
        return 0
    with path.open(newline="") as f:
        rows = list(csv.DictReader(f))
    filled = 0
    for row in rows:
        if not row.get("flow_task_id"):
            continue
        task = {"type": "Task", "id": int(row["flow_task_id"])}
        notes = flow.sg.find("Note", [["tasks", "in", [task]], ["content", "contains", f"CS Studio run {row['run']}"]],
                             ["id", *[k for k in NOTE_COST_FIELDS if flow.has("Note", k)]])
        if not notes:
            print(f"  {row['shot']} {row['task']} {row['run']}: no note found, skipped")
            continue
        label = config.tasks[row["task"]].label if row["task"] in config.tasks else row["task"]
        data = {
            "sg_cs_run_cost": round(float(row.get("usd") or 0), 4),
            "sg_cs_job": label,
            "sg_cs_shot": row["shot"],
            "sg_cs_models": row.get("models", ""),
            "sg_cs_result": "ok" if row.get("status") == "ok" else "failed",
        }
        n = notes[-1]
        # Flow gives a blank text field back as None
        data = {k: v for k, v in data.items() if (flow.dry_run or flow.has("Note", k)) and (n.get(k) or "") != (v or "")}
        if data:
            filled += 1
            if not flow.dry_run:
                flow.sg.update("Note", n["id"], data)
    print(f"{'Would fill' if flow.dry_run else 'Filled'} cost on {filled} note(s) from {len(rows)} ledger row(s).")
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
    p_rep = sub.add_parser("report", help="send one finished task's results to Flow again")
    p_rep.add_argument("run_dir", type=Path, help="the <shot>__<task>__<id> folder inside a run")
    p_ver = sub.add_parser("version", help="make the review Version for finished task folder(s); no status or note")
    p_ver.add_argument("run_dirs", type=Path, nargs="+", help="<shot>__<task>__<id> folder(s) inside runs")
    p_ver.add_argument("--dry-run", action="store_true", help="show the Version names; change nothing in Flow")
    p_cost = sub.add_parser("cost", help="print what finished run(s) spent on Griptape Cloud; changes nothing")
    p_cost.add_argument("run_dirs", type=Path, nargs="+", help="run folder(s) or <shot>__<task>__<id> folder(s)")
    p_cf = sub.add_parser("cost-fields", help="make the per-run cost fields on Notes and fill past runs from the ledger")
    p_cf.add_argument("--dry-run", action="store_true", help="show what would be made and filled; change nothing")
    args, extra = ap.parse_known_args(argv)
    if extra and args.cmd not in ("run", "watch"):
        ap.error(f"unrecognised arguments: {' '.join(extra)}")

    try:
        cfg = load_flow_config(args.config)
        if args.cmd == "cost":
            return cmd_cost(cfg, args.run_dirs)
        conn = sg if sg is not None else connect(cfg)
        flow = Flow(conn, cfg, dry_run=getattr(args, "dry_run", False))
        if args.cmd == "check":
            return cmd_check(cfg, flow)
        if args.cmd == "report":
            return cmd_report(cfg, flow, args.run_dir)
        if args.cmd == "version":
            return cmd_version(cfg, flow, args.run_dirs)
        if args.cmd == "cost-fields":
            return cmd_cost_fields(cfg, flow)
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
