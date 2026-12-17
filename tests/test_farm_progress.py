"""Farm page progress: farm_chain writes it as tasks start and end, farmq reads it for the page."""

from __future__ import annotations

import importlib.util
import json
import os
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "batch"))

import farm_chain as fc  # noqa: E402

_s = importlib.util.spec_from_file_location("farmq_progress", REPO / "studio-sim/farmq/farmq.py")
farmq = importlib.util.module_from_spec(_s)
_s.loader.exec_module(farmq)


@pytest.fixture
def studio(tmp_path, monkeypatch):
    """A studio volume with a farm and one show; returns (root of the studio, spec path)."""
    monkeypatch.delenv("FARM_PATH_MAP", raising=False)
    jobs = tmp_path / "shows/s/supervisor/jobs"
    jobs.mkdir(parents=True)
    farmq.init(tmp_path / "_farm")
    return tmp_path, jobs / "sh010.json"


def _spec(studio, tasks=("denoise", "replace", "comp"), **kw):
    root, path = studio
    show = root / "shows/s"
    spec = {"shot": "sh010", "show_dir": str(show), "plate": "/p.exr", "pool": "gpu", "first_frame": 1001,
            "last_frame": 1010, "output_template": str(show / "work/{shot}/{task}/v###/{shot}_{task}.####.exr"),
            "tasks": [{"task": t} for t in tasks], **kw}
    path.write_text(json.dumps(spec))
    return spec


def _job(studio, state="running", argv=None, **kw):
    root, path = studio
    j = farmq.submit(argv or ["python", "/opt/ob-tools/batch/farm_chain.py", str(path)], pool="gpu", name="sh010_chain",
                     root=root / "_farm")
    j.update(started="2026-12-15T10:30:41+00:00", worker="mac-gpu", **kw)
    (root / "_farm/queue/pending" / f"{j['id']}.json").unlink()
    (root / "_farm/queue" / state / f"{j['id']}.json").write_text(json.dumps(j))
    return j


def _only(studio):
    return farmq.status(studio[0] / "_farm")["jobs"][0]


def test_chain_writes_progress_as_tasks_start_and_end(studio):
    spec, seen = _spec(studio), []
    file = fc.progress_path(studio[1], spec)

    def runner(csv_path, runs, tid, tasks_file, extra):
        seen.append([t["status"] for t in json.loads(file.read_text())["tasks"]])
        return 0, [{"task": tid, "status": "ok", "output": "/o.exr", "log": "/l.log"}], Path(runs)

    fc.run_chain(spec, runner=runner, cost=lambda log: {"usd": 0.1}, progress=file)
    assert seen == [["running", "waiting", "waiting"], ["ok", "running", "waiting"], ["ok", "ok", "running"]]
    end = json.loads(file.read_text())
    assert end["status"] == "done" and [t["cost"] for t in end["tasks"]] == [0.1] * 3


def test_failed_task_shows_in_progress(studio):
    spec = _spec(studio)
    file = fc.progress_path(studio[1], spec)
    fc.run_chain(spec, runner=lambda *a: (1, [{"task": "denoise", "status": "failed", "message": "boom"}], None),
                 cost=lambda log: None, progress=file)
    end = json.loads(file.read_text())
    assert end["status"] == "stopped" and end["tasks"][0]["status"] == "failed" and end["tasks"][0]["message"] == "boom"


def test_unwritable_progress_never_stops_the_chain(studio):
    (studio[0] / "afile").write_text("")
    rep = fc.run_chain(_spec(studio, ["denoise"]), runner=lambda c, r, tid, *a: (0, [{"task": tid, "status": "ok"}], None),
                       cost=lambda log: None, progress=studio[0] / "afile" / "p.json")
    assert rep["ok"] is True


def test_progress_uses_studio_paths_when_run_on_the_mac(studio, monkeypatch):
    root, path = studio
    spec = json.loads(json.dumps(_spec(studio)).replace(str(root), "/mnt/studio"))
    monkeypatch.setenv("FARM_PATH_MAP", f"/mnt/studio={root}")
    log = str(root / "shows/s/x.log")
    fc.run_chain(spec, runner=lambda c, r, tid, *a: (0, [{"task": tid, "status": "ok", "log": log}], None),
                 cost=lambda log: None, progress=fc.progress_path(path, spec))
    data = json.loads((root / "shows/s/supervisor/progress/sh010.json").read_text())
    assert data["tasks"][0]["log"] == "/mnt/studio/shows/s/x.log"


def _progress(studio, *tasks, status="running"):
    f = studio[0] / "shows/s/supervisor/progress/sh010.json"
    f.parent.mkdir(parents=True, exist_ok=True)
    f.write_text(json.dumps({"status": status, "shot": "sh010", "tasks": list(tasks)}))


def test_status_counts_tasks_and_cost(studio):
    _spec(studio)
    _job(studio)
    _progress(studio, {"task": "denoise", "status": "ok", "seconds": 30, "cost": None},
              {"task": "replace", "status": "running", "started": time.time()}, {"task": "comp", "status": "waiting"})
    p = _only(studio)["progress"]
    assert (p["done"], p["total"], p["current"], p["cost"]) == (1, 3, "replace", 0)
    assert p["fraction"] == pytest.approx(1 / 3)


def test_frames_written_so_far_move_the_bar(studio):
    _spec(studio, ["denoise", "comp"])
    _job(studio)
    began = time.time() - 60
    _progress(studio, {"task": "denoise", "status": "running", "started": began}, {"task": "comp", "status": "waiting"})
    old = studio[0] / "shows/s/work/sh010/denoise/v001"
    new = studio[0] / "shows/s/work/sh010/denoise/v002"
    for d in (old, new):
        d.mkdir(parents=True)
    for n in range(1001, 1011):  # an earlier run's frames don't count
        (old / f"sh010_denoise.{n:06d}.exr").write_text("")
        os.utime(old / f"sh010_denoise.{n:06d}.exr", (began - 900, began - 900))
    assert "frames" not in _only(studio)["progress"]
    for n in range(1001, 1007):
        (new / f"sh010_denoise.{n:06d}.exr").write_text("")
    (new / "sh010_denoise_proxy.mov").write_text("")
    p = _only(studio)["progress"]
    assert p["frames"] == [6, 10] and p["fraction"] == pytest.approx(0.3)


def test_look_shows_no_frames(studio):  # one hero still, not a sequence
    _spec(studio, ["cleanup_look", "comp"])
    _job(studio)
    _progress(studio, {"task": "cleanup_look", "status": "running", "started": 0}, {"task": "comp", "status": "waiting"})
    d = studio[0] / "shows/s/work/sh010/cleanup_look/v001"
    d.mkdir(parents=True)
    (d / "sh010_cleanup_look.001001.exr").write_text("")
    assert "frames" not in _only(studio)["progress"]


def test_finished_job_waiting_for_approval_says_so(studio):
    _spec(studio)
    _job(studio, "done")
    _progress(studio, {"task": "replace_look", "status": "ok"}, {"task": "replace", "status": "waiting"},
              status="waiting_approval")
    j = _only(studio)
    assert j["state"] == "done" and j["progress"]["status"] == "waiting_approval"


def test_other_jobs_and_old_chains_have_no_progress(studio):
    _job(studio, argv=["echo", "hi"])
    assert _only(studio)["progress"] is None
    _job(studio)
    assert all(j["progress"] is None for j in farmq.status(studio[0] / "_farm")["jobs"])


@pytest.fixture
def web(studio):
    from http.server import ThreadingHTTPServer

    srv = ThreadingHTTPServer(("127.0.0.1", 0), farmq.make_handler("Farm <x>", studio[0] / "_farm"))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield lambda p: urllib.request.urlopen(f"http://127.0.0.1:{srv.server_port}{p}", timeout=5).read().decode()
    srv.shutdown()
    srv.server_close()


def test_page_has_refresh_and_pause_and_no_meta_refresh(web):
    page = web("/")
    assert 'id="refresh"' in page and 'id="pause"' in page and "http-equiv='refresh'" not in page
    assert "Farm &lt;x&gt;" in page


def test_task_log_link_serves_that_log_only_inside_the_studio(studio, web, tmp_path_factory):
    _spec(studio)
    inside = studio[0] / "shows/s/a.log"
    inside.write_text("hello log")
    outside = tmp_path_factory.mktemp("other") / "b.log"
    outside.write_text("secret")
    key = studio[0] / "shows/s/key.txt"
    key.write_text("secret")
    _progress(studio, *({"task": "denoise", "status": "ok", "log": str(p)} for p in (inside, outside, key)))
    jid = _job(studio, "done")["id"]
    assert web(f"/log/{jid}/0") == "hello log"
    for n in (1, 2, 9, "x"):
        assert web(f"/log/{jid}/{n}") == "no log yet"


def test_api_jobs_is_unchanged_and_status_has_the_clock(studio, web):
    _spec(studio)
    _job(studio)
    assert isinstance(json.loads(web("/api/jobs")), list)
    s = json.loads(web("/api/status"))
    assert s["jobs"][0]["name"] == "sh010_chain" and abs(s["now"] - time.time()) < 5 and s["counts"]["running"] == 1


def test_approved_job_stops_asking_once_the_rest_is_queued(studio):
    spec = _spec(studio, ["replace_look", "replace"])
    flow = studio[0] / "flow_config.json"
    flow.write_text(json.dumps({"autopilot_wait": ["replace_look"]}))
    _job(studio, "done")
    rep = fc.run_chain(spec, runner=lambda c, r, tid, *a: (0, [{"task": tid, "status": "ok"}], Path(r)), cost=lambda log: None,
                       flow_config=str(flow), reporter=lambda *a: {"ok": True}, progress=fc.progress_path(studio[1], spec))
    assert _only(studio)["progress"]["status"] == "waiting_approval"
    (studio[0] / "shows/s/supervisor/resume.json").write_text(json.dumps({Path(rep["report"]).name: {"state": "submitted"}}))
    assert _only(studio)["progress"]["status"] == "resumed"
