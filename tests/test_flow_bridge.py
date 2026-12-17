"""Flow bridge checks against a fake Flow connection (no site, no Griptape engine needed)."""

from __future__ import annotations

import itertools
import os
import types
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
        self.uploads: list[tuple[str, int, str, str]] = []
        self.entity_updates: list[tuple[str, int, dict[str, Any]]] = []
        self.schema = {
            "Note": {"subject", "content", "sg_cs_run_cost", "sg_cs_job", "sg_cs_shot", "sg_cs_models", "sg_cs_result"},
            "Task": {"content", "sg_status_list", "sg_description", "sg_cs_output", "entity", "step", "project"},
            "Shot": {"code", "sg_cs_plate_path", "sg_cs_colourspace", "sg_head_in", "sg_tail_out"},
            "Version": {
                "code",
                "sg_path_to_frames",
                "sg_first_frame",
                "sg_last_frame",
                "frame_range",
                "frame_count",
                "sg_department",
                "sg_cs_nuke_script",
                "description",
                "sg_task",
                "entity",
                "project",
                "sg_path_to_movie",
                "sg_uploaded_movie",
            },
        }

    def schema_field_read(self, entity: str, field: str | None = None) -> dict[str, Any]:
        if field == "sg_status_list":
            return {
                "sg_status_list": {
                    "properties": {"valid_values": {"value": ["wtg", "ip", "rev", "apr", "fin", "csq", "csr", "csf"]}}
                }
            }
        return {f: {} for f in self.schema[entity]}

    def find(self, entity: str, filters: list, fields: list, order: Any = None) -> list[dict[str, Any]]:
        if entity == "Note":
            tid = next(f[2][0]["id"] for f in filters if f[0] == "tasks")
            text = next(f[2] for f in filters if f[0] == "content")
            made = [d for e, d in self.created if e == "Note"]
            return [n for n in made if n["tasks"][0]["id"] == tid and text in n["content"]]
        if entity == "Version":
            tids = {x["id"] for x in next(f[2] for f in filters if f[0] == "sg_task")}
            ok = next((f[2] for f in filters if f[0] == "sg_status_list"), None)
            vs = [v for v in self.versions if (v.get("sg_task") or {}).get("id") in tids]
            return [v for v in vs if ok is None or v.get("sg_status_list") in ok]
        assert entity == "Task"
        for f in filters:
            if isinstance(f, list) and f[0] == "id":
                return [t for t in self.tasks if t["id"] in f[2]]
        status = next(f[2] for f in filters if isinstance(f, list) and f[0] == "sg_status_list")
        return [t for t in self.tasks if t["sg_status_list"] == status]

    def find_one(self, entity: str, filters: list, fields: list, order: Any = None) -> dict[str, Any] | None:
        shot = next(f[2] for f in filters if f[0] == "entity")
        made = [d for e, d in self.created if e == "Version"]
        vs = [v for v in self.versions + made if v["entity"]["id"] == shot["id"]]
        code = next((f[2] for f in filters if f[0] == "code" and f[1] == "is"), None)
        if code is not None:
            vs = [v for v in vs if v.get("code") == code]
        return vs[-1] if vs else None

    def batch(self, reqs: list[dict[str, Any]]) -> None:
        for r in reqs:
            self.updates.append(r)
            for t in self.tasks:
                if t["id"] == r["entity_id"]:
                    t.update(r["data"])

    def create(self, entity: str, data: dict[str, Any]) -> dict[str, Any]:
        self.created.append((entity, data))
        data["id"] = len(self.created)
        return {"type": entity, "id": data["id"]}

    def update(self, entity: str, eid: int, data: dict[str, Any]) -> None:
        self.entity_updates.append((entity, eid, data))

    def schema_field_create(self, entity: str, kind: str, name: str) -> str:
        code = "sg_" + name.lower().replace(" ", "_")
        self.schema[entity].add(code)
        return code

    def upload(self, entity: str, eid: int, path: str, field_name: str | None = None) -> int:
        self.uploads.append((entity, eid, path, field_name or ""))
        return len(self.uploads)

    def upload_thumbnail(self, entity: str, eid: int, path: str) -> int:
        return self.upload(entity, eid, path, "image")


def task(
    tid: int,
    name: str,
    shot_id: int,
    code: str,
    plate: str,
    desc: str = "",
    status: str = "csq",
    up: list[int] = (),
    down: list[int] = (),
    output: str = "",
) -> dict[str, Any]:
    return {
        "upstream_tasks": [{"type": "Task", "id": i} for i in up],
        "downstream_tasks": [{"type": "Task", "id": i} for i in down],
        "sg_cs_output": output,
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


@pytest.fixture(autouse=True)
def proxies(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """No real renders in unit tests: make_proxy_movie writes an empty <name>_proxy.mov and records the call."""
    calls: list[tuple[str, str]] = []

    def fake(cfg: fb.FlowConfig, frames: str, colourspace: str = "") -> str:
        calls.append((frames, colourspace))
        movie = Path(frames).parent / (Path(frames).name.split(".")[0] + "_proxy.mov")
        movie.write_bytes(b"mov")
        return str(movie)

    def still(cfg: fb.FlowConfig, frames: str, colourspace: str = "") -> str:
        out = Path(frames).parent / "still.jpg"
        out.write_bytes(b"jpg")
        return str(out)

    monkeypatch.setattr(fb, "make_proxy_movie", fake)
    monkeypatch.setattr(fb, "make_proxy_still", still)
    return calls


@pytest.fixture(autouse=True)
def coverage(monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """No mask measuring in unit tests: records (command, output) and answers like the library would."""
    calls: list[tuple[str, str]] = []

    def fake(cfg: fb.FlowConfig, command: str, output: str) -> dict[str, Any]:
        calls.append((command, output))
        return {"summary": "Mask coverage: 3.9% of the frame (track 3.9%)"} if command == "record" else {}

    monkeypatch.setattr(fb, "mask_coverage", fake)
    return calls


@pytest.fixture(autouse=True)
def cloud(monkeypatch: pytest.MonkeyPatch) -> dict[str, float | None]:
    """No Griptape Cloud in unit tests: generation id -> credits (None = the result has no cost)."""
    costs: dict[str, float | None] = {}

    def fetch(gid: str, key: str, **_: Any) -> float | None:
        return costs.get(gid)

    monkeypatch.setattr(fb.cloud_cost, "fetch_credits", fetch)
    monkeypatch.setattr(fb.cloud_cost, "cloud_key", lambda: "test-key")
    real = fb.cloud_cost.job_cost
    monkeypatch.setattr(fb.cloud_cost, "job_cost", lambda log, **kw: real(log, **{**kw, "fetch": fetch}))
    return costs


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
    raw = json.loads((BATCH / "flow_config.example.json").read_text())
    fb.load_flow_config(BATCH / "flow_config.example.json")
    raw["site"] = "https://YOURSTUDIO.shotgrid.autodesk.com"
    p.write_text(json.dumps(raw))
    with pytest.raises(fb.BridgeError, match="site"):
        fb.load_flow_config(p)


@pytest.fixture()
def chain(plate: str, tmp_path: Path) -> list[dict[str, Any]]:
    """PINE_0010: Denoise(1) -> Lens(2) -> Cleanup(3)."""
    return [
        task(1, "Denoise", 10, "SH010", plate, status="wtg", down=[2]),
        task(2, "Lens", 10, "SH010", plate, status="wtg", up=[1], down=[3]),
        task(3, "Cleanup", 10, "SH010", plate, "boom mic top left", status="wtg", up=[2]),
    ]


def test_first_task_uses_shot_plate_and_writes_beside_it(
    cfg: fb.FlowConfig, config: rb.Config, chain: list, plate: str
) -> None:
    chain[0]["sg_status_list"] = "csq"
    flow = fb.Flow(FakeFlow(chain), cfg)
    plan = fb.build_plan(flow, config, flow.queued_tasks())
    (job,) = plan.jobs
    assert job.batch_task == "denoise" and job.row["plate_path"] == plate
    assert job.row["tasks"] == "Denoise" and job.row["colourspace"] == "ACEScg"
    assert (job.row["first_frame"], job.row["last_frame"]) == ("1001", "1005")
    out = job.row["denoise_output"]
    assert out == str(Path(plate).parent.parent / "prep" / "{task}" / "v###" / "{shot}_{task}.####.exr")


def test_downstream_task_takes_upstream_output(
    cfg: fb.FlowConfig, config: rb.Config, chain: list, plate: str, tmp_path: Path
) -> None:
    lens_out = tmp_path / "prep" / "lens" / "SH010_lens.####.exr"
    lens_out.parent.mkdir(parents=True)
    (lens_out.parent / "SH010_lens.1001.exr").write_bytes(b"x")
    chain[1].update(sg_status_list="apr", sg_cs_output=str(lens_out))
    chain[2]["sg_status_list"] = "csq"
    flow = fb.Flow(FakeFlow(chain), cfg)
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    assert job.batch_task == "cleanup" and job.row["plate_path"] == str(lens_out)
    assert job.row["task_description"] == "boom mic top left"
    # still versioned beside the ORIGINAL plate, not beside the lens output
    assert job.row["cleanup_output"].startswith(str(Path(plate).parent.parent / "prep") + "/")
    resolved = rb.resolve_output(
        job.row["cleanup_output"], {"shot": "SH010", "source_plate": job.row["plate_path"]}, "cleanup"
    )
    assert resolved.startswith(str(Path(plate).parent.parent / "prep" / "cleanup" / "v001"))


def test_downstream_without_upstream_output_is_rejected(cfg: fb.FlowConfig, config: rb.Config, chain: list) -> None:
    chain[2]["sg_status_list"] = "csq"
    flow = fb.Flow(FakeFlow(chain), cfg)
    plan = fb.build_plan(flow, config, flow.queued_tasks())
    assert not plan.jobs and "Lens has no CS Output" in plan.rejected[0][1]


def test_compositing_gets_every_element_output_in_merge_order(
    cfg: fb.FlowConfig, config: rb.Config, chain: list, plate: str, tmp_path: Path
) -> None:
    outs = {}
    for name in ("cleanup", "replace"):
        d = tmp_path / "prep" / name
        d.mkdir(parents=True)
        (d / f"SH010_{name}.1001.exr").write_bytes(b"x")
        outs[name] = str(d / f"SH010_{name}.####.exr")
    chain[2].update(sg_status_list="apr", sg_cs_output=outs["cleanup"], downstream_tasks=[{"type": "Task", "id": 6}])
    chain.append(task(4, "Object Replacement", 10, "SH010", plate, status="apr", output=outs["replace"], down=[6]))
    chain.append(task(5, "Replacement Look", 10, "SH010", plate, status="omt", down=[6]))  # omitted: not needed here
    chain.append(task(6, "Compositing", 10, "SH010", plate, status="wtg", up=[4, 3, 5, 2]))
    chain[1].update(sg_status_list="apr", sg_cs_output=outs["cleanup"])
    sg = FakeFlow(chain)
    assert fb.queue_next(fb.Flow(sg, cfg), config) == [6]  # the omitted look task doesn't hold it up
    flow = fb.Flow(sg, cfg)
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    assert job.batch_task == "comp"
    assert job.row["upstream_outputs"] == f"{outs['cleanup']};{outs['replace']}"  # cleanup under, replacement on top
    assert job.row["plate_path"] == outs["cleanup"]

    # the replacement never ran on this shot (still waiting): comp the cleanup alone and say so
    sg.tasks[3].update(sg_status_list="wtg", sg_cs_output="")
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    assert job.row["upstream_outputs"] == outs["cleanup"] and "Object Replacement" in job.remarks
    sg.tasks[3]["sg_status_list"] = "csr"  # running: not left out, the comp has to wait for it
    assert not fb.build_plan(flow, config, flow.queued_tasks()).jobs


def test_compositing_uses_the_approved_version_not_the_last_run(
    cfg: fb.FlowConfig, config: rb.Config, chain: list, plate: str, tmp_path: Path
) -> None:
    outs = {}
    for v in ("v002", "v004", "v005"):
        d = tmp_path / "prep" / "replace" / v
        d.mkdir(parents=True)
        (d / "SH010_replace.1001.exr").write_bytes(b"x")
        outs[v] = str(d / "SH010_replace.####.exr")
    chain.append(task(4, "Object Replacement", 10, "SH010", plate, status="apr", output=outs["v002"], down=[6]))
    chain.append(task(6, "Compositing", 10, "SH010", plate, status="csq", up=[4]))
    shot, t4 = {"type": "Shot", "id": 10}, {"type": "Task", "id": 4}
    versions = [  # oldest first; v005 (a rebuild posted with `version`) is the one signed off
        {
            "code": "SH010_replace_v002",
            "entity": shot,
            "sg_task": t4,
            "sg_status_list": "vwd",
            "sg_path_to_frames": outs["v002"],
        },
        {
            "code": "SH010_replace_v004",
            "entity": shot,
            "sg_task": t4,
            "sg_status_list": "vwd",
            "sg_path_to_frames": outs["v004"],
        },
        {
            "code": "SH010_replace_v005",
            "entity": shot,
            "sg_task": t4,
            "sg_status_list": "apr",
            "sg_path_to_frames": outs["v005"],
        },
    ]
    flow = fb.Flow(FakeFlow(chain, versions), cfg)
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    assert job.row["upstream_outputs"] == outs["v005"]

    versions[2]["sg_status_list"] = "vwd"  # nothing approved: the task's CS Output (last run) is used
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    assert job.row["upstream_outputs"] == outs["v002"]

    # a later test run (v004, not approved) doesn't replace the approved v002
    versions[0]["sg_status_list"] = "apr"
    chain[-2]["sg_cs_output"] = outs["v004"]
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    assert job.row["upstream_outputs"] == outs["v002"]


def test_unknown_and_unbuilt_tasks(cfg: fb.FlowConfig, config: rb.Config, plate: str) -> None:
    flow = fb.Flow(FakeFlow([task(1, "Animation", 10, "SH010", plate), task(2, "Key", 10, "SH010", plate)]), cfg)
    plan = fb.build_plan(flow, config, flow.queued_tasks())
    assert [t["id"] for t, _ in plan.ignored] == [1]
    assert "no Griptape workflow yet" in plan.rejected[0][1]


def test_missing_plate_is_rejected(cfg: fb.FlowConfig, config: rb.Config, tmp_path: Path) -> None:
    sg = FakeFlow(
        [task(1, "Denoise", 10, "SH010", str(tmp_path / "nope.####.exr")), task(2, "Denoise", 11, "SH020", "")]
    )
    flow = fb.Flow(sg, cfg)
    whys = {t["id"]: why for t, why in fb.build_plan(flow, config, flow.queued_tasks()).rejected}
    assert "not found on disk" in whys[1] and "no plate path" in whys[2]


def test_csv_round_trips_through_batch_reader(
    cfg: fb.FlowConfig, config: rb.Config, chain: list, tmp_path: Path
) -> None:
    chain[0]["sg_status_list"] = "csq"
    flow = fb.Flow(FakeFlow(chain), cfg)
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    p = tmp_path / "shots.csv"
    fb.write_csv(p, [job.row])
    shots, problems = rb.read_shots(p, config)
    assert not problems and shots[0].tasks == ["denoise"] and shots[0].outputs["denoise"] == job.row["denoise_output"]
    assert rb.plan_tasks(shots[0], config, {"denoise"}) == ["denoise"]


def test_approval_queues_next_task_once_all_upstream_approved(
    cfg: fb.FlowConfig, chain: list, coverage: list[tuple[str, str]]
) -> None:
    chain[0]["sg_status_list"] = "apr"
    chain[0]["sg_cs_output"] = "/o/dn.####.exr"
    sg = FakeFlow(chain)
    assert fb.queue_next(fb.Flow(sg, cfg)) == [2]
    assert coverage == [("approve", "/o/dn.####.exr")]  # the approved run is the masks' new baseline
    assert sg.tasks[1]["sg_status_list"] == "csq" and sg.tasks[2]["sg_status_list"] == "wtg"
    assert fb.queue_next(fb.Flow(sg, cfg)) == []  # already queued: nothing new
    cfg.auto_queue_next = False
    sg.tasks[1]["sg_status_list"] = "apr"
    assert fb.queue_next(fb.Flow(sg, cfg)) == []


def test_only_new_approvals_queue_and_notes_tasks_need_notes(
    cfg: fb.FlowConfig, config: rb.Config, chain: list, plate: str
) -> None:
    chain[1]["sg_status_list"] = "apr"  # Lens approved; Cleanup (with notes) and a new look task under it
    chain[1]["downstream_tasks"].append({"type": "Task", "id": 4})
    chain.append(task(4, "Replacement Look", 10, "SH010", plate, status="wtg", up=[2]))
    sg = FakeFlow(chain)
    assert fb.queue_next(fb.Flow(sg, cfg), config) == [3]  # the look task has no notes: left waiting
    sg.tasks[2]["sg_status_list"] = "wtg"  # put back to waiting by hand
    sg.tasks[3]["sg_description"] = "change the boot to black"
    assert fb.queue_next(fb.Flow(sg, cfg), config) == []  # Lens was approved before: nothing re-queued
    sg.tasks[1]["sg_status_list"] = "rev"
    fb.queue_next(fb.Flow(sg, cfg), config)
    sg.tasks[1]["sg_status_list"] = "apr"  # approved again: a new approval
    assert fb.queue_next(fb.Flow(sg, cfg), config) == [3, 4]


def test_version_plate_source(cfg: fb.FlowConfig, config: rb.Config, plate: str) -> None:
    cfg.plate = {"source": "version"}
    t = task(1, "Denoise", 10, "SH010", "")
    t["entity.Shot.sg_head_in"] = t["entity.Shot.sg_tail_out"] = None
    sg = FakeFlow(
        [t],
        versions=[{"entity": {"id": 10}, "sg_path_to_frames": plate, "sg_first_frame": 1002, "sg_last_frame": 1004}],
    )
    flow = fb.Flow(sg, cfg)
    row = fb.build_plan(flow, config, flow.queued_tasks()).jobs[0].row
    assert (row["plate_path"], row["first_frame"], row["last_frame"]) == (plate, "1002", "1004")


def test_file_field_paths() -> None:
    v = {"local_path_mac": "/Volumes/a.exr", "local_path_linux": "/mnt/a.exr", "local_path": "/x"}
    assert fb.local_path(v) in {"/Volumes/a.exr", "/mnt/a.exr"}
    assert fb.local_path("  /p.exr ") == "/p.exr" and fb.local_path(None) == ""


def test_dry_run_changes_nothing(
    cfg: fb.FlowConfig, chain: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    calls = []
    monkeypatch.setattr(fb.subprocess, "run", lambda cmd: calls.append(cmd) or type("P", (), {"returncode": 0})())
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg, dry_run=True), []) == 0
    assert not sg.updates and not sg.created and "--dry-run" in calls[0]
    assert calls[0][calls[0].index("--tasks") + 1] == "denoise"


def _fake_batch(status: str, output: str = "/o/x.####.exr", files: str = ""):
    def run(cmd: list[str]) -> Any:
        d = Path(cmd[cmd.index("--runs-dir") + 1]) / f"shots_{next(_RUN_NUMBER)}"
        d.mkdir(parents=True)
        task_id = cmd[cmd.index("--tasks") + 1]
        (d / "results.json").write_text(
            json.dumps(
                [
                    {
                        "shot": "SH010",
                        "task": task_id,
                        "status": status,
                        "output": output if status == "ok" else "",
                        "message": "" if status == "ok" else "boom",
                        "log": "/l.log",
                        "files": files,
                    }
                ]
            )
        )
        return type("P", (), {"returncode": 0 if status == "ok" else 1})()

    return run


def test_success_goes_to_pending_review_with_output(
    cfg: fb.FlowConfig, chain: list, monkeypatch: pytest.MonkeyPatch, coverage: list[tuple[str, str]]
) -> None:
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", "/o/dn.####.exr"))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    assert sg.tasks[0]["sg_status_list"] == "rev" and sg.tasks[0]["sg_cs_output"] == "/o/dn.####.exr"
    assert [u["data"]["sg_status_list"] for u in sg.updates] == ["csr", "rev"]
    note = [d for e, d in sg.created if e == "Note"][0]
    assert "ready for review" in note["subject"] and note["tasks"] == [{"type": "Task", "id": 1}]
    assert "Mask coverage: 3.9%" in note["content"]
    assert coverage[0] == ("record", "/o/dn.####.exr")
    work = next(Path(cfg.work_dir).glob("2*/*__denoise__1"))
    assert fb.cmd_report(cfg, fb.Flow(sg, cfg), work) == 0  # re-sending is safe


def test_failure_goes_to_failed_with_note(cfg: fb.FlowConfig, chain: list, monkeypatch: pytest.MonkeyPatch) -> None:
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("failed"))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 1
    assert sg.tasks[0]["sg_status_list"] == "csf"
    note = [d for e, d in sg.created if e == "Note"][0]
    assert "boom" in note["content"] and "/l.log" in note["content"]


def test_batch_that_cannot_start_is_failed(cfg: fb.FlowConfig, chain: list, monkeypatch: pytest.MonkeyPatch) -> None:
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", lambda cmd: type("P", (), {"returncode": 2})())
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 1
    assert sg.tasks[0]["sg_status_list"] == "csf"


# --------------------------------------------------------------------------- review Versions


@pytest.fixture()
def lens_out(tmp_path: Path) -> tuple[str, str]:
    """A finished Lens task's frames (1001-1003) in a v002 folder, and its Nuke script."""
    d = tmp_path / "prep" / "lens_distortion" / "v002"
    d.mkdir(parents=True)
    for f in range(1001, 1004):
        (d / f"SH010_lens_distortion.{f:06d}.exr").write_bytes(b"x")
    (d / "SH010_lens_distortion_lens.nk").write_text("Root {}")
    return str(d / "SH010_lens_distortion.######.exr"), str(d / "SH010_lens_distortion_lens.nk")


def test_frames_on_disk(lens_out: tuple[str, str], tmp_path: Path) -> None:
    assert fb.frames_on_disk(lens_out[0]) == (1001, 1003, 3)
    assert fb.frames_on_disk(lens_out[0].replace("######", "%06d")) == (1001, 1003, 3)
    assert fb.frames_on_disk(str(tmp_path / "nowhere" / "x.####.exr")) == (None, None, 0)
    assert fb.frames_on_disk(str(tmp_path / "still.exr")) == (None, None, 0)


def test_nuke_script_and_version_name() -> None:
    assert fb.nuke_script_of("nuke_script=/a/l.nk; undistort_stmap=/a/u.exr") == "/a/l.nk"
    assert fb.nuke_script_of("cleanup_elements=boat; cleanup_nuke_script=/c/c.nk") == "/c/c.nk"
    assert fb.nuke_script_of("other=/x/comp.nk") == "/x/comp.nk"
    assert fb.nuke_script_of("") == ""
    assert (
        fb.version_code("PINE_0010", "denoise", "/p/prep/denoise/v002/PINE_0010_denoise.####.exr", "x")
        == "PINE_0010_denoise_v002"
    )
    assert (
        fb.version_code("SH010", "denoise", "/o/x.####.exr", "shots_20261202_092657")
        == "SH010_denoise_csstudio_20261202_092657"
    )


def test_success_makes_review_version(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], plate: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = True
    chain[1]["sg_status_list"] = "csq"
    chain[0]["sg_cs_output"] = plate  # Denoise's output, on disk
    sg = FakeFlow(chain)
    frames, nk = lens_out
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", frames, f"nuke_script={nk}; undistort_stmap=/u.exr"))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    [v] = [d for e, d in sg.created if e == "Version"]
    assert v["code"] == "SH010_lens_distortion_v002"
    assert v["sg_path_to_frames"] == frames and v["sg_cs_nuke_script"] == nk
    assert (v["sg_first_frame"], v["sg_last_frame"], v["frame_range"], v["frame_count"]) == (1001, 1003, "1001-1003", 3)
    assert v["sg_task"] == {"type": "Task", "id": 2} and v["entity"]["id"] == 10 and v["sg_department"] == "CS Studio"
    work = next(Path(cfg.work_dir).glob("2*/*__lens_distortion__2"))
    assert fb.cmd_report(cfg, fb.Flow(sg, cfg), work) == 0
    assert len([1 for e, _ in sg.created if e == "Version"]) == 1  # re-sending doesn't duplicate it


def test_missing_nuke_field_still_makes_version(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = True
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    sg.schema["Version"].discard("sg_cs_nuke_script")
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", lens_out[0], f"nuke_script={lens_out[1]}"))
    flow = fb.Flow(sg, cfg)
    assert fb.cmd_run(cfg, flow, []) == 0
    [v] = [d for e, d in sg.created if e == "Version"]
    assert "sg_cs_nuke_script" not in v and lens_out[1] in v["description"]
    assert any("sg_cs_nuke_script" in w for w in flow.warnings)


def test_no_version_when_turned_off(cfg: fb.FlowConfig, chain: list, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg.create_versions = False
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok"))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    assert not [d for e, d in sg.created if e == "Version"]


def test_version_command_backfills_without_touching_status(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = False
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", lens_out[0], f"nuke_script={lens_out[1]}"))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0  # create_versions is off: no Version yet
    chain[0]["sg_status_list"] = "apr"
    work = next(Path(cfg.work_dir).glob("2*/*__denoise__1"))
    n_updates, n_notes = len(sg.updates), len([1 for e, _ in sg.created if e == "Note"])
    assert fb.cmd_version(cfg, fb.Flow(sg, cfg, dry_run=True), [work]) == 0
    assert not [d for e, d in sg.created if e == "Version"]
    assert fb.cmd_version(cfg, fb.Flow(sg, cfg), [work]) == 0
    assert fb.cmd_version(cfg, fb.Flow(sg, cfg), [work]) == 0  # second time: already there
    [v] = [d for e, d in sg.created if e == "Version"]
    assert v["code"] == "SH010_denoise_v002" and v["sg_cs_nuke_script"] == lens_out[1]
    assert len(sg.updates) == n_updates and chain[0]["sg_status_list"] == "apr"
    assert len([1 for e, _ in sg.created if e == "Note"]) == n_notes


def test_plate_lookup_skips_review_versions(cfg: fb.FlowConfig) -> None:
    cfg.plate = {"source": "version"}
    seen = []

    class Spy(FakeFlow):
        def find_one(self, entity: str, filters: list, fields: list, order: Any = None) -> Any:
            seen.append(filters)
            return None

    fb.resolve_plate(fb.Flow(Spy([]), cfg), {"type": "Shot", "id": 10}, {})
    assert ["sg_department", "is_not", "CS Studio"] in seen[0]


def test_task_without_nuke_script_gets_a_read_script(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = True
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    frames = lens_out[0]
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", frames))  # no .nk published (like Denoise)
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    [v] = [d for e, d in sg.created if e == "Version"]
    nk = Path(v["sg_cs_nuke_script"])
    assert nk.name == "SH010_lens_distortion.nk" and nk.parent == Path(frames).parent
    text = nk.read_text()
    assert 'file "SH010_lens_distortion.%06d.exr"' in text
    assert "first 1001" in text and "last 1003" in text and 'colorspace "ACEScg"' in text
    # every step gets an artist pick-up script: INPUT -> WORK -> Write (next version) + Griptape's result
    assert text.count("Read {") == 2 and text.count("Write {") == 1
    assert "name Read_INPUT" in text and "name Read_GRIPTAPE" in text and "ARTIST WORK HERE" in text
    assert 'file "../v003/SH010_lens_distortion.%06d.exr"' in text


def test_read_script_can_be_turned_off(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = True
    cfg.write_nuke_script = False
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", lens_out[0]))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    [v] = [d for e, d in sg.created if e == "Version"]
    assert "sg_cs_nuke_script" not in v and not (Path(lens_out[0]).parent / "SH010_lens_distortion.nk").exists()


def test_read_script_uses_shot_colourspace_and_keeps_existing(tmp_path: Path) -> None:
    for f in (1001, 1002):
        (tmp_path / f"a.{f}.exr").write_bytes(b"x")
    nk = fb.write_read_script(str(tmp_path / "a.####.exr"), 1001, 1002, "ARRI LogC4")
    assert nk == str(tmp_path / "a.nk") and 'colorspace "ARRI LogC4"' in Path(nk).read_text()
    Path(nk).write_text("mine")
    assert fb.write_read_script(str(tmp_path / "a.####.exr"), 1001, 1002) == nk and Path(nk).read_text() == "mine"


# --------------------------------------------------------------------------- proxy movies


def test_version_gets_proxy_movie_uploaded(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], proxies: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = True
    chain[0]["sg_status_list"] = "csq"
    chain[0]["entity.Shot.sg_cs_colourspace"] = "ARRI LogC4"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", lens_out[0]))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    [v] = [d for e, d in sg.created if e == "Version"]
    movie = str(Path(lens_out[0]).parent / "SH010_lens_distortion_proxy.mov")
    assert proxies == [(lens_out[0], "ARRI LogC4")]
    assert sg.entity_updates == [("Version", v["id"], {"sg_path_to_movie": movie})]
    assert sg.uploads == [("Version", v["id"], movie, "sg_uploaded_movie")]


def test_proxy_failure_only_warns(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = True
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", lens_out[0]))

    def broken(*a: Any, **k: Any) -> str:
        raise fb.BridgeError("ffmpeg failed: boom")

    monkeypatch.setattr(fb, "make_proxy_movie", broken)
    flow = fb.Flow(sg, cfg)
    assert fb.cmd_run(cfg, flow, []) == 0
    assert sg.tasks[0]["sg_status_list"] == "rev" and [d for e, d in sg.created if e == "Version"]
    assert [u[3] for u in sg.uploads] == ["image", "sg_uploaded_movie"]  # a still instead, so it isn't blank in Flow
    note = [d for e, d in sg.created if e == "Note"][0]
    assert "proxy movie not uploaded: ffmpeg failed: boom" in note["content"]
    assert any("proxy movie" in w for w in flow.warnings)


@pytest.mark.parametrize("name", ["a.001001.exr", "a.######.exr"])
def test_a_single_frame_version_gets_a_picture(cfg: fb.FlowConfig, tmp_path: Path, proxies: list, name: str) -> None:
    cfg.create_versions = True
    (tmp_path / "a.001001.exr").write_bytes(b"x")
    sg = FakeFlow([])
    flow = fb.Flow(sg, cfg)
    shot = {"type": "Shot", "id": 10}
    assert flow.version(PROJECT, shot, 1, "a_v001", str(tmp_path / name), "") == "created"
    vid = next(d["id"] for e, d in sg.created if e == "Version")
    still = str(tmp_path / "still.jpg")
    assert sg.uploads == [("Version", vid, still, "image"), ("Version", vid, still, "sg_uploaded_movie")]
    assert not proxies and not flow.last_proxy_problem


def test_resending_a_single_frame_report_adds_a_missing_picture(cfg: fb.FlowConfig, tmp_path: Path) -> None:
    cfg.create_versions = True
    (tmp_path / "a.001001.exr").write_bytes(b"x")
    sg = FakeFlow([])
    sg.versions.append({"id": 99, "entity": {"id": 10}, "code": "a_v001", "sg_uploaded_movie": None})
    args = (PROJECT, {"type": "Shot", "id": 10}, 1, "a_v001", str(tmp_path / "a.001001.exr"), "")
    assert fb.Flow(sg, cfg).version(*args) == "exists"
    assert [u[1] for u in sg.uploads] == [99, 99]


def test_a_still_that_fails_only_warns(cfg: fb.FlowConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg.create_versions = True
    (tmp_path / "a.001001.exr").write_bytes(b"x")

    def broken(*a: Any, **k: Any) -> str:
        raise fb.BridgeError("unreadable EXR")

    monkeypatch.setattr(fb, "make_proxy_still", broken)
    flow = fb.Flow(FakeFlow([]), cfg)
    assert flow.version(PROJECT, {"type": "Shot", "id": 10}, 1, "a_v001", str(tmp_path / "a.001001.exr"), "") == "created"
    assert "unreadable EXR" in flow.last_proxy_problem


def test_upload_movie_off(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], proxies: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = True
    cfg.upload_movie = False
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", lens_out[0]))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    assert not proxies and not sg.uploads


def test_backfill_adds_movie_only_where_missing(
    cfg: fb.FlowConfig, chain: list, lens_out: tuple[str, str], proxies: list, monkeypatch: pytest.MonkeyPatch
) -> None:
    cfg.create_versions = False
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", lens_out[0]))
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    work = next(Path(cfg.work_dir).glob("2*/*__denoise__1"))
    # a Version from before proxies existed: same name, no movie
    sg.versions.append({"id": 99, "entity": {"id": 10}, "code": "SH010_denoise_v002", "sg_uploaded_movie": None})
    assert fb.cmd_version(cfg, fb.Flow(sg, cfg, dry_run=True), [work]) == 0
    assert not proxies
    assert fb.cmd_version(cfg, fb.Flow(sg, cfg), [work]) == 0
    assert [u[1] for u in sg.uploads] == [99] and not [d for e, d in sg.created if e == "Version"]
    sg.versions[-1]["sg_uploaded_movie"] = {"name": "SH010_denoise_proxy.mov"}
    assert fb.cmd_version(cfg, fb.Flow(sg, cfg), [work]) == 0
    assert len(sg.uploads) == 1  # already has a movie: left alone


def test_make_proxy_movie_reads_result_line(
    cfg: fb.FlowConfig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.undo()  # the real make_proxy_movie, with a fake subprocess
    py = tmp_path / "python"
    py.write_text("")
    cfg.proxy_python = str(py)
    movie = tmp_path / "a_proxy.mov"
    movie.write_bytes(b"m")
    seen = []

    def run(cmd: list[str], **kw: Any) -> Any:
        seen.append(cmd)
        out = "frame 1001\nPROXY_RESULT " + json.dumps({"ok": True, "movie": str(movie)}) + "\n"
        return type("P", (), {"returncode": 0, "stdout": out, "stderr": ""})()

    monkeypatch.setattr(fb.subprocess, "run", run)
    assert fb.make_proxy_movie(cfg, "/x/a.####.exr", "ARRI LogC4") == str(movie)
    assert seen[0][:3] == [str(py), str(BATCH / "make_proxy.py"), "/x/a.####.exr"]
    assert seen[0][-2:] == ["--colourspace", "ARRI LogC4"] and "--fps" in seen[0]
    monkeypatch.setattr(
        fb.subprocess,
        "run",
        lambda cmd, **kw: type(
            "P",
            (),
            {"returncode": 1, "stderr": "", "stdout": 'PROXY_RESULT {"ok": false, "error": "no frames on disk"}'},
        )(),
    )
    with pytest.raises(fb.BridgeError, match="no frames on disk"):
        fb.make_proxy_movie(cfg, "/x/a.####.exr")


# --- cloud cost -----------------------------------------------------------------------------------

LOG = """\
2026-12-02 11:42:36,217 INFO httpx: HTTP Request: POST https://cloud.griptape.ai/api/proxy/v2/models/flux-video-edit-v1 "HTTP/1.1 201 Created"
2026-12-02 11:42:36,218 INFO griptape_nodes: Submitted. generation_id=0404db49-bd7b-42a1-a28b-e6f9509221e4
2026-12-02 11:42:37,661 INFO httpx: HTTP Request: GET https://cloud.griptape.ai/api/proxy/v2/generations/0404db49-bd7b-42a1-a28b-e6f9509221e4 "HTTP/1.1 200 OK"
2026-12-02 11:43:56,600 INFO httpx: HTTP Request: POST https://cloud.griptape.ai/api/proxy/v2/models/flux-video-edit-v1 "HTTP/1.1 201 Created"
2026-12-02 11:43:56,625 INFO griptape_nodes: Submitted. generation_id=34caa253-d3fd-45f7-8af4-e6121c777eff
"""


def test_generations_in_log() -> None:
    assert fb.cloud_cost.generations_in_log(LOG + LOG) == [
        ("flux-video-edit-v1", "0404db49-bd7b-42a1-a28b-e6f9509221e4"),
        ("flux-video-edit-v1", "34caa253-d3fd-45f7-8af4-e6121c777eff"),
    ]
    assert fb.cloud_cost.generations_in_log("nothing paid here") == []


def test_job_cost_adds_up_and_counts_unknowns(tmp_path: Path, cloud: dict) -> None:
    log = tmp_path / "job.log"
    log.write_text(LOG)
    cloud["0404db49-bd7b-42a1-a28b-e6f9509221e4"] = 6.0
    cost = fb.cloud_cost.job_cost(log)
    assert cost.credits == 6 and cost.usd == 0.06 and cost.unknown == 1
    assert cost.summary().startswith("Cloud cost: $0.06 (6 credits; flux-video-edit-v1 x2)")
    assert "unknown for 1" in cost.summary()
    assert fb.cloud_cost.job_cost(tmp_path / "missing.log").summary().startswith("Cloud cost: $0.00")


REPLACE_LOG = """\
2026-12-07 11:33:00,100 INFO griptape_nodes: Replace Video Prep: boot clip_seconds=6.042
2026-12-07 11:33:03,467 INFO httpx: HTTP Request: POST https://cloud.griptape.ai/api/proxy/v2/models/ltx:video-shot-edit "HTTP/1.1 201 Created"
2026-12-07 11:33:03,500 INFO griptape_nodes: Submitted. generation_id=ca0d9bc5-2b01-4fcf-93e5-5fe5b71171b4
2026-12-07 11:31:00,000 INFO httpx: HTTP Request: POST https://cloud.griptape.ai/api/proxy/v2/models/gemini-3-pro-image "HTTP/1.1 201 Created"
2026-12-07 11:31:00,100 INFO griptape_nodes: Submitted. generation_id=28227540-24bc-426c-b8b7-75187b396e16
"""


def test_models_without_a_reported_cost_are_estimated(tmp_path: Path, cloud: dict) -> None:
    log = tmp_path / "job.log"
    log.write_text(REPLACE_LOG)
    cost = fb.cloud_cost.job_cost(log)  # the fake Cloud reports no cost for either
    assert [g.model for g in cost.generations] == ["ltx", "gemini-3-pro-image"]
    assert cost.estimated_usd == pytest.approx(0.6042 + 0.134) and cost.unknown == 0
    assert cost.usd == pytest.approx(0.7382)
    assert "estimated at list price" in cost.summary()
    no_clip = tmp_path / "noclip.log"
    no_clip.write_text(REPLACE_LOG.splitlines(keepends=True)[1] + REPLACE_LOG.split("\n", 2)[2])
    assert fb.cloud_cost.job_cost(no_clip).unknown == 1  # per-second price but no clip length


_RUN_NUMBER = itertools.count()


def _batch_with_log(status: str, log: Path):
    def run(cmd: list[str]) -> Any:
        d = Path(cmd[cmd.index("--runs-dir") + 1]) / f"shots_{next(_RUN_NUMBER)}"
        d.mkdir(parents=True)
        (d / "results.json").write_text(
            json.dumps(
                [
                    {
                        "shot": "SH010",
                        "task": cmd[cmd.index("--tasks") + 1],
                        "status": status,
                        "output": "/o/dn.####.exr" if status == "ok" else "",
                        "message": "" if status == "ok" else "boom",
                        "log": str(log),
                        "files": "",
                    }
                ]
            )
        )
        return type("P", (), {"returncode": 0 if status == "ok" else 1})()

    return run


@pytest.mark.parametrize("status", ["ok", "failed"])
def test_cost_goes_to_note_field_and_ledger(
    cfg: fb.FlowConfig, chain: list, tmp_path: Path, cloud: dict, monkeypatch: pytest.MonkeyPatch, status: str
) -> None:
    log = tmp_path / "job.log"
    log.write_text(LOG)
    cloud.update({"0404db49-bd7b-42a1-a28b-e6f9509221e4": 6.0, "34caa253-d3fd-45f7-8af4-e6121c777eff": 6.0})
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    sg.schema["Task"].add("sg_cs_cost")
    monkeypatch.setattr(fb.subprocess, "run", _batch_with_log(status, log))
    fb.cmd_run(cfg, fb.Flow(sg, cfg), [])
    note = [d for e, d in sg.created if e == "Note"][0]
    assert "Cloud cost: $0.12 (12 credits; flux-video-edit-v1 x2)" in note["content"]
    # the run's own cost on its note, for the cost graphs
    assert note["sg_cs_run_cost"] == 0.12 and note["sg_cs_job"] == "Denoise" and note["sg_cs_shot"] == "SH010"
    assert note["sg_cs_models"] == "flux-video-edit-v1 x2" and note["sg_cs_result"] == status
    assert sg.tasks[0]["sg_cs_cost"] == 0.12  # failed runs still paid for their generations
    ledger = Path(cfg.work_dir) / "costs.csv"
    rows = ledger.read_text().splitlines()
    assert rows[0].startswith("time,run,project,shot") and len(rows) == 2
    assert ",12,0.12," in rows[1] and f",{status}," in rows[1]
    work = next(Path(cfg.work_dir).glob("2*/*__denoise__1"))
    fb.cmd_report(cfg, fb.Flow(sg, cfg), work)  # re-sending doesn't count it twice
    assert len(ledger.read_text().splitlines()) == 2
    assert sg.tasks[0]["sg_cs_cost"] == 0.12
    # Running the task again adds to its cost instead of replacing it
    sg.tasks[0]["sg_status_list"] = "csq"
    fb.cmd_run(cfg, fb.Flow(sg, cfg), [])
    assert sg.tasks[0]["sg_cs_cost"] == 0.24


def test_cost_without_field_only_warns(
    cfg: fb.FlowConfig, chain: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "job.log"
    log.write_text(LOG)
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _batch_with_log("ok", log))
    flow = fb.Flow(sg, cfg)
    assert fb.cmd_run(cfg, flow, []) == 0
    assert "sg_cs_cost" not in sg.tasks[0] and any("sg_cs_cost" in w for w in flow.warnings)


def test_cost_reporting_off(cfg: fb.FlowConfig, chain: list, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    cfg.report_cost = False
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _batch_with_log("ok", tmp_path / "job.log"))
    fb.cmd_run(cfg, fb.Flow(sg, cfg), [])
    assert "Cloud cost" not in [d for e, d in sg.created if e == "Note"][0]["content"]
    assert not (Path(cfg.work_dir) / "costs.csv").exists()


def test_cost_command_prints_without_flow(
    cfg: fb.FlowConfig,
    chain: list,
    tmp_path: Path,
    cloud: dict,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture,
) -> None:
    log = tmp_path / "job.log"
    log.write_text(LOG)
    cloud["0404db49-bd7b-42a1-a28b-e6f9509221e4"] = 6.0
    chain[0]["sg_status_list"] = "csq"
    monkeypatch.setattr(fb.subprocess, "run", _batch_with_log("ok", log))
    fb.cmd_run(cfg, fb.Flow(FakeFlow(chain), cfg), [])
    run = next(Path(cfg.work_dir).glob("2*"))
    capsys.readouterr()
    assert fb.cmd_cost(cfg, [run]) == 0
    out = capsys.readouterr().out
    assert "Cloud cost: $0.06" in out and "6 credits" in out and "result has no cost" in out


def test_note_lists_the_agents_objects_and_skipped_notes() -> None:
    r = {
        "status": "ok",
        "seconds": 90,
        "output": "/x/clean.####.exr",
        "log": "/x/log.txt",
        "files": "cleanup_nuke_script=/x/clean.nk; cleanup_objects=buoy_left: left orange buoy\n"
        "buoy_right: right orange buoy; cleanup_skipped=make it warmer: a grade, not a removal",
    }
    text = fb.describe(r, "Cleanup")
    assert "files: cleanup_nuke_script=/x/clean.nk\n" in text
    assert "Objects (from the client notes):\n  buoy_left: left orange buoy\n  buoy_right: right orange buoy" in text
    assert "Not removed (from the notes):\n  make it warmer: a grade, not a removal" in text
    assert fb.nuke_script_of(r["files"]) == "/x/clean.nk"


def test_cost_fields_made_once_and_past_notes_filled_from_the_ledger(
    cfg: fb.FlowConfig, chain: list, tmp_path: Path, cloud: dict, monkeypatch: pytest.MonkeyPatch
) -> None:
    log = tmp_path / "job.log"
    log.write_text(LOG)
    cloud.update({"0404db49-bd7b-42a1-a28b-e6f9509221e4": 6.0, "34caa253-d3fd-45f7-8af4-e6121c777eff": 6.0})
    chain[0]["sg_status_list"] = "csq"
    sg = FakeFlow(chain)
    sg.schema["Note"] = {"subject", "content"}  # a site without the cost fields yet
    monkeypatch.setattr(fb.subprocess, "run", _batch_with_log("ok", log))
    fb.cmd_run(cfg, fb.Flow(sg, cfg), [])
    note = [d for e, d in sg.created if e == "Note"][0]
    assert "sg_cs_run_cost" not in note  # fields that don't exist are left out

    assert fb.cmd_cost_fields(cfg, fb.Flow(sg, cfg, dry_run=True)) == 0
    assert "sg_cs_run_cost" not in sg.schema["Note"] and not sg.entity_updates  # dry run changes nothing
    fb.cmd_cost_fields(cfg, fb.Flow(sg, cfg))
    assert set(fb.NOTE_COST_FIELDS) <= sg.schema["Note"]
    ((entity, _, data),) = sg.entity_updates
    assert entity == "Note" and data["sg_cs_run_cost"] == 0.12 and data["sg_cs_job"] == "Denoise"
    assert data["sg_cs_result"] == "ok" and data["sg_cs_shot"] == "SH010"


# --------------------------------------------------------------------------- Kickoff autopilot


def test_autopilot_finished_step_queues_next_but_a_listed_look_waits(
    cfg: fb.FlowConfig, config: rb.Config, chain: list, plate: str, coverage: list[tuple[str, str]]
) -> None:
    cfg.autopilot = True
    cfg.autopilot_wait = ["replace_look"]
    chain[0]["sg_status_list"] = "rev"  # Denoise finished, nobody approved it
    sg = FakeFlow(chain)
    assert fb.queue_next(fb.Flow(sg, cfg), config) == [2]
    assert coverage == []  # an autopilot pass is not an approval: no new mask baseline
    # a Replacement Look that finished must still wait for a person
    chain[1]["sg_status_list"] = "apr"
    chain.append(task(4, "Replacement Look", 10, "SH010", plate, "boot: boot | black", status="rev", up=[2], down=[5]))
    chain.append(task(5, "Object Replacement", 10, "SH010", plate, "boot: boot | black", status="wtg", up=[4]))
    sg = FakeFlow(chain)
    queued = fb.queue_next(fb.Flow(sg, cfg), config)
    assert 5 not in queued
    sg.tasks[3]["sg_status_list"] = "apr"
    assert fb.queue_next(fb.Flow(sg, cfg), config) == [5]


def test_autopilot_off_keeps_old_behaviour(cfg: fb.FlowConfig, config: rb.Config, chain: list) -> None:
    chain[0]["sg_status_list"] = "rev"
    assert fb.queue_next(fb.Flow(FakeFlow(chain), cfg), config) == []


def test_output_template_and_publish(cfg: fb.FlowConfig, config: rb.Config, tmp_path: Path) -> None:
    wd = tmp_path / "proj"
    pub = wd / "publish" / "s010" / "plate" / "v001"
    pub.mkdir(parents=True)
    (pub / "s010_plate.1001.exr").write_bytes(b"x")
    plate = str(pub / "s010_plate.####.exr")
    cfg.output_template = "../../../../work/{shot}/{task}/v###/{shot}_{task}.####.exr"
    flow = fb.Flow(FakeFlow([task(1, "Denoise", 10, "s010", plate, status="csq")]), cfg)
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    assert job.row["denoise_output"] == str(wd / "work" / "{shot}" / "{task}" / "v###" / "{shot}_{task}.####.exr")
    # a finished work version is copied to publish, read-only, and Flow gets the publish path
    out_dir = wd / "work" / "s010" / "denoise" / "v001"
    out_dir.mkdir(parents=True)
    (out_dir / "s010_denoise.1001.exr").write_bytes(b"y")
    (out_dir / "s010_denoise.nk").write_text("nk")
    got = fb.publish_output(str(out_dir / "s010_denoise.####.exr"))
    assert got == str(wd / "publish" / "s010" / "denoise" / "v001" / "s010_denoise.####.exr")
    assert (Path(got).parent / "s010_denoise.1001.exr").read_bytes() == b"y"
    assert (Path(got).parent / "s010_denoise.nk").exists()
    assert fb.publish_output("/elsewhere/x.####.exr") == "/elsewhere/x.####.exr"
    from ob_tools.core.kickoff import workdir as kwd

    kwd.make_writable(Path(got).parent)


def test_spend_caps_stop_cloud_jobs(cfg: fb.FlowConfig, config: rb.Config, chain: list, plate: str) -> None:
    ledger = Path(cfg.work_dir) / "costs.csv"
    ledger.parent.mkdir(parents=True, exist_ok=True)
    ledger.write_text("time,run,project,shot,flow_task_id,task,status,seconds,generations,credits,usd,models,log\n"
                      f"t,r,{PROJECT['name']},SH010,9,cleanup,ok,1,1,10,4.00,m,l\n")
    chain[1].update(sg_status_list="apr", sg_cs_output=plate)
    chain[2]["sg_status_list"] = "csq"
    flow = fb.Flow(FakeFlow(chain), cfg)
    (job,) = fb.build_plan(flow, config, flow.queued_tasks()).jobs
    assert fb.over_cap(flow, job) == ""
    cfg.spend_cap_project = 5.0
    assert fb.over_cap(flow, job) == ""
    cfg.spend_cap_project = 3.0
    assert "project spend cap" in fb.over_cap(flow, job)
    denoise = fb.Job(1, "Denoise", "denoise", "SH010", {"type": "Shot", "id": 10}, PROJECT, {})
    assert fb.over_cap(flow, denoise) == ""  # local steps are free


def test_proxy_movie_in_read_only_publish_folder(tmp_path, monkeypatch):
    """Kickoff publishes outputs read-only; the proxy movie is still written beside them, then locked."""
    import stat as _stat

    monkeypatch.undo()  # the real make_proxy_movie
    folder = tmp_path / "publish" / "s" / "denoise" / "v001"
    folder.mkdir(parents=True)
    (folder / "s_denoise.0001.exr").write_bytes(b"x")
    folder.chmod(0o555)
    seen = {}

    def fake_run(cmd, **kw):
        seen["writable"] = bool(folder.stat().st_mode & _stat.S_IWUSR)
        movie = folder / "s_denoise_proxy.mov"
        movie.write_bytes(b"mov")
        return types.SimpleNamespace(returncode=0, stdout=f'PROXY_RESULT {{"ok": true, "movie": "{movie}"}}\n', stderr="")

    monkeypatch.setattr(fb.subprocess, "run", fake_run)
    monkeypatch.setattr(fb, "proxy_python", lambda cfg: "/usr/bin/python3")
    cfg = fb.FlowConfig(site="s", script_name="x")
    movie = fb.make_proxy_movie(cfg, str(folder / "s_denoise.####.exr"))
    assert seen["writable"] is True
    assert movie.endswith("_proxy.mov")
    assert not (folder.stat().st_mode & _stat.S_IWUSR)
    assert not (Path(movie).stat().st_mode & _stat.S_IWUSR)
    folder.chmod(0o755)


def test_pickup_script_reads_the_input_and_writes_the_next_version(tmp_path):
    """Denoise-style script: the plate (input) feeds the Write; Griptape's result is a reference only."""
    plate_dir = tmp_path / "publish" / "s" / "plate" / "v001"
    out_dir = tmp_path / "work" / "s" / "denoise" / "v001"
    for d in (plate_dir, out_dir):
        d.mkdir(parents=True)
    for f in (1001, 1002):
        (plate_dir / f"s_plate.{f:04d}.exr").write_bytes(b"x")
        (out_dir / f"s_denoise.{f:04d}.exr").write_bytes(b"x")
    out = str(out_dir / "s_denoise.####.exr")
    nk = fb.write_pickup_script(out, str(plate_dir / "s_plate.####.exr"), "ACES2065-1", "Denoise",
                                reference=fb.published_path(out))
    text = Path(nk).read_text()
    assert Path(nk) == out_dir / "s_denoise.nk"
    assert f'file "{os.path.relpath(plate_dir, out_dir)}/s_plate.%04d.exr"' in text  # INPUT
    assert 'file "../../../../publish/s/denoise/v001/s_denoise.%04d.exr"' in text  # reference
    assert 'file "../v002/s_denoise.%04d.exr"' in text  # Write
    assert 'colorspace "ACES2065-1"' in text and "name Write_denoise" in text
    wiring = fb.nks.wiring(text)
    assert wiring["WORK"] == ["Read_INPUT"] and wiring["Write_denoise"] == ["WORK"]


def test_version_backfill_adds_script_to_read_only_publish(tmp_path):
    import stat as _stat

    d = tmp_path / "publish" / "s" / "replace_look" / "v001"
    d.mkdir(parents=True)
    (d / "s_replace_look.001085.exr").write_bytes(b"x")
    d.chmod(0o555)
    with fb.writable(d):
        nk = fb.write_pickup_script(str(d / "s_replace_look.######.exr"), "", "ACES2065-1", "Replacement Look")
    assert nk and "first 1085" in Path(nk).read_text() and "last 1085" in Path(nk).read_text()
    assert not d.stat().st_mode & _stat.S_IWUSR and not Path(nk).stat().st_mode & _stat.S_IWUSR
    d.chmod(0o755)


def test_autopilot_waits_for_no_look_unless_the_show_lists_it(cfg, config):
    cfg.autopilot = True
    look = {"content": "Replacement Look", "step.Step.code": "Replacement Look"}
    clean = {"content": "Cleanup Look", "step.Step.code": "Cleanup"}
    paint = {"content": "Cleanup Paint", "step.Step.code": "Cleanup"}
    assert fb._autopilot_waits(cfg, config, look) is False
    cfg.autopilot_wait = ["replace_look"]
    assert fb._autopilot_waits(cfg, config, look) is True
    assert fb._autopilot_waits(cfg, config, clean) is False
    assert fb.map_task(paint, cfg, config) == "cleanup_paint"
    assert config.tasks["cleanup_paint"].chain["look_task"] == "cleanup_look"


def test_approved_versions_older_than_a_new_plate_are_ignored(cfg, tmp_path):
    from datetime import datetime, timedelta, timezone

    plate_dir = tmp_path / "publish" / "s" / "plate" / "v002"
    plate_dir.mkdir(parents=True)
    (plate_dir / "s_plate.1001.exr").write_bytes(b"x")
    now = datetime.now(timezone.utc)
    t = {"id": 7, "content": "Denoise", "sg_cs_output": "/w/work/s/denoise/v002/x.####.exr",
         "entity.Shot.sg_cs_plate_path": str(plate_dir / "s_plate.####.exr")}
    old = {"code": "s_denoise_v001", "sg_task": {"type": "Task", "id": 7}, "sg_status_list": "apr",
           "sg_path_to_frames": "/w/work/s/denoise/v001/x.####.exr", "created_at": now - timedelta(days=1)}
    sg = FakeFlow([t], versions=[old])
    cfg.publish_outputs = True
    [got] = fb.Flow(sg, cfg).with_approved_output([dict(t)])
    assert got["sg_cs_output"].endswith("v002/x.####.exr")  # the old approval was for the old plate
    cfg.publish_outputs = False  # Pine-style projects: unchanged behaviour
    [got] = fb.Flow(sg, cfg).with_approved_output([dict(t)])
    assert got["sg_cs_output"].endswith("v001/x.####.exr")


def test_kickoff_project_links_the_work_nuke_script(
    cfg: fb.FlowConfig, chain: list, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """Publish keeps a read-only copy of the .nk, but Flow links the work/ one so artists can save it."""
    cfg.create_versions = True
    cfg.publish_outputs = True
    chain[0]["sg_status_list"] = "csq"
    out_dir = tmp_path / "proj" / "work" / "SH010" / "denoise" / "v001"
    out_dir.mkdir(parents=True)
    for f in (1001, 1002):
        (out_dir / f"SH010_denoise.{f:04d}.exr").write_bytes(b"x")
    frames = str(out_dir / "SH010_denoise.####.exr")
    sg = FakeFlow(chain)
    monkeypatch.setattr(fb.subprocess, "run", _fake_batch("ok", frames))  # Denoise: no .nk of its own
    assert fb.cmd_run(cfg, fb.Flow(sg, cfg), []) == 0
    [v] = [d for e, d in sg.created if e == "Version"]
    pub = tmp_path / "proj" / "publish" / "SH010" / "denoise" / "v001"
    assert v["sg_path_to_frames"] == str(pub / "SH010_denoise.####.exr")  # frames: the publish copy
    assert v["sg_cs_nuke_script"] == str(out_dir / "SH010_denoise.nk")  # script: the work copy
    assert (pub / "SH010_denoise.nk").is_file()  # still published
    assert os.access(out_dir / "SH010_denoise.nk", os.W_OK)
    from ob_tools.core.kickoff import workdir as kwd

    kwd.make_writable(pub)
