#!/usr/bin/env python3
"""CS Studio batch runner: run Griptape Nodes workflows over a CSV of shots.

Each CSV row is a shot (plate path, colourspace, frame range, tasks, task description). Each task
maps to a saved Griptape workflow in tasks.json. Shots run one after another; within a shot, tasks
run in tasks.json order, and a task can publish an output (e.g. the denoised plate) that later
tasks use as their `{plate}`.

    python3 batch/run_batch.py shots.csv                 # run everything
    python3 batch/run_batch.py shots.csv --dry-run       # show what would run
    python3 batch/run_batch.py shots.csv --shots SH010 SH020 --tasks denoise

Results go to a run folder (default: batch_runs/ next to the CSV) with a log per shot and task,
results.csv and results.json. Only the standard library is needed here; the workflows themselves
run in the Griptape Nodes engine's Python (found automatically, or --python / $GTN_PYTHON).
"""

from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import shutil
import subprocess
import sys
import time
from dataclasses import dataclass, field, replace
from datetime import datetime
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import stage  # noqa: E402

HARNESS = HERE / "gtn_run_workflow.py"
DEFAULT_TASKS = HERE / "tasks.json"

# CSV header -> field. The editor writes the first name; the others are accepted for hand-made CSVs.
COLUMNS: dict[str, tuple[str, ...]] = {
    "shot": ("shot", "shot name", "shot_name", "name", "shot code", "code"),
    "plate_path": ("plate_path", "plate", "path", "path to frames", "frames", "plate path", "input"),
    "colourspace": ("colourspace", "colorspace", "colour space", "color space", "input colourspace"),
    "first_frame": ("first_frame", "first frame", "first", "start", "start frame", "frame in"),
    "last_frame": ("last_frame", "last frame", "last", "end", "end frame", "frame out"),
    "tasks": ("tasks", "task", "task names", "task_names"),
    "task_description": ("task_description", "task description", "description", "cleanup description"),
    "notes": ("notes", "note", "comments"),
}

# Python that has griptape_nodes installed, most likely first.
PYTHON_CANDIDATES = (
    "/Applications/Griptape Nodes.app/Contents/Resources/engine-bundle/python/bin/python3",
    "~/Applications/Griptape Nodes.app/Contents/Resources/engine-bundle/python/bin/python3",
    "/Applications/Griptape Nodes.app/Contents/Resources/engine-bundle/*/bin/python3",
    "~/.local/share/uv/tools/griptape-nodes/bin/python",
    "~/.local/share/uv/tools/griptape-nodes-engine/bin/python",
)

# The desktop app keeps the engine's config (registered libraries, workspace, secrets) under its own
# XDG folders, not ~/.config. Without these the headless engine finds no libraries and every node
# becomes a placeholder.
APP_SUPPORT = Path("~/Library/Application Support/Griptape Nodes").expanduser()

# The desktop app hands its engine GT_CLOUD_API_KEY as an environment variable, not through the
# engine's .env, so a headless run only sees whatever (possibly stale) key is in that .env and
# Griptape Cloud nodes (FLUX Video Edit) answer 401. Put the app's key in this file (one line,
# chmod 600) and every batch run gets it; an environment variable that is already set wins.
CLOUD_KEY_FILE = Path("~/.config/csstudio/griptape_cloud_key").expanduser()


def engine_env() -> dict[str, str]:
    env = dict(os.environ)
    for var, sub in (("XDG_CONFIG_HOME", "xdg_config_home"), ("XDG_DATA_HOME", "xdg_data_home")):
        if not env.get(var) and (APP_SUPPORT / sub).is_dir():
            env[var] = str(APP_SUPPORT / sub)
    if not env.get("GT_CLOUD_API_KEY") and CLOUD_KEY_FILE.is_file():
        key = CLOUD_KEY_FILE.read_text().strip()
        if key:
            env["GT_CLOUD_API_KEY"] = key
    # Some SAM2 / G-DINO ops (e.g. aten::_cummax_helper) aren't implemented on Apple MPS: run those on CPU.
    env.setdefault("PYTORCH_ENABLE_MPS_FALLBACK", "1")
    return env


_PLACEHOLDER = re.compile(r"\{([A-Za-z_][A-Za-z0-9_]*)\}")

# Where a task writes when neither the CSV nor tasks.json says: relative to the plate's folder.
DEFAULT_OUTPUT = "../prep/{task}/v###/{shot}_{task}.####.exr"
_VERSION_TOKEN = re.compile(r"v(#+)")
_FRAME_TOKEN = re.compile(r"#+|%0\d+d|@+")


class BatchError(Exception):
    """A problem with the CSV, tasks.json or the environment, reported before anything runs."""


# --------------------------------------------------------------------------- config


@dataclass
class Task:
    id: str
    label: str
    workflow: Path | None
    aliases: tuple[str, ...] = ()
    after: tuple[str, ...] = ()
    inputs: dict[str, dict[str, Any]] = field(default_factory=dict)
    set: dict[str, dict[str, Any]] = field(default_factory=dict)
    publish: dict[str, str] = field(default_factory=dict)
    timeout: float | None = None
    check_new_files: bool = True
    output: str | None = None  # output path template; None = Config.default_output
    stop_at: str | None = None  # "End Flow.test_frame": run only what feeds it (an agent draft's one-frame test)
    save_locked: str | None = None  # and save the workflow there with those nodes locked, for the full run
    frames: int | None = None  # the length the edit needs: a generated clip that is longer is cut to it
    borders: bool = False  # made from nothing: a black border the video model drew is pushed out
    chain: dict[str, Any] | None = None  # {"look_task": id}: overlapping objects are edited in stages (see run_chained)


@dataclass
class Config:
    tasks: dict[str, Task]
    always_run: tuple[str, ...]
    defaults: dict[str, Any]
    project: str | None = None
    default_output: str = DEFAULT_OUTPUT

    def output_template(self, task_id: str) -> str:
        return self.tasks[task_id].output or self.default_output

    def resolve_task(self, name: str) -> str | None:
        key = _norm(name)
        for task in self.tasks.values():
            if key in {_norm(task.id), _norm(task.label), *(_norm(a) for a in task.aliases)}:
                return task.id
        return None


def _norm(text: str) -> str:
    return re.sub(r"[\s_\-]+", "", text.strip().lower())


def load_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text())
    except FileNotFoundError as e:
        raise BatchError(f"tasks file not found: {path}") from e
    except json.JSONDecodeError as e:
        raise BatchError(f"{path} is not valid JSON: {e}") from e
    tasks: dict[str, Task] = {}
    for task_id, spec in (raw.get("tasks") or {}).items():
        wf = spec.get("workflow")
        workflow = (path.parent / os.path.expanduser(wf)).resolve() if wf else None
        tasks[task_id] = Task(
            id=task_id,
            label=spec.get("label", task_id),
            workflow=workflow,
            aliases=tuple(spec.get("aliases", ())),
            after=tuple(spec.get("after", ())),
            inputs=spec.get("inputs", {}),
            set=spec.get("set", {}),
            publish=spec.get("publish", {}),
            timeout=spec.get("timeout"),
            check_new_files=bool(spec.get("check_new_files", True)),
            output=spec.get("output") or None,
            stop_at=spec.get("stop_at") or None,
            frames=int(spec.get("frames") or 0) or None,
            borders=bool(spec.get("borders")),
            save_locked=spec.get("save_locked") or None,
            chain=spec.get("chain") or None,
        )
    if not tasks:
        raise BatchError(f"{path} defines no tasks")
    always = tuple(raw.get("always_run", ()))
    for t in always:
        if t not in tasks:
            raise BatchError(f"always_run names unknown task '{t}' in {path}")
    return Config(
        tasks=tasks,
        always_run=always,
        defaults=raw.get("defaults", {}),
        project=raw.get("project"),
        default_output=raw.get("default_output") or DEFAULT_OUTPUT,
    )


# --------------------------------------------------------------------------- CSV


@dataclass
class Shot:
    row: int
    shot: str
    plate_path: str
    colourspace: str
    first_frame: int | None
    last_frame: int | None
    tasks: list[str]
    task_description: str
    notes: str
    extra: dict[str, str]
    outputs: dict[str, str] = field(default_factory=dict)  # task id -> output path from the CSV (may be blank)


def _int_or_none(text: str, what: str, row: int) -> int | None:
    text = (text or "").strip()
    if not text:
        return None
    try:
        return int(float(text))
    except ValueError as e:
        raise BatchError(f"row {row}: {what} '{text}' is not a number") from e


def split_tasks(text: str) -> list[str]:
    return [t.strip() for t in re.split(r"[;,|\n]+", text or "") if t.strip()]


def read_shots(csv_path: Path, config: Config) -> tuple[list[Shot], list[str]]:
    """Parse and check the CSV. Returns (shots, problems); problems stop the batch unless --force."""
    try:
        text = csv_path.read_text(encoding="utf-8-sig")
    except FileNotFoundError as e:
        raise BatchError(f"CSV not found: {csv_path}") from e
    reader = csv.DictReader(text.splitlines())
    if not reader.fieldnames:
        raise BatchError(f"{csv_path} is empty")
    header_map: dict[str, str] = {}
    for name in reader.fieldnames:
        key = (name or "").strip().lower()
        for fieldname, aliases in COLUMNS.items():
            if key in aliases and fieldname not in header_map.values():
                header_map[name] = fieldname
                break
    output_columns: dict[str, str] = {}  # CSV header -> task id, e.g. "denoise_output" / "Denoise output"
    for name in reader.fieldnames:
        if name in header_map:
            continue
        key = _norm(name or "")
        for task in config.tasks.values():
            names = {task.id, task.label, *task.aliases}
            if key in {_norm(f"{n} output") for n in names}:
                output_columns[name] = task.id
                break
    for required in ("shot", "plate_path"):
        if required not in header_map.values():
            raise BatchError(f"{csv_path} has no '{required}' column (headers: {', '.join(reader.fieldnames)})")

    shots: list[Shot] = []
    problems: list[str] = []
    seen: set[str] = set()
    for i, raw in enumerate(reader, start=2):
        values = {
            header_map.get(k, k): (v or "").strip()
            for k, v in raw.items()
            if k is not None and k not in output_columns
        }
        outputs = {tid: (raw.get(col) or "").strip() for col, tid in output_columns.items()}
        if not any(values.get(f) for f in COLUMNS):
            continue  # blank line
        shot_name = values.get("shot", "")
        plate = os.path.expanduser(values.get("plate_path", ""))
        if not shot_name:
            problems.append(f"row {i}: no shot name")
        elif shot_name in seen:
            problems.append(f"row {i}: shot '{shot_name}' appears twice")
        if not plate:
            problems.append(f"row {i} ({shot_name}): no plate path")
        task_ids: list[str] = []
        for name in split_tasks(values.get("tasks", "")):
            tid = config.resolve_task(name)
            if tid is None:
                problems.append(f"row {i} ({shot_name}): unknown task '{name}'")
            elif tid not in task_ids:
                task_ids.append(tid)
        first = _int_or_none(values.get("first_frame", ""), "first_frame", i)
        last = _int_or_none(values.get("last_frame", ""), "last_frame", i)
        if first is not None and last is not None and last < first:
            problems.append(f"row {i} ({shot_name}): last_frame {last} is before first_frame {first}")
        seen.add(shot_name)
        shots.append(
            Shot(
                row=i,
                shot=shot_name,
                plate_path=plate,
                colourspace=values.get("colourspace", ""),
                first_frame=first,
                last_frame=last,
                tasks=task_ids,
                task_description=values.get("task_description", ""),
                notes=values.get("notes", ""),
                extra={k: v for k, v in values.items() if k not in COLUMNS},
                outputs=outputs,
            )
        )
    return shots, problems


def plate_exists(path: str) -> bool:
    """True when the file, or at least one frame of a ####/%04d/@ sequence, is on disk."""
    if os.path.isfile(path):
        return True
    pattern = re.sub(r"%0\d+d|#+|@+", "*", path)
    if pattern == path:
        # A single frame of a sequence (plate.1001.exr) that is missing still counts if siblings exist.
        pattern = re.sub(r"\d+(\.[A-Za-z0-9]+)$", r"*\1", path)
        if pattern == path:
            return False
    return bool(glob.glob(glob.escape(os.path.dirname(pattern)) + os.sep + os.path.basename(pattern)))


def plan_tasks(shot: Shot, config: Config, only: set[str] | None) -> list[str]:
    """Tasks for a shot in tasks.json order: always_run tasks plus the shot's own."""
    wanted = set(config.always_run) | set(shot.tasks)
    order = [t for t in config.tasks if t in wanted]
    if only:
        order = [t for t in order if t in only]
    return order


# --------------------------------------------------------------------------- output paths


def plate_name(plate: str) -> str:
    """'/p/SH010_plate.####.exr' or '/p/SH010_plate.1001.exr' -> 'SH010_plate'; '/p/SH010.mov' -> 'SH010'."""
    stem = os.path.splitext(os.path.basename(plate))[0]
    if _FRAME_TOKEN.search(stem):
        stem = _FRAME_TOKEN.sub("", stem)
    else:
        stem = re.sub(r"[._]\d{3,}$", "", stem)  # one frame of a sequence
    return stem.rstrip("._-") or stem


def _split_frame(text: str) -> list[str]:
    """'_x.####.exr' -> ['_x.', '####', '.exr']: text and frame tokens alternating."""
    return re.split(r"(#+|%0\d+d|@+)", text)


def next_version(path: str) -> str:
    """Fill every v### in `path` with the next version number not yet on disk (the same one throughout).

    The first path component holding v### is the one scanned: '/s/prep/denoise/v###/x.####.exr' looks at
    the v001, v002 ... folders in /s/prep/denoise."""
    parts = path.split(os.sep)
    for i, part in enumerate(parts):
        m = _VERSION_TOKEN.search(part)
        if not m:
            continue
        pad = len(m.group(1))
        parent = os.sep.join(parts[:i]) or os.sep
        rest = "".join(".*" if k % 2 else re.escape(piece) for k, piece in enumerate(_split_frame(part[m.end() :])))
        rx = re.compile("^" + re.escape(part[: m.start()]) + r"v(\d+)" + rest + "$")
        try:
            found = [int(x.group(1)) for x in map(rx.match, os.listdir(parent)) if x]
        except (FileNotFoundError, NotADirectoryError):
            found = []
        version = max(found, default=0) + 1
        return _VERSION_TOKEN.sub(lambda mm: "v" + str(version).zfill(max(pad, len(mm.group(1)))), path)
    return path


def plate_padding(plate: str) -> int | None:
    """Digits in the plate's frame numbers: '####' -> 4, '%06d' -> 6, 'x.001001.exr' -> 6; None for a movie."""
    name = os.path.basename(plate)
    m = re.search(r"(#+|%0(\d+)d|@+)", name)
    if m:
        return int(m.group(2)) if m.group(2) else len(m.group(1))
    m = re.search(r"[._](\d{3,})\.[A-Za-z0-9]+$", name)
    return len(m.group(1)) if m else None


def match_plate_padding(path: str, plate: str) -> str:
    """A plain #### in the output's file name follows the plate's padding (so %06d plates give ###### outputs).
    Any other token (#####, %05d, @@@@) is taken as asked."""
    head, name = os.path.split(path)
    padding = plate_padding(plate)
    if not padding or padding == 4:  # noqa: PLR2004
        return path
    new = re.sub(r"(?<!#)####(?!#)", "#" * padding, name, count=1)
    return os.path.join(head, new)


def resolve_output(template: str, ctx: dict[str, Any], task_id: str) -> str:
    """The absolute #### path a task writes to for one shot. Relative paths are relative to the plate's folder."""
    values = {**ctx, "task": task_id, "plate_name": plate_name(str(ctx.get("source_plate") or ""))}
    text = template.strip()
    if text.endswith(("/", os.sep)):
        text += "{shot}_{task}.####.exr"  # a folder: name the frames after the shot and task
    text = render(text, values)
    text = os.path.expanduser(str(text))
    if not os.path.isabs(text):
        text = os.path.join(os.path.dirname(os.path.abspath(str(ctx.get("source_plate") or "."))), text)
    text = next_version(os.path.normpath(text))
    text = match_plate_padding(text, str(ctx.get("source_plate") or ""))
    if not _FRAME_TOKEN.search(os.path.basename(text)):
        raise BatchError(f"output '{template}' for {task_id} has no #### frame token in its file name")
    return text


def output_problem(path: str) -> str | None:
    """Why frames can't be written under `path`, or None."""
    folder = os.path.dirname(path)
    probe = folder
    while probe and not os.path.exists(probe):
        parent = os.path.dirname(probe)
        if parent == probe:
            break
        probe = parent
    if not os.path.isdir(probe):
        return f"output folder can't be made: {folder} ({probe} is not a folder)"
    if not os.access(probe, os.W_OK | os.X_OK):
        return f"output folder not writable: {probe}"
    return None


def shot_outputs(shot: Shot, ctx: dict[str, Any], config: Config) -> dict[str, str]:
    """Output path per task for this shot: the CSV's cell, else the task's default."""
    return {
        tid: resolve_output(shot.outputs.get(tid) or config.output_template(tid), ctx, tid) for tid in config.tasks
    }


# --------------------------------------------------------------------------- templating


def render(value: Any, ctx: dict[str, Any]) -> Any:
    """Fill {placeholders} from ctx. A string that is one placeholder keeps the value's type (None/int)."""
    if isinstance(value, str):
        whole = _PLACEHOLDER.fullmatch(value)
        if whole:
            if whole.group(1) not in ctx:
                raise BatchError(f"unknown placeholder {value}")
            return ctx[whole.group(1)]

        def sub(m: re.Match[str]) -> str:
            if m.group(1) not in ctx:
                raise BatchError(f"unknown placeholder {{{m.group(1)}}}")
            v = ctx[m.group(1)]
            return "" if v is None else str(v)

        return _PLACEHOLDER.sub(sub, value)
    if isinstance(value, dict):
        return {k: render(v, ctx) for k, v in value.items()}
    if isinstance(value, list):
        return [render(v, ctx) for v in value]
    return value


def safe_name(text: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", text).strip("_") or "shot"


def shot_context(shot: Shot, config: Config) -> dict[str, Any]:
    ctx: dict[str, Any] = dict(config.defaults)
    ctx.update({k: v for k, v in shot.extra.items() if v})
    ctx.update(
        shot=safe_name(shot.shot),
        shot_name=shot.shot,
        plate=shot.plate_path,
        source_plate=shot.plate_path,
        first_frame=shot.first_frame,
        last_frame=shot.last_frame,
        task_description=shot.task_description,
        notes=shot.notes,
    )
    if shot.colourspace:
        ctx["colourspace"] = shot.colourspace
    ctx.setdefault("colourspace", "auto")
    return ctx


def output_path(value: Any) -> str | None:
    """A path from an End Flow value as gtn_run_workflow.to_jsonable wrote it."""
    if isinstance(value, str):
        return value or None
    if isinstance(value, dict):
        if value.get("path"):
            return str(value["path"])
        if value.get("pattern"):
            return os.path.join(str(value.get("directory") or ""), str(value["pattern"]))
        entries = value.get("entries")
        if entries:
            return output_path(entries[0])
    if isinstance(value, list) and value:
        return output_path(value[0])
    return None


def lookup_output(output: dict[str, Any], ref: str) -> Any:
    node, _, param = ref.partition(".")
    return (output.get(node) or {}).get(param)


def collect_published(task: Task, output: dict[str, Any], started: float) -> tuple[str, str, dict[str, str]]:
    """(status, message, published) from a finished workflow's End Flow values.

    The first publish entry is the task's main output and must be set. Others may be empty (e.g.
    cleanup_missing when every object worked). Values that are file paths must have been written
    this run; other values (e.g. cleanup_elements "buoy_left,buoy_right") are published as they are.
    """
    published: dict[str, str] = {}
    for i, (var, ref) in enumerate(task.publish.items()):
        path = output_path(lookup_output(output, ref))
        if not path:
            if i == 0:
                return "failed", f"workflow finished but {ref} is empty", published
            continue
        if task.check_new_files and is_file_path(path) and not fresh_on_disk(path, started):
            return "failed", f"{ref} = {path}, but no files were written there this run", published
        published[var] = path
    return "ok", "", published


def local_out(local: Path, final: str) -> Path:
    """Where a local run writes: a folder with the version's own name, so "the next version" is worked out right."""
    return local / "out" / (os.path.basename(final) or "v001")


def deliver(task: Task, published: dict[str, str], local: Path | None, final: str) -> tuple[str, str, dict[str, str]]:
    """Check the main output, cut it to the edit's length, and copy a local run to the share."""
    main = next(iter(published.values()), "")
    files = stage.files_of(main) if is_file_path(main) else []
    if bad := stage.bad_files(files):
        return "failed", f"the output isn't usable: {'; '.join(bad[:5])}", {}
    if task.frames and files and len(files) != task.frames:
        if len(files) < task.frames:
            return "failed", f"the output has {len(files)} frames and the shot needs {task.frames}", {}
        for p in files[task.frames:]:  # frames this run made past the cut
            p.unlink()
    said = check_borders(main) if task.borders and files else ""
    if local:
        out = local_out(local, final)
        try:
            stage.deliver(out, Path(final))
        except OSError as e:
            return "failed", str(e), {}
        published = stage.swap(published, str(out), final)
        shutil.rmtree(local / "out", ignore_errors=True)  # copied and compared; what was downloaded stays in workflow/
    return "ok", said, published


def check_borders(pattern: str) -> str:
    """Enlarge a generated picture that came with a black border (ob_tools.core.borders). Never fails the run: it may have been paid for."""
    lib, why = library_python(), "no library Python"
    if lib:
        try:
            proc = subprocess.run([lib, "-m", "ob_tools.core.borders", pattern, "--crop"], capture_output=True, text=True, cwd=str(LIBRARY_ROOT), env=engine_env(), timeout=3600)
            line = next((x for x in proc.stdout.splitlines() if x.startswith("BORDERS_RESULT ")), "")
            if line:
                return json.loads(line[len("BORDERS_RESULT "):])["said"]
            why = ((proc.stderr or proc.stdout).strip().splitlines() or [f"exit {proc.returncode}"])[-1]
        except (OSError, ValueError, subprocess.TimeoutExpired) as e:
            why = f"{type(e).__name__}: {e}"
    return f"The check for black borders didn't run ({why}): look at the edges."


def is_file_path(value: str) -> bool:
    """A published value that names a file or sequence on disk (absolute or ~ path), not a plain value."""
    return os.path.isabs(os.path.expanduser(value))


def fresh_on_disk(path: str, since: float) -> bool:
    """The output exists and at least one file of it was written during this run."""
    pattern = re.sub(r"%0\d+d|#+|@+", "*", path)
    files = glob.glob(glob.escape(os.path.dirname(pattern)) + os.sep + os.path.basename(pattern))
    return any(os.path.getmtime(f) >= since - 2 for f in files)


# --------------------------------------------------------------------------- running


def find_python(explicit: str | None) -> str:
    candidates = [explicit, os.environ.get("GTN_PYTHON")] if explicit or os.environ.get("GTN_PYTHON") else []
    for pattern in PYTHON_CANDIDATES:
        candidates.extend(sorted(glob.glob(os.path.expanduser(pattern))))
    tried = []
    for cand in candidates:
        if not cand:
            continue
        tried.append(cand)
        try:
            ok = subprocess.run(
                [cand, "-c", "import griptape_nodes"], capture_output=True, timeout=120
            ).returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        if ok:
            return cand
        if cand in (explicit, os.environ.get("GTN_PYTHON")):
            raise BatchError(f"{cand} can't import griptape_nodes")
    raise BatchError(
        "Couldn't find a Python with Griptape Nodes installed. Pass --python or set GTN_PYTHON. Tried:\n  "
        + "\n  ".join(tried or ["(nothing found)"])
    )


@dataclass
class Result:
    shot: str
    task: str
    status: str  # ok | failed | skipped | planned
    seconds: float = 0.0
    output: str = ""  # what the workflow reported writing (empty unless it succeeded)
    message: str = ""
    log: str = ""
    output_file: str = ""  # where the task was told to write (from the CSV or tasks.json)
    files: str = ""  # the task's other published files, "name=path; ..." (e.g. the lens task's .nk and STMaps)


def save_workflow(code: bytes, output: str) -> tuple[str, str]:
    """Write the Griptape workflow that made a version beside its frames: (path, problem). Never fails a run: it may have been paid for."""
    path = Path(re.sub(r"[._]?(%0\d+d|#+|@+)", "", output)).with_suffix("")
    path = path.with_name(f"{path.name}_workflow.py")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(code)
    except OSError as e:
        return "", f"The workflow wasn't saved beside the frames: {e}"
    return str(path), ""


def run_task(
    task: Task, ctx: dict[str, Any], python: str, run_dir: Path, project: str | None, timeout: float | None
) -> Result:
    shot = ctx["shot"]
    stem = f"{shot}__{task.id}"
    log_path = run_dir / "logs" / f"{stem}.log"
    job_path = run_dir / "jobs" / f"{stem}.json"
    result_path = run_dir / "jobs" / f"{stem}.result.json"
    final = os.path.dirname(str(ctx.get("output") or ""))
    local = stage.folder(str(ctx.get("output") or ""), f"{run_dir.name}__{stem}")
    workflow, studio_ctx = str(task.workflow), ctx
    code = Path(workflow).read_bytes()  # as it is now: the file may be changed while this runs
    if local:
        # the version folder is claimed now, and filled when the files are complete
        os.makedirs(final, exist_ok=True)
        local_out(local, final).mkdir(parents=True)
        (local / "workflow").mkdir()
        # the engine saves what it downloads beside the workflow, so that has to be local too
        # contents only: files on the share carry flags ("archived") that macOS lets nobody but root set on a copy
        workflow = shutil.copyfile(workflow, local / "workflow" / Path(workflow).name)
        ctx = stage.swap(dict(ctx), final, str(local_out(local, final)))
    job = {
        "workflow": str(workflow),
        "project": project,
        "inputs": render(task.inputs, ctx),
        "set": render(task.set, ctx),
        "result": str(result_path),
    }
    if task.stop_at:
        job.update(stop_at=task.stop_at, save_locked=task.save_locked)
    job_path.write_text(json.dumps(job, indent=2))
    started = time.time()
    status, message = "failed", ""
    with log_path.open("w") as log:
        log.write(f"# {shot} / {task.id}\n# {python} {HARNESS} {job_path}\n\n")
        log.flush()
        try:
            proc = subprocess.run(
                # an idle Mac must not fall asleep under a running job (a closed lid on battery still does)
                [*(["caffeinate", "-i"] if sys.platform == "darwin" and shutil.which("caffeinate") else []), python, str(HARNESS), str(job_path)],
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout,
                cwd=str(run_dir),
                env=engine_env(),
            )
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            rc, message = -1, f"timed out after {timeout:.0f}s"
    seconds = round(time.time() - started, 1)

    record: dict[str, Any] = {}
    if result_path.exists():
        try:
            record = json.loads(result_path.read_text())
        except json.JSONDecodeError:
            record = {}
    output = record.get("output") or {}
    published: dict[str, str] = {}
    if rc == 0 and record.get("ok"):
        status, message, published = collect_published(task, output, started)
        if status == "ok":
            status, message, published = deliver(task, published, local, final)
    elif not message:
        message = record.get("error") or f"exit code {rc}; see log"

    if status != "ok" and local:
        message += f" (files of this run: {local})"
    ctx = studio_ctx
    first_output = next(iter(published.values()), "")
    if status == "ok":
        ctx.update(published)
        if is_file_path(first_output):
            saved, problem = save_workflow(code, first_output)
            published = {**published, **({"workflow": saved} if saved else {})}
            message = "\n".join(filter(None, (message, problem)))
    files = "; ".join(f"{k}={v}" for k, v in published.items() if v != first_output)
    return Result(
        shot, task.id, status, seconds, first_output, message, str(log_path), str(ctx.get("output") or ""), files
    )


# --------------------------------------------------------------------------- chained edits

LIBRARY_ROOT = HERE.parent


def library_python() -> str:
    """Python with the library's own packages (numpy, OpenEXR): $PREPBUDDY_PYTHON or the repo's .venv."""
    cand = os.environ.get("PREPBUDDY_PYTHON") or str(LIBRARY_ROOT / ".venv" / "bin" / "python")
    return cand if os.path.isfile(cand) else ""


def chain_tool(lib_python: str, *args: str, log: Path) -> dict[str, Any]:
    """Run ob_tools.core.cleanup.chain; its result (the CHAIN_RESULT line). Output goes to `log`."""
    proc = subprocess.run(
        [lib_python, "-m", "ob_tools.core.cleanup.chain", *args],
        capture_output=True, text=True, cwd=str(LIBRARY_ROOT), env=engine_env(), timeout=3600,
    )  # fmt: skip
    with log.open("a") as f:
        f.write(f"$ chain {' '.join(args)}\n{proc.stdout}{proc.stderr}\n")
    for line in proc.stdout.splitlines():
        if line.startswith("CHAIN_RESULT "):
            return json.loads(line[len("CHAIN_RESULT ") :])
    raise BatchError(f"chain {args[0]} failed: {(proc.stderr or proc.stdout).strip().splitlines()[-1:]}")


def _append_log(log: Path, stage_log: str) -> None:
    """Copy a stage's log into the chain log, so the task's one log (cost reporting reads it) has them all."""
    if stage_log and os.path.isfile(stage_log):
        with log.open("a") as f:
            f.write(f"\n# ---- {os.path.basename(stage_log)}\n{Path(stage_log).read_text(errors='replace')}\n")


def run_chained(  # noqa: PLR0913
    task: Task, ctx: dict[str, Any], config: Config, python: str, run_dir: Path, project: str | None,
    timeout: float | None,
) -> Result:  # fmt: skip
    """Object Replacement with overlapping objects edited in stages (ob_tools.core.cleanup.chain).

    Stage 1 edits the objects that overlap nothing before them, on the approved look. Each later
    stage's objects get a new look made on the previous stage's result (the look task, with their
    exact 'name: prompt | change' lines) and are edited on it, so where they overlap an earlier
    object they already show it fixed. The stages are then combined into the task's output (PLATE =
    the original plate, one layer per object, later stages on top). Nothing overlaps: one normal run.
    """
    shot, look = ctx["shot"], str(ctx.get("plate") or "")
    lib = library_python()
    log = run_dir / "logs" / f"{shot}__{task.id}__chain.log"
    try:
        planned = chain_tool(lib, "plan", look, log=log) if lib else {"stages": []}
    except (BatchError, subprocess.TimeoutExpired) as e:
        planned = {"stages": [], "error": str(e)}
    stages = planned.get("stages") or []
    if len(stages) < 2:
        return run_task(task, ctx, python, run_dir, project, timeout)

    started = time.time()
    out = str(ctx["output"])
    name = os.path.basename(out)
    chain_dir = Path(out).parent / "_chain"
    look_task = config.tasks[task.chain.get("look_task", "replace_look")]
    lines = planned.get("lines") or {}
    print(f"[{shot}] {task.label}: overlapping objects, chained: {' > '.join(','.join(s) for s in stages)}", flush=True)

    def fail(message: str, res: Result | None = None) -> Result:
        return Result(
            shot, task.id, "failed", round(time.time() - started, 1), "", message,
            (res.log if res else str(log)), out,
        )  # fmt: skip

    stage_outs, missing, current_look, previous = [], [], look, ""
    for k, names in enumerate(stages, 1):
        folder = chain_dir / f"stage{k}"
        if k == 1:
            current_look = chain_tool(lib, "stage-look", look, ",".join(names), str(folder / "look"), log=log)["look"]
        else:
            lctx = dict(ctx)
            lctx.update(
                plate=previous, task_description="\n".join(lines[n] for n in names),
                output=str(folder / "look" / f"{shot}_look.####.exr"),
            )  # fmt: skip
            lctx["output_dir"] = os.path.dirname(lctx["output"])
            res = run_task(replace(look_task, id=f"{task.id}_stage{k}_look"), lctx, python, run_dir, project, timeout)
            _append_log(log, res.log)
            if res.status != "ok":
                return fail(f"stage {k} look ({', '.join(names)}): {res.message}", res)
            current_look = res.output
        sctx = dict(ctx)
        sctx.update(plate=current_look, output=str(folder / name))
        sctx["output_dir"] = os.path.dirname(sctx["output"])
        print(f"[{shot}] {task.label}: stage {k}/{len(stages)} ({', '.join(names)}) ...", flush=True)
        res = run_task(replace(task, id=f"{task.id}_stage{k}"), sctx, python, run_dir, project, timeout)
        _append_log(log, res.log)
        if res.status != "ok":
            return fail(f"stage {k} ({', '.join(names)}): {res.message}", res)
        missing += [m for m in str(sctx.get("replace_missing") or "").split(",") if m]
        stage_outs.append(res.output)
        previous = res.output
    try:
        published = chain_tool(lib, "combine", out, shot, *stage_outs, log=log)
    except (BatchError, subprocess.TimeoutExpired) as e:
        return fail(f"combining the stages: {e}")
    keys = list(task.publish)
    if len(keys) > 3:
        published[keys[3]] = ",".join(missing)
    published = {k: v for k, v in published.items() if v}
    ctx.update(published)
    first = next(iter(published.values()), "")
    saved, problem = save_workflow(Path(task.workflow).read_bytes(), out)
    published = {**published, **({"workflow": saved} if saved else {})}
    files = "; ".join(f"{k}={v}" for k, v in published.items() if v != first)
    return Result(shot, task.id, "ok", round(time.time() - started, 1), first, problem, str(log), out, files)


def write_results(run_dir: Path, results: list[Result]) -> None:
    rows = [r.__dict__ for r in results]
    (run_dir / "results.json").write_text(json.dumps(rows, indent=2))
    with (run_dir / "results.csv").open("w", newline="") as f:
        w = csv.DictWriter(f, fieldnames=list(Result.__dataclass_fields__))
        w.writeheader()
        w.writerows(rows)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("csv", type=Path, help="shots CSV (from batch/csv_editor.html)")
    ap.add_argument("--tasks-file", type=Path, default=DEFAULT_TASKS, help="task -> workflow map (tasks.json)")
    ap.add_argument("--shots", nargs="+", help="only these shots")
    ap.add_argument("--tasks", nargs="+", help="only these tasks (e.g. denoise)")
    ap.add_argument("--dry-run", action="store_true", help="check the CSV and show the plan; run nothing")
    ap.add_argument("--python", help="Python with griptape_nodes (default: $GTN_PYTHON or auto-detect)")
    ap.add_argument("--project", help="griptape-nodes-project.yml to run in (default: your current project)")
    ap.add_argument("--runs-dir", type=Path, help="where run folders go (default: batch_runs/ next to the CSV)")
    ap.add_argument("--timeout", type=float, help="seconds before a task is stopped (default: none)")
    ap.add_argument("--stop-on-error", action="store_true", help="stop the whole batch at the first failure")
    ap.add_argument("--force", action="store_true", help="run even if the CSV check finds problems")
    args = ap.parse_args(argv)

    try:
        config = load_config(args.tasks_file.resolve())
        shots, problems = read_shots(args.csv.resolve(), config)
    except BatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    if args.shots:
        wanted = set(args.shots)
        missing = wanted - {s.shot for s in shots}
        if missing:
            problems.append(f"--shots not in the CSV: {', '.join(sorted(missing))}")
        shots = [s for s in shots if s.shot in wanted]
    only: set[str] | None = None
    if args.tasks:
        only = set()
        for name in args.tasks:
            tid = config.resolve_task(name)
            if tid is None:
                problems.append(f"--tasks: unknown task '{name}'")
            else:
                only.add(tid)
    for s in shots:
        if s.plate_path and not plate_exists(s.plate_path):
            problems.append(f"row {s.row} ({s.shot}): plate not found: {s.plate_path}")

    plan = [(s, plan_tasks(s, config, only)) for s in shots]
    outputs: dict[str, dict[str, str]] = {}
    print(f"{len(shots)} shot(s) from {args.csv}")
    for s, tids in plan:
        parts = []
        for tid in tids:
            t = config.tasks[tid]
            parts.append(t.label if t.workflow else f"{t.label} (no workflow yet, will skip)")
        print(f"  {s.shot:<16} {' -> '.join(parts) or '(nothing to run)'}")
        try:
            outputs[s.shot] = shot_outputs(s, shot_context(s, config), config)
        except BatchError as e:
            problems.append(f"row {s.row} ({s.shot}): {e}")
            continue
        for tid in tids:
            path = outputs[s.shot][tid]
            print(f"      {config.tasks[tid].label + ':':<18} {path}")
            why = output_problem(path) if config.tasks[tid].workflow else None
            if why:
                problems.append(f"row {s.row} ({s.shot}) {config.tasks[tid].label}: {why}")
    for t in config.tasks.values():
        if t.workflow and not t.workflow.exists():
            problems.append(f"task '{t.id}': workflow not found: {t.workflow}")
    if problems:
        print("\nProblems:", file=sys.stderr)
        for p in problems:
            print(f"  - {p}", file=sys.stderr)
        if not args.force:
            print("\nFix these (or pass --force to run the rest anyway).", file=sys.stderr)
            return 2
    if args.dry_run:
        print("\nDry run: nothing was run.")
        return 0

    try:
        python = find_python(args.python)
    except BatchError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    print(f"\nGriptape Python: {python}")

    runs_dir = (args.runs_dir or args.csv.resolve().parent / "batch_runs").resolve()
    run_dir = runs_dir / f"{safe_name(args.csv.stem)}_{datetime.now():%Y%m%d_%H%M%S}"
    (run_dir / "logs").mkdir(parents=True)
    (run_dir / "jobs").mkdir()
    shutil.copyfile(args.csv, run_dir / "shots.csv")
    print(f"Run folder: {run_dir}\n")
    project = args.project or config.project

    results: list[Result] = []
    stop = False
    for s, tids in plan:
        ctx = shot_context(s, config)
        shot_out = outputs.get(s.shot, {})
        ctx.update({f"{tid}_output": path for tid, path in shot_out.items()})
        done: dict[str, str] = {}
        for tid in tids:
            task = config.tasks[tid]
            ctx["output"] = shot_out.get(tid, "")
            ctx["output_dir"] = os.path.dirname(ctx["output"])
            blocked = [a for a in task.after if a in done and done[a] != "ok"]
            target = ctx["output"]
            if stop:
                res = Result(s.shot, tid, "skipped", message="batch stopped after an earlier failure", output_file=target)
            elif task.workflow is None:
                res = Result(s.shot, tid, "skipped", message="no workflow set in tasks.json yet", output_file=target)
            elif blocked:
                res = Result(
                    s.shot, tid, "skipped", message=f"needs {', '.join(blocked)}, which didn't succeed", output_file=target
                )
            else:
                print(f"[{s.shot}] {task.label} ...", flush=True)
                try:
                    if task.chain:
                        res = run_chained(task, ctx, config, python, run_dir, project, task.timeout or args.timeout)
                    else:
                        res = run_task(task, ctx, python, run_dir, project, task.timeout or args.timeout)
                except OSError as e:  # the disk or the share: say so in the results, which the farm page and Flow read
                    res = Result(s.shot, tid, "failed", message=f"couldn't start or finish: {e}", output_file=target)
            done[tid] = res.status
            results.append(res)
            write_results(run_dir, results)
            if res.status != "planned" and not (res.status == "skipped" and stop):
                extra = res.output or res.message
                print(f"[{s.shot}] {task.label}: {res.status.upper()} {f'({res.seconds}s)' if res.seconds else ''} {extra}")
            if res.status == "failed" and args.stop_on_error:
                stop = True

    counts = {k: sum(r.status == k for r in results) for k in ("ok", "failed", "skipped")}
    print(f"\nDone: {counts['ok']} ok, {counts['failed']} failed, {counts['skipped']} skipped.")
    print(f"Results: {run_dir / 'results.csv'}")
    return 1 if counts["failed"] else 0


if __name__ == "__main__":
    sys.exit(main())
