"""Flow bridge checks against a fake Flow connection (no site, no Griptape engine needed)."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import pytest

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import flow_bridge as fb  # noqa: E402
import run_batch as rb  # noqa: E402

PROJECT = {"type": "Project", "id": 70, "name": "Demo"}


class FakeFlow:
    """Just enough of shotgun_api3.Shotgun for the bridge: schema, find, find_one, batch, create."""

    def __init__(self, tasks: list[dict[str, Any]], versions: list[dict[str, Any]] | None = None) -> None:
        self.tasks = tasks
        self.versions = versions or []
        self.updates: list[dict[str, Any]] = []
        self.created: list[tuple[str, dict[str, Any]]] = []
        self.schema = {
            "Task": {"content", "sg_status_list", "sg_description", "sg_cs_output", "entity", "step", "project"},
            "Shot": {"code", "sg_cs_plate_path", "sg_cs_colourspace", "sg_head_in", "sg_tail_out"},
            "Version": {"code", "sg_path_to_frames", "sg_first_frame", "sg_last_frame"},
        }

    def schema_field_read(self, entity: str, field: str | None = None) -> dict[str, Any]:
        if field == "sg_status_list":
            return {"sg_status_list": {"properties": {"valid_values": {"value": ["wtg", "ip", "csq", "csr", "csd", "csf"]}}}}
        return {f: {} for f in self.schema[entity]}

    def find(self, entity: str, filters: list, fields: list, order: Any = None) -> list[dict[str, Any]]:
        assert entity == "Task"
        status = next(f[2] for f in filters if isinstance(f, list) and f[0] == "sg_status_list")
        return [t for t in self.tasks if t["sg_status_list"] == status]

    def find_one(self, entity: str, filters: list, fields: list, order: Any = None) -> dict[str, Any] | None:
        shot = next(f[2] for f in filters if f[0] == "entity")
        vs = [v for v in self.versions if v["entity"]["id"] == shot["id"]]
        return vs[-1] if vs else None

    def batch(self, reqs: list[dict[str, Any]]) -> None:
        for r in reqs:
            self.updates.append(r)
            for t in self.tasks:
                if t["id"] == r["entity_id"]:
                    t.update(r["data"])

    def create(self, entity: str, data: dict[str, Any]) -> dict[str, Any]:
        self.created.append((entity, data))
        return {"type": entity, "id": len(self.created)}


def task(tid: int, name: str, shot_id: int, code: str, plate: str, desc: str = "", status: str = "csq") -> dict[str, Any]:
    return {
        "type": "Task",
        "id": tid,
        "content": name,
        "step.Step.code": None,
        "entity": {"type": "Shot", "id": shot_id, "name": code},
        "entity.Shot.code": code,
        "entity.Shot.sg_cs_plate_path": plate,
        "entity.Shot.sg_cs_colourspace": "ACEScg",
        "entity.Shot.sg_head_in": 1001,
        "entity.Shot.sg_tail_out": 1005,
        "project": PROJECT,
        "sg_status_list": status,
        "sg_description": desc,
    }


@pytest.fixture()
def plate(tmp_path: Path) -> str:
    d = tmp_path / "SH010"
    d.mkdir()
    for f in range(1001, 1006):
        (d / f"SH010_plate.{f}.exr").write_bytes(b"x")
    return str(d / "SH010_plate.####.exr")


@pytest.fixture()
def cfg(tmp_path: Path) -> fb.FlowConfig:
    raw = json.loads((BATCH / "flow_config.example.json").read_text())
    raw["site"] = "https://example.shotgrid.autodesk.com"
    raw["work_dir"] = str(tmp_path / "runs")
    p = tmp_path / "flow_config.json"
    p.write_text(json.dumps(raw))
    return fb.load_flow_config(p)


@pytest.fixture()
def config() -> rb.Config:
    return rb.load_config(BATCH / "tasks.json")


def test_example_config_loads_and_placeholder_site_is_rejected(tmp_path: Path) -> None:
    p = tmp_path / "c.json"
    p.write_text((BATCH / "flow_config.example.json").read_text())
    with pytest.raises(fb.BridgeError, match="site"):
        fb.load_flow_config(p)


def test_plan_groups_tasks_per_shot(cfg: fb.FlowConfig, config: rb.Config, plate: str) -> None:
    sg = FakeFlow([
        task(1, "Cleanup", 10, "SH010", plate, "boom: boom mic top left; sign"),
        task(2, "Rotoscoping", 10, "SH010", plate, "the actor"),
        task(3, "Animation", 10, "SH010", plate),
    ])
    flow = fb.Flow(sg, cfg)
    plan = fb.build_plan(flow, config, flow.queued_tasks())
    assert len(plan.rows) == 1
    row = plan.rows[0]
    assert row["shot"] == "SH010" and row["colourspace"] == "ACEScg"
    assert (row["first_frame"], row["last_frame"]) == ("1001", "1005")
    # tasks.json order, lens added from add_tasks, Rotoscoping mapped by task_map
    assert row["tasks"] == "Lens distortion;Roto;Cleanup/Prep"
    assert row["task_description"] == "boom: boom mic top left; sign"  # cleanup's description wins
    assert {c.flow_task_id for c in plan.claimed} == {1, 2}
    assert [t["id"] for t, _ in plan.ignored] == [3]


def test_missing_plate_is_rejected(cfg: fb.FlowConfig, config: rb.Config, tmp_path: Path) -> None:
    sg = FakeFlow([task(1, "Cleanup", 10, "SH010", str(tmp_path / "nope.####.exr")), task(2, "Key", 11, "SH020", "")])
    flow = fb.Flow(sg, cfg)
    plan = fb.build_plan(flow, config, flow.queued_tasks())
    assert not plan.rows
    whys = {t["id"]: why for t, why in plan.rejected}
    assert "not found on disk" in whys[1] and "no plate path" in whys[2]


def test_csv_round_trips_through_batch_reader(cfg: fb.FlowConfig, config: rb.Config, plate: str, tmp_path: Path) -> None:
    flow = fb.Flow(FakeFlow([task(1, "Cleanup", 10, "SH010", plate, "remove the sign")]), cfg)
    plan = fb.build_plan(flow, config, flow.queued_tasks())
    p = tmp_path / "shots.csv"
    fb.write_csv(p, plan.rows)
    shots, problems = rb.read_shots(p, config)
    assert not problems
    assert shots[0].tasks == ["lens_distortion", "cleanup"] and shots[0].task_description == "remove the sign"


def test_version_plate_source(cfg: fb.FlowConfig, config: rb.Config, plate: str) -> None:
    cfg.plate = {"source": "version"}
    t = task(1, "Roto", 10, "SH010", "")
    t["entity.Shot.sg_head_in"] = t["entity.Shot.sg_tail_out"] = None
    sg = FakeFlow([t], versions=[{"entity": {"id": 10}, "sg_path_to_frames": plate, "sg_first_frame": 1002, "sg_last_frame": 1004}])
    flow = fb.Flow(sg, cfg)
    row = fb.build_plan(flow, config, flow.queued_tasks()).rows[0]
    assert (row["plate_path"], row["first_frame"], row["last_frame"]) == (plate, "1002", "1004")


def test_file_field_paths() -> None:
    v = {"local_path_mac": "/Volumes/a.exr", "local_path_linux": "/mnt/a.exr", "local_path": "/x"}
    assert fb.local_path(v) in {"/Volumes/a.exr", "/mnt/a.exr"}
    assert fb.local_path("  /p.exr ") == "/p.exr" and fb.local_path(None) == ""


def test_report_sets_statuses_and_notes(cfg: fb.FlowConfig, config: rb.Config, plate: str, tmp_path: Path) -> None:
    sg = FakeFlow([task(1, "Cleanup", 10, "SH010", plate), task(2, "Key", 10, "SH010", plate)])
    flow = fb.Flow(sg, cfg)
    plan = fb.build_plan(flow, config, flow.queued_tasks())
    results = [
        {"shot": "SH010", "task": "denoise", "status": "ok", "seconds": 5, "output": "/o/dn.####.exr", "message": "", "log": "", "files": ""},
        {"shot": "SH010", "task": "cleanup", "status": "ok", "seconds": 9, "output": "/o/cl.####.exr", "message": "", "log": "", "files": ""},
        {"shot": "SH010", "task": "key", "status": "skipped", "message": "no workflow set in tasks.json yet", "output": "", "log": "", "files": ""},
    ]
    counts = fb.report(flow, config, plan.claimed, results, tmp_path / "shots_20261201_120000")
    assert counts == {"done": 1, "failed": 1}
    status = {t["id"]: t["sg_status_list"] for t in sg.tasks}
    assert status == {1: "csd", 2: "csf"}
    assert sg.tasks[0]["sg_cs_output"] == "/o/cl.####.exr"
    notes = [d for e, d in sg.created if e == "Note"]
    assert len(notes) == 2 and "no workflow set" in notes[1]["content"] and notes[0]["tasks"] == [{"type": "Task", "id": 1}]


def test_dry_run_changes_nothing(cfg: fb.FlowConfig, config: rb.Config, plate: str, tmp_path: Path) -> None:
    sg = FakeFlow([task(1, "Cleanup", 10, "SH010", plate)])
    flow = fb.Flow(sg, cfg, dry_run=True)
    code = fb.cmd_run(cfg, flow, [])
    assert code == 0
    assert not sg.updates and not sg.created
    assert sg.tasks[0]["sg_status_list"] == "csq"
    assert list((tmp_path / "runs").glob("dryrun_*/shots.csv"))


def test_run_reports_when_batch_cannot_start(cfg: fb.FlowConfig, plate: str, monkeypatch: pytest.MonkeyPatch) -> None:
    sg = FakeFlow([task(1, "Cleanup", 10, "SH010", plate)])
    flow = fb.Flow(sg, cfg)

    class P:
        returncode = 2

    monkeypatch.setattr(fb.subprocess, "run", lambda cmd: P())
    assert fb.cmd_run(cfg, flow, []) == 1
    assert sg.tasks[0]["sg_status_list"] == "csf"
    assert [u["data"]["sg_status_list"] for u in sg.updates] == ["csr", "csf"]


def test_run_end_to_end_with_fake_batch(cfg: fb.FlowConfig, plate: str, monkeypatch: pytest.MonkeyPatch) -> None:
    sg = FakeFlow([task(1, "Cleanup", 10, "SH010", plate)])
    flow = fb.Flow(sg, cfg)

    def fake_run(cmd: list[str]) -> Any:
        runs = Path(cmd[cmd.index("--runs-dir") + 1]) / "shots_x"
        runs.mkdir(parents=True)
        (runs / "results.json").write_text(json.dumps([
            {"shot": "SH010", "task": "cleanup", "status": "ok", "output": "/o/c.exr", "message": "", "log": "", "files": ""}
        ]))
        return type("P", (), {"returncode": 0})()

    monkeypatch.setattr(fb.subprocess, "run", fake_run)
    assert fb.cmd_run(cfg, flow, []) == 0
    assert sg.tasks[0]["sg_status_list"] == "csd"
    work = next(Path(cfg.work_dir).glob("2*"))
    assert fb.cmd_report(cfg, fb.Flow(sg, cfg), work) == 0  # re-sending is safe
