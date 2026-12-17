import json
import sys
import threading
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "farmq"))
import farmq  # noqa: E402

PY = sys.executable


def states(root):
    return {j["id"]: j["state"] for j in farmq.all_jobs(root)}


def test_submit_and_run_ok(tmp_path):
    job = farmq.submit([PY, "-c", "print('hello farm')"], name="hello", root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "done"
    log = (tmp_path / "logs" / f"{job['id']}.log").read_text()
    assert "hello farm" in log


def test_failure_retries_once_then_fails(tmp_path):
    job = farmq.submit([PY, "-c", "import sys; sys.exit(3)"], root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "pending"  # retry queued
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "failed"
    data = json.loads((tmp_path / "queue" / "failed" / f"{job['id']}.json").read_text())
    assert [h["rc"] for h in data["history"]] == [3, 3]


def test_pool_filter(tmp_path):
    job = farmq.submit([PY, "-c", "pass"], pool="gpu", root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "pending"
    farmq.worker_loop("gpu", "mac", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "done"


def test_no_double_claim(tmp_path):
    ids = [farmq.submit([PY, "-c", "pass"], root=tmp_path)["id"] for _ in range(20)]
    got, lock = [], threading.Lock()

    def grab(name):
        while True:
            c = farmq.claim("cpu", name, tmp_path)
            if not c:
                return
            with lock:
                got.append(c[1]["id"])

    ts = [threading.Thread(target=grab, args=(f"w{i}",)) for i in range(4)]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert sorted(got) == sorted(ids)


def test_recover_and_requeue(tmp_path):
    job = farmq.submit([PY, "-c", "pass"], root=tmp_path)
    farmq.claim("cpu", "w1", tmp_path)
    assert farmq.recover("w1", tmp_path) == 1
    assert states(tmp_path)[job["id"]] == "pending"
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert farmq.requeue(job["id"], tmp_path)
    assert states(tmp_path)[job["id"]] == "pending"


def test_page_renders(tmp_path):
    farmq.submit([PY, "-c", "pass"], name="<b>x</b>", meta={"flow_task": 5841}, root=tmp_path)
    page = farmq.render_page("Render farm", tmp_path)
    assert "<b>x" not in page  # the rows are built in the browser, as text, from this data
    data = json.loads(page.split("id='first'>")[1].split("</script>")[0])
    assert data["jobs"][0]["name"] == "<b>x</b>" and data["jobs"][0]["meta"] == {"flow_task": 5841}


def test_cli_submit_strips_separator(tmp_path, capsys):
    farmq.main(["--root", str(tmp_path), "submit", "--name", "cli", "--", PY, "-c", "pass"])
    jid = capsys.readouterr().out.strip()
    data = json.loads((tmp_path / "queue" / "pending" / f"{jid}.json").read_text())
    assert data["argv"][0] == PY


def test_workflow_job_maps_paths_and_runs(tmp_path, monkeypatch):
    runner = tmp_path / "runner.py"
    runner.write_text("import json,sys; spec=json.load(open(sys.argv[1])); print('WF', spec['workflow']); print('SET', spec['set'])")
    monkeypatch.setenv("FARM_RUN_WORKFLOW", f"{PY} {runner}")
    monkeypatch.setenv("FARM_PATH_MAP", "/mnt/studio=/Users/me/share")
    job = farmq.submit_workflow("/mnt/studio/work/artist/griptape/denoise.py", pool="gpu",
                                sets={"Denoise": {"output_file": "/mnt/studio/publish/x.exr"}}, root=tmp_path)
    farmq.worker_loop("gpu", "mac", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "done"
    log = (tmp_path / "logs" / f"{job['id']}.log").read_text()
    assert "WF /Users/me/share/work/artist/griptape/denoise.py" in log
    assert "/Users/me/share/publish/x.exr" in log
    spec = json.loads((tmp_path / "jobs" / f"{job['id']}.json").read_text())
    assert spec["result"].endswith(f"{job['id']}.result.json")


def test_workflow_job_without_runner_fails_cleanly(tmp_path, monkeypatch):
    monkeypatch.delenv("FARM_RUN_WORKFLOW", raising=False)
    job = farmq.submit_workflow("/mnt/studio/w.py", attempts=1, root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "failed"
    assert "FARM_RUN_WORKFLOW" in (tmp_path / "logs" / f"{job['id']}.log").read_text()


def test_map_paths_only_whole_prefix():
    pairs = farmq.path_map({"FARM_PATH_MAP": "/mnt/studio=/S"})
    assert farmq.map_paths({"a": ["/mnt/studio/x", "/mnt/studiox/y", 3]}, pairs) == {"a": ["/S/x", "/mnt/studiox/y", 3]}


def test_cli_submit_workflow_sets(tmp_path, capsys):
    farmq.main(["--root", str(tmp_path), "submit-workflow", "/mnt/studio/w.py", "--pool", "gpu",
                "--set", "Denoise (NAFNet).output_file=/mnt/studio/o.exr"])
    jid = capsys.readouterr().out.strip()
    data = json.loads((tmp_path / "queue" / "pending" / f"{jid}.json").read_text())
    assert data["pool"] == "gpu"
    assert data["gtn_job"]["set"] == {"Denoise (NAFNet)": {"output_file": "/mnt/studio/o.exr"}}


def test_workflow_job_carries_farm_meta_and_result_paths(tmp_path, monkeypatch):
    runner = tmp_path / "runner.py"
    runner.write_text(
        "import json,sys; spec=json.load(open(sys.argv[1])); f=spec['farm'];"
        "json.dump({'ok': True, 'farm_results': f['root'] + '/results/' + f['job_id'] + '.json',"
        " 'saved_copy': '/mnt/studio/work/super/griptape/w_farm.py', 'meta': f['meta'], 'map': f['path_map']},"
        " open(spec['result'], 'w'))")
    monkeypatch.setenv("FARM_RUN_WORKFLOW", f"{PY} {runner}")
    monkeypatch.setenv("FARM_PATH_MAP", "/mnt/studio=/Users/me/share")
    job = farmq.submit_workflow("/mnt/studio/work/super/griptape/w.py", meta={"submitter_host": "super"},
                                root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    done = json.loads((tmp_path / "queue" / "done" / f"{job['id']}.json").read_text())
    assert done["farm_results"].endswith(f"results/{job['id']}.json")
    assert done["saved_copy"].endswith("w_farm.py") and done["result_file"].endswith(".result.json")
    record = json.loads((tmp_path / "jobs" / f"{job['id']}.result.json").read_text())
    assert record["meta"] == {"submitter_host": "super"} and record["map"] == [["/mnt/studio", "/Users/me/share"]]


def test_command_job_maps_argv_and_cwd(tmp_path, monkeypatch):
    share = tmp_path / "share"
    (share / "shows").mkdir(parents=True)
    monkeypatch.setenv("FARM_PATH_MAP", f"/mnt/studio={share};/opt/tool/python={PY}")
    job = farmq.submit(["/opt/tool/python", "-c", "import os,sys; print('CWD', os.getcwd()); print('ARG', sys.argv[1])",
                        "/mnt/studio/shows/x.json"], cwd="/mnt/studio/shows", root=tmp_path)
    farmq.worker_loop("cpu", "w1", once=True, root=tmp_path)
    assert states(tmp_path)[job["id"]] == "done"
    log = (tmp_path / "logs" / f"{job['id']}.log").read_text()
    assert f"ARG {share}/shows/x.json" in log
    assert "CWD " in log and log.split("CWD ")[1].split("\n")[0].endswith("share/shows")
