"""Kickoff nodes: a CSV of plates and briefs in, a planned and running CS Studio project out.

The Kickoff canvas (workflows/kickoff-workflow-v001.py) wires them like this:

    Kickoff Project (CSV, working dir, 10-frame test ingest)
        └─► For Each Shot ─► Kickoff Shot Brief ─► Describe Image (Claude) ─► Kickoff Write Plan
    (loop done) ─► Kickoff Review Plans ─► Kickoff Provision Flow ─► Kickoff Start Bridge ─► Kickoff Progress

Run it once to ingest and plan. Read the table on Review Plans, edit any plan file if needed, tick
'approve', and run again: ingest and plans are kept (nothing is copied or planned twice), Flow is
provisioned and the project's bridge starts. From there the bridge runs Denoise -> Lens -> task(s)
-> Compositing per shot without approvals. A shot whose workflow still has to be built stops before Compositing, for approval.

Flow work runs in the bridge's Python (shotgun_api3) through batch/kickoff_flow.py.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from pathlib import Path
from typing import Any

from griptape.artifacts.image_url_artifact import ImageUrlArtifact
from griptape_nodes.exe_types.core_types import Parameter, ParameterMode
from griptape_nodes.exe_types.param_types.parameter_bool import ParameterBool
from griptape_nodes.exe_types.param_types.parameter_dict import ParameterDict
from griptape_nodes.exe_types.param_types.parameter_float import ParameterFloat
from griptape_nodes.exe_types.param_types.parameter_image import ParameterImage
from griptape_nodes.exe_types.param_types.parameter_int import ParameterInt
from griptape_nodes.exe_types.param_types.parameter_string import ParameterString
from griptape_nodes.traits.file_system_picker import FileSystemPicker
from griptape_nodes.traits.widget import Widget
from griptape_nodes.utils.async_utils import to_thread

from ob_tools.core.kickoff import editor as ke
from ob_tools.core.kickoff import ingest as ki
from ob_tools.core.kickoff import memory as km
from ob_tools.core.kickoff import plan as kp
from ob_tools.core.kickoff import references as kr
from ob_tools.core.kickoff import shots as ks
from ob_tools.core.kickoff import workdir as kwd
from ob_tools.core.kickoff.workdir import Workdir
from ob_tools.nodes.cleanup import _IN, _OUT, _CleanupNode

logger = logging.getLogger("griptape_nodes")

REPO = Path(__file__).resolve().parents[2]
BATCH = REPO / "batch"
FLOW_PYTHON = "~/.csstudio-flow-venv/bin/python"
DRAFTS = REPO / "workflows" / "drafts"
LIBRARY = "OB TOOLING"
# "localhost" inside the super desktop is the desktop itself, so both addresses are given
FARM_WATCH = "http://farm:8090 (from the super desktop) or http://localhost:8090 (from the Mac)"


def available_tasks(tasks_file: Path = BATCH / "tasks.json") -> set[str]:
    """Batch task ids that have a workflow file on disk."""
    data = json.loads(tasks_file.read_text())
    out = set()
    for tid, t in (data.get("tasks") or {}).items():
        wf = t.get("workflow")
        if wf and (tasks_file.parent / os.path.expanduser(wf)).resolve().is_file():
            out.add(tid)
    return out


def plate_size(pattern: str) -> tuple[int, int]:
    """Width and height of the first frame (EXR data window); (0, 0) if unknown."""
    from ob_tools.core.kickoff.workdir import sequence_files  # noqa: PLC0415

    files = sequence_files(pattern)
    if not files:
        return 0, 0
    try:
        import OpenEXR  # noqa: PLC0415

        dw = OpenEXR.File(str(files[0]), header_only=True).header()["dataWindow"]
        (x0, y0), (x1, y1) = dw
        return int(x1) - int(x0) + 1, int(y1) - int(y0) + 1
    except Exception:  # noqa: BLE001 - size only helps the planner
        return 0, 0


def flow_call(command: str, workdir: str, *extra: str, python: str = FLOW_PYTHON, timeout: int = 900) -> dict[str, Any]:
    """Run batch/kickoff_flow.py in the bridge's Python and return its JSON reply."""
    exe = os.path.expanduser(python or FLOW_PYTHON)
    if not Path(exe).is_file():
        # the studio machines (containers) have shotgun_api3 in their own venv, not the Mac's Flow venv
        exe = os.path.expanduser(os.environ.get("CSSTUDIO_FLOW_PYTHON", "")) or exe
    if not Path(exe).is_file():
        import importlib.util  # noqa: PLC0415
        import sys  # noqa: PLC0415

        if importlib.util.find_spec("shotgun_api3") is not None:
            exe = sys.executable
    if not Path(exe).is_file():
        return {"ok": False, "error": f"no Python at {exe}: set flow_python to the bridge's venv (see FLOW_GUIDE.md)"}
    proc = subprocess.run(  # noqa: S603 - our own script
        [exe, str(BATCH / "kickoff_flow.py"), command, "--workdir", workdir, *extra],
        capture_output=True, text=True, timeout=timeout, cwd=str(BATCH), check=False,
    )
    try:
        return json.loads(proc.stdout)
    except json.JSONDecodeError:
        return {"ok": False, "error": (proc.stderr or proc.stdout or f"exit {proc.returncode}").strip()[-2000:]}


def runner_text(bridge_running: bool, on_farm: bool) -> str:
    """What is running the show's tasks: the bridge, or (Kickoff v005 on) the farm, which needs no bridge."""
    if bridge_running:
        return "bridge running"
    return f"running on the farm: {FARM_WATCH}" if on_farm else "bridge NOT running"


def shot_record(value: Any) -> dict[str, Any]:
    """A For Each item (a project.json shot record) as a dict."""
    if isinstance(value, dict):
        return value
    if isinstance(value, str) and value.strip().startswith("{"):
        return json.loads(value)
    return {"shot": str(value or "").strip()}


class _KickoffNode(_CleanupNode):
    def _add_workdir(self) -> None:
        self.add_parameter(
            ParameterString(
                name="working_dir",
                default_value="",
                tooltip="The project's working directory (from Kickoff Project). Inside For Each Shot the item carries it.",
                allowed_modes=_IN,
            )
        )

    def _add_item(self) -> None:
        self.add_parameter(
            Parameter(name="item", type="any", input_types=["any"], default_value=None,
                      tooltip="One shot record from Kickoff Project's shots (For Each's current_item). Carries "
                      "the shot and the working dir.", allowed_modes={ParameterMode.INPUT})
        )

    def _item(self) -> dict[str, Any]:
        if self.get_parameter_by_name("item") is None:
            return {}
        return shot_record(self.get_parameter_value("item"))

    def _wd(self) -> Workdir:
        path = self._str("working_dir") or str(self._item().get("working_dir") or "")
        if not path:
            raise ValueError("No working_dir. Connect it from Kickoff Project.")
        wd = Workdir.at(path)
        if not wd.project_file.is_file():
            raise ValueError(f"{wd.root} has no project.json. Run Kickoff Project first.")
        return wd


# --------------------------------------------------------------------------------- Project


class KickoffProject(_KickoffNode):
    """Read the shot CSV, set up the working directory, copy the plates in, seed the memory."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self.add_parameter(
            ParameterString(name="project_name", default_value="", tooltip="Show / Flow project name, e.g. 'Maple'. "
                            "Its first word gives the shot code (maple_001_0010).", allowed_modes=_IN)
        )
        self.add_parameter(
            ParameterString(
                name="shot_csv",
                default_value="",
                tooltip="CSV with one row per shot: plate_path, brief; optional elements, shot, colourspace, "
                "first_frame, last_frame, spend_cap_shot.",
                allowed_modes=_IN,
                traits={FileSystemPicker(allow_files=True, allow_directories=False, file_types=[".csv"])},
            )
        )
        self.add_parameter(
            ParameterString(
                name="working_dir",
                default_value="",
                tooltip="Folder for the project: publish/ (read-only plates and approved outputs), work/, plans/, runs/.",
                allowed_modes=_IN,
                traits={FileSystemPicker(allow_files=False, allow_directories=True)},
            )
        )
        self.add_parameter(
            ParameterInt(name="test_frames", default_value=ki.DEFAULT_TEST_FRAMES, tooltip="Copy only this many "
                         "frames of each plate (from its first frame). 0 = the whole plate. At least 24: the "
                         "cleanup video model refuses clips under 17 frames.", allowed_modes=_IN)
        )
        self.add_parameter(
            ParameterString(name="flow_template", default_value="CS Studio Template", tooltip="Flow project whose "
                            "pages (CS Studio Shots, Review, CS Studio Costs) the new project copies.", allowed_modes=_IN)
        )
        self.add_parameter(
            ParameterFloat(name="spend_cap_project", default_value=0.0, tooltip="USD. Cloud steps stop once the "
                           "project has spent this much. 0 = no cap.", allowed_modes=_IN)
        )
        self.add_parameter(
            ParameterString(name="show_notes", default_value="", tooltip="Optional show-wide notes for the planner "
                            "(client preferences, look). Saved as the show's rules.", allowed_modes=_IN,
                            ui_options={"multiline": True})
        )
        self.add_parameter(
            ParameterString(name="studio_memory", default_value=km.STUDIO_DEFAULT, tooltip="Studio-wide memory "
                            "folder (rules Oliver edits, observations agents add).", allowed_modes=_IN)
        )
        self.add_parameter(
            ParameterDict(
                name="csv_preview",
                default_value={},
                tooltip="What Kickoff makes of each row (filled in as you edit).",
                allowed_modes={ParameterMode.PROPERTY},
                ui_options={"hide": True},
            )
        )
        self.add_parameter(
            ParameterDict(
                name="csv_synced",
                default_value={},
                tooltip="The CSV file as the Shots table last loaded or saved it (path, modified time, rows), "
                "so a CSV edited outside Griptape is read again instead of being overwritten.",
                allowed_modes={ParameterMode.PROPERTY},
                ui_options={"hide": True},
            )
        )
        self.add_parameter(
            ParameterDict(
                name="shot_table_editor",
                display_name="Shots",
                default_value={"rows": []},
                tooltip="Edit the shot CSV here: one row per shot. Saved to shot_csv (or <working_dir>/shots.csv) "
                "when the canvas runs.",
                allowed_modes={ParameterMode.PROPERTY},
                traits={Widget(name="ShotCsvWidget", library=LIBRARY, synced_parameters=["csv_preview"])},
            )
        )
        self.add_parameter(ParameterString(name="working_dir_out", default_value="", tooltip="The working directory.",
                                           allowed_modes=_OUT))
        self.add_parameter(
            Parameter(name="shots", type="list", output_type="list", default_value=[], tooltip="One record per shot, "
                      "for For Each Shot.", allowed_modes={ParameterMode.OUTPUT})
        )
        self.add_parameter(ParameterString(name="shot_table", default_value="", tooltip="Shots read from the CSV.",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self._add_status("kickoff")

    # ------------------------------------------------------------------ CSV editor

    def after_value_set(self, parameter: Parameter, value: Any) -> None:
        try:
            if parameter.name == "shot_csv":
                rows = ke.load_csv_rows(str(value or ""))
                if rows:
                    self.set_parameter_value("shot_table_editor", {"rows": rows})
                    self._mark_synced(str(value or ""), rows)
                    self._refresh_preview(rows)
            elif parameter.name in ("shot_table_editor", "project_name"):
                self._refresh_preview()
        except Exception:  # noqa: BLE001 - a half-typed value just leaves the preview as it was
            logger.debug("Kickoff Project: preview failed", exc_info=True)

    def _editor_rows(self) -> list[dict[str, str]]:
        value = self.get_parameter_value("shot_table_editor") or {}
        return ke.clean_rows(value.get("rows") if isinstance(value, dict) else [])

    def _refresh_preview(self, rows: list[dict[str, str]] | None = None) -> None:
        rows = self._editor_rows() if rows is None else rows
        preview = ke.preview_rows(rows, self._str("project_name"))
        self.set_parameter_value("csv_preview", {"rows": preview})

    def _mark_synced(self, path: str, rows: list[dict[str, str]]) -> None:
        target = Path(os.path.expanduser(path)) if path else None
        mtime = target.stat().st_mtime if target and target.is_file() else 0.0
        self.set_parameter_value("csv_synced", {"path": str(target or ""), "mtime": mtime, "rows": rows})

    def _save_editor_csv(self, wd: Workdir) -> str:
        """Write the Shots table to the shot CSV (backing up a different existing file once).

        A CSV edited outside Griptape since the table last loaded or saved it is read instead (when the
        table wasn't edited too), so editing the file in a text editor or Numbers works; when both were
        edited the run stops rather than throw either edit away."""
        rows = self._editor_rows()
        csv_path = self._str("shot_csv")
        if not rows:
            return csv_path
        target = Path(os.path.expanduser(csv_path)) if csv_path else wd.root / "shots.csv"
        synced = self.get_parameter_value("csv_synced") or {}
        if not (isinstance(synced, dict) and synced.get("path")) and target.is_file():
            synced = {"path": str(target), "mtime": 0, "rows": rows}  # never synced (older canvas): the file wins
        if target.is_file() and isinstance(synced, dict) and synced.get("path") == str(target) \
                and target.stat().st_mtime > float(synced.get("mtime") or 0) + 0.5:
            on_disk = ke.load_csv_rows(str(target))
            if on_disk != rows:
                if ke.clean_rows(synced.get("rows")) != rows:
                    raise ValueError(f"{target.name} was edited outside Griptape AND in the Shots table. Keep one: "
                                     "pick the CSV again in shot_csv to load the file, or clear shot_csv and set it "
                                     "again after saving the table's version elsewhere.")
                self.set_parameter_value("shot_table_editor", {"rows": on_disk})
                self._refresh_preview(on_disk)
                logger.info("Kickoff: %s changed on disk; the Shots table now shows it", target)
            self._mark_synced(str(target), on_disk)
            return str(target)
        if target.is_file() and ke.load_csv_rows(str(target)) != rows:
            backup = target.with_suffix(target.suffix + ".bak")
            if not backup.exists():
                backup.write_bytes(target.read_bytes())
        if not target.is_file() or ke.load_csv_rows(str(target)) != rows:
            ke.save_csv_rows(str(target), rows)
        self._mark_synced(str(target), rows)
        return str(target)

    def _run(self) -> tuple[Workdir, list[dict[str, Any]], str]:
        name = self._str("project_name")
        wd_path = self._str("working_dir")
        if not (name and wd_path):
            raise ValueError("Set project_name and working_dir.")
        notes = []
        studio = km.studio_root(self._str("studio_memory"))
        registry = studio.parent / kwd.SHOWS_FILE
        known = kwd.registered_show(registry, name)
        if known and Path(known).expanduser().resolve() != Path(wd_path).expanduser().resolve() and \
                (Path(known) / "project.json").is_file():
            notes.append(f"Show '{name}' already lives in {known}: adding the shots there (working_dir ignored).")
            wd_path = known
        wd = Workdir.at(wd_path)
        before = wd.read_project()
        if before.get("name") and kwd._show_key(before["name"]) != kwd._show_key(name):
            raise ValueError(f"{wd.root} already holds the show '{before['name']}'. Pick another working_dir "
                             f"for '{name}', or enter '{before['name']}' to add shots to it.")
        existing = [s for s in before.get("shots", []) if s.get("shot")]
        if existing:
            notes.append(f"Existing show: {len(existing)} shot(s) already in it are left as they are; new shots are added.")
        wd.create()
        csv_path = self._save_editor_csv(wd)
        if not csv_path:
            raise ValueError("No shots: pick a shot_csv or add rows in the Shots table.")
        rows = ks.read_shot_csv(csv_path, name, existing=existing)
        cap = float(self.get_parameter_value("spend_cap_project") or 0)
        project = wd.update_project(
            name=before.get("name") or name, code=before.get("code") or ks.project_code_of(name),
            csv=str(Path(csv_path).expanduser().resolve()),
            template=before.get("template") or self._str("flow_template") or "CS Studio Template",
            spend_cap_project=cap or float(before.get("spend_cap_project") or 0),
        )
        kwd.register_show(registry, project["name"], wd.root)
        frames = int(self.get_parameter_value("test_frames") or 0)
        if 0 < frames < ki.MIN_TEST_FRAMES:
            logger.info("Kickoff: test_frames %d raised to the minimum, %d", frames, ki.MIN_TEST_FRAMES)
        done = {s["shot"]: s for s in existing}
        # an existing shot is never copied over again; a new plate for it becomes the next plate version
        todo = [r for r in rows if r.shot not in done or r.shot_source == "new_plate"]
        for r in todo:
            old = done.get(r.shot)
            if old and old.get("brief", "") != r.brief:  # new plate with a new brief: plan it again
                kept = ki.archive_plan(wd, r.shot)
                if kept:
                    notes.append(f"{r.shot}: new brief, old plan kept as {kept}; re-planned.")
        # a shot already in the show keeps its plate, but a changed brief in the CSV is taken and re-planned
        kept_rows = [r for r in rows if r.shot in done and r.shot_source == "existing"]
        notes.extend(ki.update_briefs(wd, kept_rows))
        notes.extend(ki.update_caps(wd, kept_rows))
        if todo:
            ki.ingest(wd, todo, test_frames=frames or None, progress=lambda m: logger.info("Kickoff: %s", m))
        renewed = [r.shot for r in todo if r.shot in done]
        if renewed:
            notes.append(f"New plate version for {', '.join(renewed)}: Provision Flow points the shot at it and "
                         "runs its tasks again into new versions (old versions kept).")
        if len(todo) < len(rows):
            notes.append(f"{len(rows) - len(todo)} shot(s) already in the show; kept.")
        seeded = km.seed_studio(studio)
        if seeded:
            notes.append(f"Studio memory seeded at {studio}.")
        km.ensure(wd.memory)
        if self._str("show_notes"):
            km.write_show_brief(wd.memory, name, self._str("show_notes"))
        wd.update_project(studio_memory=str(studio))
        by_name = {s["shot"]: s for s in wd.read_project().get("shots", [])}
        shots = [{**by_name[r.shot], "working_dir": str(wd.root)} for r in rows if r.shot in by_name]
        table = ["| Shot | Plate | Frames | Elements | Brief |", "| --- | --- | --- | --- | --- |"]
        for r, s in zip(rows, shots):
            warn = f" ({'; '.join(r.warnings)})" if r.warnings else ""
            table.append(f"| {s['shot']} ({r.shot_source}) | {Path(r.plate_path).name} | {s.get('frames')} | "
                         f"{len(s.get('elements') or [])} | {r.brief[:60]}{warn} |")
        return wd, shots, "\n".join(table) + ("\n\n" + "\n".join(notes) if notes else "")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            wd, shots, table = await to_thread(self._run)
        except (ks.ShotCsvError, ValueError, OSError) as e:
            self._fail(str(e))
            return
        except Exception as e:
            logger.exception("Kickoff Project failed")
            self._fail(f"Kickoff Project failed: {e}")
            return
        self._out("working_dir_out", str(wd.root))
        self._out("shots", shots)
        self._out("shot_table", table)
        self._ok(f"{len(shots)} shot(s) in {wd.root}\n\n{table}")


# --------------------------------------------------------------------------------- Shot brief


class KickoffShotBrief(_KickoffNode):
    """For one shot: a contact sheet of the plate and the planner's prompt (brief, elements, memory)."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_workdir()
        self._add_item()
        self.add_parameter(ParameterImage(name="reference_image", tooltip="First/middle/last frames of the plate.",
                                          allowed_modes=_OUT))
        self.add_parameter(ParameterString(name="prompt", default_value="", tooltip="The planner's instructions.",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self.add_parameter(ParameterString(name="shot", default_value="", tooltip="Shot name.", allowed_modes=_OUT))
        self._add_status("brief")

    def _run(self) -> tuple[Path, str, str]:
        from ob_tools.core.cleanup import brief  # noqa: PLC0415  (numpy/OpenEXR/OCIO)

        wd = self._wd()
        rec = self._item()
        shot = rec.get("shot") or ""
        if not shot or not rec.get("plate"):
            raise ValueError(f"Not a Kickoff shot record: {rec}")
        sheet, frames = brief.reference_sheet(rec["plate"], wd.plans / f"{shot}_sheet.jpg",
                                              input_colorspace=rec.get("colourspace") or "auto")
        w, h = plate_size(rec["plate"])
        project = wd.read_project()
        show_shots = [s for s in project.get("shots", []) if s.get("shot")]
        memory = km.read_memory(km.studio_root(project.get("studio_memory", "")), wd.memory)
        prompt = kp.instructions(shot, rec.get("brief", ""), frames, w, h, int(rec.get("frames") or 0),
                                 rec.get("elements") or [], memory=memory,
                                 answers=next((s.get("answers") for s in show_shots if s["shot"] == shot), None),
                                 shots=kr.shot_list(show_shots, {s["shot"]: plate_size(s.get("plate", "")) for s in show_shots}))
        return sheet, prompt, shot

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            sheet, prompt, shot = await to_thread(self._run)
        except Exception as e:  # noqa: BLE001 - shown on the node; For Each skips the shot
            logger.exception("Kickoff Shot Brief failed")
            self._fail(f"Shot brief failed: {e}")
            return
        self._out("reference_image", ImageUrlArtifact(value=str(sheet), name=sheet.name))
        self._out("prompt", prompt)
        self._out("shot", shot)
        self._ok(f"{shot}: contact sheet {sheet}")


# --------------------------------------------------------------------------------- Write plan


class KickoffWritePlan(_KickoffNode):
    """Check the planner's reply and save the shot's plan (plans/<shot>.plan.json)."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_workdir()
        self._add_item()
        self.add_parameter(ParameterString(name="shot", default_value="", tooltip="Shot name (blank: the item's).",
                                           allowed_modes=_IN))
        self.add_parameter(ParameterString(name="reply", default_value="", tooltip="The planner's reply (JSON).",
                                           allowed_modes=_IN, ui_options={"multiline": True}))
        self.add_parameter(ParameterBool(name="replan", default_value=False, tooltip="Replace a plan already saved "
                                         "for this shot. Off: an existing plan (and its approval) is kept.",
                                         allowed_modes=_IN))
        self.add_parameter(ParameterString(name="plan", default_value="", tooltip="The saved plan (JSON).",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self._add_status("plan")

    def _run(self) -> tuple[kp.Plan, bool]:
        wd = self._wd()
        shot = self._str("shot") or str(self._item().get("shot") or "")
        if not shot:
            raise ValueError("No shot: connect For Each's current_item (or Kickoff Shot Brief's shot).")
        path = wd.plan_file(shot)
        if path.is_file() and not self.get_parameter_value("replan"):
            return kp.load_plan(path), False
        shots = [s for s in wd.read_project().get("shots", []) if s.get("shot")]
        rec = next((s for s in shots if s["shot"] == shot), {})
        plan = kp.read_plan(self._str("reply"), shot, available_tasks(), frame_count=rec.get("frames"),
                            size=plate_size(rec["plate"]) if rec.get("plate") else None, rec=rec, shots=shots)
        kp.save_plan(plan, path)
        return plan, True

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            plan, new = await to_thread(self._run)
        except (kp.PlanError, ValueError, OSError) as e:
            self._fail(f"{self._str('shot')}: {e}")
            return
        self._out("plan", json.dumps(plan.to_dict(), indent=2))
        kept = "" if new else " (kept the saved plan; tick replan to replace it)"
        self._ok(f"{plan.shot}{kept}: {', '.join(plan.tasks)}\n{plan.summary}\n" + "\n".join(plan.warnings))


# --------------------------------------------------------------------------------- Review


class KickoffReviewPlans(_KickoffNode):
    """All plans as one table. Tick 'approve' (and run again) to release them to Flow."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_workdir()
        self.add_parameter(
            Parameter(name="wait_for", type="any", input_types=["any"], default_value=None,
                      tooltip="Connect For Each Shot's results so this runs after the loop.",
                      allowed_modes={ParameterMode.INPUT})
        )
        self.add_parameter(ParameterBool(name="approve", default_value=False, tooltip="Approve every plan at once "
                                         "(or tick shots one by one in Plans).", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="hold_shots", default_value="", tooltip="Shots NOT to approve yet, "
                                           "comma separated.", allowed_modes=_IN))
        self.add_parameter(
            ParameterDict(
                name="plans_editor",
                display_name="Plans",
                default_value={"plans": []},
                tooltip="One card per shot: the tasks it will run, the object lines, the planner's questions "
                "with a reply box each, and a text box for anything the brief refers to that wasn't found. "
                "Edit, tick the shots to approve, then run the canvas again.",
                allowed_modes={ParameterMode.PROPERTY},
                traits={Widget(name="KickoffPlansWidget", library=LIBRARY)},
            )
        )
        self.add_parameter(ParameterString(name="review_table", default_value="", tooltip="Every shot's plan.",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self.add_parameter(ParameterInt(name="approved", default_value=0, tooltip="Plans approved.", allowed_modes=_OUT))
        self._add_status("review")

    def _run(self) -> tuple[str, int, list[str]]:
        wd = self._wd()
        hold = {s.strip() for s in self._str("hold_shots").split(",") if s.strip()}
        approve = bool(self.get_parameter_value("approve"))
        self._notes = ke.apply_plans_value(wd, self.get_parameter_value("plans_editor"), approve, hold,
                                           size_of=plate_size)
        plans, drafts = [], []
        for p in sorted(wd.plans.glob("*.plan.json")):
            plan = kp.load_plan(p)
            plans.append(plan)
            drafts += write_drafts(plan, wd)
        self.set_parameter_value("plans_editor", ke.plans_value(wd))
        self.publish_update_to_parameter("plans_editor", self.get_parameter_value("plans_editor"))
        table = kp.review_table(plans)
        table += "\n\n" + "\n".join(
            f"- {p.shot}: {'APPROVED' if p.approved else 'not approved'}"
            + (f" (still needs: {', '.join(m['mention'] for m in kr.unresolved(p))})" if kr.unresolved(p) else "")
            for p in plans)
        return table, sum(p.approved for p in plans), drafts

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            table, n, drafts = await to_thread(self._run)
        except (ValueError, OSError) as e:
            self._fail(str(e))
            return
        self._out("review_table", table)
        self._out("approved", n)
        extra = f"\n\nWorkflow build specs written: {', '.join(drafts)}" if drafts else ""
        if getattr(self, "_notes", None):
            extra += "\n\n" + "\n".join(self._notes)
        if not n:
            self._fail(f"Waiting for approval: tick the shots in Plans (or 'approve' for all) and run the canvas "
                       f"again. Nothing is sent to Flow until then.\n\n{table}{extra}")
            return
        self._ok(f"{n} plan(s) approved.\n\n{table}{extra}")


def write_drafts(plan: kp.Plan, wd: Workdir) -> list[str]:
    """A build spec per missing workflow (workflows/drafts/<name>-spec.md), once. Never run until Oliver
    builds and promotes the workflow."""
    made = []
    for m in plan.missing_workflows:
        name = str(m.get("name") or "").strip()
        if not name:
            continue
        DRAFTS.mkdir(parents=True, exist_ok=True)
        path = DRAFTS / f"{name}-spec.md"
        if path.exists():
            line = f"- Also wanted by {plan.shot} ({wd.read_project().get('name')}): {m.get('why', '')}"
            if plan.shot not in path.read_text():
                with path.open("a") as fh:
                    fh.write(f"\n{line}\n")
            continue
        path.write_text(
            f"# Workflow build spec: {name}\n\n"
            f"Asked for by the Kickoff planner for shot {plan.shot}. Not built: the bridge leaves the Flow task "
            f"waiting until a workflow exists and is added to batch/tasks.json.\n\n"
            f"## Why\n{m.get('why', '')}\n\n## What it should do\n{m.get('does', m.get('what', ''))}\n\n"
            "## Contract (same as every CS Studio workflow)\n"
            "- Start Flow inputs: plate (EXR #### pattern), output_file (EXR #### pattern), shot, task_description\n"
            "- End Flow outputs: output_path (EXR #### pattern), nuke_script (optional), result_details\n"
            "- Scene-linear ACEScg in and out; plate pixels untouched outside the change\n\n"
            "Build it in Griptape (chat agent + the 'CS Studio workflow builder' skill), save it as "
            f"workflows/{name}-workflow-v001.py and add it to batch/tasks.json.\n"
        )
        made.append(path.name)
    return made


# --------------------------------------------------------------------------------- Flow


class KickoffProvisionFlow(_KickoffNode):
    """Make the Flow project (copying the template's pages), sequences, shots and each approved plan's tasks."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_workdir()
        self.add_parameter(ParameterInt(name="approved", default_value=0, tooltip="From Kickoff Review Plans.",
                                        allowed_modes=_IN))
        self.add_parameter(ParameterBool(name="dry_run", default_value=False, tooltip="List what would be made; "
                                         "change nothing in Flow.", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="flow_python", default_value=FLOW_PYTHON, tooltip="The bridge's "
                                           "Python (has shotgun_api3).", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="actions", default_value="", tooltip="What was made or found.",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self._add_status("Flow setup")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            wd = self._wd()
        except ValueError as e:
            self._fail(str(e))
            return
        extra = ["--dry-run"] if self.get_parameter_value("dry_run") else []
        reply = await to_thread(flow_call, "provision", str(wd.root), *extra, python=self._str("flow_python"))
        if not reply.get("ok"):
            self._fail(f"Flow setup failed: {reply.get('error')}")
            return
        text = "\n".join(reply.get("actions") or [])
        self._out("actions", text)
        self._ok(f"Project {reply.get('project', {}).get('name', '')} "
                 f"{'(dry run) ' if reply.get('dry_run') else ''}\n{text}\nBridge config: {reply.get('bridge_config')}")


class KickoffStartBridge(_KickoffNode):
    """Start (or stop) the project's bridge, which runs the queued Flow tasks with autopilot on."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_workdir()
        self.add_parameter(ParameterBool(name="stop", default_value=False, tooltip="Stop the bridge instead.",
                                         allowed_modes=_IN))
        self.add_parameter(ParameterInt(name="every_seconds", default_value=60, tooltip="How often the bridge checks "
                                        "Flow.", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="flow_python", default_value=FLOW_PYTHON, tooltip="The bridge's "
                                           "Python (has shotgun_api3).", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="log", default_value="", tooltip="The bridge's log file.",
                                           allowed_modes=_OUT))
        self._add_status("bridge")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            wd = self._wd()
        except ValueError as e:
            self._fail(str(e))
            return
        if self.get_parameter_value("stop"):
            reply = await to_thread(flow_call, "stop", str(wd.root), python=self._str("flow_python"))
        else:
            every = str(int(self.get_parameter_value("every_seconds") or 60))
            reply = await to_thread(flow_call, "start", str(wd.root), "--every", every, python=self._str("flow_python"))
        if not reply.get("ok"):
            self._fail(f"Bridge: {reply.get('error')}")
            return
        self._out("log", reply.get("log", ""))
        self._ok(json.dumps(reply, indent=2))


class KickoffProgress(_KickoffNode):
    """Where every shot is: task statuses from Flow and the cost so far."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_workdir()
        self.add_parameter(ParameterString(name="flow_python", default_value=FLOW_PYTHON, tooltip="The bridge's "
                                           "Python (has shotgun_api3).", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="progress", default_value="", tooltip="Task status per shot.",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self._add_status("progress")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            wd = self._wd()
        except ValueError as e:
            self._fail(str(e))
            return
        reply = await to_thread(flow_call, "progress", str(wd.root), python=self._str("flow_python"))
        if not reply.get("ok"):
            self._fail(f"Progress: {reply.get('error')}")
            return
        lines = [f"{reply['project']}: {reply['tasks_done']}/{reply['tasks']} tasks done, ${reply['cost_usd']:.2f} spent, "
                 + runner_text(bool(reply["bridge_running"]), (wd.root / "supervisor" / "handed.json").is_file()),
                 f"As of {time.strftime('%H:%M:%S')}: run this node again to update it."]
        for shot, tasks in sorted(reply.get("shots", {}).items()):
            lines.append(f"- {shot}: " + ", ".join(f"{t} {s}" for t, s in tasks.items()))
        text = "\n".join(lines)
        self._out("progress", text)
        self._ok(text)


class KickoffHandToSupervisor(_KickoffNode):
    """Hand the approved shots to the Supervisor: route each (farm, artist or a question), write the farm
    job specs and, with submit on, queue them with farmq. Farm jobs report to the show's Flow project."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_workdir()
        self.add_parameter(ParameterBool(name="submit", default_value=True, tooltip="Queue the farm jobs now. "
                                         "Off: route and write the job specs only.", allowed_modes=_IN))
        self.add_parameter(ParameterBool(name="resubmit", default_value=False, tooltip="Hand on shots again that "
                                         "were handed on before (a new farm run costs again).", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="routes", default_value="", tooltip="Where each approved shot went.",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self.add_parameter(ParameterString(name="questions", default_value="", tooltip="Questions for the supervisor.",
                                           allowed_modes=_OUT, ui_options={"multiline": True}))
        self._add_status("supervisor")

    def _run(self, show: Path, submit: bool, resubmit: bool = False) -> dict[str, Any]:
        from ob_tools.agents import roles, supervise  # noqa: PLC0415

        return supervise.supervise(show, roles.studio_root(), routed_all=False, submit=submit, resubmit=resubmit)

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            wd = self._wd()
        except ValueError as e:
            self._fail(str(e))
            return
        submit = bool(self.get_parameter_value("submit"))
        try:
            res = await to_thread(self._run, wd.root, submit, bool(self.get_parameter_value("resubmit")))
            if submit:
                res["resume_problem"] = await to_thread(start_resume, wd.root, res)
        except Exception as e:  # noqa: BLE001 - shown on the node
            self._fail(f"Supervisor: {type(e).__name__}: {e}")
            return
        text, ok = supervisor_summary(res, submit)
        self._out("routes", text["routes"])
        self._out("questions", text["questions"])
        (self._ok if ok else self._fail)(text["summary"])


def start_resume(show: Path, res: dict[str, Any]) -> str:
    """Watch Flow for look approvals, so the farm carries on after them. Returns what went wrong, or ''."""
    from ob_tools.agents import resume  # noqa: PLC0415

    return resume.start(show) if any(r["route"] == "farm" for r in res["routes"]) else ""


def supervisor_summary(res: dict[str, Any], submit: bool) -> tuple[dict[str, str], bool]:
    """The node's texts from supervise()'s result: (routes, questions, summary), and whether it passed."""
    out = Path(res["out"])
    reports = sorted(out.glob("report*.md"), key=lambda p: p.stat().st_mtime)
    table = reports[-1].read_text() if reports else ""
    qs = sorted(out.glob("questions*.md"), key=lambda p: p.stat().st_mtime)
    bad = [s for s in res["submitted"] if s.get("rc")]
    lines = [f"{len(res['routes'])} approved shot(s) routed, {len(res['orders'])} order(s) sent, "
             f"{len(res['submitted']) - len(bad)} farm job(s) queued" + ("" if submit else " (submit is off)")
             + f". One job per shot. Watch the farm at {FARM_WATCH}."]
    lines += [f"farmq failed for {s['shot']}: {s['out']}" for s in bad]
    lines += [f"Already handed on, not sent again: {k} (turn on resubmit to send it again)" for k in res.get("skipped", [])]
    if any(r.get("missing") and not all(m.get("promoted") for m in r["missing"]) for r in res["routes"]):
        lines.append("A shot with a new workflow stops before Compositing. Set that task to Approved in Flow and Compositing starts "
                     "within a minute or so.")
    if res.get("resume_problem"):
        lines.append(f"Approvals are NOT being watched: {res['resume_problem']}")
    ok = bool(res["routes"]) and not bad
    if not res["routes"]:
        lines = ["No approved plans yet: approve at least one shot in Review Plans."]
    return {"routes": table, "questions": qs[-1].read_text() if qs else "",
            "summary": "\n".join(lines) + ("\n\n" + table if table else "")}, ok


# --------------------------------------------------------------------------------- Memory


class KickoffObserve(_KickoffNode):
    """Add one observation to the show's or the studio's memory (agents append; only Oliver edits rules)."""

    def __init__(self, name: str, metadata: dict[Any, Any] | None = None) -> None:
        super().__init__(name, metadata)
        self._add_workdir()
        self.add_parameter(ParameterString(name="topic", default_value="general", tooltip="Observation file, e.g. "
                                           "'sam3 prompts'.", allowed_modes=_IN))
        self.add_parameter(ParameterString(name="observation", default_value="", tooltip="One line: what was learnt.",
                                           allowed_modes=_IN, ui_options={"multiline": True}))
        self.add_parameter(ParameterBool(name="studio_wide", default_value=False, tooltip="Write to the studio "
                                         "memory instead of this show's.", allowed_modes=_IN))
        self._add_status("memory")

    async def aprocess(self) -> None:
        self._clear_execution_status()
        try:
            wd = self._wd()
            root = km.studio_root(wd.read_project().get("studio_memory", "")) if self.get_parameter_value(
                "studio_wide") else wd.memory
            line = self._str("observation")
            if not line:
                raise ValueError("Nothing to write: observation is empty.")
            path = await to_thread(km.observe, root, self._str("topic") or "general", line)
        except (ValueError, OSError) as e:
            self._fail(str(e))
            return
        self._ok(f"Noted in {path}")
