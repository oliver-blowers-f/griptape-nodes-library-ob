"""A farm chain stops after a look that needs approval; the Supervisor carries on once Flow says approved.
Flow, run_batch and farmq are faked."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

BATCH = Path(__file__).resolve().parents[1] / "batch"
sys.path.insert(0, str(BATCH))

import farm_chain as fc  # noqa: E402

from ob_tools.agents import resume  # noqa: E402

TASKS = ["denoise", "lens_distortion", "replace_look", "replace", "comp"]


class FakeBatch:
    def __init__(self):
        self.calls = []

    def __call__(self, csv_path, runs, tid, tasks_file, extra):
        with open(csv_path, newline="") as f:
            self.calls.append((tid, next(csv.DictReader(f))))
        return 0, [{"task": tid, "status": "ok", "output": f"/out/{tid}.####.exr"}], Path(runs)


@pytest.fixture
def show(tmp_path):
    s = tmp_path / "show"
    s.mkdir()
    (s / "flow_config.json").write_text(json.dumps({"autopilot_wait": ["replace_look"]}))
    return s


def _spec(show, tasks=TASKS, **kw):
    return {"shot": "sh010", "show_dir": str(show), "plate": "/p.####.exr", "pool": "gpu", "origin": "sh010.json",
            "output_template": str(show / "work/{shot}/{task}/v###/x.####.exr"), "flow": str(show / "flow_config.json"),
            "tasks": [{"task": t, "description": f"do {t}"} for t in tasks], **kw}


def _chain(spec, **kw):
    batch = FakeBatch()
    rep = fc.run_chain(spec, runner=batch, cost=lambda log: None,
                       reporter=kw.pop("reporter", lambda *a, **k: {"ok": True}), **kw)
    return batch, rep


class Farmq:
    def __init__(self, rc=0):
        self.rc, self.cmds = rc, []

    def __call__(self, cmd):
        self.cmds.append(cmd)
        return self.rc, "20261215T120000_abc" if self.rc == 0 else "farmq: boom"


def _flow(status="apr", path="/out/approved_v002.####.exr", next_status="wtg"):
    return lambda shot, look, following: {"status": status, "approved": status in ("apr", "fin"), "path": path,
                                          "next_status": next_status, "busy": next_status in ("csq", "csr")}


def _once(show, lookup, farmq):
    return resume.resume_once(show, lookup, farmq, exists=lambda p: True)


def test_chain_stops_after_look_and_remembers_the_rest(show):
    batch, rep = _chain(_spec(show))
    assert [c[0] for c in batch.calls] == ["denoise", "lens_distortion", "replace_look"]
    saved = json.loads(Path(rep["report"]).read_text())
    assert saved["status"] == "waiting_approval" and saved["waiting_on"] == "replace_look" and "stopped_at" not in saved
    assert [t["task"] for t in saved["resume_spec"]["tasks"]] == ["replace", "comp"]


def test_cleanup_look_does_not_wait(show):
    batch, rep = _chain(_spec(show, ["denoise", "cleanup_look", "cleanup_paint", "comp"]))
    assert len(batch.calls) == 4 and rep["ok"] is True and rep["status"] == "done"


def test_show_config_decides_what_waits(show):
    (show / "flow_config.json").write_text(json.dumps({"autopilot_wait": ["cleanup_look"]}))
    batch, _ = _chain(_spec(show, ["cleanup_look", "cleanup_paint"]))
    assert [c[0] for c in batch.calls] == ["cleanup_look"]


def test_look_as_last_task_has_nothing_to_wait_for(show):
    assert _chain(_spec(show, ["denoise", "replace_look"]))[1]["status"] == "done"


def test_resume_spec_keeps_studio_paths_from_the_mac_worker(show, monkeypatch):
    monkeypatch.setenv("FARM_PATH_MAP", f"/mnt/studio={show.parent}")
    spec = _spec(show, show_dir="/mnt/studio/show", flow="/mnt/studio/show/flow_config.json")
    rs = _chain(spec)[1]
    assert rs["resume_spec"]["show_dir"] == "/mnt/studio/show" and rs["path_map"] == [["/mnt/studio", str(show.parent)]]
    assert resume.studio_path(f"{show.parent}/show/a.exr", rs["path_map"]) == "/mnt/studio/show/a.exr"


@pytest.mark.parametrize("status", ["rev", "wtg", "csf", "rej", "omt", None])
def test_not_approved_does_nothing(show, status):
    _chain(_spec(show))
    q = Farmq()
    _once(show, _flow(status), q)
    assert q.cmds == []


@pytest.mark.parametrize("status", ["apr", "fin"])
def test_approval_runs_the_rest_from_the_approved_version(show, status):
    _chain(_spec(show, ["denoise", "cleanup", "replace_look", "replace", "comp"]))
    q = Farmq()
    _once(show, _flow(status), q)
    assert len(q.cmds) == 1 and "gpu" in q.cmds[0]
    batch, rep = _chain(json.loads(Path(q.cmds[0][-1]).read_text()))
    rows = dict(batch.calls)
    assert list(rows) == ["replace", "comp"] and rep["ok"] is True
    assert rows["replace"]["plate_path"] == "/out/approved_v002.####.exr"
    assert rows["comp"]["upstream_outputs"] == "/out/cleanup.####.exr;/out/replace.####.exr"  # made before the pause


def test_same_approval_is_never_sent_twice(show):
    _chain(_spec(show))
    q = Farmq()
    for _ in range(3):
        _once(show, _flow(), q)
    assert len(q.cmds) == 1


def test_interrupted_submit_is_not_repeated(show):
    _chain(_spec(show))

    def dies(cmd):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        _once(show, _flow(), dies)
    q = Farmq()
    _once(show, _flow(), q)
    assert q.cmds == []  # the job may have been queued before it died


def test_refused_submit_is_tried_again(show):
    _chain(_spec(show))
    _once(show, _flow(), Farmq(rc=2))
    q = Farmq()
    _once(show, _flow(), q)
    assert len(q.cmds) == 1


def test_resubmitted_shot_drops_the_old_wait(show):
    _chain(_spec(show))
    (show / "supervisor" / "handed.json").write_text(json.dumps({"farm:sh010": {"spec": "/x/sh010_20261215T110000.json"}}))
    q = Farmq()
    _once(show, _flow(), q)
    assert q.cmds == []


def test_holds_when_flow_already_runs_the_next_task(show):
    _chain(_spec(show))
    q = Farmq()
    _once(show, _flow(next_status="csr"), q)
    assert q.cmds == []


def test_holds_when_look_never_reached_flow(show):
    # the task could still carry an approval of an older look
    _chain(_spec(show), reporter=lambda *a, **k: {"ok": False, "error": "down"})
    q = Farmq()
    said = _once(show, _flow(), q)
    assert q.cmds == [] and "Flow" in said[0]


def test_holds_when_approved_frames_are_missing(show):
    _chain(_spec(show))
    q = Farmq()
    resume.resume_once(show, _flow(), q, exists=lambda p: False)
    assert q.cmds == []


def test_flow_not_asked_when_nothing_waits(show):
    def lookup(*a):
        raise AssertionError("asked Flow")

    assert _once(show, lookup, Farmq()) == []


def test_only_one_watcher_per_show(show):
    with resume.Lock(show) as first, resume.Lock(show) as second:
        assert first is True and second is False


def test_watch_survives_a_flow_error_and_logs_it_once(show, capsys):
    _chain(_spec(show))

    def lookup(*a):
        raise OSError("Flow is down")

    resume.watch(show, every=0, passes=3, lookup=lookup)
    assert capsys.readouterr().out.count("Flow is down") == 1


def test_flow_lookup_reads_the_newest_approved_version(show):
    import flow_bridge as fb

    (show / "flow_config.json").write_text(json.dumps({
        "site": "https://x", "script_name": "s", "projects": ["p"], "tasks_file": str(BATCH / "tasks.json"),
        "output_field": "sg_cs_output", "publish_outputs": False}))
    tasks = [{"type": "Task", "id": 1, "content": "Replacement Look", "sg_status_list": "apr", "sg_cs_output": "/last_run.exr"},
             {"type": "Task", "id": 2, "content": "Object Replacement", "sg_status_list": "wtg"}]

    class SG:
        def schema_field_read(self, entity, *a):
            return {k: {} for k in ("sg_cs_output", "sg_path_to_frames", "sg_description")}

        def find_one(self, entity, filters, fields, **kw):
            return {"type": entity, "id": 5, "name": "p", "code": "sh010"}

        def find(self, entity, filters, fields, **kw):
            if entity == "Version":
                assert ["sg_status_list", "in", ["apr", "fin"]] in filters
                return [{"code": f"v{n}", "sg_task": {"id": 1}, "sg_path_to_frames": f"/look_v{n}.exr"} for n in (1, 2)]
            ids = next((f[2] for f in filters if f[0] == "id"), [1, 2])
            return [t for t in tasks if t["id"] in ids]

    got = resume.flow_lookup(show / "flow_config.json", sg=SG())("sh010", "replace_look", "replace")
    assert got["approved"] and got["path"] == "/look_v2.exr" and got["busy"] is False
    assert fb  # imported from batch/


@pytest.mark.parametrize(("task", "versions", "want"), [
    ("rev", ["rev", "apr"], True), ("rev", ["apr", "rev"], False), ("rev", ["rev"], False), ("ip", ["apr"], False), ("csv", ["apr"], False)])
def test_approving_the_newest_version_is_enough(show, task, versions, want):
    """test03_001_0040: the Version was approved, its task was still in review, and nothing started."""
    (show / "flow_config.json").write_text(json.dumps({
        "site": "https://x", "script_name": "s", "projects": ["p"], "tasks_file": str(BATCH / "tasks.json"), "publish_outputs": False}))
    rows = [{"type": "Task", "id": 1, "content": "Replacement Look", "sg_status_list": task},
            {"type": "Task", "id": 2, "content": "Object Replacement", "sg_status_list": "wtg"}]
    made = [{"id": i, "code": f"v{i}", "sg_status_list": v, "sg_task": {"id": 1}, "sg_path_to_frames": f"/look_v{i}.exr"} for i, v in enumerate(versions, 1)]

    class SG:
        def schema_field_read(self, entity, *a):
            return {k: {} for k in ("sg_cs_output", "sg_path_to_frames", "sg_description")}

        def find_one(self, entity, filters, fields, **kw):
            return {"type": entity, "id": 5, "name": "p", "code": "sh010"}

        def find(self, entity, filters, fields, **kw):
            if entity == "Version":
                only = next((f[2] for f in filters if f[0] == "sg_status_list"), None)
                return [v for v in made if only is None or v["sg_status_list"] in only]
            ids = next((f[2] for f in filters if f[0] == "id"), [1, 2])
            return [t for t in rows if t["id"] in ids]

    got = resume.flow_lookup(show / "flow_config.json", sg=SG())("sh010", "replace_look", "replace")
    assert got["approved"] is want and (not want or got["path"] == f"/look_v{len(versions)}.exr")


def test_node_starts_the_watcher_only_for_farm_jobs(show, monkeypatch):
    kn = pytest.importorskip("ob_tools.nodes.kickoff")
    started = []
    monkeypatch.setattr(resume, "start", lambda s, python="": started.append(s) or "")
    kn.start_resume(show, {"submitted": [], "routes": [{"route": "artist"}]})
    assert started == []
    kn.start_resume(show, {"submitted": [], "routes": [{"route": "farm"}]})
    assert started == [show]
